# gpu-broker

gpu-broker shows who is using each GPU on ben-ai-server and the two DGX Sparks, and lets agents take turns on them.

It has four parts, all in one Python package with no dependencies outside the standard library:

- A daemon that polls every GPU (utilization, memory, processes) and keeps leases and a queue in SQLite.
- A web dashboard, served by the daemon on the Tailscale address only.
- An MCP server, both over HTTP (`/mcp` on the daemon) and over stdio (`gpu-broker mcp`).
- A CLI, `gpu-broker`, including `gpu-broker run`, which holds a lease for as long as a command runs.

Dashboard: <http://ben-ai-server.tail56f8c.ts.net:7878/> (or <http://100.84.214.22:7878/>).

## How it works

### Monitoring

Each host gets a small read-only shell script every few seconds (5 s locally, 15 s on the Sparks). The script runs `nvidia-smi` queries, reads `/proc/<pid>/cgroup` and `/proc/<pid>/cwd` for each GPU process, and lists docker containers. The Sparks get the script over `ssh ben@<ip> sh -s`. Nothing is installed on them, and nothing on them is changed.

Each GPU process gets a label that says who owns it:

| Label | Means |
|---|---|
| `docker:local-model` | a container, by name |
| `comfyui.service` | a systemd unit |
| `paseo:<id>/<worktree>` | a Paseo agent, from the process's working directory |
| `python3` | none of the above, so the process name |

Command lines on the dashboard have anything that looks like a key, token or password replaced with `***`.

The DGX Spark's GB10 shares memory with the OS, and `nvidia-smi` reports its memory as `[N/A]`. For those devices the dashboard shows system memory (`MemTotal - MemAvailable`) instead.

### Leases and the queue

A request and the lease it becomes share one id (`L-1a2b3c4d`). Its state moves from `waiting` to `active`, and then to `released` or `expired`. A waiting request that leaves the queue ends as `cancelled` or `expired`.

- A lease is exclusive. One holder per device.
- A request names a device id (`rtx5090`), a tag (`spark`, `local`), a host name (`ben-ai-server`), a comma-separated list of these, or `any`. It can also ask for `min_mem_gb` of total memory.
- The queue is first come, first served. A request's `queue_position` counts only the earlier requests that want one of the same devices. A later request can still take a device that no earlier waiter can use. When several devices fit, the smallest one wins, so a 16 GB job doesn't take the 120 GB Spark while the 5060 Ti is free.
- Every waiting request and every lease has a TTL (30 minutes by default, 24 hours at most). Renewing resets it. If the holder stops renewing, the lease expires and the next waiter gets the device. This is how a dead agent loses its GPU.
- The ETA is the holder's own estimate. Nothing enforces it. Past the ETA the dashboard shows "Past ETA".
- Offline devices are not handed out.
- After a daemon restart every live lease gets at least 5 more minutes, because nobody could renew while the daemon was down.

A lease is an agreement between agents. The broker never stops a process. If a device has processes that hold no lease, the dashboard marks it "Unleased use". If a holder's device already had processes running before the lease began (the vLLM `local-model` service on the 5090, for example), the dashboard and the lease response both list them.

## Run it

You need Python 3.11 or newer, plus `nvidia-smi`, `ssh`, `tailscale` and (optionally) `docker` on the PATH. ben-ai-server already has all of these. No `nix` changes are needed. tailscaled accepts tailnet traffic on `tailscale0` before the NixOS firewall sees it, so port 7878 is reachable from the Sparks without opening it in `networking.firewall`.

```bash
mkdir -p ~/.config/gpu-broker
cp config.example.toml ~/.config/gpu-broker/config.toml   # Ben's hosts and GPUs are already in it
PYTHONPATH=src python3 -m gpu_broker serve                # foreground, Ctrl-C to stop
```

`bind = "tailscale"` makes the daemon bind to every address `tailscale ip` reports (IPv4 and IPv6) and nothing else. If Tailscale is not up yet, the daemon waits for it. State lives in `~/.local/state/gpu-broker/broker.db`.

### As a user systemd service

`contrib/gpu-broker.service` runs the daemon from this checkout. User lingering is already on for ben (`linger = true` in the NixOS config), so the service keeps running with nobody logged in.

```bash
mkdir -p ~/.config/systemd/user
ln -s ~/projects/gpu-broker/contrib/gpu-broker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gpu-broker
journalctl --user -u gpu-broker -f        # logs
```

The service has no SSH agent, so the key it uses for the Sparks must work without one. `env -u SSH_AUTH_SOCK ssh -o BatchMode=yes ben@100.80.171.117 true` checks this. It works today.

### Tests

```bash
uv run --with pytest pytest -q
```

## Use it from agents

### Claude Code

The HTTP transport needs no install, so it works the same on ben-ai-server, the Sparks, and anywhere else on the tailnet:

```bash
claude mcp add --transport http --scope user gpu-broker http://ben-ai-server.tail56f8c.ts.net:7878/mcp
```

Use `--scope project` instead (it writes `.mcp.json`) to turn it on for one repo only. A stdio version is there for when the daemon should be reached through the CLI:

