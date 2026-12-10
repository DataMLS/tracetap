"""Entry points called by the agents' own hook systems.

Hooks must be fast and must never break the agent, so ``tracetap hook <agent>`` only
reads the event, snapshots git (the session's start state on ``SessionStart``, its end state
otherwise), then hands the parse/write work to a detached background process and exits 0.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from . import adapters, gitinfo
from .config import blocked_reason, load, state_dir
from .store import save_outcome, save_start

log = logging.getLogger("tracetap")


def _read_stdin_json() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        data = sys.stdin.read()
        return json.loads(data) if data.strip() else {}
    except (ValueError, OSError):
        return {}


def _spawn_ingest(agent: str, path: Path) -> None:
    logf = open(state_dir() / "tracetap.log", "a")
    subprocess.Popen(
        [sys.executable, "-m", "tracetap", "ingest", str(path), "--agent", agent, "--quiet"],
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=logf,
        start_new_session=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).parents[1]), os.environ.get("PYTHONPATH")]))},
    )


def _outcome(agent: str, session_id: str | None, cwd: str | None, final: bool) -> None:
    cfg = load()
    if not (cfg.capture_git and session_id and cwd):
        return
    snap = gitinfo.snapshot(cwd, cfg.max_diff_chars)
    if snap:
        snap["outcome_is_final"] = final
        save_outcome(agent, session_id, snap)


def _start(agent: str, session_id: str | None, cwd: str | None) -> None:
    """SessionStart: record the exact state the agent begins from (HEAD + uncommitted changes)."""
    cfg = load()
    if not (cfg.capture_git and session_id and cwd):
        return
    snap = gitinfo.snapshot(cwd, cfg.max_diff_chars, phase="start")
    if snap:
        save_start(agent, session_id, snap)


def _heartbeat(agent: str) -> None:
    """Remember when each agent's hook last fired (shown by `tracetap doctor`)."""
    import datetime as dt

    p = state_dir() / "heartbeat.json"
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        data = {}
    data[agent] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, p)


def run(agent: str, argv: list[str]) -> int:
    agent = adapters.ALIASES.get(agent, agent)
    try:
        _heartbeat(agent)
        if blocked_reason(load()):  # paused or over the size cap: do nothing at all
            if agent in ("gemini-cli", "cursor"):
                print("{}")
            return 0
        if agent == "claude-code":
            # stdin: {session_id, transcript_path, cwd, hook_event_name, ...}
            ev = _read_stdin_json()
            if ev.get("hook_event_name") == "SessionStart":  # nothing to ingest yet; stdout must stay empty
                _start(agent, ev.get("session_id"), ev.get("cwd"))
                return 0
            path = ev.get("transcript_path")
            sid = ev.get("session_id")
            path = Path(path) if path else (adapters.get(agent).find_transcript(sid) if sid else None)
            _outcome(agent, sid, ev.get("cwd"), ev.get("hook_event_name") == "SessionEnd")
        elif agent == "codex":
            # notify program: last argv is JSON {type: agent-turn-complete, thread-id, turn-id, cwd, ...}
            ev = {}
            for a in reversed(argv):
                try:
                    ev = json.loads(a)
                    break
                except ValueError:
                    continue
            if not ev:
                ev = _read_stdin_json()
            tid = ev.get("thread-id") or ev.get("thread_id") or ev.get("session_id")
            path = adapters.get(agent).find_rollout(tid) if tid else None
            _outcome(agent, tid, ev.get("cwd"), False)
        elif agent == "gemini-cli":
            ev = _read_stdin_json()
            if ev.get("hook_event_name") == "SessionStart":
                _start(agent, ev.get("session_id"), ev.get("cwd"))
                print("{}")
                return 0
            sid = ev.get("session_id")
            path = ev.get("transcript_path")
            path = Path(path) if path else (adapters.get(agent).find_transcript(sid) if sid else None)
            _outcome(agent, sid, ev.get("cwd"), ev.get("hook_event_name") == "SessionEnd")
            print("{}")  # gemini expects JSON (or nothing) on stdout
        elif agent == "cursor":
            # stdin: {conversation_id, generation_id, hook_event_name, workspace_roots, status}
            ev = _read_stdin_json()
            sid = ev.get("conversation_id")
            path = adapters.get(agent).session_path(sid) if sid else None
            roots = ev.get("workspace_roots") or []
            _outcome(agent, sid, roots[0] if roots else None, False)
            print("{}")  # cursor reads JSON from stdout
        elif agent == "opencode":
            sid = next((argv[i + 1] for i, a in enumerate(argv) if a == "--session" and i + 1 < len(argv)), None)
            cwd = next((argv[i + 1] for i, a in enumerate(argv) if a == "--cwd" and i + 1 < len(argv)), None)
            path = adapters.get(agent).find_session(sid) if sid else None
            _outcome(agent, sid, cwd, False)
        elif agent == "pi":
            # the extension passes: --event start|settled|shutdown --session <id> --file <session.jsonl> --cwd <dir>
            arg = lambda name: next((argv[i + 1] for i, a in enumerate(argv) if a == name and i + 1 < len(argv)), None)  # noqa: E731
            sid, cwd, file = arg("--session"), arg("--cwd"), arg("--file")
            if arg("--event") == "start":  # nothing to ingest yet
                _start(agent, sid, cwd)
                return 0
            path = Path(file) if file else (adapters.get(agent).find_session(sid) if sid else None)
            _outcome(agent, sid, cwd, arg("--event") == "shutdown")
        else:
            path = None
        if path and Path(str(path).split("#")[0]).exists():
            _spawn_ingest(agent, Path(path))
        else:  # couldn't pinpoint the session: incremental sync of that agent is cheap
            subprocess.Popen(
                [sys.executable, "-m", "tracetap", "sync", "--agent", agent, "--quiet"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
    except Exception as e:  # never fail the host agent
        try:
            with open(state_dir() / "tracetap.log", "a") as f:
                f.write(f"hook {agent} error: {e!r}\n")
        except OSError:
            pass
    return 0
