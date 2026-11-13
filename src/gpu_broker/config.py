"""Configuration, read from a TOML file. See config.example.toml."""

from __future__ import annotations

import os
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 7878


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
class DeviceConfig:
    id: str
    host: str
    uuid: str | None = None
    index: int | None = None
    name: str | None = None
    memory_gb: float | None = None
    tags: list[str] = field(default_factory=list)


@dataclass
class Config:
    bind: list[str] | str = "tailscale"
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
        )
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
        bind=server.get("bind", "tailscale"),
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
