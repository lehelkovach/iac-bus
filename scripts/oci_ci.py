#!/usr/bin/env python3
"""CI and CD for iac-bus on the bus's own OCI VM, without GitHub Actions.

Two roles, run as two users on the VM (see systemd/iac-bus-ci*.service):

  poll     (user ci, unprivileged) Every --interval seconds, `git ls-remote`
           the public repository and pick the commits to test: the heads of
           dev and master, and the merge ref of every open pull request whose
           head is a branch of this repository. Pull requests from forks are
           recorded as "skipped", never run. Each commit not tested yet gets a
           fresh checkout, a cached venv, pytest, and the HTTP smoke against a
           bus started from that commit. Results, logs and shields.io badges
           go to <work>/public, which Caddy serves at /ci/.

  publish  (root, every minute) Post each finished result to the bus channel
           `ci` (type ci.result). When the newest dev result passed and is
           dev's current head and the bus runs something else, deploy it:
           checkout, pip install, update BUS_GIT_SHA, restart, wait for
           /health to report the new sha, and roll back if it does not.

Stdlib only; Python 3.9+. The poller holds no secrets: the bus token stays in
/etc/iac-bus (root only), read by `publish`.

  python3 scripts/oci_ci.py poll --work /var/lib/iac-bus-ci --repo https://github.com/lehelkovach/iac-bus.git
  python3 scripts/oci_ci.py publish --work /var/lib/iac-bus-ci
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

REPO_URL = "https://github.com/lehelkovach/iac-bus.git"
HISTORY_MAX = 200
FINISHED = ("passed", "failed", "error", "skipped")


# --------------------------------------------------------------------------- targets


def parse_ls_remote(text: str) -> Dict[str, str]:
    refs = {}
    for line in text.splitlines():
        parts = line.strip().split("\t")
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            refs[parts[1]] = parts[0]
    return refs


def select_targets(refs: Dict[str, str], branches: Sequence[str] = ("dev", "master")) -> List[dict]:
    """Branch heads first, in the given order, then open pull requests, newest first.

    An open pull request has refs/pull/N/merge. It is ours to run when its head
    commit is the head of a branch of this repository; otherwise it came from a
    fork and is only recorded.
    """
    targets = []
    for branch in branches:
        sha = refs.get(f"refs/heads/{branch}")
        if sha:
            targets.append({"ref": branch, "kind": "branch", "sha": sha, "head_sha": sha, "pr": None})
    branch_heads = {sha for ref, sha in refs.items() if ref.startswith("refs/heads/")}
    prs = []
    for ref, merge_sha in refs.items():
        m = re.fullmatch(r"refs/pull/(\d+)/merge", ref)
        if not m:
            continue
        number = int(m.group(1))
        head = refs.get(f"refs/pull/{number}/head", "")
        kind = "pr" if head in branch_heads else "pr-fork"
        prs.append({"ref": f"pull/{number}", "kind": kind, "sha": merge_sha, "head_sha": head, "pr": number})
    prs.sort(key=lambda t: t["pr"], reverse=True)
    return targets + prs


def slug(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", ref).strip("-") or "ref"


# --------------------------------------------------------------------------- results


INDEX_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>iac-bus CI on OCI</title>
<style>
 body{margin:0;padding:16px;font:14px/1.45 system-ui,sans-serif}
 table{border-collapse:collapse;width:100%} th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #ddd;vertical-align:top}
 th{color:#666} .passed{color:#1b7f3b} .failed,.error{color:#b3261e} .running{color:#b26a00} .skipped{color:#666}
 code{font-size:12px} h2{font-size:15px;margin-top:20px}
</style></head><body>
<h1 style="font-size:18px">iac-bus CI on OCI</h1>
<p>Every commit at the head of <code>dev</code> and <code>master</code>, and every open pull request from a branch of
<a href="https://github.com/lehelkovach/iac-bus">the repository</a>, gets pytest and the HTTP smoke on this VM.
Pull requests from forks are listed, not run. Raw data: <a href="results.json">results.json</a>,
<a href="deploys.json">deploys.json</a>. Results are also posted on the bus channel <code>ci</code>.</p>
<h2>Latest</h2><table><thead><tr><th>ref</th><th>commit</th><th>status</th><th>pytest</th><th>smoke</th><th>time</th><th>finished</th><th>log</th></tr></thead><tbody id="latest"></tbody></table>
<h2>Deploys of dev to this bus</h2><table><thead><tr><th>when</th><th>commit</th><th>result</th><th>detail</th></tr></thead><tbody id="deploys"></tbody></table>
<h2>History</h2><table><thead><tr><th>ref</th><th>commit</th><th>status</th><th>pytest</th><th>smoke</th><th>time</th><th>finished</th><th>log</th></tr></thead><tbody id="history"></tbody></table>
<script>
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const when = t => t ? new Date(t * 1000).toISOString().replace("T", " ").slice(0, 19) + "Z" : "";
const commit = r => `<a href="https://github.com/lehelkovach/iac-bus/commit/${esc(r.head_sha || r.sha)}"><code>${esc((r.head_sha || r.sha || "").slice(0, 7))}</code></a>` + (r.pr ? ` <a href="https://github.com/lehelkovach/iac-bus/pull/${r.pr}">#${r.pr}</a>` : "");
const row = r => `<tr><td>${esc(r.ref)}</td><td>${commit(r)}</td><td class="${esc(r.status)}">${esc(r.status)}${r.detail ? " <span style='color:#666'>(" + esc(r.detail) + ")</span>" : ""}</td><td>${esc(r.pytest)}</td><td>${esc(r.smoke)}</td><td>${r.seconds != null ? esc(Math.round(r.seconds)) + " s" : ""}</td><td>${when(r.finished_at)}</td><td>${r.log ? `<a href="${esc(r.log)}">log</a>` : ""}</td></tr>`;
fetch("results.json", {cache: "no-store"}).then(r => r.json()).then(d => {
  document.getElementById("latest").innerHTML = Object.values(d.latest || {}).map(row).join("");
  document.getElementById("history").innerHTML = (d.history || []).map(row).join("");
});
fetch("deploys.json", {cache: "no-store"}).then(r => r.ok ? r.json() : []).then(list => {
  document.getElementById("deploys").innerHTML = list.map(x => `<tr><td>${when(x.at)}</td><td><code>${esc((x.sha || "").slice(0, 7))}</code></td><td class="${x.ok ? "passed" : "failed"}">${x.ok ? "deployed" : "rolled back"}</td><td>${esc(x.detail)}</td></tr>`).join("") || "<tr><td colspan=4>none yet</td></tr>";
}).catch(() => {});
</script></body></html>
"""


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def badge(result: dict) -> dict:
    status = result.get("status")
    message, color = {
        "passed": ("passing", "brightgreen"), "failed": ("failing", "red"), "error": ("error", "red"),
        "running": ("running", "yellow"), "skipped": ("not run", "lightgrey"),
    }.get(status, (str(status), "lightgrey"))
    return {"schemaVersion": 1, "label": f"CI on OCI ({result['ref']})", "message": message, "color": color}


