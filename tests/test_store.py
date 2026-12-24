import pytest

from gpu_broker.store import BrokerError, DeviceInfo, Store


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def devices(**online):
    devs = [
        DeviceInfo("rtx5090", "gpu-server", 32, frozenset({"gpu-server", "local"}), order=0, uuid="GPU-a"),
        DeviceInfo("rtx5060ti", "gpu-server", 16, frozenset({"gpu-server", "local"}), order=1, uuid="GPU-b"),
        DeviceInfo("spark-alpha", "spark-alpha", 120, frozenset({"spark-alpha", "spark"}), order=2, uuid="GPU-c"),
        DeviceInfo("spark-bravo", "spark-bravo", 120, frozenset({"spark-bravo", "spark"}), order=3, uuid="GPU-d"),
    ]
    for d in devs:
        d.online = online.get(d.id.replace("-", "_"), True)
    return devs


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    s = Store(str(tmp_path / "b.db"), clock=clock, default_ttl_s=600, max_ttl_s=3600)
    s.set_devices(devices())
    return s


def test_free_device_is_granted_immediately(store, clock):
    lease = store.request("agent-1", "train", device="rtx5090", eta_minutes=60)
    assert lease["state"] == "active"
    assert lease["device"] == "rtx5090"
    assert lease["gpu_uuid"] == "GPU-a"
    assert lease["host"] == "gpu-server"
    assert lease["granted_at"] == clock.t
    assert lease["eta"] == clock.t + 3600
    assert lease["expires_at"] == clock.t + 600


def test_busy_device_queues_in_fifo_order_and_hands_over_on_release(store, clock):
    first = store.request("a", "x", device="rtx5090")
    clock.t += 1
    second = store.request("b", "y", device="rtx5090", eta_minutes=30)
    clock.t += 1
    third = store.request("c", "z", device="rtx5090")
    assert second["state"] == "waiting" and second["queue_position"] == 1
    assert third["queue_position"] == 2

    clock.t += 10
    released = store.release(first["id"])
    assert released["state"] == "released"
    now_second = store.get(second["id"])
    assert now_second["state"] == "active" and now_second["device"] == "rtx5090"
    # The ETA counts from the grant, not from when the request was made.
    assert now_second["eta"] == clock.t + 30 * 60
    assert store.get(third["id"])["queue_position"] == 1


def test_any_uses_best_fit(store):
    small = store.request("a", "embeddings", device="any", min_mem_gb=8)
    assert small["device"] == "rtx5060ti"
    mid = store.request("b", "27b", device="any", min_mem_gb=20)
    assert mid["device"] == "rtx5090"
    big = store.request("c", "70b", device="any", min_mem_gb=64)
    assert big["device"] == "spark-alpha"


def test_tags_and_lists_select_devices(store):
    a = store.request("a", "x", device="spark")
    b = store.request("b", "x", device="spark")
    assert {a["device"], b["device"]} == {"spark-alpha", "spark-bravo"}
    c = store.request("c", "x", device="spark")
    assert c["state"] == "waiting"
    d = store.request("d", "x", device="rtx5060ti,spark-bravo")
    assert d["device"] == "rtx5060ti"


def test_queued_any_request_does_not_block_later_specific_one(store, clock):
    store.request("a", "x", device="spark-alpha")
    clock.t += 1
    waiting = store.request("b", "x", device="spark-alpha")
    clock.t += 1
    other = store.request("c", "x", device="rtx5090")
    assert waiting["state"] == "waiting"
    assert other["state"] == "active"


def test_earlier_waiter_wins_over_later_one_for_same_device(store, clock):
    holder = store.request("a", "x", device="rtx5090")
    clock.t += 1
    any_big = store.request("b", "x", device="any", min_mem_gb=24)  # gets a spark right away
    assert any_big["device"] == "spark-alpha"
    clock.t += 1
    w1 = store.request("c", "x", device="rtx5090")
    clock.t += 1
    w2 = store.request("d", "x", device="local", min_mem_gb=20)
    store.release(holder["id"])
    assert store.get(w1["id"])["state"] == "active"
    assert store.get(w2["id"])["state"] == "waiting"


def test_no_queue_fails_without_leaving_a_row(store):
    store.request("a", "x", device="rtx5090")
    with pytest.raises(BrokerError) as e:
        store.request("b", "x", device="rtx5090", queue=False)
    assert e.value.status == 409
    assert store.snapshot()["queue"] == []


