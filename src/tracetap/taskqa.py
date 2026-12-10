"""Audit the participant's prompt and grade the verifier using recorded paired controls."""

import re

from . import replay, tasks, toolruns

_LICENSED = {"vivado", "quartus", "vcs", "xcelium", "questa", "dc_shell", "innovus", "genus", "primetime"}
_SYMBOL = re.compile(r"`[^`]+`|\b[\w/-]+\.[\w]+\b|\b\w+\(\)|\b\w+_\w+\b|\b[A-Z][a-z]+[A-Z]\w*")
_CONTEXT = re.compile(r"\b(the last change|as discussed|above|this|again|same as before)\b", re.I)
_APPROVAL = re.compile(r"^\s*(nice|great|lgtm|thanks|thank you|ok|okay|yes|looks good|done|cool|perfect|ship it)[.! ]*$", re.I)


def audit(task) -> list[dict]:
    findings = []

    def add(code, severity, message, evidence, **extra_fields):
        findings.append(dict(code=code, severity=severity, message=message, evidence=evidence, **extra_fields))

    prompt = task["problem_statement"].strip()
    q = task["quality"]
    f2p, p2p = task["FAIL_TO_PASS"], task["PASS_TO_PASS"]
    checks = f2p + p2p
    if len(prompt) < 40:
        add("short_prompt", "warn", "The prompt is very short: read alone, it may not say enough.", prompt)
    if not _SYMBOL.search(prompt):
        if m := _CONTEXT.search(prompt):
            add("missing_context", "warn", "The prompt leans on context the participant won't have.", f'"{m[0]}"')
        programs = [replay._program(c["cmd"]) for c in checks]
        if not (re.search(r"\b(error|exception|traceback|crash(?:es)?|\w+Error)\b", prompt, re.I)
                or any(p and re.search(rf"\b{re.escape(p)}\b", prompt) for p in programs)):
            add("no_anchor", "warn", "The prompt names no file, symbol, command or error to start from.", "")
    if q.get("possible_leak") or tasks._leaks(prompt, task["patch"]):
        add("possible_leak", "fail", "The prompt contains a line of the fix.", prompt)
    extra = [r for r in task.get("judge", {}).get("rubric", []) if r["kind"] in ("correction", "requirement")
             and r["text"].casefold() not in prompt.casefold()]
    if extra:
        add("missing_requirements", "warn", "A later message adds a requirement the prompt doesn't state.", extra)
    flagged_texts = {r["text"].casefold() for r in extra}
    unreviewed = [m.strip() for m in task.get("followups", [])
                  if len(m.strip()) >= 12 and not _APPROVAL.match(m)
                  and m.strip().casefold() not in prompt.casefold()
                  and m.strip().casefold() not in flagged_texts]
    if unreviewed:
        add("unreviewed_followups", "warn", "Later user messages aren't in the prompt and may add hidden requirements.", unreviewed)
    if q.get("patch_redacted"):
        add("patch_redacted", "fail", "A secret was redacted inside the reference diff, so it won't apply.", "")
    if q.get("patch_truncated"):
        add("patch_truncated", "fail", "The reference diff was truncated, so it won't apply cleanly.", "")
    if q.get("has_regressions"):
        add("has_regressions", "warn", "A check that passed earlier failed at the end of the session.", "")
    if q.get("concurrent_session"):
        add("concurrent_session", "warn", "Another session ran concurrently in the same repository; diffs or commits may overlap.", "")
    diff_files = tasks.parse_diff(task.get("patch", "")) + tasks.parse_diff(task.get("patch_uncommitted", ""))
    new_tests = sorted({f["path"] for f in diff_files if f["is_test"] and f["is_new"]})
    mod_tests = sorted({f["path"] for f in diff_files if f["is_test"] and not f["is_new"]})
    if new_tests:
        referenced_paths = set(tasks._referenced_test_paths(f2p))
        f2p_cmds = " ".join(c["cmd"] for c in f2p)
        referenced = [p for p in new_tests if p in referenced_paths or p in f2p_cmds]
        if referenced:
            add("new_test_in_patch", "fail",
                "FAIL_TO_PASS runs a test file created by the patch (start failed only because the file didn't exist).", referenced)
        else:
            add("new_test_in_patch", "warn", "The reference patch creates a new test file.", new_tests)
    if mod_tests:
        add("tests_in_patch", "warn", "The reference patch modifies test files (split or isolate tests from the agent workspace).", mod_tests)
    required = task["environment"]["requires"]
    for tool in required:
        if "@" not in tool:
            add("unversioned_tool", "info", "No version was recorded for this tool.", tool)
    names = {t.partition("@")[0] for t in required}
    for c in checks:
        for _, argv in toolruns._simple_commands(c["cmd"]):
            names.update(p for p, _ in toolruns._programs(argv))
    for tool in sorted(names & _LICENSED):
        add("licensed_tool", "info", "Needs a licensed tool, which the trainer must supply.", tool)
    if not p2p:
        add("no_pass_to_pass", "warn", "No check guards against breaking what already worked (PASS_TO_PASS is empty).", "")
    if len(f2p) == 1:
        c = f2p[0]
        if (c.get("category") in ("build", "lint") and not any(c.get("metrics", {}).values())
                and not re.search(r"\b(tests?|check|pytest|ctest|sim|synth|timing)\b", c["cmd"], re.I)):
            add("weak_grading", "warn", "The only check is a build: a solution can compile and still be wrong.", c["cmd"])
    duplicates = {c["cmd"].strip() for c in f2p} & {c["cmd"].strip() for c in p2p}
    for cmd in sorted(duplicates):
        add("overlap", "fail", "The same command is expected both to fail and to pass at the start.", cmd)
    for c in checks:
        if re.search(r"--seed\b|\bSEED=|\$\(\s*date\b|\$RANDOM\b", c["cmd"]):
            add("nondeterminism", "info", "The check takes a seed or the time: confirm it gives the same result each run.", c["cmd"])

    result = q.get("replay", {})
    verdict = result.get("verdict")
    controls = {
        "verified": ("info", "Replay: doing nothing fails the target checks; the reference solution passes them."),
        "start_passes": ("fail", "Replay: doing nothing already passes a check that should fail."),
        "solution_fails": ("fail", "Replay: the reference solution doesn't pass the checks."),
        "broken_pass_to_pass": ("fail", "Replay: a check that should always pass failed."),
        "toolchain_missing": ("warn", "Not replayed here: a tool the checks need isn't installed."),
        "error": ("warn", "Replay couldn't run both controls."),
    }
    if verdict in controls:
        severity, message = controls[verdict]
        evidence = [r["cmd"] for phase in ("start", "solved") for r in result.get(phase, [])
                    if r["passed"] != (r["expected"] == "pass")]
        add(verdict, severity, message, result.get("message") or evidence or result.get("skipped") or "")
    else:
        add("not_replayed", "warn", "Not replayed yet: run `tracetap tasks replay` to prove the checks.", "")
    solved = {r["cmd"]: r["passed"] for r in result.get("solved", [])}
    for r in result.get("repeat", []):
        if r["passed"] != solved.get(r["cmd"]):
            add("flaky", "fail", "Flaky: the same check gave different results on two runs of the solved state.", r["cmd"])
    return findings


