"""Lease and queue bookkeeping, persisted in SQLite.

A request and the lease it turns into are one row with one id. The row
moves waiting -> active -> released/expired, or waiting -> cancelled/expired.
Both waiting and active rows have to be renewed before ``expires_at``,
so an agent that dies loses its place in the queue or its device.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field

WAITING = "waiting"
ACTIVE = "active"
LIVE_STATES = (WAITING, ACTIVE)
HISTORY_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
    id          TEXT PRIMARY KEY,
    holder      TEXT NOT NULL,
    purpose     TEXT NOT NULL,
    selector    TEXT NOT NULL,
    min_mem_gb  REAL NOT NULL DEFAULT 0,
    duration_s  REAL,
    ttl_s       REAL NOT NULL,
    state       TEXT NOT NULL,
    device      TEXT,
    created_at  REAL NOT NULL,
    granted_at  REAL,
    eta         REAL,
    expires_at  REAL NOT NULL,
    ended_at    REAL,
    end_reason  TEXT
);
CREATE INDEX IF NOT EXISTS leases_state ON leases(state, created_at);
"""


class BrokerError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class DeviceInfo:
    """What the scheduler needs to know about a device."""

    id: str
    host: str
    mem_gb: float
    tags: frozenset[str] = field(default_factory=frozenset)
    online: bool = True
    order: int = 0
    uuid: str | None = None

    def matches(self, selector: str, min_mem_gb: float) -> bool:
        if self.mem_gb + 1e-9 < min_mem_gb:
            return False
        tokens = [t.strip() for t in selector.split(",") if t.strip()]
        return "any" in tokens or any(t == self.id or t in self.tags for t in tokens)


def new_id() -> str:
    return "L-" + secrets.token_hex(4)


