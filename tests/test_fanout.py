"""Fan-out / fan-in in the orchestration model (pure logic, no bus).

A step with ``fan_out`` splits into one child per input. The barrier joins
the children's results; the step completes when every child has finished and
at least ``min_success`` (default: all) succeeded, and fails as soon as so
many children have failed that ``min_success`` can no longer be reached.
"""

import pytest

from orchestration import (
    CHILD_CANCELED,
    CHILD_DONE,
    CHILD_FAILED,
    CHILD_PENDING,
    BarrierMode,
    BarrierSpec,
    ChildState,
    Dependency,
    FanOutSpec,
    FanOutState,
    JobSpec,
    StepSpec,
    StepState,
    StepStatus,
    build_job_state,
    get_ready_steps,
    job_summary,
    mark_step_completed,
    mark_step_failed,
    skip_unreachable,
    validate_job_spec,
)


def _fan(n, **extra):
    return FanOutState(FanOutSpec(inputs=list(range(n)), **extra),
                       [ChildState(index=i, message_id=f"m{i}") for i in range(n)])


def test_fan_out_spec_round_trips_and_defaults_to_all_children():
    spec = StepSpec.from_dict({"id": "map", "queue": "w",
                               "fan_out": {"inputs": [{"n": 1}, {"n": 2}, {"n": 3}], "max_attempts": 2}})
    assert spec.fan_out.count == 3 and spec.fan_out.required == 3
    assert spec.fan_out.result_max_bytes == 4096
    again = StepSpec.from_dict(spec.to_dict())
    assert again == spec
    job = JobSpec.from_dict({"job_id": "j", "steps": [spec.to_dict()]})
    assert JobSpec.from_dict(job.to_dict()) == job


@pytest.mark.parametrize("fan_out, message", [
    ({"inputs": []}, "at least one input"),
    ({"inputs": "abc"}, "must be a list"),
    ({"inputs": [1, 2], "min_success": 3}, "min_success"),
    ({"inputs": [1, 2], "min_success": -1}, "min_success"),
    ({"inputs": [1], "max_attempts": 0}, "max_attempts"),
    ({"inputs": [1], "result_max_bytes": 10 ** 9}, "result_max_bytes"),
    ({"inputs": ["x" * 20000]}, "input 0"),
    ({"inputs": list(range(11))}, "at most 10"),
])
def test_fan_out_spec_is_bounded(fan_out, message):
    with pytest.raises(ValueError, match=message):
        job = JobSpec.from_dict({"job_id": "j", "steps": [{"id": "map", "fan_out": fan_out}]})
        validate_job_spec(job, max_children=10)


def test_all_children_done_completes_with_results_in_input_order():
    fan = _fan(3)
    assert fan.outcome() is None
    fan.finish(2, CHILD_DONE, result={"v": 2})
    fan.finish(0, CHILD_DONE, result={"v": 0})
    assert fan.outcome() is None
    assert fan.counts() == {"total": 3, "done": 2, "failed": 0, "pending": 1, "canceled": 0}
    fan.finish(1, CHILD_DONE, result={"v": 1})
    assert fan.outcome() == StepStatus.COMPLETED
    join = fan.join()
    assert join["results"] == [{"v": 0}, {"v": 1}, {"v": 2}]
    assert join["failed_children"] == [] and join["min_success"] == 3


def test_default_policy_fails_on_the_first_dead_child():
    fan = _fan(4)
    fan.finish(0, CHILD_DONE, result=0)
    fan.finish(3, CHILD_FAILED, error="max attempts reached")
    assert fan.outcome() == StepStatus.FAILED  # no need to wait for children 1 and 2
    assert fan.join()["failed_children"] == [{"index": 3, "message_id": "m3", "error": "max attempts reached"}]


