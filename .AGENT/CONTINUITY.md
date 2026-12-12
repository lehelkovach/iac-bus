# Continuity (iac-bus)

**What iac-bus is today (0.2.0 on master, 0.3.0-dev on dev):** IPC for agents
on one project. One Python process with an HTTP API, an MCP adapter (14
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

**Plan of record:** [`docs/IDENTITY-AND-AUTHORITY.md`](../docs/IDENTITY-AND-AUTHORITY.md)
(principal → agent → run, grants in Track B). ID1–ID3 shipped in 0.2.0 as
run tokens, grants and locks with fencing.

**Next rungs (proposed, in order):**
1. Directed routing: `recipient`/`group` filters on reads and claims, so a
   lead can hand work to one agent or a group (presence from runs).
2. Claim long-poll (`wait_seconds` on `/bus/queues/claim`) and priority
   ordering on claims, so idle swarms stop polling and urgent work goes first.
3. Fan-out/fan-in jobs over the swarm: one job split into N items with a
   barrier result (orchestration jobs durable on SQLite).

**Also on branches, unmerged:** `skills/openclaw/iac_bus.py` (extranet
branch); `claude/iac-bus-benefits-z0qmp6` (forward-paged `since_id`, lost
cursor reporting).

**Waking agents:** neither MCP nor the bus can start an agent's turn.
`scripts/agent_runner.py` mints a run per queued item and launches
`claude -p` with the MCP adapter (see `docs/RUNNER_DEMO.md`).
