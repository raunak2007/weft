// JTAG controller (IEEE 1149.1) for the Weft fabric.
//   uo[1] TCK, uo[2] TDI, uo[3] TMS, ui[1] TDO
// The host writes bytes in pairs: TMS bits to port 1 and TDI bits to port 0, both LSB
// first. Each pair makes 8 TCK pulses, and the 8 TDO bits come back on port 0's RX FIFO.
// The host picks the path through the TAP state machine, so any IR or DR length works:
// scans that are not a multiple of 8 bits spend the spare clocks in Run-Test/Idle or a
// Pause state. TCK stops low between pairs, which JTAG allows in every state.
// TCK = clk / (2 * HALF). TMS and TDI change on the falling edge and the target samples
// them on the rising edge. The target moves TDO on the falling edge, so we sample it on
// the next rising edge.
// One BLE can't reach the same input of both SERDES blocks, so TMS loads and shifts one
// clk after TDI. HALF must be at least 3 to leave TMS time before the rising edge.
module jtag #(parameter HALF = 30) (     // 60 MHz / 60 = 1 MHz TCK
    input  wire       clk,
    input  wire [7:0] ui,
    output wire [7:0] uo
);
  wire tick, tdi, tms, txv0, txv1;
  reg  [2:0] n = 0;
  reg        busy = 0, tck = 0, tdo = 0, done = 0;
  reg        load1 = 0, fall1 = 0;                   // load and fall for the TMS SERDES
  wire       load = tick && !busy && txv0 && txv1;   // wait for both halves of the pair
  wire       fall = tick && busy && tck;             // next TMS and TDI bits, TDO bit in
  WEFT_TIMER #(.PERIOD(HALF-1)) t_tck (.restart(1'b0), .tick(tick));
  WEFT_SERDES #(.PORT(0), .MSB(0)) s_tdi (.load(load), .shift(fall), .si(tdo), .push(done),
                                          .so(tdi), .txv(txv0), .rxr());
  WEFT_SERDES #(.PORT(1), .MSB(0)) s_tms (.load(load1), .shift(fall1), .si(1'b0), .push(1'b0),
                                          .so(tms), .txv(txv1), .rxr());
  always @(posedge clk) begin
    load1 <= load;
    fall1 <= fall;
    done  <= fall && n == 3'd7;                      // push after the 8th shift lands
  end
  always @(posedge clk) if (tick) begin
    if (!busy) busy <= txv0 && txv1;
    else if (!tck) begin
      tck <= 1;
      tdo <= ui[1];                                  // sample at the rising edge
    end else begin
      tck <= 0;
      n   <= n + 3'd1;
      if (n == 3'd7) busy <= 0;
    end
  end
  assign uo = {4'd0, tms, tdi, tck, 1'b0};
endmodule
