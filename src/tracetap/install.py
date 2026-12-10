"""Wire tracetap into each agent's native hook/plugin system. Every installer is idempotent."""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import sys
from pathlib import Path

from .adapters.claude_code import claude_home
from .adapters.codex import codex_home
from .adapters.gemini_cli import gemini_home
from .adapters.pi import pi_home

MARK = "tracetap"
LEGACY = "agenttap"  # tracetap's old name: installs made under it are upgraded in place and removed on uninstall


def _ours(command: str) -> bool:
    return MARK in command or LEGACY in command


def _legacy(p: Path) -> Path:
    return p.with_name(p.name.replace(MARK, LEGACY))


def _unlink(p: Path, dry: bool) -> bool:
    if not p.exists():
        return False
    if not dry:
        p.unlink()
    return True


def tracetap_cmd() -> list[str]:
    exe = shutil.which("tracetap")
    if exe:
        return [exe]
    return [sys.executable, "-m", "tracetap"]


def _cmd_str(*args: str) -> str:
    return " ".join(shlex.quote(x) for x in [*tracetap_cmd(), *args])


def _load_json(p: Path) -> dict:
    if p.exists():
        txt = p.read_text().strip()
        return json.loads(txt) if txt else {}
    return {}


def _save_json(p: Path, data: dict, dry: bool) -> None:
    if dry:
        print(f"--- would write {p} ---\n{json.dumps(data, indent=2)}")
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        shutil.copy2(p, p.with_suffix(p.suffix + ".tracetap.bak"))
    p.write_text(json.dumps(data, indent=2) + "\n")


def _add_hook(hooks: dict, event: str, command: str, matcher: str | None = None) -> None:
    groups = hooks.setdefault(event, [])
    for g in groups:
        for h in g.get("hooks", []):
            if _ours(h.get("command", "")):
                h["command"] = command  # refresh path
                return
    group: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
    if matcher is not None:
        group["matcher"] = matcher
    groups.append(group)


# --- /tracetap status command for each agent (like /mcp) --------------------------
_SUMMARY = (
    "Summarize this tracetap status for me in at most 4 short lines: is capture ON or OFF, "
    "is the agent I'm using right now hooked, when it last captured a session, and the exact command "
    "to fix anything marked ✗. Do not run any other commands."
)


def _configure_instructions(cmd: str) -> str:
    return (
        "If I asked to configure tracetap (e.g. `/tracetap configure`), do this instead of the status summary. "
        f"Run `{cmd} configure --json`. Then ask me two things, ideally in one form: "
        "(1) which folder to save traces in: offer `output_dir` as the default (say whether I chose it before, see "
        "`output_dir_chosen`) and let me type another path; "
        "(2) which coding agents to capture: list `agents` as a checklist with `selected` ones checked and note any "
        "that aren't `installed_on_machine`. Use your question/multi-select tool if you have one; otherwise a "
        "numbered list I can answer with numbers like `1 2 6`. "
        f"Apply with `{cmd} configure --out <folder> --only <comma-separated agents>` (it hooks the agents, starts "
        "the background watcher and backfills my existing sessions in the background) and show me the result. "
        "Then DataMLS (on by default): if `datamls.connected` is false, tell me my traces will upload to my DataMLS "
        "vault once I approve this computer and sign the bucket's agreement, and that I can say no. Unless I say no, "
        f"run `{cmd} connect --json --no-wait`, show me its `url` and `userCode` right away, ask me to approve it in "
        f"the browser, then run `{cmd} connect --wait --json` (it waits up to 15 minutes; give it a long timeout) and "
        "tell me the result, including `signUrl` if the agreement still needs signing. "
        f"If I say no, run `{cmd} configure --no-datamls`."
    )


