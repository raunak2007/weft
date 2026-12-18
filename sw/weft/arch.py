"""Weft fabric architecture: the single source of truth for the RTL generator,
the place-and-route tools and the bitstream format.

Topology (two-level, every route is exactly one global hop + one local hop):

  global sources G  = BLE outputs (all clusters) + pad inputs + host-port outputs
        |
        |  each cluster input pin is a mux over S fixed candidates from G
        v                       (sparse, balanced pseudo-random pattern)
  cluster c: I input pins + B local BLE outputs
        |
        |  each LUT input is a mux over L of the I + B cluster signals (sparse local
        |  crossbar, see local_pin_cands; LUT input permutation makes it lossless)
        v
  BLE = LUT4 + optional D flip-flop (configurable reset value and clock enable:
        always, or one of the timer ticks)

  hard blocks (generic, protocol-agnostic, like an FPGA's DSP/SERDES tiles):
    TIMER  x T : 16-bit programmable divider -> one-cycle `tick`; `restart` re-phases it
    SERDES x P : 8-bit shift register; loads from / pushes to a host FIFO

  global sinks (pad outputs, output enables, host-port inputs) are muxes over G
  with their own S fixed candidates.

Routing therefore reduces to, per cluster, a bipartite matching between the
signals the cluster needs and its input pins, solved exactly with max-flow.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field


def clog2(n: int) -> int:
    return max(1, (n - 1).bit_length())


@dataclass
class Arch:
    clusters: int = 12        # C
    bles: int = 8             # B, BLEs per cluster
    cin: int = 12             # I, cluster input pins
    cand: int = 16            # S, candidates per cluster input / global sink
    local_cand: int = 16      # L, cluster signals each LUT input pin can select
    lut_k: int = 4
    timers: int = 4
    ports: int = 2
    seed: int = 0x5EF7

    # filled by build()
    sources: list = field(default_factory=list)   # names of global sources, index = g
    sinks: list = field(default_factory=list)     # names of global sinks
    cin_cands: list = field(default_factory=list) # [c][i] -> list of g
    sink_cands: list = field(default_factory=list)  # [s] -> list of g
    cfg_fields: list = field(default_factory=list)  # (name, offset, width)
    ncfg: int = 0

    # pads: 24 TT pins. ui[4..6] and uo[7] are reserved for the host SPI port.
    PAD_IN = [f"ui{i}" for i in range(8)] + [f"uio_in{i}" for i in range(8)]
    PAD_OUT = [f"uo{i}" for i in range(7)] + [f"uio_out{i}" for i in range(8)] + \
              [f"uio_oe{i}" for i in range(8)]
    CE_SEL_W = 3   # BLE clock enable: 0 always, 1..4 timer tick, others reserved (always)

    def hard_sources(self) -> list:
        src = [f"t{t}.tick" for t in range(self.timers)]
        for p in range(self.ports):
            src += [f"p{p}.so", f"p{p}.txv", f"p{p}.rxr"]
        return src

    def hard_sinks(self) -> list:
        snk = [f"t{t}.restart" for t in range(self.timers)]
        for p in range(self.ports):
            snk += [f"p{p}.load", f"p{p}.shift", f"p{p}.si", f"p{p}.push"]
        return snk + ["hirq"]

    @property
    def nble(self) -> int:
        return self.clusters * self.bles

    @property
    def local_n(self) -> int:
        return self.cin + self.bles

    @property
    def local_sel_w(self) -> int:
        return clog2(min(self.local_n, self.local_cand))

    def local_pin_cands(self) -> list:
        """[k] -> cluster-signal indices LUT input pin k can select (same for every BLE).
        Cluster signal L is cluster input L for L < cin, else BLE output L - cin.
        Full crossbar when every signal fits; otherwise the signals are split into
        lut_k + 1 groups (L mod (lut_k + 1)) and pin k sees all groups but group k.
        Because LUT inputs are interchangeable, any set of distinct inputs can then be
        assigned to pins unless all lut_k of them fall in one excluded group (Hall's
        theorem); the place-and-route retries another placement in that case."""
        if self.local_n <= self.local_cand:
            return [list(range(self.local_n)) for _ in range(self.lut_k)]
        g = self.lut_k + 1
        pins = [[l for l in range(self.local_n) if l % g != k] for k in range(self.lut_k)]
        if max(len(p) for p in pins) > (1 << self.local_sel_w):
            raise ValueError("local crossbar: pins see more signals than local_cand allows")
        return pins

    @property
    def cand_sel_w(self) -> int:
        return clog2(self.cand)

    def ble_name(self, c: int, b: int) -> str:
        return f"ble{c}_{b}"

    def build(self) -> "Arch":
        self.sources = [self.ble_name(c, b) for c in range(self.clusters) for b in range(self.bles)]
        self.sources += self.PAD_IN + self.hard_sources() + ["gnd"]
        self.sinks = self.PAD_OUT + self.hard_sinks()
        rng = random.Random(self.seed)
        ng = len(self.sources)

        def deal(npins: int, exclude=()) -> list:
            """Balanced pattern: each source appears ~npins*S/ng times, never twice on a pin,
            spread over different pins."""
            pool = [g for g in range(ng) if g not in exclude]
            slots = [[] for _ in range(npins)]
            order = []
            while len(order) < npins * self.cand:
                chunk = pool[:]
                rng.shuffle(chunk)
                order += chunk
            k = 0
            for j in range(self.cand):
                for p in range(npins):
                    # pick the next source not already on this pin
                    for t in range(k, len(order)):
                        if order[t] not in slots[p]:
                            order[k], order[t] = order[t], order[k]
                            break
                    slots[p].append(order[k])
                    k += 1
            return slots

        self.cin_cands = []
        for c in range(self.clusters):
            own = set(range(c * self.bles, (c + 1) * self.bles))  # reachable locally anyway
            self.cin_cands.append(deal(self.cin, exclude=own | {ng - 1}))
        # every sink can select the constant-0 source (candidate 0): unused sinks are inert
        gnd = len(self.sources) - 1
        self.cand -= 1
        sink_slots = deal(len(self.sinks), exclude={gnd})
        self.cand += 1
        self.sink_cands = [[gnd] + sl for sl in sink_slots]

        # config layout
        off = 0
        self.cfg_fields = []

        def add(name, w):
            nonlocal off
            self.cfg_fields.append((name, off, w))
            off += w

        for c in range(self.clusters):
            for b in range(self.bles):
                n = self.ble_name(c, b)
                add(f"{n}.lut", 1 << self.lut_k)
                for k in range(self.lut_k):
                    add(f"{n}.in{k}", self.local_sel_w)
                add(f"{n}.ff", 1)
                add(f"{n}.init", 1)
                add(f"{n}.ce", self.CE_SEL_W)
            for i in range(self.cin):
                add(f"c{c}.cin{i}", self.cand_sel_w)
        for s, name in enumerate(self.sinks):
            add(f"sink.{name}", self.cand_sel_w)
        for t in range(self.timers):
            add(f"t{t}.period", 16)   # tick every period+1 cycles
            add(f"t{t}.phase", 16)    # counter value loaded by restart
        for p in range(self.ports):
            add(f"p{p}.msb", 1)       # shift MSB-first
        self.ncfg = off
        self.field_map = {n: (o, w) for n, o, w in self.cfg_fields}
        return self

    def summary(self) -> str:
        return (f"{self.clusters} clusters x {self.bles} BLEs = {self.nble} LUT4+FF, "
                f"{len(self.sources)} global sources, {len(self.sinks)} sinks, "
                f"{self.ncfg} config bits ({(self.ncfg + 31) // 32} frames)")


if __name__ == "__main__":
    a = Arch().build()
    print(a.summary())
