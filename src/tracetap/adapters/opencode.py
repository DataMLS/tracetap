"""OpenCode (sst/opencode).

Two storage layouts are supported:
* JSON files:  ~/.local/share/opencode/storage/{session/<project>/<sid>.json, message/<sid>/*.json, part/<mid>/*.json}
* SQLite:      ~/.local/share/opencode/opencode.db  (tables session / message / part with JSON `data`)
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, dumps, file_fingerprint


def opencode_data() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(os.environ.get("OPENCODE_DATA_DIR", f"{base}/opencode")).expanduser()


def _read_json(p: Path) -> dict | None:
    try:
        d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


class OpenCode(Adapter):
    name = "opencode"

    # -- discovery -----------------------------------------------------------
    def discover(self):
        root = opencode_data()
        storage = root / "storage"
        if (storage / "session").exists():
            for p in storage.glob("session/*/*.json"):
                sid = p.stem
                mdir = storage / "message" / sid
                fp = file_fingerprint(p, mdir) + "|" + _newest(mdir)
                yield Source(key=f"{self.name}:{sid}", path=p, fingerprint=fp)
        db = root / "opencode.db"
        if db.exists():
            fp = file_fingerprint(db, Path(str(db) + "-wal"))
            for sid in _db_session_ids(db):
                yield Source(key=f"{self.name}:db:{sid}", path=Path(f"{db}#{sid}"), fingerprint=fp)

    def find_session(self, session_id: str) -> Path | None:
        for src in self.discover():
            if src.key.endswith(session_id):
                return src.path
        return None

    # -- parsing -------------------------------------------------------------
    def parse(self, path: Path) -> list[Parsed]:
        s = str(path)
        if "#" in s and s.split("#")[0].endswith(".db"):
            db, sid = s.split("#", 1)
            session, messages = _load_db(Path(db), sid)
        else:
            session = _read_json(path) or {}
            sid = session.get("id") or path.stem
            storage = path.parents[2]
            messages = []
            for mp in sorted((storage / "message" / sid).glob("*.json")):
                m = _read_json(mp)
                if not m:
                    continue
                m["parts"] = [x for x in (_read_json(pp) for pp in sorted((storage / "part" / m.get("id", mp.stem)).glob("*.json"))) if x]
                messages.append(m)
        return self._build(session, sid, messages, str(path))

    def _build(self, session: dict, sid: str, messages: list[dict], src: str) -> list[Parsed]:
        t = session.get("time") or {}
        meta = {
            "agent": self.name,
            "session_id": sid,
            "source_path": src,
            "title": session.get("title"),
            "cwd": session.get("directory"),
            "agent_version": session.get("version"),
            "parent_session_id": session.get("parentID"),
            "started_at": S.parse_ts(t.get("created")),
        }
        messages.sort(key=lambda m: ((m.get("time") or {}).get("created") or 0, m.get("id", "")))
        steps: list[dict] = []
        for m in messages:
            role = m.get("role")
            ts = S.parse_ts((m.get("time") or {}).get("created"))
            model = m.get("modelID")
            tok = m.get("tokens") or {}
            usage = dict(
                input_tokens=tok.get("input"),
                output_tokens=tok.get("output"),
                reasoning_tokens=tok.get("reasoning"),
                cache_read_tokens=(tok.get("cache") or {}).get("read"),
                cache_write_tokens=(tok.get("cache") or {}).get("write"),
            ) if role == "assistant" and tok else {}
            parts = sorted(m.get("parts") or [], key=lambda p: p.get("id", ""))
            for p in parts:
                pt = p.get("type")
                pts = S.parse_ts((p.get("time") or {}).get("start")) or ts
                base = dict(timestamp=pts, step_id=p.get("id"), parent_id=m.get("id"), raw=dumps(p))
                if pt == "text":
                    if p.get("synthetic"):
                        steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=p.get("text")))
                    elif role == "user":
                        steps.append(S.new_step(**base, role="user", kind=S.USER_MESSAGE, text=p.get("text")))
                    else:
                        steps.append(S.new_step(**base, role="assistant", kind=S.ASSISTANT_MESSAGE, text=p.get("text"), model=model, **usage))
                        usage = {}
                elif pt == "reasoning":
                    steps.append(S.new_step(**base, role="assistant", kind=S.REASONING, text=p.get("text"), model=model, **usage))
                    usage = {}
                elif pt == "tool":
                    st = p.get("state") or {}
                    steps.append(
                        S.new_step(**base, role="assistant", kind=S.TOOL_CALL, tool_name=p.get("tool"), tool_call_id=p.get("callID"), tool_input=st.get("input"), model=model, **usage)
                    )
                    usage = {}
                    if st.get("status") in ("completed", "error"):
                        end = S.parse_ts((st.get("time") or {}).get("end")) or pts
                        steps.append(
                            S.new_step(
                                timestamp=end, role="tool", kind=S.TOOL_RESULT, tool_name=p.get("tool"), tool_call_id=p.get("callID"),
                                tool_output=st.get("output") if st.get("status") == "completed" else st.get("error"),
                                is_error=st.get("status") == "error", parent_id=m.get("id"),
                            )
                        )
                elif pt == "file" and role == "user":
                    steps.append(S.new_step(**base, role="user", kind=S.SYSTEM, text=f"[file] {p.get('filename') or p.get('url')}"))
                elif pt == "patch":
                    steps.append(S.new_step(**base, role="system", kind=S.OTHER, text=dumps({"patch_files": p.get("files")})))
            if usage:  # assistant message with no visible parts
                steps.append(S.new_step(timestamp=ts, role="assistant", kind=S.OTHER, model=model, **usage))
            if role == "assistant" and m.get("error"):
                steps.append(S.new_step(timestamp=ts, role="system", kind=S.SYSTEM, text=dumps(m["error"]), is_error=True))
        return [Parsed(meta=meta, steps=steps)] if steps else []


def _newest(d: Path) -> str:
    try:
        return str(max((p.stat().st_mtime_ns for p in d.iterdir()), default=0))
    except OSError:
        return "0"


def _connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def _db_session_ids(db: Path) -> list[str]:
    try:
        with _connect(db) as c:
            return [r[0] for r in c.execute("select id from session")]
    except sqlite3.Error:
        return []


def _rows(c: sqlite3.Connection, sql: str, args=()) -> list[dict]:
    cur = c.execute(sql, args)
    cols = [x[0] for x in cur.description]
    out = []
    for r in cur:
        d = dict(zip(cols, r))
        if isinstance(d.get("data"), (str, bytes)):
            try:
                d = {**d, **json.loads(d.pop("data"))}
            except ValueError:
                pass
        out.append(d)
    return out


def _load_db(db: Path, sid: str) -> tuple[dict, list[dict]]:
    try:
        with _connect(db) as c:
            sess = (_rows(c, "select * from session where id = ?", (sid,)) or [{}])[0]
            msgs = _rows(c, "select * from message where session_id = ?", (sid,))
            for m in msgs:
                m["parts"] = _rows(c, "select * from part where message_id = ?", (m.get("id"),))
            return sess, msgs
    except sqlite3.Error:
        return {}, []
