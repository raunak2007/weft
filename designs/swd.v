// SWD controller (Arm Serial Wire Debug, ADIv5) for the Weft fabric.
//   uo[1] SWCLK, uio[0] SWDIO (two-way, the board supplies the pull-up)
// The host writes bytes in pairs, both LSB first: a drive mask to port 1 (1 = we drive
// SWDIO, 0 = released) and the data bits to port 0. Each pair makes 8 SWCLK pulses, and the
// 8 levels seen on SWDIO come back on port 0's RX FIFO.
// SWCLK stops low between pairs, so the host can read the ACK before it picks the data
// phase. Four idle bits before the 8-bit request put the last ACK bit at the end of a pair:
//   4 idle, 8 request, 1 turnaround, 3 ACK            = 2 pairs
//   write: 1 turnaround, 32 data, 1 parity, 6 idle    = 5 pairs
//   read:  32 data, 1 parity, 1 turnaround, 6 idle    = 5 pairs
// SWCLK = clk / (2 * HALF). We move SWDIO on the falling edge. The target samples and moves
// SWDIO on the rising edge, so we sample at that edge, before the target's next bit.
// One BLE can't reach the same input of both SERDES blocks, so the drive mask moves one clk
// after the data. HALF must be at least 3 to leave it time before the rising edge.
module swd #(parameter HALF = 30) (      // 60 MHz / 60 = 1 MHz SWCLK
    input  wire       clk,
    input  wire [7:0] uio_in,
    output wire [7:0] uo,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe
);
  wire tick, dat, drive, txv0, txv1;
  reg  [2:0] n = 0;
  reg        busy = 0, swclk = 0, din = 0, done = 0;
  reg        load1 = 0, fall1 = 0;                   // load and fall for the mask SERDES
  wire       load = tick && !busy && txv0 && txv1;   // wait for both halves of the pair
  wire       fall = tick && busy && swclk;           // next data and mask bits, SWDIO bit in
  WEFT_TIMER #(.PERIOD(HALF-1)) t_clk (.restart(1'b0), .tick(tick));
  WEFT_SERDES #(.PORT(0), .MSB(0)) s_dat (.load(load), .shift(fall), .si(din), .push(done),
                                          .so(dat), .txv(txv0), .rxr());
  // zeros shift in behind the mask, so SWDIO is released between pairs
  WEFT_SERDES #(.PORT(1), .MSB(0)) s_drv (.load(load1), .shift(fall1), .si(1'b0), .push(1'b0),
                                          .so(drive), .txv(txv1), .rxr());
  always @(posedge clk) begin
    load1 <= load;
    fall1 <= fall;
    done  <= fall && n == 3'd7;                      // push after the 8th shift lands
  end
  always @(posedge clk) if (tick) begin
    if (!busy) busy <= txv0 && txv1;
    else if (!swclk) begin
      swclk <= 1;
      din   <= uio_in[0];                            // sample at the rising edge
    end else begin
      swclk <= 0;
      n     <= n + 3'd1;
      if (n == 3'd7) busy <= 0;
    end
  end
  assign uo      = {6'd0, swclk, 1'b0};
  assign uio_out = {7'd0, dat};
  assign uio_oe  = {7'd0, drive};
endmodule
