#!/usr/bin/env python3
"""Swarm harness: N agents share one job through a real bus over HTTP.

A lead enqueues ``items`` work items. Each item names a repo path; several
items share each path, so agents collide on path locks. ``agents`` worker
threads, each with its own run token, then:

* claim an item under a short lease;
* try its path lock without waiting (a refusal is recorded as a conflict),
  then wait for it;
* inside the lock, check that no other agent is inside the same path,
  validate the fencing token, write the item's effect to a ledger, ack the
  item, and release the lock.

Some agents misbehave on purpose:

* ``crashers`` claim one item and stop (their leases must expire and the
  item must be redelivered to someone else);
* ``zombies`` claim one item, stall past the lease, then try to ack it (the
  bus must refuse the late ack);
* ``poison`` items fail every time they are tried (they must end up dead-
  lettered after ``max_attempts``, not retried forever and not lost).

With directed routing on (``direct``, ``grouped``, ``unroutable``), the lead
also hands items to particular agents:

* ``direct`` items are addressed (by handle) to one agent;
* ``grouped`` items to a group of ``group_size`` agents, declared when those
  agents register their runs;
* ``unroutable`` items to a group nobody is in. They must stay queued and be
  listed by ``/bus/queues/unroutable``, never handed to anyone, until the lead
  re-addresses them to the group halfway through the run.

No routed item may ever be delivered to an agent outside its audience, and
each must still be done exactly once.

Agents long-poll for work (``wait_seconds`` on the claim) instead of
polling; ``wait_seconds=0`` restores polling (a 20 ms sleep after an empty
claim) for comparison. Every claim call is counted: the report gives calls
per item, empty claims, and the calls made during an ``idle_seconds`` phase
in which the agents are started before the lead has posted anything.

With ``urgent`` set, the lead posts that many urgent items (priority 9)
halfway through. Every one must be handed out before any lower-priority item
that was still waiting then (items already claimed, i.e. in-flight work, do
not count). The check compares the bus's claim times (``lease_until`` minus
the lease) with the lead's clock when its posts returned, so it assumes the
harness and the bus share a clock (true for the default local bus).

The run passes when every good item has exactly one effect and exactly one
successful ack, every poison item is in the dead-letter list, no two agents
were ever inside one path at once, at least one lock conflict was refused,
every crasher's and zombie's item was redelivered, every zombie's late ack
was refused, and the bus reports no pending or leased work left.

``--scenario fanout`` runs ``FanOutSwarm`` instead: one orchestration job
whose ``map`` step fans out into ``children`` queue items (some poison) and
whose ``reduce`` step receives the join. With ``--restart`` (SQLite) the bus
process is killed and started again on the same database halfway through.
It passes when every good child's side effect happened exactly once, the
join holds every good child's result (from that one effect) in input order,
the poison children are dead-lettered and listed as the step's failures,
the reduce step ran once with the full join, and the job completed.

Run it against a fresh local bus process (the default), or any bus:

    python scripts/swarm_harness.py --agents 8 --items 120
    python scripts/swarm_harness.py --scenario fanout --store sqlite --restart
    python scripts/swarm_harness.py --url http://127.0.0.1:8101 --token devtoken

It prints a JSON report and exits 1 when an invariant fails.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

ROOT = Path(__file__).resolve().parents[1]


class Bus:
    """A tiny HTTP client: one session and one bearer token per agent."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.trust_env = False  # the harness talks to its own bus; never through a proxy
        self.session.headers["Authorization"] = f"Bearer {token}"

    def post(self, path: str, body: Dict[str, Any]) -> requests.Response:
        return self.session.post(self.url + path, json=body, timeout=30)

    def get(self, path: str) -> requests.Response:
        return self.session.get(self.url + path, timeout=30)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LocalBus:
    """Start ``server.py`` as its own process on a free port; stop it on exit."""

    def __init__(self, token: str, store: str = "memory", env: Optional[Dict[str, str]] = None):
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._tmp = tempfile.TemporaryDirectory(prefix="iac-swarm-")
        self.env = dict(os.environ)
        for key in list(self.env):
            if key.startswith(("BUS_", "IAC_BUS_")):
                del self.env[key]
        self.env.update({
            "BUS_HOST": "127.0.0.1", "BUS_PORT": str(self.port), "BUS_API_TOKEN": token,
            "IAC_BUS_STORE": store, "IAC_BUS_DB": str(Path(self._tmp.name) / "bus.db"),
            "BUS_LOG_LEVEL": "WARNING",
        })
        self.env.update(env or {})
        self.proc: Optional[subprocess.Popen] = None

    def __enter__(self) -> "LocalBus":
        self.log = open(Path(self._tmp.name) / "bus.log", "w")
        self._start()
        return self

    def _start(self) -> None:
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "server.py")], cwd=str(ROOT), env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        probe = requests.Session()
        probe.trust_env = False
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("bus process exited at startup; log: " + self.log_text())
            try:
                if probe.get(self.url + "/health", timeout=1).status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.05)
        raise RuntimeError("bus did not answer /health within 20s")

    def restart(self, hard: bool = True) -> float:
        """Stop the bus process (SIGKILL by default: a crash, nothing flushed
        on the way out) and start a new one on the same port and database.
        Returns the seconds it was down."""
        stopped = time.time()
        if self.proc and self.proc.poll() is None:
            (self.proc.kill if hard else self.proc.terminate)()
            self.proc.wait(timeout=10)
        self.log.write(f"--- bus restarted ({'SIGKILL' if hard else 'SIGTERM'}) ---\n")
        self.log.flush()
        self._start()
        return time.time() - stopped

    def log_text(self) -> str:
        self.log.flush()
        return (Path(self._tmp.name) / "bus.log").read_text()[-4000:]

    def __exit__(self, *exc: Any) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()
        self._tmp.cleanup()


