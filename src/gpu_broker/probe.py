"""Read-only probing of GPUs and the processes using them.

The same small shell script runs on every host, locally through ``sh -s``
or remotely through ``ssh host sh -s``. It only queries nvidia-smi, reads
/proc and lists docker containers; it never changes anything.
"""

from __future__ import annotations

import csv
import fnmatch
import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .config import DEFAULT_TEMP_CRITICAL_C, DEFAULT_TEMP_WARN_C, Config, HostConfig
from .store import DeviceInfo

log = logging.getLogger(__name__)

PROBE_SCRIPT = r"""
export LC_ALL=C
# timeout: a wedged driver must not leave a stuck nvidia-smi behind on
# every poll. ssh gives up after 25s but would not kill the remote side.
echo '@@gpu'
timeout 10 nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw --format=csv,noheader,nounits 2>&1
echo "@@gpu_rc $?"
apps=$(timeout 10 nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits 2>/dev/null)
echo '@@apps'
printf '%s\n' "$apps"
echo '@@meminfo'
grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
pids=$(printf '%s\n' "$apps" | awk -F', *' 'NF > 1 && $2 ~ /^[0-9]+$/ {print $2}' | sort -un)
echo '@@ps'
if [ -n "$pids" ]; then
  ps -ww -o pid=,user=,etimes=,args= -p "$(echo $pids | tr ' ' ',')" 2>/dev/null
fi
echo '@@rss'
if [ -n "$pids" ]; then
  ps -o pid=,rss= -p "$(echo $pids | tr ' ' ',')" 2>/dev/null
fi
echo '@@proc'
for p in $pids; do
  printf '%s\t%s\t%s\n' "$p" "$(tail -n 1 /proc/$p/cgroup 2>/dev/null)" "$(readlink /proc/$p/cwd 2>/dev/null)"
done
echo '@@docker'
if [ -n "$pids" ] && command -v docker >/dev/null 2>&1; then
  timeout 5 docker ps --no-trunc --format '{{.ID}}\t{{.Names}}' 2>/dev/null
fi
echo '@@end'
"""

SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=8",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=2",
    "-o", "LogLevel=ERROR",
]


def run_probe(host: HostConfig, timeout: float = 25) -> str:
    if host.ssh:
        cmd = ["ssh", *SSH_OPTS, host.ssh, "sh -s"]
    else:
        cmd = ["sh", "-s"]
    proc = subprocess.run(
        cmd, input=PROBE_SCRIPT, capture_output=True, text=True, timeout=timeout
    )
    if "@@end" not in proc.stdout:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(err[-1] if err else f"probe exited with status {proc.returncode}")
    return proc.stdout


# -- parsing -----------------------------------------------------------------


@dataclass
class Gpu:
    index: int
    uuid: str
    name: str
    mem_total_mb: float | None
    mem_used_mb: float | None
    util_pct: float | None
    temp_c: float | None
    power_w: float | None


@dataclass
class Proc:
    pid: int
    gpu_uuid: str
    name: str
    mem_mb: float | None
    user: str | None = None
    elapsed_s: int | None = None
    cmd: str | None = None
    cgroup: str | None = None
    cwd: str | None = None
    label: str | None = None
    rss_mb: float | None = None


@dataclass
class ProbeResult:
    gpus: list[Gpu] = field(default_factory=list)
    procs: list[Proc] = field(default_factory=list)
    mem_total_mb: float | None = None
    mem_available_mb: float | None = None


