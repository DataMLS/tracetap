"""`tracetap tasks`: which sessions become RL tasks, and what a task holds."""

import datetime as dt
import json

from test_tracetap import env  # noqa: F401  (fixture)

from tracetap import config, schema, store, tasks

T0 = dt.datetime(2026, 12, 9, 18, 0, tzinfo=dt.timezone.utc)
DIFF = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-    return total / n\n+    return total / max(n, 1)  # empty input\n"


class Session:
    def __init__(self):
        self.steps, self.n, self.t = [], 0, 0

    def _add(self, **kw):
        self.t += 1
        self.steps.append(schema.new_step(timestamp=T0 + dt.timedelta(minutes=self.t), **kw))

    def you(self, text):
        self._add(role="user", kind="user_message", text=text)

    def run(self, cmd, output="ok", err=False):
        self.n += 1
        self._add(role="assistant", kind="tool_call", tool_name="Bash", tool_call_id=f"c{self.n}", tool_input={"command": cmd})
        self._add(role="tool", kind="tool_result", tool_name="Bash", tool_call_id=f"c{self.n}", tool_output=output, is_error=err)

    def write(self, sid="s1", **meta):
        cfg = config.load()
        cfg.capture_git = False  # the tests set the repository state themselves
        meta = {"repo_id": "github.com/acme/lib", "start_git_head": "abc123", "end_git_diff": DIFF, **meta}
        cwd = meta.get("repo_root") or "/repo"  # a session runs inside its repository
        return store.write_session({"agent": "claude-code", "session_id": sid, "title": sid, "cwd": cwd, **meta}, self.steps, cfg)


def _fixed_bug():
    s = Session()
    s.you("mean() crashes on an empty list")
    s.run("pytest tests/test_mean.py", "1 failed", err=True)
    s.run("make lint", "All checks passed!")
    s.run("pytest tests/test_mean.py", "1 passed")
    return s


def test_fail_then_pass_makes_a_task(env):
    s = _fixed_bug()
    s.you("great, now do the same for median()")
    s.write()
    (t,), skipped = tasks.collect(config.load().out)
    assert not skipped
    assert (t["repo"], t["base_commit"], t["patch"]) == ("github.com/acme/lib", "abc123", DIFF)
    assert t["problem_statement"] == "mean() crashes on an empty list"
    assert t["followups"] == ["great, now do the same for median()"]  # kept, but not in the prompt
    assert [c["cmd"] for c in t["FAIL_TO_PASS"]] == ["pytest tests/test_mean.py"]
    assert [c["cmd"] for c in t["PASS_TO_PASS"]] == ["make lint"]
    assert t["quality"] == {"tier": "fail_to_pass", "possible_leak": False, "patch_redacted": False, "replayed": False}


def test_sessions_that_do_not_qualify(env):
    _fixed_bug().write("no-repo", repo_id=None)
    _fixed_bug().write("no-change", end_git_diff=None)
    s = Session()
    s.you("run the tests")
    s.run("pytest", "3 passed")
    s.write("never-failed")
    s = Session()
    s.you("fix it")
    s.run("pytest", "1 failed", err=True)
    s.write("never-passed")
    got, skipped = tasks.collect(config.load().out)
    assert got == []
    why = {s["session_id"]: w for s, w in skipped}
    assert "repository" in why["no-repo"] and "changed nothing" in why["no-change"]
    assert "failed and then passed" in why["never-failed"] and "failed and then passed" in why["never-passed"]


def test_a_cut_off_run_is_neither_pass_nor_fail(env):
    s = _fixed_bug()
    s.you("also run the slow suite")
    s.run("pytest -m slow", "collecting ...")  # no error recorded, but it never finished:
    s.you("[Request interrupted by user]")
    s.you("skip it")
    s.write()
    (t,), _ = tasks.collect(config.load().out)
    assert "pytest -m slow" not in [c["cmd"] for c in t["PASS_TO_PASS"] + t["FAIL_TO_PASS"]]
    assert t["followups"] == ["also run the slow suite", "skip it"] and t["feedback"]["interruptions"] >= 1


