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


@pytest.mark.parametrize("store", ["memory", "sqlite"])
def test_a_lead_hands_items_to_one_agent_and_to_a_group(store):
    """Directed routing under load: 8 items for one agent, 16 for a 3-agent
    group, and 1 for a group nobody is in, mixed into 60 unaddressed items
    (crasher, zombie and poison items included). No other agent may ever be
    handed a routed item; the unroutable item waits, listed, until the lead
    re-addresses it; every item is done exactly once."""
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store=store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
        report = harness.Swarm(bus.url, token, agents=8, items=60, paths=3, poison=2, crashers=1, zombies=1,
                               direct=8, grouped=16, group_size=3, unroutable=1, work_seconds=0.02,
                               lease_seconds=1.5, max_attempts=3, timeout=60).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["good_items"] == 58 + 8 + 16 + 1
    assert report["done_exactly_once"] == report["good_items"]
    assert report["direct_items"] == 8 and report["group_items"] == 16
    assert report["misrouted_deliveries"] == 0
    assert report["unroutable_listed"] == 1 and report["rerouted"] == 1
    assert report["direct_done_by"] == ["swarm.agent.7"]
    assert set(report["group_done_by"]) <= {"swarm.agent.4", "swarm.agent.5", "swarm.agent.6"}
    assert report["dead_lettered"] == 2


def test_the_harness_catches_misrouting():
    swarm = harness.Swarm("http://unused", "t", agents=6, items=1, paths=1, poison=0, crashers=0, zombies=0,
                          direct=1, grouped=1, group_size=2, unroutable=1)
    swarm.good = {"d", "g", "u"}
    swarm.effects = {"d": ["x"], "g": ["y"], "u": ["y"]}
    swarm.acks = {"d": ["x"], "g": ["y"], "u": ["y"]}
    swarm.deliveries = {"d": ["x"], "g": ["y"], "u": ["z", "y"]}
    swarm.allowed = {"d": {"t"}, "g": {"m1", "m2"}, "u": {"m1", "m2"}}
    swarm.routes = {"d": "recipient", "g": "group", "u": "unroutable"}
    swarm.routable_flags = {"d": True, "g": True, "u": True}
    swarm.unroutable_listed = set()
    swarm.unroutable_items = {"u"}
    swarm.rerouted = {"u"}
    swarm.pre_reroute_deliveries = {"u": 1}
    report = swarm.report(True, set(), {"queue_pending_count": 0, "queue_leased_count": 0}, 1.0)
    failures = " | ".join(report["failures"])
    assert "addressed to recipient was delivered to x" in failures
    assert "addressed to group was delivered to y" in failures
    assert "delivered before it was re-addressed" in failures
    assert "unroutable listing" in failures and "routable" in failures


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


@pytest.mark.parametrize("store", ["memory", "sqlite"])
def test_idle_agents_long_poll_and_urgent_work_jumps_the_queue(store):
    """The agents start before any work exists and long-poll (wait_seconds)
    instead of polling: while idle each makes about one claim call. Halfway
    through, the lead posts urgent items (priority 9): every one is handed
    out before any low-priority item that was still waiting (in-flight work
    aside), and every item is still done exactly once."""
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store=store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
        report = harness.Swarm(bus.url, token, agents=8, items=60, paths=3, poison=2, crashers=1, zombies=1,
                               direct=4, grouped=8, group_size=3, unroutable=1, work_seconds=0.02,
                               lease_seconds=1.5, max_attempts=3, timeout=60, wait_seconds=2.0,
                               idle_seconds=1.0, urgent=6).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["done_exactly_once"] == report["good_items"]
    assert report["misrouted_deliveries"] == 0
    assert report["urgent_items"] == 6 and report["urgent_jumped_by_low"] == 0
    assert report["idle_claim_calls"] <= 8 * 2  # about one blocked call per agent while there is no work
    assert report["claim_calls"] >= report["deliveries"]


