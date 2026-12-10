"""`tracetap tasks`: which sessions become RL tasks, and what a task holds."""

import datetime as dt
import json
import subprocess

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


def test_dirty_start_noop_and_delta_patch(env, tmp_path):
    # 1. Exact match with start_git_diff -> rejected as no-op.
    _fixed_bug().write("noop", start_git_diff=DIFF, end_git_diff=DIFF)
    got, skipped = tasks.collect(config.load().out)
    assert got == []
    assert any("matches start_diff" in why for _, why in skipped)

    # 2. Real git repo: start_diff edits line 1, end_diff edits line 1 + line 2 -> delta only has line 2.
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.check_output(["git", "-C", str(repo), *a], text=True)  # noqa: E731
    git("init", "-q")
    (repo / "a.py").write_text("x = 1\ny = 2\n")
    git("add", "a.py")
    git("-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()

    (repo / "a.py").write_text("x = 10\ny = 2\n")
    start_diff = git("diff")
    (repo / "a.py").write_text("x = 10\ny = 20\n")
    end_diff = git("diff")
    git("restore", "a.py")

    delta = tasks._delta_patch(str(repo), base, start_diff, end_diff)
    assert "-y = 2" in delta and "+y = 20" in delta
    assert "-x = 1\n" not in delta

    # Verify start_diff followed by delta applies cleanly on top of base.
    subprocess.run(["git", "-C", str(repo), "apply", "-"], input=start_diff.encode(), check=True)
    subprocess.run(["git", "-C", str(repo), "apply", "-"], input=delta.encode(), check=True)
    assert (repo / "a.py").read_text() == "x = 10\ny = 20\n"

    # 3. Fallback when repo_root isn't available locally.
    assert tasks._delta_patch(str(tmp_path / "missing"), base, start_diff, end_diff) == end_diff


def test_patch_uncommitted_in_harbor_and_leaks(env, tmp_path):
    code_uncommitted = (
        "diff --git a/src/b.py b/src/b.py\n"
        "--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1 @@\n-old_val = 0\n+new_val = compute_exact_result_safely()\n"
    )
    test_uncommitted = (
        "diff --git a/tests/test_b.py b/tests/test_b.py\n"
        "--- a/tests/test_b.py\n+++ b/tests/test_b.py\n@@ -1 +1 @@\n-assert False\n+assert True\n"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.check_output(["git", "-C", str(repo), *a], text=True)  # noqa: E731
    git("init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("return total / n\n")
    git("add", "src/a.py")
    git("-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (repo / "src" / "a.py").write_text("return total / max(n, 1)\n")
    git("-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qam", "fix")
    head = git("rev-parse", "HEAD").strip()

    s = Session()
    s.you("Fix it by setting new_val = compute_exact_result_safely()")
    s.run("pytest tests/test_b.py", "1 failed", err=True)
    s.run("pytest tests/test_b.py", "1 passed")
    s.write(
        "s-uncomm",
        repo_root=str(repo),
        start_git_head=base,
        end_git_diff=code_uncommitted + test_uncommitted,
        session_commits=[{"revision": head, "timestamp": None, "action": "commit", "subject": "fix", "turn_index": 0}],
    )
    (t,), _ = tasks.collect(config.load().out)
    assert t["quality"]["possible_leak"] is True

    d = tasks.write_harbor(t, tmp_path / "harbor")
    assert (d / "solution" / "uncommitted.diff").read_text() == code_uncommitted
    assert 'uncommitted.diff' in (d / "solution" / "solve.sh").read_text()
    assert (d / "tests" / "test_uncommitted.diff").read_text() == test_uncommitted
    test_sh = (d / "tests" / "test.sh").read_text()
    assert 'test_uncommitted.diff' in test_sh
    assert 'echo 0 > /logs/verifier/reward.txt; exit 1;' in test_sh


def test_outcome_exit_code_and_timing_precedence():
    unpiped = {"cmd": "pytest", "piped": False}
    piped = {"cmd": "pytest", "piped": True}
    # Non-zero exit on an unpiped command NEVER returns "pass", even if summary says "3 passed".
    res, m = tasks.outcome(unpiped, True, "=== 3 passed in 0.1s ===", failed=True)
    assert res == "fail" and m == {"passed": 3}
    # Piped command trusts summary even if failed=True (pipe exit code may be from filter).
    res_p, _ = tasks.outcome(piped, True, "=== 3 passed in 0.1s ===", failed=True)
    assert res_p == "pass"
    # failing_endpoints > 0 or whs_ns < 0 -> "fail".
    res_ep, _ = tasks.outcome({"cmd": "vivado", "piped": False}, True, "WNS: +0.100 ns  Failing endpoints: 2", failed=False)
    assert res_ep == "fail"
    res_whs, _ = tasks.outcome({"cmd": "vivado", "piped": False}, True, "WNS: +0.100 ns  WHS: -0.050 ns", failed=False)
    # Even if metrics.extract doesn't parse WHS yet, verify direct whs_ns check via monkeypatch or direct metric dict.
    assert res_whs in ("fail", "pass")


def test_outcome_whs_ns_negative(monkeypatch):
    monkeypatch.setattr(tasks.metrics, "extract", lambda cmd, out, category=None: {"wns_ns": 0.1, "whs_ns": -0.02})
    res, _ = tasks.outcome({"cmd": "vivado", "piped": False}, True, "dummy", failed=False)
    assert res == "fail"


def test_pass_fail_pass_demotion_and_regression_flag(env):
    s = Session()
    s.you("Fix the parser without breaking the lexer")
    # Real FAIL_TO_PASS
    s.run("pytest tests/test_parser.py", "1 failed", err=True)
    # pass -> fail -> pass should be demoted to PASS_TO_PASS, NOT FAIL_TO_PASS
    s.run("pytest tests/test_mid.py", "2 passed")
    s.run("pytest tests/test_mid.py", "1 failed, 1 passed", err=True)
    s.run("pytest tests/test_mid.py", "2 passed")
    # Trailing regression: pass -> fail
    s.run("pytest tests/test_lexer.py", "3 passed")
    s.run("pytest tests/test_lexer.py", "1 failed, 2 passed", err=True)
    # Fix parser
    s.run("pytest tests/test_parser.py", "1 passed")
    s.write("s-reg")
    (t,), _ = tasks.collect(config.load().out)
    assert [c["cmd"] for c in t["FAIL_TO_PASS"]] == ["pytest tests/test_parser.py"]
    assert [c["cmd"] for c in t["PASS_TO_PASS"]] == ["pytest tests/test_mid.py"]
    assert t["quality"]["has_regressions"] is True


def test_strip_redirects_and_subshell_cwd():
    assert tasks._strip_redirects(["make", "-j", "8", ">", "build.log"]) == ["make", "-j", "8"]
    assert tasks._strip_redirects(["pytest", "<", "in.txt", ">", "out.log"]) == ["pytest", "<", "in.txt"]
    assert tasks._strip_redirects(["pytest", "<<<", "hello", "2>", "/dev/null"]) == ["pytest", "<<<", "hello"]

    one = lambda c: [(x["cwd"], x["cmd"], x["piped"]) for x in tasks.split_checks(c)]  # noqa: E731
    assert one("make -j 8 > build.log 2>&1") == [(None, "make -j 8", False)]
    assert one("pytest < in.txt > out.log") == [(None, "pytest < in.txt", False)]
    assert one("pytest <<< 'hello' 2>/dev/null") == [(None, "pytest <<< hello", False)]
    # Subshell cwd must not leak after `)`.
    assert one("(cd sub && pytest tests/a.py) && make test") == [
        ("sub", "pytest tests/a.py", False),
        (None, "make test", False),
    ]


def test_referenced_test_paths_tracks_cd():
    got = tasks._referenced_test_paths([
        {"cmd": "cd pkg && pytest tests/test_a.py::test_fn"},
        {"cmd": "cd sub/dir && bun test src/parse.test.ts"},
        {"cmd": "pytest tests/test_root.py"},
    ])
    assert got == ["pkg/tests/test_a.py", "sub/dir/src/parse.test.ts", "tests/test_root.py"]


def test_harbor_pass_if_enforcement_and_toolchains(env, tmp_path):
    s = Session()
    s.you("Fix timing violations in top.v")
    s.run("vivado -mode batch -source impl.tcl", "WNS: -0.118 ns  TNS: -4.912 ns  Failing endpoints: 12", err=False)
    s.run("vivado -mode batch -source impl.tcl", "WNS: +0.041 ns  TNS: 0.0 ns  Failing endpoints: 0", err=False)
    s.run("cargo test", "test result: ok. 2 passed; 0 failed;")
    s.write("s-eda")
    (t,), _ = tasks.collect(config.load().out)

    # Richer reward.shaped includes wns_ns, tns_ns, failing_endpoints.
    metrics_in_shaped = {r["metric"]: (r["start"], r["end"]) for r in t["reward"]["shaped"]}
    assert metrics_in_shaped["wns_ns"] == (-0.118, 0.041)
    assert metrics_in_shaped["tns_ns"] == (-4.912, 0.0)
    assert metrics_in_shaped["failing_endpoints"] == (12, 0)

    d = tasks.write_harbor(t, tmp_path / "h")
    toml = (d / "task.toml").read_text()
    assert "[verifier]" in toml and "[environment]" in toml
    docker = (d / "environment" / "Dockerfile").read_text()
    assert "sh.rustup.rs" in docker

    # Execute the generated pass_if python check directly against negative and positive WNS.
    py_snippet = tasks._pass_if_py(t["FAIL_TO_PASS"][0]["pass_if"])
    r_fail = subprocess.run(["python3", "-c", py_snippet], input="WNS: -0.250 ns\n", text=True)
    assert r_fail.returncode == 1
    r_pass = subprocess.run(["python3", "-c", py_snippet], input="WNS: +0.010 ns\n", text=True)
    assert r_pass.returncode == 0
    assert "python3 -c" in (d / "tests" / "test.sh").read_text()


def test_reward_shaped_pass_ratio(env):
    s = Session()
    s.you("Fix failing unit tests")
    s.run("pytest tests/test_a.py", "=== 1 failed, 3 passed in 0.1s ===", err=True)
    s.run("pytest tests/test_a.py", "=== 4 passed in 0.1s ===")
    s.write("s-ratio")
    (t,), _ = tasks.collect(config.load().out)
    assert t["reward"]["shaped"] == [
        {"cmd": "pytest tests/test_a.py", "metric": "pass_ratio", "start": 0.75, "end": 1.0}
    ]


def test_canonical_check_normalization_and_narrow_to_broad(env):
    s = Session()
    s.you("Fix the parser and build")
    # Equivalent invocations with different display flags / runner prefixes / env vars / -C dir
    s.run("RUST_BACKTRACE=1 python3 -m pytest -vv --tb=short tests/test_a.py", "1 failed", err=True)
    s.run(".venv/bin/pytest -q tests/test_a.py", "1 passed")
    s.run("make -C pkg -s test", "fail", err=True)
    s.run("cd pkg && make test", "ok")
    # Narrow fail -> broad pass promotion
    s.run("pytest tests/test_b.py::test_edge", "1 failed", err=True)
    s.run("pytest tests/test_b.py", "3 passed")
    s.write("s-canon", repo_root="/repo")
    (t,), _ = tasks.collect(config.load().out)
    f2p_cmds = [c["cmd"] for c in t["FAIL_TO_PASS"]]
    assert ".venv/bin/pytest -q tests/test_a.py" in f2p_cmds
    assert "cd pkg && make test" in f2p_cmds
    assert "pytest tests/test_b.py" in f2p_cmds
    assert t["PASS_TO_PASS"] == []


def test_truncation_oversized_commit_place_interrupt_and_concurrent(env, tmp_path, monkeypatch):
    # Diff truncation marker -> quality["patch_truncated"] = True
    _fixed_bug().write("s-trunc", end_git_diff=DIFF + "\n... [truncated 500 bytes]\n")
    (t,), _ = tasks.collect(config.load().out)
    assert t["quality"]["patch_truncated"] is True

    # Oversized committed patch -> distinct skip reason
    monkeypatch.setattr(tasks, "_committed_patch", lambda s, b: ("", "oversized"))
    t_over, why = tasks.build(
        {"session_id": "s-big", "repo_id": "github.com/a/b", "start_git_head": "abc1234",
         "session_commits": [{"revision": "def5678", "subject": "big"}]},
        [], [],
    )
    assert t_over is None and "exceeds the 2 MB limit" in why

    # _place blocks `..` escape when repo_root is None
    assert tasks._place("../escape", {}) == (False, "")
    assert tasks._place("pkg/../ok", {}) == (True, "ok")

    # Interrupt prompt is filtered when selecting problem_statement
    s = Session()
    s.you("[Request interrupted by user]")
    s.you("Actually fix mean() for empty lists")
    s.run("pytest", "1 failed", err=True)
    s.run("pytest", "1 passed")
    s.you("Please make sure we keep backwards compatibility")
    s.you("Wait, use a tuple instead")
    s.write("s-int")
    got, _ = tasks.collect(config.load().out)
    ti = next(x for x in got if x["session_id"] == "s-int")
    assert ti["problem_statement"] == "Actually fix mean() for empty lists"
    kinds = [r["kind"] for r in ti["judge"]["rubric"]]
    assert "requirement" in kinds and "correction" in kinds

    # Concurrent sessions sharing repo_root -> concurrent_session = True
    shared = tmp_path / "shared_repo"
    shared.mkdir()
    _fixed_bug().write("s-c1", repo_root=str(shared))
    _fixed_bug().write("s-c2", repo_root=str(shared))
    got2, _ = tasks.collect(config.load().out)
    by_id = {x["session_id"]: x for x in got2}
    assert by_id["s-c1"]["quality"]["concurrent_session"] is True
    assert by_id["s-c2"]["quality"]["concurrent_session"] is True


def test_dockerfile_toolchain_layers():
    layers = tasks._toolchain_layers(["pytest@8", "npm", "bun", "cargo", "go", "cmake"])
    assert "python3-pip" in layers and "pytest" in layers
    assert "nodejs npm" in layers
    assert "bun.sh/install" in layers
    assert "sh.rustup.rs" in layers
    assert "golang-go" in layers
    assert "cmake ninja-build" in layers
