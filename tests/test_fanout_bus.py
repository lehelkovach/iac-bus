"""Fan-out / fan-in jobs on the bus, and jobs that survive a restart.

A step with ``fan_out.inputs`` is dispatched as one ordinary queue item per
input (routing, priority, retries and dead letters all apply). An ack with a
``result`` finishes a child; a dead letter fails it. The step completes when
every child is finished and ``min_success`` of them succeeded; it fails as
soon as that is out of reach (its unclaimed children are withdrawn and the
steps that needed it are skipped). Steps that depend on it receive the join.

With the SQLite store, jobs and children are kept in the database: a
restarted bus resumes the job, in-flight children stay leased to their
workers, and a child acked before the restart is never handed out again.
"""

import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
                "BUS_MAX_MESSAGES", "BUS_RETENTION_SECONDS", "BUS_FANOUT_MAX_CHILDREN"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    _unload()
    import server  # noqa: F401
    return importlib.reload(sys.modules["server"])


@pytest.fixture(params=["memory", "sqlite"])
def bus(request, monkeypatch, tmp_path):
    state = {}

    def start(**env):
        srv = _load(monkeypatch, request.param, tmp_path / "bus.db", env)
        if request.param == "memory":
            srv._bus_messages.clear()
            srv._jobs.clear()
        state["srv"] = srv
        return srv, srv.app.test_client()

    state.update(start=start, backend=request.param, db=tmp_path / "bus.db")
    yield state
    _unload()


def _post_job(client, job, expect=201):
    resp = client.post("/bus/messages", headers=SHARED,
                       json={"type": "orchestration.job", "sender": "lead", "message": {"job": job}})
    assert resp.status_code == expect, resp.get_json()
    return resp.get_json()


def _fan_job(job_id="j1", n=4, queue="work", **fan):
    fan_out = dict({"inputs": [{"n": i} for i in range(n)]}, **fan)
    return {"job_id": job_id, "steps": [
        {"id": "map", "queue": queue, "fan_out": fan_out},
        {"id": "reduce", "queue": queue, "depends_on": ["map"]},
    ]}


def _claim(client, worker="w", queue="work", lease=30):
    resp = client.post("/bus/queues/claim", headers=SHARED,
                       json={"queue": queue, "worker": worker, "lease_seconds": lease})
    assert resp.status_code in (200, 204), resp.get_json()
    return resp.get_json()["message"] if resp.status_code == 200 else None


def _ack(client, item, worker="w", result=None, expect=200):
    body = {"queue": item["queue"], "message_id": item["id"], "worker": worker, "lease_id": item["lease_id"]}
    if result is not None:
        body["result"] = result
    resp = client.post("/bus/queues/ack", headers=SHARED, json=body)
    assert resp.status_code == expect, resp.get_json()
    return resp.get_json()


def _nack(client, item, worker="w", **extra):
    body = dict({"queue": item["queue"], "message_id": item["id"], "worker": worker,
                 "lease_id": item["lease_id"]}, **extra)
    resp = client.post("/bus/queues/nack", headers=SHARED, json=body)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["message"]


def _job(client, job_id="j1", **params):
    resp = client.get(f"/bus/orchestration/jobs/{job_id}", headers=SHARED, query_string=params)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _drain_children(client, worker="w"):
    """Claim every child that is ready and ack it with {"square": n*n}."""
    done = []
    while True:
        item = _claim(client, worker)
        if item is None or item["type"] != "orchestration.child.assign":
            return done, item
        n = item["message"]["input"]["n"]
        _ack(client, item, worker, result={"square": n * n})
        done.append(n)


# --------------------------------------------------------------- fan-out / in


def test_a_fan_out_step_posts_one_ordinary_item_per_input(bus):
    _srv, client = bus["start"]()
    job = _fan_job(n=3, max_attempts=2)
    job["steps"][0].update(priority=7, metadata={"group": "mappers"})
    _post_job(client, job)
    items = client.get("/bus/messages?include_queue=true&channel=orchestration", headers=SHARED).get_json()["messages"]
    children = [m for m in items if m["type"] == "orchestration.child.assign"]
    assert len(children) == 3
    assert [c["message"]["child"] for c in children] == [{"index": i, "count": 3} for i in range(3)]
    assert [c["message"]["input"] for c in children] == [{"n": 0}, {"n": 1}, {"n": 2}]
    for child in children:
        assert child["queue"] == "work" and child["priority"] == 7 and child["group"] == "mappers"
        assert child["max_attempts"] == 2 and child["status"] == "pending"
        assert child["message"]["job_id"] == "j1" and child["message"]["step_id"] == "map"
        assert "fan_out" not in json.dumps(child["message"])  # the other inputs are not copied into each child
    view = _job(client)
    assert view["status"] == "running"
    assert view["state"]["map"]["status"] == "running"
    assert view["fan_out"]["map"]["total"] == 3 and view["fan_out"]["map"]["pending"] == 3


