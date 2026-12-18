"""Formal property checks for Weft's hard blocks, with yosys + yosys-smtbmc (z3 or yices).

Each check is a wrapper in formal/*.sv around one RTL block from src/. Modes:
  prove K : k-induction (base case K steps + inductive step K) -> holds forever
  bmc D   : bounded model check, every input sequence up to D cycles
  cover D : each cover() must be reachable within D cycles (guards against vacuous checks)

usage: python formal/run.py [name ...]      (no names: all checks)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OUT = ROOT / "build" / "formal"

CHECKS = [
    # name,          wrapper,             rtl,              defines,   [(mode, steps)]
    ("fifo_flags",  "fifo_props.sv",   ["weft_fifo.v"],   [],          [("prove", 4)]),
    ("fifo_order",  "fifo_props.sv",   ["weft_fifo.v"],   ["ORDER"],   [("bmc", 12), ("cover", 10)]),
    ("timer",       "timer_props.sv",  ["weft_timer.v"],  [],          [("bmc", 30), ("cover", 20)]),
    ("serdes",      "serdes_props.sv", ["weft_serdes.v"], [],          [("prove", 2)]),
    ("cfgmem",      "cfgmem_props.sv", ["weft_cfgmem.v"], [],          [("bmc", 16), ("cover", 12)]),
]


def solver():
    for s in ("yices", "z3", "boolector", "bitwuzla"):
        if shutil.which(s if s != "yices" else "yices-smt2"):
            return s
    raise SystemExit("no SMT solver found (install yices or z3)")


def run(name, wrapper, rtl, defines, steps, slv):
    d = OUT / name
    d.mkdir(parents=True, exist_ok=True)
    top = Path(wrapper).stem
    files = " ".join([str(ROOT / "formal" / wrapper)] + [str(SRC / f) for f in rtl])
    defs = " ".join(f"-D{x}" for x in defines)
    ys = (f"read_verilog -formal -DFORMAL {defs} {files}\n"
          f"prep -top {top}\nasync2sync\ndffunmap\nwrite_smt2 -wires {d / 'model.smt2'}\n")
    (d / "model.ys").write_text(ys)
    r = subprocess.run(["yosys", "-q", "-s", str(d / "model.ys")], capture_output=True, text=True)
    if r.returncode:
        return [(name, "yosys", False, r.stdout[-1500:] + r.stderr[-1500:])]
    res = []
    for mode, k in steps:
        args = ["yosys-smtbmc", "-s", slv, "--presat", "-t", str(k)]
        if mode == "cover":
            jobs = [("cover", args + ["-c"])]
        elif mode == "bmc":
            jobs = [("bmc", args)]
        else:
            jobs = [("base", args), ("induction", args + ["-i"])]
        for label, a in jobs:
            t = time.time()
            p = subprocess.run(a + ["--dump-vcd", str(d / f"{label}.vcd"), str(d / "model.smt2")],
                               capture_output=True, text=True)
            ok = p.returncode == 0 and "Status: PASSED" in p.stdout
            res.append((name, f"{label} {k}", ok, "" if ok else p.stdout[-1500:]))
            print(f"  {name:12s} {label:9s} {k:3d}  {'PASS' if ok else 'FAIL'}  {time.time() - t:5.1f}s",
                  flush=True)
    return res


def main(argv):
    slv = solver()
    sel = [c for c in CHECKS if not argv or c[0] in argv]
    print(f"solver: {slv}")
    allres = []
    for c in sel:
        allres += run(*c, slv)
    bad = [r for r in allres if not r[2]]
    for name, what, _, log in bad:
        print(f"\nFAIL {name} {what}\n{log}")
    print(f"\n{len(allres) - len(bad)}/{len(allres)} formal jobs passed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
