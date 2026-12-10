import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from tracetap import adapters, config, redact
from tracetap.pipeline import ingest_path, sync


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACETAP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRACETAP_CONFIG", str(tmp_path / "cfg.toml"))
    monkeypatch.setenv("TRACETAP_OUT", str(tmp_path / "out"))
    monkeypatch.setenv("TRACETAP_SERVICE_DIR", str(tmp_path / "services"))  # never touch real launchd/systemd
    monkeypatch.setenv("TRACETAP_NO_BACKFILL", "1")
    monkeypatch.setattr(config, "LEGACY_OUT", str(tmp_path / "old-default"))  # not this machine's ~/agent-traces
    for var, sub in (("CURSOR_USER_DIR", "cursor-user"), ("CURSOR_HOME", "cursor-home"), ("CLAUDE_CONFIG_DIR", "claude"), ("CODEX_HOME", "codex"), ("GEMINI_HOME", "gemini"),
                     ("OPENCODE_DATA_DIR", "opencode"), ("PI_CODING_AGENT_DIR", "pi"), ("ANTIGRAVITY_HOME", "agy"), ("XDG_CONFIG_HOME", "xdg")):
        monkeypatch.setenv(var, str(tmp_path / sub))
    return tmp_path


def _jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def _read(out: Path, table: str) -> list[dict]:
    rows = []
    for f in sorted((out / table).rglob("*.parquet")):
        rows += pq.read_table(f).to_pylist()
    return rows


CLAUDE = [
    {"type": "user", "sessionId": "s1", "cwd": "/repo", "gitBranch": "main", "version": "2.0", "uuid": "u1", "timestamp": "2026-01-01T00:00:00Z",
     "origin": {"kind": "human"}, "message": {"role": "user", "content": "fix the test"}},
    {"type": "assistant", "sessionId": "s1", "uuid": "a1", "timestamp": "2026-01-01T00:00:01Z",
     "message": {"id": "m1", "model": "claude-x", "role": "assistant", "usage": {"input_tokens": 10, "output_tokens": 5},
                 "content": [{"type": "thinking", "thinking": "look at tests"}]}},
    {"type": "assistant", "sessionId": "s1", "uuid": "a2", "timestamp": "2026-01-01T00:00:02Z",
     "message": {"id": "m1", "model": "claude-x", "role": "assistant", "usage": {"input_tokens": 10, "output_tokens": 5},
                 "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest"}}]}},
    {"type": "user", "sessionId": "s1", "uuid": "u2", "timestamp": "2026-01-01T00:00:03Z",
     "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1 failed", "is_error": True}]}},
    {"type": "assistant", "sessionId": "s1", "uuid": "a3", "timestamp": "2026-01-01T00:00:04Z",
     "message": {"id": "m2", "model": "claude-x", "role": "assistant", "usage": {"input_tokens": 3, "output_tokens": 7},
                 "content": [{"type": "text", "text": "Fixed. key sk-ant-abcdefghijklmnopqrstuvwxyz123"}]}},
    {"type": "user", "sessionId": "s1", "uuid": "u3", "timestamp": "2026-01-01T00:00:05Z", "message": {"role": "user", "content": "[Request interrupted by user]"}},
    {"type": "user", "sessionId": "s1", "uuid": "u4", "timestamp": "2026-01-01T00:01:00Z", "origin": {"kind": "human"},
     "message": {"role": "user", "content": "no, that's wrong"}},
    {"type": "assistant", "sessionId": "s1", "uuid": "a4", "timestamp": "2026-01-01T00:01:01Z",
     "message": {"id": "m3", "model": "claude-x", "role": "assistant", "content": [{"type": "text", "text": "Sorry, redoing."}]}},
    {"type": "ai-title", "sessionId": "s1", "aiTitle": "Fix tests"},
]


