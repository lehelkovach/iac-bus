# IAC-Bus progress tracker

_Last updated: 2026-12-12. Dated facts are readings, not standing promises._

## Ladder status

The plan of record for identity and coordination is
`docs/IDENTITY-AND-AUTHORITY.md` (ID0–ID6). Its rung names map onto this ladder.

| Rung | Goal | Status |
| --- | --- | --- |
| **L0** | HTTP bus, queues, orchestration jobs, local smoke/pytest | **Done** (master) |
| **L1** | `wait_seconds`, richer `/health` + `/metrics`, structured logs, expanded smoke | **Done** on `dev` (PR #17) |
| **L2** | Agent registry + per-run identity (ID1–ID2) | **Partly done** on `dev`: run tokens, bus-derived identity, grants; registry still minimal (no principals). Directed routing by run identity and declared groups merged into `dev` (#36, 2026-12-12) |
| **L3** | Tasks + dependency invalidation + provenance | Not started |
| **L4** | Repo/path locks + fencing (ID3) | **Done** on `dev`: in-memory locks, `/bus/locks/*`, fencing `validate` |
| **L5** | Durable ledger (SQLite→Postgres), retries/DLQ, prod maturity | Partial: SQLite store keeps messages, leases, agents, locks, runs and A2A tasks; retries with backoff, dead letters and redrive on both stores, proven by an 8-agent swarm test over HTTP (2026-12-12); claim long-poll and priority ordering merged (#37, 2026-12-12); fan-out/fan-in jobs with orchestration jobs durable on SQLite and resumed after a restart (#38, 2026-12-12); restart-safe plain steps and a timer for time gates on branch `iac-restart2` (draft PR, 2026-12-12); no Postgres or event ledger |

KeyChain is **out of ladder scope** (not a bus dependency).

## Coordination plan (2026-11-03)

Goal: iac-bus becomes the coordination layer for several coding agents on one
repo (lock, claim, ask permission, over MCP) and later lets A2A agents join
supervised work. The existing HTTP API keeps working throughout. Each phase is
its own branch and PR to `dev`, stacked on the previous phase.

| Phase | Scope | Branch | Status |
| --- | --- | --- | --- |
| 1 | L4 path locks with fencing (in memory) | `claude/iac-bus-p1-locks-vhy9iw` | **Merged** to `dev` (#21) |
| 2 | MCP adapter (`mcp_server.py`, stdio) + two-agent demo | `claude/iac-bus-p2-mcp-vhy9iw` | **Merged** (#22) |
| 2b | Per-run tokens; the bus derives the caller from its token | `claude/iac-bus-p2b-run-tokens-vhy9iw` | **Merged** (#23) |
| 3 | A2A mapping (design only), then pause for review | `claude/iac-bus-p3-a2a-mapping-vhy9iw` | **Merged** (#24) |
| 4 | A2A interop (Agent Card, JSON-RPC, card registration, grants, outbound bridge) | `claude/iac-bus-p4-a2a-vhy9iw` | **Merged** (#26; OCI/trial work in #25) |

### CI and CD on OCI (2026-12-23, PR #40)

- GitHub Actions is manual-only (budget spent) and runner registration is
  refused through the session proxy, so the dev bus's VM tests and deploys:
  `scripts/oci_ci.py`, `docs/CI-ON-OCI.md`. An unprivileged `ci` user tests
  the heads of `dev` and `master` and every open same-repo pull request
  (fork PRs skipped), pytest + smoke per commit, results at `https://137-131-23-147.sslip.io/ci/` and on
  bus channel `ci`; root deploys `dev` when its head passes and rolls back
  if `/health` does not report the new commit.
- First runs on the VM: `dev` `09a7dd7` 482 passed, smoke 25/25, 185 s;
  `master` `9fb4405` 200 passed, smoke 20/20, 27 s.
- `oci_launch_bus_vm.py --ci --reserved-ip NAME`; the reserved IP keeps the
  host name, the badges and agents' `BUS_URL` stable across relaunches.

### Restart-safe plain steps and time gates (2026-12-12, branch `iac-restart2`, draft PR into `dev`)

- A plain step's queue item has an id derived from the job and the step;
  the job record keeps `items: {step: {message_id, acked}}` and an ack
  records `acked` in the same transaction that deletes the item. At startup
  each open plain step is reconciled with the queue: pending/leased stays,
  dead-lettered fails the step, missing and unacked is re-posted under its
  id, acked never comes back. Old job records (no `items`) are left alone.
- A plain step whose item is dead-lettered while the bus runs now fails
  (reason names the dead letter; dependents skipped, job `failed`); before,
  the job stayed `running` forever. Reposting a job id withdraws the old
  job's unclaimed plain items too, and a plain step that finishes (status
  message, timeout) before its item is claimed has the item withdrawn.
- Time gates (`not_before_ts`, `min_delay_seconds`, `deadline_ts`) are kept
  by `job_timer.DueTimer`: one thread that sleeps until the earliest gate of
  any job (at most `BUS_JOB_TIMER_MAX_WAIT_SECONDS`, default 5), runs only
  while some gate is ahead, and is re-armed by restored jobs. Timeouts and
  the skipping of their dependents now happen in one pass (`advance`).
- Fixed: on restore, a fan-out step whose `not_before_ts` passed while the
  bus was down had each child posted twice (SQLite refused the second at
  startup).
- `/health` `jobs_next_gate_in_seconds`; counters
  `orchestration_steps_reposted`, `orchestration_steps_dead_lettered`,
  `orchestration_timer_dispatches`; job view `items`.
- Harness `--scenario mixed --store sqlite --restart --gate-restart`: plan ->
  40-child fan-out + 3 slow lint steps -> settle (2 s after the fan-out) ->
  publish (`not_before_ts` 8 s after the post); SIGKILL mid fan-out (19–20
  children left, 3 plain steps leased) and again 1.8–1.9 s before the
  publish gate. Five runs: 40/40 children and 6/6 steps exactly once, job
  completed, both gated steps posted 0.001–0.003 s after their gate, about
  10.1 s each. Mutations caught: timer never poked (job never finishes);
  restore re-posting acked or finished plain step items (steps done 2–3
  times).
- Gates: `pytest -q` 467 passed (428 before); `scripts/bus_smoke.sh` 25/25
  locally on both stores (new: a gated step dispatched by the timer).

### Fan-out / fan-in jobs and durable orchestration (2026-12-12, PR #38, merged into `dev`)

- A step with `fan_out: {inputs, min_success?, max_attempts?, result_max_bytes?}`
  is dispatched as one `orchestration.child.assign` queue item per input
  (1..`BUS_FANOUT_MAX_CHILDREN`, default 1000; inputs at most 16 KiB each).
  Children are ordinary items: the step's queue, priority and routing,
  leases, retries and dead letters apply.
- An ack with `result` finishes a child (compact JSON at most
  `result_max_bytes`, default 4096, limit 65536; larger is `413` and the
  child stays leased). A dead letter fails it; a redrive before the step
  resolves reopens it.
- Policy: the step completes when no child is out and at least
  `min_success` (default all) succeeded; it fails as soon as more than
  `N - min_success` have failed (unclaimed children withdrawn, a leased one
  finishes unjoined). Failed, timed-out or skipped steps now skip their
  pending dependents, so a job ends instead of hanging (this applies to
  plain jobs too). Dependent steps get `fan_in[step]` (results in input
  order, failed children). `GET /bus/orchestration/jobs/{id}` adds `status`,
  `progress` and per fan-out step the counts and join (`?results=false`).
  A status message cannot complete a fan-out step (409); failed/skipped
  aborts it.
- SQLite: tables `orchestration_jobs` and `orchestration_children` (older
  files get them on open); a child's ack and its result are one
  transaction; at startup the bus reloads jobs and reconciles children
  against the queue (pending/leased stay, dead ones fail, missing ones are
  re-posted under their derived id). `/health` `jobs_running`,
  `jobs_durable`; counters `orchestration_children_posted|done|failed`,
  `orchestration_jobs_restored`.
- Harness `--scenario fanout`: 60 children (2 poison, `min_success` 58),
  8 long-polling agents (1 crasher), SIGKILL + restart on SQLite once half
  the children are acked. Five runs: 58/58 exactly once, 2/2 dead-lettered
  and listed as the step's failures, 20–29 children left at the kill,
  0.16–0.23 s down, job completed in about 6.2 s. Mutations caught:
  re-posting acked children on restore (every acked child run twice), and
  no restore (job lost).
- Gates: `pytest -q` 428 passed (371 before); `scripts/bus_smoke.sh` 24/24
  locally on both stores (new: fan-out job joined into the next step).

### Long-poll claims and priority (2026-12-12, PR #37, merged into `dev`)

- `wait_seconds` on `POST /bus/queues/claim` (capped at
  `BUS_WAIT_SECONDS_MAX`): with nothing claimable for the caller it blocks
  until an item routed to it is posted, nacked back, redriven or re-addressed
  to it, or a lease or backoff runs out; `204` at the end of the wait.
  Waiters are served one item each in arrival order (`claim_waiters.py`): one
  item wakes one waiter. Ending a run releases its waits. Counters
  `queue_claim_requests|waits|wait_timeouts|handoffs`, `/health`
  `queue_claim_waiters`. MCP `claim_work(wait_seconds)`; runner `--wait`
  (falls back to `--poll` against a bus that answers at once).
- `priority` (-100..100, default 0, `400` outside): claims take the highest
  first, FIFO within a priority, on both stores; kept through nack, lease
  expiry, dead letter and redrive. SQLite `priority` column + index
  `idx_messages_claim (queue, status, priority DESC, seq)`, old files
  backfilled from the body. MCP `assign_work(priority)`; orchestration step
  priority clamped onto the item.
- Swarm harness: agents long-poll (`--wait`, default 2 s); an idle phase
  (agents up 1 s before any work) and 6 urgent items posted halfway. Default
  run (8 agents, 147 good + 4 poison items), two runs per cell:

  | store | mode | claim calls | per item | empty | during 1 s idle |
  | --- | --- | --- | --- | --- | --- |
  | memory | poll (20 ms) | 828–940 | 5.5–6.3 | 359–430 | 311–358 |
  | memory | long-poll | 543–578 | 3.6–3.8 | 6 | 8 |
  | sqlite | poll (20 ms) | 884–896 | 5.9 | 377–396 | 325–343 |
  | sqlite | long-poll | 440–455 | 2.9–3.0 | 6 | 8 |

  Most remaining calls are real deliveries (lock-conflict hand-backs). Urgent
  items jumped by a waiting low-priority item: 0 in every run; a mutation
  that makes claims FIFO again fails the harness (55 and 36 jumps). Time to
  finish the work is unchanged (about 5–6 s); a long-polling run ends up to
  one wait later because agents finish their last wait.
- Harness fix: a zombie whose claim was not the item's first delivery acked
  at once (its "someone else has it" check counted earlier deliveries); it
  now waits for a delivery after its own. Seen 3 times in 12 polling runs
  with the idle phase.
- Gates: `pytest -q` 371 passed (286 before); `scripts/bus_smoke.sh` 23/23
  locally on both stores (new: claim long-poll, priority order).

### Directed routing (2026-12-12, PR #36, merged into `dev`)

- Claims and reads honour `recipient` / `group`. `recipient` is a handle
  (any run of that agent) or one run's actor; groups are declared in
  `groups` at `/agents/register` and fixed for the run. Identity from the run
  token only; a shared-token caller claims unaddressed items only and reads
  everything.
- Unroutable items (no active run that matches and may claim the queue) stay
  queued: `routable:false` on the post, `GET /bus/queues/unroutable`,
  `queue_unroutable_count` on `/health`, `POST /bus/queues/route` to
  re-address. Never dead-lettered for lack of a member.
- Both stores; SQLite files from older buses get the routing columns
  backfilled from the JSON body. MCP `assign_work` + `BUS_AGENT_GROUPS`, A2A
  `metadata.recipient/group`, orchestration step metadata, runner `--group`.
- Gates: `pytest -q` 286 passed (235 before); swarm routing scenario on both
  stores (8 agents; 8 direct, 16 group, 1 unroutable item among 60; 0
  misrouted, every item exactly once); a mutation that drops routing from
  claims fails the harness (29 misrouted); `scripts/bus_smoke.sh` 21/21
  locally (new routing check).

### Phase 1 facts

- Endpoints: `POST /bus/locks/acquire|renew|release|validate`, `GET /bus/locks`.
- Overlap is by path segment and scoped by `repo`; `shared` vs `exclusive`;
  locks by the same agent never conflict.
- Fencing tokens are strictly increasing and seeded from the clock in ms.
  `validate` rejects a token whose lock was released, expired or taken over.
- Lock ids are only returned to the acquirer; events on channel `locks`.
- Identity is still the caller-supplied `agent` name. Every handler now reads
  it through one helper (`_actor_from_request`) so Phase 2b swaps it in one
  place.
- Gates: `pytest -q` green, `scripts/bus_smoke.sh` 15/15 locally.
- Known gap: `resource_locks.resource_key UNIQUE` in
  `docs/sql/ACP_V2_SCHEMA.sql` cannot hold several shared holders (TODO in
  the schema and `locks.py`).

### Phase 2 facts

- `mcp_server.py`: stdio MCP server (official SDK, `mcp>=2.3,<3`), a thin
  client over the HTTP API. Config: `BUS_URL`, `BUS_API_TOKEN`,
  `BUS_AGENT_ID`, plus `BUS_REPO`, `BUS_REPO_ROOT`, `BUS_AGENT_SUFFIX`.
- 13 tools: the 11 planned plus `check_lock` (fencing check before commit)
  and `check_decision` (poll an earlier `request_decision`). Descriptions and
  server instructions tell agents to lock before editing and release after.
- Each process appends a random suffix to `BUS_AGENT_ID`, so two sessions
  sharing a committed `.mcp.json` cannot share an identity.
- The lock scope defaults to the origin remote's repo name, so worktrees and
  clones of one repo see each other's locks.
- `scripts/demo_two_agents.sh` drives two real adapter processes over MCP
  stdio through a lock hand-over. `docs/MCP_SETUP.md` covers Claude Code.
- `requirements-mcp.txt` is installed by CI only; the dev VM's
  `requirements-dev.txt` is unchanged (the SDK needs Python 3.10+).
- Gates: `pytest -q` green with the SDK and without it (2 MCP-surface tests
  skip), `scripts/bus_smoke.sh` 15/15, demo exits 0.

### Phase 2b facts

- `POST /agents/register` now also starts a run and returns `run_token`
  (`iacrun_...`, stored as a SHA-256 hash) and `actor` (`<handle>#<run>`).
- A request with a run token authenticates as that run; `_actor_from_request`
  returns the run's actor and ignores `sender` / `worker` / `agent` in the
  body. The shared token keeps working with claimed names.
- Runs slide-expire after `run_ttl_seconds` without use; `POST
  /agents/heartbeat` extends them; `POST /agents/runs/end` revokes the token
  and releases the run's locks. `GET /agents/whoami`, `GET /agents/runs`.
- `BUS_REQUIRE_RUN_TOKEN=1` makes `/bus/*` refuse the shared token.
- The MCP adapter registers a run at startup, heartbeats, re-registers after
  a bus restart, and ends its run on exit. `BUS_RUN_TOKEN` accepts a
  launcher-minted token; `BUS_RUN_REGISTER=0` keeps the Phase 2 behaviour.
- Runs are durable with the SQLite store (since the durable-state change).
- Not done (Track B): principals, grants, runs minting child runs, signatures.
- Gates: `pytest -q` green, `scripts/bus_smoke.sh` 18/18, demo exits 0 and
  shows a refused spoof.

### Phase 3 facts

- `docs/A2A_MAPPING.md` maps A2A 1.0 (released 2026-03-12; wire version
  "1.0") onto the bus: Agent Card, JSON-RPC methods, task states both ways,
  auth, and what A2A lacks (locks, leases, hierarchy, authority, registry).
- The card path is `/.well-known/agent-card.json`, not `agent.json`.
- Phase 4 needs decisions A–G in §7 of that doc before any A2A code.

### OCI deploy and Claude trials (2026-11-03)

- The dev bus now lives at **`https://137-131-23-147.sslip.io`** (VM `iac-bus-dev-ci`, reserved IP, so
  the URL survives relaunches): Caddy with Let's Encrypt, the SQLite store,
  and since 2026-12-23 CI and CD on the same VM (see "CI and CD on OCI"
  below). Deployed through the OCI API with `scripts/oci_launch_bus_vm.py`;
  ports 80/443 open through a VM-only NSG. The VM before it
  (`129.146.109.36`) is stopped; the ones before that are terminated. The
  production VM `iac-bus-6c58` is unchanged.
  Details and the HTTPS blocker: `docs/OCI-LIVE.md`.
- `scripts/claude_agents_trial.py` runs real `claude -p` sessions through the
  MCP adapter. Prompts never mention the bus. First run (local bus, Sonnet):

| Scenario | Result | What happened |
| --- | --- | --- |
| locks | 6/6 | Both agents locked `src/app.py` before editing; B got it, A was refused, waited, re-read, edited; both functions survived |
| decision | 0/3 | Agent searched, judged the file unused and deleted it without asking |
| queue | 4/5 | Each agent claimed a different task, did it and acked it; the failed check was a harness bug |

- Fix: the adapter now states an approval policy in its MCP instructions
  (`BUS_APPROVAL_FOR`, default: deleting or renaming files, merging,
  deploying, changing a public API or schema), which applies even when the
  task asks for the step.
- Re-run on the fixed adapter: locks 6/6, decision 3/3 (the agent asked,
  the scripted human said no, the file stayed), queue 5/5. Full transcript:
  `docs/CLAUDE_TRIAL.md`.

### Phase 4 facts

- Inbound: public Agent Card, `POST /a2a` (SendMessage, GetTask, ListTasks,
  CancelTask), `POST /agents/a2a/register`, `GET /agents/a2a`; grants on runs
  enforced on `/a2a` and `/bus/*`. Outbound: `scripts/a2a_bridge.py`.
- Wire JSON is checked against the official `a2a-sdk` protobuf types in tests
  (`requirements-a2a-test.txt`, CI only).
- Gates: `pytest -q` green, `scripts/bus_smoke.sh` 20/20,
  `scripts/a2a_curl_demo.sh` runs end to end (output in `docs/A2A_DEMO.md`).
- A2A tasks are durable with the SQLite store, like locks and runs.

### OCI over HTTPS, real Claude agents (2026-11-05)

- Smoke 20/20 and `claude_agents_trial.py` 14/14 (locks 6/6, decision 3/3,
  queue 5/5) from a cloud session against `https://129-146-105-237.sslip.io`.
  Report: `docs/CLAUDE_TRIAL_OCI.md`.
- Found on the way: one agent never called `report_status`; the adapter now
  posts status on claim, ack and nack (`BUS_AUTO_STATUS`).

### Agent runner (2026-11-05)

- `scripts/agent_runner.py` wakes agents (identity plan ID6, runner half):
  claims queue work, starts `claude -p` with a fresh run token and the MCP
  adapter, acks with Claude's reply, ends the agent's run.
- End to end against the OCI bus over HTTPS: an A2A partner's task was done
  by a real Claude session in 29 s and returned as the A2A artifact
  (`docs/RUNNER_DEMO.md`).
- Not done from ID6: `POST /mcp` on the bus itself (Streamable HTTP); the
  adapter is still a local stdio process.

### Durable state (2026-11-05)

- With `IAC_BUS_STORE=sqlite`, locks (and the fencing counter), runs and A2A
  tasks are written through `store.SqliteJournal` and reloaded on startup;
  ended runs older than 7 days and finished A2A tasks older than 30 days are
  pruned. Orchestration job state is still in memory.
- `scripts/oci_launch_bus_vm.py` now deploys with the SQLite store by default
  (`/var/lib/iac-bus/iac-bus.db`).

### Release readiness (2026-11-07)

- Installable: `pip install "iac-bus[mcp] @ git+https://github.com/lehelkovach/iac-bus"`
  gives `iac-bus`, `iac-bus-mcp`, `iac-bus-runner`, `iac-bus-bridge`.
- `docs/BENCHMARKS.md`: 4 uncoordinated agents lose 75% of writes, 0% with
  locks; fencing refuses a stale writer; ~500 lock cycles/s locally; the
  Claude trial passed 14/14 three times in a row (~$0.40 each).
- `docs/DOGFOOD-2026-11-07.md`: two runners did three real maintenance tasks
  on a clone of this repo through the hosted bus; all diffs accepted.
- New: `POST /bus/queues/renew` (+ `renew_work`; runner and bridge renew),
  pre-commit fencing hook (`scripts/install_hooks.sh`), status page `/ui`.
- `docs/LAUNCH_PLAN.md`: honest usefulness read, demo script, channels.
- Still missing for a public launch: a LICENSE file (owner's choice).

## Dogfood evidence (local + nested)

| Job | Result |
| --- | --- |
| `dogfood-nested-20260825` | All steps completed (bootstrap + 2 workers). Nested Cursor Task spawn unavailable inside orchestrator subagent; workers ran via bus claim/ack. |
| `dogfood-nested-spawn-proof` | Parent Task spawn → worker claim/complete **passed**. |

## Live OCI edge (measured 2026-08-26)

| Item | Value |
| --- | --- |
| VM display name | `iac-bus-6c58` |
| Public IP | `129.153.192.75` |
| Private IP | `10.0.1.10` |
| Health (no auth) | `GET http://129.153.192.75:8101/health` → `{"status":"ok",...}` |
| API auth | Non-`/health` routes return **401** without bearer token (token present on host) |
| Intended DNS | **`iac-bus.knowshowgo.com`** → `129.153.192.75` (**NXDOMAIN** as of 2026-08-26 — create A record) |
| SSH from this cloud agent | **Blocked** — `OCI_SSH_PRIVATE_KEY` is API signing material, not VM login; `KSG_DEV_VM_KEY` / `IAC_BUS_PROD_KEY` missing |

## Next concrete actions

1. DNS: A record `iac-bus.knowshowgo.com` → `129.153.192.75` (optional CNAME/www later).
2. TLS: Caddy/nginx on VM for `:443` → bus `:8101` (or migrate prod listen to `:8091` behind proxy).
3. Inject deploy secrets (`IAC_BUS_PROD_*` or `KSG_DEV_VM_*`) for CI hot/prod deploys.
4. Promote `dev` to `master` when ready (workflows are manual-only since #27).
5. Dogfood two Claude Code sessions on one repo through the MCP adapter.
