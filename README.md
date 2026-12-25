![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# Weft

Weft is a small FPGA on a [Tiny Tapeout](https://tinytapeout.com) 8x4 tile. I built it for the Jane Street protocol emulator competition. The chip has no UART, SPI, I2C, JTAG or SWD logic. Each protocol is an ordinary Verilog design that Weft's own toolchain compiles to a bitstream. A host loads that bitstream over SPI after power-up.

To add a protocol you write Verilog. The silicon does not change. I wrote the JTAG and SWD designs after the layout had already passed signoff and neither needed an edit to the chip.

```mermaid
flowchart LR
  V["Your protocol<br/>in Verilog"] --> T["Weft toolchain<br/>Yosys, place, route"] --> B["138-frame<br/>bitstream"]
  B --> H["SPI host port"]
  subgraph chip [Weft chip]
    H --> C["Config memory"] --> F["96 logic cells<br/>4-input LUT + flip-flop"]
    H <--> Q["Byte FIFOs"] <--> S["2 shift registers"] <--> F
    M["4 timers"] <--> F
  end
  F <--> P["5 inputs, 7 outputs<br/>8 two-way pins"]
```

## Protocols

| Design | Role | Logic cells (of 96) |
|---|---|---|
| [`jtag.v`](designs/jtag.v) | Controller for any TAP chain | 16 |
| [`swd.v`](designs/swd.v) | Controller for Arm debug ports | 16 |
| [`spi_target.v`](designs/spi_target.v) | Target, mode 0 | 18 |
| [`spi.v`](designs/spi.v) | Controller, mode 0, full duplex | 22 |
| [`uart.v`](designs/uart.v) | Transmit and receive, 8N1 | 38 |
| [`i2c.v`](designs/i2c.v) | Controller with clock stretching | 47 |
| [`i2c_target.v`](designs/i2c_target.v) | Target with clock stretching | 70 |

## How I know it works

A bug in a chip like this can hide in the fabric, the toolchain or the protocol design. I check them separately.

- A formal proof shows that the configured fabric matches the synthesised netlist of each design for every input sequence. I flip bitstream bits to confirm that the proof can fail.
- Lockstep simulation runs the fabric beside that netlist with random inputs and compares every pad on every cycle.
- Full-chip tests load each bitstream through the host port. UART loops back to itself. Every other protocol talks to a model that I wrote from the protocol's rules.
- The UART, SPI, I2C and JTAG tests also pass on the netlist that comes out of the layout flow. SWD is newer and has not run there yet.

[`docs/verification.md`](docs/verification.md) covers each layer with the bugs it found and the gaps that remain.

## Layout

The design passes the Tiny Tapeout layout flow and precheck for IHP's 130 nm CMOS5L process. It signs off at 50 MHz for a design with one LUT between flip-flops. Designs with deeper logic need a slower clock.

![Layout of the Weft chip](docs/images/layout.jpg)

## Try it

You need Python 3.11 or newer with Verilator and Yosys on your path.

```bash
pip install -r test/requirements.txt

# compile a protocol to a bitstream
python -m sw.weft.pnr designs/jtag.v --top jtag

# prove that the configured fabric matches the design
cd sw && python -m weft.formal_eq ../designs/jtag.v --top jtag

# load every protocol into the full chip and run it
cd ../test && make
```

[`docs/info.md`](docs/info.md) has the host register map and the steps to load a bitstream on real hardware.

## Where things are

| Path | Contents |
|---|---|
| `src/` | The chip. A script generates `weft_fabric.v` from `sw/weft/arch.py`. |
| `sw/weft/` | Toolchain, lockstep and equivalence proofs |
| `designs/` | Protocol designs |
| `formal/` | Properties of the timers, shift registers, FIFOs and config memory |
| `test/` | Full-chip tests |
| `attic/` | An earlier processor-style draft that this design replaced |

I used Claude Code to write much of this project. The verification document says how I checked its work.

## License

Apache 2.0
