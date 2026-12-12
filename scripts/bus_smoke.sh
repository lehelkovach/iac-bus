#!/usr/bin/env bash
# Local M0 smoke against a running iac-bus instance.
set -euo pipefail

BUS_PORT="${BUS_PORT:-8101}"
BUS_API_TOKEN="${BUS_API_TOKEN:-devtoken}"
BUS_URL="${BUS_URL:-http://127.0.0.1:${BUS_PORT}}"
CHANNEL="smoke-$(date +%s)-$$"
AUTH_HEADER="Authorization: Bearer ${BUS_API_TOKEN}"

pass=0
fail=0

ok() {
  echo "PASS: $*"
  pass=$((pass + 1))
}

bad() {
  echo "FAIL: $*"
  fail=$((fail + 1))
}

json_get() {
  # usage: json_get <python-expr-using-d>
  python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"
}

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing required command: $1" >&2
    exit 1
  fi
}

need_cmd curl
need_cmd python3

echo "Smoke target: ${BUS_URL}"

# 1) health (no auth) — richer ops fields
health="$(curl -fsS "${BUS_URL}/health" || true)"
status="$(printf '%s' "${health}" | json_get 'd.get("status","")' || true)"
uptime="$(printf '%s' "${health}" | json_get 'd.get("uptime_seconds","")' || true)"
retained="$(printf '%s' "${health}" | json_get 'd.get("messages_retained","")' || true)"
pending="$(printf '%s' "${health}" | json_get 'd.get("queue_pending_count","")' || true)"
leased="$(printf '%s' "${health}" | json_get 'd.get("queue_leased_count","")' || true)"
jobs="$(printf '%s' "${health}" | json_get 'd.get("jobs_active","")' || true)"
if [[ "${status}" == "ok" && -n "${uptime}" && -n "${retained}" && -n "${pending}" && -n "${leased}" && -n "${jobs}" ]]; then
  ok "GET /health (ops fields present)"
else
  bad "GET /health (got: ${health:-<empty>})"
fi

# 1b) metrics endpoint
metrics_code="$(curl -sS -o /tmp/iac-bus-metrics.json -w '%{http_code}' "${BUS_URL}/metrics" || true)"
if [[ "${metrics_code}" == "200" ]]; then
  ok "GET /metrics -> 200"
else
  bad "GET /metrics expected 200 got ${metrics_code}"
fi

# 2) post without token must 401 when token configured
code="$(curl -sS -o /dev/null -w '%{http_code}' \
  -X POST "${BUS_URL}/bus/messages" \
  -H 'Content-Type: application/json' \
  -d "{\"channel\":\"${CHANNEL}\",\"sender\":\"smoke\",\"message\":\"no-auth\"}")"
if [[ "${code}" == "401" ]]; then
  ok "POST /bus/messages without token -> 401"
else
  bad "POST /bus/messages without token expected 401 got ${code}"
fi

# 3) post with token
post_body="$(curl -fsS \
  -X POST "${BUS_URL}/bus/messages" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d "{\"channel\":\"${CHANNEL}\",\"sender\":\"smoke\",\"message\":\"hello-m0\"}")"
msg_id="$(printf '%s' "${post_body}" | json_get 'd["message"]["id"]')"
if [[ -n "${msg_id}" ]]; then
  ok "POST /bus/messages with token (id=${msg_id})"
else
  bad "POST /bus/messages with token"
fi

# 4) poll by channel
poll_body="$(curl -fsS \
  "${BUS_URL}/bus/messages?channel=${CHANNEL}" \
  -H "${AUTH_HEADER}")"
count="$(printf '%s' "${poll_body}" | json_get 'len(d.get("messages",[]))')"
if [[ "${count}" -ge 1 ]]; then
  ok "GET /bus/messages?channel=... (${count} msg)"
else
  bad "GET /bus/messages?channel=... expected >=1 got ${count}"
fi

# 5) since_id excludes the posted message
since_body="$(curl -fsS \
  "${BUS_URL}/bus/messages?channel=${CHANNEL}&since_id=${msg_id}" \
  -H "${AUTH_HEADER}")"
