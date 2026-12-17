/*
 * Weft TIMER hard block: 16-bit down counter. tick is high while the count is 0,
 * i.e. one cycle in every period+1. restart loads `phase` (tick follows phase cycles later).
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_timer (
    input  wire        clk,
    input  wire        rst,
    input  wire [15:0] period,
    input  wire [15:0] phase,
    input  wire        restart,
    output wire        tick
);
  reg [15:0] cnt;
  assign tick = !rst && (cnt == 16'd0);
  always @(posedge clk) begin
    if (rst || restart)      cnt <= phase;
    else if (cnt == 16'd0)   cnt <= period;
    else                     cnt <= cnt - 16'd1;
  end
endmodule
