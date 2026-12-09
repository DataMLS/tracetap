"""`tracetap configure`: choose which coding agents to capture.

    tracetap configure                    # list agents found on this machine (interactive toggle in a terminal)
    tracetap configure --json             # same list, machine-readable (for coding agents)
    tracetap configure --only claude-code,cursor
    tracetap configure --enable codex --disable gemini-cli
    tracetap configure --no-datamls       # keep traces on this computer (sending to DataMLS is the default)

Applying a selection updates the config, installs hooks for the selected agents, removes them from the rest,
and keeps the background watcher running while anything is selected. Interactive setup then pairs this computer
with the user's DataMLS vault (`tracetap connect`) unless they say no.
"""

from __future__ import annotations

import json
import sys

from . import config
from .config import ALL_AGENTS

LABELS = {
    "claude-code": "Claude Code",
    "codex": "Codex CLI",
    "cursor": "Cursor",
    "gemini-cli": "Gemini CLI",
    "opencode": "OpenCode",
    "antigravity": "Antigravity",
}


def listing() -> list[dict]:
    from .doctor import agent_rows

    cfg = config.load()
    out = []
    for agent, present, _where, cmd in agent_rows():
        out.append(
            {
                "agent": agent,
                "name": LABELS.get(agent, agent),
                "installed_on_machine": present,
                "selected": agent in cfg.agents,
                "hooked": bool(cmd) and agent != "antigravity",
            }
        )
    return out


def datamls_info() -> dict:
    from . import datamls

    s = datamls.summary(config.load())
    return {"enabled": s["enabled"], "connected": s["connected"], "account": s["account"], "bucket": s["bucket"], "url": s["url"],
            "waiting_for_agreement": s["state"] == "waiting_for_agreement", "sign_url": s["signUrl"]}


def set_datamls(on: bool) -> str:
    cfg = config.load()
    cfg.upload_to_datamls = on
    config.save(cfg)
    if not on:
        return "DataMLS uploads off: traces stay on this computer"
    from . import datamls

    if datamls.load_creds():
        return "DataMLS uploads on"
    return "DataMLS uploads on: pair this computer with `tracetap connect`"


def folder_info() -> dict:
    cfg = config.load()
    chosen = config.config_path().exists()
    return {"output_dir": str(cfg.out), "output_dir_chosen": chosen, "default_output_dir": str(config.Config().out)}


def set_folder(path: str) -> str:
    from pathlib import Path

    cfg = config.load()
    cfg.output_dir = str(Path(path).expanduser().resolve())
    config.save(cfg)
    cfg.out.mkdir(parents=True, exist_ok=True)
    return f"traces will be saved in {cfg.out}"


def apply(selected: list[str], quiet: bool = False, backfill: bool = True) -> int:
    from . import install

    unknown = [a for a in selected if a not in ALL_AGENTS]
    if unknown:
        print(f"unknown agent(s): {', '.join(unknown)}. choose from: {', '.join(ALL_AGENTS)}", file=sys.stderr)
        return 2
    cfg = config.load()
    cfg.disabled_agents = [a for a in ALL_AGENTS if a not in selected]
    cfg.agents = [a for a in ALL_AGENTS if a in selected]
    config.save(cfg)
    present = {r["agent"]: r["installed_on_machine"] for r in listing()}
    lines = []
    for a in ALL_AGENTS:
        if a == "antigravity":
            continue  # watcher-only
        if a in selected and present.get(a):
            lines.append(install.INSTALLERS[a]())
        elif a not in selected:
            msg = install.UNINSTALLERS[a](keep_command=True)
            if "removed" in msg:
                lines.append(msg)
    if selected:
        lines.append(install.install_watcher())
    else:
        lines.append(install.uninstall_watcher())
    if selected and backfill:
        _spawn_backfill()
        lines.append("backfilling existing sessions in the background (check progress with `tracetap doctor`)")
    if not quiet:
        print("\n".join(lines))
        print(f"\ncapturing: {', '.join(LABELS[a] for a in selected) or 'nothing'}")
    return 0


def _spawn_backfill() -> None:
    import os
    import subprocess

    if os.environ.get("TRACETAP_NO_BACKFILL"):  # tests
        return
    log = open(config.state_dir() / "tracetap.log", "a")
    subprocess.Popen(
        [sys.executable, "-m", "tracetap", "sync", "--quiet"],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
    )


def _print_table(rows: list[dict]) -> None:
    for i, r in enumerate(rows, 1):
        box = "[x]" if r["selected"] else "[ ]"
        note = "" if r["installed_on_machine"] else "  (not installed on this machine)"
        print(f"  {i}. {box} {r['name']}{note}")


def interactive() -> int:
    info = folder_info()
    shown = info["output_dir"]
    ans = input(f"Where should traces be saved? [{shown}]: ").strip()
    print(set_folder(ans or shown))
    rows = listing()
    while True:
        print("\nWhich coding agents should tracetap capture?\n")
        _print_table(rows)
        ans = input("\nType numbers to toggle (e.g. 2 4), 'a' = all installed, Enter = save: ").strip().lower()
        if not ans:
            break
        if ans == "a":
            for r in rows:
                r["selected"] = r["installed_on_machine"]
            continue
        for tok in ans.replace(",", " ").split():
            if tok.isdigit() and 1 <= int(tok) <= len(rows):
                r = rows[int(tok) - 1]
                r["selected"] = not r["selected"]
    rc = apply([r["agent"] for r in rows if r["selected"]])
    if rc:
        return rc
    return _ask_datamls()


def _ask_datamls() -> int:
    """Sending traces to DataMLS is the default: ask once, then pair (or turn it off)."""
    from . import datamls
    from .cli import connect_flow

    cfg = config.load()
    if datamls.load_creds() and not datamls.load_creds().get("revoked"):
        print(set_datamls(True))
        return 0
    ans = input("\nSend traces to your DataMLS vault? They upload only after you approve this computer and sign the "
                "bucket's agreement. [Y/n]: ").strip().lower()
    if ans in ("n", "no"):
        print(set_datamls(False))
        return 0
    print()
    connect_flow(cfg)
    return 0


def run(args) -> int:
    if getattr(args, "datamls", None) is not None:
        print(set_datamls(args.datamls))
        if getattr(args, "out", None) is None and args.only is None and not (args.enable or args.disable) and not args.json:
            return 0
    if getattr(args, "out", None):
        print(set_folder(args.out))
        if args.only is None and not (args.enable or args.disable):
            return 0
    if args.only is not None:
        return apply([a.strip() for a in args.only.split(",") if a.strip()])
    if args.enable or args.disable:
        current = set(config.load().agents)
        current |= set(args.enable or [])
        current -= set(args.disable or [])
        return apply([a for a in ALL_AGENTS if a in current])
    if args.json:
        print(json.dumps({**folder_info(), "agents": listing(), "datamls": datamls_info()}, indent=2))
        return 0
    if sys.stdin.isatty() and sys.stdout.isatty():
        return interactive()
    info = folder_info()
    print(f"Traces folder: {info['output_dir']}{'' if info['output_dir_chosen'] else '  (default, not chosen yet)'}\n")
    print("Coding agents (selected = captured):\n")
    _print_table(listing())
    from . import datamls

    print(f"\nDataMLS: {' '.join(datamls.status_line(config.load()))}")
    print("\nChange with: tracetap configure --out <folder> --only claude-code,cursor   (or --enable X / --disable Y, "
          "--no-datamls to keep traces local)")
    return 0
