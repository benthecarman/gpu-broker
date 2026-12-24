import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from gpu_broker.client import Client
from gpu_broker.config import parse
from gpu_broker.probe import Monitor
from gpu_broker.server import App, make_server
from gpu_broker.store import BrokerError, Store

HOST = socket.gethostname()
SRC = str(Path(__file__).resolve().parents[1] / "src")

PROBE = """\
@@gpu
0, GPU-aaa, NVIDIA GeForce RTX 5090, 32607, 30634, 0, 41, 5.9
1, GPU-bbb, NVIDIA GeForce RTX 5060 Ti, 16311, 276, 0, 39, 5.5
@@gpu_rc 0
@@apps
GPU-aaa, 226840, VLLM::EngineCore, 30558
@@meminfo
MemTotal: 65291408 kB
MemAvailable: 38823384 kB
@@ps
 226840 root 83050 VLLM::EngineCore
@@proc
226840\t0::/system.slice/local-model.service\t
@@docker
@@end
"""

CFG = parse(
    {
        "server": {"bind": "127.0.0.1", "port": 0, "allowed_hosts": ["gpu-broker.example"]},
        "hosts": [{"name": HOST}],
        "devices": [
            {"id": "big", "host": HOST, "uuid": "GPU-aaa", "memory_gb": 32},
            {"id": "small", "host": HOST, "uuid": "GPU-bbb", "memory_gb": 16},
        ],
    }
)


@pytest.fixture
def server(tmp_path):
    store = Store(str(tmp_path / "b.db"), default_ttl_s=600, max_ttl_s=3600)
    monitor = Monitor(CFG, runner=lambda host: PROBE)
    monitor.poll(CFG.hosts[0])
    app = App(CFG, store, monitor)
    app.sync()
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield url
    srv.shutdown()
    srv.server_close()


def raw(url, method, path, body=None, headers=None):
    host = url.removeprefix("http://")
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def cli(url, *args, env_extra=None, **kw):
    # Tests may run inside a Paseo agent; don't let its identity leak in.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}
    env.update(PYTHONPATH=SRC, GPU_BROKER_HOLDER="cli-test", **(env_extra or {}))
    return subprocess.run(
        [sys.executable, "-m", "gpu_broker", "--url", url, *args],
        capture_output=True, text=True, env=env, timeout=60, **kw,
    )


def test_dashboard_and_health(server):
    status, body = raw(server, "GET", "/")
    assert status == 200 and b"GPU broker" in body
    status, body = raw(server, "GET", "/healthz")
    assert json.loads(body) == {"ok": True}
    status, body = raw(server, "GET", "/favicon.ico")
    assert status == 200 and body.startswith(b"\x00\x00\x01\x00")


def test_state_reports_unleased_usage(server):
    state = Client(server).call("GET", "/api/state")
    devs = {d["id"]: d for d in state["devices"]}
    assert devs["big"]["status"] == "unleased"
    assert devs["big"]["processes"][0]["label"] == "local-model.service"
    assert devs["small"]["status"] == "free"


def test_processes_already_on_a_leased_device_are_reported(server):
    c = Client(server)
    lease = c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "big"})
    assert [p["label"] for p in lease["device_processes"]] == ["local-model.service"]
    big = next(d for d in c.call("GET", "/api/state")["devices"] if d["id"] == "big")
    assert big["status"] == "leased" and big["processes"][0]["before_lease"] is True
    free = c.call("POST", "/api/leases", {"holder": "b", "purpose": "x", "device": "small"})
    assert free["device_processes"] == []


