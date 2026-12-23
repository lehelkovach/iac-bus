#!/usr/bin/env python3
"""Long-poll claims: callers waiting for a queue item, served in arrival order.

A claim with ``wait_seconds`` that finds nothing it may take registers a
waiter on its queue and blocks. Work is handed to waiters by ``dispatch``:
for each waiter, oldest first, it tries a claim with that waiter's own
worker name, lease and routing audience, and hands over what it gets. So:

* one new item wakes exactly one waiter (the longest-waiting one it is
  routed to); the others keep sleeping instead of racing for it;
* an item addressed to someone else never wakes or satisfies a waiter,
  because the claim made for it uses its audience;
* nothing is reserved: an ordinary claim (no wait) can still take an item
  before a waiter is served, and every hand-off is an ordinary store claim,
  so an item is still leased to exactly one caller.

What makes an item claimable is either an event the bus sees (a post, a
nack, a redrive, a re-address: the bus calls ``dispatch``) or the clock (a
lease running out, a retry backoff ending). For the clock, the waiter at the
head of each queue sleeps only until the store's ``next_due`` time (or a
safety tick) and then dispatches. When the head leaves, the next waiter is
woken to take over that duty.

A waiter whose HTTP client has gone away can still be handed an item; its
lease then runs out and the item is redelivered (the attempt counts), the
same as a claim whose response is lost.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional

# The head waiter re-checks at least this often even with nothing due.
DEFAULT_TICK_SECONDS = 1.0
# Never sleep less than this before a due time (avoids spinning on ties).
MIN_SLICE_SECONDS = 0.005


class Waiter:
    __slots__ = ("queue", "worker", "lease_seconds", "audience", "run_id", "event", "message", "cancelled")

    def __init__(self, queue: str, worker: str, lease_seconds: float, audience: Any, run_id: str = ""):
        self.queue = queue
        self.worker = worker
        self.lease_seconds = lease_seconds
        self.audience = audience
        self.run_id = run_id
        self.event = threading.Event()
        self.message: Optional[Dict[str, Any]] = None
        self.cancelled = False


class ClaimWaiters:
    """``claim(waiter)`` makes one store claim for a waiter (or returns None);
    ``next_due(queue)`` is the store's next clock-driven readiness time in
    seconds from now, or None. ``on_handoff(waiter, message)`` is called
    after a waiter has been handed an item (metrics, logs)."""

    def __init__(
        self,
        claim: Callable[[Waiter], Optional[Dict[str, Any]]],
        next_due: Callable[[str], Optional[float]],
        tick_seconds: float = DEFAULT_TICK_SECONDS,
        on_handoff: Optional[Callable[[Waiter, Dict[str, Any]], None]] = None,
        before_dispatch: Optional[Callable[[], None]] = None,
    ):
        self._claim = claim
        self._next_due = next_due
        self._tick = max(float(tick_seconds), MIN_SLICE_SECONDS)
        self._on_handoff = on_handoff
        self._before_dispatch = before_dispatch
        # One re-entrant lock: dispatch may run inside a claim's side effects.
        self._lock = threading.RLock()
        self._queues: Dict[str, List[Waiter]] = {}

    # ---------------------------------------------------------------- state

    def count(self, queue: Optional[str] = None) -> int:
        with self._lock:
            if queue is not None:
                return len(self._queues.get(queue, ()))
            return sum(len(w) for w in self._queues.values())

    def _remove_locked(self, waiter: Waiter) -> None:
        waiters = self._queues.get(waiter.queue)
        if not waiters or waiter not in waiters:
            return
        was_head = waiters[0] is waiter
        waiters.remove(waiter)
        if not waiters:
            del self._queues[waiter.queue]
        elif was_head:
            waiters[0].event.set()  # the new head takes over the clock

    def _serve_locked(self, waiter: Waiter, message: Dict[str, Any]) -> None:
        waiter.message = message
        self._remove_locked(waiter)
        waiter.event.set()

    # ------------------------------------------------------------- dispatch

    def dispatch(self, queue: str, hint: Optional[Callable[[Waiter], bool]] = None) -> int:
        """Hand claimable items in ``queue`` to its waiters, oldest first.

        With ``hint`` (a new or re-addressed item: is it routed to this
        waiter?), only waiters it matches are tried and dispatch stops after
        the first hand-off: one item wakes one waiter. Without it every
        waiter is tried. Returns the number of hand-offs."""
        if not queue:
            return 0
        served: List[tuple] = []
        with self._lock:
            waiters = self._queues.get(queue)
            if not waiters:
                return 0
            if self._before_dispatch is not None:
                self._before_dispatch()
            for waiter in list(waiters):
                if waiter.message is not None or waiter.cancelled or waiter not in waiters:
                    continue
                if hint is not None and not hint(waiter):
                    continue
                message = self._claim(waiter)
                if message is None:
                    continue
                self._serve_locked(waiter, message)
                served.append((waiter, message))
                if hint is not None:
                    break
            if hint is None or not served:
                # Let the head recompute when the next item is due (a nack
                # with a delay, a renewed lease) instead of sleeping on an old time.
                remaining = self._queues.get(queue)
                if remaining:
                    remaining[0].event.set()
        if self._on_handoff is not None:
            for waiter, message in served:
                self._on_handoff(waiter, message)
        return len(served)

    def cancel_run(self, run_id: str) -> int:
        """Release the waits of a run that has ended (they return nothing)."""
        if not run_id:
            return 0
        released = 0
        with self._lock:
            for waiters in list(self._queues.values()):
                for waiter in list(waiters):
                    if waiter.run_id == run_id:
                        waiter.cancelled = True
                        self._remove_locked(waiter)
                        waiter.event.set()
                        released += 1
        return released

    # ----------------------------------------------------------------- wait

    def wait(self, waiter: Waiter, timeout: float) -> Optional[Dict[str, Any]]:
        """Claim now, or wait up to ``timeout`` seconds to be handed an item."""
        with self._lock:
            # Claim and register under one lock: a post that lands between a
            # failed claim and the registration would otherwise be missed.
            message = self._claim(waiter)
            if message is not None:
                return message
            if timeout <= 0:
                return None
            self._queues.setdefault(waiter.queue, []).append(waiter)
        deadline = time.monotonic() + timeout
        try:
            while True:
                with self._lock:
                    if waiter.message is not None or waiter.cancelled:
                        break
                    waiter.event.clear()
                    waiters = self._queues.get(waiter.queue) or []
                    is_head = bool(waiters) and waiters[0] is waiter
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if is_head:
                    due = self._next_due(waiter.queue)
                    slice_ = min(remaining, self._tick)
                    if due is not None:
                        slice_ = min(slice_, max(due, MIN_SLICE_SECONDS))
                else:
                    slice_ = remaining
                woken = waiter.event.wait(slice_)
                if not woken and is_head and slice_ < remaining:
                    self.dispatch(waiter.queue)  # something may have come due
        finally:
            with self._lock:
                self._remove_locked(waiter)
        return waiter.message
