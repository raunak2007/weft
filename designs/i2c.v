// I2C controller for the Weft fabric. Open drain: uio[0] SCL, uio[1] SDA (the fabric only
// ever drives them low through uio_oe; the board supplies the pull-ups).
//
// Host view (bytes, no registers):
//   port 0 TX : a transaction is a burst of bytes. The first is the address byte
//               {addr[6:0], R/W}. In a write the rest are data bytes; in a read each further
//               byte is a token (value ignored) asking for one byte from the target.
//               START is sent when the first byte arrives, STOP when the TX FIFO runs dry.
//   port 1 RX : one byte back per byte on the bus. For the address byte and written bytes,
//               bit 0 is the target's ACK bit (0 = ACK). For read bytes it is the data.
//               The controller ACKs a read byte if another token is already queued and
//               NACKs the last one, as the I2C spec requires.
// SCL = clk / (4 * Q). The controller waits while a target stretches SCL low.
module i2c #(parameter Q = 150) (       // 60 MHz / 600 = 100 kHz
    input  wire       clk,
    input  wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe
);
  localparam IDLE = 2'd0, START = 2'd1, BYTE = 2'd2, STOP = 2'd3;
  wire tick, so, txv, rxr0, so1, txv1, rxr1;
  reg  [1:0] st = IDLE, q = 2'd0;
  reg  [3:0] b = 4'd0;
  reg        rd = 0, first = 0, sdal = 0, scll = 0, pq = 0;
  wire       scl_in = uio_in[0], sda_in = uio_in[1];
  wire       rdata  = rd && !first;                          // this byte is read from the target
  wire       recv   = b[3] ? !rdata : rdata;                 // we sample this bit
  wire       sample = tick && st == BYTE && q == 2'd2 && scl_in;
  wire       endbit = tick && st == BYTE && q == 2'd3;
  wire       more   = rdata ? sdal : txv;                    // after the ACK slot: next byte?
  wire       load   = (tick && st == START) || (endbit && b[3] && more);
  WEFT_TIMER #(.PERIOD(Q-1)) t_q (.restart(1'b0), .tick(tick));
  WEFT_SERDES #(.PORT(0), .MSB(1)) s_tx (.load(load), .shift(endbit && !b[3]), .si(1'b0),
                                         .push(1'b0), .so(so), .txv(txv), .rxr(rxr0));
  WEFT_SERDES #(.PORT(1), .MSB(1)) s_rx (.load(1'b0), .shift(sample && recv), .si(sda_in),
                                         .push(pq), .so(so1), .txv(txv1), .rxr(rxr1));
  always @(posedge clk) pq <= sample && recv && (b[3] || b[2:0] == 3'd7);
  always @(posedge clk) if (tick) case (st)
    IDLE:  if (txv) begin sdal <= 1; st <= START; first <= 1; rd <= 0; end  // START: SDA falls, SCL high
    START: begin scll <= 1; st <= BYTE; q <= 0; b <= 0; end
    BYTE:  case (q)
      2'd0: begin                                            // SCL low: set up SDA
        if (b[3]) sdal <= rdata ? txv : 1'b0;                // ACK slot: we ACK reads, release on writes
        else      sdal <= rdata ? 1'b0 : !so;
        if (first && b[2:0] == 3'd7) rd <= so;               // R/W bit of the address byte
        q <= 2'd1;
      end
      2'd1: begin scll <= 0; q <= 2'd2; end                  // release SCL
      2'd2: if (scl_in) q <= 2'd3;                           // wait out clock stretching, sample
      2'd3: begin
        scll <= 1;
        q <= 2'd0;
        if (!b[3]) b <= b + 4'd1;
        else begin
          first <= 0;
          b <= 0;
          if (!more) st <= STOP;                             // reads end on our NACK
        end
      end
    endcase
    STOP:  case (q)
      2'd0: begin sdal <= 1; q <= 2'd1; end
      2'd1: begin scll <= 0; q <= 2'd2; end
      default: if (scl_in) begin sdal <= 0; q <= 2'd0; st <= IDLE; end  // STOP once SCL is high
    endcase
  endcase
  assign uio_out = 8'd0;
  assign uio_oe  = {6'd0, sdal, scll};
endmodule
