"""The daemon: HTTP API, dashboard, and MCP endpoint on the tailnet address."""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config
from .idle import IdleManager
from .mcp import McpHandler
from .probe import Monitor
from .store import ATTRIBUTION, GRANT_SLACK_S, BrokerError, Store

log = logging.getLogger(__name__)

DASHBOARD = Path(__file__).with_name("dashboard.html")
FAVICON = Path(__file__).with_name("favicon.ico").read_bytes()
MAX_BODY = 64 * 1024
_LEASE_PATH = re.compile(r"^/api/leases/(L-[0-9a-f]+)(?:/(renew|release|bump))?$")
REQUEST_FIELDS = ("holder", "purpose", "device", "min_mem_gb", "eta_minutes", "ttl_minutes", "queue",
                  "shared", "mem_gb", *ATTRIBUTION)
RENEW_FIELDS = ("eta_minutes", "ttl_minutes", "purpose", *ATTRIBUTION)


class App:
    def __init__(self, cfg: Config, store: Store, monitor: Monitor, idle: IdleManager | None = None):
        self.cfg = cfg
        self.store = store
        self.monitor = monitor
        self.idle = idle if idle is not None else IdleManager(cfg, store, monitor)
        self.mcp = McpHandler(self.call)
        hostname = socket.gethostname().lower()
        self.allowed_hosts = {"localhost", "127.0.0.1", "::1", hostname}
        self.allowed_hosts.update(h.lower().rstrip(".") for h in cfg.allowed_hosts)
        self._stop = threading.Event()

    def sync(self) -> None:
        """Give the scheduler fresh device data, then grant/expire."""
        before = self.store.active_devices()
        self.store.set_devices(self.monitor.device_infos())
        self.store.tick()
        after = self.store.active_devices()
        for dev in before - after:
            self.idle.on_lease_ended(dev)
        if after - before:
            self.idle.notify()

    def start_scheduler(self, interval: float = 2.0) -> None:
        def loop():
            while not self._stop.is_set():
                try:
                    self.sync()
                except Exception:  # noqa: BLE001 - keep the loop alive
                    log.exception("scheduler tick failed")
                self._stop.wait(interval)

        threading.Thread(target=loop, name="scheduler", daemon=True).start()
        self.idle.start(interval=interval)

    def stop(self) -> None:
        self._stop.set()
        self.idle.stop()

    def state(self) -> dict:
        devices = self.monitor.devices()
        self.sync()
        snap = self.store.snapshot()
        loads = self.store.device_loads()
        by_device: dict[str, list] = {}
        for l in snap["active"]:
            by_device.setdefault(l["device"], []).append(l)
        infos = {d.id: d for d in self.store.devices.values()}
        for d in devices:
            leases = by_device.get(d["id"], [])
            d["leases"] = leases
            # The exclusive lease, or the first shared one.
            d["lease"] = leases[0] if leases else None
            foreign = [p for p in d["processes"] if not p.get("idle_service")]
            d["unleased"] = bool(foreign) and not leases
            idle_status = self.idle.status(d["id"], bool(leases), bool(foreign))
            if idle_status is not None:
                d["idle_service"] = idle_status
            d.update(loads.get(d["id"], {}))
            first_grant = min((l["granted_at"] for l in leases), default=None)
            for p in d["processes"]:
                # Something already running when the first lease was granted
                # is not a holder's, e.g. a vLLM service still holding memory.
                started = d["last_seen"] - p["elapsed_s"] if d["last_seen"] and p["elapsed_s"] is not None else None
                p["before_lease"] = bool(
                    first_grant and started is not None and started < first_grant - GRANT_SLACK_S
                )
            info = infos.get(d["id"])
            d["waiting"] = sum(
                1 for q in snap["queue"] if info and info.matches(q["device_selector"], q["min_mem_gb"])
            )
            if leases:
                d["status"] = "shared" if all(l["shared"] for l in leases) else "leased"
            elif not d["online"]:
                d["status"] = "offline"
            elif d["unleased"]:
                d["status"] = "unleased"
            else:
                d["status"] = "free"
        public_host = next(
            (h for h in self.cfg.allowed_hosts if h.lower().rstrip(".") not in {"localhost", "127.0.0.1", "::1"}),
            None,
        )
        return {
            "now": time.time(),
            "server": socket.gethostname(),
            "public_url": f"https://{public_host.rstrip('.')}" if public_host else None,
            "devices": devices,
            "queue": snap["queue"],
            "history": snap["history"],
        }

    def call(self, method: str, path: str, body: dict | None):
        """Route one API call. Raises BrokerError for client errors."""
        body = body or {}
        if not isinstance(body, dict):
            raise BrokerError(400, "body must be a JSON object")
        if method == "GET" and path == "/api/state":
            return self.state()
        if method == "GET" and path == "/api/devices":
            return self.state()["devices"]
        if path == "/api/leases":
            if method == "GET":
                return self.store.snapshot()
            if method == "POST":
                self.sync()
                args = _fields(body, REQUEST_FIELDS)
                for flag in ("queue", "shared"):
                    if flag in args:
                        args[flag] = _bool(args[flag])
                return self._after_active(self.store.request(**args), force_stop=True)
        m = _LEASE_PATH.match(path)
        if m:
            lid, action = m.groups()
            if method == "GET" and action is None:
                return self._after_active(self.store.get(lid), force_stop=False)
            if method == "POST" and action == "renew":
                return self._after_active(
                    self.store.renew(lid, **_fields(body, RENEW_FIELDS)), force_stop=False
                )
            if method == "POST" and action == "bump":
                self.sync()
                return self._after_active(self.store.bump(lid), force_stop=False)
            if method == "POST" and action == "release":
                lease = self.store.release(lid, reason=str(body.get("reason") or "released by holder")[:200])
                self.idle.on_lease_ended(lease.get("device"))
                return lease
        raise BrokerError(404, f"no route for {method} {path}")

    def _after_active(self, lease: dict, force_stop: bool) -> dict:
        if lease["state"] == "active":
            err = self.idle.ensure_stopped(lease["device"], force=force_stop)
            if err:
                lease["idle_service_error"] = err
        return self._with_processes(lease)

    def _with_processes(self, lease: dict) -> dict:
        """Tell an active holder what is already running on their device."""
        if lease["state"] == "active":
            dev = next((d for d in self.monitor.devices() if d["id"] == lease["device"]), None)
            lease["device_processes"] = [
                {k: p[k] for k in ("pid", "label", "user", "mem_mb", "elapsed_s")}
                for p in (dev["processes"] if dev else [])
            ]
        return lease


