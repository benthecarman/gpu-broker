# gpu-broker

`gpu-broker` monitors NVIDIA GPUs across one or more Linux hosts and coordinates exclusive or shared leases so humans and coding agents can take turns on them.

It ships as a zero-dependency Python package (standard library only), plus a NixOS flake module and an optional Paseo sidebar plugin:

- **Daemon**: polls local and remote hosts over SSH (`nvidia-smi`, `/proc`, Docker), manages idle systemd services, and stores leases and the queue in SQLite.
- **Web dashboard**: single-page dark dashboard served directly by the daemon (default `http://127.0.0.1:7878`, easy to expose over Tailscale or a reverse proxy).
- **MCP server**: Streamable HTTP (`/mcp`) and stdio (`gpu-broker mcp`) so AI agents can inspect GPUs, request leases, renew heartbeats, and release devices.
- **CLI**: `gpu-broker status`, `request`, `renew`, `release`, and `gpu-broker run` (pins `CUDA_VISIBLE_DEVICES`, renews in the background, and releases on exit).
- **Paseo plugin**: live GPU utilization, VRAM bars, and lease details in Paseo's sidebar footer (`paseo-plugin/`).

## How it works

### Monitoring

Each host runs a small read-only shell script every few seconds (5 s locally, 15 s on remote hosts by default). The script runs `nvidia-smi` queries, reads `/proc/<pid>/cgroup` and `/proc/<pid>/cwd` for each GPU process, and lists Docker containers. Remote hosts are probed over `ssh user@host sh -s` with nothing installed on them.

Each GPU process gets a label showing who owns it:

| Label | Means |
|---|---|
| `docker:local-model` | a Docker container, by name |
| `comfyui.service` | a systemd unit |
| `paseo:<id>/<worktree>` | a Paseo agent, from the process's working directory |
| `python3` | none of the above, so the process name |

A host's `ignore_processes` setting lists glob patterns to omit from process lists and unleased checks (their memory still counts toward the device's memory use).

Command lines on the dashboard redact anything that looks like a key, token, or password (`***`).

For unified-memory devices such as NVIDIA DGX Spark (GB10), where `nvidia-smi` reports memory as `[N/A]`, the broker reports system memory (`MemTotal - MemAvailable`) instead.

### Idle services

A device can configure an `idle_service`: a systemd unit (such as a local LLM server or ComfyUI) that the broker keeps running whenever the device has no active leases and no other GPU processes:

- When a lease (exclusive or shared) is granted on that device, the broker runs `systemctl stop <unit>`, waits for its GPU processes to exit, and re-probes the host before returning the active lease.
- While no lease is active, the idle service's processes do not flag the device as "Unleased use", and their memory counts as reclaimable when checking room for a shared lease.
- When the last lease ends and no other GPU processes are running, the broker waits `start_delay_seconds` (300 s by default, avoiding thrashing between back-to-back leases) and starts the unit again (`systemctl start --no-block <unit>`).
- If a start fails or is skipped (for example by an `ExecCondition`), the broker backs off exponentially up to 10 minutes instead of looping.
- For container-backed units whose GPU processes show up under a different label (like `docker:local-model`), set `processes = ["docker:local-model"]` so the broker recognizes them as belonging to the idle service.
- The daemon's user needs permission (e.g. a polkit rule) to start and stop those units without sudo.

### Leases and the queue

A request and the lease it becomes share one id (`L-1a2b3c4d`). Its state moves from `waiting` to `active`, and then to `released` or `expired`. A waiting request that leaves the queue ends as `cancelled` or `expired`.

- A lease is exclusive by default. Sharing is opt-in (see below).
- A request names a device id (`rtx5090`), a tag (`spark`, `local`), a host name (`gpu-server`), a comma-separated list of these, or `any`. It can also require `min_mem_gb` of total memory.
- The queue is first come, first served. `queue_position` counts only earlier requests that compete for the same devices, so a later request can still take a device that no earlier waiter can use. When several devices fit, the smallest one wins.
- Every waiting request and active lease has a TTL (30 minutes by default, 24 hours max). Renewing resets it. If a holder stops renewing, the lease expires and the next waiter gets the device.
- The ETA is advisory; past the ETA the dashboard shows "Past ETA".
- Offline devices are not handed out.
- After a daemon restart, every live lease gets at least 5 more minutes of grace time.

#### Shared leases

A small job (tests, embeddings, a small model) can opt in to a shared lease with `shared: true` and `mem_gb` (the most memory it will use). Several shared leases can pack onto one GPU, never alongside an exclusive lease:

