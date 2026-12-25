# SPDX-License-Identifier: Apache-2.0
"""Full-chip tests: configure the Weft fabric over the SPI host port, then run a protocol."""
import os
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sw"))
from weft.pnr import compile_design  # noqa: E402

CS, SCK, MOSI = 4, 5, 6
HALF = 5  # SCK half period in clk cycles (SCK = clk/10)


class Host:
    """Bit-banged SPI master for the Weft host port (mode 0, MSB first)."""

    def __init__(self, dut):
        self.dut = dut
        self.ui = 1 << CS

    async def _set(self, bit, v):
        self.ui = (self.ui & ~(1 << bit)) | (v << bit)
        self.dut.ui_in.value = self.ui | self.extra()
        
    def extra(self):
        return getattr(self, "_extra", 0)

    async def _xfer_bit(self, b):
        await self._set(MOSI, b)
        await ClockCycles(self.dut.clk, HALF)
        r = (int(self.dut.uo_out.value) >> 7) & 1   # mode 0: sample at the rising edge
        await self._set(SCK, 1)
        await ClockCycles(self.dut.clk, HALF)
        await self._set(SCK, 0)
        return r

    async def transact(self, rd, addr, words):
        await self._set(CS, 0)
        await ClockCycles(self.dut.clk, HALF)
        cmd = (rd << 7) | addr
        for i in range(7, -1, -1):
            await self._xfer_bit((cmd >> i) & 1)
        out = []
        for w in words:
            r = 0
            for i in range(31, -1, -1):
                r = (r << 1) | await self._xfer_bit((w >> i) & 1)
            out.append(r)
        await ClockCycles(self.dut.clk, HALF)
        await self._set(CS, 1)
        await ClockCycles(self.dut.clk, 2 * HALF)
        return out

    async def write(self, addr, *words):
        await self.transact(0, addr, words)

    async def read(self, addr, n=1):
        r = await self.transact(1, addr, [0] * n)
        return r if n > 1 else r[0]

    async def configure(self, frames):
        await self.write(0x01, 0)            # stop the fabric
        await self.write(0x03, 0)            # frame address 0
        await self.write(0x04, *frames)      # stream all frames (address auto-increments)
        await self.write(0x01, 1)            # run


async def reset(dut):
    dut.ena.value = 1
    dut.ui_in.value = 1 << CS
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    cocotb.start_soon(Clock(dut.clk, 16, unit="ns").start())
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)


@cocotb.test()
async def test_id(dut):
    await reset(dut)
    h = Host(dut)
    assert await h.read(0x00) == 0x57454654, "ID register should read 'WEFT'"


@cocotb.test()
async def test_uart_loopback(dut):
    """Compile designs/uart.v, load it, loop uo[0] (TX) back into ui[0] (RX)."""
    div = 16
    frames, rep, _, _ = compile_design([ROOT / "designs/uart.v"], "uart",
                                       ROOT / "build/test_uart", params={"DIV": div})
    await reset(dut)
    h = Host(dut)

    async def loopback():
        while True:
            await RisingEdge(dut.clk)
            h._extra = int(dut.uo_out.value) & 1
            dut.ui_in.value = h.ui | h._extra

    h._extra = 1
    cocotb.start_soon(loopback())
    await h.configure(frames)
    assert await h.read(0x01) == 1

    msg = b"Weft!\x00\xff\x5a"
    got = bytearray()
    for i, byte in enumerate(msg):
        await h.write(0x08, byte)
        # one byte takes 10 bit times; poll the RX FIFO (port 1)
        for _ in range(40):
            st = await h.read(0x02)
            if not (st >> 6) & 1:           # port 1 rx_empty == 0
                got.append(await h.read(0x0D) & 0xFF)
                break
            await ClockCycles(dut.clk, div * 4)
    dut._log.info(f"sent {msg!r} received {bytes(got)!r}")
    assert bytes(got) == msg


async def _configure_design(dut, src, top, params):
    frames, rep, _, _ = compile_design([ROOT / src], top, ROOT / f"build/test_{top}", params=params)
    await reset(dut)
    h = Host(dut)
    await h.configure(frames)
    assert await h.read(0x01) == 1
    return h