def test_unknown_device_or_impossible_memory_is_rejected(store):
    with pytest.raises(BrokerError) as e:
        store.request("a", "x", device="h100")
    assert e.value.status == 400
    with pytest.raises(BrokerError):
        store.request("a", "x", device="any", min_mem_gb=500)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"holder": "", "purpose": "x"},
        {"holder": "a", "purpose": "  "},
        {"holder": "a", "purpose": "x", "eta_minutes": -5},
        {"holder": "a", "purpose": "x", "ttl_minutes": 0},
        {"holder": "a", "purpose": "x", "ttl_minutes": 10_000},
        {"holder": "a", "purpose": "x", "min_mem_gb": "lots"},
        {"holder": "a" * 500, "purpose": "x"},
    ],
)
def test_bad_input_is_rejected(store, kwargs):
    with pytest.raises(BrokerError) as e:
        store.request(**kwargs)
    assert e.value.status == 400


def test_unrenewed_lease_expires_and_next_waiter_gets_device(store, clock):
    first = store.request("dead-agent", "x", device="rtx5090", ttl_minutes=5)
    clock.t += 1
    waiter = store.request("b", "y", device="rtx5090", ttl_minutes=60)
    clock.t += 5 * 60
    store.tick()
    gone = store.get(first["id"])
    assert gone["state"] == "expired"
    assert "not renewed" in gone["end_reason"]
    assert store.get(waiter["id"])["state"] == "active"


def test_renew_keeps_lease_alive_and_updates_eta(store, clock):
    lease = store.request("a", "x", device="rtx5090", ttl_minutes=5)
    for _ in range(5):
        clock.t += 4 * 60
        lease = store.renew(lease["id"])
    assert lease["state"] == "active"
    lease = store.renew(lease["id"], eta_minutes=15, ttl_minutes=20, purpose="eval now")
    assert lease["eta"] == clock.t + 15 * 60
    assert lease["expires_at"] == clock.t + 20 * 60
    assert lease["purpose"] == "eval now"
    assert lease["overdue"] is False
    clock.t += 16 * 60
    assert store.get(lease["id"])["overdue"] is True


def test_waiting_request_expires_without_renewal(store, clock):
    store.request("a", "x", device="rtx5090", ttl_minutes=60)
    w = store.request("b", "y", device="rtx5090", ttl_minutes=5)
    clock.t += 4 * 60
    assert store.renew(w["id"])["state"] == "waiting"
    clock.t += 6 * 60
    store.tick()
    assert store.get(w["id"])["state"] == "expired"


def test_renew_of_ended_lease_is_conflict(store):
    lease = store.request("a", "x", device="rtx5090")
    store.release(lease["id"])
    with pytest.raises(BrokerError) as e:
        store.renew(lease["id"])
    assert e.value.status == 409
    # Releasing again is harmless.
    assert store.release(lease["id"])["state"] == "released"


def test_release_of_waiting_request_cancels_it(store):
    store.request("a", "x", device="rtx5090")
    w = store.request("b", "y", device="rtx5090")
    assert store.release(w["id"])["state"] == "cancelled"


def test_unknown_id_is_404(store):
    with pytest.raises(BrokerError) as e:
        store.get("L-00000000")
    assert e.value.status == 404


def test_offline_devices_are_not_granted(store):
    store.set_devices(devices(spark_alpha=False))
    a = store.request("a", "x", device="spark-alpha")
    assert a["state"] == "waiting"
    store.set_devices(devices())
    store.tick()
    assert store.get(a["id"])["state"] == "active"


def test_state_survives_restart_with_grace(tmp_path, clock):
    path = str(tmp_path / "b.db")
    s1 = Store(path, clock=clock, default_ttl_s=600)
    s1.set_devices(devices())
    lease = s1.request("a", "x", device="rtx5090", ttl_minutes=5)
    s1.db.close()
    clock.t += 4 * 60 + 50  # daemon was down; 10s of TTL left
    s2 = Store(path, clock=clock, default_ttl_s=600, startup_grace_s=300)
    s2.set_devices(devices())
    clock.t += 60
    got = s2.get(lease["id"])
    assert got["state"] == "active"
    assert got["expires_in_s"] == pytest.approx(240)


