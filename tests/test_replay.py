import json
import subprocess
from pathlib import Path

import pytest

from test_tasks import Session
from test_tracetap import env  # noqa: F401
from tracetap import cli, config, replay, tasks


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True)

    git("init", "-q")
    (root / "state").write_text("before\n")
    (root / "Makefile").write_text("test:\n\tgrep -qx after state\nflaky:\n\tgrep -qx after state && test ! -f ran && touch ran\n")
    git("add", "state", "Makefile")
    git("-c", "user.name=test", "-c", "user.email=test@local", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (root / "state").write_text("after\n")
    diff = git("diff")
    git("restore", "state")
    yield root, base, diff
    assert git("rev-parse", "HEAD").strip() == base
    assert git("status", "--porcelain") == ""


@pytest.fixture
def task(env, repo):
    root, base, diff = repo
    s = Session()
    s.you("Fix the test that checks the contents of the state file.")
    s.run("make test", err=True)
    s.run("make test")
    s.run("make lint")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    (task,), _ = tasks.collect(config.load().out)
    task["FAIL_TO_PASS"][0]["cmd"] = "grep -qx after state"
    task["PASS_TO_PASS"][0]["cmd"] = "test -s state"
    return task


@pytest.mark.parametrize("target,regression,verdict", [
    ("grep -qx after state", "test -s state", "verified"),
    ("true", "test -s state", "start_passes"),
    ("false", "test -s state", "solution_fails"),
    ("grep -qx after state", "grep -qx before state", "broken_pass_to_pass"),
    ("env MODE=test nonexistent-tracetap-tool", "true", "toolchain_missing"),
])
def test_local_controls(task, target, regression, verdict):
    task["FAIL_TO_PASS"][0]["cmd"] = target
    task["PASS_TO_PASS"][0]["cmd"] = regression
    result = replay.replay(task)
    assert result["verdict"] == verdict
    if verdict == "toolchain_missing":
        assert result["message"] == "toolchain missing: nonexistent-tracetap-tool"
        assert not result["start"]
    else:
        assert len(result["start"]) == len(result["solved"]) == 2


def test_start_diff_output_and_clean_controls(task):
    task["start_diff"] = "diff --git a/extra b/extra\nnew file mode 100644\n--- /dev/null\n+++ b/extra\n@@ -0,0 +1 @@\n+hello\n"
    task["PASS_TO_PASS"][0]["cmd"] = "test -f extra && test ! -e first && touch first"
    task["FAIL_TO_PASS"][0]["cmd"] = "printf '%05000d\\n' 0; echo 'WNS: +0.041 ns'; grep -qx after state"
    task["FAIL_TO_PASS"][0]["category"] = "eda"
    result = replay.replay(task)
    assert result["verdict"] == "verified"
    row = result["solved"][0]
    assert row["exit_code"] == 0 and row["seconds"] >= 0 and row["metrics"] == {"wns_ns": 0.041}
    assert len(row["output"]) == 4000


def test_skips_scheduler_and_redactions(task):
    c = task["FAIL_TO_PASS"][0]
    c.update(category="scheduler", cmd="touch farm")
    task["PASS_TO_PASS"][0]["cmd"] = "test ! -e farm"
    result = replay.replay(task)
    assert result["verdict"] == "error" and result["skipped"] == ["touch farm"]
    assert all(r["cmd"] != "touch farm" for r in result["start"] + result["solved"])
    c.update(category="eda", cmd="bsub vivado")
    assert replay.replay(task)["skipped"] == ["bsub vivado"]
    task["quality"]["patch_redacted"] = True
    assert "patch redacted" in replay.replay(task)["message"]


def test_timeout_cannot_satisfy_expected_failure(task):
    task["FAIL_TO_PASS"][0]["cmd"] = "sleep 5"
    result = replay.replay(task, timeout=0.25)
    assert result["verdict"] == "error" and "timed out" in result["message"]


def test_container_uses_harbor_scripts(task, monkeypatch):
    calls = []
    monkeypatch.setattr(replay.shutil, "which", lambda exe: "/bin/podman" if exe == "podman" else None)

    def fake(args, **kw):
        calls.append(args)
        if "build" in args:
            assert (Path(args[-1]) / "Dockerfile").exists()
        if "/tests/test.sh" in args:
            solved = any("/solution/solve.sh" in call for call in calls)
            return (0 if solved or args[-1] == "1" else 1), ""
        return 0, ""

    monkeypatch.setattr(replay, "_run", fake)
    result = replay.replay(task, replay.ContainerRunner(), repeat=True)
    assert result["verdict"] == "verified" and len(result["repeat"]) == 1
    assert all(c[0] == "/bin/podman" for c in calls)
    assert sum("/tests/test.sh" in c for c in calls) == 5
    assert sum(c[1:3] == ["rm", "-f"] for c in calls) == 2


def test_cli_consent_persistence_and_invalidation(env, repo, capsys, monkeypatch):
    root, base, diff = repo
    s = Session()
    s.you("Repair the failing state check in the Makefile.")
    cmd = "make test"
    s.run(cmd, err=True)
    s.run(cmd)
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    out = config.load().out
    (task,), _ = tasks.collect(out)
    args = ["tasks", "replay", "--only", task["instance_id"]]
    monkeypatch.setattr(replay.sys.stdin, "isatty", lambda: False)
    assert cli.main(args) == 1
    assert "--yes" in capsys.readouterr().out
    assert cli.main(args + ["--yes"]) == 0
    assert "oracle-assisted" in capsys.readouterr().out
    assert cli.main(["tasks", "qa"]) == 0
    assert cli.main(["tasks"]) == 0
    path = tasks.task_path(out, task)
    q = json.loads(path.read_text())["quality"]
    assert q["replay"]["verdict"] == "verified" and q["replayed"] and q["qa"]["verdict"] == "warn"
    assert json.loads((out / "tasks/qa.jsonl").read_text())["instance_id"] == task["instance_id"]
    s.you("keep the existing interface")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    tasks.run(out)
    q = json.loads(path.read_text())["quality"]
    assert not q["replayed"] and "replay" not in q and "qa" not in q
    assert (out / "tasks/qa.jsonl").read_text() == ""


def test_every_program_of_a_compound_command_must_exist(env):
    assert replay._programs("cd fpga && vivado -mode batch -source impl.tcl") == ["vivado"]
    assert replay._programs("FOO=1 make sim | tee log; pytest -q") == ["make", "tee", "pytest"]


def test_command_not_found_is_a_missing_tool_not_a_failing_check(task, monkeypatch):
    monkeypatch.setattr(replay.LocalRunner, "available", lambda self, cwd, tool, timeout: True)  # found, but what it calls isn't
    task["FAIL_TO_PASS"] = [{"cmd": "no-such-tool-anywhere --version", "category": "test"}]
    r = replay.replay(task, timeout=30)
    assert r["verdict"] == "toolchain_missing" and "wasn't found" in r["message"] and not r["solved"]


def test_a_session_that_commits_its_fix(env, repo):
    """Nothing is uncommitted at the end, so the recorded end diff is empty: the commits are the solution."""
    root, base, diff = repo
    git = lambda *a: subprocess.check_output(["git", "-c", "user.name=t", "-c", "user.email=t@local", *a], cwd=root, text=True).strip()  # noqa: E731
    (root / "state").write_text("after\n")
    git("commit", "-qam", "fix the state")
    head = git("rev-parse", "HEAD")
    try:
        s = Session()
        s.you("make test fails: fix the state file")
        s.run("make test", err=True)
        s.run("make test")
        s.write(repo_root=str(root), start_git_head=base, end_git_diff="",
                session_commits=[{"revision": head, "timestamp": None, "action": "commit", "subject": "fix the state", "turn_index": 0}])
        (task,), _ = tasks.collect(config.load().out)
        assert "+after" in task["patch"] and task["patch_uncommitted"] == ""
        assert replay.replay(task, timeout=60)["verdict"] == "verified"
    finally:
        git("reset", "-q", "--hard", base)  # the fixture checks the checkout is as it was


def test_resolve_classifies_checks_whose_result_the_trace_hides(env, repo):
    """Agents chain their checks and trim the output (`make a | tail; make b | tail`), which hides which one
    failed. Without --resolve the session doesn't qualify; with it each check runs on both states."""
    root, base, diff = repo
    s = Session()
    s.you("Fix the test that checks the contents of the state file.")
    s.run("make test 2>&1 | tail -3; test -s state 2>&1 | tail -1")
    s.run("make test 2>&1 | tail -3; test -s state 2>&1 | tail -1")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    out = config.load().out

    found, skipped = tasks.collect(out)
    assert not found and "--resolve" in skipped[0][1]

    (task,), _ = tasks.collect(out, replay.resolve_checks)
    assert [c["cmd"] for c in task["FAIL_TO_PASS"]] == ["make test"]
    assert all(c["resolved_by"] == "replay" for c in task["FAIL_TO_PASS"] + task["PASS_TO_PASS"])
    assert task["quality"]["checks_resolved_by_replay"] is True
