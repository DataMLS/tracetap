"""Optional: sync traces to your own S3 bucket (or an S3-compatible store: R2, MinIO, GCS interop).

Off by default: traces stay on this computer. Turn it on with

    tracetap configure --s3 s3://my-bucket/traces/ [--s3-region us-east-1] [--s3-profile tracetap]
                       [--s3-endpoint-url https://<account>.r2.cloudflarestorage.com] [--s3-kms-key <key id>]

Each pass uploads the Parquet files that changed since the last one, to

    <prefix><computer>/<table>/<agent>/<YYYY-MM-DD>/<file>.parquet

the same layout as the local folder (and as DataMLS). A session that grows replaces its earlier copy; turn on
versioning on the bucket to keep every copy. RL tasks made by `tracetap tasks` go with them, to
<prefix><computer>/tasks/<agent>/<YYYY-MM-DD>/<session>.json.

Security:
- tracetap never stores AWS credentials. It uses the standard AWS chain (environment, `s3_profile` or the default
  profile, SSO, credential_process, instance roles), so keys stay wherever you already keep them.
- It only ever calls PutObject (and checks nothing else), so it works with a write-only policy for the prefix:
  s3:PutObject (plus kms:GenerateDataKey with SSE-KMS). No read, list or delete. See the README.
- Every upload asks for server-side encryption (SSE-S3, or SSE-KMS with `s3_kms_key_id`) and sends a SHA-256
  checksum, so S3 rejects a corrupted upload.
- Errors are recorded without request headers or credentials.

boto3 is an optional dependency: `pipx install 'tracetap[s3]'` (or `pipx inject tracetap boto3`).

Files:
    <state dir>/s3_uploads.json   key -> {size, mtime_ns, sha256} of what the bucket has
    <state dir>/s3_status.json    last result, for `tracetap doctor`
"""

from __future__ import annotations

import base64
import hashlib
import time
from contextlib import contextmanager
from pathlib import Path

from . import config
from .datamls import MAX_FILE_BYTES, MAX_TASK_BYTES, _read_json, _scan, _write_json, device_name, is_task

ERROR_BACKOFF_S = 300  # the bucket can't be reached or refuses: try again in 5 minutes
CONTENT_TYPE = "application/vnd.apache.parquet"


class S3ConfigError(ValueError):
    pass


def parse_url(url: str) -> tuple[str, str]:
    """s3://bucket/some/prefix -> ("bucket", "some/prefix/"). The prefix may be empty."""
    if not url.startswith("s3://"):
        raise S3ConfigError("use an s3:// URL, e.g. s3://my-bucket/traces/")
    bucket, _, prefix = url[len("s3://"):].partition("/")
    if not bucket or not all(c.isalnum() or c in ".-" for c in bucket) or not 3 <= len(bucket) <= 63:
        raise S3ConfigError(f"not a valid bucket name: {bucket!r}")
    prefix = prefix.strip("/")
    if ".." in prefix.split("/"):
        raise S3ConfigError("the prefix can't contain '..'")
    return bucket, (prefix + "/" if prefix else "")


def enabled(cfg: config.Config) -> bool:
    return bool(cfg.s3_url)


def _uploads_path() -> Path:
    return config.state_dir() / "s3_uploads.json"


def _status_path() -> Path:
    return config.state_dir() / "s3_status.json"


def load_status() -> dict:
    return _read_json(_status_path())


def _set_status(**fields) -> dict:
    st = {**load_status(), **fields}
    _write_json(_status_path(), st)
    return st


def key_for(cfg: config.Config, rel: str) -> str:
    _, prefix = parse_url(cfg.s3_url)
    return f"{prefix}{_computer()}/{rel}"


def _computer() -> str:
    name = "".join(c if c.isalnum() or c in "._-" else "-" for c in device_name()).strip("-.")
    return name[:63] or "computer"


def _client(cfg: config.Config):
    """An S3 client from the standard AWS credential chain. Raises ImportError without boto3."""
    import boto3
    from botocore.config import Config as BotoConfig

    session = boto3.Session(profile_name=cfg.s3_profile or None)
    extra = {}
    if cfg.s3_endpoint_url:
        # S3-compatible stores (R2, MinIO, GCS) differ in which checksums they accept: send ours only when asked
        # for. We still send the SHA-256 checksum explicitly on every upload.
        extra = {"request_checksum_calculation": "when_required", "s3": {"addressing_style": "path"}}
    return session.client(
        "s3",
        region_name=cfg.s3_region or None,
        endpoint_url=cfg.s3_endpoint_url or None,
        config=BotoConfig(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=10, read_timeout=120, **extra),
    )


def _put_args(cfg: config.Config) -> dict:
    if cfg.s3_kms_key_id:
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": cfg.s3_kms_key_id}
    return {"ServerSideEncryption": "AES256"}


def _safe_error(e: Exception) -> str:
    """A short error without headers or credentials: the botocore error code and message only."""
    resp = getattr(e, "response", None)
    if isinstance(resp, dict) and resp.get("Error"):
        err = resp["Error"]
        return f"{err.get('Code', 'Error')}: {err.get('Message', '')}"[:300]
    return f"{type(e).__name__}: {e}"[:300]


