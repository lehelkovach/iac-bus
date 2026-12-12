"""The orchestration timer: one background thread that wakes when the
earliest time gate of any job comes due, sleeps (bounded) in between, and is
not running at all while nothing is due."""

import threading
import time

from job_timer import DueTimer


class Clocked:
    """A schedule the timer reads: due times, and a record of when it fired."""

    def __init__(self):
        self.lock = threading.Lock()
        self.due = []
        self.fired = []
        self.calls = 0

    def next_due(self):
        with self.lock:
            self.calls += 1
            return min(self.due) if self.due else None

    def on_due(self):
        now = time.time()
        with self.lock:
            self.fired.append(now)
            self.due = [d for d in self.due if d > now]

    def add(self, when):
        with self.lock:
            self.due.append(when)


def _wait(predicate, seconds=3.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_it_fires_at_the_due_time_not_before():
    sched = Clocked()
    timer = DueTimer(sched.next_due, sched.on_due, max_wait=5.0)
    try:
        due = time.time() + 0.3
        sched.add(due)
        timer.poke()
        assert _wait(lambda: sched.fired)
        assert sched.fired[0] >= due
        assert sched.fired[0] - due < 0.2
        assert len(sched.fired) == 1
    finally:
        timer.stop()


def test_no_thread_runs_while_nothing_is_due():
    sched = Clocked()
    timer = DueTimer(sched.next_due, sched.on_due, max_wait=5.0)
    try:
        timer.poke()
        assert _wait(lambda: not timer.running)
        sched.add(time.time() + 0.1)
        timer.poke()
        assert timer.running
        assert _wait(lambda: sched.fired and not timer.running)
    finally:
        timer.stop()


def test_an_earlier_gate_poked_in_wakes_the_sleeping_timer():
    sched = Clocked()
    timer = DueTimer(sched.next_due, sched.on_due, max_wait=30.0)
    try:
        sched.add(time.time() + 20)
        timer.poke()
        time.sleep(0.05)
        soon = time.time() + 0.2
        sched.add(soon)
        timer.poke()
        assert _wait(lambda: sched.fired, 2.0)
        assert sched.fired[0] >= soon
    finally:
        timer.stop()


def test_sleep_is_bounded_and_it_does_not_spin():
    """With a gate far away the thread re-checks every max_wait, no more often."""
    sched = Clocked()
    timer = DueTimer(sched.next_due, sched.on_due, max_wait=0.1)
    try:
        sched.add(time.time() + 60)
        timer.poke()
        time.sleep(0.55)
        calls = sched.calls
        assert 3 <= calls <= 10, calls
        assert not sched.fired
    finally:
        timer.stop()


def test_a_failing_callback_does_not_kill_the_timer_or_spin():
    calls = []

    def boom():
        calls.append(time.time())
        raise RuntimeError("boom")

    due = [time.time() + 0.05]
    timer = DueTimer(lambda: due[0], boom, max_wait=0.2)
    try:
        timer.poke()
        time.sleep(0.6)
        assert 1 <= len(calls) <= 5, len(calls)  # retried after max_wait, not in a tight loop
        assert timer.running
    finally:
        timer.stop()
    assert _wait(lambda: not timer.running)
