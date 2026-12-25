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
| `designs/spi_target.v` (target, mode 0) | 18 | 0 | 1 | 0 mismatches / 600K cycles |
| `designs/i2c_target.v` (target, stretching) | 70 | 0 | 2 | 0 mismatches / 600K cycles |
| `designs/jtag.v` (controller) | 16 | 1 | 2 | 0 mismatches / 600K cycles |
| `designs/swd.v` (controller) | 16 | 1 | 2 | 0 mismatches / 600K cycles |
| `designs/stress.v` (W=8/12/16) | 46 / 67 / 85 | | | routability regression |

Random stimulus has a blind spot: it rarely produces a long, well-formed pin sequence. It
never clocks a full SPI byte into the target designs, and it never addresses the I2C target
by its own address, so lockstep barely exercises those two. Layer 2b closes that gap for
every design.

What lockstep does **not** prove: that the design is a correct protocol. It shows the
fabric is a faithful implementation of whatever the design says, bugs included.

## Layer 2b: formal proof, fabric vs. the design's own netlist

`python -m weft.formal_eq designs/<x>.v --top <x>` proves what lockstep samples: for
**every** input sequence, forever after reset, the configured fabric and the reference
netlist produce the same pad outputs, FIFO pops, pushes and pushed bytes.

- **Inductive step.** The fabric side is the real generated RTL with the bitstream tied on
  as a constant, so Yosys folds the routing muxes away and checks the LUT tables, pin
  permutations and sink selections that bitgen wrote. pnr knows which BLE holds each
  netlist flip-flop and which hard block holds each timer and SERDES. The tool renames the
  reference registers to match, then Yosys `equiv_induct` proves: if every matched register
  agrees in one cycle, then all outputs and all matched registers agree in the next, for any
  inputs.
- **Base case.** While `frst` is high, both sides load each register's init value and hold
  every output at 0. Both use the same timer and SERDES RTL. For BLEs, the tool checks the
  bitstream's init bit against the netlist's init value before the proof starts.
- **Not vacuous.** `--mutants N` flips N random configuration bits of the used BLEs, one at
  a time; each mutated bitstream must fail the proof. On the UART, 11 of 12 were rejected.
  The twelfth flipped a LUT entry that the BLE's unused input pins can never select, so the
  mutant really is equivalent, and the proof was right to accept it.

| Design | Matched FFs / timers / SERDES | Equivalence |
|---|---|---|
| `uart.v` (DIV 8 and 521) | 11 / 2 / 2 | proved |
| `spi.v` (HALF 3 and 30) | 8 / 1 / 1 | proved |
| `i2c.v` (Q 3 and 150) | 13 / 1 / 2 | proved |
| `spi_target.v` | 13 / 0 / 1 | proved |
| `i2c_target.v` | 19 / 0 / 2 | proved |
| `jtag.v` (HALF 30) | 9 / 1 / 2 | proved |
| `swd.v` (HALF 30) | 9 / 1 / 2 | proved |

Each proof takes about 4 seconds. CI runs them in the `formal` job of `test.yaml`.

### Hard-block properties

`formal/run.py` checks the fixed blocks against short specs with Yosys and
`yosys-smtbmc` (yices in CI, z3 locally). Each check also has `cover` statements, which
must be reachable so that a property can't pass just because its trigger never happens.

| Block | Property | Method |
|---|---|---|
| `weft_fifo` | level ≤ 4; `full` and `empty` match the level | k-induction (unbounded) |
| `weft_fifo` | bytes come out in order, matching a shadow queue, including fill, drain and wrap | bounded, 12 cycles (3 wraps of depth 4); cover: full |
| `weft_serdes` | load and shift semantics for MSB- and LSB-first; pop only on load with `tx_valid`; quiet in reset | k-induction (unbounded) |
| `weft_timer` | tick exactly `phase` cycles after a restart, then every `period+1`; never in reset | bounded, 30 cycles, all period and phase values < 6 |
| `weft_cfgmem` | an accepted write lands in only the addressed frame 2 cycles later; writes during the latch sequence are ignored; reset clears everything | bounded, 16 cycles; latches modelled by `async2sync` |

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
- **SPI target** (`spi_target.v`, the chip as the peripheral): a bit-banged controller
  clocks 3 bytes while the host has queued 2 replies. The controller must read the two
  replies and then `0xFF` (idle high), and the host must receive all 3 MOSI bytes. A second
  transaction checks the queue refills cleanly.