since_count="$(printf '%s' "${since_body}" | json_get 'len(d.get("messages",[]))')"
if [[ "${since_count}" == "0" ]]; then
  ok "GET /bus/messages?since_id=... empty"
else
  bad "GET /bus/messages?since_id=... expected 0 got ${since_count}"
fi

# 6) claim empty queue -> 204
claim_code="$(curl -sS -o /dev/null -w '%{http_code}' \
  -X POST "${BUS_URL}/bus/queues/claim" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d '{"queue":"smoke-empty","worker":"smoke","lease_seconds":30}')"
if [[ "${claim_code}" == "204" ]]; then
  ok "POST /bus/queues/claim empty -> 204"
else
  bad "POST /bus/queues/claim empty expected 204 got ${claim_code}"
fi

# 7) wait_seconds timeout returns empty within a bound
wait_channel="smoke-wait-${CHANNEL}"
wait_timing="$(
  WAIT_CHANNEL="${wait_channel}" BUS_URL="${BUS_URL}" BUS_API_TOKEN="${BUS_API_TOKEN}" python3 - <<'PY'
import json, time, urllib.request, os
url = os.environ["BUS_URL"] + "/bus/messages?channel=" + os.environ["WAIT_CHANNEL"] + "&wait_seconds=1"
req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["BUS_API_TOKEN"]})
started = time.time()
with urllib.request.urlopen(req, timeout=5) as resp:
    body = json.load(resp)
elapsed = time.time() - started
print(json.dumps({"count": len(body.get("messages", [])), "elapsed": round(elapsed, 3)}))
PY
)"
wait_count="$(printf '%s' "${wait_timing}" | json_get 'd.get("count")')"
wait_elapsed="$(printf '%s' "${wait_timing}" | json_get 'd.get("elapsed")')"
if python3 -c "import sys; c=int('${wait_count}'); e=float('${wait_elapsed}'); sys.exit(0 if c==0 and 0.8<=e<=3.0 else 1)"; then
  ok "GET /bus/messages?wait_seconds=1 timeout empty (${wait_elapsed}s)"
else
  bad "wait_seconds timeout expected empty in 0.8-3s got count=${wait_count} elapsed=${wait_elapsed}"
fi

# 8) orchestration happy path: job -> claim assignment -> step.status -> next assignment
ORCH_JOB="smoke-orch-$$"
orch_post="$(curl -fsS \
  -X POST "${BUS_URL}/bus/messages" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d "{\"type\":\"orchestration.job\",\"sender\":\"smoke\",\"message\":{\"job\":{\"job_id\":\"${ORCH_JOB}\",\"steps\":[{\"id\":\"design\",\"queue\":\"smoke-orch\"},{\"id\":\"impl\",\"queue\":\"smoke-orch\",\"depends_on\":[{\"step_id\":\"design\"}]}]}}}")"
orch_ok="$(printf '%s' "${orch_post}" | json_get 'd.get("success")')"
claim_body="$(curl -fsS \
  -X POST "${BUS_URL}/bus/queues/claim" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d '{"queue":"smoke-orch","worker":"smoke-worker","lease_seconds":30}')"
claim_step="$(printf '%s' "${claim_body}" | json_get 'd.get("message",{}).get("message",{}).get("step",{}).get("id","")')"
claim_msg_id="$(printf '%s' "${claim_body}" | json_get 'd.get("message",{}).get("id","")')"
claim_lease="$(printf '%s' "${claim_body}" | json_get 'd.get("message",{}).get("lease_id","")')"

status_post="$(curl -fsS \
  -X POST "${BUS_URL}/bus/messages" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d "{\"type\":\"orchestration.step.status\",\"sender\":\"smoke-worker\",\"message\":{\"job_id\":\"${ORCH_JOB}\",\"step_id\":\"design\",\"status\":\"completed\"}}")"
status_ok="$(printf '%s' "${status_post}" | json_get 'd.get("success")')"

# Ack the first assignment so the next claim can pick up impl
curl -fsS \
  -X POST "${BUS_URL}/bus/queues/ack" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d "{\"queue\":\"smoke-orch\",\"worker\":\"smoke-worker\",\"message_id\":\"${claim_msg_id}\",\"lease_id\":\"${claim_lease}\"}" >/dev/null