def test_long_poll_cuts_idle_claim_calls_against_polling():
    """Same swarm, same idle second, polling (sleep 20 ms after an empty
    claim) against long-polling: the numbers in the report are the evidence."""
    token = uuid.uuid4().hex
    reports = {}
    for mode, wait in (("poll", 0.0), ("long_poll", 2.0)):
        with harness.LocalBus(token, env={"BUS_MAX_MESSAGES": "50"}) as bus:
            reports[mode] = harness.Swarm(bus.url, token, agents=8, items=40, paths=3, poison=2, crashers=1,
                                          zombies=1, work_seconds=0.02, lease_seconds=1.5, max_attempts=3,
                                          timeout=60, wait_seconds=wait, idle_seconds=1.0, urgent=4).run()
    poll, longp = reports["poll"], reports["long_poll"]
    assert poll["ok"], poll["failures"]
    assert longp["ok"], longp["failures"]
    assert poll["idle_claim_calls"] >= 10 * max(longp["idle_claim_calls"], 1)
    assert longp["empty_claims"] < poll["empty_claims"]
    assert longp["claim_calls_per_item"] < poll["claim_calls_per_item"]


def test_the_harness_catches_low_priority_work_jumping_urgent_work():
    swarm = harness.Swarm("http://unused", "t", agents=3, items=2, paths=1, poison=0, crashers=0, zombies=0)
    swarm.good = {"low", "u1", "u2", "early"}
    swarm.urgent_items = {"u1", "u2"}
    swarm.urgent_posted_at = 10.0
    swarm.first_claimed = {"early": 9.0, "u1": 10.1, "low": 10.15, "u2": 10.2}
    for i in swarm.good:
        swarm.effects[i] = ["x"]
        swarm.acks[i] = ["x"]
    report = swarm.report(True, set(), {"queue_pending_count": 0, "queue_leased_count": 0}, 1.0)
    assert report["urgent_jumped_by_low"] == 1
    assert any("low-priority item low was handed out before urgent work" in f for f in report["failures"])


def test_a_fan_out_job_survives_a_bus_restart_mid_job():
    """One job fans out 60 children (2 of them poison) to 8 long-polling
    agents on SQLite; the bus is killed (SIGKILL) and started again on the
    same file halfway through. Every good child is done exactly once, the
    poison children are dead-lettered and listed as the step's failures
    (min_success 58), the join is complete and correct, the reduce step gets
    it, and the job finishes after the restart."""
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store="sqlite", env={"BUS_MAX_MESSAGES": "50"}) as bus:
        report = harness.FanOutSwarm(bus.url, token, agents=8, children=60, poison=2, crashers=1,
                                     lease_seconds=4.0, max_attempts=3, wait_seconds=2.0,
                                     restart=bus.restart, timeout=90).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["restarts"] == 1 and report["children_left_at_restart"] > 0
    assert report["children_done_exactly_once"] == report["good_children"] == 58
    assert report["joined_results"] == 58 and report["dead_lettered"] == 2
    assert report["failed_children"] == report["poison_indices"]
    assert report["job_status"] == "completed" and report["reduce_runs"] == 1
    assert report["reduce_sum"] == report["expected_sum"]
    assert report["items_redelivered"] >= 1  # the crasher's child at least


def test_a_fan_out_job_on_the_memory_store():
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store="memory") as bus:
        report = harness.FanOutSwarm(bus.url, token, agents=8, children=40, poison=1, crashers=1,
                                     lease_seconds=1.5, max_attempts=2, timeout=60).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["restarts"] == 0 and report["children_done_exactly_once"] == 39
    assert report["job_status"] == "completed" and report["reduce_sum"] == report["expected_sum"]