@cocotb.test()
async def test_spi_controller(dut):
    """designs/spi.v as an SPI mode-0 controller talking to a target model on ui[1]/uo[1:3].

    The target answers 0xA5 to the first byte of a transaction and then the bitwise
    inverse of the previous byte it received, and records every CS-framed transaction.
    """
    SCK_B, MOSI_B, CSN_B, MISO_B = 1, 2, 3, 1
    h = await _configure_design(dut, "designs/spi.v", "spi", {"HALF": 30})
    transactions = []

    async def target():
        prev = None
        cur = []
        rx = nbits = 0
        out = 0xA5
        miso = 1
        last_sck, last_csn = 0, 1
        while True:
            await RisingEdge(dut.clk)
            uo = int(dut.uo_out.value)
            sck, mosi, csn = (uo >> SCK_B) & 1, (uo >> MOSI_B) & 1, (uo >> CSN_B) & 1
            if last_csn and not csn:                      # transaction starts
                cur, rx, nbits, out = [], 0, 0, 0xA5
                miso = (out >> 7) & 1
            elif not last_csn and csn:                    # transaction ends
                assert nbits == 0, f"CS rose mid-byte after {nbits} bits"
                transactions.append(cur)
            elif not csn and sck and not last_sck:        # rising edge: sample MOSI
                rx = ((rx << 1) | mosi) & 0xFF
                nbits += 1
                if nbits == 8:
                    cur.append(rx)
                    out, nbits = (~rx) & 0xFF, 0
            elif not csn and not sck and last_sck:        # falling edge: next MISO bit
                miso = (out >> (7 - nbits)) & 1
            last_sck, last_csn = sck, csn
            h._extra = miso << MISO_B
            dut.ui_in.value = h.ui | h._extra

    h._extra = 1 << MISO_B
    cocotb.start_soon(target())
    msg = [0x9F, 0x00, 0x3C, 0xFF]
    await h.write(0x08, *msg)                             # one host burst -> one CS window
    got = []
    for _ in range(400):
        st = await h.read(0x02)
        if not (st >> 2) & 1:                             # port 0 rx_empty == 0
            got.append(await h.read(0x0C) & 0xFF)
            if len(got) == len(msg):
                break
        else:
            await ClockCycles(dut.clk, 200)
    await ClockCycles(dut.clk, 200)
    dut._log.info(f"sent {msg} got {got} transactions {transactions}")
    assert transactions == [msg], "target must see the bytes in one CS-framed transaction"
    assert got == [0xA5] + [(~b) & 0xFF for b in msg[:-1]]


class I2CEeprom:
    """Open-drain I2C bus with pull-ups and a 24C02-style target at 0x50 (256 B, auto-increment
    pointer). Optionally stretches SCL after each ACK. Logs every START/STOP and byte."""

    def __init__(self, dut, h, addr=0x50, stretch=0):
        self.dut, self.h, self.addr, self.stretch = dut, h, addr, stretch
        self.mem = bytearray(256)
        self.log = []
        self.scl_low = self.sda_low = False

    def bus(self):
        oe = int(self.dut.uio_oe.value)
        scl = 0 if (oe & 1 or self.scl_low) else 1
        sda = 0 if (oe & 2 or self.sda_low) else 1
        return scl, sda

    def drive(self):
        scl, sda = self.bus()
        self.dut.uio_in.value = scl | (sda << 1)

    async def run(self):
        last_scl, last_sda = 1, 1
        state, bits, nb, rw, ptr_set, sel = "idle", 0, 0, 0, False, False
        out = 0
        hold = 0
        while True:
            await RisingEdge(self.dut.clk)
            if hold:
                hold -= 1
                if hold == 0:
                    self.scl_low = False
            scl, sda = self.bus()
            if scl and last_scl and last_sda and not sda:          # START
                self.log.append("S")
                state, bits, nb = "addr", 0, 0
                self.sda_low = False
            elif scl and last_scl and not last_sda and sda:        # STOP
                self.log.append("P")
                state = "idle"
                self.sda_low = False
            elif scl and not last_scl and state in ("addr", "wdata"):   # sample a written bit
                if nb < 8:
                    bits = (bits << 1) | sda
                    nb += 1
            elif scl and not last_scl and state == "rdata":
                if nb == 8:                                         # controller's ACK bit
                    self.log.append(("M", sda))
                    if sda:
                        state = "idle"
                    nb = 0
                else:
                    nb += 1
            elif not scl and last_scl:                               # falling edge: drive SDA
                if state in ("addr", "wdata") and nb == 8:
                    if state == "addr":
                        sel, rw = (bits >> 1) == self.addr, bits & 1
                        self.log.append(("A", bits))
                    else:
                        self.log.append(("W", bits))
                        if not ptr_set:
                            self.ptr, ptr_set = bits, True
                        else:
                            self.mem[self.ptr] = bits
                            self.ptr = (self.ptr + 1) & 0xFF
                    self.sda_low = sel                              # ACK if selected
                    nb = 9
                    if not sel:
                        state = "idle"
                elif state in ("addr", "wdata") and nb == 9:
                    self.sda_low = False
                    if state == "addr" and rw:
                        state, nb, out = "rdata", 0, self.mem[self.ptr]
                        self.ptr = (self.ptr + 1) & 0xFF
                        self.sda_low = not (out >> 7) & 1
                    else:
                        if state == "addr":
                            ptr_set = False
                        state, nb, bits = "wdata", 0, 0
                    if self.stretch:
                        self.scl_low, hold = True, self.stretch
                elif state == "rdata":
                    if nb < 8:
                        self.sda_low = not (out >> (7 - nb)) & 1
                    elif nb == 8:
                        self.sda_low = False                        # release for controller ACK
                    if nb == 0 and self.log and self.log[-1] == ("M", 0):
                        out = self.mem[self.ptr]
                        self.ptr = (self.ptr + 1) & 0xFF
                        self.sda_low = not (out >> 7) & 1
            last_scl, last_sda = scl, sda
            self.drive()


