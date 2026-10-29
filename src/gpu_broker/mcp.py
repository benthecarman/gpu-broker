"""A small MCP server: JSON-RPC over stdio or over HTTP (POST /mcp).

Tool calls go through ``call(method, path, body)``, the same API the CLI
uses, so the daemon serves them in process and the stdio server forwards
them over HTTP.
"""

from __future__ import annotations

import json
import sys
import time

from . import __version__
from .store import BrokerError

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

INSTRUCTIONS = """\
gpu-broker hands out exclusive leases on Ben's GPUs (RTX 5090 and RTX 5060 Ti \
on ben-ai-server, and the two DGX Sparks).

Before you run GPU work: call list_gpus, then request_gpu with your agent or \
session name as `holder`, what you are doing as `purpose`, and an ETA. If no \
device is free you are queued; call renew_gpu_lease with the id to keep your \
place and to see if it was granted. Once granted, pin your job to the device \
with CUDA_VISIBLE_DEVICES=<gpu_uuid> on its host.

Leases and queue places expire when not renewed within their TTL (30 minutes \
by default), so renew while you work, and call release_gpu as soon as you are \
done. A lease is a promise between agents: the broker does not stop processes. \
If the device already has unleased processes on it (for example a vLLM \
service), they are listed; do not stop anything you did not start unless \
your instructions allow it."""

_LEASE_ID = {"type": "string", "description": "Lease or request id, like L-1a2b3c4d."}
_ETA = {
    "type": "number",
    "description": "Expected minutes until you are done (from grant, or from now when renewing).",
}
_TTL = {
    "type": "number",
    "description": "Minutes this lease survives without a renewal. Default 30, max 1440.",
}

TOOLS = [
    {
        "name": "list_gpus",
        "description": "List every GPU with live utilization, memory, processes, its current "
        "lease (holder, purpose, ETA), unleased usage, and the queue.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "request_gpu",
        "description": "Lease a GPU, or join the queue if none that matches is free. Returns "
        "the lease with state 'active' (granted: see device, host, gpu_uuid) or 'waiting' "
        "(see queue_position). Keep the id; renew it before ttl_minutes pass.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "holder": {"type": "string", "description": "Your agent or session name."},
                "purpose": {"type": "string", "description": "What the GPU is for, in a few words."},
                "device": {
                    "type": "string",
                    "description": "'any' (default), a device id (see list_gpus), a host name or "
                    "tag such as 'spark', or a comma-separated list of these.",
                },
                "min_mem_gb": {
                    "type": "number",
                    "description": "Only devices with at least this much total memory.",
                },
                "eta_minutes": _ETA,
                "ttl_minutes": _TTL,
                "queue": {
                    "type": "boolean",
                    "description": "Join the queue when nothing matching is free (default true). "
                    "With false, fail instead.",
                },
            },
            "required": ["holder", "purpose"],
        },
    },
    {
        "name": "renew_gpu_lease",
        "description": "Heartbeat for a lease or a queued request: resets its TTL and returns its "
        "current state, so it also tells you if a queued request was granted. Optionally "
        "updates the ETA, TTL, or purpose.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lease_id": _LEASE_ID,
                "eta_minutes": _ETA,
                "ttl_minutes": _TTL,
                "purpose": {"type": "string"},
            },
            "required": ["lease_id"],
        },
    },
    {
        "name": "release_gpu",
        "description": "Release a lease, or leave the queue. Do this as soon as the GPU work ends.",
        "inputSchema": {
            "type": "object",
            "properties": {"lease_id": _LEASE_ID},
            "required": ["lease_id"],
        },
        "annotations": {"idempotentHint": True},
    },
]


def clock_time(ts: float | None) -> str:
    if not ts:
        return "?"
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")


def describe_lease(lease: dict) -> str:
    lid = lease["id"]
    if lease["state"] == "active":
        eta = f", ETA {clock_time(lease['eta'])}" if lease.get("eta") else ""
        pin = (
            f" Pin your job with CUDA_VISIBLE_DEVICES={lease['gpu_uuid']} on {lease.get('host')}."
            if lease.get("gpu_uuid")
            else ""
        )
        procs = lease.get("device_processes") or []
        running = ""
        if procs:
            items = ", ".join(
                f"{p['label']} (pid {p['pid']}"
                + (f", {p['mem_mb'] / 1024:.1f} GB" if p.get("mem_mb") is not None else "")
                + ")"
                for p in procs
            )
            running = f" Already running on it: {items}. These may not be yours."
        return (
            f"Lease {lid} is ACTIVE on {lease['device']}{eta}. Renew before "
            f"{clock_time(lease['expires_at'])} (TTL {lease['ttl_minutes']:g} min).{pin}{running}"
        )
    if lease["state"] == "waiting":
        return (
            f"Request {lid} is WAITING for {lease['device_selector']!r}, number "
            f"{lease['queue_position']} in line for those devices. Renew before {clock_time(lease['expires_at'])} "
            "to keep your place; the renewal shows when it is granted."
        )
    return f"{lid} is {lease['state'].upper()}: {lease.get('end_reason') or ''}".strip()