def test_the_fan_out_harness_catches_a_child_run_twice_and_a_bad_join():
    swarm = harness.FanOutSwarm("http://unused", "t", agents=3, children=3, poison=1, crashers=0)
    poison = swarm.poison_indices[0]
    good = [i for i in range(3) if i != poison]
    swarm.effects = {good[0]: ["a", "b"], good[1]: ["c"]}
    swarm.acked = {good[0]: ["b"], good[1]: ["c"]}
    swarm.reduce_effects = ["a"]
    swarm.reduce_sum = 0
    job = {"status": "completed", "fan_out": {"map": {
        "done": 2, "failed": 1, "pending": 0,
        "results": [None if i == poison else {"n": i, "square": i * i, "by": "a"} for i in range(3)],
        "failed_children": [{"index": poison, "message_id": "x", "error": "poison"}]}}}
    report = swarm.report(True, job, {"x"}, {"queue_pending_count": 0, "queue_leased_count": 0}, 1.0)
    failures = " | ".join(report["failures"])
    assert not report["ok"]
    assert f"child {good[0]}: 2 effects" in failures
    assert f"child {good[1]}: joined result by a" in failures  # the join must come from the child's own effect
    assert "reduce sum" in failures


def test_a_mixed_job_survives_two_kills_and_keeps_its_time_gates():
    """Plain steps, a 40-child fan-out and two time gates in one job on
    SQLite. The bus is SIGKILLed halfway through the fan-out (three slow
    plain steps are leased at that moment) and again while the last step
    waits for its not_before time. Every step and every child is done
    exactly once, the job completes, and both gated steps are posted not
    before their time and within a second of it, though nothing else was
    happening in the job by then: the timer (re-armed by the restarted bus)
    dispatched them."""
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store="sqlite", env={"BUS_MAX_MESSAGES": "50"}) as bus:
        report = harness.MixedJobSwarm(bus.url, token, agents=8, children=40, lints=3, crashers=1,
                                       restart=bus.restart, gate_restart=True, timeout=90).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["restarts"] == 2 and report["children_left_at_restart"] > 0
    assert report["plain_steps_in_flight_at_restart"] >= 1
    assert report["children_done_exactly_once"] == 40 and report["steps_done_exactly_once"] == 6
    assert set(report["step_deliveries"].values()) == {1}
    assert report["job_status"] == "completed"
    assert all(0 <= lag <= 1.0 for lag in report["gate_lag_seconds"].values())
    assert report["timer_dispatches_last_bus"] >= 1


def test_a_mixed_job_keeps_its_time_gates_on_the_memory_store():
    token = uuid.uuid4().hex
    with harness.LocalBus(token, store="memory") as bus:
        report = harness.MixedJobSwarm(bus.url, token, agents=6, children=20, lints=2, crashers=1,
                                       lint_seconds=0.3, settle_delay=1.0, publish_after=5.0,
                                       lease_seconds=1.5, timeout=60).run()
        log = bus.log_text() if not report["ok"] else ""
    assert report["ok"], (report["failures"], log)
    assert report["restarts"] == 0 and report["steps_done_exactly_once"] == 5
    assert all(0 <= lag <= 1.0 for lag in report["gate_lag_seconds"].values())


def test_the_mixed_harness_catches_an_early_gate_a_step_run_twice_and_a_late_timer():
    swarm = harness.MixedJobSwarm("http://unused", "t", agents=3, children=2, lints=1, crashers=0,
                                  settle_delay=1.0, publish_after=5.0)
    swarm.publish_not_before = 105.0
    for i in swarm.good:
        swarm.effects[i], swarm.acked[i] = ["a"], ["a"]
    for step in swarm.steps:
        swarm.step_effects[step], swarm.step_acks[step] = ["a"], ["a"]
    swarm.step_effects["plan"] = ["a", "b"]
    swarm.step_posted_ts = {"settle": 100.5, "publish": 108.0}  # settle before map+1s, publish 3 s late
    job = {"status": "completed", "state": {"map": {"completed_at": 100.0}, "lint-0": {"completed_at": 99.0},
                                            "settle": {"completed_at": 101.0}}}
    report = swarm.report_mixed(True, job, {"queue_pending_count": 0, "queue_leased_count": 0},
                                {"orchestration_timer_dispatches": 0}, 1.0)
    failures = " | ".join(report["failures"])
    assert not report["ok"]
    assert "step plan: 2 effects" in failures
    assert "step settle was posted 0.500s before its gate" in failures
    assert "step publish was posted 3.000s after its gate" in failures
    assert "timer never dispatched" in failures
