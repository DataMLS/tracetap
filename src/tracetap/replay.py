"""Run paired controls only on explicit request. Local checks inherit the user's access."""

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import metrics, tasks, toolruns
from .redact import redact


def now():
    return datetime.now(timezone.utc).isoformat()


_SCRUB_ENV = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"}


def _run(args, *, cwd=None, timeout, data=None, check=True):
    # A recorded shell may fork. Kill its process group when its budget expires.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in _SCRUB_ENV}
    with subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        try:
            output, _ = proc.communicate(data.encode() if data is not None else None, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise RuntimeError(f"timed out after {timeout}s: {args[-1]}") from None
    output = output.decode(errors="replace")
    if check and proc.returncode:
        raise RuntimeError(redact(output)[-4000:].strip() or f"{args[0]} exited {proc.returncode}")
    return proc.returncode, output


_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")


class LocalRunner:
    name = "local"

    def prepare(self, task, tmp, timeout):
        return nullcontext(tmp)

    @contextmanager
    def workdir(self, task, tmp, timeout, solved):
        repo = task["environment"].get("repo_root")
        if not repo or not Path(repo).is_dir():
            raise RuntimeError("the repository isn't on this computer (replay it where the session ran, or use --container)")
        if not _COMMIT.fullmatch(task["base_commit"] or ""):  # it goes on a git command line
            raise RuntimeError("the starting commit isn't a commit id")
        with tempfile.TemporaryDirectory(dir=tmp) as cwd:
            _run(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", str(Path(repo).resolve()), cwd], timeout=timeout)
            _run(["git", "checkout", "--detach", task["base_commit"]], cwd=cwd, timeout=timeout)
            for diff in [task["start_diff"]] + ([task["patch"], task.get("patch_uncommitted")] if solved else []):
                if diff:
                    _run(["git", "apply", "-"], cwd=cwd, timeout=timeout, data=diff)
            yield cwd

    def available(self, cwd, tool, timeout):
        if "/" in tool:
            return os.access(Path(cwd) / tool, os.X_OK)
        return shutil.which(tool) is not None or _run(
            ["bash", "-c", 'type -t -- "$1"', "_", tool], cwd=cwd, timeout=timeout, check=False)[0] == 0

    def run(self, cwd, index, cmd, timeout):
        return _run(["bash", "-c", cmd], cwd=cwd, timeout=timeout, check=False)


class MissingTool(RuntimeError):
    pass


class ContainerRunner:
    name = "container"

    def __init__(self):
        self.engine = shutil.which("docker") or shutil.which("podman")
        self.image = "tracetap-" + uuid.uuid4().hex

    @contextmanager
    def prepare(self, task, tmp, timeout):
        if not self.engine:
            raise MissingTool("docker or podman")
        d = tasks.write_harbor(task, tmp)
        try:
            _run([self.engine, "build", "-q", "-t", self.image, str(d / "environment")], timeout=timeout)
            yield d
        finally:
            _run([self.engine, "image", "rm", self.image], timeout=timeout, check=False)

    @contextmanager
    def workdir(self, task, d, timeout, solved):
        name = "tracetap-" + uuid.uuid4().hex
        # Each phase has its own container. Only the oracle can see the solution.
        mounts = ["-v", f"{d}/tests:/tests:ro"]
        if solved:
            mounts += ["-v", f"{d}/solution:/solution:ro"]
        try:
            _run([self.engine, "run", "-d", "--name", name, *mounts, self.image, "sleep", "infinity"], timeout=timeout)
            if solved and task["patch"]:
                _run([self.engine, "exec", name, "/solution/solve.sh"], timeout=timeout)
            yield name
        finally:
            _run([self.engine, "rm", "-f", name], timeout=timeout, check=False)

    def available(self, name, tool, timeout):
        return _run([self.engine, "exec", name, "bash", "-c", 'command -v -- "$1"', "_", tool],
                    timeout=timeout, check=False)[0] == 0

    def run(self, name, index, cmd, timeout):
        return _run([self.engine, "exec", name, "/tests/test.sh", str(index)], timeout=timeout, check=False)


def _checks(task):
    for i, check in enumerate(task["FAIL_TO_PASS"] + task["PASS_TO_PASS"]):
        if check.get("category") != "scheduler" and not toolruns._classify(check["cmd"])[1]:
            yield i, check, i < len(task["FAIL_TO_PASS"])


_BUILTINS = {"cd", "pushd", "popd", "export", "set", "unset", "source", ".", "echo", "printf", "test", "[", "[[", "true",
             "false", "exit", "return", "eval", "wait", "if", "then", "else", "fi", "for", "do", "done", "while", "!", "{", "}"}


def _programs(cmd):
    """Every program a command line runs (`cd fpga && vivado ...` -> ["vivado"]), shell builtins left out."""
    found = []
    for _, argv in toolruns._simple_commands(cmd):
        if not argv or argv[0] in _BUILTINS:
            continue
        prog = argv[0]
        if prog in toolruns._WRAPPERS:
            prog = next((p for p, _ in toolruns._programs(argv)), None)
        if prog and prog not in _BUILTINS and prog not in found:
            found.append(prog)
    return found


def _program(cmd):
    """The first program of a command line, or None."""
    return next(iter(_programs(cmd)), None)


def _check_pass_if(extracted: dict, pass_if: dict | None) -> bool:
    if not pass_if:
        return True
    val = extracted.get(pass_if.get("metric"))
    if val is None:
        return False
    op, target = pass_if.get("op"), pass_if.get("value")
    if op == ">=":
        return val >= target
    if op == ">":
        return val > target
    if op == "<=":
        return val <= target
    if op == "<":
        return val < target
    return val == target


def _observe(runner, cwd, index, cmd, expected, timeout, category=None, pass_if=None):
    start = time.monotonic()
    code, output = runner.run(cwd, index, cmd, timeout)
    m = metrics.extract(cmd, output, category=category)
    passed = (code == 0) and _check_pass_if(m, pass_if)
    return {"cmd": cmd, "expected": expected, "passed": passed, "exit_code": code,
            "seconds": round(time.monotonic() - start, 3), "metrics": m,
            "output": redact(output)[-4000:]}


def _verdict(result):
    for before, after in zip(result["start"], result["solved"]):
        if before["expected"] == "pass" and not (before["passed"] and after["passed"]):
            return "broken_pass_to_pass"
    if any(row["passed"] for row in result["start"] if row["expected"] == "fail"):
        return "start_passes"
    if any(not row["passed"] for row in result["solved"]):
        return "solution_fails"
    return "error" if result["skipped"] else "verified"


def replay(task, runner=None, timeout=1800, repeat=False):
    runner = runner or LocalRunner()
    checks = list(_checks(task))
    allowed = {i for i, _, _ in checks}
    skipped = [c["cmd"] for i, c in enumerate(task["FAIL_TO_PASS"] + task["PASS_TO_PASS"]) if i not in allowed]
    result = {"runner": runner.name, "at": now(), "start": [], "solved": [], "verdict": "error", "skipped": skipped}
    try:
        if task["quality"]["patch_redacted"]:
            raise RuntimeError("not replayed: patch redacted")
        if task["quality"].get("patch_truncated"):
            raise RuntimeError("not replayed: patch truncated")
        if not checks:
            raise RuntimeError("not replayed: scheduler checks only")
        with tempfile.TemporaryDirectory() as tmp, runner.prepare(task, Path(tmp), timeout) as base:
            for phase in ("start", "solved"):
                with runner.workdir(task, base, timeout, phase == "solved") as cwd:
                    for _, c, _ in checks:
                        for tool in _programs(c["cmd"]):
                            if not runner.available(cwd, tool, timeout):
                                raise MissingTool(tool)
                    for i, c, f2p in checks:
                        expected = "fail" if phase == "start" and f2p else "pass"
                        row = _observe(runner, cwd, i, c["cmd"], expected, timeout,
                                       category=c.get("category"), pass_if=c.get("pass_if"))
                        if row["exit_code"] == 127:  # the shell's "command not found": not a real failure of the check
                            raise MissingTool(f"a command in `{c['cmd']}` wasn't found")
                        result[phase].append(row)
                    if phase == "solved" and repeat:
                        result["repeat"] = [_observe(runner, cwd, i, c["cmd"], "pass", timeout,
                                                     category=c.get("category"), pass_if=c.get("pass_if"))
                                            for i, c, f2p in checks if f2p]
        result["verdict"] = _verdict(result)
    except MissingTool as exc:
        result.update(verdict="toolchain_missing", message=f"toolchain missing: {exc}")
    except (RuntimeError, OSError, ValueError) as exc:
        result["message"] = str(exc)
    return result


def resolve_checks(stub, hidden, runner=None, timeout=1800):
    """(FAIL_TO_PASS, PASS_TO_PASS) for checks whose result the trace hides (chained or piped into a filter).
    Each runs alone on the start state and on the final diff: fails then passes -> FAIL_TO_PASS, passes both
    times -> PASS_TO_PASS, anything else is left out. Runs the session's own commands, so only on request."""
    runner = runner or LocalRunner()
    seen = {"start": {}, "solved": {}}
    try:
        with tempfile.TemporaryDirectory() as tmp, runner.prepare(stub, Path(tmp), timeout) as base:
            for phase in ("start", "solved"):
                with runner.workdir(stub, base, timeout, phase == "solved") as cwd:
                    for i, c in enumerate(hidden):
                        if toolruns._classify(c["cmd"])[1] or not all(runner.available(cwd, t, timeout) for t in _programs(c["cmd"])):
                            continue
                        code, output = runner.run(cwd, i, c["cmd"], timeout)
                        if code == 127:
                            continue
                        check = {"cmd": c["cmd"], "category": c.get("category"), "piped": False}
                        seen[phase][i] = tasks.outcome(check, True, output, code != 0)
    except (RuntimeError, OSError, ValueError):
        return [], []
    f2p, p2p = [], []
    for i, c in enumerate(hidden):
        if i not in seen["start"] or i not in seen["solved"]:
            continue
        (before, m0), (after, m1) = seen["start"][i], seen["solved"][i]
        if after != "pass":
            continue
        check = {"cmd": c["cmd"], "category": c.get("category"), "tools": c.get("tools") or [],
                 "metrics": {"start": m0, "end": m1}, "resolved_by": "replay"}
        if "wns_ns" in m1 and m1["wns_ns"] >= 0 and ("wns_ns" not in m0 or m0["wns_ns"] < 0):
            check["pass_if"] = {"metric": "wns_ns", "op": ">=", "value": 0}
        (f2p if before == "fail" else p2p).append(check)
    return f2p, p2p


def confirm(selected, yes):
    commands = [(t["instance_id"], c["cmd"]) for t in selected if not t["quality"]["patch_redacted"]
                for _, c, _ in _checks(t)]
    for instance, cmd in commands:
        print(f"  {instance}  {cmd}")
    if not commands or yes:
        return True
    if not sys.stdin.isatty():
        print("Replay needs --yes when stdin is not a terminal.")
        return False
    try:
        return input("Run these recorded commands? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def record(task, timeout, container, repeat):
    result = replay(task, ContainerRunner() if container else LocalRunner(), timeout, repeat)
    q = task["quality"]
    q.pop("qa", None)  # a new control invalidates the previous audit
    q.update(replay=result, replayed=bool(result["solved"]))  # only when both controls ran
    print(f"  {_MARK.get(result['verdict'], '!')} {task['instance_id']}  {describe(result)}")


_MARK = {"verified": "✓", "start_passes": "✗", "solution_fails": "✗", "broken_pass_to_pass": "✗"}
_SAYS = {
    "verified": "verified: fails at the start, passes with the reference patch (oracle-assisted)",
    "start_passes": "start passes: doing nothing already satisfies a check that should fail",
    "solution_fails": "solution fails: the reference patch doesn't pass the checks",
    "broken_pass_to_pass": "a check that should always pass failed",
    "toolchain_missing": "not replayed",
    "error": "not replayed",
}


def describe(result) -> str:
    """One line for a replay result."""
    parts = [_SAYS.get(result["verdict"], result["verdict"])]
    if result.get("message"):
        parts.append(result["message"])
    if result["skipped"]:
        parts.append("scheduler commands not run: " + ", ".join(result["skipped"]))
    return ": ".join(parts[:2]) + ("".join(f" ({p})" for p in parts[2:]))
