"""Small parsers for measurements printed by recorded checks."""

import math
import re

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_EDA_CMD_RE = re.compile(
    r"\b(?:vivado|quartus(?:_\w+)?|openroad|opensta|nextpnr(?:-\w+)?|yosys|dc_shell|pt_shell|primetime|"
    r"genus|innovus|verilator(?:_bin)?|vcs|simv|xcelium|xrun|questa|vsim|sby|vitis(?:_\w+)?|g?make)\b",
    re.I,
)
_JS_TEST_CMD = re.compile(r"\b(?:vitest|jest|mocha|(?:npm|pnpm|yarn)\b.*\btest)\b")


def _timing(output: str) -> dict:
    result = {}
    for label, key in (("WNS", "wns_ns"), ("TNS", "tns_ns"), ("WHS", "whs_ns"), ("THS", "ths_ns")):
        matches = re.findall(rf"\b{label}\s*:\s*({_NUMBER})\s*ns\b", output, re.I)
        if matches:
            result[key] = float(matches[-1])
    endpoints = re.findall(r"Failing endpoints:\s*(\d+)", output, re.I)
    if endpoints:
        result["failing_endpoints"] = int(endpoints[-1])
    table = re.search(
        r"WNS\(ns\)\s+TNS\(ns\)([^\n]*)\n(?:[ \t-]*\n)*[ \t]*"
        rf"({_NUMBER})[ \t]+({_NUMBER})(?:[ \t]+(\d+)\b)?([^\n]*)",
        output,
        re.I,
    )
    if table:
        result.update(wns_ns=float(table[2]), tns_ns=float(table[3]))
        if table[4] and re.match(r"\s*TNS Failing Endpoints", table[1], re.I):
            result["failing_endpoints"] = int(table[4])
        if re.search(r"\bWHS\(ns\)\s+THS\(ns\)", table[1], re.I):
            rest_nums = re.findall(_NUMBER, table[5])
            if len(rest_nums) >= 3:
                result["whs_ns"] = float(rest_nums[1])
                result["ths_ns"] = float(rest_nums[2])
    # OpenSTA / OpenROAD: "wns -0.45", "tns -12.34", "wns max -0.45"
    for label, key in (("wns", "wns_ns"), ("tns", "tns_ns"), ("whs", "whs_ns"), ("ths", "ths_ns")):
        if key not in result:
            matches = re.findall(rf"\b{label}(?:\s+(?:max|min))?[ \t]+({_NUMBER})(?:\s*ns)?\b", output, re.I)
            if matches:
                result[key] = float(matches[-1])
    # nextpnr: "Info: Max frequency for clock 'clk': 123.45 MHz (PASS at 100.00 MHz)"
    fmax = re.findall(rf"Max frequency[^\n]*?({_NUMBER})\s*MHz\b", output, re.I)
    if fmax:
        result["fmax_mhz"] = float(fmax[-1])
    if "all user specified timing constraints are met" in output.lower():
        result["timing_met"] = True
    return {k: v for k, v in result.items() if math.isfinite(v)}


