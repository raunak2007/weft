// SPI target (mode 0, MSB first) for the Weft fabric: the chip is the peripheral.
//   ui[1] SCK, ui[2] MOSI, ui[3] CS_n (from the external controller), uo[1] MISO
// Host view, port 0:
//   TX: bytes to answer with. Each byte the controller clocks gets the next queued byte
//       on MISO; if the queue is empty MISO idles high (the controller reads 0xFF).
//   RX: every byte the controller sends on MOSI, in order.
// The pins are asynchronous to clk: each passes a two-flop synchronizer, so SCK must be
// at most clk/8. One SERDES does both directions, the classic single shift register:
// at each synchronized SCK rise it shifts MOSI in and, in the same step, presents the
// next MISO bit (MISO changes a few clocks after the rising edge, inside the low half).
module spi_target (
    input  wire       clk,
    input  wire [7:0] ui,
    output wire [7:0] uo
);
  reg  [1:0] sck_s = 0, mosi_s = 0;
  reg  [1:0] cs_s = 2'b11;
  reg        sck_p = 0;
  reg  [2:0] n = 0;
  reg        full = 0;                 // shift register holds a byte from the host
  reg        done = 0;
  wire       so, txv, rxr;
  wire       csn  = cs_s[1];
  wire       rise = !csn && sck_s[1] && !sck_p;
  // Load the byte to send at CS fall and right after each completed byte.
  reg        cs_p = 1;
  wire       cs_fall = cs_p && !csn;
  wire       load = (cs_fall || done) && txv;
  WEFT_SERDES #(.PORT(0), .MSB(1)) s0 (.load(load), .shift(rise), .si(mosi_s[1]), .push(done),
                                       .so(so), .txv(txv), .rxr(rxr));
  always @(posedge clk) begin
    sck_s  <= {sck_s[0], ui[1]};
    mosi_s <= {mosi_s[0], ui[2]};
    cs_s   <= {cs_s[0], ui[3]};
    sck_p  <= sck_s[1];
    cs_p   <= csn;
    done   <= rise && n == 3'd7;        // 8th rise: byte complete, push it next cycle
    if (csn) n <= 0;
    else if (rise) n <= n + 3'd1;
    if (cs_fall || done) full <= txv;   // MISO carries host data only if a byte was loaded
  end
  assign uo = {6'd0, full ? so : 1'b1, 1'b0};
endmodule