def test_claude_code(env):
    _jsonl(env / "claude/projects/-repo/s1.jsonl", CLAUDE)
    counts = sync(config.load(), ["claude-code"])
    assert counts == {"claude-code": 1}
    steps = _read(env / "out", "steps")
    assert [s["kind"] for s in steps] == [
        "user_message", "reasoning", "tool_call", "tool_result", "assistant_message", "system", "user_message", "assistant_message"
    ]
    assert steps[3]["is_error"] and steps[3]["tool_call_id"] == "t1"
    assert sum(s["output_tokens"] or 0 for s in steps) == 12  # usage of m1 counted once
    assert "sk-ant" not in steps[4]["text"] and "[REDACTED]" in steps[4]["text"]
    turns = _read(env / "out", "turns")
    assert len(turns) == 2
    assert turns[0]["next_user_message"] == "no, that's wrong"
    assert turns[0]["interrupted"] and not turns[1]["interrupted"]
    assert turns[0]["tool_names"] == ["Bash"] and turns[0]["prompt_source"] == "human"
    (sess,) = _read(env / "out", "sessions")
    assert sess["title"] == "Fix tests" and sess["num_turns"] == 2 and sess["num_human_prompts"] == 2
    assert sess["final_assistant_message"] == "Sorry, redoing."
    # incremental: unchanged file is skipped
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 0}


