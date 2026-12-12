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
- [ ] Conversation threads and correlation IDs. Partial: `conversation_id`
      and `reply_to` are carried; no query by thread.

### M2 - Reliability and storage
- [x] Durable storage: opt-in SQLite store (`IAC_BUS_STORE=sqlite`,
      `IAC_BUS_DB=<path>`): messages, queue leases, agents, locks with the
      fencing counter, runs and A2A tasks survive a restart. Orchestration
      jobs do not. Redis/Postgres not started.
- [x] Dead-letter queues + retry/backoff policies: per-item `attempts` /
      `max_attempts`, nack backoff (`BUS_QUEUE_RETRY_*`, `delay_seconds`),
      lease expiry counts as an attempt, `count_attempt:false` for untried
      hand-backs, dead letters listed and redriven
      (`/bus/queues/dead`, `/bus/queues/redrive`), announced on `queues`.
      Queued work is exempt from the message cap; full queues answer 429.
- [ ] Priority scheduling and ordering controls. `priority` is stored but
      claims are FIFO.

### M3 - Push and streaming
- [x] Long-poll for low latency: `wait_seconds` on `GET /bus/messages` and on
      lock acquire. (Claims do not long-poll yet; no SSE.)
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
      redelivery, dead letters, lock contention, late-ack refusal, and items
      handed to one agent and to a group reaching no one else).
- [ ] Load tests for retention and queue throughput beyond the swarm
      harness and `scripts/bench.py` readings.

## Deployment Plan
- [x] OCI VM baseline (Ubuntu + systemd).
- [x] TLS termination (Caddy on the hosted bus).
- [ ] Rolling upgrade and hotfix workflow (hotfix scripts exist; no rolling
      upgrade).