- A shared lease fits if its `mem_gb` is within the device's memory minus headroom (`[leases] shared_headroom_gb`, default 2 GB) and minus existing use/reservations.
- Each granted shared lease includes `mem_fraction` for vLLM's `--gpu-memory-utilization` or PyTorch's `torch.cuda.set_per_process_memory_fraction`. If processes started since the first shared lease exceed the reserved total, the dashboard shows a warning.
- Shared leases pack onto devices that are already shared before touching idle ones, keeping idle GPUs free for exclusive jobs.
- A later shared request cannot jump onto a device an earlier request is already waiting for.
- Jobs on a shared GPU split compute; use exclusive leases for benchmarks.

Other than configured idle services, a lease is cooperative: the broker never kills unrelated processes. Non-idle processes without a lease flag the device as "Unleased use" and pause restarting the idle service until they finish.

## Installation & running

### NixOS flake module

This repo exports a package and a NixOS module (`nixosModules.default`, defined in `nix/module.nix`):

```nix
{
  inputs.gpu-broker.url = "github:benthecarman/gpu-broker";

  outputs = { nixpkgs, gpu-broker, ... }: {
    nixosConfigurations.gpu-server = nixpkgs.lib.nixosSystem {
      modules = [
        gpu-broker.nixosModules.default
        ({ config, ... }: {
          services.gpu-broker = {
            enable = true;
            user = "alice";
            path = [ config.hardware.nvidia.package.bin config.virtualisation.docker.package ];
            settings = {
              server.allowed_hosts = [ "gpu-broker.example.ts.net" ];
              hosts = [ { name = "gpu-server"; poll_seconds = 5; } ];
              devices = [
                {
                  id = "rtx5090";
                  name = "RTX 5090";
                  host = "gpu-server";
                  uuid = "GPU-00000000-0000-0000-0000-000000000001";
                  memory_gb = 32;
                  tags = [ "local" ];
                }
              ];
            };
          };
        })
      ];
    };
  };
}
```

The module binds `127.0.0.1:7878` by default, puts `gpu-broker` on the system PATH, and stores SQLite state in `/var/lib/gpu-broker/broker.db`. Expose it on your tailnet with `tailscale serve --service=svc:gpu-broker --https=443 127.0.0.1:7878` (or any reverse proxy) and list that hostname in `settings.server.allowed_hosts`.

For remote SSH hosts, the daemon runs without an SSH agent, so key-based auth must work non-interactively (`env -u SSH_AUTH_SOCK ssh -o BatchMode=yes user@remote true`).

### Manually (Python 3.11+)

No external Python packages are required. You need `nvidia-smi`, plus `ssh` for remote hosts and optionally `docker` for container labels:

```bash
cp config.example.toml ~/.config/gpu-broker/config.toml
# Edit hosts, device UUIDs (`nvidia-smi -L`), and allowed_hosts
PYTHONPATH=src python3 -m gpu_broker serve
```

Or install with `pip` / `uv`:

```bash
uv tool install .
gpu-broker serve
```

`bind = "tailscale"` is also supported if you want the daemon to bind directly to every address `tailscale ip` reports without a proxy.

### Tests

```bash
uv run --with pytest pytest -q
nix build            # also runs the Python test suite
```

## Using with agents

### Claude Code

Over Streamable HTTP (no local install needed on remote machines):

```bash
claude mcp add --transport http --scope user gpu-broker https://gpu-broker.example.ts.net/mcp
```

Or over stdio via the CLI:

```bash
claude mcp add --scope user gpu-broker -- gpu-broker mcp
```

### Codex

Add to `~/.codex/config.toml`:

```toml
[mcp_servers.gpu-broker]
command = "gpu-broker"
args = ["mcp"]
```

### Antigravity

Add to `~/.gemini/config/mcp_config.json` (marking the four tools eager keeps their descriptions directly in context):