def describe_state(state: dict) -> str:
    lines = []
    for d in state["devices"]:
        mem = ""
        if d.get("mem_total_mb") and d.get("mem_used_mb") is not None:
            mem = f", mem {d['mem_used_mb'] / 1024:.1f}/{d['mem_total_mb'] / 1024:.1f} GB"
        util = f", util {d['util_pct']:g}%" if d.get("util_pct") is not None else ""
        procs = ", ".join(sorted({p["label"] for p in d["processes"]})) or "none"
        head = f"- {d['id']} ({d['name']}, {d['memory_gb']:g} GB, host {d['host']})"
        if d["status"] == "offline":
            body = f"OFFLINE ({d.get('error') or 'no data'})"
        elif d["lease"]:
            l = d["lease"]
            eta = f" ETA {clock_time(l['eta'])}" if l.get("eta") else ""
            body = f"LEASED by {l['holder']} ({l['purpose']}){eta}"
        else:
            body = "FREE" + (" but has UNLEASED processes" if d["unleased"] else "")
        lines.append(f"{head}: {body}{util}{mem}; processes: {procs}")
    if state["queue"]:
        lines.append("Queue:")
        for q in state["queue"]:
            lines.append(
                f"  {q['queue_position']}. {q['holder']} wants {q['device_selector']}"
                + (f" (>= {q['min_mem_gb']:g} GB)" if q["min_mem_gb"] else "")
                + f": {q['purpose']}"
            )
    else:
        lines.append("Queue: empty")
    return "\n".join(lines)


class McpHandler:
    def __init__(self, call):
        self.call = call

    def handle(self, msg) -> dict | list | None:
        if isinstance(msg, list):
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid = msg.get("id")
        method = msg["method"]
        params = msg.get("params") or {}
        if mid is None:  # a notification; nothing to answer
            return None
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "gpu-broker", "version": __version__},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self.call_tool(params.get("name"), params.get("arguments") or {})
            else:
                return _error(mid, -32601, f"method not found: {method}")
        except Exception as e:  # noqa: BLE001
            return _error(mid, -32603, f"internal error: {e}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def call_tool(self, name: str, args: dict) -> dict:
        try:
            if name == "list_gpus":
                state = self.call("GET", "/api/state", None)
                text = describe_state(state)
                data = {"devices": [_slim(d) for d in state["devices"]], "queue": state["queue"]}
            elif name == "request_gpu":
                lease = self.call("POST", "/api/leases", args)
                text, data = describe_lease(lease), lease
            elif name == "renew_gpu_lease":
                lid = _lease_id(args)
                body = {k: v for k, v in args.items() if k != "lease_id"}
                lease = self.call("POST", f"/api/leases/{lid}/renew", body)
                text, data = describe_lease(lease), lease
            elif name == "release_gpu":
                lease = self.call("POST", f"/api/leases/{_lease_id(args)}/release", {})
                text, data = describe_lease(lease), lease
            else:
                return _tool_error(f"unknown tool: {name}")
        except BrokerError as e:
            return _tool_error(e.message)
        return {"content": [{"type": "text", "text": f"{text}\n\n{json.dumps(data, indent=1)}"}]}


def _lease_id(args: dict) -> str:
    lid = str(args.get("lease_id") or "").strip()
    if not lid or "/" in lid:
        raise BrokerError(400, "lease_id is required")
    return lid


def _slim(d: dict) -> dict:
    keep = ("id", "name", "host", "uuid", "memory_gb", "tags", "status", "online", "util_pct",
            "mem_used_mb", "mem_total_mb", "lease", "unleased")
    out = {k: d.get(k) for k in keep}
    out["processes"] = [{k: p.get(k) for k in ("pid", "label", "user", "mem_mb")} for p in d["processes"]]
    return out


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve_stdio(call, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    handler = McpHandler(call)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = _error(None, -32700, "parse error")
        else:
            resp = handler.handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