def test_acks_join_into_the_next_step_in_input_order(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=4))
    first = [_claim(client, f"w{i}") for i in range(4)]
    for item in reversed(first):  # finish out of order
        n = item["message"]["input"]["n"]
        reply = _ack(client, item, item["leased_by"], result={"square": n * n})
        assert reply["fan_out"] == {"job_id": "j1", "step_id": "map", "index": n, "joined": True}
    view = _job(client)
    assert view["state"]["map"]["status"] == "completed"
    assert view["fan_out"]["map"]["results"] == [{"square": n * n} for n in range(4)]
    reduce_item = _claim(client, "reducer")
    assert reduce_item["type"] == "orchestration.step.assign"
    join = reduce_item["message"]["fan_in"]["map"]
    assert join["results"] == [{"square": n * n} for n in range(4)]
    assert join["done"] == 4 and join["failed"] == 0 and join["failed_children"] == []


def test_progress_counts_while_children_are_out(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=5, min_success=3, max_attempts=1))
    a, b, c = _claim(client), _claim(client), _claim(client)
    _ack(client, a, result=1)
    _nack(client, b, requeue=False, reason="bad input")
    progress = _job(client)["fan_out"]["map"]
    assert {k: progress[k] for k in ("total", "done", "failed", "pending", "min_success")} == \
        {"total": 5, "done": 1, "failed": 1, "pending": 3, "min_success": 3}
    assert progress["failed_children"][0]["error"] == "bad input"
    assert _job(client, results="false")["fan_out"]["map"].get("results") is None
    del c


def test_default_policy_fails_the_step_withdraws_the_rest_and_skips_dependents(bus):
    srv, client = bus["start"]()
    _post_job(client, _fan_job(n=4, max_attempts=2))
    held = _claim(client, "w1")
    poison = _claim(client, "w2")
    assert _nack(client, poison, "w2", reason="poison")["status"] == "pending"
    again = _claim(client, "w2")
    assert again["id"] == poison["id"]
    assert _nack(client, again, "w2", reason="poison")["status"] == "dead"
    view = _job(client)
    assert view["state"]["map"]["status"] == "failed"
    assert "1 of 4 children failed" in view["state"]["map"]["reason"]
    assert view["state"]["reduce"]["status"] == "skipped"
    assert view["status"] == "failed"
    # nothing waits on the other three; the two nobody had claimed left the queue
    assert view["fan_out"]["map"]["canceled"] == 3
    assert _claim(client, "w3") is None
    # the child still leased finishes normally on the queue but is not joined
    late = _ack(client, held, "w1", result="late")
    assert late["fan_out"]["joined"] is False
    assert srv._store.dead_count("work") == 1


def test_min_success_completes_with_the_failed_children_listed(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=4, min_success=3, max_attempts=1))
    items = [_claim(client) for _ in range(4)]
    for item in items:
        n = item["message"]["input"]["n"]
        if n == 2:
            _nack(client, item, reason="poison")  # one attempt allowed: dead at once
        else:
            _ack(client, item, result={"square": n * n})
    view = _job(client)
    assert view["state"]["map"]["status"] == "completed"
    join = view["fan_out"]["map"]
    assert join["results"] == [{"square": 0}, {"square": 1}, None, {"square": 9}]
    assert [c["index"] for c in join["failed_children"]] == [2]
    assert _claim(client, "reducer")["message"]["fan_in"]["map"]["failed"] == 1


def test_an_oversized_result_is_refused_and_the_child_stays_leased(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=1, result_max_bytes=100))
    item = _claim(client)
    refused = _ack(client, item, result="x" * 200, expect=413)
    assert "100" in refused["error"]
    _ack(client, item, result="small")
    assert _job(client)["fan_out"]["map"]["results"] == ["small"]


def test_a_stale_lease_cannot_finish_a_child(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=1))
    item = _claim(client, "w1", lease=30)
    forged = dict(item, lease_id="not-the-lease")
    _ack(client, forged, "w1", result="forged", expect=409)
    assert _job(client)["fan_out"]["map"]["done"] == 0
    _ack(client, item, "w1", result="real")
    _ack(client, item, "w1", result="again", expect=404)
    assert _job(client)["fan_out"]["map"]["results"] == ["real"]


