"""Queue reliability: delivery attempts, retry backoff, dead letters, redrive,
and queued work that message chatter cannot evict.

Every test runs against both stores (memory and SQLite). Time is driven
through ``server.time.time`` so leases and backoff are exact.
"""

import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _unload():
    mod = sys.modules.pop("server", None)
    if mod is not None and hasattr(mod, "_store"):
        mod._store.close()


def _load(monkeypatch, backend, db_path, env):
    monkeypatch.setenv("BUS_API_TOKEN", "")
    monkeypatch.setenv("IAC_BUS_STORE", backend)
    monkeypatch.setenv("IAC_BUS_DB", str(db_path))
    for key in ("BUS_QUEUE_MAX_ATTEMPTS", "BUS_QUEUE_RETRY_BASE_SECONDS", "BUS_QUEUE_RETRY_MAX_SECONDS",
                "BUS_QUEUE_MAX_ITEMS", "BUS_MAX_MESSAGES", "BUS_RETENTION_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    _unload()
    import server  # noqa: F401
    srv = importlib.reload(sys.modules["server"])
    srv._bus_messages.clear()
    return srv


@pytest.fixture(params=["memory", "sqlite"])
def bus(request, monkeypatch, tmp_path):
    clock = {"t": 1000.0}
    state = {}

    def start(**env):
        srv = _load(monkeypatch, request.param, tmp_path / "bus.db", env)
        monkeypatch.setattr(srv.time, "time", lambda: clock["t"])
        state["srv"] = srv
        return srv, srv.app.test_client()

    state.update(start=start, clock=clock, backend=request.param, db=tmp_path / "bus.db")
    yield state
    _unload()


def _enqueue(client, body="task", queue="work", **extra):
    resp = client.post("/bus/messages", json=dict({"channel": "work", "queue": queue, "message": body}, **extra))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["message"]


def _claim(client, worker="w", queue="work", lease=10):
    resp = client.post("/bus/queues/claim", json={"queue": queue, "worker": worker, "lease_seconds": lease})
    return resp.get_json()["message"] if resp.status_code == 200 else None


def _nack(client, msg, worker="w", **extra):
    body = dict({"queue": msg["queue"], "message_id": msg["id"], "worker": worker, "lease_id": msg["lease_id"]}, **extra)
    return client.post("/bus/queues/nack", json=body)


def test_each_delivery_counts_an_attempt(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=5)
    item = _enqueue(client)
    assert item["attempts"] == 0 and item["max_attempts"] == 5
    first = _claim(client)
    assert first["attempts"] == 1
    assert _nack(client, first).get_json()["message"]["status"] == "pending"
    assert _claim(client, worker="w2")["attempts"] == 2


def test_nacks_past_max_attempts_dead_letter_the_item(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=3)
    item = _enqueue(client, body="poison")
    for attempt in (1, 2, 3):
        claimed = _claim(client)
        assert claimed is not None and claimed["attempts"] == attempt
        resp = _nack(client, claimed, reason=f"boom {attempt}")
        assert resp.status_code == 200
    assert resp.get_json()["message"]["status"] == "dead"
    assert _claim(client) is None  # never redelivered

    dead = client.get("/bus/queues/dead?queue=work").get_json()
    assert [m["id"] for m in dead["messages"]] == [item["id"]]
    assert dead["messages"][0]["attempts"] == 3
    assert dead["messages"][0]["dead_reason"] == "max attempts reached"
    assert dead["messages"][0]["last_error"] == "boom 3"
    assert dead["count"] == 1

    events = client.get("/bus/messages?channel=queues").get_json()["messages"]
    assert [(e["type"], e["message"]["id"], e["message"]["queue"]) for e in events] == [
        ("queue.dead_lettered", item["id"], "work")]
    assert client.get("/health").get_json()["queue_dead_count"] == 1
    assert client.get("/health").get_json()["queue_pending_count"] == 0
    assert client.get("/metrics").get_json()["counters"]["queue_dead_lettered"] == 1


def test_expired_leases_count_as_attempts_and_dead_letter(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=2)
    item = _enqueue(client)
    first = _claim(client, worker="crashed-1", lease=5)
    bus["clock"]["t"] += 6
    second = _claim(client, worker="crashed-2", lease=5)
    assert second["id"] == item["id"] and second["attempts"] == 2
    assert second["lease_id"] != first["lease_id"]
    bus["clock"]["t"] += 6
    assert _claim(client, worker="w3") is None
    dead = client.get("/bus/queues/dead?queue=work").get_json()["messages"]
    assert [m["id"] for m in dead] == [item["id"]]
    assert dead[0]["last_error"] == "lease expired"
    assert client.get("/metrics").get_json()["counters"]["queue_lease_expiries"] == 2


def test_late_ack_after_redelivery_is_refused(bus):
    srv, client = bus["start"]()
    _enqueue(client)
    zombie = _claim(client, worker="zombie", lease=5)
    bus["clock"]["t"] += 6
    fresh = _claim(client, worker="healthy", lease=5)
    late = client.post("/bus/queues/ack", json={"queue": "work", "message_id": zombie["id"], "worker": "zombie",
                                                "lease_id": zombie["lease_id"]})
    assert late.status_code == 409
    ok = client.post("/bus/queues/ack", json={"queue": "work", "message_id": fresh["id"], "worker": "healthy",
                                              "lease_id": fresh["lease_id"]})
    assert ok.status_code == 200


def test_nack_without_requeue_dead_letters_instead_of_deleting(bus):
    srv, client = bus["start"]()
    item = _enqueue(client)
    claimed = _claim(client)
    resp = _nack(client, claimed, requeue=False, reason="out of scope")
    assert resp.status_code == 200
    assert resp.get_json()["message"]["status"] == "dead"
    assert _claim(client) is None
    dead = client.get("/bus/queues/dead?queue=work").get_json()["messages"]
    assert dead[0]["id"] == item["id"] and dead[0]["dead_reason"] == "rejected"
    assert dead[0]["last_error"] == "out of scope"


def test_nack_backs_off_exponentially_and_delay_seconds_overrides(bus):
    srv, client = bus["start"](BUS_QUEUE_RETRY_BASE_SECONDS=2, BUS_QUEUE_RETRY_MAX_SECONDS=5, BUS_QUEUE_MAX_ATTEMPTS=0)
    _enqueue(client)
    clock = bus["clock"]

    nacked = _nack(client, _claim(client)).get_json()["message"]  # attempt 1 -> 2s
    assert nacked["not_before"] == clock["t"] + 2
    clock["t"] += 1.9
    assert _claim(client) is None
    clock["t"] += 0.2
    second = _claim(client)
    assert second["attempts"] == 2

    _nack(client, second)  # attempt 2 -> 4s
    clock["t"] += 3.9
    assert _claim(client) is None
    clock["t"] += 0.2
    third = _claim(client)

    nacked = _nack(client, third).get_json()["message"]  # attempt 3 -> 8s capped at 5s
    assert nacked["not_before"] == clock["t"] + 5
    clock["t"] += 5.1
    fourth = _claim(client)
    assert fourth["attempts"] == 4

    _nack(client, fourth, delay_seconds=0)  # explicit: retry now
    assert _claim(client)["attempts"] == 5


def test_a_busy_hand_back_does_not_spend_an_attempt(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=2)
    _enqueue(client)
    for _ in range(5):  # e.g. its path was locked: the work was never tried
        claimed = _claim(client)
        assert claimed["attempts"] == 1
        resp = _nack(client, claimed, count_attempt=False, reason="path busy")
        assert resp.get_json()["message"]["status"] == "pending"
    assert _nack(client, _claim(client), count_attempt="no").status_code == 400


def test_default_max_attempts_is_ten(bus):
    srv, client = bus["start"]()
    assert _enqueue(client)["max_attempts"] == 10


def test_redrive_returns_dead_items_to_the_queue(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=1)
    one = _enqueue(client, body="one")
    two = _enqueue(client, body="two")
    _nack(client, _claim(client))
    _nack(client, _claim(client))
    assert client.get("/bus/queues/dead?queue=work").get_json()["count"] == 2

    resp = client.post("/bus/queues/redrive", json={"queue": "work", "message_ids": [two["id"]]})
    assert resp.status_code == 200
    assert [m["id"] for m in resp.get_json()["messages"]] == [two["id"]]
    again = _claim(client)
    assert again["id"] == two["id"] and again["attempts"] == 1 and again["redriven"] == 1
    assert [m["id"] for m in client.get("/bus/queues/dead?queue=work").get_json()["messages"]] == [one["id"]]

    everything = client.post("/bus/queues/redrive", json={"queue": "work"}).get_json()
    assert [m["id"] for m in everything["messages"]] == [one["id"]]
    assert client.get("/metrics").get_json()["counters"]["queue_redriven"] == 2
    assert client.post("/bus/queues/redrive", json={}).status_code == 400
    assert client.post("/bus/queues/redrive", json={"queue": "work", "message_ids": "x"}).status_code == 400


def test_queued_work_survives_message_cap_and_retention(bus):
    srv, client = bus["start"](BUS_MAX_MESSAGES=5, BUS_RETENTION_SECONDS=60)
    work = [_enqueue(client, body=f"job {i}") for i in range(4)]
    claimed = _claim(client)
    for i in range(20):  # chatter: lock events, status reports, logs
        client.post("/bus/messages", json={"channel": "chatter", "message": str(i)})
    chatter = client.get("/bus/messages?channel=chatter").get_json()["messages"]
    assert [m["message"] for m in chatter] == ["15", "16", "17", "18", "19"]
    bus["clock"]["t"] += 3600  # far past retention; leases lapse too
    client.post("/bus/messages", json={"channel": "chatter", "message": "late"})
    assert client.get("/bus/messages?channel=chatter").get_json()["messages"][-1]["message"] == "late"
    got = set()
    while True:
        msg = _claim(client, lease=10)
        if msg is None:
            break
        got.add(msg["id"])
    assert got == {m["id"] for m in work}
    assert claimed["id"] in got


def test_an_explicit_ttl_still_expires_a_pending_item(bus):
    srv, client = bus["start"]()
    _enqueue(client, body="stale soon", ttl_seconds=5)
    keep = _enqueue(client, body="keep")
    bus["clock"]["t"] += 10
    assert _claim(client)["id"] == keep["id"]


def test_a_full_queue_refuses_new_work_instead_of_dropping_old(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ITEMS=3)
    for i in range(3):
        _enqueue(client, body=str(i))
    full = client.post("/bus/messages", json={"channel": "work", "queue": "work", "message": "3"})
    assert full.status_code == 429
    assert "queue full" in full.get_json()["error"]
    assert client.post("/bus/messages", json={"channel": "ops", "message": "events still flow"}).status_code == 201
    msg = _claim(client)
    client.post("/bus/queues/ack", json={"queue": "work", "message_id": msg["id"], "worker": "w",
                                         "lease_id": msg["lease_id"]})
    assert client.post("/bus/messages", json={"channel": "work", "queue": "work", "message": "3"}).status_code == 201


def test_validation_of_retry_fields(bus):
    srv, client = bus["start"]()
    for bad in (0, -1, "3", 1.5, True):
        resp = client.post("/bus/messages", json={"queue": "work", "message": "x", "max_attempts": bad})
        assert resp.status_code == 400, bad
    item = _enqueue(client, max_attempts=2)
    assert item["max_attempts"] == 2
    claimed = _claim(client)
    assert _nack(client, claimed, delay_seconds=-1).status_code == 400
    assert _nack(client, claimed, delay_seconds="soon").status_code == 400
    assert client.get("/bus/queues/dead").status_code == 400


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_dead_letters_and_attempts_survive_a_restart(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=2)
    dead = _enqueue(client, body="dead")
    alive = _enqueue(client, body="alive")
    _nack(client, _claim(client))
    _nack(client, _claim(client))  # dead: attempts 2 of 2 (the other item is first in line next)
    assert _claim(client)["id"] == alive["id"]
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=2)
    dead_ids = [m["id"] for m in client.get("/bus/queues/dead?queue=work").get_json()["messages"]]
    assert len(dead_ids) == 1
    pending = client.get("/bus/messages?include_queue=true").get_json()["messages"]
    assert all("attempts" in m for m in pending if m.get("queue"))


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_sqlite_database_from_an_older_bus_is_migrated(bus):
    db = bus["db"]
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, ts REAL NOT NULL,
            channel TEXT NOT NULL, queue TEXT NOT NULL DEFAULT '', ttl_seconds REAL, status TEXT NOT NULL,
            leased_by TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
            lease_id TEXT NOT NULL DEFAULT '', body TEXT NOT NULL);
        INSERT INTO messages (id, ts, channel, queue, status, body) VALUES
            ('old1', 999, 'work', 'work', 'pending',
             '{"id":"old1","ts":999,"channel":"work","queue":"work","message":"from 0.2.0","status":"pending"}');
    """)
    conn.commit()
    conn.close()
    srv, client = bus["start"]()
    claimed = _claim(client)
    assert claimed["id"] == "old1" and claimed["attempts"] == 1
    # an item from before max_attempts existed retries without limit
    for _ in range(10):
        _nack(client, claimed)
        claimed = _claim(client)
    assert claimed["attempts"] == 11


def test_a2a_maps_dead_items_to_failed():
    from a2a_interop import FAILED, state_from_queue_status
    assert state_from_queue_status("dead") == FAILED