def test_flags_a_prompt_that_contains_the_fix_and_a_redacted_patch(env):
    s = Session()
    s.you("mean() crashes on empty input, change it to `return total / max(n, 1)  # empty input`")
    s.run("pytest", "1 failed", err=True)
    s.run("pytest", "1 passed")
    s.write("leak")
    s = _fixed_bug()
    s.write("redacted", end_git_diff=DIFF + "+TOKEN = '[REDACTED]'\n")
    got, _ = tasks.collect(config.load().out)
    q = {t["session_id"]: t["quality"] for t in got}
    assert q["leak"]["possible_leak"] and not q["leak"]["patch_redacted"]
    assert q["redacted"]["patch_redacted"] and not q["redacted"]["possible_leak"]


def test_written_beside_the_traces_and_stale_ones_removed(env, capsys):
    out = config.load().out
    _fixed_bug().write("s1")
    assert tasks.run(out) == 0
    f = out / "tasks" / "claude-code" / "2026-12-09" / "s1.json"
    assert json.loads(f.read_text())["session_id"] == "s1"
    assert [json.loads(line)["session_id"] for line in (out / "tasks" / "tasks.jsonl").read_text().splitlines()] == ["s1"]
    assert "1 task(s) from 1 session(s)" in capsys.readouterr().out
    before = f.stat().st_mtime_ns
    tasks.run(out)
    assert f.stat().st_mtime_ns == before  # unchanged: not rewritten, so not uploaded again
    stale = out / "tasks" / "claude-code" / "2026-12-09" / "gone.json"
    stale.write_text("{}")
    tasks.run(out)
    assert not stale.exists() and f.exists()


def test_harbor_folder(env, tmp_path):
    _fixed_bug().write("s1", start_git_diff="diff --git a/x b/x\n")
    out = config.load().out
    assert tasks.run(out, harbor=tmp_path / "h") == 0
    (d,) = (tmp_path / "h").iterdir()
    assert (d / "instruction.md").read_text() == "mean() crashes on an empty list\n"
    docker = (d / "environment" / "Dockerfile").read_text()
    assert "git checkout abc123" in docker and "git apply /tmp/start.diff" in docker and "rm -rf .git" in docker
    test = (d / "tests" / "test.sh").read_text()
    assert "bash -c 'pytest tests/test_mean.py' || ok=0" in test and "reward.txt" in test
    assert (d / "solution" / "solution.diff").read_text() == DIFF


def test_core_commands_and_piped_results(env):
    """Agents pipe test output and re-run with different plumbing: the check is the core command, and its result
    comes from the tool's own summary, since a pipe hides the exit status."""
    s = Session()
    s.you("the parser tests fail on empty input")
    s.run("cd pkg && bun test src/parse.test.ts 2>&1 | tail -n 12", " 3 pass\n 1 fail\n")  # the shell saw tail succeed
    s.run("sed -i '' 's/a/b/' pkg/src/parse.ts && cd pkg && bun test src/parse.test.ts 2>&1 | grep -E 'pass|fail'", " 4 pass\n 0 fail\n")
    s.run("cd pkg && bun test src/other.test.ts | tail -3", "running...")  # piped and no summary: unknown, left out
    s.run("cd /somewhere/else && make test", "ok")  # outside the repository: can't be replayed
    s.write(repo_root="/repo")
    (t,), _ = tasks.collect(config.load().out)
    assert [c["cmd"] for c in t["FAIL_TO_PASS"]] == ["cd pkg && bun test src/parse.test.ts"]
    assert t["FAIL_TO_PASS"][0]["metrics"] == {"start": {"passed": 3, "failed": 1}, "end": {"passed": 4, "failed": 0}}
    assert t["PASS_TO_PASS"] == []


def test_split_checks():
    one = lambda c: [(x["cwd"], x["cmd"], x["piped"]) for x in tasks.split_checks(c)]  # noqa: E731
    assert one("cd fpga && vivado -mode batch -source impl.tcl") == [("fpga", "vivado -mode batch -source impl.tcl", False)]
    assert one("pytest -q tests > out.txt 2>&1") == [(None, "pytest -q tests", False)]
    assert one("git stash -q && cargo test -q -p rng 2>&1 | tail -4; cargo build") == [(None, "cargo test -q -p rng", True), (None, "cargo build", False)]
    assert one("python3 - <<'EOF'\nprint('pytest')\nEOF") == []