next_claim="$(curl -fsS \
  -X POST "${BUS_URL}/bus/queues/claim" \
  -H "${AUTH_HEADER}" \
  -H 'Content-Type: application/json' \
  -d '{"queue":"smoke-orch","worker":"smoke-worker","lease_seconds":30}')"
next_step="$(printf '%s' "${next_claim}" | json_get 'd.get("message",{}).get("message",{}).get("step",{}).get("id","")')"
next_msg_id="$(printf '%s' "${next_claim}" | json_get 'd.get("message",{}).get("id","")')"
next_lease="$(printf '%s' "${next_claim}" | json_get 'd.get("message",{}).get("lease_id","")')"
# Leave nothing queued behind on a shared bus.
curl -fsS -X POST "${BUS_URL}/bus/queues/ack" -H "${AUTH_HEADER}" -H 'Content-Type: application/json' \
  -d "{\"queue\":\"smoke-orch\",\"worker\":\"smoke-worker\",\"message_id\":\"${next_msg_id}\",\"lease_id\":\"${next_lease}\"}" >/dev/null || true

if [[ "${orch_ok}" == "True" && "${claim_step}" == "design" && "${status_ok}" == "True" && "${next_step}" == "impl" ]]; then
  ok "orchestration job -> claim -> status -> next assignment"
else
  bad "orchestration happy path (orch_ok=${orch_ok} claim=${claim_step} status_ok=${status_ok} next=${next_step})"
fi

# 9) path locks: conflict, fencing check, release, hand-over
LOCK_REPO="${CHANNEL}"
lock_post() {
  # usage: lock_post <path> <json>; prints "<http_code> <body>"
  curl -sS -w '\n%{http_code}' -X POST "${BUS_URL}$1" \
    -H "${AUTH_HEADER}" -H 'Content-Type: application/json' -d "$2"
}
lock_code() { printf '%s' "$1" | tail -n1; }
lock_body() { printf '%s' "$1" | sed '$d'; }

noauth_code="$(curl -sS -o /dev/null -w '%{http_code}' -X POST "${BUS_URL}/bus/locks/acquire" \
  -H 'Content-Type: application/json' -d '{"resource":"src/app.py","agent":"smoke-a"}')"
if [[ "${noauth_code}" == "401" ]]; then
  ok "POST /bus/locks/acquire without token -> 401"
else
  bad "POST /bus/locks/acquire without token expected 401 got ${noauth_code}"
fi

res_a="$(lock_post /bus/locks/acquire "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"src/app.py\",\"agent\":\"smoke-a\",\"ttl_seconds\":30,\"reason\":\"smoke\"}")"
lock_a_id="$(lock_body "${res_a}" | json_get 'd.get("lock_id","")')"
token_a="$(lock_body "${res_a}" | json_get 'd.get("fencing_token","")')"
if [[ "$(lock_code "${res_a}")" == "200" && -n "${lock_a_id}" ]]; then
  ok "POST /bus/locks/acquire -> 200 (fencing_token=${token_a})"
else
  bad "POST /bus/locks/acquire expected 200 got $(lock_code "${res_a}")"
fi

res_b="$(lock_post /bus/locks/acquire "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"src\",\"agent\":\"smoke-b\",\"ttl_seconds\":30}")"
held_by="$(lock_body "${res_b}" | json_get 'd.get("held_by","")')"
if [[ "$(lock_code "${res_b}")" == "409" && "${held_by}" == "smoke-a" ]]; then
  ok "overlapping acquire by another agent -> 409 held_by=smoke-a"
else
  bad "overlapping acquire expected 409 held_by=smoke-a got $(lock_code "${res_b}") ${held_by}"
fi

res_v="$(lock_post /bus/locks/validate "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"src/app.py\",\"fencing_token\":${token_a:-0}}")"
if [[ "$(lock_code "${res_v}")" == "200" ]]; then
  ok "POST /bus/locks/validate live token -> 200"
else
  bad "POST /bus/locks/validate expected 200 got $(lock_code "${res_v}")"
fi

