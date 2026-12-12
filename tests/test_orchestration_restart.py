"""Plain orchestration steps that survive a restart, and time gates kept by a timer.

A plain step's queue item has an id derived from the job and the step, like a
fan-out child's. The job record says which item each dispatched step has and
whether it was acked (the ack and that note are one transaction). A restarted
bus reconciles each open step with the queue: an item still pending or
leased stays as it is, a dead-lettered one fails the step (its dependents are
skipped), a missing one that was never acked is posted again under the same
id. An acked item never comes back, so no step is handed out twice because
of a restart. A plain step's item dead-lettered while the bus runs fails the
step too, instead of leaving the job running forever.

Time gates (``not_before_ts``, ``depends_on[].min_delay_seconds``, and step
``deadline_ts``) are kept by one background timer: a gated step is
dispatched when its time comes, with no other job event needed, on both
stores and after a restart.
"""

import importlib
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SHARED = {"Authorization": "Bearer shared-secret"}


def _unload():
    mod = sys.modules.pop("server", None)
    if mod is not None and hasattr(mod, "_store"):
        timer = getattr(mod, "_job_timer", None)
        if timer is not None:
            timer.stop()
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


def _status(client, job_id, step_id, status="completed"):
    resp = client.post("/bus/messages", headers=SHARED, json={
        "type": "orchestration.step.status", "sender": "w",
        "message": {"job_id": job_id, "step_id": step_id, "status": status}})
    assert resp.status_code == 201, resp.get_json()


def _claim(client, worker="w", queue="work", lease=30):
    resp = client.post("/bus/queues/claim", headers=SHARED,
                       json={"queue": queue, "worker": worker, "lease_seconds": lease})
    assert resp.status_code in (200, 204), resp.get_json()
    return resp.get_json()["message"] if resp.status_code == 200 else None


def _ack(client, item, worker="w", expect=200):
    resp = client.post("/bus/queues/ack", headers=SHARED, json={
        "queue": item["queue"], "message_id": item["id"], "worker": worker, "lease_id": item["lease_id"]})
    assert resp.status_code == expect, resp.get_json()
    return resp.get_json()


def _nack(client, item, worker="w", **extra):
    body = dict({"queue": item["queue"], "message_id": item["id"], "worker": worker,
                 "lease_id": item["lease_id"]}, **extra)
    resp = client.post("/bus/queues/nack", headers=SHARED, json=body)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["message"]


def _job(client, job_id="j1"):
    resp = client.get(f"/bus/orchestration/jobs/{job_id}", headers=SHARED)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _chain(job_id="j1", queue="work"):
    return {"job_id": job_id, "steps": [
        {"id": "design", "queue": queue},
        {"id": "impl", "queue": queue, "depends_on": ["design"]},
        {"id": "ship", "queue": queue, "depends_on": ["impl"]},
    ]}


def _step_items(srv):
    return [m for m in srv._store.list_messages("orchestration", None, True, 1000)
            if m.get("type") == "orchestration.step.assign"]


def _wait_for(predicate, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    return predicate()


# ------------------------------------------------------------ durable item ids


def test_a_plain_step_item_has_an_id_derived_from_the_job_and_step(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    item = _claim(client)
    view = _job(client)
    assert view["items"]["design"] == {"message_id": item["id"], "acked": False}
    assert item["id"] == srv._step_message_id(srv._jobs["j1"]["nonce"], "design")
    _ack(client, item)
    assert _job(client)["items"]["design"]["acked"] is True
    assert _job(client)["state"]["design"]["status"] == "pending"  # an ack alone does not complete a step
    _status(client, "j1", "design")
    assert _claim(client)["message"]["step"]["id"] == "impl"


def test_reposting_a_job_id_withdraws_its_unclaimed_plain_items(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [{"id": "a", "queue": "work"}, {"id": "b", "queue": "work"}]})
    _post_job(client, {"job_id": "j1", "steps": [{"id": "c", "queue": "work"}]})
    item = _claim(client)
    assert item["message"]["step"]["id"] == "c"
    assert _claim(client) is None


def test_a_step_finished_before_its_item_was_claimed_is_taken_off_the_queue(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [{"id": "a", "queue": "work"}, {"id": "b", "queue": "work"}]})
    _status(client, "j1", "a", "skipped")
    item = _claim(client)
    assert item["message"]["step"]["id"] == "b"
    _status(client, "j1", "b")  # completed while its worker holds the lease: the item stays leased
    assert _ack(client, item)["success"] is True
    assert _claim(client) is None


