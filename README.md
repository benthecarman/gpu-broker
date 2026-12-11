# gpu-broker

gpu-broker shows who is using each GPU on ben-ai-server and the two DGX Sparks, and lets agents take turns on them.

It has four parts, all in one Python package with no dependencies outside the standard library:

- A daemon that polls every GPU (utilization, memory, processes) and keeps leases and a queue in SQLite.
- A web dashboard. The daemon listens on 127.0.0.1:7878, and the `svc:gpu-broker` Tailscale Service puts it on the tailnet over HTTPS.
- An MCP server, both over HTTP (`/mcp` on the daemon) and over stdio (`gpu-broker mcp`).
- A CLI, `gpu-broker`, including `gpu-broker run`, which holds a lease for as long as a command runs.

Dashboard: <https://gpu-broker.tail56f8c.ts.net/>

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

A host's `ignore_processes` setting lists labels to leave out entirely, as glob patterns. Ignored processes don't show and don't count as unleased use, but their memory still counts toward the device's memory use.

### Idle services

A device can configure an `idle_service`: a systemd unit (such as `local-model.service` on the 5090 or `comfyui.service` on the RTX PRO 6000) that the broker keeps running whenever the device has no active leases and no other GPU processes.

- When a lease (exclusive or shared) is granted on that device, the broker stops the unit (`systemctl stop <unit>`), waits for its GPU processes to exit, and re-probes the host before returning the active lease.
- While no lease is active, the idle service's processes do not flag the device as "Unleased use", and their memory counts as reclaimable when checking room for a shared lease.
- When the last lease ends and no other GPU processes are running, the broker waits `start_delay_seconds` (300 s / 5 minutes by default, to avoid thrashing between back-to-back leases) and starts the unit again (`systemctl start --no-block <unit>`).
- If a start fails or is skipped (for example by an `ExecCondition`), the broker backs off exponentially up to 10 minutes instead of looping.
- For container-backed units whose GPU processes show up under a different label (like `docker:local-model`), set `processes = ["docker:local-model"]` so the broker recognizes them as belonging to the idle service.
- The daemon's user needs permission (e.g. polkit `server.benUnits`) to start and stop those units without sudo.

Command lines on the dashboard have anything that looks like a key, token or password replaced with `***`.

The DGX Spark's GB10 shares memory with the OS, and `nvidia-smi` reports its memory as `[N/A]`. For those devices the dashboard shows system memory (`MemTotal - MemAvailable`) instead.

### Leases and the queue

A request and the lease it becomes share one id (`L-1a2b3c4d`). Its state moves from `waiting` to `active`, and then to `released` or `expired`. A waiting request that leaves the queue ends as `cancelled` or `expired`.

- A lease is exclusive: it gets the device to itself. Sharing is opt-in (see below).
- A request names a device id (`rtx5090`), a tag (`spark`, `local`), a host name (`ben-ai-server`), a comma-separated list of these, or `any`. It can also ask for `min_mem_gb` of total memory.
- The queue is first come, first served. A request's `queue_position` counts only the earlier requests that want one of the same devices. A later request can still take a device that no earlier waiter can use. When several devices fit, the smallest one wins, so a 24 GB job doesn't take the 96 GB RTX PRO 6000 while the 5090 is free.
- Every waiting request and every lease has a TTL (30 minutes by default, 24 hours at most). Renewing resets it. If the holder stops renewing, the lease expires and the next waiter gets the device. This is how a dead agent loses its GPU.
- The ETA is the holder's own estimate. Nothing enforces it. Past the ETA the dashboard shows "Past ETA".
- Offline devices are not handed out.
- After a daemon restart every live lease gets at least 5 more minutes, because nobody could renew while the daemon was down.

#### Shared leases

A small job (tests, embeddings, a small model) doesn't need a whole GPU. It can opt in to a shared lease with `shared: true` and `mem_gb`, the most memory it will use. Without `shared: true` a lease is exclusive, and `mem_gb` alone is an error. Several shared leases fit on one device, but never next to an exclusive one.

- A shared lease fits if its `mem_gb` is no more than the device's memory, minus 2 GB headroom (`[leases] shared_headroom_gb`), minus what is already in use or reserved. "In use" comes from nvidia-smi: processes that started before the first lease, plus memory no process accounts for (the driver, the OS on a Spark, ignored processes). For the holders' own jobs, the broker counts their reservations or their actual use, whichever is larger. A job that hasn't allocated its memory yet still has its space kept, and a job that uses more than it asked for still counts in full.
- Nothing enforces `mem_gb`. Each granted shared lease carries `mem_fraction`, the value for vLLM's `--gpu-memory-utilization` or PyTorch's `torch.cuda.set_per_process_memory_fraction`. If the jobs started since the first shared lease use more than the leases asked for, the dashboard shows a warning.
- Shared leases go onto a device that is already shared before an idle one, keeping idle devices free for exclusive leases. After that, the tightest fit wins.
- A later request can't add a lease to a device an earlier request is waiting for. Without this rule, a stream of small shared leases could keep a waiting exclusive request off a device forever. A device with no lease on it is an exception: what keeps the earlier request off it is unleased use, not a lease.
- The jobs on a shared GPU split its compute. Don't use a shared lease for benchmarks.

