"""Priority on queue items: higher first, FIFO within a priority.

``priority`` is an integer in [PRIORITY_MIN, PRIORITY_MAX] (default 0). A
claim takes the highest-priority ready item routed to the caller, oldest
first among equals. Priority stays with the item through nacks, lease
expiry, dead-lettering and redrive. Every server test runs against both
stores; old SQLite files get the column (backfilled from the JSON body) and
an index for the claim order.
"""

import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import store as store_mod  # noqa: E402
from store import Audience, MemoryStore, SqliteStore  # noqa: E402

SHARED = {"Authorization": "Bearer shared-secret"}


def _unload():
    mod = sys.modules.pop("server", None)
    if mod is not None and hasattr(mod, "_store"):
        mod._store.close()


def _load(monkeypatch, backend, db_path, env):
    monkeypatch.setenv("BUS_API_TOKEN", "shared-secret")
    monkeypatch.setenv("IAC_BUS_STORE", backend)
    monkeypatch.setenv("IAC_BUS_DB", str(db_path))
    for key in ("BUS_QUEUE_MAX_ATTEMPTS", "BUS_QUEUE_RETRY_BASE_SECONDS", "BUS_REQUIRE_RUN_TOKEN",
                "BUS_MAX_MESSAGES", "BUS_RETENTION_SECONDS"):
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


def _enqueue(client, body, queue="work", **extra):
    resp = client.post("/bus/messages", headers=SHARED,
                       json=dict({"channel": "work", "queue": queue, "message": body}, **extra))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["message"]


def _claim(client, worker="w", queue="work", lease=10, headers=SHARED):
    resp = client.post("/bus/queues/claim", headers=headers,
                       json={"queue": queue, "worker": worker, "lease_seconds": lease})
    assert resp.status_code in (200, 204), resp.get_json()
    return resp.get_json()["message"] if resp.status_code == 200 else None


def _nack(client, msg, worker="w", **extra):
    body = dict({"queue": msg["queue"], "message_id": msg["id"], "worker": worker, "lease_id": msg["lease_id"]},
                **extra)
    resp = client.post("/bus/queues/nack", headers=SHARED, json=body)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["message"]


def _drain(client, worker="w"):
    order = []
    while True:
        msg = _claim(client, worker)
        if msg is None:
            return order
        order.append(msg["message"])


def test_higher_priority_is_claimed_first_and_fifo_within_a_priority(bus):
    srv, client = bus["start"]()
    _enqueue(client, "low-1", priority=-5)
    _enqueue(client, "plain-1")
    _enqueue(client, "urgent-1", priority=9)
    _enqueue(client, "plain-2", priority=0)
    _enqueue(client, "urgent-2", priority=9)
    _enqueue(client, "high-1", priority=3)
    assert _drain(client) == ["urgent-1", "urgent-2", "high-1", "plain-1", "plain-2", "low-1"]


def test_priority_defaults_to_zero_and_is_echoed(bus):
    srv, client = bus["start"]()
    assert _enqueue(client, "x")["priority"] == 0
    assert _enqueue(client, "y", priority=7)["priority"] == 7
    assert _claim(client)["priority"] == 7


@pytest.mark.parametrize("bad", [True, 1.5, "3", 101, -101, 10 ** 12])
def test_priority_must_be_a_bounded_integer(bus, bad):
    srv, client = bus["start"]()
    resp = client.post("/bus/messages", headers=SHARED,
                       json={"channel": "work", "queue": "work", "message": "x", "priority": bad})
    assert resp.status_code == 400
    assert any("priority" in d for d in resp.get_json()["details"])
    assert srv.PRIORITY_MIN == -100 and srv.PRIORITY_MAX == 100


def test_bounds_are_inclusive(bus):
    srv, client = bus["start"]()
    _enqueue(client, "bottom", priority=srv.PRIORITY_MIN)
    _enqueue(client, "top", priority=srv.PRIORITY_MAX)
    assert _drain(client) == ["top", "bottom"]


def test_a_nacked_item_keeps_its_priority_and_its_place(bus):
    srv, client = bus["start"]()
    _enqueue(client, "plain")
    _enqueue(client, "urgent", priority=5)
    first = _claim(client)
    assert first["message"] == "urgent"
    back = _nack(client, first, reason="flaky")
    assert back["priority"] == 5 and back["status"] == "pending"
    _enqueue(client, "urgent-later", priority=5)
    # still ahead of plain, and ahead of the urgent item posted after it
    assert _drain(client) == ["urgent", "urgent-later", "plain"]


def test_an_expired_lease_keeps_its_priority(bus):
    srv, client = bus["start"]()
    _enqueue(client, "plain")
    _enqueue(client, "urgent", priority=4)
    assert _claim(client, lease=5)["message"] == "urgent"
    bus["clock"]["t"] += 6  # the worker vanished; the lease runs out
    again = _claim(client)
    assert again["message"] == "urgent" and again["priority"] == 4 and again["attempts"] == 2


def test_dead_letters_and_redrive_keep_priority(bus):
    srv, client = bus["start"]()
    _enqueue(client, "plain")
    _enqueue(client, "urgent", priority=8)
    dead = _nack(client, _claim(client), requeue=False, reason="no")
    assert dead["status"] == "dead" and dead["priority"] == 8
    listed = client.get("/bus/queues/dead?queue=work", headers=SHARED).get_json()["messages"]
    assert [m["priority"] for m in listed] == [8]
    _enqueue(client, "plain-2")
    resp = client.post("/bus/queues/redrive", headers=SHARED, json={"queue": "work"})
    assert resp.get_json()["messages"][0]["priority"] == 8
    assert _drain(client) == ["urgent", "plain", "plain-2"]


