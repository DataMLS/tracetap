"""Tier 2 QA: blind-first two-pass LLM semantic audit (too-narrow, too-wide, ambiguous, weak tests).

Modeled on yug-space/task-qa and Park (2026) Task Verification Bench:
  Pass 1 (blind): Read ONLY what the participant receives (problem_statement + start repo file list)
                  and extract explicit requirements and ambiguities.
  Pass 2 (audit): Compare Pass 1's blind spec against FAIL_TO_PASS / PASS_TO_PASS commands,
                  referenced test code, follow-ups, and the reference patch to detect OpenAI-style
                  too-narrow (over-specified) and too-wide (underspecified) test defects.

Uses stdlib urllib.request (no third-party SDK dependencies).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from . import tasks
from .redact import redact

LLMCallable = Callable[[str, str], str]

DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-20250514",
    "openai": "gpt-4o",
    "gemini": "gemini-2.5-pro",
}

ALLOWED_CODES = {"too_narrow", "too_wide", "ambiguous_spec", "weak_test_semantic"}
ALLOWED_SEVERITIES = {"fail", "warn", "info"}
_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")


class MissingLLMConfig(RuntimeError):
    """Raised when no LLM provider / API key is configured for Tier 2/3."""


def _http_json(url: str, payload: dict, headers: dict[str, str], timeout: int) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"LLM HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM request failed: {exc.reason}") from None
    except (TimeoutError, OSError) as exc:
        raise RuntimeError(f"LLM request failed: {exc}") from None


def resolve_client(provider: str | None = None, model: str | None = None, *, timeout: int = 120) -> tuple[LLMCallable, str, str]:
    """Return (complete_fn, provider_name, model_name) from args or environment variables."""
    prov = (provider or os.environ.get("TRACETAP_QA_PROVIDER") or "").strip().lower()
    if not prov:
        if os.environ.get("ANTHROPIC_API_KEY"):
            prov = "anthropic"
        elif os.environ.get("OPENAI_API_KEY"):
            prov = "openai"
        elif os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            prov = "gemini"
        else:
            raise MissingLLMConfig(
                "No LLM API key found. Set ANTHROPIC_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY "
                "(or pass --provider)."
            )
    if prov not in DEFAULT_MODELS:
        raise MissingLLMConfig(f"Unsupported provider {prov!r}; choose from: {', '.join(sorted(DEFAULT_MODELS))}")
    mdl = model or os.environ.get("TRACETAP_QA_MODEL") or DEFAULT_MODELS[prov]

    if prov == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise MissingLLMConfig("ANTHROPIC_API_KEY is not set.")
        base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")

        def complete(system: str, user: str) -> str:
            data = _http_json(
                f"{base}/v1/messages",
                {"model": mdl, "max_tokens": 2048, "temperature": 0, "system": system,
                 "messages": [{"role": "user", "content": user}]},
                {"x-api-key": key, "anthropic-version": "2023-06-01"},
                timeout,
            )
            return "".join((b.get("text") or "") for b in data.get("content", []) if isinstance(b, dict) and b.get("type") == "text")

        return complete, prov, mdl

    if prov == "openai":
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise MissingLLMConfig("OPENAI_API_KEY is not set.")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

        def complete(system: str, user: str) -> str:
            data = _http_json(
                f"{base}/chat/completions",
                {"model": mdl, "temperature": 0,
                 "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                {"Authorization": f"Bearer {key}"},
                timeout,
            )
            return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""

        return complete, prov, mdl

    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise MissingLLMConfig("GEMINI_API_KEY (or GOOGLE_API_KEY) is not set.")

    def complete(system: str, user: str) -> str:
        data = _http_json(
            f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent",
            {"systemInstruction": {"parts": [{"text": system}]},
             "contents": [{"role": "user", "parts": [{"text": user}]}],
             "generationConfig": {"temperature": 0}},
            {"x-goog-api-key": key},
            timeout,
        )
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join((p.get("text") or "") for p in parts if isinstance(p, dict))

    return complete, prov, mdl


def _extract_json(text: str) -> dict:
    """Parse JSON from a model response, tolerating markdown code fences."""
    s = text.strip()
    if m := re.search(r"```(?:json)?\s*\n(.*?)```", s, re.S):
        s = m.group(1).strip()
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        s = s[start:end + 1]
    obj = json.loads(s)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def _git_out(root: str, args: list[str], timeout: int = 15) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True, text=True, timeout=timeout,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _repo_context(task: dict) -> tuple[list[str], dict[str, str]]:
    """Best-effort read of (file_list_at_start, {test_path: content_at_start}) from local repo."""
    root = task.get("environment", {}).get("repo_root")
    base = task.get("base_commit") or ""
    if not root or not Path(root).is_dir() or not _COMMIT.fullmatch(base):
        return [], {}
    files = [line for line in _git_out(root, ["ls-tree", "-r", "--name-only", base]).splitlines() if line][:200]
    test_contents: dict[str, str] = {}
    budget = 12_000
    for rel in tasks._referenced_test_paths(task.get("FAIL_TO_PASS", []) + task.get("PASS_TO_PASS", [])):
        if budget <= 0:
            break
        body = _git_out(root, ["show", f"{base}:{rel}"])
        if body:
            body = redact(body) or ""
            chunk = body[:min(len(body), budget, 4000)]
            test_contents[rel] = chunk
            budget -= len(chunk)
    return files, test_contents


_PASS1_SYSTEM = """You are a blind task-specification reviewer. You are given ONLY what a benchmark participant sees
(the problem statement and repository file list at start) — NOT the hidden tests or reference patch.

