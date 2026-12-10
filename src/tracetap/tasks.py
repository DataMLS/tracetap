"""`tracetap tasks`: turn captured sessions into RL tasks (version 2).

    tracetap tasks                      # list the sessions that qualify and write them under <traces>/tasks/
    tracetap tasks --explain            # also say why the others don't
    tracetap tasks --harbor DIR         # also write one Harbor / Terminal-Bench task folder per task

The pattern is SWE-bench's (https://arxiv.org/abs/2310.06770): a task is a repository at a starting commit plus
the request, and it's verified by checks that failed before the change and pass after it. tracetap has those
checks already: `tool_runs` records every test, build and EDA command and whether it failed. So a session
qualifies when:

- its repository and starting commit are known (to rebuild the start state: commit + the uncommitted diff);
- it changed something (a final diff or a commit);
- at least one command failed during the session and the same command passed later (FAIL_TO_PASS).
  Commands that passed every time they ran are kept as PASS_TO_PASS (don't break what worked).

Tasks are written next to the traces, in the same layout, so they sync wherever your traces sync (your S3
bucket, DataMLS) and nowhere else:

    <traces>/tasks/<agent>/<YYYY-MM-DD>/<session>.json    one task
    <traces>/tasks/tasks.jsonl                            all of them, one per line

A command that was cut off (you hit Esc, or the turn was aborted) counts as neither passed nor failed.

Each task uses SWE-bench's field names where they fit (instance_id, repo, base_commit,
problem_statement, patch, FAIL_TO_PASS, PASS_TO_PASS, created_at), so existing tooling can read it. Checks are
command objects, not test names. Also:

- `start_diff`: uncommitted changes at the start, applied on top of base_commit.
- `followups`: your later messages. Not part of the prompt: they often describe the fix.
- `environment.requires`: tools the checks need (e.g. vivado@2024.2). Licensed tools aren't bundled; the
  trainer supplies them.
- `feedback`: interruptions, tool errors, commits. Metadata, not the reward (a noisy signal on its own).
- `quality.possible_leak`: the prompt contains a line of the fix.
- `quality.patch_redacted`: tracetap redacted a secret inside the diff, so the reference patch may not apply.

Replay and QA are explicit CLI subcommands. Building tasks never executes their commands.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
from pathlib import Path

import pyarrow.parquet as pq

from . import config, metrics, schema, toolruns
from .redact import _R as REDACTED
from .redact import redact

TOOL_RE = re.compile(r"[A-Za-z0-9._@+-]+")


def _read(path: Path, columns=None) -> list[dict]:
    return pq.read_table(path, columns=columns).to_pylist() if path.is_file() else []


def _failed(r: dict) -> bool:
    return bool(r.get("is_error")) or (r.get("exit_code") not in (None, 0))


def _check(r: dict) -> dict:
    tools = [f"{v['tool']}@{v['version']}" if v.get("version") else v["tool"] for v in (r.get("tool_versions") or []) if v.get("tool")]
    versioned = {v["tool"] for v in r.get("tool_versions") or [] if v.get("tool")}
    tools.extend(t for t in r.get("tools") or [] if t not in versioned)
    return {"cmd": r["command"], "category": r.get("category"), "tools": tools}


def _is_interrupt(text: str | None) -> bool:
    return bool(text) and any(m in text for m in schema.INTERRUPT_MARKERS)


def cut_off(runs: list[dict], turns: list[dict]) -> set[int]:
    """`seq` of the runs that never finished: the last run of a turn that was interrupted (or that the next
    turn's interrupt notice ended). Their result says nothing about the code."""
    by_turn = {t.get("turn_index"): t for t in turns}
    ended = {i for i, t in by_turn.items() if t.get("interrupted") or _is_interrupt((by_turn.get((i or 0) + 1) or {}).get("user_prompt"))}
    last: dict[int, int] = {}
    for r in runs:
        ti = r.get("turn_index")
        if ti in ended and (r.get("seq") or 0) >= last.get(ti, -1):
            last[ti] = r.get("seq") or 0
    return set(last.values())


# Programs that only reshape another command's output. A check piped into one of these reports the filter's
# exit status, not its own, so its result has to come from what it printed.
_FILTERS = {"tail", "head", "grep", "egrep", "fgrep", "rg", "tee", "sort", "uniq", "wc", "cut", "sed", "awk", "cat", "less",
            "more", "tr", "column", "jq", "nl", "fold", "xargs"}
_CONTROL = {"&&", "||", ";", "&", "(", ")", ";;", "{", "}"}
_OUT_REDIRECT = re.compile(r"^(?:\d+)?(?:>>?|>&|>\||&>>?)$")
_OUT_REDIRECT_INLINE = re.compile(r"^(?:\d+)?(?:>&(?:\d+|-)|&>>?\S+|>>?\S+)$")
_STDIN_REDIRECT = {"<", "<<<", "<&"}
_TRUNCATED_MARKER = "... [truncated "


def _shell_tokens(line: str) -> list[str]:
    """Tokenize a shell line with shlex while keeping directly attached fd digits joined to output
    redirect operators (e.g. `2>&1` -> `['2>&', '1']`, `2>/dev/null` -> `['2>', '/dev/null']`),
    so standalone numeric arguments like `make -j 8 > build.log` stay separate from `>`."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = "#"
    toks: list[str] = []
    pending_fd: str | None = None
    while True:
        tok = lex.get_token()
        if tok is None:
            if pending_fd is not None:
                toks.append(pending_fd)
            break
        if pending_fd is not None:
            if _OUT_REDIRECT.match(tok) and not tok[0].isdigit():
                toks.append(pending_fd + tok)
                pending_fd = None
                continue
            toks.append(pending_fd)
            pending_fd = None
        t = lex.instream.tell()
        if tok.isdigit() and 2 <= t <= len(line) and line[t - 1] == ">" and line[t - 2] == tok[-1]:
            pending_fd = tok
        else:
            toks.append(tok)
    return toks


def _strip_redirects(toks: list[str]) -> list[str]:
    """Drop output redirections (`2>&1`, `> file`, `2>/dev/null`, `&> log`) while preserving
    standalone numeric arguments (e.g. `make -j 8 > log`) and stdin redirections (`<`, `<<<`)."""
    out: list[str] = []
    i = 0
    while i < len(toks):
        if _OUT_REDIRECT.match(toks[i]):
            i += 2  # the operator (with any attached fd) and its target
            continue
        if _OUT_REDIRECT_INLINE.match(toks[i]):
            i += 1
            continue
        out.append(toks[i])
        i += 1
    return out


def _join_cmd(toks: list[str]) -> str:
    """Join command tokens without quoting preserved stdin redirect operators."""
    return " ".join(t if t in _STDIN_REDIRECT else shlex.quote(t) for t in toks)


def split_checks(command: str) -> list[dict]:
    """The test, build and EDA commands inside one shell line, each as its core command: no pipes into filters, no
    output redirections, with the directory a preceding `cd` put it in (respecting subshell `( ... )` scope).
    Agents rarely run a check bare (`cd pkg && cargo test 2>&1 | tail -40`), and rarely the same way twice; the
    core command is what stays the same between runs, and what gives a meaningful exit status when it's replayed.

    Each: {"cmd", "cwd" (or None), "piped" (its exit status was hidden by a pipe), "tools", "category"}."""
    found: list[dict] = []
    text = toolruns._HEREDOC.sub("", command).replace("\\\n", " ")
    cwd: str | None = None
    cwd_stack: list[str | None] = []
    for line in text.splitlines():
        try:
            toks = _shell_tokens(line)
        except ValueError:  # unbalanced quotes: not a line we can take apart
            continue
        # Split compound punctuation tokens containing `(` or `)` (e.g. `);`, `)|`, `((`, `))`)
        # so subshell boundaries are never merged with adjacent control/pipe operators.
        flat_toks: list[str] = []
        for t in toks:
            if len(t) > 1 and ("(" in t or ")" in t) and all(ch in "();|&" for ch in t):
                flat_toks.extend(p for p in re.split(r"([()])", t) if p)
            else:
                flat_toks.append(t)
        items: list[str | list[list[str]]] = [[[]]]
        for t in flat_toks:
            if t in ("(", ")"):
                items.append(t)
                items.append([[]])
            elif t in _CONTROL:
                items.append([[]])
            elif t in ("|", "|&"):
                if isinstance(items[-1], list):
                    items[-1].append([])
            else:
                if isinstance(items[-1], list):
                    items[-1][-1].append(t)
        for item in items:
            if item == "(":
                cwd_stack.append(cwd)
                continue
            if item == ")":
                if cwd_stack:
                    cwd = cwd_stack.pop()
                continue
            stages = item
            first = _strip_redirects(stages[0])
            if not first:
                continue
            if first[0] == "cd" and len(stages) == 1:
                if len(first) > 1:
                    cwd = first[1] if first[1].startswith(("/", "~")) or not cwd else f"{cwd.rstrip('/')}/{first[1]}"
                continue
            core = _join_cmd(first)
            tools, sched = toolruns._classify(core)
            if not tools or sched:
                continue
            later = [_strip_redirects(st) for st in stages[1:]]
            found.append({"cmd": core, "cwd": cwd, "tools": list(dict.fromkeys(t for t, _ in tools)), "category": tools[0][1],
                          "piped": bool(later), "filtered": bool(later) and all(st and st[0] in _FILTERS for st in later)})
    return found


def outcome(check: dict, alone: bool, output: str | None, failed: bool) -> tuple[str | None, dict]:
    """("pass" | "fail" | None, metrics) for one check in one run. The tool's own summary decides when there is one
    (`1 failed, 12 passed`, `WNS: -0.118 ns`); otherwise the shell's exit status, but only when a pipe didn't hide
    it and the run held no other check. A non-zero unpiped exit never reports "pass". None: can't tell."""
    m = metrics.extract(check["cmd"], output, category=check.get("category")) if alone else {}
    bad = sum(m.get(k) or 0 for k in ("failed", "errors", "packages_failed", "uvm_errors", "uvm_fatals"))
    good = sum(m.get(k) or 0 for k in ("passed", "packages_passed"))
    if (bad or (m.get("failing_endpoints") or 0) > 0
            or ("wns_ns" in m and m["wns_ns"] < 0)
            or ("whs_ns" in m and m["whs_ns"] < 0)):
        return "fail", m
    if failed and not check["piped"]:
        return ("fail" if alone else None), m
    if good or m.get("timing_met") or ("wns_ns" in m and m["wns_ns"] >= 0):
        return "pass", m
    if check["piped"]:
        return None, m
    return "pass", m


def _place(cwd: str | None, session: dict) -> tuple[bool, str]:
    """(usable, directory relative to the repository root) for a check that ran in `cwd` (from a `cd`, relative to
    the session's folder). Not usable: it ran outside the repository, so it can't be replayed in a clone."""
    root, start = session.get("repo_root"), session.get("cwd")
    if not root:
        if not cwd:
            return True, ""
        if cwd.startswith(("/", "~")):
            return False, ""
        norm = os.path.normpath(cwd)
        if norm == ".." or norm.startswith("../"):
            return False, ""
        return True, "" if norm == "." else norm
    here = Path(os.path.expanduser(cwd)) if cwd and cwd.startswith(("/", "~")) else Path(start or root) / (cwd or "")
    try:
        rel = Path(os.path.realpath(here)).relative_to(os.path.realpath(root)).as_posix()
    except ValueError:
        return False, ""
    return True, "" if rel == "." else rel


_NOISE_ENV = re.compile(r"^(?:RUST_BACKTRACE|CI|NO_COLOR|FORCE_COLOR)=")
_DISPLAY_FLAGS = {"-v", "-vv", "-vvv", "-q", "-x", "-s", "--verbose", "--quiet"}
_DISPLAY_PREFIXES = ("--tb=", "--color=")
_VENV_BIN = re.compile(r"^(?:\./)?\.?venv/bin/(.+)$")


def _join_rel(where: str, sub: str) -> str:
    if sub.startswith(("/", "~")):
        return where
    joined = os.path.normpath(os.path.join(where, sub)) if where else os.path.normpath(sub)
    return "" if joined == "." else joined


def _canonical_check(where: str, cmd: str) -> tuple[str, str]:
    """Canonical (where, cmd) key for matching equivalent check invocations across runs."""
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    # Strip leading non-semantic environment assignments.
    i = 0
    while i < len(toks) and _NOISE_ENV.match(toks[i]):
        i += 1
    toks = toks[i:]
    if not toks:
        return where, cmd
    # Normalize runner prefixes: `python -m X`, `python3 -m X`, `uv run X`, `.venv/bin/X` -> `X`.
    if len(toks) >= 3 and toks[0] in ("python", "python3") and toks[1] == "-m":
        toks = toks[2:]
    elif len(toks) >= 3 and toks[0] == "uv" and toks[1] == "run":
        toks = toks[2:]
    if toks:
        m = _VENV_BIN.match(toks[0])
        if m:
            toks = [m.group(1), *toks[1:]]
    if not toks:
        return where, cmd
    # Fold directory-changing flags into `where` (`make -C dir`, `npm --prefix dir`, `pnpm -C dir`, `go -C dir`).
    prog = toks[0]
    norm_where = where
    cleaned: list[str] = [prog]
    j = 1
    while j < len(toks):
        t = toks[j]
        if prog in ("make", "pnpm", "go") and t == "-C" and j + 1 < len(toks):
            norm_where = _join_rel(norm_where, toks[j + 1])
            j += 2
            continue
        if prog == "npm" and t == "--prefix" and j + 1 < len(toks):
            norm_where = _join_rel(norm_where, toks[j + 1])
            j += 2
            continue
        if prog == "npm" and t.startswith("--prefix="):
            norm_where = _join_rel(norm_where, t.split("=", 1)[1])
            j += 1
            continue
        if prog == "make" and t.startswith("--directory="):
            norm_where = _join_rel(norm_where, t.split("=", 1)[1])
            j += 1
            continue
        # `make -q` is question mode (exit 1 if targets aren't up to date), not quiet display.
        if (t in _DISPLAY_FLAGS and not (prog == "make" and t == "-q")) or t.startswith(_DISPLAY_PREFIXES):
            j += 1
            continue
        if t in ("--tb", "--color") and j + 1 < len(toks):
            j += 2
            continue
        cleaned.append(t)
        j += 1
    return norm_where, shlex.join(cleaned)


def _broad_covers_narrow(broad_cmd: str, narrow_cmd: str) -> bool:
    """True if canonical `broad_cmd` is a broader invocation covering `narrow_cmd`."""
    try:
        bt, nt = shlex.split(broad_cmd), shlex.split(narrow_cmd)
    except ValueError:
        bt, nt = broad_cmd.split(), narrow_cmd.split()
    if not bt or not nt or bt[0] != nt[0] or bt == nt:
        return False
    if len(bt) < len(nt) and nt[:len(bt)] == bt:
        # Don't treat bare `make` as covering `make test`, or `cargo test` as covering `--all-features`.
        if bt == ["make"]:
            return False
        return True
    if len(bt) == len(nt) and bt[:-1] == nt[:-1]:
        b_last, n_last = bt[-1], nt[-1]
        if n_last.startswith(b_last + "::") or n_last.startswith(b_last.rstrip("/") + "/"):
            return True
    return False


def _classify_checks(runs: list[dict], skip: set[int] | None = None, outputs: dict | None = None,
                     session: dict | None = None, hidden: list[dict] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(FAIL_TO_PASS, PASS_TO_PASS, REGRESSIONS) from a session's tool runs. `hidden`, when given, collects the
    checks whose result could never be read from the trace (chained or piped into a filter every time)."""
    outputs, session = outputs or {}, session or {}
    seen: dict[tuple[str, str], dict] = {}
    unknown: dict[tuple[str, str], dict] = {}
    order = 0
    for r in sorted(runs, key=lambda r: (r.get("seq") or 0)):
        if not r.get("command") or (r.get("seq") or 0) in (skip or ()):
            continue
        found = split_checks(r["command"])
        for c in found:
            ok, where = _place(c["cwd"], session)
            if not ok:
                continue
            result, m = outcome(c, len(found) == 1, outputs.get(r.get("tool_call_id")), _failed(r))
            key = _canonical_check(where, c["cmd"])
            if result is None:
                unknown.setdefault(key, {"cmd": f"cd {shlex.quote(where)} && {c['cmd']}" if where else c["cmd"],
                                         "category": c["category"], "tools": list(c["tools"])})
                continue
            order += 1
            e = seen.setdefault(key, {"check": c, "where": where, "canon": key, "results": [], "versions": {}})
            e["results"].append((result, m, order, where, c["cmd"]))
            e["versions"].update({v["tool"]: v.get("version") for v in r.get("tool_versions") or [] if v.get("tool")})
    f2p_entries: list[tuple[tuple[str, str], dict, dict]] = []
    p2p_entries: list[tuple[tuple[str, str], dict, dict]] = []
    still_failing: list[tuple[tuple[str, str], dict]] = []
    regressions: list[dict] = []
    for key, e in seen.items():
        results = [x[0] for x in e["results"]]
        last_res, end, _, last_where, last_cmd = e["results"][-1]
        full_cmd = f"cd {shlex.quote(last_where)} && {last_cmd}" if last_where else last_cmd
        if last_res != "pass":
            if results[0] == "pass":
                regressions.append({"cmd": full_cmd, "category": e["check"]["category"],
                                    "tools": [f"{t}@{e['versions'][t]}" if e["versions"].get(t) else t for t in e["check"]["tools"]],
                                    "metrics": {"start": e["results"][0][1], "end": end}})
            else:
                still_failing.append((key, e))
            continue
        start = e["results"][0][1]
        check = {"cmd": full_cmd, "category": e["check"]["category"],
                 "tools": [f"{t}@{e['versions'][t]}" if e["versions"].get(t) else t for t in e["check"]["tools"]],
                 "metrics": {"start": start, "end": end}}
        if "wns_ns" in end and end["wns_ns"] >= 0 and ("wns_ns" not in start or start["wns_ns"] < 0):
            check["pass_if"] = {"metric": "wns_ns", "op": ">=", "value": 0}
        if results[0] == "fail":
            f2p_entries.append((key, e, check))
        else:
            # Started "pass" (including ["pass", "fail", "pass"]) and ended "pass" -> PASS_TO_PASS.
            p2p_entries.append((key, e, check))
    # Narrow-fail -> broad-pass promotion: if a narrower check failed and never passed directly,
    # while a broader check in the same directory passed later, promote the broad check into FAIL_TO_PASS.
    if still_failing and p2p_entries:
        promoted_keys: set[tuple[str, str]] = set()
        for n_key, n_e in still_failing:
            n_where, n_cmd = n_key
            n_fail_order = n_e["results"][0][2]
            for b_key, b_e, b_check in p2p_entries:
                if b_key in promoted_keys:
                    continue
                b_where, b_cmd = b_key
                b_first_order = b_e["results"][0][2]
                if b_where == n_where and b_first_order > n_fail_order and _broad_covers_narrow(b_cmd, n_cmd):
                    if not b_check["metrics"]["start"] and n_e["results"][0][1]:
                        b_check["metrics"]["start"] = n_e["results"][0][1]
                    promoted_keys.add(b_key)
                    f2p_entries.append((b_key, b_e, b_check))
        if promoted_keys:
            p2p_entries = [(k, e, c) for k, e, c in p2p_entries if k not in promoted_keys]
    if hidden is not None:
        hidden.extend(c for key, c in unknown.items() if key not in seen)
    return [c for _, _, c in f2p_entries], [c for _, _, c in p2p_entries], regressions


def checks(runs: list[dict], skip: set[int] | None = None, outputs: dict | None = None, session: dict | None = None) -> tuple[list[dict], list[dict]]:
    """(FAIL_TO_PASS, PASS_TO_PASS) from a session's tool runs, in the order they first ran. A check is a core
    command (split_checks) in a directory. FAIL_TO_PASS: it started failing and passed the last time its result
    was known. PASS_TO_PASS: it started passing and ended passing. `skip`: the `seq` of runs to leave out (cut_off)."""
    f2p, p2p, _ = _classify_checks(runs, skip, outputs, session)
    return f2p, p2p


def _leaks(prompt: str, patch: str) -> bool:
    """Does the prompt contain an added line of the fix (20+ characters)?"""
    p = " ".join(prompt.split())
    for line in patch.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added = " ".join(line[1:].split())
            if len(added) >= 20 and added in p:
                return True
    return False


def _judge(turns, session, steps, runs):
    """These heuristics preserve weak feedback for a downstream judge."""
    rubric = []
    interrupted = False
    seen_prompt = False
    for turn in sorted(turns, key=lambda t: t.get("turn_index") or 0):
        msg = (turn.get("user_prompt") or "").strip()
        if msg and seen_prompt and not _is_interrupt(msg):
            kind = None
            if re.match(r"(nice|great|lgtm|thanks)\b", msg, re.I):
                kind = "approval"
            elif re.search(r"\b(keep|must|should|make sure|ensure|need to)\b", msg, re.I):
                kind = "requirement"
            elif interrupted or re.search(r"(?:^(?:no|nope|wait)\b|\b(?:don't|don’t|do not|actually|instead|wrong|revert)\b)", msg, re.I):
                kind = "correction"
            if kind:
                rubric.append({"turn": turn["turn_index"], "text": msg, "kind": kind})
        seen_prompt |= bool(msg)
        interrupted = turn.get("interrupted") or _is_interrupt(msg)
    last = next((s for s in reversed(steps) if s.get("kind") == "tool_result"), {})
    last_run = next((r for r in reversed(runs) if r.get("tool_call_id") == last.get("tool_call_id")), {})
    ended_with_error = bool(last.get("is_error")) or _failed(last_run if steps else (runs[-1] if runs else {}))
    return {"trust": "low", "rubric": rubric, "signals": {
        "interruptions": session.get("num_interruptions") or 0,
        "corrections": sum(item["kind"] == "correction" for item in rubric),
        "committed": bool(session.get("session_commits")), "ended_with_error": ended_with_error}}


_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")
MAX_PATCH_BYTES = 2 * 1024 * 1024


def _committed_patch(session: dict, base: str) -> tuple[str, str]:
    """Return (patch, err) where err is '' on success, 'oversized' if > MAX_PATCH_BYTES, or 'missing'."""
    root = session.get("repo_root")
    commits = [c.get("revision") for c in session.get("session_commits") or [] if c.get("revision")]
    if not root or not commits or not Path(root).is_dir() or not all(_COMMIT.fullmatch(x or "") for x in (base, commits[-1])):
        return "", "missing"
    try:
        r = subprocess.run(["git", "-C", root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", base, commits[-1], "--"],
                           capture_output=True, timeout=60, env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except (OSError, subprocess.TimeoutExpired):
        return "", "missing"
    if r.returncode:
        return "", "missing"
    if len(r.stdout) > MAX_PATCH_BYTES:
        return "", "oversized"
    return redact(r.stdout.decode(errors="replace")) or "", ""


def committed_patch(session: dict, base: str) -> str:
    """The diff from the starting commit to the session's last commit, read from the repository on this
    computer. A session that commits its work ends with nothing uncommitted, so its recorded end diff is empty:
    the commits are the reference solution. "" when the repository or the commits aren't here."""
    return _committed_patch(session, base)[0]


def _delta_patch(repo_root: str | None, base_commit: str, start_diff: str, end_diff: str) -> str:
    """Compute the exact diff from (base_commit + start_diff) to (base_commit + end_diff) in an isolated
    temporary repo so applying start_diff then patch never double-applies overlapping hunks.
    Falls back to end_diff when repo_root or base_commit isn't available locally."""
    if not start_diff.strip() or not end_diff.strip():
        return end_diff
    if not repo_root or not Path(repo_root).is_dir() or not _COMMIT.fullmatch(base_commit or ""):
        return end_diff
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        arch = subprocess.run(
            ["git", "-C", repo_root, "archive", "--format=tar", base_commit],
            capture_output=True, timeout=60, env=git_env,
        )
        if arch.returncode != 0 or not arch.stdout:
            return end_diff
        with tempfile.TemporaryDirectory(prefix="tracetap-delta-") as td:
            with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
                if hasattr(tarfile, "tar_filter"):
                    tf.extractall(td, filter="tar")
                else:
                    tf.extractall(td)

            def _git(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
                return subprocess.run(
                    ["git", "-C", td, *args],
                    input=stdin, capture_output=True, timeout=60, env=git_env,
                )

            _commit_cfg = ("-c", "user.name=t", "-c", "user.email=t@local",
                           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null")
            if _git("init", "-q").returncode != 0:
                return end_diff
            _git("add", "-A")
            if _git(*_commit_cfg, "commit", "-qm", "base", "--allow-empty").returncode != 0:
                return end_diff
            if _git("apply", "--whitespace=nowarn", "-", stdin=start_diff.encode()).returncode != 0:
                return end_diff
            _git("add", "-A")
            if _git(*_commit_cfg, "commit", "-qm", "start", "--allow-empty").returncode != 0:
                return end_diff
            if _git("read-tree", "--reset", "-u", "HEAD~1").returncode != 0:
                return end_diff
            if _git("apply", "--whitespace=nowarn", "-", stdin=end_diff.encode()).returncode != 0:
                return end_diff
            _git("add", "-A")
            diff = _git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD", "--")
            if diff.returncode != 0 or len(diff.stdout) > MAX_PATCH_BYTES:
                return end_diff
            return redact(diff.stdout.decode(errors="replace")) or ""
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError):
        return end_diff


def _pass_ratio(m: dict) -> float | None:
    if not any(k in m for k in ("passed", "failed", "errors")):
        return None
    passed = m.get("passed") or 0
    failed = (m.get("failed") or 0) + (m.get("errors") or 0)
    total = passed + failed
    if total <= 0:
        return None
    return round(passed / total, 4)


def _shaped_rewards(f2p: list[dict]) -> list[dict]:
    shaped: list[dict] = []
    for c in f2p:
        start = c.get("metrics", {}).get("start", {})
        end = c.get("metrics", {}).get("end", {})
        if c.get("pass_if") and "wns_ns" in start and "wns_ns" in end:
            shaped.append({"cmd": c["cmd"], "metric": "wns_ns", "start": start["wns_ns"], "end": end["wns_ns"]})
        for key in ("tns_ns", "failing_endpoints"):
            if key in start and key in end:
                shaped.append({"cmd": c["cmd"], "metric": key, "start": start[key], "end": end[key]})
        sr, er = _pass_ratio(start), _pass_ratio(end)
        if sr is not None and er is not None:
            shaped.append({"cmd": c["cmd"], "metric": "pass_ratio", "start": sr, "end": er})
    return shaped


def build(session: dict, turns: list[dict], runs: list[dict], day: str | None = None, file: str | None = None,
          steps: list[dict] | None = None, resolve=None) -> tuple[dict | None, str]:
    """(task, "") if the session qualifies, else (None, why not). `day` and `file`: where its trace files are
    (<table>/<agent>/<day>/<file>.parquet), so the task file sits beside them."""
    repo = session.get("repo_id") or session.get("git_repo_url")
    base = session.get("vcs_revision_start") or session.get("start_git_head") or session.get("git_commit_start")
    start_diff = session.get("start_git_diff") or ""
    uncommitted = session.get("end_git_diff") or ""  # relative to the last commit
    commits = session.get("session_commits") or []
    if not repo or not base:
        return None, "no repository or starting commit recorded"
    if not uncommitted.strip() and not commits:
        return None, "it changed nothing (no final diff or commit)"
    if not commits and uncommitted.strip() == start_diff.strip():
        return None, "it changed nothing (working tree matches start_diff)"
    if commits:
        patch, patch_err = _committed_patch(session, base)
        if patch_err == "oversized":
            return None, "its committed diff exceeds the 2 MB limit"
        if not patch.strip():
            return None, "it committed its changes, and those commits aren't in a repository on this computer"
        if start_diff.strip():
            combined = patch.rstrip("\n") + "\n" + uncommitted if uncommitted.strip() else patch
            delta = _delta_patch(session.get("repo_root"), base, start_diff, combined)
            if delta != combined:
                patch, uncommitted = delta, ""
    else:
        patch = _delta_patch(session.get("repo_root"), base, start_diff, uncommitted) if start_diff.strip() else uncommitted
        if not patch.strip():
            return None, "it changed nothing (working tree matches start_diff)"
    outputs = {s["tool_call_id"]: s.get("tool_output") for s in steps or []
               if s.get("kind") == "tool_result" and s.get("tool_call_id")}
    hidden: list[dict] = []
    f2p, p2p, regressions = _classify_checks(runs, cut_off(runs, turns), outputs, session, hidden)
    resolved = False
    if hidden and resolve:
        # Results the trace hides are measured instead: each check runs on the start state and on the final diff.
        more_f2p, more_p2p = resolve({"base_commit": base, "start_diff": start_diff, "patch": patch,
                                      "patch_uncommitted": uncommitted if commits else "",
                                      "environment": {"repo_root": session.get("repo_root")}}, hidden)
        resolved = bool(more_f2p or more_p2p)
        f2p, p2p = f2p + more_f2p, p2p + more_p2p
    if not f2p:
        if hidden and not resolve:
            return None, (f"no command failed and then passed that the trace shows; {len(hidden)} check(s) ran chained or "
                          "piped, which hides their result (`tracetap tasks --resolve` runs them to find out)")
        return None, "no command failed and then passed (nothing to verify a solution with)"
    prompts = [t.get("user_prompt") for t in sorted(turns, key=lambda t: t.get("turn_index") or 0)
               if t.get("user_prompt") and not _is_interrupt(t.get("user_prompt"))]
    first_prompt = session.get("first_user_prompt")
    if _is_interrupt(first_prompt):
        first_prompt = None
    statement = first_prompt or (prompts[0] if prompts else "")
    if not statement.strip():
        return None, "no request to use as the problem statement"
    requires = sorted({t for c in f2p + p2p for t in c["tools"]})
    sid = session["session_id"]
    patch_uncommitted = uncommitted if commits else ""
    quality: dict = {
        "tier": "fail_to_pass",
        "possible_leak": _leaks(statement, patch + ("\n" + patch_uncommitted if patch_uncommitted else "")),
        "patch_redacted": any(REDACTED in d for d in (patch, uncommitted, start_diff)),
        "replayed": False,
    }
    if any(_TRUNCATED_MARKER in d for d in (patch, patch_uncommitted, start_diff)):
        quality["patch_truncated"] = True
    if regressions:
        quality["has_regressions"] = True
    if resolved:
        quality["checks_resolved_by_replay"] = True
    task = {
        "instance_id": f"tt-{hashlib.sha256(f'{repo}:{sid}'.encode()).hexdigest()[:10]}-{re.sub(r'[^A-Za-z0-9._-]', '_', sid)[:60]}",
        "source": "tracetap",
        "agent": session.get("agent"),
        "session_id": sid,
        "day": day,
        "file": file,
        "repo": repo,
        "base_commit": base,
        "start_diff": start_diff,
        "created_at": (session.get("started_at").isoformat() if session.get("started_at") else None),
        "problem_statement": statement,
        "followups": [p for p in prompts[1:] if p.strip()],
        "patch": patch,
        "patch_uncommitted": patch_uncommitted,  # what was still uncommitted at the end, on top of `patch`
        "commits": [{"revision": c.get("revision"), "subject": c.get("subject")} for c in commits],
        "FAIL_TO_PASS": f2p,
        "PASS_TO_PASS": p2p,
        "reward": {"type": "binary", "shaped": _shaped_rewards(f2p)},
        "judge": _judge(turns, session, steps or [], runs),
        "environment": {"repo_root": session.get("repo_root"), "requires": requires, "network": "package registries only", "history": "sealed (single commit)"},
        "feedback": {"interruptions": session.get("num_interruptions") or 0, "tool_errors": session.get("num_tool_errors") or 0,
                     "turns": session.get("num_turns") or 0, "committed": bool(commits)},
        "quality": quality,
    }
    return task, ""


def collect(out: Path, resolve=None) -> tuple[list[dict], list[tuple[dict, str]]]:
    """(tasks, [(session row, why it doesn't qualify)]) for every session in the folder."""
    tasks, skipped = [], []
    windows: list[tuple[dict, str | None, object, object]] = []
    for sp in sorted((out / "sessions").glob("*/*/*.parquet")):
        rel = sp.relative_to(out / "sessions")
        for s in _read(sp):
            runs = _read(out / "tool_runs" / rel)
            steps = _read(out / "steps" / rel, ["kind", "tool_call_id", "tool_output", "is_error"]) if runs else []
            t, why = build(s, _read(out / "turns" / rel), runs, sp.parent.name, sp.stem, steps, resolve)
            if t:
                tasks.append(t)
                root = s.get("repo_root")
                windows.append((t, os.path.realpath(root) if root else None, s.get("started_at"), s.get("ended_at")))
            else:
                skipped.append((s, why))
    # Flag overlapping sessions sharing the same local repository working tree.
    for i in range(len(windows)):
        t1, r1, s1, e1 = windows[i]
        if not r1 or s1 is None or e1 is None:
            continue
        for j in range(i + 1, len(windows)):
            t2, r2, s2, e2 = windows[j]
            if r2 != r1 or s2 is None or e2 is None:
                continue
            if s1 < e2 and s2 < e1:
                t1["quality"]["concurrent_session"] = True
                t2["quality"]["concurrent_session"] = True
    for t in tasks:
        _restore(out, t)
    return tasks, skipped


# --- Unified diff parsing & test-patch separation -----------------------------------------------------------
_TEST_DIRS = {"tests", "test", "__tests__", "spec", "specs", "tb", "testbench", "testbenches", "verif"}
_TEST_FILE = re.compile(r"(^test_.*|_test\.[^.]+$|\.test\.[^.]+$|\.spec\.[^.]+$|_tb\.[^.]+$|^tb_.*|^conftest\.py$)", re.I)


def is_test_path(path: str) -> bool:
    """True if a repo-relative path looks like a test or hardware testbench file."""
    parts = [p for p in Path(path).as_posix().split("/") if p and p != "."]
    if not parts:
        return False
    return any(p.lower() in _TEST_DIRS for p in parts[:-1]) or bool(_TEST_FILE.search(parts[-1]))


def parse_diff(patch: str) -> list[dict]:
    """Split a unified git diff into per-file records: {path, is_new, is_deleted, is_test, text}."""
    if not patch or not patch.strip():
        return []
    sections: list[list[str]] = []
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git "):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
    files = []
    for sec in sections:
        header = sec[0].strip()
        m = re.match(r"diff --git a/(.+?) b/(.+)$", header)
        old_p, new_p = (m.group(1), m.group(2)) if m else ("", "")
        is_new = any(l.startswith("new file mode ") or l.strip() == "--- /dev/null" for l in sec[1:6])
        is_deleted = any(l.startswith("deleted file mode ") or l.strip() == "+++ /dev/null" for l in sec[1:6])
        path = old_p if is_deleted else (new_p or old_p)
        files.append({"path": path, "is_new": is_new, "is_deleted": is_deleted, "is_test": is_test_path(path), "text": "".join(sec)})
    return files


def split_patch(patch: str) -> tuple[str, str]:
    """Separate a unified git diff into (code_patch, test_patch)."""
    files = parse_diff(patch)
    if not files:
        return patch, ""
    code = "".join(f["text"] for f in files if not f["is_test"])
    tests = "".join(f["text"] for f in files if f["is_test"])
    return code, tests


def _referenced_test_paths(checks: list[dict]) -> list[str]:
    """Repo-relative test paths explicitly named in check commands, tracking `cd <dir> &&` prefixes."""
    seen: list[str] = []
    for c in checks:
        try:
            toks = shlex.split(c["cmd"])
        except ValueError:
            toks = c["cmd"].split()
        cwd = ""
        i = 0
        while i < len(toks):
            tok = toks[i]
            if tok in ("&&", "||", ";"):
                i += 1
                continue
            if tok == "cd" and i + 1 < len(toks) and toks[i + 1] not in ("&&", "||", ";"):
                d = toks[i + 1]
                if d.startswith(("/", "~")):
                    cwd = ""
                else:
                    cwd = os.path.normpath(os.path.join(cwd, d)) if cwd else os.path.normpath(d)
                    if cwd == ".":
                        cwd = ""
                i += 2
                continue
            t = tok.split("::", 1)[0]  # pytest node id: tests/test_a.py::test_fn
            if t and not t.startswith("-") and "://" not in t and not t.startswith(("/", "~")):
                cand = os.path.normpath(f"{cwd}/{t}") if cwd else os.path.normpath(t)
                if not cand.startswith("..") and ("/" in t or "." in t) and is_test_path(cand) and cand not in seen:
                    seen.append(cand)
            i += 1
    return seen


# --- Harbor / Terminal-Bench task folders (https://docs.harborframework.com/tasks/overview) ------------------
def _q(s: str) -> str:
    return shlex.quote(s)


def _toolchain_layers(req: list[str]) -> str:
    """Infer Dockerfile install layers for common open-source toolchains listed in `environment.requires`."""
    tools = {r.split("@", 1)[0].split()[0].lower() for r in req if r.strip()}
    full_tools = {r.split("@", 1)[0].lower() for r in req if r.strip()}
    layers: list[str] = []
    py_tools = {"pytest", "pip", "pip3", "uv", "mypy", "ruff", "flake8", "tox", "nox", "poetry"}
    if tools & py_tools:
        pkgs = "python3-pip python3-venv"
        extra = " && pip3 install --break-system-packages pytest" if "pytest" in tools else ""
        layers.append(f"RUN apt-get update && apt-get install -y --no-install-recommends {pkgs} && rm -rf /var/lib/apt/lists/*{extra}")
    if (tools & {"node", "npm", "npx", "yarn", "pnpm", "vitest", "jest", "tsx", "eslint", "tsc"}) or "js test" in full_tools:
        layers.append("RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm && rm -rf /var/lib/apt/lists/*")
    if "bun" in tools:
        layers.append("RUN apt-get update && apt-get install -y --no-install-recommends curl unzip && rm -rf /var/lib/apt/lists/*"
                      " && curl -fsSL https://bun.sh/install | bash && ln -s /root/.bun/bin/bun /usr/local/bin/bun")
    if tools & {"cargo", "rustc"}:
        layers.append("RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*"
                      " && curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y\n"
                      'ENV PATH="/root/.cargo/bin:${PATH}"')
    if "go" in tools:
        layers.append("RUN apt-get update && apt-get install -y --no-install-recommends golang-go && rm -rf /var/lib/apt/lists/*")
    if tools & {"cmake", "ctest", "ninja"}:
        layers.append("RUN apt-get update && apt-get install -y --no-install-recommends cmake ninja-build && rm -rf /var/lib/apt/lists/*")
    return ("\n".join(layers) + "\n") if layers else ""


def _pass_if_py(pass_if: dict) -> str:
    """Self-contained Python snippet evaluating a `pass_if` threshold against captured stdout/stderr."""
    metric = pass_if["metric"]
    op = {"<": "<", "<=": "<=", ">": ">", ">=": ">=", "==": "=="}.get(pass_if.get("op", ">="), ">=")
    val = float(pass_if["value"])
    return (
        "import math, re, sys; "
        "out = re.sub(r'\\x1b(?:\\[[0-9;?]*[ -/]*[@-~]|\\][^\\x07\\x1b]*(?:\\x07|\\x1b\\\\))', '', sys.stdin.read()); "
        "num = r'[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)'; "
        "m = {}; "
        "[(m.__setitem__(k, float(ms[-1])) if (ms := re.findall(rf'\\b{lbl}\\s*:\\s*({num})\\s*ns\\b', out, re.I)) else None) "
        "for lbl, k in (('WNS', 'wns_ns'), ('TNS', 'tns_ns'), ('WHS', 'whs_ns'))]; "
        "[(m.__setitem__(k, float(ms[-1])) if (k not in m and (ms := re.findall(rf'(?m)^\\s*{lbl}(?:\\s+(?:max|min))?\\s+({num})\\s*$', out, re.I))) else None) "
        "for lbl, k in (('wns', 'wns_ns'), ('tns', 'tns_ns'), ('whs', 'whs_ns'))]; "
        "ep = re.findall(r'Failing endpoints:\\s*(\\d+)', out, re.I); "
        "ep and m.__setitem__('failing_endpoints', int(ep[-1])); "
        "tbl = re.search(rf'WNS\\(ns\\)\\s+TNS\\(ns\\)([^\\n]*)\\n(?:[ \\t-]*\\n)*[ \\t]*({num})[ \\t]+({num})', out, re.I); "
        "tbl and m.update(wns_ns=float(tbl[2]), tns_ns=float(tbl[3])); "
        f"v = m.get({metric!r}); "
        f"sys.exit(0 if (v is not None and math.isfinite(v) and v {op} {val!r}) else 1)"
    )


def write_harbor(task: dict, root: Path) -> Path:
    d = root / task["instance_id"]
    (d / "environment").mkdir(parents=True, exist_ok=True)
    (d / "tests").mkdir(exist_ok=True)
    (d / "solution").mkdir(exist_ok=True)
    (d / "instruction.md").write_text(task["problem_statement"].strip() + "\n")
    req = task["environment"]["requires"]
    (d / "task.toml").write_text(
        f'# Made by tracetap from session {task["session_id"]} ({task["agent"]}).\n'
        f'version = "1.0"\n\n[metadata]\nsource = "tracetap"\nrepo = {json.dumps(task["repo"])}\n'
        f'base_commit = {json.dumps(task["base_commit"])}\nrequires = {json.dumps(req)}\n'
        f'possible_leak = {str(task["quality"]["possible_leak"]).lower()}\nreplayed = {str(task["quality"]["replayed"]).lower()}\n'
        f'\n[verifier]\ntimeout_sec = 600.0\n'
        f'\n[environment]\nbuild_timeout_sec = 600.0\ncpus = 2\nmemory = "4G"\nstorage = "10G"\n')
    if task["start_diff"]:
        (d / "environment" / "start.diff").write_text(task["start_diff"])
    url = task["repo"] if "://" in task["repo"] else f"https://{task['repo']}.git"
    (d / "environment" / "Dockerfile").write_text(
        "# Start state: the repository at base_commit plus the uncommitted changes, with history sealed so the\n"
        "# future fix can't be read from .git. A template: add the project's own build dependencies.\n"
        + "".join(f"# Needs {r}: licensed tools aren't bundled; mount or layer them in.\n" for r in req)
        + "FROM ubuntu:24.04\nRUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates build-essential python3 \\\n"
        "  && rm -rf /var/lib/apt/lists/*\n"
        + _toolchain_layers(req)
        + "WORKDIR /app\n"
        f"RUN git clone {_q(url)} . && git checkout {_q(task['base_commit'])}\n"
        + ("COPY start.diff /tmp/start.diff\nRUN git apply /tmp/start.diff\n" if task["start_diff"] else "")
        + 'RUN rm -rf .git && git init -q && git add -A && git -c user.name=task -c user.email=task@local commit -qm start\n')
    patch = task["patch"]
    patch_uncommitted = task.get("patch_uncommitted") or ""
    code_patch, test_patch = split_patch(patch)
    uncommitted_code, uncommitted_test = split_patch(patch_uncommitted) if patch_uncommitted.strip() else ("", "")
    test_files = [f for f in parse_diff(patch) + parse_diff(patch_uncommitted) if f["is_test"]]
    checks = task["FAIL_TO_PASS"] + task["PASS_TO_PASS"]
    protected = list(dict.fromkeys(_referenced_test_paths(checks) + [f["path"] for f in test_files if not f["is_new"]]))
    new_tests = list(dict.fromkeys(f["path"] for f in test_files if f["is_new"]))
    lines = ["#!/usr/bin/env bash", "# Reward 1 if every FAIL_TO_PASS and PASS_TO_PASS command passes, else 0.", "cd /app", "ok=1"]
    # Protect test files against agent tampering by restoring from sealed HEAD and applying read-only test patches.
    # Protect test files against agent tampering by restoring each existing path from sealed HEAD.
    new_test_set = set(new_tests)
    for p in protected:
        if p not in new_test_set:
            lines.append(f"git checkout HEAD -- {_q(p)} 2>/dev/null || true")
    if new_tests:
        lines.append("rm -f " + " ".join(_q(p) for p in new_tests))
    apply_guard = " || { mkdir -p /logs/verifier; echo 0 > /logs/verifier/reward.txt; exit 1; }"
    if test_patch:
        (d / "tests" / "test.diff").write_text(test_patch)
        lines.append('git apply "$(dirname "$0")/test.diff"' + apply_guard)
    if uncommitted_test:
        (d / "tests" / "test_uncommitted.diff").write_text(uncommitted_test)
        lines.append('git apply "$(dirname "$0")/test_uncommitted.diff"' + apply_guard)
    # Replay selects one check to record its own exit code and timeout.
    lines.append('if [ "$#" -gt 0 ]; then\n  case "$1" in')
    for i, c in enumerate(checks):
        if c.get("pass_if"):
            py = _q(_pass_if_py(c["pass_if"]))
            lines.append(f"    {i}) _out=$(bash -c {_q(c['cmd'])} 2>&1); _rc=$?; printf '%s\\n' \"$_out\"; [ \"$_rc\" -eq 0 ] && printf '%s\\n' \"$_out\" | python3 -c {py}; exit $? ;;")
        else:
            lines.append(f"    {i}) exec bash -c {_q(c['cmd'])} ;;")
    lines.append("    *) exit 2 ;;\n  esac\nfi")
    for c in checks:
        if c.get("pass_if"):
            py = _q(_pass_if_py(c["pass_if"]))
            lines.append(f"_out=$(bash -c {_q(c['cmd'])} 2>&1); _rc=$?; printf '%s\\n' \"$_out\"; {{ [ \"$_rc\" -eq 0 ] && printf '%s\\n' \"$_out\" | python3 -c {py}; }} || ok=0")
        else:
            lines.append(f"bash -c {_q(c['cmd'])} || ok=0")
    lines += ["mkdir -p /logs/verifier", "echo $ok > /logs/verifier/reward.txt", '[ "$ok" = 1 ]']
    (d / "tests" / "test.sh").write_text("\n".join(lines) + "\n")
    (d / "solution" / "solution.diff").write_text(code_patch if (test_patch and code_patch.strip()) else patch)
    solve_lines = ['#!/usr/bin/env bash', '# The reference solution: the session\'s final diff.']
    if uncommitted_code.strip():
        (d / "solution" / "uncommitted.diff").write_text(uncommitted_code)
        solve_lines.append('cd /app && git apply "$(dirname "$0")/solution.diff" && git apply "$(dirname "$0")/uncommitted.diff"')
    else:
        solve_lines.append('cd /app && git apply "$(dirname "$0")/solution.diff"')
    (d / "solution" / "solve.sh").write_text("\n".join(solve_lines) + "\n")
    for f in (d / "tests" / "test.sh", d / "solution" / "solve.sh"):
        f.chmod(0o755)
    return d


def task_path(out: Path, task: dict) -> Path:
    return out / "tasks" / re.sub(r"[^a-z0-9-]", "_", task["agent"] or "agent") / task["day"] / f"{task['file']}.json"


def for_review(out: Path) -> list[dict]:
    """Review the exported task as received. Allow a first audit directly from traces."""
    files = sorted((out / "tasks").glob("*/*/*.json"))
    if not files and not (out / "tasks" / "tasks.jsonl").exists():
        return collect(out)[0]
    exported = []
    for path in files:
        task = json.loads(path.read_text())
        # Exported JSON may have been edited. Keep writes inside its original folder.
        if task_path(out, task) != path or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*", task["instance_id"]):
            raise ValueError(f"Invalid task location or instance_id in {path}")
        exported.append(task)
    return exported


def _restore(out: Path, task: dict):
    path = task_path(out, task)
    if not path.is_file():
        return
    try:
        old = json.loads(path.read_text())
    except ValueError:
        return
    quality = old.get("quality", {}) if isinstance(old, dict) else {}
    saved = {k: quality.pop(k) for k in ("replay", "qa") if k in quality}
    replayed = quality.get("replayed", False)
    quality["replayed"] = False
    if old == task:
        task["quality"].update(saved, replayed=replayed)


def write(out: Path, tasks: list[dict], qa_report: bool = False) -> Path:
    """Write one file per task beside the traces (and tasks.jsonl), and remove task files of sessions that
    no longer qualify. Returns the tasks.jsonl path."""
    root = out / "tasks"
    keep = set()
    for t in tasks:
        p = task_path(out, t)
        p.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(t, default=str, indent=1) + "\n"
        if not p.is_file() or p.read_text() != body:  # unchanged tasks keep their mtime: they aren't uploaded again
            p.write_text(body)
        keep.add(p)
    for old in root.glob("*/*/*.json"):
        if old not in keep:
            old.unlink()
    root.mkdir(parents=True, exist_ok=True)
    jsonl = root / "tasks.jsonl"
    jsonl.write_text("".join(json.dumps(t, default=str) + "\n" for t in tasks))
    report = root / "qa.jsonl"
    if qa_report or report.exists():
        report.write_text("".join(json.dumps({"instance_id": t["instance_id"], **t["quality"]["qa"]}) + "\n"
                                  for t in tasks if "qa" in t["quality"]))
    return jsonl


def run(out: Path | None = None, harbor: Path | None = None, explain: bool = False, resolve=None) -> int:
    out = out or config.load().out
    tasks, skipped = collect(out, resolve)
    jsonl = write(out, tasks)
    print(f"{len(tasks)} task(s) from {len(tasks) + len(skipped)} session(s) -> {jsonl}")
    for t in tasks:
        notes = [n for n, on in (("check: the prompt contains part of the fix", t["quality"]["possible_leak"]),
                                 ("check: a secret was redacted inside the diff", t["quality"]["patch_redacted"])) if on]
        print(f"  ✓ {t['instance_id']}  {len(t['FAIL_TO_PASS'])} fail→pass, {len(t['PASS_TO_PASS'])} pass→pass"
              + (f"  needs {', '.join(t['environment']['requires'])}" if t["environment"]["requires"] else "")
              + (f"  ({'; '.join(notes)})" if notes else ""))
    if explain:
        for s, why in skipped:
            print(f"  - {s.get('title') or s.get('session_id')}: {why}")
    elif skipped:
        print(f"  ({len(skipped)} other session(s) don't qualify; --explain says why)")
    if harbor:
        for t in tasks:
            write_harbor(t, harbor)
        print(f"Harbor task folders -> {harbor}")
    if any(not t["quality"]["replayed"] for t in tasks):
        print("Not yet replayed: build each environment and check that the start fails and the reference patch passes.")
    return 0
