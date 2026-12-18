# How Weft is verified

Weft is a small FPGA, so "does it work" is really two questions:

1. **Does the fabric do what the bitstream says?** If the generated hardware, the router's
   model of it and the bitstream writer disagree by one bit, every design breaks in a way
   that looks like a protocol bug.
2. **Does each protocol design do what the protocol says?** A perfect fabric running a
   wrong UART is still a wrong UART.

We check these separately, because a check that mixes them can pass for the wrong reason.
Bugs found by each layer are listed at the end.

## Layer 0: one description, so things can't drift

`sw/weft/arch.py` is the only place the architecture is written down: cluster count, input
candidates, local crossbar, the configuration bit layout. `genrtl.py` generates
`src/weft_fabric.v` from it, and the placer, router and bitstream writer (`pnr.py`) read the
same object. A change to the architecture regenerates the RTL and the toolchain together.
There is no hand-kept second copy of the routing pattern for anyone to forget to update.

## Layer 1: the toolchain refuses designs it can't map exactly

`pnr.py` synthesises the user's Verilog with Yosys (`abc -lut 4`), then:

- **Routing is exact, not heuristic.** Every route is one global hop plus one local hop, so
  routing a cluster is a bipartite matching between the signals it needs and its input
  pins. We solve that with max-flow. If a matching exists, the router finds it. If not,
  the placer tries another placement and finally reports an error. It never emits a
  partial route.
- **No combinational loops.** The fabric's routing muxes form structural loops in the
  silicon. `check_acyclic()` rejects any design that would close one through configured
  LUTs, so a bitstream can't make a ring oscillator.
- **Only known primitives.** Anything other than LUTs, `clk` flip-flops, `WEFT_TIMER` and
  `WEFT_SERDES` is an error, and so is driving the host's MISO pin `uo[7]`.

## Layer 2: lockstep, fabric vs. the design's own netlist

`python -m weft.lockstep designs/<x>.v --top <x>` builds two models of the same design and
runs them side by side:

- **DUT:** the real generated `weft_fabric` RTL (with the real timer and SERDES blocks),
  configured by loading the bitstream frames.
- **Reference:** `refnet.py` writes Yosys's synthesised netlist straight out as Verilog with
  the same ports. It never sees placement, routing or the bitstream, so it is independent
  of everything Layer 1 produced.

Every cycle, both get the same random stimulus: pad inputs toggle, host TX bytes appear and
vanish, and RX back-pressure changes. The bench compares all 23 pad outputs, every FIFO
pop and push, and each pushed byte. Any difference is a mismatch. CI runs this for every
protocol design on every push (`.github/workflows/test.yaml`).

| Design | BLEs used (of 96) | Timers | Ports | Lockstep (3 seeds) |
|---|---|---|---|---|
| `designs/uart.v` (TX + RX) | 38 | 2 | 2 | 0 mismatches / 3M cycles |
| `designs/spi.v` (controller, mode 0) | 22 | 1 | 1 | 0 mismatches / 3M cycles |
| `designs/i2c.v` (controller) | 47 | 1 | 2 | 0 mismatches / 3M cycles |
| `designs/stress.v` (W=8/12/16) | 46 / 67 / 85 | | | routability regression |

What lockstep does **not** prove: that the design is a correct protocol. It shows the
fabric is a faithful implementation of whatever the design says, bugs included.

## Layer 3: full chip, protocol against an independent peer

`test/test.py` (cocotb, Verilator) simulates the whole Tiny Tapeout top level. The test
talks to the chip only the way the RP2350 on the demo board will: it bit-bangs the host
SPI port, reads the ID register, streams all 138 configuration frames, starts the
fabric, and then moves bytes through the host FIFOs. At the pins, each protocol meets a
behavioural model written from the protocol's rules, not from our RTL:

- **UART:** TX looped back into RX at the pins. 8 bytes, including `0x00` and `0xFF`, go
  out and come back.
