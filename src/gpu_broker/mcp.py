"""A small MCP server: JSON-RPC over stdio or over HTTP (POST /mcp).

Tool calls go through ``call(method, path, body)``, the same API the CLI
uses, so the daemon serves them in process and the stdio server forwards
them over HTTP.

The server is dual-era. A request whose ``_meta`` names a protocol version
is served as MCP 2026-07-28, which has no handshake. Anything else gets the
older protocol, which starts with ``initialize``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
import time

from . import __version__
from .store import ATTRIBUTION, BrokerError

MODERN_VERSIONS = ["2026-07-28"]
LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
SERVER_INFO = {"name": "gpu-broker", "version": __version__}
CACHE_TTL_MS = 3_600_000  # the tool list only changes with a new release

# Who is calling, as the MCP client's config says, for the lease's
# attribution. The Paseo plugin adds these headers to the gpu-broker MCP
# server it gives each agent; the stdio server reads Paseo's environment.
ATTRIBUTION_HEADERS = {
    "X-Paseo-Agent-Id": "paseo_agent_id",
    "X-Paseo-Workspace-Id": "paseo_workspace_id",
    "X-Paseo-Cwd": "cwd",
}
ATTRIBUTION_ENV = {
    "PASEO_AGENT_ID": "paseo_agent_id",
    "PASEO_WORKSPACE_ID": "paseo_workspace_id",
    "PASEO_AGENT_CWD": "cwd",
}

HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

INSTRUCTIONS = """\
gpu-broker hands out leases on shared NVIDIA GPUs across configured hosts.

Before you run GPU work: call list_gpus, then request_gpu with your agent or \
session name as `holder`, what you are doing as `purpose`, and an ETA. If no \
device is free you are queued; wait between renewals and call renew_gpu_lease \
with the id to keep your place and to see if it was granted (or run `gpu-broker \
wait <id>` if the CLI is installed). Once granted, pin your job to the device \
with CUDA_VISIBLE_DEVICES=<gpu_uuid> on its host.

When orchestrating multiple agents, subagents, or a swarm: do not restrict GPU \
access to a single worker, manually serialize workers, or take one lease on \
everyone's behalf. Have each worker that needs a GPU request and release its \
own lease through gpu-broker (or wrap commands with `gpu-broker run ... -- <cmd>`, \
which queues, renews, pins CUDA_VISIBLE_DEVICES, and releases automatically). \
The broker handles FIFO queueing across devices and packs small jobs with \
shared leases. The user can move a request to the front of the queue, so your \
place may drop; don't move one yourself (`gpu-broker bump`, `--front`) unless \
the user asks.