res_r="$(lock_post /bus/locks/release "{\"lock_id\":\"${lock_a_id}\",\"agent\":\"smoke-a\"}")"
res_v2="$(lock_post /bus/locks/validate "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"src/app.py\",\"fencing_token\":${token_a:-0}}")"
res_b2="$(lock_post /bus/locks/acquire "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"src\",\"agent\":\"smoke-b\",\"ttl_seconds\":30}")"
lock_b_id="$(lock_body "${res_b2}" | json_get 'd.get("lock_id","")')"
token_b="$(lock_body "${res_b2}" | json_get 'd.get("fencing_token",0)')"
if [[ "$(lock_code "${res_r}")" == "200" && "$(lock_code "${res_v2}")" == "409" \
      && "$(lock_code "${res_b2}")" == "200" && "${token_b}" -gt "${token_a:-0}" ]]; then
  ok "release -> stale token rejected -> next agent acquires with higher token"
else
  bad "lock hand-over (release=$(lock_code "${res_r}") stale=$(lock_code "${res_v2}") b=$(lock_code "${res_b2}") tokens=${token_a}/${token_b})"
fi
lock_post /bus/locks/release "{\"lock_id\":\"${lock_b_id}\",\"agent\":\"smoke-b\"}" >/dev/null

remaining="$(curl -fsS "${BUS_URL}/bus/locks?repo=${LOCK_REPO}" -H "${AUTH_HEADER}" | json_get 'd.get("count")')"
if [[ "${remaining}" == "0" ]]; then
  ok "GET /bus/locks?repo=... empty after releases"
else
  bad "GET /bus/locks?repo=... expected 0 got ${remaining}"
fi

# 10) run tokens: the bus derives the caller from its token
res_reg="$(lock_post /agents/register '{"handle":"smoke-run","role":"smoke","medium":"automation","run_ttl_seconds":120}')"
run_token="$(lock_body "${res_reg}" | json_get 'd.get("run_token","")')"
run_actor="$(lock_body "${res_reg}" | json_get 'd.get("actor","")')"
if [[ "$(lock_code "${res_reg}")" == "201" && "${run_token}" == iacrun_* && "${run_actor}" == smoke-run#* ]]; then
  ok "POST /agents/register -> 201 run token (actor=${run_actor})"
else
  bad "POST /agents/register expected 201 with run token got $(lock_code "${res_reg}")"
fi
RUN_AUTH="Authorization: Bearer ${run_token}"
res_spoof="$(curl -sS -w '\n%{http_code}' -X POST "${BUS_URL}/bus/locks/acquire" -H "${RUN_AUTH}" \
  -H 'Content-Type: application/json' -d "{\"repo\":\"${LOCK_REPO}\",\"resource\":\"run/x.py\",\"agent\":\"someone-else\"}")"
spoof_agent="$(lock_body "${res_spoof}" | json_get 'd.get("agent","")')"
if [[ "$(lock_code "${res_spoof}")" == "200" && "${spoof_agent}" == "${run_actor}" ]]; then
  ok "run token caller claiming another name is recorded as itself"
else
  bad "derived identity expected agent=${run_actor} got $(lock_code "${res_spoof}") ${spoof_agent}"
fi
res_end="$(curl -sS -w '\n%{http_code}' -X POST "${BUS_URL}/agents/runs/end" -H "${RUN_AUTH}" -H 'Content-Type: application/json' -d '{}')"
ended_locks="$(lock_body "${res_end}" | json_get '",".join(d.get("locks_released",[]))')"
after_code="$(curl -sS -o /dev/null -w '%{http_code}' "${BUS_URL}/bus/locks" -H "${RUN_AUTH}")"
if [[ "$(lock_code "${res_end}")" == "200" && "${ended_locks}" == "run/x.py" && "${after_code}" == "401" ]]; then
  ok "ending a run releases its locks and revokes its token"
else
  bad "run end (code=$(lock_code "${res_end}") released=${ended_locks} after=${after_code})"
fi

# 11) A2A: public Agent Card, then a task through SendMessage -> worker ack -> GetTask
card_name="$(curl -fsS "${BUS_URL}/.well-known/agent-card.json" | json_get 'd.get("supportedInterfaces",[{}])[0].get("protocolBinding","")')"
if [[ "${card_name}" == "JSONRPC" ]]; then
  ok "GET /.well-known/agent-card.json (public, JSONRPC 1.0)"
else
  bad "agent card expected JSONRPC interface got '${card_name}'"
fi
A2A_QUEUE="smoke-a2a-$$"
a2a_token="$(lock_body "$(lock_post /agents/register '{"handle":"smoke-a2a-client","medium":"api"}')" | json_get 'd.get("run_token","")')"
a2a_call() {
  curl -sS -X POST "${BUS_URL}/a2a" -H "Authorization: Bearer ${a2a_token}" -H 'A2A-Version: 1.0' \
    -H 'Content-Type: application/json' -d "$1"
}
task_id="$(a2a_call "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"SendMessage\",\"params\":{\"message\":{\"messageId\":\"smoke-$$\",\"role\":\"ROLE_USER\",\"parts\":[{\"text\":\"smoke task\"}]},\"configuration\":{\"returnImmediately\":true},\"metadata\":{\"queue\":\"${A2A_QUEUE}\"}}}" \
  | json_get 'd.get("result",{}).get("task",{}).get("id","")')"
a2a_item="$(lock_body "$(lock_post /bus/queues/claim "{\"queue\":\"${A2A_QUEUE}\",\"worker\":\"smoke-worker\",\"lease_seconds\":30}")")"
a2a_msg_id="$(printf '%s' "${a2a_item}" | json_get 'd.get("message",{}).get("id","")')"
a2a_lease="$(printf '%s' "${a2a_item}" | json_get 'd.get("message",{}).get("lease_id","")')"
lock_post /bus/queues/ack "{\"queue\":\"${A2A_QUEUE}\",\"message_id\":\"${a2a_msg_id}\",\"worker\":\"smoke-worker\",\"lease_id\":\"${a2a_lease}\",\"result\":\"smoke done\"}" >/dev/null
a2a_state="$(a2a_call "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"GetTask\",\"params\":{\"id\":\"${task_id}\"}}" \
  | json_get 'd.get("result",{}).get("status",{}).get("state","")')"
