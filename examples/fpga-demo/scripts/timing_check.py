#!/usr/bin/env python3
"""Static timing analysis (STA) on a Yosys iCE40 JSON netlist.

Computes the worst-case register-to-register combinational path across
SB_LUT4 and SB_CARRY cells using Lattice iCE40-HX8K delay estimates,
prints a standard timing report (WNS, TNS, Fmax, cell counts), and exits
non-zero if timing fails to meet the target clock frequency.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from pathlib import Path

# Lattice iCE40-HX8K typical stage delays (ns)
T_CLK2Q_NS = 0.540  # SB_DFF* CLK -> Q
T_SETUP_NS = 0.500  # SB_DFF* D setup
T_LUT4_NS = 1.450   # SB_LUT4 + local/span routing
T_CARRY_NS = 0.150  # SB_CARRY CI -> CO dedicated carry chain

COMB_TYPES = {"SB_LUT4", "SB_CARRY"}


def cell_delay(ctype: str) -> float:
    if ctype == "SB_LUT4":
        return T_LUT4_NS
    if ctype == "SB_CARRY":
        return T_CARRY_NS
    return 0.0


def analyze(json_path: Path, top: str, target_mhz: float) -> tuple[dict, bool]:
    data = json.loads(json_path.read_text())
    modules = data.get("modules", {})
    if top not in modules:
        raise SystemExit(f"ERROR: top module '{top}' not found in {json_path}")

    cells = modules[top].get("cells", {})
    fanout: dict[int, list[str]] = defaultdict(list)
    dff_count = lut_count = carry_count = 0

    for cname, c in cells.items():
        ctype = c["type"]
        if ctype.startswith("SB_DFF"):
            dff_count += 1
        elif ctype == "SB_LUT4":
            lut_count += 1
        elif ctype == "SB_CARRY":
            carry_count += 1

        pdirs = c.get("port_directions", {})
        for pname, bits in c.get("connections", {}).items():
            if pdirs.get(pname, "input") != "output":
                for b in bits:
                    if isinstance(b, int):
                        fanout[b].append(cname)

    comb_cells = {n for n, c in cells.items() if c["type"] in COMB_TYPES}
    if not comb_cells:
        raise SystemExit("ERROR: netlist contains no combinational cells (SB_LUT4 / SB_CARRY)")

    indeg: dict[str, int] = defaultdict(int)
    adj: dict[str, list[str]] = defaultdict(list)
    for cname in comb_cells:
        c = cells[cname]
        pdirs = c.get("port_directions", {})
        for pname, bits in c.get("connections", {}).items():
            if pdirs.get(pname) == "output":
                for b in bits:
                    if isinstance(b, int):
                        for dst in fanout[b]:
                            if dst in comb_cells:
                                adj[cname].append(dst)
                                indeg[dst] += 1

    arrival = {n: T_CLK2Q_NS + cell_delay(cells[n]["type"]) for n in comb_cells}
    lut_depth = {n: (1 if cells[n]["type"] == "SB_LUT4" else 0) for n in comb_cells}
    carry_depth = {n: (1 if cells[n]["type"] == "SB_CARRY" else 0) for n in comb_cells}

    q = deque(n for n in comb_cells if indeg[n] == 0)
    while q:
        u = q.popleft()
        for v in adj[u]:
            cand = arrival[u] + cell_delay(cells[v]["type"])
            if cand > arrival[v]:
                arrival[v] = cand
                lut_depth[v] = lut_depth[u] + (1 if cells[v]["type"] == "SB_LUT4" else 0)
                carry_depth[v] = carry_depth[u] + (1 if cells[v]["type"] == "SB_CARRY" else 0)
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    worst = max(comb_cells, key=lambda n: arrival[n])
    max_delay_ns = arrival[worst] + T_SETUP_NS
    period_ns = 1000.0 / target_mhz
    wns_ns = period_ns - max_delay_ns
    tns_ns = min(0.0, wns_ns)
    fmax_mhz = 1000.0 / max_delay_ns
    passed = wns_ns >= 0.0

    report = {
        "cells": len(cells),
        "luts": lut_count,
        "carries": carry_count,
        "dffs": dff_count,
        "crit_luts": lut_depth[worst],
        "crit_carries": carry_depth[worst],
        "delay_ns": max_delay_ns,
        "wns_ns": wns_ns,
        "tns_ns": tns_ns,
        "fmax_mhz": fmax_mhz,
        "target_mhz": target_mhz,
    }
    return report, passed


def main() -> int:
    parser = argparse.ArgumentParser(description="Static timing check on Yosys iCE40 JSON netlist.")
    parser.add_argument("--json", required=True, type=Path, help="Path to synthesized Yosys JSON netlist")
    parser.add_argument("--top", default="fir8_axis", help="Top module name")
    parser.add_argument("--target-mhz", default=50.0, type=float, help="Target clock frequency in MHz")
    args = parser.parse_args()

    r, passed = analyze(args.json, args.top, args.target_mhz)
    status = "PASS" if passed else "FAIL"

    print(f"=== Lattice iCE40-HX8K Static Timing Summary ({args.top}) ===")
    print(f"Number of cells: {r['cells']}")
    print(f"  SB_LUT4:  {r['luts']}")
    print(f"  SB_CARRY: {r['carries']}")
    print(f"  SB_DFF*:  {r['dffs']}")
    print(f"Critical path: {r['crit_luts']} SB_LUT4 + {r['crit_carries']} SB_CARRY ({r['delay_ns']:.3f} ns)")
    print(f"WNS: {r['wns_ns']:+.3f} ns")
    print(f"TNS: {r['tns_ns']:.3f} ns")
    print(f"Max frequency for clock 'clk': {r['fmax_mhz']:.2f} MHz ({status} at {r['target_mhz']:.2f} MHz)")
    if passed:
        print("All user specified timing constraints are met.")
        return 0
    print(f"ERROR: Timing failed by {-r['wns_ns']:.3f} ns (target {r['target_mhz']:.2f} MHz).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