def extract(command: str, output: str | None, category: str | None = None) -> dict:
    """Extract recognized summaries. Missing or malformed output carries no reward information."""
    if not isinstance(output, str) or not output:
        return {}
    output = _ANSI_RE.sub("", output)
    cmd = command.lower() if isinstance(command, str) else ""
    is_eda = category == "eda" or (category != "test" and bool(_EDA_CMD_RE.search(cmd)))
    try:
        result = _timing(output) if is_eda else {}
        cells = re.findall(r"^\s*(?:Number of cells:\s*(\d+)|(\d+) cells)\s*$", output, re.M)
        if cells:
            result["cells"] = int(next(filter(None, cells[-1])))
        if "pytest" in cmd or "py.test" in cmd or "pytest" in output:
            for line in reversed(output.splitlines()):
                summary = re.fullmatch(r"[=\s]*(\d+ (?:passed|failed|errors?|skipped|warnings?|"
                                       r"deselected|xfailed|xpassed)(?:, \d+ \w+)*)(?: in [\d.]+s.*)?[=\s]*", line)
                if summary:
                    for n, label in re.findall(r"(\d+) (passed|failed|errors?)\b", summary[1]):
                        result["errors" if label.startswith("error") else label] = int(n)
                    break
        if ("unittest" in cmd or re.search(r"\bpython[\d.]*\b", cmd)) and "passed" not in result and "failed" not in result:
            m = re.search(r"^Ran (\d+) tests? in [\d.]+s\s*\n\s*(OK|FAILED)(?:\s*\(([^)]+)\))?", output, re.M)
            if m:
                total = int(m.group(1))
                details = m.group(3) or ""
                failures = int(fm.group(1)) if (fm := re.search(r"failures=(\d+)", details)) else 0
                errors = int(em.group(1)) if (em := re.search(r"errors=(\d+)", details)) else 0
                skipped = int(sm.group(1)) if (sm := re.search(r"skipped=(\d+)", details)) else 0
                result["passed"] = max(0, total - failures - errors - skipped)
                result["failed"] = failures
                if errors:
                    result["errors"] = errors
        if "bun test" in cmd or re.search(r"\bbun\b.*\btest\b", cmd):  # " 12 pass" / " 1 fail" summary lines
            for label, key in (("pass", "passed"), ("fail", "failed")):
                n = re.findall(rf"^\s*(\d+) {label}\s*$", output, re.M)
                if n:
                    result[key] = int(n[-1])
        if _JS_TEST_CMD.search(cmd):
            # Vitest / Jest: "Tests  1 failed | 12 passed (13)" / "Tests: 1 failed, 12 passed, 13 total"
            line = re.findall(r"^\s*Tests:?\s+(.*)$", output, re.M)
            if line:
                for n, label in re.findall(r"(\d+) (passed|failed)\b", line[-1]):
                    result[label] = int(n)
            # Mocha: "  12 passing (234ms)" / "  2 failing"
            for label, key in (("passing", "passed"), ("failing", "failed")):
                n = re.findall(rf"^\s*(\d+) {label}\b", output, re.M)
                if n:
                    result[key] = int(n[-1])
        if re.search(r"\bnode\b.*--test|\btsx\b.*--test|\b(?:npm|pnpm|yarn)\b.*\btest\b", cmd):  # TAP: "# pass 152" / "# fail 0"
            for label, key in (("pass", "passed"), ("fail", "failed")):
                n = re.findall(rf"^# {label} (\d+)\s*$", output, re.M)
                if n:
                    result[key] = int(n[-1])
        if "cargo" in cmd:
            suites = re.findall(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed;", output, re.M)
            if suites:
                result.update(passed=sum(int(p) for p, _ in suites), failed=sum(int(f) for _, f in suites))
            else:
                nextest = re.findall(r"^\s*Summary\s+\[[^\]]+\]\s+\d+\s+tests?\s+run:\s*(.*)$", output, re.M)
                if nextest:
                    for n, label in re.findall(r"(\d+)\s+(passed|failed)\b", nextest[-1]):
                        result[label] = int(n)
        if re.search(r"\bgo\b.*\btest\b", cmd):
            packages = re.findall(r"^(ok|FAIL)[ \t]+\S+", output, re.M)
            if packages:
                result.update(packages_passed=packages.count("ok"), packages_failed=packages.count("FAIL"))
        if "ctest" in cmd or "make" in cmd:
            ct = re.findall(r"(\d+)%\s+tests\s+passed,\s+(\d+)\s+tests\s+failed\s+out\s+of\s+(\d+)", output)
            if ct:
                _, failed, total = (int(x) for x in ct[-1])
                result.update(passed=max(0, total - failed), failed=failed)
        coco = re.findall(r"\bTESTS=(\d+)\s+PASS=(\d+)\s+FAIL=(\d+)\b", output)
        if coco:
            _, p, f = (int(x) for x in coco[-1])
            result.update(passed=p, failed=f)
        for label, key in (("UVM_ERROR", "uvm_errors"), ("UVM_FATAL", "uvm_fatals")):
            m = re.findall(rf"\b{label}\s*:\s*(\d+)\b", output)
            if m:
                result[key] = int(m[-1])
        if "sby" in cmd or category == "eda":
            sby = re.findall(r"\bDONE\s*\((PASS|FAIL)\b", output)
            if sby:
                result["passed"] = sby.count("PASS")
                result["failed"] = sby.count("FAIL")
        return result
    except (ValueError, OverflowError):
        return {}
