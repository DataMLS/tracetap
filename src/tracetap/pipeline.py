"""Discover -> parse -> write, incrementally."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from . import adapters
from .config import Config, blocked_reason
from .store import SyncState, write_session

log = logging.getLogger("tracetap")


def ingest_path(agent: str, path: Path, cfg: Config, force: bool = False) -> list[dict]:
    if not force and (why := blocked_reason(cfg)):
        log.warning("not capturing: %s", why)
        return []
    ad = adapters.get(agent)
    parsed = ad.parse(path, agent=agent) if ad.name == "generic" else ad.parse(path)
    rows = []
    for p in parsed:
        rows.append(write_session(p.meta, p.steps, cfg))
    return rows


def sync(cfg: Config, agents: list[str] | None = None, full: bool = False, verbose: bool = False) -> dict[str, int]:
    if why := blocked_reason(cfg):
        log.warning("not capturing: %s", why)
        return {}
    state = SyncState()
    counts: dict[str, int] = {}
    for name in agents or cfg.agents:
        ad = adapters.get(name)
        n = 0
        try:
            sources = list(ad.discover())
        except OSError as e:
            log.warning("%s: discovery failed: %s", name, e)
            continue
        for src in sources:
            if not full and state.unchanged(src.key, src.fingerprint):
                continue
            try:
                for p in ad.parse(src.path):
                    write_session(p.meta, p.steps, cfg)
                    n += 1
                state.mark(src.key, src.fingerprint)
            except Exception as e:  # one broken file must not stop the sync
                log.warning("%s: failed on %s: %s", name, src.path, e)
                if verbose:
                    import traceback

                    traceback.print_exc(file=sys.stderr)
            if n and n % 50 == 0:
                state.save()
        counts[ad.name] = n
        state.save()
    return counts