A lease is exclusive by default. For a small job (tests, embeddings, a small \
model) you may ask for a shared lease instead: pass shared=true and mem_gb, \
the most memory the job will use. Several shared leases fit on one GPU. Keep your job under mem_gb \
(the lease gives a mem_fraction for vLLM's --gpu-memory-utilization or \
torch.cuda.set_per_process_memory_fraction), since nothing stops one job from \
crowding out another. Don't use a shared lease for benchmarks or timing: the \
jobs on a GPU share its compute.

Leases and queue places expire when not renewed within their TTL (30 minutes \
by default), so renew while you work, and call release_gpu as soon as you are \
done. Some devices run an idle service (such as local-model or comfyui) when \
no lease is active; the broker stops it automatically when your lease is \
granted and starts it again once the device is idle, so do not stop or start \
it yourself. Otherwise a lease is a promise between agents: do not stop any \
other process you did not start unless your instructions allow it."""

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
        "description": "Always call this before using a GPU. List every GPU with live "
        "utilization, memory, processes, its current lease (holder, purpose, ETA), "
        "unleased usage, and the queue.",
        "inputSchema": {"type": "object", "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "request_gpu",
        "description": "Always call this before using a GPU. Lease a GPU, or join the FIFO queue "
        "if none that matches is free. When running multiple agents, subagents, or a swarm, "
        "let every worker request its own lease (or use shared=true) and let the broker order "
        "them instead of restricting GPU access to one worker or serializing manually. Returns "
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
                "shared": {
                    "type": "boolean",
                    "description": "Share the GPU with other jobs instead of taking all of it (default "
                    "false). Needs mem_gb. Not for benchmarks: shared jobs split the GPU's compute.",
                },
                "mem_gb": {
                    "type": "number",
                    "description": "With shared=true: the most GPU memory your job will use, in GB.",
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
        share = ""
        if lease.get("shared"):
            frac = lease.get("mem_fraction")
            caps = (
                f" (vLLM: --gpu-memory-utilization {frac:g}; PyTorch: "
                f"torch.cuda.set_per_process_memory_fraction({frac:g}))" if frac else ""
            )
            share = (
                f" It is SHARED: other jobs may run on this GPU. Keep yours under "
                f"{lease['mem_gb']:g} GB{caps}."
            )
        idle_err = (
            f" Warning: could not stop idle service ({lease['idle_service_error']})."
            if lease.get("idle_service_error")
            else ""
        )
        return (
            f"Lease {lid} is ACTIVE on {lease['device']}{eta}. Renew before "
            f"{clock_time(lease['expires_at'])} (TTL {lease['ttl_minutes']:g} min).{pin}{share}{idle_err}{running}"
        )
    if lease["state"] == "waiting":
        return (
            f"Request {lid} is WAITING for {lease['device_selector']!r}, number "
            f"{lease['queue_position']} in line for those devices. Wait before retrying "
            f"instead of tight-looping; renew before {clock_time(lease['expires_at'])} to "
            f"keep your place (or run `gpu-broker wait {lid}` if the CLI is installed). "
            "The renewal shows when it is granted."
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
        elif d.get("leases") and d["status"] == "shared":
            holders = "; ".join(
                f"{l['holder']} ({l['purpose']}, {l['mem_gb']:g} GB"
                + (f", ETA {clock_time(l['eta'])}" if l.get("eta") else "") + ")"
                for l in d["leases"]
            )
            room = d.get("shared_room_gb")
            body = f"SHARED by {holders}" + (f"; room for {room:g} GB more" if room is not None else "")
            if d.get("over_reserved_gb"):
                body += f"; WARNING: {d['over_reserved_gb']:g} GB more in use than the shared leases asked for"
        elif d["lease"]:
            l = d["lease"]
            eta = f" ETA {clock_time(l['eta'])}" if l.get("eta") else ""
            body = f"LEASED by {l['holder']} ({l['purpose']}){eta}"
        else:
            body = "FREE" + (" but has UNLEASED processes" if d["unleased"] else "")
            if d.get("shared_room_gb") is not None:
                body += f"; room for a {d['shared_room_gb']:g} GB shared lease"
        idle = _describe_idle(d)
        lines.append(f"{head}: {body}{util}{mem}{idle}; processes: {procs}")
    if state["queue"]:
        lines.append("Queue:")
        for q in state["queue"]:
            lines.append(
                f"  {q['queue_position']}. {q['holder']} wants {q['device_selector']}"
                + (f" (>= {q['min_mem_gb']:g} GB)" if q["min_mem_gb"] else "")
                + (f" (shared, {q['mem_gb']:g} GB)" if q.get("shared") else "")
                + f": {q['purpose']}"
            )
    else:
        lines.append("Queue: empty")
    return "\n".join(lines)


class McpError(Exception):
    def __init__(self, status: int, code: int, message: str, data=None):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data


def attribution_from_env(environ=None) -> dict:
    """Attribution for a caller started by a Paseo agent, from its environment."""
    environ = os.environ if environ is None else environ
    out = {field: environ[var].strip() for var, field in ATTRIBUTION_ENV.items() if environ.get(var, "").strip()}
    if out and "cwd" not in out:
        out["cwd"] = os.getcwd()
    return out


def attribution_from_headers(headers) -> dict:
    if headers is None:
        return {}
    out = {}
    for name, field in ATTRIBUTION_HEADERS.items():
        value = headers.get(name)
        value = _decode_header(value.strip()) if value else None
        if value:
            out[field] = value
    return out


class McpHandler:
    def __init__(self, call, attribution: dict | None = None):
        self.call = call
        # For stdio, where the whole process serves one caller.
        self.attribution = attribution or {}

    def handle(self, msg, headers=None) -> tuple[int, dict | list | None]:
        """Answer one JSON-RPC message, or a legacy batch.

        Returns the HTTP status and the response (None for a notification).
        ``headers`` are the HTTP request headers; stdio passes None.
        """
        if isinstance(msg, list):
            out = [r for r in (self.handle(m, headers)[1] for m in msg) if r is not None]
            return 200, out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return 200, _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid = msg.get("id")
        method = msg["method"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if mid is None:  # a notification; nothing to answer
            return 202, None
        meta = params.get("_meta")
        version = meta.get(META_VERSION) if isinstance(meta, dict) else None
        caller = {**self.attribution, **attribution_from_headers(headers)}
        try:
            if version is None or version in LEGACY_VERSIONS:
                result = self._legacy(method, params, caller)
            else:
                _check_modern(method, params, version, headers)
                result = self._modern(method, params, caller)
        except McpError as e:
            return e.status, _error(mid, e.code, e.message, e.data)
        except Exception as e:  # noqa: BLE001
            return 200, _error(mid, -32603, f"internal error: {e}")
        return 200, {"jsonrpc": "2.0", "id": mid, "result": result}

    def _legacy(self, method: str, params: dict, caller: dict) -> dict:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in LEGACY_VERSIONS else LEGACY_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self.call_tool(params.get("name"), params.get("arguments") or {}, caller)
        raise McpError(200, -32601, f"method not found: {method}")

    def _modern(self, method: str, params: dict, caller: dict) -> dict:
        if method == "server/discover":
            result = {
                "supportedVersions": SUPPORTED_VERSIONS,
                "capabilities": {"tools": {}},
                "instructions": INSTRUCTIONS,
                "ttlMs": CACHE_TTL_MS,
                "cacheScope": "public",
            }
        elif method == "tools/list":
            result = {"tools": TOOLS, "ttlMs": CACHE_TTL_MS, "cacheScope": "public"}
        elif method == "tools/call":
            result = self.call_tool(params.get("name"), params.get("arguments") or {}, caller)
        else:
            raise McpError(404, -32601, f"method not found: {method}")
        return {"resultType": "complete", **result, "_meta": {META_SERVER_INFO: SERVER_INFO}}

    def call_tool(self, name: str, args: dict, caller: dict | None = None) -> dict:
        # Attribution comes from the transport, not from what the model typed.
        args = {k: v for k, v in args.items() if k not in ATTRIBUTION}
        caller = caller or {}
        try:
            if name == "list_gpus":
                state = self.call("GET", "/api/state", None)
                text = describe_state(state)
                data = {"devices": [_slim(d) for d in state["devices"]], "queue": state["queue"]}
            elif name == "request_gpu":
                lease = self.call("POST", "/api/leases", {**args, **caller})
                text, data = describe_lease(lease), lease
            elif name == "renew_gpu_lease":
                lid = _lease_id(args)
                body = {**{k: v for k, v in args.items() if k != "lease_id"}, **caller}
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


def _check_modern(method: str, params: dict, version, headers) -> None:
    # Over HTTP the protocol version, method and tool name are repeated in
    # headers so proxies can route on them. They must agree with the body.
    if headers is not None:
        _expect_header(headers, "MCP-Protocol-Version", version)
        _expect_header(headers, "Mcp-Method", method)
        if method == "tools/call":
            _expect_header(headers, "Mcp-Name", params.get("name"))
    if version not in MODERN_VERSIONS:
        raise McpError(400, UNSUPPORTED_VERSION, "Unsupported protocol version",
                       {"supported": SUPPORTED_VERSIONS, "requested": version})


def _expect_header(headers, name: str, want) -> None:
    got = headers.get(name)
    if got is None:
        raise McpError(400, HEADER_MISMATCH, f"Header mismatch: {name} header is missing")
    if name == "Mcp-Name":
        got = _decode_header(got)
    if got != want:
        raise McpError(400, HEADER_MISMATCH,
                       f"Header mismatch: {name} header value {got!r} does not match body value {want!r}")


def _decode_header(value: str) -> str | None:
    # Names that aren't plain ASCII arrive as =?base64?...?=
    if not (value.startswith("=?base64?") and value.endswith("?=")) or len(value) < 11:
        return value
    try:
        return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def _lease_id(args: dict) -> str:
    lid = str(args.get("lease_id") or "").strip()
    if not lid or "/" in lid:
        raise BrokerError(400, "lease_id is required")
    return lid


def _describe_idle(d: dict) -> str:
    svc = d.get("idle_service")
    if not svc:
        return ""
    st = svc["state"]
    if st in ("running", "starting"):
        detail = f"{st}, stops on lease"
    elif st == "stopping":
        detail = "stopping"
    elif d.get("leases"):
        detail = f"{st} while leased"
    elif d.get("unleased"):
        detail = "paused, unleased GPU use"
    elif svc.get("start_in_s"):
        detail = f"{st}, starts in {int(round(svc['start_in_s']))}s"
    else:
        detail = st
    if svc.get("error"):
        detail += f" ({svc['error']})"
    return f"; idle service: {svc['unit']} ({detail})"


def _slim(d: dict) -> dict:
    keep = ("id", "name", "host", "uuid", "memory_gb", "tags", "status", "online", "util_pct",
            "mem_used_mb", "mem_total_mb", "leases", "unleased", "shared_room_gb", "over_reserved_gb",
            "idle_service")
    out = {k: d.get(k) for k in keep}
    out["processes"] = [{k: p.get(k) for k in ("pid", "label", "user", "mem_mb", "idle_service")} for p in d["processes"]]
    return out


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _error(mid, code: int, message: str, data=None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def serve_stdio(call, stdin=None, stdout=None, attribution: dict | None = None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    handler = McpHandler(call, attribution)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = _error(None, -32700, "parse error")
        else:
            _, resp = handler.handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
