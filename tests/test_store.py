import pytest

from gpu_broker.store import BrokerError, DeviceInfo, Store


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def devices(**online):
    devs = [
        DeviceInfo("rtx5090", "ben-ai-server", 32, frozenset({"ben-ai-server", "local"}), order=0, uuid="GPU-a"),
        DeviceInfo("rtx5060ti", "ben-ai-server", 16, frozenset({"ben-ai-server", "local"}), order=1, uuid="GPU-b"),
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
    assert lease["host"] == "ben-ai-server"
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
