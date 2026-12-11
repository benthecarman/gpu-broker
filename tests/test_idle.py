import json
import socket
import threading
from pathlib import Path

import pytest

from gpu_broker.client import Client
from gpu_broker.config import load, parse
from gpu_broker.idle import IdleManager
from gpu_broker.mcp import describe_lease, describe_state
from gpu_broker.probe import Monitor
from gpu_broker.server import App, make_server
from gpu_broker.store import Store

HOST = socket.gethostname()
CID = "cb7641681ead4143a02accd1121c490c68d4f470969b28140323e28fda286599"


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeSystem:
    """Simulated systemd units + nvidia-smi probes for idle-service tests."""

    def __init__(self, units=None):
        self.units = dict(units or {"local-model.service": "active", "comfyui.service": "active"})
        self.calls: list[tuple[str, str]] = []
        self.foreign_on_5090 = False
        self.fail_start: set[str] = set()
        self.skip_start: set[str] = set()  # simulates ExecCondition skip (stays inactive)
        self.fail_stop: set[str] = set()
        self.linger_gpu_on_stop: set[str] = set()  # stays on GPU even after stop

    def probe(self, host) -> str:
        lm_up = self.units.get("local-model.service") == "active" or "local-model.service" in self.linger_gpu_on_stop
        cf_up = self.units.get("comfyui.service") == "active" or "comfyui.service" in self.linger_gpu_on_stop

        used_5090 = 300
        if lm_up:
            used_5090 += 29000
        if self.foreign_on_5090:
            used_5090 += 4096
        used_5060 = 200 + (350 if cf_up else 0)

        apps, ps, proc, docker = [], [], [], []
        if lm_up:
            apps.append("GPU-aaa, 226840, VLLM::EngineCore, 28672")
            ps.append(" 226840 root 3600 VLLM::EngineCore")
            proc.append(f"226840\t0::/system.slice/docker-{CID}.scope\t")
            docker.append(f"{CID}\tlocal-model")
        if self.foreign_on_5090:
            apps.append("GPU-aaa, 99999, python3, 4096")
            ps.append("  99999 alice 120 python3 train.py")
            proc.append("99999\t0::/system.slice/paseo.service\t/home/alice/.paseo/worktrees/abc/run")
        if cf_up:
            apps.append("GPU-bbb, 2988, python3.13, 350")
            ps.append("   2988 alice 7200 python3.13 main.py")
            proc.append("2988\t0::/system.slice/comfyui.service\t/home/alice/projects/ComfyUI")

        return "\n".join([
            "@@gpu",
            f"0, GPU-aaa, NVIDIA GeForce RTX 5090, 32607, {used_5090}, 0, 41, 20.0",
            f"1, GPU-bbb, NVIDIA GeForce RTX 5060 Ti, 16311, {used_5060}, 0, 39, 10.0",
            "@@gpu_rc 0",
            "@@apps",
            *apps,
            "@@meminfo",
            "MemTotal: 65291408 kB",
            "MemAvailable: 38823384 kB",
            "@@ps",
            *ps,
            "@@proc",
            *proc,
            "@@docker",
            *docker,
            "@@end",
            "",
        ])

    def systemctl(self, host, action: str, unit: str, timeout: float = 30.0) -> tuple[int, str, str]:
        self.calls.append((action, unit))
        if action == "is-active":
            st = self.units.get(unit, "inactive")
            return (0 if st == "active" else 3), st, ""
        if action == "stop":
            if unit in self.fail_stop:
                return 1, "", f"Failed to stop {unit}: Access denied"
            self.units[unit] = "inactive"
            return 0, "", ""
        if action == "start":
            if unit in self.fail_start:
                return 1, "", f"Failed to start {unit}: Access denied"
            if unit in self.skip_start:
                self.units[unit] = "inactive"
                return 0, "", ""
            self.units[unit] = "active"
            return 0, "", ""
        return 1, "", f"unknown action {action}"


