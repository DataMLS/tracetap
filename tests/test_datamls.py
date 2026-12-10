import hashlib
import json
import os
import stat
import threading
import time
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_tracetap import env  # noqa: F401  (fixture)

from tracetap import config, datamls

API = "/api/agenttap/v1"
TOKEN = "dev-token-secret-123"
PATH = "sessions/claude-code/2026-01-01/s1.parquet"


class FakeDataMLS:
    """The contract in-process: pairing, status, files, files/complete, and a presigned-POST storage endpoint."""

    def __init__(self):
        self.token_responses: list[tuple[int, dict]] = []
        self.covered = True
        self.revoked = False
        self.accepts_tasks = False  # a server from before task files existed, unless a test says otherwise
        self.stored: dict[str, str] = {}  # path -> sha256 the vault has
        self.s3: dict[str, bytes] = {}
        self.requests: list[str] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                fake.requests.append(f"GET {self.path}")
                if self.path == f"{API}/status":
                    if not self._authed():
                        return
                    extra = {"accepts": ["traces", "tasks"]} if fake.accepts_tasks else {}
                    return self._json(200, {"account": "mac", "covered": fake.covered, "bucket": {"id": "b1", "name": "My data"}, **extra})
                self._json(404, {"error": "no"})

            def _authed(self):
                if self.headers.get("authorization") != f"Bearer {TOKEN}" or fake.revoked:
                    self._json(401, {"code": "revoked", "error": "This device was removed."})
                    return False
                return True

            def do_POST(self):
                fake.requests.append(f"POST {self.path}")
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                if self.path == "/s3":
                    return self._s3(body)
                assert self.headers.get("x-dm-csrf") == "1" and self.headers.get("user-agent", "").startswith("tracetap/")
                data = json.loads(body or b"{}")
                if self.path == f"{API}/pair":
                    assert data["deviceName"] and data["agenttapVersion"]
                    return self._json(200, {"deviceCode": "dc1", "userCode": "ABCD-EFGH", "verificationUri": f"{fake.base}/app/data/agenttap",
                                            "verificationUriComplete": f"{fake.base}/app/data/agenttap?code=ABCD-EFGH", "expiresIn": 900, "interval": 0})
                if self.path == f"{API}/pair/token":
                    assert data == {"deviceCode": "dc1"}
                    status, out = fake.token_responses.pop(0)
                    return self._json(status, out)
                if not self._authed():
                    return
                if self.path == f"{API}/files":
                    if not fake.covered:
                        return self._json(409, {"code": "agreement_required", "error": "Sign first.", "signUrl": f"{fake.base}/app/data/b1"})
                    ups = []
                    for f in data["files"]:
                        task = bool(datamls.TASK_RE.match(f["path"]))
                        if task and not fake.accepts_tasks:  # as the older server does: it refuses the whole batch
                            return self._json(400, {"error": f"Not an agenttap file path: {f['path']}"})
                        assert (task or datamls.PATH_RE.match(f["path"])) and f["size"] > 0
                        if fake.stored.get(f["path"]) == f["sha256"]:
                            ups.append({"path": f["path"], "skip": True})
                        else:
                            ctype = "application/json" if task else "application/vnd.apache.parquet"
                            ups.append({"path": f["path"], "url": f"{fake.base}/s3", "fields": {"key": f["path"], "Content-Type": ctype, "Policy": "p"}})
                    return self._json(200, {"uploads": ups})
                if self.path == f"{API}/files/complete":
                    done, failed = [], []
                    for f in data["files"]:
                        got = fake.s3.get(f["path"])
                        if got is not None and hashlib.sha256(got).hexdigest() == f["sha256"]:
                            fake.stored[f["path"]] = f["sha256"]
                            done.append(f["path"])
                        else:
                            failed.append({"path": f["path"], "error": "missing"})
                    return self._json(200, {"done": done, "failed": failed})
                self._json(404, {"error": "no"})

            def _s3(self, body):
                ctype = self.headers.get("content-type")
                msg = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {ctype}\r\n\r\n".encode() + body)
                parts = list(msg.iter_parts())
                names = [p.get_param("name", header="content-disposition") for p in parts]
                assert names[-1] == "file", "the file must be the last field"
                fields = {n: p.get_content() for n, p in zip(names[:-1], parts[:-1])}
                assert fields["Content-Type"] in ("application/vnd.apache.parquet", "application/json") and fields["Policy"] == "p"
                fake.s3[fields["key"]] = parts[-1].get_payload(decode=True)
                self.send_response(204)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def api_calls(self):
        return [r for r in self.requests if r.startswith("POST /api/agenttap/v1/files")]