if [[ -n "${task_id}" && "${a2a_state}" == "TASK_STATE_COMPLETED" ]]; then
  ok "A2A SendMessage -> worker ack -> GetTask COMPLETED"
else
  bad "A2A round trip (task=${task_id:-none} state=${a2a_state:-none})"
fi

# 12) directed routing: an item for one group reaches a member only
ROUTE_QUEUE="smoke-route-$$"
ROUTE_GROUP="smoke-group-$$"
run_auth() {
  printf 'Authorization: Bearer %s' "$(lock_body "$(lock_post /agents/register "$1")" | json_get 'd.get("run_token","")')"
}
OUTSIDER_AUTH="$(run_auth '{"handle":"smoke-outsider","run_ttl_seconds":120}')"
MEMBER_AUTH="$(run_auth "{\"handle\":\"smoke-member\",\"run_ttl_seconds\":120,\"groups\":[\"${ROUTE_GROUP}\"]}")"
route_post="$(lock_body "$(lock_post /bus/messages "{\"channel\":\"${CHANNEL}\",\"queue\":\"${ROUTE_QUEUE}\",\"group\":\"${ROUTE_GROUP}\",\"message\":\"for the group\"}")")"
route_id="$(printf '%s' "${route_post}" | json_get 'd.get("message",{}).get("id","")')"
route_flag="$(printf '%s' "${route_post}" | json_get 'd.get("routable")')"
route_claim() {
  curl -sS -o /dev/null -w '%{http_code}' -X POST "${BUS_URL}/bus/queues/claim" -H "$1" \
    -H 'Content-Type: application/json' -d "{\"queue\":\"${ROUTE_QUEUE}\",\"lease_seconds\":30}"
}
outsider_code="$(route_claim "${OUTSIDER_AUTH}")"
member_item="$(curl -sS -X POST "${BUS_URL}/bus/queues/claim" -H "${MEMBER_AUTH}" -H 'Content-Type: application/json' \
  -d "{\"queue\":\"${ROUTE_QUEUE}\",\"lease_seconds\":30}")"