def test_snapshot_lists_active_queue_and_history(store):
    a = store.request("a", "x", device="rtx5090")
    store.request("b", "y", device="rtx5090")
    c = store.request("c", "z", device="rtx5060ti")
    store.release(c["id"])
    snap = store.snapshot()
    assert [l["id"] for l in snap["active"]] == [a["id"]]
    assert [q["holder"] for q in snap["queue"]] == ["b"]
    assert [h["id"] for h in snap["history"]] == [c["id"]]


def test_queue_position_counts_only_competing_waiters(store, clock):
    store.request("a", "x", device="rtx5090")
    store.request("b", "x", device="spark")
    store.request("c", "x", device="spark")
    clock.t += 1
    spark_waiter = store.request("d", "x", device="spark")
    clock.t += 1
    gpu_waiter = store.request("e", "x", device="rtx5090")
    clock.t += 1
    any_waiter = store.request("f", "x", device="any", min_mem_gb=24)
    assert spark_waiter["queue_position"] == 1
    assert gpu_waiter["queue_position"] == 1
    assert any_waiter["queue_position"] == 3


def test_bump_moves_a_request_to_the_front(store, clock):
    holder = store.request("a", "x", device="rtx5090")
    waiters = []
    for name in "bcd":
        clock.t += 1
        waiters.append(store.request(name, "x", device="rtx5090")["id"])
    b, c, d = waiters
    assert store.bump(c)["queue_position"] == 1
    # The latest bump goes first; the rest keep their order.
    assert store.bump(d)["queue_position"] == 1
    assert [q["id"] for q in store.snapshot()["queue"]] == [d, c, b]
    assert [store.get(i)["queue_position"] for i in (d, c, b)] == [1, 2, 3]
    # The active lease is left alone, and a new request goes to the back.
    assert store.get(holder["id"])["state"] == "active"
    clock.t += 1
    assert store.request("e", "x", device="rtx5090")["queue_position"] == 4
    store.release(holder["id"])
    assert store.get(d)["state"] == "active"
    assert store.get(c)["state"] == store.get(b)["state"] == "waiting"


def test_bump_only_applies_to_live_requests(store):
    a = store.request("a", "x", device="rtx5090")
    b = store.request("b", "x", device="rtx5090")
    assert store.bump(a["id"])["state"] == "active"
    store.release(b["id"])
    with pytest.raises(BrokerError) as e:
        store.bump(b["id"])
    assert e.value.status == 409
    with pytest.raises(BrokerError) as e:
        store.bump("L-deadbeef")
    assert e.value.status == 404


# -- shared leases ---------------------------------------------------------


def live(used=None, procs=(), **online):
    """devices() with live memory: used GB per device id, procs per device id."""
    devs = devices(**online)
    for d in devs:
        d.used_gb = (used or {}).get(d.id, 0.5)
        d.procs = tuple(dict(procs).get(d.id, ()))
    return devs


@pytest.fixture
def shared_store(tmp_path, clock):
    s = Store(str(tmp_path / "b.db"), clock=clock, default_ttl_s=600, max_ttl_s=3600, headroom_gb=2)
    s.set_devices(live())
    return s


def test_shared_leases_fill_a_device_and_queue_the_rest(shared_store, clock):
    s = shared_store
    a = s.request("a", "x", device="rtx5090", shared=True, mem_gb=12)
    b = s.request("b", "x", device="rtx5090", shared=True, mem_gb=12)
    assert a["state"] == b["state"] == "active" and a["shared"] and b["device"] == "rtx5090"
    assert a["mem_fraction"] == 0.375
    # 32 - 2 headroom - 0.5 in use - 24 reserved leaves 5.5.
    assert s.device_loads()["rtx5090"]["shared_room_gb"] == 5.5
    c = s.request("c", "x", device="rtx5090", shared=True, mem_gb=6)
    assert c["state"] == "waiting"
    clock.t += 1
    s.release(a["id"])
    assert s.get(c["id"])["state"] == "active"


def test_shared_and_exclusive_leases_do_not_mix(shared_store):
    s = shared_store
    ex = s.request("a", "x", device="rtx5090")
    assert s.request("b", "x", device="rtx5090", shared=True, mem_gb=2)["state"] == "waiting"
    s.release(ex["id"])
    s.request("c", "x", device="rtx5060ti", shared=True, mem_gb=2)
    assert s.request("d", "x", device="rtx5060ti")["state"] == "waiting"