class Results:
    """<work>/public/results.json: the latest result per ref and a bounded history."""

    def __init__(self, work: Path):
        self.public = Path(work) / "public"
        self.path = self.public / "results.json"
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("latest", {})
        self.data.setdefault("history", [])

    def done(self, ref: str, sha: str) -> bool:
        latest = self.data["latest"].get(ref)
        if latest and latest.get("sha") == sha and latest.get("status") in FINISHED:
            return True
        return any(h.get("ref") == ref and h.get("sha") == sha and h.get("status") in FINISHED
                   for h in self.data["history"])

    def record(self, result: dict) -> None:
        self.data["latest"][result["ref"]] = result
        history = [h for h in self.data["history"]
                   if not (h.get("ref") == result["ref"] and h.get("sha") == result["sha"])]
        if result.get("status") in FINISHED:
            history.insert(0, result)
        self.data["history"] = history[:HISTORY_MAX]

    def prune(self, live_refs: Iterable[str]) -> None:
        """Drop latest entries for refs that are gone (closed pull requests)."""
        live = set(live_refs)
        for ref in list(self.data["latest"]):
            if ref not in live:
                del self.data["latest"][ref]

    def save(self) -> None:
        self.data["updated_at"] = time.time()
        _write_json(self.path, self.data)
        index = self.public / "index.html"
        if not index.exists() or index.read_text() != INDEX_HTML:
            index.write_text(INDEX_HTML)
            os.chmod(index, 0o644)
        for ref, result in self.data["latest"].items():
            _write_json(self.public / "badge" / f"{slug(ref)}.json", badge(result))


