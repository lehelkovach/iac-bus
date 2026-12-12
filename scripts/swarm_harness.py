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

The run passes when every good item has exactly one effect and exactly one
successful ack, every poison item is in the dead-letter list, no two agents
were ever inside one path at once, at least one lock conflict was refused,
every crasher's and zombie's item was redelivered, every zombie's late ack
was refused, and the bus reports no pending or leased work left.

Run it against a fresh local bus process (the default), or any bus:

    python scripts/swarm_harness.py --agents 8 --items 120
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
from typing import Any, Dict, List, Optional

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
                    return self
            except requests.RequestException:
                pass
            time.sleep(0.1)
        raise RuntimeError("bus did not answer /health within 20s")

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
                 work_seconds: float = 0.02, timeout: float = 90.0, repo: str = "swarm"):
        if crashers + zombies >= agents:
            raise ValueError("at least one well-behaved agent is needed")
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

    # ------------------------------------------------------------------ setup
    def _register(self, handle: str) -> Bus:
        resp = Bus(self.url, self.token).post("/agents/register", {"handle": handle, "role": "worker",
                                                                    "medium": "automation"})
        if resp.status_code != 201:
            raise RuntimeError(f"register {handle}: HTTP {resp.status_code} {resp.text[:200]}")
        return Bus(self.url, resp.json()["run_token"])

    def enqueue(self) -> None:
        lead = self._register("swarm.lead")
        poison_every = max(1, self.n_items // max(1, self.n_poison)) if self.n_poison else 0
        for i in range(self.n_items):
            poison = bool(poison_every) and i % poison_every == poison_every - 1 and len(self.poison) < self.n_poison
            body = {"item": i, "path": f"src/mod{i % self.n_paths}.py", "poison": poison}
            resp = lead.post("/bus/messages", {"channel": "swarm", "queue": self.queue, "message": body,
                                               "type": "task", "max_attempts": self.max_attempts})
            if resp.status_code != 201:
                raise RuntimeError(f"enqueue {i}: HTTP {resp.status_code} {resp.text[:200]}")
            (self.poison if poison else self.good).add(resp.json()["message"]["id"])

    # ----------------------------------------------------------------- agents
    def _claim(self, bus: Bus, me: str) -> Optional[Dict[str, Any]]:
        resp = bus.post("/bus/queues/claim", {"queue": self.queue, "lease_seconds": self.lease_seconds})
        if resp.status_code == 204:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"{me} claim: HTTP {resp.status_code} {resp.text[:200]}")
        item = resp.json()["message"]
        with self._mutex:
            self.deliveries[item["id"]].append(me)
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
        me = f"swarm.agent.{index}"
        try:
            bus = self._register(me)
            kind = "crasher" if index < self.crashers else "zombie" if index < self.crashers + self.zombies else "worker"
            while not self.stop.is_set():
                item = self._claim(bus, me)
                if item is None:
                    time.sleep(0.02)
                    continue
                if kind == "crasher":
                    with self._mutex:
                        self.abandoned[item["id"]] = me
                    return  # gone without a word; its lease must expire
                if kind == "zombie":
                    with self._mutex:
                        self.abandoned[item["id"]] = me
                    while not self.stop.is_set() and len(self.deliveries[item["id"]]) < 2:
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
        self.enqueue()
        lead = Bus(self.url, self.token)
        threads = [threading.Thread(target=self.agent, args=(i,), daemon=True) for i in range(self.n_agents)]
        for t in threads:
            t.start()
        dead: set = set()
        finished = False
        while time.time() - started < self.timeout:
            with self._mutex:
                acked = {i for i, who in self.acks.items() if who}
            if self.good <= acked:
                dead = self._dead_ids(lead)
                if self.poison <= dead:
                    finished = True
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
        failures.extend(self.errors)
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
    args = ap.parse_args(argv)
    kwargs = dict(agents=args.agents, items=args.items, paths=args.paths, poison=args.poison,
                  crashers=args.crashers, zombies=args.zombies, lease_seconds=args.lease,
                  max_attempts=args.max_attempts, timeout=args.timeout)
    if args.url:
        report = Swarm(args.url, args.token, **kwargs).run()
    else:
        token = args.token or uuid.uuid4().hex
        # A small message cap proves lock-event chatter cannot evict queued work.
        with LocalBus(token, store=args.store, env={"BUS_MAX_MESSAGES": "50"}) as bus:
            report = Swarm(bus.url, token, **kwargs).run()
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