def _fields(body: dict, names) -> dict:
    # MCP clients often send null for optional arguments; null means "not given".
    return {k: body[k] for k in names if body.get(k) is not None}


def _bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() not in ("false", "0", "no", "")
    return bool(v)


class Handler(BaseHTTPRequestHandler):
    app: App  # set on the subclass made in make_server
    server_version = "gpu-broker"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self._known_host():
            return self._reject(421, "unknown Host header")
        if path in ("/", "/index.html"):
            return self._send(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")
        if path == "/favicon.ico":
            return self._send(200, FAVICON, "image/x-icon", cache="public, max-age=86400")
        if path == "/healthz":
            return self._json(200, {"ok": True})
        if path == "/mcp":
            return self._json(405, {"error": "use POST for MCP"}, extra={"Allow": "POST"})
        self._api("GET", path, None)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self._known_host():
            return self._reject(421, "unknown Host header")
        if not self._same_origin():
            return self._reject(403, "cross-origin requests are not allowed")
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._reject(415, "Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return self._reject(400, "bad Content-Length")
        if length > MAX_BODY:
            return self._reject(413, "body too large")
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return self._json(400, {"error": "body is not valid JSON"})
        if path == "/mcp":
            status, resp = self.app.mcp.handle(body, self.headers)
            if resp is None:
                return self._send(202, b"", None)
            return self._json(status, resp)
        self._api("POST", path, body)

    def do_DELETE(self):
        self._reject(405, "method not allowed")

    do_PUT = do_PATCH = do_DELETE

    def _reject(self, status, message):
        # The body was not read. Close the connection so the unread bytes
        # can't be parsed as a second request on the same keep-alive
        # connection, one that would skip these checks.
        self.close_connection = True
        self._json(status, {"error": message}, extra={"Connection": "close"})

    def _api(self, method, path, body):
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        try:
            return self._json(200, self.app.call(method, path, body))
        except BrokerError as e:
            return self._json(e.status, {"error": e.message})
        except Exception:  # noqa: BLE001
            log.exception("error handling %s %s", method, path)
            return self._json(500, {"error": "internal error"})

    def _known_host(self) -> bool:
        # A DNS-rebinding page reaches us under its own host name. Only answer
        # to the names and addresses the daemon is actually served under.
        host = self.headers.get("Host")
        if host is None:
            return True  # not a browser; browsers always send Host
        name = urlsplit("//" + host).hostname or ""
        return name.lower().rstrip(".") in self.app.allowed_hosts

    def _same_origin(self) -> bool:
        # Browsers send Origin on cross-site POSTs. Refusing those stops an
        # unrelated web page from making or releasing leases behind the user's back.
        # Compare against the allowlist rather than Host: behind Tailscale
        # serve the page's origin is the service name, not 127.0.0.1.
        origin = self.headers.get("Origin")
        if not origin:
            return True
        name = urlsplit(origin).hostname or ""
        return name.lower().rstrip(".") in self.app.allowed_hosts

    def _json(self, status, obj, extra=None):
        self._send(status, json.dumps(obj).encode(), "application/json", extra)

    def _send(self, status, data: bytes, ctype, extra=None, cache="no-store"):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class Server6(Server):
    address_family = socket.AF_INET6


def make_server(app: App, host: str, port: int) -> Server:
    handler = type("BoundHandler", (Handler,), {"app": app})
    cls = Server6 if ":" in host else Server
    app.allowed_hosts.add(host.lower())
    return cls((host, port), handler)


def tailscale_addresses() -> list[str]:
    out = subprocess.run(["tailscale", "ip"], capture_output=True, text=True, timeout=10)
    return [a.strip() for a in out.stdout.split() if a.strip()]


def tailscale_dns_name() -> str | None:
    """This machine's MagicDNS name, like gpu-server.example.ts.net."""
    try:
        out = subprocess.run(
            ["tailscale", "status", "--self", "--peers=false", "--json"],
            capture_output=True, text=True, timeout=10,
        )
        name = json.loads(out.stdout)["Self"]["DNSName"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    return name.rstrip(".").lower() or None


def resolve_bind(cfg: Config, wait: bool = True) -> list[str]:
    if cfg.bind != "tailscale":
        return [cfg.bind] if isinstance(cfg.bind, str) else list(cfg.bind)
    delay = 2.0
    while True:
        try:
            addrs = tailscale_addresses()
        except (OSError, subprocess.SubprocessError) as e:
            addrs, err = [], str(e)
        else:
            err = "tailscale ip returned no addresses"
        if addrs:
            return addrs
        if not wait:
            raise RuntimeError(err)
        log.warning("waiting for a Tailscale address: %s", err)
        time.sleep(delay)
        delay = min(delay * 2, 30)


def serve(cfg: Config) -> None:
    os.makedirs(cfg.state_dir, exist_ok=True)
    store = Store(
        str(Path(cfg.state_dir) / "broker.db"),
        default_ttl_s=cfg.default_ttl_minutes * 60,
        max_ttl_s=cfg.max_ttl_minutes * 60,
        headroom_gb=cfg.shared_headroom_gb,
    )
    monitor = Monitor(cfg)
    app = App(cfg, store, monitor)
    monitor.start()
    app.start_scheduler()
    servers = []
    addrs = resolve_bind(cfg)
    if cfg.bind == "tailscale":
        dns_name = tailscale_dns_name()
        if dns_name:
            app.allowed_hosts.update({dns_name, dns_name.split(".")[0]})
        else:
            log.warning("could not read the MagicDNS name; add it to [server] allowed_hosts")
    for addr in addrs:
        while True:
            try:
                servers.append(make_server(app, addr, cfg.port))
                break
            except OSError as e:
                log.warning("cannot bind %s:%s yet (%s); retrying", addr, cfg.port, e)
                time.sleep(5)
        host = f"[{addr}]" if ":" in addr else addr
        log.info("dashboard on http://%s:%s/ (MCP at /mcp)", host, cfg.port)
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    finally:
        monitor.stop()
        app.stop()
