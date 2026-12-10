#!/usr/bin/env bash
# End-to-end FPGA timing-closure demo for tracetap.
#
# Runs a real 8-tap iCE40 FIR filter flow (iverilog + verilator + yosys):
#   1. Baseline: make sim PASSES, make timing FAILS (WNS: -2.890 ns @ 50 MHz)
#   2. Fix:      pipeline register stage + valid alignment -> sim & timing PASS (+6.410 ns)
#   3. tracetap: export RL task + Harbor bundle, run paired replay + mutation probes
#
# Usage:
#   ./demo.sh [workdir]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WORKDIR="${1:-/tmp/tracetap-fpga-demo}"
REPO_DIR="${WORKDIR}/repo"
TRACES_DIR="${WORKDIR}/traces"
HARBOR_DIR="${WORKDIR}/harbor"

# Locate tracetap CLI and matching Python interpreter
if [ -x "${ROOT_DIR}/.venv/bin/tracetap" ]; then
    TRACETAP="${ROOT_DIR}/.venv/bin/tracetap"
    PY="${ROOT_DIR}/.venv/bin/python"
elif command -v tracetap >/dev/null 2>&1; then
    TRACETAP="$(command -v tracetap)"
    PY="$(command -v python3)"
else
    echo "ERROR: tracetap CLI not found. Activate your virtualenv or run 'pip install -e .' in ${ROOT_DIR}." >&2
    exit 1
fi

# Verify required EDA tools
for tool in iverilog vvp verilator yosys; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
        echo "ERROR: required EDA tool '${tool}' not found in PATH." >&2
        echo "Install on macOS: brew install icarus-verilog verilator yosys" >&2
        exit 1
    fi
done

BOLD=$'\033[1m'
CYAN=$'\033[1;36m'
GREEN=$'\033[1;32m'
RED=$'\033[1;31m'
RESET=$'\033[0m'

banner() {
    printf "\n${CYAN}==> %s${RESET}\n" "$1"
}

rm -rf "${WORKDIR}"
mkdir -p "${REPO_DIR}" "${TRACES_DIR}" "${HARBOR_DIR}"

# 1. Initialize clean standalone FPGA git repo
banner "1. Setting up clean FPGA repo in ${REPO_DIR}"
cp "${SCRIPT_DIR}/Makefile" "${SCRIPT_DIR}/.gitignore" "${REPO_DIR}/"
cp -R "${SCRIPT_DIR}/rtl" "${SCRIPT_DIR}/tb" "${SCRIPT_DIR}/scripts" "${REPO_DIR}/"

git -C "${REPO_DIR}" init -q
git -C "${REPO_DIR}" config user.email "demo@tracetap.dev"
git -C "${REPO_DIR}" config user.name "FPGA Demo"
git -C "${REPO_DIR}" add .
git -C "${REPO_DIR}" commit -q -m "baseline: unpipelined 8-tap fir8_axis"
BASE_COMMIT="$(git -C "${REPO_DIR}" rev-parse HEAD)"
echo "Base commit: ${BASE_COMMIT:0:12}"

# 2. Baseline verification: functional sim PASSES, timing FAILS
banner "2. Baseline checks (PASS_TO_PASS: make sim | FAIL_TO_PASS: make timing)"
SIM_BEFORE="$(make -C "${REPO_DIR}" sim 2>&1)"
echo "${SIM_BEFORE}"
printf "${GREEN}make sim: PASS${RESET}\n\n"

set +e
TIMING_BEFORE="$(make -C "${REPO_DIR}" timing 2>&1)"
TIMING_BEFORE_RC=$?
set -e
echo "${TIMING_BEFORE}"
if [ "${TIMING_BEFORE_RC}" -eq 0 ]; then
    echo "ERROR: expected baseline timing to fail!" >&2
    exit 1
fi
printf "${RED}make timing: FAIL (exit %d)${RESET}\n" "${TIMING_BEFORE_RC}"

# 3. Apply agent fix: add pipeline register stage + valid alignment
banner "3. Applying pipeline register stage + latency alignment (solution/pipeline_fix.patch)"
git -C "${REPO_DIR}" apply "${SCRIPT_DIR}/solution/pipeline_fix.patch"
git -C "${REPO_DIR}" diff --stat

