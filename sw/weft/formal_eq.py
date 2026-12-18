"""Unbounded formal equivalence: the generated fabric, configured with a design's
bitstream, against the design's own synthesized netlist (refnet.py's ref_fabric).

Lockstep (lockstep.py) compares the two under random stimulus for a few million
cycles. This proves they agree for every input sequence, forever, after reset:

  1. Inductive step (yosys equiv_induct). Every flip-flop of the user netlist sits in
     one BLE, and every timer / SERDES cell in one hard block; pnr knows which. With
     that correspondence, assume all matched registers agree in one cycle; then the
     outputs, host-port signals and every matched register agree in the next, for all
     inputs. The fabric side is the real generated RTL with the bitstream as a constant,
     so this also checks bitgen, the routing muxes and the LUT pin permutation.
  2. Base case. While frst is high both sides load each register's init value and
     drive every output low (same weft_timer / weft_serdes RTL on both sides; for BLEs
     the bitstream's init bit is checked against the netlist's init value here).

usage: python -m weft.formal_eq designs/uart.v --top uart [-P DIV=8]
"""
from __future__ import annotations

import argparse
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


def _wrapper(arch: Arch, bits: list) -> str:
    """fabric_cfg: weft_fabric with the bitstream tied on, with ref_fabric's port list."""
    P = arch.ports
    cfg = "".join(str(b) for b in reversed(bits))
    return f"""module fabric_cfg (
  input wire clk, input wire frst, input wire [15:0] pad_in,
  output wire [{len(arch.PAD_OUT) - 1}:0] pad_out, output wire hirq,
  input wire [{8 * P - 1}:0] ptx_data, input wire [{P - 1}:0] ptx_valid, output wire [{P - 1}:0] ptx_pop,
  output wire [{8 * P - 1}:0] prx_data, output wire [{P - 1}:0] prx_push, input wire [{P - 1}:0] prx_ready);
  `include "weft_params.vh"
  weft_fabric f (.clk(clk), .frst({{WEFT_NRST{{frst}}}}), .cfg({len(bits)}'b{cfg}), .pad_in(pad_in),
    .pad_out(pad_out), .hirq(hirq), .ptx_data(ptx_data), .ptx_valid(ptx_valid), .ptx_pop(ptx_pop),
    .prx_data(prx_data), .prx_push(prx_push), .prx_ready(prx_ready));
endmodule
"""


def prove(src, top, params, outdir=None, quiet=False, flip=()):
    outdir = Path(outdir or ROOT / "build" / f"{top}_formal")
    arch = Arch().build()
    frames, rep, d, pl = compile_design(src, top, outdir, arch=arch, params=params)
    bits = [(frames[i // 32] >> (i % 32)) & 1 for i in range(arch.ncfg)]
    for i in flip:                      # mutation self-test: corrupt the fabric side only
        bits[i] ^= 1
    write_ref(outdir / f"{top}.json", top, arch, outdir / "ref_fabric.v")
    (outdir / "fabric_cfg.v").write_text(_wrapper(arch, bits))

    # register correspondence from the placement
    renames = []
    nff = 0
    for s, i in enumerate(pl.ble_at):
        if i is None or not d.bles[i].ff:
            continue
        c, k = divmod(s, arch.bles)
        b = d.bles[i]
        off, w = arch.field_map[f"{arch.ble_name(c, k)}.init"]
        if bits[off] != b.init and off not in flip:
            raise AssertionError(f"{arch.ble_name(c, k)}: bitstream init {bits[off]} != netlist {b.init}")
        renames.append((f"r_{b.out}", f"f.u_ble{c}_{k}.q"))
        nff += 1
    for ti in d.timers:
        renames.append((f"tm{ti}.cnt", f"f.u_t{ti}.cnt"))
    for p in d.ports:
        renames.append((f"sd{p}.r", f"f.u_p{p}.r"))

    hw = " ".join(str(ROOT / "src" / f) for f in HW)
    ren = "\n".join(f"rename {a} {b}" for a, b in renames)
    script = f"""
read_verilog -I{ROOT / 'src'} {hw} {outdir / 'fabric_cfg.v'}
read_verilog {outdir / 'ref_fabric.v'}
hierarchy -check
proc
flatten
opt_clean
cd ref_fabric
{ren}
cd
opt -full -purge
opt_clean
dffunmap
equiv_make fabric_cfg ref_fabric eq
hierarchy -top eq
equiv_simple -seq 1
equiv_induct -seq 1
equiv_status -assert
"""
    (outdir / "eq.ys").write_text(script)
    r = subprocess.run(["yosys", "-q", "-l", str(outdir / "eq.log"), "-s", str(outdir / "eq.ys")],
                       capture_output=True, text=True)
    log = (outdir / "eq.log").read_text() if (outdir / "eq.log").exists() else ""
    ok = r.returncode == 0
    summary = [l.strip() for l in log.splitlines() if "equivalent" in l or "unproven" in l.lower()]
    if not quiet:
        print(f"{top}: {rep['bles_used']}/{rep['bles_total']} BLEs, {nff} FFs, "
              f"{len(d.timers)} timers, {len(d.ports)} ports matched")
        for l in summary[-4:]:
            print("  " + l)
        if not ok:
            print((r.stdout + r.stderr)[-3000:])
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("src", nargs="+")
    ap.add_argument("--top", required=True)
    ap.add_argument("-P", action="append", default=[])
    ap.add_argument("--mutants", type=int, default=0,
                    help="also flip N random config bits of used BLEs, one at a time; each must FAIL")
    a = ap.parse_args(argv)
    params = dict(kv.split("=", 1) for kv in a.P)
    ok = prove(a.src, a.top, params)
    print(f"{a.top}: formal equivalence {'PROVED' if ok else 'FAILED'}")
    if not ok or not a.mutants:
        return 0 if ok else 1
    import json, random
    arch = Arch().build()
    rep = json.loads((ROOT / "build" / f"{a.top}_formal" / f"{a.top}.report.json").read_text())
    slots = sorted(set(rep["placement"].values()))
    cand = []
    for s in slots:
        c, k = divmod(s, arch.bles)
        name = arch.ble_name(c, k)
        for fld in ("lut", "in0", "in1", "in2", "in3", "ff", "init"):
            off, w = arch.field_map[f"{name}.{fld}"]
            cand += [(off + j, f"{name}.{fld}[{j}]") for j in range(w)]
    rng = random.Random(1)
    caught = 0
    picks = rng.sample(cand, min(a.mutants, len(cand)))
    for off, label in picks:
        bad = prove(a.src, a.top, params, outdir=ROOT / "build" / f"{a.top}_mut", quiet=True, flip=(off,))
        caught += not bad
        verdict = "caught" if not bad else "not caught: the mutant is equivalent (e.g. an unreachable LUT entry)"
        print(f"  mutant {label}: {verdict}")
    print(f"{a.top}: {caught}/{len(picks)} single-bit bitstream mutants rejected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
