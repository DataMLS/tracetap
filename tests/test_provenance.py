import io
import json
import os
import stat
import subprocess
import sys

from test_tracetap import CLAUDE, _jsonl, _read, env  # noqa: F401  (env is a fixture)

from tracetap import config, hooks, vcs
from tracetap.pipeline import sync

T0 = 1767225600  # 2026-01-01T00:00:00Z, the start of the CLAUDE fixture session


def _git(repo, *args, at=None):
    e = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if at is not None:
        e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = f"@{at} +0000"
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=e).stdout.strip()


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "remote", "add", "origin", "https://x-token:secret@GitHub.com/DataMLS/TraceTap.git")
    (path / "a.v").write_text("module a; endmodule\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial", at=T0 - 3600)
    return _git(path, "rev-parse", "HEAD")


def _claude_session(env, cwd):
    rows = [{**r, "cwd": str(cwd)} if "cwd" in r else r for r in CLAUDE]
    _jsonl(env / "claude/projects/-repo/s1.jsonl", rows)


def test_strip_credentials():
    from tracetap.gitinfo import strip_credentials

    assert strip_credentials("https://x-token:ghp_abc@github.com/o/r.git") == "https://github.com/o/r.git"
    assert strip_credentials("git@github.com:o/r.git") == "git@github.com:o/r.git"


def test_normalize_remote():
    n = vcs.normalize_remote
    assert n("git@github.com:DataMLS/tracetap.git") == "github.com/datamls/tracetap"
    assert n("https://user:tok@github.com/DataMLS/tracetap/") == "github.com/datamls/tracetap"
    assert n("ssh://git@gitlab.corp:2222/hw/fpga-core.git") == "gitlab.corp/hw/fpga-core"
    assert n("https://gitlab.corp:8443/hw/core") == "gitlab.corp:8443/hw/core"
    assert n("/srv/git/repo.git") is None and n("file:///srv/repo") is None and n(None) is None


def test_git_provenance_from_reflog(env):
    repo = env / "repo"
    root = _repo(repo)
    (repo / "a.v").write_text("module a(input x); endmodule\n")
    _git(repo, "commit", "-qam", "turn 0 fix", at=T0 + 3)
    b = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--amend", "-m", "turn 1 redo", at=T0 + 61)
    c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "much later", at=T0 + 3600)
    _claude_session(env, repo)

    sync(config.load(), ["claude-code"])
    (s,) = _read(env / "out", "sessions")
    assert (s["vcs"], s["repo_id"], s["repo_root_commit"], s["repo_root"]) == ("git", "github.com/datamls/tracetap", root, str(repo.resolve()))
    assert s["vcs_revision_start"] == root == s["git_commit_start"]
    assert s["vcs_revision_end"] == c == s["end_git_head"]
    assert [(x["revision"], x["action"], x["subject"], x["turn_index"]) for x in s["session_commits"]] == [
        (b, "commit", "turn 0 fix", 0), (c, "commit (amend)", "turn 1 redo", 1)]
    turns = _read(env / "out", "turns")
    assert [t["commits"] for t in turns] == [[b], [c]]
    assert [t["vcs_revision_end"] for t in turns] == [b, c]
    assert "secret" not in json.dumps(s, default=str)


def test_session_start_hook_records_exact_start(env, monkeypatch, capsys):
    repo = env / "repo"
    root = _repo(repo)
    (repo / "a.v").write_text("module a; wire w; endmodule\n")  # uncommitted when the session starts
    ev = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(repo), "source": "startup"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(ev)))
    assert hooks.run("claude-code", []) == 0
    assert capsys.readouterr().out == ""  # Claude Code adds SessionStart stdout to the context: must stay silent
    _git(repo, "commit", "-qam", "agent commit", at=T0 + 3)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**ev, "source": "resume"})))
    hooks.run("claude-code", [])  # a resume must not overwrite the original start state
    _claude_session(env, repo)

    sync(config.load(), ["claude-code"])
    (s,) = _read(env / "out", "sessions")
    assert s["start_git_head"] == root == s["vcs_revision_start"]
    assert s["start_git_dirty_files"] == 1 and "wire w" in s["start_git_diff"] and s["start_captured_at"]