def record(task, *, llm_audit: dict | None = None, probes: dict | None = None):
    findings = audit(task)
    qa_block: dict = {"at": replay.now()}
    if llm_audit is not None:
        findings.extend(llm_audit.get("findings") or [])
        qa_block["llm"] = {
            "provider": llm_audit.get("provider"),
            "model": llm_audit.get("model"),
            "spec": llm_audit.get("spec"),
        }
    if probes is not None:
        findings.extend(probes.get("findings") or [])
        qa_block["probes"] = {
            "mutants": {k: v for k, v in (probes.get("mutants") or {}).items() if k != "findings"},
            "alternative": ({k: v for k, v in probes["alternative"].items() if k != "findings"}
                            if probes.get("alternative") is not None else None),
        }
    severities = {f["severity"] for f in findings}
    verdict = next((s for s in ("fail", "warn") if s in severities), "pass")
    qa_block["verdict"] = verdict
    qa_block["findings"] = findings
    task["quality"]["qa"] = qa_block
    print(f"  {_MARK[verdict]} {task['instance_id']}  {verdict}")
    for f in findings:
        print(f"      {_MARK[f['severity']]} {f['message']}{_evidence(f['evidence'])}")
    if probes is not None:
        m = probes.get("mutants") or {}
        if m.get("mutation_score") is not None:
            print(f"      · Mutation score: {m['killed']}/{m['killed'] + len(m['survived'])} killed ({m['mutation_score']:.0%})")
        alt = probes.get("alternative")
        if alt is not None:
            print(f"      · Alternative-solution probe: {alt.get('status')}")
    return verdict


_MARK = {"pass": "✓", "info": "·", "warn": "!", "fail": "✗"}


def _evidence(e) -> str:
    """The evidence on one short line: a follow-up's text, a command, a tool."""
    if isinstance(e, list):
        e = "; ".join(x["text"] if isinstance(x, dict) and "text" in x else str(x) for x in e)
    e = " ".join(str(e).split())
    return f"  [{e[:117] + '…' if len(e) > 118 else e}]" if e else ""