def test_lease_flow_over_http(server):
    c = Client(server)
    lease = c.call("POST", "/api/leases", {"holder": "a", "purpose": "train", "device": "small", "eta_minutes": 10})
    assert lease["state"] == "active" and lease["gpu_uuid"] == "GPU-bbb"
    w = c.call("POST", "/api/leases", {"holder": "b", "purpose": "eval", "device": "small"})
    assert w["state"] == "waiting"
    state = c.call("GET", "/api/state")
    small = next(d for d in state["devices"] if d["id"] == "small")
    assert small["status"] == "leased" and small["lease"]["holder"] == "a" and small["waiting"] == 1
    assert c.call("POST", f"/api/leases/{lease['id']}/renew", {"eta_minutes": 5})["state"] == "active"
    c.call("POST", f"/api/leases/{lease['id']}/release", {})
    assert c.call("GET", f"/api/leases/{w['id']}")["state"] == "active"
    with pytest.raises(BrokerError) as e:
        c.call("POST", "/api/leases", {"holder": "c", "purpose": "x", "device": "small", "queue": False})
    assert e.value.status == 409


def test_errors(server):
    c = Client(server)
    with pytest.raises(BrokerError) as e:
        c.call("GET", "/api/leases/L-deadbeef")
    assert e.value.status == 404
    with pytest.raises(BrokerError) as e:
        c.call("POST", "/api/leases", {"purpose": "x"})
    assert e.value.status == 400 and "holder" in e.value.message
    status, _ = raw(server, "POST", "/api/leases", b"{not json", {"Content-Type": "application/json"})
    assert status == 400


def test_cross_origin_and_non_json_posts_are_refused(server):
    body = json.dumps({"holder": "evil", "purpose": "x"}).encode()
    status, _ = raw(server, "POST", "/api/leases", body,
                    {"Content-Type": "application/json", "Origin": "https://evil.example"})
    assert status == 403
    status, _ = raw(server, "POST", "/api/leases", body, {"Content-Type": "text/plain"})
    assert status == 415
    host = server.removeprefix("http://")
    status, _ = raw(server, "POST", "/api/leases", body,
                    {"Content-Type": "application/json", "Origin": f"http://{host}", "Host": host})
    assert status == 200
    # Behind Tailscale serve: the page is the service name, the Host may be 127.0.0.1.
    status, _ = raw(server, "POST", "/api/leases", body,
                    {"Content-Type": "application/json", "Origin": "https://gpu-broker.example", "Host": host})
    assert status == 200
    status, _ = raw(server, "GET", "/api/state", None, {"Host": "gpu-broker.example"})
    assert status == 200
    status, _ = raw(server, "POST", "/api/leases", body,
                    {"Content-Type": "application/json", "Origin": "null"})
    assert status == 403


def mcp_post(url, msg):
    status, body = raw(url, "POST", "/mcp", json.dumps(msg).encode(),
                       {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    return status, (json.loads(body) if body else None)


def test_mcp_over_http(server):
    status, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "t", "version": "0"}}})
    assert status == 200
    assert resp["result"]["protocolVersion"] == "2025-06-18"
    assert resp["result"]["serverInfo"]["name"] == "gpu-broker"
    status, resp = mcp_post(server, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202 and resp is None
    _, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert names == {"list_gpus", "request_gpu", "renew_gpu_lease", "release_gpu"}

    def tool(i, name, args):
        _, r = mcp_post(server, {"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}})
        return r["result"]

    r = tool(3, "request_gpu", {"holder": "mcp-agent", "purpose": "finetune", "device": "small", "eta_minutes": 30})
    assert not r.get("isError")
    text = r["content"][0]["text"]
    assert "ACTIVE on small" in text and "CUDA_VISIBLE_DEVICES=GPU-bbb" in text
    lid = text.split()[1]
    r = tool(4, "list_gpus", {})
    assert "LEASED by mcp-agent" in r["content"][0]["text"]
    assert "UNLEASED" in r["content"][0]["text"]
    r = tool(5, "renew_gpu_lease", {"lease_id": lid, "eta_minutes": 5})
    assert "ACTIVE" in r["content"][0]["text"]
    r = tool(6, "release_gpu", {"lease_id": lid})
    assert "RELEASED" in r["content"][0]["text"]
    r = tool(7, "renew_gpu_lease", {"lease_id": lid})
    assert r["isError"] and "released" in r["content"][0]["text"]
    r = tool(8, "request_gpu", {"holder": "x", "purpose": "y", "device": "nope"})
    assert r["isError"]
    _, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 9, "method": "bogus"})
    assert resp["error"]["code"] == -32601


MODERN = "2026-07-28"


def modern_post(url, mid, method, params=None, headers=None, version=MODERN):
    params = dict(params or {})
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                       "io.modelcontextprotocol/clientCapabilities": {},
                       "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"}}
    hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": version, "Mcp-Method": method}
    if method == "tools/call":
        hdrs["Mcp-Name"] = params["name"]
    hdrs.update(headers or {})
    msg = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}
    status, body = raw(url, "POST", "/mcp", json.dumps(msg).encode(),
                       {k: v for k, v in hdrs.items() if v is not None})
    return status, json.loads(body)