def make_cfg(start_delay=30.0, stop_timeout=5.0):
    return parse(
        {
            "server": {"bind": "127.0.0.1", "port": 0},
            "hosts": [{"name": HOST, "poll_seconds": 5}],
            "devices": [
                {
                    "id": "rtx5090",
                    "name": "RTX 5090",
                    "host": HOST,
                    "uuid": "GPU-aaa",
                    "memory_gb": 32,
                    "idle_service": {
                        "unit": "local-model",
                        "processes": ["docker:local-model"],
                        "start_delay_seconds": start_delay,
                        "stop_timeout_seconds": stop_timeout,
                    },
                },
                {
                    "id": "rtx5060ti",
                    "name": "RTX 5060 Ti",
                    "host": HOST,
                    "uuid": "GPU-bbb",
                    "memory_gb": 16,
                    "idle_service": "comfyui",
                },
            ],
        }
    )


def make_env(tmp_path, units=None, start_delay=30.0, stop_timeout=5.0):
    clock = Clock()
    sys_ = FakeSystem(units=units)
    cfg = make_cfg(start_delay=start_delay, stop_timeout=stop_timeout)
    store = Store(str(tmp_path / "b.db"), clock=clock, default_ttl_s=600, max_ttl_s=3600)
    monitor = Monitor(cfg, runner=sys_.probe, clock=clock)
    monitor.poll(cfg.hosts[0])
    idle = IdleManager(cfg, store, monitor, runner=sys_.systemctl, clock=clock, sleep=lambda s: setattr(clock, "t", clock.t + s))
    app = App(cfg, store, monitor, idle=idle)
    app.sync()
    return clock, sys_, cfg, store, monitor, idle, app


def test_config_example_and_idle_service_parsing():
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    cfg = load(example)
    devs = {d.id: d for d in cfg.devices}
    assert devs["rtx5090"].idle_service.unit == "local-model.service"
    assert devs["rtx5090"].idle_service.processes == ["docker:local-model"]
    assert devs["rtxpro6000"].idle_service.unit == "comfyui.service"
    assert devs["rtxpro6000"].idle_service.processes == ["comfyui.service"]
    assert devs["spark-alpha"].idle_service is None

    shorthand = make_cfg()
    assert shorthand.devices[0].idle_service.unit == "local-model.service"
    assert shorthand.devices[1].idle_service.unit == "comfyui.service"
    assert shorthand.devices[1].idle_service.processes == ["comfyui.service"]
    assert shorthand.devices[1].idle_service.start_delay_seconds == 300.0
    assert shorthand.devices[1].idle_service.stop_timeout_seconds == 300.0

    for bad in (
        {"unit": "bad name"},
        {"unit": "foo;rm -rf /"},
        {"unit": "ok", "start_delay_seconds": -1},
        {"unit": "ok", "stop_timeout_seconds": 0},
        123,
    ):
        with pytest.raises(ValueError):
            parse({"hosts": [{"name": "h"}], "devices": [{"id": "g", "host": "h", "index": 0, "idle_service": bad}]})


def test_idle_service_does_not_flag_unleased_and_memory_is_reclaimable(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path)
    idle.reconcile()

    state = app.state()
    devs = {d["id"]: d for d in state["devices"]}
    d5090 = devs["rtx5090"]
    assert d5090["status"] == "free"
    assert d5090["unleased"] is False
    assert d5090["idle_service"]["unit"] == "local-model.service"
    assert d5090["idle_service"]["state"] == "running"
    assert d5090["processes"][0]["label"] == "docker:local-model"
    assert d5090["processes"][0]["idle_service"] is True
    # 32 - 2 headroom - ~0.6 non-process overhead (28 GB of local-model is reclaimable).
    assert d5090["shared_room_gb"] == pytest.approx(29.4, abs=0.2)
    assert "idle service: local-model.service (running, stops on lease)" in describe_state(state)

    # Existing running service is left alone (no start or stop calls).
    assert not any(a in ("start", "stop") for a, _ in sys_.calls)