async def _i2c_xfer(h, dut, data, n_rx):
    await h.write(0x08, *data)
    got = []
    for _ in range(600):
        st = await h.read(0x02)
        if not (st >> 6) & 1:                                       # port 1 rx_empty == 0
            got.append(await h.read(0x0D) & 0xFF)
            if len(got) == n_rx:
                break
        else:
            await ClockCycles(dut.clk, 300)
    for _ in range(200):                                           # wait for STOP / idle
        if int(dut.uio_oe.value) & 3 == 0:
            break
        await ClockCycles(dut.clk, 100)
    await ClockCycles(dut.clk, 400)
    return got


@cocotb.test()
async def test_i2c_eeprom(dut):
    """designs/i2c.v: write two bytes to a 24C02 model, read them back, NACK a missing target,
    and run once more with the target stretching SCL."""
    Q = 12
    h = await _configure_design(dut, "designs/i2c.v", "i2c", {"Q": Q})
    for stretch in (0, 5 * Q):
        ee = I2CEeprom(dut, h, stretch=stretch)
        ee.drive()
        task = cocotb.start_soon(ee.run())
        acks = await _i2c_xfer(h, dut, [0xA0, 0x10, 0x5A, 0xC3], 4)      # write 0x10: 5A C3
        assert [a & 1 for a in acks] == [0, 0, 0, 0], f"write ACKs {acks}"
        assert ee.mem[0x10:0x12] == b"\x5a\xc3"
        await _i2c_xfer(h, dut, [0xA0, 0x10], 2)                          # set the pointer
        got = await _i2c_xfer(h, dut, [0xA1, 0x00, 0x00], 3)              # read 2 bytes
        assert got[0] & 1 == 0 and got[1:] == [0x5A, 0xC3], f"read {got}"
        nack = await _i2c_xfer(h, dut, [0x60 << 1], 1)                    # nobody at 0x60
        assert nack[0] & 1 == 1
        dut._log.info(f"stretch={stretch} bus log {ee.log}")
        assert ee.log.count("S") == 4 and ee.log.count("P") == 4
        i = ee.log.index(("A", 0xA1))
        assert ee.log[i + 1:i + 4] == [("M", 0), ("M", 1), "P"], "ACK first read, NACK last, STOP"
        task.kill()


async def _drain(h, port, n, dut, tries=40):
    """Read up to n bytes from host RX FIFO `port` (0 or 1), polling the status register."""
    got = []
    for _ in range(tries):
        st = await h.read(0x02)
        if not (st >> (2 + 4 * port)) & 1:
            got.append(await h.read(0x0C + port) & 0xFF)
            if len(got) == n:
                break
        else:
            await ClockCycles(dut.clk, 100)
    return got


