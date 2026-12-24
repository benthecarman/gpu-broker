"""Lease and queue bookkeeping, persisted in SQLite.

A request and the lease it turns into are one row with one id. The row
moves waiting -> active -> released/expired, or waiting -> cancelled/expired.
Both waiting and active rows have to be renewed before ``expires_at``,
so an agent that dies loses its place in the queue or its device.

The queue is first come, first served, except that a waiting request can
be bumped to the front.

A lease is exclusive unless it is shared. A shared lease names how much
memory it needs, and several fit on one device as long as their memory,
plus whatever else is using the device, leaves some headroom.
"""

from __future__ import annotations

import itertools
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field

WAITING = "waiting"
ACTIVE = "active"
LIVE_STATES = (WAITING, ACTIVE)
HISTORY_DAYS = 30
# A process that started this soon before a grant may still be the holder's.
GRANT_SLACK_S = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
    id          TEXT PRIMARY KEY,
    holder      TEXT NOT NULL,
    purpose     TEXT NOT NULL,
    selector    TEXT NOT NULL,
    min_mem_gb  REAL NOT NULL DEFAULT 0,
    shared      INTEGER NOT NULL DEFAULT 0,
    mem_gb      REAL,
    duration_s  REAL,
    ttl_s       REAL NOT NULL,
    state       TEXT NOT NULL,
    device      TEXT,
    created_at  REAL NOT NULL,
    granted_at  REAL,
    eta         REAL,
    expires_at  REAL NOT NULL,
    ended_at    REAL,
    end_reason  TEXT,
    paseo_agent_id     TEXT,
    paseo_workspace_id TEXT,
    cwd                TEXT,
    priority    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS leases_state ON leases(state, created_at);
