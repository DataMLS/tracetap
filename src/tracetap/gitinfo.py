"""Working-tree snapshots taken by live hooks.

* ``start`` - at ``SessionStart``: HEAD plus any uncommitted changes, i.e. the exact state the agent began from.
* ``end``   - at every turn end / ``SessionEnd``: the session's end result (last one wins).

Commit-level provenance (which commits a session made) lives in ``vcs.py`` and needs no hook.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess

_CREDS = re.compile(r"(://)[^/@\s]+@")


def strip_credentials(url: str | None) -> str | None:
    """``https://user:token@host/x`` -> ``https://host/x`` (tokens embedded in remotes must not reach the traces)."""
    return _CREDS.sub(r"\1", url) if url else url


def _git(cwd: str, *args: str, timeout: float = 10) -> str | None:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def snapshot(cwd: str | None, max_diff_chars: int = 500_000, phase: str = "end") -> dict | None:
    if not cwd or _git(cwd, "rev-parse", "--is-inside-work-tree") is None:
        return None
    head = (_git(cwd, "rev-parse", "HEAD") or "").strip() or None
    status = _git(cwd, "status", "--porcelain") or ""
    stat = _git(cwd, "diff", "HEAD", "--stat") or ""
    diff = _git(cwd, "diff", "HEAD", timeout=20) or ""
    if max_diff_chars and len(diff) > max_diff_chars:
        diff = diff[:max_diff_chars] + f"\n... [truncated {len(diff) - max_diff_chars} chars]"
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    snap = {
        f"{phase}_git_head": head,
        f"{phase}_git_dirty_files": len([line for line in status.splitlines() if line.strip()]),
        f"{phase}_git_diff_stat": stat or None,
        f"{phase}_git_diff": diff or None,
    }
    if phase == "start":
        snap["start_captured_at"] = now
    else:
        snap["outcome_captured_at"] = now
        snap["git_repo_url"] = strip_credentials((_git(cwd, "config", "--get", "remote.origin.url") or "").strip() or None)
        snap["git_branch"] = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
    return snap
