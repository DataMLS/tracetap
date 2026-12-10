"""Working-tree snapshots taken by live hooks.

* ``start`` - at ``SessionStart``: HEAD plus any uncommitted changes, i.e. the exact state the agent began from.
* ``end``   - at every turn end / ``SessionEnd``: the session's end result (last one wins).

Commit-level provenance (which commits a session made) lives in ``vcs.py`` and needs no hook.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import stat
import subprocess
import tempfile

_CREDS = re.compile(r"(://)[^/@\s]+@")
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-color")
_MAX_UNTRACKED_FILES = 50
_MAX_UNTRACKED_BYTES = 256 * 1024
_BINARY_SNIFF_BYTES = 4096


def strip_credentials(url: str | None) -> str | None:
    """``https://user:token@host/x`` -> ``https://host/x`` (tokens embedded in remotes must not reach the traces)."""
    return _CREDS.sub(r"\1", url) if url else url


def _git(cwd: str, *args: str, timeout: float = 10, env: dict[str, str] | None = None) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL,
        )
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def is_ancestor(repo_root: str, base: str, head: str) -> bool | None:
    """Return True if ``base`` is an ancestor of ``head``, False if not, or None on error."""
    if not repo_root or not base or not head:
        return None
    try:
        r = subprocess.run(
            ["git", "-C", repo_root, "merge-base", "--is-ancestor", base, head],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    return None


def _untracked_text_files(top: str) -> list[str]:
    raw = _git(top, "ls-files", "--others", "--exclude-standard", "-z")
    if not raw:
        return []
    out: list[str] = []
    for rel in raw.split("\0"):
        if not rel:
            continue
        if len(out) >= _MAX_UNTRACKED_FILES:
            break
        full = os.path.join(top, rel)
        try:
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_UNTRACKED_BYTES:
                continue
            with open(full, "rb") as f:
                if b"\x00" in f.read(_BINARY_SNIFF_BYTES):
                    continue
        except OSError:
            continue
        out.append(rel)
    return out


def snapshot(cwd: str | None, max_diff_chars: int = 500_000, phase: str = "end") -> dict | None:
    if not cwd or _git(cwd, "rev-parse", "--is-inside-work-tree") is None:
        return None
    top = (_git(cwd, "rev-parse", "--show-toplevel") or "").strip() or cwd
    head = (_git(top, "rev-parse", "HEAD") or "").strip() or None
    diff_base = head or _EMPTY_TREE
    status = _git(top, "status", "--porcelain") or ""

    untracked = _untracked_text_files(top)
    tmp_dir: str | None = None
    try:
        diff_env: dict[str, str] | None = None
        if untracked:
            tmp_dir = tempfile.mkdtemp(prefix="tracetap-idx-")
            tmp_index = os.path.join(tmp_dir, "index")
            real_index = (_git(top, "rev-parse", "--path-format=absolute", "--git-path", "index") or "").strip()
            if real_index and os.path.isfile(real_index):
                try:
                    shutil.copyfile(real_index, tmp_index)
                except OSError:
                    pass
            diff_env = {**os.environ, "GIT_INDEX_FILE": tmp_index}
            literal_paths = [f":(literal){p}" for p in untracked]
            _git(top, "add", "-N", "--", *literal_paths, env=diff_env)

        diff_stat = _git(top, "diff", diff_base, "--stat", *_DIFF_FLAGS, env=diff_env) or ""
        diff = _git(top, "diff", diff_base, *_DIFF_FLAGS, timeout=20, env=diff_env) or ""
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if max_diff_chars and len(diff) > max_diff_chars:
        diff = diff[:max_diff_chars] + f"\n... [truncated {len(diff) - max_diff_chars} chars]"
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    snap = {
        f"{phase}_git_head": head,
        f"{phase}_git_dirty_files": len([line for line in status.splitlines() if line.strip()]),
        f"{phase}_git_diff_stat": diff_stat or None,
        f"{phase}_git_diff": diff or None,
    }
    if phase == "start":
        snap["start_captured_at"] = now
    else:
        snap["outcome_captured_at"] = now
        remotes = (_git(top, "remote") or "").split()
        remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
        url = (_git(top, "config", "--get", f"remote.{remote}.url") or "").strip() if remote else None
        snap["git_repo_url"] = strip_credentials(url or None)
        snap["git_branch"] = (
            _git(top, "rev-parse", "--abbrev-ref", "HEAD")
            or _git(top, "symbolic-ref", "--short", "HEAD")
            or ""
        ).strip() or None
    return snap