```json
{
  "mcpServers": {
    "gpu-broker": {
      "serverUrl": "https://gpu-broker.example.ts.net/mcp",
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
| `list_gpus` | Every device with status, utilization, memory, processes, lease, and queue. |
| `request_gpu` | `holder`, `purpose`, optional `device`, `min_mem_gb`, `shared` and `mem_gb`, `eta_minutes`, `ttl_minutes`, `queue`. Returns an active lease (`gpu_uuid`, and `mem_fraction` if shared) or a queue position. |
| `renew_gpu_lease` | Heartbeat for a lease or queued request (also checks if a queued request was granted). Can update ETA, TTL, and purpose. |
| `release_gpu` | Release a lease or leave the queue. |

The server speaks MCP `2026-07-28` alongside the older handshake versions (`2025-11-25` back to `2024-11-05`).

## Paseo sidebar plugin

The [`paseo-plugin/`](paseo-plugin/) directory contains a [Paseo](https://paseo.sh) plugin that shows live GPU utilization, VRAM bars, and lease status in Paseo's sidebar footer, with a detail popover and a link to the web dashboard:

```bash
paseo plugin install git:benthecarman/gpu-broker:paseo-plugin
```

Or from a local checkout:

```bash
paseo plugin install ./paseo-plugin
```

## CLI

The CLI talks to `http://127.0.0.1:7878` unless `--url`, `$GPU_BROKER_URL`, or `[client] url` in `~/.config/gpu-broker/config.toml` says otherwise.

```bash
gpu-broker status                                  # devices, leases, queue
gpu-broker request -d rtx5090 -p "eval" --eta 90
gpu-broker request -d any -m 24 -p "LoRA" --wait   # queue, keep renewing until granted
gpu-broker renew L-1a2b3c4d --eta 30               # heartbeat and new ETA
gpu-broker release L-1a2b3c4d

# Lease a GPU on this host, run the command pinned to it, renew in the
# background, and release when the command exits (even on failure or Ctrl-C).
gpu-broker run -m 12 -p "embeddings" --eta 20 -- python embed.py

# Share a GPU with other small jobs, using at most 4 GB. The command gets
# GPU_BROKER_MEM_GB and GPU_BROKER_MEM_FRACTION to cap itself with.
gpu-broker run -s 4 -p "unit tests" --eta 10 -- pytest
```

`--holder` defaults to `$GPU_BROKER_HOLDER`, or `user@host` (plus the Paseo agent id when `$PASEO_AGENT_ID` is set).

From any machine with `curl`:

```bash
B=https://gpu-broker.example.ts.net
curl -s "$B/api/leases" -H 'Content-Type: application/json' \
  -d '{"holder":"me@spark-alpha","purpose":"70B eval","device":"spark-alpha","eta_minutes":120}'
curl -s -X POST "$B/api/leases/L-1a2b3c4d/renew" -H 'Content-Type: application/json' -d '{}'
curl -s -X POST "$B/api/leases/L-1a2b3c4d/release" -H 'Content-Type: application/json' -d '{}'
```

## HTTP API

| Method and path | Body / result |
|---|---|
| `GET /api/state` | devices (live telemetry, `leases`, `status`, `shared_room_gb`), queue, recent history |
| `GET /api/devices` | devices list only |
| `POST /api/leases` | `{holder, purpose, device?, min_mem_gb?, mem_gb?, shared?, eta_minutes?, ttl_minutes?, queue?}`. Returns 409 if `queue` is false and nothing is free. |
| `GET /api/leases/<id>` | one lease or queued request |
| `POST /api/leases/<id>/renew` | `{eta_minutes?, ttl_minutes?, purpose?}`. Returns 409 once ended. |
| `POST /api/leases/<id>/release` | `{reason?}` |
| `POST /mcp` | MCP JSON-RPC (Streamable HTTP, JSON responses) |
| `GET /healthz` | `{"ok": true}` |

`gpu-broker` is designed for private networks (such as a Tailscale tailnet) and has no built-in login. To protect against malicious web pages visited from a browser on the same network, the server enforces three checks:

- `POST` requests must send `Content-Type: application/json`.
- `Host` must match a bind address, the machine's hostname, `localhost`, its MagicDNS name (when `bind = "tailscale"`), or `[server] allowed_hosts`; other hosts get `421` (blocks DNS rebinding).
- `POST` requests with a cross-site `Origin` outside that allowlist get `403` and the connection is closed.

## Layout

```
src/gpu_broker/
  store.py          leases, queue, scheduler (SQLite)
  probe.py          probe script, parser, process labels, Monitor threads
  idle.py           per-device idle systemd service lifecycle
  server.py         HTTP API, dashboard, /mcp, binding
  mcp.py            MCP tools and JSON-RPC handling (HTTP and stdio)
  cli.py            command line
  dashboard.html    static web dashboard polling /api/state
paseo-plugin/       Paseo sidebar footer plugin (TypeScript / React Native)
nix/
  package.nix       Nix Python package (runs pytest in checkPhase)
  module.nix        NixOS module, services.gpu-broker
flake.nix
config.example.toml
```

## License

MIT