def test_exclusive_lease_stops_idle_service_and_release_restarts_after_cooldown(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, start_delay=30.0)
    idle.reconcile()
    sys_.calls.clear()

    # Granting an exclusive lease synchronously stops local-model and frees the GPU.
    lease = app.call("POST", "/api/leases", {"holder": "agent-1", "purpose": "train", "device": "rtx5090"})
    assert lease["state"] == "active"
    assert lease["device_processes"] == []
    assert "idle_service_error" not in lease
    assert ("stop", "local-model.service") in sys_.calls
    assert sys_.units["local-model.service"] == "inactive"
    assert sys_.units["comfyui.service"] == "active"  # untouched

    # Renewing hits the fast path (no extra systemctl calls).
    sys_.calls.clear()
    app.call("POST", f"/api/leases/{lease['id']}/renew", {})
    assert sys_.calls == []

    # Releasing starts the cooldown; service does NOT restart yet.
    app.call("POST", f"/api/leases/{lease['id']}/release", {})
    st = app.state()["devices"][0]["idle_service"]
    assert st["state"] == "stopped"
    assert st["start_in_s"] == pytest.approx(30.0, abs=0.5)

    clock.t += 15.0
    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"

    # Once cooldown passes, reconcile brings local-model back up.
    clock.t += 20.0
    idle.reconcile()
    assert ("start", "local-model.service") in sys_.calls
    assert sys_.units["local-model.service"] == "active"

    # Next reconcile confirms it is running.
    clock.t += 5.0
    idle.reconcile()
    assert app.state()["devices"][0]["idle_service"]["state"] == "running"


def test_back_to_back_leases_during_cooldown_do_not_thrash_service(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, start_delay=30.0)
    idle.reconcile()

    l1 = app.call("POST", "/api/leases", {"holder": "a", "purpose": "step 1", "device": "rtx5090"})
    app.call("POST", f"/api/leases/{l1['id']}/release", {})
    sys_.calls.clear()

    clock.t += 10.0
    idle.reconcile()
    l2 = app.call("POST", "/api/leases", {"holder": "a", "purpose": "step 2", "device": "rtx5090"})
    assert l2["state"] == "active"
    # Never started during the 10s gap, and never needed to stop again.
    assert not any(a in ("start", "stop") for a, _ in sys_.calls)


def test_shared_lease_stops_idle_service_and_waits_for_all_shared_leases_to_end(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, start_delay=10.0)
    idle.reconcile()
    sys_.calls.clear()

    # Even though local-model holds 28 GB of the 32 GB 5090, a 12 GB shared lease fits!
    a = app.call("POST", "/api/leases", {"holder": "a", "purpose": "eval", "device": "rtx5090", "shared": True, "mem_gb": 12})
    assert a["state"] == "active"
    assert a["device_processes"] == []
    assert sys_.units["local-model.service"] == "inactive"

    sys_.calls.clear()
    b = app.call("POST", "/api/leases", {"holder": "b", "purpose": "embed", "device": "rtx5090", "shared": True, "mem_gb": 8})
    assert b["state"] == "active"
    assert sys_.calls == []  # already stopped

    # Releasing one of two shared leases keeps local-model stopped.
    app.call("POST", f"/api/leases/{a['id']}/release", {})
    clock.t += 20.0
    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"

    # Releasing the last shared lease restarts local-model after cooldown.
    app.call("POST", f"/api/leases/{b['id']}/release", {})
    clock.t += 11.0
    idle.reconcile()
    assert sys_.units["local-model.service"] == "active"


