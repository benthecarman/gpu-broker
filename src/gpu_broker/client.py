"""Tiny HTTP client for the broker API (standard library only)."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request

from . import config as config_mod
from .store import BrokerError

FALLBACK_URL = f"http://ben-ai-server:{config_mod.DEFAULT_PORT}"


def default_url(cfg_path=None) -> str:
    """GPU_BROKER_URL, then [client] url, then this host's Tailscale address."""
    if os.environ.get("GPU_BROKER_URL"):
        return os.environ["GPU_BROKER_URL"].rstrip("/")
    try:
        cfg = config_mod.load(cfg_path)
    except (OSError, ValueError):
        cfg = None
    if cfg and cfg.client_url:
        return cfg.client_url.rstrip("/")
    port = cfg.port if cfg else config_mod.DEFAULT_PORT
    if cfg and cfg.bind != "tailscale":
        addr = cfg.bind if isinstance(cfg.bind, str) else cfg.bind[0]
        return f"http://{_host(addr)}:{port}"
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
        addr = out.stdout.split()[0] if out.stdout.split() else None
    except (OSError, subprocess.SubprocessError):
        addr = None
    return f"http://{addr}:{port}" if addr else FALLBACK_URL


def _host(addr: str) -> str:
    return f"[{addr}]" if ":" in addr else addr


class Client:
    def __init__(self, url: str | None = None, timeout: float = 15):
        self.url = (url or default_url()).rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None and method != "GET" else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error") or str(e)
            except (ValueError, AttributeError):
                msg = str(e)
            raise BrokerError(e.code, msg) from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise BrokerError(503, f"cannot reach gpu-broker at {self.url}: {reason}") from None
