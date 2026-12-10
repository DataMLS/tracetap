"""Configuration: ~/.config/tracetap/config.toml, overridable with env vars."""

from __future__ import annotations

import os
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

ALL_AGENTS = ["claude-code", "codex", "cursor", "gemini-cli", "opencode", "pi", "antigravity"]


def _adopt_legacy_dir(new: Path, old: Path) -> None:
    """tracetap was called agenttap: move its folder over, so pairing, settings and the record of
    already-captured sessions carry over instead of starting from scratch. If the new folder already
    exists (launchd creates it for the watcher's log before tracetap first runs), merge into it."""
    if not old.is_dir():
        return
    try:
        if not new.exists():
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        else:
            _merge_into(new, old)
    except OSError:
        pass


def _merge_into(new: Path, old: Path) -> None:
    """Move everything in old into new; where both have a file, new's (written later) wins."""
    for child in old.iterdir():
        target = new / child.name
        if not target.exists():
            child.rename(target)
        elif child.is_dir() and target.is_dir():
            _merge_into(target, child)
        elif not child.is_dir():
            child.unlink()
    try:
        old.rmdir()
    except OSError:
        pass


def config_path() -> Path:
    if p := os.environ.get("TRACETAP_CONFIG"):
        return Path(p).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    _adopt_legacy_dir(base / "tracetap", base / "agenttap")
    return base / "tracetap" / "config.toml"


def state_dir() -> Path:
    if d := os.environ.get("TRACETAP_STATE_DIR"):
        p = Path(d).expanduser()
    else:
        p = Path("~/.tracetap").expanduser()
        _adopt_legacy_dir(p, Path("~/.agenttap").expanduser())
    p.mkdir(parents=True, exist_ok=True)
    return p


DEFAULT_OUT = "~/.tracetap/traces"
LEGACY_OUT = "~/agent-traces"  # the default before 0.2


@dataclass
class Config:
    output_dir: str = DEFAULT_OUT  # with tracetap's own files (state, logs) beside it in ~/.tracetap
    enabled: bool = True  # `tracetap pause` / `tracetap resume`
    max_output_gb: float = 0  # stop writing once the output folder reaches this size (0 = no limit)
    agents: list[str] = field(default_factory=lambda: list(ALL_AGENTS))
    disabled_agents: list[str] = field(default_factory=list)
    redact: bool = True  # scrub API keys / tokens / private keys before writing
    include_raw: bool = False  # keep the original record JSON in steps.raw
    capture_git: bool = True  # repo identity, start / end state and the commits each session made
    capture_tool_runs: bool = True  # tool_runs table: build / test / EDA invocations and the files they produced
    max_artifact_hash_mb: float = 32  # sha256 tool_runs artifacts up to this size (bigger: path / size / mtime only)
    max_diff_chars: int = 500_000
    max_field_chars: int = 0  # truncate any single text field (0 = unlimited)
    include_sidechains: bool = True  # keep sub-agent / sidechain steps
    upload_to_datamls: bool = False  # also sync traces to your DataMLS vault (opt in: `tracetap connect` turns it on)
    datamls_url: str = "https://datamls.ai"  # override with TRACETAP_DATAMLS_URL
    # Optional: also sync to your own S3 bucket (`tracetap configure --s3 s3://bucket/prefix`). Off when empty.
    # Credentials come from the standard AWS chain (s3_profile or the default); tracetap never stores keys.
    s3_url: str = ""
    s3_region: str = ""
    s3_endpoint_url: str = ""  # S3-compatible stores: R2, MinIO, GCS
    s3_profile: str = ""
    s3_kms_key_id: str = ""  # SSE-KMS with this key; empty = SSE-S3

    @property
    def out(self) -> Path:
        return Path(os.environ.get("TRACETAP_OUT") or self.output_dir).expanduser()


def load() -> Config:
    cfg = Config()
    p = config_path()
    if not p.exists() and (Path(LEGACY_OUT).expanduser() / "sessions").is_dir():
        cfg.output_dir = LEGACY_OUT  # captured before the default moved, and never configured: keep using it
    if p.exists():
        data = tomllib.loads(p.read_text())
        for k, v in data.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
        # `agents` used to be written out in full; treat it as "everything except disabled_agents" so
        # agents supported by newer tracetap versions are captured automatically.
        cfg.agents = [a for a in ALL_AGENTS if a not in cfg.disabled_agents]
    return cfg


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def save(cfg: Config) -> Path:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# tracetap configuration", ""]
    lines += [f"{k} = {_toml_value(v)}" for k, v in asdict(cfg).items() if k != "agents"]
    p.write_text("\n".join(lines) + "\n")
    return p


def output_size_bytes(cfg: Config) -> int:
    total = 0
    for root, _, files in os.walk(cfg.out):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def blocked_reason(cfg: Config) -> str | None:
    """Why capture should not run right now (paused / over the size cap), or None."""
    if not cfg.enabled:
        return "paused (run `tracetap resume`)"
    if cfg.max_output_gb and output_size_bytes(cfg) >= cfg.max_output_gb * 1e9:
        return f"output folder reached max_output_gb = {cfg.max_output_gb} (raise it in {config_path()} or free space)"
    return None
