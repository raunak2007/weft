# Loom ISA and register reference (v0.1)

Loom is a reprogrammable protocol emulator: **4 independent engines** ("shuttles"),
each with a private 32 x 16-bit program memory, sharing a 32-pin I/O space, 8 IRQ
flags and a host SPI port. Protocols are firmware; nothing protocol-specific is in silicon.

## Pin space (32 pins, shared by all engines)

| Pin   | Physical      | Engine can drive        | Engine reads                    |
|-------|---------------|-------------------------|---------------------------------|
| 0-7   | `uio[0..7]`   | value + output enable   | pad input (2-FF synchronised)   |
| 8-14  | `uo[0..6]`    | value                   | the value being driven          |
| 15    | `uo[7]`       | — (host MISO)           | MISO                            |
| 16-23 | `ui[0..7]`    | —                       | pad input (2-FF synchronised)   |
| 24-31 | virtual       | value                   | the value being driven          |

Virtual pins 24-31 have no pad: they are internal wires engines use to signal each
other (e.g. one engine recovers a clock, another samples on it).
`ui[4]`=HOST_CS_N, `ui[5]`=HOST_SCK, `ui[6]`=HOST_MOSI are also the host port; engines
can still read them.

Each engine holds a 32-bit `OUT` and a 32-bit `OE` register. `OWN` (host config) says which
pins an engine drives. If several engines own a pin, the highest-numbered engine wins.
Unowned uio pins are inputs, and unowned outputs are 0.

## Instruction format

```
15   13 12      8 7            0
[ op  ][ dly/side][   operands  ]
```

The 5-bit `dly/side` field: the top `SIDE_COUNT` bits are a side-set value written to
`SIDE_COUNT` pins starting at `SIDE_BASE` (to OUT, or to OE if `SIDE_PINDIR`). The rest
are a delay of 0-31 extra ticks after the instruction completes. Side-set takes effect on
every tick the instruction is presented (including stalled ticks). It overrides a write
to the same pin by the instruction itself.

A *tick* is one engine clock: every `CLKDIV` system clocks (CLKDIV=0 or 1 means every clock).
Every instruction takes 1 tick + delay, unless it stalls.

`n` below is a 5-bit bit count, where 0 means 32.

| op | mnemonic | operands [7:0] | semantics |
|----|----------|----------------|-----------|
| 000 | `JMP cond, addr` | cond[7:5] addr[4:0] | cond: 0 always, 1 `!X` (X==0), 2 `X--` (X!=0, then X-=1 always), 3 `!Y`, 4 `Y--`, 5 `X!=Y`, 6 `PIN` (pin `JMP_PIN` high), 7 `!OSRE` (OSR not empty) |
| 001 | `WAIT pol, src, idx` | pol[7] src[6:5] idx[4:0] | stall until value==pol. src 0 `GPIO` pin idx; 1 `PIN` pin (IN_BASE+idx)%32; 2 `IRQ` flag idx (if pol=1, the flag is cleared when the wait completes); 3 `JMPPIN` pin `JMP_PIN` |
| 010 | `IN src, n` | src[7:5] n[4:0] | shift n bits of src into ISR. src 0 PINS (bit i = pin (IN_BASE+i)%32), 1 X, 2 Y, 3 NULL, 4 CRC, 5 STATUS, 6 ISR, 7 OSR (same encoding as MOV) |
| 011 | `OUT dst, n` | dst[7:5] n[4:0] | shift n bits out of OSR to dst: 0 PINS, 1 X, 2 Y, 3 NULL, 4 PINDIRS, 5 PC, 6 ISR (n bits, sets ISR count=n), 7 CRC (feed bits to CRC) |
| 100 | `PUSH`/`PULL` | pull[7] if[6] blk[5] | see FIFOs |
| 101 | `MOV dst, op src` | dst[7:5] op[4:3] src[2:0] | src: 0 PINS, 1 X, 2 Y, 3 NULL, 4 CRC, 5 STATUS, 6 ISR, 7 OSR. op: 0 none, 1 `~` invert, 2 `::` bit-reverse. dst: 0 PINS, 1 X, 2 Y, 3 PINDIRS, 4 CRC, 5 PC, 6 ISR (count:=0), 7 OSR (count:=0) |
| 110 | `IRQ` | clr[6] wait[5] idx[4:0] | flag = idx[2:0], or if idx[4] (rel) {idx[2], (idx[1:0]+engine)%4}. clr: clear flag. Else set flag; if wait, stall until it is cleared again |
| 111 | `SET dst, data` | dst[7:5] data[4:0] | dst 0 PINS (SET_BASE/SET_COUNT), 1 X, 2 Y, 4 PINDIRS. X/Y are zero-extended |

Writes to `PINS`/`PINDIRS` by OUT and MOV go to `OUT_COUNT` (0-32) pins from `OUT_BASE`, wrapping mod 32:
bit i of the data goes to pin (OUT_BASE+i)%32.

**PC:** after a non-jumping instruction at `WRAP_TOP`, PC becomes `WRAP_BOTTOM`; otherwise PC+1 (mod 32).
`OUT PC`, `MOV PC` and taken `JMP`s jump.

### Shift registers