member_got="$(printf '%s' "${member_item}" | json_get 'd.get("message",{}).get("id","")')"
member_lease="$(printf '%s' "${member_item}" | json_get 'd.get("message",{}).get("lease_id","")')"
curl -sS -o /dev/null -X POST "${BUS_URL}/bus/queues/ack" -H "${MEMBER_AUTH}" -H 'Content-Type: application/json' \
  -d "{\"queue\":\"${ROUTE_QUEUE}\",\"message_id\":\"${member_got}\",\"lease_id\":\"${member_lease}\"}"
for auth in "${OUTSIDER_AUTH}" "${MEMBER_AUTH}"; do
  curl -sS -o /dev/null -X POST "${BUS_URL}/agents/runs/end" -H "${auth}" -H 'Content-Type: application/json' -d '{}'
done
if [[ "${route_flag}" == "True" && "${outsider_code}" == "204" && -n "${route_id}" && "${member_got}" == "${route_id}" ]]; then
  ok "group-addressed item: outsider gets nothing (204), member claims it"
else
  bad "directed routing (routable=${route_flag} outsider=${outsider_code} member_got=${member_got:-none} want=${route_id:-none})"
fi

# 13) claim long-poll: a waiting claim is handed an item posted while it waits
LP_QUEUE="smoke-longpoll-$$"
lp_result="$(
  LP_QUEUE="${LP_QUEUE}" LP_CHANNEL="${CHANNEL}" BUS_URL="${BUS_URL}" BUS_API_TOKEN="${BUS_API_TOKEN}" python3 - <<'PY'
import json, os, threading, time, urllib.request
base, token, queue = os.environ["BUS_URL"], os.environ["BUS_API_TOKEN"], os.environ["LP_QUEUE"]
def post(path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, (json.load(resp) if resp.status != 204 else None)
out = {}
def waiter():
    started = time.time()
    status, body = post("/bus/queues/claim", {"queue": queue, "worker": "smoke-waiter", "lease_seconds": 30,
                                              "wait_seconds": 10})
    out.update(status=status, elapsed=round(time.time() - started, 3),
               got=(body or {}).get("message", {}).get("message"))
t = threading.Thread(target=waiter)
t.start()
time.sleep(0.5)
post("/bus/messages", {"channel": os.environ["LP_CHANNEL"], "queue": queue, "message": "late plain"})
t.join(15)
# priority: an urgent item posted after a plain one is claimed first
post("/bus/messages", {"channel": os.environ["LP_CHANNEL"], "queue": queue, "message": "plain"})
post("/bus/messages", {"channel": os.environ["LP_CHANNEL"], "queue": queue, "message": "urgent", "priority": 9})
order = []
for _ in range(2):
    status, body = post("/bus/queues/claim", {"queue": queue, "worker": "smoke-prio", "lease_seconds": 30})
    msg = body["message"]
    order.append(msg["message"])
    post("/bus/queues/ack", {"queue": queue, "message_id": msg["id"], "worker": "smoke-prio", "lease_id": msg["lease_id"]})
out["order"] = order
print(json.dumps(out))
PY
)"
lp_ok="$(printf '%s' "${lp_result}" | json_get 'd.get("status")==200 and d.get("got")=="late plain" and 0.3<=d.get("elapsed",0)<5')"
if [[ "${lp_ok}" == "True" ]]; then
  ok "POST /bus/queues/claim wait_seconds=10 handed an item posted while waiting"
else
  bad "claim long-poll (${lp_result})"
fi
prio_order="$(printf '%s' "${lp_result}" | json_get '",".join(d.get("order",[]))')"
if [[ "${prio_order}" == "urgent,plain" ]]; then
  ok "priority 9 item claimed before an older priority 0 item"
else
  bad "priority order expected urgent,plain got ${prio_order}"
fi

# 14) fan-out / fan-in: a job splits into 3 children; acks with results join
#     into the next step's item, in input order
FO_QUEUE="smoke-fanout-$$"
fo_result="$(
  FO_QUEUE="${FO_QUEUE}" FO_JOB="smoke-fanout-$$" BUS_URL="${BUS_URL}" BUS_API_TOKEN="${BUS_API_TOKEN}" python3 - <<'PY'