@cocotb.test()
async def test_spi_target(dut):
    """designs/spi_target.v: the chip is the SPI peripheral. A bit-banged controller on
    ui[1] SCK / ui[2] MOSI / ui[3] CS_n reads uo[1] MISO. Queued host bytes come back on
    MISO (0xFF once the queue is empty) and every MOSI byte reaches the host RX FIFO."""
    SCK_B, MOSI_B, CSN_B, MISO_B = 1, 2, 3, 1
    T = 8                                                   # SCK half period: clk/16
    h = await _configure_design(dut, "designs/spi_target.v", "spi_target", {})

    async def pins(sck, mosi, csn):
        h._extra = (sck << SCK_B) | (mosi << MOSI_B) | (csn << CSN_B)
        dut.ui_in.value = h.ui | h._extra

    async def xfer(data):
        await pins(0, 0, 0)                                 # CS falls
        await ClockCycles(dut.clk, 2 * T)
        got = []
        for byte in data:
            r = 0
            for i in range(7, -1, -1):
                await pins(0, (byte >> i) & 1, 0)
                await ClockCycles(dut.clk, T)
                r = (r << 1) | ((int(dut.uo_out.value) >> MISO_B) & 1)   # sample at the rise
                await pins(1, (byte >> i) & 1, 0)
                await ClockCycles(dut.clk, T)
            got.append(r)
        await pins(0, 0, 0)
        await ClockCycles(dut.clk, T)
        await pins(0, 0, 1)                                 # CS rises
        await ClockCycles(dut.clk, 4 * T)
        return got

    await pins(0, 0, 1)
    await h.write(0x08, 0x11, 0x22)                         # answers for the first two bytes
    sent = [0xA5, 0x3C, 0x7E]
    got = await xfer(sent)
    rx = await _drain(h, 0, 3, dut)
    dut._log.info(f"controller sent {sent} got {got}; host received {rx}")
    assert got == [0x11, 0x22, 0xFF], "queued bytes on MISO, then idle-high"
    assert rx == sent
    await h.write(0x08, 0x99)                               # second transaction
    got = await xfer([0x01, 0x80])
    rx = await _drain(h, 0, 2, dut)
    assert got == [0x99, 0xFF] and rx == [0x01, 0x80], f"second transaction {got} {rx}"


class I2CController:
    """Bit-banged I2C controller with an open-drain bus model (pull-ups; either side can
    pull SCL or SDA low). Waits while the target stretches SCL."""

    def __init__(self, dut, T):
        self.dut, self.T = dut, T
        self.scl_low = self.sda_low = False
        self.stretch_cycles = 0

    def bus(self):
        oe = int(self.dut.uio_oe.value)
        return (0 if (self.scl_low or oe & 1) else 1), (0 if (self.sda_low or oe & 2) else 1)

    async def run(self):
        while True:
            scl, sda = self.bus()
            self.dut.uio_in.value = scl | (sda << 1)
            await RisingEdge(self.dut.clk)

    async def _scl_high(self):
        self.scl_low = False
        await ClockCycles(self.dut.clk, 3)
        while not self.bus()[0]:                            # target stretching
            self.stretch_cycles += 1
            await RisingEdge(self.dut.clk)
        await ClockCycles(self.dut.clk, self.T)

    async def start(self):
        self.sda_low = False
        await self._scl_high()
        self.sda_low = True
        await ClockCycles(self.dut.clk, self.T)
        self.scl_low = True
        await ClockCycles(self.dut.clk, self.T)

    async def stop(self):
        self.sda_low = True
        await ClockCycles(self.dut.clk, self.T)
        await self._scl_high()
        self.sda_low = False
        await ClockCycles(self.dut.clk, 2 * self.T)

    async def bit(self, b):
        self.sda_low = not b
        await ClockCycles(self.dut.clk, self.T)
        await self._scl_high()
        r = self.bus()[1]
        self.scl_low = True
        await ClockCycles(self.dut.clk, self.T)
        return r

    async def write(self, byte):
        for i in range(7, -1, -1):
            await self.bit((byte >> i) & 1)
        return await self.bit(1) == 0                       # ACK?

    async def read(self, ack):
        r = 0
        for _ in range(8):
            r = (r << 1) | await self.bit(1)
        await self.bit(0 if ack else 1)
        return r


