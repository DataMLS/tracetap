"""Turn parsed sessions into Parquet files, plus the small bits of local state tracetap keeps.

Layout (one file per session per table, rewritten atomically whenever the session grows):

    <out>/steps/<agent>/<YYYY-MM-DD>/<session_id>.parquet
    <out>/turns/<agent>/<YYYY-MM-DD>/<session_id>.parquet
    <out>/sessions/<agent>/<YYYY-MM-DD>/<session_id>.parquet
    <out>/tool_runs/<agent>/<YYYY-MM-DD>/<session_id>.parquet   (only for sessions that ran build/test/EDA tools)

Query everything with e.g. DuckDB: ``select * from '<out>/steps/**/*.parquet'``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from . import gitinfo, schema, toolruns, vcs
from .config import Config, state_dir
from .redact import redact

_SAFE = re.compile(r"[^A-Za-z0-9._\-]")
_TEXT_STEP_FIELDS = ("text", "tool_input", "tool_output", "raw")
_TEXT_SESSION_FIELDS = ("title", "first_user_prompt", "final_assistant_message", "end_git_diff", "end_git_diff_stat",
                        "start_git_diff", "start_git_diff_stat", "extra")
_TEXT_TURN_FIELDS = ("user_prompt", "assistant_response", "assistant_text_all", "next_user_message")


# --- git snapshot sidecars captured by hooks (start: SessionStart, end: every turn end) ---------
def _outcome_path(agent: str, session_id: str, kind: str = "outcomes") -> Path:
    d = state_dir() / kind / agent
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_SAFE.sub('_', session_id)}.json"


def save_outcome(agent: str, session_id: str, outcome: dict) -> None:
    _atomic_write_text(_outcome_path(agent, session_id), json.dumps(outcome))


def load_outcome(agent: str, session_id: str) -> dict | None:
    return _load_sidecar(_outcome_path(agent, session_id))


def save_start(agent: str, session_id: str, snap: dict) -> None:
    """Keep only the first snapshot: SessionStart also fires on resume / clear / compact."""
    p = _outcome_path(agent, session_id, "starts")
    if not p.exists():
        _atomic_write_text(p, json.dumps(snap))


def load_start(agent: str, session_id: str) -> dict | None:
    return _load_sidecar(_outcome_path(agent, session_id, "starts"))


def _load_sidecar(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


# --- incremental sync state -------------------------------------------------
class SyncState:
    def __init__(self) -> None:
        self.path = state_dir() / "sync_state.json"
        try:
            self.data: dict = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    # The schema version is part of every stored fingerprint, so after an upgrade each session is rewritten once.
    def unchanged(self, key: str, fingerprint: str) -> bool:
        return self.data.get(key) == f"{fingerprint}|v{schema.SCHEMA_VERSION}"

    def mark(self, key: str, fingerprint: str) -> None:
        self.data[key] = f"{fingerprint}|v{schema.SCHEMA_VERSION}"

    def save(self) -> None:
        # merge with whatever another process wrote meanwhile
        try:
            on_disk = json.loads(self.path.read_text())
        except (OSError, ValueError):
            on_disk = {}
        on_disk.update(self.data)
        _atomic_write_text(self.path, json.dumps(on_disk))


# --- writing ----------------------------------------------------------------
def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _write_table(rows: list[dict], sch: pa.Schema, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=sch)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".parquet")
    os.close(fd)
    pq.write_table(table, tmp, compression="zstd")
    os.replace(tmp, path)


def _clean(rows: list[dict], fields: tuple[str, ...], cfg: Config) -> None:
    for r in rows:
        for f in fields:
            v = r.get(f)
            if v is None:
                continue
            if not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False, default=str)
            if cfg.redact:
                v = redact(v)
            if cfg.max_field_chars and len(v) > cfg.max_field_chars:
                v = v[: cfg.max_field_chars] + f"... [truncated {len(v) - cfg.max_field_chars} chars]"
            r[f] = v


def write_session(meta: dict, steps: list[dict], cfg: Config) -> dict:
    """Derive turns + session row, scrub, and write all three tables. Returns the session row."""
    agent = meta["agent"]
    sid = meta["session_id"]
    if not cfg.include_sidechains:
        steps = [s for s in steps if not s.get("is_sidechain")]
    if not cfg.include_raw:
        for s in steps:
            s["raw"] = None
    for s in steps:
        s["session_id"], s["agent"] = sid, agent
        for k in ("tool_input",):
            if s.get(k) is not None and not isinstance(s[k], str):
                s[k] = json.dumps(s[k], ensure_ascii=False, default=str)
    schema.assign_sequence(steps)
    turns = schema.build_turns(sid, agent, steps)

    for snap in (load_start(agent, sid), load_outcome(agent, sid)):
        for k, v in (snap or {}).items():
            if k in ("outcome_captured_at", "start_captured_at"):
                v = schema.parse_ts(v)
            if k in ("git_repo_url", "git_branch") and meta.get(k):
                continue
            meta[k] = v
    session = schema.finalize_session(meta, steps, turns)
    session["git_repo_url"] = gitinfo.strip_credentials(session.get("git_repo_url"))  # adapters (codex) record it too
    if cfg.capture_git:
        _add_provenance(session, turns)
    runs = toolruns.build_tool_runs(sid, agent, steps, session.get("cwd"), cfg.max_artifact_hash_mb) if cfg.capture_tool_runs else []

    _clean(steps, _TEXT_STEP_FIELDS, cfg)
    _clean(turns, _TEXT_TURN_FIELDS, cfg)
    _clean([session], _TEXT_SESSION_FIELDS, cfg)
    _clean(runs, ("command",), cfg)
    if cfg.redact:
        for c in session.get("session_commits") or []:
            c["subject"] = redact(c["subject"]) if c.get("subject") else c.get("subject")

    day = (session["started_at"] or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%d")
    fname = f"{_SAFE.sub('_', sid)}.parquet"
    a = _SAFE.sub("_", agent)
    out = cfg.out
    _write_table(steps, schema.STEP_SCHEMA, out / "steps" / a / day / fname)
    _write_table(turns, schema.TURN_SCHEMA, out / "turns" / a / day / fname)
    _write_table([session], schema.SESSION_SCHEMA, out / "sessions" / a / day / fname)
    if runs:
        _write_table(runs, schema.TOOL_RUN_SCHEMA, out / "tool_runs" / a / day / fname)
    return session


def _add_provenance(session: dict, turns: list[dict]) -> None:
    """Fill repo identity, start / end revision and the session's commits (vcs.py), per session and per turn."""
    try:
        prov = vcs.provenance(session.get("cwd"), session.get("started_at"), session.get("ended_at"),
                              [(t["turn_index"], t["started_at"]) for t in turns])
    except Exception:  # provenance is best effort: never lose a session over it
        prov = None
    if not prov:
        return
    sp = prov["session"]
    # most exact source wins: the SessionStart hook's HEAD, then the agent's own record (codex), then the reflog
    sp["vcs_revision_start"] = session.get("start_git_head") or session.get("git_commit_start") or sp.get("vcs_revision_start")
    if sp.get("vcs") == "git":
        session["git_commit_start"] = session.get("git_commit_start") or sp["vcs_revision_start"]
        session["end_git_head"] = session.get("end_git_head") or sp.get("vcs_revision_end")
    for k, v in sp.items():
        session[k] = v
    for t in turns:
        t.update(prov["turns"].get(t["turn_index"], {}))
