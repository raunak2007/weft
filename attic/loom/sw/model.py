"""Cycle-accurate reference model of one Loom engine, written from docs/isa.md.

The model is deliberately written in a different style from the RTL (straight-line
Python, no shared datapath tricks) so that the lockstep comparison in
test/core/test_lockstep.py is a meaningful check rather than a transliteration.
"""
from __future__ import annotations

from dataclasses import dataclass, field

M32 = 0xFFFF_FFFF
FIFO_DEPTH = 4


def mask(n: int) -> int:
    return M32 if n >= 32 else (1 << n) - 1


def rotl(v: int, s: int) -> int:
    s %= 32
    return ((v << s) | (v >> (32 - s))) & M32 if s else v & M32


def bitrev(v: int) -> int:
    return int(f"{v & M32:032b}"[::-1], 2)


def write_pins(cur: int, base: int, count: int, data: int) -> int:
    """bit i of data -> pin (base+i)%32 for i < count."""
    for i in range(min(count, 32)):
        p = (base + i) % 32
        cur = (cur & ~(1 << p)) | (((data >> i) & 1) << p)
    return cur & M32


@dataclass
class Config:
    clkdiv: int = 1
    wrap_bottom: int = 0
    wrap_top: int = 31
    jmp_pin: int = 0
    side_pindir: bool = False
    status_sel: bool = False
    autopush: bool = False
    autopull: bool = False
    in_right: bool = True
    out_right: bool = True
    push_thresh: int = 0
    pull_thresh: int = 0
    out_base: int = 0
    out_count: int = 0
    set_base: int = 0
    set_count: int = 0
    side_base: int = 0
    side_count: int = 0
    in_base: int = 0
    own: int = 0
    crcpoly: int = 0
    crc_msb: bool = False
    tap_out: bool = False
    tap_in: bool = False

    # register encodings (docs/isa.md, engine registers)
    def execctrl(self) -> int:
        return (self.wrap_bottom | self.wrap_top << 5 | self.jmp_pin << 10
                | int(self.side_pindir) << 15 | int(self.status_sel) << 16)

    def shiftctrl(self) -> int:
        return (int(self.autopush) | int(self.autopull) << 1 | int(self.in_right) << 2
                | int(self.out_right) << 3 | (self.push_thresh & 31) << 4 | (self.pull_thresh & 31) << 9)

    def pinctrl(self) -> int:
        return (self.out_base | self.out_count << 5 | self.set_base << 11 | self.set_count << 16
                | self.side_base << 19 | self.side_count << 24 | self.in_base << 27)

    def crcctrl(self) -> int:
        return int(self.crc_msb) << 5 | int(self.tap_out) << 6 | int(self.tap_in) << 7

    def set_reg(self, reg: int, v: int) -> None:
        if reg == 2:
            self.clkdiv = v & 0xFFFF
        elif reg == 3:
            self.wrap_bottom, self.wrap_top, self.jmp_pin = v & 31, (v >> 5) & 31, (v >> 10) & 31
            self.side_pindir, self.status_sel = bool(v >> 15 & 1), bool(v >> 16 & 1)
        elif reg == 4:
            self.autopush, self.autopull = bool(v & 1), bool(v >> 1 & 1)
            self.in_right, self.out_right = bool(v >> 2 & 1), bool(v >> 3 & 1)
            self.push_thresh, self.pull_thresh = (v >> 4) & 31, (v >> 9) & 31
        elif reg == 5:
            self.out_base, self.out_count = v & 31, (v >> 5) & 63
            self.set_base, self.set_count = (v >> 11) & 31, (v >> 16) & 7
            self.side_base, self.side_count = (v >> 19) & 31, (v >> 24) & 7
            self.in_base = (v >> 27) & 31
        elif reg == 7:
            self.own = v & M32
        elif reg == 8:
            self.crcpoly = v & M32
        elif reg == 9:
            self.crc_msb, self.tap_out, self.tap_in = bool(v >> 5 & 1), bool(v >> 6 & 1), bool(v >> 7 & 1)