CODEX = [
    {"timestamp": "2026-01-01T00:00:00Z", "type": "session_meta", "payload": {"id": "th1", "cwd": "/r", "cli_version": "0.9", "source": "cli",
                                                                              "git": {"commit_hash": "abc", "branch": "main"}}},
    {"timestamp": "2026-01-01T00:00:00Z", "type": "turn_context", "payload": {"model": "gpt-x"}},
    {"timestamp": "2026-01-01T00:00:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}},
    {"timestamp": "2026-01-01T00:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "run tests"}]}},
    {"timestamp": "2026-01-01T00:00:02Z", "type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "plan"}], "encrypted_content": "x"}},
    {"timestamp": "2026-01-01T00:00:03Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{\"command\":[\"pytest\"]}", "call_id": "c1"}},
    {"timestamp": "2026-01-01T00:00:04Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "{\"output\":\"boom\",\"metadata\":{\"exit_code\":1}}"}},
    {"timestamp": "2026-01-01T00:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "tests fail"}]}},
    {"timestamp": "2026-01-01T00:00:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 50, "reasoning_output_tokens": 8}}}},
]


def test_codex(env):
    p = _jsonl(env / "codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-th1.jsonl", CODEX)
    assert adapters.get("codex").find_rollout("th1") == p
    sync(config.load(), ["codex"])
    steps = _read(env / "out", "steps")
    assert [s["kind"] for s in steps] == ["system", "user_message", "reasoning", "tool_call", "tool_result", "assistant_message"]
    assert steps[4]["is_error"] and steps[4]["tool_name"] == "shell" and steps[4]["tool_output"] == "boom"
    (sess,) = _read(env / "out", "sessions")
    assert (sess["session_id"], sess["model"], sess["git_commit_start"], sess["output_tokens"]) == ("th1", "gpt-x", "abc", 20)
    assert sess["num_turns"] == 1 and sess["num_human_prompts"] == 1


def test_gemini_cli(env):
    chat = {"sessionId": "g1", "startTime": "2026-01-01T00:00:00Z", "messages": [
        {"id": "1", "timestamp": "2026-01-01T00:00:00Z", "type": "user", "content": "list files"},
        {"id": "2", "timestamp": "2026-01-01T00:00:01Z", "type": "gemini", "content": "Here they are", "model": "gemini-x",
         "thoughts": [{"subject": "Plan", "description": "use ls"}], "tokens": {"input": 5, "output": 3},
         "toolCalls": [{"id": "tc1", "name": "list_directory", "args": {"path": "."}, "status": "success",
                        "result": [{"functionResponse": {"response": {"output": "a.py"}}}]}]},
    ]}
    p = env / "gemini/tmp/h/chats/session-g1.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(chat))
    sync(config.load(), ["gemini-cli"])
    kinds = [s["kind"] for s in _read(env / "out", "steps")]
    assert kinds == ["user_message", "reasoning", "assistant_message", "tool_call", "tool_result"]
    assert _read(env / "out", "steps")[4]["tool_output"] == "a.py"


def test_pi(env, monkeypatch):
    """Pi keeps a tree in one file: the branch that ends at the last entry is the session; older branches are kept
    as sidechain steps."""
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)
    e = lambda i, parent, msg, **kw: {"type": "message", "id": i, "parentId": parent, "timestamp": "2026-01-01T00:00:0%s.000Z" % i[-1], "message": msg, **kw}  # noqa: E731
    usage = {"input": 10, "output": 4, "cacheRead": 3, "cacheWrite": 2, "totalTokens": 19, "cost": {"total": 0.01}}
    f = _jsonl(env / "pi/sessions/--r--/2026-01-01T00-00-00-000Z_sid-1.jsonl", [
        {"type": "session", "version": 3, "id": "sid-1", "timestamp": "2026-01-01T00:00:00.000Z", "cwd": "/r"},
        e("a1", None, {"role": "user", "content": "fix the test", "timestamp": 1767225601000}),
        e("a2", "a1", {"role": "assistant", "model": "m1", "usage": usage, "stopReason": "toolUse", "content": [
            {"type": "thinking", "thinking": "hmm"}, {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "make test"}}]}),
        e("a3", "a2", {"role": "toolResult", "toolCallId": "c1", "toolName": "bash", "isError": True, "content": [{"type": "text", "text": "1 failed"}]}),
        e("a4", "a3", {"role": "assistant", "model": "m1", "usage": usage, "stopReason": "stop", "content": [{"type": "text", "text": "abandoned idea"}]}),
        # you went back to a3 and continued from there: a4 is now on an old branch
        e("a5", "a3", {"role": "bashExecution", "command": "make test", "output": "ok", "exitCode": 0, "cancelled": False, "truncated": False}),
        e("a6", "a5", {"role": "assistant", "model": "m2", "usage": usage, "stopReason": "stop", "content": [{"type": "text", "text": "done"}]}),
        {"type": "session_info", "id": "a7", "parentId": "a6", "timestamp": "2026-01-01T00:00:07.000Z", "name": "Fix the test"},
    ])
    sync(config.load(), ["pi"])
    steps = _read(env / "out", "steps")
    assert [(s["kind"], bool(s["is_sidechain"])) for s in steps] == [
        ("user_message", False), ("reasoning", False), ("tool_call", False), ("tool_result", False),
        ("assistant_message", True), ("tool_call", False), ("tool_result", False), ("assistant_message", False)]
    assert steps[3]["is_error"] and steps[5]["tool_name"] == "user_bash"
    (sess,) = _read(env / "out", "sessions")
    assert (sess["title"], sess["model"], sess["final_assistant_message"]) == ("Fix the test", "m2", "done")
    assert (sess["input_tokens"], sess["output_tokens"], sess["cache_read_tokens"]) == (30, 12, 9)
    assert adapters.get("pi").find_session("sid-1") == f
    assert [r["command"] for r in _read(env / "out", "tool_runs")] == ["make test", "make test"]

    from tracetap import hooks, install

    assert "extension ->" in install.install_pi()
    ext = (env / "pi/extensions/tracetap.ts").read_text()
    assert "agent_settled" in ext and '"hook", "pi"' in ext
    assert hooks.run("pi", ["--event", "start", "--session", "sid-1", "--file", str(f), "--cwd", str(env)]) == 0
    install.uninstall_pi()
    assert not (env / "pi/extensions/tracetap.ts").exists()


def test_opencode(env):
    st = env / "opencode/storage"
    (st / "session/proj").mkdir(parents=True)
    (st / "session/proj/ses1.json").write_text(json.dumps({"id": "ses1", "title": "t", "directory": "/r", "time": {"created": 1767225600000}}))
    msgs = [
        ({"id": "msg1", "sessionID": "ses1", "role": "user", "time": {"created": 1767225600000}},
         [{"id": "prt1", "type": "text", "text": "hello"}]),
        ({"id": "msg2", "sessionID": "ses1", "role": "assistant", "modelID": "m", "time": {"created": 1767225601000}, "tokens": {"input": 4, "output": 2, "cache": {"read": 1}}},
         [{"id": "prt2", "type": "reasoning", "text": "hmm"},
          {"id": "prt3", "type": "tool", "tool": "bash", "callID": "c1", "state": {"status": "completed", "input": {"cmd": "ls"}, "output": "x"}},
          {"id": "prt4", "type": "text", "text": "done"}]),
    ]
    for m, parts in msgs:
        (st / "message/ses1").mkdir(parents=True, exist_ok=True)
        (st / f"message/ses1/{m['id']}.json").write_text(json.dumps(m))
        for pt in parts:
            (st / f"part/{m['id']}").mkdir(parents=True, exist_ok=True)
            (st / f"part/{m['id']}/{pt['id']}.json").write_text(json.dumps(pt))
    sync(config.load(), ["opencode"])
    kinds = [s["kind"] for s in _read(env / "out", "steps")]
    assert kinds == ["user_message", "reasoning", "tool_call", "tool_result", "assistant_message"]
    (sess,) = _read(env / "out", "sessions")
    assert sess["title"] == "t" and sess["output_tokens"] == 2


def test_generic(env):
    p = _jsonl(env / "run.jsonl", [
        {"type": "session", "session_id": "x", "model": "m"},
        {"session_id": "x", "role": "user", "text": "hi"},
        {"session_id": "x", "role": "assistant", "content": [{"type": "text", "text": "yo"}],
         "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": "{}"}}]},
    ])
    (row,) = ingest_path("generic", p, config.load())
    assert row["num_turns"] == 1 and row["num_tool_calls"] == 1 and row["model"] == "m"


