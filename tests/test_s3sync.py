"""Optional S3 sync: what it uploads, where, and how it fails. A fake client stands in for boto3."""

import base64
import hashlib
import time

import pytest

from test_tracetap import env  # noqa: F401  (fixture)

from tracetap import config, s3sync

PATH = "steps/cursor/2026-12-09/s1.parquet"


class FakeS3:
    def __init__(self, fail: Exception | None = None):
        self.puts, self.fail = [], fail

    def put_object(self, **kw):
        if self.fail:
            raise self.fail
        body = kw["Body"]
        assert kw["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(body).digest()).decode()
        self.puts.append(kw)
        return {}


@pytest.fixture()
def fake(env, monkeypatch):
    f = FakeS3()
    monkeypatch.setattr(s3sync, "_client", lambda cfg: f)
    monkeypatch.setattr(s3sync, "device_name", lambda: "My Mac")
    return f


def _file(env, rel=PATH, data=b"PAR1 hello PAR1"):
    p = env / "out" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def _on(url="s3://my-bucket/traces", **kw):
    cfg = config.load()
    cfg.s3_url = url
    for k, v in kw.items():
        setattr(cfg, k, v)
    config.save(cfg)
    return cfg


def test_parse_url():
    assert s3sync.parse_url("s3://my-bucket") == ("my-bucket", "")
    assert s3sync.parse_url("s3://my-bucket/a/b/") == ("my-bucket", "a/b/")
    for bad in ("https://my-bucket/x", "s3://", "s3://a", "s3://bad_bucket/x", "s3://my-bucket/../x"):
        with pytest.raises(s3sync.S3ConfigError):
            s3sync.parse_url(bad)


def test_off_by_default(env, fake):
    _file(env)
    assert not s3sync.enabled(config.load())
    assert s3sync.upload_pass(config.load())["status"] == "disabled" and fake.puts == []


def test_uploads_changed_files_once(env, fake):
    p = _file(env)
    _on()
    r = s3sync.upload_pass(config.load())
    assert (r["status"], r["uploaded"]) == ("ok", 1)
    (put,) = fake.puts
    assert put["Bucket"] == "my-bucket" and put["Key"] == f"traces/My-Mac/{PATH}"
    assert put["ServerSideEncryption"] == "AES256" and "SSEKMSKeyId" not in put
    assert s3sync.upload_pass(config.load())["uploaded"] == 0  # unchanged: not sent again
    time.sleep(0.01)
    p.write_bytes(b"PAR1 grown PAR1")
    assert s3sync.upload_pass(config.load())["uploaded"] == 1 and len(fake.puts) == 2


def test_kms(env, fake):
    _file(env)
    _on(s3_kms_key_id="arn:aws:kms:us-east-1:111122223333:key/k1")
    s3sync.upload_pass(config.load())
    assert (fake.puts[0]["ServerSideEncryption"], fake.puts[0]["SSEKMSKeyId"]) == ("aws:kms", "arn:aws:kms:us-east-1:111122223333:key/k1")


def test_refused_backs_off_without_leaking(env, monkeypatch):
    err = Exception("boom")
    err.response = {"Error": {"Code": "AccessDenied", "Message": "not allowed"}}
    f = FakeS3(fail=err)
    monkeypatch.setattr(s3sync, "_client", lambda cfg: f)
    for i in range(5):
        _file(env, f"steps/cursor/2026-12-09/s{i}.parquet")
    _on()
    r = s3sync.upload_pass(config.load())
    assert r["status"] == "error" and r["error"] == "AccessDenied: not allowed" and r["failed"] == 3  # stops early
    assert s3sync.load_status()["nextAttemptAt"] > time.time()
    assert s3sync.upload_pass(config.load())["status"] == "backoff"


def test_missing_boto3(env, monkeypatch):
    def no_boto(cfg):
        raise ImportError("no boto3")

    monkeypatch.setattr(s3sync, "_client", no_boto)
    _file(env)
    _on()
    assert s3sync.upload_pass(config.load())["status"] == "missing_dependency"


def test_configure_checks_before_turning_on(env, fake, monkeypatch, capsys):
    from tracetap.cli import main

    assert main(["configure", "--s3", "s3://my-bucket/traces/", "--s3-region", "us-east-1"]) == 0
    assert "S3 sync on" in capsys.readouterr().out
    cfg = config.load()
    assert (cfg.s3_url, cfg.s3_region) == ("s3://my-bucket/traces/", "us-east-1")
    assert fake.puts[-1]["Key"] == "traces/My-Mac/.tracetap-check"
    # a bucket it can't write to is not turned on
    err = Exception("x")
    err.response = {"Error": {"Code": "AccessDenied", "Message": "nope"}}
    fake.fail = err
    assert main(["configure", "--s3", "s3://other-bucket/x"]) == 1
    assert "NOT turned on" in capsys.readouterr().out and config.load().s3_url == "s3://my-bucket/traces/"
    assert main(["configure", "--no-s3"]) == 0 and config.load().s3_url == ""


def test_task_files_sync_too(env, fake):
    _file(env)
    _file(env, "tasks/cursor/2026-12-09/s1.json", b'{"instance_id": "tt-1"}')
    _on()
    assert s3sync.upload_pass(config.load())["uploaded"] == 2
    by_key = {p["Key"]: p for p in fake.puts}
    task = by_key["traces/My-Mac/tasks/cursor/2026-12-09/s1.json"]
    assert task["ContentType"] == "application/json" and task["ServerSideEncryption"] == "AES256"
    assert by_key[f"traces/My-Mac/{PATH}"]["ContentType"] == "application/vnd.apache.parquet"
