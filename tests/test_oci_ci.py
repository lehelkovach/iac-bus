"""CI and CD on one OCI VM (scripts/oci_ci.py): target selection, runs, results, publishing, deploys."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("oci_ci", ROOT / "scripts" / "oci_ci.py")
oci_ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oci_ci)

A, B, C, D, E, F = (c * 40 for c in "abcdef")


def git(*args, cwd=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    out = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return out.stdout.strip()


def make_origin(tmp_path, branches):
    """A bare repo whose branches each hold the given test file contents."""
    bare = tmp_path / "origin.git"
    git("init", "--quiet", "--bare", str(bare))
    for branch, test_body in branches.items():
        work = tmp_path / f"w-{branch}"
        git("init", "--quiet", "-b", branch, str(work))
        (work / "tests").mkdir()
        (work / "tests" / "test_x.py").write_text(test_body)
        (work / "requirements.txt").write_text("")
        (work / "requirements-dev.txt").write_text("")
        git("add", "-A", cwd=work)
        git("commit", "--quiet", "-m", f"{branch} 1", cwd=work)
        git("push", "--quiet", str(bare), f"{branch}:refs/heads/{branch}", cwd=work)
    return bare


def add_commit(tmp_path, bare, branch, test_body):
    work = tmp_path / f"w-{branch}"
    (work / "tests" / "test_x.py").write_text(test_body)
    git("commit", "--quiet", "-am", f"{branch} next", cwd=work)
    git("push", "--quiet", str(bare), f"{branch}:refs/heads/{branch}", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


PASS = "def test_ok():\n    assert True\n"
FAIL = "def test_bad():\n    assert 1 == 2\n"


def test_targets_are_dev_master_and_same_repo_pull_requests():
    ls_remote = "\n".join([
        f"{A}\tHEAD",
        f"{A}\trefs/heads/master",
        f"{B}\trefs/heads/dev",
        f"{C}\trefs/heads/feature",
        f"{C}\trefs/pull/7/head",       # open, head is a branch of this repo
        f"{D}\trefs/pull/7/merge",
        f"{E}\trefs/pull/8/head",       # open, from a fork
        f"{F}\trefs/pull/8/merge",
        f"{A}\trefs/pull/3/head",       # closed: no merge ref
        f"{A}\trefs/tags/v0.2.0",
    ])
    targets = oci_ci.select_targets(oci_ci.parse_ls_remote(ls_remote), branches=("dev", "master"))
    assert [(t["ref"], t["kind"], t["sha"]) for t in targets] == [
        ("dev", "branch", B),
        ("master", "branch", A),
        ("pull/8", "pr-fork", F),
        ("pull/7", "pr", D),
    ]
    pr7 = targets[-1]
    assert pr7["head_sha"] == C and pr7["pr"] == 7


def test_poll_runs_each_new_commit_once_and_publishes(tmp_path):
    bare = make_origin(tmp_path, {"dev": PASS, "master": FAIL})
    work = tmp_path / "ci"
    ran = oci_ci.poll_once(work, str(bare), branches=("dev", "master"), python=sys.executable,
                           steps=("pytest",), timeout=120)
    assert sorted(ran) == ["dev", "master"]

    data = json.loads((work / "public" / "results.json").read_text())
    dev, master = data["latest"]["dev"], data["latest"]["master"]
    assert dev["status"] == "passed" and "1 passed" in dev["pytest"]
    assert master["status"] == "failed" and "1 failed" in master["pytest"]
    assert "1 passed" in (work / "public" / dev["log"]).read_text()
    assert "test_x.py" in (work / "public" / master["log"]).read_text()
    badge = json.loads((work / "public" / "badge" / "dev.json").read_text())
    assert badge == {"schemaVersion": 1, "label": "CI on OCI (dev)", "message": "passing", "color": "brightgreen"}
    assert json.loads((work / "public" / "badge" / "master.json").read_text())["message"] == "failing"
    assert "results.json" in (work / "public" / "index.html").read_text()

    # Nothing new: nothing runs.
    assert oci_ci.poll_once(work, str(bare), branches=("dev", "master"), python=sys.executable,
                            steps=("pytest",), timeout=120) == []

    # A new commit on master runs master only, and fixes it.
    sha = add_commit(tmp_path, bare, "master", PASS)
    assert oci_ci.poll_once(work, str(bare), branches=("dev", "master"), python=sys.executable,
                            steps=("pytest",), timeout=120) == ["master"]
    data = json.loads((work / "public" / "results.json").read_text())
    assert data["latest"]["master"]["sha"] == sha and data["latest"]["master"]["status"] == "passed"
    assert [h["ref"] for h in data["history"]][:3] == ["master", "master", "dev"] or \
        [h["ref"] for h in data["history"]][:3] == ["master", "dev", "master"]


def test_fork_pull_requests_are_recorded_but_not_run(tmp_path):
    work = tmp_path / "ci"
    target = {"ref": "pull/8", "kind": "pr-fork", "sha": F, "head_sha": E, "pr": 8}
    results = oci_ci.Results(work)
    result = oci_ci.skip_fork(target)
    results.record(result)
    results.save()
    data = json.loads((work / "public" / "results.json").read_text())
    assert data["latest"]["pull/8"]["status"] == "skipped"
    assert "fork" in data["latest"]["pull/8"]["detail"]


def test_smoke_step_runs_the_real_bus(tmp_path):
    bare = tmp_path / "origin.git"
    git("init", "--quiet", "--bare", str(bare))
    git("push", "--quiet", str(bare), "HEAD:refs/heads/ci-smoke", cwd=ROOT)
    work = tmp_path / "ci"
    ran = oci_ci.poll_once(work, str(bare), branches=("ci-smoke",), python=sys.executable,
                           steps=("smoke",), timeout=180)
    assert ran == ["ci-smoke"]
    result = json.loads((work / "public" / "results.json").read_text())["latest"]["ci-smoke"]
    assert result["status"] == "passed", (work / "public" / result["log"]).read_text()[-2000:]
    assert result["smoke"].startswith("Smoke summary:") and " 0 failed" in result["smoke"]


def test_publish_posts_each_finished_result_once(tmp_path):
    work = tmp_path / "ci"
    results = oci_ci.Results(work)
    results.record({"ref": "dev", "kind": "branch", "sha": B, "status": "passed", "finished_at": 1.0})
    results.record({"ref": "pull/7", "kind": "pr", "sha": D, "status": "running"})
    results.save()
    sent = []
    assert oci_ci.post_new_results(work, sent.append, page_url="https://bus.example/ci/") == 1
    assert sent[0]["channel"] == "ci" and sent[0]["type"] == "ci.result"
    assert sent[0]["message"]["sha"] == B and sent[0]["message"]["page"] == "https://bus.example/ci/"
    assert oci_ci.post_new_results(work, sent.append) == 0
    results = oci_ci.Results(work)
    results.record({"ref": "pull/7", "kind": "pr", "sha": D, "status": "failed", "finished_at": 2.0})
    results.save()
    assert oci_ci.post_new_results(work, sent.append) == 1 and sent[-1]["message"]["ref"] == "pull/7"


@pytest.mark.parametrize("latest, head, deployed, failed, expected", [
    ({"sha": B, "status": "passed"}, B, A, [], B),          # green head, not deployed yet
    ({"sha": B, "status": "passed"}, B, B, [], None),       # already running it
    ({"sha": B, "status": "failed"}, B, A, [], None),       # red
    ({"sha": B, "status": "passed"}, C, A, [], None),       # dev moved on; wait for its result
    ({"sha": B, "status": "passed"}, B, A, [B], None),      # this deploy failed before
    (None, B, A, [], None),
])
def test_deploy_decision(latest, head, deployed, failed, expected):
    data = {"latest": {"dev": latest} if latest else {}}
    assert oci_ci.deploy_decision(data, "dev", head, deployed, failed) == expected


def test_deploy_checks_out_restarts_and_rolls_back_on_bad_health(tmp_path):
    bare = make_origin(tmp_path, {"dev": PASS})
    app = tmp_path / "app"
    git("clone", "--quiet", "--branch", "dev", str(bare), str(app))
    old = git("rev-parse", "HEAD", cwd=app)
    (app / "VERSION").write_text("0.3.0-dev\n")
    env_file = tmp_path / "iac-bus.env"
    env_file.write_text(f"BUS_PORT=8101\nBUS_GIT_SHA={old}\nBUS_VERSION=0.3.0-dev\nBUS_API_TOKEN=keep\n")
    new = add_commit(tmp_path, bare, "dev", PASS + "\n# next\n")

    restarts = []
    ok, detail = oci_ci.deploy(app, new, env_file, branch="dev",
                               install=lambda path: None, restart=lambda: restarts.append(1),
                               health=lambda: {"status": "ok", "git_sha": new})
    assert ok, detail
    assert git("rev-parse", "HEAD", cwd=app) == new and restarts == [1]
    env = env_file.read_text()
    assert f"BUS_GIT_SHA={new}" in env and "BUS_API_TOKEN=keep" in env

    newer = add_commit(tmp_path, bare, "dev", PASS + "\n# newer\n")
    ok, detail = oci_ci.deploy(app, newer, env_file, branch="dev",
                               install=lambda path: None, restart=lambda: restarts.append(1),
                               health=lambda: {"status": "ok", "git_sha": new}, health_wait=0.5)
    assert not ok and "health" in detail
    assert git("rev-parse", "HEAD", cwd=app) == new            # rolled back
    assert f"BUS_GIT_SHA={new}" in env_file.read_text() and len(restarts) == 3


def _launcher():
    spec = importlib.util.spec_from_file_location("oci_launch_bus_vm", ROOT / "scripts" / "oci_launch_bus_vm.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)   # must not need the oci package to import
    return module


@pytest.mark.parametrize("ci, reserved", [(False, ""), (True, ""), (True, "203.0.113.9")])
def test_cloud_init_is_valid_bash_and_wires_ci(tmp_path, ci, reserved):
    script = _launcher().cloud_init("dev", 8101, "tok", True, "sqlite", ci=ci, reserved_ip=reserved)
    path = tmp_path / "user_data.sh"
    path.write_text(script)
    subprocess.run(["bash", "-n", str(path)], check=True)
    assert ("handle_path /ci/*" in script) == ci
    assert ("systemctl enable --now iac-bus-ci.service iac-bus-ci-publish.timer" in script) == ci
    assert ("reverse_proxy 127.0.0.1:8101" in script)
    if reserved:
        assert "HOST=203-0-113-9.sslip.io" in script
        assert script.index('= "203.0.113.9" ] && break') < script.index("apt-get update")
    else:
        assert "api.ipify.org" in script and "egress" not in script