Other than configured idle services, a lease is an agreement between agents: the broker never stops other processes. If a device has non-idle processes that hold no lease, the dashboard marks it "Unleased use" and pauses starting the idle service until they finish. If a holder's device already had processes running before the lease began, the dashboard and the lease response both list them.

## Run it

### On ben-ai-server (NixOS)

The NixOS config (`~/nixos-server-config`, which is `~/projects/nixos-config-dev-server`) runs the daemon as a system service. This repo's flake exports the package and a module (`nix/module.nix`). The config pulls it in as the flake input `gpu-broker` (`git+file:///home/ben/projects/gpu-broker`) and sets it up in `modules/services/gpu-broker.nix`:

- `services.gpu-broker` runs `gpu-broker serve` as ben. The probe gets ben's SSH keys for the Sparks, nvidia-smi from the NVIDIA driver package, and docker to name containers. ben is in the docker group.
- The module writes the hosts and GPUs into a TOML file in the Nix store, in the same format as `config.example.toml`. State lives in `/var/lib/gpu-broker/broker.db`.
- `server.tailnetServices.gpu-broker` serves `svc:gpu-broker` on HTTPS port 443 and proxies to `http://127.0.0.1:7878`. That is the same as `tailscale serve --service=svc:gpu-broker --https=443 127.0.0.1:7878`, but declarative.
- `server.benUnits` lets ben run `systemctl restart gpu-broker` without sudo. Logs: `journalctl -u gpu-broker -f`.
- The `gpu-broker` CLI is on the system PATH.

The input points at the committed state of this repo, so a change here reaches the server in three steps. Commit it. Then run `nix flake update gpu-broker` in the config repo and commit that. Then run `sudo nixos-rebuild switch --flake ~/nixos-server-config#ben-ai-server`.

The daemon has no SSH agent, so the key it uses for the Sparks must work without one. `env -u SSH_AUTH_SOCK ssh -o BatchMode=yes ben@100.80.171.117 true` checks this.

### By hand, for development

You need Python 3.11 or newer, plus `nvidia-smi`, `ssh` and (optionally) `docker` on the PATH. Use another port, since the service already has 7878:

```bash
sed 's/^port = 7878/port = 7879/' config.example.toml > /tmp/gpu-broker-dev.toml
PYTHONPATH=src python3 -m gpu_broker --config /tmp/gpu-broker-dev.toml serve
PYTHONPATH=src python3 -m gpu_broker --url http://127.0.0.1:7879 status
```

`bind = "tailscale"` is also supported, for a machine without a Tailscale Service. It binds to every address `tailscale ip` reports, and nothing else.

### Tests

```bash
uv run --with pytest pytest -q
nix build            # the package build runs the tests too
```

## Use it from agents

### Claude Code

The HTTP transport needs no install, so it works the same on ben-ai-server, the Sparks, and anywhere else on the tailnet:

```bash
claude mcp add --transport http --scope user gpu-broker https://gpu-broker.tail56f8c.ts.net/mcp
```

Use `--scope project` instead (it writes `.mcp.json`) to turn it on for one repo only. On ben-ai-server there is also a stdio version, which talks to the same URL through the CLI:

```bash
claude mcp add --scope user gpu-broker -- gpu-broker mcp
```

### Paseo agents

Paseo runs Claude Code and Codex as normal subprocesses of `paseo.service`, as ben. They read the same config as when you run them yourself. A user-scope `claude mcp add` (above) is enough for Paseo's Claude agents. For Codex agents, add this to `~/.codex/config.toml`:

```toml
[mcp_servers.gpu-broker]
command = "gpu-broker"
args = ["mcp"]
```

### Paseo sidebar plugin

The `paseo-plugin/` directory contains a Paseo plugin that shows live GPU utilization, VRAM bars, and lease status in the sidebar footer, with a detail popover and a link to the web dashboard:

```bash
paseo plugin install /home/ben/projects/gpu-broker/paseo-plugin
```

### Antigravity

Antigravity lazy-loads MCP servers by default: it caches `instructions.md` and each tool schema to disk and shows only bare tool names in the initial prompt. To put the tool descriptions directly into context, mark the four tools as eager in `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "gpu-broker": {
      "serverUrl": "https://gpu-broker.tail56f8c.ts.net/mcp",
      "tools": {
        "list_gpus": { "eager": true },
        "request_gpu": { "eager": true },
        "renew_gpu_lease": { "eager": true },
        "release_gpu": { "eager": true }
      }
    }
  }
}
```

### MCP tools

