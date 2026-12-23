# CI and CD on the hosted bus's VM (no GitHub Actions)

GitHub Actions runs are manual-only on this repository because the Actions
budget is spent. Instead, the VM that hosts the dev bus tests every commit
that matters and deploys `dev` to itself when it passes. `scripts/oci_ci.py`
does both, with the standard library only.

## What it tests

Every two minutes the poller runs `git ls-remote` on the public repository
and picks:

- the heads of `dev` and `master`;
- the merge ref (`refs/pull/N/merge`) of every **open** pull request whose
  head commit is the head of a branch of this repository.

Pull requests from forks are listed as "skipped" and never run: the runner
executes the code it tests, and only people who can push to the repository
should be able to put code on it.

For each commit not tested yet:

1. a checkout from a local mirror;
2. a venv keyed by `requirements.txt`, `requirements-dev.txt` and the `dev`
   extra in `pyproject.toml` (the three most recent are kept);
3. `pytest -q`;
4. the HTTP smoke (`scripts/bus_smoke.sh`) against a bus started from that
   commit on a free port.

A commit passes when both pass. Results land in `/var/lib/iac-bus-ci/public`,
which Caddy serves at **`/ci/`** on the bus's own host:

| Path | What |
| --- | --- |
| `/ci/` | the page: latest per ref, deploys, history |
| `/ci/results.json` | `latest` (per ref) and `history` (newest first, 200 kept) |
| `/ci/logs/<sha12>-<ref>.txt` | the full log of one run |
| `/ci/badge/<ref>.json` | a [shields.io endpoint](https://shields.io/badges/endpoint-badge) badge (`dev`, `master`, `pull-N`) |
| `/ci/deploys.json` | each deploy of `dev` to this bus, and each rollback |

Each finished result is also posted to the bus itself, on channel **`ci`**
(type `ci.result`; deploys are `ci.deploy`). An agent connected through MCP
can call `read_messages(channel="ci")` before it merges.

## What it deploys

Every minute, as root, the publisher checks: is the newest `dev` result a
pass, is it `dev`'s current head, and does the bus run something else? If so
it checks that commit out in `/opt/iac-bus`, installs `requirements.txt`,
sets `BUS_GIT_SHA` and `BUS_VERSION` in `/etc/iac-bus/iac-bus.env`, restarts
`iac-bus`, and waits up to 45 s for `/health` to report the new commit. If it
does not, the previous commit goes back, and that commit is never retried.
The bus keeps its SQLite store across the restart. After a good deploy the
publisher also picks up a changed `scripts/oci_ci.py`.

`master` is tested, never deployed: the production VM (`iac-bus-6c58`) is
out of reach of this runner.

## Isolation

| | Poller (`iac-bus-ci.service`) | Publisher (`iac-bus-ci-publish.timer`) |
| --- | --- | --- |
| User | `ci` (system user, no shell) | root |
| Secrets | none; `/etc/iac-bus` and `/var/lib/iac-bus` are inaccessible to it | reads the bus token from `/etc/iac-bus/iac-bus.env` |
| Limits | `Nice=15`, `CPUWeight=20`, `MemoryMax=3G`, `ProtectSystem=strict`, private `/tmp` | oneshot |
| Runs | code from same-repo commits | `oci_ci.py` only, from the last deployed commit |

The bus gets the CPU first; a test run takes longer while agents are busy.

## Setting it up

The launcher does it all through the OCI API (no SSH):

```bash
pip install oci cryptography
python scripts/oci_launch_bus_vm.py --branch dev --name iac-bus-dev-ci \
    --https --ci --reserved-ip iac-bus-dev \
    --ref-instance <an existing bus VM's OCID> --nsg-id <NSG that opens 80/443>
```

`--reserved-ip iac-bus-dev` attaches the reserved public IP with that name
(created on first use, moved to each new VM), so the host name, the badges
and every agent's `BUS_URL` stay the same across relaunches. Oracle lists no
charge for reserved public IPs.

## Run it locally

```bash
python scripts/oci_ci.py poll --once --work /tmp/iac-bus-ci --branches dev
open /tmp/iac-bus-ci/public/index.html    # or read results.json
```

## Limits

- It is not a GitHub check: nothing blocks a merge on it. Read the page or
  the `ci` channel before merging.
- One commit at a time, on one OCPU.
- A merge ref is tested once per merge-commit SHA; when the base moves,
  GitHub recomputes it and the poller tests it again.
