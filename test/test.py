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
