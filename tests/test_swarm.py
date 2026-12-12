"""Eight agents share one job through the real bus process over HTTP.

The bus runs as its own process (``server.py``) with a small message cap, so
the lock events the swarm produces would evict queued work if the cap applied
to it. See ``scripts/swarm_harness.py`` for what each agent does and which
invariants are checked.
"""

import importlib.util
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("swarm_harness", ROOT / "scripts" / "swarm_harness.py")
harness = importlib.util.module_from_spec(_spec)
sys.modules["swarm_harness"] = harness
_spec.loader.exec_module(harness)


@pytest.mark.parametrize("store", ["memory", "sqlite"])
def test_eight_agents_do_every_item_exactly_once(store):
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store=store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
        report = harness.Swarm(bus.url, token, agents=8, items=96, paths=3, poison=4, crashers=1, zombies=1,
                               work_seconds=0.02,
                               lease_seconds=1.5, max_attempts=3, timeout=60).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["done_exactly_once"] == report["good_items"] == 92
    assert report["dead_lettered"] == 4
    assert report["lock_conflicts_refused"] > 0
    assert report["late_acks_refused"] == 1
    assert report["items_redelivered"] >= 2  # the crasher's item and the zombie's item at least
    assert report["agents_that_did_work"] >= 5  # the work spread across the well-behaved agents


def test_the_harness_catches_double_work():
    """A harness that cannot fail proves nothing: feed it a duplicated effect."""
    swarm = harness.Swarm("http://unused", "t", agents=3, items=2, paths=1, poison=0, crashers=1, zombies=1)
    swarm.good = {"a", "b"}
    swarm.effects = {"a": ["x"], "b": ["x", "y"]}
    swarm.acks = {"a": ["x"], "b": ["y"]}
    swarm.deliveries = {"a": ["c", "x"], "b": ["z", "y"]}
    swarm.abandoned = {"a": "c", "b": "z"}
    swarm.late_acks = {"b": 409}
    swarm.lock_conflicts = 1
    report = swarm.report(True, set(), {"queue_pending_count": 0, "queue_leased_count": 0}, 1.0)
    assert not report["ok"]
    assert any("item b: 2 effects" in f for f in report["failures"])


def test_the_harness_catches_overlap_and_an_accepted_late_ack():
    swarm = harness.Swarm("http://unused", "t", agents=3, items=1, paths=1, poison=0, crashers=0, zombies=1)
    swarm.good = {"a"}
    swarm.effects = {"a": ["x"]}
    swarm.acks = {"a": ["x"]}
    swarm.deliveries = {"a": ["z", "x"]}
    swarm.abandoned = {"a": "z"}
    swarm.late_acks = {"a": 200}
    swarm.overlaps = ["y entered src/m.py while x was inside"]
    report = swarm.report(True, set(), {"queue_pending_count": 0, "queue_leased_count": 1}, 1.0)
    failures = " | ".join(report["failures"])
    assert "late ack" in failures and "overlapping" in failures and "still holds work" in failures