@dataclass
class Core:
    core_id: int = 0
    cfg: Config = field(default_factory=Config)
    imem: list = field(default_factory=lambda: [0] * 32)
    pc: int = 0
    x: int = 0
    y: int = 0
    isr: int = 0
    osr: int = 0
    crc: int = 0
    isr_cnt: int = 0
    osr_cnt: int = 32
    delay: int = 0
    irq_wait: bool = False
    div_cnt: int = 0
    out: int = 0
    oe: int = 0
    tx: list = field(default_factory=list)
    rx: list = field(default_factory=list)

    # ---------------------------------------------------------------- helpers
    def _thr(self, t: int) -> int:
        return 32 if t == 0 else t

    def _osr_empty(self) -> bool:
        return self.osr_cnt >= self._thr(self.cfg.pull_thresh)

    def _isr_full(self) -> bool:
        return self.isr_cnt >= self._thr(self.cfg.push_thresh)

    def _irq_index(self, idx: int) -> int:
        if idx & 0x10:
            return (idx & 4) | ((idx + self.core_id) & 3)
        return idx & 7

    def _pins_rot(self, pins: int) -> int:
        return rotl(pins, 32 - self.cfg.in_base) if self.cfg.in_base else pins

    def _source(self, sel: int, pins: int) -> int:
        c = self.cfg
        if sel == 0:
            return self._pins_rot(pins)
        if sel == 1:
            return self.x
        if sel == 2:
            return self.y
        if sel == 4:
            return self.crc
        if sel == 5:
            full_or_empty = (len(self.rx) == FIFO_DEPTH) if c.status_sel else (len(self.tx) == 0)
            return M32 if full_or_empty else 0
        if sel == 6:
            return self.isr
        if sel == 7:
            return self.osr
        return 0

    def _crc_feed(self, data: int, n: int, s: int) -> int:
        poly = self.cfg.crcpoly
        for i in range(min(n, 8)):
            b = (data >> i) & 1
            if self.cfg.crc_msb:
                fb = (s >> 31) ^ b
                s = ((s << 1) & M32) ^ (poly if fb else 0)
            else:
                fb = (s & 1) ^ b
                s = (s >> 1) ^ (poly if fb else 0)
        return s

    # ---------------------------------------------------------------- one clock
    def step(self, pins: int, irq_flags: int, en: bool = True, restart: bool = False,
             cfg_write: tuple | None = None, tx_push: int | None = None, rx_pop: bool = False,
             imem_write: tuple | None = None) -> tuple[int, int]:
        """Advance one system clock. Returns (irq_set, irq_clr) driven during this cycle."""
        c = self.cfg
        irq_set = irq_clr = 0
        tx_pop = False
        rx_push = None
        s = dict(pc=self.pc, x=self.x, y=self.y, isr=self.isr, osr=self.osr, crc=self.crc,
                 isr_cnt=self.isr_cnt, osr_cnt=self.osr_cnt, delay=self.delay,
                 irq_wait=self.irq_wait, out=self.out, oe=self.oe)

        tick = en and (c.clkdiv <= 1 or self.div_cnt == c.clkdiv - 1)
        if tick and self.delay:
            s["delay"] = self.delay - 1
        elif tick:
            ins = self.imem[self.pc]
            op, dfld, arg = ins >> 13, (ins >> 8) & 31, ins & 0xFF
            hi, lo = arg >> 5, arg & 31
            n = lo or 32
            sc = min(c.side_count, 5)
            side_val, delay = dfld >> (5 - sc), dfld & (31 >> sc)
            stall = False
            jump = None
            pin_write = None  # (to_oe, base, count, data)
            crc_in = None     # (data, nbits)

            if op == 0:  # JMP
                if hi == 0:
                    cond = True
                elif hi == 1:
                    cond = self.x == 0
                elif hi == 2:
                    cond = self.x != 0
                    s["x"] = (self.x - 1) & M32
                elif hi == 3:
                    cond = self.y == 0
                elif hi == 4:
                    cond = self.y != 0
                    s["y"] = (self.y - 1) & M32
                elif hi == 5:
                    cond = self.x != self.y
                elif hi == 6:
                    cond = bool(pins >> c.jmp_pin & 1)
                else:
                    cond = not self._osr_empty()
                if cond:
                    jump = lo
            elif op == 1:  # WAIT
                pol, src = arg >> 7, (arg >> 5) & 3
                if src == 0:
                    v = pins >> lo & 1
                elif src == 1:
                    v = pins >> ((c.in_base + lo) % 32) & 1
                elif src == 2:
                    v = irq_flags >> self._irq_index(lo) & 1
                else:
                    v = pins >> c.jmp_pin & 1
                if v != pol:
                    stall = True
                elif src == 2 and pol:
                    irq_clr |= 1 << self._irq_index(lo)
            elif op == 2:  # IN
                bits = self._source(hi, pins) & mask(n)
                if c.in_right:
                    new = ((self.isr >> n) | (bits << (32 - n))) & M32 if n < 32 else bits
                else:
                    new = ((self.isr << n) | bits) & M32 if n < 32 else bits
                cnt = min(self.isr_cnt + n, 32)
                if c.autopush and cnt >= self._thr(c.push_thresh):
                    if len(self.rx) == FIFO_DEPTH:
                        stall = True
                    else:
                        rx_push = new
                        s["isr"], s["isr_cnt"] = 0, 0
                else:
                    s["isr"], s["isr_cnt"] = new, cnt
                if not stall and hi == 0 and c.tap_in:
                    crc_in = (bits, n)
            elif op == 3:  # OUT
                osr, cnt = self.osr, self.osr_cnt
                if c.autopull and self._osr_empty():
                    if not self.tx:
                        stall = True
                    else:
                        osr, cnt, tx_pop = self.tx[0], 0, True
                if not stall:
                    if c.out_right:
                        data = osr & mask(n)
                        s["osr"] = osr >> n if n < 32 else 0
                    else:
                        data = osr >> (32 - n)
                        s["osr"] = (osr << n) & M32 if n < 32 else 0
                    s["osr_cnt"] = min(cnt + n, 32)
                    if hi == 0:
                        pin_write = (False, c.out_base, c.out_count, data)
                        if c.tap_out:
                            crc_in = (data, n)
                    elif hi == 1:
                        s["x"] = data
                    elif hi == 2:
                        s["y"] = data
                    elif hi == 4:
                        pin_write = (True, c.out_base, c.out_count, data)
                    elif hi == 5:
                        jump = data & 31
                    elif hi == 6:
                        s["isr"], s["isr_cnt"] = data, n
                    elif hi == 7:
                        crc_in = (data, n)
            elif op == 4:  # PUSH / PULL
                is_if, blk = arg >> 6 & 1, arg >> 5 & 1
                if not arg >> 7:  # PUSH
                    if is_if and not self._isr_full():
                        pass
                    elif len(self.rx) == FIFO_DEPTH and blk:
                        stall = True
                    else:
                        if len(self.rx) < FIFO_DEPTH:
                            rx_push = self.isr
                        s["isr"], s["isr_cnt"] = 0, 0
                else:  # PULL
                    if is_if and not self._osr_empty():
                        pass
                    elif not self.tx and blk:
                        stall = True
                    elif not self.tx:
                        s["osr"], s["osr_cnt"] = self.x, 0
                    else:
                        s["osr"], s["osr_cnt"], tx_pop = self.tx[0], 0, True
            elif op == 5:  # MOV
                v = self._source(arg & 7, pins)
                mop = (arg >> 3) & 3
                if mop == 1:
                    v = ~v & M32
                elif mop == 2:
                    v = bitrev(v)
                if hi == 0:
                    pin_write = (False, c.out_base, c.out_count, v)
                elif hi == 1:
                    s["x"] = v
                elif hi == 2:
                    s["y"] = v
                elif hi == 3:
                    pin_write = (True, c.out_base, c.out_count, v)
                elif hi == 4:
                    s["crc"] = v
                elif hi == 5:
                    jump = v & 31
                elif hi == 6:
                    s["isr"], s["isr_cnt"] = v, 0
                else:
                    s["osr"], s["osr_cnt"] = v, 0
            elif op == 6:  # IRQ
                f = self._irq_index(lo)
                if arg >> 6 & 1:
                    irq_clr |= 1 << f
                elif not arg >> 5 & 1:
                    irq_set |= 1 << f
                elif not self.irq_wait:
                    irq_set |= 1 << f
                    s["irq_wait"] = True
                    stall = True
                elif irq_flags >> f & 1:
                    stall = True
                else:
                    s["irq_wait"] = False
            else:  # SET
                if hi == 0:
                    pin_write = (False, c.set_base, c.set_count, lo)
                elif hi == 1:
                    s["x"] = lo
                elif hi == 2:
                    s["y"] = lo
                elif hi == 4:
                    pin_write = (True, c.set_base, c.set_count, lo)

            if pin_write:
                to_oe, base, count, data = pin_write
                key = "oe" if to_oe else "out"
                s[key] = write_pins(getattr(self, key), base, count, data)
            if crc_in:
                s["crc"] = self._crc_feed(crc_in[0], crc_in[1], self.crc)
            if not stall:
                if jump is not None:
                    s["pc"] = jump
                elif self.pc == c.wrap_top:
                    s["pc"] = c.wrap_bottom
                else:
                    s["pc"] = (self.pc + 1) % 32
                s["delay"] = delay
            if sc:
                key = "oe" if c.side_pindir else "out"
                s[key] = write_pins(s[key], c.side_base, sc, side_val)

        # FIFOs (full/empty evaluated on the pre-clock state, as in hardware)
        do_txpush = tx_push is not None and len(self.tx) < FIFO_DEPTH
        do_txpop = tx_pop and len(self.tx) > 0
        do_rxpush = rx_push is not None and len(self.rx) < FIFO_DEPTH
        do_rxpop = rx_pop and len(self.rx) > 0
        if do_txpop:
            self.tx.pop(0)
        if do_txpush:
            self.tx.append(tx_push & M32)
        if do_rxpop:
            self.rx.pop(0)
        if do_rxpush:
            self.rx.append(rx_push & M32)

        for k, v in s.items():
            setattr(self, k, v)
        if en:
            self.div_cnt = 0 if tick else (self.div_cnt + 1) & 0xFFFF

        if restart:
            self.isr_cnt, self.osr_cnt, self.delay, self.irq_wait, self.div_cnt = 0, 32, 0, False, 0
            self.tx.clear()
            self.rx.clear()

        if imem_write:
            self.imem[imem_write[0] & 31] = imem_write[1] & 0xFFFF
        if cfg_write:
            reg, v = cfg_write
            v &= M32
            c.set_reg(reg, v)
            if reg == 6:
                self.pc, self.delay, self.irq_wait = v & 31, 0, False
            elif reg == 10:
                self.x = v
            elif reg == 11:
                self.y = v
            elif reg == 12:
                self.isr, self.isr_cnt = v, 0
            elif reg == 13:
                self.osr, self.osr_cnt = v, 0
            elif reg == 14:
                self.crc = v
        return irq_set, irq_clr
