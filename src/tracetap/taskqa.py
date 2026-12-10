"""Audit the participant's prompt and grade the verifier using recorded paired controls."""

import re

from . import replay, tasks, toolruns

_LICENSED = {"vivado", "quartus", "vcs", "xcelium", "questa", "dc_shell", "innovus", "genus", "primetime"}
_SYMBOL = re.compile(r"`[^`]+`|\b[\w/-]+\.[\w]+\b|\b\w+\(\)|\b\w+_\w+\b|\b[A-Z][a-z]+[A-Z]\w*")
_CONTEXT = re.compile(r"\b(the last change|as discussed|above|this|again|same as before)\b", re.I)


def audit(task) -> list[dict]:
    findings = []

    def add(code, severity, message, evidence):
        findings.append(dict(code=code, severity=severity, message=message, evidence=evidence))

    prompt = task["problem_statement"].strip()
    q = task["quality"]
    f2p, p2p = task["FAIL_TO_PASS"], task["PASS_TO_PASS"]
    checks = f2p + p2p
    if len(prompt) < 40:
        add("short_prompt", "warn", "Read the prompt alone. It may need more detail.", prompt)
    if not _SYMBOL.search(prompt):
        if _CONTEXT.search(prompt):
            add("missing_context", "warn", "The prompt refers to context the participant cannot see.", prompt)
        programs = [replay._program(c["cmd"]) for c in checks]
        if not (re.search(r"\b(error|exception|traceback|crash(?:es)?|\w+Error)\b", prompt, re.I)
                or any(p and re.search(rf"\b{re.escape(p)}\b", prompt) for p in programs)):
            add("no_anchor", "warn", "Name a file, symbol, command or error the participant can find.", prompt)
    if q.get("possible_leak") or tasks._leaks(prompt, task["patch"]):
        add("possible_leak", "fail", "Compare the prompt with added patch lines. The prompt may disclose the fix.", prompt)
    extra = [r for r in task.get("judge", {}).get("rubric", []) if r["kind"] in ("correction", "requirement")
             and r["text"].casefold() not in prompt.casefold()]
    if extra:
        add("missing_requirements", "warn", "Compare these follow-ups with the participant's first message.", extra)
    if q.get("patch_redacted"):
        add("patch_redacted", "fail", "The reference diff contains a redaction. Applying it cannot reproduce the answer.", "quality.patch_redacted")
    required = task["environment"]["requires"]
    for tool in required:
        if "@" not in tool:
            add("unversioned_tool", "info", "No version was recorded for this tool.", tool)
    names = {t.partition("@")[0] for t in required}
    for c in checks:
        for _, argv in toolruns._simple_commands(c["cmd"]):
            names.update(p for p, _ in toolruns._programs(argv))
    for tool in sorted(names & _LICENSED):
        add("licensed_tool", "info", "This check needs a licensed tool. The trainer must supply it.", tool)
    if not p2p:
        add("no_pass_to_pass", "warn", "Run a regression check that passes before and after the patch.", "PASS_TO_PASS is empty")
    if len(f2p) == 1:
        c = f2p[0]
        if (c.get("category") in ("build", "lint") and not any(c.get("metrics", {}).values())
                and not re.search(r"\b(tests?|check|pytest|ctest|sim|synth|timing)\b", c["cmd"], re.I)):
            add("weak_grading", "warn", "A compile or lint check alone can reward a broken implementation.", c["cmd"])
    duplicates = {c["cmd"].strip() for c in f2p} & {c["cmd"].strip() for c in p2p}
    for cmd in sorted(duplicates):
        add("overlap", "fail", "This command must both pass and fail at the start.", cmd)
    for c in checks:
        if re.search(r"--seed\b|\bSEED=|\$\(\s*date\b|\$RANDOM\b", c["cmd"]):
            add("nondeterminism", "info", "Repeat the check and confirm its seed or time dependence is intentional.", c["cmd"])

    result = q.get("replay", {})
    verdict = result.get("verdict")
    controls = {
        "verified": ("info", "The empty submission failed the target checks and the oracle-assisted solution passed."),
        "start_passes": ("fail", "An empty submission passes a check intended to reject it."),
        "solution_fails": ("fail", "The verifier rejects the oracle-assisted reference answer."),
        "broken_pass_to_pass": ("fail", "A regression check failed on the start or solved state."),
        "toolchain_missing": ("warn", "Install the missing tool and replay both controls."),
        "error": ("warn", "Replay could not establish both controls for every check."),
    }
    if verdict in controls:
        severity, message = controls[verdict]
        evidence = [r["cmd"] for phase in ("start", "solved") for r in result.get(phase, [])
                    if r["passed"] != (r["expected"] == "pass")]
        add(verdict, severity, message, evidence or result.get("message") or result.get("skipped") or verdict)
    else:
        add("not_replayed", "warn", "Not replayed. Run both controls to check the verifier.", "quality.replay")
    solved = {r["cmd"]: r["passed"] for r in result.get("solved", [])}
    for r in result.get("repeat", []):
        if r["passed"] != solved.get(r["cmd"]):
            add("flaky", "fail", "Running the same solved check twice gave different pass/fail results.", r["cmd"])
    return findings


def record(task):
    findings = audit(task)
    severities = {f["severity"] for f in findings}
    verdict = next((s for s in ("fail", "warn") if s in severities), "pass")
    task["quality"]["qa"] = {"verdict": verdict, "findings": findings, "at": replay.now()}
    print(f"  {_MARK[verdict]} {task['instance_id']}  {verdict}")
    for f in findings:
        print(f"      {_MARK[f['severity']]} {f['message']}{_evidence(f['evidence'])}")
    return verdict


_MARK = {"pass": "✓", "info": "·", "warn": "!", "fail": "✗"}


def _evidence(e) -> str:
    """The evidence on one short line: a follow-up's text, a command, a tool."""
    if isinstance(e, list):
        e = "; ".join(x["text"] if isinstance(x, dict) and "text" in x else str(x) for x in e)
    e = " ".join(str(e).split())
    return f"  [{e[:117] + '…' if len(e) > 118 else e}]" if e else ""
