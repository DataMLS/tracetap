"""DataMLS: send captured traces to the user's own DataMLS vault.

Pairing is a device-code flow (like ``gh auth login``): tracetap asks DataMLS for a code, the user approves it in
the browser and picks a bucket, and tracetap receives an upload-only token. Nothing is accepted into the bucket
until the user signs that bucket's agreement; until then uploads wait.

The uploader is continuous: the watcher (and the detached ingest a hook starts) calls ``upload_pass`` after
writing Parquet files. Each pass uploads the files that changed since the last pass, so a session that grows is
uploaded again and replaces its earlier copy.

Local files:
    <config dir>/datamls.json          the device token (mode 600; never printed or logged)
    <state dir>/datamls_uploads.json   path -> {size, mtime_ns, sha256} of what DataMLS has
    <state dir>/datamls_status.json    connection state, backoff, last upload
    <state dir>/datamls_pairing.json   a pairing started with `tracetap connect --no-wait` (mode 600)

API contract: /api/agenttap/v1 on DataMLS (pair, pair/token, status, files, files/complete).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import __version__, config

log = logging.getLogger("tracetap")

API = "/api/agenttap/v1"
TABLES = ("sessions", "turns", "steps", "tool_runs")
PATH_RE = re.compile(r"^(sessions|turns|steps|tool_runs)/[a-z0-9][a-z0-9-]{0,39}/\d{4}-\d{2}-\d{2}/[A-Za-z0-9._-]{1,200}\.parquet$")
MAX_FILE_BYTES = 512 * 1024 * 1024
# RL tasks made by `tracetap tasks` sit beside the traces and sync with them: tasks/<agent>/<day>/<session>.json
TASK_RE = re.compile(r"^tasks/[a-z0-9][a-z0-9-]{0,39}/\d{4}-\d{2}-\d{2}/[A-Za-z0-9._-]{1,200}\.json$")
MAX_TASK_BYTES = 5 * 1024 * 1024
ACCEPTS_RECHECK_S = 6 * 3600  # how often to ask a server that didn't take task files whether it does now
BATCH = 100
AGREEMENT_BACKOFF_S = 600  # waiting for the seller to sign: check again every 10 minutes
ERROR_BACKOFF_S = 300  # DataMLS unreachable or failing: try again in 5 minutes


class ApiError(Exception):
    def __init__(self, status: int, code: str | None, message: str, data: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.data = status, code, data or {}


class NetworkError(Exception):
    pass


# --- settings and local files ---------------------------------------------------------------------
def base_url(cfg: config.Config) -> str:
    return (os.environ.get("TRACETAP_DATAMLS_URL") or cfg.datamls_url).rstrip("/")


def creds_path() -> Path:
    return config.config_path().parent / "datamls.json"


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(p: Path, data: dict, private: bool = False) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data))
    os.replace(tmp, p)


def load_creds() -> dict | None:
    c = _read_json(creds_path())
    return c if c.get("token") else None


def save_creds(c: dict) -> None:
    _write_json(creds_path(), c, private=True)


def forget_creds() -> bool:
    try:
        creds_path().unlink()
        existed = True
    except FileNotFoundError:
        existed = False
    for name in ("datamls_status.json", "datamls_uploads.json", "datamls_pairing.json"):
        try:
            (config.state_dir() / name).unlink()
        except FileNotFoundError:
            pass
    return existed


def _status_path() -> Path:
    return config.state_dir() / "datamls_status.json"


def load_status() -> dict:
    return _read_json(_status_path())


def _set_status(**fields) -> dict:
    s = load_status()
    s.update(fields)
    _write_json(_status_path(), s)
    return s


def _uploads_path() -> Path:
    return config.state_dir() / "datamls_uploads.json"


# --- HTTP ------------------------------------------------------------------------------------------
def _request(cfg: config.Config, method: str, path: str, body: dict | None = None, token: str | None = None, timeout: float = 30) -> dict:
    headers = {"accept": "application/json", "x-dm-csrf": "1", "user-agent": f"tracetap/{__version__}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["content-type"] = "application/json"
    if token:
        headers["authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base_url(cfg) + API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        raise ApiError(e.code, d.get("code"), d.get("error") or d.get("code") or f"HTTP {e.code}", d) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NetworkError(f"couldn't reach {base_url(cfg)}: {getattr(e, 'reason', e)}") from None


def _post_form(url: str, fields: dict, data: bytes, filename: str, timeout: float = 300) -> None:
    """multipart/form-data POST to a presigned S3 target: every field first, the file last (S3 requires it)."""
    boundary = f"tracetap-{uuid.uuid4().hex}"
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode()
    )
    body = b"".join(parts) + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status not in (200, 201, 204):
                raise NetworkError(f"storage answered {r.status}")
    except urllib.error.HTTPError as e:
        raise NetworkError(f"storage refused the upload (HTTP {e.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NetworkError(f"couldn't reach storage: {getattr(e, 'reason', e)}") from None


# --- pairing ---------------------------------------------------------------------------------------
def device_name() -> str:
    return (socket.gethostname() or "computer").split(".")[0][:80]


def device_id() -> str:
    """A random id for this install, kept across disconnects: pairing again renews this machine's connection in
    DataMLS instead of adding a second one. Random, so it says nothing about the machine."""
    p = config.config_path().parent / "datamls_device_id"
    try:
        v = p.read_text().strip()
        if len(v) >= 16:
            return v
    except OSError:
        pass
    v = uuid.uuid4().hex
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(v + "\n")
    return v


def start_pairing(cfg: config.Config) -> dict:
    """Ask DataMLS for a device code. Returns {deviceCode, userCode, verificationUri, verificationUriComplete, ...}."""
    body = {"deviceName": device_name(), "platform": platform.system().lower(), "agenttapVersion": __version__, "deviceId": device_id()}
    p = _request(cfg, "POST", "/pair", body)
    p["expiresAt"] = time.time() + float(p.get("expiresIn", 900))
    p["url"] = base_url(cfg)
    return p


def save_pending_pairing(p: dict) -> None:
    _write_json(config.state_dir() / "datamls_pairing.json", p, private=True)


def load_pending_pairing() -> dict | None:
    p = _read_json(config.state_dir() / "datamls_pairing.json")
    return p if p.get("deviceCode") and p.get("expiresAt", 0) > time.time() else None


def poll_pairing(cfg: config.Config, p: dict, sleep=time.sleep, clock=time.time) -> dict:
    """Wait for the user to approve. Returns {"status": "connected" | "denied" | "expired" | "error", ...}."""
    interval = float(p.get("interval", 5))
    deadline = p.get("expiresAt") or clock() + float(p.get("expiresIn", 900))
    while clock() < deadline:
        sleep(interval)
        try:
            r = _request(cfg, "POST", "/pair/token", {"deviceCode": p["deviceCode"]})
        except NetworkError:
            continue  # flaky network while waiting: keep trying until the code expires
        except ApiError as e:
            if e.code == "authorization_pending":
                continue
            if e.code == "slow_down":
                interval += 5
                continue
            if e.code == "access_denied":
                _clear_pairing()
                return {"status": "denied"}
            if e.code == "expired_token":
                _clear_pairing()
                return {"status": "expired"}
            return {"status": "error", "error": str(e)}
        _clear_pairing()
        return {"status": "connected", **_connected(cfg, r)}
    _clear_pairing()
    return {"status": "expired"}


def _clear_pairing() -> None:
    try:
        (config.state_dir() / "datamls_pairing.json").unlink()
    except FileNotFoundError:
        pass


def _connected(cfg: config.Config, r: dict) -> dict:
    old = load_creds()
    if not old or old.get("connectionId") != r.get("connectionId"):
        try:  # a new connection (maybe another bucket): everything goes up again
            _uploads_path().unlink()
        except FileNotFoundError:
            pass
    bucket = r.get("bucket") or {}
    save_creds({"token": r["token"], "connectionId": r.get("connectionId"), "account": r.get("account"), "bucket": bucket,
                "url": base_url(cfg), "pairedAt": time.time()})
    if not cfg.upload_to_datamls:  # pairing is how a user opts in to DataMLS sync (it's off by default)
        cfg.upload_to_datamls = True
        config.save(cfg)
    covered = bool(r.get("covered"))
    _write_json(_status_path(), {"state": "ok" if covered else "waiting_for_agreement", "signUrl": r.get("signUrl"), "nextAttemptAt": 0})
    return {"account": r.get("account"), "bucket": bucket, "covered": covered, "signUrl": r.get("signUrl")}


# --- uploading -------------------------------------------------------------------------------------
@contextmanager
def _lock():
    """One uploader at a time (the watcher and hook-started ingests can overlap). Yields False if busy."""
    try:
        import fcntl
    except ImportError:  # not POSIX: no locking, uploads are idempotent anyway
        yield True
        return
    f = open(config.state_dir() / "datamls.lock", "a")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


def is_task(rel: str) -> bool:
    return rel.startswith("tasks/")


def _scan(out: Path, done: dict, tasks: bool = True) -> list[tuple[str, Path, os.stat_result]]:
    """Files under <out>/<table>/<agent>/<day>/ that changed since the destination last got them: the Parquet
    trace files and, with `tasks`, the task files under <out>/tasks/."""
    todo = []
    for table, pattern, valid in [(t, "*/*/*.parquet", PATH_RE) for t in TABLES] + ([("tasks", "*/*/*.json", TASK_RE)] if tasks else []):
        root = out / table
        if not root.is_dir():
            continue
        for p in sorted(root.glob(pattern)):
            rel = p.relative_to(out).as_posix()
            if not valid.match(rel):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            rec = done.get(rel)
            if rec and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns:
                continue
            todo.append((rel, p, st))
    return todo


def pending_count(cfg: config.Config) -> int:
    return len(_scan(cfg.out, _read_json(_uploads_path()), tasks=bool(load_status().get("acceptsTasks"))))


def _accepts_tasks(cfg: config.Config, token: str) -> bool:
    """Does this DataMLS server take task files? It says so in GET /status (`accepts`). Servers from before
    tasks existed don't, and refuse a whole batch that has one, so ask first. The answer is remembered: a yes
    for good, a no for a few hours. Never raises: an unreachable server counts as "not now"."""
    st = load_status()
    if st.get("acceptsTasks"):
        return True
    if time.time() - st.get("acceptsCheckedAt", 0) < ACCEPTS_RECHECK_S:
        return False
    try:
        yes = "tasks" in (_request(cfg, "GET", "/status", token=token, timeout=10).get("accepts") or [])
    except (ApiError, NetworkError):
        return False
    _set_status(acceptsTasks=yes, acceptsCheckedAt=time.time())
    return yes


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_pass(cfg: config.Config | None = None, force: bool = False) -> dict:
    """Upload what changed. Never raises: returns {"status": ..., "uploaded", "skipped", "failed", ...}."""
    cfg = cfg or config.load()
    try:
        return _upload_pass(cfg, force)
    except Exception as e:  # never break the watcher or an ingest
        log.warning("datamls upload failed: %s", e)
        try:
            _set_status(state="error", error=str(e)[:300], nextAttemptAt=time.time() + ERROR_BACKOFF_S)
        except OSError:
            pass
        return {"status": "error", "error": str(e)}


def _upload_pass(cfg: config.Config, force: bool) -> dict:
    if not cfg.upload_to_datamls:
        return {"status": "disabled"}
    creds = load_creds()
    if not creds:
        return {"status": "not_connected"}
    if creds.get("revoked"):
        return {"status": "revoked"}
    if config.blocked_reason(cfg):
        return {"status": "paused"}
    if not force and load_status().get("nextAttemptAt", 0) > time.time():
        return {"status": "backoff", **{k: v for k, v in load_status().items() if k in ("state", "signUrl")}}
    with _lock() as got:
        if not got:
            return {"status": "busy"}
        return _upload_locked(cfg, creds)


def _upload_locked(cfg: config.Config, creds: dict) -> dict:
    done: dict = _read_json(_uploads_path())
    counts = {"uploaded": 0, "skipped": 0, "failed": 0, "changed_during_upload": 0}
    token = creds["token"]
    todo = _scan(cfg.out, done)
    if any(is_task(rel) for rel, _, _ in todo) and not _accepts_tasks(cfg, token):
        counts["tasks_waiting"] = sum(1 for rel, _, _ in todo if is_task(rel))  # they stay here until the server takes them
        todo = [x for x in todo if not is_task(x[0])]
    try:
        for i in range(0, len(todo), BATCH):
            batch = []
            for rel, p, st in todo[i : i + BATCH]:
                if st.st_size > (MAX_TASK_BYTES if is_task(rel) else MAX_FILE_BYTES) or st.st_size == 0:
                    counts["skipped"] += 1
                    continue
                try:
                    sha = _sha256(p)
                    st2 = p.stat()
                except OSError:
                    continue  # deleted meanwhile
                if (st2.st_size, st2.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                    counts["changed_during_upload"] += 1  # being rewritten: next pass gets the new bytes
                    continue
                rec = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
                if done.get(rel, {}).get("sha256") == sha:  # touched, same bytes: nothing to send
                    done[rel] = rec
                    continue
                batch.append((rel, p, rec))
            if not batch:
                continue
            resp = _request(cfg, "POST", "/files", {"files": [{"path": r, "size": rec["size"], "sha256": rec["sha256"]} for r, _, rec in batch]}, token)
            targets = {u["path"]: u for u in resp.get("uploads", [])}
            sent = []
            for rel, p, rec in batch:
                u = targets.get(rel)
                if not u:
                    counts["failed"] += 1
                    continue
                if u.get("skip"):  # the vault already has these bytes
                    done[rel] = rec
                    counts["skipped"] += 1
                    continue
                try:
                    data = p.read_bytes()
                except OSError:
                    counts["failed"] += 1
                    continue
                if hashlib.sha256(data).hexdigest() != rec["sha256"]:
                    counts["changed_during_upload"] += 1  # rewritten since hashing: send it next pass
                    continue
                try:
                    _post_form(u["url"], u.get("fields") or {}, data, p.name)
                except NetworkError as e:
                    log.warning("datamls: %s: %s", rel, e)
                    counts["failed"] += 1
                    continue
                sent.append((rel, rec))
            if sent:
                res = _request(cfg, "POST", "/files/complete", {"files": [{"path": r, "sha256": rec["sha256"]} for r, rec in sent]}, token)
                ok = set(res.get("done", []))
                for rel, rec in sent:
                    if rel in ok:
                        done[rel] = rec
                        counts["uploaded"] += 1
                    else:
                        counts["failed"] += 1
            _write_json(_uploads_path(), done)
    except ApiError as e:
        _write_json(_uploads_path(), done)
        if e.status == 409 and e.code == "agreement_required":
            sign = e.data.get("signUrl")
            _set_status(state="waiting_for_agreement", signUrl=sign, error=None, nextAttemptAt=time.time() + AGREEMENT_BACKOFF_S)
            return {"status": "waiting_for_agreement", "signUrl": sign, **counts}
        if e.status == 401:
            save_creds({**creds, "revoked": True})
            _set_status(state="revoked", error=str(e), nextAttemptAt=0)
            return {"status": "revoked", **counts}
        _set_status(state="error", error=str(e)[:300], nextAttemptAt=time.time() + ERROR_BACKOFF_S)
        return {"status": "error", "error": str(e), **counts}
    except NetworkError as e:
        _write_json(_uploads_path(), done)
        _set_status(state="error", error=str(e)[:300], nextAttemptAt=time.time() + ERROR_BACKOFF_S)
        return {"status": "error", "error": str(e), **counts}
    _write_json(_uploads_path(), done)
    fields = {"state": "ok", "error": None, "signUrl": None, "nextAttemptAt": 0, "lastAttemptAt": time.time(), "lastCounts": counts}
    if counts["uploaded"]:
        fields["lastUploadAt"] = time.time()
    _set_status(**fields)
    return {"status": "ok", **counts}


# --- reporting -------------------------------------------------------------------------------------
def summary(cfg: config.Config) -> dict:
    creds = load_creds()
    st = load_status()
    return {
        "enabled": cfg.upload_to_datamls,
        "connected": bool(creds and not creds.get("revoked")),
        "revoked": bool(creds and creds.get("revoked")),
        "account": creds.get("account") if creds else None,
        "bucket": (creds.get("bucket") or {}).get("name") if creds else None,
        "url": base_url(cfg),
        "state": st.get("state"),
        "signUrl": st.get("signUrl"),
        "error": st.get("error"),
        "lastUploadAt": st.get("lastUploadAt"),
    }


def refresh_status(cfg: config.Config) -> None:
    """Ask DataMLS how this device stands (GET /status): removed, or waiting for the agreement. Uploads only learn
    this when there is something to send, so `tracetap doctor` checks it live. Never raises; offline is fine."""
    creds = load_creds()
    if not creds or creds.get("revoked"):
        return
    try:
        st = _request(cfg, "GET", "/status", token=creds["token"], timeout=5)
    except ApiError as e:
        if e.status == 401:
            save_creds({**creds, "revoked": True})
            _set_status(state="revoked", error=str(e), nextAttemptAt=0)
        return
    except NetworkError:
        return
    if st.get("covered") is False:
        _set_status(state="waiting_for_agreement", signUrl=st.get("signUrl"))
    elif load_status().get("state") == "waiting_for_agreement":
        _set_status(state="ok", nextAttemptAt=0)  # signed since: upload on the next pass, not after the backoff


def status_line(cfg: config.Config, live: bool = False) -> tuple[str, str]:
    """(mark, text) for `tracetap doctor` / `tracetap status`. Marks: ok, check, needs fixing, n/a.
    `live`: check with DataMLS first (one short request)."""
    if live and cfg.upload_to_datamls:
        refresh_status(cfg)
    s = summary(cfg)
    if not s["enabled"]:
        return "-", "off (turn on with `tracetap configure --datamls`)"
    if s["revoked"]:
        return "✗", "this device was removed in DataMLS: run `tracetap connect` to pair again"
    if not s["connected"]:
        return "!", "not connected: run `tracetap connect`"
    who = f'{s["account"]} → bucket "{s["bucket"]}"'
    last = "never" if not s["lastUploadAt"] else _ago(s["lastUploadAt"])
    pending = pending_count(cfg)
    if s["state"] == "waiting_for_agreement":
        return "!", f"{who}: waiting for you to sign the bucket's agreement: {s['signUrl'] or s['url']}"
    if s["state"] == "error":
        return "!", f"{who}: last upload failed ({s['error']}); retrying. {pending} file(s) pending"
    return "✓", f"{who}, last upload {last}, {pending} file(s) pending"


def _ago(t: float) -> str:
    s = time.time() - t
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"