def test_a_timed_out_step_s_unclaimed_item_is_withdrawn(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [{"id": "a", "queue": "work", "deadline_ts": time.time() + 0.3}]})
    view = _wait_for(lambda: (lambda v: v if v["status"] != "running" else None)(_job(client)))
    assert view["state"]["a"]["status"] == "timed_out"
    assert _claim(client) is None


# ------------------------------------------------------------- dead letters


def test_a_dead_lettered_plain_step_fails_and_its_dependents_are_skipped(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    item = _claim(client)
    _nack(client, item, requeue=False, reason="cannot design this")
    view = _job(client)
    assert view["status"] == "failed"
    assert view["state"]["design"]["status"] == "failed"
    assert "dead-lettered" in view["state"]["design"]["reason"]
    assert "cannot design this" in view["state"]["design"]["reason"]
    assert view["state"]["impl"]["status"] == "skipped" and view["state"]["ship"]["status"] == "skipped"
    counters = client.get("/metrics").get_json()["counters"]
    assert counters["orchestration_steps_dead_lettered"] == 1


def test_a_plain_step_whose_attempts_run_out_fails(bus):
    srv, client = bus["start"]()
    job = _chain()
    _post_job(client, job)
    for _ in range(srv.BUS_QUEUE_MAX_ATTEMPTS):
        item = _claim(client)
        _nack(client, item, reason="flaky")
    assert _job(client)["state"]["design"]["status"] == "failed"


# ------------------------------------------------------------------ restart


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_lost_plain_step_item_is_posted_again_under_its_id(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    lost = _step_items(srv)[0]["id"]
    srv._store._conn.execute("DELETE FROM messages WHERE id=?", (lost,))  # the crash ate it
    srv._store._conn.commit()

    srv, client = bus["start"]()
    again = _claim(client)
    assert again["id"] == lost and again["message"]["step"]["id"] == "design"
    assert _claim(client) is None  # posted once, not once per restore
    _status(client, "j1", "design")
    _ack(client, again)
    assert _claim(client)["message"]["step"]["id"] == "impl"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_restore_counts_the_step_items_it_posts_again(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    lost = _step_items(srv)[0]["id"]
    srv._store._conn.execute("DELETE FROM messages WHERE id=?", (lost,))
    srv._store._conn.commit()
    with srv._jobs_lock:
        srv._jobs.clear()
        srv._step_index.clear()
    assert srv._restore_jobs() == 1
    assert client.get("/metrics").get_json()["counters"]["orchestration_steps_reposted"] == 1
    assert [m["id"] for m in _step_items(srv)] == [lost]


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_leased_plain_step_item_stays_with_its_worker(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    item = _claim(client, "w1", lease=60)
    srv, client = bus["start"]()
    assert _claim(client, "w2") is None  # not re-posted, not handed to anyone else
    _status(client, "j1", "design")
    _ack(client, item, "w1")
    nxt = _claim(client, "w2")
    assert nxt["message"]["step"]["id"] == "impl"
    assert len([m for m in _step_items(srv) if m["message"]["step"]["id"] == "design"]) == 0


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_an_acked_plain_step_item_never_comes_back(bus):
    """The worker acked, then the bus died before its status arrived: the
    step is still open, its item is gone, and it must not be handed out again."""
    srv, client = bus["start"]()
    _post_job(client, _chain())
    item = _claim(client)
    _ack(client, item)
    srv, client = bus["start"]()
    assert _claim(client) is None
    assert _job(client)["items"]["design"]["acked"] is True
    _status(client, "j1", "design")
    assert _claim(client)["message"]["step"]["id"] == "impl"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_plain_step_item_dead_lettered_while_the_record_missed_it_fails_the_step(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    dead = _step_items(srv)[0]["id"]
    srv._store._conn.execute("UPDATE messages SET status='dead', dead_at=?, body=json_set(body, '$.last_error', "
                             "'kaput') WHERE id=?", (time.time(), dead))
    srv._store._conn.commit()
    srv, client = bus["start"]()
    view = _job(client)
    assert view["state"]["design"]["status"] == "failed" and "kaput" in view["state"]["design"]["reason"]
    assert view["state"]["impl"]["status"] == "skipped" and view["status"] == "failed"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_restart_does_not_repost_a_step_dispatched_by_an_older_bus(bus):
    """A job record written before item ids were derived has no ``items``:
    its dispatched steps are left alone (their items had random ids)."""
    srv, client = bus["start"]()
    _post_job(client, _chain())
    record = srv._store.jobs.load_jobs()[0]
    state = dict(record["state"])
    state.pop("items")
    srv._store.jobs.save_state("j1", state, "running")
    old = _step_items(srv)[0]["id"]
    srv._store._conn.execute("DELETE FROM messages WHERE id=?", (old,))
    srv._store._conn.commit()
    srv, client = bus["start"]()
    assert _claim(client) is None
    _status(client, "j1", "design")
    assert _claim(client)["message"]["step"]["id"] == "impl"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_gated_fan_out_step_due_while_down_posts_each_child_once(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [
        {"id": "map", "queue": "work", "not_before_ts": time.time() + 0.4,
         "fan_out": {"inputs": [{"n": i} for i in range(3)]}}]})
    srv._job_timer.stop()  # the process "dies" before the gate
    assert _claim(client) is None
    time.sleep(0.5)
    srv, client = bus["start"]()
    ids = [m["id"] for m in srv._store.list_messages("orchestration", None, True, 1000)
           if m.get("type") == "orchestration.child.assign"]
    assert len(ids) == 3 and len(set(ids)) == 3


# --------------------------------------------------------------- time gates


def test_a_not_before_step_is_dispatched_on_time_without_any_event(bus):
    srv, client = bus["start"]()
    gate = time.time() + 0.5
    _post_job(client, {"job_id": "j1", "steps": [{"id": "later", "queue": "work", "not_before_ts": gate}]})
    assert _claim(client) is None
    assert client.get("/health").get_json()["jobs_next_gate_in_seconds"] > 0
    item = _wait_for(lambda: _claim(client))
    assert item is not None and item["message"]["step"]["id"] == "later"
    assert item["ts"] >= gate
    assert item["ts"] - gate < 0.5
    counters = client.get("/metrics").get_json()["counters"]
    assert counters["orchestration_timer_dispatches"] >= 1


def test_a_dependency_delay_is_kept_by_the_timer(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [
        {"id": "a", "queue": "work"},
        {"id": "b", "queue": "work", "depends_on": [{"step_id": "a", "min_delay_seconds": 0.4}]}]})
    _ack(client, _claim(client))
    _status(client, "j1", "a")
    done_at = _job(client)["state"]["a"]["completed_at"]
    assert _claim(client) is None
    item = _wait_for(lambda: _claim(client))
    assert item["message"]["step"]["id"] == "b" and item["ts"] >= done_at + 0.4


def test_a_deadline_times_a_step_out_on_time(bus):
    srv, client = bus["start"]()
    _post_job(client, {"job_id": "j1", "steps": [
        {"id": "a", "queue": "work", "not_before_ts": time.time() + 60, "deadline_ts": time.time() + 0.3},
        {"id": "b", "queue": "work", "depends_on": ["a"]}]})
    view = _wait_for(lambda: (lambda v: v if v["status"] != "running" else None)(_job(client)))
    assert view["state"]["a"]["status"] == "timed_out"
    assert view["state"]["b"]["status"] == "skipped" and view["status"] == "failed"


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_a_time_gate_survives_a_restart(bus):
    srv, client = bus["start"]()
    gate = time.time() + 0.8
    _post_job(client, {"job_id": "j1", "steps": [{"id": "later", "queue": "work", "not_before_ts": gate}]})
    srv, client = bus["start"]()  # restarted before the gate; nothing else happens to the job
    assert _claim(client) is None
    item = _wait_for(lambda: _claim(client))
    assert item is not None and item["ts"] >= gate
    assert len(_step_items(srv)) == 1
    assert _claim(client) is None


def test_no_timer_thread_runs_without_a_gate(bus):
    srv, client = bus["start"]()
    _post_job(client, _chain())
    assert _wait_for(lambda: not srv._job_timer.running, 2.0)
    assert client.get("/health").get_json()["jobs_next_gate_in_seconds"] is None