def test_tool_runs(env):
    work = env / "fpga"
    (work / "reports").mkdir(parents=True)
    (work / "reports/timing.rpt").write_text("WNS 0.123\n")
    calls = [
        ("vivado -mode batch -source build.tcl", "****** Vivado v2023.2 (64-bit)\nWrote reports/timing.rpt\nWrote out/top.bit", False),
        ("bsub -q normal make sim", "Job <4242> is submitted to queue <normal>.", False),
        ("ls -la", "total 0", False),
        ("python -m pytest -q", "platform darwin -- Python 3.12, pytest-8.3.2\n1 failed\nexit code: 1", True),
    ]
    rows = [{"type": "user", "sessionId": "s1", "cwd": str(work), "uuid": "u0", "timestamp": "2026-01-01T00:00:00Z",
             "message": {"role": "user", "content": "build it"}}]
    for i, (cmd, out, err) in enumerate(calls):
        rows.append({"type": "assistant", "sessionId": "s1", "uuid": f"a{i}", "timestamp": f"2026-01-01T00:00:{10 + 2 * i:02d}Z",
                     "message": {"id": f"m{i}", "role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": cmd}}]}})
        rows.append({"type": "user", "sessionId": "s1", "uuid": f"r{i}", "timestamp": f"2026-01-01T00:00:{11 + 2 * i:02d}Z",
                     "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out, "is_error": err}]}})
    _jsonl(env / "claude/projects/-fpga/s1.jsonl", rows)
    os.utime(work / "reports/timing.rpt", (T0 + 11, T0 + 11))

    sync(config.load(), ["claude-code"])
    runs = {r["tool_call_id"]: r for r in _read(env / "out", "tool_runs")}
    assert set(runs) == {"t0", "t1", "t3"}  # `ls` is not a tool run
    viv = runs["t0"]
    assert (viv["category"], viv["tools"], viv["tool_versions"]) == ("eda", ["vivado"], [{"tool": "vivado", "version": "2023.2"}])
    (art,) = viv["artifacts"]  # out/top.bit was mentioned but never written: no join key to offer
    assert art["path"] == str(work / "reports/timing.rpt") and art["size"] == 10 and len(art["sha256"]) == 64
    assert not art["modified_after_run"] and viv["duration_s"] == 1.0
    assert (runs["t1"]["scheduler"], runs["t1"]["job_id"], runs["t1"]["category"]) == ("lsf", "4242", "build")
    py = runs["t3"]
    assert (py["category"], py["is_error"], py["exit_code"], py["tool_versions"]) == ("test", True, 1, [{"tool": "pytest", "version": "8.3.2"}])


def test_tool_run_artifact_rewritten_later_loses_hash(env):
    work = env / "w"
    work.mkdir()
    (work / "top.bit").write_bytes(b"\x00" * 8)
    os.utime(work / "top.bit", (T0 + 9999, T0 + 9999))  # overwritten by a later build
    rows = [
        {"type": "user", "sessionId": "s2", "cwd": str(work), "uuid": "u0", "timestamp": "2026-01-01T00:00:00Z", "message": {"role": "user", "content": "go"}},
        {"type": "assistant", "sessionId": "s2", "uuid": "a0", "timestamp": "2026-01-01T00:00:01Z",
         "message": {"id": "m0", "role": "assistant", "content": [{"type": "tool_use", "id": "t0", "name": "Bash", "input": {"command": "yosys -p synth_ice40 && icepack top.asc top.bit"}}]}},
        {"type": "user", "sessionId": "s2", "uuid": "r0", "timestamp": "2026-01-01T00:00:02Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t0", "content": "Yosys 0.38 (git sha1 abc)"}]}},
    ]
    _jsonl(env / "claude/projects/-w/s2.jsonl", rows)
    sync(config.load(), ["claude-code"])
    (run,) = _read(env / "out", "tool_runs")
    assert run["tools"] == ["yosys", "fpga-pack"] and run["tool_versions"] == [{"tool": "yosys", "version": "0.38"}]
    (art,) = run["artifacts"]
    assert art["modified_after_run"] and art["sha256"] is None


