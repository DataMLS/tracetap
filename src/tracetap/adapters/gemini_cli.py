"""Gemini CLI: ~/.gemini/tmp/<project-hash>/chats/session-*.json(l)"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, dumps, file_fingerprint, flatten_content, iter_jsonl


def gemini_home() -> Path:
    return Path(os.environ.get("GEMINI_HOME", "~/.gemini")).expanduser()


def _text(content) -> str | None:
    # content may be a string, a list of Parts ({text}, {functionCall}...), or a single Part
    return flatten_content(content)


class GeminiCli(Adapter):
    name = "gemini-cli"

    def discover(self):
        root = gemini_home() / "tmp"
        if not root.exists():
            return
        for p in list(root.glob("*/chats/*.json")) + list(root.glob("*/chats/*.jsonl")):
            yield Source(key=f"{self.name}:{p}", path=p, fingerprint=file_fingerprint(p))

    def _load(self, path: Path) -> dict:
        if path.suffix == ".jsonl":  # newer append-only format: header line + one message per line
            data: dict = {"messages": []}
            for d in iter_jsonl(path):
                d.pop("__line__", None)
                if "messages" in d or "sessionId" in d and "type" not in d:
                    data.update({k: v for k, v in d.items() if k != "messages"})
                    data["messages"].extend(d.get("messages") or [])
                else:
                    data["messages"].append(d)
            return data
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))

    def parse(self, path: Path) -> list[Parsed]:
        try:
            data = self._load(path)
        except (OSError, ValueError):
            return []
        if isinstance(data, list):
            data = {"messages": data}
        meta = {
            "agent": self.name,
            "source_path": str(path),
            "session_id": data.get("sessionId") or path.stem,
            "started_at": S.parse_ts(data.get("startTime")),
            "title": data.get("summary"),
        }
        steps: list[dict] = []
        for m in data.get("messages") or []:
            if not isinstance(m, dict):
                continue
            ts = S.parse_ts(m.get("timestamp"))
            t = m.get("type") or m.get("role")
            base = dict(timestamp=ts, step_id=m.get("id"), raw=dumps(m))
            if t == "user":
                steps.append(S.new_step(**base, role="user", kind=S.USER_MESSAGE, text=_text(m.get("content"))))
                continue
            if t in ("gemini", "model", "assistant"):
                model = m.get("model")
                tok = m.get("tokens") or {}
                first = dict(
                    input_tokens=tok.get("input"),
                    output_tokens=tok.get("output"),
                    cache_read_tokens=tok.get("cached"),
                    reasoning_tokens=tok.get("thoughts"),
                )
                for th in m.get("thoughts") or []:
                    txt = th.get("description") if isinstance(th, dict) else str(th)
                    if isinstance(th, dict) and th.get("subject"):
                        txt = f"**{th['subject']}** {txt or ''}".strip()
                    steps.append(S.new_step(**{**base, "timestamp": S.parse_ts((th or {}).get("timestamp")) or ts}, role="assistant", kind=S.REASONING, text=txt, model=model, **first))
                    first = {}
                text = _text(m.get("content"))
                if text:
                    steps.append(S.new_step(**base, role="assistant", kind=S.ASSISTANT_MESSAGE, text=text, model=model, **first))
                    first = {}
                for tc in m.get("toolCalls") or []:
                    cid = tc.get("id")
                    tts = S.parse_ts(tc.get("timestamp")) or ts
                    steps.append(
                        S.new_step(timestamp=tts, role="assistant", kind=S.TOOL_CALL, tool_name=tc.get("name"), tool_call_id=cid, tool_input=tc.get("args"), model=model, **first)
                    )
                    first = {}
                    result = tc.get("result")
                    if result is not None or tc.get("resultDisplay"):
                        out = _function_response_text(result) or dumps(tc.get("resultDisplay"))
                        steps.append(
                            S.new_step(timestamp=tts, role="tool", kind=S.TOOL_RESULT, tool_name=tc.get("name"), tool_call_id=cid, tool_output=out, is_error=tc.get("status") in ("error", "cancelled"))
                        )
                if first:  # message had no content at all; keep the usage
                    steps.append(S.new_step(**base, role="assistant", kind=S.OTHER, model=model, **first))
                continue
            # info / error / warning
            steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=_text(m.get("content")), is_error=t == "error"))
        if data.get("lastUpdated"):
            meta["ended_at"] = S.parse_ts(data["lastUpdated"])
        return [Parsed(meta=meta, steps=steps)] if steps else []

    def find_transcript(self, session_id: str) -> Path | None:
        for src in self.discover():
            if session_id[:8] in src.path.name:
                return src.path
        return None


def _function_response_text(result) -> str | None:
    if result is None:
        return None
    if isinstance(result, list):
        parts = []
        for r in result:
            fr = r.get("functionResponse") if isinstance(r, dict) else None
            if fr:
                resp = fr.get("response")
                if isinstance(resp, dict) and "output" in resp:
                    parts.append(str(resp["output"]))
                else:
                    parts.append(dumps(resp) or "")
            else:
                parts.append(flatten_content(r) or "")
        return "\n".join(parts)
    return dumps(result)
