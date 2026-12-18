"""Weft toolchain: Verilog -> bitstream.

  synth   yosys: flatten, map to LUT4 + DFF (+ DFFE whose enable is a timer tick),
          WEFT_TIMER / WEFT_SERDES kept as hard blocks
  pack    LUT+FF pairs into BLEs; insert buffer/constant BLEs where a sink needs one
  place   simulated annealing over BLE slots; cost = routing-infeasibility
  route   per cluster, exact bipartite matching of needed nets to input pins;
          global sinks select their driver from fixed candidates
  bitgen  config bits -> 32-bit frames

Usage: python -m weft.pnr design.v --top uart [-o build/uart]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from weft.arch import Arch  # type: ignore
else:
    from .arch import Arch

LIB = Path(__file__).resolve().parent / "lib"

YOSYS_SCRIPT = """
read_verilog -lib {lib}/prims_bb.v
read_verilog {defines} {src}
{chparam}
synth -top {top} -flatten -run begin:fine
opt -full
techmap
opt
dfflegalize -cell $_DFFE_PP_ 01 -cell $_DFF_P_ 01
select -set ticks t:WEFT_TIMER %co:+[tick] w:* %i
select -set tickff @ticks %co:+[E] t:$_DFFE_PP_ %i
dffunmap -ce-only t:$_DFFE_PP_ @tickff %d
abc -lut 4
opt_clean
setundef -zero
opt_clean
stat
write_json {out}
"""


class PnrError(Exception):
    pass


# ============================================================================ netlist
@dataclass
class BLE:
    name: str
    inputs: list            # nets (ints) feeding the LUT, len <= 4
    func: object            # callable(list[int bits in input order]) -> 0/1
    ff: bool = False
    init: int = 0
    ce: int = 0             # 0 always, t+1 = timer t tick
    out: int = -1           # net driven by this BLE
    src_desc: str = ""


@dataclass
class Design:
    bles: list = field(default_factory=list)
    timers: dict = field(default_factory=dict)    # t -> dict(period, phase, restart net, tick net, name)
    ports: dict = field(default_factory=dict)     # p -> dict(msb, load, shift, si, push nets, so/txv/rxr nets)
    sinks: dict = field(default_factory=dict)     # sink name -> net
    pad_in: dict = field(default_factory=dict)    # net -> pad source name
    stats: dict = field(default_factory=dict)


def run_yosys(src: list, top: str, out_json: Path, defines: list, params: dict | None = None) -> str:
    chp = "\n".join(f"chparam -set {k} {v} {top}" for k, v in (params or {}).items())
    script = YOSYS_SCRIPT.format(lib=LIB, src=" ".join(map(str, src)), top=top, out=out_json,
                                 defines=" ".join(f"-D{d}" for d in defines), chparam=chp)
    r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
    if r.returncode != 0:
        raise PnrError("yosys failed:\n" + r.stdout[-3000:] + r.stderr[-3000:])
    return r.stdout


def _bits_int(v) -> int:
    if isinstance(v, int):
        return v
    s = str(v)
    return int(s, 2) if set(s) <= {"0", "1"} else 0


def load_netlist(path: Path, top: str, arch: Arch) -> Design:
    js = json.loads(path.read_text())
    mod = js["modules"][top]
    d = Design()
    CONST = {"0": 0, "1": 1, "x": 0, "z": 0}

    def net(b):
        return ("c", CONST[b]) if isinstance(b, str) else b

    # ports
    clk_bits = set()
    for pname, p in mod["ports"].items():
        bits = p["bits"]
        if pname == "clk":
            clk_bits |= {b for b in bits if isinstance(b, int)}
            continue
        if p["direction"] == "input":
            if pname not in ("ui", "uio_in"):
                raise PnrError(f"unknown input port {pname!r} (use clk, ui, uio_in)")
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    d.pad_in[b] = f"{pname}{i}"
        else:
            if pname not in ("uo", "uio_out", "uio_oe"):
                raise PnrError(f"unknown output port {pname!r} (use uo, uio_out, uio_oe)")
            for i, b in enumerate(bits):
                name = f"{pname}{i}"
                if name == "uo7":
                    if b not in ("0", "x", "z"):
                        raise PnrError("uo[7] is the host MISO pin and cannot be driven")
                    continue
                d.sinks[name] = net(b)

    luts, ffs = {}, {}
    tcount = 0
    for cname, c in mod["cells"].items():
        t = c["type"]
        conn = {k: [net(b) for b in v] for k, v in c["connections"].items()}
        if t == "$lut":
            luts[cname] = dict(A=conn["A"], Y=conn["Y"][0], lut=_bits_int(c["parameters"]["LUT"]),
                               width=_bits_int(c["parameters"]["WIDTH"]))
        elif t in ("$_DFF_P_", "$_DFFE_PP_"):
            if conn["C"][0] not in clk_bits:
                raise PnrError(f"flip-flop {cname} is not clocked by clk")
            ffs[cname] = dict(D=conn["D"][0], Q=conn["Q"][0], E=conn.get("E", [None])[0])
        elif t == "WEFT_TIMER":
            ti = tcount
            tcount += 1
            if ti >= arch.timers:
                raise PnrError(f"design uses more than {arch.timers} timers")
            d.timers[ti] = dict(name=cname, period=_bits_int(c["parameters"].get("PERIOD", 0)) & 0xFFFF,
                                phase=_bits_int(c["parameters"].get("PHASE", 0)) & 0xFFFF,
                                restart=(conn.get("restart") or [None])[0], tick=(conn.get("tick") or [None])[0])
        elif t == "WEFT_SERDES":
            pi = _bits_int(c["parameters"].get("PORT", 0))
            if pi >= arch.ports or pi in d.ports:
                raise PnrError(f"SERDES port {pi} invalid or used twice")
            d.ports[pi] = dict(name=cname, msb=_bits_int(c["parameters"].get("MSB", 0)) & 1,
                               **{k: (conn.get(k) or [None])[0] for k in ("load", "shift", "si", "push", "so", "txv", "rxr")})
        else:
            raise PnrError(f"unsupported cell {cname} of type {t}")

    # initial values of flip-flops
    inits = {}
    for wname, w in mod["netnames"].items():
        if "init" in w.get("attributes", {}):
            iv = str(w["attributes"]["init"])
            for i, b in enumerate(w["bits"]):
                if isinstance(b, int) and i < len(iv):
                    inits[b] = 1 if iv[::-1][i] == "1" else 0

    tick_nets = {tm["tick"]: ti for ti, tm in d.timers.items()}

    # fanout of each LUT output
    uses: dict = {}

    def use(n, who):
        if isinstance(n, int):
            uses.setdefault(n, []).append(who)

    for ln, l in luts.items():
        for a in l["A"]:
            use(a, ("lut", ln))
    for fn, f in ffs.items():
        use(f["D"], ("ffd", fn))
        if f["E"] is not None:
            use(f["E"], ("ffe", fn))
    for s, n in d.sinks.items():
        use(n, ("sink", s))
    for tm in d.timers.values():
        use(tm["restart"], ("hard", "restart"))
    for pt in d.ports.values():
        for k in ("load", "shift", "si", "push"):
            use(pt[k], ("hard", k))
    lut_by_out = {l["Y"]: ln for ln, l in luts.items()}

    def lut_func(l):
        table, w = l["lut"], l["width"]
        return lambda bits: (table >> sum(b << i for i, b in enumerate(bits[:w]))) & 1

    absorbed = set()
    for fn, f in ffs.items():
        ce = 0
        if f["E"] is not None:
            if f["E"] not in tick_nets:
                raise PnrError(f"flip-flop {fn} has a non-tick enable (internal error)")
            ce = tick_nets[f["E"]] + 1
        D = f["D"]
        ln = lut_by_out.get(D) if isinstance(D, int) else None
        if ln is not None and len(uses.get(D, [])) == 1 and ln not in absorbed:
            l = luts[ln]
            absorbed.add(ln)
            d.bles.append(BLE(name=fn, inputs=list(l["A"]), func=lut_func(l), ff=True,
                              init=inits.get(f["Q"], 0), ce=ce, out=f["Q"], src_desc=f"{ln}+{fn}"))
        else:
            d.bles.append(BLE(name=fn, inputs=[D], func=lambda b: b[0], ff=True,
                              init=inits.get(f["Q"], 0), ce=ce, out=f["Q"], src_desc=f"buf+{fn}"))
    for ln, l in luts.items():
        if ln not in absorbed:
            d.bles.append(BLE(name=ln, inputs=list(l["A"]), func=lut_func(l), out=l["Y"], src_desc=ln))

    d.stats = dict(luts=len(luts), ffs=len(ffs), timers=len(d.timers), ports=len(d.ports))
    return d


# ============================================================================ legalise
def legalise(d: Design, arch: Arch) -> None:
    """Fold constant LUT inputs; make every sink / hard-block input driven by a global
    source. Constants and fixed sources that are not among a sink's candidates get a
    BLE (constant or buffer) inserted."""
    src_index = {n: i for i, n in enumerate(arch.sources)}
    fixed = dict(d.pad_in)                                   # net -> source name
    for ti, tm in d.timers.items():
        fixed[tm["tick"]] = f"t{ti}.tick"
    for pi, pt in d.ports.items():
        for k in ("so", "txv", "rxr"):
            if isinstance(pt[k], int):
                fixed[pt[k]] = f"p{pi}.{k}"
    d.fixed = fixed
    next_net = [10_000_000]

    def new_net():
        next_net[0] += 1
        return next_net[0]

    # fold constants into LUT functions
    for b in d.bles:
        if any(isinstance(n, tuple) for n in b.inputs):
            orig, f = list(b.inputs), b.func
            keep = [i for i, n in enumerate(orig) if not isinstance(n, tuple)]

            def g(bits, orig=orig, f=f, keep=keep):
                full = [n[1] if isinstance(n, tuple) else 0 for n in orig]
                for k, i in enumerate(keep):
                    full[i] = bits[k]
                return f(full)
            b.inputs, b.func = [orig[i] for i in keep], g
        # de-duplicate repeated nets
        if len(set(b.inputs)) != len(b.inputs):
            orig, f = list(b.inputs), b.func
            uniq = list(dict.fromkeys(orig))

            def g2(bits, orig=orig, uniq=uniq, f=f):
                m = dict(zip(uniq, bits))
                return f([m[n] for n in orig])
            b.inputs, b.func = uniq, g2

    sink_targets = []  # (kind, key, net, candidate source names or None)
    for s, n in d.sinks.items():
        sink_targets.append(("sink", s, n))
    for ti, tm in d.timers.items():
        sink_targets.append(("hard", f"t{ti}.restart", tm["restart"]))
    for pi, pt in d.ports.items():
        for k in ("load", "shift", "si", "push"):
            sink_targets.append(("hard", f"p{pi}.{k}", pt[k]))
    d.sink_net = {}
    for kind, key, n in sink_targets:
        cands = arch.sink_cands[arch.sinks.index(key)]
        if n is None or (isinstance(n, tuple) and n[1] == 0):
            continue                                  # stays on gnd
        if isinstance(n, tuple):
            v = n[1]
            nn = new_net()
            d.bles.append(BLE(name=f"const{v}_{key}", inputs=[], func=lambda b, v=v: v, out=nn,
                              src_desc=f"const {v} for {key}"))
            n = nn
        elif n in fixed and src_index[fixed[n]] not in cands:
            nn = new_net()
            d.bles.append(BLE(name=f"buf_{key}", inputs=[n], func=lambda b: b[0], out=nn,
                              src_desc=f"buffer {fixed[n]} for {key}"))
            n = nn
        d.sink_net[key] = n
    if len(d.bles) > arch.nble:
        raise PnrError(f"design needs {len(d.bles)} BLEs; the fabric has {arch.nble}")


# ============================================================================ place & route
def max_matching(nets: list, pins_for_net: dict, npins: int):
    """Assign each net a distinct pin (Kuhn's augmenting paths). Returns (matched, pin->net)."""
    owner = [None] * npins

    def try_net(n, seen):
        for p in pins_for_net.get(n, ()):
            if p in seen:
                continue
            seen.add(p)
            if owner[p] is None or try_net(owner[p], seen):
                owner[p] = n
                return True
        return False

    matched = 0
    for n in sorted(nets, key=lambda n: len(pins_for_net.get(n, ()))):
        if try_net(n, set()):
            matched += 1
    return matched, owner


class Placer:
    def __init__(self, d: Design, arch: Arch, seed: int = 1):
        self.d, self.a = d, arch
        self.rng = random.Random(seed)
        self.src_index = {n: i for i, n in enumerate(arch.sources)}
        self.driver = {b.out: i for i, b in enumerate(d.bles)}       # net -> BLE index
        # pin candidates per cluster: source index -> list of pins
        self.pin_of_src = []
        for c in range(arch.clusters):
            m = {}
            for p, cands in enumerate(arch.cin_cands[c]):
                for g in cands:
                    m.setdefault(g, []).append(p)
            self.pin_of_src.append(m)
        # sinks driven by BLEs: allowed slots
        self.sink_req = {}   # BLE index -> list of allowed global indices sets
        for key, n in d.sink_net.items():
            if n in self.driver:
                cands = set(arch.sink_cands[arch.sinks.index(key)])
                self.sink_req.setdefault(self.driver[n], []).append(cands)
        nslots = arch.nble
        self.slot_of = list(range(len(d.bles)))
        self.ble_at = [None] * nslots
        order = list(range(nslots))
        self.rng.shuffle(order)
        self.slot_of = order[: len(d.bles)]
        for i, s in enumerate(self.slot_of):
            self.ble_at[s] = i

    def src_of_net(self, n):
        if n in self.driver:
            return self.slot_of[self.driver[n]]          # BLE global index == slot
        return self.src_index[self.d.fixed[n]]

    def cluster_need(self, c):
        a = self.a
        nets = set()
        for s in range(c * a.bles, (c + 1) * a.bles):
            i = self.ble_at[s]
            if i is None:
                continue
            for n in self.d.bles[i].inputs:
                if n in self.driver and self.slot_of[self.driver[n]] // a.bles == c:
                    continue
                nets.add(n)
        return nets

    def cluster_cost(self, c):
        nets = self.cluster_need(c)
        pins = {n: self.pin_of_src[c].get(self.src_of_net(n), []) for n in nets}
        m, _ = max_matching(list(nets), pins, self.a.cin)
        return (len(nets) - m) * 20 + len(nets) * 0.05

    def sink_cost(self, i):
        reqs = self.sink_req.get(i)
        if not reqs:
            return 0
        return sum(10 for cands in reqs if self.slot_of[i] not in cands)

    def total(self):
        return sum(self.cluster_cost(c) for c in range(self.a.clusters)) + \
            sum(self.sink_cost(i) for i in range(len(self.d.bles)))

    def clusters_touching(self, i):
        """Clusters whose need set depends on BLE i's position."""
        a, b = self.a, self.d.bles[i]
        cs = {self.slot_of[i] // a.bles}
        for j, bj in enumerate(self.d.bles):
            if b.out in bj.inputs:
                cs.add(self.slot_of[j] // a.bles)
        return cs

    def run(self, iters: int = 20000, verbose: bool = False):
        a = self.a
        cost_c = [self.cluster_cost(c) for c in range(a.clusters)]
        cost = sum(cost_c) + sum(self.sink_cost(i) for i in range(len(self.d.bles)))
        consumers = {}
        for j, bj in enumerate(self.d.bles):
            for n in bj.inputs:
                if n in self.driver:
                    consumers.setdefault(self.driver[n], set()).add(j)
        T = 2.0
        for it in range(iters):
            s1 = self.rng.randrange(a.nble)
            s2 = self.rng.randrange(a.nble)
            i1, i2 = self.ble_at[s1], self.ble_at[s2]
            if s1 == s2 or (i1 is None and i2 is None) or s1 // a.bles == s2 // a.bles \
                    and not any(i in self.sink_req for i in (i1, i2) if i is not None):
                continue
            moved = [i for i in (i1, i2) if i is not None]

            def affected():
                cs = {s1 // a.bles, s2 // a.bles}
                for i in moved:
                    for j in consumers.get(i, ()):
                        cs.add(self.slot_of[j] // a.bles)
                return cs

            aff = affected()
            sink_old = sum(self.sink_cost(i) for i in moved)
            self._swap(s1, s2)
            aff |= affected()
            newc = {c: self.cluster_cost(c) for c in aff}
            sink_new = sum(self.sink_cost(i) for i in moved)
            delta = sum(newc.values()) - sum(cost_c[c] for c in aff) + sink_new - sink_old
            if delta <= 0 or self.rng.random() < math.exp(-delta / T):
                for c, v in newc.items():
                    cost_c[c] = v
                cost += delta
            else:
                self._swap(s1, s2)
            T = max(0.005, T * 0.9995)
            if verbose and it % 5000 == 0:
                print(f"  place it={it} cost={cost:.2f} T={T:.3f}", file=sys.stderr)
        return self.total()

    def _swap(self, s1, s2):
        i1, i2 = self.ble_at[s1], self.ble_at[s2]
        self.ble_at[s1], self.ble_at[s2] = i2, i1
        if i1 is not None:
            self.slot_of[i1] = s2
        if i2 is not None:
            self.slot_of[i2] = s1


# ============================================================================ bitgen
def assign_lut_pins(locs: list, pin_cands: list):
    """Map LUT inputs (cluster-signal indices) to distinct LUT pins that can select them.
    Returns perm with perm[j] = pin of input j, or None if impossible."""
    from itertools import permutations
    for perm in permutations(range(len(pin_cands)), len(locs)):
        if all(locs[j] in pin_cands[k] for j, k in enumerate(perm)):
            return list(perm)
    return None


def bitgen(d: Design, arch: Arch, pl: Placer) -> tuple[list, dict]:
    a = arch
    bits = [0] * a.ncfg
    pin_cands = a.local_pin_cands()

    def put(name, value):
        off, w = a.field_map[name]
        for k in range(w):
            bits[off + k] = (value >> k) & 1

    route = {}
    for c in range(a.clusters):
        nets = pl.cluster_need(c)
        pins = {n: pl.pin_of_src[c].get(pl.src_of_net(n), []) for n in nets}
        m, owner = max_matching(list(nets), pins, a.cin)
        if m != len(nets):
            raise PnrError(f"cluster {c}: could only route {m} of {len(nets)} input nets")
        pin_of_net = {}
        for p, n in enumerate(owner):
            if n is None:
                continue
            g = pl.src_of_net(n)
            put(f"c{c}.cin{p}", a.cin_cands[c][p].index(g))
            pin_of_net[n] = p
        route[c] = {str(n): p for n, p in pin_of_net.items()}
        for s in range(c * a.bles, (c + 1) * a.bles):
            i = pl.ble_at[s]
            name = a.ble_name(c, s - c * a.bles)
            if i is None:
                continue                     # all-zero config: LUT 0, output 0
            b = d.bles[i]
            locs = []                        # cluster-signal index of each LUT input
            for n in b.inputs:
                if n in pl.driver and pl.slot_of[pl.driver[n]] // a.bles == c:
                    locs.append(a.cin + pl.slot_of[pl.driver[n]] % a.bles)
                else:
                    locs.append(pin_of_net[n])
            perm = assign_lut_pins(locs, pin_cands)
            if perm is None:
                raise PnrError(f"{name}: inputs {locs} cannot be assigned to LUT pins "
                               "(all in one excluded group)")
            for j, k in enumerate(perm):
                put(f"{name}.in{k}", pin_cands[k].index(locs[j]))
            # pin k carries input j where perm[j] == k; unused pins are don't-cares
            table = 0
            for idx in range(16):
                v = b.func([(idx >> perm[j]) & 1 for j in range(len(locs))])
                table |= (v & 1) << idx
            put(f"{name}.lut", table)
            put(f"{name}.ff", int(b.ff))
            put(f"{name}.init", b.init)
            put(f"{name}.ce", b.ce)
    for key, n in d.sink_net.items():
        g = pl.src_of_net(n)
        cands = a.sink_cands[a.sinks.index(key)]
        if g not in cands:
            raise PnrError(f"sink {key}: driver (global {g}) is not among its candidates")
        put(f"sink.{key}", cands.index(g))
    for ti, tm in d.timers.items():
        put(f"t{ti}.period", tm["period"])
        put(f"t{ti}.phase", tm["phase"])
    for pi, pt in d.ports.items():
        put(f"p{pi}.msb", pt["msb"])
    # unused sinks keep selection 0 = gnd

    frames = []
    for f in range((a.ncfg + 31) // 32):
        w = 0
        for k in range(32):
            if f * 32 + k < a.ncfg:
                w |= bits[f * 32 + k] << k
        frames.append(w)
    report = dict(
        bles_used=len(d.bles), bles_total=a.nble, stats=d.stats,
        placement={d.bles[i].name: pl.slot_of[i] for i in range(len(d.bles))},
        cluster_inputs_used={c: len(pl.cluster_need(c)) for c in range(a.clusters)},
        timers={ti: dict(period=t["period"], phase=t["phase"]) for ti, t in d.timers.items()},
        ports=sorted(d.ports),
    )
    return frames, report


def check_acyclic(d: Design) -> None:
    """Refuse a design whose combinational BLEs form a loop. The fabric's routing can
    close loops (the silicon has them structurally, and timing analysis cuts them), so
    the guarantee that a programmed chip has no combinational loop lives here."""
    drv = {b.out: b for b in d.bles if not b.ff}
    state = {}                                  # net -> 1 visiting, 2 done
    for root in drv:
        stack = [(root, iter(drv[root].inputs))]
        state[root] = state.get(root, 0) or 1
        if state[root] == 2:
            continue
        while stack:
            n, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[n] = 2; stack.pop(); continue
            if nxt not in drv or state.get(nxt) == 2:
                continue
            if state.get(nxt) == 1:
                path = [drv[m].name for m, _ in stack] + [drv[nxt].name]
                raise PnrError("combinational loop through BLEs: " + " -> ".join(path))
            state[nxt] = 1
            stack.append((nxt, iter(drv[nxt].inputs)))


def compile_design(src, top, outdir: Path, arch: Arch | None = None, seed: int = 1,
                   iters: int = 30000, defines=(), verbose=False, params=None):
    arch = arch or Arch().build()
    outdir.mkdir(parents=True, exist_ok=True)
    js = outdir / f"{top}.json"
    log = run_yosys(src, top, js, list(defines), params)
    d = load_netlist(js, top, arch)
    legalise(d, arch)
    check_acyclic(d)
    best = None
    for attempt in range(4):
        pl = Placer(d, arch, seed=seed + attempt)
        cost = pl.run(iters=iters, verbose=verbose)
        if verbose:
            print(f"placement attempt {attempt}: cost {cost:.2f}", file=sys.stderr)
        if best is None or cost < best[0]:
            best = (cost, pl)
        if cost < 5:
            break
    try:
        frames, report = bitgen(d, arch, best[1])
    except PnrError:
        # rare with a sparse local crossbar: try further placements until one assigns
        for attempt in range(4, 12):
            pl = Placer(d, arch, seed=seed + attempt)
            pl.run(iters=iters, verbose=verbose)
            try:
                frames, report = bitgen(d, arch, pl)
                best = (None, pl)
                break
            except PnrError:
                continue
        else:
            raise
    (outdir / f"{top}.bit.hex").write_text("".join(f"{w:08x}\n" for w in frames))
    (outdir / f"{top}.report.json").write_text(json.dumps(report, indent=1))
    return frames, report, d, best[1]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", nargs="+")
    ap.add_argument("--top", required=True)
    ap.add_argument("-o", "--outdir", default=None)
    ap.add_argument("-D", action="append", default=[])
    ap.add_argument("-P", action="append", default=[], help="NAME=VALUE top parameter")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    outdir = Path(args.outdir or f"build/{args.top}")
    try:
        frames, rep, d, pl = compile_design(args.src, args.top, outdir, seed=args.seed,
                                            defines=args.D, verbose=args.verbose,
                                            params=dict(kv.split("=", 1) for kv in args.P))
    except PnrError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{args.top}: {rep['bles_used']}/{rep['bles_total']} BLEs "
          f"({rep['stats']['luts']} LUTs, {rep['stats']['ffs']} FFs), "
          f"timers {sorted(rep['timers'])}, ports {rep['ports']}, {len(frames)} frames -> {outdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
