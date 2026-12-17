"""Compile a design, then run the fabric-vs-reference lockstep simulation.

usage: python -m weft.lockstep designs/uart.v --top uart [-P DIV=8] [--seeds 3] [--cycles N]
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from weft.arch import Arch  # type: ignore
    from weft.pnr import compile_design  # type: ignore
    from weft.refnet import write_ref  # type: ignore
else:
    from .arch import Arch
    from .pnr import compile_design
    from .refnet import write_ref

ROOT = Path(__file__).resolve().parents[2]
HW = ["weft_fabric.v", "weft_ble.v", "weft_timer.v", "weft_serdes.v"]


def run(src, top, params, seeds=3, cycles=20000, pchg=64, outdir=None, quiet=False):
    outdir = Path(outdir or ROOT / "build" / f"{top}_lockstep")
    arch = Arch().build()
    frames, rep, d, pl = compile_design(src, top, outdir, arch=arch, params=params)
    shutil.copy(outdir / f"{top}.bit.hex", outdir / "bitstream.hex")
    write_ref(outdir / f"{top}.json", top, arch, outdir / "ref_fabric.v")
    srcs = [str(ROOT / "test/fabric/tb_lockstep.v"), str(outdir / "ref_fabric.v")] + \
           [str(ROOT / "src" / f) for f in HW]
    if shutil.which("verilator"):
        subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-lint", "-Wno-style",
                        "-O3", "--x-assign", "fast", "--x-initial", "fast", "-I" + str(ROOT / "src"),
                        "--top-module", "tb_lockstep", "-Mdir", str(outdir / "vl"), "-o", "simv"] + srcs,
                       check=True, capture_output=True)
        sim = [str(outdir / "vl" / "simv")]
    else:
        exe = outdir / "sim.vvp"
        subprocess.run(["iverilog", "-g2005", "-I", str(ROOT / "src"), "-o", str(exe)] + srcs, check=True)
        sim = ["vvp", "-n", str(exe)]
    results = []
    for s in range(1, seeds + 1):
        r = subprocess.run(sim + [f"+seed={s}", f"+cycles={cycles}", f"+pchg={pchg}"],
                           cwd=outdir, capture_output=True, text=True)
        m = re.search(r"RESULT errors=(\d+) cycles=(\d+) pops=(\d+) pushes=(\d+) out_toggles=(\d+)", r.stdout)
        if not m:
            raise RuntimeError(r.stdout[-2000:] + r.stderr[-2000:])
        res = dict(zip(["errors", "cycles", "pops", "pushes", "toggles"], map(int, m.groups())))
        results.append(res)
        if not quiet:
            print(f"  seed {s}: {res}" + ("" if res["errors"] == 0 else "\n" + r.stdout[:1500]))
    return rep, results


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("src", nargs="+")
    ap.add_argument("--top", required=True)
    ap.add_argument("-P", action="append", default=[])
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--cycles", type=int, default=20000)
    ap.add_argument("--pchg", type=int, default=64)
    a = ap.parse_args(argv)
    rep, res = run(a.src, a.top, dict(kv.split("=", 1) for kv in a.P), a.seeds, a.cycles, a.pchg)
    bad = sum(r["errors"] for r in res)
    print(f"{a.top}: {rep['bles_used']}/{rep['bles_total']} BLEs, lockstep "
          f"{'PASS' if bad == 0 else 'FAIL'} ({bad} mismatching cycles over {len(res)} seeds)")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
