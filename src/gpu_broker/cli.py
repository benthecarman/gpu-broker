"""Command line: run the daemon or the MCP server, or talk to the broker."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time

from . import config as config_mod
from . import setup as setup_mod
from .client import FALLBACK_URL, Client, default_url
from .mcp import attribution_from_env, clock_time, describe_lease, describe_state, serve_stdio
from .store import BrokerError

POLL_SECONDS = 5
TRANSIENT = (502, 503)


def default_holder() -> str:
    if os.environ.get("GPU_BROKER_HOLDER"):
        return os.environ["GPU_BROKER_HOLDER"]
    holder = f"{getpass.getuser()}@{socket.gethostname()}"
    agent = os.environ.get("PASEO_AGENT_ID")
    return f"{holder} (paseo {agent[:8]})" if agent else holder


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="gpu-broker", description=__doc__)
    p.add_argument("--url", help=f"broker URL (default: $GPU_BROKER_URL, [client] url in the config, or {FALLBACK_URL})")
    p.add_argument("--config", help="config file (default: ~/.config/gpu-broker/config.toml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the daemon (dashboard, API, MCP over HTTP)")
    s.add_argument("-v", "--verbose", action="store_true")

    s = sub.add_parser("init", help="auto-detect local/SSH GPUs and generate config.toml")
    s.add_argument("--ssh", action="append", metavar="[NAME=]USER@HOST",
                   help="also probe a remote host over SSH (repeatable)")
    s.add_argument("--no-local", action="store_true", help="skip probing this machine")
    s.add_argument("--bind", default="127.0.0.1", help="bind address or 'tailscale' (default: %(default)s)")
    s.add_argument("--port", type=int, default=config_mod.DEFAULT_PORT, help="listen port (default: %(default)s)")
    s.add_argument("--allowed-host", action="append", metavar="HOST",
                   help="extra allowed Host/Origin name, e.g. a Tailscale Serve hostname (repeatable)")
    s.add_argument("-o", "--output", help="output path (default: ~/.config/gpu-broker/config.toml)")
    s.add_argument("--print", dest="print_only", action="store_true", help="print config to stdout instead of writing")
    s.add_argument("--force", action="store_true", help="overwrite an existing config file")

    s = sub.add_parser("install-service", help="install and start a systemd user service for gpu-broker")
    s.add_argument("--print", dest="print_only", action="store_true", help="print the unit file without installing")
    s.add_argument("--no-start", action="store_true", help="write the unit file without running systemctl")

    sub.add_parser("doctor", help="check config, nvidia-smi, SSH hosts, and daemon reachability")

    sub.add_parser("mcp", help="run an MCP server on stdio that talks to the daemon")

    s = sub.add_parser("status", aliases=["ls"], help="show devices, leases and the queue")
    s.add_argument("--json", action="store_true")

    def lease_args(s, default_device="any"):
        s.add_argument("-p", "--purpose", required=True, help="what the GPU is for")
        s.add_argument("-d", "--device", default=default_device,
                       help="device id, host, tag, comma list, or 'any' (default: %(default)s)")
        s.add_argument("-m", "--min-mem", type=float, default=0, metavar="GB", help="minimum total memory")
        s.add_argument("-s", "--shared", type=float, metavar="GB",
                       help="share the GPU with other jobs; this one uses at most GB")
        s.add_argument("--eta", type=float, metavar="MIN", help="expected minutes of use")
        s.add_argument("--ttl", type=float, metavar="MIN", help="minutes the lease lives without renewal")
        s.add_argument("--front", action="store_true",
                       help="if it has to wait, go to the front of the queue")
        s.add_argument("--holder", default=default_holder(), help="who holds it (default: %(default)s)")

    s = sub.add_parser("request", help="lease a device, or join its queue")
    lease_args(s)
    s.add_argument("--no-queue", action="store_true", help="fail instead of queueing")
    s.add_argument("--wait", action="store_true", help="stay attached, renewing, until granted")
    s.add_argument("--timeout", type=float, metavar="MIN", help="with --wait: give up after this long")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("wait", help="renew a queued request until it is granted")
    s.add_argument("id")
    s.add_argument("--timeout", type=float, metavar="MIN")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("renew", help="heartbeat a lease or request; optionally update ETA/TTL")
    s.add_argument("id")
    s.add_argument("--eta", type=float, metavar="MIN")
    s.add_argument("--ttl", type=float, metavar="MIN")
    s.add_argument("-p", "--purpose")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("release", help="release a lease or leave the queue")
    s.add_argument("id")

    s = sub.add_parser("bump", help="move a waiting request to the front of the queue")
    s.add_argument("id")

    s = sub.add_parser("show", help="show one lease or request")
    s.add_argument("id")

    s = sub.add_parser("run", help="lease a device on this host, run a command on it, then release")
    lease_args(s, default_device=socket.gethostname())
    s.add_argument("--timeout", type=float, metavar="MIN", help="give up waiting after this long")
    s.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args...]")

    args = p.parse_args(argv)

    if args.cmd == "serve":
        logging.basicConfig(
            level=logging.DEBUG if args.verbose else logging.INFO,
            format="%(levelname)s %(name)s: %(message)s",
        )
        from .server import serve

        serve(config_mod.load(args.config))
        return

    if args.cmd == "init":
        sys.exit(setup_mod.cmd_init(args))
    if args.cmd == "install-service":
        sys.exit(setup_mod.cmd_install_service(args))
    if args.cmd == "doctor":
        sys.exit(setup_mod.cmd_doctor(args))

    client = Client(args.url or default_url(args.config))
    if args.cmd == "mcp":
        serve_stdio(client.call, attribution=attribution_from_env())
        return
    # Treat SIGTERM and SIGHUP (systemd stop, `timeout`, a closed terminal)
    # like Ctrl-C, so the cleanup that cancels a queued request or releases
    # a lease runs for them too.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    try:
        sys.exit(COMMANDS[args.cmd](client, args) or 0)
    except BrokerError as e:
        print(f"gpu-broker: {e.message}", file=sys.stderr)
        sys.exit(2)


def cmd_status(client, args):
    state = client.call("GET", "/api/state")
    if args.json:
        print(json.dumps(state, indent=1))
    else:
        print(describe_state(state))


def _print_lease(lease, as_json):
    print(json.dumps(lease, indent=1) if as_json else describe_lease(lease))


def cmd_request(client, args):
    body = {
        "holder": args.holder,
        "purpose": args.purpose,
        "device": args.device,
        "min_mem_gb": args.min_mem,
        "shared": args.shared is not None,
        "mem_gb": args.shared,
        "eta_minutes": args.eta,
        "ttl_minutes": args.ttl,
        "queue": not args.no_queue,
        **attribution_from_env(),
    }
    lease = client.call("POST", "/api/leases", {k: v for k, v in body.items() if v is not None})
    if args.front and lease["state"] == "waiting":
        lease = _bump(client, lease["id"])
    if args.wait and lease["state"] == "waiting":
        if not args.json:
            print(describe_lease(lease), file=sys.stderr)
        lease = wait_for_grant(client, lease["id"], args.timeout)
    _print_lease(lease, args.json)
    return 0 if lease["state"] == "active" or (lease["state"] == "waiting" and not args.wait) else 3


def cmd_wait(client, args):
    lease = wait_for_grant(client, args.id, args.timeout)
    _print_lease(lease, args.json)
    return 0 if lease["state"] == "active" else 3


def wait_for_grant(client, lid, timeout_min=None) -> dict:
    """Heartbeat a request until it is granted, ends, or times out.

    Ctrl-C or the timeout cancels the request so it doesn't block others.
    """
    deadline = time.time() + timeout_min * 60 if timeout_min else None
    try:
        while True:
            try:
                lease = client.call("POST", f"/api/leases/{lid}/renew", {})
            except BrokerError as e:
                if e.status not in TRANSIENT:
                    raise
                # A daemon restart or network blip; the TTL covers the gap.
                print(f"gpu-broker: warning: {e.message}; retrying", file=sys.stderr)
                time.sleep(POLL_SECONDS)
                continue
            if lease["state"] != "waiting":
                return lease
            if deadline and time.time() > deadline:
                print("gpu-broker: timed out waiting; leaving the queue", file=sys.stderr)
                return client.call("POST", f"/api/leases/{lid}/release", {"reason": "gave up waiting"})
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        _release_quietly(client, lid, "interrupted while waiting")
        raise SystemExit(130) from None


def _release_quietly(client, lid, reason) -> dict | None:
    try:
        return client.call("POST", f"/api/leases/{lid}/release", {"reason": reason})
    except BrokerError as e:
        print(f"gpu-broker: warning: release of {lid} failed: {e.message}", file=sys.stderr)
        return None


def cmd_renew(client, args):
    body = {"eta_minutes": args.eta, "ttl_minutes": args.ttl, "purpose": args.purpose}
    lease = client.call("POST", f"/api/leases/{args.id}/renew", {k: v for k, v in body.items() if v is not None})
    _print_lease(lease, args.json)


def cmd_release(client, args):
    print(describe_lease(client.call("POST", f"/api/leases/{args.id}/release", {})))


def cmd_bump(client, args):
    print(describe_lease(_bump(client, args.id)))


def _bump(client, lid) -> dict:
    return client.call("POST", f"/api/leases/{lid}/bump", {})


def cmd_show(client, args):
    print(json.dumps(client.call("GET", f"/api/leases/{args.id}"), indent=1))


def cmd_run(client, args):
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("gpu-broker run: give a command after --", file=sys.stderr)
        return 2
    body = {
        "holder": args.holder,
        "purpose": args.purpose,
        "device": args.device,
        "min_mem_gb": args.min_mem,
        "shared": args.shared is not None,
        "mem_gb": args.shared,
        "eta_minutes": args.eta,
        "ttl_minutes": args.ttl,
        **attribution_from_env(),
    }
    lid = None
    stop = threading.Event()
    try:
        lease = client.call("POST", "/api/leases", {k: v for k, v in body.items() if v is not None})
        lid = lease["id"]
        if args.front and lease["state"] == "waiting":
            lease = _bump(client, lid)
        if lease["state"] == "waiting":
            print(describe_lease(lease), file=sys.stderr)
            lease = wait_for_grant(client, lid, args.timeout)
        if lease["state"] != "active":
            print(describe_lease(lease), file=sys.stderr)
            return 3
        env = dict(os.environ, GPU_BROKER_LEASE=lid)
        if lease.get("shared"):
            # For the command to cap itself, e.g. vLLM's --gpu-memory-utilization.
            env["GPU_BROKER_MEM_GB"] = f"{lease['mem_gb']:g}"
            if lease.get("mem_fraction"):
                env["GPU_BROKER_MEM_FRACTION"] = f"{lease['mem_fraction']:g}"
        if lease.get("host") == socket.gethostname() and lease.get("gpu_uuid"):
            env["CUDA_VISIBLE_DEVICES"] = lease["gpu_uuid"]
        else:
            print(f"gpu-broker: warning: {lease['device']} is on {lease.get('host')}, not this host; "
                  "CUDA_VISIBLE_DEVICES not set", file=sys.stderr)
        print(f"gpu-broker: {describe_lease(lease)}", file=sys.stderr)

        interval = max(10.0, lease["ttl_minutes"] * 60 / 3)

        def heartbeat():
            while not stop.wait(interval):
                try:
                    client.call("POST", f"/api/leases/{lid}/renew", {})
                except Exception as e:  # noqa: BLE001 - never let the heartbeat die
                    msg = getattr(e, "message", None) or repr(e)
                    print(f"gpu-broker: warning: renewing {lid} failed: {msg}", file=sys.stderr)

        threading.Thread(target=heartbeat, daemon=True).start()
        child = subprocess.Popen(command, env=env)
        # From here on, pass SIGTERM/SIGHUP to the child and release once it exits.
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda s, f: child.send_signal(s))
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                continue  # the child got the SIGINT too; wait for it to exit
    except KeyboardInterrupt:
        return 130
    finally:
        stop.set()
        if lid:
            done = _release_quietly(client, lid, "command finished")
            if done:
                print(f"gpu-broker: released {lid} at {clock_time(done.get('ended_at'))}", file=sys.stderr)


COMMANDS = {
    "status": cmd_status,
    "ls": cmd_status,
    "request": cmd_request,
    "wait": cmd_wait,
    "renew": cmd_renew,
    "release": cmd_release,
    "bump": cmd_bump,
    "show": cmd_show,
    "run": cmd_run,
}