def skip_fork(target: dict) -> dict:
    return dict(target, status="skipped", detail="pull request from a fork: not run on this runner",
                started_at=time.time(), finished_at=time.time(), seconds=0)


# --------------------------------------------------------------------------- running


def _run(cmd: Sequence[str], cwd: Optional[Path], env: Dict[str, str], timeout: float, log) -> int:
    log.write(f"\n$ {' '.join(str(c) for c in cmd)}\n")
    log.flush()
    try:
        proc = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                              timeout=timeout, start_new_session=True)
        return proc.returncode
    except subprocess.TimeoutExpired:
        log.write(f"\n!! timed out after {timeout:.0f} s\n")
        return 124


def _git(*args, cwd: Optional[Path] = None, check: bool = True) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)
    return out.stdout.strip()


def _dev_extra(pyproject: Path) -> List[str]:
    """Requirements of the `dev` extra in pyproject.toml (no tomllib before 3.11)."""
    try:
        text = pyproject.read_text()
    except OSError:
        return []
    m = re.search(r"^\[project\.optional-dependencies\](.*?)(?=^\[|\Z)", text, re.S | re.M)
    if not m:
        return []
    dev = re.search(r"^dev\s*=\s*\[(.*?)\]", m.group(1), re.S | re.M)
    return re.findall(r"\"([^\"]+)\"", dev.group(1)) if dev else []


