"""Claude Code: ~/.claude/projects/<project>/<session-id>.jsonl"""

from __future__ import annotations

import os
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, file_fingerprint, flatten_content, iter_jsonl


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()


_COMMAND_PREFIXES = ("<command-name>", "<command-message>", "<local-command-", "<bash-input>", "<bash-stdout>")
_SYSTEMISH_PREFIXES = (
    "<system-reminder>",
    "Caveat: The messages below were generated",
    "<user-prompt-submit-hook>",
    "<task-notification>",
    "[Request interrupted by user",
    "[Image: ",
    "Base directory for this skill",
)


def _prompt_source(d: dict) -> str | None:
    """Who produced a user message: human (typed/pasted), sdk (programmatic), system (notifications)."""
    origin = d.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind and kind != "human":
        return "system"
    if kind == "human" or d.get("turnOrigin") == "human":
        return "human"
    src = d.get("promptSource")
    if src == "sdk" or d.get("entrypoint") == "sdk-cli":
        return "sdk"
    if src == "typed":
        return "human"
    return src


class ClaudeCode(Adapter):
    name = "claude-code"

    def discover(self):
        root = claude_home() / "projects"
        if not root.exists():
            return
        # top-level session files + sub-agent transcripts (<session>/subagents/*.jsonl)
        for p in list(root.glob("*/*.jsonl")) + list(root.glob("*/*/subagents/*.jsonl")):
            yield Source(key=f"{self.name}:{p}", path=p, fingerprint=file_fingerprint(p))

    def parse(self, path: Path) -> list[Parsed]:
        steps: list[dict] = []
        meta: dict = {"agent": self.name, "source_path": str(path)}
        seen_usage: set[str] = set()
        is_subagent_file = path.parent.name == "subagents"

        for d in iter_jsonl(path):
            t = d.get("type")
            raw = d.pop("__line__", None)
            if d.get("sessionId") and not meta.get("session_id"):
                meta["session_id"] = d["sessionId"]
            if d.get("cwd") and not meta.get("cwd"):
                meta["cwd"] = d["cwd"]
            if d.get("gitBranch") and not meta.get("git_branch"):
                meta["git_branch"] = d["gitBranch"]
            if d.get("version"):
                meta["agent_version"] = d["version"]
            if t == "summary" and d.get("summary"):
                meta["title"] = d["summary"]
                continue
            if t in ("ai-title", "custom-title"):
                meta["title"] = d.get("aiTitle") or d.get("customTitle") or d.get("title") or meta.get("title")
                continue

            ts = S.parse_ts(d.get("timestamp"))
            base = dict(
                timestamp=ts,
                step_id=d.get("uuid"),
                parent_id=d.get("parentUuid"),
                is_sidechain=bool(d.get("isSidechain")) or is_subagent_file,
                raw=raw,
            )

            if t == "user":
                msg = d.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_result":
                            steps.append(
                                S.new_step(
                                    **base,
                                    role="tool",
                                    kind=S.TOOL_RESULT,
                                    tool_call_id=b.get("tool_use_id"),
                                    tool_output=flatten_content(b.get("content")),
                                    is_error=bool(b.get("is_error")),
                                )
                            )
                        elif b.get("type") == "text" and b.get("text"):
                            steps.append(S.new_step(**base, role="user", kind=S.SYSTEM, text=b["text"]))
                    continue
                text = flatten_content(content) or ""
                source = _prompt_source(d)
                if d.get("isCompactSummary") or source == "system":
                    kind = S.SYSTEM
                elif d.get("isMeta") or text.startswith(_SYSTEMISH_PREFIXES):
                    kind = S.SYSTEM
                elif text.startswith(_COMMAND_PREFIXES):
                    kind = S.USER_COMMAND
                else:
                    kind = S.USER_MESSAGE
                steps.append(
                    S.new_step(**base, role="user" if kind != S.SYSTEM else "system", kind=kind, text=text, prompt_source=source)
                )

            elif t == "assistant":
                msg = d.get("message") or {}
                model = msg.get("model")
                if model == "<synthetic>":
                    model = None
                usage = msg.get("usage") or {}
                mid = msg.get("id") or d.get("requestId")
                tok = {}
                if usage and mid not in seen_usage:  # usage is repeated on every block of a message
                    seen_usage.add(mid)
                    tok = dict(
                        input_tokens=usage.get("input_tokens"),
                        output_tokens=usage.get("output_tokens"),
                        cache_read_tokens=usage.get("cache_read_input_tokens"),
                        cache_write_tokens=usage.get("cache_creation_input_tokens"),
                    )
                content = msg.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for b in content or []:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    common = dict(**base, role="assistant", model=model, **tok)
                    tok = {}  # attach usage to the first block only
                    if bt == "text":
                        steps.append(S.new_step(**common, kind=S.ASSISTANT_MESSAGE, text=b.get("text")))
                    elif bt == "thinking":
                        steps.append(S.new_step(**common, kind=S.REASONING, text=b.get("thinking")))
                    elif bt == "redacted_thinking":
                        steps.append(S.new_step(**common, kind=S.REASONING, text="[redacted_thinking]"))
                    elif bt in ("tool_use", "server_tool_use"):
                        steps.append(
                            S.new_step(
                                **common,
                                kind=S.TOOL_CALL,
                                tool_name=b.get("name"),
                                tool_call_id=b.get("id"),
                                tool_input=b.get("input"),
                            )
                        )
                    elif bt and bt.endswith("_tool_result"):
                        steps.append(
                            S.new_step(
                                **{**common, "role": "tool"},
                                kind=S.TOOL_RESULT,
                                tool_call_id=b.get("tool_use_id"),
                                tool_output=flatten_content(b.get("content")),
                            )
                        )

            elif t == "system":
                text = d.get("content") or d.get("subtype")
                if text:
                    steps.append(
                        S.new_step(**base, role="system", kind=S.SYSTEM, text=str(text), is_error=d.get("level") == "error")
                    )

        if not meta.get("session_id"):
            meta["session_id"] = path.stem
        if is_subagent_file:
            meta["parent_session_id"] = meta["session_id"]
            meta["session_id"] = f"{meta['session_id']}:{path.stem}"
        if not steps:
            return []
        return [Parsed(meta=meta, steps=steps)]

    def find_transcript(self, session_id: str) -> Path | None:
        hits = list((claude_home() / "projects").glob(f"*/{session_id}.jsonl"))
        return hits[0] if hits else None