```bash
claude mcp add --scope user gpu-broker -e PYTHONPATH=$HOME/projects/gpu-broker/src -- python3 -m gpu_broker mcp
```

Use the MagicDNS name, not plain `ben-ai-server`. On the server itself `/etc/hosts` maps `ben-ai-server` to `127.0.0.2`, and the daemon does not listen there.

### Paseo agents

Paseo runs Claude Code and Codex as normal subprocesses of `paseo.service`, as ben. They read the same config as when you run them yourself. A user-scope `claude mcp add` (above) is enough for Paseo's Claude agents. For Codex agents, add this to `~/.codex/config.toml`:

```toml
[mcp_servers.gpu-broker]
command = "python3"
args = ["-m", "gpu_broker", "mcp"]
env = { PYTHONPATH = "/home/ben/projects/gpu-broker/src" }
```

### MCP tools

| Tool | What it does |
|---|---|
| `list_gpus` | Every device with status, utilization, memory, processes, lease and queue. |
| `request_gpu` | `holder`, `purpose`, optional `device`, `min_mem_gb`, `eta_minutes`, `ttl_minutes`, `queue`. Returns an active lease (with `gpu_uuid` to pin) or a queue position. |
| `renew_gpu_lease` | Heartbeat for a lease or a queued request. Also how a waiter learns it was granted. Can change ETA, TTL and purpose. |
| `release_gpu` | Release a lease or leave the queue. |

The server's MCP `instructions` tell agents what to do: list, request with a name and ETA, pin with `CUDA_VISIBLE_DEVICES=<gpu_uuid>`, renew while working, release when done, and leave alone any processes they did not start.

## CLI

On ben-ai-server, with the config in place, the CLI finds the daemon by itself. Elsewhere it uses `http://ben-ai-server.tail56f8c.ts.net:7878`. `--url` and `$GPU_BROKER_URL` override both.

```bash
alias gpu-broker='PYTHONPATH=~/projects/gpu-broker/src python3 -m gpu_broker'

gpu-broker status                                  # devices, leases, queue
gpu-broker request -d rtx5090 -p "qwen 27B eval" --eta 90
gpu-broker request -d any -m 24 -p "LoRA" --wait   # queue, keep renewing until granted
gpu-broker renew L-1a2b3c4d --eta 30               # heartbeat, and a new ETA
gpu-broker release L-1a2b3c4d

# Lease a GPU on this host, run the command pinned to it, renew in the
# background, and release when the command exits (even on failure or Ctrl-C).
gpu-broker run -m 12 -p "embeddings" --eta 20 -- python embed.py
```

`--holder` defaults to `$GPU_BROKER_HOLDER`, or `user@host` plus the Paseo agent id when there is one.

On the Sparks, without a checkout, talk to the HTTP API with curl:

```bash
B=http://ben-ai-server.tail56f8c.ts.net:7878
curl -s $B/api/leases -H 'Content-Type: application/json' \
  -d '{"holder":"me@spark-alpha","purpose":"70B eval","device":"spark-alpha","eta_minutes":120}'
curl -s -X POST $B/api/leases/L-1a2b3c4d/renew -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/leases/L-1a2b3c4d/release -H 'Content-Type: application/json' -d '{}'
```

## HTTP API

| Method and path | Body / result |
|---|---|
| `GET /api/state` | devices (with live data, lease, `status`), queue, recent history |
| `GET /api/devices` | just the devices |
| `POST /api/leases` | `{holder, purpose, device?, min_mem_gb?, eta_minutes?, ttl_minutes?, queue?}`. 409 if `queue` is false and nothing is free. |
| `GET /api/leases/<id>` | one lease or request |
| `POST /api/leases/<id>/renew` | `{eta_minutes?, ttl_minutes?, purpose?}`. 409 once the lease has ended. |
| `POST /api/leases/<id>/release` | `{reason?}` |
| `POST /mcp` | MCP JSON-RPC (Streamable HTTP, JSON responses) |
| `GET /healthz` | `{"ok": true}` |

There is no login. Anyone on the tailnet can make or release leases, which is fine for one person's tailnet. Web pages are a different matter, since a browser on the tailnet could be made to send requests. Three checks stop that:

- POSTs must be `application/json`, which a plain cross-site form can't send.
- A POST whose `Origin` doesn't match the address it was sent to gets a 403, and the connection is closed so a request hidden in its body can't run.
- The daemon answers only to its own names: the bind addresses, the host name, the MagicDNS name, `localhost`, and any `[server] allowed_hosts`. Anything else gets a 421. This blocks DNS rebinding.

## Layout

```
src/gpu_broker/
  store.py        leases, queue, scheduler (SQLite)
  probe.py        probe script, parser, process labels, Monitor threads
  server.py       HTTP API, dashboard, /mcp, Tailscale binding
  mcp.py          MCP tools and JSON-RPC handling (HTTP and stdio)
  cli.py          command line
  dashboard.html  the dashboard, one static page that polls /api/state
config.example.toml
contrib/gpu-broker.service
```