ISR, OSR are 32 bits, with counters 0..32. Shift right means LSB first.
* `OUT` right: data = OSR & mask(n); OSR >>= n.  Left: data = OSR >> (32-n); OSR <<= n. OSR count += n (saturates at 32).
* `IN` right: ISR = (ISR >> n) | (bits << (32-n)).  Left: ISR = (ISR << n) | bits. ISR count += n (sat 32).
* OSR is *empty* when count >= PULL_THRESH; ISR is *full* when count >= PUSH_THRESH (0 means 32).
* **Autopull** (zero-cycle): if an `OUT` finds the OSR empty, it loads from the TX FIFO in the same tick
  (count:=0) and shifts from the new value. If the TX FIFO is empty, the OUT stalls.
* **Autopush** (zero-cycle): if after an `IN` the ISR is full, the new ISR is pushed to RX and ISR/count are cleared.
  If RX is full, the IN stalls and has no effect.
* After reset or restart, OSR count = 32 (empty) and ISR count = 0.

### FIFOs (4 x 32 bits each, per engine)

* `PUSH [iffull] [block]`: if `iffull` and the ISR is not full, it does nothing. If RX is full: with block it stalls,
  without block the data is dropped. Otherwise it pushes the ISR. In every non-stalled case except the iffull no-op, ISR and count are cleared.
* `PULL [ifempty] [block]`: if `ifempty` and the OSR is not empty, it does nothing. If TX is empty: with block it stalls,
  without block OSR:=X. Otherwise OSR:=pop. Count:=0.

### CRC unit (per engine)

A 32-bit LFSR `CRC` with polynomial `CRCPOLY` and per-bit step for input bit b:
* LSB-first (reflected; Ethernet, USB): `fb = CRC[0]^b; CRC = (CRC>>1) ^ (fb ? POLY : 0)`.
  A width-W CRC sits in bits [W-1:0] with the reflected polynomial.
* MSB-first (CAN, SD): `fb = CRC[31]^b; CRC = (CRC<<1) ^ (fb ? POLY : 0)`.
  A width-W CRC is **left-aligned**: it sits in bits [31:32-W] and POLY is `poly << (32-W)`.
  Read it with `IN CRC` using left shift, or `MOV` then shift. This avoids variable-width
  logic in silicon; the assembler's `.crc` directive does the alignment.

Bits are fed in data-bit order (bit 0 first), **at most 8 bits per instruction** (the bits beyond 8 are not fed), by:
`OUT CRC, n`, by `OUT PINS, n` when `TAP_OUT`, and by `IN PINS, n` when `TAP_IN`.
`MOV CRC, src` loads the state; `MOV dst, CRC` and `IN CRC, n` read it.

`STATUS` = all ones if (STATUS_SEL ? RX full : TX empty), else 0.

## Host port (SPI mode 0, MSB first, SCK <= clk/8)

Transaction: CS low, command byte `{rd, addr[6:0]}`, then any number of 32-bit words, CS high.
All words go to/come from the **same** address (for FIFO streaming and program bursts).
For reads, MISO carries the word starting right after the command byte.

### Global registers

| addr | name | access | bits |
|------|------|--------|------|
| 0x00 | ID | R | `0x4C4F4F4D` ("LOOM") |
| 0x01 | CTRL | RW | [3:0] engine enable. Writing 1 to [7:4] restarts engine i (clears shift counters, delay, FIFOs; PC unchanged) |
| 0x02 | FSTAT | R | per engine i, bits [4i+3:4i] = {rx_full, rx_empty, tx_full, tx_empty} |
| 0x03 | IRQ | RW | [7:0] flags; writing 1 clears a flag. Writing [15:8] sets a flag |
| 0x04 | IMEM_ADDR | RW | [6:0] = {engine[1:0], index[4:0]} |
| 0x05 | IMEM_DATA | W | writes 16-bit instruction at IMEM_ADDR, then IMEM_ADDR += 1 |

### Engine registers (engine e at 0x20 + 0x10*e + reg)

| reg | name | bits / meaning (reset value) |
|-----|------|------------------------------|
| 0 | TXF | W: push to TX FIFO |
| 1 | RXF | R: pop from RX FIFO (0 if empty) |
| 2 | CLKDIV | [15:0] (1) |
| 3 | EXECCTRL | [4:0] WRAP_BOTTOM (0), [9:5] WRAP_TOP (31), [14:10] JMP_PIN, [15] SIDE_PINDIR, [16] STATUS_SEL |
| 4 | SHIFTCTRL | [0] AUTOPUSH, [1] AUTOPULL, [2] IN_SHIFT_RIGHT (1), [3] OUT_SHIFT_RIGHT (1), [8:4] PUSH_THRESH, [13:9] PULL_THRESH |
| 5 | PINCTRL | [4:0] OUT_BASE, [10:5] OUT_COUNT, [15:11] SET_BASE, [18:16] SET_COUNT, [23:19] SIDE_BASE, [26:24] SIDE_COUNT, [31:27] IN_BASE |
| 6 | PC | RW [4:0]; a write also cancels any pending delay |
| 7 | OWN | pin ownership mask |
| 8 | CRCPOLY | polynomial |
| 9 | CRCCTRL | [5] MSB_FIRST, [6] TAP_OUT, [7] TAP_IN |
| 10 | X | RW |
| 11 | Y | RW |
| 12 | ISR | RW (write clears the count) |
| 13 | OSR | RW (write sets the count to 0) |
| 14 | CRC | RW state |
| 15 | DBG | R: [5:0] isr_cnt, [13:8] osr_cnt, [18:16] tx level, [22:20] rx level, [28:24] delay count, [29] IRQ-wait pending |

Global 0x08+e = engine e OUT register, 0x0C+e = engine e OE register (read-only, debug).
