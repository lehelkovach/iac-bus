# Continuity (iac-bus)

**What iac-bus is today (0.2.0 on master, 0.3.0-dev on dev):** IPC for agents
on one project. One Python process with an HTTP API, an MCP adapter (15
tools) and an A2A 1.0 endpoint. It keeps parallel agents in sync and out of
each other's way with path locks (fencing tokens, pre-commit hook), work
queues with leases, per-run identity (run tokens, grants), human approvals
(`request_decision`, `/ui`), long-poll reads, `/health` + `/metrics`, an
opt-in SQLite store, and an agent runner that wakes `claude -p` per item.

**Done on dev since 0.2.0 (2026-12-12, PR "queue retries, dead letters and a
swarm proof"):** every claim is an attempt; nacks back off; expired leases
count; items past `max_attempts` become dead letters (listed, redriven,
announced on `queues`); untried hand-backs (`count_attempt:false`) spend no
attempt; queued work is no longer evicted by `BUS_MAX_MESSAGES` (that cap
used to drop pending work under lock-event chatter) and a full queue answers
429. `scripts/swarm_harness.py` + `tests/test_swarm.py`: 8 agents against a
real bus process, every item done exactly once, on both stores.

**Done on dev (2026-12-12, PR #36): directed routing.** Claims and reads honour `recipient` (handle = any run of
the agent; `handle#run` = that run) and `group` (declared in `groups` at
`/agents/register`, fixed for the run's life); both set means both must
match. Identity comes from the run token only: a shared-token caller claims
unaddressed work only and reads everything (operator view). Addressed items
with no live member (active run that matches and may claim the queue) stay
queued: `routable:false` on the post, `GET /bus/queues/unroutable`,
`/health` `queue_unroutable_count`; `POST /bus/queues/route` (sender or
operator) re-addresses pending items. No TTL dead-lettering for unroutable
work (an agent can come back; the sender's own `ttl_seconds` still applies).
SQLite gets `recipient`/`route_group`/`sender` columns, backfilled from the
JSON body on old files. MCP: `assign_work` tool, `BUS_AGENT_GROUPS`; A2A
`metadata.recipient/group`; orchestration step `metadata.recipient/group`;
runner `--group`. Swarm harness: lead hands 8 items to one agent, 16 to a
3-agent group, 1 to an empty group (re-addressed halfway); 0 misrouted,
all exactly once, both stores. Smoke 21/21.

**Done on dev (2026-12-12, PR #37): claim long-poll and priority.** `wait_seconds` on `POST /bus/queues/claim`
(capped at `BUS_WAIT_SECONDS_MAX`) blocks until an item routed to the caller
turns up (post, nack, redrive, re-address, lease or backoff running out) or
the wait ends (204). `claim_waiters.py` serves waiters one item each in
arrival order (one item wakes one waiter; items for others never wake
them); the longest waiter per queue watches the clock via the store's
`next_due`; ending a run releases its waits. `priority` (-100..100, default
0) orders claims, FIFO within a priority, kept through nack/expiry/dead
letter/redrive; SQLite `priority` column + `idx_messages_claim`, old files
backfilled. MCP `claim_work(wait_seconds)`, `assign_work(priority)`; runner
`--wait` (polls on an old bus). Harness: idle phase + 6 urgent items; idle
claim calls 8 (long-poll) vs 311-358 (20 ms polling) per 1 s, calls per item
2.9-3.8 vs 5.5-6.3; 0 urgent items jumped. Fixed a harness zombie race.
pytest 371 (286 before), smoke 23/23.

**Done on dev (2026-12-12, PR #38): fan-out/fan-in jobs and durable orchestration.** A step with
`fan_out.inputs` becomes one ordinary queue item per input
(`orchestration.child.assign`); acks carry bounded results (default 4 KiB,
413 above); the step completes when no child is out and `min_success`
(default all) succeeded, fails as soon as that is out of reach (unclaimed
children withdrawn, dependents skipped). Dependents receive `fan_in`. Failed
steps now skip their pending dependents in every job. SQLite keeps jobs and
children (`orchestration_jobs`, `orchestration_children`); ack + result in
one transaction; a restarted bus reconciles children against the queue and
resumes. Harness `--scenario fanout --store sqlite --restart`: 60 children
on 8 agents, SIGKILL halfway, every good child exactly once, join correct,
job completed. pytest 428 (371 before), smoke 24/24.

**Done on branch `iac-restart2` (2026-12-12, draft PR into dev, not
merged): restart-safe plain steps and a timer for time gates.** A plain
step's item id is derived from job nonce + step (`step:` prefix); the job
state keeps `items: {step: {message_id, acked}}` and the ack writes `acked`
in the same SQLite transaction as the delete. Restore: pending/leased stays,
dead-lettered fails the step (dependents skipped), missing and unacked is
re-posted under its id, acked never; records from an older bus (no `items`)
are left alone. A plain step item dead-lettered at runtime now fails the
step (was: job stuck `running`); redrive does not reopen it. Reposting a job
id withdraws unclaimed plain items too, and so does a plain step finishing
(status, timeout) before its item was claimed. Fixed in restore: a fan-out step
whose gate passed while the bus was down had its children posted twice
(SQLite refused the duplicate id at startup). `job_timer.DueTimer`: one
thread, sleeps until the earliest `not_before_ts` / `min_delay_seconds` /
`deadline_ts` gate (≤ `BUS_JOB_TIMER_MAX_WAIT_SECONDS`, 5), exits when
nothing is due, re-armed on restore; `orchestration.next_gate()` and
`advance()` (timeouts then skips in one pass). `/health`
`jobs_next_gate_in_seconds`; counters `orchestration_steps_reposted`,
`orchestration_steps_dead_lettered`, `orchestration_timer_dispatches`.
Harness `--scenario mixed --store sqlite --restart --gate-restart`: plan ->
40-child map + 3 slow lints -> settle (map + 2 s) -> publish (post + 8 s),
SIGKILL mid fan-out (3 plain steps leased) and again 1.8-1.9 s before the
publish gate; five runs: 40/40 children and 6/6 steps exactly once, job
completed, gate lag 0.001-0.003 s. Mutations caught: no timer poke (job
never finishes), restore re-posting acked/finished plain items (steps run
2-3 times). pytest 467 (428 before), smoke 25/25 on both stores.

**Done on dev (2026-12-23, PR #40): CI and CD on OCI.** The dev bus's VM
(`iac-bus-dev-ci`, **`https://137-131-23-147.sslip.io`**, a reserved IP so the URL survives relaunches)
tests the heads of `dev` and `master` and every open same-repo PR (pytest +
smoke; fork PRs skipped) and publishes at `https://137-131-23-147.sslip.io/ci/` and on bus channel `ci`;
it deploys `dev` to itself when `dev`'s head passes, rolling back if
`/health` does not report the commit. `scripts/oci_ci.py`,
`docs/CI-ON-OCI.md`, `oci_launch_bus_vm.py --ci --reserved-ip`. Check the
`/ci/` page (or `read_messages(channel="ci")`) before merging: it is not a
GitHub check and blocks nothing. The previous dev VM (`129.146.109.36`) is
stopped, not terminated.

**Plan of record:** [`docs/IDENTITY-AND-AUTHORITY.md`](../docs/IDENTITY-AND-AUTHORITY.md)
(principal → agent → run, grants in Track B). ID1–ID3 shipped in 0.2.0 as
run tokens, grants and locks with fencing.

**Next rungs (proposed, in order):**
1. Claim fairness across senders or queues (a sender flooding priority 100
   starves everyone else today), and a claim that long-polls several queues
   at once (the runner splits its wait between queues).
2. Orchestration follow-ups: no per-sender quota on jobs; a plain step
   failed by a dead letter is not reopened by redriving its item; an ack
   could optionally complete a plain step (today only its status message
   does).

**Also on branches, unmerged:** `skills/openclaw/iac_bus.py` (extranet
branch); `claude/iac-bus-benefits-z0qmp6` (forward-paged `since_id`, lost
cursor reporting).

**Waking agents:** neither MCP nor the bus can start an agent's turn.
`scripts/agent_runner.py` mints a run per queued item and launches
`claude -p` with the MCP adapter (see `docs/RUNNER_DEMO.md`).