def test_a_child_redriven_before_the_step_resolves_is_waited_for_again(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=3, min_success=2, max_attempts=1))
    dead = _claim(client)
    _nack(client, dead, reason="flaky")
    assert _job(client)["fan_out"]["map"]["failed"] == 1
    resp = client.post("/bus/queues/redrive", headers=SHARED, json={"queue": "work", "message_ids": [dead["id"]]})
    assert resp.status_code == 200 and len(resp.get_json()["messages"]) == 1
    assert _job(client)["fan_out"]["map"]["failed"] == 0
    done, _ = _drain_children(client)
    assert sorted(done) == [0, 1, 2]
    view = _job(client)
    assert view["state"]["map"]["status"] == "completed" and view["fan_out"]["map"]["failed_children"] == []


def test_a_fan_out_step_cannot_be_marked_done_by_hand_but_can_be_aborted(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=3))
    status = {"type": "orchestration.step.status", "sender": "lead",
              "message": {"job_id": "j1", "step_id": "map", "status": "completed"}}
    resp = client.post("/bus/messages", headers=SHARED, json=status)
    assert resp.status_code == 409 and "children" in resp.get_json()["error"]
    status["message"].update(status="failed", reason="operator gave up")
    assert client.post("/bus/messages", headers=SHARED, json=status).status_code == 201
    view = _job(client)
    assert view["state"]["map"]["status"] == "failed" and view["fan_out"]["map"]["canceled"] == 3
    assert view["state"]["map"]["reason"] == "operator gave up"
    assert view["status"] == "failed" and _claim(client) is None


@pytest.mark.parametrize("fan_out, code", [
    ({"inputs": []}, 400),
    ({"inputs": list(range(6))}, 400),
    ({"inputs": [1], "min_success": 2}, 400),
])
def test_bad_fan_out_specs_are_refused(bus, fan_out, code):
    _srv, client = bus["start"](BUS_FANOUT_MAX_CHILDREN=5)
    _post_job(client, {"job_id": "bad", "steps": [{"id": "map", "fan_out": fan_out}]}, expect=code)
    assert client.get("/bus/orchestration/jobs/bad", headers=SHARED).status_code == 404


def test_reposting_a_job_id_replaces_it_and_withdraws_its_unclaimed_children(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=3))
    old = _claim(client, "w1")
    _post_job(client, _fan_job(n=2))
    late = _ack(client, old, "w1", result="old")
    assert late.get("fan_out") is None  # it belonged to the replaced job
    done, _ = _drain_children(client)
    assert sorted(done) == [0, 1]
    assert _job(client)["fan_out"]["map"]["results"] == [{"square": 0}, {"square": 1}]


def test_health_and_metrics_count_jobs_and_children(bus):
    _srv, client = bus["start"]()
    _post_job(client, _fan_job(n=2))
    _drain_children(client)
    health = client.get("/health").get_json()
    assert health["jobs_running"] == 1  # reduce is still waiting for a worker
    counters = client.get("/metrics").get_json()["counters"]
    assert counters["orchestration_children_posted"] == 2
    assert counters["orchestration_children_done"] == 2


