"""`tracetap view`: browse your traces in a local web page.

    tracetap view                 # opens http://127.0.0.1:<port>/?t=<token> in your browser
    tracetap view --port 8787 --no-open

It reads the Parquet files in your traces folder and never writes anything. It's for you only:
- it listens on 127.0.0.1, not on your network;
- every request needs the random token in the link it prints (made fresh each run), so other pages and
  programs on this computer can't read your traces through it;
- it refuses requests whose Host isn't 127.0.0.1 / localhost (DNS rebinding);
- the page shows trace content as text, never as HTML, under a strict Content-Security-Policy.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import re
import secrets
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pyarrow.parquet as pq

from . import config

STATIC = Path(__file__).parent / "viewer"
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
MAX_TEXT = 20000  # characters of one text field sent to the page; the rest is marked as cut

LIST_COLUMNS = ["session_id", "agent", "title", "model", "cwd", "repo_id", "git_branch", "started_at", "ended_at",
                "duration_s", "num_turns", "num_steps", "num_tool_calls", "num_tool_errors", "num_interruptions",
                "output_tokens", "first_user_prompt"]
STEP_COLUMNS = ["seq", "turn_index", "timestamp", "role", "kind", "text", "tool_name", "tool_call_id", "tool_input",
                "tool_output", "is_error", "model", "output_tokens", "is_sidechain"]
TURN_COLUMNS = ["turn_index", "started_at", "duration_s", "num_tool_calls", "num_tool_errors", "next_user_message",
                "interrupted", "commits"]
SESSION_DROP = {"raw", "extra", "source_path"}


def _jsonable(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, bytes):
        return None
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    if isinstance(v, str) and len(v) > MAX_TEXT:
        return v[:MAX_TEXT] + f"\n… [{len(v) - MAX_TEXT:,} more characters in the Parquet file]"
    return v


def _read(path: Path, columns: list[str] | None = None) -> list[dict]:
    if not path.is_file():
        return []
    t = pq.read_table(path)
    if columns:
        t = t.select([c for c in columns if c in t.column_names])
    return t.to_pylist()


def list_sessions(out: Path) -> list[dict]:
    """Every session in the folder, newest first, with the fields the list shows."""
    rows = []
    for p in sorted((out / "sessions").glob("*/*/*.parquet")):
        agent, day = p.parent.parent.name, p.parent.name
        if not (AGENT_RE.match(agent) and DAY_RE.match(day)):
            continue
        try:
            for r in _read(p, LIST_COLUMNS):
                r["day"] = day
                r["file"] = p.stem
                rows.append(_jsonable(r))
        except Exception:  # a file being rewritten right now: skip it this time
            continue
    rows.sort(key=lambda r: r.get("started_at") or "", reverse=True)
    return rows


def load_session(out: Path, agent: str, day: str, file: str) -> dict | None:
    """One session: its row, steps, turns and tool runs. None if the names aren't valid or it doesn't exist."""
    if not (AGENT_RE.match(agent) and DAY_RE.match(day) and ID_RE.match(file)) or file in (".", ".."):
        return None
    rel = Path(agent) / day / f"{file}.parquet"
    sess = _read(out / "sessions" / rel)
    if not sess:
        return None
    session = {k: v for k, v in sess[0].items() if k not in SESSION_DROP}
    steps = [s for s in _read(out / "steps" / rel, STEP_COLUMNS)]
    steps.sort(key=lambda s: s.get("seq") or 0)
    return _jsonable({
        "session": session,
        "steps": steps,
        "turns": sorted(_read(out / "turns" / rel, TURN_COLUMNS), key=lambda t: t.get("turn_index") or 0),
        "tool_runs": _read(out / "tool_runs" / rel),
    })


def _pretty(p: Path) -> str:
    """The folder as the user would type it: ~/.tracetap/traces rather than /Users/me/.tracetap/traces."""
    try:
        return "~/" + p.resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return str(p)


class _Handler(BaseHTTPRequestHandler):
    server: "_Server"

    def log_message(self, *a):  # quiet: no request lines in the terminal
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
                         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data, default=str).encode(), "application/json")

    def _allowed(self, q: dict) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if host not in (f"127.0.0.1:{self.server.port}", f"localhost:{self.server.port}"):
            return False
        token = (q.get("t") or [""])[0]
        return hmac.compare_digest(token.encode(), self.server.token.encode())

    def do_GET(self):  # noqa: N802 (http.server's naming)
        u = urlparse(self.path)
        q = parse_qs(u.query)
        static = {"/app.js": "application/javascript; charset=utf-8", "/app.css": "text/css; charset=utf-8"}
        if u.path in static:  # code and styles, no data: served to anyone on 127.0.0.1 who asks
            return self._send(200, (STATIC / u.path.lstrip("/")).read_bytes(), static[u.path])
        if u.path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if not self._allowed(q):
            return self._send(HTTPStatus.FORBIDDEN, b"Open the link `tracetap view` printed (it has this run's token).",
                              "text/plain; charset=utf-8")
        if u.path == "/":
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/sessions":
            return self._json({"folder": _pretty(self.server.out), "sessions": list_sessions(self.server.out)})
        if u.path == "/api/session":
            g = lambda k: (q.get(k) or [""])[0]  # noqa: E731
            data = load_session(self.server.out, g("agent"), g("day"), g("file"))
            return self._json(data) if data else self._json({"error": "not found"}, 404)
        return self._send(404, b"not found", "text/plain")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, out: Path, port: int):
        super().__init__(("127.0.0.1", port), _Handler)
        self.out, self.port, self.token = out, self.server_address[1], secrets.token_urlsafe(24)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"


def make_server(out: Path | None = None, port: int = 0) -> _Server:
    return _Server(out or config.load().out, port)


def serve(out: Path | None = None, port: int = 0, open_browser: bool = True) -> int:
    srv = make_server(out, port)
    print(f"tracetap viewer: {srv.url}\n(only on this computer; Ctrl-C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(srv.url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        srv.server_close()
    return 0
