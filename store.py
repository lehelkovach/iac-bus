#!/usr/bin/env python3
"""
Storage backends for the IAC Bus.

Two interchangeable backends sit behind the same small interface:

* ``MemoryStore`` (default) keeps messages in a plain list and agent records
  in a dict. It is exactly the behaviour the bus has always had: a restart
  clears everything.
* ``SqliteStore`` (opt-in, ``IAC_BUS_STORE=sqlite``) persists the same records
  to a SQLite file named by ``IAC_BUS_DB`` so queued messages, leases and
  agent registrations survive a process restart. Ported from the closed
  PR #8 branch (``cursor/iac-bus-v0-1-coordination-ba28``) and trimmed to
  what the current HTTP API needs; the lock/endpoint tables from that branch
  were left behind.

Each backend also carries ``locks`` (``locks.py``), ``runs`` (``runs.py``) and
``a2a_tasks`` (``a2a_interop.py``). They work in memory; with SQLite they also
write through ``SqliteJournal`` and reload on startup, so locks (with the
fencing counter), run tokens and A2A tasks survive a restart. ``/health``
reports ``locks_durable``.

Queue items carry ``attempts`` (deliveries so far), ``max_attempts`` and
``not_before`` (retry backoff). A nack or an expired lease is a failed
attempt; at ``max_attempts`` the item becomes ``dead`` (a dead letter) and is
kept, listable and redrivable, instead of being retried forever or dropped.
Queue items are never evicted by the message cap or the retention window;
only an explicit ``ttl_seconds`` on a pending item, or the dead-letter
retention, removes them.

Priority: a queue item's ``priority`` is an integer in
[``PRIORITY_MIN``, ``PRIORITY_MAX``] (default 0). A claim takes the
highest-priority ready item routed to the caller, oldest first among equals
(insertion order in memory, ``seq`` in SQLite). Priority never changes after
the post, so it survives nacks, lease expiry, dead-lettering and redrive.
``next_due`` tells a long-poll waiter when a leased or backing-off item next
becomes claimable on its own.

Directed routing: a message or queue item may carry ``recipient`` (an agent's
handle, or one run's actor ``handle#abc123``) and/or ``group``. Reads and
claims take an ``Audience`` (who is asking, derived by the bus from a run
token) and only return what is routed to it: unaddressed items, items for its
handle or actor, items for one of its groups (both must match when both are
set), and for reads also what it sent. ``audience=None`` means no filter (the
operator's view and internal callers). Addressed items are never dropped for
lack of a member; ``list_addressed`` lets the bus report the unroutable ones.

Orchestration jobs: each backend carries ``jobs``, where the bus saves a
job's spec, its step states and its fan-out children. In memory it keeps
nothing (the bus's own job table is the state); with SQLite the rows go to
``orchestration_jobs`` and ``orchestration_children`` and a restarted bus
rebuilds its jobs from them. ``ack_queue(..., child=row)`` deletes the item
and records the child's result in one transaction, so a child is never both
gone from the queue and missing its result.

Both backends keep the message dict shape the HTTP API already returns, so
switching backend never changes a response body. The metrics counters stay
in memory in either mode.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from locks import MemoryLockTable
from a2a_interop import MemoryA2ATaskTable
from runs import MemoryRunTable

STATUS_PUBLISHED = "published"
STATUS_PENDING = "pending"
STATUS_LEASED = "leased"
STATUS_DEAD = "dead"
LIVE_QUEUE_STATUSES = (STATUS_PENDING, STATUS_LEASED)

DEAD_MAX_ATTEMPTS = "max attempts reached"
DEAD_REJECTED = "rejected"
LEASE_EXPIRED = "lease expired"
DEFAULT_DEAD_LETTER_RETENTION_SECONDS = 7 * 86400

BACKEND_MEMORY = "memory"
BACKEND_SQLITE = "sqlite"
BACKENDS = (BACKEND_MEMORY, BACKEND_SQLITE)

DEFAULT_DB_PATH = "iac-bus.db"

# Queue item priority: higher is claimed first.
PRIORITY_MIN = -100
PRIORITY_MAX = 100


@dataclass(frozen=True)
class Audience:
    """Who is reading or claiming, as the bus knows it from a run token.

    ``Audience()`` (nobody in particular, e.g. a shared-token caller) sees and
    claims only unaddressed items."""

    actor: str = ""
    handle: str = ""
    groups: Tuple[str, ...] = ()


def routed_to(message: Dict[str, Any], audience: Optional[Audience]) -> bool:
    """True if ``message`` is for ``audience`` (``None``: no filter)."""
    if audience is None:
        return True
    recipient = message.get("recipient") or ""
    group = message.get("group") or ""
    if recipient and recipient not in {audience.actor, audience.handle} - {""}:
        return False
    if group and group not in audience.groups:
        return False
    return True


def visible_to(message: Dict[str, Any], audience: Optional[Audience]) -> bool:
    """Reads: what is routed to the reader, plus what the reader sent."""
    if routed_to(message, audience):
        return True
    return bool(audience.actor) and message.get("sender") == audience.actor


def _route_sql(audience: Optional[Audience], include_sent: bool = False) -> Tuple[str, List[Any]]:
    """The SQL twin of ``routed_to`` / ``visible_to`` over the routing columns."""
    if audience is None:
        return "1=1", []
    names = [n for n in (audience.actor, audience.handle) if n]
    clause = "(recipient=''" + "".join(" OR recipient=?" for _ in names) + ")"
    params: List[Any] = list(names)
    groups = list(audience.groups)
    clause += " AND (route_group=''" + (f" OR route_group IN ({','.join('?' for _ in groups)})" if groups else "") + ")"
    params.extend(groups)
    if include_sent and audience.actor:
        clause = f"(({clause}) OR sender=?)"
        params.append(audience.actor)
    return clause, params


def _message_is_expired(message: Dict[str, Any], now: float, retention_seconds: float) -> bool:
    ttl_seconds = message.get("ttl_seconds")
    if ttl_seconds is not None and now - message["ts"] > ttl_seconds:
        return True
    return now - message["ts"] > retention_seconds


def _release(message: Dict[str, Any]) -> None:
    message["status"] = STATUS_PENDING
    message["leased_by"] = ""
    message["lease_until"] = 0
    message["lease_id"] = ""


def _page(messages: List[Dict[str, Any]], has_more: bool, cursor_lost: bool) -> Dict[str, Any]:
    """Cursor rules for GET /bus/messages, shared by both stores.

    - No since_id: the newest `limit` messages (a reader's first look).
    - since_id found: the OLDEST `limit` messages after it, and has_more when
      more remain, so a reader that fell behind pages forward and loses
      nothing. (Before 0.3.0 this returned the newest page after the cursor,
      silently dropping everything between the cursor and that page.)
    - since_id not found (pruned by retention, another channel's id, or not
      visible to this audience): the oldest retained page with cursor_lost
      true, never a silent replay or a silent jump to the tail.
    """
    return {"messages": messages, "has_more": has_more, "cursor_lost": cursor_lost}


def _lease_to(message: Dict[str, Any], worker: str, lease_seconds: float, now: float) -> None:
    """Deliver a pending item: a new lease, and one more attempt."""
    message["status"] = STATUS_LEASED
    message["leased_by"] = worker
    message["lease_until"] = now + lease_seconds
    message["lease_id"] = uuid.uuid4().hex
    message["attempts"] = int(message.get("attempts") or 0) + 1
    message["not_before"] = 0


def _kill(message: Dict[str, Any], now: float, reason: str) -> None:
    _release(message)
    message["status"] = STATUS_DEAD
    message["dead_at"] = now
    message["dead_reason"] = reason


def _fail_attempt(message: Dict[str, Any], now: float, error: str, delay: float) -> bool:
    """A delivery failed (nack or lease expiry). Retry after ``delay``, or
    dead-letter the item when it has used up ``max_attempts``. True if dead."""
    _release(message)
    message["last_error"] = error
    max_attempts = int(message.get("max_attempts") or 0)
    if max_attempts and int(message.get("attempts") or 0) >= max_attempts:
        _kill(message, now, DEAD_MAX_ATTEMPTS)
        return True
    message["not_before"] = now + delay if delay > 0 else 0
    return False


def _apply_route(message: Dict[str, Any], recipient: str, group: str) -> None:
    for key, value in (("recipient", recipient), ("group", group)):
        if value:
            message[key] = value
        else:
            message.pop(key, None)


def _redrive(message: Dict[str, Any]) -> None:
    _release(message)
    message["attempts"] = 0
    message["not_before"] = 0
    message["redriven"] = int(message.get("redriven") or 0) + 1
    message.pop("dead_at", None)
    message.pop("dead_reason", None)


def _queue_item_is_expired(message: Dict[str, Any], now: float, dead_retention: float) -> bool:
    if message.get("status") == STATUS_DEAD:
        return now - float(message.get("dead_at") or now) > dead_retention
    ttl_seconds = message.get("ttl_seconds")
    return (message.get("status") == STATUS_PENDING and ttl_seconds is not None
            and now - message["ts"] > ttl_seconds)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def priority_of(message: Dict[str, Any]) -> int:
    """An item's priority as stored (anything that is not an integer counts as 0)."""
    value = message.get("priority")
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(PRIORITY_MIN, min(value, PRIORITY_MAX))


class _QueuePolicy:
    """Retry settings and queue-event hook shared by both backends.

    The bus sets these after building the store. ``on_queue_event(kind,
    message)`` is called with ``"lease_expired"`` or ``"dead_lettered"`` after
    the store's lock is released, so the hook may write to the store."""

    retry_base_seconds = 0.0
    retry_max_seconds = 300.0
    dead_retention_seconds = float(DEFAULT_DEAD_LETTER_RETENTION_SECONDS)
    on_queue_event = None

    def backoff(self, attempts: int) -> float:
        if self.retry_base_seconds <= 0:
            return 0.0
        exponent = min(max(int(attempts), 1) - 1, 32)
        return min(self.retry_base_seconds * (2 ** exponent), self.retry_max_seconds)

    def _expire(self, message: Dict[str, Any], now: float, events: List[Tuple[str, Dict[str, Any]]]) -> None:
        dead = _fail_attempt(message, now, LEASE_EXPIRED, 0.0)
        events.append(("lease_expired", dict(message)))
        if dead:
            events.append(("dead_lettered", dict(message)))

    def _nack(self, message: Dict[str, Any], now: float, requeue: bool, delay: Optional[float], reason: str,
              count_attempt: bool, events: List[Tuple[str, Dict[str, Any]]]) -> None:
        if not requeue:
            _kill(message, now, DEAD_REJECTED)
            message["last_error"] = reason or "rejected by the worker"
            events.append(("dead_lettered", dict(message)))
            return
        if not count_attempt:  # handed back untried (e.g. its path was locked)
            message["attempts"] = max(int(message.get("attempts") or 0) - 1, 0)
        if delay is None:
            delay = self.backoff(int(message.get("attempts") or 0))
        if _fail_attempt(message, now, reason or "nacked", delay):
            events.append(("dead_lettered", dict(message)))

    def _emit(self, events: List[Tuple[str, Dict[str, Any]]]) -> None:
        hook = self.on_queue_event
        if hook is None:
            return
        for kind, message in events:
            hook(kind, message)


class MemoryStore(_QueuePolicy):
    """In-memory backend. Operates on the list/dict handed in so callers
    (and tests) that hold a reference to them keep seeing live state."""

    backend = BACKEND_MEMORY
    durable = False

    def __init__(
        self,
        messages: Optional[List[Dict[str, Any]]] = None,
        agents: Optional[Dict[str, Dict[str, Any]]] = None,
    ):
        self.messages: List[Dict[str, Any]] = messages if messages is not None else []
        self.agents: Dict[str, Dict[str, Any]] = agents if agents is not None else {}
        self._lock = threading.RLock()
        # Path locks (locks.py) and runs (runs.py). In memory in both backends.
        self.locks = MemoryLockTable()
        self.runs = MemoryRunTable()
        self.a2a_tasks = MemoryA2ATaskTable()
        self.jobs = MemoryJobTable()

    def close(self) -> None:
        return None

    # ---------------------------------------------------------------- messages

    def add_message(self, message: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.messages.append(message)
        return message

    def prune(self, now: float, retention_seconds: float, max_messages: int) -> None:
        """Expire leases, then drop old messages. The cap and the retention
        window apply to published messages only; queued work stays until it is
        acked (see ``_queue_item_is_expired``)."""
        events: List[Tuple[str, Dict[str, Any]]] = []
        with self._lock:
            for message in self.messages:
                if message.get("status") == STATUS_LEASED and message.get("lease_until", 0) <= now:
                    self._expire(message, now, events)
            kept = []
            for m in self.messages:
                if m.get("queue"):
                    expired = _queue_item_is_expired(m, now, self.dead_retention_seconds)
                else:
                    expired = _message_is_expired(m, now, retention_seconds)
                if not expired:
                    kept.append(m)
            excess = sum(1 for m in kept if not m.get("queue")) - max_messages
            if excess > 0:
                trimmed = []
                for m in kept:
                    if excess > 0 and not m.get("queue"):
                        excess -= 1
                        continue
                    trimmed.append(m)
                kept = trimmed
            self.messages[:] = kept
        self._emit(events)

    def list_messages(
        self, channel: str, since_id: str, include_queue: bool, limit: int, audience: Optional[Audience] = None
    ) -> List[Dict[str, Any]]:
        return self.page_messages(channel, since_id, include_queue, limit, audience=audience)["messages"]

    def page_messages(
        self, channel: str, since_id: str, include_queue: bool, limit: int, audience: Optional[Audience] = None
    ) -> Dict[str, Any]:
        """One page of a channel; see _page() for the cursor rules."""
        with self._lock:
            msgs = list(self.messages)
        if channel:
            msgs = [m for m in msgs if m["channel"] == channel]
        if not include_queue:
            msgs = [m for m in msgs if not m.get("queue")]
        if audience is not None:
            msgs = [m for m in msgs if visible_to(m, audience)]
        limit = max(int(limit), 0)
        if not since_id:
            return _page(msgs[-limit:] if limit else [], False, False)
        # The cursor only counts when it is itself part of the filtered view.
        idx = next((i for i, m in enumerate(msgs) if m["id"] == since_id), None)
        rest = msgs if idx is None else msgs[idx + 1:]
        return _page(rest[:limit], len(rest) > limit, idx is None)

    def claim_queue(
        self, queue: str, worker: str, lease_seconds: float, now: float, audience: Optional[Audience] = None
    ) -> Optional[Dict[str, Any]]:
        """Lease the highest-priority ready item in ``queue`` that is routed to
        ``audience`` (the oldest among equals)."""
        events: List[Tuple[str, Dict[str, Any]]] = []
        claimed = None
        with self._lock:
            best = None
            best_priority = 0
            for message in self.messages:
                if message.get("queue") != queue:
                    continue
                if message.get("status") == STATUS_LEASED:
                    if message.get("lease_until", 0) > now:
                        continue
                    self._expire(message, now, events)
                if message.get("status") != STATUS_PENDING:
                    continue
                if float(message.get("not_before") or 0) > now:
                    continue
                if not routed_to(message, audience):
                    continue
                priority = priority_of(message)
                if best is None or priority > best_priority:
                    best, best_priority = message, priority
            if best is not None:
                _lease_to(best, worker, lease_seconds, now)
                claimed = dict(best)
        self._emit(events)
        return claimed

    def next_due(self, queue: str, now: float) -> Optional[float]:
        """When the next item in ``queue`` becomes claimable by itself (a lease
        running out, a retry backoff ending), or None. Routing is ignored."""
        with self._lock:
            times = [float(m.get("lease_until") or 0) if m.get("status") == STATUS_LEASED
                     else float(m.get("not_before") or 0)
                     for m in self.messages
                     if m.get("queue") == queue and m.get("status") in LIVE_QUEUE_STATUSES]
        future = [t for t in times if t > now]
        return min(future) if future else None

    def _find_lease(self, queue: str, message_id: str, worker: str, lease_id: str):
        for idx, message in enumerate(self.messages):
            if message.get("id") != message_id:
                continue
            if message.get("queue") != queue:
                continue
            if message.get("status") != STATUS_LEASED:
                return None, None, "message not leased"
            if message.get("leased_by") != worker:
                return None, None, "lease owner mismatch"
            if message.get("lease_id") != lease_id:
                return None, None, "lease id mismatch"
            return idx, message, None
        return None, None, "not found"

    def ack_queue(
        self, queue: str, message_id: str, worker: str, lease_id: str, requeue: bool = False,
        child: Optional[Dict[str, Any]] = None, job: Optional[Tuple[str, Dict[str, Any], str]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Ack: the work is done and the item leaves the queue.
        (``requeue=True`` is the old spelling of a plain nack.) ``child`` is
        the fan-out child row, ``job`` the ``(job_id, state, status)`` of the
        job whose plain step item this is, to save with the ack (durable
        stores only)."""
        if requeue:
            return self.nack_queue(queue, message_id, worker, lease_id, now=time.time())
        with self._lock:
            idx, message, error = self._find_lease(queue, message_id, worker, lease_id)
            if error:
                return None, error
            self.messages.pop(idx)
            return message, None

    def nack_queue(
        self, queue: str, message_id: str, worker: str, lease_id: str, now: float, requeue: bool = True,
        delay: Optional[float] = None, reason: str = "", count_attempt: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Hand a leased item back: retry it (after a backoff) or, with
        ``requeue=False`` or when its attempts are used up, dead-letter it."""
        events: List[Tuple[str, Dict[str, Any]]] = []
        with self._lock:
            _idx, message, error = self._find_lease(queue, message_id, worker, lease_id)
            if error:
                return None, error
            self._nack(message, now, requeue, delay, reason, count_attempt, events)
            result = dict(message)
        self._emit(events)
        return result, None

    def list_dead(self, queue: str, limit: int) -> List[Dict[str, Any]]:
        with self._lock:
            dead = [dict(m) for m in self.messages if m.get("queue") == queue and m.get("status") == STATUS_DEAD]
        return dead[:limit]

    def dead_count(self, queue: Optional[str] = None) -> int:
        with self._lock:
            return sum(1 for m in self.messages if m.get("status") == STATUS_DEAD and m.get("queue")
                       and (queue is None or m.get("queue") == queue))

    def redrive(self, queue: str, message_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Put dead letters back in the queue with a fresh set of attempts."""
        wanted = set(message_ids) if message_ids is not None else None
        moved = []
        with self._lock:
            for message in self.messages:
                if message.get("queue") != queue or message.get("status") != STATUS_DEAD:
                    continue
                if wanted is not None and message.get("id") not in wanted:
                    continue
                _redrive(message)
                moved.append(dict(message))
        return moved

    def list_addressed(self, queue: Optional[str] = None) -> List[Dict[str, Any]]:
        """Pending queue items with a recipient or group (oldest first); the
        bus checks each against live runs to find the unroutable ones."""
        with self._lock:
            return [dict(m) for m in self.messages
                    if m.get("queue") and (queue is None or m.get("queue") == queue)
                    and m.get("status") == STATUS_PENDING and (m.get("recipient") or m.get("group"))]

    def set_route(self, queue: str, message_id: str, recipient: str, group: str
                  ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Re-address a pending item (blank clears a field)."""
        with self._lock:
            for message in self.messages:
                if message.get("id") != message_id or message.get("queue") != queue:
                    continue
                if message.get("status") != STATUS_PENDING:
                    return None, "message not pending"
                _apply_route(message, recipient, group)
                return dict(message), None
        return None, "not found"

    def live_count(self, queue: str) -> int:
        """Pending plus leased items in one queue (the backpressure gauge)."""
        with self._lock:
            return sum(1 for m in self.messages if m.get("queue") == queue
                       and m.get("status") in LIVE_QUEUE_STATUSES)

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for message in self.messages:
                if message.get("id") == message_id:
                    return dict(message)
        return None

    def delete_message(self, message_id: str, only_pending: bool = True) -> bool:
        """Remove a message (used to withdraw a queued item nobody has claimed)."""
        with self._lock:
            for idx, message in enumerate(self.messages):
                if message.get("id") != message_id:
                    continue
                if only_pending and message.get("status") != STATUS_PENDING:
                    return False
                self.messages.pop(idx)
                return True
        return False

    def renew_lease(
        self, queue: str, message_id: str, worker: str, lease_id: str, lease_seconds: float, now: float
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Extend a live lease held by ``worker``; an expired lease cannot be renewed."""
        with self._lock:
            for message in self.messages:
                if message.get("id") != message_id or message.get("queue") != queue:
                    continue
                if message.get("status") != STATUS_LEASED or message.get("lease_until", 0) <= now:
                    return None, "lease expired"
                if message.get("leased_by") != worker:
                    return None, "lease owner mismatch"
                if message.get("lease_id") != lease_id:
                    return None, "lease id mismatch"
                message["lease_until"] = now + lease_seconds
                return dict(message), None
        return None, "not found"

    def message_count(self) -> int:
        with self._lock:
            return len(self.messages)

    def queue_counts(self, now: float) -> Tuple[int, int]:
        pending = 0
        leased = 0
        with self._lock:
            for message in self.messages:
                if not message.get("queue"):
                    continue
                status = message.get("status")
                lease_until = message.get("lease_until", 0)
                if status == STATUS_LEASED and lease_until > now:
                    leased += 1
                elif status == STATUS_PENDING or (status == STATUS_LEASED and lease_until <= now):
                    pending += 1
        return pending, leased

    # ------------------------------------------------------------------ agents

    def put_agent(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.agents[record["agent_uuid"]] = record
        return record

    def get_agent(self, agent_uuid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.agents.get(agent_uuid)

    def list_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            return sorted(self.agents.values(), key=lambda r: r.get("registered_at", 0))

    def agent_count(self) -> int:
        with self._lock:
            return len(self.agents)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    ts REAL NOT NULL,
    channel TEXT NOT NULL,
    queue TEXT NOT NULL DEFAULT '',
    ttl_seconds REAL,
    status TEXT NOT NULL,
    leased_by TEXT NOT NULL DEFAULT '',
    lease_until REAL NOT NULL DEFAULT 0,
    lease_id TEXT NOT NULL DEFAULT '',
    not_before REAL NOT NULL DEFAULT 0,
    dead_at REAL NOT NULL DEFAULT 0,
    recipient TEXT NOT NULL DEFAULT '',
    route_group TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_channel_seq ON messages(channel, seq);
CREATE INDEX IF NOT EXISTS idx_messages_queue_status ON messages(queue, status);

CREATE TABLE IF NOT EXISTS agents (
    agent_uuid TEXT PRIMARY KEY,
    agent_handle TEXT NOT NULL,
    registered_at REAL NOT NULL,
    record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agents_handle ON agents(agent_handle);

CREATE TABLE IF NOT EXISTS durable_records (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    record TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS orchestration_jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    spec TEXT NOT NULL,
    state TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orchestration_children (
    job_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    status TEXT NOT NULL,
    record TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, step_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_orchestration_children_message ON orchestration_children(message_id);
"""

# How long finished records are kept in the journal.
ENDED_RUN_RETENTION_SECONDS = 7 * 86400
FINISHED_TASK_RETENTION_SECONDS = 30 * 86400
FINISHED_JOB_RETENTION_SECONDS = 7 * 86400
JOB_RUNNING = "running"
_TERMINAL_A2A = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")


class SqliteJournal:
    """Write-through persistence for the in-memory lock, run and A2A task tables.

    Records are JSON keyed by (kind, key). The tables keep working in memory
    and call save/delete on every change; at startup they load() their kind.
    Shares the store's connection and lock.
    """

    def __init__(self, conn: sqlite3.Connection, lock: "threading.RLock"):
        self._conn = conn
        self._lock = lock

    def save(self, kind: str, key: str, record: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO durable_records (kind, key, record, updated_at) VALUES (?, ?, ?, ?)",
                (kind, key, json.dumps(record, separators=(",", ":")), time.time()),
            )
            self._conn.commit()

    def delete(self, kind: str, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM durable_records WHERE kind=? AND key=?", (kind, key))
            self._conn.commit()

    def get(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM durable_records WHERE kind=? AND key=?", (kind, key)
            ).fetchone()
        return json.loads(row["record"]) if row else None

    def load(self, kind: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT record FROM durable_records WHERE kind=? ORDER BY updated_at ASC", (kind,)
            ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def prune(self, now: float) -> int:
        """Drop runs that ended long ago and A2A tasks that finished long ago."""
        removed = 0
        for kind, cutoff, done in (
            ("run", now - ENDED_RUN_RETENTION_SECONDS, lambda r: r.get("status") != "active"),
            ("a2a_task", now - FINISHED_TASK_RETENTION_SECONDS, lambda r: r.get("state") in _TERMINAL_A2A),
        ):
            with self._lock:
                rows = self._conn.execute(
                    "SELECT key, record FROM durable_records WHERE kind=? AND updated_at < ?", (kind, cutoff)
                ).fetchall()
                stale = [r["key"] for r in rows if done(json.loads(r["record"]))]
                for key in stale:
                    self._conn.execute("DELETE FROM durable_records WHERE kind=? AND key=?", (kind, key))
                self._conn.commit()
            removed += len(stale)
        return removed


class MemoryJobTable:
    """The memory store keeps no copy of orchestration jobs: the bus's own
    job table is the state, and it is gone after a restart."""

    durable = False

    def save_job(self, job_id: str, spec: Dict[str, Any], state: Dict[str, Any], status: str,
                 created_at: float, children: Tuple[Dict[str, Any], ...] = ()) -> None:
        return None

    def save_state(self, job_id: str, state: Dict[str, Any], status: str,
                   children: Tuple[Dict[str, Any], ...] = ()) -> None:
        return None

    def save_children(self, children: List[Dict[str, Any]]) -> None:
        return None

    def delete_job(self, job_id: str) -> None:
        return None

    def load_jobs(self) -> List[Dict[str, Any]]:
        return []

    def load_children(self, job_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return []

    def prune(self, now: float) -> int:
        return 0


class SqliteJobTable:
    """Orchestration jobs and fan-out children in SQLite (shares the store's
    connection and lock). A job row holds the spec (written once) and the
    state (step states, dispatched steps); a child row holds one child's
    status and result, keyed by (job, step, index) and found by message id."""

    durable = True

    def __init__(self, conn: sqlite3.Connection, lock: "threading.RLock"):
        self._conn = conn
        self._lock = lock

    def _write_children(self, children) -> None:
        now = time.time()
        self._conn.executemany(
            "INSERT OR REPLACE INTO orchestration_children (job_id, step_id, idx, message_id, status, record, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(c["job_id"], c["step_id"], int(c["index"]), c["message_id"], c["status"],
              json.dumps(c, separators=(",", ":")), now) for c in children],
        )

    def _write_state(self, job_id: str, state: Dict[str, Any], status: str) -> None:
        self._conn.execute("UPDATE orchestration_jobs SET state=?, status=?, updated_at=? WHERE job_id=?",
                           (json.dumps(state, separators=(",", ":")), status, time.time(), job_id))

    def save_job(self, job_id: str, spec: Dict[str, Any], state: Dict[str, Any], status: str,
                 created_at: float, children: Tuple[Dict[str, Any], ...] = ()) -> None:
        """A new job (replacing any earlier job with this id and its children)."""
        with self._lock:
            self._conn.execute("DELETE FROM orchestration_children WHERE job_id=?", (job_id,))
            self._conn.execute(
                "INSERT OR REPLACE INTO orchestration_jobs (job_id, status, created_at, updated_at, spec, state) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, status, created_at, time.time(), json.dumps(spec, separators=(",", ":")),
                 json.dumps(state, separators=(",", ":"))),
            )
            self._write_children(children)
            self._conn.commit()

    def save_state(self, job_id: str, state: Dict[str, Any], status: str,
                   children: Tuple[Dict[str, Any], ...] = ()) -> None:
        """Step states (and any child rows that changed with them) in one transaction."""
        with self._lock:
            self._write_state(job_id, state, status)
            self._write_children(children)
            self._conn.commit()

    def save_children(self, children: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._write_children(children)
            self._conn.commit()

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM orchestration_children WHERE job_id=?", (job_id,))
            self._conn.execute("DELETE FROM orchestration_jobs WHERE job_id=?", (job_id,))
            self._conn.commit()

    def load_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT job_id, status, created_at, spec, state FROM orchestration_jobs ORDER BY created_at ASC"
            ).fetchall()
        return [{"job_id": r["job_id"], "status": r["status"], "created_at": r["created_at"],
                 "spec": json.loads(r["spec"]), "state": json.loads(r["state"])} for r in rows]

    def load_children(self, job_id: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT record FROM orchestration_children"
        params: List[Any] = []
        if job_id is not None:
            sql += " WHERE job_id=?"
            params.append(job_id)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY job_id, step_id, idx", params).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def prune(self, now: float) -> int:
        """Drop jobs that finished more than FINISHED_JOB_RETENTION_SECONDS ago."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT job_id FROM orchestration_jobs WHERE status<>? AND updated_at < ?",
                (JOB_RUNNING, now - FINISHED_JOB_RETENTION_SECONDS),
            ).fetchall()
            for row in rows:
                self._conn.execute("DELETE FROM orchestration_children WHERE job_id=?", (row["job_id"],))
                self._conn.execute("DELETE FROM orchestration_jobs WHERE job_id=?", (row["job_id"],))
            self._conn.commit()
        return len(rows)


# Columns added after 0.2.0; a database written by an older bus gets them on open.
_MIGRATIONS = (
    ("not_before", "ALTER TABLE messages ADD COLUMN not_before REAL NOT NULL DEFAULT 0"),
    ("dead_at", "ALTER TABLE messages ADD COLUMN dead_at REAL NOT NULL DEFAULT 0"),
    ("recipient", "ALTER TABLE messages ADD COLUMN recipient TEXT NOT NULL DEFAULT ''"),
    ("route_group", "ALTER TABLE messages ADD COLUMN route_group TEXT NOT NULL DEFAULT ''"),
    ("sender", "ALTER TABLE messages ADD COLUMN sender TEXT NOT NULL DEFAULT ''"),
    ("priority", "ALTER TABLE messages ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"),
)
# Columns copied out of the JSON body when an older database gets them
# (before 0.3.0 recipient, group and priority were stored in the body but
# never used): column -> (body key, conversion).
_BACKFILL_COLUMNS = {
    "recipient": ("recipient", _text),
    "route_group": ("group", _text),
    "sender": ("sender", _text),
    "priority": ("priority", lambda value: priority_of({"priority": value})),
}
# The claim order (highest priority, then oldest). Created after the
# migrations, since an older file gets the priority column only then.
_CLAIM_INDEX_SQL = ("CREATE INDEX IF NOT EXISTS idx_messages_claim "
                    "ON messages(queue, status, priority DESC, seq)")


class SqliteStore(_QueuePolicy):
    """SQLite backend. Same interface and the same message dict shape as
    ``MemoryStore``; rows round-trip through JSON so a message read back is
    equal to the one that was written."""

    backend = BACKEND_SQLITE
    durable = True

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        # Locks, runs and A2A tasks work in memory and write through this
        # journal, so they survive a restart (memory stays authoritative: the
        # bus is a single process).
        # check_same_thread=False: Flask serves requests on worker threads;
        # every access is serialised by self._lock.
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA_SQL)
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(messages)")}
            added = []
            for column, ddl in _MIGRATIONS:
                if column not in columns:
                    self._conn.execute(ddl)
                    added.append(column)
            backfill = [c for c in added if c in _BACKFILL_COLUMNS]
            if backfill:
                self._backfill_columns(backfill)
            self._conn.execute(_CLAIM_INDEX_SQL)
            self._conn.commit()
        self.journal = SqliteJournal(self._conn, self._lock)
        self.journal.prune(time.time())
        self.locks = MemoryLockTable(journal=self.journal)
        self.runs = MemoryRunTable(journal=self.journal)
        self.a2a_tasks = MemoryA2ATaskTable(journal=self.journal)
        # Tables created by _SCHEMA_SQL (an older file gets them on open).
        self.jobs = SqliteJobTable(self._conn, self._lock)
        self.jobs.prune(time.time())

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _backfill_columns(self, columns: List[str]) -> None:
        rows = self._conn.execute("SELECT seq, body FROM messages").fetchall()
        for row in rows:
            try:
                body = json.loads(row["body"])
            except ValueError:
                continue
            values = [_BACKFILL_COLUMNS[c][1](body.get(_BACKFILL_COLUMNS[c][0])) for c in columns]
            if any(values):
                sets = ", ".join(f"{c}=?" for c in columns)
                self._conn.execute(f"UPDATE messages SET {sets} WHERE seq=?", values + [row["seq"]])

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> Dict[str, Any]:
        msg = json.loads(row["body"])
        msg["status"] = row["status"]
        msg["leased_by"] = row["leased_by"] or ""
        msg["lease_until"] = row["lease_until"] or 0
        msg["lease_id"] = row["lease_id"] or ""
        return msg

    def _fetch(self, message_id: str) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()

    def _save(self, message: Dict[str, Any]) -> None:
        """Write a queue item's state back (columns for queries, body for the rest)."""
        self._conn.execute(
            """
            UPDATE messages SET status=?, leased_by=?, lease_until=?, lease_id=?, not_before=?, dead_at=?,
                recipient=?, route_group=?, priority=?, body=?
            WHERE id=?
            """,
            (
                message["status"],
                message.get("leased_by", ""),
                message.get("lease_until", 0),
                message.get("lease_id", ""),
                float(message.get("not_before") or 0),
                float(message.get("dead_at") or 0),
                _text(message.get("recipient")),
                _text(message.get("group")),
                priority_of(message),
                json.dumps(message, separators=(",", ":")),
                message["id"],
            ),
        )

    def _expire_leases(self, now: float, events: List[Tuple[str, Dict[str, Any]]], queue: Optional[str] = None) -> None:
        sql = "SELECT * FROM messages WHERE status=? AND lease_until <= ?"
        params: List[Any] = [STATUS_LEASED, now]
        if queue is not None:
            sql += " AND queue=?"
            params.append(queue)
        for row in self._conn.execute(sql, params).fetchall():
            message = self._row_to_message(row)
            self._expire(message, now, events)
            self._save(message)

    # ---------------------------------------------------------------- messages

    def add_message(self, message: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (
                    id, ts, channel, queue, ttl_seconds, status,
                    leased_by, lease_until, lease_id, not_before, recipient, route_group, sender, priority, body
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message["id"],
                    message["ts"],
                    message["channel"],
                    message.get("queue") or "",
                    message.get("ttl_seconds"),
                    message["status"],
                    message.get("leased_by", ""),
                    message.get("lease_until", 0),
                    message.get("lease_id", ""),
                    float(message.get("not_before") or 0),
                    _text(message.get("recipient")),
                    _text(message.get("group")),
                    _text(message.get("sender")),
                    priority_of(message),
                    json.dumps(message, separators=(",", ":")),
                ),
            )
            self._conn.commit()
        return message

    def prune(self, now: float, retention_seconds: float, max_messages: int) -> None:
        """Same rules as ``MemoryStore.prune``: the cap and the retention
        window apply to published messages only."""
        events: List[Tuple[str, Dict[str, Any]]] = []
        with self._lock:
            self._expire_leases(now, events)
            self._conn.execute(
                """
                DELETE FROM messages
                WHERE queue='' AND ((ttl_seconds IS NOT NULL AND ? - ts > ttl_seconds) OR ? - ts > ?)
                """,
                (now, now, retention_seconds),
            )
            self._conn.execute(
                """
                DELETE FROM messages
                WHERE queue<>'' AND (
                    (status=? AND ttl_seconds IS NOT NULL AND ? - ts > ttl_seconds)
                    OR (status=? AND ? - dead_at > ?))
                """,
                (STATUS_PENDING, now, STATUS_DEAD, now, self.dead_retention_seconds),
            )
            self._conn.execute(
                """
                DELETE FROM messages
                WHERE queue='' AND seq NOT IN (
                    SELECT seq FROM messages WHERE queue='' ORDER BY seq DESC LIMIT ?)
                """,
                (max_messages,),
            )
            self._conn.commit()
        self._emit(events)

    def list_messages(
        self, channel: str, since_id: str, include_queue: bool, limit: int, audience: Optional[Audience] = None
    ) -> List[Dict[str, Any]]:
        return self.page_messages(channel, since_id, include_queue, limit, audience=audience)["messages"]

    def page_messages(
        self, channel: str, since_id: str, include_queue: bool, limit: int, audience: Optional[Audience] = None
    ) -> Dict[str, Any]:
        """One page of a channel; same cursor rules as MemoryStore (see _page())."""
        where = ["1=1"]
        params: List[Any] = []
        if channel:
            where.append("channel=?")
            params.append(channel)
        if not include_queue:
            where.append("queue=''")
        if audience is not None:
            route_clause, route_params = _route_sql(audience, include_sent=True)
            where.append(route_clause)
            params.extend(route_params)
        clause = " AND ".join(where)
        limit = max(int(limit), 0)
        with self._lock:
            if not since_id:
                rows = self._conn.execute(
                    f"SELECT * FROM messages WHERE {clause} ORDER BY seq DESC LIMIT ?",
                    params + [limit],
                ).fetchall()
                return _page([self._row_to_message(r) for r in reversed(rows)], False, False)
            # The cursor only counts when it is itself part of the filtered view.
            row = self._conn.execute(
                f"SELECT seq FROM messages WHERE {clause} AND id=?",
                params + [since_id],
            ).fetchone()
            if row:
                clause += " AND seq > ?"
                params.append(row["seq"])
            # Oldest first, one extra row to learn whether more remain.
            rows = self._conn.execute(
                f"SELECT * FROM messages WHERE {clause} ORDER BY seq ASC LIMIT ?",
                params + [limit + 1],
            ).fetchall()
        msgs = [self._row_to_message(r) for r in rows]
        return _page(msgs[:limit], len(msgs) > limit, row is None)

    def claim_queue(
        self, queue: str, worker: str, lease_seconds: float, now: float, audience: Optional[Audience] = None
    ) -> Optional[Dict[str, Any]]:
        events: List[Tuple[str, Dict[str, Any]]] = []
        claimed = None
        route_clause, route_params = _route_sql(audience)
        with self._lock:
            self._expire_leases(now, events, queue)
            row = self._conn.execute(
                "SELECT * FROM messages WHERE queue=? AND status=? AND not_before <= ? AND "
                f"{route_clause} ORDER BY priority DESC, seq ASC LIMIT 1",
                [queue, STATUS_PENDING, now] + route_params,
            ).fetchone()
            if row:
                claimed = self._row_to_message(row)
                _lease_to(claimed, worker, lease_seconds, now)
                self._save(claimed)
            self._conn.commit()
        self._emit(events)
        return claimed

    def next_due(self, queue: str, now: float) -> Optional[float]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(t) FROM (
                    SELECT MIN(lease_until) AS t FROM messages WHERE queue=? AND status=? AND lease_until > ?
                    UNION ALL
                    SELECT MIN(not_before) AS t FROM messages WHERE queue=? AND status=? AND not_before > ?)
                """,
                (queue, STATUS_LEASED, now, queue, STATUS_PENDING, now),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def _find_lease(self, queue: str, message_id: str, worker: str, lease_id: str):
        row = self._fetch(message_id)
        if not row or row["queue"] != queue:
            return None, "not found"
        if row["status"] != STATUS_LEASED:
            return None, "message not leased"
        if row["leased_by"] != worker:
            return None, "lease owner mismatch"
        if row["lease_id"] != lease_id:
            return None, "lease id mismatch"
        return self._row_to_message(row), None

    def ack_queue(
        self, queue: str, message_id: str, worker: str, lease_id: str, requeue: bool = False,
        child: Optional[Dict[str, Any]] = None, job: Optional[Tuple[str, Dict[str, Any], str]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if requeue:
            return self.nack_queue(queue, message_id, worker, lease_id, now=time.time())
        with self._lock:
            message, error = self._find_lease(queue, message_id, worker, lease_id)
            if error:
                return None, error
            self._conn.execute("DELETE FROM messages WHERE id=?", (message_id,))
            if child is not None:  # same transaction: gone from the queue <=> result recorded
                self.jobs._write_children([child])
            if job is not None:  # same transaction: gone from the queue <=> the job knows it was acked
                self.jobs._write_state(*job)
            self._conn.commit()
            return message, None

    def nack_queue(
        self, queue: str, message_id: str, worker: str, lease_id: str, now: float, requeue: bool = True,
        delay: Optional[float] = None, reason: str = "", count_attempt: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        events: List[Tuple[str, Dict[str, Any]]] = []
        with self._lock:
            message, error = self._find_lease(queue, message_id, worker, lease_id)
            if error:
                return None, error
            self._nack(message, now, requeue, delay, reason, count_attempt, events)
            self._save(message)
            self._conn.commit()
        self._emit(events)
        return message, None

    def list_dead(self, queue: str, limit: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE queue=? AND status=? ORDER BY seq ASC LIMIT ?",
                (queue, STATUS_DEAD, max(limit, 0)),
            ).fetchall()
        return [self._row_to_message(r) for r in rows]

    def dead_count(self, queue: Optional[str] = None) -> int:
        with self._lock:
            if queue is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE queue<>'' AND status=?", (STATUS_DEAD,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE queue=? AND status=?", (queue, STATUS_DEAD)).fetchone()
        return int(row[0])

    def redrive(self, queue: str, message_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        wanted = set(message_ids) if message_ids is not None else None
        moved = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE queue=? AND status=? ORDER BY seq ASC", (queue, STATUS_DEAD)
            ).fetchall()
            for row in rows:
                if wanted is not None and row["id"] not in wanted:
                    continue
                message = self._row_to_message(row)
                _redrive(message)
                self._save(message)
                moved.append(message)
            self._conn.commit()
        return moved

    def list_addressed(self, queue: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM messages WHERE queue<>'' AND status=? AND (recipient<>'' OR route_group<>'')"
        params: List[Any] = [STATUS_PENDING]
        if queue is not None:
            sql += " AND queue=?"
            params.append(queue)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY seq ASC", params).fetchall()
        return [self._row_to_message(r) for r in rows]

    def set_route(self, queue: str, message_id: str, recipient: str, group: str
                  ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            row = self._fetch(message_id)
            if not row or row["queue"] != queue:
                return None, "not found"
            if row["status"] != STATUS_PENDING:
                return None, "message not pending"
            message = self._row_to_message(row)
            _apply_route(message, recipient, group)
            self._save(message)
            self._conn.commit()
        return message, None

    def live_count(self, queue: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE queue=? AND status IN (?, ?)",
                (queue, STATUS_PENDING, STATUS_LEASED),
            ).fetchone()
        return int(row[0])

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._fetch(message_id)
        return self._row_to_message(row) if row else None

    def delete_message(self, message_id: str, only_pending: bool = True) -> bool:
        with self._lock:
            if only_pending:
                cur = self._conn.execute("DELETE FROM messages WHERE id=? AND status=?", (message_id, STATUS_PENDING))
            else:
                cur = self._conn.execute("DELETE FROM messages WHERE id=?", (message_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def renew_lease(
        self, queue: str, message_id: str, worker: str, lease_id: str, lease_seconds: float, now: float
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            row = self._fetch(message_id)
            if not row or row["queue"] != queue:
                return None, "not found"
            if row["status"] != STATUS_LEASED or (row["lease_until"] or 0) <= now:
                return None, "lease expired"
            if row["leased_by"] != worker:
                return None, "lease owner mismatch"
            if row["lease_id"] != lease_id:
                return None, "lease id mismatch"
            self._conn.execute("UPDATE messages SET lease_until=? WHERE id=?", (now + lease_seconds, message_id))
            self._conn.commit()
            return self._row_to_message(self._fetch(message_id)), None

    def message_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def queue_counts(self, now: float) -> Tuple[int, int]:
        with self._lock:
            leased = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE queue<>'' AND status=? AND lease_until > ?",
                (STATUS_LEASED, now),
            ).fetchone()[0]
            pending = self._conn.execute(
                """
                SELECT COUNT(*) FROM messages
                WHERE queue<>'' AND (status=? OR (status=? AND lease_until <= ?))
                """,
                (STATUS_PENDING, STATUS_LEASED, now),
            ).fetchone()[0]
        return int(pending), int(leased)

    # ------------------------------------------------------------------ agents

    def put_agent(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO agents (agent_uuid, agent_handle, registered_at, record) VALUES (?, ?, ?, ?)",
                (
                    record["agent_uuid"],
                    record.get("agent_handle", ""),
                    record.get("registered_at", time.time()),
                    json.dumps(record, separators=(",", ":")),
                ),
            )
            self._conn.commit()
        return record

    def get_agent(self, agent_uuid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM agents WHERE agent_uuid=?", (agent_uuid,)
            ).fetchone()
        return json.loads(row["record"]) if row else None

    def list_agents(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT record FROM agents ORDER BY registered_at ASC, agent_uuid ASC"
            ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def agent_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0])


def create_store(
    backend: Optional[str] = None,
    db_path: Optional[str] = None,
    messages: Optional[List[Dict[str, Any]]] = None,
    agents: Optional[Dict[str, Dict[str, Any]]] = None,
):
    """Build the store selected by ``IAC_BUS_STORE`` / ``IAC_BUS_DB``.

    Explicit arguments win over the environment. Unknown backend names fail
    loudly at startup rather than silently falling back to memory.
    """
    backend = (backend or os.environ.get("IAC_BUS_STORE") or BACKEND_MEMORY).strip().lower()
    if backend == BACKEND_MEMORY:
        return MemoryStore(messages=messages, agents=agents)
    if backend == BACKEND_SQLITE:
        return SqliteStore(db_path or os.environ.get("IAC_BUS_DB") or DEFAULT_DB_PATH)
    raise ValueError(f"IAC_BUS_STORE must be one of {BACKENDS}, got {backend!r}")
