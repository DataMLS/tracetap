"""Version-control provenance: the join keys between a session and the commits / changelists it produced.

Everything here is computed at ingest time from the repo itself, so it also works for sessions picked up
by the watcher or the backfill (no live hook needed):

* **repo identity** - a normalized remote (``github.com/owner/repo``) plus the repo's root commit, which
  survives renames, org transfers and missing remotes.
* **revision at start / end** - read from git's reflog (HEAD's history with timestamps) at the session's
  start and end times. A live ``SessionStart`` hook, when there is one, records the exact start state.
* **session commits** - every commit HEAD moved to during the session (commit, amend, merge, cherry-pick,
  revert, rebase), each assigned to the turn it happened in.

Git and Perforce are supported. Each backend returns the same shape (see ``provenance``).

Limits: the reflog is local and expires (git's default is 90 days), so very old backfilled sessions may
get identity but no commits. Two sessions running in the same worktree at the same time both claim the
commits made in their overlapping window.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

# Commits made this long after a session's last event still count as the session's (the user often
# commits right after the agent finishes).
COMMIT_GRACE_S = 120
_CLOCK_SKEW_S = 2
_IDENTITY_TTL_S = 300


def _run(cmd: list[str], cwd: str, timeout: float = 10) -> str | None:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git(cwd: str, *args: str, timeout: float = 10) -> str | None:
    return _run(["git", "-C", cwd, *args], cwd, timeout)


# --- remote normalization ----------------------------------------------------------------------
_SCP = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.+)$")  # git@github.com:owner/repo.git


def normalize_remote(url: str | None) -> str | None:
    """``git@github.com:Owner/Repo.git`` / ``https://tok@github.com/owner/repo`` -> ``github.com/owner/repo``.

    Lower-cased (GitHub/GitLab paths are case-insensitive) and stripped of credentials, ports for
    ssh, ``.git`` and trailing slashes, so the same repo always gets the same key.
    """
    if not url:
        return None
    u = url.strip()
    if "://" in u:
        scheme, rest = u.split("://", 1)
        if scheme == "file":
            return None
        rest = rest.split("@", 1)[-1]  # drop user:token@
        host, _, path = rest.partition("/")
        if scheme.startswith("ssh") or scheme == "git":
            host = host.split(":", 1)[0]
    elif m := _SCP.match(u):
        host, path = m.group(1), m.group(2)
    else:
        return None  # a local path remote
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{host}/{path}".lower() if host and path else None


# --- shared result shape -----------------------------------------------------------------------
@dataclass
class Change:
    revision: str  # git SHA or Perforce changelist number
    timestamp: dt.datetime
    action: str  # commit | commit (amend) | merge | cherry-pick | revert | rebase (pick) | submit ...
    subject: str | None


def _to_dt(sec: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc)


def provenance(cwd: str | None, started_at: dt.datetime | None, ended_at: dt.datetime | None,
               turn_starts: list[tuple[int, dt.datetime | None]]) -> dict | None:
    """Session + per-turn provenance for whatever VCS ``cwd`` is in, or None when it isn't in one.

    Returns ``{"session": {...session columns...}, "turns": {turn_index: {...turn columns...}}}``.
    ``turn_starts`` is ``[(turn_index, started_at), ...]`` in order.
    """
    if not cwd or not os.path.isdir(cwd):
        return None
    for backend in (_Git, _Perforce):
        ident = backend.identity(cwd)
        if ident is not None:
            return backend.provenance(cwd, ident, started_at, ended_at, turn_starts)
    return None


def _assign(changes: list[Change], started_at, ended_at, turn_starts, rev_at) -> tuple[list[dict], dict]:
    """Keep the changes inside the session window and hand each to the turn it happened in."""
    if not started_at:
        return [], {}
    lo = started_at - dt.timedelta(seconds=_CLOCK_SKEW_S)
    hi = (ended_at or started_at) + dt.timedelta(seconds=COMMIT_GRACE_S)
    inside = sorted((c for c in changes if lo <= c.timestamp <= hi), key=lambda c: c.timestamp)
    starts = [(ti, ts) for ti, ts in turn_starts if ts is not None]
    turns: dict[int, dict] = {}
    for i, (ti, ts) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else hi
        turns[ti] = {"commits": [], "vcs_revision_end": rev_at(end) if rev_at else None, "_lo": ts, "_hi": end}
    out, seen = [], set()
    for c in inside:
        if c.revision in seen:
            continue
        seen.add(c.revision)
        owner = None
        for ti, t in turns.items():
            if t["_lo"] - dt.timedelta(seconds=_CLOCK_SKEW_S) <= c.timestamp < t["_hi"]:
                owner = ti
        if owner is None and starts:  # before the first recorded prompt
            owner = starts[0][0]
        if owner is not None:
            turns[owner]["commits"].append(c.revision)
        out.append({"revision": c.revision, "timestamp": c.timestamp, "action": c.action, "subject": c.subject, "turn_index": owner})
    for t in turns.values():
        t.pop("_lo"), t.pop("_hi")
    return out, turns


# --- git -----------------------------------------------------------------------------------------
_COMMIT_ACTIONS = ("commit", "cherry-pick", "revert", "rebase (pick)", "rebase (squash)", "rebase (fixup)",
                   "rebase (reword)", "rebase (continue)", "rebase (edit)", "rebase -i (pick)", "rebase -i (squash)",
                   "rebase -i (fixup)", "rebase -i (reword)", "rebase -i (continue)")
_REFLOG_SEL = re.compile(r"@\{(\d+)")
_identity_cache: dict[str, tuple[float, dict | None]] = {}
_reflog_cache: dict[str, tuple[tuple, list[tuple[float, str, str]]]] = {}


class _Git:
    @staticmethod
    def identity(cwd: str) -> dict | None:
        hit = _identity_cache.get(cwd)
        if hit and time.monotonic() - hit[0] < _IDENTITY_TTL_S:
            return hit[1]
        top = (_git(cwd, "rev-parse", "--show-toplevel") or "").strip()
        ident = None
        if top:
            remotes = (_git(cwd, "remote") or "").split()
            remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
            url = (_git(cwd, "config", "--get", f"remote.{remote}.url") or "").strip() if remote else ""
            roots = sorted((_git(cwd, "rev-list", "--max-parents=0", "HEAD") or "").split())
            ident = {"vcs": "git", "repo_id": normalize_remote(url), "repo_root_commit": roots[0] if roots else None,
                     "repo_root": top}
        _identity_cache[cwd] = (time.monotonic(), ident)
        return ident

    @staticmethod
    def reflog(cwd: str) -> list[tuple[float, str, str]]:
        """HEAD's reflog as [(unix_ts, sha, message)], newest first. Cached until the reflog file changes."""
        logp = (_git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD") or "").strip()
        try:
            st = os.stat(logp)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return []
        hit = _reflog_cache.get(logp)
        if hit and hit[0] == key:
            return hit[1]
        out = _git(cwd, "log", "-g", "--date=unix", "--format=%gd%x09%H%x09%gs", "-n", "50000", "HEAD", timeout=30) or ""
        entries = []
        for line in out.splitlines():
            sel, _, rest = line.partition("\t")
            sha, _, msg = rest.partition("\t")
            m = _REFLOG_SEL.search(sel)
            if m and sha:
                entries.append((float(m.group(1)), sha, msg))
        _reflog_cache[logp] = (key, entries)
        return entries

    @classmethod
    def provenance(cls, cwd, ident, started_at, ended_at, turn_starts) -> dict:
        entries = cls.reflog(cwd)

        def rev_at(when: dt.datetime | None) -> str | None:
            if when is None:
                return None
            t = when.timestamp()
            return next((sha for ts, sha, _ in entries if ts <= t), None)

        rev_start = rev_at(started_at)
        start_ts = started_at.timestamp() if started_at is not None else None
        changes = []
        for ts, sha, msg in entries:
            action, _, subject = msg.partition(": ")
            is_merge = action.startswith("merge ") and "Merge made" in subject
            if action.startswith(_COMMIT_ACTIONS) or is_merge:
                if rev_start and start_ts is not None and sha == rev_start and ts <= start_ts:
                    continue
                changes.append(Change(sha, _to_dt(ts), "merge" if is_merge else action, subject or None))
        commits, turns = _assign(changes, started_at, ended_at, turn_starts, rev_at)
        end = (ended_at + dt.timedelta(seconds=COMMIT_GRACE_S)) if ended_at else None
        session = {**ident, "vcs_revision_start": rev_start, "vcs_revision_end": rev_at(end), "session_commits": commits}
        return {"session": session, "turns": turns}


# --- perforce --------------------------------------------------------------------------------------
class _Perforce:
    """Perforce (common for chip design). Only tried when p4 is installed and the workspace looks configured,
    so a machine without Perforce never pays for a network call."""

    @staticmethod
    def _configured(cwd: str) -> bool:
        if not shutil.which("p4"):
            return False
        if os.environ.get("P4CLIENT"):
            return True
        name = os.environ.get("P4CONFIG")
        if not name:
            return False
        p = Path(cwd).resolve()
        return any((d / name).is_file() for d in (p, *p.parents))

    @staticmethod
    def _p4(cwd: str, *args: str) -> str | None:
        return _run(["p4", "-ztag", *args], cwd, timeout=8)

    @staticmethod
    def _tags(out: str | None) -> list[dict]:
        """Parse ``p4 -ztag`` output (``... key value`` lines, records separated by blank lines)."""
        recs, cur = [], {}
        for line in (out or "").splitlines():
            if not line.strip():
                if cur:
                    recs.append(cur)
                cur = {}
                continue
            if line.startswith("... "):
                k, _, v = line[4:].partition(" ")
                cur[k] = v
        if cur:
            recs.append(cur)
        return recs

    @classmethod
    def identity(cls, cwd: str) -> dict | None:
        hit = _identity_cache.get("p4:" + cwd)
        if hit and time.monotonic() - hit[0] < _IDENTITY_TTL_S:
            return hit[1]
        ident = None
        if cls._configured(cwd):
            info = (cls._tags(cls._p4(cwd, "info")) or [{}])[0]
            client, root = info.get("clientName"), info.get("clientRoot")
            if client and client != "*unknown*" and root and Path(cwd).resolve().is_relative_to(Path(root).resolve()):
                where = (cls._tags(cls._p4(cwd, "where", os.path.join(cwd, "..."))) or [{}])[0]
                depot = info.get("clientStream") or (where.get("depotFile") or "").removesuffix("/...") or None
                server = (info.get("serverAddress") or "").removeprefix("ssl:").lower()
                ident = {"vcs": "perforce", "repo_id": f"p4://{server}{depot}" if server and depot else None,
                         "repo_root_commit": None, "repo_root": root, "_client": client}
        _identity_cache["p4:" + cwd] = (time.monotonic(), ident)
        return ident

    @classmethod
    def provenance(cls, cwd, ident, started_at, ended_at, turn_starts) -> dict:
        client = ident["_client"]
        public_ident = {k: v for k, v in ident.items() if k != "_client"}
        have = cls._tags(cls._p4(cwd, "changes", "-m1", "-s", "submitted", os.path.join(cwd, "...#have")))
        changes = []
        for r in cls._tags(cls._p4(cwd, "changes", "-s", "submitted", "-c", client, "-m", "500")):
            if r.get("change") and (r.get("time") or "").isdigit():
                desc = (r.get("desc") or "").strip().splitlines()
                changes.append(Change(r["change"], _to_dt(int(r["time"])), "submit", desc[0] if desc else None))
        commits, turns = _assign(changes, started_at, ended_at, turn_starts, None)
        # Perforce has no per-workspace history of what was synced when, so only the current #have is known:
        # it is the start revision only if nothing was submitted during the session.
        start = have[0].get("change") if have else None
        end = commits[-1]["revision"] if commits else start
        for t in turns.values():
            t["vcs_revision_end"] = t["commits"][-1] if t["commits"] else None
        session = {**public_ident, "vcs_revision_start": None if commits else start, "vcs_revision_end": end, "session_commits": commits}
        return {"session": session, "turns": turns}
