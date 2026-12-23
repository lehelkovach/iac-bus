#!/usr/bin/env python3
"""
Dependency-aware orchestration helpers for multi-agent work.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional

# Fan-out bounds (the bus can lower the child count with BUS_FANOUT_MAX_CHILDREN).
FAN_OUT_MAX_CHILDREN = 1000
FAN_OUT_INPUT_MAX_BYTES = 16384
FAN_OUT_RESULT_MAX_BYTES_DEFAULT = 4096
FAN_OUT_RESULT_MAX_BYTES_LIMIT = 65536

# A fan-out child's state in the barrier.
CHILD_PENDING = "pending"    # queued or leased: still out
CHILD_DONE = "done"          # acked; its result is joined
CHILD_FAILED = "failed"      # dead-lettered (attempts used up, or rejected)
CHILD_CANCELED = "canceled"  # withdrawn unclaimed after its step had already resolved
CHILD_STATUSES = (CHILD_PENDING, CHILD_DONE, CHILD_FAILED, CHILD_CANCELED)


def json_size(value: Any) -> int:
    """Bytes of ``value`` as compact JSON (how inputs and results are bounded)."""
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"

    @property
    def terminal(self) -> bool:
        return self in {StepStatus.COMPLETED, StepStatus.FAILED, StepStatus.SKIPPED, StepStatus.TIMED_OUT}


class BarrierMode(str, Enum):
    ALL_COMPLETED = "all_completed"
    ALL_TERMINAL = "all_terminal"


@dataclass(frozen=True)
class Dependency:
    step_id: str
    min_delay_seconds: Optional[int] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Dependency":
        return cls(
            step_id=data["step_id"],
            min_delay_seconds=data.get("min_delay_seconds"),
        )

    def to_dict(self) -> Dict[str, Any]:
        data = {"step_id": self.step_id}
        if self.min_delay_seconds is not None:
            data["min_delay_seconds"] = self.min_delay_seconds
        return data


@dataclass(frozen=True)
class BarrierSpec:
    barrier_id: str
    requires: list[str]
    mode: BarrierMode = BarrierMode.ALL_COMPLETED

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BarrierSpec":
        mode = data.get("mode", BarrierMode.ALL_COMPLETED.value)
        return cls(
            barrier_id=data["id"],
            requires=list(data.get("requires", [])),
            mode=BarrierMode(mode),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.barrier_id,
            "requires": list(self.requires),
            "mode": self.mode.value,
        }


@dataclass(frozen=True)
class FanOutSpec:
    """Split one step into one queue item per input.

    ``min_success`` (default: every child) is how many children must succeed
    for the step to complete; ``max_attempts`` is each child's delivery
    budget before it is dead-lettered (default: the bus's); a child's ack may
    carry a JSON ``result`` of at most ``result_max_bytes``."""

    inputs: list
    min_success: Optional[int] = None
    max_attempts: Optional[int] = None
    result_max_bytes: int = FAN_OUT_RESULT_MAX_BYTES_DEFAULT

    @property
    def count(self) -> int:
        return len(self.inputs)

    @property
    def required(self) -> int:
        return self.count if self.min_success is None else self.min_success

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FanOutSpec":
        if not isinstance(data, Mapping):
            raise ValueError("fan_out must be an object")
        inputs = data.get("inputs")
        if not isinstance(inputs, list):
            raise ValueError("fan_out.inputs must be a list")
        return cls(
            inputs=list(inputs),
            min_success=data.get("min_success"),
            max_attempts=data.get("max_attempts"),
            result_max_bytes=data.get("result_max_bytes", FAN_OUT_RESULT_MAX_BYTES_DEFAULT),
        )

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"inputs": list(self.inputs)}
        if self.min_success is not None:
            data["min_success"] = self.min_success
        if self.max_attempts is not None:
            data["max_attempts"] = self.max_attempts
        if self.result_max_bytes != FAN_OUT_RESULT_MAX_BYTES_DEFAULT:
            data["result_max_bytes"] = self.result_max_bytes
        return data

    def validate(self, step_id: str, max_children: int = FAN_OUT_MAX_CHILDREN) -> None:
        where = f"step {step_id} fan_out"
        if not self.inputs:
            raise ValueError(f"{where} needs at least one input")
        if self.count > max_children:
            raise ValueError(f"{where} has {self.count} inputs; at most {max_children} are allowed")
        for index, item in enumerate(self.inputs):
            try:
                size = json_size(item)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{where} input {index} is not JSON: {exc}") from exc
            if size > FAN_OUT_INPUT_MAX_BYTES:
                raise ValueError(f"{where} input {index} is {size} bytes; at most {FAN_OUT_INPUT_MAX_BYTES}")
        if (not _is_int(self.min_success) and self.min_success is not None) or (
                self.min_success is not None and not 0 <= self.min_success <= self.count):
            raise ValueError(f"{where}.min_success must be an integer from 0 to {self.count}")
        if self.max_attempts is not None and (not _is_int(self.max_attempts) or self.max_attempts < 1):
            raise ValueError(f"{where}.max_attempts must be an integer >= 1")
        if not _is_int(self.result_max_bytes) or not 1 <= self.result_max_bytes <= FAN_OUT_RESULT_MAX_BYTES_LIMIT:
            raise ValueError(f"{where}.result_max_bytes must be an integer from 1 to {FAN_OUT_RESULT_MAX_BYTES_LIMIT}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class StepSpec:
    step_id: str
    title: Optional[str] = None
    description: Optional[str] = None
    depends_on: list[Dependency] = field(default_factory=list)
    wait_for: list[str] = field(default_factory=list)
    not_before_ts: Optional[float] = None
    deadline_ts: Optional[float] = None
    parallel_group: Optional[str] = None
    queue: Optional[str] = None
    priority: int = 0
    metadata: Optional[Dict[str, Any]] = None
    fan_out: Optional[FanOutSpec] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StepSpec":
        dependencies = []
        for item in data.get("depends_on", []):
            if isinstance(item, str):
                dependencies.append(Dependency(step_id=item))
            else:
                dependencies.append(Dependency.from_dict(item))
        return cls(
            step_id=data["id"],
            title=data.get("title"),
            description=data.get("description"),
            depends_on=dependencies,
            wait_for=list(data.get("wait_for", [])),
            not_before_ts=data.get("not_before_ts"),
            deadline_ts=data.get("deadline_ts"),
            parallel_group=data.get("parallel_group"),
            queue=data.get("queue"),
            priority=int(data.get("priority", 0)),
            metadata=data.get("metadata"),
            fan_out=FanOutSpec.from_dict(data["fan_out"]) if data.get("fan_out") is not None else None,
        )

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.step_id,
            "title": self.title,
            "description": self.description,
            "depends_on": [dep.to_dict() for dep in self.depends_on] if self.depends_on else None,
            "wait_for": list(self.wait_for) if self.wait_for else None,
            "not_before_ts": self.not_before_ts,
            "deadline_ts": self.deadline_ts,
            "parallel_group": self.parallel_group,
            "queue": self.queue,
            "priority": self.priority if self.priority != 0 else None,
            "metadata": self.metadata,
            "fan_out": self.fan_out.to_dict() if self.fan_out else None,
        }
        return {key: value for key, value in data.items() if value is not None}

    def brief(self) -> Dict[str, Any]:
        """What a child item carries about its step (not the other inputs)."""
        data = {"id": self.step_id, "title": self.title, "description": self.description,
                "metadata": self.metadata}
        return {key: value for key, value in data.items() if value is not None}


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    name: Optional[str]
    steps: list[StepSpec]
    barriers: list[BarrierSpec] = field(default_factory=list)
    description: Optional[str] = None
    created_at: Optional[float] = None
    deadline_ts: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None

    def step_map(self) -> Dict[str, StepSpec]:
        return {step.step_id: step for step in self.steps}

    def barrier_map(self) -> Dict[str, BarrierSpec]:
        return {barrier.barrier_id: barrier for barrier in self.barriers}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "JobSpec":
        steps = [StepSpec.from_dict(item) for item in data.get("steps", [])]
        barriers = [BarrierSpec.from_dict(item) for item in data.get("barriers", [])]
        return cls(
            job_id=data["job_id"],
            name=data.get("name"),
            description=data.get("description"),
            created_at=data.get("created_at"),
            deadline_ts=data.get("deadline_ts"),
            steps=steps,
            barriers=barriers,
            metadata=data.get("metadata"),
        )

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "job_id": self.job_id,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at,
            "deadline_ts": self.deadline_ts,
            "steps": [step.to_dict() for step in self.steps],
            "barriers": [barrier.to_dict() for barrier in self.barriers] if self.barriers else None,
            "metadata": self.metadata,
        }
        return {key: value for key, value in data.items() if value is not None}


@dataclass
class StepState:
    status: StepStatus = StepStatus.PENDING
    assigned_to: Optional[str] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    last_updated: Optional[float] = None
    attempts: int = 0
    reason: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StepState":
        return cls(
            status=StepStatus(data.get("status", StepStatus.PENDING.value)),
            assigned_to=data.get("assigned_to"),
            started_at=data.get("started_at"),
            completed_at=data.get("completed_at"),
            last_updated=data.get("last_updated"),
            attempts=int(data.get("attempts") or 0),
            reason=data.get("reason"),
        )

    def mark(self, status: StepStatus, now: Optional[float] = None) -> None:
        now = _now(now)
        self.status = status
        self.last_updated = now
        if status == StepStatus.RUNNING:
            self.started_at = now
            self.attempts += 1
        if status.terminal:
            self.completed_at = now

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "status": self.status.value,
            "assigned_to": self.assigned_to,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "last_updated": self.last_updated,
            "attempts": self.attempts,
            "reason": self.reason,
        }
        return {key: value for key, value in data.items() if value is not None}


@dataclass
class ChildState:
    """One fan-out child: its queue item and how it ended."""

    index: int
    message_id: str
    status: str = CHILD_PENDING
    result: Any = None
    error: Optional[str] = None
    worker: Optional[str] = None
    finished_at: Optional[float] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ChildState":
        return cls(index=int(data["index"]), message_id=data["message_id"],
                   status=data.get("status", CHILD_PENDING), result=data.get("result"),
                   error=data.get("error"), worker=data.get("worker"), finished_at=data.get("finished_at"))

    def to_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "message_id": self.message_id, "status": self.status,
                "result": self.result, "error": self.error, "worker": self.worker,
                "finished_at": self.finished_at}


class FanOutState:
    """The barrier of one fan-out step.

    Policy: the step completes when no child is still out and at least
    ``min_success`` children are done; it fails as soon as more than
    ``count - min_success`` children have failed (it can no longer
    succeed), without waiting for the rest. It never waits on a child that
    is not in the queue: a child is out until it is acked (done) or
    dead-lettered (failed)."""

    def __init__(self, spec: FanOutSpec, children: List[ChildState]):
        self.spec = spec
        self.children = sorted(children, key=lambda c: c.index)

    def counts(self) -> Dict[str, int]:
        counts = {"total": len(self.children)}
        for status in CHILD_STATUSES:
            counts[status] = sum(1 for c in self.children if c.status == status)
        return counts

    def outcome(self) -> Optional[StepStatus]:
        counts = self.counts()
        lost = counts[CHILD_FAILED] + counts[CHILD_CANCELED]
        if lost > counts["total"] - self.spec.required:
            return StepStatus.FAILED
        if counts[CHILD_PENDING] == 0:
            return StepStatus.COMPLETED
        return None

    def failure_reason(self) -> str:
        counts = self.counts()
        return (f"{counts[CHILD_FAILED]} of {counts['total']} children failed; "
                f"min_success {self.spec.required} cannot be reached")

    def finish(self, index: int, status: str, result: Any = None, error: Optional[str] = None,
               worker: Optional[str] = None, now: Optional[float] = None) -> bool:
        """Record how a child ended. Only a child still out can end, so a
        child is never counted twice. True if it was recorded."""
        child = self.children[index]
        if child.status != CHILD_PENDING:
            return False
        child.status = status
        child.result = result if status == CHILD_DONE else None
        child.error = error
        child.worker = worker
        child.finished_at = _now(now)
        return True

    def reopen(self, index: int) -> bool:
        """A failed child was redriven: wait for it again."""
        child = self.children[index]
        if child.status != CHILD_FAILED:
            return False
        child.status, child.error, child.worker, child.finished_at = CHILD_PENDING, None, None, None
        return True

    def cancel_pending(self, reason: str = "withdrawn", now: Optional[float] = None) -> List[ChildState]:
        canceled = []
        for child in self.children:
            if child.status == CHILD_PENDING:
                child.status, child.error, child.finished_at = CHILD_CANCELED, reason, _now(now)
                canceled.append(child)
        return canceled

    def join(self, include_results: bool = True) -> Dict[str, Any]:
        """Progress and the joined result: ``results`` in input order (None
        for a child that did not succeed) and the failed children."""
        data: Dict[str, Any] = dict(self.counts(), min_success=self.spec.required)
        data["failed_children"] = [{"index": c.index, "message_id": c.message_id, "error": c.error}
                                   for c in self.children if c.status == CHILD_FAILED]
        if include_results:
            data["results"] = [c.result if c.status == CHILD_DONE else None for c in self.children]
        return data


@dataclass
class JobState:
    job_id: str
    step_states: Dict[str, StepState]

    def get_state(self, step_id: str) -> StepState:
        return self.step_states[step_id]


def _now(value: Optional[float] = None) -> float:
    return value if value is not None else time.time()


def validate_job_spec(job: JobSpec, max_children: int = FAN_OUT_MAX_CHILDREN) -> None:
    step_ids = [step.step_id for step in job.steps]
    if len(step_ids) != len(set(step_ids)):
        raise ValueError("duplicate step ids in job spec")
    known = set(step_ids)
    for step in job.steps:
        for dep in step.depends_on:
            if dep.step_id not in known:
                raise ValueError(f"dependency {dep.step_id} not found in job {job.job_id}")
    for barrier in job.barriers:
        for step_id in barrier.requires:
            if step_id not in known:
                raise ValueError(f"barrier {barrier.barrier_id} references unknown step {step_id}")
    for step in job.steps:
        if step.fan_out is not None:
            step.fan_out.validate(step.step_id, max_children)


def build_job_state(job: JobSpec, now: Optional[float] = None) -> JobState:
    now = _now(now)
    state = {step.step_id: StepState(last_updated=now) for step in job.steps}
    return JobState(job_id=job.job_id, step_states=state)


def update_timeouts(job: JobSpec, state: JobState, now: Optional[float] = None) -> list[str]:
    now = _now(now)
    timed_out = []
    for step in job.steps:
        if step.deadline_ts is None:
            continue
        step_state = state.get_state(step.step_id)
        if step_state.status != StepStatus.PENDING:
            continue
        if now > step.deadline_ts:
            step_state.mark(StepStatus.TIMED_OUT, now)
            timed_out.append(step.step_id)
    return timed_out


def _barrier_open(barrier: BarrierSpec, state: JobState) -> bool:
    statuses = [state.get_state(step_id).status for step_id in barrier.requires]
    if barrier.mode == BarrierMode.ALL_TERMINAL:
        return all(status.terminal for status in statuses)
    return all(status == StepStatus.COMPLETED for status in statuses)


def _dependencies_satisfied(step: StepSpec, state: JobState, now: float) -> bool:
    for dep in step.depends_on:
        dep_state = state.get_state(dep.step_id)
        if dep_state.status != StepStatus.COMPLETED:
            return False
        if dep.min_delay_seconds is not None:
            if dep_state.completed_at is None:
                return False
            if now < dep_state.completed_at + dep.min_delay_seconds:
                return False
    return True


def get_ready_steps(job: JobSpec, state: JobState, now: Optional[float] = None) -> list[StepSpec]:
    now = _now(now)
    update_timeouts(job, state, now)
    barriers = job.barrier_map()
    ready = []
    for step in job.steps:
        step_state = state.get_state(step.step_id)
        if step_state.status != StepStatus.PENDING:
            continue
        if step.not_before_ts is not None and now < step.not_before_ts:
            continue
        if step.deadline_ts is not None and now > step.deadline_ts:
            continue
        if not _dependencies_satisfied(step, state, now):
            continue
        barrier_blocked = False
        for barrier_id in step.wait_for:
            barrier = barriers.get(barrier_id)
            if not barrier:
                continue
            if not _barrier_open(barrier, state):
                barrier_blocked = True
                break
        if barrier_blocked:
            continue
        ready.append(step)
    ready.sort(key=lambda item: (-item.priority, item.step_id))
    return ready


def mark_step_running(state: JobState, step_id: str, now: Optional[float] = None, assigned_to: Optional[str] = None) -> None:
    step_state = state.get_state(step_id)
    step_state.assigned_to = assigned_to
    step_state.mark(StepStatus.RUNNING, now)


def mark_step_completed(state: JobState, step_id: str, now: Optional[float] = None) -> None:
    state.get_state(step_id).mark(StepStatus.COMPLETED, now)


def mark_step_failed(state: JobState, step_id: str, now: Optional[float] = None) -> None:
    state.get_state(step_id).mark(StepStatus.FAILED, now)


def mark_step_skipped(state: JobState, step_id: str, now: Optional[float] = None) -> None:
    state.get_state(step_id).mark(StepStatus.SKIPPED, now)


def job_is_complete(job: JobSpec, state: JobState) -> bool:
    return all(state.get_state(step.step_id).status.terminal for step in job.steps)


def iter_pending_steps(job: JobSpec, state: JobState) -> Iterable[StepSpec]:
    for step in job.steps:
        if state.get_state(step.step_id).status == StepStatus.PENDING:
            yield step


_UNREACHABLE = {StepStatus.FAILED, StepStatus.SKIPPED, StepStatus.TIMED_OUT}


def skip_unreachable(job: JobSpec, state: JobState, now: Optional[float] = None) -> list[str]:
    """Skip pending steps that can never run: a step they depend on, or a
    step an ``all_completed`` barrier they wait for requires, failed, timed
    out or was skipped. Repeats until nothing changes, so a chain of
    dependents ends too and the job finishes. Returns the skipped ids."""
    now = _now(now)
    barriers = job.barrier_map()
    skipped: list[str] = []
    changed = True
    while changed:
        changed = False
        for step in job.steps:
            step_state = state.get_state(step.step_id)
            if step_state.status != StepStatus.PENDING:
                continue
            blocked = [dep.step_id for dep in step.depends_on]
            for barrier_id in step.wait_for:
                barrier = barriers.get(barrier_id)
                if barrier and barrier.mode == BarrierMode.ALL_COMPLETED:
                    blocked.extend(barrier.requires)
            cause = next((sid for sid in blocked if state.get_state(sid).status in _UNREACHABLE), None)
            if cause is None:
                continue
            step_state.mark(StepStatus.SKIPPED, now)
            step_state.reason = f"{cause} {state.get_state(cause).status.value}"
            skipped.append(step.step_id)
            changed = True
    return skipped


# A deadline passes strictly after ``deadline_ts`` (see update_timeouts): wake just after it.
DEADLINE_SLACK_SECONDS = 0.001


def advance(job: JobSpec, state: JobState, now: Optional[float] = None) -> list[StepSpec]:
    """One evaluation pass: time out pending steps past their deadline, skip
    steps that can no longer run (so a timed-out step's dependents end in
    the same pass), and return the steps that are ready now."""
    now = _now(now)
    update_timeouts(job, state, now)
    skip_unreachable(job, state, now)
    return get_ready_steps(job, state, now)


def next_gate(job: JobSpec, state: JobState, now: Optional[float] = None,
              dispatched: Iterable[str] = ()) -> Optional[float]:
    """The earliest future time at which the clock alone can change this
    job: a pending step's ``not_before_ts``, a completed dependency's
    ``completed_at + min_delay_seconds``, or a pending step's deadline.
    Steps in ``dispatched`` already have their item and wait only for their
    deadline. None when no gate is ahead (only an event can change the job)."""
    now = _now(now)
    handed_out = set(dispatched)
    times: list[float] = []
    for step in job.steps:
        if state.get_state(step.step_id).status != StepStatus.PENDING:
            continue
        if step.deadline_ts is not None and step.deadline_ts + DEADLINE_SLACK_SECONDS > now:
            times.append(step.deadline_ts + DEADLINE_SLACK_SECONDS)
        if step.step_id in handed_out:
            continue
        if step.not_before_ts is not None and step.not_before_ts > now:
            times.append(step.not_before_ts)
        for dep in step.depends_on:
            if dep.min_delay_seconds is None:
                continue
            dep_state = state.get_state(dep.step_id)
            if dep_state.status == StepStatus.COMPLETED and dep_state.completed_at is not None:
                due = dep_state.completed_at + dep.min_delay_seconds
                if due > now:
                    times.append(due)
    return min(times) if times else None


def job_summary(job: JobSpec, state: JobState) -> Dict[str, Any]:
    """``status``: running until every step is terminal, then failed if any
    step failed or timed out, canceled if any was skipped, else completed."""
    counts: Dict[str, int] = {}
    for step in job.steps:
        status = state.get_state(step.step_id).status
        counts[status.value] = counts.get(status.value, 0) + 1
    statuses = {state.get_state(step.step_id).status for step in job.steps}
    if not all(status.terminal for status in statuses):
        overall = "running"
    elif statuses & {StepStatus.FAILED, StepStatus.TIMED_OUT}:
        overall = "failed"
    elif StepStatus.SKIPPED in statuses:
        overall = "canceled"
    else:
        overall = "completed"
    return {"status": overall, "steps": dict(sorted(counts.items()))}
