"""OpenAI Codex CLI: ~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<thread-id>.jsonl"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .. import schema as S
from .base import Adapter, Parsed, Source, file_fingerprint, flatten_content, iter_jsonl


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


# Codex injects these as role=user messages; they're context, not the human.
_CONTEXT_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "# AGENTS.md instructions",
    "<permissions instructions>",
    "<turn_aborted>",
    "<user_shell_command>",
    "<collaboration_mode>",
    "<skill>",
)


_EXIT = re.compile(r'(?:"exit_code"\s*:\s*|Exit code:?\s*|exited with code\s*)(-?\d+)')


def _exit_error(text: str | None) -> bool:
    if not text:
        return False
    codes = [int(c) for c in _EXIT.findall(text[:4000])]
    return any(c != 0 for c in codes)


def _output_text(out) -> tuple[str | None, bool]:
    text, err = _output_text_inner(out)
    return text, err or _exit_error(text)


def _output_text_inner(out) -> tuple[str | None, bool]:
    """function_call_output.output is a str, a JSON str {output, metadata}, or a content list."""
    is_error = False
    if isinstance(out, str):
        try:
            j = json.loads(out)
            if isinstance(j, dict) and "output" in j:
                code = (j.get("metadata") or {}).get("exit_code")
                is_error = code not in (None, 0)
                return str(j["output"]), is_error
        except ValueError:
            pass
        return out, False
    if isinstance(out, dict):
        if out.get("success") is False:
            is_error = True
        return flatten_content(out.get("content") or out.get("output") or out), is_error
    return flatten_content(out), is_error


class Codex(Adapter):
    name = "codex"

    def discover(self):
        for sub in ("sessions", "archived_sessions"):
            root = codex_home() / sub
            if root.exists():
                for p in root.rglob("rollout-*.jsonl"):
                    yield Source(key=f"{self.name}:{p}", path=p, fingerprint=file_fingerprint(p))

    def find_rollout(self, thread_id: str) -> Path | None:
        hits = sorted((codex_home() / "sessions").rglob(f"rollout-*{thread_id}.jsonl"))
        return hits[-1] if hits else None

    def parse(self, path: Path) -> list[Parsed]:
        meta: dict = {"agent": self.name, "source_path": str(path)}
        steps: list[dict] = []
        model = None
        call_names: dict[str, str] = {}
        totals = None
        extra: dict = {}
        prompt_source = None

        for d in iter_jsonl(path):
            raw = d.pop("__line__", None)
            typ = d.get("type")
            p = d.get("payload") if isinstance(d.get("payload"), dict) else d  # very old rollouts were flat
            ts = S.parse_ts(d.get("timestamp"))

            if typ == "session_meta":
                meta["session_id"] = p.get("id") or p.get("session_id")
                meta["cwd"] = p.get("cwd")
                meta["agent_version"] = p.get("cli_version")
                meta["started_at"] = S.parse_ts(p.get("timestamp"))
                git = p.get("git") or {}
                meta["git_commit_start"] = git.get("commit_hash")
                meta["git_branch"] = git.get("branch")
                meta["git_repo_url"] = git.get("repository_url")
                extra.update({k: p.get(k) for k in ("originator", "model_provider", "source") if p.get(k)})
                src = p.get("source")
                src = src if isinstance(src, str) else (next(iter(src), None) if isinstance(src, dict) else None)
                # interactive TUI prompts are typed by a person; `codex exec` / SDK prompts are programmatic
                prompt_source = "human" if src in ("cli", "vscode", "tui") else (src or None)
                spawn = ((p.get("source") or {}).get("subagent") or {}) if isinstance(p.get("source"), dict) else {}
                if isinstance(spawn, dict) and isinstance(spawn.get("thread_spawn"), dict):
                    meta["parent_session_id"] = spawn["thread_spawn"].get("parent_thread_id")
                continue
            if typ == "turn_context":
                model = p.get("model") or model
                if p.get("effort"):
                    extra["effort"] = p.get("effort")
                continue
            if typ == "event_msg":
                et = p.get("type")
                if et == "token_count" and isinstance(p.get("info"), dict):
                    totals = p["info"].get("total_token_usage") or totals
                elif et == "task_complete" and p.get("last_agent_message"):
                    meta["final_assistant_message"] = p["last_agent_message"]
                elif et in ("turn_aborted", "task_aborted"):
                    steps.append(S.new_step(timestamp=ts, role="system", kind=S.SYSTEM, text="turn_aborted", raw=raw))
                elif et == "error":
                    steps.append(
                        S.new_step(timestamp=ts, role="system", kind=S.SYSTEM, text=p.get("message"), is_error=True, raw=raw)
                    )
                continue
            if typ not in ("response_item", None):
                continue

            it = p.get("type")
            base = dict(timestamp=ts, step_id=p.get("id"), raw=raw)
            if it == "message":
                role = p.get("role")
                text = flatten_content(p.get("content"))
                if role == "assistant":
                    steps.append(S.new_step(**base, role="assistant", kind=S.ASSISTANT_MESSAGE, text=text, model=model))
                elif role == "user":
                    stripped = (text or "").lstrip()
                    kind = S.SYSTEM if stripped.startswith(_CONTEXT_PREFIXES) else S.USER_MESSAGE
                    steps.append(
                        S.new_step(
                            **base, role="user" if kind == S.USER_MESSAGE else "system", kind=kind, text=text,
                            prompt_source=prompt_source if kind == S.USER_MESSAGE else None,
                        )
                    )
                else:  # developer / system
                    steps.append(S.new_step(**base, role="system", kind=S.SYSTEM, text=text))
            elif it == "reasoning":
                summary = "\n".join(
                    b.get("text", "") for b in (p.get("summary") or []) if isinstance(b, dict)
                ) or flatten_content(p.get("content"))
                if not summary and p.get("encrypted_content"):
                    summary = "[encrypted_reasoning]"
                steps.append(S.new_step(**base, role="assistant", kind=S.REASONING, text=summary, model=model))
            elif it in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call", "tool_search_call"):
                name = p.get("name") or it.replace("_call", "")
                if p.get("namespace"):
                    name = f"{p['namespace']}.{name}"
                args = p.get("arguments") if it == "function_call" else p.get("input") or p.get("action")
                cid = p.get("call_id") or p.get("id")
                if cid:
                    call_names[cid] = name
                steps.append(
                    S.new_step(**base, role="assistant", kind=S.TOOL_CALL, tool_name=name, tool_call_id=cid, tool_input=args, model=model)
                )
            elif it in ("function_call_output", "custom_tool_call_output", "local_shell_call_output", "tool_search_output"):
                out, err = _output_text(p.get("output"))
                cid = p.get("call_id")
                steps.append(
                    S.new_step(
                        **base, role="tool", kind=S.TOOL_RESULT, tool_call_id=cid, tool_name=call_names.get(cid), tool_output=out, is_error=err
                    )
                )
            elif it == "agent_message":  # multi-agent chatter
                steps.append(S.new_step(**base, role="assistant", kind=S.OTHER, text=flatten_content(p.get("content")), is_sidechain=True))

        if totals:
            meta["input_tokens"] = totals.get("input_tokens")
            meta["output_tokens"] = totals.get("output_tokens")
            meta["cache_read_tokens"] = totals.get("cached_input_tokens")
            meta["reasoning_tokens"] = totals.get("reasoning_output_tokens")
        meta["model"] = model
        if extra:
            meta["extra"] = json.dumps(extra)
        if not meta.get("session_id"):
            meta["session_id"] = path.stem.split("-", 6)[-1] if path.stem.startswith("rollout-") else path.stem
        return [Parsed(meta=meta, steps=steps)] if steps else []