def test_redact():
    s = redact.redact("AKIAABCDEFGHIJKLMNOP password=hunter2hunter2 Bearer abcdefghijklmnopqrstuvwxyz ghp_" + "a" * 36)
    assert "AKIA" not in s and "hunter2" not in s and "abcdefghijklmnopqrstuvwxyz" not in s and "ghp_" not in s
    assert redact.redact("normal text") == "normal text"


def test_install_upgrades_agenttap_install(env):
    """tracetap used to be agenttap: reinstalling replaces the old hooks and files instead of doubling up."""
    from tracetap import install

    old = "/old/bin/agenttap hook claude-code"
    (env / "claude/commands").mkdir(parents=True)
    (env / "claude/commands/agenttap.md").write_text("old")
    (env / "claude/settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": old}]}]}}))
    (env / "codex").mkdir()
    (env / "codex/config.toml").write_text('notify = ["/old/bin/agenttap", "hook", "codex"]\n')
    (env / "xdg/opencode/plugin").mkdir(parents=True)
    (env / "xdg/opencode/plugin/agenttap.js").write_text("old")
    (env / "services").mkdir()
    old_unit = install._legacy(install.watcher_unit_path())
    old_unit.write_text("old")

    install.install_claude_code()
    install.install_codex()
    install.install_opencode()
    install.install_watcher()

    stop = json.loads((env / "claude/settings.json").read_text())["hooks"]["Stop"]
    assert len(stop) == 1 and "/old/bin" not in stop[0]["hooks"][0]["command"]
    assert not (env / "claude/commands/agenttap.md").exists() and (env / "claude/commands/tracetap.md").exists()
    toml = (env / "codex/config.toml").read_text()
    assert toml.count("notify =") == 1 and "/old/bin" not in toml
    assert not (env / "xdg/opencode/plugin/agenttap.js").exists()
    assert not old_unit.exists() and install.watcher_unit_path().exists()


