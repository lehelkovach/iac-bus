"""Long-poll claims: ``wait_seconds`` on ``POST /bus/queues/claim``.

With nothing claimable for the caller, a claim with ``wait_seconds`` blocks
until an item it may claim arrives (a post, a nack coming due, a lease
running out, a redrive, a re-address to it), or the wait ends (204). The
wait is capped at ``BUS_WAIT_SECONDS_MAX``. Items routed to someone else
never wake or satisfy a waiter. Waiters are served one item each, in the
order they started waiting: one new item wakes exactly one waiter.

These tests use real time and threads (no fake clock), against both stores.
"""

import importlib
import sys
import threading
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
        mod._store.close()


@pytest.fixture(params=["memory", "sqlite"])
def bus(request, monkeypatch, tmp_path):
    def start(**env):
        monkeypatch.setenv("BUS_API_TOKEN", "shared-secret")
        monkeypatch.setenv("IAC_BUS_STORE", request.param)
        monkeypatch.setenv("IAC_BUS_DB", str(tmp_path / "bus.db"))
        for key in ("BUS_QUEUE_MAX_ATTEMPTS", "BUS_QUEUE_RETRY_BASE_SECONDS", "BUS_REQUIRE_RUN_TOKEN",
                    "BUS_MAX_MESSAGES", "BUS_RETENTION_SECONDS", "BUS_WAIT_SECONDS_MAX"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, str(value))
        _unload()
        import server  # noqa: F401
        srv = importlib.reload(sys.modules["server"])
        srv._bus_messages.clear()
        return srv

    yield start
    _unload()


def _register(srv, handle, groups=None):
    body = {"handle": handle}
    if groups:
        body["groups"] = groups
    resp = srv.app.test_client().post("/agents/register", json=body, headers=SHARED)
    assert resp.status_code == 201, resp.get_json()
    data = resp.get_json()
    return {"actor": data["actor"], "run_id": data["run"]["run_id"],
            "auth": {"Authorization": "Bearer " + data["run_token"]}}


def _enqueue(srv, body="task", queue="work", **extra):
    resp = srv.app.test_client().post("/bus/messages", headers=SHARED,
                                      json=dict({"channel": "work", "queue": queue, "message": body}, **extra))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["message"]


def _claim(srv, who="w", queue="work", lease=10, wait=None):
    body = {"queue": queue, "lease_seconds": lease}
    if wait is not None:
        body["wait_seconds"] = wait
    if isinstance(who, dict):
        headers = who["auth"]
    else:
        headers = SHARED
        body["worker"] = who
    resp = srv.app.test_client().post("/bus/queues/claim", headers=headers, json=body)
    assert resp.status_code in (200, 204), resp.get_json()
    return resp.get_json()["message"] if resp.status_code == 200 else None


class Waiter(threading.Thread):
    """A claim with wait_seconds on its own thread; records what came back and when."""

    def __init__(self, srv, who="w", wait=5.0, queue="work", lease=10):
        super().__init__(daemon=True)
        self.args_ = (srv, who, queue, lease, wait)
        self.result = "unset"
        self.started_at = self.returned_at = None

    def run(self):
        srv, who, queue, lease, wait = self.args_
        self.started_at = time.monotonic()
        self.result = _claim(srv, who, queue=queue, lease=lease, wait=wait)
        self.returned_at = time.monotonic()

    @property
    def elapsed(self):
        return self.returned_at - self.started_at

    def done(self):
        return self.returned_at is not None


def _waiters(srv):
    return srv._claim_waiters.count()


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _start(*threads, srv, expect):
    for t in threads:
        t.start()
        time.sleep(0.02)  # a definite order of arrival
    assert _until(lambda: _waiters(srv) == expect), _waiters(srv)


# ------------------------------------------------------------- validation


@pytest.mark.parametrize("bad", ["soon", -1, True, [1]])
def test_wait_seconds_must_be_a_number_at_least_zero(bus, bad):
    srv = bus()
    resp = srv.app.test_client().post("/bus/queues/claim", headers=SHARED,
                                      json={"queue": "work", "worker": "w", "wait_seconds": bad})
    assert resp.status_code == 400
    assert "wait_seconds" in resp.get_json()["error"]


def test_no_wait_returns_at_once_as_before(bus):
    srv = bus()
    started = time.monotonic()
    assert _claim(srv, wait=0) is None
    assert _claim(srv) is None
    assert time.monotonic() - started < 0.5
    assert _waiters(srv) == 0


def test_a_wait_times_out_with_204_and_is_capped(bus):
    srv = bus(BUS_WAIT_SECONDS_MAX=1)
    started = time.monotonic()
    assert _claim(srv, wait=30) is None  # capped at 1 s
    elapsed = time.monotonic() - started
    assert 0.9 <= elapsed < 3.0, elapsed
    assert _waiters(srv) == 0
    counters = srv.app.test_client().get("/metrics").get_json()["counters"]
    assert counters["queue_claim_waits"] == 1 and counters["queue_claim_wait_timeouts"] == 1