"""
# Columns added after the first release, for databases made before them.
ADDED_COLUMNS = {
    "shared": "INTEGER NOT NULL DEFAULT 0",
    "mem_gb": "REAL",
    "paseo_agent_id": "TEXT",
    "paseo_workspace_id": "TEXT",
    "cwd": "TEXT",
    "priority": "INTEGER NOT NULL DEFAULT 0",
}
# Bumped requests go first, the latest bump ahead of earlier ones.
QUEUE_ORDER = "priority DESC, created_at, rowid"
# Who asked for a lease, when the caller's transport can tell us: the Paseo
# agent and workspace it runs in, and its working directory. Holders name
# themselves in free text; these let a UI link a lease back to its agent.
# Each maps to its length limit.
ATTRIBUTION = {"paseo_agent_id": 200, "paseo_workspace_id": 200, "cwd": 1000}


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
    # Live memory use, for fitting shared leases. procs holds each GPU
    # process's (start time, GB); the start time is None when unknown.
    # idle_service_gb is memory held by this device's managed idle service,
    # which is freed automatically when a lease is granted.
    used_gb: float | None = None
    procs: tuple[tuple[float | None, float], ...] = ()
    idle_service_gb: float = 0.0

    def matches(self, selector: str, min_mem_gb: float) -> bool:
        if self.mem_gb + 1e-9 < min_mem_gb:
            return False
        tokens = [t.strip() for t in selector.split(",") if t.strip()]
        return "any" in tokens or any(t == self.id or t in self.tags for t in tokens)


@dataclass
class Load:
    """The live leases on one device."""

    exclusive: bool = False
    shared: int = 0
    reserved_gb: float = 0.0
    first_grant: float | None = None

    @property
    def idle(self) -> bool:
        return not self.exclusive and not self.shared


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
        headroom_gb: float = 2.0,
    ):
        self.clock = clock
        self.default_ttl_s = default_ttl_s
        self.max_ttl_s = max_ttl_s
        self.headroom_gb = headroom_gb
        self.lock = threading.RLock()
        self.devices: dict[str, DeviceInfo] = {}
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(leases)")}
        for name, decl in ADDED_COLUMNS.items():
            if name not in have:
                self.db.execute(f"ALTER TABLE leases ADD COLUMN {name} {decl}")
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
        shared: bool = False,
        mem_gb: float | None = None,
        paseo_agent_id: str | None = None,
        paseo_workspace_id: str | None = None,
        cwd: str | None = None,
    ) -> dict:
        attribution = _attribution(paseo_agent_id=paseo_agent_id, paseo_workspace_id=paseo_workspace_id, cwd=cwd)
        holder = _text(holder, "holder", 120)
        purpose = _text(purpose, "purpose", 500)
        selector = _text(device or "any", "device", 200)
        min_mem_gb = _number(min_mem_gb, "min_mem_gb", 0, 10_000) or 0
        duration_s = _minutes(eta_minutes, "eta_minutes", 60 * 24 * 30)
        ttl_s = self._ttl(ttl_minutes)
        mem_gb = _number(mem_gb, "mem_gb", 0, 10_000)
        # Sharing a GPU is opt-in: asking for it takes shared=true.
        if shared and not mem_gb:
            raise BrokerError(400, "a shared lease needs mem_gb, the memory it will use")
        if not shared and mem_gb is not None:
            raise BrokerError(400, "mem_gb is only for shared leases; to share the GPU, also pass shared=true")
        with self.lock:
            need = self._need(min_mem_gb, shared, mem_gb)
            if not any(d.matches(selector, need) for d in self.devices.values()):
                what = f"mem_gb={mem_gb:g} plus {self.headroom_gb:g} GB headroom" if shared else f"min_mem_gb={min_mem_gb:g}"
                raise BrokerError(
                    400,
                    f"no device matches device={selector!r} {what}; "
                    f"known devices: {', '.join(sorted(self.devices)) or 'none'}",
                )
            now = self.clock()
            self._tick(now)
            lid = new_id()
            self.db.execute(
                "INSERT INTO leases (id, holder, purpose, selector, min_mem_gb, shared, mem_gb, duration_s,"
                " ttl_s, state, created_at, expires_at, paseo_agent_id, paseo_workspace_id, cwd)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lid, holder, purpose, selector, min_mem_gb, int(shared), mem_gb, duration_s, ttl_s,
                 WAITING, now, now + ttl_s, *(attribution.get(k) for k in ATTRIBUTION)),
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
        paseo_agent_id: str | None = None,
        paseo_workspace_id: str | None = None,
        cwd: str | None = None,
    ) -> dict:
        duration_s = _minutes(eta_minutes, "eta_minutes", 60 * 24 * 30)
        attribution = _attribution(paseo_agent_id=paseo_agent_id, paseo_workspace_id=paseo_workspace_id, cwd=cwd)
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
            # Fill in who holds a lease that was made without saying so, as
            # when an agent's MCP client gained attribution mid-lease. Never
            # overwrite: anyone may renew any lease.
            if not any(row[k] for k in ATTRIBUTION):
                sets.update(attribution)
            self._update(lease_id, sets)
            self._tick(now)
            return self._view(self._row(lease_id), now)

    def bump(self, lease_id: str) -> dict:
        """Move a waiting request to the front of the queue.

        It takes the next device that fits it; active leases keep theirs.
        """
        with self.lock:
            now = self.clock()
            self._tick(now)
            row = self._row(lease_id)
            if row["state"] not in LIVE_STATES:
                raise BrokerError(
                    409, f"request {lease_id} is {row['state']} ({row['end_reason']}); request a new one"
                )
            # One granted in the meantime already has what the bump was for.
            if row["state"] == WAITING:
                first = self._waiting()[0]
                if first["id"] != row["id"]:
                    self._update(lease_id, {"priority": first["priority"] + 1})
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

    def active_devices(self) -> set[str]:
        """Device ids that currently hold at least one active lease."""
        with self.lock:
            rows = self.db.execute(
                "SELECT DISTINCT device FROM leases WHERE state = ? AND device IS NOT NULL", (ACTIVE,)
            ).fetchall()
            return {r["device"] for r in rows}

    def device_loads(self) -> dict[str, dict]:
        """Per device: its leases, and the room left for shared leases."""
        with self.lock:
            now = self.clock()
            self._tick(now)
            loads = self._loads()
            out = {}
            for d in self.devices.values():
                load = loads[d.id]
                room = self._room(d, load)
                after = self._split(d, load)[1]
                out[d.id] = {
                    "shared_leases": load.shared,
                    "reserved_gb": load.reserved_gb,
                    "shared_room_gb": max(0.0, round(room, 1)) if room is not None else None,
                    # Memory that new processes use beyond what the shared
                    # holders said they need. Someone is using more than
                    # they asked for, or something unleased started.
                    "over_reserved_gb": round(after - load.reserved_gb, 1)
                    if load.shared and after > load.reserved_gb + 0.5 else None,
                }
            return out

    def snapshot(self, history: int = 25) -> dict:
        with self.lock:
            now = self.clock()
            self._tick(now)
            active = self.db.execute(
                "SELECT * FROM leases WHERE state = ? ORDER BY created_at, rowid", (ACTIVE,)
            ).fetchall()
            ended = self.db.execute(
                "SELECT * FROM leases WHERE state NOT IN (?, ?) ORDER BY ended_at DESC LIMIT ?",
                (*LIVE_STATES, history),
            ).fetchall()
            return {
                "active": [self._view(r, now) for r in active],
                "queue": [self._view(r, now) for r in self._waiting()],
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
        waiting = self._waiting()
        if waiting:
            self._grant(waiting, now)
        self.db.execute(
            "DELETE FROM leases WHERE state NOT IN (?, ?) AND ended_at < ?",
            (*LIVE_STATES, now - HISTORY_DAYS * 86400),
        )

    def _waiting(self) -> list[sqlite3.Row]:
        """The waiting requests, first in line first."""
        return self.db.execute(
            f"SELECT * FROM leases WHERE state = ? ORDER BY {QUEUE_ORDER}", (WAITING,)
        ).fetchall()

    def _grant(self, waiting: list[sqlite3.Row], now: float) -> None:
        loads = self._loads()
        # Devices a request ahead is waiting on. A later request may not
        # add a lease to one, or a stream of small shared leases could keep
        # a big request waiting forever. A device with no lease on it isn't
        # held back: what keeps the earlier request off it isn't a lease.
        held_back = set()
        for w in waiting:
            fits = [
                d for d in self.devices.values()
                if d.online and d.matches(w["selector"], self._need(w["min_mem_gb"], w["shared"], w["mem_gb"]))
            ]
            open_ = [d for d in fits if d.id not in held_back or loads[d.id].idle]
            if w["shared"]:
                rooms = {d.id: self._room(d, loads[d.id]) for d in open_}
                cands = [d for d in open_ if rooms[d.id] is not None and rooms[d.id] + 1e-9 >= w["mem_gb"]]
                # Pack onto devices that are already shared, keeping idle
                # ones free for exclusive leases; then take the tightest fit.
                key = lambda d: (loads[d.id].idle, rooms[d.id], d.order)  # noqa: E731
            else:
                cands = [d for d in open_ if loads[d.id].idle]
                # Best fit: leave the bigger devices for requests that need them.
                key = lambda d: (d.mem_gb, d.order)  # noqa: E731
            if not cands:
                held_back.update(d.id for d in fits if not loads[d.id].idle)
                continue
            pick = min(cands, key=key)
            load = loads[pick.id]
            if w["shared"]:
                load.shared += 1
                load.reserved_gb += w["mem_gb"]
            else:
                load.exclusive = True
            load.first_grant = min(load.first_grant or now, now)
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

    def _loads(self) -> defaultdict[str, Load]:
        loads: defaultdict[str, Load] = defaultdict(Load)
        for r in self.db.execute("SELECT device, shared, mem_gb, granted_at FROM leases WHERE state = ?", (ACTIVE,)):
            load = loads[r["device"]]
            if r["shared"]:
                load.shared += 1
                load.reserved_gb += r["mem_gb"] or 0
            else:
                load.exclusive = True
            if r["granted_at"] is not None:
                load.first_grant = min(load.first_grant or r["granted_at"], r["granted_at"])
        return loads

    def _split(self, d: DeviceInfo, load: Load) -> tuple[float, float]:
        """GB of d's processes that started before its leases, and after.

        Processes that started after the first lease are taken to be the
        holders'. A process with no known start time counts as before.
        """
        before = after = 0.0
        for started, gb in d.procs:
            if load.first_grant is not None and started is not None and started >= load.first_grant - GRANT_SLACK_S:
                after += gb
            else:
                before += gb
        return before, after

    def _room(self, d: DeviceInfo, load: Load) -> float | None:
        """GB a new shared lease can still have on d, or None if it can't share."""
        if load.exclusive or d.used_gb is None:
            return None
        before, after = self._split(d, load)
        # When no lease is active, the device's idle service will be stopped
        # before the new lease runs, so its memory is reclaimable. Once a lease
        # is active, any idle-service memory still on the card counts against room.
        reclaimable = d.idle_service_gb if load.idle else 0.0
        # Memory no GPU process accounts for: the driver, the OS on a
        # unified-memory Spark, and processes the config ignores.
        other = max(0.0, d.used_gb - before - after - reclaimable)
        # Holders may not have allocated their memory yet, or may use more
        # than they said. Count whichever is larger.
        return d.mem_gb - self.headroom_gb - other - before - max(load.reserved_gb, after)

    def _need(self, min_mem_gb: float, shared, mem_gb: float | None) -> float:
        """The total memory a device must have to take this request."""
        if shared:
            return max(min_mem_gb, (mem_gb or 0) + self.headroom_gb)
        return min_mem_gb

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
        v["shared"] = bool(v["shared"])
        if v["state"] == WAITING:
            earlier = itertools.takewhile(lambda w: w["id"] != row["id"], self._waiting())
            # Only count waiters that compete for at least one of my devices.
            need = self._need(row["min_mem_gb"], row["shared"], row["mem_gb"])
            mine = [d for d in self.devices.values() if d.matches(row["selector"], need)]
            ahead = sum(
                1 for e in earlier
                if not mine or any(d.matches(e["selector"], self._need(e["min_mem_gb"], e["shared"], e["mem_gb"]))
                                   for d in mine)
            )
            v["queue_position"] = ahead + 1
        if v["state"] in LIVE_STATES:
            v["expires_in_s"] = max(0.0, row["expires_at"] - now)
        v["overdue"] = bool(v["state"] == ACTIVE and v["eta"] and now > v["eta"])
        dev = self.devices.get(v["device"]) if v["device"] else None
        if dev:
            v["host"] = dev.host
            v["gpu_uuid"] = dev.uuid
            if v["shared"] and v["mem_gb"] and dev.mem_gb:
                # What to pass to vLLM's --gpu-memory-utilization or PyTorch's
                # set_per_process_memory_fraction to stay within mem_gb.
                v["mem_fraction"] = int(v["mem_gb"] / dev.mem_gb * 1000) / 1000
        return v


def _text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrokerError(400, f"{name} is required")
    value = value.strip()
    if len(value) > limit:
        raise BrokerError(400, f"{name} is longer than {limit} characters")
    return value


def _attribution(**fields) -> dict:
    """The attribution fields that were given, checked; blank means not given."""
    out = {}
    for name, limit in ATTRIBUTION.items():
        value = fields.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        out[name] = _text(value, name, limit)
    return out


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
