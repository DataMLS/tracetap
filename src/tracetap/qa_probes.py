"""Tier 3 QA: execution-verified probes (mutation testing + blind alternative-solution probe).

Modeled on TVB Level 2 (execution-verified proofs), yug-space/task-qa's discriminating controls,
and UTBoost / PatchDiff:
  1. Mutation probe (deterministic, no LLM needed): applies partial or minimally mutated versions
     of the reference patch in fresh workdirs. If a mutant still passes FAIL_TO_PASS, the verifier
     is proven too weak (false positive risk).
  2. Alternative-solution probe (when an LLM client is provided): generates a blind fix from ONLY
     problem_statement + starting files, executes it against the verifier, and judges any failure
     to catch execution-verified too-narrow / too-wide test defects.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from . import qa_llm, replay, tasks
from .redact import redact

# Ordered (pattern, replacement, label) rules applied to single added lines (`+...`) in a unified diff.
# Each rule preserves the line count so hunk headers remain valid git diffs.
_LINE_MUTATIONS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"(?<![<>!=])>=(?!=)"), ">", "flip >= to >"),
    (re.compile(r"(?<![<>!=])<=(?!=)"), "<", "flip <= to <"),
    (re.compile(r"(?<![<>!=])==(?!=)"), "!=", "flip == to !="),
    (re.compile(r"!="), "==", "flip != to =="),
    (re.compile(r"\bTrue\b"), "False", "flip True to False"),
    (re.compile(r"\bFalse\b"), "True", "flip False to True"),
    (re.compile(r"\btrue\b"), "false", "flip true to false"),
    (re.compile(r"\bfalse\b"), "true", "flip false to true"),
    (re.compile(r"\band\b"), "or", "flip and to or"),
    (re.compile(r"\bor\b"), "and", "flip or to and"),
    (re.compile(r"&&"), "||", "flip && to ||"),
    (re.compile(r"\|\|"), "&&", "flip || to &&"),
    (re.compile(r"\bmax\("), "min(", "flip max() to min()"),
    (re.compile(r"\bmin\("), "max(", "flip min() to max()"),
    (re.compile(r"(?<![\w.])1(?![\w.])"), "0", "flip literal 1 to 0"),
    (re.compile(r"(?<![\w.])0(?![\w.])"), "1", "flip literal 0 to 1"),
]


def generate_mutants(patch: str, max_mutants: int = 5) -> list[dict]:
    """Generate up to `max_mutants` valid unified-diff mutants of the code portion of `patch`."""
    if not patch or not patch.strip() or max_mutants <= 0:
        return []
    code_patch, _ = tasks.split_patch(patch)
    target = code_patch if code_patch.strip() else patch
    files = tasks.parse_diff(target)
    mutants: list[dict] = []
    seen: set[str] = {target}

    def add(kind: str, label: str, mutated: str) -> bool:
        if mutated in seen or len(mutants) >= max_mutants:
            return False
        seen.add(mutated)
        mutants.append({"kind": kind, "label": label, "patch": mutated})
        return True

    # Strategy 1: drop one file at a time from a multi-file patch (valid partial patch).
    if len(files) >= 2:
        for idx, dropped in enumerate(files):
            partial = "".join(f["text"] for i, f in enumerate(files) if i != idx)
            if partial.strip():
                add("drop_file", f"omit {dropped['path']}", partial)
                if len(mutants) >= max_mutants:
                    return mutants

    # Strategy 2: single-line operator/literal mutations on added lines (preserves hunk line counts).
    lines = target.splitlines(keepends=True)
    added_indices = [i for i, l in enumerate(lines) if l.startswith("+") and not l.startswith("+++")]
    for i in added_indices:
        body = lines[i][1:]
        stripped = body.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*")):
            continue
        for pat, repl, desc in _LINE_MUTATIONS:
            new_body, count = pat.subn(repl, body, count=1)
            if count and new_body != body:
                mutated = "".join(lines[:i] + ["+" + new_body] + lines[i + 1:])
                add("operator_flip", f"{desc}: {stripped[:60]}", mutated)
                if len(mutants) >= max_mutants:
                    return mutants
                break  # at most one operator mutation per added line for diversity

    # Strategy 3: fallback value perturbation if no code-operator mutant matched (e.g., data/config line).
    if not mutants and added_indices:
        i = added_indices[0]
        raw = lines[i][1:]
        nl = "\n" if raw.endswith("\n") else ""
        core = raw.rstrip("\r\n")
        if core.strip():
            mutated = "".join(lines[:i] + [f"+{core}_mutated{nl}"] + lines[i + 1:])
            add("value_flip", f"perturb added line: {core.strip()[:60]}", mutated)

    return mutants


def _execute_patch(task: dict, candidate_patch: str, runner, timeout: int, *, f2p_only: bool = False) -> dict:
    """Apply `candidate_patch` (preserving the task's original test patch) on a fresh start workdir and run checks."""
    checks = list(replay._checks(task))
    if f2p_only:
        checks = [(i, c, f2p) for i, c, f2p in checks if f2p]
    if not checks:
        return {"applied": False, "missing_tool": False, "error": "no runnable checks", "checks": [], "passed_all": False}

    # Always grade candidate code patches against the original task's test patch (never let candidate edit tests).
    cand_code, _ = tasks.split_patch(candidate_patch)
    _, orig_test_patch = tasks.split_patch(task.get("patch") or "")
    _, orig_uncomm_test = tasks.split_patch(task.get("patch_uncommitted") or "")
    combined_patch = (cand_code or candidate_patch)
    if orig_test_patch:
        combined_patch = combined_patch.rstrip("\n") + "\n" + orig_test_patch
    probe_task = {**task, "patch": combined_patch, "patch_uncommitted": orig_uncomm_test}
    rows = []
    try:
        with tempfile.TemporaryDirectory() as tmp, runner.prepare(probe_task, Path(tmp), timeout) as base:
            with runner.workdir(probe_task, base, timeout, solved=True) as cwd:
                for _, c, _ in checks:
                    for tool in replay._programs(c["cmd"]):
                        if not runner.available(cwd, tool, timeout):
                            return {"applied": False, "missing_tool": True, "error": f"toolchain missing: {tool}",
                                    "checks": rows, "passed_all": False}
                for i, c, f2p in checks:
                    row = replay._observe(
                        runner, cwd, i, c["cmd"], "pass", timeout,
                        category=c.get("category"), pass_if=c.get("pass_if"),
                    )
                    if row["exit_code"] == 127:
                        return {"applied": False, "missing_tool": True, "error": f"command not found in `{c['cmd']}`",
                                "checks": rows, "passed_all": False}
                    row["f2p"] = f2p
                    rows.append(row)
    except (RuntimeError, OSError, ValueError) as exc:
        return {"applied": False, "missing_tool": False, "error": str(exc), "checks": rows, "passed_all": False}

    return {"applied": True, "missing_tool": False, "error": "", "checks": rows, "passed_all": all(r["passed"] for r in rows)}


def probe_mutants(task: dict, runner=None, *, timeout: int = 300, max_mutants: int = 5) -> dict:
    """Run deterministic mutation probes against FAIL_TO_PASS to detect weak verifiers."""
    if task.get("quality", {}).get("patch_redacted") or task.get("quality", {}).get("patch_truncated"):
        return {"total": 0, "killed": 0, "survived": [], "skipped": 0, "mutation_score": None, "findings": []}
    runner = runner or replay.LocalRunner()
    mutants = generate_mutants(task.get("patch") or "", max_mutants=max_mutants)
    killed, skipped = 0, 0
    survived: list[dict] = []

    for m in mutants:
        res = _execute_patch(task, m["patch"], runner, timeout, f2p_only=True)
        if not res["applied"] or res.get("missing_tool"):
            skipped += 1
        elif res["passed_all"]:
            survived.append({"kind": m["kind"], "label": m["label"]})
        else:
            killed += 1

    evaluated = killed + len(survived)
    score = round(killed / evaluated, 3) if evaluated else None
    findings = []
    if survived:
        labels = [s["label"] for s in survived]
        findings.append({
            "code": "mutant_survived",
            "severity": "warn",
            "message": f"Weak verifier: {len(survived)}/{evaluated} mutated patch(es) still passed FAIL_TO_PASS.",
            "evidence": labels,
            "root_cause": "A minimally mutated or partial version of the reference patch satisfied all target checks.",
            "source": "probe",
        })
    return {
        "total": len(mutants),
        "killed": killed,
        "survived": survived,
        "skipped": skipped,
        "mutation_score": score,
        "findings": findings,
    }


def _start_files_for_patch(task: dict) -> dict[str, str]:
    """Read the starting contents of files touched by the non-test reference patch."""
    root = task.get("environment", {}).get("repo_root")
    base = task.get("base_commit") or ""
    if not root or not Path(root).is_dir() or not qa_llm._COMMIT.fullmatch(base):
        return {}
    code_patch, _ = tasks.split_patch(task.get("patch") or "")
    files = tasks.parse_diff(code_patch or task.get("patch") or "")
    out: dict[str, str] = {}
    budget = 16_000
    for f in files:
        if f["is_new"] or budget <= 0:
            continue
        body = qa_llm._git_out(root, ["show", f"{base}:{f['path']}"])
        if body:
            body = redact(body) or ""
            chunk = body[:min(len(body), budget, 6000)]
            out[f["path"]] = chunk
            budget -= len(chunk)
    return out


def probe_alternative(task: dict, llm: qa_llm.LLMCallable, runner=None, *, timeout: int = 300) -> dict:
    """Generate a blind alternative patch from problem_statement, execute it, and judge failures."""
    if task.get("quality", {}).get("patch_redacted") or task.get("quality", {}).get("patch_truncated"):
        return {"status": "skipped", "findings": []}
    runner = runner or replay.LocalRunner()
    start_files = _start_files_for_patch(task)
    alt_patch = qa_llm.generate_alt_patch(task, llm, start_files)
    if not alt_patch:
        return {"status": "empty", "findings": []}

    res = _execute_patch(task, alt_patch, runner, timeout, f2p_only=False)
    if res.get("missing_tool"):
        return {"status": "toolchain_missing", "error": res["error"], "findings": []}
    if not res["applied"]:
        return {"status": "unapplicable", "error": res["error"], "findings": []}
    if res["passed_all"]:
        return {"status": "passed", "findings": []}

    failed = [r for r in res["checks"] if not r["passed"]]
    verdict = qa_llm.judge_alt_failure(task, llm, alt_patch, failed)
    findings = []
    if verdict["classification"] in ("too_narrow", "too_wide"):
        findings.append({
            "code": "alt_solution_rejected",
            "severity": "fail",
            "message": verdict["message"] or f"Alternative valid solution rejected ({verdict['classification']}).",
            "evidence": [r["cmd"] for r in failed],
            "root_cause": verdict["root_cause"],
            "classification": verdict["classification"],
            "source": "probe",
        })
    return {
        "status": verdict["classification"],
        "failed_checks": [r["cmd"] for r in failed],
        "root_cause": verdict["root_cause"],
        "findings": findings,
    }


def run_probes(task: dict, *, runner=None, llm: qa_llm.LLMCallable | None = None,
               timeout: int = 300, max_mutants: int = 5) -> dict:
    """Run Tier 3 probes (always mutation probes; plus blind alt-solution probe when `llm` is supplied)."""
    runner = runner or replay.LocalRunner()
    mut = probe_mutants(task, runner=runner, timeout=timeout, max_mutants=max_mutants)
    findings = list(mut["findings"])
    alt = None
    if llm is not None:
        alt = probe_alternative(task, llm, runner=runner, timeout=timeout)
        findings.extend(alt["findings"])
    return {"mutants": mut, "alternative": alt, "findings": findings}
