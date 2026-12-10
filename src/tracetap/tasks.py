"""`tracetap tasks`: turn captured sessions into RL tasks (version 1).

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

Not in version 1 (see README): replaying each task in a container to prove the start state fails and the
reference patch passes; LLM-written problem statements; reward models from feedback.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path

import pyarrow.parquet as pq

from . import config, schema
from .redact import _R as REDACTED

TOOL_RE = re.compile(r"[A-Za-z0-9._@+-]+")


def _read(path: Path) -> list[dict]:
    return pq.read_table(path).to_pylist() if path.is_file() else []


def _failed(r: dict) -> bool:
    return bool(r.get("is_error")) or (r.get("exit_code") not in (None, 0))


def _check(r: dict) -> dict:
    tools = [f"{v['tool']}@{v['version']}" if v.get("version") else v["tool"] for v in (r.get("tool_versions") or []) if v.get("tool")]
    return {"cmd": r["command"], "category": r.get("category"), "tools": tools or list(r.get("tools") or [])}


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


def checks(runs: list[dict], skip: set[int] | None = None) -> tuple[list[dict], list[dict]]:
    """(FAIL_TO_PASS, PASS_TO_PASS) from a session's tool runs, in the order they first ran. `skip`: the `seq`
    of runs to leave out (cut_off)."""
    by_cmd: dict[str, list[dict]] = {}
    for r in sorted(runs, key=lambda r: (r.get("seq") or 0)):
        if r.get("command") and (r.get("seq") or 0) not in (skip or ()):
            by_cmd.setdefault(r["command"].strip(), []).append(r)
    f2p, p2p = [], []
    for cmd, rs in by_cmd.items():
        first_fail = next((i for i, r in enumerate(rs) if _failed(r)), None)
        if first_fail is not None and any(not _failed(r) for r in rs[first_fail + 1:]):
            f2p.append(_check(rs[-1]))
        elif first_fail is None:
            p2p.append(_check(rs[-1]))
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


def build(session: dict, turns: list[dict], runs: list[dict], day: str | None = None, file: str | None = None) -> tuple[dict | None, str]:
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
    f2p, p2p = checks(runs, cut_off(runs, turns))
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
        "environment": {"requires": requires, "network": "package registries only", "history": "sealed (single commit)"},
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
            t, why = build(s, _read(out / "turns" / rel), _read(out / "tool_runs" / rel), sp.parent.name, sp.stem)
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
        f'possible_leak = {str(task["quality"]["possible_leak"]).lower()}\nreplayed = false\n')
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
    for c in task["FAIL_TO_PASS"] + task["PASS_TO_PASS"]:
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


def write(out: Path, tasks: list[dict]) -> Path:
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
    if tasks:
        print("Not yet replayed: build each environment and check that the start fails and the reference patch passes.")
    return 0