def test_an_item_already_there_is_returned_without_waiting(bus):
    srv = bus()
    item = _enqueue(srv)
    started = time.monotonic()
    assert _claim(srv, wait=5)["id"] == item["id"]
    assert time.monotonic() - started < 0.5


# ------------------------------------------------------------- wake-ups


def test_a_waiter_gets_an_item_posted_while_it_waits(bus):
    srv = bus()
    waiter = Waiter(srv, wait=10)
    _start(waiter, srv=srv, expect=1)
    health = srv.app.test_client().get("/health").get_json()
    assert health["queue_claim_waiters"] == 1
    item = _enqueue(srv)
    waiter.join(5)
    assert waiter.result["id"] == item["id"]
    assert waiter.elapsed < 3.0  # woken by the post, not by the timeout
    assert _waiters(srv) == 0


def test_an_item_for_someone_else_does_not_wake_or_satisfy_a_waiter(bus):
    srv = bus()
    bob = _register(srv, "bob")
    carol = _register(srv, "carol", groups=["reviewers"])
    carol_waits = Waiter(srv, carol, wait=1.5)
    shared_waits = Waiter(srv, "legacy", wait=1.5)
    _start(carol_waits, shared_waits, srv=srv, expect=2)
    for_bob = _enqueue(srv, recipient="bob")
    for_docs = _enqueue(srv, group="docs")
    carol_waits.join(5)
    shared_waits.join(5)
    assert carol_waits.result is None and shared_waits.result is None
    assert carol_waits.elapsed >= 1.3 and shared_waits.elapsed >= 1.3  # they waited it out
    assert _claim(srv, bob)["id"] == for_bob["id"]
    # an item for carol's group reaches her while she waits; the shared-token caller never gets it
    carol_waits = Waiter(srv, carol, wait=10)
    shared_waits = Waiter(srv, "legacy", wait=1.0)
    _start(shared_waits, carol_waits, srv=srv, expect=2)
    for_reviewers = _enqueue(srv, group="reviewers")
    carol_waits.join(5)
    shared_waits.join(5)
    assert carol_waits.result["id"] == for_reviewers["id"] and carol_waits.elapsed < 3.0
    assert shared_waits.result is None
    assert for_docs["id"] not in {carol_waits.result["id"]}


def test_re_addressing_an_item_to_a_waiter_wakes_it(bus):
    srv = bus()
    bob = _register(srv, "bob")
    item = _enqueue(srv, recipient="nobody")
    waiter = Waiter(srv, bob, wait=10)
    _start(waiter, srv=srv, expect=1)
    resp = srv.app.test_client().post("/bus/queues/route", headers=SHARED,
                                      json={"queue": "work", "message_id": item["id"], "recipient": "bob"})
    assert resp.status_code == 200
    waiter.join(5)
    assert waiter.result["id"] == item["id"] and waiter.elapsed < 3.0


def test_a_lease_that_runs_out_wakes_a_waiter(bus):
    srv = bus()
    item = _enqueue(srv)
    assert _claim(srv, "crasher", lease=0.4)["id"] == item["id"]
    waiter = Waiter(srv, "rescuer", wait=10)
    _start(waiter, srv=srv, expect=1)
    waiter.join(5)
    assert waiter.result["id"] == item["id"] and waiter.result["attempts"] == 2
    assert waiter.elapsed < 2.0  # at the lease's end, not at the wait's


def test_a_nack_with_a_delay_wakes_a_waiter_when_it_comes_due(bus):
    srv = bus()
    _enqueue(srv)
    first = _claim(srv, "a")
    waiter = Waiter(srv, "b", wait=10)
    _start(waiter, srv=srv, expect=1)
    resp = srv.app.test_client().post("/bus/queues/nack", headers=SHARED, json={
        "queue": "work", "message_id": first["id"], "worker": "a", "lease_id": first["lease_id"],
        "delay_seconds": 0.3})
    assert resp.status_code == 200
    nacked_at = time.monotonic()
    waiter.join(5)
    assert waiter.result["id"] == first["id"]
    assert 0.25 <= waiter.returned_at - nacked_at < 2.0


def test_a_plain_nack_wakes_a_waiter_at_once(bus):
    srv = bus()
    _enqueue(srv)
    first = _claim(srv, "a")
    waiter = Waiter(srv, "b", wait=10)
    _start(waiter, srv=srv, expect=1)
    srv.app.test_client().post("/bus/queues/nack", headers=SHARED, json={
        "queue": "work", "message_id": first["id"], "worker": "a", "lease_id": first["lease_id"]})
    waiter.join(5)
    assert waiter.result["id"] == first["id"] and waiter.elapsed < 2.0