def test_a_delayed_high_priority_item_does_not_block_lower_ready_work(bus):
    srv, client = bus["start"]()
    _enqueue(client, "plain")
    _enqueue(client, "urgent", priority=9)
    _nack(client, _claim(client), delay_seconds=30)
    assert _claim(client)["message"] == "plain"  # urgent is backing off, plain is ready
    bus["clock"]["t"] += 31
    assert _claim(client)["message"] == "urgent"


def test_priority_respects_routing(bus):
    srv, client = bus["start"]()
    resp = client.post("/agents/register", headers=SHARED, json={"handle": "carol"})
    carol = {"Authorization": "Bearer " + resp.get_json()["run_token"]}
    _enqueue(client, "bob's urgent", priority=9, recipient="bob")
    _enqueue(client, "anyone's plain")
    _enqueue(client, "carol's high", priority=2, recipient="carol")
    assert _claim(client, headers=carol)["message"] == "carol's high"
    assert _claim(client, headers=carol)["message"] == "anyone's plain"
    assert _claim(client, headers=carol) is None


def test_orchestration_steps_carry_priority_into_the_queue(bus):
    srv, client = bus["start"]()
    job = {"job_id": "j1", "steps": [{"id": "slow", "queue": "build"},
                                     {"id": "fast", "queue": "build", "priority": 6}]}
    resp = client.post("/bus/messages", headers=SHARED,
                       json={"channel": "orchestration", "type": "orchestration.job", "message": {"job": job}})
    assert resp.status_code == 201
    first = _claim(client, queue="build")
    assert first["message"]["step"]["id"] == "fast" and first["priority"] == 6


def test_orchestration_priority_is_clamped_to_the_bounds(bus):
    srv, client = bus["start"]()
    job = {"job_id": "j2", "steps": [{"id": "huge", "queue": "build", "priority": 10 ** 6}]}
    resp = client.post("/bus/messages", headers=SHARED,
                       json={"channel": "orchestration", "type": "orchestration.job", "message": {"job": job}})
    assert resp.status_code == 201
    assert _claim(client, queue="build")["priority"] == srv.PRIORITY_MAX


# ------------------------------------------------------------- stores


def _item(i, priority=None, queue="q", **extra):
    msg = {"id": f"m{i}", "ts": 1000.0 + i, "channel": "c", "queue": queue, "message": i, "status": "pending",
           "leased_by": "", "lease_until": 0, "lease_id": "", "attempts": 0, "max_attempts": 0, "not_before": 0}
    if priority is not None:
        msg["priority"] = priority
    msg.update(extra)
    return msg


@pytest.mark.parametrize("make", [lambda p: MemoryStore(), lambda p: SqliteStore(str(p / "s.db"))])
def test_both_stores_order_claims_the_same_way(tmp_path, make):
    store = make(tmp_path)
    for i, priority in enumerate([None, 2, -1, 2, 0, 5]):
        store.add_message(_item(i, priority))
    store.add_message(_item(9, 99, queue="other"))
    order = []
    while True:
        msg = store.claim_queue("q", "w", 10, 2000.0, audience=Audience())
        if msg is None:
            break
        order.append(msg["id"])
    assert order == ["m5", "m1", "m3", "m0", "m4", "m2"]
    store.close()


def test_sqlite_has_an_index_for_the_claim_order(tmp_path):
    store = SqliteStore(str(tmp_path / "s.db"))
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE queue=? AND status=? AND not_before <= ? "
        "ORDER BY priority DESC, seq ASC LIMIT 1", ("q", "pending", 1.0)).fetchall()
    text = " ".join(str(tuple(row)) for row in plan)
    assert "idx_messages_claim" in text and "TEMP B-TREE" not in text
    store.close()


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_sqlite_database_from_an_older_bus_gets_the_priority_column(bus):
    conn = sqlite3.connect(str(bus["db"]))
    conn.executescript("""
        CREATE TABLE messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, ts REAL NOT NULL,
            channel TEXT NOT NULL, queue TEXT NOT NULL DEFAULT '', ttl_seconds REAL, status TEXT NOT NULL,
            leased_by TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
            lease_id TEXT NOT NULL DEFAULT '', not_before REAL NOT NULL DEFAULT 0,
            dead_at REAL NOT NULL DEFAULT 0, recipient TEXT NOT NULL DEFAULT '',
            route_group TEXT NOT NULL DEFAULT '', sender TEXT NOT NULL DEFAULT '', body TEXT NOT NULL);
        INSERT INTO messages (id, ts, channel, queue, status, body) VALUES
            ('old-plain', 998, 'work', 'work', 'pending',
             '{"id":"old-plain","ts":998,"channel":"work","queue":"work","message":"plain","priority":0,"status":"pending"}'),
            ('old-urgent', 999, 'work', 'work', 'pending',
             '{"id":"old-urgent","ts":999,"channel":"work","queue":"work","message":"urgent","priority":7,"status":"pending"}'),
            ('old-junk', 999.5, 'work', 'work', 'pending',
             '{"id":"old-junk","ts":999.5,"channel":"work","queue":"work","message":"junk","priority":"high","status":"pending"}');
    """)
    conn.commit()
    conn.close()
    srv, client = bus["start"]()
    columns = {row[1] for row in srv._store._conn.execute("PRAGMA table_info(messages)")}
    indexes = {row[1] for row in srv._store._conn.execute("PRAGMA index_list(messages)")}
    assert "priority" in columns and "idx_messages_claim" in indexes
    assert _drain(client) == ["urgent", "plain", "junk"]


def test_store_module_exports_the_bounds():
    assert store_mod.PRIORITY_MIN == -100 and store_mod.PRIORITY_MAX == 100
