"""Configuration, read from a TOML file. See config.example.toml."""

from __future__ import annotations

import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 7878
# An RTX PRO 6000 Max-Q reaches its max operating temperature around 93°C
# and slows down around 95°C, so 90°C is close to throttling.
DEFAULT_TEMP_WARN_C = 80.0
DEFAULT_TEMP_CRITICAL_C = 90.0
_UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9@._:-]+$")


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "gpu-broker" / "config.toml"


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "gpu-broker"


@dataclass
class HostConfig:
    name: str
    ssh: str | None = None  # "user@host"; None means probe this machine
    poll_seconds: float = 5.0
    # Process labels (glob patterns) to leave out, such as a service whose
    # GPU use doesn't matter. They don't count as unleased use either.
    ignore_processes: list[str] = field(default_factory=list)


@dataclass
class IdleServiceConfig:
    """A systemd unit to keep running on a device when it has no active leases."""

    unit: str
    # Process label glob patterns belonging to this service; defaults to [unit].
    processes: list[str] = field(default_factory=list)
    # Wait this long after the device becomes idle before starting the unit, so
    # back-to-back leases don't thrash a heavy service like vLLM.
    start_delay_seconds: float = 300.0
    # How long to wait for `systemctl stop` and GPU processes to clear on grant.
    stop_timeout_seconds: float = 300.0
    # Manage a systemd --user unit instead of a system unit.
    user: bool = False

    def __post_init__(self):
        self.unit = self.unit.strip()
        if not self.unit or not _UNIT_NAME_RE.match(self.unit):
            raise ValueError(f"invalid systemd unit name: {self.unit!r}")
        if "." not in self.unit:
            self.unit = f"{self.unit}.service"
        if self.start_delay_seconds < 0:
            raise ValueError("idle_service.start_delay_seconds must be >= 0")
        if self.stop_timeout_seconds <= 0:
            raise ValueError("idle_service.stop_timeout_seconds must be > 0")
        if not self.processes:
            self.processes = [self.unit]


@dataclass
class DeviceConfig:
    id: str
    host: str
    uuid: str | None = None
    index: int | None = None
    name: str | None = None
    memory_gb: float | None = None
    tags: list[str] = field(default_factory=list)
    idle_service: IdleServiceConfig | None = None
    # Temperatures that UIs flag as running warm and as close to throttling.
    temp_warn_c: float = DEFAULT_TEMP_WARN_C
    temp_critical_c: float = DEFAULT_TEMP_CRITICAL_C


@dataclass
class Config:
    bind: list[str] | str = "127.0.0.1"
    port: int = DEFAULT_PORT
    state_dir: Path = field(default_factory=default_state_dir)
    default_ttl_minutes: float = 30
    max_ttl_minutes: float = 24 * 60
    shared_headroom_gb: float = 2.0
    hosts: list[HostConfig] = field(default_factory=list)
    devices: list[DeviceConfig] = field(default_factory=list)
    client_url: str | None = None
    allowed_hosts: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.hosts:
            self.hosts = [HostConfig(name=socket.gethostname())]


def load(path: str | os.PathLike | None = None) -> Config:
    p = Path(path) if path else default_config_path()
    if not p.exists():
        if path:
            raise FileNotFoundError(f"config file not found: {p}")
        return Config()
    with open(p, "rb") as f:
        raw = tomllib.load(f)
    return parse(raw)


def _parse_idle_service(raw, device_id: str) -> IdleServiceConfig | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return IdleServiceConfig(unit=raw)
    if not isinstance(raw, dict):
        raise ValueError(f"device {device_id!r} idle_service must be a string or table")
    if not raw.get("unit") or not isinstance(raw.get("unit"), str):
        raise ValueError(f"device {device_id!r} idle_service needs a unit name")
    user = raw.get("user", False)
    if not isinstance(user, bool):
        raise ValueError(f"device {device_id!r} idle_service.user must be a boolean")
    return IdleServiceConfig(
        unit=raw["unit"],
        processes=list(raw.get("processes", [])),
        start_delay_seconds=float(raw.get("start_delay_seconds", 300.0)),
        stop_timeout_seconds=float(raw.get("stop_timeout_seconds", 300.0)),
        user=user,
    )


def parse(raw: dict) -> Config:
    server = raw.get("server", {})
    leases = raw.get("leases", {})
    client = raw.get("client", {})
    hosts = [
        HostConfig(
            name=h["name"],
            ssh=h.get("ssh"),
            poll_seconds=float(h.get("poll_seconds", 15 if h.get("ssh") else 5)),
            ignore_processes=list(h.get("ignore_processes", [])),
        )
        for h in raw.get("hosts", [])
    ]
    host_names = {h.name for h in hosts}
    devices = []
    for d in raw.get("devices", []):
        dev = DeviceConfig(
            id=d["id"],
            host=d["host"],
            uuid=d.get("uuid"),
            index=d.get("index"),
            name=d.get("name"),
            memory_gb=d.get("memory_gb"),
            tags=list(d.get("tags", [])),
            idle_service=_parse_idle_service(d.get("idle_service"), d["id"]),
            temp_warn_c=float(d.get("temp_warn_c", DEFAULT_TEMP_WARN_C)),
            temp_critical_c=float(d.get("temp_critical_c", DEFAULT_TEMP_CRITICAL_C)),
        )
        if not 0 < dev.temp_warn_c < dev.temp_critical_c:
            raise ValueError(f"device {dev.id!r} needs 0 < temp_warn_c < temp_critical_c")
        if hosts and dev.host not in host_names:
            raise ValueError(f"device {dev.id!r} names unknown host {dev.host!r}")
        if dev.uuid is None and dev.index is None:
            raise ValueError(f"device {dev.id!r} needs a uuid or an index")
        devices.append(dev)
    ids = [d.id for d in devices]
    if len(ids) != len(set(ids)):
        raise ValueError("device ids must be unique")
    state_dir = server.get("state_dir")
    return Config(
        bind=server.get("bind", "127.0.0.1"),
        port=int(server.get("port", DEFAULT_PORT)),
        state_dir=Path(os.path.expanduser(state_dir)) if state_dir else default_state_dir(),
        default_ttl_minutes=float(leases.get("default_ttl_minutes", 30)),
        max_ttl_minutes=float(leases.get("max_ttl_minutes", 24 * 60)),
        shared_headroom_gb=float(leases.get("shared_headroom_gb", 2.0)),
        hosts=hosts,
        devices=devices,
        client_url=client.get("url"),
        allowed_hosts=list(server.get("allowed_hosts", [])),
    )