- **SPI:** a mode-0 target model samples MOSI on rising SCK and drives MISO on falling SCK.
  It answers `0xA5` and then the inverse of each byte it received, and records CS-framed
  transactions. The test checks that the target sees all four bytes in **one** CS window
  and that the host receives exactly the full-duplex replies.
- **I2C:** an open-drain bus with pull-ups (the chip only drives `uio_oe`) and a
  24C02-style EEPROM model at 0x50 that detects START/STOP from SDA edges while SCL is high.
  The test writes two bytes, sets the pointer, and reads the bytes back. The controller
  must ACK the first read byte and NACK the last. Addressing an absent target must return
  a NACK. The whole sequence runs a second time with the target **stretching SCL** after
  every ACK.

## Layer 4: physical implementation

The GDS flow (LibreLane, IHP sg13cmos5l) runs in GitHub Actions. LUT outputs go through
`weft_cut` buffers that `src/weft.sdc` disables for timing, so STA checks each
fabric hop against a per-hop budget instead of timing impossible 96-LUT chains through
the routing muxes. Configuration latch outputs are false paths, because they are static
while the fabric runs.

The hop budget is 15 ns, checked at all three corners, which is about 10 ns typical. It
is set from measurement, not hope. After detailed routing, the worst hop was about 14 ns
at the slow corner (1.08 V, 125 °C) and about 9 ns typical. A bitstream whose deepest
path between flip-flops is d LUTs therefore runs at up to 1 / (d × 15 ns) in the worst
case, so a one-LUT-deep design runs at the full 50 MHz signoff clock. For hold, a cut
output's earliest arrival is referenced to a real flip-flop's clock pin plus clock-to-Q
and two mux levels (0.3 ns). Referencing the ideal clock instead made all 96 cuts fail
hold by the clock insertion delay.

## Bugs the layers caught

| Found by | Bug | Fix |
|---|---|---|
| GDS lint | config memory latches tripped `LINTER_ERROR_ON_LATCH` | latches kept on purpose, mapped to `sg13cmos5l_dlhrq` |
| STA / GDS | timing repair OOM, WNS −276 ns, from STA following fabric loops | `weft_cut` buffers + `weft.sdc` hop budget, Yosys loops 10,389 → 0 |
| Global routing | demand 91 %, Metal3 116 %, ~283K DRC violations | sparser crossbar (cand 32→16, cin 16→12), area −28 % |
| Signoff STA | 66 of 76 slow-corner setup violations started at the single `run` flip-flop that releases fabric reset | `run` held in 13 identical flip-flops, one per cluster plus one for the hard blocks |
| Signoff STA | hold failed on all 96 cuts at every corner, an SDC artifact | cut hold arrival referenced to a flip-flop clock pin |
| Layer 3 SPI target | MOSI changed on the same clock as rising SCK, so the target sampled every byte one bit late (`0x9F` read as `0x3F`) | sample MISO into a flop on the rise, shift on the fall |
| Layer 3 I2C, stretching | STOP released SDA while a target was still holding SCL low, so no STOP appeared on the bus | STOP waits for SCL high, like every data bit |

Both protocol bugs passed lockstep. The fabric faithfully ran a design that was wrong.
That is the reason for Layers 2 and 3 being separate.

## Layer 5: the same tests on the hardened netlist

The full cocotb suite also runs on the gate-level netlist that comes out of the GDS flow,
with the IHP cell models (`.github/workflows/gl.yaml`, `GATES=yes`). The chip that signs off
is configured over its own SPI host port and then passes the UART, SPI and I2C tests.
Commit f8f5d43 passed GDS, Tiny Tapeout precheck and all 4 gate-level tests.

## Not done yet

- Formal checks (SymbiYosys) on the host port and configuration memory.
- Target-role designs (SPI target, I2C target).

## Use of AI tools

The architecture, toolchain, RTL, tests and this document were written with Claude Code
(Anthropic). Design decisions came from the author: going fabric-only instead of a
PIO-style core, and shrinking the routing for area. Each one was checked against the
layers above, not taken on trust. The behavioural peer models in Layer 3 are deliberately
written from protocol rules rather than from the RTL, so the same assistant writing both
sides can't hide one bug behind another.
