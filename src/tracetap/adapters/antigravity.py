"""Google Antigravity (EXPERIMENTAL).

Antigravity keeps each conversation in ``~/.gemini/antigravity-cli/conversations/<id>.db``
(SQLite; table ``steps`` with protobuf blobs and no published schema). We decode the
protobuf schemalessly and map the step types we have identified:

  14  -> user input            (payload field 19.2 = prompt text)
  15  -> model response        (field 20.1 = text, 20.3 = thinking summary, 20.7[] = tool calls {1 id, 2 name, 3 args})
  17  -> error
  101 -> system notification   (field 114)
  other (mostly >= 100) -> tool execution results; all readable strings are kept in tool_output

Unknown fields are never dropped silently: with include_raw = true the full decoded tree is kept.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, file_fingerprint


def antigravity_dirs() -> list[Path]:
    env = os.environ.get("ANTIGRAVITY_HOME")
    roots = [Path(env).expanduser()] if env else [Path("~/.gemini/antigravity-cli").expanduser(), Path("~/.gemini/antigravity").expanduser()]
    return [r / "conversations" for r in roots if (r / "conversations").exists()]


# --- schemaless protobuf ----------------------------------------------------
def _varint(b: bytes, i: int) -> tuple[int, int]:
    v = s = 0
    while True:
        x = b[i]
        i += 1
        v |= (x & 0x7F) << s
        s += 7
        if x < 0x80:
            return v, i


def decode(b: bytes, depth: int = 0) -> list | None:
    """Returns [(field, value)] where value is int | str | list(nested) | bytes; None if not a message."""
    out: list = []
    i, n = 0, len(b)
    try:
        while i < n:
            key, i = _varint(b, i)
            f, w = key >> 3, key & 7
            if f == 0:
                return None
            if w == 0:
                v, i = _varint(b, i)
                out.append((f, v))
            elif w == 1:
                i += 8
            elif w == 5:
                i += 4
            elif w == 2:
                ln, i = _varint(b, i)
                sub = b[i : i + ln]
                i += ln
                if i > n:
                    return None
                nested = decode(sub, depth + 1) if depth < 20 and ln else None
                text = None
                try:
                    t = sub.decode("utf-8")
                    if t and sum(c.isprintable() or c in "\n\r\t" for c in t) / len(t) > 0.97:
                        text = t
                except UnicodeDecodeError:
                    pass
                if text is not None and (nested is None or len(text) > 3):
                    out.append((f, text))
                elif nested is not None:
                    out.append((f, nested))
                else:
                    out.append((f, sub))
            else:
                return None
        return out
    except IndexError:
        return None


def _get(msg, *path):
    """All values at a field path."""
    cur = [msg]
    for f in path:
        nxt = []
        for m in cur:
            if isinstance(m, list):
                nxt += [v for k, v in m if k == f]
        cur = nxt
    return cur


def _first_str(msg, *path) -> str | None:
    return next((v for v in _get(msg, *path) if isinstance(v, str)), None)


def _strings(msg, skip=(5,)) -> list[str]:
    out = []
    for k, v in msg or []:
        if k in skip:
            continue
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out += _strings(v, ())
    return out


def _to_json(msg):
    if not isinstance(msg, list):
        return msg if not isinstance(msg, bytes) else f"<{len(msg)} bytes>"
    return [[k, _to_json(v)] for k, v in msg]


class Antigravity(Adapter):
    name = "antigravity"

    def discover(self):
        for d in antigravity_dirs():
            for p in d.glob("*.db"):
                yield Source(key=f"{self.name}:{p}", path=p, fingerprint=file_fingerprint(p, Path(f"{p}-wal")))

    def parse(self, path: Path) -> list[Parsed]:
        try:
            from .cursor import connect_ro

            con = connect_ro(path)
            rows = list(con.execute("select idx, step_type, status, step_payload from steps order by idx"))
            meta_row = con.execute("select trajectory_id, cascade_id from trajectory_meta limit 1").fetchone()
            con.close()
        except sqlite3.Error:
            return []
        meta = {"agent": self.name, "session_id": path.stem, "source_path": str(path)}
        if meta_row:
            meta["extra"] = json.dumps({"trajectory_id": meta_row[0], "cascade_id": meta_row[1]})
        steps: list[dict] = []
        pending_calls: list[tuple[str, str]] = []
        for idx, stype, status, payload in rows:
            msg = decode(payload or b"") or []
            secs = next((v for v in _get(msg, 5, 1, 1) if isinstance(v, int)), None)
            ts = S.parse_ts(secs) if secs else None
            raw = json.dumps(_to_json(msg), ensure_ascii=False)
            base = dict(timestamp=ts, step_id=str(idx), raw=raw)
            if stype == 14:
                text = _first_str(msg, 19, 2)
                steps.append(S.new_step(**base, role="user", kind=S.USER_MESSAGE, text=text))
                if not meta.get("cwd"):
                    uri = next((v for v in _get(msg, 19, 12, 12) if isinstance(v, str)), None)
                    if uri:
                        meta["cwd"] = uri.removeprefix("file://")
            elif stype == 15:
                thinking = _first_str(msg, 20, 3)
                if thinking:
                    steps.append(S.new_step(**base, role="assistant", kind=S.REASONING, text=thinking))
                text = _first_str(msg, 20, 1)
                if text:
                    steps.append(S.new_step(**base, role="assistant", kind=S.ASSISTANT_MESSAGE, text=text))
                for call in _get(msg, 20, 7):
                    if not isinstance(call, list):
                        continue
                    cid, name, args = _first_str(call, 1), _first_str(call, 2), _first_str(call, 3)
                    pending_calls.append((cid, name))
                    steps.append(S.new_step(**base, role="assistant", kind=S.TOOL_CALL, tool_name=name, tool_call_id=cid, tool_input=args))
            elif stype == 17:
                steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text="\n".join(_strings(msg)), is_error=True))
            elif stype == 101:
                steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=_first_str(msg, 114, 1) or "\n".join(_strings(msg))))
            elif stype in (23,):
                continue  # bookkeeping
            else:
                cid, name = pending_calls.pop(0) if pending_calls else (None, None)
                out = "\n".join(s for s in _strings(msg) if not s.startswith(("type.googleapis.com/", "file:///")))
                steps.append(
                    S.new_step(**base, role="tool", kind=S.TOOL_RESULT, tool_call_id=cid, tool_name=name, tool_output=out, is_error=status not in (None, 3))
                )
        return [Parsed(meta=meta, steps=steps)] if steps else []
