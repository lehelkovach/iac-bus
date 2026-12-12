#!/usr/bin/env python3
"""The orchestration timer: dispatch time-gated steps when their time comes.

A step can wait for the clock (``not_before_ts``, a dependency's
``min_delay_seconds``, a ``deadline_ts`` that times it out). Without a timer
those gates are only looked at when some other job event happens, so a gated
step in a quiet job would wait forever. ``DueTimer`` runs one background
thread that:

* asks ``next_due()`` for the earliest gate of any job (an absolute
  ``time.time()`` value, or None), and sleeps until then, at most
  ``max_wait`` seconds at a time (a clock jump or a missed poke costs at
  most that);
* calls ``on_due()`` once the earliest gate has come (the bus dispatches
  whatever the clock made ready, and the jobs' gates move on);
* is woken early by ``poke()`` whenever a job's gates change (a new job, a
  step that completed), so an earlier gate is never slept through;
* exits when nothing is due, and is started again by the next ``poke()``
  that finds something due: no thread, and no wake-ups, while no job waits
  for the clock.

It never spins: a gate that ``on_due`` did not move (a failing callback, a
gate it could not act on) is retried after ``max_wait``, not at once.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

DEFAULT_MAX_WAIT_SECONDS = 5.0

logger = logging.getLogger("iac_bus.job_timer")


class DueTimer:
    def __init__(self, next_due: Callable[[], Optional[float]], on_due: Callable[[], None],
                 max_wait: float = DEFAULT_MAX_WAIT_SECONDS, name: str = "iac-bus-job-timer",
                 clock: Callable[[], float] = time.time):
        self._next_due = next_due
        self._on_due = on_due
        self.max_wait = max(float(max_wait), 0.01)
        self._name = name
        self._clock = clock
        self._cond = threading.Condition()
        self._generation = 0
        self._thread: Optional[threading.Thread] = None
        self._stopped = False

    @property
    def running(self) -> bool:
        with self._cond:
            return self._thread is not None

    def poke(self) -> None:
        """Gates changed: re-read them (and start the thread if it is idle)."""
        with self._cond:
            if self._stopped:
                return
            self._generation += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            else:
                self._cond.notify_all()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def _run(self) -> None:
        last_fired: Optional[float] = None
        while True:
            with self._cond:
                if self._stopped:
                    self._thread = None
                    return
                generation = self._generation
            try:
                due = self._next_due()
            except Exception:  # noqa: BLE001 - a broken schedule must not kill the timer
                logger.exception("job_timer_next_due_failed")
                due, last_fired = None, None
                self._sleep(generation, self.max_wait)
                continue
            now = self._clock()
            if due is None:
                with self._cond:
                    if self._stopped or self._generation == generation:
                        self._thread = None  # idle: nothing waits for the clock
                        return
                continue
            if due <= now and due != last_fired:
                last_fired = due
                try:
                    self._on_due()
                except Exception:  # noqa: BLE001
                    logger.exception("job_timer_on_due_failed")
                continue
            if due <= now:
                # on_due already ran for this gate and it did not move: try again after max_wait.
                self._sleep(generation, self.max_wait)
                last_fired = None
                continue
            self._sleep(generation, min(due - now, self.max_wait))

    def _sleep(self, generation: int, seconds: float) -> None:
        with self._cond:
            if not self._stopped and self._generation == generation:
                self._cond.wait(seconds)