- **I2C target** (`i2c_target.v` at 0x42): a bit-banged open-drain controller that honours
  stretching. It writes 2 bytes; addresses 0x43 (must be NACKed); does a write, then a
  repeated START into a 2-byte read (ACK, then NACK); then reads with an empty host queue.
  The target must hold SCL low until the host supplies a byte. In the passing run it held
  SCL low for 3,393 clocks, then returned `0x77`. The host sees each transaction's address
  byte on port 1 and the data on port 0.
- **JTAG** (`jtag.v`): a chain of two TAP models written from the IEEE 1149.1 state diagram.
  The test resets both, reads both IDCODEs in one 64-bit scan, loads BYPASS into both and
  checks that data comes back two clocks late. It then stops an IDCODE scan in Pause-DR
  after 5 bits and resumes it. I broke the design three ways to check the test (late TDO
  sampling, TMS bit order, 7 clocks per byte) and it failed each time.
- **SWD** (`swd.v`): a debug port model written from the Arm ADIv5 rules with a memory access
  port behind it. The test switches the target from JTAG, resets the line, reads DPIDR, and
  writes three words to memory and reads them back. The target then answers WAIT twice,
  faults after a data parity error until the host clears it, and ignores a malformed request
  until the next line reset. The bench fails if both sides ever drive SWDIO in the same
  clock. I broke the design five ways (late sampling, mask bit order, 7 clocks per byte,
  releasing SWDIO one clock late, never releasing it) and the test failed each time.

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
| Layer 1 (pnr refused) | I2C target: one flip-flop fed the `si` input of both SERDES blocks, and their routing candidate sets don't overlap | port 1 takes SDA from the previous-cycle flop, which holds the same value at every SCL rise |
| Layer 1 (pnr refused) | JTAG: one signal drove `load` and `shift` on both SERDES blocks, with the same routing limit | the TMS SERDES loads and shifts one clock after TDI |
| Layer 3 I2C, stretching | STOP released SDA while a target was still holding SCL low, so no STOP appeared on the bus | STOP waits for SCL high, like every data bit |

Both protocol bugs passed lockstep. The fabric faithfully ran a design that was wrong.
That is the reason for Layers 2 and 3 being separate.

## Layer 5: the same tests on the hardened netlist

The full cocotb suite also runs on the gate-level netlist that comes out of the GDS flow,
with the IHP cell models (`.github/workflows/gl.yaml`, `GATES=yes`). The chip that signs off
is configured over its own SPI host port and then passes the UART, SPI and I2C tests.
Commit f8f5d43 passed GDS, Tiny Tapeout precheck and all 4 gate-level tests. The same
signed-off netlist later also passed the SPI-target and I2C-target tests, 6 of 6 (run
50371516230). The fabric hardware is unchanged; these are new bitstreams on the same chip.
A new layout run on commit dbc893b passed GDS and precheck, and its netlist passes all 7 tests
with JTAG included (run 51721471217). The SWD design is newer than those runs.

## Not done yet

- Formal properties of the host SPI port (`weft_host`) itself. It is covered by the
  full-chip and gate-level tests, but not by proofs.
- The FIFO order, timer and config-memory checks are bounded, not unbounded. The ports
  don't expose enough internal state for plain k-induction.
- The equivalence proof runs at RTL. The gate-level netlist is covered by Layer 5 tests,
  not by a proof.

## Use of AI tools

The architecture, toolchain, RTL, tests and this document were written with Claude Code
(Anthropic). Design decisions came from the author: going fabric-only instead of a
PIO-style core, and shrinking the routing for area. Each one was checked against the
layers above, not taken on trust. The behavioural peer models in Layer 3 are deliberately
written from protocol rules rather than from the RTL, so the same assistant writing both
sides can't hide one bug behind another.
