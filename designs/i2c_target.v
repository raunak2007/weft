// I2C target for the Weft fabric: the chip answers at 7-bit address ADDR.
// Open drain: uio[0] SCL, uio[1] SDA (the fabric only ever pulls them low via uio_oe).
//
// Host view (bytes, no registers):
//   port 1 RX : one byte per transaction addressed to us: the address byte {ADDR, R/W},
//               so the host sees where each transaction starts and its direction.
//   port 0 RX : every data byte the controller writes to us, in order. A byte is ACKed
//               only if the host RX queue has room; otherwise it is NACKed.
//   port 0 TX : bytes to return when the controller reads. If the queue is empty when
//               the controller wants the next byte, the target stretches SCL (holds it
//               low) until the host queues one.
// START, repeated START and STOP are recognised in any state. SCL and SDA pass two-flop
// synchronizers; SDA is only changed while SCL is low, a few clocks after its fall.
module i2c_target #(parameter ADDR = 7'h42) (
    input  wire       clk,
    input  wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe
);
  localparam IDLE = 3'd0, ADR = 3'd1, AACK = 3'd2, WR = 3'd3, WACK = 3'd4,
             RLOAD = 3'd5, RD = 3'd6, RACK = 3'd7;
  reg  [1:0] scl_s = 2'b11, sda_s = 2'b11;
  reg        scl_p = 1, sda_p = 1;
  reg  [2:0] st = IDLE;
  reg  [3:0] n = 0;
  reg        miss = 0, rw = 0, ack = 0, sdal = 0, scll = 0, upd = 0;
  wire       scl = scl_s[1], sda = sda_s[1];
  wire       rise  = scl && !scl_p;
  wire       fall  = !scl && scl_p;
  wire       start = scl && scl_p && sda_p && !sda;
  wire       stop  = scl && scl_p && !sda_p && sda;
  wire       so0, txv, rxr, so1, txv1, rxr1;
  wire       ev = start || stop;
  // port 0: data (write: shift in at SCL rise; read: load, shift out at SCL fall)
  wire       load0  = !ev && st == RLOAD && txv;
  wire       shift0 = !ev && ((st == WR && rise) || (st == RD && fall && n != 4'd7));
  wire       push0  = !ev && st == WR && fall && n == 4'd8;
  // port 1: the address byte
  wire       shift1 = !ev && st == ADR && rise;
  wire       push1  = !ev && st == ADR && fall && n == 4'd8 && !miss;
  WEFT_SERDES #(.PORT(0), .MSB(1)) s0 (.load(load0), .shift(shift0), .si(sda), .push(push0),
                                       .so(so0), .txv(txv), .rxr(rxr));
  // si from sda_p, not sda: one BLE output cannot reach both SERDES si sinks (their routing
  // candidate sets differ). SDA is stable around an SCL rise, so sda_p == sda there.
  WEFT_SERDES #(.PORT(1), .MSB(1)) s1 (.load(1'b0), .shift(shift1), .si(sda_p), .push(push1),
                                       .so(so1), .txv(txv1), .rxr(rxr1));
  wire [6:0] a = ADDR;
  always @(posedge clk) begin
    scl_s <= {scl_s[0], uio_in[0]};
    sda_s <= {sda_s[0], uio_in[1]};
    scl_p <= scl;
    sda_p <= sda;
    upd   <= load0 || shift0;
    if (start) begin
      st <= ADR; n <= 0; miss <= 0; sdal <= 0; scll <= 0;
    end else if (stop) begin
      st <= IDLE; sdal <= 0; scll <= 0;
    end else case (st)
      ADR: if (rise) begin
             n <= n + 4'd1;
             if (n == 4'd7) rw <= sda;
             else if (sda != a[3'd6 - n[2:0]]) miss <= 1;
           end else if (fall && n == 4'd8) begin
             if (miss) st <= IDLE;
             else begin sdal <= 1; st <= AACK; end        // ACK our address
           end
      AACK: if (fall) begin
              if (rw) st <= RLOAD;
              else begin sdal <= 0; st <= WR; n <= 0; end
            end
      WR: if (rise) n <= n + 4'd1;
          else if (fall && n == 4'd8) begin sdal <= rxr; st <= WACK; end   // ACK if room
      WACK: if (fall) begin sdal <= 0; st <= WR; n <= 0; end
      RLOAD: if (txv) begin scll <= 0; st <= RD; n <= 0; end
             else scll <= 1;                                // stretch until the host has data
      RD: if (upd) sdal <= !so0;
          else if (fall) begin
            if (n == 4'd7) begin sdal <= 0; st <= RACK; end   // release SDA for the ACK bit
            else n <= n + 4'd1;
          end
      RACK: if (rise) ack <= !sda;
            else if (fall) st <= ack ? RLOAD : IDLE;       // NACK: done, wait for STOP
      default: ;
    endcase
  end
  assign uio_out = 8'd0;
  assign uio_oe  = {6'd0, sdal, scll};
endmodule