def test_shared_lease_packs_onto_a_shared_device(shared_store):
    s = shared_store
    first = s.request("a", "x", device="local", shared=True, mem_gb=4)
    assert first["device"] == "rtx5060ti"  # tightest fit
    second = s.request("b", "x", device="local", shared=True, mem_gb=4)
    assert second["device"] == "rtx5060ti"  # not the idle 5090
    # Doesn't fit next to them; the idle 5090 has room.
    assert s.request("c", "x", device="local", shared=True, mem_gb=8)["device"] == "rtx5090"


def test_sharing_is_opt_in_and_validated(shared_store):
    s = shared_store
    assert s.request("a", "x", device="rtx5090", shared=True, mem_gb=1)["shared"] is True
    assert s.request("b", "x", device="rtx5060ti")["shared"] is False
    with pytest.raises(BrokerError) as e:
        s.request("c", "x", device="any", mem_gb=2)
    assert e.value.status == 400 and "shared=true" in e.value.message
    for kwargs in ({"shared": True}, {"shared": False, "mem_gb": 2}, {"shared": True, "mem_gb": 0},
                   {"shared": True, "mem_gb": 119, "device": "rtx5090"}):
        with pytest.raises(BrokerError) as e:
            s.request("c", "x", **{"device": "any", **kwargs})
        assert e.value.status == 400, kwargs


def test_bumped_shared_lease_can_pass_an_exclusive_waiter(shared_store, clock):
    s = shared_store
    s.request("a", "x", device="rtx5090", shared=True, mem_gb=2)
    clock.t += 1
    big = s.request("b", "x", device="rtx5090")
    clock.t += 1
    late = s.request("c", "x", device="rtx5090", shared=True, mem_gb=2)
    assert late["state"] == "waiting"
    # Only the exclusive waiter ahead of it kept it off the device.
    assert s.bump(late["id"])["state"] == "active"
    assert s.get(big["id"])["state"] == "waiting"


def test_exclusive_waiter_is_not_overtaken_by_later_shared_leases(shared_store, clock):
    s = shared_store
    small = s.request("a", "x", device="rtx5090", shared=True, mem_gb=2)
    clock.t += 1
    big = s.request("b", "x", device="rtx5090")
    assert big["state"] == "waiting"
    clock.t += 1
    late = s.request("c", "x", device="rtx5090", shared=True, mem_gb=2)
    assert late["state"] == "waiting" and late["queue_position"] == 2
    # Somewhere else is still fine.
    assert s.request("d", "x", device="rtx5060ti", shared=True, mem_gb=2)["state"] == "active"
    s.release(small["id"])
    assert s.get(big["id"])["state"] == "active"
    assert s.get(late["id"])["state"] == "waiting"


def test_unleased_memory_leaves_less_room(shared_store, clock):
    s = shared_store
    # A vLLM service holds 26 GB of the 5090, and the driver 0.5 GB more.
    s.set_devices(live(used={"rtx5090": 26.5}, procs={"rtx5090": [(clock.t - 3600, 26.0)]}))
    assert s.device_loads()["rtx5090"]["shared_room_gb"] == 3.5
    big = s.request("a", "x", device="rtx5090", shared=True, mem_gb=8)
    assert big["state"] == "waiting"
    # The device has no lease, so that waiter doesn't hold it back from an
    # exclusive request: the lease is a promise, as before.
    assert s.request("b", "x", device="rtx5090")["state"] == "active"


def test_holders_memory_counts_once(shared_store, clock):
    s = shared_store
    a = s.request("a", "x", device="rtx5090", shared=True, mem_gb=10)
    clock.t += 60
    # The holder's job started after the grant and uses 6 of its 10 GB.
    s.set_devices(live(used={"rtx5090": 6.5}, procs={"rtx5090": [(clock.t - 30, 6.0)]}))
    load = s.device_loads()["rtx5090"]
    assert load["shared_room_gb"] == 32 - 2 - 0.5 - 10
    assert load["over_reserved_gb"] is None
    # Now it uses 14 GB, more than it asked for.
    s.set_devices(live(used={"rtx5090": 14.5}, procs={"rtx5090": [(clock.t - 30, 14.0)]}))
    load = s.device_loads()["rtx5090"]
    assert load["shared_room_gb"] == 32 - 2 - 0.5 - 14
    assert load["over_reserved_gb"] == 4
    s.release(a["id"])


