# IAC Bus Roadmap

## Vision
Provide a lightweight inter-agent coordination bus with a clear protocol,
supporting supervisor/subordinate workflows, reliable task queues, and
low-latency delivery over polling now and push transport later.

Checked against code and tests on 2026-12-12 (dev, 0.3.0-dev). "Partial"
says what exists and what does not.

## Milestones

### M0 - Core HTTP bus
- [x] Publish/poll over HTTP with in-memory retention.
- [x] Queue leasing endpoints (claim/ack/nack, renew).
- [x] Protocol schema definitions for message + queue endpoints.
- [x] Universal agent contract schema + adapter interface.
- [x] Orchestration job schema + ready-step evaluator.
- [x] Basic unit tests for auth, polling, and queue leasing.

### M1 - Identity, routing, and coordination
- [x] Agent registration + heartbeat TTL: `/agents/register` mints a run
      (run token, bus-derived actor) that expires `run_ttl_seconds` after
      last use; `/agents/heartbeat`, `/agents/runs`, `/agents/runs/end`.
      No separate presence view beyond the run list.
- [ ] Roles and hierarchy (supervisor/subordinate). Partial: `role` is a
      label on the run; approvals go through `request_decision`; no
      hierarchy is enforced.
- [x] Directed routing (recipient, group): claims and reads honour
      `recipient` (an agent's handle, or one run's actor) and `group`
      (declared at registration, fixed per run); identity comes from the run
      token only, so shared-token callers claim unaddressed work only. Items
      with no live member stay queued, listed by `/bus/queues/unroutable`,
      counted on `/health`, and can be re-addressed (`/bus/queues/route`).
      Both stores (old SQLite files migrated); MCP `assign_work` and
      `BUS_AGENT_GROUPS`; A2A `metadata.recipient/group`; runner `--group`.
      ACL rules beyond per-run grants are not started.
- [x] Fan-out / fan-in jobs: a step with `fan_out.inputs` (at most
      `BUS_FANOUT_MAX_CHILDREN`, default 1000) becomes one ordinary queue
      item per input (routing, priority, retries, dead letters apply); acks
      carry bounded results (`result_max_bytes`, default 4 KiB, 413 above);
      the barrier completes the step when no child is out and `min_success`
      (default all) succeeded, and fails it as soon as that is out of reach
      (unclaimed children withdrawn, dependents skipped, job `failed`).
      Dependent steps get the join (`fan_in`); `GET /bus/orchestration/jobs/{id}`
      shows status and done/failed/pending counts. Both stores; durable on
      SQLite.
- [x] Restart-safe plain steps and time gates: a plain step's item id is
      derived from the job and the step and its ack is recorded with the
      job (one transaction); a restarted bus keeps leased items, fails steps
      whose item was dead-lettered, re-posts lost unacked items under their
      id and never an acked one. A dead-lettered plain step item fails the
      step at runtime too. A timer (`job_timer.py`) dispatches
      `not_before_ts` / `min_delay_seconds` gates and times out `deadline_ts`
      on time with no other job event, on both stores and after a restart.
- [ ] Conversation threads and correlation IDs. Partial: `conversation_id`
      and `reply_to` are carried; no query by thread.

### M2 - Reliability and storage
- [x] Durable storage: opt-in SQLite store (`IAC_BUS_STORE=sqlite`,
      `IAC_BUS_DB=<path>`): messages, queue leases, agents, locks with the
      fencing counter, runs, A2A tasks and orchestration jobs (step states,
      fan-out children and their results) survive a restart; a restarted bus
      resumes running jobs (in-flight children and plain step items keep
      their leases, lost ones are re-posted under their own ids, acked ones
      never come back; time gates are re-armed).
      Redis/Postgres not started.
- [x] Dead-letter queues + retry/backoff policies: per-item `attempts` /
      `max_attempts`, nack backoff (`BUS_QUEUE_RETRY_*`, `delay_seconds`),
      lease expiry counts as an attempt, `count_attempt:false` for untried
      hand-backs, dead letters listed and redriven
      (`/bus/queues/dead`, `/bus/queues/redrive`), announced on `queues`.
      Queued work is exempt from the message cap; full queues answer 429.
- [x] Priority scheduling and ordering controls: `priority` (-100..100,
      default 0) orders claims, highest first, FIFO within a priority; kept
      through nacks, lease expiry, dead letters and redrive; both stores
      (SQLite column + claim-order index, old files migrated). Orchestration
      steps carry theirs. No per-queue weights or fair-share across senders.

### M3 - Push and streaming
- [x] Long-poll for low latency: `wait_seconds` on `GET /bus/messages`, on
      lock acquire and on `POST /bus/queues/claim` (routing-aware, one waiter
      woken per item in arrival order, woken by posts, nacks, lease expiry,
      redrive and re-addressing; MCP `claim_work(wait_seconds)`, runner
      `--wait`). No SSE.
- [ ] WebSocket transport and client SDK helpers.
- [ ] Backpressure and rate limits. Partial: per-queue cap with 429; no rate
      limits.

### M4 - Ops and observability
- [ ] Metrics, tracing, and structured logs. Partial: JSON `/metrics`
      (counters, gauges, rolling timers) and `/health`; request logs with
      request ids; no tracing, no Prometheus format.
- [ ] Queue/admin API for visibility and control. Partial: `/ui`, lock
      listing, run listing, dead-letter list and redrive; no per-queue stats
      or purge.
- [ ] HA and clustering (single process; locks and long-poll wake-ups are
      per process).

## Testing Plan
- [x] Expand tests for validation errors and lease edge cases.
- [x] Integration tests for leader/subordinate workflows (orchestration
      dispatch over the bus, runner and bridge end to end).
- [x] Concurrency test: `tests/test_swarm.py` runs 8 agents against a real
      bus process over HTTP on both stores (exactly-once completion,
      redelivery, dead letters, lock contention, late-ack refusal, items
      handed to one agent and to a group reaching no one else, idle agents
      long-polling, and urgent items handed out before older low-priority
      ones), plus a 60-child fan-out job (2 poison children, a crashing
      agent) on 8 long-polling agents, with the bus killed and restarted on
      SQLite halfway: every good child done exactly once, the join complete
      and correct, the job completed after the restart.
- [ ] Load tests for retention and queue throughput beyond the swarm
      harness and `scripts/bench.py` readings.

## Deployment Plan
- [x] OCI VM baseline (Ubuntu + systemd).
- [x] TLS termination (Caddy on the hosted bus).
- [ ] Rolling upgrade and hotfix workflow (hotfix scripts exist; no rolling
      upgrade).
