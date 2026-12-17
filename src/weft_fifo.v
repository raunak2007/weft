/*
 * Weft: synchronous FIFO, DEPTH entries (power of two), first-word-fall-through.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_fifo #(
    parameter WIDTH = 32,
    parameter ADDR  = 2            // depth = 2**ADDR
) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             clear,
    input  wire             push,  // ignored when full
    input  wire [WIDTH-1:0] wdata,
    input  wire             pop,   // ignored when empty
    output wire [WIDTH-1:0] rdata,
    output wire             full,
    output wire             empty,
    output wire [ADDR:0]    level
);
  reg [WIDTH-1:0] mem [0:(1<<ADDR)-1];
  reg [ADDR:0] wptr, rptr;

  assign level = wptr - rptr;
  assign empty = (wptr == rptr);
  assign full  = (level == (1 << ADDR));
  assign rdata = mem[rptr[ADDR-1:0]];

  wire do_push = push && !full;
  wire do_pop  = pop && !empty;

  always @(posedge clk) begin
    if (do_push) mem[wptr[ADDR-1:0]] <= wdata;
  end

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      wptr <= 0;
      rptr <= 0;
    end else if (clear) begin
      wptr <= 0;
      rptr <= 0;
    end else begin
      if (do_push) wptr <= wptr + 1'b1;
      if (do_pop) rptr <= rptr + 1'b1;
    end
  end
endmodule