def test_min_success_tolerates_that_many_failures_and_waits_for_the_rest():
    fan = _fan(5, min_success=3)
    fan.finish(0, CHILD_FAILED, error="x")
    fan.finish(1, CHILD_FAILED, error="y")
    assert fan.outcome() is None  # 3 of the remaining 3 may still succeed
    for i in (2, 3):
        fan.finish(i, CHILD_DONE, result=i)
    assert fan.outcome() is None  # never completes while a child is still out
    fan.finish(4, CHILD_DONE, result=4)
    assert fan.outcome() == StepStatus.COMPLETED
    assert fan.join()["results"] == [None, None, 2, 3, 4]
    assert [c["index"] for c in fan.join()["failed_children"]] == [0, 1]


def test_one_failure_too_many_fails_early():
    fan = _fan(5, min_success=3)
    for i in (0, 1, 2):
        fan.finish(i, CHILD_FAILED, error="boom")
    assert fan.outcome() == StepStatus.FAILED
    assert [c.index for c in fan.cancel_pending()] == [3, 4]
    assert fan.counts()["canceled"] == 2 and fan.counts()["pending"] == 0


def test_min_success_zero_completes_even_if_every_child_fails():
    fan = _fan(2, min_success=0)
    fan.finish(0, CHILD_FAILED, error="a")
    assert fan.outcome() is None
    fan.finish(1, CHILD_FAILED, error="b")
    assert fan.outcome() == StepStatus.COMPLETED


def test_a_finished_child_is_never_counted_twice():
    fan = _fan(2)
    assert fan.finish(0, CHILD_DONE, result="first") is True
    assert fan.finish(0, CHILD_DONE, result="second") is False
    assert fan.finish(0, CHILD_FAILED, error="late") is False
    assert fan.join()["results"][0] == "first"


def test_a_redriven_child_is_waited_for_again():
    fan = _fan(3, min_success=1)
    fan.finish(0, CHILD_FAILED, error="dead")
    assert fan.reopen(0) is True
    assert fan.children[0].status == CHILD_PENDING and fan.children[0].error is None
    assert fan.reopen(0) is False  # only a failed child can be reopened


def test_fan_out_state_round_trips():
    fan = _fan(2, min_success=1)
    fan.finish(1, CHILD_DONE, result={"a": 1}, worker="w#1")
    rows = [c.to_dict() for c in fan.children]
    again = FanOutState(fan.spec, [ChildState.from_dict(r) for r in rows])
    assert again.join() == fan.join()
    assert again.children[1].worker == "w#1" and again.children[0].status == CHILD_PENDING
    assert {CHILD_PENDING, CHILD_DONE, CHILD_FAILED, CHILD_CANCELED} == {"pending", "done", "failed", "canceled"}


def test_step_state_round_trips():
    state = StepState(last_updated=1.0)
    state.mark(StepStatus.RUNNING, now=2.0)
    state.reason = "why"
    assert StepState.from_dict(state.to_dict()) == state


def test_dependents_of_a_failed_step_are_skipped_so_the_job_ends():
    job = JobSpec(job_id="j", name=None, steps=[
        StepSpec(step_id="map"),
        StepSpec(step_id="reduce", depends_on=[Dependency("map")]),
        StepSpec(step_id="publish", depends_on=[Dependency("reduce")]),
        StepSpec(step_id="cleanup", wait_for=["any"]),
        StepSpec(step_id="other"),
    ], barriers=[BarrierSpec("any", ["map"], BarrierMode.ALL_TERMINAL)])
    state = build_job_state(job, now=1)
    assert job_summary(job, state)["status"] == "running"
    mark_step_failed(state, "map", now=2)
    assert skip_unreachable(job, state, now=3) == ["reduce", "publish"]
    # an all_terminal barrier still opens after a failure: cleanup runs
    assert [s.step_id for s in get_ready_steps(job, state, now=3)] == ["cleanup", "other"]
    mark_step_completed(state, "cleanup", now=4)
    mark_step_completed(state, "other", now=4)
    summary = job_summary(job, state)
    assert summary["status"] == "failed"
    assert summary["steps"] == {"completed": 2, "failed": 1, "skipped": 2}


def test_job_summary_completed():
    job = JobSpec(job_id="j", name=None, steps=[StepSpec(step_id="a")])
    state = build_job_state(job, now=1)
    mark_step_completed(state, "a", now=2)
    assert job_summary(job, state) == {"status": "completed", "steps": {"completed": 1}}
