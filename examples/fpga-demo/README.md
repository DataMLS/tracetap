# FPGA Timing-Closure Demo (`fir8_axis`)

A self-contained, real RTL project demonstrating how `tracetap` turns an FPGA timing-closure session into a replay-verified, mutation-tested RL task + Harbor bundle.

## What's Inside

- `rtl/fir8_axis.v` — 8-tap signed low-pass FIR filter with streaming `in_valid` / `out_valid` handshake targeting Lattice iCE40-HX8K @ 50.0 MHz (`20.0 ns`). Baseline computes all 8 tap products and the 8-way adder tree in one clock cycle (passes functional sim, fails 50 MHz timing).
- `tb/tb_fir8_axis.v` — Self-checking Icarus Verilog testbench (90 samples: impulse response, step DC gain, signed negative/alternating with valid bubbles, and 64-sample PRBS burst).
- `scripts/timing_check.py` — Static timing analyzer over the Yosys `synth_ice40` JSON netlist (`SB_LUT4`, `SB_CARRY`, `SB_DFF*`), printing `WNS`, `TNS`, `Max frequency`, and cell counts.
- `solution/pipeline_fix.patch` — Reference fix inserting a pipeline register stage (`s01_r..s67_r`) and 1-cycle `pipe_valid` latency alignment.
- `Makefile` — Targets: `make sim`, `make lint`, `make synth`, `make timing`, `make pnr`, `make clean`.
- `demo.sh` — Runs the full end-to-end flow in `/tmp/tracetap-fpga-demo` (baseline → patch → trace capture → `tracetap tasks --harbor` → `tracetap tasks qa --replay --probes --yes`).
- `DEMO_SCRIPT.md` — 45–60s launch video recording storyboard.

## Prerequisites

Required open-source EDA tools (macOS Homebrew):
```bash
brew install icarus-verilog verilator yosys
```

Optional full place-and-route (`make pnr` with `nextpnr-ice40`):
```bash
brew tap YosysHQ/oss-cad-suite && brew install --cask oss-cad-suite
```

## Quickstart

Run the full end-to-end demo (~17s):
```bash
./examples/fpga-demo/demo.sh
```

Then inspect the captured trace and QA report in your browser:
```bash
tracetap view --out /tmp/tracetap-fpga-demo/traces
```

Or run the RTL targets directly in this directory:
```bash
cd examples/fpga-demo
make sim      # PASS: 90/90 samples matched
make timing   # FAIL: WNS -2.890 ns (43.69 MHz < 50.00 MHz)
```
