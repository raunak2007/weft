// UART 8N1 for the Weft fabric.
//   TX: host bytes written to port 0 -> uo[0]
//   RX: ui[0] -> host port 1 RX FIFO
// Baud = clk / DIV. Both directions use a timer as the bit clock; the shift registers
// are the SERDES hard blocks, so the fabric only holds the framing state machines.
module uart #(parameter DIV = 521) (     // 60 MHz / 115200
    input  wire       clk,
    input  wire [7:0] ui,
    output wire [7:0] uo
);
  // ------------------------------------------------------------ TX
  wire ttick, tso, txv;
  reg  [3:0] tn = 0;
  reg        tbusy = 0, line = 1;
  wire       tload  = ttick && !tbusy && txv;
  wire       tshift = ttick && tbusy && tn < 8;
  WEFT_TIMER #(.PERIOD(DIV-1)) t_tx (.restart(1'b0), .tick(ttick));
  WEFT_SERDES #(.PORT(0)) s_tx (.load(tload), .shift(tshift), .si(1'b0), .push(1'b0),
                                .so(tso), .txv(txv), .rxr());
  always @(posedge clk) if (ttick) begin
    if (!tbusy) begin
      if (txv) begin tbusy <= 1; line <= 0; tn <= 0; end
    end else begin
      tn <= tn + 1;
      if (tn < 8)       line <= tso;
      else if (tn == 8) line <= 1;
      else              tbusy <= 0;
    end
  end
  assign uo[0] = line;

  // ------------------------------------------------------------ RX
  wire rtick, rxr;
  reg  [3:0] rn = 0;
  reg        rbusy = 0;
  wire       rx     = ui[0];
  wire       start  = !rbusy && !rx;
  wire       rshift = rtick && rbusy && rn >= 1 && rn <= 8;
  wire       rpush  = rtick && rbusy && rn == 9 && rx && rxr;
  WEFT_TIMER #(.PERIOD(DIV-1), .PHASE(DIV/2)) t_rx (.restart(start), .tick(rtick));
  WEFT_SERDES #(.PORT(1)) s_rx (.load(1'b0), .shift(rshift), .si(rx), .push(rpush),
                                .so(), .txv(), .rxr(rxr));
  always @(posedge clk) begin
    if (start) begin rbusy <= 1; rn <= 0; end
    else if (rtick && rbusy) begin
      rn <= rn + 1;
      if (rn == 0 && rx) rbusy <= 0;        // false start
      if (rn == 9)       rbusy <= 0;
    end
  end

  assign uo[7:1] = 7'd0;
endmodule