@contextmanager
def _lock():
    """One S3 uploader at a time. Yields False if another one is running."""
    try:
        import fcntl
    except ImportError:
        yield True
        return
    f = open(config.state_dir() / "s3.lock", "a")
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


def pending_count(cfg: config.Config) -> int:
    return len(_scan(cfg.out, _read_json(_uploads_path())))


def upload_pass(cfg: config.Config | None = None, force: bool = False) -> dict:
    """Upload what changed. Never raises: returns {"status": ..., "uploaded", "failed", ...}."""
    cfg = cfg or config.load()
    try:
        return _upload_pass(cfg, force)
    except Exception as e:  # never break the watcher or an ingest
        _set_status(state="error", error=_safe_error(e), nextAttemptAt=time.time() + ERROR_BACKOFF_S)
        return {"status": "error", "error": _safe_error(e)}


def _upload_pass(cfg: config.Config, force: bool) -> dict:
    if not enabled(cfg):
        return {"status": "disabled"}
    if not cfg.enabled:
        return {"status": "paused"}
    if not force and load_status().get("nextAttemptAt", 0) > time.time():
        return {"status": "backoff"}
    with _lock() as got:
        if not got:
            return {"status": "busy"}
        return _upload_locked(cfg)


def _upload_locked(cfg: config.Config) -> dict:
    bucket, _ = parse_url(cfg.s3_url)
    done = _read_json(_uploads_path())
    todo = _scan(cfg.out, done)
    counts = {"status": "ok", "uploaded": 0, "failed": 0, "too_big": 0}
    if not todo:
        _set_status(state="ok", error=None, nextAttemptAt=0)
        return counts
    try:
        client = _client(cfg)
    except ImportError:
        _set_status(state="error", error="boto3 isn't installed: pipx inject tracetap boto3", nextAttemptAt=time.time() + ERROR_BACKOFF_S)
        return {"status": "missing_dependency"}
    last_error = None
    for rel, p, st in todo:
        if st.st_size > (MAX_TASK_BYTES if is_task(rel) else MAX_FILE_BYTES):
            counts["too_big"] += 1
            continue
        data = p.read_bytes()
        digest = hashlib.sha256(data).digest()
        try:
            client.put_object(Bucket=bucket, Key=key_for(cfg, rel), Body=data, ContentType="application/json" if is_task(rel) else CONTENT_TYPE,
                              ChecksumSHA256=base64.b64encode(digest).decode(), **_put_args(cfg))
        except Exception as e:
            counts["failed"] += 1
            last_error = _safe_error(e)
            if counts["failed"] >= 3 and counts["uploaded"] == 0:
                break  # the bucket refuses everything (credentials, policy): stop and back off
            continue
        done[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest.hex()}
        counts["uploaded"] += 1
        if counts["uploaded"] % 20 == 0:
            _write_json(_uploads_path(), done)
    _write_json(_uploads_path(), done)
    if last_error:
        counts["status"] = "error"
        counts["error"] = last_error
        _set_status(state="error", error=last_error, nextAttemptAt=time.time() + ERROR_BACKOFF_S)
    else:
        _set_status(state="ok", error=None, nextAttemptAt=0, lastUploadAt=time.time())
    return counts


def check(cfg: config.Config) -> tuple[bool, str]:
    """Write one small object to prove the bucket, credentials and policy work (PutObject only)."""
    try:
        bucket, prefix = parse_url(cfg.s3_url)
        client = _client(cfg)
    except S3ConfigError as e:
        return False, str(e)
    except ImportError:
        return False, "boto3 isn't installed: run `pipx inject tracetap boto3` (or install 'tracetap[s3]')"
    except Exception as e:
        return False, _safe_error(e)
    body = f"tracetap can write here ({time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})\n".encode()
    key = f"{prefix}{_computer()}/.tracetap-check"
    try:
        client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="text/plain",
                          ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(), **_put_args(cfg))
    except Exception as e:
        return False, _safe_error(e)
    return True, f"wrote s3://{bucket}/{key}"


def summary(cfg: config.Config) -> dict:
    st = load_status()
    return {"enabled": enabled(cfg), "url": cfg.s3_url or None, "region": cfg.s3_region or None,
            "endpoint_url": cfg.s3_endpoint_url or None, "profile": cfg.s3_profile or None,
            "encryption": "aws:kms" if cfg.s3_kms_key_id else "AES256",
            "state": st.get("state"), "error": st.get("error"), "lastUploadAt": st.get("lastUploadAt")}


def status_line(cfg: config.Config) -> tuple[str, str]:
    from .datamls import _ago

    s = summary(cfg)
    if not s["enabled"]:
        return "-", "off (turn on with `tracetap configure --s3 s3://bucket/prefix`)"
    pending = pending_count(cfg)
    if s["state"] == "error":
        return "!", f"{s['url']}: last upload failed ({s['error']}); retrying. {pending} file(s) pending"
    last = "never" if not s["lastUploadAt"] else _ago(s["lastUploadAt"])
    return "✓", f"{s['url']}, last upload {last}, {pending} file(s) pending"