| Tool | What it does |
|---|---|
| `list_gpus` | Every device with status, utilization, memory, processes, lease and queue. |
| `request_gpu` | `holder`, `purpose`, optional `device`, `min_mem_gb`, `shared` and `mem_gb` (for a shared lease), `eta_minutes`, `ttl_minutes`, `queue`. Returns an active lease (with `gpu_uuid` to pin, and `mem_fraction` if shared) or a queue position. |
| `renew_gpu_lease` | Heartbeat for a lease or a queued request. Also how a waiter learns it was granted. Can change ETA, TTL and purpose. |
| `release_gpu` | Release a lease or leave the queue. |

The server speaks MCP 2026-07-28 and the older handshake versions (2025-11-25 back to 2024-11-05). A request that carries its protocol version in `_meta` gets 2026-07-28, which has no `initialize` and checks the `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers against the body. Any other request gets the old protocol. Claude Code uses 2026-07-28; Codex still starts with `initialize`.

The server's MCP `instructions` tell agents what to do: list, request with a name and ETA, pin with `CUDA_VISIBLE_DEVICES=<gpu_uuid>`, renew while working, release when done, and leave alone any processes they did not start.

## CLI

The CLI talks to `https://gpu-broker.tail56f8c.ts.net` unless `--url`, `$GPU_BROKER_URL` or `[client] url` in `~/.config/gpu-broker/config.toml` says otherwise. It is installed on ben-ai-server. From a checkout elsewhere, run it as `PYTHONPATH=src python3 -m gpu_broker`.

```bash
gpu-broker status                                  # devices, leases, queue
gpu-broker request -d rtx5090 -p "qwen 27B eval" --eta 90
gpu-broker request -d any -m 24 -p "LoRA" --wait   # queue, keep renewing until granted
gpu-broker renew L-1a2b3c4d --eta 30               # heartbeat, and a new ETA
gpu-broker release L-1a2b3c4d

# Lease a GPU on this host, run the command pinned to it, renew in the
# background, and release when the command exits (even on failure or Ctrl-C).
gpu-broker run -m 12 -p "embeddings" --eta 20 -- python embed.py

# Share a GPU with other small jobs, using at most 4 GB. The command gets
# GPU_BROKER_MEM_GB and GPU_BROKER_MEM_FRACTION to cap itself with.
gpu-broker run -s 4 -p "unit tests" --eta 10 -- pytest
```

`--holder` defaults to `$GPU_BROKER_HOLDER`, or `user@host` plus the Paseo agent id when there is one.

On the Sparks, without a checkout, talk to the HTTP API with curl:

```bash
B=https://gpu-broker.tail56f8c.ts.net
curl -s $B/api/leases -H 'Content-Type: application/json' \
  -d '{"holder":"me@spark-alpha","purpose":"70B eval","device":"spark-alpha","eta_minutes":120}'
curl -s -X POST $B/api/leases/L-1a2b3c4d/renew -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/leases/L-1a2b3c4d/release -H 'Content-Type: application/json' -d '{}'
```

## HTTP API

| Method and path | Body / result |
|---|---|
| `GET /api/state` | devices (with live data, `leases`, `status`, `shared_room_gb`), queue, recent history |
| `GET /api/devices` | just the devices |
| `POST /api/leases` | `{holder, purpose, device?, min_mem_gb?, mem_gb?, shared?, eta_minutes?, ttl_minutes?, queue?}`. `shared: true` with `mem_gb` asks for a shared lease. 409 if `queue` is false and nothing is free. |
| `GET /api/leases/<id>` | one lease or request |
| `POST /api/leases/<id>/renew` | `{eta_minutes?, ttl_minutes?, purpose?}`. 409 once the lease has ended. |
| `POST /api/leases/<id>/release` | `{reason?}` |
| `POST /mcp` | MCP JSON-RPC (Streamable HTTP, JSON responses; 2026-07-28 and older versions) |
| `GET /healthz` | `{"ok": true}` |

There is no login. Anyone on the tailnet can make or release leases, which is fine for one person's tailnet. Web pages are a different matter, since a browser on the tailnet could be made to send requests. Three checks stop that:

- POSTs must be `application/json`, which a plain cross-site form can't send.
- The daemon answers only to its own names: the bind addresses, the host name, `localhost`, the MagicDNS name when it binds to Tailscale, and `[server] allowed_hosts`. On ben-ai-server the last of these is `gpu-broker.tail56f8c.ts.net`. A request with any other `Host` gets a 421. This blocks DNS rebinding.
- A POST whose `Origin` isn't one of those names gets a 403. The connection is closed, so a request hidden in its body can't run.

## Layout

```
src/gpu_broker/
  store.py        leases, queue, scheduler (SQLite)
  probe.py        probe script, parser, process labels, Monitor threads
  idle.py         per-device idle systemd service lifecycle
  server.py       HTTP API, dashboard, /mcp, binding
  mcp.py          MCP tools and JSON-RPC handling (HTTP and stdio)
  cli.py          command line
  dashboard.html  the dashboard, one static page that polls /api/state
nix/
  package.nix     the Python package; its build runs the tests
  module.nix      NixOS module, services.gpu-broker
flake.nix
config.example.toml   the settings, as the NixOS module writes them
```
