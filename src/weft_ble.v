/*
 * Weft basic logic element: LUT4 with one local input mux per LUT pin and an optional
 * D flip-flop with clock enable. cand holds one candidate vector per pin (pin k at
 * cand[k*2**SEL_W +: 2**SEL_W]); the generator decides which cluster signals each
 * pin sees (sw/weft/arch.py local_pin_cands). cfg (LSB first) = lut[15:0], in0..in3 (SEL_W each),
 * ff, init, ce[2:0] (0: always, 1..4: timer tick 0..3, 5..7: always).
 * While rst is high the output is forced to 0, so a partly loaded configuration can
 * never form a running ring oscillator.
 *
 * Timing cut point: in the ASIC build (WEFT_ASIC) the LUT output passes through one
 * explicit buffer, weft_cut. src/weft.sdc disables timing through it and constrains
 * each side separately, so static timing checks one fabric hop at a time instead of
 * every chain the programmable routing could form. Every combinational loop the
 * routing can make passes through some LUT, so this also breaks all of them.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_ble #(
    parameter SEL_W = 4   // candidates per pin = 2**SEL_W (unused ones tied to 0)
) (
    input  wire                     clk,
    input  wire                     rst,    // synchronous: q <= init
    input  wire [3:0]               tick,
    input  wire [4*(1<<SEL_W)-1:0]  cand,
    input  wire [16+4*SEL_W+4:0]    cfg,
    output wire                     o
);
  wire [15:0]      lut   = cfg[15:0];
  wire [SEL_W-1:0] s0    = cfg[16 +: SEL_W];
  wire [SEL_W-1:0] s1    = cfg[16 + SEL_W +: SEL_W];
  wire [SEL_W-1:0] s2    = cfg[16 + 2*SEL_W +: SEL_W];
  wire [SEL_W-1:0] s3    = cfg[16 + 3*SEL_W +: SEL_W];
  wire             ffen  = cfg[16 + 4*SEL_W];
  wire             init  = cfg[16 + 4*SEL_W + 1];
  wire [2:0]       cesel = cfg[16 + 4*SEL_W + 2 +: 3];

  localparam N = 1 << SEL_W;
  wire [N-1:0] c0 = cand[0 +: N];
  wire [N-1:0] c1 = cand[N +: N];
  wire [N-1:0] c2 = cand[2*N +: N];
  wire [N-1:0] c3 = cand[3*N +: N];
  wire [3:0] a = {c3[s3], c2[s2], c1[s1], c0[s0]};
  wire       f;
`ifdef WEFT_ASIC
  sg13cmos5l_buf_1 weft_cut (.A(lut[a]), .X(f));
`else
  assign f = lut[a];
`endif
  reg        ce;
  always @* begin
    case (cesel)
      3'd1: ce = tick[0];
      3'd2: ce = tick[1];
      3'd3: ce = tick[2];
      3'd4: ce = tick[3];
      default: ce = 1'b1;
    endcase
  end

  reg q;
  always @(posedge clk) begin
    if (rst)     q <= init;
    else if (ce) q <= f;
  end

  assign o = !rst & (ffen ? q : f);
endmodule