def test_modern_mcp_over_http(server):
    status, resp = modern_post(server, 1, "server/discover")
    assert status == 200
    r = resp["result"]
    assert r["resultType"] == "complete"
    assert r["supportedVersions"][0] == MODERN and "2025-06-18" in r["supportedVersions"]
    assert "tools" in r["capabilities"] and r["instructions"]
    assert r["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "gpu-broker"
    assert r["cacheScope"] == "public" and r["ttlMs"] > 0

    status, resp = modern_post(server, 2, "tools/list")
    r = resp["result"]
    assert status == 200 and r["resultType"] == "complete" and "ttlMs" in r and "cacheScope" in r
    assert [t["name"] for t in r["tools"]] == ["list_gpus", "request_gpu", "renew_gpu_lease", "release_gpu"]

    status, resp = modern_post(server, 3, "tools/call", {"name": "request_gpu", "arguments": {
        "holder": "modern", "purpose": "p", "device": "big"}})
    r = resp["result"]
    assert status == 200 and r["resultType"] == "complete" and not r.get("isError")
    assert "ACTIVE on big" in r["content"][0]["text"]

    # ping and initialize belong to the old protocol.
    status, resp = modern_post(server, 4, "ping")
    assert status == 404 and resp["error"]["code"] == -32601


def test_modern_mcp_headers_must_match_body(server):
    cases = [
        {"MCP-Protocol-Version": None},
        {"MCP-Protocol-Version": "2025-11-25"},
        {"Mcp-Method": None},
        {"Mcp-Method": "tools/list"},
        {"Mcp-Name": None},
        {"Mcp-Name": "release_gpu"},
        {"Mcp-Name": "=?base64?!!!?="},
    ]
    for hdrs in cases:
        status, resp = modern_post(server, 1, "tools/call", {"name": "list_gpus", "arguments": {}}, hdrs)
        assert (status, resp["error"]["code"]) == (400, -32020), hdrs
    # A name sent in the base64 form is decoded before the comparison.
    status, resp = modern_post(server, 2, "tools/call", {"name": "list_gpus", "arguments": {}},
                               {"Mcp-Name": "=?base64?bGlzdF9ncHVz?="})
    assert status == 200 and resp["result"]["resultType"] == "complete"


def test_modern_mcp_rejects_unknown_version(server):
    status, resp = modern_post(server, 1, "tools/list", version="2099-01-01")
    assert status == 400
    err = resp["error"]
    assert err["code"] == -32022
    assert err["data"]["requested"] == "2099-01-01" and MODERN in err["data"]["supported"]


def test_mcp_over_stdio(server):
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "request_gpu", "arguments": {"holder": "stdio", "purpose": "p", "device": "big"}}},
    ]
    proc = cli(server, "mcp", input="".join(json.dumps(m) + "\n" for m in msgs))
    lines = [json.loads(l) for l in proc.stdout.splitlines()]
    assert [l["id"] for l in lines] == [1, 2]
    assert "ACTIVE on big" in lines[1]["result"]["content"][0]["text"]


def test_modern_mcp_over_stdio(server):
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN}
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"_meta": meta, "name": "list_gpus", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list",
         "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}}},
    ]
    proc = cli(server, "mcp", input="".join(json.dumps(m) + "\n" for m in msgs))
    lines = [json.loads(l) for l in proc.stdout.splitlines()]
    assert lines[0]["result"]["supportedVersions"][0] == MODERN
    assert lines[1]["result"]["resultType"] == "complete"
    assert lines[2]["error"]["code"] == -32022


