import json

import pytest

from test_tasks import Session
from test_tracetap import env  # noqa: F401
from tracetap import config, metrics, schema, tasks, toolruns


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
    # npm / pnpm / yarn test matching Jest, Vitest, and Mocha output
    assert metrics.extract("npm test", "Tests:       2 failed, 40 passed, 42 total\n") == {"failed": 2, "passed": 40}
    assert metrics.extract("pnpm test", " Test Files  1 failed | 3 passed (4)\n      Tests  1 failed | 12 passed (13)\n") == {"failed": 1, "passed": 12}
    assert metrics.extract("yarn test", "\n  14 passing (210ms)\n  2 failing\n") == {"passed": 14, "failed": 2}
    assert metrics.extract("npx mocha", "\n  9 passing (50ms)\n") == {"passed": 9}


def test_ansi_stripping():
    colored_pytest = "\x1b[32m=== 5 passed, 1 failed in 0.12s ===\x1b[0m"
    assert metrics.extract("pytest", colored_pytest) == {"passed": 5, "failed": 1}
    colored_vitest = "\x1b[1mTests\x1b[22m  \x1b[31m1 failed\x1b[39m | \x1b[32m12 passed\x1b[39m (13)"
    assert metrics.extract("npm test", colored_vitest) == {"failed": 1, "passed": 12}
    osc_bel = "\x1b]8;;file:///tmp/t.py\x07t.py\x1b]8;;\x07\n=== 3 passed in 0.01s ==="
    assert metrics.extract("pytest", osc_bel) == {"passed": 3}
    osc_st = "\x1b]0;title\x1b\\WNS: -0.25 ns"
    assert metrics.extract("vivado", osc_st) == {"wns_ns": -0.25}


def test_timing_gating_and_eda_metrics():
    # _timing must NOT run on non-EDA test runners
    for cmd in ("pytest", "jest", "vitest", "cargo test", "go test ./..."):
        assert "wns_ns" not in metrics.extract(cmd, "WNS: -0.5 ns\nTNS: -2.0 ns")
    assert "wns_ns" not in metrics.extract("pytest -k vivado", "WNS: -0.5 ns", category="test")
    # _timing runs on EDA tools, make, or category="eda"
    assert metrics.extract("custom_flow.sh", "WNS: -0.15 ns", category="eda") == {"wns_ns": -0.15}
    assert metrics.extract("make synth", "WNS: -0.15 ns") == {"wns_ns": -0.15}
    # Hold slack (WHS/THS) inline and in Vivado table
    assert metrics.extract(
        "vivado", "WNS: -0.118 ns  TNS: -4.912 ns  WHS: 0.052 ns  THS: 0.0 ns"
    ) == {"wns_ns": -0.118, "tns_ns": -4.912, "whs_ns": 0.052, "ths_ns": 0.0}
    vivado_table = (
        "WNS(ns)  TNS(ns) TNS Failing Endpoints  TNS Total Endpoints  WHS(ns)  THS(ns)\n"
        "-------  ------- ---------------------  -------------------  -------  -------\n"
        "  0.041      0.0                     0                   55    0.112      0.0\n"
    )
    assert metrics.extract("vivado", vivado_table) == {
        "wns_ns": 0.041, "tns_ns": 0.0, "failing_endpoints": 0, "whs_ns": 0.112, "ths_ns": 0.0
    }
    # OpenSTA / OpenROAD
    assert metrics.extract("openroad flow.tcl", "wns -0.45\ntns -12.34\nwhs 0.08\nths 0.0\n") == {
        "wns_ns": -0.45, "tns_ns": -12.34, "whs_ns": 0.08, "ths_ns": 0.0
    }
    assert metrics.extract("opensta report.tcl", "wns max -0.22\ntns max -1.50\n") == {
        "wns_ns": -0.22, "tns_ns": -1.50
    }
    # nextpnr
    assert metrics.extract(
        "nextpnr-ice40 --hx8k", "Info: Max frequency for clock 'clk': 123.45 MHz (PASS at 100.00 MHz)\n"
    ) == {"fmax_mhz": 123.45}


@pytest.mark.parametrize("cmd,out,expected", [
    ("cargo nextest run", "Summary [   0.421s] 15 tests run: 14 passed, 1 failed, 0 skipped\n", {"passed": 14, "failed": 1}),
    ("cargo nextest run", "Summary [   0.100s] 8 tests run: 8 passed, 0 skipped\n", {"passed": 8}),
    ("python -m unittest", "Ran 12 tests in 0.045s\n\nOK\n", {"passed": 12, "failed": 0}),
    ("python3 -m unittest discover", "Ran 10 tests in 0.123s\n\nFAILED (failures=2, errors=1, skipped=1)\n",
     {"passed": 6, "failed": 2, "errors": 1}),
    ("ctest --output-on-failure", "80% tests passed, 2 tests failed out of 10\n", {"passed": 8, "failed": 2}),
    ("make SIM=verilator", "** TESTS=10 PASS=8 FAIL=2 SKIP=0 **\n", {"passed": 8, "failed": 2}),
    ("vcs -R", "--- UVM Report Summary ---\nUVM_ERROR :    2\nUVM_FATAL :    1\n", {"uvm_errors": 2, "uvm_fatals": 1}),
    ("sby -f design.sby", "SBY 12:00:00 [bmc] DONE (PASS, rc=0)\nSBY 12:00:05 [prove] DONE (FAIL, rc=2)\n",
     {"passed": 1, "failed": 1}),
])
def test_additional_parsers(cmd, out, expected):
    assert metrics.extract(cmd, out) == expected