SIM_AFTER="$(make -C "${REPO_DIR}" sim 2>&1)"
echo "${SIM_AFTER}"
printf "${GREEN}make sim: PASS${RESET}\n\n"

TIMING_AFTER="$(make -C "${REPO_DIR}" timing 2>&1)"
echo "${TIMING_AFTER}"
printf "${GREEN}make timing: PASS${RESET}\n"

# 4. Record the real session trace into TRACES_DIR
banner "4. Recording captured trace into ${TRACES_DIR}"
export REPO_DIR TRACES_DIR BASE_COMMIT SIM_BEFORE TIMING_BEFORE SIM_AFTER TIMING_AFTER
"${PY}" - <<'PYEOF'
import datetime as dt
import os
import subprocess
from pathlib import Path
from tracetap import config, schema, store

patch_diff = subprocess.check_output(["git", "-C", os.environ["REPO_DIR"], "diff"], text=True)

t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=6)
steps = []
n = 0

def add(**kw):
    global n
    n += 1
    steps.append(schema.new_step(timestamp=t0 + dt.timedelta(seconds=30 * n), **kw))

add(
    role="user",
    kind="user_message",
    text="Close 50 MHz timing on rtl/fir8_axis.v for iCE40-HX8K without breaking functional simulation (make sim).",
)

def bash(cmd, out, is_error=False):
    cid = f"call_{n + 1}"
    add(role="assistant", kind="tool_call", tool_name="Bash", tool_call_id=cid, tool_input={"command": cmd})
    add(role="tool", kind="tool_result", tool_name="Bash", tool_call_id=cid, tool_output=out, is_error=is_error)

bash("make sim", os.environ["SIM_BEFORE"], is_error=False)
bash("make timing", os.environ["TIMING_BEFORE"], is_error=True)
add(
    role="assistant",
    kind="assistant_message",
    text="The 8-tap combinational reduction tree exceeds the 20.0 ns clock period (13 SB_LUT4 + 20 SB_CARRY, WNS -2.890 ns). I will insert a pipeline register stage after the pairwise tap sums (s01..s67) and delay valid by one cycle (pipe_valid) to keep output framing aligned.",
)
add(
    role="assistant",
    kind="tool_call",
    tool_name="Edit",
    tool_call_id="call_edit_1",
    tool_input={"file_path": os.path.join(os.environ["REPO_DIR"], "rtl/fir8_axis.v")},
)
add(
    role="tool",
    kind="tool_result",
    tool_name="Edit",
    tool_call_id="call_edit_1",
    tool_output="Updated rtl/fir8_axis.v",
    is_error=False,
)
bash("make sim", os.environ["SIM_AFTER"], is_error=False)
bash("make timing", os.environ["TIMING_AFTER"], is_error=False)

cfg = config.Config(output_dir=os.environ["TRACES_DIR"], capture_git=False)
meta = {
    "agent": "claude-code",
    "session_id": "fpga-fir8-timing-closure",
    "title": "Close 50 MHz timing on 8-tap iCE40 FIR filter",
    "cwd": os.environ["REPO_DIR"],
    "repo_id": "github.com/tracetap/fpga-fir8-demo",
    "repo_root": os.environ["REPO_DIR"],
    "start_git_head": os.environ["BASE_COMMIT"],
    "end_git_diff": patch_diff,
}
store.write_session(meta, steps, cfg)
print(f"Wrote session '{meta['session_id']}' ({len(steps)} steps) -> {cfg.out}")
PYEOF

# 5. Export RL task + Harbor folder
banner "5. Extracting RL task + Harbor benchmark folder"
"${TRACETAP}" tasks --out "${TRACES_DIR}" --harbor "${HARBOR_DIR}"
echo "Harbor bundle:"
ls -la "${HARBOR_DIR}"/*

# 6. Run Tier 1-3 QA: static audit + paired replay + mutation probes
banner "6. Running tracetap tasks qa --replay --probes --yes"
"${TRACETAP}" tasks qa --out "${TRACES_DIR}" --replay --probes --yes

banner "Done! Ready to inspect in the browser"
printf "Run:\n  ${BOLD}%s view --out %s${RESET}\n" "${TRACETAP}" "${TRACES_DIR}"
