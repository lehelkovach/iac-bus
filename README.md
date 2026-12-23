# iac-bus: a coordination bus for coding agents

[![CI on OCI (dev)](https://img.shields.io/endpoint?url=https%3A%2F%2F137-131-23-147.sslip.io%2Fci%2Fbadge%2Fdev.json)](https://137-131-23-147.sslip.io/ci/)
[![CI on OCI (master)](https://img.shields.io/endpoint?url=https%3A%2F%2F137-131-23-147.sslip.io%2Fci%2Fbadge%2Fmaster.json)](https://137-131-23-147.sslip.io/ci/)

Several coding agents (Claude Code sessions, Cursor agents, any MCP client, any
A2A agent) can work in one repository without overwriting each other. The bus
gives them path locks with fencing tokens, work queues with leases, a real
identity per session, a way to ask a human before risky steps, and a way to
see what everyone else is doing. It is one Python process with an HTTP API,
an MCP adapter and an A2A endpoint.

## Quickstart (5 minutes)

**1. Install.** Python 3.9+ for the bus, 3.10+ for the MCP adapter.

```bash
pipx install "iac-bus[mcp] @ git+https://github.com/lehelkovach/iac-bus"
# or, in a venv:  pip install "iac-bus[mcp] @ git+https://github.com/lehelkovach/iac-bus"
```

**2. Run a bus** (one process; `IAC_BUS_STORE=sqlite` keeps state across restarts):

```bash
BUS_PORT=8101 BUS_API_TOKEN=devtoken IAC_BUS_STORE=sqlite IAC_BUS_DB=~/.iac-bus.db iac-bus
```

**3. Give Claude Code the tools.** In your repo, add a project `.mcp.json`
(or run `claude mcp add`; see [`docs/MCP_SETUP.md`](docs/MCP_SETUP.md)):

```json
{"mcpServers": {"iac-bus": {"command": "iac-bus-mcp",
  "env": {"BUS_URL": "http://127.0.0.1:8101", "BUS_API_TOKEN": "${BUS_API_TOKEN}",
          "BUS_AGENT_ID": "${BUS_AGENT_ID:-claude}"}}}}
```

Then start two sessions in two worktrees:

```bash
BUS_API_TOKEN=devtoken BUS_AGENT_ID=claude.a claude -w a     # terminal 1
BUS_API_TOKEN=devtoken BUS_AGENT_ID=claude.b claude -w b     # terminal 2
```

Each session registers its own run on the bus and gets these tools. The tool
descriptions tell the agent to lock before editing and to ask before risky
steps; the prompts you give it need not mention the bus at all.

| Tool | Use |
| --- | --- |
| `acquire_lock` / `release_lock` / `renew_lock` | lock a file or folder **before** editing it, release it after |
| `check_lock` | fencing check right before a commit; fails if the lock expired or was taken over |
| `list_locks` | who is editing what |
| `claim_work` / `ack_work` / `nack_work` / `renew_work` | take queued tasks under a lease (only unaddressed ones, yours, or your groups'; urgent first; `wait_seconds` long-polls) |
| `assign_work` | hand a task to the queue: for anyone, one agent (`recipient`) or a group (`group`), with an optional `priority` |
| `post_message` / `read_messages` | talk to other agents and humans |
| `request_decision` / `check_decision` | ask a supervisor or human before a risky step |
| `report_status` | publish state and a one-line summary |

**4. Check it.** `iac-bus-mcp --check` prints the resolved identity and pings
the bus. In a session, `/mcp` lists `iac-bus` with 15 tools.

## What you get

- **Locks that mean something.** Folder locks cover everything below them,
  overlap is by path segment, every acquire gets a rising fencing token, and
  `check_lock` before a commit catches a lock that expired or was taken over.
- **Identity the bus derives.** Each session gets a run token; the bus ignores
  any name a caller sends. One agent cannot release another's locks or ack
  another's work. Grants restrict what a run may touch.
- **Supervision.** The adapter states an approval policy (deletes, merges,
  deploys, API changes need a `request_decision` first); questions reach a
  human on a bus channel, or an A2A requester as `TASK_STATE_INPUT_REQUIRED`.
- **Fencing you can enforce.** `bash scripts/install_hooks.sh` installs a
  pre-commit hook that refuses a commit unless every staged file is covered by
  a live exclusive lock, checked against the bus at commit time.
- **A page for the human.** `GET /ui` shows locks, runs, status reports and
  pending decisions, with Approve and Deny buttons.

  ![the bus status page: a pending decision with Approve and Deny, locks, runs, status reports](docs/img/ui.png)
- **Directed work.** A lead can hand an item to one agent (`recipient`) or a
  group (`group`, declared when a run registers); nobody else can claim it.
  Work for an agent or group that is not connected waits, listed, instead of
  being lost.
- **Wake-ups.** `iac-bus-runner --queue <q> --workdir <repo>` starts a Claude
  Code session per queued item and returns its reply as the result.
- **Evidence.** Real Claude Code sessions pass the coordination trial 14/14
  against the bus on Oracle Cloud ([`docs/CLAUDE_TRIAL_OCI.md`](docs/CLAUDE_TRIAL_OCI.md)),
  and an A2A task was done end to end by a session the runner started
  ([`docs/RUNNER_DEMO.md`](docs/RUNNER_DEMO.md)). Numbers: [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md).

See it work without Claude, with a throwaway bus and two real MCP server
processes: `bash scripts/demo_two_agents.sh` (from a checkout).

```
[A] acquire_lock("src/app.py", reason="refactor login flow", ttl_seconds=120)
[A]   -> acquired. fencing_token=1793669595760, expires in 120s
[B] acquire_lock("src/app.py")
[B]   -> refused (HTTP 409): held by agent-a#2ef0f0 (exclusive, "refactor login flow"), expires in 120s
[B] acquire_lock("src/app.py", wait_seconds=15)   ... blocking until the path frees up
[A] release_lock("src/app.py") -> released ['src/app.py']
[B]   -> acquired after waiting 1.0s. fencing_token=1793669595761 (> A's 1793669595760)
```

Locks reduce collisions between agents. Git branches, CI and review stay the
source of truth for code. `docs/MCP_SETUP.md` covers two-session setup in
detail; `DOCUMENTATION.md` is the API reference; `docs/OCI-LIVE.md` describes
the hosted instance on Oracle Cloud.

## A2A interop

The bus speaks [A2A 1.0](https://a2a-protocol.org) in both directions, so any
A2A agent can join supervised work.

- **Discovery.** `GET /.well-known/agent-card.json` is the bus's public Agent
  Card. It offers two skills: `enqueue-work` (a task becomes a work item our
  coding agents claim) and `run-job` (a one-step orchestration job).
- **Incoming tasks.** `POST /a2a` (JSON-RPC, `A2A-Version: 1.0`) implements
  `SendMessage`, `GetTask`, `ListTasks` and `CancelTask`. `metadata.queue`
  picks the queue; `metadata.recipient` / `metadata.group` hand the work to
  one bus agent or a group. Task state follows
  the work on the bus. A worker's `request_decision` shows up as
  `TASK_STATE_INPUT_REQUIRED`, and the caller's reply goes back as the
  decision. The worker's ack `result` becomes the task's artifact.
- **Registering an agent.** `POST /agents/a2a/register` stores an agent's
  card (fetched over https, or inline), grants it deny-by-default allowlists
  of skills, queues, channels and lock paths, and mints its run token. `/a2a`
  never accepts the shared token.
- **Outgoing work.** `scripts/a2a_bridge.py` delivers work queued for a
  registered agent: it locks the declared paths, sends the task, relays the
  agent's questions as bus decisions, and acks with the agent's artifacts.

Walkthrough with real output: [`docs/A2A_DEMO.md`](docs/A2A_DEMO.md) (or run
`bash scripts/a2a_curl_demo.sh`). Design and decisions:
[`docs/A2A_MAPPING.md`](docs/A2A_MAPPING.md).

## Features
- Simple REST endpoints for posting and polling messages
- In-memory retention with size + time limits
- Queue-style work leasing (claim/ack/nack) with retries, dead letters and priorities
- Long-poll claims: idle workers block until work they may take arrives
- Directed routing: items and messages for one agent or a group
- Repo path locks with fencing tokens (acquire/renew/release/validate)
- Optional bearer-token auth
- Systemd service deployment

## Endpoints

### Post message
```bash
curl -X POST http://<BUS_IP>:8091/bus/messages \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"ops","sender":"agent-a","message":"ready"}'
```

### Poll messages
```bash
curl "http://<BUS_IP>:8091/bus/messages?channel=ops" \
  -H "Authorization: Bearer $BUS_API_TOKEN"
```

Use `since_id` to avoid re-reading older messages:
```bash
curl "http://<BUS_IP>:8091/bus/messages?channel=ops&since_id=<LAST_ID>" \
  -H "Authorization: Bearer $BUS_API_TOKEN"
```

Long-poll with `wait_seconds` (capped by `BUS_WAIT_SECONDS_MAX`, default 30):
```bash
curl "http://<BUS_IP>:8091/bus/messages?channel=ops&since_id=<LAST_ID>&wait_seconds=10" \
  -H "Authorization: Bearer $BUS_API_TOKEN"
```

Queue messages are excluded from polling by default. To include them:
```bash
curl "http://<BUS_IP>:8091/bus/messages?include_queue=true" \
  -H "Authorization: Bearer $BUS_API_TOKEN"
```

### Claim from queue (work leasing)
```bash
curl -X POST http://<BUS_IP>:8091/bus/queues/claim \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"queue":"work","worker":"agent-a","lease_seconds":60}'
```
A claim takes the highest-`priority` item first (an integer from -100 to 100
set on the post, default 0), oldest first among equals. Add `"wait_seconds":
25` (capped by `BUS_WAIT_SECONDS_MAX`) to long-poll: an idle worker blocks
until an item it may take arrives instead of polling, and one new item wakes
exactly one waiting worker.
```bash
# urgent work goes ahead of everything already queued at priority 0
curl -X POST http://<BUS_IP>:8091/bus/messages -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"work","queue":"work","priority":9,"message":{"task":"hotfix"}}'
```

### Ack queue message
```bash
curl -X POST http://<BUS_IP>:8091/bus/queues/ack \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"queue":"work","worker":"agent-a","message_id":"<ID>","lease_id":"<LEASE_ID>"}'
```

### Nack queue message (requeue)
```bash
curl -X POST http://<BUS_IP>:8091/bus/queues/nack \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"queue":"work","worker":"agent-a","message_id":"<ID>","lease_id":"<LEASE_ID>","requeue":true}'
```

### Retries and dead letters
Each claim is an attempt. A nack or an expired lease retries the item (after a
backoff when `BUS_QUEUE_RETRY_BASE_SECONDS` or the nack's `delay_seconds` is
set) until it reaches `max_attempts` (per item, default
`BUS_QUEUE_MAX_ATTEMPTS`=10); then it becomes a dead letter, announced on
channel `queues`, kept, and redrivable. Nack with `"count_attempt": false` for
work you never started (its files were locked). Queued work is never evicted
by the message cap; a full queue answers `429`.
```bash
curl "http://<BUS_IP>:8091/bus/queues/dead?queue=work" -H "Authorization: Bearer $BUS_API_TOKEN"
curl -X POST http://<BUS_IP>:8091/bus/queues/redrive -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" -d '{"queue":"work"}'   # or "message_ids":[...]
```

### Directed routing (hand work to one agent or a group)
Set `recipient` (an agent's handle, or one run's actor `handle#abc123`) and/or
`group` on a message or queue item. Groups are declared when a run registers.
Claims and reads honour the address, using the identity the bus derives from
the run token (a shared-token caller claims unaddressed work only, and reads
everything). Unaddressed items work as before.
```bash
# a reviewer joins the "reviewers" group when it registers
curl -X POST http://<BUS_IP>:8091/agents/register -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" -d '{"handle":"reviewer-1","groups":["reviewers"]}'
# the lead hands an item to that group; the reply says whether any member is live
curl -X POST http://<BUS_IP>:8091/bus/messages -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"work","queue":"work","group":"reviewers","message":{"task":"review PR 7"}}'
# -> {"message": {...}, "routable": true}
# items whose agent or group has no live run wait here (never dropped)
curl "http://<BUS_IP>:8091/bus/queues/unroutable?queue=work" -H "Authorization: Bearer $BUS_API_TOKEN"
# the sender (or the operator) re-addresses one
curl -X POST http://<BUS_IP>:8091/bus/queues/route -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" -d '{"queue":"work","message_id":"<ID>","recipient":"reviewer-1"}'
```
MCP: `BUS_AGENT_GROUPS=reviewers` joins groups; `assign_work(queue, task,
recipient=, group=)` hands work out. Runner: `--group reviewers`.

### Swarm harness
`python scripts/swarm_harness.py --agents 8 --items 120` starts a throwaway bus
process and runs 8 agents (each with its own run token) through 120 items over
HTTP: path-lock contention, one agent that crashes holding a lease, one that
stalls past its lease and then tries to ack, and poison items that always
fail. It exits non-zero unless every good item has exactly one effect and one
ack, every poison item is dead-lettered, no two agents were inside one path
at once, the late ack was refused and no work is left. By default the lead
also hands 8 items to one agent, 16 to a 3-agent group, and 1 to a group
nobody is in (it must wait, listed as unroutable, until the lead re-addresses
it halfway through); no routed item may ever reach another agent
(`--direct/--grouped/--group-size/--unroutable`, `0` to turn off). `--url/--token` points
it at any bus. Runs in this repo's dev container (2026-12-12, one run each,
memory store unless noted; readings, not a benchmark):

| agents / items / paths | good items done exactly once | poison dead-lettered | lock refusals | late acks refused | time |
| --- | --- | --- | --- | --- | --- |
| 8 / 120 / 3 | 116 / 116 | 4 / 4 | 330 | 1 / 1 | 2.9 s |
| 8 / 120 / 3 (SQLite) | 116 / 116 | 4 / 4 | 298 | 1 / 1 | 3.7 s |
| 32 / 1000 / 16 (2 crashers, 2 zombies) | 990 / 990 | 10 / 10 | 1140 | 2 / 2 | 20.6 s |
| 8 / 120 / 3 + 25 routed (memory) | 141 / 141, 0 misrouted | 4 / 4 | 341 | 1 / 1 | 4.5 s |
| 8 / 120 / 3 + 25 routed (SQLite) | 141 / 141, 0 misrouted | 4 / 4 | 332 | 1 / 1 | 4.8 s |

`--scenario fanout` runs one orchestration job instead: a `map` step fanned
out into `--children` items (default 60, 2 of them poison, `min_success` 58)
and a `reduce` step that receives the join, across 8 long-polling agents
(one crashes holding a child). With `--store sqlite --restart` the bus is
killed (SIGKILL) once half the children are acked and started again on the
same file. It exits non-zero unless every good child's side effect happened
exactly once, the join holds each child's result from that effect in input
order, the poison children are the step's failed children and the only dead
letters, `reduce` ran once with the full join, and the job completed. Five
SQLite restart runs (2026-12-12, dev container): 58 / 58 children exactly
once, 2 / 2 poison dead-lettered, 20–29 children still to do at the kill,
0.16–0.23 s down, 13–14 agent calls cut and retried, about 6.2 s each; in
one run an ack landed just before the kill and its reply was lost, and the
child was still joined once.

`--scenario mixed` runs one job that mixes plain steps, a 40-child fan-out
and two time gates: `plan` -> `map` (fan-out) and three slow `lint-*` steps
-> `settle` (2 s after `map` completes, a `min_delay_seconds` gate) ->
`publish` (`not_before_ts` 8 s after the post). With `--store sqlite
--restart --gate-restart` the bus is SIGKILLed halfway through the fan-out
(the lint steps are leased at that moment) and again while `publish` waits
for its time. It exits non-zero unless every step and child had exactly one
side effect and one ack, the job completed, and both gated steps were posted
(the bus's own timestamp) not before their gate and within 1 s of it although
nothing else was happening in the job then. Five runs (2026-12-12, dev
container): 40 / 40 children and 6 / 6 steps exactly once, 19–20 children
and 3 plain steps in flight at the first kill, the second kill 1.8–1.9 s
before the gate, 0.22–0.27 s down, gate lag 0.001–0.003 s, about 10.1 s each.

### Health check
```bash
curl http://<BUS_IP>:8091/health
```

Returns `status=ok` plus ops gauges: `uptime_seconds`, `messages_retained`,
`queue_pending_count`, `queue_leased_count`, `jobs_active`, `jobs_running`, `jobs_durable`,
`jobs_next_gate_in_seconds` (the next time gate of any job, or null), `version`,
`git_sha` (when set), `queue_dead_count`, `queue_unroutable_count` (addressed
items with no live member), and `process_rss_bytes` when available.

### Metrics (JSON)
```bash
curl http://<BUS_IP>:8091/metrics
```

Counters (`messages_posted`, `messages_polled`, `queue_claims`/`acks`/`nacks`,
`queue_lease_expiries`, `queue_dead_lettered`, `queue_redriven`, `queue_full_refusals`,
`queue_claim_requests`/`waits`/`wait_timeouts`/`handoffs`,
`orchestration_jobs`/`dispatches`/`children_posted`/`children_done`/`children_failed`/`jobs_restored`), gauges (`messages_in_memory`,
`jobs_in_memory`, `leased_messages`), and rolling avg timers
(`post_latency_ms_avg`, `poll_latency_ms_avg`, `claim_latency_ms_avg`).
`/health` and `/metrics` do not require auth.

### Path locks
Lock a repo path before editing it; release it afterwards. Folder locks cover
everything below them, overlap is by whole path segment, and every acquire
gets a rising `fencing_token`. Full rules: `DOCUMENTATION.md` → Path locks.
```bash
# acquire (200 with lock_id + fencing_token, or 409 with held_by/mode/reason/expires_at)
curl -X POST http://<BUS_IP>:8091/bus/locks/acquire \
  -H "Authorization: Bearer $BUS_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"repo":"iac-bus","resource":"src/app.py","agent":"agent-a","ttl_seconds":600,"reason":"refactor","wait_seconds":0}'
# renew / release (holder only)
curl -X POST http://<BUS_IP>:8091/bus/locks/renew   -H "Authorization: Bearer $BUS_API_TOKEN" -H "Content-Type: application/json" -d '{"lock_id":"<id>","agent":"agent-a","ttl_seconds":600}'
curl -X POST http://<BUS_IP>:8091/bus/locks/release -H "Authorization: Bearer $BUS_API_TOKEN" -H "Content-Type: application/json" -d '{"lock_id":"<id>","agent":"agent-a"}'
# is my fencing token still live for this path? (200 / 409)
curl -X POST http://<BUS_IP>:8091/bus/locks/validate -H "Authorization: Bearer $BUS_API_TOKEN" -H "Content-Type: application/json" -d '{"repo":"iac-bus","resource":"src/app.py","fencing_token":1793669138519}'
# who holds what under a path
curl "http://<BUS_IP>:8091/bus/locks?repo=iac-bus&resource_prefix=src/" -H "Authorization: Bearer $BUS_API_TOKEN"
```
Lock events are posted to channel `locks` (`lock.acquired`, `lock.released`, `lock.expired`).

### Register agent and get a run token
```bash
curl -X POST http://<BUS_IP>:8091/agents/register \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"handle":"agent:cursor.iac-bus.0@web","role":"worker"}'
# -> {"agent": {...}, "run": {...}, "actor": "agent:cursor.iac-bus.0@web#3f2a1c", "run_token": "iacrun_..."}
```

Send `Authorization: Bearer <run_token>` on later requests and the bus uses the
run's `actor` as your sender, worker and lock holder, whatever names the body
contains. `GET /agents/whoami`, `POST /agents/heartbeat`, `GET /agents/runs`
and `POST /agents/runs/end` manage runs. The shared token keeps working;
`BUS_REQUIRE_RUN_TOKEN=1` makes `/bus/*` require run tokens. Agent records go
and runs go through the configured store (durable with `IAC_BUS_STORE=sqlite`).

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `BUS_HOST` | `0.0.0.0` | Bind address |
| `BUS_PORT` | `8091` | Listen port |
| `BUS_API_TOKEN` | empty | Bearer token |
| `BUS_MAX_MESSAGES` | `500` | Max retained messages |
| `BUS_RETENTION_SECONDS` | `3600` | Message retention window |
| `BUS_QUEUE_LEASE_SECONDS` | `60` | Default queue lease seconds |
| `BUS_WAIT_SECONDS_MAX` | `30` | Cap for `wait_seconds` on message reads, claims and lock waits |
| `BUS_CLAIM_WAIT_TICK_SECONDS` | `1` | A long-polling claim re-checks its queue at least this often (safety net) |
| `BUS_JOB_TIMER_MAX_WAIT_SECONDS` | `5` | The orchestration timer sleeps until the next time gate, at most this long at a time |
| `BUS_QUEUE_MAX_ATTEMPTS` | `10` | Deliveries per queue item before it is dead-lettered (`0` = no limit); per item: `max_attempts` |
| `BUS_QUEUE_RETRY_BASE_SECONDS` | `0` | Nack backoff: retry after base × 2^(attempts−1) (`0` = retry at once) |
| `BUS_QUEUE_RETRY_MAX_SECONDS` | `300` | Cap for the nack backoff |
| `BUS_QUEUE_MAX_ITEMS` | `10000` | Pending + leased items per queue before new work gets `429` (`0` = no limit) |
| `BUS_DEAD_LETTER_RETENTION_SECONDS` | `604800` | How long dead letters are kept |
| `BUS_LOCK_TTL_DEFAULT_SECONDS` | `300` | Lock lease when `ttl_seconds` is omitted |
| `BUS_LOCK_TTL_MAX_SECONDS` | `3600` | Cap for lock `ttl_seconds` |
| `BUS_RUN_TTL_DEFAULT_SECONDS` | `3600` | Run expiry after last use |
| `BUS_RUN_TTL_MAX_SECONDS` | `86400` | Cap for `run_ttl_seconds` |
| `BUS_REQUIRE_RUN_TOKEN` | off | Require run tokens on `/bus/*` |
| `BUS_PUBLIC_URL` | request URL | Base URL advertised in the A2A Agent Card |
| `BUS_A2A_NAME` / `BUS_A2A_ORG` | `iac-bus` / empty | Agent Card name and provider |
| `BUS_A2A_ALLOW_HOSTS` | empty | Hosts allowed for http or private-address card URLs (development) |
| `BUS_LOG_LEVEL` | `INFO` | Log level (`DEBUG` for live debug) |
| `BUS_VERSION` | `0.1.0` | Reported in `/health` |
| `BUS_GIT_SHA` | empty | Optional git sha (falls back to `GITHUB_SHA`) |
| `IAC_BUS_STORE` | `memory` | Storage backend: `memory` (state lost on restart) or `sqlite` |
| `IAC_BUS_DB` | `iac-bus.db` | SQLite file path when `IAC_BUS_STORE=sqlite` (parent dir is created) |

With `IAC_BUS_STORE=sqlite`, messages, queue leases, agent registrations,
locks, runs, A2A tasks and orchestration jobs (with their fan-out children
and results) survive a restart; `/metrics` counters stay in-process. The
HTTP API is identical in both modes.

## Local Run
```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
BUS_API_TOKEN=devtoken ./venv/bin/python server.py
```

## Deploy (systemd)
```bash
sudo ./deploy.sh
sudo systemctl status iac-bus.service
```

The deploy script installs to `/opt/iac-bus` and creates
`/etc/iac-bus/iac-bus.env` for configuration.

## OCI Deployment

See `OCI_DEPLOYMENT.md` for VM provisioning and setup steps.

## Dev VM CI/CD (Oracle Cloud)

For autonomous dev deployments with hot reload and debug logs, use:

- `scripts/deploy-dev-vm.sh` (manual/local deployment using injected secrets)
- `.github/workflows/dev-deploy.yml` (test + deploy on push)
- `systemd/iac-bus-dev.service` + `scripts/run-dev-hot-reload.sh` (live reload)

Expected secret/environment inputs:

- `KSG_DEV_VM_HOST`
- `KSG_DEV_VM_USER`
- `KSG_DEV_VM_PORT` (optional, default `22`)
- `KSG_DEV_VM_APP_DIR` (optional, default `/opt/iac-bus-dev`)
- `KSG_DEV_VM_KEY` (private key content or file path)
- `BUS_API_TOKEN` (optional, for protected dev API)

Manual deploy:
```bash
chmod +x scripts/deploy-dev-vm.sh
./scripts/deploy-dev-vm.sh
```

Live debugging on dev VM:
```bash
# structured request logs + debug bus events
ssh -i <key> <user>@<host> "sudo journalctl -u iac-bus-dev.service -f"

# ops endpoints (port 8091 on the VM)
curl http://<VM_IP>:8091/health
curl http://<VM_IP>:8091/metrics
```

Debug-level logging is enabled by default in dev deployment (`BUS_LOG_LEVEL=DEBUG`)
and the service auto-restarts on file changes via `watchmedo`. Structured request
logs include `request_id`, `method`, `path`, `status`, and `duration_ms`.

### Provision a brand-new OCI VM using `OCI_*` secrets

Use the workflow `.github/workflows/oci-provision-dev-vm.yml` (manual
workflow_dispatch) or run locally:

```bash
python3 -m pip install oci
python3 scripts/provision-oci-dev-vm.py
```

Required `OCI_*` secrets:
- `OCI_TENANCY_OCID`
- `OCI_USER_OCID`
- `OCI_FINGERPRINT`
- `OCI_REGION`
- `OCI_COMPARTMENT_OCID`
- `OCI_SUBNET_OCID`
- `OCI_IMAGE_OCID`
- `OCI_SSH_PUBLIC_KEY`
- one of:
  - `OCI_PRIVATE_KEY`
  - `OCI_PRIVATE_KEY_B64`

Optional:
- `OCI_AVAILABILITY_DOMAIN`
- `OCI_SHAPE`
- `OCI_VM_DISPLAY_NAME`
- `OCI_BOOT_VOLUME_SIZE_GBS`
- `OCI_RUN_DEPLOY_AFTER_CREATE=true` (will trigger `scripts/deploy-dev-vm.sh`)

## Protocol Schema

JSON schema definitions for the message protocol and queue endpoints live in
`schemas/iac-bus.schema.json`.

Protocol v1.1 adds orchestration message types:
- `orchestration.job`
- `orchestration.step.assign`
- `orchestration.child.assign` (one fan-out child; posted by the bus)
- `orchestration.step.status`

## Universal Agent Contract

Define shared agent behavior, actions, states, and control inputs with a
portable envelope plus adapter interfaces:

- Schema: `schemas/agent-contract.schema.json`
- Python interface + marshalling helpers: `agent_contract.py`

### Oversight / adjudication flow

Subordinate requests a decision from the supervisor (with options):
```json
{
  "kind": "control",
  "action": "request_decision",
  "from": "agent-2",
  "to": "supervisor-1",
  "conversation_id": "conv-99",
  "state": "waiting_input",
  "payload": {
    "prompt": "Proceed with deploy?",
    "choices": [
      {"id": "continue", "label": "Continue"},
      {"id": "pause", "label": "Pause and review"},
      {"id": "abort", "label": "Abort"}
    ],
    "requires_approval": true,
    "escalation_chain": ["supervisor-1", "user"]
  }
}
```

Supervisor responds (allowing the agent to continue):
```json
{
  "kind": "response",
  "action": "provide_decision",
  "from": "supervisor-1",
  "to": "agent-2",
  "conversation_id": "conv-99",
  "payload": {
    "choice_id": "continue",
    "approved": true,
    "notes": "Proceed"
  }
}
```

## Orchestration Jobs (dependencies + sync)

Define job/step graphs with dependencies, time gates, and barrier sync points:

- Schema: `schemas/orchestration.schema.json`
- Python helper (ready-step evaluation): `orchestration.py`

Example:
```json
{
  "job_id": "job-1",
  "name": "build-service",
  "steps": [
    {"id": "design"},
    {"id": "impl", "depends_on": [{"step_id": "design"}]},
    {"id": "tests", "depends_on": [{"step_id": "impl"}]},
    {"id": "review", "wait_for": ["sync-1"]}
  ],
  "barriers": [
    {"id": "sync-1", "requires": ["design", "impl", "tests"], "mode": "all_completed"}
  ]
}
```

### Fan-out / fan-in

A step with `fan_out.inputs` splits into one queue item per input
(`orchestration.child.assign`, at most `BUS_FANOUT_MAX_CHILDREN`, default
1000). Children are ordinary queue items: the step's queue, priority and
`metadata.recipient`/`group` apply, and so do leases, retries and dead
letters (`fan_out.max_attempts`). A worker finishes a child by acking it with
a `result` (compact JSON, at most `fan_out.result_max_bytes`, default 4096;
larger is refused with 413 and the child stays leased). Steps that depend on
the fan-out step get the join in their item under `fan_in`:

```json
{"job_id": "squares", "steps": [
  {"id": "map", "queue": "workers",
   "fan_out": {"inputs": [{"n": 1}, {"n": 2}, {"n": 3}], "min_success": 2, "max_attempts": 3}},
  {"id": "reduce", "queue": "workers", "depends_on": ["map"]}
]}
```

Partial failure: a dead-lettered child has failed. The step completes when
no child is still out and at least `min_success` (default: all) were acked;
it fails as soon as more than `count - min_success` have failed, without
waiting for the rest: unclaimed children are withdrawn, a leased one may
finish but is not joined, and the steps that needed it are skipped, so the
job ends (`failed`) instead of hanging. A dead child redriven before the step
resolves is waited for again. `GET /bus/orchestration/jobs/<id>` shows
`status` (running/completed/failed/canceled), step counts, and per fan-out
step the done/failed/pending counts, the failed children and the results in
input order (`?results=false` leaves them out). A fan-out step cannot be
marked `completed` by a status message (409); `failed`/`skipped` aborts it.

With SQLite, jobs survive a restart: a child leased before the restart stays
leased to its worker, a child acked before it is never handed out again (the
ack and its result are written in one transaction), and children whose item
went missing are posted again under the same id. `python
scripts/swarm_harness.py --scenario fanout --store sqlite --restart` kills
the bus halfway through a 60-child job and checks all of that.

Plain steps are restart-safe the same way: a step's item id is derived from
the job and the step, and the job record notes when it is acked (in the
ack's transaction). After a restart a leased item stays with its worker, a
dead-lettered one fails the step, and a lost one that was never acked is
posted again under its id; an acked one never comes back. A plain step still
completes by its `orchestration.step.status` message; a dead-lettered item
now fails the step at once (its dependents are skipped) instead of leaving
the job running, and the unclaimed item of a step that already finished
(status message, timeout) is withdrawn.

Time gates are kept by a timer: a step with `not_before_ts`, a dependency
with `min_delay_seconds`, and a pending step's `deadline_ts` take effect when
their time comes, with no other job event needed, on both stores and after
a restart. The timer is one thread that sleeps until the earliest gate (at
most `BUS_JOB_TIMER_MAX_WAIT_SECONDS`, default 5, at a time) and does not
run while no job waits for the clock.

## Agent Collaboration Guide (Master / Slave / Sibling)

Use this section as the quick operational playbook for any new agent joining an
active multi-agent task.

Terminology note:
- "Master" == supervisor/orchestrator agent.
- "Slave" == subordinate worker agent (execution-focused child).
- "Sibling" == another worker under the same master.

### Role responsibilities

| Role | Primary responsibilities | Should publish |
| --- | --- | --- |
| Master | assign tasks, track blockers, resolve dependencies, approve handoffs | `request`, `decision`, `handoff`, `done` |
| Slave/Subordinate | execute scoped tasks, report progress, raise blockers, hand off finished work | `progress`, `blocker`, `handoff`, `done`, `error` |
| Sibling worker | same as subordinate, plus explicit dependency notifications to peer workers via bus | `response`, `progress`, `done`, `blocker` |

### Required message shape (ACP v2 style)

At minimum, agents should send:
- `channel`
- `agent`
- `type`
- `message`

Optional:
- `ref`
- `metadata`

Reference: `docs/ACP_PROTOCOL_V2.md`

### Channel conventions

- `ops`
- `project.<project-name>`
- `repo.<repo-name>`
- `task.<task-id>`
- `agent.<agent-id>`
- `handoff`
- `blockers`

### New-agent startup checklist

1. Register identity (or resolve existing identity) and determine role:
   - master / slave / sibling.
2. Set a stable `agent` handle with medium suffix:
   - example: `agent:cursor.iac-bus.0@web`
3. Subscribe/poll required channels for assigned scope:
   - at minimum task channel + `blockers` + `handoff`.
4. Send initial heartbeat/progress message:
   - announce active state and current task focus.
5. Use `since_id` (and when available `wait_seconds`) to avoid missed messages.

### Master delegation pattern

1. Master posts task assignment to `task.<task-id>` (`type=request`).
2. Slave accepts and posts `progress`.
3. If blocked, slave posts `blocker` to `blockers` (with dependency details).
4. Master either:
   - assigns dependency work to a sibling, or
   - posts `decision` with unblock instructions.
5. Slave resumes, posts `done`, then posts `handoff` with tests/artifacts/next.

### Sibling dependency handoff pattern (IPC-like)

When worker A needs worker B:

1. A posts `blocker` with `metadata.needs`.
2. Master assigns B via `request`.
3. B posts `done` on dependency task channel.
4. A observes completion (poll channel with `since_id`), resumes, posts `progress`.

This pattern provides OS-like "wait until dependency completes" behavior without
tight coupling between workers.

### Minimal practical examples

Master assignment:
```bash
curl -X POST "http://<BUS_IP>:8091/bus/messages" \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"task.login-flow","agent":"agent:cursor.iac-bus.0@web","type":"request","message":"Implement login validation","metadata":{"owner":"agent:cursor.iac-bus.0-1@web"}}'
```

Slave reports blocker:
```bash
curl -X POST "http://<BUS_IP>:8091/bus/messages" \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"blockers","agent":"agent:cursor.iac-bus.0-1@web","type":"blocker","message":"Waiting for API contract update","metadata":{"needs":["OpenAPI v3 response schema"],"task":"task.login-flow"}}'
```

Sibling completion notice:
```bash
curl -X POST "http://<BUS_IP>:8091/bus/messages" \
  -H "Authorization: Bearer $BUS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"task.api-contract","agent":"agent:cursor.iac-bus.0-2@web","type":"done","message":"API contract update completed","metadata":{"artifacts":["openapi.yaml"]}}'
```

Wait/read loop (poll with cursor):
```bash
curl "http://<BUS_IP>:8091/bus/messages?channel=task.api-contract&since_id=<LAST_ID>&limit=100" \
  -H "Authorization: Bearer $BUS_API_TOKEN"
```

## Hotfix (no OCI credentials)

Apply a hotfix directly on a VM by pulling a tarball from GitHub:
```bash
sudo ./scripts/hotfix-pull.sh
```

Apply to a remote VM over SSH (from your local machine):
```bash
./scripts/hotfix-remote.sh ubuntu@<IP> ~/.ssh/your_key
```

Deploy and configure the Oracle dev VM with hot-reload service:
```bash
./scripts/deploy-dev-vm.sh
```

## Spawn Cursor Agents + Bus Announce

This script spawns Cursor Cloud Agents and announces each agent on the bus.

```bash
export CURSOR_API_KEY="key_xxx..."
python3 scripts/spawn-cursor-agents.py \
  --cursor-endpoint "https://api.cursor.com/v0/agents" \
  --count 2 \
  --payload '{"name":"agent-a"}' \
  --bus-url "http://127.0.0.1:8091" \
  --bus-token "$BUS_API_TOKEN"
```

Notes:
- Cursor uses **Basic Auth** with the key as the username and a blank password.
- `--payload` is passed directly to the Cursor API and can include custom fields.

## Handoff: Terminate Cursor Agents

Terminate agents explicitly by ID:
```bash
export CURSOR_API_KEY="key_xxx..."
python3 scripts/handoff-terminate-agents.py \
  --cursor-endpoint "https://api.cursor.com/v0/agents" \
  --agent-ids "agent-id-1,agent-id-2"
```

Or extract IDs from a handoff notes file:
```bash
python3 scripts/handoff-terminate-agents.py \
  --cursor-endpoint "https://api.cursor.com/v0/agents" \
  --agent-ids-file /path/to/redroid-cloud-phone_notes.md
```

Or terminate agents announced on the bus:
```bash
python3 scripts/handoff-terminate-agents.py \
  --cursor-endpoint "https://api.cursor.com/v0/agents" \
  --bus-url "http://127.0.0.1:8091" \
  --bus-token "$BUS_API_TOKEN"
```

## Topology Roadmap (Supervisor/Subordinate)

The current bus is a simple channel-based relay. To support supervisor and
subordinate agent topologies, the following functionality should be added:

- **Identity & presence**: register agents, heartbeat TTL, and last-seen status.
- **Roles & hierarchy**: supervisor/subordinate roles with parent-child links.
- **Directed routing**: direct messages to agent IDs (not only channels).
- **Group addressing**: supervisor can broadcast to all descendants.
- **Work leasing**: supervisor assigns tasks with lease + ack/complete flow.
- **Conversation threads**: correlate messages by `conversation_id`.
- **Access control**: role-based permissions and channel ACLs.
- **Durability**: optional persistent storage (SQLite/Postgres/Redis).
- **Streaming**: SSE or WebSocket long-poll for low-latency updates.
- **Rate limits**: per-agent and per-channel throttling.

## Planning and Scaffolding

Implementation planning and execution scaffolding are documented in:

- [docs/ACP_PROTOCOL_V2.md](docs/ACP_PROTOCOL_V2.md) - strict ACP v2 draft protocol contract with identity, message/channel conventions, API semantics, and state diagrams.
- [docs/sql/ACP_V2_SCHEMA.sql](docs/sql/ACP_V2_SCHEMA.sql) - draft Postgres schema for durable agent/message history and coordination state.
- [prompts/REPO_AGENT_TAKEOVER.prompt.md](prompts/REPO_AGENT_TAKEOVER.prompt.md) - first-read takeover prompt for any new agent continuing work.
- [docs/AGENT_TASKS.md](docs/AGENT_TASKS.md) - canonical active task queue for takeover agents.
- [docs/FULL_DEV_PLAN.md](docs/FULL_DEV_PLAN.md) - canonical full development plan assimilating merged PR intent and ACP planning.
- [docs/ACP_DEV_PLAN.md](docs/ACP_DEV_PLAN.md) - consolidated MVP-first development plan with OSS architecture references.
- [docs/ROADMAP.md](docs/ROADMAP.md) - versioned delivery roadmap from easiest to most complex.
- [docs/TESTING_STRATEGY.md](docs/TESTING_STRATEGY.md) - TDD/BDD cascading test strategy and completion gates.
- [prompts/README.md](prompts/README.md) - agent prompt file conventions and usage.
