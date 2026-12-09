"""Canonical trace schema shared by every adapter.

Three tables are written per session:

* ``steps``    - the full trajectory, one row per event (prompt, thought, tool call, tool result, reply ...)
* ``turns``    - one row per user prompt: what was asked, what the agent did, how the user responded next
* ``sessions`` - one row per session (episode): metadata, totals, final answer, repo identity, the commits
  it produced and the start / end git state
* ``tool_runs`` - one row per build / test / EDA tool invocation (see ``toolruns.py``)

Adapters only produce session metadata + an ordered list of step dicts; turns and
session totals are derived here so every agent gets identical semantics.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

import pyarrow as pa

SCHEMA_VERSION = 2

# --- step kinds -------------------------------------------------------------
USER_MESSAGE = "user_message"  # a real human prompt / reply (starts a new turn)
USER_COMMAND = "user_command"  # slash command / local command echo typed by the user
ASSISTANT_MESSAGE = "assistant_message"  # visible text the agent said
REASONING = "reasoning"  # thinking / reasoning summary
TOOL_CALL = "tool_call"
TOOL_RESULT = "tool_result"
SYSTEM = "system"  # injected context, compaction summaries, notices, errors
OTHER = "other"

TS = pa.timestamp("ms", tz="UTC")

COMMIT_TYPE = pa.struct(
    [
        ("revision", pa.string()),  # git SHA or Perforce changelist
        ("timestamp", TS),
        ("action", pa.string()),  # commit | commit (amend) | merge | cherry-pick | revert | rebase (pick) | submit ...
        ("subject", pa.string()),
        ("turn_index", pa.int32()),
    ]
)

STEP_SCHEMA = pa.schema(
    [
        ("session_id", pa.string()),
        ("agent", pa.string()),
        ("seq", pa.int32()),
        ("turn_index", pa.int32()),
        ("timestamp", TS),
        ("role", pa.string()),  # user | assistant | tool | system
        ("kind", pa.string()),
        ("text", pa.string()),
        ("tool_name", pa.string()),
        ("tool_call_id", pa.string()),
        ("tool_input", pa.string()),  # JSON string
        ("tool_output", pa.string()),
        ("is_error", pa.bool_()),
        ("model", pa.string()),
        ("input_tokens", pa.int64()),
        ("output_tokens", pa.int64()),
        ("cache_read_tokens", pa.int64()),
        ("cache_write_tokens", pa.int64()),
        ("reasoning_tokens", pa.int64()),
        ("is_sidechain", pa.bool_()),  # sub-agent / side conversation
        ("prompt_source", pa.string()),  # for user messages: human | sdk | exec | ... (who typed it)
        ("step_id", pa.string()),
        ("parent_id", pa.string()),
        ("raw", pa.string()),  # original record (only when include_raw = true)
    ]
)
STEP_FIELDS = [f.name for f in STEP_SCHEMA]

TURN_SCHEMA = pa.schema(
    [
        ("session_id", pa.string()),
        ("agent", pa.string()),
        ("turn_index", pa.int32()),
        ("started_at", TS),
        ("ended_at", TS),
        ("duration_s", pa.float64()),
        ("user_prompt", pa.string()),
        ("prompt_source", pa.string()),  # human | sdk | exec | None (unknown)
        ("assistant_response", pa.string()),  # last visible assistant text of the turn
        ("assistant_text_all", pa.string()),  # every visible assistant text of the turn
        ("num_steps", pa.int32()),
        ("num_tool_calls", pa.int32()),
        ("num_tool_errors", pa.int32()),
        ("tool_names", pa.list_(pa.string())),
        ("output_tokens", pa.int64()),
        ("next_user_message", pa.string()),  # how the user responded -> feedback / reward signal
        ("interrupted", pa.bool_()),
        ("is_last_turn", pa.bool_()),
        # provenance (see vcs.py): commits HEAD moved to between this prompt and the next, and HEAD after
        ("commits", pa.list_(pa.string())),
        ("vcs_revision_end", pa.string()),
    ]
)

SESSION_SCHEMA = pa.schema(
    [
        ("session_id", pa.string()),
        ("agent", pa.string()),
        ("agent_version", pa.string()),
        ("title", pa.string()),
        ("model", pa.string()),
        ("models_used", pa.list_(pa.string())),
        ("cwd", pa.string()),
        ("git_branch", pa.string()),
        ("git_repo_url", pa.string()),
        ("git_commit_start", pa.string()),
        # repo identity + provenance (see vcs.py): the join keys to commits / PRs / changelists
        ("vcs", pa.string()),  # git | perforce
        ("repo_id", pa.string()),  # normalized remote: github.com/owner/repo, or p4://server//depot/path
        ("repo_root_commit", pa.string()),  # git root commit: identifies the repo even without / across remotes
        ("repo_root", pa.string()),
        ("vcs_revision_start", pa.string()),  # commit / changelist the session started from
        ("vcs_revision_end", pa.string()),
        ("session_commits", pa.list_(COMMIT_TYPE)),
        # exact start state (filled when a live SessionStart hook fired)
        ("start_git_head", pa.string()),
        ("start_git_dirty_files", pa.int32()),
        ("start_git_diff_stat", pa.string()),
        ("start_git_diff", pa.string()),
        ("start_captured_at", TS),
        ("started_at", TS),
        ("ended_at", TS),
        ("duration_s", pa.float64()),
        ("num_steps", pa.int32()),
        ("num_turns", pa.int32()),
        ("num_tool_calls", pa.int32()),
        ("num_tool_errors", pa.int32()),
        ("num_interruptions", pa.int32()),
        ("num_human_prompts", pa.int32()),  # user messages known to be typed by a person
        ("input_tokens", pa.int64()),
        ("output_tokens", pa.int64()),
        ("cache_read_tokens", pa.int64()),
        ("cache_write_tokens", pa.int64()),
        ("reasoning_tokens", pa.int64()),
        ("first_user_prompt", pa.string()),
        ("final_assistant_message", pa.string()),
        # end-of-session outcome (filled when capture happened through a live hook)
        ("end_git_head", pa.string()),
        ("end_git_dirty_files", pa.int32()),
        ("end_git_diff_stat", pa.string()),
        ("end_git_diff", pa.string()),
        ("outcome_captured_at", TS),
        ("parent_session_id", pa.string()),
        ("source_path", pa.string()),
        ("ingested_at", TS),
        ("schema_version", pa.int32()),
        ("extra", pa.string()),  # JSON blob of adapter-specific metadata
    ]
)

TOOL_RUN_SCHEMA = pa.schema(
    [
        ("session_id", pa.string()),
        ("agent", pa.string()),
        ("turn_index", pa.int32()),
        ("seq", pa.int32()),  # the tool_call step in `steps`
        ("tool_call_id", pa.string()),  # join to the tool_result in `steps` for the full output
        ("started_at", TS),
        ("ended_at", TS),
        ("duration_s", pa.float64()),
        ("category", pa.string()),  # eda | test | build | scheduler
        ("tools", pa.list_(pa.string())),
        ("tool_versions", pa.list_(pa.struct([("tool", pa.string()), ("version", pa.string())]))),
        ("command", pa.string()),
        ("cwd", pa.string()),
        ("is_error", pa.bool_()),
        ("exit_code", pa.int32()),
        ("scheduler", pa.string()),  # lsf | slurm | sge
        ("job_id", pa.string()),
        (
            "artifacts",
            pa.list_(
                pa.struct(
                    [
                        ("path", pa.string()),
                        ("size", pa.int64()),
                        ("mtime", TS),
                        ("sha256", pa.string()),  # null when too big, or rewritten after this run
                        ("modified_after_run", pa.bool_()),
                    ]
                )
            ),
        ),
    ]
)

INTERRUPT_MARKERS = ("[Request interrupted by user", "turn_aborted", "<turn_aborted>")


def new_step(**kw: Any) -> dict:
    s = dict.fromkeys(STEP_FIELDS)
    s.update(kw)
    return s


def parse_ts(v: Any) -> dt.datetime | None:
    """Accept ISO strings, epoch seconds or epoch milliseconds."""
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            x = float(v)
            if x > 1e14:  # microseconds
                x /= 1e6
            elif x > 1e11:  # milliseconds
                x /= 1e3
            return dt.datetime.fromtimestamp(x, tz=dt.timezone.utc)
        s = str(v).strip()
        if s.isdigit():
            return parse_ts(int(s))
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _sum(steps: list[dict], key: str) -> int | None:
    vals = [s[key] for s in steps if s.get(key) is not None]
    return int(sum(vals)) if vals else None


def assign_sequence(steps: list[dict]) -> None:
    """Fill seq + turn_index. A new turn starts at every main-thread user_message."""
    turn = -1
    for i, s in enumerate(steps):
        s["seq"] = i
        if s.get("kind") == USER_MESSAGE and not s.get("is_sidechain"):
            turn += 1
        s["turn_index"] = max(turn, 0)


def build_turns(session_id: str, agent: str, steps: list[dict]) -> list[dict]:
    by_turn: dict[int, list[dict]] = {}
    for s in steps:
        by_turn.setdefault(s["turn_index"], []).append(s)
    idxs = sorted(by_turn)
    turns = []
    for n, ti in enumerate(idxs):
        ss = by_turn[ti]
        main = [s for s in ss if not s.get("is_sidechain")]
        first_user = next((s for s in main if s["kind"] == USER_MESSAGE), None)
        prompt = first_user["text"] if first_user else None
        texts = [s["text"] for s in main if s["kind"] == ASSISTANT_MESSAGE and s.get("text")]
        calls = [s for s in ss if s["kind"] == TOOL_CALL]
        errs = [s for s in ss if s["kind"] == TOOL_RESULT and s.get("is_error")]
        times = [s["timestamp"] for s in ss if s.get("timestamp")]
        nxt = None
        if n + 1 < len(idxs):
            nxt = next((s["text"] for s in by_turn[idxs[n + 1]] if s["kind"] == USER_MESSAGE), None)
        interrupted = any(
            any(m in (s.get("text") or "") for m in INTERRUPT_MARKERS) for s in ss if s["role"] in ("user", "system")
        )
        start, end = (min(times), max(times)) if times else (None, None)
        turns.append(
            {
                "session_id": session_id,
                "agent": agent,
                "turn_index": ti,
                "started_at": start,
                "ended_at": end,
                "duration_s": (end - start).total_seconds() if start and end else None,
                "user_prompt": prompt,
                "prompt_source": first_user.get("prompt_source") if first_user else None,
                "assistant_response": texts[-1] if texts else None,
                "assistant_text_all": "\n\n".join(texts) if texts else None,
                "num_steps": len(ss),
                "num_tool_calls": len(calls),
                "num_tool_errors": len(errs),
                "tool_names": [c["tool_name"] for c in calls if c.get("tool_name")],
                "output_tokens": _sum(ss, "output_tokens"),
                "next_user_message": nxt,
                "interrupted": interrupted,
                "is_last_turn": n == len(idxs) - 1,
            }
        )
    return turns


def finalize_session(meta: dict, steps: list[dict], turns: list[dict]) -> dict:
    row = dict.fromkeys(SESSION_SCHEMA.names)
    row.update({k: v for k, v in meta.items() if k in row})
    times = [s["timestamp"] for s in steps if s.get("timestamp")]
    if times:
        row["started_at"] = row["started_at"] or min(times)
        row["ended_at"] = max(times)
    if row["started_at"] and row["ended_at"]:
        row["duration_s"] = (row["ended_at"] - row["started_at"]).total_seconds()
    models = Counter(s["model"] for s in steps if s.get("model"))
    row["models_used"] = sorted(models)
    if not row["model"] and models:
        row["model"] = models.most_common(1)[0][0]
    row["num_steps"] = len(steps)
    row["num_turns"] = sum(1 for t in turns if t["user_prompt"] is not None)
    row["num_tool_calls"] = sum(1 for s in steps if s["kind"] == TOOL_CALL)
    row["num_tool_errors"] = sum(1 for s in steps if s["kind"] == TOOL_RESULT and s.get("is_error"))
    row["num_interruptions"] = sum(1 for t in turns if t["interrupted"])
    row["num_human_prompts"] = sum(1 for s in steps if s["kind"] == USER_MESSAGE and s.get("prompt_source") == "human")
    for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
        if row.get(k) is None:  # adapters may provide session totals directly (codex)
            row[k] = _sum(steps, k)
    row["first_user_prompt"] = next((s["text"] for s in steps if s["kind"] == USER_MESSAGE), None)
    if not row["final_assistant_message"]:
        row["final_assistant_message"] = next(
            (s["text"] for s in reversed(steps) if s["kind"] == ASSISTANT_MESSAGE and s.get("text") and not s.get("is_sidechain")),
            None,
        )
    row["schema_version"] = SCHEMA_VERSION
    row["ingested_at"] = dt.datetime.now(dt.timezone.utc)
    return row