def test_a_redrive_wakes_a_waiter(bus):
    srv = bus()
    _enqueue(srv)
    first = _claim(srv, "a")
    srv.app.test_client().post("/bus/queues/nack", headers=SHARED, json={
        "queue": "work", "message_id": first["id"], "worker": "a", "lease_id": first["lease_id"], "requeue": False})
    waiter = Waiter(srv, "b", wait=10)
    _start(waiter, srv=srv, expect=1)
    resp = srv.app.test_client().post("/bus/queues/redrive", headers=SHARED, json={"queue": "work"})
    assert resp.status_code == 200
    waiter.join(5)
    assert waiter.result["id"] == first["id"] and waiter.elapsed < 2.0


def test_waiters_on_other_queues_are_not_served(bus):
    srv = bus()
    other = Waiter(srv, "o", queue="other", wait=1.0)
    mine = Waiter(srv, "m", queue="work", wait=10)
    _start(other, mine, srv=srv, expect=2)
    item = _enqueue(srv, queue="work")
    mine.join(5)
    other.join(5)
    assert mine.result["id"] == item["id"] and other.result is None


# ------------------------------------------------------------- fairness


def test_one_item_wakes_exactly_one_waiter_the_one_that_waited_longest(bus):
    srv = bus()
    waiters = [Waiter(srv, f"w{i}", wait=10) for i in range(5)]
    _start(*waiters, srv=srv, expect=5)
    first = _enqueue(srv, body="first")
    assert _until(lambda: waiters[0].done())
    time.sleep(0.3)
    assert waiters[0].result["id"] == first["id"]
    assert not any(w.done() for w in waiters[1:])  # the others keep waiting
    assert _waiters(srv) == 4
    items = [_enqueue(srv, body=f"more-{i}") for i in range(4)]
    for w in waiters:
        w.join(5)
    # each waiter got exactly one item, in the order they arrived
    assert [w.result["id"] for w in waiters] == [first["id"]] + [i["id"] for i in items]
    assert _waiters(srv) == 0
    counters = srv.app.test_client().get("/metrics").get_json()["counters"]
    assert counters["queue_claim_handoffs"] == 5


def test_a_burst_is_shared_out_without_double_delivery(bus):
    srv = bus()
    waiters = [Waiter(srv, f"w{i}", wait=3) for i in range(8)]
    _start(*waiters, srv=srv, expect=8)
    posted = []
    lock = threading.Lock()

    def post(n):
        for i in range(n):
            msg = _enqueue(srv, body=f"burst-{i}")
            with lock:
                posted.append(msg["id"])

    posters = [threading.Thread(target=post, args=(3,)) for _ in range(2)]
    for p in posters:
        p.start()
    for p in posters:
        p.join(5)
    for w in waiters:
        w.join(6)
    got = [w.result["id"] for w in waiters if w.result]
    assert len(got) == 6 and len(set(got)) == 6 and set(got) == set(posted)
    assert sum(1 for w in waiters if w.result is None) == 2


def test_an_item_handed_to_a_waiter_is_not_also_claimable(bus):
    """The hand-off is a real lease: a plain claim right after finds nothing."""
    srv = bus()
    waiter = Waiter(srv, "patient", wait=10)
    _start(waiter, srv=srv, expect=1)
    item = _enqueue(srv)
    waiter.join(5)
    assert waiter.result["id"] == item["id"]
    assert _claim(srv, "newcomer") is None


def test_ending_a_run_releases_its_wait(bus):
    srv = bus()
    bob = _register(srv, "bob")
    waiter = Waiter(srv, bob, wait=10)
    _start(waiter, srv=srv, expect=1)
    resp = srv.app.test_client().post("/agents/runs/end", headers=SHARED, json={"run_id": bob["run_id"]})
    assert resp.status_code == 200
    waiter.join(5)
    assert waiter.result is None and waiter.elapsed < 3.0
    _enqueue(srv)
    assert _waiters(srv) == 0


def test_priority_decides_what_a_waiter_is_handed(bus):
    srv = bus()
    _enqueue(srv, body="leased", priority=1)
    held = _claim(srv, "holder", lease=0.4)
    waiter = Waiter(srv, "w", wait=10)
    _start(waiter, srv=srv, expect=1)
    # while it waits: a low item is posted (served at once) and the lease runs out later
    low = _enqueue(srv, body="low", priority=-3)
    waiter.join(5)
    assert waiter.result["id"] == low["id"]
    second = Waiter(srv, "w2", wait=10)
    _start(second, srv=srv, expect=1)
    second.join(5)
    assert second.result["id"] == held["id"]  # the expired lease, at its end
