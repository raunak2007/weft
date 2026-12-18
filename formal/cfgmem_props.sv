// weft_cfgmem (2 frames): a write accepted while the memory is idle lands in exactly the
// addressed frame two cycles later; writes during the latch sequence are ignored; no frame
// changes at any other time; rst_n clears everything. Latches are modelled by async2sync.
module cfgmem_props (input wire clk, input wire rst_n, input wire wr, input wire [7:0] addr,
                     input wire [31:0] data);
  wire [63:0] cfg;
  weft_cfgmem #(.NCFG(64)) dut (.clk(clk), .rst_n(rst_n), .wr(wr), .addr(addr), .data(data), .cfg(cfg));
  reg init = 1'b1; always @(posedge clk) init <= 1'b0;
  always @* if (init) assume(!rst_n);
  reg [63:0] exp; reg [1:0] busy; reg [7:0] a1; reg [31:0] d1;
  always @(posedge clk)
    if (!rst_n) begin exp <= 0; busy <= 0; end
    else begin
      if (busy == 0 && wr) begin busy <= 2; a1 <= addr; d1 <= data; end
      else if (busy == 2) busy <= 1;
      else if (busy == 1) begin
        busy <= 0;
        if (a1 == 0) exp[31:0] <= d1;
        if (a1 == 1) exp[63:32] <= d1;
      end
    end
  // the latch is open during busy==1 and holds after it
  always @* if (!init && rst_n && busy != 1) assert(cfg == exp);
  always @* if (!rst_n) assert(cfg == 64'd0);
  always @* cover(!init && rst_n && exp[63:32] == 32'hCAFEF00D && exp[31:0] == 32'h12345678);
endmodule
