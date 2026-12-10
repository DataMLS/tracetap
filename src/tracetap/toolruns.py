"""``tool_runs``: one row per build / test / EDA tool invocation the agent made through its shell tool.

These are the join keys between a trace and the results of the tools it ran: which tool (and version),
the exact command, how it ended, any compute-farm job id (LSF / Slurm / SGE) whose results arrive later,
and the report / bitstream / waveform files it produced (path, size, mtime, sha256).

Parsing the metrics inside those files (timing slack, utilization, coverage, test counts) is left to
whatever consumes the data; tracetap only records enough to find and match them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from pathlib import Path

from . import schema as S

# (tool, category, program regex, subcommand regex or None). Matched against the *program* each simple
# command runs (after env assignments and wrappers like sudo / time / bsub), never against arguments,
# strings or heredoc bodies. Order only decides the run's primary category.
_TOOLS: list[tuple[str, str, str, str | None]] = [
    # FPGA / ASIC flows
    ("vivado", "eda", r"vivado", None),
    ("vitis", "eda", r"vitis(?:_hls|_analyzer)?", None),
    ("xsim", "eda", r"xsim|xvlog|xvhdl|xelab", None),
    ("quartus", "eda", r"quartus_(?:sh|map|syn|fit|sta|asm|pgm|eda)", None),
    ("verilator", "eda", r"verilator(?:_bin)?", None),
    ("iverilog", "eda", r"iverilog|vvp", None),
    ("vcs", "eda", r"vcs|simv", None),
    ("xcelium", "eda", r"xrun|irun|xmsim|xmvlog|xmelab", None),
    ("questa", "eda", r"vsim|vlog|vcom|qrun|vopt", None),
    ("ghdl", "eda", r"ghdl|nvc", None),
    ("cocotb", "eda", r"cocotb(?:-\w+)?", None),
    ("fusesoc", "eda", r"fusesoc", None),
    ("yosys", "eda", r"yosys", None),
    ("nextpnr", "eda", r"nextpnr-\w+", None),
    ("fpga-pack", "eda", r"icepack|ecppack|gowin_pack|openFPGALoader|iceprog", None),
    ("openroad", "eda", r"openroad|openlane|flow\.tcl", None),
    ("opensta", "eda", r"opensta", None),
    ("klayout", "eda", r"klayout", None),
    ("ngspice", "eda", r"ngspice", None),
    ("symbiyosys", "eda", r"sby", None),
    ("synopsys", "eda", r"dc_shell|fc_shell|pt_shell|icc2_shell|spyglass|vc_static_shell", None),
    ("cadence", "eda", r"genus|innovus|tempus|jg|jaspergold|lec", None),
    ("verilog-lint", "eda", r"verible-verilog-\w+|svlint|slang", None),
    # tests
    ("pytest", "test", r"pytest|py\.test", None),
    ("unittest", "test", r"unittest", None),
    ("go test", "test", r"go", r"test"),
    ("cargo test", "test", r"cargo", r"test|nextest"),
    ("js test", "test", r"npm|pnpm|yarn|bun", r"(?:run )?test\b.*"),
    ("js test", "test", r"jest|vitest|mocha", None),
    ("js test", "test", r"node|tsx", r"--test"),
    ("deno test", "test", r"deno", r"test"),
    ("playwright", "test", r"playwright", None),
    ("ctest", "test", r"ctest", None),
    ("bazel test", "test", r"bazel(?:isk)?", r"test"),
    ("gradle/maven", "test", r"gradlew?|mvn", r"(?:clean )?test"),
    # builds
    ("make", "build", r"g?make", None),
    ("cmake", "build", r"cmake|ninja", None),
    ("meson", "build", r"meson", None),
    ("just", "build", r"just", None),
    ("cargo build", "build", r"cargo", r"build"),
    ("cargo check", "build", r"cargo", r"check"),
    ("go build", "build", r"go", r"build"),
    ("bazel", "build", r"bazel(?:isk)?", r"build|run"),
    ("gradle/maven", "build", r"gradlew?|mvn", None),
    # linters / typecheckers
    ("ruff", "lint", r"ruff", None),
    ("mypy", "lint", r"mypy", None),
    ("pyright", "lint", r"pyright|basedpyright", None),
    ("tsc", "lint", r"tsc", None),
    ("eslint", "lint", r"eslint", None),
    ("biome", "lint", r"biome", None),
    ("cargo clippy", "lint", r"cargo", r"clippy"),
    ("go vet", "lint", r"go", r"vet"),
]
_TOOL_RE = [(t, c, re.compile(e), re.compile(sub) if sub else None) for t, c, e, sub in _TOOLS]
_COCOTB_ENV = re.compile(r"COCOTB_\w*|TOPLEVEL_LANG|TOPLEVEL|SIM")

# scheduler: (name, programs, job-id regex on the output)
_SCHEDULERS = {
    **dict.fromkeys(("bsub",), ("lsf", re.compile(r"Job <(\d+)> is submitted"))),
    **dict.fromkeys(("sbatch", "srun", "salloc"), ("slurm", re.compile(r"(?:Submitted batch job|srun: job|salloc: Granted job allocation) (\d+)"))),
    **dict.fromkeys(("qsub", "qrsh"), ("sge", re.compile(r"Your job(?:-array)? (\d+)"))),
}
# programs that run another program: skip them (and their options) to find the real one
_WRAPPERS = {"sudo", "time", "nohup", "env", "exec", "command", "nice", "xvfb-run", "npx", "bunx", "stdbuf"}
_WRAPPER_ARG_OPTS: dict[str, set[str]] = {
    "sudo": {"-u", "-g", "-C", "-p", "-h", "-r", "-t", "-U", "-T"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "npx": {"-p", "--package", "-c", "--call"},
    "bunx": {"-p", "--package"},
    "xvfb-run": {"-n", "-s", "-e", "-f", "-w", "-p"},
}
_RUNNERS = {
    ("uv", "run"), ("poetry", "run"), ("pipx", "run"), ("pdm", "run"), ("hatch", "run"),
    ("conda", "run"), ("mamba", "run"), ("pnpm", "exec"), ("yarn", "exec"), ("npm", "exec"), ("bundle", "exec"),
}
_RUNNER_PROGS = {r[0] for r in _RUNNERS}
_RUNNER_PRE_OPTS: dict[str, set[str]] = {
    "uv": {"--directory", "-C", "--project", "--python", "-p", "--cache-dir", "--config-file"},
    "poetry": {"-C", "--directory", "-P", "--project"},
    "pipx": set(),
    "pdm": {"-p", "--project"},
    "hatch": {"-e", "--env"},
    "conda": set(),
    "mamba": set(),
    "pnpm": {"--filter", "-F", "--dir", "-C", "--prefix"},
    "yarn": {"--cwd"},
    "npm": {"--prefix", "-C", "--workspace", "-w"},
    "bundle": set(),
}
_RUNNER_POST_OPTS: dict[tuple[str, str], set[str]] = {
    ("uv", "run"): {"-p", "--python", "--with", "--with-editable", "--with-requirements", "--directory", "-C",
                    "--project", "--group", "--extra", "--package", "--env-file"},
    ("conda", "run"): {"-n", "--name", "-p", "--prefix", "--cwd"},
    ("mamba", "run"): {"-n", "--name", "-p", "--prefix", "--cwd"},
    ("pipx", "run"): {"--spec", "--python", "-p"},
    ("pdm", "run"): {"-p", "--project"},
    ("hatch", "run"): {"-e", "--env"},
    ("pnpm", "exec"): {"--package", "-p"},
    ("yarn", "exec"): set(),
    ("npm", "exec"): {"--package", "-p", "-w", "--workspace"},
    ("bundle", "exec"): set(),
    ("poetry", "run"): set(),
}
_GLOBAL_ARG_OPTS: dict[str, set[str]] = {
    "cargo": {"-C", "--config", "--color", "--manifest-path", "--target-dir", "-Z"},
    "npm": {"--prefix", "-C", "--workspace", "-w", "--userconfig", "--cache", "--registry"},
    "pnpm": {"--filter", "-F", "--dir", "-C", "--prefix"},
    "yarn": {"--cwd", "--modules-folder"},
    "bun": {"--cwd", "-c", "--config"},
    "bazel": {"--output_base", "--output_user_root", "--bazelrc", "--blazerc"},
    "bazelisk": {"--output_base", "--output_user_root", "--bazelrc", "--blazerc"},
    "go": {"-C"},
    "mvn": {"-f", "--file", "-pl", "--projects", "-P", "--activate-profiles", "-s", "--settings"},
    "gradle": {"-p", "--project-dir", "-b", "--build-file", "-c", "--settings-file", "-I", "--init-script", "-g", "--gradle-user-home"},
    "gradlew": {"-p", "--project-dir", "-b", "--build-file", "-c", "--settings-file", "-I", "--init-script", "-g", "--gradle-user-home"},
}
_SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "!", "while", "until"}
_PYTHON_ARG_OPTS = {"-W", "-X", "--check-hash-based-pycs"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][\w-]*)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
_OPERATORS = {"&&", "||", ";", "|", "&", "(", ")", ";;", "|&"}


def _simple_commands(cmd: str):
    """Yield (env_assignments, argv) for each simple command in a shell string (heredoc bodies removed)."""
    cmd = _HEREDOC.sub("", cmd).replace("\\\n", " ").replace("$(", " ( ").replace("`", " ; ")
    for line in cmd.splitlines():
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = "#"
        try:
            toks = list(lex)
        except ValueError:  # unbalanced quotes (a multi-line string): fall back to plain words
            toks = line.split()
        cur: list[str] = []
        for t in toks + [";"]:
            if t in _OPERATORS or set(t) <= set("&|;()"):
                if cur:
                    i = 0
                    while i < len(cur) and _ASSIGN.match(cur[i]):
                        i += 1
                    yield cur[:i], cur[i:]
                cur = []
            else:
                cur.append(t)


def _skip_opts(argv: list[str], i: int, arg_opts: set[str], *, skip_assign: bool = False, skip_duration: bool = False) -> int:
    skipped_duration = False
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return i + 1
        if tok in arg_opts:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if skip_assign and _ASSIGN.match(tok):
            i += 1
            continue
        if skip_duration and not skipped_duration and tok[:1].isdigit():
            skipped_duration = True
            i += 1
            continue
        break
    return i


def _programs(argv: list[str]):
    """The program an argv runs, unwrapping sudo/time/env/uv run/python -m. Yields (program, rest)."""
    i = 0
    while i < len(argv):
        if argv[i] in _SHELL_KEYWORDS or _ASSIGN.match(argv[i]):
            i += 1
            continue
        prog = os.path.basename(argv[i])
        rest = argv[i + 1:]
        if prog in _WRAPPERS or (prog == "timeout" and rest):
            i = _skip_opts(
                argv, i + 1, _WRAPPER_ARG_OPTS.get(prog, set()),
                skip_assign=(prog in ("env", "sudo")), skip_duration=(prog == "timeout"),
            )
            continue
        if prog in _RUNNER_PROGS and rest:
            sub_i = _skip_opts(argv, i + 1, _RUNNER_PRE_OPTS.get(prog, set()))
            if sub_i < len(argv) and (prog, argv[sub_i]) in _RUNNERS:
                i = _skip_opts(argv, sub_i + 1, _RUNNER_POST_OPTS.get((prog, argv[sub_i]), set()))
                continue
        if prog == "nix" and rest:
            sub_i = _skip_opts(argv, i + 1, set())
            if sub_i < len(argv) and argv[sub_i] in ("develop", "shell"):
                for k in range(sub_i + 1, len(argv)):
                    if argv[k] in ("-c", "--command") and k + 1 < len(argv):
                        i = k + 1
                        break
                else:
                    yield prog, rest
                    return
                continue
        if re.fullmatch(r"python[\d.]*", prog):
            j = i + 1
            while j < len(argv) and argv[j].startswith("-"):
                if argv[j] == "-m" and j + 1 < len(argv):
                    yield argv[j + 1], argv[j + 2:]
                    return
                if argv[j] in ("-c", "--"):
                    break
                j += 2 if argv[j] in _PYTHON_ARG_OPTS else 1
        yield prog, rest
        return


def _subcommand_args(name: str, args: list[str]) -> list[str]:
    """Return args starting at the subcommand, skipping leading global flags."""
    if name in ("node", "tsx"):
        for a in args:
            if a == "--test":
                return ["--test"]
            if a == "--" or not a.startswith("-"):
                break
        return args
    arg_opts = _GLOBAL_ARG_OPTS.get(name, set())
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            return args[i + 1:]
        if tok in arg_opts:
            i += 2
            continue
        if tok.startswith("-") or (name == "cargo" and tok.startswith("+")):
            i += 1
            continue
        break
    return args[i:]


def _classify(cmd: str) -> tuple[list[tuple[str, str]], tuple[str, re.Pattern] | None]:
    tools: list[tuple[str, str]] = []
    sched = None
    for env, argv in _simple_commands(cmd):
        for prog, rest in _programs(argv):
            if prog in _SCHEDULERS:  # bsub [opts] <job command>: the job's tool is somewhere in the rest
                sched = sched or _SCHEDULERS[prog]
                cands = [(os.path.basename(a), rest[j + 1:]) for j, a in enumerate(rest) if not a.startswith("-")]
            else:
                cands = [(prog, rest)]
            for name, args in cands:
                sub_args = _subcommand_args(name, args)
                for tool, cat, prog_re, sub_re in _TOOL_RE:
                    if prog_re.fullmatch(name) and (
                        sub_re is None
                        or (sub_args and (sub_re.fullmatch(" ".join(sub_args[:2])) or sub_re.fullmatch(sub_args[0])))
                    ):
                        tools.append((tool, cat))
                        if tool == "make" and any(_COCOTB_ENV.fullmatch(e.split("=", 1)[0]) for e in env + args if "=" in e):
                            tools.append(("cocotb", "eda"))
                        break
    return tools, sched


_VERSIONS: dict[str, re.Pattern] = {
    "vivado": re.compile(r"Vivado v(\d{4}\.\d+(?:\.\d+)?)"),
    "quartus": re.compile(r"Quartus Prime[^\n]*?Version (\d+\.\d+(?:\.\d+)?(?: Build \d+)?)"),
    "verilator": re.compile(r"Verilator (\d+\.\d+(?:\.\d+)?)"),
    "iverilog": re.compile(r"Icarus Verilog version (\S+)"),
    "vcs": re.compile(r"Chronologic VCS[^\n]*?Version (\S+)"),
    "xcelium": re.compile(r"\b(?:xrun|irun|xmsim)(?:\(64\))?: (\d+\.\d+-\w+)"),
    "questa": re.compile(r"(?:Questa|ModelSim)[^\n]*?(\d{4}\.\d+(?:_\d+)?)"),
    "yosys": re.compile(r"Yosys (\d+\.\d+(?:\+\d+)?)"),
    "nextpnr": re.compile(r"nextpnr-\w+[^\n]*?\(Version ([^)]+)\)"),
    "openroad": re.compile(r"OpenROAD (v?\d+\.\d+\S*)"),
    "ghdl": re.compile(r"GHDL (\d+\.\d+\S*)"),
    "pytest": re.compile(r"pytest-(\d+\.\d+(?:\.\d+)?)"),
}

# Files EDA flows produce that a results integration would want to match: reports, logs, bitstreams,
# checkpoints, netlists, timing/parasitics, layouts, waveforms.
_ARTIFACT_EXT = ("rpt", "log", "jou", "bit", "bin", "sof", "pof", "jic", "rbf", "mcs", "ltx", "xsa", "hwh", "xclbin",
                 "dcp", "edf", "edif", "asc", "fs", "svf", "sdf", "spef", "sdc", "def", "odb", "gds", "gds2", "oas",
                 "vcd", "fst", "fsdb", "wlf", "vpd", "ghw", "summary")
_ARTIFACT_RE = re.compile(r"(?<![\w.$/-])((?:~|\.{0,2}/)?[\w.+@-]+(?:/[\w.+@-]+)*\.(?:" + "|".join(_ARTIFACT_EXT) + r"))(?![\w/])")
_EXIT_RE = re.compile(r"(?:exit(?:ed with)?[ _]?code|exit status|returned non-zero exit status)[:=\s]+(-?\d+)", re.I)
_MAX_ARTIFACTS = 50
_STALE_GRACE_S = 300  # artifacts can be flushed a little after the tool call returns (background jobs)
_hash_cache: dict[tuple[str, int, int], str] = {}


def _command(tool_input: str | None) -> str | None:
    if not tool_input:
        return None
    try:
        d = json.loads(tool_input)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    v = next((d[k] for k in ("command", "cmd", "CommandLine", "commandLine", "script") if d.get(k)), None)
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        if len(v) >= 3 and os.path.basename(v[0]) in ("bash", "sh", "zsh") and v[1] in ("-c", "-lc"):
            return v[-1]
        return shlex.join(v)
    return v if isinstance(v, str) else None


def _sha256(p: Path, max_bytes: int) -> str | None:
    try:
        st = p.stat()
    except OSError:
        return None
    if st.st_size > max_bytes:
        return None
    key = (str(p), st.st_mtime_ns, st.st_size)
    if key not in _hash_cache:
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError:
            return None
        _hash_cache[key] = h.hexdigest()
    return _hash_cache[key]


def _artifacts(text: str, cwd: str | None, run_end, max_hash_bytes: int) -> list[dict]:
    out, seen = [], set()
    for m in _ARTIFACT_RE.finditer(text):
        raw = m.group(1)
        p = Path(raw).expanduser()
        if not p.is_absolute():
            if not cwd:
                continue
            p = Path(cwd) / p
        p = Path(os.path.normpath(p))
        if p in seen:
            continue
        seen.add(p)
        try:
            st = p.stat()
        except OSError:
            continue  # mentioned but not on disk (yet / any more): no join key to offer
        if not p.is_file():
            continue
        mtime = S.parse_ts(st.st_mtime)
        # A file rewritten after this run (by a later run) no longer holds this run's output: keep the
        # path, drop the hash so it can't be matched to the wrong run.
        stale = bool(run_end and mtime and (mtime - run_end).total_seconds() > _STALE_GRACE_S)
        out.append({"path": str(p), "size": st.st_size, "mtime": mtime,
                    "sha256": None if stale else _sha256(p, max_hash_bytes), "modified_after_run": stale})
        if len(out) >= _MAX_ARTIFACTS:
            break
    return out



def build_tool_runs(session_id: str, agent: str, steps: list[dict], cwd: str | None, max_hash_mb: float = 32) -> list[dict]:
    results: dict[str, dict] = {}
    for s in steps:
        if s.get("kind") == S.TOOL_RESULT and s.get("tool_call_id"):
            results.setdefault(s["tool_call_id"], s)
    runs = []
    for s in steps:
        if s.get("kind") != S.TOOL_CALL:
            continue
        cmd = _command(s.get("tool_input"))
        if not cmd:
            continue
        tools, sched = _classify(cmd)
        if not tools and not sched:
            continue
        res = results.get(s.get("tool_call_id") or "")
        output = (res or {}).get("tool_output") or ""
        start, end = s.get("timestamp"), (res or {}).get("timestamp")
        cats = [c for _, c in tools]
        category = next((c for c in ("eda", "test", "build", "lint") if c in cats), "scheduler")
        names = list(dict.fromkeys(t for t, _ in tools))
        versions = []
        for t in names:
            if t in _VERSIONS and (m := _VERSIONS[t].search(output)):
                versions.append({"tool": t, "version": m.group(1)})
        job = sched[1].search(output) if sched else None
        is_error = (res or {}).get("is_error")
        exit_m = _EXIT_RE.search(output[-2000:])
        exit_code = int(exit_m.group(1)) if exit_m else None
        if is_error is False and exit_code not in (None, 0):
            exit_code = None
        runs.append(
            {
                "session_id": session_id,
                "agent": agent,
                "turn_index": s.get("turn_index"),
                "seq": s.get("seq"),
                "tool_call_id": s.get("tool_call_id"),
                "started_at": start,
                "ended_at": end,
                "duration_s": (end - start).total_seconds() if start and end else None,
                "category": category,
                "tools": names,
                "tool_versions": versions,
                "command": cmd,
                "cwd": cwd,
                "is_error": is_error,
                "exit_code": exit_code,
                "scheduler": sched[0] if sched else None,
                "job_id": job.group(1) if job else None,
                "artifacts": _artifacts(cmd + "\n" + output, cwd, end or start, int(max_hash_mb * 1e6)) if category == "eda" or sched else [],
            }
        )
    return runs