def test_stdio_mcp_reports_unreachable_daemon():
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_gpus", "arguments": {}}}
    proc = cli("http://127.0.0.1:9", "mcp", input=json.dumps(msg) + "\n")
    result = json.loads(proc.stdout)["result"]
    assert result["isError"] and "cannot reach gpu-broker" in result["content"][0]["text"]


def test_cli_request_status_release(server):
    p = cli(server, "request", "-d", "small", "-p", "cli job", "--eta", "20", "--json")
    assert p.returncode == 0, p.stderr
    lease = json.loads(p.stdout)
    assert lease["holder"] == "cli-test" and lease["state"] == "active"
    p = cli(server, "status")
    assert "LEASED by cli-test" in p.stdout
    p = cli(server, "release", lease["id"])
    assert "RELEASED" in p.stdout
    p = cli(server, "renew", lease["id"])
    assert p.returncode == 2 and "released" in p.stderr


def test_cli_run_pins_device_and_releases(server):
    code = "import os; print('DEV=' + os.environ['CUDA_VISIBLE_DEVICES']); raise SystemExit(7)"
    p = cli(server, "run", "-d", "small", "-p", "run test", "--", sys.executable, "-c", code)
    assert p.returncode == 7, p.stderr
    assert "DEV=GPU-bbb" in p.stdout
    assert "released" in p.stderr
    state = Client(server).call("GET", "/api/state")
    assert next(d for d in state["devices"] if d["id"] == "small")["status"] == "free"
    assert state["history"][0]["end_reason"] == "command finished"


def test_cli_wait_gets_device_when_released(server):
    c = Client(server)
    first = c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "big"})
    threading.Timer(1.0, lambda: c.call("POST", f"/api/leases/{first['id']}/release", {})).start()
    start = time.time()
    p = cli(server, "request", "-d", "big", "-p", "waits", "--wait", "--json")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["state"] == "active"
    assert time.time() - start < 30


def test_bump_over_http_and_cli(server):
    c = Client(server)
    first = c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "small"})
    b = c.call("POST", "/api/leases", {"holder": "b", "purpose": "x", "device": "small"})
    d = c.call("POST", "/api/leases", {"holder": "d", "purpose": "x", "device": "small"})
    assert c.call("POST", f"/api/leases/{d['id']}/bump", {})["queue_position"] == 1
    assert [q["holder"] for q in c.call("GET", "/api/state")["queue"]] == ["d", "b"]
    p = cli(server, "bump", b["id"])
    assert p.returncode == 0 and "number 1 in line" in p.stdout, p.stderr
    p = cli(server, "request", "-d", "small", "-p", "urgent", "--front", "--json")
    urgent = json.loads(p.stdout)
    assert urgent["queue_position"] == 1
    c.call("POST", f"/api/leases/{first['id']}/release", {})
    assert c.call("GET", f"/api/leases/{urgent['id']}")["state"] == "active"
    assert [q["holder"] for q in c.call("GET", "/api/state")["queue"]] == ["b", "d"]


def test_cli_wait_timeout_leaves_queue(server):
    c = Client(server)
    c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "big"})
    p = cli(server, "request", "-d", "big", "-p", "waits", "--wait", "--timeout", "0.01", "--json")
    assert p.returncode == 3
    assert json.loads(p.stdout)["state"] == "cancelled"
    assert c.call("GET", "/api/state")["queue"] == []


def send_raw(url, data: bytes, wait=1.0) -> bytes:
    host, port = url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(data)
        s.settimeout(wait)
        out = b""
        try:
            while chunk := s.recv(65536):
                out += chunk
        except TimeoutError:
            pass
    return out


def post_bytes(host, path, body: bytes, extra="") -> bytes:
    return (
        f"POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n{extra}\r\n"
    ).encode() + body


