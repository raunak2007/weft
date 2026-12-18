// weft_timer against its spec: tick exactly when the cycles since the last restart reach
// phase, then every period+1 cycles; never while rst. period/phase are free constants.
module timer_props (input wire clk, input wire rst, input wire restart);
  (* anyconst *) reg [15:0] period, phase;
  wire tick;
  weft_timer dut (.clk(clk), .rst(rst), .period(period), .phase(phase), .restart(restart), .tick(tick));
  reg init = 1'b1; always @(posedge clk) init <= 1'b0;
  always @* if (init) assume(rst);
  always @* assume(period < 16'd6 && phase < 16'd6);
  reg [15:0] left;                     // spec: cycles until the next tick
  always @(posedge clk)
    if (rst || restart)  left <= phase;
    else if (left == 0)  left <= period;
    else                 left <= left - 16'd1;
  always @* if (!init) begin
    if (rst) assert(!tick);
    else     assert(tick == (left == 16'd0));
  end
  always @* cover(!init && tick && period == 16'd5 && !rst);
endmodule
