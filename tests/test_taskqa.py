import json

import pytest

from test_replay import repo  # noqa: F401
from test_tasks import Session, _fixed_bug
from test_tracetap import env  # noqa: F401
from tracetap import cli, config, taskqa, tasks


@pytest.fixture
def task(env):
    _fixed_bug().write()
    (t,), _ = tasks.collect(config.load().out)
    t["problem_statement"] = "Fix mean() so it handles a list containing no elements."
    t["environment"]["requires"] = ["pytest@8", "make@4"]
    t["quality"]["replay"] = {"verdict": "verified"}
    return t


def codes(task):
    return {f["code"]: f for f in taskqa.audit(task)}


def test_participant_prompt_and_followups(task):
    task["problem_statement"] = "Do this again."
    task["judge"]["rubric"] = [{"turn": 1, "kind": "requirement", "text": "Keep the existing API."},
                               {"turn": 2, "kind": "approval", "text": "nice"}]
    got = codes(task)
    assert set(got) == {"short_prompt", "missing_context", "no_anchor", "missing_requirements", "verified"}
    assert got["missing_requirements"]["evidence"] == task["judge"]["rubric"][:1]
    task["problem_statement"] = "Fix this in mean.py. Keep the existing API."
    assert set(codes(task)) == {"verified"}


def test_leak_and_feasibility(task):
    task["problem_statement"] += " Use return total / max(n, 1)  # empty input"
    task["environment"]["requires"] = ["vivado", "yosys@0.6"]
    task["quality"]["patch_redacted"] = True
    got = codes(task)
    assert {k: f["severity"] for k, f in got.items()} == {
        "possible_leak": "fail", "patch_redacted": "fail", "unversioned_tool": "info",
        "licensed_tool": "info", "verified": "info"}
    assert got["licensed_tool"]["evidence"] == "vivado"
    task["problem_statement"] = "Fix the handling of empty inputs in mean.py."
    task["quality"]["possible_leak"] = True
    assert "possible_leak" in codes(task)


def test_grading(task):
    c = task["FAIL_TO_PASS"][0]
    c.update(cmd="SEED=3 make lint", category="build", metrics={"start": {}, "end": {}})
    task["PASS_TO_PASS"] = []
    assert set(codes(task)) == {"no_pass_to_pass", "weak_grading", "nondeterminism", "verified"}
    task["PASS_TO_PASS"].append(c.copy())
    assert codes(task)["overlap"]["severity"] == "fail"
    c["cmd"] = "make test"
    assert "weak_grading" not in codes(task)


@pytest.mark.parametrize("control,code,verdict", [
    (None, "not_replayed", "warn"), ("verified", "verified", "pass"),
    ("start_passes", "start_passes", "fail"), ("solution_fails", "solution_fails", "fail"),
    ("broken_pass_to_pass", "broken_pass_to_pass", "fail"),
    ("toolchain_missing", "toolchain_missing", "warn"), ("error", "error", "warn"),
])
def test_controls_roll_up(task, control, code, verdict):
    task["quality"]["replay"] = {"verdict": control}
    assert set(codes(task)) == {code}
    assert taskqa.record(task) == verdict
    assert task["quality"]["qa"]["at"]


def test_qa_flaky_controls(env, repo, capsys):
    root, base, diff = repo
    s = Session()
    cmd = "make flaky"  # passes once on the solved state, then fails: it leaves a file behind
    s.you("Fix the state check so the file contains the intended value.")
    s.run(cmd, err=True)
    s.run(cmd)
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    assert cli.main(["tasks", "qa", "--replay", "--yes"]) == 1
    report = json.loads((config.load().out / "tasks/qa.jsonl").read_text())
    assert report["verdict"] == "fail"
    assert any(f["code"] == "flaky" and f["evidence"] == cmd for f in report["findings"])
    assert "Flaky" in capsys.readouterr().out


def test_qa_reads_the_exported_prompt(env):
    _fixed_bug().write()
    out = config.load().out
    tasks.run(out)
    (t,), _ = tasks.collect(out)
    path = tasks.task_path(out, t)
    t["problem_statement"] = "As discussed above."
    path.write_text(json.dumps(t))
    assert cli.main(["tasks", "qa", "--out", str(out)]) == 0
    saved = json.loads(path.read_text())
    assert saved["problem_statement"] == "As discussed above."
    assert "missing_context" in {f["code"] for f in saved["quality"]["qa"]["findings"]}


# --- Tier 1: test-file diffs, unreviewed follow-ups, Harbor test isolation ----------------------------------

