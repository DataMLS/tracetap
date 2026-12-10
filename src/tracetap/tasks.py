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
import json
import os
import re
import shlex
from pathlib import Path

import pyarrow.parquet as pq

from . import config, metrics, schema, toolruns
from .redact import _R as REDACTED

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
_REDIRECT = re.compile(r"^[<>&]*[<>][<>&]*$")


def _strip_redirects(toks: list[str]) -> list[str]:
    """Drop `2>&1`, `> file`, `2>/dev/null` and the like (shlex splits them into fd, operator, target)."""
    out: list[str] = []
    i = 0
    while i < len(toks):
        if _REDIRECT.match(toks[i]):
            if out and out[-1].isdigit():
                out.pop()  # the file descriptor before the operator
            i += 2  # the operator and its target
            continue
        out.append(toks[i])
        i += 1
    return out


def split_checks(command: str) -> list[dict]:
    """The test, build and EDA commands inside one shell line, each as its core command: no pipes into filters, no
    redirections, with the directory a preceding `cd` put it in. Agents rarely run a check bare
    (`cd pkg && cargo test 2>&1 | tail -40`), and rarely the same way twice; the core command is what stays the
    same between runs, and what gives a meaningful exit status when it's replayed.

    Each: {"cmd", "cwd" (or None), "piped" (its exit status was hidden by a pipe), "tools", "category"}."""
    found: list[dict] = []
    text = toolruns._HEREDOC.sub("", command).replace("\\\n", " ")
    cwd = None
    for line in text.splitlines():
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = "#"
        try:
            toks = list(lex)
        except ValueError:  # unbalanced quotes: not a line we can take apart
            continue
        pipelines: list[list[list[str]]] = [[[]]]
        for t in toks:
            if t in _CONTROL:
                pipelines.append([[]])
            elif t in ("|", "|&"):
                pipelines[-1].append([])
            else:
                pipelines[-1][-1].append(t)
        for stages in pipelines:
            first = _strip_redirects(stages[0])
            if not first:
                continue
            if first[0] == "cd" and len(stages) == 1:
                if len(first) > 1:
                    cwd = first[1] if first[1].startswith(("/", "~")) or not cwd else f"{cwd.rstrip('/')}/{first[1]}"
                continue
            core = shlex.join(first)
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
    it and the run held no other check. None: can't tell."""
    m = metrics.extract(check["cmd"], output) if alone else {}
    bad = sum(m.get(k) or 0 for k in ("failed", "errors", "packages_failed"))
    good = sum(m.get(k) or 0 for k in ("passed", "packages_passed"))
    if bad or ("wns_ns" in m and m["wns_ns"] < 0):
        return "fail", m
    if good or m.get("timing_met") or ("wns_ns" in m and m["wns_ns"] >= 0):
        return "pass", m
    if check["piped"]:
        return None, m
    if alone:
        return ("fail" if failed else "pass"), m
    return (None if failed else "pass"), m  # several checks in one failing run: which one failed isn't known


def _place(cwd: str | None, session: dict) -> tuple[bool, str]:
    """(usable, directory relative to the repository root) for a check that ran in `cwd` (from a `cd`, relative to
    the session's folder). Not usable: it ran outside the repository, so it can't be replayed in a clone."""
    root, start = session.get("repo_root"), session.get("cwd")
    if not root:
        return (not (cwd or "").startswith(("/", "~")), cwd or "")
    here = Path(os.path.expanduser(cwd)) if cwd and cwd.startswith(("/", "~")) else Path(start or root) / (cwd or "")
    try:
        rel = Path(os.path.normpath(here)).relative_to(os.path.normpath(root)).as_posix()
    except ValueError:
        return False, ""
    return True, "" if rel == "." else rel


