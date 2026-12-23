"""Directed routing: items and messages addressed to one agent or a group.

* ``recipient`` names an agent: its handle (every run of that agent) or one
  run's actor (``handle#abc123``).
* ``group`` names a group; a run's groups are declared when it is registered.
* An item with both is for that agent acting in that group (both must match).
* Who the caller is comes from its run token only. A shared-token caller is
  nobody in particular: it can claim unaddressed work only (its ``worker``
  name is not trusted for routing), and it reads everything (the operator's
  view: the shared token can mint any run anyway).
* An addressed item with no live member stays queued, is listed by
  ``/bus/queues/unroutable`` and counted on ``/health``; nothing drops it
  except the sender's own ``ttl_seconds``. ``/bus/queues/route`` re-addresses it.

Every server test runs against both stores; the store tests call the stores
directly.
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


def _register(client, handle, groups=None, grants=None):
    body = {"handle": handle}
    if groups is not None:
        body["groups"] = groups
    if grants is not None:
        body["grants"] = grants
    resp = client.post("/agents/register", json=body, headers=SHARED)
    assert resp.status_code == 201, resp.get_json()
    data = resp.get_json()
    return {"actor": data["actor"], "run": data["run"],
            "auth": {"Authorization": "Bearer " + data["run_token"]}}


def _enqueue(client, body="task", queue="work", headers=SHARED, **extra):
    resp = client.post("/bus/messages", headers=headers,
                       json=dict({"channel": "work", "queue": queue, "message": body}, **extra))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _claim(client, who, queue="work", lease=10):
    """Claim as a run (``who`` is a run dict) or with the shared token (``who`` is a worker name)."""
    if isinstance(who, dict):
        resp = client.post("/bus/queues/claim", headers=who["auth"], json={"queue": queue, "lease_seconds": lease})
    else:
        resp = client.post("/bus/queues/claim", headers=SHARED,
                           json={"queue": queue, "worker": who, "lease_seconds": lease})
    assert resp.status_code in (200, 204), resp.get_json()
    return resp.get_json()["message"] if resp.status_code == 200 else None


def _ack(client, who, msg):
    resp = client.post("/bus/queues/ack", headers=who["auth"],
                       json={"queue": msg["queue"], "message_id": msg["id"], "lease_id": msg["lease_id"]})
    assert resp.status_code == 200, resp.get_json()


# ------------------------------------------------------------------- claims


def test_unaddressed_items_stay_claimable_by_anyone(bus):
    srv, client = bus["start"]()
    bob = _register(client, "bob")
    first = _enqueue(client, body="one")["message"]
    second = _enqueue(client, body="two")["message"]
    assert _claim(client, "legacy-worker")["id"] == first["id"]
    assert _claim(client, bob)["id"] == second["id"]


def test_an_item_for_an_agent_is_claimed_only_by_that_agent(bus):
    srv, client = bus["start"]()
    bob = _register(client, "bob")
    carol = _register(client, "carol")
    for_bob = _enqueue(client, body="bob's", recipient="bob")
    assert for_bob["routable"] is True
    anyone = _enqueue(client, body="anyone's")["message"]
    # carol skips bob's item and gets the next one she may take
    assert _claim(client, carol)["id"] == anyone["id"]
    assert _claim(client, carol) is None
    # a shared-token caller naming itself bob is not bob
    assert _claim(client, "bob") is None
    claimed = _claim(client, bob)
    assert claimed["id"] == for_bob["message"]["id"] and claimed["recipient"] == "bob"
    _ack(client, bob, claimed)


def test_a_recipient_can_name_one_run_by_its_actor(bus):
    srv, client = bus["start"]()
    bob1 = _register(client, "bob")
    bob2 = _register(client, "bob")
    item = _enqueue(client, recipient=bob1["actor"])["message"]
    assert _claim(client, bob2) is None
    assert _claim(client, bob1)["id"] == item["id"]


def test_handle_addressing_reaches_any_run_of_that_agent(bus):
    srv, client = bus["start"]()
    _register(client, "bob")
    bob2 = _register(client, "bob")
    item = _enqueue(client, recipient="bob")["message"]
    assert _claim(client, bob2)["id"] == item["id"]


def test_group_items_go_only_to_members(bus):
    srv, client = bus["start"]()
    rev1 = _register(client, "rev1", groups=["reviewers"])
    rev2 = _register(client, "rev2", groups=["reviewers", "docs"])
    outsider = _register(client, "outsider", groups=["docs"])
    items = [_enqueue(client, body=f"review {i}", group="reviewers")["message"] for i in range(2)]
    assert _claim(client, outsider) is None
    assert _claim(client, "rev1") is None  # shared token: no group membership
    got = {_claim(client, rev1)["id"], _claim(client, rev2)["id"]}
    assert got == {m["id"] for m in items}


def test_recipient_and_group_together_need_both(bus):
    srv, client = bus["start"]()
    bob_out = _register(client, "bob")
    carol_in = _register(client, "carol", groups=["reviewers"])
    bob_in = _register(client, "bob", groups=["reviewers"])
    item = _enqueue(client, recipient="bob", group="reviewers")["message"]
    assert _claim(client, bob_out) is None
    assert _claim(client, carol_in) is None
    assert _claim(client, bob_in)["id"] == item["id"]


def test_routing_survives_nack_expiry_dead_letter_and_redrive(bus):
    srv, client = bus["start"](BUS_QUEUE_MAX_ATTEMPTS=2)
    bob = _register(client, "bob")
    carol = _register(client, "carol")
    item = _enqueue(client, recipient="bob")["message"]
    claimed = _claim(client, bob, lease=5)
    bus["clock"]["t"] += 6  # lease expires: attempt 1 failed, item back to pending, still bob's
    assert _claim(client, carol) is None
    claimed = _claim(client, bob)
    resp = client.post("/bus/queues/nack", headers=bob["auth"],
                       json={"queue": "work", "message_id": claimed["id"], "lease_id": claimed["lease_id"]})
    assert resp.get_json()["message"]["status"] == "dead"
    assert client.post("/bus/queues/redrive", headers=SHARED, json={"queue": "work"}).status_code == 200
    assert _claim(client, carol) is None
    assert _claim(client, bob)["id"] == item["id"]


def test_groups_are_declared_at_registration_and_validated(bus):
    srv, client = bus["start"]()
    rev = _register(client, "rev", groups=["reviewers", " docs "])
    assert rev["run"]["groups"] == ["reviewers", "docs"]
    who = client.get("/agents/whoami", headers=rev["auth"]).get_json()
    assert who["run"]["groups"] == ["reviewers", "docs"]
    listed = client.get("/agents/runs", headers=SHARED).get_json()["runs"]
    assert [r["groups"] for r in listed if r["actor"] == rev["actor"]] == [["reviewers", "docs"]]
    assert _register(client, "plain")["run"]["groups"] == []
    for bad in ("reviewers", ["has space"], ["a#b"], [""], [3], ["g"] * 33):
        resp = client.post("/agents/register", json={"handle": "x", "groups": bad}, headers=SHARED)
        assert resp.status_code == 400, bad


def test_addressing_fields_are_validated(bus):
    srv, client = bus["start"]()
    for field, value in (("recipient", 5), ("group", ["a"]), ("group", "has space"), ("recipient", "x" * 300)):
        resp = client.post("/bus/messages", headers=SHARED,
                           json={"channel": "work", "queue": "work", "message": "m", field: value})
        assert resp.status_code == 400, (field, value)
    # blank means unaddressed
    item = _enqueue(client, recipient="  ", group="")["message"]
    assert "recipient" not in item and "group" not in item
    assert _claim(client, "anyone")["id"] == item["id"]


# -------------------------------------------------------------------- reads


def test_reads_show_a_run_unaddressed_messages_its_own_and_what_it_sent(bus):
    srv, client = bus["start"]()
    bob = _register(client, "bob", groups=["reviewers"])
    carol = _register(client, "carol")

    def post(headers, **extra):
        resp = client.post("/bus/messages", headers=headers, json=dict({"channel": "ops", "message": "m"}, **extra))
        assert resp.status_code == 201
        return resp.get_json()["message"]["id"]

    to_all = post(SHARED)
    to_bob = post(SHARED, recipient="bob")
    to_group = post(SHARED, group="reviewers")
    from_carol_to_bob = post(carol["auth"], recipient="bob")
    to_other = post(SHARED, recipient="dave")

    def read(headers, **params):
        params.setdefault("channel", "ops")
        resp = client.get("/bus/messages", headers=headers, query_string=params)
        assert resp.status_code == 200
        return [m["id"] for m in resp.get_json()["messages"]]

    assert read(bob["auth"]) == [to_all, to_bob, to_group, from_carol_to_bob]
    assert read(carol["auth"]) == [to_all, from_carol_to_bob]
    assert read(SHARED) == [to_all, to_bob, to_group, from_carol_to_bob, to_other]
    # limit and since_id apply to what the reader may see
    assert read(carol["auth"], limit=1) == [from_carol_to_bob]
    assert read(carol["auth"], since_id=to_all) == [from_carol_to_bob]
    # queued items addressed to someone else are hidden from include_queue reads
    _enqueue(client, recipient="bob")
    assert len(read(carol["auth"], channel="work", include_queue="true")) == 0
    assert len(read(bob["auth"], channel="work", include_queue="true")) == 1


def test_long_poll_wakes_only_for_a_message_the_reader_may_see(bus):
    srv, client = bus["start"]()
    carol = _register(client, "carol")
    client.post("/bus/messages", headers=SHARED, json={"channel": "ops", "message": "m", "recipient": "bob"})
    resp = client.get("/bus/messages", headers=carol["auth"], query_string={"channel": "ops", "wait_seconds": 0})
    assert resp.get_json()["messages"] == []


# -------------------------------------------------------------- unroutable


def test_unroutable_items_stay_queued_listed_and_counted(bus):
    srv, client = bus["start"]()
    posted = _enqueue(client, body="for reviewers", group="reviewers")
    assert posted["routable"] is False
    item = posted["message"]
    for_ghost = _enqueue(client, body="for ghost", recipient="ghost")["message"]
    listing = client.get("/bus/queues/unroutable?queue=work", headers=SHARED).get_json()
    assert [m["id"] for m in listing["messages"]] == [item["id"], for_ghost["id"]]
    assert listing["count"] == 2
    reasons = {m["id"]: m["unroutable_reason"] for m in listing["messages"]}
    assert "reviewers" in reasons[item["id"]] and "ghost" in reasons[for_ghost["id"]]
    assert client.get("/bus/queues/unroutable", headers=SHARED).get_json()["count"] == 2  # all queues
    assert client.get("/health").get_json()["queue_unroutable_count"] == 2
    # an hour later nothing has dropped or dead-lettered them
    bus["clock"]["t"] += 3600 * 24
    assert client.get("/health").get_json()["queue_pending_count"] == 2
    assert client.get("/bus/queues/dead?queue=work", headers=SHARED).get_json()["count"] == 0
    # a member turns up: the item is routable again and that member takes it
    rev = _register(client, "rev", groups=["reviewers"])
    listing = client.get("/bus/queues/unroutable?queue=work", headers=SHARED).get_json()
    assert [m["id"] for m in listing["messages"]] == [for_ghost["id"]]
    assert _claim(client, rev)["id"] == item["id"]


def test_an_item_becomes_unroutable_when_its_only_member_leaves(bus):
    srv, client = bus["start"]()
    bob = _register(client, "bob")
    item = _enqueue(client, recipient=bob["actor"])["message"]
    assert client.get("/health").get_json()["queue_unroutable_count"] == 0
    assert client.post("/agents/runs/end", headers=bob["auth"], json={}).status_code == 200
    listing = client.get("/bus/queues/unroutable?queue=work", headers=SHARED).get_json()
    assert [m["id"] for m in listing["messages"]] == [item["id"]]


def test_a_member_without_the_queue_grant_does_not_make_an_item_routable(bus):
    srv, client = bus["start"]()
    _register(client, "bob", grants={"queues": ["other"], "channels": ["work"]})
    assert _enqueue(client, recipient="bob")["routable"] is False


def test_route_readdresses_a_pending_item(bus):
    srv, client = bus["start"]()
    lead = _register(client, "lead")
    bob = _register(client, "bob")
    carol = _register(client, "carol")
    item = _enqueue(client, headers=lead["auth"], recipient="ghost")["message"]

    def route(headers, **body):
        return client.post("/bus/queues/route", headers=headers,
                           json=dict({"queue": "work", "message_id": item["id"]}, **body))

    # only the sender or the operator may re-address it
    assert route(carol["auth"], recipient="carol").status_code == 403
    resp = route(lead["auth"], recipient="bob")
    assert resp.status_code == 200 and resp.get_json()["routable"] is True
    assert resp.get_json()["message"]["recipient"] == "bob"
    assert _claim(client, carol) is None
    claimed = _claim(client, bob)
    assert claimed["id"] == item["id"]
    # a leased item cannot be re-addressed
    assert route(SHARED, recipient="carol").status_code == 409
    client.post("/bus/queues/nack", headers=bob["auth"],
                json={"queue": "work", "message_id": claimed["id"], "lease_id": claimed["lease_id"]})
    # the operator clears the address: anyone may take it now
    resp = route(SHARED, recipient="", group="")
    assert resp.status_code == 200 and "recipient" not in resp.get_json()["message"]
    assert _claim(client, carol)["id"] == item["id"]
    assert client.post("/bus/queues/route", headers=SHARED,
                       json={"queue": "work", "message_id": "nope"}).status_code == 404
    assert client.post("/bus/queues/route", headers=SHARED, json={"queue": "work"}).status_code == 400


def test_a_restricted_run_needs_the_queue_grant_to_list_or_route(bus):
    srv, client = bus["start"]()
    limited = _register(client, "limited", grants={"queues": ["mine"], "channels": ["work"]})
    assert client.get("/bus/queues/unroutable?queue=work", headers=limited["auth"]).status_code == 403
    assert client.get("/bus/queues/unroutable", headers=limited["auth"]).status_code == 403
    assert client.get("/bus/queues/unroutable?queue=mine", headers=limited["auth"]).status_code == 200


# ---------------------------------------------------------- durability


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_routing_and_groups_survive_a_restart(bus):
    srv, client = bus["start"]()
    rev = _register(client, "rev", groups=["reviewers"])
    item = _enqueue(client, group="reviewers")["message"]
    srv, client = bus["start"]()
    carol = _register(client, "carol")
    assert _claim(client, carol) is None
    assert _claim(client, rev)["id"] == item["id"]  # run token, and its groups, survived


@pytest.mark.parametrize("bus", ["sqlite"], indirect=True)
def test_sqlite_database_from_an_older_bus_gets_routing_columns(bus):
    conn = sqlite3.connect(str(bus["db"]))
    conn.executescript("""
        CREATE TABLE messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, ts REAL NOT NULL,
            channel TEXT NOT NULL, queue TEXT NOT NULL DEFAULT '', ttl_seconds REAL, status TEXT NOT NULL,
            leased_by TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
            lease_id TEXT NOT NULL DEFAULT '', not_before REAL NOT NULL DEFAULT 0,
            dead_at REAL NOT NULL DEFAULT 0, body TEXT NOT NULL);
        INSERT INTO messages (id, ts, channel, queue, status, body) VALUES
            ('old1', 999, 'work', 'work', 'pending',
             '{"id":"old1","ts":999,"channel":"work","queue":"work","sender":"lead","recipient":"bob","message":"x","status":"pending"}'),
            ('old2', 999, 'ops', '', 'published',
             '{"id":"old2","ts":999,"channel":"ops","queue":"","sender":"lead","group":"reviewers","message":"y","status":"published"}');
    """)
    conn.commit()
    conn.close()
    srv, client = bus["start"]()
    carol = _register(client, "carol")
    bob = _register(client, "bob", groups=["reviewers"])
    assert _claim(client, carol) is None
    assert _claim(client, bob)["id"] == "old1"
    seen = lambda who: [m["id"] for m in client.get("/bus/messages?channel=ops", headers=who["auth"]).get_json()["messages"]]  # noqa: E731
    assert seen(carol) == [] and seen(bob) == ["old2"]


# ------------------------------------------------- orchestration, A2A


def test_orchestration_steps_route_by_metadata(bus):
    srv, client = bus["start"]()
    bob = _register(client, "bob")
    carol = _register(client, "carol")
    job = {"job_id": "j1", "steps": [{"id": "s1", "queue": "build", "metadata": {"recipient": "bob"}}]}
    resp = client.post("/bus/messages", headers=SHARED,
                       json={"channel": "orchestration", "type": "orchestration.job", "message": {"job": job}})
    assert resp.status_code == 201
    assert _claim(client, carol, queue="build") is None
    assert _claim(client, bob, queue="build")["message"]["job_id"] == "j1"


def test_a2a_send_message_can_address_the_work(bus):
    import json as _json
    srv, client = bus["start"]()
    partner = _register(client, "partner")
    rev = _register(client, "rev", groups=["reviewers"])
    other = _register(client, "other")

    def send(metadata):
        body = {"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": {
            "message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "review this"}]},
            "configuration": {"returnImmediately": True}, "metadata": metadata}}
        headers = dict(partner["auth"], **{"A2A-Version": "1.0", "Content-Type": "application/json"})
        return client.post("/a2a", data=_json.dumps(body), headers=headers).get_json()

    reply = send({"queue": "work", "group": "reviewers"})
    assert reply["result"]["task"]["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert _claim(client, other) is None
    assert _claim(client, rev)["group"] == "reviewers"
    assert send({"queue": "work", "recipient": 7})["error"]["code"] == -32602


# ------------------------------------------------------- stores, directly


def _stores(tmp_path):
    return [MemoryStore(), SqliteStore(str(tmp_path / "direct.db"))]


def _item(i, **route):
    msg = {"id": f"i{i}", "ts": 1000.0 + i, "channel": "work", "sender": "lead", "message": i, "type": "task",
           "queue": "work", "priority": 0, "status": store_mod.STATUS_PENDING, "leased_by": "", "lease_until": 0,
           "lease_id": "", "attempts": 0, "max_attempts": 0, "not_before": 0}
    msg.update(route)
    return msg


def test_store_claims_honour_the_audience(tmp_path):
    bob = Audience(actor="bob#aaaaaa", handle="bob", groups=("reviewers",))
    carol = Audience(actor="carol#bbbbbb", handle="carol")
    for st in _stores(tmp_path):
        st.add_message(_item(1, recipient="bob"))
        st.add_message(_item(2, group="reviewers"))
        st.add_message(_item(3, recipient="bob#cccccc"))
        st.add_message(_item(4))
        assert st.claim_queue("work", "anon", 10, 1100.0, audience=Audience())["id"] == "i4"
        assert st.claim_queue("work", "carol", 10, 1100.0, audience=carol) is None
        assert st.claim_queue("work", "bob", 10, 1100.0, audience=bob)["id"] == "i1"
        assert st.claim_queue("work", "bob", 10, 1100.0, audience=bob)["id"] == "i2"
        assert st.claim_queue("work", "bob", 10, 1100.0, audience=bob) is None  # i3 is another run's
        # no audience: the old, unfiltered behaviour (internal callers)
        assert st.claim_queue("work", "x", 10, 1100.0)["id"] == "i3"
        st.close()


def test_store_reads_honour_the_audience(tmp_path):
    bob = Audience(actor="bob#aaaaaa", handle="bob", groups=("reviewers",))
    carol = Audience(actor="carol#bbbbbb", handle="carol")
    for st in _stores(tmp_path):
        for i, route in enumerate(({}, {"recipient": "bob"}, {"group": "reviewers"},
                                   {"recipient": "dave", "sender": "carol#bbbbbb"})):
            msg = _item(i, queue="", status=store_mod.STATUS_PUBLISHED)
            msg.update(route)
            st.add_message(msg)
        ids = lambda aud, **kw: [m["id"] for m in st.list_messages("work", kw.get("since", ""), False,  # noqa: E731
                                                                     kw.get("limit", 50), audience=aud)]
        assert ids(bob) == ["i0", "i1", "i2"]
        assert ids(carol) == ["i0", "i3"]
        assert ids(None) == ["i0", "i1", "i2", "i3"]
        assert ids(carol, limit=1) == ["i3"]
        assert ids(Audience()) == ["i0"]
        st.close()


def test_store_lists_addressed_pending_items_and_reroutes(tmp_path):
    for st in _stores(tmp_path):
        st.add_message(_item(1, recipient="bob"))
        st.add_message(_item(2))
        st.add_message(_item(3, group="g", queue="other"))
        assert [m["id"] for m in st.list_addressed()] == ["i1", "i3"]
        assert [m["id"] for m in st.list_addressed("work")] == ["i1"]
        msg, err = st.set_route("work", "i1", "", "g")
        assert err is None and msg.get("group") == "g" and not msg.get("recipient")
        assert st.get_message("i1").get("group") == "g"
        assert st.set_route("work", "missing", "a", "")[1] == "not found"
        st.claim_queue("work", "w", 10, 1100.0, audience=Audience(actor="w#1", handle="w", groups=("g",)))
        assert st.set_route("work", "i1", "a", "")[1] == "message not pending"
        st.close()
