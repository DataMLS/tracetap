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
    cmd = "true || make; grep -qx after state && test ! -f ran && touch ran"
    s.you("Fix the state check so the file contains the intended value.")
    s.run(cmd, err=True)
    s.run(cmd)
    s.write(repo_root=str(root), start_git_head=base, end_git_diff=diff)
    assert cli.main(["tasks", "qa", "--replay", "--yes"]) == 1
    report = json.loads((config.load().out / "tasks/qa.jsonl").read_text())
    assert report["verdict"] == "fail"
    assert any(f["code"] == "flaky" and f["evidence"] == cmd for f in report["findings"])
    assert "gave different pass/fail results" in capsys.readouterr().out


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
