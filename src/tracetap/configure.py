"""`tracetap configure`: choose which coding agents to capture.

    tracetap configure                    # list agents found on this machine (interactive toggle in a terminal)
    tracetap configure --json             # same list, machine-readable (for coding agents)
    tracetap configure --only claude-code,cursor
    tracetap configure --enable codex --disable gemini-cli
    tracetap configure --s3 s3://bucket/prefix/  # also sync traces to your own S3 bucket (off by default)
    tracetap configure --datamls          # also sync traces to your DataMLS vault (off by default)
    tracetap configure --no-datamls       # keep traces on this computer only (the default)

Applying a selection updates the config, installs hooks for the selected agents, removes them from the rest,
and keeps the background watcher running while anything is selected. Traces stay on this computer unless the
user opts in: interactive setup ends with an optional step that pairs it with their DataMLS vault (`tracetap connect`).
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
    "pi": "Pi",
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


def s3_info() -> dict:
    from . import s3sync

    return s3sync.summary(config.load())


def set_s3(url: str | None, region: str | None = None, endpoint_url: str | None = None, profile: str | None = None,
           kms_key: str | None = None, verify: bool = True) -> tuple[int, str]:
    """Turn S3 sync on (url) or off (None), check that tracetap can write there, and save. (rc, message)."""
    from . import s3sync

    cfg = config.load()
    if not url:
        cfg.s3_url = ""
        config.save(cfg)
        return 0, "S3 sync off"
    try:
        s3sync.parse_url(url)
    except s3sync.S3ConfigError as e:
        return 2, f"S3: {e}"
    if endpoint_url and not endpoint_url.startswith("https://"):
        return 2, "S3: the endpoint URL must be https://"
    cfg.s3_url = url
    cfg.s3_region = region if region is not None else cfg.s3_region
    cfg.s3_endpoint_url = endpoint_url if endpoint_url is not None else cfg.s3_endpoint_url
    cfg.s3_profile = profile if profile is not None else cfg.s3_profile
    cfg.s3_kms_key_id = kms_key if kms_key is not None else cfg.s3_kms_key_id
    if verify:
        ok, msg = s3sync.check(cfg)
        if not ok:
            return 1, f"S3 sync NOT turned on: tracetap couldn't write to {url} ({msg})"
    config.save(cfg)
    return 0, f"S3 sync on: {url} ({'SSE-KMS' if cfg.s3_kms_key_id else 'SSE-S3'})"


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
    return _ask_sync()


def _ask_sync() -> int:
    """Optional last step: where traces go besides this computer. Default: nowhere (they stay local)."""
    from . import datamls, s3sync
    from .cli import connect_flow

    cfg = config.load()
    print("\nOptional: also sync traces somewhere for storage?\n"
          "  1. No, keep them only on this computer (default)\n"
          "  2. My own S3 bucket (or R2 / MinIO / GCS)\n"
          "  3. My DataMLS vault (datamls.ai), where I can also choose to monetize them")
    current = [n for n, on in (("S3", s3sync.enabled(cfg)), ("DataMLS", cfg.upload_to_datamls)) if on]
    if current:
        print(f"  (now: {' and '.join(current)}; Enter keeps that)")
    ans = input("Choose 1, 2 or 3 [1]: ").strip()
    if not ans:
        return 0 if current else (print(set_datamls(False)) or 0)
    if ans == "1":
        print(set_s3(None)[1])
        print(set_datamls(False))
        return 0
    if ans == "2":
        url = input("Bucket and prefix (s3://my-bucket/traces/): ").strip()
        region = input("Region (Enter = from your AWS config): ").strip() or None
        profile = input("AWS profile (Enter = the default credential chain): ").strip() or None
        endpoint = input("S3-compatible endpoint URL (Enter for AWS S3): ").strip() or None
        rc, msg = set_s3(url, region, endpoint, profile)
        print(msg)
        if rc == 0:
            print("tracetap never stores AWS keys. Give it a write-only policy (s3:PutObject on the prefix): see the README.")
        return rc
    if ans == "3":
        if datamls.load_creds() and not datamls.load_creds().get("revoked"):
            print(set_datamls(True))
            return 0
        print()
        connect_flow(cfg)
        return 0
    print("not a choice: nothing changed (run `tracetap configure` again)")
    return 0


def run(args) -> int:
    s3_flags = getattr(args, "s3", None) or getattr(args, "no_s3", False)
    if s3_flags:
        rc, msg = set_s3(None) if args.no_s3 else set_s3(args.s3, args.s3_region, args.s3_endpoint_url, args.s3_profile, args.s3_kms_key)
        print(msg)
        if rc:
            return rc
        if getattr(args, "out", None) is None and args.only is None and not (args.enable or args.disable) and not args.json \
                and getattr(args, "datamls", None) is None:
            return 0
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
        print(json.dumps({**folder_info(), "agents": listing(), "datamls": datamls_info(), "s3": s3_info()}, indent=2))
        return 0
    if sys.stdin.isatty() and sys.stdout.isatty():
        return interactive()
    info = folder_info()
    print(f"Traces folder: {info['output_dir']}{'' if info['output_dir_chosen'] else '  (default, not chosen yet)'}\n")
    print("Coding agents (selected = captured):\n")
    _print_table(listing())
    from . import datamls

    from . import s3sync

    print(f"\nSync:  S3 {' '.join(s3sync.status_line(config.load()))}")
    print(f"       DataMLS {' '.join(datamls.status_line(config.load()))}")
    print("\nChange with: tracetap configure --out <folder> --only claude-code,cursor   (or --enable X / --disable Y, "
          "--s3 s3://bucket/prefix or --datamls to also sync)")
    return 0
