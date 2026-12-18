// weft_fifo (depth 4): level/flag invariants (k-induction) and FIFO order against a
// shadow queue (bounded). FORMAL wrapper only; the RTL under test is src/weft_fifo.v.
module fifo_props (input wire clk, input wire rst_n, input wire clear, input wire push,
                   input wire [3:0] wdata, input wire pop);
  wire [3:0] rdata; wire full, empty; wire [2:0] level;
  weft_fifo #(.WIDTH(4), .ADDR(2)) dut (.clk(clk), .rst_n(rst_n), .clear(clear), .push(push),
      .wdata(wdata), .pop(pop), .rdata(rdata), .full(full), .empty(empty), .level(level));
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;
  always @* if (init) assume(!rst_n);
  // shadow queue
  reg [3:0] q [0:3]; reg [2:0] n = 0;
  wire do_push = push && !full, do_pop = pop && !empty;
  always @(posedge clk) begin
    if (!rst_n || clear) n <= 0;
    else begin
      if (do_pop) begin q[0] <= q[1]; q[1] <= q[2]; q[2] <= q[3]; end
      if (do_push) q[n - do_pop] <= wdata;
      n <= n + do_push - do_pop;
    end
  end
  always @* if (!init && rst_n) begin
    assert(level <= 3'd4);
    assert(full == (level == 3'd4));
    assert(empty == (level == 3'd0));
`ifdef ORDER
    assert(level == n);
    if (!empty) assert(rdata == q[0]);
`endif
  end
`ifdef ORDER
  always @* cover(!init && full);
`endif
endmodule
