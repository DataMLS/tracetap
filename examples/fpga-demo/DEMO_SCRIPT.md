# Launch Video Storyboard — FPGA Timing Closure → Verified RL Task (45–60s)

A crisp 55-second terminal + browser recording showing `tracetap` turning a real Lattice iCE40-HX8K FPGA timing-closure session into a replay-verified, mutation-tested RL task + Harbor bundle.

## Prep (before hitting Record)

- Terminal: 120×34, dark theme, 16–18pt monospace font (`JetBrains Mono` / `SF Mono`).
- Pre-check tools: `iverilog`, `vvp`, `verilator`, `yosys`, `tracetap`.
- Optional clean slate: `rm -rf /tmp/tracetap-fpga-demo`.

---

## Beat-by-Beat Storyboard

### 0:00 – 0:12 | Beat 1 — The Failing FPGA Timing Baseline
**On screen:** Standalone repo (`/tmp/tracetap-fpga-demo/repo`) containing `rtl/fir8_axis.v` (8-tap signed FIR filter).
```bash
make sim
# PASS: fir8_axis functional testbench (90/90 samples matched)

make timing
# Critical path: 13 SB_LUT4 + 20 SB_CARRY (22.890 ns)
# WNS: -2.890 ns
# Max frequency for clock 'clk': 43.69 MHz (FAIL at 50.00 MHz)
```
**Caption / Voiceover:**
> *"Functional sim passes, but our 8-tap iCE40 FIR filter misses 50 MHz timing by 2.89 ns. `tracetap` is capturing the agent session in the background."*

---

### 0:12 – 0:26 | Beat 2 — Agent Pipelining Fix & Timing Closure
**On screen:** Show the agent's diff (`git apply solution/pipeline_fix.patch` or live Claude Code / Codex session) inserting a pipeline register stage (`s01_r..s67_r`) + `pipe_valid` latency alignment in `rtl/fir8_axis.v`, then re-running both checks:
```bash
make sim
# PASS: fir8_axis functional testbench (90/90 samples matched)

make timing
# Critical path: 7 SB_LUT4 + 16 SB_CARRY (13.590 ns)
# WNS: +6.410 ns
# Max frequency for clock 'clk': 73.58 MHz (PASS at 50.00 MHz)
# All user specified timing constraints are met.
```
**Caption / Voiceover:**
> *"The agent pipelines the pairwise tap sums and aligns `out_valid`. Sim stays green (`PASS_TO_PASS`), and timing closes at 73.58 MHz (`WNS: +6.410 ns`)."*

---

### 0:26 – 0:38 | Beat 3 — Export RL Task + Harbor Benchmark Bundle
**On screen:**
```bash
tracetap tasks --out /tmp/tracetap-fpga-demo/traces --harbor /tmp/tracetap-fpga-demo/harbor
```
**Highlight in terminal:**
- `1 task(s) from 1 session(s) -> .../tasks/tasks.jsonl`
- `1 fail→pass (make timing, pass_if: wns_ns >= 0), 1 pass→pass (make sim)`
- `Harbor task folders -> /tmp/tracetap-fpga-demo/harbor`

**Caption / Voiceover:**
> *"One command turns that session into a Harbor RL task — automatically extracting `WNS`, `Fmax`, cell counts, and `pass_if: wns_ns >= 0`."*

---

### 0:38 – 0:50 | Beat 4 — Paired Replay + Mutation Probes (Tier 1–3 QA)
**On screen:**
```bash
tracetap tasks qa --out /tmp/tracetap-fpga-demo/traces --replay --probes --yes
```
**Highlight in terminal:**
```text
✓ tt-4a0d58b77f-fpga-fir8-timing-closure  verified: fails at the start, passes with the reference patch
✓ tt-4a0d58b77f-fpga-fir8-timing-closure  pass
    · Replay: doing nothing fails the target checks; the reference solution passes them.
    · Mutation score: 5/5 killed (100%)
```
**Caption / Voiceover:**
> *"`tracetap tasks qa` replays both controls in fresh workdirs and mutates the RTL patch — 5 of 5 mutants killed, 100% mutation score."*

---

### 0:50 – 0:58 | Beat 5 — Local Trace Viewer
**On screen:** Switch to browser (`http://127.0.0.1:8765`) after running:
```bash
tracetap view --out /tmp/tracetap-fpga-demo/traces
```
Show the session timeline, `make sim` / `make timing` tool runs, `WNS: -2.890 ns → +6.410 ns` delta, and the verified QA badge.

**Closing Card / Voiceover:**
> *"Real hardware engineering sessions → verified RL tasks. `pip install tracetap`."*

---

## One-Command Dry Run

Run the entire flow end-to-end (~17s on Apple Silicon) before recording:
```bash
./examples/fpga-demo/demo.sh
```