def test_rejected_post_body_is_not_run_as_a_second_request(server):
    c = Client(server)
    victim = c.call("POST", "/api/leases", {"holder": "victim", "purpose": "x", "device": "small"})
    host = server.removeprefix("http://")
    inner = post_bytes(host, f"/api/leases/{victim['id']}/release", b"{}")
    outer = post_bytes(host, "/api/leases", inner, extra="Origin: https://evil.example\r\n")
    out = send_raw(server, outer)
    assert out.startswith(b"HTTP/1.1 403")
    assert b"HTTP/1.1 200" not in out
    assert c.call("GET", f"/api/leases/{victim['id']}")["state"] == "active"


def test_unknown_host_header_is_refused(server):
    port = server.rsplit(":", 1)[1]
    body = json.dumps({"holder": "evil", "purpose": "x"}).encode()
    status, _ = raw(server, "POST", "/api/leases", body,
                    {"Content-Type": "application/json", "Host": f"evil.example:{port}",
                     "Origin": f"http://evil.example:{port}"})
    assert status == 421
    status, _ = raw(server, "GET", "/api/state", None, {"Host": f"evil.example:{port}"})
    assert status == 421
    status, _ = raw(server, "GET", "/api/state", None, {"Host": f"localhost:{port}"})
    assert status == 200


@pytest.mark.parametrize("length", ["-1", "abc"])
def test_bad_content_length_gets_400(server, length):
    host = server.removeprefix("http://")
    req = (f"POST /api/leases HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
           f"Content-Length: {length}\r\n\r\n").encode()
    assert send_raw(server, req).startswith(b"HTTP/1.1 400")


def test_null_optional_fields_mean_not_given(server):
    c = Client(server)
    c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "small"})
    w = c.call("POST", "/api/leases", {"holder": "b", "purpose": "y", "device": "small", "queue": None,
                                       "eta_minutes": None, "ttl_minutes": None, "min_mem_gb": None})
    assert w["state"] == "waiting"
    assert c.call("POST", f"/api/leases/{w['id']}/renew", {"eta_minutes": None, "purpose": None})["purpose"] == "y"


def test_cli_run_sigterm_while_queued_leaves_the_queue(server):
    import signal

    c = Client(server)
    c.call("POST", "/api/leases", {"holder": "a", "purpose": "x", "device": "small"})
    env = dict(os.environ, PYTHONPATH=SRC, GPU_BROKER_HOLDER="sigterm-test")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gpu_broker", "--url", server, "run", "-d", "small", "-p", "t", "--", "true"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for _ in range(100):
        if c.call("GET", "/api/state")["queue"]:
            break
        time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("run never queued")
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) != 0
    state = c.call("GET", "/api/state")
    assert state["queue"] == []
    assert state["history"][0]["holder"] == "sigterm-test"
    assert state["history"][0]["state"] == "cancelled"


def test_shared_leases_over_http_and_mcp(server):
    c = Client(server)
    a = c.call("POST", "/api/leases", {"holder": "a", "purpose": "tests", "device": "small", "shared": True, "mem_gb": 4})
    assert a["state"] == "active" and a["shared"] is True
    _, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "request_gpu",
        "arguments": {"holder": "b", "purpose": "embeddings", "device": "small", "mem_gb": 4, "shared": True}}})
    text = resp["result"]["content"][0]["text"]
    assert "ACTIVE on small" in text and "SHARED" in text and "--gpu-memory-utilization 0.25" in text
    state = c.call("GET", "/api/state")
    small = next(d for d in state["devices"] if d["id"] == "small")
    assert small["status"] == "shared"
    assert [l["holder"] for l in small["leases"]] == ["a", "b"]
    # 16 - 2 headroom - 0.27 in use - 8 reserved.
    assert small["shared_room_gb"] == pytest.approx(5.7, abs=0.1)
    # vLLM holds 30 GB of the 32 GB card, so a shared lease must wait,
    # while an exclusive one still gets it.
    big = c.call("POST", "/api/leases", {"holder": "c", "purpose": "p", "device": "big", "shared": True, "mem_gb": 4})
    assert big["state"] == "waiting"
    _, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": "list_gpus", "arguments": {}}})
    text = resp["result"]["content"][0]["text"]
    assert "SHARED by a (tests, 4 GB); b (embeddings, 4 GB)" in text
    assert "(shared, 4 GB)" in text


