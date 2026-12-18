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