# ------------------------------------------------------------------- restart


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_restarted_bus_resumes_the_job_without_running_a_child_twice(bus):
    srv, client = bus["start"]()
    _post_job(client, _fan_job(n=5, min_success=4, max_attempts=1))
    acked = _claim(client, "w1")
    _ack(client, acked, "w1", result={"square": acked["message"]["input"]["n"] ** 2})
    in_flight = _claim(client, "w2", lease=60)
    poison = _claim(client, "w3")
    _nack(client, poison, "w3", reason="poison")

    srv, client = bus["start"]()  # the process restarts on the same file
    view = _job(client)
    assert view["status"] == "running" and view["state"]["map"]["status"] == "running"
    fan = view["fan_out"]["map"]
    assert (fan["done"], fan["failed"], fan["pending"]) == (1, 1, 3)
    # the in-flight child is still leased to its worker, who can finish it
    n = in_flight["message"]["input"]["n"]
    assert _ack(client, in_flight, "w2", result={"square": n * n})["fan_out"]["joined"] is True
    done, reduce_item = _drain_children(client, "w4")
    finished = sorted(done + [n, acked["message"]["input"]["n"]])
    assert len(done) == 2 and len(set(finished)) == 4  # nobody got a child twice
    assert poison["message"]["input"]["n"] not in finished
    assert reduce_item["type"] == "orchestration.step.assign"
    join = reduce_item["message"]["fan_in"]["map"]
    assert join["done"] == 4 and [c["index"] for c in join["failed_children"]] == [poison["message"]["input"]["n"]]
    status = {"type": "orchestration.step.status", "sender": "reducer",
              "message": {"job_id": "j1", "step_id": "reduce", "status": "completed"}}
    assert client.post("/bus/messages", headers=SHARED, json=status).status_code == 201
    _ack(client, reduce_item, "w4")

    srv, client = bus["start"]()
    view = _job(client)
    assert view["status"] == "completed" and view["fan_out"]["map"]["done"] == 4
    assert _claim(client, "w5") is None


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_restart_repairs_what_a_crash_left_half_done(bus):
    """A child whose item vanished before it was finished is posted again
    (same id); a child dead-lettered while its job record missed it is
    counted as failed; nothing that was acked comes back."""
    srv, client = bus["start"]()
    _post_job(client, _fan_job(n=3, min_success=1))
    child_ids = [row["message_id"] for row in srv._store.jobs.load_children()]
    acked = _claim(client)
    _ack(client, acked, result="ok")
    lost = next(i for i in child_ids if i != acked["id"])
    killed = next(i for i in child_ids if i not in (acked["id"], lost))
    conn = srv._store._conn
    conn.execute("DELETE FROM messages WHERE id=?", (lost,))
    conn.execute("UPDATE messages SET status='dead', dead_at=1 WHERE id=?", (killed,))
    conn.commit()

    srv, client = bus["start"]()
    assert srv._store.get_message(lost) is not None and srv._store.get_message(acked["id"]) is None
    view = _job(client)
    assert (view["fan_out"]["map"]["done"], view["fan_out"]["map"]["failed"]) == (1, 1)
    again = _claim(client)
    assert again["id"] == lost
    _ack(client, again, result="ok")
    assert _job(client)["state"]["map"]["status"] == "completed"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_plain_jobs_survive_a_restart_too(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "plain", "steps": [
        {"id": "design", "queue": "work"}, {"id": "impl", "queue": "work", "depends_on": ["design"]}]})
    assert _claim(client)["message"]["step"]["id"] == "design"
    srv, client = bus["start"]()
    status = {"type": "orchestration.step.status", "sender": "w",
              "message": {"job_id": "plain", "step_id": "design", "status": "completed"}}
    assert client.post("/bus/messages", headers=SHARED, json=status).status_code == 201
    assert _claim(client)["message"]["step"]["id"] == "impl"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_database_from_an_older_bus_gets_the_job_tables(bus):
    conn = sqlite3.connect(str(bus["db"]))
    conn.executescript("""
        CREATE TABLE messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, ts REAL NOT NULL,
            channel TEXT NOT NULL, queue TEXT NOT NULL DEFAULT '', ttl_seconds REAL, status TEXT NOT NULL,
            leased_by TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
            lease_id TEXT NOT NULL DEFAULT '', body TEXT NOT NULL);
        CREATE TABLE agents (agent_uuid TEXT PRIMARY KEY, agent_handle TEXT NOT NULL,
            registered_at REAL NOT NULL, record TEXT NOT NULL);
        INSERT INTO messages (id, ts, channel, queue, status, body) VALUES
            ('old-step', 999, 'orchestration', 'work', 'pending',
             '{"id":"old-step","ts":999,"channel":"orchestration","queue":"work","type":"orchestration.step.assign","message":{"job_id":"gone","step":{"id":"s"}},"status":"pending"}');
    """)
    conn.commit()
    conn.close()
    srv, client = bus["start"]()
    tables = {row[0] for row in srv._store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"orchestration_jobs", "orchestration_children"} <= tables
    old = _claim(client)  # the old item is still ordinary work; its job was never stored
    assert old["id"] == "old-step"
    _ack(client, old)
    _post_job(client, _fan_job(n=2))
    srv, client = bus["start"]()
    done, _ = _drain_children(client)
    assert sorted(done) == [0, 1] and _job(client)["state"]["map"]["status"] == "completed"


def test_memory_store_jobs_are_not_durable(monkeypatch, tmp_path):
    srv = _load(monkeypatch, "memory", tmp_path / "unused.db", {})
    assert srv._store.jobs.durable is False
    assert srv._store.jobs.load_jobs() == [] and srv._store.jobs.load_children() == []
    _unload()