def test_legacy_state_dir_merges_into_existing(tmp_path, monkeypatch):
    """launchd can create ~/.tracetap (for the watcher log) before tracetap runs: still adopt ~/.agenttap."""
    monkeypatch.delenv("TRACETAP_STATE_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    old, new = tmp_path / ".agenttap", tmp_path / ".tracetap"
    (old / "outcomes/claude-code").mkdir(parents=True)
    (old / "outcomes/claude-code/s1.json").write_text("old")
    (old / "sync_state.json").write_text("{}")
    (old / "watch.log").write_text("old log")
    (new / "outcomes/claude-code").mkdir(parents=True)
    (new / "watch.log").write_text("")
    assert config.state_dir() == new
    assert (new / "sync_state.json").exists() and (new / "outcomes/claude-code/s1.json").exists()
    assert (new / "watch.log").read_text() == "" and not old.exists()


def test_installers_dry_and_idempotent(env):
    from tracetap import install

    (env / "codex").mkdir()
    (env / "codex/config.toml").write_text('model = "gpt-x"\n\n[profiles.a]\nmodel = "y"\n')
    for _ in range(2):
        install.install_claude_code()
        install.install_codex()
        install.install_gemini_cli()
        install.install_opencode()
        install.install_cursor()
    assert len(json.loads((env / "cursor-home/hooks.json").read_text())["hooks"]["stop"]) == 1
    status_cmds = [env / "claude/commands/tracetap.md", env / "codex/prompts/tracetap.md", env / "gemini/commands/tracetap.toml",
                   env / "xdg/opencode/command/tracetap.md", env / "cursor-home/commands/tracetap.md"]
    assert all(p.exists() for p in status_cmds)
    assert "doctor" in status_cmds[0].read_text()
    tomllib_check = __import__("tomllib").loads(status_cmds[2].read_text())
    assert "doctor" in tomllib_check["prompt"]
    settings = json.loads((env / "claude/settings.json").read_text())
    assert len(settings["hooks"]["Stop"]) == 1 and len(settings["hooks"]["SessionStart"]) == 1
    assert "SessionStart" in json.loads((env / "gemini/settings.json").read_text())["hooks"]
    toml = (env / "codex/config.toml").read_text()
    assert toml.count("notify =") == 1 and toml.index("notify =") < toml.index("[profiles.a]")
    import tomllib

    tomllib.loads(toml)
    assert (env / "xdg/opencode/plugin/tracetap.js").exists()
    # uninstall removes exactly what install added
    settings["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "my-own-hook"}]})
    (env / "claude/settings.json").write_text(json.dumps(settings))
    for fn in install.UNINSTALLERS.values():
        fn()
    after = json.loads((env / "claude/settings.json").read_text())
    assert after["hooks"] == {"Stop": [{"hooks": [{"type": "command", "command": "my-own-hook"}]}]}
    assert "notify" not in (env / "codex/config.toml").read_text()
    assert not any(p.exists() for p in status_cmds)
    assert "hooks" not in json.loads((env / "gemini/settings.json").read_text())
    assert not (env / "xdg/opencode/plugin/tracetap.js").exists()
    assert json.loads((env / "cursor-home/hooks.json").read_text())["hooks"] == {}
    install.install_watcher()
    assert (env / "services").exists() and any((env / "services").iterdir())
    install.uninstall_watcher()
    assert not any((env / "services").iterdir())
    # a pre-existing foreign notify program is left untouched
    (env / "codex/config.toml").write_text('notify = ["other"]\n')
    assert "SKIPPED" in install.install_codex()


def test_pause_resume_and_cap(env):
    from tracetap.cli import main

    _jsonl(env / "claude/projects/-repo/s1.jsonl", CLAUDE)
    main(["pause"])
    assert sync(config.load(), ["claude-code"]) == {}
    main(["resume", "--skip-paused"])
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 0}  # paused-period session skipped
    _jsonl(env / "claude/projects/-repo/s2.jsonl", [{**CLAUDE[0], "sessionId": "s2"}])
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 1}
    cfg = config.load()
    cfg.max_output_gb = 1e-9  # ~1 byte: already over
    config.save(cfg)
    assert config.blocked_reason(config.load())
    assert sync(config.load(), ["claude-code"], full=True) == {}