def _num(s: str) -> float | None:
    s = s.strip()
    if not s or s.startswith("[") or s.upper() in ("N/A", "[N/A]"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        if line.startswith("@@"):
            parts = line[2:].split(None, 1)
            cur = parts[0]
            out[cur] = [parts[1]] if len(parts) > 1 else []
            continue
        if cur is not None and line.strip():
            out[cur].append(line)
    return out


def parse_probe(text: str) -> ProbeResult:
    sec = _sections(text)
    rc = (sec.get("gpu_rc") or ["0"])[0].strip()
    if rc != "0":
        msg = " ".join(sec.get("gpu", [])).strip() or f"nvidia-smi exited with status {rc}"
        raise RuntimeError(f"nvidia-smi failed: {msg[:300]}")
    res = ProbeResult()
    for row in csv.reader(sec.get("gpu", []), skipinitialspace=True):
        if len(row) < 8:
            continue
        res.gpus.append(
            Gpu(
                index=int(row[0]),
                uuid=row[1].strip(),
                name=row[2].strip(),
                mem_total_mb=_num(row[3]),
                mem_used_mb=_num(row[4]),
                util_pct=_num(row[5]),
                temp_c=_num(row[6]),
                power_w=_num(row[7]),
            )
        )
    for row in csv.reader(sec.get("apps", []), skipinitialspace=True):
        if len(row) < 4 or not row[1].strip().isdigit():
            continue
        res.procs.append(
            Proc(pid=int(row[1]), gpu_uuid=row[0].strip(), name=row[2].strip(), mem_mb=_num(row[3]))
        )
    for line in sec.get("meminfo", []):
        key, _, rest = line.partition(":")
        kb = _num(rest.replace("kB", ""))
        if kb is None:
            continue
        if key == "MemTotal":
            res.mem_total_mb = kb / 1024
        elif key == "MemAvailable":
            res.mem_available_mb = kb / 1024
    ps = {}
    for line in sec.get("ps", []):
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[0].isdigit():
            ps[int(parts[0])] = parts
    rss = {}
    for line in sec.get("rss", []):
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            kb = _num(parts[1])
            if kb is not None:
                rss[int(parts[0])] = kb / 1024
    procinfo = {}
    for line in sec.get("proc", []):
        parts = line.split("\t")
        if parts and parts[0].isdigit():
            procinfo[int(parts[0])] = (parts + ["", ""])[1:3]
    containers = {}
    for line in sec.get("docker", []):
        cid, _, name = line.partition("\t")
        if cid and name:
            containers[cid.strip()] = name.strip()
    for p in res.procs:
        if p.pid in ps:
            parts = ps[p.pid]
            p.user = parts[1]
            p.elapsed_s = int(parts[2]) if parts[2].isdigit() else None
            p.cmd = redact(parts[3]) if len(parts) > 3 else None
        if p.pid in rss:
            p.rss_mb = rss[p.pid]
        if p.pid in procinfo:
            p.cgroup, p.cwd = (x or None for x in procinfo[p.pid])
        p.label = label_for(p, containers)
    return res


# -- attribution -------------------------------------------------------------

_CONTAINER_RE = re.compile(r"(?:docker|libpod|cri-containerd)-([0-9a-f]{12,64})\.scope")
_UNIT_RE = re.compile(r"/([^/]+\.(?:service|scope))$")
_PASEO_RE = re.compile(r"/\.paseo/worktrees/([^/]+(?:/[^/]+)?)")


def label_for(p: Proc, containers: dict[str, str]) -> str:
    """A short "who is this" label: container, agent worktree, or systemd unit."""
    cg = p.cgroup or ""
    m = _CONTAINER_RE.search(cg)
    if m:
        cid = m.group(1)
        name = containers.get(cid) or next(
            (n for full, n in containers.items() if full.startswith(cid)), None
        )
        return f"docker:{name or cid[:12]}"
    m = _PASEO_RE.search(p.cwd or "")
    if m:
        return f"paseo:{m.group(1)}"
    m = _UNIT_RE.search(cg)
    if m:
        unit = m.group(1)
        if not re.match(r"^(session-\d+|run-\w+)\.scope$", unit):
            return unit
    return p.name.rsplit("/", 1)[-1] or f"pid {p.pid}"


_SECRET_WORDS = r"(?:key|token(?!s\b|izer)|secret|passw(?:or)?d|credential|auth(?!or))"
# --api-key x, --hf-token=x, -password x
_SECRET_FLAG_RE = re.compile(rf"(--?[\w.-]*{_SECRET_WORDS}[\w.-]*)(=|\s+)(\S+)", re.I)
# OPENAI_API_KEY=x, wandb.api_key=x (Hydra-style overrides)
_SECRET_ASSIGN_RE = re.compile(rf"(\b[\w.-]*{_SECRET_WORDS}[\w.-]*)=(\S+)", re.I)
# -H 'Authorization: Bearer x'
_SECRET_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.I)
# postgres://user:password@host
_URL_CRED_RE = re.compile(r"(\w://[^/\s:@]+):([^@\s/]+)@")
# mysql -phunter2
_MYSQL_PW_RE = re.compile(r"(\bmysql\S*\b.*?\s-p)(\S+)")
_SECRET_LITERAL_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{8,}|hf_[A-Za-z0-9]{8,}|gh[pousr]_[A-Za-z0-9]{8,})")