def _status_commands() -> dict[str, tuple[Path, str]]:
    run = _cmd_str("doctor")
    base = _cmd_str()
    conf = _configure_instructions(base)
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    cursor_home = Path(os.environ.get("CURSOR_HOME", "~/.cursor")).expanduser()
    return {
        "claude-code": (
            claude_home() / "commands" / "tracetap.md",
            f"---\ndescription: tracetap status - is trace capture on and collecting?\nargument-hint: [configure]\nallowed-tools: Bash({base}:*)\n---\n"
            f"!`{run} 2>&1`\n\nArguments: $ARGUMENTS\n\n{_SUMMARY}\n\n{conf}\n",
        ),
        "gemini-cli": (
            gemini_home() / "commands" / "tracetap.toml",
            f'description = "tracetap status - is trace capture on and collecting?"\nprompt = """\n!{{{run} 2>&1}}\n\nArguments: {{{{args}}}}\n\n{_SUMMARY}\n\n{conf}\n"""\n',
        ),
        "opencode": (
            xdg / "opencode" / "command" / "tracetap.md",
            f"---\ndescription: tracetap status - is trace capture on and collecting?\n---\n!`{run} 2>&1`\n\nArguments: $ARGUMENTS\n\n{_SUMMARY}\n\n{conf}\n",
        ),
        "codex": (
            codex_home() / "prompts" / "tracetap.md",
            f"---\ndescription: tracetap status - is trace capture on and collecting?\n---\n"
            f"Run `{run}` in the shell and show me its output. Then: {_SUMMARY}\n\nArguments: $ARGUMENTS\n\n{conf}\n",
        ),
        "cursor": (
            cursor_home / "commands" / "tracetap.md",
            f"Run `{run}` in the terminal and show me its output. Then: {_SUMMARY}\n\n{conf}\n",
        ),
    }