def test_cursor(env):
    import sqlite3

    db = env / "cursor-user/globalStorage/state.vscdb"
    db.parent.mkdir(parents=True)
    (env / "cursor-user/workspaceStorage/ws1").mkdir(parents=True)
    (env / "cursor-user/workspaceStorage/ws1/workspace.json").write_text(json.dumps({"folder": "file:///repo"}))
    c = sqlite3.connect(db)
    c.execute("create table cursorDiskKV (key text primary key, value blob)")
    c.execute("create table composerHeaders (composerId text, workspaceId text)")
    c.execute("insert into composerHeaders values ('c1', 'ws1')")
    bubbles = [
        {"bubbleId": "b1", "type": 1, "text": "add a test", "createdAt": "2026-01-01T00:00:00Z"},
        {"bubbleId": "b2", "type": 2, "thinking": {"text": "plan"}, "createdAt": "2026-01-01T00:00:01Z", "modelInfo": {"modelName": "m1"}},
        {"bubbleId": "b3", "type": 2, "createdAt": "2026-01-01T00:00:02Z",
         "toolFormerData": {"name": "edit_file", "toolCallId": "t1", "rawArgs": "{}", "status": "completed", "userDecision": "rejected"}},
        {"bubbleId": "b4", "type": 2, "text": "ok, skipped", "createdAt": "2026-01-01T00:00:03Z", "tokenCount": {"inputTokens": 9, "outputTokens": 4}},
    ]
    comp = {"composerId": "c1", "name": "Add test", "createdAt": 1767225600000, "modelConfig": {"modelName": "m0"},
            "totalLinesAdded": 3, "fullConversationHeadersOnly": [{"bubbleId": b["bubbleId"], "type": b["type"]} for b in bubbles]}
    c.execute("insert into cursorDiskKV values (?, ?)", ("composerData:c1", json.dumps(comp)))
    for b in bubbles:
        c.execute("insert into cursorDiskKV values (?, ?)", (f"bubbleId:c1:{b['bubbleId']}", json.dumps(b)))
    c.commit()
    c.close()
    assert sync(config.load(), ["cursor"]) == {"cursor": 1}
    steps = _read(env / "out", "steps")
    assert [s["kind"] for s in steps] == ["user_message", "reasoning", "tool_call", "tool_result", "assistant_message"]
    assert steps[3]["is_error"] and steps[3]["tool_output"].startswith("[rejected by user]")
    assert steps[1]["model"] == "m1" and steps[4]["model"] == "m0"
    (sess,) = _read(env / "out", "sessions")
    assert (sess["title"], sess["cwd"], sess["output_tokens"]) == ("Add test", "/repo", 4)
    assert json.loads(sess["extra"])["totalLinesAdded"] == 3
    assert sync(config.load(), ["cursor"]) == {"cursor": 0}



def test_cursor_chunked_headers(env):
    """Newer Cursor: no headers in composerData; they are in composerConvHeaders:<cid>:<n> chunks."""
    import sqlite3

    db = env / "cursor-user/globalStorage/state.vscdb"
    db.parent.mkdir(parents=True)
    c = sqlite3.connect(db)
    c.execute("create table cursorDiskKV (key text primary key, value blob)")
    bubbles = [
        {"bubbleId": "b1", "type": 1, "text": "hello", "createdAt": "2026-01-01T00:00:00Z"},
        {"bubbleId": "b1/s:0", "type": 2, "thinking": {"text": "plan"}, "createdAt": "2026-01-01T00:00:01Z"},
        {"bubbleId": "b1/s:1", "type": 2, "text": "hi there", "createdAt": "2026-01-01T00:00:02Z"},
        {"bubbleId": "b2", "type": 1, "text": "again", "createdAt": "2026-01-01T00:00:03Z"},
    ]
    comp = {"composerId": "c2", "name": "Chunked", "createdAt": 1767225600000, "fullConversationHeadersOnly": [], "lastUpdatedAt": 1}
    c.execute("insert into cursorDiskKV values (?, ?)", ("composerData:c2", json.dumps(comp)))
    heads = [{"bubbleId": b["bubbleId"], "type": b["type"]} for b in bubbles]
    c.execute("insert into cursorDiskKV values (?, ?)", ("composerConvHeaders:c2:000001", json.dumps(heads[2:])))
    c.execute("insert into cursorDiskKV values (?, ?)", ("composerConvHeaders:c2:000000", json.dumps(heads[:2])))
    for b in bubbles:
        c.execute("insert into cursorDiskKV values (?, ?)", (f"bubbleId:c2:{b['bubbleId']}", json.dumps(b)))
    c.commit()
    c.close()
    assert sync(config.load(), ["cursor"]) == {"cursor": 1}
    steps = _read(env / "out", "steps")
    assert [s["kind"] for s in steps] == ["user_message", "reasoning", "assistant_message", "user_message"]