def checks(runs: list[dict], skip: set[int] | None = None, outputs: dict | None = None, session: dict | None = None) -> tuple[list[dict], list[dict]]:
    """(FAIL_TO_PASS, PASS_TO_PASS) from a session's tool runs, in the order they first ran. A check is a core
    command (split_checks) in a directory. FAIL_TO_PASS: it failed, and passed the last time its result was known.
    PASS_TO_PASS: it passed every time. `skip`: the `seq` of runs to leave out (cut_off)."""
    outputs, session = outputs or {}, session or {}
    seen: dict[tuple[str, str], dict] = {}
    for r in sorted(runs, key=lambda r: (r.get("seq") or 0)):
        if not r.get("command") or (r.get("seq") or 0) in (skip or ()):
            continue
        found = split_checks(r["command"])
        for c in found:
            ok, where = _place(c["cwd"], session)
            if not ok:
                continue
            result, m = outcome(c, len(found) == 1, outputs.get(r.get("tool_call_id")), _failed(r))
            if result is None:
                continue
            e = seen.setdefault((where, c["cmd"]), {"check": c, "where": where, "results": [], "versions": {}})
            e["results"].append((result, m))
            e["versions"].update({v["tool"]: v.get("version") for v in r.get("tool_versions") or [] if v.get("tool")})
    f2p, p2p = [], []
    for (where, cmd), e in seen.items():
        results = [x for x, _ in e["results"]]
        if results[-1] != "pass":
            continue
        first_fail = results.index("fail") if "fail" in results else None
        start = e["results"][first_fail][1] if first_fail is not None else {}
        end = e["results"][-1][1]
        check = {"cmd": f"cd {shlex.quote(where)} && {cmd}" if where else cmd, "category": e["check"]["category"],
                 "tools": [f"{t}@{e['versions'][t]}" if e["versions"].get(t) else t for t in e["check"]["tools"]],
                 "metrics": {"start": start, "end": end}}
        if "wns_ns" in end and end["wns_ns"] >= 0 and ("wns_ns" not in start or start["wns_ns"] < 0):
            check["pass_if"] = {"metric": "wns_ns", "op": ">=", "value": 0}
        (f2p if first_fail is not None else p2p).append(check)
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
            elif re.match(r"(keep|must|should)\b", msg, re.I):
                kind = "requirement"
            elif interrupted or re.match(r"(no|don't|don’t|actually|instead)\b", msg, re.I):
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


def build(session: dict, turns: list[dict], runs: list[dict], day: str | None = None, file: str | None = None,
          steps: list[dict] | None = None) -> tuple[dict | None, str]:
    """(task, "") if the session qualifies, else (None, why not). `day` and `file`: where its trace files are
    (<table>/<agent>/<day>/<file>.parquet), so the task file sits beside them."""
    repo = session.get("repo_id") or session.get("git_repo_url")
    base = session.get("vcs_revision_start") or session.get("start_git_head") or session.get("git_commit_start")
    patch = session.get("end_git_diff") or ""
    commits = session.get("session_commits") or []
    if not repo or not base:
        return None, "no repository or starting commit recorded"
    if not patch.strip() and not commits:
        return None, "it changed nothing (no final diff or commit)"
    outputs = {s["tool_call_id"]: s.get("tool_output") for s in steps or []
               if s.get("kind") == "tool_result" and s.get("tool_call_id")}
    f2p, p2p = checks(runs, cut_off(runs, turns), outputs, session)
    if not f2p:
        return None, "no command failed and then passed (nothing to verify a solution with)"
    prompts = [t.get("user_prompt") for t in sorted(turns, key=lambda t: t.get("turn_index") or 0) if t.get("user_prompt")]
    statement = session.get("first_user_prompt") or (prompts[0] if prompts else "")
    if not statement.strip():
        return None, "no request to use as the problem statement"
    requires = sorted({t for c in f2p + p2p for t in c["tools"]})
    sid = session["session_id"]
    task = {
        "instance_id": f"tt-{hashlib.sha256(f'{repo}:{sid}'.encode()).hexdigest()[:10]}-{re.sub(r'[^A-Za-z0-9._-]', '_', sid)[:60]}",
        "source": "tracetap",
        "agent": session.get("agent"),
        "session_id": sid,
        "day": day,
        "file": file,
        "repo": repo,
        "base_commit": base,
        "start_diff": session.get("start_git_diff") or "",
        "created_at": (session.get("started_at").isoformat() if session.get("started_at") else None),
        "problem_statement": statement,
        "followups": [p for p in prompts[1:] if p.strip() and not _is_interrupt(p)],
        "patch": patch,
        "commits": [{"revision": c.get("revision"), "subject": c.get("subject")} for c in commits],
        "FAIL_TO_PASS": f2p,
        "PASS_TO_PASS": p2p,
        "reward": {"type": "binary", "shaped": [
            {"cmd": c["cmd"], "metric": "wns_ns", "start": c["metrics"]["start"]["wns_ns"], "end": c["metrics"]["end"]["wns_ns"]}
            for c in f2p if c.get("pass_if") and "wns_ns" in c["metrics"]["start"]]},
        "judge": _judge(turns, session, steps or [], runs),
        "environment": {"repo_root": session.get("repo_root"), "requires": requires, "network": "package registries only", "history": "sealed (single commit)"},
        "feedback": {"interruptions": session.get("num_interruptions") or 0, "tool_errors": session.get("num_tool_errors") or 0,
                     "turns": session.get("num_turns") or 0, "committed": bool(commits)},
        "quality": {"tier": "fail_to_pass", "possible_leak": _leaks(statement, patch),
                    "patch_redacted": REDACTED in patch or REDACTED in (session.get("start_git_diff") or ""), "replayed": False},
    }
    return task, ""


