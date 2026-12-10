"""`tracetap doctor`: is capture actually on, for which agents, and when did it last work?"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from . import config
from .adapters.antigravity import antigravity_dirs
from .adapters.claude_code import claude_home
from .adapters.codex import codex_home
from .adapters.cursor import cursor_db
from .adapters.gemini_cli import gemini_home
from .adapters.opencode import opencode_data
from .adapters.pi import pi_home, pi_sessions
from .install import MARK, cursor_hooks_file, watcher_unit_path

OK, WARN, BAD, OFF = "✓", "!", "✗", "-"


def _ago(t: dt.datetime | None) -> str:
    if not t:
        return "never"
    s = (dt.datetime.now(dt.timezone.utc) - t).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def _text(p: Path) -> str:
    try:
        return p.read_text()
    except OSError:
        return ""


def _hook_cmd(text: str) -> str | None:
    """Return the tracetap command line configured in a settings file, if any."""
    m = re.search(r'([^"\[\]]*tracetap[^"\[\]]*hook[^"\]]*)', text)
    return m.group(1) if m else None


def _exe_ok(cmd: str | None) -> bool:
    if not cmd:
        return False
    try:
        first = shlex.split(cmd)[0]
    except ValueError:
        first = cmd.split()[0]
    return bool(shutil.which(first)) or Path(first).exists()


def _claude_plugin_enabled() -> bool:
    try:
        s = json.loads(_text(claude_home() / "settings.json") or "{}")
    except ValueError:
        return False
    return any(k.startswith("tracetap@") and v for k, v in (s.get("enabledPlugins") or {}).items())


HEARTBEAT_STALE_S = 120  # the watcher beats every 30s


def watcher_heartbeat() -> dict | None:
    try:
        return json.loads((config.state_dir() / "watcher.json").read_text())
    except (OSError, ValueError):
        return None


def _watcher() -> tuple[str, str]:
    """Primary signal: the watcher's own heartbeat file (works inside sandboxes, any OS).
    launchd/systemd are only asked when the heartbeat is missing or stale."""
    import time

    unit = watcher_unit_path()
    if not unit.exists():
        return OFF, "not installed (`tracetap install watcher`)"
    hb = watcher_heartbeat()
    if hb and time.time() - hb.get("last_beat", 0) < HEARTBEAT_STALE_S:
        age = int(time.time() - hb["last_beat"])
        return OK, f"running (pid {hb.get('pid', '?')}, checked in {age}s ago), starts at login"
    mark, msg = _watcher_service()
    if mark == OK:  # service manager says running but no heartbeat: an old tracetap version, or stuck
        return WARN, msg + " - but no heartbeat; restart it with `tracetap install watcher`"
    if hb:
        ago = _ago(dt.datetime.fromtimestamp(hb.get("last_beat", 0), dt.timezone.utc))
        return BAD, f"stopped (last seen {ago}); restart it with `tracetap install watcher`"
    return mark, msg


def _watcher_service() -> tuple[str, str]:
    if platform.system() == "Darwin":
        plist = watcher_unit_path()
        if not plist.exists():
            return OFF, "not installed (`tracetap install watcher`)"
        try:
            r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/ai.tracetap.watch"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return WARN, "installed; couldn't query launchctl"
        if r.returncode != 0:
            return BAD, "installed but not running; start it with `tracetap install watcher`"
        state = re.search(r"state = (\w+)", r.stdout)
        pid = re.search(r"pid = (\d+)", r.stdout)
        if state and state.group(1) == "running":
            return OK, f"running (pid {pid.group(1) if pid else '?'}), starts at login"
        return WARN, f"loaded but {state.group(1) if state else 'not running'}"
    unit = watcher_unit_path()
    if not unit.exists():
        return OFF, "not installed (`tracetap install watcher`)"
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "tracetap-watch"], capture_output=True, text=True, timeout=10)
        active = r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        active = "unknown"
    return (OK, "running, starts at login") if active == "active" else (BAD, f"{active}; start it with `tracetap install watcher`")


def _last_capture(out: Path, agent: str) -> dt.datetime | None:
    root = out / "sessions" / agent
    newest = 0.0
    if root.exists():
        for p in root.rglob("*.parquet"):
            newest = max(newest, p.stat().st_mtime)
    return dt.datetime.fromtimestamp(newest, dt.timezone.utc) if newest else None


def agent_rows() -> list[tuple[str, bool, str, str | None]]:
    """(agent, present on this machine, where the hook lives, configured hook command or None)."""
    rows = []
    cc = _text(claude_home() / "settings.json")
    plugin = _claude_plugin_enabled()
    rows.append(("claude-code", (claude_home() / "projects").exists(), "plugin" if plugin else "hooks in ~/.claude/settings.json",
                 "plugin" if plugin else _hook_cmd(cc)))
    rows.append(("codex", codex_home().exists(), "notify in ~/.codex/config.toml", _hook_cmd(_text(codex_home() / "config.toml").replace("\", \"", " "))))
    rows.append(("cursor", cursor_db().exists(), "stop hook in ~/.cursor/hooks.json", _hook_cmd(_text(cursor_hooks_file()))))
    rows.append(("gemini-cli", (gemini_home() / "tmp").exists(), "hooks in ~/.gemini/settings.json", _hook_cmd(_text(gemini_home() / "settings.json"))))
    oc_plugin = next((p for p in (Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "opencode" / d / "tracetap.js" for d in ("plugin", "plugins")) if p.exists()), None)
    rows.append(("opencode", opencode_data().exists(), "plugin in ~/.config/opencode", "plugin" if oc_plugin else None))
    rows.append(("pi", pi_sessions().exists() or pi_home().exists(), "extension in ~/.pi/agent/extensions",
                 "extension" if (pi_home() / "extensions" / "tracetap.ts").exists() else None))
    rows.append(("antigravity", bool(antigravity_dirs()), "no hook API: watcher only", "watcher"))

    return rows


def run() -> int:
    cfg = config.load()
    try:
        beats = {k: config_ts(v) for k, v in json.loads((config.state_dir() / "heartbeat.json").read_text()).items()}
    except (OSError, ValueError):
        beats = {}

    print(f"config        {config.config_path()}{'' if config.config_path().exists() else '  (missing: run `tracetap init --out <FOLDER>`)'}")
    size = config.output_size_bytes(cfg) if cfg.out.exists() else 0
    cap = f" of {cfg.max_output_gb} GB cap" if cfg.max_output_gb else ""
    print(f"output        {cfg.out}  ({size / 1e6:.0f} MB{cap})")
    why = config.blocked_reason(cfg)
    print(f"capture       {OK + ' ON' if not why else BAD + ' OFF: ' + why}")
    mark, msg = _watcher()
    print(f"watcher       {mark} {msg}")
    from . import datamls

    print(f"datamls       {' '.join(datamls.status_line(cfg, live=True))}")
    from . import s3sync

    print(f"s3            {' '.join(s3sync.status_line(cfg))}")
    print()

    rows = agent_rows()

    print(f"{'agent':12s} {'live hook':38s} {'hook last fired':16s} last captured")
    for agent, present, where, cmd in rows:
        if agent not in cfg.agents:
            print(f"{agent:12s} {OFF} disabled in config")
            continue
        if not present:
            print(f"{agent:12s} {OFF} not installed on this machine")
            continue
        if agent == "antigravity":
            hook = f"{OK if mark == OK else WARN} {where}"
        elif not cmd:
            hook = f"{BAD} not hooked (`tracetap install {agent}`)"
        elif cmd not in ("plugin",) and not _exe_ok(cmd):
            hook = f"{BAD} hooked, but tracetap path is gone"
        else:
            hook = f"{OK} {where}"
        print(f"{agent:12s} {hook:38s} {_ago(beats.get(agent)):16s} {_ago(_last_capture(cfg.out, agent))}")
    print("\n✓ ok   ! check   ✗ needs fixing   - n/a")
    return 0


def config_ts(v):
    from .schema import parse_ts

    return parse_ts(v)