Extract what a valid solution must demonstrate, what reasonable assumptions a participant would make,
and any ambiguities or missing specifications.

Respond with a single JSON object (no prose outside JSON):
{
  "explicit_requirements": ["..."],
  "implicit_assumptions": ["..."],
  "ambiguities": ["..."]
}"""

_PASS2_SYSTEM = """You are a benchmark task QA auditor checking for verifier and specification defects.
You are given:
1. A blind specification extracted by a reviewer who saw ONLY the participant's prompt.
2. The actual verifier commands (FAIL_TO_PASS and PASS_TO_PASS), any available test file contents,
   later follow-up messages (hidden from the participant), and the reference patch.

Identify concrete, root-cause-grounded defects in four categories:
- "too_narrow": A test asserts unrequested internal symbol names, exact formatting, or implementation
  details not required by the blind spec (rejecting valid alternative solutions).
- "too_wide": A test asserts behaviors, edge cases, or requirements absent from the blind spec
  (including requirements only stated in hidden follow-up messages).
- "ambiguous_spec": Two reasonable readings of the prompt would produce different pass/fail scores.
- "weak_test_semantic": The tests fail to verify a core requirement from the blind spec or can be
  trivially gamed.

Be conservative and high-precision. Do NOT flag hypothetical nitpicks. If there are no material defects,
return {"findings": []}.

Respond with a single JSON object (no prose outside JSON):
{
  "findings": [
    {
      "code": "too_narrow | too_wide | ambiguous_spec | weak_test_semantic",
      "severity": "fail | warn",
      "message": "One concise sentence describing the defect.",
      "evidence": "Specific symbol, assertion, follow-up, or check command.",
      "root_cause": "Why the participant's prompt and verifier disagree."
    }
  ]
}"""


def audit_llm(task: dict, llm: LLMCallable | None = None, *, provider: str | None = None,
              model: str | None = None, timeout: int = 120) -> dict:
    """Run the blind-first two-pass semantic audit on a task."""
    if llm is None:
        llm, prov, mdl = resolve_client(provider, model, timeout=timeout)
    else:
        prov, mdl = provider or "custom", model or "custom"

    files, test_contents = _repo_context(task)

    # Pass 1: strictly blind (prompt + repo file list at start only).
    pass1_user = json.dumps({
        "problem_statement": task["problem_statement"],
        "repo": task.get("repo"),
        "start_files_sample": files,
    }, indent=2)
    spec = _extract_json(llm(_PASS1_SYSTEM, pass1_user))
    spec = {
        "explicit_requirements": list(spec.get("explicit_requirements") or []),
        "implicit_assumptions": list(spec.get("implicit_assumptions") or []),
        "ambiguities": list(spec.get("ambiguities") or []),
    }

    # Pass 2: compare blind spec against verifier, test files, follow-ups, and patch.
    pass2_user = json.dumps({
        "blind_spec": spec,
        "problem_statement": task["problem_statement"],
        "hidden_followups": task.get("followups") or [],
        "FAIL_TO_PASS": [c["cmd"] for c in task.get("FAIL_TO_PASS", [])],
        "PASS_TO_PASS": [c["cmd"] for c in task.get("PASS_TO_PASS", [])],
        "test_files_at_start": test_contents,
        "reference_patch": (task.get("patch") or "")[:12_000],
    }, indent=2)
    raw = _extract_json(llm(_PASS2_SYSTEM, pass2_user))

    findings = []
    for item in raw.get("findings") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if code not in ALLOWED_CODES:
            continue
        sev = str(item.get("severity") or "warn").strip().lower()
        if sev not in ALLOWED_SEVERITIES:
            sev = "warn"
        msg = str(item.get("message") or "").strip()
        if not msg:
            continue
        findings.append({
            "code": code,
            "severity": sev,
            "message": msg,
            "evidence": str(item.get("evidence") or "").strip(),
            "root_cause": str(item.get("root_cause") or "").strip(),
            "source": "llm",
        })
    return {"provider": prov, "model": mdl, "spec": spec, "findings": findings}


_ALT_SOLVE_SYSTEM = """You are solving a coding task from ONLY the problem statement and the starting files below.
Produce a clean, idiomatic fix as a unified git diff (starting with `diff --git a/... b/...`).
Do NOT copy or assume any unstated internal helper names or formatting conventions not mentioned in the prompt.
Respond with a single JSON object:
{"patch": "<unified git diff>"}"""

_ALT_JUDGE_SYSTEM = """An independent candidate solution was generated from ONLY the problem statement, applied to the
repository, and failed the task's verifier checks.