def test_tier1_tests_in_patch_and_followups(task):
    new_test = (
        "diff --git a/tests/test_new.py b/tests/test_new.py\n"
        "new file mode 100644\n--- /dev/null\n+++ b/tests/test_new.py\n@@ -0,0 +1 @@\n+assert True\n"
    )
    mod_test = (
        "diff --git a/tests/test_mean.py b/tests/test_mean.py\n"
        "--- a/tests/test_mean.py\n+++ b/tests/test_mean.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    task["patch"] += new_test + mod_test
    task["FAIL_TO_PASS"] = [{"cmd": "pytest tests/test_new.py", "category": "test", "tools": ["pytest"], "metrics": {}}]
    task["followups"] = ["nice!", "Also handle tuples and generators cleanly."]
    got = codes(task)
    assert got["new_test_in_patch"]["severity"] == "fail"
    assert got["new_test_in_patch"]["evidence"] == ["tests/test_new.py"]
    assert got["tests_in_patch"]["severity"] == "warn"
    assert got["tests_in_patch"]["evidence"] == ["tests/test_mean.py"]
    assert got["unreviewed_followups"]["severity"] == "warn"
    assert got["unreviewed_followups"]["evidence"] == ["Also handle tuples and generators cleanly."]


def test_harbor_isolates_test_patch_and_protects_tests(env, tmp_path):
    from test_tasks import DIFF

    test_diff = (
        "diff --git a/tests/test_mean.py b/tests/test_mean.py\n"
        "--- a/tests/test_mean.py\n+++ b/tests/test_mean.py\n@@ -1 +1 @@\n-assert mean([]) == 1\n+assert mean([]) == 0\n"
    )
    _fixed_bug().write("s1", end_git_diff=DIFF + test_diff)
    out = config.load().out
    assert tasks.run(out, harbor=tmp_path / "h") == 0
    (d,) = (tmp_path / "h").iterdir()
    assert (d / "solution" / "solution.diff").read_text() == DIFF
    assert (d / "tests" / "test.diff").read_text() == test_diff
    test_sh = (d / "tests" / "test.sh").read_text()
    assert "git checkout HEAD -- tests/test_mean.py" in test_sh
    assert 'git apply "$(dirname "$0")/test.diff"' in test_sh


def test_is_test_path_covers_software_and_eda():
    assert tasks.is_test_path("tests/test_mean.py")
    assert tasks.is_test_path("pkg/src/parse.test.ts")
    assert tasks.is_test_path("rtl/alu_tb.sv")
    assert tasks.is_test_path("tb/top.v")
    assert not tasks.is_test_path("src/mean.py")
    assert not tasks.is_test_path("rtl/alu.sv")


# --- Tier 2: blind-first two-pass LLM semantic audit --------------------------------------------------------

def test_tier2_blind_first_llm_audit(task):
    from tracetap import qa_llm

    seen_calls = []

    def fake_llm(system: str, user: str) -> str:
        seen_calls.append((system, user))
        if len(seen_calls) == 1:
            # Pass 1 must be strictly blind: no patch, no FAIL_TO_PASS, no followups.
            payload = json.loads(user)
            assert "problem_statement" in payload
            assert "reference_patch" not in payload
            assert "FAIL_TO_PASS" not in payload
            assert "hidden_followups" not in payload
            return json.dumps({
                "explicit_requirements": ["mean() handles empty lists without crashing"],
                "implicit_assumptions": ["returns 0 for empty list"],
                "ambiguities": ["return value on empty input not stated"],
            })
        payload = json.loads(user)
        assert payload["blind_spec"]["explicit_requirements"] == ["mean() handles empty lists without crashing"]
        assert "reference_patch" in payload and "FAIL_TO_PASS" in payload
        return "```json\n" + json.dumps({
            "findings": [
                {
                    "code": "too_narrow",
                    "severity": "fail",
                    "message": "Test asserts private helper _safe_div() name not mentioned in prompt.",
                    "evidence": "test_mean.py: assert _safe_div(0, 0) == 0",
                    "root_cause": "Prompt only asks to fix mean(), not to define _safe_div().",
                },
                {
                    "code": "not_a_valid_code",
                    "severity": "warn",
                    "message": "should be ignored",
                },
            ]
        }) + "\n```"

    res = qa_llm.audit_llm(task, llm=fake_llm)
    assert len(seen_calls) == 2
    assert len(res["findings"]) == 1
    f = res["findings"][0]
    assert f["code"] == "too_narrow" and f["severity"] == "fail" and f["source"] == "llm"
    assert taskqa.record(task, llm_audit=res) == "fail"
    assert task["quality"]["qa"]["llm"]["spec"]["explicit_requirements"]
    assert any(x["code"] == "too_narrow" for x in task["quality"]["qa"]["findings"])


def test_tier2_missing_api_key_fails_cleanly(env, monkeypatch, capsys):
    for var in ("TRACETAP_QA_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    _fixed_bug().write()
    assert cli.main(["tasks", "qa", "--llm"]) == 1
    assert "No LLM API key found" in capsys.readouterr().out


# --- Tier 3: execution-verified mutation and alternative-solution probes ------------------------------------

def test_tier3_mutation_probe_kills_strong_and_flags_weak(env, repo):
    from tracetap import qa_probes

    root, base, diff = repo
    s = Session()
    s.you("Fix the state file so it contains after.")
    s.run("make test", err=True)
    s.run("make test")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    (t,), _ = tasks.collect(config.load().out)

    # Strong check: `grep -qx after state` kills the perturbed `+after_mutated` mutant.
    t["FAIL_TO_PASS"][0]["cmd"] = "grep -qx after state"
    strong = qa_probes.probe_mutants(t)
    assert strong["killed"] == 1 and not strong["survived"] and strong["mutation_score"] == 1.0
    assert not strong["findings"]

    # Weak check: `grep -q after state` lets `+after_mutated` survive!
    t["FAIL_TO_PASS"][0]["cmd"] = "grep -q after state"
    weak = qa_probes.probe_mutants(t)
    assert len(weak["survived"]) == 1 and weak["mutation_score"] == 0.0
    assert weak["findings"][0]["code"] == "mutant_survived" and weak["findings"][0]["severity"] == "warn"


def test_tier3_alternative_solution_probe(env, repo):
    from tracetap import qa_probes

    root, base, diff = repo
    s = Session()
    s.you("Update the state file so it is non-empty and no longer says before.")
    s.run("make test", err=True)
    s.run("make test")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    (t,), _ = tasks.collect(config.load().out)
    t["FAIL_TO_PASS"][0]["cmd"] = "grep -qx after state"

    alt_diff = "diff --git a/state b/state\n--- a/state\n+++ b/state\n@@ -1 +1 @@\n-before\n+done\n"

    # Case 1: Alternative patch fails and judge classifies it as too_narrow -> fail finding.
    calls = []

    def llm_too_narrow(system: str, user: str) -> str:
        calls.append(user)
        if len(calls) == 1:
            return json.dumps({"patch": alt_diff})
        return json.dumps({
            "classification": "too_narrow",
            "message": "Verifier requires exact string 'after' even though prompt did not specify it.",
            "root_cause": "Prompt only asked for a non-empty value other than 'before'.",
        })

    res = qa_probes.probe_alternative(t, llm_too_narrow)
    assert res["status"] == "too_narrow"
    assert res["findings"][0]["code"] == "alt_solution_rejected"
    assert res["findings"][0]["severity"] == "fail"

    # Case 2: Alternative patch passes -> clean passed status, no findings.
    def llm_passes(system: str, user: str) -> str:
        return json.dumps({"patch": diff})

    res_ok = qa_probes.probe_alternative(t, llm_passes)
    assert res_ok["status"] == "passed" and not res_ok["findings"]


def test_cli_probes_records_mutation_score(env, repo, capsys):
    root, base, diff = repo
    s = Session()
    s.you("Fix the state file so make test passes.")
    s.run("make test", err=True)
    s.run("make test")
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    assert cli.main(["tasks", "qa", "--probes", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Mutation score: 1/1 killed (100%)" in out
    report = json.loads((config.load().out / "tasks/qa.jsonl").read_text())
    assert report["probes"]["mutants"]["mutation_score"] == 1.0


def test_taskqa_surfaces_new_quality_flags_and_prompt_synthesis(task):
    from tracetap import qa_llm

    task["quality"]["patch_truncated"] = True
    task["quality"]["has_regressions"] = True
    task["quality"]["concurrent_session"] = True
    got = codes(task)
    assert got["patch_truncated"]["severity"] == "fail"
    assert got["has_regressions"]["severity"] == "warn"
    assert got["concurrent_session"]["severity"] == "warn"

    task["followups"] = ["Also return 0 for empty input instead of raising."]
    synthesized = qa_llm.synthesize_prompt(
        task,
        lambda sys, usr: json.dumps({"problem_statement": "Fix mean() to return 0 for an empty list."}),
    )
    assert synthesized == "Fix mean() to return 0 for an empty list."
    # If the model leaks a line of the fix, synthesize_prompt rejects it.
    leaked = qa_llm.synthesize_prompt(
        task,
        lambda sys, usr: json.dumps({"problem_statement": "Use return total / max(n, 1)  # empty input"}),
    )
    assert leaked is None