@cocotb.test()
async def test_i2c_target(dut):
    """designs/i2c_target.v at address 0x42: writes, wrong-address NACK, repeated START,
    reads from the host queue, and clock stretching while the queue is empty."""
    A = 0x42
    h = await _configure_design(dut, "designs/i2c_target.v", "i2c_target", {"ADDR": A})
    c = I2CController(dut, T=10)
    task = cocotb.start_soon(c.run())
    await ClockCycles(dut.clk, 20)

    # write two bytes
    await c.start()
    assert await c.write(A << 1), "address ACK"
    assert await c.write(0x5A) and await c.write(0xC3), "data ACKs"
    await c.stop()
    assert await _drain(h, 1, 1, dut) == [A << 1], "address byte on port 1"
    assert await _drain(h, 0, 2, dut) == [0x5A, 0xC3], "data on port 0"

    # nobody at A+1
    await c.start()
    assert not await c.write((A + 1) << 1), "wrong address must be NACKed"
    await c.stop()

    # write, repeated START, read two queued bytes (ACK the first, NACK the last)
    await h.write(0x08, 0x11, 0x22)
    await c.start()
    assert await c.write(A << 1) and await c.write(0x07)
    await c.start()                                         # repeated START
    assert await c.write((A << 1) | 1)
    got = [await c.read(True), await c.read(False)]
    await c.stop()
    assert got == [0x11, 0x22], f"read {got}"
    assert await _drain(h, 1, 2, dut) == [A << 1, (A << 1) | 1]
    assert await _drain(h, 0, 1, dut) == [0x07]

    # read with an empty queue: the target holds SCL low until the host supplies a byte
    await c.start()
    assert await c.write((A << 1) | 1)
    rd = cocotb.start_soon(c.read(False))
    await ClockCycles(dut.clk, 3000)
    assert int(dut.uio_oe.value) & 1, "target should be stretching SCL"
    await h.write(0x08, 0x77)
    v = await rd
    await c.stop()
    dut._log.info(f"stretched {c.stretch_cycles} clocks, then read {v:#x}")
    assert v == 0x77 and c.stretch_cycles > 2000
    await _drain(h, 1, 1, dut)
    task.kill()


class Tap:
    """One JTAG device written from the IEEE 1149.1 state diagram: 4-bit IR, a 32-bit IDCODE
    selected after reset, and BYPASS. Samples TMS and TDI on rising TCK, moves TDO on falling TCK."""

    NEXT = {                                                # state: (TMS=0, TMS=1)
        "reset": ("idle", "reset"), "idle": ("idle", "sel_dr"),
        "sel_dr": ("cap_dr", "sel_ir"), "cap_dr": ("sh_dr", "ex1_dr"), "sh_dr": ("sh_dr", "ex1_dr"),
        "ex1_dr": ("pause_dr", "upd_dr"), "pause_dr": ("pause_dr", "ex2_dr"),
        "ex2_dr": ("sh_dr", "upd_dr"), "upd_dr": ("idle", "sel_dr"),
        "sel_ir": ("cap_ir", "reset"), "cap_ir": ("sh_ir", "ex1_ir"), "sh_ir": ("sh_ir", "ex1_ir"),
        "ex1_ir": ("pause_ir", "upd_ir"), "pause_ir": ("pause_ir", "ex2_ir"),
        "ex2_ir": ("sh_ir", "upd_ir"), "upd_ir": ("idle", "sel_dr"),
    }
    IDCODE = 0b0001

    def __init__(self, idcode):
        self.idcode = idcode
        self.state, self.ir = "pause_dr", 0b0101           # power up somewhere arbitrary
        self.reg, self.width, self.tdo = 0, 1, 1

    def rise(self, tms, tdi):
        if self.state in ("sh_dr", "sh_ir"):
            self.reg = (self.reg >> 1) | (tdi << (self.width - 1))
        elif self.state == "cap_ir":
            self.reg, self.width = 0b0001, 4                # the standard fixes the low bits to 01
        elif self.state == "cap_dr":
            self.reg, self.width = (self.idcode, 32) if self.ir == self.IDCODE else (0, 1)
        self.state = self.NEXT[self.state][tms]

    def fall(self):
        if self.state == "reset":
            self.ir = self.IDCODE
        elif self.state == "upd_ir":
            self.ir = self.reg
        self.tdo = self.reg & 1 if self.state in ("sh_dr", "sh_ir") else 1