Determine whether the failure is:
- "candidate_bug": the candidate solution genuinely failed to satisfy the problem statement.
- "too_narrow": the candidate solution satisfies the problem statement, but the verifier enforces
  unstated implementation details (helper names, exact formatting, internal structure).
- "too_wide": the candidate solution satisfies the problem statement, but the verifier checks
  requirements or edge cases never mentioned in the problem statement.

Respond with a single JSON object:
{
  "classification": "candidate_bug | too_narrow | too_wide",
  "message": "One concise sentence.",
  "root_cause": "Concrete explanation comparing prompt, candidate patch, and failing check output."
}"""


def generate_alt_patch(task: dict, llm: LLMCallable, start_files: dict[str, str]) -> str:
    """Ask the LLM to produce a blind alternative patch from problem_statement + start files only."""
    user = json.dumps({
        "problem_statement": task["problem_statement"],
        "files_at_start": start_files,
    }, indent=2)
    data = _extract_json(llm(_ALT_SOLVE_SYSTEM, user))
    patch = str(data.get("patch") or "").strip()
    return (patch + "\n") if patch else ""


def judge_alt_failure(task: dict, llm: LLMCallable, alt_patch: str, failed_checks: list[dict]) -> dict:
    """Classify why a blind alternative patch failed FAIL_TO_PASS / PASS_TO_PASS."""
    user = json.dumps({
        "problem_statement": task["problem_statement"],
        "alternative_patch": alt_patch[:8000],
        "reference_patch": (task.get("patch") or "")[:8000],
        "failed_checks": [{"cmd": r["cmd"], "exit_code": r["exit_code"], "output": (r.get("output") or "")[-2000:]}
                          for r in failed_checks],
    }, indent=2)
    data = _extract_json(llm(_ALT_JUDGE_SYSTEM, user))
    cls = str(data.get("classification") or "candidate_bug").strip()
    if cls not in ("candidate_bug", "too_narrow", "too_wide"):
        cls = "candidate_bug"
    return {
        "classification": cls,
        "message": str(data.get("message") or "").strip(),
        "root_cause": str(data.get("root_cause") or "").strip(),
    }


_SYNTH_PROMPT_SYSTEM = """You are rewriting a multi-turn coding session's user messages into a single, self-contained
benchmark problem statement for a participant who will see ONLY this prompt.

Rules:
- Fold all genuine requirements, constraints, and clarifications from the follow-up messages into
  one clear, concise specification.
- Drop conversational filler ("nice", "thanks", "ok", "try again") and do NOT invent requirements.
- Do NOT leak implementation steps or exact code snippets unless the user explicitly specified an API.

Respond with a single JSON object:
{"problem_statement": "..."}"""


def synthesize_prompt(task: dict, llm: LLMCallable) -> str | None:
    """Fold multi-turn followups into a self-contained problem_statement without seeing the patch.
    Returns None if there are no followups or if the synthesized prompt leaks the fix."""
    followups = [m.strip() for m in (task.get("followups") or []) if m.strip()]
    if not followups:
        return None
    user = json.dumps({
        "initial_prompt": task["problem_statement"],
        "followup_messages": followups,
    }, indent=2)
    data = _extract_json(llm(_SYNTH_PROMPT_SYSTEM, user))
    rewritten = str(data.get("problem_statement") or "").strip()
    if not rewritten:
        return None
    patch_text = "\n".join(p for p in (task.get("patch"), task.get("patch_uncommitted")) if p)
    if tasks._leaks(rewritten, patch_text):
        return None
    return rewritten
