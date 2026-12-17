"""Manage per-device idle systemd services (e.g. vLLM or ComfyUI).

When a configured device has no active leases and no foreign GPU processes,
its idle service is started (after a short cooldown when coming off a lease).
When a lease is granted on that device, the service is stopped synchronously
before the lease is returned to the caller so the GPU is free immediately.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .config import Config, HostConfig, IdleServiceConfig
from .probe import SSH_OPTS, Monitor
from .store import Store

log = logging.getLogger(__name__)

_UNIT_STATES = {
    "active": "running",
    "reloading": "running",
    "refreshing": "running",
    "activating": "starting",
    "deactivating": "stopping",
    "inactive": "stopped",
    "failed": "failed",
    "maintenance": "failed",
}

# Consider a newly started service healthy once it stays active this long.
HEALTHY_AFTER_S = 60.0
# Base and cap for exponential backoff after failed or skipped starts.
BACKOFF_BASE_S = 30.0
BACKOFF_MAX_S = 600.0
# Cooldown before retrying a failed stop on non-grant calls (renew/get/reconcile).
STOP_RETRY_S = 30.0


def run_systemctl(
    host: HostConfig,
    action: str,
    unit: str,
    timeout: float = 30.0,
    *,
    user: bool = False,
) -> tuple[int, str, str]:
    """Run ``systemctl [--user] <action> <unit>`` locally or over SSH."""
    base = ["systemctl", "--user"] if user else ["systemctl"]
    if action == "start":
        args = [*base, "start", "--no-block", unit]
    else:
        args = [*base, action, unit]
    cmd = ["ssh", *SSH_OPTS, host.ssh, *args] if host.ssh else args
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


@dataclass
class ServiceState:
    device_id: str
    host: HostConfig
    cfg: IdleServiceConfig
    action_lock: threading.Lock = field(default_factory=threading.Lock)
    wake: threading.Event = field(default_factory=threading.Event)
    state: str = "unknown"  # unknown | running | starting | stopping | stopped | failed
    idle_since: float | None = None
    delay_start: bool = False
    last_start_at: float | None = None
    failures: int = 0
    backoff_until: float = 0.0
    stop_error_until: float = 0.0
    error: str | None = None
    last_checked: float | None = None


class IdleManager:
    """Starts and stops configured idle services as leases come and go."""

    def __init__(
        self,
        cfg: Config,
        store: Store,
        monitor: Monitor,
        runner=run_systemctl,
        clock=time.time,
        sleep=time.sleep,
    ):
        self.cfg = cfg
        self.store = store
        self.monitor = monitor
        self.runner = runner
        self.clock = clock
        self.sleep = sleep
        self._lock = threading.Lock()
        self._stop = threading.Event()
        hosts = {h.name: h for h in cfg.hosts}
        self._services: dict[str, ServiceState] = {}
        for d in cfg.devices:
            if d.idle_service and d.host in hosts:
                self._services[d.id] = ServiceState(
                    device_id=d.id,
                    host=hosts[d.host],
                    cfg=d.idle_service,
                )

    def has_services(self) -> bool:
        return bool(self._services)

    def start(self, interval: float = 2.0) -> None:
        if not self._services:
            return

        # Reconcile each device on its own thread so a slow SSH host or long
        # stop timeout on one machine never stalls other devices.
        for dev_id, st in self._services.items():
            def loop(dev_id: str = dev_id, st: ServiceState = st):
                while not self._stop.is_set():
                    st.wake.clear()
                    try:
                        self.reconcile_device(dev_id)
                    except Exception:  # noqa: BLE001 - keep the loop alive
                        log.exception("idle service reconcile failed for %s", dev_id)
                    st.wake.wait(interval)

            threading.Thread(target=loop, name=f"idle-{dev_id}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        for st in self._services.values():
            st.wake.set()

    def notify(self, device_id: str | None = None) -> None:
        if device_id is not None:
            st = self._services.get(device_id)
            if st is not None:
                st.wake.set()
            return
        for st in self._services.values():
            st.wake.set()

    def on_lease_ended(self, device_id: str | None) -> None:
        """Start the idle cooldown immediately when a device's last lease ends."""
        st = self._services.get(device_id) if device_id else None
        if st is None:
            return
        if device_id not in self.store.active_devices():
            now = self.clock()
            with self._lock:
                st.delay_start = True
                st.idle_since = now
                st.failures = 0
                st.backoff_until = 0.0
                st.stop_error_until = 0.0
        st.wake.set()

    def status(self, device_id: str, leased: bool, foreign: bool) -> dict | None:
        """Cached idle service status for API/dashboard (never blocks on systemctl)."""
        st = self._services.get(device_id)
        if st is None:
            return None
        now = self.clock()
        with self._lock:
            start_in_s = None
            if not leased and not foreign and st.state in ("stopped", "failed"):
                if st.backoff_until > now:
                    start_in_s = round(st.backoff_until - now, 1)
                elif st.delay_start and st.idle_since is not None and st.cfg.start_delay_seconds > 0:
                    rem = st.cfg.start_delay_seconds - (now - st.idle_since)
                    if rem > 0:
                        start_in_s = round(rem, 1)
            return {
                "unit": st.cfg.unit,
                "state": st.state,
                "start_in_s": start_in_s,
                "error": st.error,
            }

    def ensure_stopped(self, device_id: str | None, force: bool = True) -> str | None:
        """Stop the device's idle service before returning an active lease.

        Returns an error string if stopping failed or timed out, else None.
        When the service is already stopped with no GPU processes, this is an
        in-memory fast path with no subprocess call.
        """
        st = self._services.get(device_id) if device_id else None
        if st is None:
            return None
        dev = self._device_snapshot(st.device_id)
        now = self.clock()
        with self._lock:
            if st.state == "stopped" and not _has_idle_procs(dev):
                return None
            if not force and st.stop_error_until > now:
                return st.error
        with st.action_lock:
            if st.device_id not in self.store.active_devices():
                return None
            dev = self._device_snapshot(st.device_id)
            with self._lock:
                if st.state == "stopped" and not _has_idle_procs(dev):
                    return None
            return self._stop_locked(st)

    def reconcile_device(self, device_id: str) -> None:
        """Bring one configured idle service in line with current leases."""
        st = self._services.get(device_id)
        if st is None or not st.action_lock.acquire(blocking=False):
            return
        try:
            self._reconcile_one(st)
        finally:
            st.action_lock.release()

    def reconcile(self) -> None:
        """Bring every configured idle service in line with current leases."""
        for dev_id in self._services:
            self.reconcile_device(dev_id)

    # -- internals ---------------------------------------------------------

    def _run(self, st: ServiceState, action: str, timeout: float) -> tuple[int, str, str]:
        if st.cfg.user:
            return self.runner(st.host, action, st.cfg.unit, timeout=timeout, user=True)
        return self.runner(st.host, action, st.cfg.unit, timeout=timeout)

    def _device_snapshot(self, device_id: str) -> dict | None:
        return next((d for d in self.monitor.devices() if d["id"] == device_id), None)

    def _query_state(self, st: ServiceState) -> tuple[str | None, str | None]:
        try:
            rc, out, err = self._run(st, "is-active", timeout=10.0)
        except Exception as e:  # noqa: BLE001
            msg = "systemctl is-active timed out" if isinstance(e, subprocess.TimeoutExpired) else str(e)
            return None, msg
        line = out.splitlines()[0].strip() if out else ""
        mapped = _UNIT_STATES.get(line)
        if mapped is None:
            detail = err or out or f"systemctl is-active exited with status {rc}"
            return None, detail[:200]
        return mapped, None

    def _stop_locked(self, st: ServiceState) -> str | None:
        """Stop st's unit and wait for its GPU processes to disappear. Caller holds action_lock."""
        unit_state, query_err = self._query_state(st)
        dev = self._device_snapshot(st.device_id)
        if unit_state == "stopped" and not _has_idle_procs(dev):
            with self._lock:
                st.state = "stopped"
                st.delay_start = True
                st.idle_since = None
                st.error = None
                st.stop_error_until = 0.0
                st.last_checked = self.clock()
            return None

        with self._lock:
            st.state = "stopping"
            st.delay_start = True
            st.idle_since = None
            st.last_start_at = None
            st.failures = 0
            st.backoff_until = 0.0

        deadline = self.clock() + st.cfg.stop_timeout_seconds
        log.info("stopping idle service %s on %s for active lease", st.cfg.unit, st.device_id)
        stop_err = None
        try:
            rc, out, err = self._run(
                st, "stop", timeout=max(5.0, deadline - self.clock())
            )
            if rc != 0:
                stop_err = (err or out or f"systemctl stop exited with status {rc}")[:200]
        except Exception as e:  # noqa: BLE001
            stop_err = "systemctl stop timed out" if isinstance(e, subprocess.TimeoutExpired) else str(e)[:200]

        # Re-probe immediately so Monitor and the scheduler see the freed VRAM.
        self.monitor.poll(st.host)
        while _has_idle_procs(self._device_snapshot(st.device_id)) and self.clock() < deadline:
            self.sleep(min(0.5, max(0.05, deadline - self.clock())))
            self.monitor.poll(st.host)

        # Let queued shared leases see the newly freed VRAM right away.
        self.store.set_devices(self.monitor.device_infos())
        self.store.tick()

        still_on_gpu = _has_idle_procs(self._device_snapshot(st.device_id))
        if still_on_gpu and not stop_err:
            stop_err = f"{st.cfg.unit} processes are still on {st.device_id} after stop timeout"

        now = self.clock()
        if not stop_err:
            with self._lock:
                st.state = "stopped"
                st.error = None
                st.stop_error_until = 0.0
                st.last_checked = now
            return None

        queried, _ = self._query_state(st)
        log.warning("failed to stop idle service %s on %s: %s", st.cfg.unit, st.device_id, stop_err)
        with self._lock:
            st.state = queried or ("running" if still_on_gpu else "unknown")
            st.error = stop_err
            st.stop_error_until = now + STOP_RETRY_S
            st.last_checked = now
        return stop_err

    def _reconcile_one(self, st: ServiceState) -> None:
        now = self.clock()
        dev = self._device_snapshot(st.device_id)
        if dev is None or not dev["online"]:
            return

        leased = st.device_id in self.store.active_devices()
        foreign = _has_foreign_procs(dev)
        idle_procs = _has_idle_procs(dev)

        if leased:
            with self._lock:
                st.idle_since = None
                st.delay_start = True
                st.failures = 0
                st.backoff_until = 0.0
                need_stop = (st.state != "stopped" or idle_procs) and now >= st.stop_error_until
            if need_stop:
                self._stop_locked(st)
            return

        if foreign:
            with self._lock:
                st.idle_since = None
                st.delay_start = True
                stale = st.last_checked is None or now - st.last_checked >= st.host.poll_seconds
            if stale:
                unit_state, query_err = self._query_state(st)
                with self._lock:
                    if unit_state is not None:
                        st.state = unit_state
                        st.error = None
                    elif query_err:
                        st.error = query_err
                    st.last_checked = now
            return

        # Device is online, has no leases, and has no foreign GPU processes.
        with self._lock:
            if st.state in ("stopped", "failed") and st.delay_start and st.idle_since is None:
                st.idle_since = now
            should_query = (
                st.state in ("unknown", "starting", "stopping", "failed")
                or st.last_checked is None
                or now - st.last_checked >= st.host.poll_seconds
                or (
                    st.state == "stopped"
                    and now >= st.backoff_until
                    and (
                        not st.delay_start
                        or st.cfg.start_delay_seconds == 0
                        or (st.idle_since is not None and now - st.idle_since >= st.cfg.start_delay_seconds)
                    )
                )
            )
            prev_state = st.state
        if not should_query:
            return

        unit_state, query_err = self._query_state(st)
        if query_err or unit_state is None:
            with self._lock:
                st.error = query_err
                st.last_checked = now
            return

        if unit_state == "running":
            with self._lock:
                st.state = "running"
                st.idle_since = None
                st.error = None
                st.last_checked = now
                if st.last_start_at is not None and now - st.last_start_at >= HEALTHY_AFTER_S:
                    st.failures = 0
                    st.last_start_at = None
            return

        if unit_state in ("starting", "stopping"):
            with self._lock:
                st.state = unit_state
                st.last_checked = now
            return

        # unit_state is "stopped" or "failed".
        with self._lock:
            st.last_checked = now
            # If a start we initiated just ended or failed, back off instead of
            # hammering systemd in a loop (e.g. ExecCondition skipped or crash).
            if st.last_start_at is not None and (unit_state == "failed" or now - st.last_start_at < HEALTHY_AFTER_S):
                st.failures += 1
                delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** (st.failures - 1)))
                st.backoff_until = now + delay
                st.last_start_at = None
                st.state = unit_state
                st.error = f"{st.cfg.unit} is {unit_state} after start; retrying in {int(delay)}s"
                log.warning(
                    "idle service %s on %s is %s after start; backing off %ds",
                    st.cfg.unit,
                    st.device_id,
                    unit_state,
                    int(delay),
                )
                return

            # If the service stopped or failed on its own while idle (e.g. manually
            # stopped or crashed), wait start_delay_seconds before bringing it back.
            if prev_state == "running":
                st.delay_start = True

            st.state = unit_state
            if now < st.backoff_until:
                return
            if st.delay_start and st.cfg.start_delay_seconds > 0:
                if st.idle_since is None:
                    st.idle_since = now
                if now - st.idle_since < st.cfg.start_delay_seconds:
                    return

        # Re-check right before starting to close any race with a new lease or process.
        if st.device_id in self.store.active_devices() or _has_foreign_procs(self._device_snapshot(st.device_id)):
            return

        log.info("starting idle service %s on %s", st.cfg.unit, st.device_id)
        try:
            rc, out, err = self._run(st, "start", timeout=15.0)
        except Exception as e:  # noqa: BLE001
            rc, out, err = 1, "", ("systemctl start timed out" if isinstance(e, subprocess.TimeoutExpired) else str(e))

        now = self.clock()
        if rc == 0:
            with self._lock:
                st.state = "starting"
                st.last_start_at = now
                st.idle_since = None
                st.error = None
                st.last_checked = now
        else:
            msg = (err or out or f"systemctl start exited with status {rc}")[:200]
            with self._lock:
                st.failures += 1
                delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** (st.failures - 1)))
                st.backoff_until = now + delay
                st.state = unit_state
                st.error = msg
                st.last_checked = now
            log.warning("failed to start idle service %s on %s: %s", st.cfg.unit, st.device_id, msg)


def _has_idle_procs(dev: dict | None) -> bool:
    return bool(dev and any(p.get("idle_service") for p in dev["processes"]))


def _has_foreign_procs(dev: dict | None) -> bool:
    return bool(dev and any(not p.get("idle_service") for p in dev["processes"]))