def test_fresh_boot_starts_inactive_service_when_online_and_idle(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(
        tmp_path, units={"local-model.service": "inactive", "comfyui.service": "inactive"}, start_delay=30.0
    )
    # On initial startup (never leased yet), no cooldown wait is needed.
    idle.reconcile()
    assert sys_.units["local-model.service"] == "active"
    assert sys_.units["comfyui.service"] == "active"


def test_foreign_unleased_process_pauses_idle_service_start(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(
        tmp_path, units={"local-model.service": "inactive", "comfyui.service": "active"}, start_delay=10.0
    )
    sys_.foreign_on_5090 = True
    monitor.poll(cfg.hosts[0])
    app.sync()

    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"
    state = app.state()
    d5090 = state["devices"][0]
    assert d5090["status"] == "unleased"
    assert "paused, unleased GPU use" in describe_state(state)

    # Once the foreign process finishes, cooldown runs and then local-model starts.
    sys_.foreign_on_5090 = False
    monitor.poll(cfg.hosts[0])
    app.sync()
    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"  # cooling down
    clock.t += 11.0
    idle.reconcile()
    assert sys_.units["local-model.service"] == "active"


def test_expired_lease_triggers_idle_service_restart(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, start_delay=10.0)
    idle.reconcile()

    app.call("POST", "/api/leases", {"holder": "dead", "purpose": "x", "device": "rtx5090", "ttl_minutes": 5})
    assert sys_.units["local-model.service"] == "inactive"

    clock.t += 5 * 60 + 1
    monitor.poll(cfg.hosts[0])
    app.sync()  # expires the lease and notifies IdleManager
    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"  # in cooldown

    clock.t += 11.0
    monitor.poll(cfg.hosts[0])
    idle.reconcile()
    assert sys_.units["local-model.service"] == "active"


def test_offline_device_does_not_start_idle_service(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(
        tmp_path, units={"local-model.service": "inactive", "comfyui.service": "inactive"}, start_delay=0.0
    )
    # Advance past host_online freshness window without polling.
    clock.t += 120.0
    idle.reconcile()
    assert sys_.units["local-model.service"] == "inactive"
    assert sys_.units["comfyui.service"] == "inactive"


def test_skipped_or_failed_start_backs_off_instead_of_looping(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(
        tmp_path, units={"local-model.service": "inactive", "comfyui.service": "active"}, start_delay=0.0
    )
    sys_.skip_start.add("local-model.service")

    # First reconcile starts it; next sees it still inactive (ExecCondition skip) and backs off 30s.
    idle.reconcile()
    assert sys_.calls.count(("start", "local-model.service")) == 1
    clock.t += 2.0
    idle.reconcile()
    st = app.state()["devices"][0]["idle_service"]
    assert st["error"] and "retrying in 30s" in st["error"]

    # During backoff, no additional starts are attempted.
    clock.t += 20.0
    idle.reconcile()
    assert sys_.calls.count(("start", "local-model.service")) == 1

    # After 30s backoff, it tries again (and this time succeeds once skip_start is cleared).
    sys_.skip_start.clear()
    clock.t += 15.0
    idle.reconcile()
    assert sys_.calls.count(("start", "local-model.service")) == 2
    assert sys_.units["local-model.service"] == "active"


def test_stop_failure_reports_warning_and_prevents_shared_overcommit(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, stop_timeout=1.0)
    sys_.fail_stop.add("local-model.service")
    idle.reconcile()

    lease = app.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "rtx5090", "shared": True, "mem_gb": 8})
    assert lease["state"] == "active"
    assert "Access denied" in lease["idle_service_error"]
    assert "Warning: could not stop idle service" in describe_lease(lease)
    assert [p["label"] for p in lease["device_processes"]] == ["docker:local-model"]

    # Because local-model is still holding 28 GB while a lease is active, a second
    # shared lease must wait instead of overcommitting the card.
    b = app.call("POST", "/api/leases", {"holder": "b", "purpose": "y", "device": "rtx5090", "shared": True, "mem_gb": 8})
    assert b["state"] == "waiting"

    # Renewing during the stop-error cooldown doesn't hammer systemctl stop.
    sys_.calls.clear()
    app.call("POST", f"/api/leases/{lease['id']}/renew", {})
    assert not any(a == "stop" for a, _ in sys_.calls)


def test_idle_service_over_http_and_mcp(tmp_path):
    clock, sys_, cfg, store, monitor, idle, app = make_env(tmp_path, start_delay=0.0)
    idle.reconcile()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        c = Client(url)
        state = c.call("GET", "/api/state")
        assert state["devices"][0]["idle_service"]["state"] == "running"
        lease = c.call("POST", "/api/leases", {"holder": "http", "purpose": "bench", "device": "rtx5090"})
        assert lease["state"] == "active" and lease["device_processes"] == []
        assert sys_.units["local-model.service"] == "inactive"
        c.call("POST", f"/api/leases/{lease['id']}/release", {})
        idle.reconcile()
        assert sys_.units["local-model.service"] == "active"
    finally:
        srv.shutdown()
        srv.server_close()
