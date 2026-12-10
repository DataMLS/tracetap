import pytest

from test_tasks import Session
from test_tracetap import env  # noqa: F401
from tracetap import config, metrics, tasks


@pytest.mark.parametrize("cmd,out,expected", [
    ("vivado", "WNS: -0.118 ns  TNS: -4.912 ns  Failing endpoints: 61",
     {"wns_ns": -0.118, "tns_ns": -4.912, "failing_endpoints": 61}),
    ("vivado", "WNS(ns)  TNS(ns) TNS Failing Endpoints  TNS Total Endpoints\n  ------- --------\n"
     "  +0.041  0.0  0  55\nAll user specified timing constraints are met.",
     {"wns_ns": 0.041, "tns_ns": 0.0, "failing_endpoints": 0, "timing_met": True}),
    ("yosys -p stat", "   Number of cells:  931\n", {"cells": 931}),
    ("yosys", "    178 cells\n", {"cells": 178}),
    ("pytest", "=== 1 failed, 5 passed, 2 errors in 0.42s ===", {"failed": 1, "passed": 5, "errors": 2}),
    ("cargo test", "test result: ok. 3 passed; 0 failed;\ntest result: FAILED. 1 passed; 2 failed;", {"passed": 4, "failed": 2}),
    ("go test ./...", "ok  acme/lib 0.1s\nFAIL  acme/app 0.2s\nFAIL", {"packages_passed": 1, "packages_failed": 1}),
    ("pytest", "Test case named '4 passed' failed to load", {}),
    ("", None, {}),
])
def test_extract(cmd, out, expected):
    assert metrics.extract(cmd, out) == expected


def test_metrics_join_and_feedback(env):
    s = Session()
    s.you("Improve timing in top.v until it meets its constraints")
    s.run("vivado", "WNS: -0.118 ns", err=True)
    s.run("vivado", "WNS: -0.030 ns", err=True)
    s.run("vivado", "WNS: +0.012 ns")
    s.you("actually, check the fast corner")
    s.run("vivado", "WNS: +0.041 ns")
    s.you("keep the clocks")
    s.you("[Request interrupted by user]")
    s.you("use the original netlist")
    s.you("nice!")
    s.run("make", "fatal", err=True)
    s.write(repo_root="/local/repo")
    (task,), _ = tasks.collect(config.load().out)
    c, = task["FAIL_TO_PASS"]
    assert c["metrics"] == {"start": {"wns_ns": -0.118}, "end": {"wns_ns": 0.041}}
    assert c["pass_if"] == {"metric": "wns_ns", "op": ">=", "value": 0}
    assert task["reward"]["shaped"] == [{"cmd": "vivado", "metric": "wns_ns", "start": -0.118, "end": 0.041}]
    assert task["environment"]["repo_root"] == "/local/repo"
    judge = task["judge"]
    assert judge["trust"] == "low" and judge["signals"] == {
        "interruptions": 1, "corrections": 2, "committed": False, "ended_with_error": True}
    assert [(r["turn"], r["kind"]) for r in judge["rubric"]] == [
        (1, "correction"), (2, "requirement"), (4, "correction"), (5, "approval")]


def test_javascript_runners():
    assert metrics.extract("bun test src/x.test.ts", "bun test v1.2\n\n 12 pass\n 1 fail\n 31 expect() calls\n") == {"passed": 12, "failed": 1}
    assert metrics.extract("npx vitest run", " Test Files  1 failed | 3 passed (4)\n      Tests  1 failed | 12 passed (13)\n") == {"failed": 1, "passed": 12}
    assert metrics.extract("npx jest", "Tests:       2 failed, 40 passed, 42 total\n") == {"failed": 2, "passed": 40}
    assert metrics.extract("npm test -w api", "# tests 163\n# pass 152\n# fail 0\n") == {"passed": 152, "failed": 0}
    assert metrics.extract("bun test", "error: script not found") == {}