def redact(cmd: str, limit: int = 400) -> str:
    """Hide anything in a command line that looks like a credential."""
    cmd = _SECRET_FLAG_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", cmd)
    cmd = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", cmd)
    cmd = _SECRET_SCHEME_RE.sub(lambda m: f"{m.group(1)} ***", cmd)
    cmd = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}:***@", cmd)
    cmd = _MYSQL_PW_RE.sub(lambda m: f"{m.group(1)}***", cmd)
    cmd = _SECRET_LITERAL_RE.sub("***", cmd)
    return cmd if len(cmd) <= limit else cmd[: limit - 1] + "…"


# -- monitor -----------------------------------------------------------------


@dataclass
class HostState:
    result: ProbeResult | None = None
    last_ok: float | None = None
    last_attempt: float | None = None
    error: str | None = None


class Monitor:
    """Polls every host in its own thread and keeps the latest result."""

    def __init__(self, cfg: Config, runner=run_probe, clock=time.time):
        self.cfg = cfg
        self.runner = runner
        self.clock = clock
        self.lock = threading.Lock()
        self.hosts = {h.name: HostState() for h in cfg.hosts}
        self._stop = threading.Event()

    def poll(self, host: HostConfig) -> None:
        now = self.clock()
        try:
            result = parse_probe(self.runner(host))
        except Exception as e:  # noqa: BLE001 - any failure just marks the host down
            msg = str(e) or e.__class__.__name__
            if isinstance(e, subprocess.TimeoutExpired):
                msg = "probe timed out"
            with self.lock:
                st = self.hosts[host.name]
                if st.error != msg:
                    log.warning("probe of %s failed: %s", host.name, msg)
                st.error, st.last_attempt = msg, now
            return
        with self.lock:
            st = self.hosts[host.name]
            if st.error:
                log.info("probe of %s recovered", host.name)
            st.result, st.last_ok, st.last_attempt, st.error = result, now, now, None

    def start(self) -> None:
        for h in self.cfg.hosts:
            threading.Thread(target=self._loop, args=(h,), name=f"probe-{h.name}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, host: HostConfig) -> None:
        while not self._stop.is_set():
            self.poll(host)
            self._stop.wait(host.poll_seconds)

    def host_online(self, host: HostConfig, st: HostState, now: float) -> bool:
        return (
            st.error is None
            and st.last_ok is not None
            and now - st.last_ok < 3 * host.poll_seconds + 30
        )

    def devices(self) -> list[dict]:
        """Every configured or discovered device, merged with live data."""
        now = self.clock()
        out = []
        with self.lock:
            for order_base, host in enumerate(self.cfg.hosts):
                st = self.hosts[host.name]
                online = self.host_online(host, st, now)
                gpus = st.result.gpus if st.result else []
                procs = st.result.procs if st.result else []
                configured = [d for d in self.cfg.devices if d.host == host.name]
                claimed = set()
                for d in configured:
                    gpu = next(
                        (g for g in gpus if (d.uuid and g.uuid == d.uuid) or (not d.uuid and g.index == d.index)),
                        None,
                    )
                    if gpu:
                        claimed.add(gpu.uuid)
                    out.append(self._device(d.id, d.name, d.memory_gb, d.tags, d.uuid, host, st, gpu, procs, online,
                                            d.idle_service, (d.temp_warn_c, d.temp_critical_c)))
                extra = [g for g in gpus if g.uuid not in claimed]
                for g in extra:
                    dev_id = host.name if len(gpus) == 1 and not configured else f"{host.name}-gpu{g.index}"
                    out.append(self._device(dev_id, None, None, [], g.uuid, host, st, g, procs, online, None))
        for i, d in enumerate(out):
            d["order"] = i
        return out

    def _device(self, dev_id, name, memory_gb, tags, uuid, host, st, gpu: Gpu | None, procs, online, idle_service,
                temps=(DEFAULT_TEMP_WARN_C, DEFAULT_TEMP_CRITICAL_C)) -> dict:
        res = st.result
        mem_total = gpu.mem_total_mb if gpu else None
        mem_used = gpu.mem_used_mb if gpu else None
        unified = False
        if gpu and mem_total is None and res and res.mem_total_mb:
            # GB10 (DGX Spark) shares system memory; nvidia-smi reports N/A.
            unified = True
            mem_total = res.mem_total_mb
            if res.mem_available_mb is not None:
                mem_used = res.mem_total_mb - res.mem_available_mb
        if memory_gb is None and mem_total:
            memory_gb = round(mem_total / 1024)
        uuid = uuid or (gpu.uuid if gpu else None)
        dev_procs = [
            p for p in procs
            if gpu and p.gpu_uuid == gpu.uuid
            and not any(fnmatch.fnmatchcase(p.label or "", pat) for pat in host.ignore_processes)
        ]
        idle_pats = idle_service.processes if idle_service else ()
        return {
            "id": dev_id,
            "name": name or (gpu.name if gpu else dev_id),
            "host": host.name,
            "ssh": host.ssh,
            "uuid": uuid,
            "index": gpu.index if gpu else None,
            "memory_gb": memory_gb or 0,
            "tags": sorted(set(tags) | {host.name}),
            "online": bool(online and gpu),
            "error": st.error or (None if gpu or not st.result else "GPU not found on host"),
            "last_seen": st.last_ok,
            "util_pct": gpu.util_pct if gpu else None,
            "mem_used_mb": mem_used,
            "mem_total_mb": mem_total,
            "unified_memory": unified,
            "temp_c": gpu.temp_c if gpu else None,
            "temp_warn_c": temps[0],
            "temp_critical_c": temps[1],
            "power_w": gpu.power_w if gpu else None,
            "processes": [
                {
                    "pid": p.pid,
                    "name": p.name,
                    "label": p.label,
                    "user": p.user,
                    "mem_mb": (
                        p.mem_mb
                        if p.mem_mb is not None
                        else (round(p.rss_mb, 1) if unified and p.rss_mb is not None else None)
                    ),
                    "elapsed_s": p.elapsed_s,
                    "cwd": p.cwd,
                    "cmd": p.cmd,
                    "idle_service": any(fnmatch.fnmatchcase(p.label or "", pat) for pat in idle_pats),
                }
                for p in dev_procs
            ],
        }

    def device_infos(self) -> list[DeviceInfo]:
        return [
            DeviceInfo(
                id=d["id"],
                host=d["host"],
                mem_gb=d["memory_gb"],
                tags=frozenset(d["tags"]),
                online=d["online"],
                order=d["order"],
                uuid=d["uuid"],
                used_gb=d["mem_used_mb"] / 1024 if d["online"] and d["mem_used_mb"] is not None else None,
                procs=tuple(
                    (
                        d["last_seen"] - p["elapsed_s"] if d["last_seen"] and p["elapsed_s"] is not None else None,
                        (p["mem_mb"] or 0) / 1024,
                    )
                    for p in d["processes"]
                    if not p.get("idle_service")
                ),
                idle_service_gb=sum(
                    (p["mem_mb"] or 0) / 1024 for p in d["processes"] if p.get("idle_service")
                ),
            )
            for d in self.devices()
        ]