class Store:
    def __init__(
        self,
        path: str,
        clock=time.time,
        default_ttl_s: float = 1800,
        max_ttl_s: float = 86400,
        startup_grace_s: float = 300,
    ):
        self.clock = clock
        self.default_ttl_s = default_ttl_s
        self.max_ttl_s = max_ttl_s
        self.lock = threading.RLock()
        self.devices: dict[str, DeviceInfo] = {}
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # Nobody could renew while the daemon was down; don't punish them
        # for it by expiring everything the moment it comes back.
        self.db.execute(
            "UPDATE leases SET expires_at = MAX(expires_at, ?) WHERE state IN (?, ?)",
            (self.clock() + startup_grace_s, *LIVE_STATES),
        )

    # -- devices -----------------------------------------------------------

    def set_devices(self, devices: list[DeviceInfo]) -> None:
        with self.lock:
            self.devices = {d.id: d for d in devices}

    # -- operations --------------------------------------------------------

    def request(
        self,
        holder: str | None = None,
        purpose: str | None = None,
        device: str = "any",
        min_mem_gb: float = 0,
        eta_minutes: float | None = None,
        ttl_minutes: float | None = None,
        queue: bool = True,
    ) -> dict:
        holder = _text(holder, "holder", 120)
        purpose = _text(purpose, "purpose", 500)
        selector = _text(device or "any", "device", 200)
        min_mem_gb = _number(min_mem_gb, "min_mem_gb", 0, 10_000) or 0
        duration_s = _minutes(eta_minutes, "eta_minutes", 60 * 24 * 30)
        ttl_s = self._ttl(ttl_minutes)
        with self.lock:
            if not any(d.matches(selector, min_mem_gb) for d in self.devices.values()):
                raise BrokerError(
                    400,
                    f"no device matches device={selector!r} min_mem_gb={min_mem_gb:g}; "
                    f"known devices: {', '.join(sorted(self.devices)) or 'none'}",
                )
            now = self.clock()
            self._tick(now)
            lid = new_id()
            self.db.execute(
                "INSERT INTO leases (id, holder, purpose, selector, min_mem_gb, duration_s,"
                " ttl_s, state, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (lid, holder, purpose, selector, min_mem_gb, duration_s, ttl_s, WAITING, now, now + ttl_s),
            )
            self._tick(now)
            row = self._row(lid)
            if row["state"] == WAITING and not queue:
                self.db.execute("DELETE FROM leases WHERE id = ?", (lid,))
                raise BrokerError(409, "no matching device is free right now (queue=false, so not queued)")
            return self._view(row, now)

    def renew(
        self,
        lease_id: str,
        eta_minutes: float | None = None,
        ttl_minutes: float | None = None,
        purpose: str | None = None,
    ) -> dict:
        duration_s = _minutes(eta_minutes, "eta_minutes", 60 * 24 * 30)
        with self.lock:
            now = self.clock()
            self._tick(now)
            row = self._row(lease_id)
            if row["state"] not in LIVE_STATES:
                raise BrokerError(
                    409, f"lease {lease_id} is {row['state']} ({row['end_reason']}); request a new one"
                )
            ttl_s = self._ttl(ttl_minutes) if ttl_minutes is not None else row["ttl_s"]
            sets = {"ttl_s": ttl_s, "expires_at": now + ttl_s}
            if purpose is not None:
                sets["purpose"] = _text(purpose, "purpose", 500)
            if duration_s is not None:
                if row["state"] == ACTIVE:
                    sets["eta"] = now + duration_s
                else:
                    sets["duration_s"] = duration_s
            self._update(lease_id, sets)
            self._tick(now)
            return self._view(self._row(lease_id), now)

    def release(self, lease_id: str, reason: str = "released by holder") -> dict:
        with self.lock:
            now = self.clock()
            row = self._row(lease_id)
            if row["state"] in LIVE_STATES:
                state = "released" if row["state"] == ACTIVE else "cancelled"
                self._update(lease_id, {"state": state, "ended_at": now, "end_reason": reason})
                self._tick(now)
            return self._view(self._row(lease_id), now)

    def get(self, lease_id: str) -> dict:
        with self.lock:
            now = self.clock()
            self._tick(now)
            return self._view(self._row(lease_id), now)

    def tick(self) -> None:
        with self.lock:
            self._tick(self.clock())

    def snapshot(self, history: int = 25) -> dict:
        with self.lock:
            now = self.clock()
            self._tick(now)
            rows = self.db.execute(
                "SELECT * FROM leases WHERE state IN (?, ?) ORDER BY created_at, rowid", LIVE_STATES
            ).fetchall()
            ended = self.db.execute(
                "SELECT * FROM leases WHERE state NOT IN (?, ?) ORDER BY ended_at DESC LIMIT ?",
                (*LIVE_STATES, history),
            ).fetchall()
            return {
                "active": [self._view(r, now) for r in rows if r["state"] == ACTIVE],
                "queue": [self._view(r, now) for r in rows if r["state"] == WAITING],
                "history": [self._view(r, now) for r in ended],
            }

    # -- internals ---------------------------------------------------------

    def _tick(self, now: float) -> None:
        self.db.execute(
            "UPDATE leases SET state = 'expired', ended_at = expires_at,"
            " end_reason = 'not renewed before its TTL ran out'"
            " WHERE state IN (?, ?) AND expires_at <= ?",
            (*LIVE_STATES, now),
        )
        busy = {
            r["device"]
            for r in self.db.execute("SELECT device FROM leases WHERE state = ?", (ACTIVE,))
        }
        free = [d for d in self.devices.values() if d.online and d.id not in busy]
        if free:
            waiting = self.db.execute(
                "SELECT * FROM leases WHERE state = ? ORDER BY created_at, rowid", (WAITING,)
            ).fetchall()
            for w in waiting:
                fits = [d for d in free if d.matches(w["selector"], w["min_mem_gb"])]
                if not fits:
                    continue
                # Best fit: leave the bigger devices for requests that need them.
                pick = min(fits, key=lambda d: (d.mem_gb, d.order))
                free.remove(pick)
                eta = now + w["duration_s"] if w["duration_s"] else None
                self._update(
                    w["id"],
                    {
                        "state": ACTIVE,
                        "device": pick.id,
                        "granted_at": now,
                        "eta": eta,
                        "expires_at": now + w["ttl_s"],
                    },
                )
                if not free:
                    break
        self.db.execute(
            "DELETE FROM leases WHERE state NOT IN (?, ?) AND ended_at < ?",
            (*LIVE_STATES, now - HISTORY_DAYS * 86400),
        )

    def _ttl(self, ttl_minutes) -> float:
        ttl_s = _minutes(ttl_minutes, "ttl_minutes", self.max_ttl_s / 60)
        return ttl_s if ttl_s is not None else self.default_ttl_s

    def _row(self, lease_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM leases WHERE id = ?", (str(lease_id),)).fetchone()
        if row is None:
            raise BrokerError(404, f"no lease or request with id {lease_id!r}")
        return row

    def _update(self, lease_id: str, sets: dict) -> None:
        cols = ", ".join(f"{k} = ?" for k in sets)
        self.db.execute(f"UPDATE leases SET {cols} WHERE id = ?", (*sets.values(), lease_id))

    def _view(self, row: sqlite3.Row, now: float) -> dict:
        v = {k: row[k] for k in row.keys()}
        v["ttl_minutes"] = v.pop("ttl_s") / 60
        duration_s = v.pop("duration_s")
        v["eta_minutes_requested"] = duration_s / 60 if duration_s else None
        v["device_selector"] = v.pop("selector")
        if v["state"] == WAITING:
            earlier = self.db.execute(
                "SELECT selector, min_mem_gb FROM leases WHERE state = ? AND (created_at < ? OR"
                " (created_at = ? AND rowid < (SELECT rowid FROM leases WHERE id = ?)))",
                (WAITING, row["created_at"], row["created_at"], row["id"]),
            ).fetchall()
            # Only count waiters that compete for at least one of my devices.
            mine = [d for d in self.devices.values() if d.matches(row["selector"], row["min_mem_gb"])]
            ahead = sum(1 for e in earlier if not mine or any(d.matches(*e) for d in mine))
            v["queue_position"] = ahead + 1
        if v["state"] in LIVE_STATES:
            v["expires_in_s"] = max(0.0, row["expires_at"] - now)
        v["overdue"] = bool(v["state"] == ACTIVE and v["eta"] and now > v["eta"])
        dev = self.devices.get(v["device"]) if v["device"] else None
        if dev:
            v["host"] = dev.host
            v["gpu_uuid"] = dev.uuid
        return v


def _text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrokerError(400, f"{name} is required")
    value = value.strip()
    if len(value) > limit:
        raise BrokerError(400, f"{name} is longer than {limit} characters")
    return value


def _number(value, name: str, lo: float, hi: float) -> float | None:
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise BrokerError(400, f"{name} must be a number") from None
    if not lo <= n <= hi:
        raise BrokerError(400, f"{name} must be between {lo:g} and {hi:g}")
    return n


def _minutes(value, name: str, max_minutes: float) -> float | None:
    n = _number(value, name, 0, max_minutes)
    if n is None:
        return None
    if n <= 0:
        raise BrokerError(400, f"{name} must be greater than 0")
    return n * 60