@cocotb.test()
async def test_jtag(dut):
    """designs/jtag.v drives a chain of two TAP models: read both IDCODEs, load BYPASS into
    both and shift data through, then resume a scan that stopped in Pause-DR."""
    h = await _configure_design(dut, "designs/jtag.v", "jtag", {"HALF": 12})
    near, far = Tap(0x1B2C3D4F), Tap(0x4BA00477)            # TDI -> near -> far -> TDO
    edges = []

    async def chain():
        last, now = 0, 0
        while True:
            await RisingEdge(dut.clk)
            now += 1
            uo = int(dut.uo_out.value)
            tck, tdi, tms = (uo >> 1) & 1, (uo >> 2) & 1, (uo >> 3) & 1
            if tck and not last:
                edges.append(now)
                mid = near.tdo                              # both devices sample the old values
                near.rise(tms, tdi)
                far.rise(tms, mid)
            elif last and not tck:
                near.fall()
                far.fall()
            last = tck
            h._extra = far.tdo << 1
            dut.ui_in.value = h.ui | h._extra

    h._extra = 1 << 1
    task = cocotb.start_soon(chain())

    async def clock(tms, tdi):
        """Send equal-length bit lists, padded with TMS=0 to whole bytes; return the TDO bits."""
        tms, tdi = list(tms), list(tdi)
        assert len(tms) == len(tdi)
        pad = -len(tms) % 8
        tms, tdi, out = tms + [0] * pad, tdi + [0] * pad, []
        for i in range(0, len(tms), 8):
            await h.write(0x09, sum(b << k for k, b in enumerate(tms[i:i + 8])))
            await h.write(0x08, sum(b << k for k, b in enumerate(tdi[i:i + 8])))
            got = await _drain(h, 0, 1, dut)
            assert len(got) == 1, "one TDO byte per pair"
            out += [(got[0] >> k) & 1 for k in range(8)]
        return out

    def bits(v, n):
        return [(v >> k) & 1 for k in range(n)]

    def value(b):
        return sum(x << k for k, x in enumerate(b))

    async def scan(ir, data):
        """Run-Test/Idle -> Shift -> Run-Test/Idle, returning the bits shifted out."""
        pre = [1, 1, 0, 0] if ir else [1, 0, 0]
        tms = pre + [0] * (len(data) - 1) + [1, 1, 0]
        out = await clock(tms, [0] * len(pre) + data + [0, 0])
        assert near.state == far.state == "idle"
        return out[len(pre):len(pre) + len(data)]

    await clock([1] * 5 + [0], [0] * 6)                     # five TMS=1 clocks reset any TAP
    assert near.state == far.state == "idle"
    ids = value(await scan(False, bits(0, 64)))
    assert (ids & 0xFFFFFFFF, ids >> 32) == (far.idcode, near.idcode), f"IDCODEs {ids:#x}"

    ir_out = value(await scan(True, bits(0xFF, 8)))         # all ones selects BYPASS
    assert ir_out == 0x11, "each device captures 0001 in its IR"
    assert near.ir == far.ir == 0xF
    data = 0x5A3C9
    out = value(await scan(False, bits(data, 22)))
    assert out == data << 2, "two BYPASS bits delay the data by two clocks"

    # stop a scan in Pause-DR after 5 bits, wait there, then resume it
    await clock([1] * 5 + [0], [0] * 6)
    out = await clock([1, 0, 0] + [0] * 4 + [1, 0], [0] * 9)          # ... Exit1, Pause (7 pad)
    first = out[3:8]
    assert near.state == far.state == "pause_dr"
    out = await clock([1, 0] + [0] * 58 + [1, 1, 0], [0] * 63)        # Exit2, Shift 59 bits
    assert value(first + out[2:61]) == ids, "a paused scan resumes where it stopped"

    gaps = [b - a for a, b in zip(edges, edges[1:])]
    dut._log.info(f"IDCODEs {far.idcode:#x} {near.idcode:#x}, {len(edges)} TCKs, period {min(gaps)} clk")
    assert min(gaps) == 24, "TCK never runs faster than clk / (2 * HALF)"
    task.kill()


def _parity(v):
    return bin(v).count("1") & 1