@pytest.fixture()
def fake(env, monkeypatch):
    f = FakeDataMLS()
    monkeypatch.setenv("TRACETAP_DATAMLS_URL", f.base)
    yield f
    f.server.shutdown()


def _pair(fake):
    fake.token_responses = [(200, {"token": TOKEN, "connectionId": "c1", "account": "mac", "bucket": {"id": "b1", "name": "My data"},
                                   "covered": True, "signUrl": f"{fake.base}/app/data/b1"})]
    p = datamls.start_pairing(config.load())
    assert datamls.poll_pairing(config.load(), p, sleep=lambda s: None)["status"] == "connected"


def _file(env, rel=PATH, data=b"PAR1 hello PAR1"):
    p = env / "out" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_connect_json_flow(fake, capsys):
    from tracetap.cli import main

    fake.token_responses = [(400, {"code": "authorization_pending"}),
                            (200, {"token": TOKEN, "connectionId": "c1", "account": "mac", "bucket": {"id": "b1", "name": "My data"},
                                   "covered": False, "signUrl": f"{fake.base}/app/data/b1"})]
    assert main(["connect", "--json", "--no-wait"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["userCode"] == "ABCD-EFGH" and first["url"].endswith("?code=ABCD-EFGH")
    assert main(["connect", "--wait", "--json"]) == 0
    out = capsys.readouterr().out
    res = json.loads(out.strip().splitlines()[-1])
    assert res["status"] == "connected" and res["account"] == "mac" and res["covered"] is False and res["signUrl"]
    assert TOKEN not in out  # the token is never printed
    creds = datamls.creds_path()
    assert json.loads(creds.read_text())["token"] == TOKEN and stat.S_IMODE(os.stat(creds).st_mode) == 0o600
    assert datamls.load_pending_pairing() is None
    assert datamls.status_line(config.load())[0] == "!"  # waiting for the agreement
    assert main(["connect", "--wait"]) == 1  # nothing left to wait for


def test_pairing_slow_down_and_denied(fake):
    fake.token_responses = [(400, {"code": "authorization_pending"}), (400, {"code": "slow_down"}), (400, {"code": "access_denied"})]
    slept = []
    p = datamls.start_pairing(config.load())
    p["interval"] = 1
    assert datamls.poll_pairing(config.load(), p, sleep=slept.append)["status"] == "denied"
    assert slept == [1, 1, 6] and datamls.load_creds() is None
    fake.token_responses = [(400, {"code": "expired_token"})]
    assert datamls.poll_pairing(config.load(), datamls.start_pairing(config.load()), sleep=lambda s: None)["status"] == "expired"


def test_upload_new_unchanged_changed(fake, env):
    _pair(fake)
    p = _file(env)
    _file(env, "steps/claude-code/2026-01-01/s1.parquet", b"PAR1 steps PAR1")
    (env / "out/notes.txt").write_text("ignored")
    r = datamls.upload_pass(config.load())
    assert (r["status"], r["uploaded"]) == ("ok", 2)
    assert fake.s3[PATH] == b"PAR1 hello PAR1"
    calls = len(fake.api_calls())
    assert datamls.upload_pass(config.load())["uploaded"] == 0 and len(fake.api_calls()) == calls  # unchanged: no requests
    p.write_bytes(b"PAR1 hello, longer now PAR1")
    assert datamls.upload_pass(config.load())["uploaded"] == 1 and fake.s3[PATH] == b"PAR1 hello, longer now PAR1"
    os.utime(p, (time.time() + 5, time.time() + 5))  # touched, same bytes: nothing sent
    before = dict(fake.s3)
    assert datamls.upload_pass(config.load())["uploaded"] == 0 and fake.s3 == before
    (config.state_dir() / "datamls_uploads.json").unlink()  # lost local state: the vault already has the bytes
    r = datamls.upload_pass(config.load())
    assert (r["uploaded"], r["skipped"]) == (0, 2)
    assert datamls.status_line(config.load())[0] == "✓"


def test_agreement_required_backs_off(fake, env):
    _pair(fake)
    _file(env)
    fake.covered = False
    r = datamls.upload_pass(config.load())
    assert r["status"] == "waiting_for_agreement" and r["signUrl"].endswith("/app/data/b1")
    st = datamls.load_status()
    assert st["state"] == "waiting_for_agreement" and st["nextAttemptAt"] > time.time() + 500
    calls = len(fake.api_calls())
    assert datamls.upload_pass(config.load())["status"] == "backoff" and len(fake.api_calls()) == calls
    fake.covered = True
    assert datamls.upload_pass(config.load(), force=True)["uploaded"] == 1  # `tracetap upload` forces a pass


def test_revoked_stops_uploads(fake, env):
    _pair(fake)
    _file(env)
    fake.revoked = True
    assert datamls.upload_pass(config.load())["status"] == "revoked"
    assert datamls.load_creds()["revoked"] and datamls.status_line(config.load())[0] == "✗"
    calls = len(fake.requests)
    assert datamls.upload_pass(config.load(), force=True)["status"] == "revoked" and len(fake.requests) == calls


def test_paused_disabled_and_locked(fake, env):
    from tracetap.cli import main

    _pair(fake)
    _file(env)
    cfg = config.load()
    cfg.enabled = False
    config.save(cfg)
    assert datamls.upload_pass(config.load())["status"] == "paused"
    main(["resume"])
    with datamls._lock() as got:
        assert got
        assert datamls.upload_pass(config.load())["status"] == "busy"
    assert main(["configure", "--no-datamls"]) == 0
    assert datamls.upload_pass(config.load())["status"] == "disabled"
    assert fake.api_calls() == []
    assert main(["configure", "--datamls"]) == 0
    assert datamls.upload_pass(config.load())["uploaded"] == 1


def test_network_error_never_raises(env, monkeypatch):
    monkeypatch.setenv("TRACETAP_DATAMLS_URL", "http://127.0.0.1:9")  # nothing listens there
    cfg = config.load()
    cfg.upload_to_datamls = True  # a paired computer has opted in
    config.save(cfg)
    datamls.save_creds({"token": TOKEN, "connectionId": "c1", "account": "mac", "bucket": {"name": "My data"}})
    _file(env)
    r = datamls.upload_pass(config.load())
    assert r["status"] == "error" and datamls.load_status()["nextAttemptAt"] > time.time()


def test_configure_json_and_doctor(fake, env, capsys):
    from tracetap.cli import main

    assert main(["configure", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)["datamls"]
    assert not info["enabled"] and not info["connected"]  # local only until the user opts in
    _pair(fake)
    assert main(["configure", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)["datamls"]
    assert (info["enabled"], info["connected"], info["account"], info["bucket"]) == (True, True, "mac", "My data")
    main(["doctor"])
    assert 'datamls       ✓ mac → bucket "My data"' in capsys.readouterr().out
    assert main(["disconnect"]) == 0
    assert "remove \"mac\"" in capsys.readouterr().out and datamls.load_creds() is None


TASK = "tasks/claude-code/2026-05-01/s1.json"


def _task(env, rel=TASK, data=b'{"instance_id": "tt-1", "source": "tracetap"}'):
    return _file(env, rel, data)


def test_task_files_wait_for_a_server_that_takes_them(fake, env):
    _pair(fake)
    _file(env)
    _task(env)
    r = datamls.upload_pass(config.load())
    assert (r["status"], r["uploaded"], r["tasks_waiting"]) == ("ok", 1, 1)  # the trace went; the task stays here
    assert TASK not in fake.s3 and PATH in fake.s3
    assert datamls.pending_count(config.load()) == 0  # not shown as pending: nothing can be done about it yet
    asked = fake.requests.count(f"GET {API}/status")
    datamls.upload_pass(config.load())
    assert fake.requests.count(f"GET {API}/status") == asked  # asked once, not on every pass
    # the server is upgraded; after the recheck interval tracetap asks again and sends the task
    fake.accepts_tasks = True
    datamls._set_status(acceptsCheckedAt=0)
    r = datamls.upload_pass(config.load())
    assert r["uploaded"] == 1 and "tasks_waiting" not in r and json.loads(fake.s3[TASK])["instance_id"] == "tt-1"


def test_task_files_upload_with_the_traces(fake, env):
    fake.accepts_tasks = True
    _pair(fake)
    _file(env)
    _task(env)
    r = datamls.upload_pass(config.load())
    assert (r["status"], r["uploaded"]) == ("ok", 2) and set(fake.s3) == {PATH, TASK}
    assert datamls.upload_pass(config.load())["uploaded"] == 0  # unchanged: not sent again
    _task(env, "tasks/claude-code/2026-05-01/../../../etc.json")  # resolves outside tasks/<agent>/<day>/: never matched
    _file(env, "tasks/Claude/2026-05-01/s2.json", b"{}")  # not a valid agent name
    assert datamls.upload_pass(config.load())["uploaded"] == 0