@pytest.mark.parametrize("cmd,expected_tools", [
    # Wrapper options with separate arguments
    ("sudo -u root pytest -q", [("pytest", "test")]),
    ("timeout -s KILL -k 5 60 pytest", [("pytest", "test")]),
    ("env -u PYTHONPATH -C /tmp FOO=1 pytest", [("pytest", "test")]),
    ("nice -n 10 make -j4", [("make", "build")]),
    ("stdbuf -o L -e 0 pytest", [("pytest", "test")]),
    ("npx -p vitest vitest run", [("js test", "test")]),
    # Runner flags before/after run or exec
    ("uv run --no-sync pytest", [("pytest", "test")]),
    ("uv --directory pkg run pytest", [("pytest", "test")]),
    ("poetry -C pkg run pytest", [("pytest", "test")]),
    ("conda run -n myenv pytest", [("pytest", "test")]),
    ("pnpm exec vitest run", [("js test", "test")]),
    ("yarn exec jest", [("js test", "test")]),
    ("npm exec mocha", [("js test", "test")]),
    ("nix develop -c pytest", [("pytest", "test")]),
    ("bundle exec make", [("make", "build")]),
    # Python flags before -m
    ("python -u -m pytest", [("pytest", "test")]),
    ("python3 -W ignore -m pytest tests/", [("pytest", "test")]),
    ("python3 -W ignore -m unittest discover", [("unittest", "test")]),
    # Leading shell keywords
    ("if pytest -q; then echo ok; fi", [("pytest", "test")]),
    ("! cargo test", [("cargo test", "test")]),
    ("while ! pytest; do echo retry; done", [("pytest", "test")]),
    # Global flags before subcommands
    ("cargo +nightly test", [("cargo test", "test")]),
    ("cargo -q test", [("cargo test", "test")]),
    ("npm --prefix web test", [("js test", "test")]),
    ("pnpm --filter app test", [("js test", "test")]),
    ("bazel --output_base=/tmp/b test //...", [("bazel test", "test")]),
    ("go -C pkg test ./...", [("go test", "test")]),
    # Newly added tools
    ("node --test test/app.test.js", [("js test", "test")]),
    ("tsx --test test/app.test.ts", [("js test", "test")]),
    ("deno test", [("deno test", "test")]),
    ("npx playwright test", [("playwright", "test")]),
    ("ruff check .", [("ruff", "lint")]),
    ("mypy src/", [("mypy", "lint")]),
    ("pyright", [("pyright", "lint")]),
    ("tsc --noEmit", [("tsc", "lint")]),
    ("eslint .", [("eslint", "lint")]),
    ("biome check .", [("biome", "lint")]),
    ("cargo +nightly clippy", [("cargo clippy", "lint")]),
    ("cargo check", [("cargo check", "build")]),
    ("go build ./...", [("go build", "build")]),
    ("go vet ./...", [("go vet", "lint")]),
    ("just test", [("just", "build")]),
    ("meson compile -C build", [("meson", "build")]),
    ("mvn test", [("gradle/maven", "test")]),
    ("./gradlew clean test", [("gradle/maven", "test")]),
    ("vitis_hls -f run.tcl", [("vitis", "eda")]),
    ("slang top.sv", [("verilog-lint", "eda")]),
    ("cocotb", [("cocotb", "eda")]),
    ("fusesoc run core", [("fusesoc", "eda")]),
    ("opensta script.tcl", [("opensta", "eda")]),
    ("klayout -b -r drc.drc", [("klayout", "eda")]),
    ("ngspice -b circuit.sp", [("ngspice", "eda")]),
])
def test_toolruns_classify(cmd, expected_tools):
    tools, _ = toolruns._classify(cmd)
    assert tools == expected_tools


def test_toolruns_exit_re_guard():
    steps = [
        {"kind": schema.TOOL_CALL, "tool_call_id": "c1", "tool_input": json.dumps({"command": "pytest"})},
        {"kind": schema.TOOL_RESULT, "tool_call_id": "c1", "is_error": False,
         "tool_output": "test_handles_failure: expected exit code 1\n=== 1 passed in 0.01s ==="},
        {"kind": schema.TOOL_CALL, "tool_call_id": "c2", "tool_input": json.dumps({"command": "pytest"})},
        {"kind": schema.TOOL_RESULT, "tool_call_id": "c2", "is_error": True,
         "tool_output": "Command failed with exit code 1"},
    ]
    runs = toolruns.build_tool_runs("s1", "claude", steps, None)
    assert runs[0]["is_error"] is False and runs[0]["exit_code"] is None
    assert runs[1]["is_error"] is True and runs[1]["exit_code"] == 1