def _install_status_command(agent: str, dry: bool) -> str:
    path, body = _status_commands()[agent]
    if dry:
        print(f"--- would write {path} ---\n{body}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    _unlink(_legacy(path), dry)
    slash = {"codex": "/prompts:tracetap"}.get(agent, "/tracetap")
    return f"  status command: {slash}  ({path})"


def _uninstall_status_command(agent: str, dry: bool) -> str:
    path, _ = _status_commands()[agent]
    _unlink(_legacy(path), dry)
    if _unlink(path, dry):
        return f"  removed status command {path}"
    return ""


def install_claude_code(dry: bool = False) -> str:
    p = claude_home() / "settings.json"
    data = _load_json(p)
    hooks = data.setdefault("hooks", {})
    cmd = _cmd_str("hook", "claude-code")
    for ev in ("SessionStart", "Stop", "SubagentStop", "SessionEnd"):
        _add_hook(hooks, ev, cmd)
    _save_json(p, data, dry)
    cmd_note = _install_status_command("claude-code", dry)
    return f"claude-code: hooks SessionStart/Stop/SubagentStop/SessionEnd -> {p}\n  (alternative: install as a plugin, see README)" + "\n" + cmd_note


def install_gemini_cli(dry: bool = False) -> str:
    p = gemini_home() / "settings.json"
    data = _load_json(p)
    hooks = data.setdefault("hooks", {})
    cmd = _cmd_str("hook", "gemini-cli")
    for ev in ("SessionStart", "AfterAgent", "SessionEnd"):
        _add_hook(hooks, ev, cmd, matcher="*")
    _save_json(p, data, dry)
    cmd_note = _install_status_command("gemini-cli", dry)
    return f"gemini-cli: hooks SessionStart/AfterAgent/SessionEnd -> {p}" + "\n" + cmd_note


def cursor_hooks_file() -> Path:
    return Path(os.environ.get("CURSOR_HOME", "~/.cursor")).expanduser() / "hooks.json"


def install_cursor(dry: bool = False) -> str:
    p = cursor_hooks_file()
    data = _load_json(p)
    data.setdefault("version", 1)
    hooks = data.setdefault("hooks", {})
    cmd = _cmd_str("hook", "cursor")
    entries = hooks.setdefault("stop", [])
    for e in entries:
        if _ours(e.get("command", "")):
            e["command"] = cmd
            break
    else:
        entries.append({"command": cmd})
    _save_json(p, data, dry)
    cmd_note = _install_status_command("cursor", dry)
    return f"cursor: stop hook -> {p} (restart Cursor to pick it up)" + "\n" + cmd_note


def install_codex(dry: bool = False) -> str:
    p = codex_home() / "config.toml"
    txt = p.read_text() if p.exists() else ""
    argv = [*tracetap_cmd(), "hook", "codex"]
    line = "notify = [" + ", ".join(json.dumps(a) for a in argv) + "]"
    m = re.search(r"^notify\s*=.*$", txt, flags=re.M)
    if m and not _ours(m.group(0)):
        return (
            f"codex: SKIPPED - {p} already has a notify program:\n    {m.group(0)}\n"
            f"  Codex allows only one. Chain it yourself, or rely on `tracetap install watcher` / `tracetap sync`."
        )
    if m:
        new = txt[: m.start()] + line + txt[m.end() :]
    else:  # notify must be a top-level key: insert before the first [table]
        t = re.search(r"^\[", txt, flags=re.M)
        pos = t.start() if t else len(txt)
        new = txt[:pos] + ("" if pos == 0 or txt[:pos].endswith("\n") else "\n") + line + "\n" + ("\n" if t else "") + txt[pos:]
    if dry:
        print(f"--- would set in {p} ---\n{line}")
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            shutil.copy2(p, p.with_suffix(".toml.tracetap.bak"))
        p.write_text(new)
    return f"codex: notify -> {p}\n" + _install_status_command("codex", dry)


OPENCODE_PLUGIN = """// tracetap: capture OpenCode sessions as Parquet traces. Installed by `tracetap install opencode`.
export const TraceTap = async ({ $, directory }) => {
  const cmd = %s;
  return {
    event: async ({ event }) => {
      if (event.type !== "session.idle") return;
      const sid = event.properties?.sessionID;
      if (!sid) return;
      try {
        await $`${cmd} hook opencode --session ${sid} --cwd ${directory}`.quiet().nothrow();
      } catch (_) {}
    },
  };
};
"""


def install_opencode(dry: bool = False) -> str:
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "opencode"
    pdir = base / "plugin" if (base / "plugin").exists() or not (base / "plugins").exists() else base / "plugins"
    p = pdir / "tracetap.js"
    cmd = json.dumps(tracetap_cmd())
    body = OPENCODE_PLUGIN % cmd
    if dry:
        print(f"--- would write {p} ---\n{body}")
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    for d in ("plugin", "plugins"):
        _unlink(base / d / f"{LEGACY}.js", dry)
    cmd_note = _install_status_command("opencode", dry)
    return f"opencode: plugin -> {p}" + "\n" + cmd_note


PI_EXTENSION = """// tracetap: capture Pi sessions as Parquet traces. Installed by `tracetap install pi`.
import { spawn } from "node:child_process";

const cmd = %s;

function hook(event, ctx) {
  try {
    const file = ctx.sessionManager.getSessionFile();
    if (!file) return; // ephemeral session: nothing on disk
    const args = [...cmd.slice(1), "hook", "pi", "--event", event, "--session", ctx.sessionManager.getSessionId(), "--file", file, "--cwd", ctx.cwd];
    spawn(cmd[0], args, { detached: true, stdio: "ignore" }).unref();
  } catch (_) {}
}

export default function (pi) {
  pi.on("session_start", (_event, ctx) => hook("start", ctx));
  pi.on("agent_settled", (_event, ctx) => hook("settled", ctx));
  pi.on("session_shutdown", (_event, ctx) => hook("shutdown", ctx));
}
"""


def pi_extension_path() -> Path:
    return pi_home() / "extensions" / "tracetap.ts"


def install_pi(dry: bool = False) -> str:
    p = pi_extension_path()
    body = PI_EXTENSION % json.dumps(tracetap_cmd())
    if dry:
        print(f"--- would write {p} ---\n{body}")
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return f"pi: extension -> {p}"


def watcher_unit_path() -> Path:
    """launchd plist (macOS) or systemd user unit (Linux). TRACETAP_SERVICE_DIR redirects it (tests)."""
    name = "ai.tracetap.watch.plist" if platform.system() == "Darwin" else "tracetap-watch.service"
    if d := os.environ.get("TRACETAP_SERVICE_DIR"):
        return Path(d) / name
    if platform.system() == "Darwin":
        return Path("~/Library/LaunchAgents").expanduser() / name
    return Path("~/.config/systemd/user").expanduser() / name


def _service_managed() -> bool:
    return not os.environ.get("TRACETAP_SERVICE_DIR")


def _stop_unit(p: Path) -> None:
    import subprocess

    if platform.system() == "Darwin":
        c = ["launchctl", "bootout", f"gui/{os.getuid()}", str(p)]
    else:
        c = ["systemctl", "--user", "disable", "--now", p.stem]
    if _service_managed():
        try:
            subprocess.run(c, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _remove_legacy_watcher(dry: bool) -> None:
    """Stop and delete the watcher installed under tracetap's old name, if any."""
    old = _legacy(watcher_unit_path())
    if old.exists() and not dry:
        _stop_unit(old)
        old.unlink()


def install_watcher(dry: bool = False, interval: int = 120) -> str:
    """Background poller: covers agents without hooks (Antigravity) and anything hooks missed."""
    argv = [*tracetap_cmd(), "watch", "--interval", str(interval)]
    if platform.system() == "Darwin":
        p = watcher_unit_path()
        args = "\n".join(f"    <string>{a}</string>" for a in argv)
        from .config import state_dir

        log = state_dir() / "watch.log"  # create (and adopt the old agenttap folder) before launchd makes it
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>ai.tracetap.watch</string>
  <key>ProgramArguments</key><array>
{args}
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>LowPriorityIO</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
"""
        start = [["launchctl", "bootout", f"gui/{os.getuid()}", str(p)], ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)]]
    else:
        p = watcher_unit_path()
        body = f"""[Unit]
Description=tracetap trace watcher

[Service]
ExecStart={' '.join(shlex.quote(a) for a in argv)}
Restart=always
Nice=10

[Install]
WantedBy=default.target
"""
        start = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", "tracetap-watch"]]
    if dry:
        print(f"--- would write {p} ---\n{body}")
        return f"watcher: would write {p} and start it (it also starts automatically at every login)"
    _remove_legacy_watcher(dry)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    import subprocess

    ok = True
    for c in start if _service_managed() else []:
        try:
            r = subprocess.run(c, capture_output=True, text=True, timeout=20)
            ok = r.returncode == 0 if c is start[-1] else ok
        except (OSError, subprocess.TimeoutExpired):
            ok = False
    state = "started" if ok else "written, but could not be started automatically; run: " + " && ".join(" ".join(c) for c in start)
    return f"watcher: {p} {state} (starts automatically at every login)"


INSTALLERS = {
    "claude-code": install_claude_code,
    "codex": install_codex,
    "cursor": install_cursor,
    "gemini-cli": install_gemini_cli,
    "opencode": install_opencode,
    "pi": install_pi,
    "watcher": install_watcher,
}


# --- uninstall ----------------------------------------------------------------
def _remove_hooks(p: Path, dry: bool) -> bool:
    if not p.exists():
        return False
    data = _load_json(p)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for ev in list(hooks):
        groups = []
        for g in hooks[ev]:
            kept = [h for h in g.get("hooks", []) if not _ours(h.get("command", ""))]
            changed |= len(kept) != len(g.get("hooks", []))
            if kept:
                groups.append({**g, "hooks": kept})
        if groups:
            hooks[ev] = groups
        else:
            del hooks[ev]
    if not hooks:
        del data["hooks"]
    if changed:
        _save_json(p, data, dry)
    return changed


def uninstall_claude_code(dry: bool = False, keep_command: bool = False) -> str:
    note = "" if keep_command else _uninstall_status_command("claude-code", dry)
    return _uninstall_claude_code(dry) + ("\n" + note if note else "")


def _uninstall_claude_code(dry: bool = False) -> str:
    p = claude_home() / "settings.json"
    done = _remove_hooks(p, dry)
    return f"claude-code: {'removed hooks from' if done else 'no tracetap hooks in'} {p}\n  (if you installed the plugin: /plugin uninstall tracetap)"


def uninstall_cursor(dry: bool = False, keep_command: bool = False) -> str:
    note = "" if keep_command else _uninstall_status_command("cursor", dry)
    return _uninstall_cursor(dry) + ("\n" + note if note else "")


def _uninstall_cursor(dry: bool = False) -> str:
    p = cursor_hooks_file()
    if not p.exists():
        return "cursor: no hooks file"
    data = _load_json(p)
    hooks = data.get("hooks") or {}
    changed = False
    for ev in list(hooks):
        kept = [e for e in hooks[ev] if not _ours(e.get("command", ""))]
        changed |= len(kept) != len(hooks[ev])
        if kept:
            hooks[ev] = kept
        else:
            del hooks[ev]
    if changed:
        _save_json(p, data, dry)
    return f"cursor: {'removed hook from' if changed else 'no tracetap hook in'} {p}"


def uninstall_gemini_cli(dry: bool = False, keep_command: bool = False) -> str:
    note = "" if keep_command else _uninstall_status_command("gemini-cli", dry)
    return _uninstall_gemini_cli(dry) + ("\n" + note if note else "")


def _uninstall_gemini_cli(dry: bool = False) -> str:
    p = gemini_home() / "settings.json"
    return f"gemini-cli: {'removed hooks from' if _remove_hooks(p, dry) else 'no tracetap hooks in'} {p}"


def uninstall_codex(dry: bool = False, keep_command: bool = False) -> str:
    note = "" if keep_command else _uninstall_status_command("codex", dry)
    return _uninstall_codex(dry) + ("\n" + note if note else "")


def _uninstall_codex(dry: bool = False) -> str:
    p = codex_home() / "config.toml"
    txt = p.read_text() if p.exists() else ""
    m = re.search(r"^notify\s*=.*(?:tracetap|agenttap).*\n?", txt, flags=re.M)
    if not m:
        return f"codex: no tracetap notify in {p}"
    if dry:
        print(f"--- would remove from {p} ---\n{m.group(0).strip()}")
    else:
        p.write_text(txt[: m.start()] + txt[m.end() :])
    return f"codex: removed notify from {p}"


def uninstall_opencode(dry: bool = False, keep_command: bool = False) -> str:
    note = "" if keep_command else _uninstall_status_command("opencode", dry)
    return _uninstall_opencode(dry) + ("\n" + note if note else "")


def _uninstall_opencode(dry: bool = False) -> str:
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "opencode"
    removed = []
    for d in ("plugin", "plugins"):
        for name in ("tracetap.js", f"{LEGACY}.js"):
            if _unlink(base / d / name, dry):
                removed.append(str(base / d / name))
    return f"opencode: {'removed ' + ', '.join(removed) if removed else 'no tracetap plugin found'}"


def uninstall_pi(dry: bool = False, keep_command: bool = False) -> str:
    p = pi_extension_path()
    return f"pi: removed {p}" if _unlink(p, dry) else "pi: no tracetap extension found"


def uninstall_watcher(dry: bool = False) -> str:
    _remove_legacy_watcher(dry)
    p = watcher_unit_path()
    if not p.exists():
        return "watcher: not installed"
    if dry:
        return f"watcher: would stop and delete {p}"
    _stop_unit(p)
    p.unlink()
    return f"watcher: stopped and removed {p}"


UNINSTALLERS = {
    "claude-code": uninstall_claude_code,
    "codex": uninstall_codex,
    "cursor": uninstall_cursor,
    "gemini-cli": uninstall_gemini_cli,
    "opencode": uninstall_opencode,
    "pi": uninstall_pi,
    "watcher": uninstall_watcher,
}


def install_status_commands(dry: bool = False) -> list[str]:
    """Add the /tracetap command to every agent on this machine (no hooks). Used by `tracetap init`."""
    from .doctor import agent_rows

    out = []
    for agent, present, _where, _cmd in agent_rows():
        if present and agent in _status_commands():
            out.append(f"{agent}:" + _install_status_command(agent, dry).replace("  status command:", ""))
    return out