import json, os, urllib.request
base, token, queue, job_id = os.environ["BUS_URL"], os.environ["BUS_API_TOKEN"], os.environ["FO_QUEUE"], os.environ["FO_JOB"]
def call(path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, (json.load(resp) if resp.status != 204 else None)
job = {"job_id": job_id, "steps": [
    {"id": "map", "queue": queue, "fan_out": {"inputs": [{"n": 1}, {"n": 2}, {"n": 3}]}},
    {"id": "reduce", "queue": queue, "depends_on": ["map"]}]}
call("/bus/messages", {"type": "orchestration.job", "sender": "smoke", "message": {"job": job}})
out = {"children": 0}
for _ in range(4):
    status, body = call("/bus/queues/claim", {"queue": queue, "worker": "smoke-fanout", "lease_seconds": 30})
    if status != 200:
        break
    item = body["message"]
    ack = {"queue": queue, "message_id": item["id"], "worker": "smoke-fanout", "lease_id": item["lease_id"]}
    if item["type"] == "orchestration.child.assign":
        out["children"] += 1
        ack["result"] = item["message"]["input"]["n"] * 10
    else:
        out["fan_in"] = item["message"].get("fan_in", {}).get("map", {}).get("results")
    call("/bus/queues/ack", ack)
call("/bus/messages", {"type": "orchestration.step.status", "sender": "smoke",
                       "message": {"job_id": job_id, "step_id": "reduce", "status": "completed"}})
out["status"] = call("/bus/orchestration/jobs/" + job_id)[1].get("status")
print(json.dumps(out))
PY
)"
fo_ok="$(printf '%s' "${fo_result}" | json_get 'd.get("children")==3 and d.get("fan_in")==[10,20,30] and d.get("status")=="completed"')"
if [[ "${fo_ok}" == "True" ]]; then
  ok "fan-out job: 3 children acked with results, joined in order into the next step"
else
  bad "fan-out job (${fo_result})"
fi

# 15) time gate: a step with not_before_ts 1 s ahead is dispatched by the
#     bus's timer with no other job event; a long-poll claim gets it on time
TG_QUEUE="smoke-gate-$$"
tg_result="$(
  TG_QUEUE="${TG_QUEUE}" TG_JOB="smoke-gate-$$" BUS_URL="${BUS_URL}" BUS_API_TOKEN="${BUS_API_TOKEN}" python3 - <<'PY'
import json, os, time, urllib.request
base, token, queue, job_id = os.environ["BUS_URL"], os.environ["BUS_API_TOKEN"], os.environ["TG_QUEUE"], os.environ["TG_JOB"]
def call(path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, (json.load(resp) if resp.status != 204 else None)
gate = time.time() + 1.0
call("/bus/messages", {"type": "orchestration.job", "sender": "smoke", "message": {"job": {
    "job_id": job_id, "steps": [{"id": "later", "queue": queue, "not_before_ts": gate}]}}})
out = {"early": call("/bus/queues/claim", {"queue": queue, "worker": "smoke-gate", "lease_seconds": 30})[0]}
status, body = call("/bus/queues/claim", {"queue": queue, "worker": "smoke-gate", "lease_seconds": 30,
                                          "wait_seconds": 5})
if status == 200:
    item = body["message"]
    out["step"] = item["message"]["step"]["id"]
    out["lag"] = round(item["ts"] - gate, 3)
    call("/bus/queues/ack", {"queue": queue, "message_id": item["id"], "worker": "smoke-gate",
                             "lease_id": item["lease_id"]})
print(json.dumps(out))
PY
)"
tg_ok="$(printf '%s' "${tg_result}" | json_get 'd.get("early")==204 and d.get("step")=="later" and 0 <= d.get("lag", -1) < 1.0')"
if [[ "${tg_ok}" == "True" ]]; then
  ok "time-gated step: not handed out early, dispatched by the timer on time"
else
  bad "time-gated step (${tg_result})"
fi

echo
echo "Smoke summary: ${pass} passed, ${fail} failed"
if [[ "${fail}" -ne 0 ]]; then
  exit 1
fi
