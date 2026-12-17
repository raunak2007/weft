/*
 * Weft configuration memory: NF frames of 32 latches, cleared by rst_n.
 * A host frame write is sequenced so the latch enable is a clean, glitch-free pulse:
 *   cycle 0: wr     -> capture data and address into flops
 *   cycle 1: stb=1  -> transparent; data and address are stable flop outputs
 *   cycle 2: stb=0  -> latch closes; address/data only change at the next wr
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_cfgmem #(
    parameter NCFG = 32,
    parameter NF   = (NCFG + 31) / 32
) (
    input  wire            clk,
    input  wire            rst_n,
    input  wire            wr,
    input  wire [7:0]      addr,
    input  wire [31:0]     data,
    output wire [NCFG-1:0] cfg
);
  reg [31:0] dq;
  reg [7:0]  aq;
  reg        stb, ph;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      dq <= 32'd0; aq <= 8'd0; stb <= 1'b0; ph <= 1'b0;
    end else if (wr) begin
      dq <= data; aq <= addr; ph <= 1'b1; stb <= 1'b0;
    end else if (ph) begin
      stb <= 1'b1; ph <= 1'b0;
    end else begin
      stb <= 1'b0;
    end
  end

  wire [NF*32-1:0] flat;
  genvar f;
  generate
    for (f = 0; f < NF; f = f + 1) begin : fr
      reg [31:0] m;
      wire en = stb && (aq == f);
      always @* begin
        if (!rst_n)  m = 32'd0;
        else if (en) m = dq;
      end
      assign flat[f*32 +: 32] = m;
    end
  endgenerate
  assign cfg = flat[NCFG-1:0];
endmodule