FAKE_P4 = """#!/bin/sh
shift  # -ztag
case "$1" in
  info) printf '... userName ayan\\n... clientName ws-chip\\n... clientRoot %s\\n... clientStream //chip/main\\n... serverAddress ssl:Perforce.Corp:1666\\n' "$ROOT" ;;
  where) printf '... depotFile //chip/main/rtl/...\\n' ;;
  changes)
    case "$*" in
      *#have*) printf '... change 100\\n... time 1767222000\\n... desc base\\n' ;;
      *) printf '... change 103\\n... time 1767229200\\n... desc much later\\n\\n... change 101\\n... time 1767225610\\n... desc fix fifo\\n\\n... change 99\\n... time 1767200000\\n... desc old\\n' ;;
    esac ;;
esac
"""


def test_perforce_provenance(env, monkeypatch):
    bindir, ws = env / "bin", env / "p4ws"
    bindir.mkdir()
    ws.mkdir()
    p4 = bindir / "p4"
    p4.write_text(FAKE_P4)
    p4.chmod(p4.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("P4CLIENT", "ws-chip")
    monkeypatch.setenv("ROOT", str(ws))
    _claude_session(env, ws)

    sync(config.load(), ["claude-code"])
    (s,) = _read(env / "out", "sessions")
    assert (s["vcs"], s["repo_id"], s["repo_root"]) == ("perforce", "p4://perforce.corp:1666//chip/main", str(ws))
    assert [(c["revision"], c["action"], c["subject"], c["turn_index"]) for c in s["session_commits"]] == [("101", "submit", "fix fifo", 0)]
    assert s["vcs_revision_end"] == "101" and s["vcs_revision_start"] is None  # #have moved during the session
    assert [t["commits"] for t in _read(env / "out", "turns")] == [["101"], []]


def test_no_vcs(env):
    plain = env / "plain"
    plain.mkdir()
    _claude_session(env, plain)
    sync(config.load(), ["claude-code"])
    (s,) = _read(env / "out", "sessions")
    assert s["vcs"] is None and s["session_commits"] is None


def test_schema_upgrade_rewrites_once(env, monkeypatch):
    from tracetap import schema

    _claude_session(env, env)
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 1}
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 0}
    monkeypatch.setattr(schema, "SCHEMA_VERSION", schema.SCHEMA_VERSION + 1)
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 1}
    assert sync(config.load(), ["claude-code"]) == {"claude-code": 0}


