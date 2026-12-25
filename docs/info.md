## How it works

Weft is a small FPGA. The chip contains no UART, SPI or I2C logic of its own: every
protocol is an ordinary Verilog design, compiled by Weft's own toolchain into a
bitstream and loaded over SPI after power-up.

The fabric has 96 basic logic elements (BLEs) in 12 clusters of 8. Each BLE is a
4-input lookup table with an optional flip-flop. Each cluster has 12 input pins, each
selecting one of 16 global signals, and each LUT pin selects one of 16 of the
cluster's 20 signals. Two kinds of generic hard blocks sit
beside them, because protocols spend most of their logic on counting and shifting:

- four programmable timers that produce a one-cycle tick every N clocks, with
  restart from the fabric (bit clocks, timeouts, baud rates);
- two shift registers attached to byte FIFOs that connect to the host, so the
  fabric only builds the framing and the host exchanges whole bytes.

The bitstream decides what every free pin does. The fabric reads `ui[3:0]`, `ui[7]`
and the eight `uio` inputs, and drives `uo[6:0]` and the eight `uio` outputs together
with their output enables. `ui[6:4]` and `uo[7]` are the host SPI port. The configuration memory is 138 frames of 32 bits, built from
latches written one frame at a time.

The toolchain (`sw/weft/`) runs Yosys to synthesise the user's Verilog into 4-input
LUTs and flip-flops, places and routes it with Weft's own placer and router, and writes
the frames. The same architecture description (`sw/weft/arch.py`) generates both the
fabric RTL and the toolchain's routing model, so the two cannot drift apart. The
toolchain rejects any design that would close a combinational loop through the fabric.

Example designs: the UART in `designs/uart.v` (115200 baud TX and RX) uses 38 of the 96
BLEs, the SPI controller in `designs/spi.v` (mode 0, full duplex) uses 22, and the I2C
controller in `designs/i2c.v` (open drain on `uio[1:0]`, reads and writes, ACK/NACK, clock
stretching) uses 47. The same fabric also plays the other role: `designs/spi_target.v`
(the chip as an SPI peripheral) uses 18 BLEs, and `designs/i2c_target.v` (answers at a set
address, stretches SCL while the host has no data ready) uses 70. The JTAG controller in
`designs/jtag.v` uses 16; the host sends TMS and TDI bytes in pairs and reads TDO back. The
SWD controller in `designs/swd.v` also uses 16; the host sends a drive mask with each data
byte, which turns the two-way SWDIO pin around. How all of this is checked, including a
formal proof that the configured fabric matches each design, is in
[verification.md](verification.md).

## How to test

The host (for example the demo board's RP2350) talks to the chip over SPI mode 0, MSB
first, with SCK at most clk/8. A transaction is CS low, one byte `{rd, addr[6:0]}`,
then one or more 32-bit words at that address.

| addr | access | meaning |
|------|--------|---------|
| 0x00 | read   | ID, reads `0x57454654` ("WEFT") |
| 0x01 | r/w    | bit 0: run (0 holds the fabric in reset) |
| 0x02 | read   | FIFO status (empty and full flags per port) |
| 0x03 | r/w    | configuration frame address |
| 0x04 | write  | write one configuration frame, then increment the frame address |
| 0x05 | read   | number of configuration bits |
| 0x08, 0x09 | write | push a byte into port 0 or port 1's TX FIFO |
| 0x0C, 0x0D | read  | pop a byte from port 0 or port 1's RX FIFO |

To load and run a design:

1. Compile it: `python -m sw.weft.pnr designs/uart.v --top uart`. This writes
   `build/uart/uart.bit.hex`.
2. Write 0 to register 0x01, write 0 to 0x03, then write every frame from the hex file
   to 0x04 in order.
3. Write 1 to 0x01 to release the fabric.

For the UART example, connect `uo[0]` (TX) to `ui[0]` (RX), write bytes to 0x08, and
read the same bytes back from 0x0D.

The cocotb test in `test/` does exactly this through the full chip RTL. Run it with
`cd test && make`. It needs Verilator and Yosys.

## External hardware

None for the loopback demo; a jumper from `uo[0]` to `ui[0]` is enough. Other
protocols use whichever pins their design assigns, for example a PMOD with an I2C or
SPI device.