def test_no_live_memory_means_no_shared_grant(shared_store):
    s = shared_store
    devs = live()
    devs[0].used_gb = None
    s.set_devices(devs)
    assert s.request("a", "x", device="rtx5090", shared=True, mem_gb=2)["state"] == "waiting"


def test_old_database_gets_the_new_columns(tmp_path, clock):
    import sqlite3

    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE leases (id TEXT PRIMARY KEY, holder TEXT NOT NULL, purpose TEXT NOT NULL,"
        " selector TEXT NOT NULL, min_mem_gb REAL NOT NULL DEFAULT 0, duration_s REAL, ttl_s REAL NOT NULL,"
        " state TEXT NOT NULL, device TEXT, created_at REAL NOT NULL, granted_at REAL, eta REAL,"
        " expires_at REAL NOT NULL, ended_at REAL, end_reason TEXT);"
        f"INSERT INTO leases VALUES ('L-00000001','a','x','rtx5090',0,NULL,600,'active','rtx5090',"
        f"{clock.t},{clock.t},NULL,{clock.t + 600},NULL,NULL);"
    )
    db.commit()
    db.close()
    s = Store(path, clock=clock)
    s.set_devices(live())
    assert s.get("L-00000001")["shared"] is False
    assert s.request("b", "x", device="rtx5090", shared=True, mem_gb=2)["state"] == "waiting"


def test_previous_release_database_gains_attribution_without_data_loss(tmp_path, clock):
    import sqlite3

    # The schema as of the release that added shared leases.
    path = str(tmp_path / "prev.db")
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE leases (id TEXT PRIMARY KEY, holder TEXT NOT NULL, purpose TEXT NOT NULL,"
        " selector TEXT NOT NULL, min_mem_gb REAL NOT NULL DEFAULT 0, shared INTEGER NOT NULL DEFAULT 0,"
        " mem_gb REAL, duration_s REAL, ttl_s REAL NOT NULL, state TEXT NOT NULL, device TEXT,"
        " created_at REAL NOT NULL, granted_at REAL, eta REAL, expires_at REAL NOT NULL, ended_at REAL,"
        " end_reason TEXT);"
        f"INSERT INTO leases VALUES ('L-00000001','qwen4-expert-study-p2','vllm','rtx5090',0,0,NULL,NULL,600,"
        f"'active','rtx5090',{clock.t},{clock.t},NULL,{clock.t + 600},NULL,NULL);"
    )
    db.commit()
    db.close()
    s = Store(path, clock=clock)
    s.set_devices(devices())
    old = s.get("L-00000001")
    assert old["holder"] == "qwen4-expert-study-p2" and old["state"] == "active"
    assert old["paseo_agent_id"] is None and old["paseo_workspace_id"] is None and old["cwd"] is None
    # Opening it again doesn't try to add the columns twice.
    Store(path, clock=clock)


def test_lease_records_attribution(store):
    lease = store.request("agent-1", "train", device="rtx5090", paseo_agent_id=" agent-123 ",
                          paseo_workspace_id="wks_1", cwd="/home/a/.paseo/worktrees/p/w")
    assert lease["paseo_agent_id"] == "agent-123"
    assert lease["paseo_workspace_id"] == "wks_1"
    assert lease["cwd"] == "/home/a/.paseo/worktrees/p/w"
    assert store.snapshot()["active"][0]["paseo_workspace_id"] == "wks_1"

    plain = store.request("cli", "train", device="rtx5060ti", paseo_agent_id="", cwd=None)
    assert plain["state"] == "active"
    assert plain["paseo_agent_id"] is None and plain["cwd"] is None

    with pytest.raises(BrokerError):
        store.request("x", "y", device="spark", cwd="/" * 1001)


def test_renew_fills_in_missing_attribution_but_never_overwrites(store):
    lease = store.request("agent-1", "train", device="rtx5090")
    renewed = store.renew(lease["id"], paseo_agent_id="agent-123", paseo_workspace_id="wks_1")
    assert renewed["paseo_agent_id"] == "agent-123" and renewed["paseo_workspace_id"] == "wks_1"
    renewed = store.renew(lease["id"], paseo_agent_id="someone-else", cwd="/tmp")
    assert renewed["paseo_agent_id"] == "agent-123" and renewed["cwd"] is None