def _venv(work: Path, checkout: Path, log) -> Tuple[Optional[Path], str]:
    reqs = [checkout / "requirements.txt", checkout / "requirements-dev.txt"]
    extra = _dev_extra(checkout / "pyproject.toml")
    key_src = "".join(p.read_text() if p.exists() else "" for p in reqs) + "\n".join(extra) + sys.version
    key = hashlib.sha256(key_src.encode()).hexdigest()[:12]
    venv = work / "venvs" / key
    py = venv / "bin" / "python"
    if py.exists() and (venv / ".ready").exists():
        os.utime(venv)
        return py, ""
    shutil.rmtree(venv, ignore_errors=True)
    env = _clean_env(work)
    if _run([sys.executable, "-m", "venv", venv], None, env, 300, log) != 0:
        return None, "venv creation failed"
    pip = [py, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    args = []
    for p in reqs:
        if p.exists():
            args += ["-r", p]
    if extra:
        args += extra
    if args and _run(pip + args, checkout, env, 900, log) != 0:
        return None, "pip install failed"
    (venv / ".ready").write_text(key)
    # Keep the three most recently used venvs.
    venvs = sorted((p for p in (work / "venvs").iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in venvs[3:]:
        shutil.rmtree(old, ignore_errors=True)
    return py, ""


def _clean_env(work: Path, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
    }
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
                 "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PIP_INDEX_URL"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    env.update(extra or {})
    return env


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _smoke(py: Path, checkout: Path, work: Path, timeout: float, log) -> Tuple[int, str]:
    port = _free_port()
    token = "ci-smoke"
    env = _clean_env(work, {"BUS_HOST": "127.0.0.1", "BUS_PORT": str(port), "BUS_API_TOKEN": token,
                            "BUS_LOG_LEVEL": "WARNING", "IAC_BUS_STORE": "memory"})
    env["PATH"] = f"{py.parent}:{env['PATH']}"
    log.write(f"\n$ {py} server.py  (port {port})\n")
    log.flush()
    server = subprocess.Popen([str(py), "server.py"], cwd=checkout, env=env, stdout=log, stderr=subprocess.STDOUT,
                              start_new_session=True)
    try:
        url = f"http://127.0.0.1:{port}/health"
        for _ in range(100):
            if server.poll() is not None:
                return 1, "bus exited before /health answered"
            try:
                with urllib.request.urlopen(url, timeout=1):
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        else:
            return 1, "bus did not answer /health"
        env["BUS_URL"] = f"http://127.0.0.1:{port}"
        rc = _run(["bash", "scripts/bus_smoke.sh"], checkout, env, timeout, log)
        return rc, ""
    finally:
        try:
            os.killpg(server.pid, signal.SIGTERM)
            server.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(server.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _summary(text: str, pattern: str) -> str:
    lines = [line.strip().strip("=").strip() for line in text.splitlines() if re.search(pattern, line)]
    return lines[-1] if lines else ""


def run_target(target: dict, work: Path, repo_url: str, *, python: Optional[str] = None,
               steps: Sequence[str] = ("pytest", "smoke"), timeout: float = 1800) -> dict:
    work = Path(work)
    started = time.time()
    result = dict(target, status="error", pytest="", smoke="", detail="", started_at=started)
    logs = work / "public" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_name = f"logs/{target['sha'][:12]}-{slug(target['ref'])}.txt"
    result["log"] = log_name
    log_path = work / "public" / log_name
    mirror = work / "mirror.git"
    checkout = work / "checkouts" / target["sha"][:12]
    with open(log_path, "w") as log:
        log.write(f"iac-bus CI on OCI: {target['ref']} {target['sha']}\nstarted {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(started))}\n")
        try:
            if not mirror.exists():
                _git("init", "--quiet", "--bare", str(mirror))
            _git("--git-dir", str(mirror), "fetch", "--quiet", "--prune", "--force", repo_url,
                 "+refs/heads/*:refs/heads/*", "+refs/pull/*/merge:refs/pull/*/merge")
            shutil.rmtree(checkout, ignore_errors=True)
            checkout.parent.mkdir(parents=True, exist_ok=True)
            _git("clone", "--quiet", "--no-checkout", str(mirror), str(checkout))
            _git("-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", target["sha"], cwd=checkout)
        except subprocess.CalledProcessError as exc:
            log.write(f"\n!! checkout failed: {exc.stderr}\n")
            result["detail"] = "checkout failed"
            return _finish(result, started)

        if python:
            py, err = Path(python), ""
        else:
            py, err = _venv(work, checkout, log)
        if py is None:
            result["detail"] = err
            return _finish(result, started)

        ok = True
        if "pytest" in steps:
            env = _clean_env(work)
            env["PATH"] = f"{Path(py).parent}:{env['PATH']}"
            rc = _run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider"], checkout, env, timeout, log)
            log.flush()
            result["pytest"] = _summary(log_path.read_text(), r"\d+ (passed|failed|error)|no tests ran|timed out")
            ok = ok and rc == 0
        if "smoke" in steps:
            rc, err = _smoke(Path(py), checkout, work, min(timeout, 600), log)
            log.flush()
            result["smoke"] = _summary(log_path.read_text(), r"Smoke summary:") or err
            ok = ok and rc == 0
        result["status"] = "passed" if ok else "failed"
    shutil.rmtree(checkout, ignore_errors=True)
    return _finish(result, started)


def _finish(result: dict, started: float) -> dict:
    result["finished_at"] = time.time()
    result["seconds"] = round(result["finished_at"] - started, 1)
    return result


def poll_once(work: Path, repo_url: str, *, branches: Sequence[str] = ("dev", "master"),
              python: Optional[str] = None, steps: Sequence[str] = ("pytest", "smoke"),
              timeout: float = 1800) -> List[str]:
    """Run every target commit not tested yet. Returns the refs that ran."""
    work = Path(work)
    (work / "public").mkdir(parents=True, exist_ok=True)
    refs = parse_ls_remote(_git("ls-remote", repo_url))
    targets = select_targets(refs, branches)
    results = Results(work)
    results.prune(t["ref"] for t in targets)
    results.save()
    ran = []
    for target in targets:
        if results.done(target["ref"], target["sha"]):
            continue
        if target["kind"] == "pr-fork":
            results.record(skip_fork(target))
            results.save()
            continue
        results.record(dict(target, status="running", started_at=time.time()))
        results.save()
        result = run_target(target, work, repo_url, python=python, steps=steps, timeout=timeout)
        results = Results(work)
        results.record(result)
        results.save()
        ran.append(target["ref"])
    return ran


# --------------------------------------------------------------------------- publishing and deploying


def post_new_results(work: Path, post: Callable[[dict], None], page_url: str = "") -> int:
    """Post each finished result to the bus once. State lives next to results.json."""
    work = Path(work)
    state_path = work / "publish-state.json"
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    posted = state.get("posted", [])
    seen = set(posted)
    results = Results(work)
    count = 0
    for result in reversed(results.data["history"]):
        key = f"{result.get('ref')}@{result.get('sha')}"
        if result.get("status") not in FINISHED or key in seen:
            continue
        message = {k: result.get(k) for k in ("ref", "kind", "sha", "head_sha", "pr", "status", "pytest",
                                               "smoke", "detail", "seconds", "finished_at")}
        if page_url:
            message["page"] = page_url
            message["log"] = page_url.rstrip("/") + "/" + str(result.get("log", ""))
        post({"channel": "ci", "type": "ci.result", "sender": "ci", "message": message})
        posted.append(key)
        seen.add(key)
        count += 1
    state["posted"] = posted[-1000:]
    _write_json(state_path, state)
    return count


def deploy_decision(data: dict, branch: str, head_sha: str, deployed_sha: str,
                    failed: Sequence[str] = ()) -> Optional[str]:
    latest = (data.get("latest") or {}).get(branch)
    if not latest or latest.get("status") != "passed":
        return None
    sha = latest.get("sha")
    if sha != head_sha or sha == deployed_sha or sha in failed:
        return None
    return sha


def _set_env(env_file: Path, values: Dict[str, str]) -> None:
    lines = env_file.read_text().splitlines()
    seen = set()
    out = []
    for line in lines:
        name = line.split("=", 1)[0]
        if name in values:
            out.append(f"{name}={values[name]}")
            seen.add(name)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in seen]
    tmp = env_file.with_name(env_file.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_file)


def _pip_install(app: Path) -> None:
    subprocess.run([str(app / "venv" / "bin" / "pip"), "install", "--quiet", "--disable-pip-version-check",
                    "-r", str(app / "requirements.txt")], check=True, capture_output=True, timeout=900)


def deploy(app: Path, sha: str, env_file: Path, *, branch: str = "dev",
           install: Callable[[Path], None] = _pip_install,
           restart: Callable[[], None] = lambda: subprocess.run(["systemctl", "restart", "iac-bus"], check=True),
           health: Callable[[], dict] = lambda: {}, health_wait: float = 45.0) -> Tuple[bool, str]:
    """Move the bus checkout to `sha`, restart, and keep it only if /health reports `sha`."""
    app, env_file = Path(app), Path(env_file)
    previous = _git("rev-parse", "HEAD", cwd=app)

    def switch(target: str) -> None:
        _git("-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", target, cwd=app)
        install(app)
        version = (app / "VERSION").read_text().strip() if (app / "VERSION").exists() else ""
        _set_env(env_file, {"BUS_GIT_SHA": target, **({"BUS_VERSION": version} if version else {})})
        restart()

    def healthy(target: str) -> bool:
        deadline = time.time() + health_wait
        while True:
            try:
                h = health() or {}
                if h.get("status") == "ok" and h.get("git_sha") == target:
                    return True
            except Exception:  # noqa: BLE001 - the bus is restarting
                pass
            if time.time() >= deadline:
                return False
            time.sleep(min(1.0, health_wait / 10))

    try:
        _git("fetch", "--quiet", "--depth", "100", "origin", branch, cwd=app)
        _git("cat-file", "-e", f"{sha}^{{commit}}", cwd=app)
        switch(sha)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        try:
            switch(previous)
        except Exception as again:  # noqa: BLE001
            return False, f"deploy failed ({str(detail)[:200]}); rollback failed too: {again}"
        return False, f"deploy failed, rolled back to {previous[:7]}: {str(detail)[:200]}"
    if healthy(sha):
        return True, f"{previous[:7]} -> {sha[:7]}"
    switch(previous)
    back = healthy(previous)
    return False, f"health did not report {sha[:7]} within {health_wait:.0f} s; rolled back to {previous[:7]}" + \
        ("" if back else " (and the rollback is not healthy either)")


def _read_env(env_file: Path) -> Dict[str, str]:
    env = {}
    for line in env_file.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def publish(work: Path, env_file: Path, app: Path, repo_url: str, branch: str, deploy_enabled: bool,
            ci_script: Optional[Path] = None) -> None:
    work = Path(work)
    env = _read_env(Path(env_file))
    port = env.get("BUS_PORT", "8101")
    base = f"http://127.0.0.1:{port}"
    token = env.get("BUS_API_TOKEN", "")
    page = env.get("BUS_PUBLIC_URL", "").rstrip("/")
    page = page + "/ci/" if page else ""

    def post(body: dict) -> None:
        req = urllib.request.Request(base + "/bus/messages", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10):
            pass

    def health() -> dict:
        with urllib.request.urlopen(base + "/health", timeout=3) as resp:
            return json.loads(resp.read())

    try:
        n = post_new_results(work, post, page)
        if n:
            print(f"posted {n} result(s) to channel ci")
    except (urllib.error.URLError, OSError) as exc:
        print(f"bus not reachable, will retry: {exc}")
    if not deploy_enabled:
        return

    state_path = work / "deploy-state.json"
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    head = parse_ls_remote(_git("ls-remote", repo_url, f"refs/heads/{branch}")).get(f"refs/heads/{branch}", "")
    deployed = _git("rev-parse", "HEAD", cwd=Path(app))
    sha = deploy_decision(Results(work).data, branch, head, deployed, state.get("failed", []))
    if not sha:
        return
    ok, detail = deploy(Path(app), sha, Path(env_file), branch=branch, health=health)
    print(("deployed " if ok else "deploy failed: ") + detail)
    if not ok:
        state["failed"] = (state.get("failed", []) + [sha])[-50:]
    _write_json(state_path, state)
    deploys_path = work / "public" / "deploys.json"
    try:
        deploys = json.loads(deploys_path.read_text())
    except (OSError, ValueError):
        deploys = []
    deploys.insert(0, {"at": time.time(), "sha": sha, "ok": ok, "detail": detail})
    _write_json(deploys_path, deploys[:50])
    try:
        post({"channel": "ci", "type": "ci.deploy", "sender": "ci",
              "message": {"branch": branch, "sha": sha, "ok": ok, "detail": detail, "page": page}})
    except (urllib.error.URLError, OSError):
        pass
    if ok and ci_script:
        new = Path(app) / "scripts" / "oci_ci.py"
        if new.exists() and new.read_bytes() != Path(ci_script).read_bytes():
            shutil.copyfile(new, ci_script)
            os.chmod(ci_script, 0o755)
            subprocess.run(["systemctl", "restart", "iac-bus-ci"], check=False)
            print("updated the CI script from the deployed commit")


# --------------------------------------------------------------------------- CLI


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("poll", help="test new commits (run as the unprivileged ci user)")
    p.add_argument("--work", default="/var/lib/iac-bus-ci")
    p.add_argument("--repo", default=REPO_URL)
    p.add_argument("--branches", default="dev,master")
    p.add_argument("--interval", type=float, default=120)
    p.add_argument("--timeout", type=float, default=1800, help="per step, seconds")
    p.add_argument("--once", action="store_true")
    p.add_argument("--no-smoke", action="store_true")
    q = sub.add_parser("publish", help="post results to the bus and deploy green dev (run as root)")
    q.add_argument("--work", default="/var/lib/iac-bus-ci")
    q.add_argument("--env-file", default="/etc/iac-bus/iac-bus.env")
    q.add_argument("--app", default="/opt/iac-bus")
    q.add_argument("--repo", default=REPO_URL)
    q.add_argument("--deploy-branch", default="dev")
    q.add_argument("--no-deploy", action="store_true")
    q.add_argument("--ci-script", default="/opt/iac-bus-ci/oci_ci.py")
    args = ap.parse_args(argv)

    if args.cmd == "publish":
        publish(Path(args.work), Path(args.env_file), Path(args.app), args.repo, args.deploy_branch,
                not args.no_deploy, Path(args.ci_script) if args.ci_script else None)
        return 0

    steps = ("pytest",) if args.no_smoke else ("pytest", "smoke")
    branches = tuple(b for b in args.branches.split(",") if b)
    while True:
        try:
            ran = poll_once(Path(args.work), args.repo, branches=branches, steps=steps, timeout=args.timeout)
            if ran:
                print(f"tested: {', '.join(ran)}", flush=True)
        except subprocess.CalledProcessError as exc:
            print(f"poll failed, will retry: {exc} {exc.stderr}", flush=True)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
