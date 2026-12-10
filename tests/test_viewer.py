"""`tracetap view`: what it reads, and who it answers."""

import datetime as dt
import http.client
import json
import threading

import pytest

from test_tracetap import env  # noqa: F401  (fixture)

from tracetap import config, schema, store, viewer

T0 = dt.datetime(2026, 12, 9, 18, 0, tzinfo=dt.timezone.utc)


def _session(env, sid="s1", title="Close timing", payload="<img src=x onerror=alert(1)>"):
    t = lambda m: T0 + dt.timedelta(minutes=m)  # noqa: E731
    steps = [
        schema.new_step(timestamp=t(0), role="user", kind="user_message", text="close timing"),
        schema.new_step(timestamp=t(1), role="assistant", kind="tool_call", tool_name="Bash", tool_call_id="c1",
                        tool_input={"command": "vivado -mode batch -source impl.tcl"}),
        schema.new_step(timestamp=t(5), role="tool", kind="tool_result", tool_name="Bash", tool_call_id="c1",
                        tool_output="****** Vivado v2024.2\nWNS: -0.118 ns", is_error=True),
        schema.new_step(timestamp=t(6), role="assistant", kind="assistant_message", text=payload),
    ]
    return store.write_session({"agent": "claude-code", "session_id": sid, "title": title, "cwd": str(env)}, steps, config.load())


def test_list_and_load(env):
    _session(env)
    out = config.load().out
    (row,) = viewer.list_sessions(out)
    assert (row["title"], row["agent"], row["file"], row["num_tool_errors"]) == ("Close timing", "claude-code", "s1", 1)
    d = viewer.load_session(out, row["agent"], row["day"], row["file"])
    assert [s["kind"] for s in d["steps"]] == ["user_message", "tool_call", "tool_result", "assistant_message"]
    assert d["session"]["title"] == "Close timing" and "raw" not in d["session"]
    assert d["tool_runs"][0]["category"] == "eda"


@pytest.mark.parametrize("agent,day,file", [
    ("claude-code", "2026-12-09", ".."), ("..", "2026-12-09", "s1"), ("claude-code", "../..", "s1"),
    ("claude-code", "2026-12-09", "../../sessions/claude-code/2026-12-09/s1"), ("Claude", "2026-12-09", "s1"),
])
def test_rejects_paths(env, agent, day, file):
    _session(env)
    assert viewer.load_session(config.load().out, agent, day, file) is None


def test_long_text_is_cut(env):
    _session(env, payload="x" * (viewer.MAX_TEXT + 500))
    out = config.load().out
    (row,) = viewer.list_sessions(out)
    text = viewer.load_session(out, row["agent"], row["day"], row["file"])["steps"][-1]["text"]
    assert len(text) < viewer.MAX_TEXT + 100 and "500 more characters" in text


@pytest.fixture()
def server(env):
    _session(env)
    srv = viewer.make_server(config.load().out, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _get(srv, path, host=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    c.request("GET", path, headers={"Host": host or f"127.0.0.1:{srv.port}"})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_server_needs_the_token_and_a_local_host(server):
    tok = server.token
    assert _get(server, "/")[0] == 403
    assert _get(server, "/api/sessions")[0] == 403
    assert _get(server, "/api/sessions?t=wrong")[0] == 403
    assert _get(server, f"/api/sessions?t={tok}", host=f"evil.example:{server.port}")[0] == 403  # DNS rebinding
    status, headers, body = _get(server, f"/api/sessions?t={tok}")
    assert status == 200 and json.loads(body)["sessions"][0]["title"] == "Close timing"
    assert _get(server, f"/api/sessions?t={tok}", host=f"localhost:{server.port}")[0] == 200
    assert "default-src 'none'" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
    assert _get(server, "/app.js")[0] == 200  # code only, no data
    assert _get(server, f"/api/session?t={tok}&agent=claude-code&day=2026-12-09&file=..")[0] == 404


def test_page_never_renders_trace_text_as_html():
    js = (viewer.STATIC / "app.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "outerHTML" not in js
