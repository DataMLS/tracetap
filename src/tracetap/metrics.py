"""Small parsers for measurements printed by recorded checks."""

import math
import re

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"


def _timing(output):
    result = {}
    for label, key in (("WNS", "wns_ns"), ("TNS", "tns_ns")):
        matches = re.findall(rf"\b{label}\s*:\s*({_NUMBER})\s*ns\b", output, re.I)
        if matches:
            result[key] = float(matches[-1])
    endpoints = re.findall(r"Failing endpoints:\s*(\d+)", output, re.I)
    if endpoints:
        result["failing_endpoints"] = int(endpoints[-1])
    table = re.search(r"WNS\(ns\)\s+TNS\(ns\)([^\n]*)\n(?:[ \t-]*\n)*[ \t]*"
                      rf"({_NUMBER})[ \t]+({_NUMBER})(?:[ \t]+(\d+)\b)?", output, re.I)
    if table:
        result.update(wns_ns=float(table[2]), tns_ns=float(table[3]))
        if table[4] and re.match(r"\s*TNS Failing Endpoints", table[1], re.I):
            result["failing_endpoints"] = int(table[4])
    if "all user specified timing constraints are met" in output.lower():
        result["timing_met"] = True
    return {k: v for k, v in result.items() if math.isfinite(v)}


def extract(command, output) -> dict:
    """Extract recognized summaries. Missing or malformed output carries no reward information."""
    if not isinstance(output, str) or not output:
        return {}
    cmd = command.lower() if isinstance(command, str) else ""
    try:
        result = _timing(output)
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
        if "bun test" in cmd or re.search(r"\bbun\b.*\btest\b", cmd):  # " 12 pass" / " 1 fail" summary lines
            for label, key in (("pass", "passed"), ("fail", "failed")):
                n = re.findall(rf"^\s*(\d+) {label}\s*$", output, re.M)
                if n:
                    result[key] = int(n[-1])
        if "vitest" in cmd or "jest" in cmd:  # "Tests  1 failed | 12 passed (13)" / "Tests: 1 failed, 12 passed, 13 total"
            line = re.findall(r"^\s*Tests:?\s+(.*)$", output, re.M)
            if line:
                for n, label in re.findall(r"(\d+) (passed|failed)\b", line[-1]):
                    result[label] = int(n)
        if re.search(r"\bnode\b.*--test|tsx --test|npm (run )?test|npm test", cmd):  # TAP: "# pass 152" / "# fail 0"
            for label, key in (("pass", "passed"), ("fail", "failed")):
                n = re.findall(rf"^# {label} (\d+)\s*$", output, re.M)
                if n:
                    result[key] = int(n[-1])
        if "cargo" in cmd:
            suites = re.findall(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed;", output, re.M)
            if suites:
                result.update(passed=sum(int(p) for p, _ in suites), failed=sum(int(f) for _, f in suites))
        if "go test" in cmd:
            packages = re.findall(r"^(ok|FAIL)[ \t]+\S+", output, re.M)
            if packages:
                result.update(packages_passed=packages.count("ok"), packages_failed=packages.count("FAIL"))
        return result
    except (ValueError, OverflowError):
        return {}
