// Lockstep check: generated fabric configured with a bitstream vs. the reference
// netlist of the same design, under identical random stimulus.
`timescale 1ns/1ps
`default_nettype none
module tb_lockstep;
  `include "weft_params.vh"
  localparam NF = (WEFT_NCFG + 31) / 32;
  localparam P = WEFT_PORTS;
  reg clk = 0, frst = 1;
  reg [15:0] pad_in = 0;
  reg [8*P-1:0] ptx_data = 0;
  reg [P-1:0] ptx_valid = 0, prx_ready = 0;
  reg [31:0] frames [0:NF-1];
  reg [NF*32-1:0] flat;
  wire [WEFT_NCFG-1:0] cfg = flat[WEFT_NCFG-1:0];
  integer i, cyc, errors, pops, pushes, toggles, seed, ncycles, pchg;
  reg [22:0] last_out;

  wire [22:0] d_out, r_out; wire d_irq, r_irq;
  wire [P-1:0] d_pop, r_pop, d_push, r_push;
  wire [8*P-1:0] d_rx, r_rx;
  weft_fabric dut (.clk(clk), .frst({WEFT_NRST{frst}}), .cfg(cfg), .pad_in(pad_in), .pad_out(d_out), .hirq(d_irq),
                   .ptx_data(ptx_data), .ptx_valid(ptx_valid), .ptx_pop(d_pop),
                   .prx_data(d_rx), .prx_push(d_push), .prx_ready(prx_ready));
  ref_fabric  u_ref (.clk(clk), .frst(frst), .pad_in(pad_in), .pad_out(r_out), .hirq(r_irq),
                   .ptx_data(ptx_data), .ptx_valid(ptx_valid), .ptx_pop(r_pop),
                   .prx_data(r_rx), .prx_push(r_push), .prx_ready(prx_ready));
  always #5 clk = ~clk;

  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    if (!$value$plusargs("cycles=%d", ncycles)) ncycles = 20000;
    if (!$value$plusargs("pchg=%d", pchg)) pchg = 64;   // pad change probability = 1/pchg
    $readmemh("bitstream.hex", frames);
    for (i = 0; i < NF; i = i + 1) flat[i*32 +: 32] = frames[i];
    errors = 0; pops = 0; pushes = 0; toggles = 0;
    repeat (3) @(negedge clk);
    frst = 0;
    last_out = d_out;
    for (cyc = 0; cyc < ncycles; cyc = cyc + 1) begin
      @(negedge clk);
      if ((d_out !== r_out) || (d_pop !== r_pop) || (d_push !== r_push) ||
          (|d_push && ((d_rx & {P{8'hFF}}) !== (r_rx & {P{8'hFF}})))) begin
        errors = errors + 1;
        if (errors <= 10)
          $display("MISMATCH cyc=%0d out %h/%h pop %b/%b push %b/%b rx %h/%h", cyc, d_out, r_out,
                   d_pop, r_pop, d_push, r_push, d_rx, r_rx);
      end
      pops = pops + (|d_pop); pushes = pushes + (|d_push);
      if (d_out != last_out) toggles = toggles + 1;
      last_out = d_out;
      // stimulus for the next cycle
      if (($random(seed) % pchg) == 0) pad_in = pad_in ^ (16'd1 << ($unsigned($random(seed)) % 16));
      ptx_valid = $random(seed);
      prx_ready = $random(seed) | $random(seed);
      if (|d_pop || ($random(seed) % 8) == 0) ptx_data = $random(seed);
    end
    $display("RESULT errors=%0d cycles=%0d pops=%0d pushes=%0d out_toggles=%0d", errors, ncycles,
             pops, pushes, toggles);
    $finish;
  end
endmodule