def collect(out: Path) -> tuple[list[dict], list[tuple[dict, str]]]:
    """(tasks, [(session row, why it doesn't qualify)]) for every session in the folder."""
    tasks, skipped = [], []
    for sp in sorted((out / "sessions").glob("*/*/*.parquet")):
        rel = sp.relative_to(out / "sessions")
        for s in _read(sp):
            runs = _read(out / "tool_runs" / rel)
            steps = _read(out / "steps" / rel, ["kind", "tool_call_id", "tool_output", "is_error"]) if runs else []
            t, why = build(s, _read(out / "turns" / rel), runs, sp.parent.name, sp.stem, steps)
            if t:
                _restore(out, t)
            (tasks.append(t) if t else skipped.append((s, why)))
    return tasks, skipped


# --- Harbor / Terminal-Bench task folders (https://docs.harborframework.com/tasks/overview) ------------------
def _q(s: str) -> str:
    return shlex.quote(s)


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
        f'possible_leak = {str(task["quality"]["possible_leak"]).lower()}\nreplayed = {str(task["quality"]["replayed"]).lower()}\n')
    if task["start_diff"]:
        (d / "environment" / "start.diff").write_text(task["start_diff"])
    url = task["repo"] if "://" in task["repo"] else f"https://{task['repo']}.git"
    (d / "environment" / "Dockerfile").write_text(
        "# Start state: the repository at base_commit plus the uncommitted changes, with history sealed so the\n"
        "# future fix can't be read from .git. A template: add the project's own build dependencies.\n"
        + "".join(f"# Needs {r}: licensed tools aren't bundled; mount or layer them in.\n" for r in req)
        + "FROM ubuntu:24.04\nRUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates build-essential python3 \\\n"
        "  && rm -rf /var/lib/apt/lists/*\nWORKDIR /app\n"
        f"RUN git clone {_q(url)} . && git checkout {_q(task['base_commit'])}\n"
        + ("COPY start.diff /tmp/start.diff\nRUN git apply /tmp/start.diff\n" if task["start_diff"] else "")
        + 'RUN rm -rf .git && git init -q && git add -A && git -c user.name=task -c user.email=task@local commit -qm start\n')
    lines = ["#!/usr/bin/env bash", "# Reward 1 if every FAIL_TO_PASS and PASS_TO_PASS command passes, else 0.", "cd /app", "ok=1"]
    # Replay selects one check to record its own exit code and timeout.
    checks = task["FAIL_TO_PASS"] + task["PASS_TO_PASS"]
    lines.append('if [ "$#" -gt 0 ]; then\n  case "$1" in')
    for i, c in enumerate(checks):
        lines.append(f"    {i}) exec bash -c {_q(c['cmd'])} ;;")
    lines.append("    *) exit 2 ;;\n  esac\nfi")
    for c in checks:
        lines.append(f"bash -c {_q(c['cmd'])} || ok=0")
    lines += ["mkdir -p /logs/verifier", "echo $ok > /logs/verifier/reward.txt", '[ "$ok" = 1 ]']
    (d / "tests" / "test.sh").write_text("\n".join(lines) + "\n")
    (d / "solution" / "solution.diff").write_text(task["patch"])
    (d / "solution" / "solve.sh").write_text("#!/usr/bin/env bash\n# The reference solution: the session's final diff.\ncd /app && git apply \"$(dirname \"$0\")/solution.diff\"\n")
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


def run(out: Path | None = None, harbor: Path | None = None, explain: bool = False) -> int:
    out = out or config.load().out
    tasks, skipped = collect(out)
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