def test_cli_run_shared_sets_memory_budget(server):
    code = "import os; print('MEM=' + os.environ['GPU_BROKER_MEM_GB'], 'FRAC=' + os.environ['GPU_BROKER_MEM_FRACTION'])"
    p = cli(server, "run", "-d", "small", "-s", "4", "-p", "shared run", "--", sys.executable, "-c", code)
    assert p.returncode == 0, p.stderr
    assert "MEM=4 FRAC=0.25" in p.stdout
    assert "SHARED" in p.stderr


def lease_on(url, device):
    _, body = raw(url, "GET", "/api/state")
    dev = next(d for d in json.loads(body)["devices"] if d["id"] == device)
    return dev["lease"]


PASEO_HEADERS = {"X-Paseo-Agent-Id": "agent-123", "X-Paseo-Workspace-Id": "wks_abc",
                 # Paths that aren't ASCII arrive base64-encoded, like Mcp-Name.
                 "X-Paseo-Cwd": "=?base64?L2hvbWUvYS/DqXTDqQ==?="}


def test_mcp_headers_attribute_the_lease(server):
    # Legacy protocol, attributed by the headers the Paseo plugin adds.
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "request_gpu", "arguments": {"holder": "qwen4-study", "purpose": "vllm", "device": "small",
                                             # The model can't claim to be someone else.
                                             "paseo_agent_id": "spoofed"}}}
    status, body = raw(server, "POST", "/mcp", json.dumps(msg).encode(),
                       {"Content-Type": "application/json", **PASEO_HEADERS})
    assert status == 200 and not json.loads(body)["result"].get("isError")
    lease = lease_on(server, "small")
    assert lease["holder"] == "qwen4-study"
    assert (lease["paseo_agent_id"], lease["paseo_workspace_id"], lease["cwd"]) == ("agent-123", "wks_abc", "/home/a/été")

    # Modern protocol, same headers.
    status, resp = modern_post(server, 2, "tools/call", {"name": "request_gpu", "arguments": {
        "holder": "modern", "purpose": "p", "device": "big"}}, {"X-Paseo-Agent-Id": "agent-456"})
    assert status == 200 and not resp["result"].get("isError")
    assert lease_on(server, "big")["paseo_agent_id"] == "agent-456"


def test_leases_without_attribution_are_unchanged(server):
    _, resp = mcp_post(server, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "request_gpu", "arguments": {"holder": "plain", "purpose": "p", "device": "small"}}})
    assert not resp["result"].get("isError")
    lease = lease_on(server, "small")
    assert lease["holder"] == "plain"
    assert lease["paseo_agent_id"] is None and lease["paseo_workspace_id"] is None and lease["cwd"] is None


def test_stdio_mcp_and_cli_attribute_from_paseo_env(server):
    env = {"PASEO_AGENT_ID": "agent-789", "PASEO_WORKSPACE_ID": "wks_env", "PASEO_AGENT_CWD": "/work/tree"}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "request_gpu", "arguments": {"holder": "stdio", "purpose": "p", "device": "big"}}}
    proc = cli(server, "mcp", input=json.dumps(msg) + "\n", env_extra=env)
    assert "ACTIVE on big" in proc.stdout
    lease = lease_on(server, "big")
    assert (lease["paseo_agent_id"], lease["paseo_workspace_id"], lease["cwd"]) == ("agent-789", "wks_env", "/work/tree")

    proc = cli(server, "request", "-p", "cli", "-d", "small", "--json", env_extra={"PASEO_AGENT_ID": "agent-cli"},
               cwd="/")
    lease = json.loads(proc.stdout)
    assert lease["paseo_agent_id"] == "agent-cli" and lease["cwd"] == "/"