def test_snapshot_captures_untracked_without_mutating_index(tmp_path):
    from tracetap import gitinfo

    repo = tmp_path / "repo"
    _repo(repo)
    # Remove origin and add a non-origin remote to test remote fallback too
    _git(repo, "remote", "remove", "origin")
    _git(repo, "remote", "add", "upstream", "https://tok:sec@github.com/DataMLS/TraceTap.git")
    (repo / ".gitignore").write_text("ignored.txt\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "gitignore", at=T0 - 100)

    (repo / "new.v").write_text("module new_mod; endmodule\n")
    (repo / "ignored.txt").write_text("should not appear\n")
    (repo / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")
    (repo / "huge.txt").write_text("x" * (300 * 1024))

    index_file = repo / ".git" / "index"
    index_before = index_file.read_bytes()
    status_before = _git(repo, "status", "--porcelain")

    snap = gitinfo.snapshot(str(repo), phase="end")
    assert snap is not None
    assert "module new_mod; endmodule" in snap["end_git_diff"]
    assert "new.v" in snap["end_git_diff_stat"]
    assert "ignored.txt" not in snap["end_git_diff"]
    assert "bin.dat" not in snap["end_git_diff"]
    assert "huge.txt" not in snap["end_git_diff"]
    assert snap["git_repo_url"] == "https://github.com/DataMLS/TraceTap.git"
    assert index_file.read_bytes() == index_before
    assert _git(repo, "status", "--porcelain") == status_before


def test_snapshot_unborn_head(tmp_path):
    from tracetap import gitinfo

    repo = tmp_path / "unborn"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "hello.txt").write_text("hello unborn\n")

    index_file = repo / ".git" / "index"
    assert not index_file.exists()

    snap = gitinfo.snapshot(str(repo), phase="start")
    assert snap is not None
    assert snap["start_git_head"] is None
    assert snap["start_git_dirty_files"] == 1
    assert "hello unborn" in snap["start_git_diff"]
    assert not index_file.exists()


def test_is_ancestor(tmp_path):
    from tracetap import gitinfo

    repo = tmp_path / "repo"
    c1 = _repo(repo)
    (repo / "a.v").write_text("module a; wire w; endmodule\n")
    _git(repo, "commit", "-qam", "c2", at=T0 - 10)
    c2 = _git(repo, "rev-parse", "HEAD")

    assert gitinfo.is_ancestor(str(repo), c1, c2) is True
    assert gitinfo.is_ancestor(str(repo), c2, c1) is False
    assert gitinfo.is_ancestor(str(repo), c1, "deadbeef" * 5) is None
    assert gitinfo.is_ancestor(str(tmp_path), c1, c2) is None


def test_perforce_provenance_cache_reuse(env, monkeypatch):
    import datetime as dt

    bindir, ws = env / "bin2", env / "p4ws2"
    bindir.mkdir()
    ws.mkdir()
    p4 = bindir / "p4"
    p4.write_text(FAKE_P4)
    p4.chmod(p4.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("P4CLIENT", "ws-chip")
    monkeypatch.setenv("ROOT", str(ws))

    t0 = dt.datetime.fromtimestamp(T0, tz=dt.timezone.utc)
    t1 = dt.datetime.fromtimestamp(T0 + 60, tz=dt.timezone.utc)
    first = vcs.provenance(str(ws), t0, t1, [(0, t0)])
    second = vcs.provenance(str(ws), t0, t1, [(0, t0)])
    assert first is not None and second is not None
    assert "_client" not in first["session"] and "_client" not in second["session"]
    assert first["session"]["vcs_revision_end"] == second["session"]["vcs_revision_end"] == "101"


def test_git_provenance_excludes_start_commit_within_clock_skew(tmp_path):
    import datetime as dt

    repo = tmp_path / "skew"
    _repo(repo)
    # Commit 1 second before session start (within _CLOCK_SKEW_S = 2)
    (repo / "a.v").write_text("module a; wire pre; endmodule\n")
    _git(repo, "commit", "-qam", "pre-session", at=T0 - 1)
    pre = _git(repo, "rev-parse", "HEAD")
    # Commit during session
    (repo / "a.v").write_text("module a; wire post; endmodule\n")
    _git(repo, "commit", "-qam", "in-session", at=T0 + 5)
    post = _git(repo, "rev-parse", "HEAD")

    t0 = dt.datetime.fromtimestamp(T0, tz=dt.timezone.utc)
    t1 = dt.datetime.fromtimestamp(T0 + 30, tz=dt.timezone.utc)
    prov = vcs.provenance(str(repo), t0, t1, [(0, t0)])
    assert prov is not None
    assert prov["session"]["vcs_revision_start"] == pre
    assert [c["revision"] for c in prov["session"]["session_commits"]] == [post]
    assert prov["turns"][0]["commits"] == [post]
