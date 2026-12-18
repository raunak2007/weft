// SPI controller (mode 0, MSB first, full duplex) for the Weft fabric.
//   uo[1] SCK, uo[2] MOSI, uo[3] CS_n, ui[1] MISO
// Each byte the host writes to port 0 is clocked out on MOSI; the byte sampled on MISO
// at the same time is pushed back to the host on port 0's RX FIFO. CS_n stays low while
// the TX FIFO keeps supplying bytes and rises when it runs dry (end of transaction).
// SCK = clk / (2 * HALF). One SERDES does both directions: MISO is sampled into a
// flip-flop at the rising SCK edge and shifted in at the falling edge, which is also
// when the SERDES MSB moves MOSI to the next bit (mode 0: data changes on the falling edge).
module spi #(parameter HALF = 30) (     // 60 MHz / 60 = 1 MHz SCK
    input  wire       clk,
    input  wire [7:0] ui,
    output wire [7:0] uo
);
  wire tick, so, txv, rxr;
  reg  [2:0] n = 0;
  reg        busy = 0, sck = 0, csn = 1, mbit = 0, done = 0;
  wire       miso = ui[1];
  wire       load  = tick && !busy && txv;           // start a byte
  wire       fall  = tick && busy && sck;            // shift: MOSI next bit, MISO bit in
  wire       last  = fall && n == 3'd7;              // 8th falling edge: byte done
  WEFT_TIMER #(.PERIOD(HALF-1)) t_sck (.restart(1'b0), .tick(tick));
  WEFT_SERDES #(.PORT(0), .MSB(1)) s0 (.load(load), .shift(fall), .si(mbit), .push(done),
                                       .so(so), .txv(txv), .rxr(rxr));
  always @(posedge clk) done <= last;                // push after the 8th shift lands
  always @(posedge clk) if (tick) begin
    if (!busy) begin
      if (txv) begin busy <= 1; csn <= 0; n <= 0; end
      else     csn <= 1;                             // FIFO empty: end the transaction
    end else if (!sck) begin
      sck  <= 1;
      mbit <= miso;                                  // sample at the rising edge
    end else begin
      sck <= 0;
      n   <= n + 3'd1;
      if (n == 3'd7) busy <= 0;
    end
  end
  assign uo = {4'd0, csn, busy & so, sck, 1'b0};
endmodule
