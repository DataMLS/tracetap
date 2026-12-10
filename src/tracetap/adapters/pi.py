"""Pi coding agent: ~/.pi/agent/sessions/--<cwd>--/<timestamp>_<session-id>.jsonl

One JSON object per line. The first is the header (`type: "session"`); the rest are entries that form a tree
through `id` / `parentId` (https://github.com/badlogic/pi-mono, docs/session-format.md, version 3). Going back
and trying something else adds a sibling branch to the same file. The current branch is the path from the last
entry written up to its root; entries on other branches are kept, marked as sidechain steps.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, file_fingerprint, flatten_content, iter_jsonl


def pi_home() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent")).expanduser()


def pi_sessions() -> Path:
    d = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    return Path(d).expanduser() if d else pi_home() / "sessions"


class Pi(Adapter):
    name = "pi"

    def discover(self):
        root = pi_sessions()
        if root.exists():
            for p in root.rglob("*.jsonl"):
                yield Source(key=f"{self.name}:{p}", path=p, fingerprint=file_fingerprint(p))

    def find_session(self, session_id: str) -> Path | None:
        hits = sorted(pi_sessions().rglob(f"*_{session_id}.jsonl"))
        return hits[-1] if hits else None

    def parse(self, path: Path) -> list[Parsed]:
        meta: dict = {"agent": self.name, "source_path": str(path)}
        entries: list[tuple[dict, str | None]] = []
        extra: dict = {}
        for d in iter_jsonl(path):
            raw = d.pop("__line__", None)
            if d.get("type") == "session":
                meta["session_id"] = d.get("id")
                meta["cwd"] = d.get("cwd")
                meta["started_at"] = S.parse_ts(d.get("timestamp"))
                if d.get("version") is not None:
                    extra["format_version"] = d["version"]
                if d.get("parentSession"):  # /fork or /clone: the file it came from, named <timestamp>_<id>.jsonl
                    extra["parent_session_file"] = d["parentSession"]
                    meta["parent_session_id"] = Path(d["parentSession"]).stem.split("_", 1)[-1]
                continue
            entries.append((d, raw))

        # The current branch: from the last entry written, up through parentId. Version 1 files have no ids.
        by_id = {d["id"]: d for d, _ in entries if d.get("id")}
        active: set[str] | None = None
        if by_id and entries[-1][0].get("id"):
            active, cur = set(), entries[-1][0]
            while cur and cur.get("id") not in active:
                active.add(cur["id"])
                cur = by_id.get(cur.get("parentId"))

        steps: list[dict] = []
        model = None
        tok = dict.fromkeys(("input", "output", "cacheRead", "cacheWrite", "reasoning"), 0)
        cost = 0.0

        def usage(u) -> None:
            nonlocal cost
            if isinstance(u, dict):
                for k in tok:
                    tok[k] += u.get(k) or 0
                cost += ((u.get("cost") or {}).get("total") or 0) if isinstance(u.get("cost"), dict) else 0

        for d, raw in entries:
            typ = d.get("type")
            side = bool(active is not None and d.get("id") and d["id"] not in active) or None
            base = dict(timestamp=S.parse_ts(d.get("timestamp")), step_id=d.get("id"), raw=raw, is_sidechain=side)
            if typ == "model_change":
                model = d.get("modelId") or model
            elif typ == "thinking_level_change":
                extra["thinking_level"] = d.get("thinkingLevel")
            elif typ == "session_info":
                if d.get("name") and not side:
                    meta["title"] = d["name"]
            elif typ == "usage":  # cache warming and the like: counted, never shown to the model
                usage(d.get("usage"))
            elif typ == "compaction":
                usage(d.get("usage"))
                steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=f"[compaction] {d.get('summary') or ''}".strip()))
            elif typ == "branch_summary":
                usage(d.get("usage"))
                steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=f"[branch summary] {d.get('summary') or ''}".strip()))
            elif typ == "custom_message":  # an extension put this into the model's context
                steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=flatten_content(d.get("content"))))
            elif typ == "message" and isinstance(d.get("message"), dict):
                m = d["message"]
                if not base["timestamp"]:
                    base["timestamp"] = S.parse_ts(m.get("timestamp"))  # epoch milliseconds
                role = m.get("role")
                if role == "user":
                    steps.append(S.new_step(**base, role="user", kind=S.USER_MESSAGE, text=flatten_content(m.get("content"))))
                elif role == "assistant":
                    model = m.get("model") or model
                    usage(m.get("usage"))
                    content = m.get("content")
                    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}] if content else []
                    for b in blocks:
                        if not isinstance(b, dict):
                            continue
                        bt = b.get("type")
                        if bt == "thinking":
                            text = b.get("thinking") or ("[redacted_reasoning]" if b.get("redacted") else None)
                            if text:
                                steps.append(S.new_step(**base, role="assistant", kind=S.REASONING, text=text, model=model))
                        elif bt == "toolCall":
                            steps.append(S.new_step(**base, role="assistant", kind=S.TOOL_CALL, tool_name=b.get("name"),
                                                    tool_call_id=b.get("id"), tool_input=b.get("arguments"), model=model))
                        elif b.get("text"):
                            steps.append(S.new_step(**base, role="assistant", kind=S.ASSISTANT_MESSAGE, text=b["text"], model=model))
                            if not side:
                                meta["final_assistant_message"] = b["text"]
                    stop = m.get("stopReason")
                    if stop == "aborted":  # you pressed Esc
                        steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text="turn_aborted"))
                    elif stop == "error":
                        steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=m.get("errorMessage") or "error", is_error=True))
                elif role == "toolResult":
                    usage(m.get("usage"))
                    steps.append(S.new_step(**base, role="tool", kind=S.TOOL_RESULT, tool_call_id=m.get("toolCallId"),
                                            tool_name=m.get("toolName"), tool_output=flatten_content(m.get("content")),
                                            is_error=bool(m.get("isError"))))
                elif role == "bashExecution":  # a command you ran yourself with `!`
                    cid = f"user_bash_{d.get('id') or len(steps)}"
                    steps.append(S.new_step(**base, role="user", kind=S.TOOL_CALL, tool_name="user_bash", tool_call_id=cid,
                                            tool_input={"command": m.get("command")}))
                    steps.append(S.new_step(**base, role="tool", kind=S.TOOL_RESULT, tool_name="user_bash", tool_call_id=cid,
                                            tool_output=m.get("output"),
                                            is_error=bool(m.get("cancelled")) or m.get("exitCode") not in (None, 0)))
                elif role == "system":
                    text = m.get("content") or "\n\n".join(str(v) for v in (m.get("sections") or {}).values() if v)
                    steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=text or None))
                elif role in ("custom", "branchSummary", "compactionSummary"):
                    steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=flatten_content(m.get("content")) or m.get("summary")))

        if any(tok.values()):
            meta["input_tokens"] = tok["input"]
            meta["output_tokens"] = tok["output"]
            meta["cache_read_tokens"] = tok["cacheRead"]
            meta["cache_write_tokens"] = tok["cacheWrite"]
            meta["reasoning_tokens"] = tok["reasoning"] or None
        if cost:
            extra["cost_usd"] = round(cost, 6)
        meta["model"] = model
        if extra:
            meta["extra"] = json.dumps(extra)
        if not meta.get("session_id"):
            meta["session_id"] = path.stem.split("_", 1)[-1]
        return [Parsed(meta=meta, steps=steps)] if steps else []