class SwdTarget:
    """One SWD debug port written from the Arm ADIv5 rules, with a memory access port behind it.

    It starts in JTAG mode and needs the 0xE79E switch sequence and then a line reset. After a
    line reset it answers nothing until DPIDR is read. A malformed request locks it until the next
    line reset. AP reads are posted: each returns the result of the one before. A write with bad
    parity sets WDATAERR, which faults AP accesses until ABORT clears it."""

    OK, WAIT, FAULT = 0b001, 0b010, 0b100
    WDATAERR = 1 << 7

    def __init__(self, dpidr):
        self.dpidr = dpidr
        self.swd = False
        self.drive = None                                   # None = released
        self.ones, self.history, self.after_ones = 0, 0, None
        self.proto = None
        self.mem, self.tar, self.csw, self.select = {}, 0, 0, 0
        self.power, self.sticky, self.posted = 0, 0, 0
        self.busy = 0                                       # answer WAIT to this many AP requests
        self.log = []

    def rise(self, line):
        """One rising SWCLK edge that samples `line`. Updates self.drive for the next clock."""
        if line:
            self.ones += 1
            if self.ones == 50 and self.swd:                # line reset
                self.log.append("reset")
                self.proto = None
        else:
            if self.ones >= 50:
                self.after_ones = 0
                if self.swd:
                    self.proto = self._protocol()
                    next(self.proto)
            self.ones = 0
        if not self.swd:
            # 16 bits right after 50+ ones, LSB first. The first of them is the 0 that ended the run.
            if self.after_ones is not None:
                self.history |= line << self.after_ones
                self.after_ones += 1
                if self.after_ones == 16:
                    self.swd = self.history == 0xE79E
                    self.after_ones, self.history = None, 0
            return
        self.drive = self.proto.send(line) if self.proto else None

    def _locked(self):
        self.log.append("locked")
        while True:
            yield None

    def _protocol(self):
        """Each yield sets SWDIO after one rising edge and returns the level at the next one."""
        fresh = True
        idle = 0
        while True:
            if not (yield None):
                idle += 1
                continue
            req = 1
            for k in range(1, 8):
                req |= (yield None) << k
            ap, read, addr = (req >> 1) & 1, (req >> 2) & 1, ((req >> 3) & 3) << 2
            good = _parity((req >> 1) & 0xF) == (req >> 5) & 1 and req >> 6 == 0b10
            if not good or (fresh and (idle < 2 or (ap, read, addr) != (0, 1, 0))):
                yield from self._locked()
            fresh = False
            always = not ap and (addr == 0 or (read and addr == 4))
            if ap and self.busy:
                self.busy -= 1
                ack = self.WAIT
            elif self.sticky and not always:
                ack = self.FAULT
            else:
                ack = self.OK
            self.log.append((ack, "AP" if ap else "DP", "R" if read else "W", addr))
            yield None                                      # turnaround
            for k in range(3):
                yield (ack >> k) & 1
            if ack != self.OK:
                yield None                                  # turnaround
            elif read:
                v = self._read(ap, addr)
                for k in range(32):
                    yield (v >> k) & 1
                yield _parity(v)
                yield None                                  # turnaround
            else:
                yield None                                  # turnaround
                v = 0
                for k in range(32):
                    v |= (yield None) << k
                if (yield None) != _parity(v):
                    self.sticky = self.WDATAERR
                else:
                    self._write(ap, addr, v)
            idle = 0

    def _read(self, ap, addr):
        if not ap:
            return {0x0: self.dpidr, 0x4: self.power | (self.power << 1) | self.sticky,
                    0x8: 0, 0xC: self.posted}[addr]
        last = self.posted
        self.posted = {0x0: self.csw, 0x4: self.tar, 0x8: 0, 0xC: self.mem.get(self.tar, 0)}[addr]
        if addr == 0xC:
            self.tar += 4
        return last

    def _write(self, ap, addr, v):
        if ap and addr == 0xC:
            self.mem[self.tar] = v
            self.tar += 4
        elif ap and addr == 0x4:
            self.tar = v
        elif ap and addr == 0x0:
            self.csw = v
        elif not ap and addr == 0x0 and v & (1 << 3):       # ABORT.WDERRCLR
            self.sticky = 0
        elif not ap and addr == 0x4:
            self.power = v & 0x50000000                     # power-up requests, acked one bit up
        elif not ap and addr == 0x8:
            self.select = v


