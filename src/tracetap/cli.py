"""tracetap command line."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from . import __version__, adapters, config


def _cfg(args) -> config.Config:
    cfg = config.load()
    if getattr(args, "out", None):
        cfg.output_dir = args.out
    return cfg


def cmd_init(args) -> int:
    cfg = config.load()
    if args.out:
        cfg.output_dir = str(Path(args.out).expanduser().resolve())
    if args.no_redact:
        cfg.redact = False
    if args.include_raw:
        cfg.include_raw = True
    if args.max_gb is not None:
        cfg.max_output_gb = args.max_gb
    if args.out or args.no_redact or args.include_raw or args.max_gb is not None:
        p = config.save(cfg)
        cfg.out.mkdir(parents=True, exist_ok=True)
        print(f"config written to {p}\ntraces will be written to {cfg.out}")
    if not args.no_commands:
        from .install import install_status_commands

        lines = install_status_commands()
        if lines:
            print("added the /tracetap command to:\n  " + "\n  ".join(lines))
    print(
        "\nnext: choose where traces go and which agents to capture:\n"
        "  - in your coding agent: `/tracetap configure` (Codex: `/prompts:tracetap configure` in a new session)\n"
        "  - in a terminal: `tracetap configure` (interactive)\n"
        "  - as an agent without slash commands: `tracetap configure --json`, ask the user for the folder and agents, "
        "then `tracetap configure --out <folder> --only <comma-separated agents>`"
    )
    return 0


def cmd_sync(args) -> int:
    from .pipeline import sync

    cfg = _cfg(args)
    agents = [adapters.ALIASES.get(a, a) for a in args.agent] if args.agent else None
    counts = sync(cfg, agents, full=args.full, verbose=args.verbose)
    if not args.quiet:
        for a, n in counts.items():
            print(f"{a:12s} {n:6d} session(s) written")
        print(f"-> {cfg.out}")
    return 0


def cmd_ingest(args) -> int:
    from .pipeline import ingest_path

    cfg = _cfg(args)
    rows = []
    for p in args.paths:
        rows += ingest_path(adapters.ALIASES.get(args.agent, args.agent), Path(p), cfg)
    if not args.quiet:
        for r in rows:
            print(f"{r['agent']} {r['session_id']}: {r['num_steps']} steps, {r['num_turns']} turns")
    if rows:  # hooks run this detached: send the freshly written files where they sync to (never raises)
        from . import datamls, s3sync

        datamls.upload_pass(cfg)
        s3sync.upload_pass(cfg)
    return 0


def cmd_hook(args) -> int:
    from .hooks import run

    return run(args.agent, args.rest)


def cmd_install(args) -> int:
    from .install import INSTALLERS

    if "all" in args.targets:  # every selected agent (see `tracetap configure`) + the watcher
        targets = [a for a in config.load().agents if a in INSTALLERS] + ["watcher"]
    else:
        targets = [adapters.ALIASES.get(t, t) for t in args.targets]
    for t in targets:
        if t == "antigravity":
            t = "watcher"
        if t not in INSTALLERS:
            print(f"unknown target {t}; choose from: all, {', '.join(INSTALLERS)}, antigravity", file=sys.stderr)
            return 2
        print(INSTALLERS[t](dry=args.dry_run))
    return 0


def cmd_configure(args) -> int:
    from .configure import run

    return run(args)


def cmd_doctor(args) -> int:
    from .doctor import run

    return run()


def cmd_pause(args) -> int:
    cfg = config.load()
    cfg.enabled = False
    config.save(cfg)
    print("tracetap paused: hooks and the watcher now do nothing. `tracetap resume` to continue.")
    return 0


def cmd_resume(args) -> int:
    from .store import SyncState

    cfg = config.load()
    cfg.enabled = True
    config.save(cfg)
    if args.skip_paused:
        # mark every session that exists right now as already handled, so nothing from the pause is captured
        state = SyncState()
        for name in cfg.agents:
            for src in adapters.get(name).discover():
                if not state.unchanged(src.key, src.fingerprint):
                    state.mark(src.key, src.fingerprint)
        state.save()
        print("tracetap resumed. Sessions from while it was paused were skipped.")
    else:
        print("tracetap resumed. Sessions from while it was paused will be backfilled on the next sync "
              "(use `tracetap resume --skip-paused` to leave them out).")
    return 0


def cmd_uninstall(args) -> int:
    from .install import UNINSTALLERS

    targets = list(UNINSTALLERS) if "all" in args.targets else [adapters.ALIASES.get(t, t) for t in args.targets]
    for t in targets:
        if t == "antigravity":
            t = "watcher"
        if t not in UNINSTALLERS:
            print(f"unknown target {t}; choose from: all, {', '.join(UNINSTALLERS)}, antigravity", file=sys.stderr)
            return 2
        print(UNINSTALLERS[t](dry=args.dry_run))
    print("captured traces were left in place:", config.load().out)
    return 0


def _start_heartbeat(interval: int) -> None:
    """Rewrite ~/.tracetap/watcher.json every 30s so `tracetap doctor` can tell the watcher is alive
    without asking launchd/systemd (which sandboxes hide)."""
    import json
    import os
    import threading

    path = config.state_dir() / "watcher.json"
    started = time.time()

    def beat() -> None:
        while True:
            try:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"pid": os.getpid(), "started": started, "last_beat": time.time(), "interval": interval}))
                os.replace(tmp, path)
            except OSError:
                pass
            time.sleep(30)

    threading.Thread(target=beat, daemon=True, name="tracetap-heartbeat").start()


def cmd_watch(args) -> int:
    from . import datamls
    from .pipeline import sync

    cfg = _cfg(args)
    if not args.once:
        _start_heartbeat(args.interval)
    while True:
        try:
            counts = sync(cfg)
            if any(counts.values()):
                print(time.strftime("%Y-%m-%d %H:%M:%S"), counts, flush=True)
        except Exception as e:  # keep the daemon alive
            print("sync error:", e, file=sys.stderr, flush=True)
        up = datamls.upload_pass(config.load())  # never raises; backs off on its own
        if up.get("uploaded") or up.get("status") in ("error", "revoked"):
            print(time.strftime("%Y-%m-%d %H:%M:%S"), "datamls", up, flush=True)
        from . import s3sync

        up = s3sync.upload_pass(config.load())  # never raises; backs off on its own
        if up.get("uploaded") or up.get("status") in ("error", "missing_dependency"):
            print(time.strftime("%Y-%m-%d %H:%M:%S"), "s3", up, flush=True)
        if args.once:
            return 0
        time.sleep(args.interval)


def cmd_status(args) -> int:
    import pyarrow.dataset as ds

    cfg = _cfg(args)
    root = cfg.out / "sessions"
    print(f"output dir: {cfg.out}")
    size = config.output_size_bytes(cfg) if cfg.out.exists() else 0
    cap = f" / cap {cfg.max_output_gb} GB" if cfg.max_output_gb else " (no cap)"
    print(f"state:      {'PAUSED' if not cfg.enabled else 'capturing'}")
    print(f"size:       {size / 1e6:.1f} MB{cap}")
    if why := config.blocked_reason(cfg):
        print(f"NOT CAPTURING: {why}")
    from . import datamls

    print(f"datamls:    {' '.join(datamls.status_line(cfg))}")
    from . import s3sync

    print(f"s3:         {' '.join(s3sync.status_line(cfg))}")
    if not root.exists():
        print("no sessions yet")
        return 0
    files = list(root.rglob("*.parquet"))
    if not files:
        print("no sessions yet")
        return 0
    t = ds.dataset([str(f) for f in files], format="parquet").to_table(
        columns=["agent", "num_steps", "num_turns", "num_tool_calls", "started_at"]
    )
    rows = t.to_pylist()
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["agent"], []).append(r)
    print(f"{'agent':12s} {'sessions':>9s} {'turns':>8s} {'steps':>9s} {'tool calls':>11s}  latest")
    for a, rs in sorted(by.items()):
        latest = max((r["started_at"] for r in rs if r["started_at"]), default=None)
        print(
            f"{a:12s} {len(rs):9d} {sum(r['num_turns'] or 0 for r in rs):8d} {sum(r['num_steps'] or 0 for r in rs):9d} "
            f"{sum(r['num_tool_calls'] or 0 for r in rs):11d}  {latest:%Y-%m-%d %H:%M}" if latest else ""
        )
    return 0


def connect_flow(cfg: config.Config, as_json: bool = False, wait: bool = True, resume: bool = False) -> int:
    """Pair this computer with DataMLS (device code). Shared by `tracetap connect` and `tracetap configure`."""
    import json

    from . import datamls

    p = datamls.load_pending_pairing() if resume else None
    if resume and not p:
        print("no pairing is waiting: run `tracetap connect` to start one", file=sys.stderr)
        return 1
    if not p:
        try:
            p = datamls.start_pairing(cfg)
        except (datamls.ApiError, datamls.NetworkError) as e:
            print(f"couldn't start pairing with DataMLS: {e}", file=sys.stderr)
            return 1
        datamls.save_pending_pairing(p)
        url = p.get("verificationUriComplete") or p.get("verificationUri")
        if as_json:
            print(json.dumps({"userCode": p["userCode"], "url": url, "expiresIn": p.get("expiresIn")}), flush=True)
        else:
            print(
                "To send your traces to your DataMLS vault, approve this computer:\n\n"
                f"  1. Open {url}\n"
                f"  2. Check that the code matches: {p['userCode']}\n"
                "  3. Choose a bucket and approve.\n",
                flush=True,
            )
            if wait:
                try:
                    import webbrowser

                    webbrowser.open(url)
                except Exception:
                    pass
    if not wait:
        if not as_json:
            print("then run `tracetap connect --wait`")
        return 0
    if not as_json:
        print("Waiting for approval (Ctrl-C to stop)...", flush=True)
    try:
        r = datamls.poll_pairing(cfg, p)
    except KeyboardInterrupt:
        print("\nstopped; run `tracetap connect` again to pair", file=sys.stderr)
        return 130
    if as_json:
        print(json.dumps(r), flush=True)
    elif r["status"] == "connected":
        print(f'Connected as {r["account"]} → bucket "{(r.get("bucket") or {}).get("name")}".')
        if not r.get("covered"):
            print(f"Uploads start once you sign the bucket's agreement: {r.get('signUrl')}")
        else:
            print("Your traces now upload to DataMLS in the background.")
    elif r["status"] == "denied":
        print("Pairing was refused in DataMLS. Traces stay on this computer.")
    elif r["status"] == "expired":
        print("The code expired. Run `tracetap connect` to get a new one.")
    else:
        print(f"Pairing failed: {r.get('error')}")
    if r["status"] == "connected":
        if not cfg.upload_to_datamls:
            cfg.upload_to_datamls = True
            config.save(cfg)
        _spawn_upload()
        return 0
    return 1


def _spawn_upload() -> None:
    """Start the first upload now rather than at the watcher's next round."""
    import os
    import subprocess

    if os.environ.get("TRACETAP_NO_BACKFILL"):  # tests
        return
    log = open(config.state_dir() / "tracetap.log", "a")
    subprocess.Popen([sys.executable, "-m", "tracetap", "upload", "--quiet"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True)


def cmd_connect(args) -> int:
    return connect_flow(config.load(), as_json=args.json, wait=not args.no_wait, resume=args.wait)


def cmd_disconnect(args) -> int:
    from . import datamls

    creds = datamls.load_creds()
    datamls.forget_creds()
    if creds:
        print(f"Forgot the DataMLS token for {creds.get('account')}. Traces now stay on this computer.\n"
              f"To revoke the device on the DataMLS side too, remove \"{creds.get('account')}\" from your connections at "
              f"{datamls.base_url(config.load())}/app/data.")
    else:
        print("This computer isn't connected to DataMLS.")
    return 0


def cmd_tasks(args) -> int:
    from . import tasks

    p = lambda x: Path(x).expanduser() if x else None  # noqa: E731
    if args.action:
        from . import replay, taskqa

        out = p(args.out) or config.load().out
        try:
            all_tasks = tasks.for_review(out)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            print(f"Could not read exported tasks: {exc}")
            return 1
        selected = [t for t in all_tasks if not args.only or t["instance_id"] == args.only]
        if args.only and not selected:
            print(f"No task matches {args.only}")
            return 1
        run_replay = args.action == "replay" or args.replay
        run_probes = args.action == "qa" and args.probes
        run_llm = args.action == "qa" and args.llm
        if run_replay or run_probes:
            if args.timeout <= 0:
                print("--timeout must be positive")
                return 1
            if not replay.confirm(selected, args.yes):
                return 1
        if run_replay:
            for t in selected:
                replay.record(t, args.timeout, args.container, args.action == "qa")
        llm_client = None
        llm_meta = (None, None)
        if run_llm:
            from . import qa_llm

            try:
                llm_client, prov, mdl = qa_llm.resolve_client(args.provider, args.model, timeout=args.timeout)
                llm_meta = (prov, mdl)
            except qa_llm.MissingLLMConfig as exc:
                print(str(exc))
                return 1
        failed = False
        if args.action == "qa":
            from . import qa_llm, qa_probes

            runner = (replay.ContainerRunner() if args.container else replay.LocalRunner()) if run_probes else None
            for t in selected:
                llm_res = None
                if run_llm:
                    try:
                        llm_res = qa_llm.audit_llm(t, llm=llm_client, provider=llm_meta[0], model=llm_meta[1])
                    except (RuntimeError, ValueError) as exc:
                        llm_res = {"provider": llm_meta[0], "model": llm_meta[1], "spec": None, "findings": [{
                            "code": "llm_audit_error", "severity": "warn",
                            "message": "LLM semantic audit failed.", "evidence": str(exc), "source": "llm",
                        }]}
                probe_res = None
                if run_probes:
                    try:
                        probe_res = qa_probes.run_probes(
                            t, runner=runner, llm=llm_client, timeout=args.timeout, max_mutants=args.max_mutants,
                        )
                    except (RuntimeError, ValueError) as exc:
                        probe_res = {"mutants": {}, "alternative": None, "findings": [{
                            "code": "probe_error", "severity": "warn",
                            "message": "QA probe failed.", "evidence": str(exc), "source": "probe",
                        }]}
                failed |= taskqa.record(t, llm_audit=llm_res, probes=probe_res) == "fail"
        tasks.write(out, all_tasks, qa_report=args.action == "qa")
        return int(failed)
    if args.synthesize_prompt:
        from . import qa_llm

        out = p(args.out) or config.load().out
        try:
            llm_client, _, _ = qa_llm.resolve_client(args.provider, args.model)
        except qa_llm.MissingLLMConfig as exc:
            print(str(exc))
            return 1
        try:
            found = tasks.for_review(out)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            print(f"Could not read exported tasks: {exc}")
            return 1
        rewritten = 0
        for t in found:
            if not t.get("followups"):
                continue
            try:
                synth = qa_llm.synthesize_prompt(t, llm_client)
            except (RuntimeError, ValueError):
                continue
            if synth and synth != t["problem_statement"]:
                t.setdefault("original_problem_statement", t["problem_statement"])
                t["problem_statement"] = synth
                rewritten += 1
        jsonl = tasks.write(out, found)
        print(f"{len(found)} task(s) ({rewritten} prompt(s) synthesized) -> {jsonl}")
        if args.harbor:
            for t in found:
                tasks.write_harbor(t, p(args.harbor))
        return 0
    resolve = None
    if args.resolve:
        from . import replay

        resolve = replay.resolve_checks
    return tasks.run(p(args.out), p(args.harbor), args.explain, resolve)


def cmd_view(args) -> int:
    from . import viewer

    return viewer.serve(Path(args.out).expanduser() if args.out else None, args.port, open_browser=not args.no_open)


def cmd_upload(args) -> int:
    """Send changed files now, to every place sync is on (DataMLS and/or your S3 bucket)."""
    from . import datamls, s3sync

    cfg = config.load()
    ok = True
    if cfg.upload_to_datamls or not s3sync.enabled(cfg):
        r = datamls.upload_pass(cfg, force=True)
        ok &= r["status"] in ("ok", "busy")
        if not args.quiet:
            _print_datamls_upload(r)
    if s3sync.enabled(cfg):
        r = s3sync.upload_pass(cfg, force=True)
        ok &= r["status"] in ("ok", "busy")
        if not args.quiet:
            st = r["status"]
            if st == "ok":
                print(f"s3: uploaded {r['uploaded']}, failed {r['failed']}" + (f", {r['too_big']} too big" if r["too_big"] else ""))
            elif st == "missing_dependency":
                print("s3: boto3 isn't installed: run `pipx inject tracetap boto3`")
            elif st == "paused":
                print("s3: tracetap is paused (`tracetap resume`)")
            elif st == "busy":
                print("s3: another upload is running")
            else:
                print(f"s3: upload failed: {r.get('error')}")
    return 0 if ok else 1


def _print_datamls_upload(r: dict) -> None:
    st = r["status"]
    if st == "ok":
        print(f"datamls: uploaded {r['uploaded']}, already there {r['skipped']}, failed {r['failed']}"
              + (f", {r['changed_during_upload']} changing (next pass)" if r["changed_during_upload"] else ""))
    elif st == "waiting_for_agreement":
        print(f"datamls: waiting for you to sign the bucket's agreement: {r.get('signUrl')}")
    elif st == "not_connected":
        print("datamls: not connected: run `tracetap connect`")
    elif st == "disabled":
        print("nothing to upload to: traces stay on this computer (`tracetap configure --s3 ...` or `--datamls` to sync)")
    elif st == "revoked":
        print("datamls: this device was removed in DataMLS: run `tracetap connect` to pair again")
    elif st == "paused":
        print("datamls: tracetap is paused (`tracetap resume`)")
    elif st == "busy":
        print("datamls: another upload is running")
    else:
        print(f"datamls: upload failed: {r.get('error')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tracetap", description="Capture coding-agent traces as Parquet.")
    ap.add_argument("--version", action="version", version=f"tracetap {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="add the /tracetap command to your agents (then run `tracetap configure`)")
    p.add_argument("--out", help="folder where Parquet traces go (or choose it in `tracetap configure`)")
    p.add_argument("--no-redact", action="store_true", help="disable secret scrubbing")
    p.add_argument("--max-gb", type=float, help="stop writing once the folder reaches this many GB")
    p.add_argument("--include-raw", action="store_true", help="keep each original record in steps.raw")
    p.add_argument("--no-commands", action="store_true", help="don't add the /tracetap slash command to your agents")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("sync", help="ingest new/changed sessions from every agent's local store")
    p.add_argument("--agent", action="append", help="limit to an agent (repeatable)")
    p.add_argument("--full", action="store_true", help="re-ingest everything, ignoring sync state")
    p.add_argument("--out", help="override output folder")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("ingest", help="ingest specific session files")
    p.add_argument("paths", nargs="+")
    p.add_argument("--agent", required=True, help=f"one of: {', '.join(adapters.ADAPTERS)}")
    p.add_argument("--out")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("hook", help="(called by agent hooks) capture the session that just progressed")
    p.add_argument("agent")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser("install", help="wire tracetap into agents: all | claude-code | codex | cursor | gemini-cli | opencode | pi | antigravity | watcher")
    p.add_argument("targets", nargs="+")
    p.add_argument("--dry-run", action="store_true", help="print the changes without writing")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("configure", help="choose which coding agents to capture (lists the ones on this machine)")
    p.add_argument("--out", help="folder where Parquet traces go")
    p.add_argument("--only", help="comma-separated agents to capture, e.g. claude-code,cursor (everything else is unhooked)")
    p.add_argument("--enable", nargs="+", help="start capturing these agents")
    p.add_argument("--disable", nargs="+", help="stop capturing these agents")
    p.add_argument("--json", action="store_true", help="print the agent list as JSON")
    p.add_argument("--datamls", dest="datamls", action="store_true", default=None, help="also sync traces to your DataMLS vault (off by default; pair with `tracetap connect`)")
    p.add_argument("--no-datamls", dest="datamls", action="store_false", help="stop syncing to DataMLS")
    p.add_argument("--s3", metavar="S3_URL", help="also sync traces to your own S3 bucket, e.g. s3://my-bucket/traces/ "
                   "(credentials from the standard AWS chain; tracetap never stores keys)")
    p.add_argument("--s3-region", help="the bucket's region (default: from your AWS config)")
    p.add_argument("--s3-endpoint-url", help="S3-compatible store: R2, MinIO, GCS (https://...)")
    p.add_argument("--s3-profile", help="AWS profile to use (default: the standard chain)")
    p.add_argument("--s3-kms-key", help="encrypt with SSE-KMS using this key (default: SSE-S3)")
    p.add_argument("--no-s3", action="store_true", help="stop syncing to S3")
    p.set_defaults(fn=cmd_configure)

    p = sub.add_parser("connect", help="pair this computer with your DataMLS vault (device code)")
    p.add_argument("--json", action="store_true", help="print the code and link as a JSON line (for coding agents)")
    p.add_argument("--no-wait", action="store_true", help="print the code and exit; finish with `tracetap connect --wait`")
    p.add_argument("--wait", action="store_true", help="wait for the pairing started with --no-wait")
    p.set_defaults(fn=cmd_connect)

    p = sub.add_parser("disconnect", help="stop sending traces to DataMLS and forget this computer's token")
    p.set_defaults(fn=cmd_disconnect)

    p = sub.add_parser("upload", help="send changed traces to DataMLS now (the watcher does this on its own)")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("doctor", help="check that capture is on: hooks per agent, watcher, last capture times")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("pause", help="temporarily stop capturing (hooks stay installed but do nothing)")
    p.set_defaults(fn=cmd_pause)

    p = sub.add_parser("resume", help="resume capturing after `tracetap pause`")
    p.add_argument("--skip-paused", action="store_true", help="don't backfill sessions that happened while paused")
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("uninstall", help="stop capturing: remove hooks/plugins/watcher (all | claude-code | codex | ...)")
    p.add_argument("targets", nargs="+")
    p.add_argument("--dry-run", action="store_true", help="print the changes without writing")
    p.set_defaults(fn=cmd_uninstall)

    p = sub.add_parser("watch", help="poll all agents and sync periodically (for agents without hooks)")
    p.add_argument("--interval", type=int, default=120)
    p.add_argument("--once", action="store_true")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("tasks", help="turn sessions into RL tasks (fail→pass checks from your tool runs)")
    p.add_argument("--out", help="traces folder (default: from the config)")
    p.add_argument("--harbor", help="also write Harbor / Terminal-Bench task folders here")
    p.add_argument("--explain", action="store_true", help="say why each other session doesn't qualify")
    p.add_argument("--resolve", action="store_true",
                   help="when a session chained or piped its checks (hiding which one failed), run each check in a "
                        "fresh clone, on the start state and on the final diff, to find out. Runs the session's commands.")
    p.add_argument("--synthesize-prompt", action="store_true", help="use an LLM to fold multi-turn followups into problem_statement")
    p.add_argument("--provider", choices=["anthropic", "openai", "gemini"], help="LLM provider for --synthesize-prompt")
    p.add_argument("--model", help="LLM model override for --synthesize-prompt")
    actions = p.add_subparsers(dest="action")
    for action in ("replay", "qa"):
        a = actions.add_parser(action, help="run paired controls" if action == "replay" else "audit task quality")
        a.add_argument("--out", default=argparse.SUPPRESS, help="traces folder")
        a.add_argument("--only", metavar="INSTANCE_ID")
        a.add_argument("--yes", action="store_true", help="run the listed commands without prompting")
        a.add_argument("--timeout", type=int, default=1800, help="seconds per command")
        a.add_argument("--container", action="store_true", help="use Docker or Podman for replay")
        if action == "qa":
            a.add_argument("--replay", action="store_true", help="run controls and repeat solved target checks")
            a.add_argument("--llm", action="store_true", help="run blind-first LLM semantic audit (too-narrow / too-wide tests)")
            a.add_argument("--provider", default=argparse.SUPPRESS, choices=["anthropic", "openai", "gemini"],
                           help="LLM provider for --llm (default: auto-detect)")
            a.add_argument("--model", default=argparse.SUPPRESS, help="LLM model override for --llm")
            a.add_argument("--probes", action="store_true", help="run execution-verified mutation probes (and alt-solution probe with --llm)")
            a.add_argument("--max-mutants", type=int, default=5, help="max mutation probes per task (default: 5)")
    p.set_defaults(fn=cmd_tasks)

    p = sub.add_parser("view", help="browse your traces in a local web page (only on this computer)")
    p.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free one)")
    p.add_argument("--no-open", action="store_true", help="print the link instead of opening the browser")
    p.add_argument("--out", help="traces folder (default: from the config)")
    p.set_defaults(fn=cmd_view)

    p = sub.add_parser("status", help="summarize what has been captured")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_status)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="tracetap: %(message)s")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