class Swarm:
    def __init__(self, url: str, token: str, agents: int = 8, items: int = 120, paths: int = 3, poison: int = 4,
                 crashers: int = 1, zombies: int = 1, lease_seconds: float = 2.0, max_attempts: int = 3,
                 work_seconds: float = 0.02, timeout: float = 90.0, repo: str = "swarm", direct: int = 0,
                 grouped: int = 0, group_size: int = 3, unroutable: int = 0, wait_seconds: float = 2.0,
                 idle_seconds: float = 0.0, urgent: int = 0, urgent_priority: int = 9):
        if crashers + zombies >= agents:
            raise ValueError("at least one well-behaved agent is needed")
        routing = direct or grouped or unroutable
        if routing and crashers + zombies + group_size + 1 > agents:
            raise ValueError("routing needs group_size + 1 well-behaved agents besides crashers and zombies")
        self.url, self.token = url, token
        self.n_agents, self.n_items, self.n_paths, self.n_poison = agents, items, paths, poison
        self.crashers, self.zombies = crashers, zombies
        self.lease_seconds, self.max_attempts = lease_seconds, max_attempts
        self.work_seconds, self.timeout = work_seconds, timeout
        self.repo = repo
        self.queue = f"swarm-{uuid.uuid4().hex[:8]}"
        self._mutex = threading.Lock()
        self._inside: Dict[str, str] = {}  # path -> agent inside its lock right now
        self.overlaps: List[str] = []
        self.effects: Dict[str, List[str]] = collections.defaultdict(list)  # item id -> agents
        self.acks: Dict[str, List[str]] = collections.defaultdict(list)
        self.deliveries: Dict[str, List[str]] = collections.defaultdict(list)
        self.lock_conflicts = 0
        self.stale_fences = 0
        self.lost_leases = 0
        self.abandoned: Dict[str, str] = {}  # item id -> crasher / zombie
        self.late_acks: Dict[str, int] = {}  # zombie's item id -> HTTP status of its late ack
        self.errors: List[str] = []
        self.stop = threading.Event()
        self.good: set = set()
        self.poison: set = set()
        # Directed routing. The last agent is the direct target; the
        # group_size agents before it form the group.
        self.n_direct, self.n_grouped, self.n_unroutable = direct, grouped, unroutable
        tag = self.queue.split("-", 1)[1]
        self.group = f"swarm.reviewers.{tag}"
        self.nobody_group = f"swarm.nobody.{tag}"
        self.target = agents - 1
        self.members = set(range(agents - 1 - group_size, agents - 1)) if routing else set()
        self.allowed: Dict[str, set] = {}  # routed item id -> the agents that may be handed it
        self.routes: Dict[str, str] = {}  # routed item id -> "recipient" | "group" | "unroutable"
        self.routable_flags: Dict[str, bool] = {}  # what the bus said when the item was posted
        self.unroutable_items: set = set()
        self.unroutable_listed: set = set()
        self.rerouted: set = set()
        self.pre_reroute_deliveries: Dict[str, int] = {}
        self.buses: Dict[int, Bus] = {}
        # Long-poll and priority.
        self.wait_seconds, self.idle_seconds = wait_seconds, idle_seconds
        self.n_urgent, self.urgent_priority = urgent, urgent_priority
        self.claim_calls = 0
        self.empty_claims = 0
        self.idle_claim_calls = 0
        self.enqueue_started = False
        self.first_claimed: Dict[str, float] = {}  # item id -> bus time of its first delivery
        self.urgent_items: set = set()
        self.urgent_posted_at: Optional[float] = None
        self.work_seconds_taken: Optional[float] = None

    # ------------------------------------------------------------------ setup
    def name(self, index: int) -> str:
        return f"swarm.agent.{index}"

    def handle(self, index: int) -> str:
        # Unique per swarm, so a run against a shared bus cannot route to someone else's agents.
        return f"swarm.{self.queue.split('-', 1)[1]}.agent.{index}"

    def _register(self, handle: str, groups: Optional[List[str]] = None) -> Bus:
        body: Dict[str, Any] = {"handle": handle, "role": "worker", "medium": "automation"}
        if groups:
            body["groups"] = groups
        resp = Bus(self.url, self.token).post("/agents/register", body)
        if resp.status_code != 201:
            raise RuntimeError(f"register {handle}: HTTP {resp.status_code} {resp.text[:200]}")
        return Bus(self.url, resp.json()["run_token"])

    def register_agents(self) -> None:
        """Every agent gets its own run before the lead hands anything out, so
        the lead can see which addressed items have a live audience."""
        for i in range(self.n_agents):
            self.buses[i] = self._register(self.handle(i), [self.group] if i in self.members else None)

    def _routed_plan(self) -> List[Tuple[str, Dict[str, str], set]]:
        target = {self.name(self.target)}
        members = {self.name(i) for i in self.members}
        plan = [("recipient", {"recipient": self.handle(self.target)}, target)] * self.n_direct
        plan += [("group", {"group": self.group}, members)] * self.n_grouped
        plan += [("unroutable", {"group": self.nobody_group}, set())] * self.n_unroutable
        # Spread them out: direct, group and unroutable items interleaved.
        return [plan[i] for i in sorted(range(len(plan)), key=lambda i: (i * 7919) % max(len(plan), 1))]

    def enqueue(self) -> None:
        self.lead = self._register("swarm.lead")
        poison_every = max(1, self.n_items // max(1, self.n_poison)) if self.n_poison else 0
        routed = self._routed_plan()
        every = max(1, self.n_items // max(1, len(routed))) if routed else 0
        number = 0
        for i in range(self.n_items):
            if routed and i % every == 0:
                self._post_routed(number, routed.pop(0))
                number += 1
            poison = bool(poison_every) and i % poison_every == poison_every - 1 and len(self.poison) < self.n_poison
            body = {"item": number, "path": f"src/mod{number % self.n_paths}.py", "poison": poison}
            resp = self.lead.post("/bus/messages", {"channel": "swarm", "queue": self.queue, "message": body,
                                                    "type": "task", "max_attempts": self.max_attempts})
            if resp.status_code != 201:
                raise RuntimeError(f"enqueue {number}: HTTP {resp.status_code} {resp.text[:200]}")
            (self.poison if poison else self.good).add(resp.json()["message"]["id"])
            number += 1
        while routed:
            self._post_routed(number, routed.pop(0))
            number += 1

    def _post_routed(self, number: int, routed: Tuple[str, Dict[str, str], set]) -> None:
        kind, address, allowed = routed
        body = {"item": number, "path": f"src/mod{number % self.n_paths}.py", "poison": False, "route": kind}
        resp = self.lead.post("/bus/messages", dict({"channel": "swarm", "queue": self.queue, "message": body,
                                                     "type": "task", "max_attempts": self.max_attempts}, **address))
        if resp.status_code != 201:
            raise RuntimeError(f"enqueue routed {number}: HTTP {resp.status_code} {resp.text[:200]}")
        item_id = resp.json()["message"]["id"]
        self.good.add(item_id)
        self.routes[item_id] = kind
        self.allowed[item_id] = allowed
        self.routable_flags[item_id] = resp.json().get("routable")
        if kind == "unroutable":
            self.unroutable_items.add(item_id)

    def post_urgent(self) -> None:
        """Urgent work arrives while the swarm is busy with older, lower-priority items."""
        for k in range(self.n_urgent):
            body = {"item": f"urgent-{k}", "path": f"src/mod{k % self.n_paths}.py", "poison": False}
            resp = self.lead.post("/bus/messages", {"channel": "swarm", "queue": self.queue, "message": body,
                                                    "type": "task", "max_attempts": self.max_attempts,
                                                    "priority": self.urgent_priority})
            if resp.status_code != 201:
                raise RuntimeError(f"enqueue urgent {k}: HTTP {resp.status_code} {resp.text[:200]}")
            item_id = resp.json()["message"]["id"]
            with self._mutex:
                self.good.add(item_id)
                self.urgent_items.add(item_id)
        self.urgent_posted_at = time.time()

    def _unroutable_ids(self) -> set:
        resp = self.lead.get(f"/bus/queues/unroutable?queue={self.queue}&limit=1000")
        if resp.status_code != 200:
            raise RuntimeError(f"unroutable: HTTP {resp.status_code} {resp.text[:200]}")
        return {m["id"] for m in resp.json()["messages"]}

    def reroute(self) -> None:
        """The lead re-addresses the waiting items to the real group."""
        members = {self.name(i) for i in self.members}
        for item_id in sorted(self.unroutable_items):
            with self._mutex:
                self.pre_reroute_deliveries[item_id] = len(self.deliveries.get(item_id, []))
                self.allowed[item_id] = members  # from here on the group may take it
            resp = self.lead.post("/bus/queues/route", {"queue": self.queue, "message_id": item_id,
                                                        "group": self.group})
            if resp.status_code != 200:  # e.g. 404: someone was handed it and acked it already
                with self._mutex:
                    self.errors.append(f"reroute {item_id}: HTTP {resp.status_code} {resp.text[:200]}")
                continue
            self.rerouted.add(item_id)

    # ----------------------------------------------------------------- agents
    def _claim(self, bus: Bus, me: str) -> Optional[Dict[str, Any]]:
        body: Dict[str, Any] = {"queue": self.queue, "lease_seconds": self.lease_seconds}
        if self.wait_seconds > 0:
            body["wait_seconds"] = self.wait_seconds
        with self._mutex:
            self.claim_calls += 1
            if not self.enqueue_started:
                self.idle_claim_calls += 1
        resp = bus.post("/bus/queues/claim", body)
        if resp.status_code == 204:
            with self._mutex:
                self.empty_claims += 1
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"{me} claim: HTTP {resp.status_code} {resp.text[:200]}")
        item = resp.json()["message"]
        with self._mutex:
            self.deliveries[item["id"]].append(me)
            # The bus's clock when it leased the item to us.
            self.first_claimed.setdefault(item["id"], float(item["lease_until"]) - self.lease_seconds)
        return item

    def _finish(self, bus: Bus, item: Dict[str, Any], verb: str, **extra: Any) -> requests.Response:
        body = {"queue": self.queue, "message_id": item["id"], "lease_id": item["lease_id"]}
        body.update(extra)
        return bus.post(f"/bus/queues/{verb}", body)

    def _do(self, bus: Bus, me: str, item: Dict[str, Any]) -> None:
        path = item["message"]["path"]
        lock_body = {"repo": self.repo, "resource": path, "ttl_seconds": 30, "reason": f"item {item['message']['item']}"}
        resp = bus.post("/bus/locks/acquire", dict(lock_body, wait_seconds=0))
        if resp.status_code == 409:
            # Someone else is in that path. Do not sit on the lease waiting:
            # hand the item back, without spending an attempt, a moment later.
            with self._mutex:
                self.lock_conflicts += 1
            self._finish(bus, item, "nack", requeue=True, count_attempt=False, delay_seconds=0.05,
                         reason="path busy")
            return
        if resp.status_code != 200:
            raise RuntimeError(f"{me} lock {path}: HTTP {resp.status_code} {resp.text[:200]}")
        lock = resp.json()
        try:
            with self._mutex:
                if path in self._inside:
                    self.overlaps.append(f"{me} entered {path} while {self._inside[path]} was inside")
                self._inside[path] = me
            time.sleep(self.work_seconds)
            fence = bus.post("/bus/locks/validate", {"repo": self.repo, "resource": path,
                                                     "fencing_token": lock["fencing_token"]})
            if fence.status_code != 200:
                with self._mutex:
                    self.stale_fences += 1
                self._finish(bus, item, "nack", requeue=True, reason="fencing token went stale")
                return
            # Renew the lease before the side effect: once it holds, nobody
            # else can be handed this item until we ack or the new lease ends.
            renew = self._finish(bus, item, "renew", lease_seconds=max(self.lease_seconds, 5))
            if renew.status_code != 200:
                with self._mutex:
                    self.lost_leases += 1
                return
            with self._mutex:
                self.effects[item["id"]].append(me)
            ack = self._finish(bus, item, "ack", result={"by": me})
            with self._mutex:
                if ack.status_code == 200:
                    self.acks[item["id"]].append(me)
                else:
                    self.errors.append(f"{me} ack after effect refused: HTTP {ack.status_code}")
        finally:
            with self._mutex:
                if self._inside.get(path) == me:
                    del self._inside[path]
            bus.post("/bus/locks/release", {"lock_id": lock["lock_id"]})

    def agent(self, index: int) -> None:
        me = self.name(index)
        try:
            bus = self.buses.get(index) or self._register(self.handle(index))
            kind = "crasher" if index < self.crashers else "zombie" if index < self.crashers + self.zombies else "worker"
            while not self.stop.is_set():
                item = self._claim(bus, me)
                if item is None:
                    if self.wait_seconds <= 0:
                        time.sleep(0.02)  # polling: try again shortly
                    continue
                if kind == "crasher":
                    with self._mutex:
                        self.abandoned[item["id"]] = me
                    return  # gone without a word; its lease must expire
                if kind == "zombie":
                    with self._mutex:
                        self.abandoned[item["id"]] = me
                        mine = len(self.deliveries[item["id"]])  # not always the first delivery
                    while not self.stop.is_set() and len(self.deliveries[item["id"]]) <= mine:
                        time.sleep(0.05)  # stalled until someone else has the item
                    late = self._finish(bus, item, "ack", result={"by": me, "late": True})
                    with self._mutex:
                        self.late_acks[item["id"]] = late.status_code
                        if late.status_code == 200:
                            self.acks[item["id"]].append(me + " (late)")
                    return
                if item["message"].get("poison"):
                    self._finish(bus, item, "nack", requeue=True, reason=f"poison item {item['message']['item']}")
                    continue
                self._do(bus, me, item)
        except Exception as exc:  # noqa: BLE001 - every failure belongs in the report
            with self._mutex:
                self.errors.append(f"{me}: {exc!r}")

    # -------------------------------------------------------------------- run
    def _dead_ids(self, lead: Bus) -> set:
        resp = lead.get(f"/bus/queues/dead?queue={self.queue}&limit=1000")
        if resp.status_code != 200:
            raise RuntimeError(f"dead letters: HTTP {resp.status_code} {resp.text[:200]}")
        return {m["id"] for m in resp.json()["messages"]}

    def run(self) -> Dict[str, Any]:
        started = time.time()
        self.register_agents()
        threads = [threading.Thread(target=self.agent, args=(i,), daemon=True) for i in range(self.n_agents)]
        if self.idle_seconds > 0:
            # The agents are up before there is any work: an idle swarm.
            for t in threads:
                t.start()
            time.sleep(self.idle_seconds)
        with self._mutex:
            self.enqueue_started = True
        self.enqueue()
        if self.unroutable_items:
            self.unroutable_listed = self._unroutable_ids()
        lead = Bus(self.url, self.token)
        if self.idle_seconds <= 0:
            for t in threads:
                t.start()
        dead: set = set()
        finished = False
        others = self.good - self.unroutable_items
        while time.time() - started < self.timeout:
            with self._mutex:
                acked = {i for i, who in self.acks.items() if who}
            halfway = len(acked & others) * 2 >= len(others)
            if self.unroutable_items and not self.rerouted and halfway:
                # Halfway through: the unroutable items have waited long enough.
                self.unroutable_listed &= self._unroutable_ids()  # still listed, still waiting
                self.reroute()
            if self.n_urgent and self.urgent_posted_at is None and halfway:
                self.post_urgent()
                continue  # the urgent items are now part of the work to finish
            if self.good <= acked:
                dead = self._dead_ids(lead)
                if self.poison <= dead:
                    finished = True
                    self.work_seconds_taken = time.time() - started
                    break
            if self.errors:
                break
            time.sleep(0.1)
        if finished:  # give a stalled zombie its late ack before we stop
            deadline = time.time() + 5
            while time.time() < deadline and len(self.late_acks) < self.zombies:
                time.sleep(0.05)
        self.stop.set()
        for t in threads:
            t.join(timeout=30)
        dead = self._dead_ids(lead)
        health = lead.get("/health").json()
        return self.report(finished, dead, health, time.time() - started)

    def _priority_order(self) -> Tuple[List[str], int, Optional[float]]:
        """Low-priority items first handed out after the urgent items were
        posted but before the last urgent item was (must be none), how many
        low-priority items were still waiting when they were posted, and the
        longest an urgent item waited for its first delivery."""
        if not self.urgent_items or self.urgent_posted_at is None:
            return [], 0, None
        urgent_times = [self.first_claimed[i] for i in self.urgent_items if i in self.first_claimed]
        if not urgent_times:
            return [], 0, None
        last_urgent = max(urgent_times)
        low = {i: t for i, t in self.first_claimed.items() if i not in self.urgent_items}
        waiting = [i for i, t in low.items() if t > self.urgent_posted_at]
        jumped = sorted(i for i in waiting if low[i] < last_urgent)
        # Can be a hair below zero: the last urgent item may be claimed before its post's reply arrives.
        return jumped, len(waiting), round(max(last_urgent - self.urgent_posted_at, 0.0) * 1000, 1)

    def report(self, finished: bool, dead: set, health: Dict[str, Any], elapsed: float) -> Dict[str, Any]:
        failures: List[str] = []
        if not finished:
            failures.append(f"did not finish within {self.timeout}s")
        for item_id in sorted(self.good):
            if len(self.effects.get(item_id, [])) != 1:
                failures.append(f"item {item_id}: {len(self.effects.get(item_id, []))} effects {self.effects.get(item_id)}")
            if len(self.acks.get(item_id, [])) != 1:
                failures.append(f"item {item_id}: {len(self.acks.get(item_id, []))} acks {self.acks.get(item_id)}")
        if self.poison != dead:
            failures.append(f"dead letters {len(dead)} != poison items {len(self.poison)}")
        for item_id in self.poison:
            if self.effects.get(item_id) or self.acks.get(item_id):
                failures.append(f"poison item {item_id} was done")
            if len(self.deliveries.get(item_id, [])) != self.max_attempts:
                failures.append(f"poison item {item_id}: {len(self.deliveries.get(item_id, []))} deliveries, "
                                f"expected {self.max_attempts}")
        if self.overlaps:
            failures.append(f"{len(self.overlaps)} overlapping path holders, e.g. {self.overlaps[0]}")
        if self.lock_conflicts == 0 and self.n_items > self.n_paths:
            failures.append("no lock conflict was refused: the run did not exercise contention")
        for item_id, who in self.abandoned.items():
            if len(self.deliveries.get(item_id, [])) < 2:
                failures.append(f"item {item_id} abandoned by {who} was never redelivered")
        if len(self.abandoned) != self.crashers + self.zombies:
            failures.append(f"{len(self.abandoned)} items abandoned, expected {self.crashers + self.zombies}")
        for item_id, status in self.late_acks.items():
            if status == 200:
                failures.append(f"zombie's late ack of {item_id} was accepted")
        if len(self.late_acks) != self.zombies:
            failures.append(f"{len(self.late_acks)} zombie late acks tried, expected {self.zombies}")
        if health.get("queue_pending_count") or health.get("queue_leased_count"):
            failures.append(f"bus still holds work: pending={health.get('queue_pending_count')} "
                            f"leased={health.get('queue_leased_count')}")
        for item_id, allowed in self.allowed.items():
            for who in self.deliveries.get(item_id, []):
                if who not in allowed:
                    failures.append(f"item {item_id} addressed to {self.routes.get(item_id)} was delivered to {who}")
        for item_id, count in self.pre_reroute_deliveries.items():
            if count:
                failures.append(f"unroutable item {item_id} was delivered before it was re-addressed ({count}x)")
        if self.unroutable_listed != self.unroutable_items:
            failures.append(f"unroutable listing {sorted(self.unroutable_listed)} != "
                            f"expected {sorted(self.unroutable_items)}")
        for item_id, routable in self.routable_flags.items():
            if routable is not (self.routes[item_id] != "unroutable"):
                failures.append(f"item {item_id} ({self.routes[item_id]}) was posted with routable={routable}")
        if self.unroutable_items and self.rerouted != self.unroutable_items:
            failures.append(f"{len(self.rerouted)} of {len(self.unroutable_items)} unroutable items re-addressed")
        jumped, low_waiting, urgent_wait_ms = self._priority_order()
        for item_id in jumped:
            failures.append(f"low-priority item {item_id} was handed out before urgent work posted ahead of it")
        if self.n_urgent and len(self.urgent_items) != self.n_urgent:
            failures.append(f"{len(self.urgent_items)} urgent items posted, expected {self.n_urgent}")
        failures.extend(self.errors)
        misrouted = sum(1 for item_id, allowed in self.allowed.items()
                        for who in self.deliveries.get(item_id, []) if who not in allowed)

        def done_by(kinds: Tuple[str, ...]) -> List[str]:
            return sorted({who for i, kind in self.routes.items() if kind in kinds for who in self.acks.get(i, [])})

        redelivered = sum(1 for d in self.deliveries.values() if len(d) > 1)
        return {
            "ok": not failures,
            "failures": failures[:50],
            "agents": self.n_agents, "items": self.n_items, "good_items": len(self.good),
            "poison_items": len(self.poison), "paths": self.n_paths,
            "crashers": self.crashers, "zombies": self.zombies,
            "done_exactly_once": sum(1 for i in self.good if len(self.effects.get(i, [])) == 1
                                     and len(self.acks.get(i, [])) == 1),
            "dead_lettered": len(dead),
            "deliveries": sum(len(d) for d in self.deliveries.values()),
            "items_redelivered": redelivered,
            "lock_conflicts_refused": self.lock_conflicts,
            "late_acks_refused": sum(1 for s in self.late_acks.values() if s != 200),
            "stale_fences": self.stale_fences,
            "lost_leases": self.lost_leases,
            "agents_that_did_work": len({who for whos in self.acks.values() for who in whos}),
            "direct_items": self.n_direct, "group_items": self.n_grouped,
            "unroutable_items": len(self.unroutable_items),
            "misrouted_deliveries": misrouted,
            "unroutable_listed": len(self.unroutable_listed),
            "rerouted": len(self.rerouted),
            "direct_done_by": done_by(("recipient",)),
            "group_done_by": done_by(("group", "unroutable")),
            "wait_seconds": self.wait_seconds,
            "claim_calls": self.claim_calls,
            "empty_claims": self.empty_claims,
            "claim_calls_per_item": round(self.claim_calls / max(len(self.good) + len(self.poison), 1), 2),
            "idle_seconds": self.idle_seconds,
            "idle_claim_calls": self.idle_claim_calls,
            "urgent_items": len(self.urgent_items),
            "urgent_jumped_by_low": len(jumped),
            "low_waiting_when_urgent_posted": low_waiting,
            "urgent_max_wait_ms": urgent_wait_ms,
            "elapsed_seconds": round(elapsed, 2),
            "all_work_done_after_seconds": round(self.work_seconds_taken, 2) if self.work_seconds_taken else None,
            "bus_version": health.get("version"),
        }


class FanOutSwarm:
    """One orchestration job fanned out over a swarm, optionally across a bus restart.

    The lead posts a job: ``map`` fans out into ``children`` items
    (``{"n": i, "poison": bool}``; ``min_success`` = the good ones,
    ``max_attempts`` each), ``reduce`` depends on ``map``. Agents long-poll
    the queue. For a child they renew the lease, record the side effect
    (``effects``), then ack with ``{"n", "square", "by"}``; a poison child is
    nacked every time; a crasher claims one item and vanishes. The agent
    that gets ``reduce`` checks the join it carries, sums the squares, posts
    the step's status and acks. With ``restart`` (a callable, e.g.
    ``LocalBus.restart``), the harness restarts the bus once ``restart_after``
    of the good children are acked; agents ride out the gap by retrying
    calls that fail to connect."""

    def __init__(self, url: str, token: str, agents: int = 8, children: int = 60, poison: int = 2,
                 crashers: int = 1, lease_seconds: float = 4.0, max_attempts: int = 3, wait_seconds: float = 2.0,
                 work_seconds: float = 0.05, restart: Optional[Any] = None, restart_after: float = 0.5,
                 timeout: float = 90.0):
        if crashers >= agents:
            raise ValueError("at least one well-behaved agent is needed")
        if poison >= children:
            raise ValueError("at least one good child is needed")
        self.url, self.token = url, token
        self.n_agents, self.n_children, self.crashers = agents, children, crashers
        self.lease_seconds, self.max_attempts, self.wait_seconds = lease_seconds, max_attempts, wait_seconds
        self.work_seconds, self.timeout = work_seconds, timeout
        self.restart_fn, self.restart_after = restart, restart_after
        tag = uuid.uuid4().hex[:8]
        self.queue, self.job_id = f"fanout-{tag}", f"fanout-{tag}"
        self.handle_prefix = f"fanout.{tag}.agent"
        self.poison_indices = sorted({(k + 1) * children // (poison + 1) for k in range(poison)})
        self.good = [i for i in range(children) if i not in self.poison_indices]
        self.expected_sum = sum(i * i for i in self.good)
        self._mutex = threading.Lock()
        self.stop = threading.Event()
        self.effects: Dict[int, List[str]] = collections.defaultdict(list)  # child index -> agents
        self.acked: Dict[int, List[str]] = collections.defaultdict(list)  # acks answered 200
        self.ack_reply_lost: Dict[int, List[str]] = collections.defaultdict(list)  # acked, then the bus went away
        self.deliveries: Dict[int, List[str]] = collections.defaultdict(list)
        self.reduce_effects: List[str] = []
        self.reduce_join: Optional[Dict[str, Any]] = None
        self.reduce_sum: Optional[int] = None
        self.abandoned: List[int] = []
        self.lost_leases = 0
        self.connection_errors = 0
        self.restarts = 0
        self.children_left_at_restart: Optional[int] = None
        self.downtime: Optional[float] = None
        self.errors: List[str] = []
        self.buses: Dict[int, Bus] = {}

    def name(self, index: int) -> str:
        return f"fanout.agent.{index}"

    def _call(self, bus: Bus, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[requests.Response, bool]:
        """POST (or GET with no body), riding out a bus restart: a call that
        cannot connect is retried for up to 30 s. Returns the response and
        whether an earlier try was cut off (its effect on the bus is unknown)."""
        interrupted = False
        deadline = time.time() + 30
        while True:
            try:
                resp = bus.post(path, body) if body is not None else bus.get(path)
                return resp, interrupted
            except requests.RequestException:
                interrupted = True
                with self._mutex:
                    self.connection_errors += 1
                if time.time() > deadline:
                    raise
                time.sleep(0.1)

    def _done_count(self) -> int:
        with self._mutex:
            return len({i for i in self.good if self.acked.get(i) or self.ack_reply_lost.get(i)})

    # ------------------------------------------------------------------ setup
    def setup(self) -> None:
        lead = Bus(self.url, self.token)
        for i in range(self.n_agents):
            resp = lead.post("/agents/register", {"handle": f"{self.handle_prefix}.{i}", "role": "worker",
                                                  "medium": "automation"})
            if resp.status_code != 201:
                raise RuntimeError(f"register agent {i}: HTTP {resp.status_code} {resp.text[:200]}")
            self.buses[i] = Bus(self.url, resp.json()["run_token"])
        inputs = [{"n": i, "poison": i in self.poison_indices} for i in range(self.n_children)]
        job = {"job_id": self.job_id, "name": "fan-out swarm", "steps": [
            {"id": "map", "queue": self.queue, "fan_out": {
                "inputs": inputs, "min_success": len(self.good), "max_attempts": self.max_attempts}},
            {"id": "reduce", "queue": self.queue, "depends_on": ["map"]},
        ]}
        resp = lead.post("/bus/messages", {"type": "orchestration.job", "sender": "fanout.lead",
                                           "channel": "fanout", "message": {"job": job}})
        if resp.status_code != 201:
            raise RuntimeError(f"post job: HTTP {resp.status_code} {resp.text[:200]}")

    # ----------------------------------------------------------------- agents
    def _finish(self, bus: Bus, item: Dict[str, Any], verb: str, **extra: Any) -> Tuple[requests.Response, bool]:
        body = {"queue": self.queue, "message_id": item["id"], "lease_id": item["lease_id"]}
        body.update(extra)
        return self._call(bus, f"/bus/queues/{verb}", body)

    def _child(self, bus: Bus, me: str, item: Dict[str, Any]) -> None:
        index = item["message"]["child"]["index"]
        data = item["message"]["input"]
        if data.get("poison"):
            self._finish(bus, item, "nack", requeue=True, reason=f"poison child {index}")
            return
        time.sleep(self.work_seconds)
        renew, _ = self._finish(bus, item, "renew", lease_seconds=max(self.lease_seconds, 5))
        if renew.status_code != 200:
            with self._mutex:
                self.lost_leases += 1
            return
        with self._mutex:
            self.effects[index].append(me)
        result = {"n": data["n"], "square": data["n"] * data["n"], "by": me}
        ack, interrupted = self._finish(bus, item, "ack", result=result)
        with self._mutex:
            if ack.status_code == 200:
                self.acked[index].append(me)
            elif interrupted and ack.status_code == 404:
                self.ack_reply_lost[index].append(me)  # the first try went through; the final check decides
            else:
                self.errors.append(f"{me} ack of child {index}: HTTP {ack.status_code} {ack.text[:200]}")

    def _reduce(self, bus: Bus, me: str, item: Dict[str, Any]) -> None:
        join = (item["message"].get("fan_in") or {}).get("map") or {}
        renew, _ = self._finish(bus, item, "renew", lease_seconds=max(self.lease_seconds, 5))
        if renew.status_code != 200:
            with self._mutex:
                self.lost_leases += 1
            return
        total = sum(r["square"] for r in join.get("results") or [] if r)
        with self._mutex:
            self.reduce_effects.append(me)
            self.reduce_join, self.reduce_sum = join, total
        status, _ = self._call(bus, "/bus/messages", {
            "type": "orchestration.step.status", "channel": "fanout",
            "message": {"job_id": self.job_id, "step_id": "reduce", "status": "completed", "result": {"sum": total}}})
        if status.status_code != 201:
            with self._mutex:
                self.errors.append(f"{me} reduce status: HTTP {status.status_code} {status.text[:200]}")
        self._finish(bus, item, "ack", result={"sum": total})

    def agent(self, index: int) -> None:
        me = self.name(index)
        bus = self.buses[index]
        try:
            while not self.stop.is_set():
                resp, _ = self._call(bus, "/bus/queues/claim", {"queue": self.queue, "lease_seconds": self.lease_seconds,
                                                                "wait_seconds": self.wait_seconds})
                if resp.status_code == 204:
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"claim: HTTP {resp.status_code} {resp.text[:200]}")
                item = resp.json()["message"]
                if item["type"] == "orchestration.child.assign":
                    with self._mutex:
                        self.deliveries[item["message"]["child"]["index"]].append(me)
                    if index < self.crashers:
                        with self._mutex:
                            self.abandoned.append(item["message"]["child"]["index"])
                        return  # gone without a word; the lease must run out
                    self._child(bus, me, item)
                elif item["type"] == "orchestration.step.assign" and item["message"]["step"]["id"] == "reduce":
                    self._reduce(bus, me, item)
                else:
                    raise RuntimeError(f"unexpected item {item['type']}")
        except Exception as exc:  # noqa: BLE001 - every failure belongs in the report
            with self._mutex:
                self.errors.append(f"{me}: {exc!r}")

    # -------------------------------------------------------------------- run
    def run(self) -> Dict[str, Any]:
        started = time.time()
        self.setup()
        lead = Bus(self.url, self.token)
        threads = [threading.Thread(target=self.agent, args=(i,), daemon=True) for i in range(self.n_agents)]
        for t in threads:
            t.start()
        job: Dict[str, Any] = {}
        finished = False
        while time.time() - started < self.timeout and not self.errors:
            done = self._done_count()
            if self.restart_fn is not None and not self.restarts and done >= self.restart_after * len(self.good):
                self.children_left_at_restart = len(self.good) - done
                self.downtime = self.restart_fn()
                self.restarts += 1
            resp, _ = self._call(lead, f"/bus/orchestration/jobs/{self.job_id}?results=false")
            if resp.status_code == 200 and resp.json().get("status") != "running":
                finished = True
                break
            time.sleep(0.1)
        self.stop.set()
        for t in threads:
            t.join(timeout=30)
        resp, _ = self._call(lead, f"/bus/orchestration/jobs/{self.job_id}")
        job = resp.json() if resp.status_code == 200 else {"error": resp.text[:200]}
        dead, _ = self._call(lead, f"/bus/queues/dead?queue={self.queue}&limit=1000")
        dead_ids = {m["id"] for m in dead.json().get("messages", [])} if dead.status_code == 200 else set()
        health = lead.get("/health").json()
        return self.report(finished, job, dead_ids, health, time.time() - started)

    def report(self, finished: bool, job: Dict[str, Any], dead_ids: set, health: Dict[str, Any],
               elapsed: float) -> Dict[str, Any]:
        failures: List[str] = []
        if not finished:
            failures.append(f"the job did not finish within {self.timeout}s")
        if job.get("status") != "completed":
            failures.append(f"job status {job.get('status')!r}, expected 'completed'")
        fan = (job.get("fan_out") or {}).get("map") or {}
        results = fan.get("results") or []
        if len(results) != self.n_children:
            failures.append(f"join has {len(results)} results, expected {self.n_children}")
        joined = 0
        for i in self.good:
            effects = self.effects.get(i, [])
            if len(effects) != 1:
                failures.append(f"child {i}: {len(effects)} effects {effects}")
            acks = self.acked.get(i, []) + self.ack_reply_lost.get(i, [])
            if len(acks) != 1:
                failures.append(f"child {i}: {len(acks)} acks {acks}")
            got = results[i] if i < len(results) else None
            if got is None:
                failures.append(f"child {i}: missing from the join")
            elif got.get("n") != i or got.get("square") != i * i or got.get("by") not in effects:
                failures.append(f"child {i}: joined result by {got.get('by')} {got} does not come from "
                                f"its side effect (by {effects})")
            elif len(effects) == 1:
                joined += 1
        failed = sorted(c["index"] for c in fan.get("failed_children") or [])
        if failed != self.poison_indices:
            failures.append(f"failed children {failed} != poison children {self.poison_indices}")
        for i in self.poison_indices:
            if self.effects.get(i):
                failures.append(f"poison child {i} was done")
            if i < len(results) and results[i] is not None:
                failures.append(f"poison child {i} has a joined result")
        poison_ids = {c["message_id"] for c in fan.get("failed_children") or []}
        if dead_ids != poison_ids:
            failures.append(f"dead letters {len(dead_ids)} != the step's failed children {len(poison_ids)}")
        if (fan.get("done"), fan.get("failed"), fan.get("pending")) != (len(self.good), len(self.poison_indices), 0):
            failures.append(f"barrier counts done={fan.get('done')} failed={fan.get('failed')} "
                            f"pending={fan.get('pending')}")
        if len(self.reduce_effects) != 1:
            failures.append(f"reduce ran {len(self.reduce_effects)} times {self.reduce_effects}")
        if self.reduce_sum != self.expected_sum:
            failures.append(f"reduce sum {self.reduce_sum} != expected {self.expected_sum}")
        if self.reduce_join is not None and self.reduce_join.get("results") != results:
            failures.append("the reduce step was handed a different join than the job reports")
        if len(self.abandoned) != self.crashers:
            failures.append(f"{len(self.abandoned)} children abandoned, expected {self.crashers}")
        for i in self.abandoned:
            if len(self.deliveries.get(i, [])) < 2:
                failures.append(f"child {i} abandoned by a crasher was never redelivered")
        if self.restart_fn is not None and self.restarts != 1:
            failures.append(f"{self.restarts} restarts, expected 1")
        if self.restarts and not self.children_left_at_restart:
            failures.append("the restart came after every child was done: it proves nothing")
        if health.get("queue_pending_count") or health.get("queue_leased_count"):
            failures.append(f"bus still holds work: pending={health.get('queue_pending_count')} "
                            f"leased={health.get('queue_leased_count')}")
        failures.extend(self.errors)
        return {
            "ok": not failures,
            "failures": failures[:50],
            "agents": self.n_agents, "children": self.n_children, "good_children": len(self.good),
            "poison_indices": self.poison_indices, "crashers": self.crashers,
            "children_done_exactly_once": sum(1 for i in self.good if len(self.effects.get(i, [])) == 1
                                              and len(self.acked.get(i, []) + self.ack_reply_lost.get(i, [])) == 1),
            "joined_results": joined,
            "failed_children": failed,
            "dead_lettered": len(dead_ids),
            "deliveries": sum(len(d) for d in self.deliveries.values()),
            "items_redelivered": sum(1 for d in self.deliveries.values() if len(d) > 1),
            "lost_leases": self.lost_leases,
            "restarts": self.restarts,
            "children_left_at_restart": self.children_left_at_restart,
            "downtime_seconds": round(self.downtime, 2) if self.downtime is not None else None,
            "calls_cut_by_restart": self.connection_errors,
            "acks_whose_reply_was_lost": sum(len(v) for v in self.ack_reply_lost.values()),
            "job_status": job.get("status"),
            "reduce_runs": len(self.reduce_effects),
            "reduce_sum": self.reduce_sum, "expected_sum": self.expected_sum,
            "agents_that_did_work": len({who for whos in self.effects.values() for who in whos}),
            "elapsed_seconds": round(elapsed, 2),
            "bus_version": health.get("version"),
        }


class MixedJobSwarm(FanOutSwarm):
    """One job mixing plain steps, a fan-out and time gates, across bus restarts.

    ``plan`` (plain) -> ``map`` (fan-out of ``children``) and ``lint-0..k``
    (plain, slow: they are still leased when the bus is killed) -> ``settle``
    (plain; waits ``settle_delay`` seconds after ``map`` completes, a
    ``min_delay_seconds`` gate, long enough that the lints are done by then) -> ``publish`` (plain; ``not_before_ts`` =
    the post time + ``publish_after``). Each plain step's agent records its
    side effect, posts ``completed`` and acks. Plain steps are addressed to
    a group the crashers are not in; a crasher abandons the first child it
    gets. With ``restart`` the bus is killed (SIGKILL) once
    ``restart_after`` of the children are acked, and with ``gate_restart``
    again while ``publish`` waits for its time, so the restarted bus's timer
    must dispatch it with no other job event.

    It passes when every step and every child had exactly one side effect
    and one ack, the job completed, ``settle`` and ``publish`` were posted
    (the bus's own ``ts`` on the item) not before their gates, and, because
    nothing else was happening when each gate came, only the timer can have
    dispatched them: their lag behind the gate is reported and must stay
    under ``max_gate_lag`` seconds."""

    PLAIN = ("plan", "settle", "publish")

    def __init__(self, url: str, token: str, agents: int = 8, children: int = 40, lints: int = 3,
                 crashers: int = 1, lease_seconds: float = 4.0, max_attempts: int = 3, wait_seconds: float = 2.0,
                 work_seconds: float = 0.05, lint_seconds: float = 1.5, settle_delay: float = 2.0,
                 publish_after: float = 8.0, restart: Optional[Any] = None, restart_after: float = 0.5,
                 gate_restart: bool = False, max_gate_lag: float = 1.0, timeout: float = 90.0):
        super().__init__(url, token, agents=agents, children=children, poison=0, crashers=crashers,
                         lease_seconds=lease_seconds, max_attempts=max_attempts, wait_seconds=wait_seconds,
                         work_seconds=work_seconds, restart=restart, restart_after=restart_after, timeout=timeout)
        tag = self.queue.split("-", 1)[1]
        self.queue, self.job_id = f"mixed-{tag}", f"mixed-{tag}"
        self.handle_prefix = f"mixed.{tag}.agent"
        self.lints = [f"lint-{i}" for i in range(lints)]
        self.lint_seconds, self.settle_delay, self.publish_after = lint_seconds, settle_delay, publish_after
        self.gate_restart, self.max_gate_lag = gate_restart, max_gate_lag
        self.steps = ["plan"] + self.lints + ["settle", "publish"]
        self.step_effects: Dict[str, List[str]] = collections.defaultdict(list)
        self.step_acks: Dict[str, List[str]] = collections.defaultdict(list)
        self.step_deliveries: Dict[str, List[str]] = collections.defaultdict(list)
        self.step_posted_ts: Dict[str, float] = {}
        self.publish_not_before: Optional[float] = None
        self.plain_in_flight_at_restart: Optional[int] = None
        self.gate_restart_left: Optional[float] = None

    def name(self, index: int) -> str:
        return f"mixed.agent.{index}"

    def setup(self) -> None:
        lead = Bus(self.url, self.token)
        steady = f"{self.handle_prefix}.steady"  # plain steps go to this group: never to a crasher
        for i in range(self.n_agents):
            body = {"handle": f"{self.handle_prefix}.{i}", "role": "worker", "medium": "automation"}
            if i >= self.crashers:
                body["groups"] = [steady]
            resp = lead.post("/agents/register", body)
            if resp.status_code != 201:
                raise RuntimeError(f"register agent {i}: HTTP {resp.status_code} {resp.text[:200]}")
            self.buses[i] = Bus(self.url, resp.json()["run_token"])
        self.publish_not_before = time.time() + self.publish_after
        q, meta = self.queue, {"group": steady}
        job = {"job_id": self.job_id, "name": "mixed swarm", "steps": [
            {"id": "plan", "queue": q, "metadata": meta},
            {"id": "map", "queue": q, "depends_on": ["plan"], "fan_out": {
                "inputs": [{"n": i} for i in range(self.n_children)], "max_attempts": self.max_attempts}},
            *({"id": lint, "queue": q, "depends_on": ["plan"], "metadata": meta} for lint in self.lints),
            {"id": "settle", "queue": q, "metadata": meta, "depends_on": [
                {"step_id": "map", "min_delay_seconds": self.settle_delay}, *self.lints]},
            {"id": "publish", "queue": q, "depends_on": ["settle"], "not_before_ts": self.publish_not_before,
             "metadata": meta},
        ]}
        resp = lead.post("/bus/messages", {"type": "orchestration.job", "sender": "mixed.lead",
                                           "channel": "mixed", "message": {"job": job}})
        if resp.status_code != 201:
            raise RuntimeError(f"post job: HTTP {resp.status_code} {resp.text[:200]}")

    def _step(self, bus: Bus, me: str, item: Dict[str, Any]) -> None:
        step_id = item["message"]["step"]["id"]
        with self._mutex:
            self.step_deliveries[step_id].append(me)
            self.step_posted_ts.setdefault(step_id, item["ts"])
        renew, _ = self._finish(bus, item, "renew", lease_seconds=max(self.lease_seconds, 5))
        if renew.status_code != 200:
            with self._mutex:
                self.lost_leases += 1
            return
        with self._mutex:
            self.step_effects[step_id].append(me)
        if step_id.startswith("lint-"):
            time.sleep(self.lint_seconds)  # still leased when the bus is killed
        status, _ = self._call(bus, "/bus/messages", {
            "type": "orchestration.step.status", "channel": "mixed",
            "message": {"job_id": self.job_id, "step_id": step_id, "status": "completed"}})
        if status.status_code != 201:
            with self._mutex:
                self.errors.append(f"{me} {step_id} status: HTTP {status.status_code} {status.text[:200]}")
        ack, interrupted = self._finish(bus, item, "ack")
        with self._mutex:
            if ack.status_code == 200 or (interrupted and ack.status_code == 404):
                self.step_acks[step_id].append(me)
            else:
                self.errors.append(f"{me} ack of {step_id}: HTTP {ack.status_code} {ack.text[:200]}")

    def agent(self, index: int) -> None:
        me = self.name(index)
        bus = self.buses[index]
        try:
            while not self.stop.is_set():
                resp, _ = self._call(bus, "/bus/queues/claim", {"queue": self.queue, "lease_seconds": self.lease_seconds,
                                                                "wait_seconds": self.wait_seconds})
                if resp.status_code == 204:
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"claim: HTTP {resp.status_code} {resp.text[:200]}")
                item = resp.json()["message"]
                if item["type"] == "orchestration.child.assign":
                    with self._mutex:
                        self.deliveries[item["message"]["child"]["index"]].append(me)
                    if index < self.crashers:
                        with self._mutex:
                            self.abandoned.append(item["message"]["child"]["index"])
                        return
                    self._child(bus, me, item)
                elif item["type"] == "orchestration.step.assign":
                    self._step(bus, me, item)
                else:
                    raise RuntimeError(f"unexpected item {item['type']}")
        except Exception as exc:  # noqa: BLE001
            with self._mutex:
                self.errors.append(f"{me}: {exc!r}")

    def _plain_in_flight(self) -> int:
        with self._mutex:
            return sum(1 for s in self.steps if self.step_effects.get(s) and not self.step_acks.get(s))

    def run(self) -> Dict[str, Any]:
        started = time.time()
        self.setup()
        lead = Bus(self.url, self.token)
        threads = [threading.Thread(target=self.agent, args=(i,), daemon=True) for i in range(self.n_agents)]
        for t in threads:
            t.start()
        finished = False
        gate_restarted = False
        while time.time() - started < self.timeout and not self.errors:
            done = self._done_count()
            if self.restart_fn is not None and not self.restarts and done >= self.restart_after * len(self.good):
                self.children_left_at_restart = len(self.good) - done
                self.plain_in_flight_at_restart = self._plain_in_flight()
                self.downtime = self.restart_fn()
                self.restarts += 1
            with self._mutex:
                settled = bool(self.step_acks.get("settle"))
            left = (self.publish_not_before or 0) - time.time()
            if (self.gate_restart and self.restart_fn is not None and self.restarts and not gate_restarted
                    and settled and left > 1.0):
                self.gate_restart_left = left
                self.restart_fn()
                self.restarts += 1
                gate_restarted = True
            resp, _ = self._call(lead, f"/bus/orchestration/jobs/{self.job_id}?results=false")
            if resp.status_code == 200 and resp.json().get("status") != "running":
                finished = True
                break
            time.sleep(0.1)
        self.stop.set()
        for t in threads:
            t.join(timeout=30)
        resp, _ = self._call(lead, f"/bus/orchestration/jobs/{self.job_id}")
        job = resp.json() if resp.status_code == 200 else {"error": resp.text[:200]}
        health = lead.get("/health").json()
        counters = lead.get("/metrics").json().get("counters", {})
        return self.report_mixed(finished, job, health, counters, time.time() - started)

    def report_mixed(self, finished: bool, job: Dict[str, Any], health: Dict[str, Any], counters: Dict[str, Any],
                     elapsed: float) -> Dict[str, Any]:
        failures: List[str] = []
        if not finished:
            failures.append(f"the job did not finish within {self.timeout}s")
        if job.get("status") != "completed":
            failures.append(f"job status {job.get('status')!r}, expected 'completed'")
        for i in self.good:
            effects = self.effects.get(i, [])
            acks = self.acked.get(i, []) + self.ack_reply_lost.get(i, [])
            if len(effects) != 1 or len(acks) != 1:
                failures.append(f"child {i}: {len(effects)} effects, {len(acks)} acks")
        for step_id in self.steps:
            effects, acks = self.step_effects.get(step_id, []), self.step_acks.get(step_id, [])
            if len(effects) != 1 or len(acks) != 1:
                failures.append(f"step {step_id}: {len(effects)} effects {effects}, {len(acks)} acks")
        state = job.get("state") or {}
        done_at = {sid: (st or {}).get("completed_at") for sid, st in state.items()}
        map_done, settle_done = done_at.get("map"), done_at.get("settle")
        lint_done = [done_at.get(lint) for lint in self.lints]
        # The last event before each gate: if it came before the gate, only the timer can have dispatched the step.
        settle_before = None if map_done is None or None in lint_done else max([map_done] + lint_done)
        lags: Dict[str, Optional[float]] = {}
        for step_id, gate, before in (("settle", (map_done or 0) + self.settle_delay, settle_before),
                                      ("publish", self.publish_not_before, settle_done)):
            posted = self.step_posted_ts.get(step_id)
            if posted is None or gate is None or before is None:
                failures.append(f"step {step_id} was never posted")
                continue
            lags[step_id] = round(posted - gate, 3)
            if posted < gate:
                failures.append(f"step {step_id} was posted {gate - posted:.3f}s before its gate")
            elif before > gate:
                failures.append(f"step {step_id}: its dependency finished after the gate; the gate proves nothing")
            elif posted - gate > self.max_gate_lag:
                failures.append(f"step {step_id} was posted {posted - gate:.3f}s after its gate "
                                f"(the timer should have dispatched it within {self.max_gate_lag}s)")
        if len(self.abandoned) != self.crashers:
            failures.append(f"{len(self.abandoned)} children abandoned, expected {self.crashers}")
        for i in self.abandoned:
            if len(self.deliveries.get(i, [])) < 2:
                failures.append(f"child {i} abandoned by a crasher was never redelivered")
        expected_restarts = 0 if self.restart_fn is None else (2 if self.gate_restart else 1)
        if self.restarts != expected_restarts:
            failures.append(f"{self.restarts} restarts, expected {expected_restarts}")
        if self.restarts and not self.children_left_at_restart:
            failures.append("the restart came after every child was done: it proves nothing")
        if counters.get("orchestration_timer_dispatches", 0) < 1:
            failures.append("the (last) bus's timer never dispatched anything")
        if health.get("queue_pending_count") or health.get("queue_leased_count"):
            failures.append(f"bus still holds work: pending={health.get('queue_pending_count')} "
                            f"leased={health.get('queue_leased_count')}")
        failures.extend(self.errors)
        return {
            "ok": not failures,
            "failures": failures[:50],
            "agents": self.n_agents, "children": self.n_children, "plain_steps": len(self.steps),
            "crashers": self.crashers,
            "children_done_exactly_once": sum(1 for i in self.good if len(self.effects.get(i, [])) == 1
                                              and len(self.acked.get(i, []) + self.ack_reply_lost.get(i, [])) == 1),
            "steps_done_exactly_once": sum(1 for s in self.steps if len(self.step_effects.get(s, [])) == 1
                                           and len(self.step_acks.get(s, [])) == 1),
            "step_deliveries": {s: len(self.step_deliveries.get(s, [])) for s in self.steps},
            "items_redelivered": sum(1 for d in self.deliveries.values() if len(d) > 1),
            "restarts": self.restarts,
            "children_left_at_restart": self.children_left_at_restart,
            "plain_steps_in_flight_at_restart": self.plain_in_flight_at_restart,
            "gate_restart_seconds_before_publish": (round(self.gate_restart_left, 2)
                                                    if self.gate_restart_left is not None else None),
            "downtime_seconds": round(self.downtime, 2) if self.downtime is not None else None,
            "calls_cut_by_restart": self.connection_errors,
            "gate_lag_seconds": lags,
            "timer_dispatches_last_bus": counters.get("orchestration_timer_dispatches"),
            "job_status": job.get("status"),
            "elapsed_seconds": round(elapsed, 2),
            "bus_version": health.get("version"),
        }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="bus to test; default: start a fresh local bus process")
    ap.add_argument("--token", default=os.environ.get("BUS_API_TOKEN", ""), help="shared token (default $BUS_API_TOKEN)")
    ap.add_argument("--store", default="memory", choices=("memory", "sqlite"), help="store for the local bus")
    ap.add_argument("--agents", type=int, default=8)
    ap.add_argument("--items", type=int, default=120)
    ap.add_argument("--paths", type=int, default=3)
    ap.add_argument("--poison", type=int, default=4)
    ap.add_argument("--crashers", type=int, default=1)
    ap.add_argument("--zombies", type=int, default=1)
    ap.add_argument("--lease", type=float, default=2.0, help="lease seconds per claim")
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--direct", type=int, default=8, help="items the lead addresses to one agent")
    ap.add_argument("--grouped", type=int, default=16, help="items the lead addresses to a group")
    ap.add_argument("--group-size", type=int, default=3)
    ap.add_argument("--unroutable", type=int, default=1, help="items for a group nobody is in (re-addressed later)")
    ap.add_argument("--wait", type=float, default=2.0, help="claim long-poll seconds (0 = poll every 20 ms)")
    ap.add_argument("--idle", type=float, default=1.0, help="seconds the agents idle before any work is posted")
    ap.add_argument("--urgent", type=int, default=6, help="priority-9 items the lead posts halfway through")
    ap.add_argument("--scenario", default="swarm", choices=("swarm", "fanout", "mixed"))
    ap.add_argument("--children", type=int, default=60, help="fanout: children of the map step")
    ap.add_argument("--restart", action="store_true", help="fanout/mixed: kill and restart the local bus halfway")
    ap.add_argument("--gate-restart", action="store_true",
                    help="mixed: kill and restart the bus again while a time-gated step waits")
    args = ap.parse_args(argv)
    if args.scenario == "fanout":
        return _main_fanout(args)
    if args.scenario == "mixed":
        return _main_mixed(args)
    kwargs = dict(agents=args.agents, items=args.items, paths=args.paths, poison=args.poison,
                  crashers=args.crashers, zombies=args.zombies, lease_seconds=args.lease,
                  max_attempts=args.max_attempts, timeout=args.timeout, direct=args.direct,
                  grouped=args.grouped, group_size=args.group_size, unroutable=args.unroutable,
                  wait_seconds=args.wait, idle_seconds=args.idle, urgent=args.urgent)
    if args.url:
        report = Swarm(args.url, args.token, **kwargs).run()
    else:
        token = args.token or uuid.uuid4().hex
        # A small message cap proves lock-event chatter cannot evict queued work.
        with LocalBus(token, store=args.store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
            report = Swarm(bus.url, token, **kwargs).run()
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _main_fanout(args: argparse.Namespace) -> int:
    kwargs = dict(agents=args.agents, children=args.children, poison=min(args.poison, 2), crashers=args.crashers,
                  lease_seconds=max(args.lease, 4.0), max_attempts=args.max_attempts, wait_seconds=args.wait,
                  timeout=args.timeout)
    if args.url:
        report = FanOutSwarm(args.url, args.token, **kwargs).run()
    else:
        if args.restart and args.store != "sqlite":
            raise SystemExit("--restart needs --store sqlite (the memory store forgets everything)")
        token = args.token or uuid.uuid4().hex
        with LocalBus(token, store=args.store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
            report = FanOutSwarm(bus.url, token, restart=bus.restart if args.restart else None, **kwargs).run()
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _main_mixed(args: argparse.Namespace) -> int:
    kwargs = dict(agents=args.agents, children=min(args.children, 40), crashers=args.crashers,
                  lease_seconds=max(args.lease, 4.0), max_attempts=args.max_attempts, wait_seconds=args.wait,
                  timeout=args.timeout, gate_restart=args.gate_restart)
    if args.url:
        report = MixedJobSwarm(args.url, args.token, **kwargs).run()
    else:
        if args.restart and args.store != "sqlite":
            raise SystemExit("--restart needs --store sqlite (the memory store forgets everything)")
        token = args.token or uuid.uuid4().hex
        with LocalBus(token, store=args.store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
            report = MixedJobSwarm(bus.url, token, restart=bus.restart if args.restart else None, **kwargs).run()
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