@cocotb.test()
async def test_swd(dut):
    """designs/swd.v against an SWD debug port model: switch from JTAG, read DPIDR, write and
    read memory through the access port, then WAIT, a parity fault and a malformed request."""
    HALF_CLK = 12
    h = await _configure_design(dut, "designs/swd.v", "swd", {"HALF": HALF_CLK})
    t = SwdTarget(0x2BA01477)
    edges, setup, clashes = [], [], []

    async def bus():
        last_clk, last_host, now, changed = 0, None, 0, 0
        while True:
            await RisingEdge(dut.clk)
            now += 1
            swclk = (int(dut.uo_out.value) >> 1) & 1
            host = int(dut.uio_out.value) & 1 if int(dut.uio_oe.value) & 1 else None
            if host != last_host:
                changed = now
            if host is not None and t.drive is not None:
                clashes.append(now)
            line = host if host is not None else t.drive if t.drive is not None else 1
            if swclk and not last_clk:
                edges.append(now)
                setup.append(now - changed)
                t.rise(line)
                line = host if host is not None else t.drive if t.drive is not None else 1
            last_clk, last_host = swclk, host
            dut.uio_in.value = line

    dut.uio_in.value = 1
    task = cocotb.start_soon(bus())

    async def clock(seq):
        """Send a list of 0, 1 or None (released) and return the level seen in each clock."""
        assert len(seq) % 8 == 0
        out = []
        for i in range(0, len(seq), 32):                    # the FIFOs hold 4 bytes
            chunk = seq[i:i + 32]
            pairs = [chunk[j:j + 8] for j in range(0, len(chunk), 8)]
            await h.write(0x09, *[sum((b is not None) << k for k, b in enumerate(p)) for p in pairs])
            await h.write(0x08, *[sum((b or 0) << k for k, b in enumerate(p)) for p in pairs])
            got = await _drain(h, 0, len(pairs), dut)
            assert len(got) == len(pairs), "one SWDIO byte per pair"
            out += [(g >> k) & 1 for g in got for k in range(8)]
        return out

    def bits(v, n):
        return [(v >> k) & 1 for k in range(n)]

    def value(b):
        return sum(x << k for k, x in enumerate(b))

    def request(ap, read, addr):
        f = ap | (read << 1) | ((addr >> 2) << 2)
        return 1 | (f << 1) | (_parity(f) << 5) | (1 << 7)

    async def access(ap, read, addr, data=0, flip=0):
        """One transfer. Returns (ack, data), and skips the data phase unless the ACK is OK."""
        out = await clock([0] * 4 + bits(request(ap, read, addr), 8) + [None] * 4)
        ack = value(out[13:])
        if ack != t.OK:
            await clock([None] + [0] * 7)
            return ack, None
        if not read:
            await clock([None] + bits(data, 32) + [_parity(data) ^ flip] + [0] * 6)
            return ack, None
        out = await clock([None] * 34 + [0] * 6)
        v = value(out[:32])
        assert out[32] == _parity(v), "read parity"
        return ack, v

    async def line_reset():
        await clock([1] * 56 + [0] * 8)

    DP, AP, W, R = 0, 1, 0, 1
    assert request(DP, R, 0x0) == 0xA5, "the well-known DPIDR read request"

    await line_reset()                                      # still in JTAG mode, so no answer
    assert await access(DP, R, 0x0) == (0b111, None), "pull-up reads as ACK 111"
    await clock([1] * 56 + bits(0xE79E, 16))                # JTAG-to-SWD
    assert t.swd
    await line_reset()
    assert await access(DP, R, 0x0) == (t.OK, t.dpidr)

    await access(DP, W, 0x4, 0x50000000)                    # power up the debug domain
    assert await access(DP, R, 0x4) == (t.OK, 0xF0000000)
    await access(DP, W, 0x8, 0)                             # select AP 0, bank 0
    words = [0xDEADBEEF, 0x00000001, 0xFFFFFFFF]
    await access(AP, W, 0x4, 0x20000000)
    for w in words:
        assert await access(AP, W, 0xC, w) == (t.OK, None)
    assert t.mem == {0x20000000 + 4 * i: w for i, w in enumerate(words)}
    await access(AP, W, 0x4, 0x20000000)
    await access(AP, R, 0xC)                                # posted: the data comes one read later
    got = [(await access(AP, R, 0xC))[1], (await access(AP, R, 0xC))[1], (await access(DP, R, 0xC))[1]]
    assert got == words, f"read back {[hex(g) for g in got]}"

    # the target is busy twice, and the host repeats the same request until it gets OK
    t.busy = 2
    acks = [(await access(AP, W, 0x4, 0x20000100))[0] for _ in range(3)]
    assert acks == [t.WAIT, t.WAIT, t.OK] and t.tar == 0x20000100

    # a data parity error faults the next AP access until ABORT clears it
    await access(AP, W, 0xC, 0x12345678, flip=1)
    assert 0x20000100 not in t.mem
    assert (await access(AP, W, 0xC, 1))[0] == t.FAULT
    assert (await access(DP, R, 0x4))[1] & t.WDATAERR
    await access(DP, W, 0x0, 1 << 3)
    assert (await access(AP, W, 0xC, 0x12345678))[0] == t.OK
    assert t.mem[0x20000100] == 0x12345678

    # a request with bad parity gets no answer until a line reset
    out = await clock([0] * 4 + bits(0xA5 ^ 0x20, 8) + [None] * 4)
    assert value(out[13:]) == 0b111 and t.log[-1] == "locked"
    await line_reset()
    assert await access(DP, R, 0x0) == (t.OK, t.dpidr)

    gaps = [b - a for a, b in zip(edges, edges[1:])]
    dut._log.info(f"{len(edges)} SWCLKs, period {min(gaps)} clk, setup {min(setup)} clk, log {t.log}")
    assert not clashes, "host and target must never drive SWDIO together"
    assert min(gaps) == 2 * HALF_CLK, "SWCLK never runs faster than clk / (2 * HALF)"
    assert min(setup) >= HALF_CLK - 2, "SWDIO settles well before the rising edge"
    task.kill()