def test_doctor_runs(env, capsys):
    from tracetap.cli import main

    main(["install", "claude-code"])
    _jsonl(env / "claude/projects/-repo/s1.jsonl", CLAUDE)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "claude-code" in out and "capture" in out


def test_configure(env, capsys, monkeypatch):
    from tracetap.cli import main

    monkeypatch.delenv("TRACETAP_OUT")  # let the config decide the folder
    (env / "claude/projects").mkdir(parents=True)
    (env / "codex").mkdir()
    assert main(["configure", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["output_dir_chosen"] is False and info["output_dir"].endswith(".tracetap/traces")
    rows = {r["agent"]: r for r in info["agents"]}
    assert rows["claude-code"]["installed_on_machine"] and not rows["cursor"]["installed_on_machine"]
    assert all(r["selected"] for r in rows.values())  # default: everything selected
    assert main(["configure", "--out", str(env / "mytraces"), "--only", "claude-code"]) == 0
    assert (env / "mytraces").is_dir()
    assert config.load().output_dir == str((env / "mytraces").resolve())
    cfg = config.load()
    assert cfg.agents == ["claude-code"] and "codex" in cfg.disabled_agents
    assert "tracetap" in (env / "claude/settings.json").read_text()
    assert not (env / "codex/config.toml").exists() or "tracetap" not in (env / "codex/config.toml").read_text()
    assert "configure" in (env / "claude/commands/tracetap.md").read_text()
    assert main(["configure", "--enable", "codex"]) == 0
    assert "tracetap" in (env / "codex/config.toml").read_text()
    assert main(["configure", "--disable", "codex"]) == 0
    assert "tracetap" not in (env / "codex/config.toml").read_text()
    assert main(["configure", "--only", "nope"]) == 2


def test_init_adds_commands_without_hooks(env, capsys):
    from tracetap.cli import main

    (env / "claude/projects").mkdir(parents=True)
    (env / "codex").mkdir()
    assert main(["init"]) == 0
    assert not config.config_path().exists()  # folder is chosen later, in configure
    out = capsys.readouterr().out
    assert "/tracetap configure" in out
    assert (env / "claude/commands/tracetap.md").exists() and (env / "codex/prompts/tracetap.md").exists()
    assert not (env / "claude/settings.json").exists()  # no hooks yet
    assert not (env / "cursor-home/commands/tracetap.md").exists()  # cursor not on this "machine"
    # unselecting an agent keeps its /tracetap command so it can be re-enabled
    main(["configure", "--only", "claude-code"])
    assert (env / "codex/prompts/tracetap.md").exists()


def test_doctor_watcher_heartbeat(env):
    import time

    from tracetap import doctor, install

    assert doctor._watcher()[0] == doctor.OFF  # not installed
    install.install_watcher()
    hb = config.state_dir() / "watcher.json"
    hb.write_text(json.dumps({"pid": 123, "last_beat": time.time(), "interval": 120}))
    mark, msg = doctor._watcher()
    assert mark == doctor.OK and "pid 123" in msg  # no launchctl needed
    hb.write_text(json.dumps({"pid": 123, "last_beat": time.time() - 3600}))
    assert doctor._watcher()[0] in (doctor.BAD, doctor.WARN)  # stale heartbeat


def test_default_folder_and_the_old_default(env, monkeypatch):
    monkeypatch.delenv("TRACETAP_OUT")
    assert config.load().output_dir == "~/.tracetap/traces"
    (env / "old-default" / "sessions").mkdir(parents=True)  # traces captured under the old default, never configured
    assert config.load().out == env / "old-default"
    config.save(config.Config())  # once configured, the config decides
    assert config.load().output_dir == "~/.tracetap/traces"
