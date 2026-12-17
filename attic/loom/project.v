/*
 * Loom: a reprogrammable protocol emulator for Tiny Tapeout.
 * 4 engines, shared 32-pin space (24 pads + 8 virtual inter-engine pins), 8 IRQ flags,
 * SPI host port. See docs/isa.md.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module tt_um_raunak2007_loom (
    input  wire [7:0] ui_in,
    output wire [7:0] uo_out,
    input  wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe,
    input  wire       ena,
    input  wire       clk,
    input  wire       rst_n
);
  localparam NCORES = 4;

  // ------------------------------------------------------------------ host port
  wire        miso;
  wire [6:0]  haddr;
  wire        wr_stb, rd_pop;
  wire [31:0] wdata;
  reg  [31:0] rdata;

  loom_host host (
      .clk(clk), .rst_n(rst_n),
      .cs_n(ui_in[4]), .sck(ui_in[5]), .mosi(ui_in[6]), .miso(miso),
      .addr(haddr), .wr_stb(wr_stb), .wdata(wdata), .rd_pop(rd_pop), .rdata(rdata));

  wire       is_core = haddr[6:5] != 2'b00;        // 0x20..0x7F
  wire [1:0] csel    = haddr[5:4] - 2'd2;          // 0x20->0, 0x30->1, 0x40->2, 0x50->3
  wire       core_rng = (haddr >= 7'h20) && (haddr < 7'h60);

  // ------------------------------------------------------------------ globals
  reg [3:0] enable;
  reg [7:0] irq_flags;
  reg [6:0] imem_addr;
  reg [3:0] restart;

  wire [7:0]  irq_set [0:NCORES-1];
  wire [7:0]  irq_clr [0:NCORES-1];
  wire [31:0] c_out [0:NCORES-1];
  wire [31:0] c_oe  [0:NCORES-1];
  wire [31:0] c_own [0:NCORES-1];
  wire [31:0] c_rdata [0:NCORES-1];
  wire [3:0]  c_fstat [0:NCORES-1];

  wire [7:0] irq_set_all = irq_set[0] | irq_set[1] | irq_set[2] | irq_set[3];
  wire [7:0] irq_clr_all = irq_clr[0] | irq_clr[1] | irq_clr[2] | irq_clr[3];

  wire host_wr_global = wr_stb && haddr < 7'h20;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      enable <= 4'd0; irq_flags <= 8'd0; imem_addr <= 7'd0; restart <= 4'd0;
    end else begin
      restart <= 4'd0;
      irq_flags <= (irq_flags & ~irq_clr_all) | irq_set_all;
      if (host_wr_global) begin
        case (haddr[4:0])
          5'h01: begin enable <= wdata[3:0]; restart <= wdata[7:4]; end
          5'h03: irq_flags <= ((irq_flags & ~irq_clr_all) | irq_set_all) & ~wdata[7:0] | wdata[15:8];
          5'h04: imem_addr <= wdata[6:0];
          5'h05: imem_addr <= imem_addr + 7'd1;
          default: ;
        endcase
      end
    end
  end

  // ------------------------------------------------------------------ pins
  reg [7:0] ui_s1, ui_s2, uio_s1, uio_s2;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      ui_s1 <= 8'd0; ui_s2 <= 8'd0; uio_s1 <= 8'd0; uio_s2 <= 8'd0;
    end else begin
      ui_s1 <= ui_in;  ui_s2 <= ui_s1;
      uio_s1 <= uio_in; uio_s2 <= uio_s1;
    end
  end

  // highest-numbered owning engine wins
  reg [31:0] res_out, res_oe, res_own;
  integer k;
  always @* begin
    res_out = 32'd0; res_oe = 32'd0; res_own = 32'd0;
    for (k = 0; k < NCORES; k = k + 1) begin
      res_out = (res_out & ~c_own[k]) | (c_out[k] & c_own[k]);
      res_oe  = (res_oe  & ~c_own[k]) | (c_oe[k]  & c_own[k]);
      res_own = res_own | c_own[k];
    end
  end

  assign uio_out = res_out[7:0];
  assign uio_oe  = res_oe[7:0];
  assign uo_out  = {miso, res_out[14:8]};
  wire [31:0] pins_in = {res_out[31:24], ui_s2, uo_out, uio_s2};

  // ------------------------------------------------------------------ engines
  genvar g;
  generate
    for (g = 0; g < NCORES; g = g + 1) begin : core
      wire sel = core_rng && (csel == g);
      loom_core #(.CORE_ID(g)) u (
          .clk(clk), .rst_n(rst_n),
          .en(enable[g]), .restart(restart[g]),
          .cfg_we(wr_stb && sel), .cfg_addr(haddr[3:0]), .cfg_wdata(wdata), .cfg_rdata(c_rdata[g]),
          .imem_we(host_wr_global && haddr[4:0] == 5'h05 && imem_addr[6:5] == g),
          .imem_addr(imem_addr[4:0]), .imem_wdata(wdata[15:0]),
          .tx_push(wr_stb && sel && haddr[3:0] == 4'd0),
          .rx_pop(rd_pop && sel && haddr[3:0] == 4'd1),
          .fstat(c_fstat[g]),
          .pins_in(pins_in), .irq_flags(irq_flags),
          .irq_set(irq_set[g]), .irq_clr(irq_clr[g]),
          .pin_out(c_out[g]), .pin_oe(c_oe[g]), .own(c_own[g]));
    end
  endgenerate

  // ------------------------------------------------------------------ host read mux
  always @* begin
    rdata = 32'd0;
    if (core_rng) rdata = c_rdata[csel];
    else case (haddr)
      7'h00: rdata = 32'h4C4F_4F4D;  // "LOOM"
      7'h01: rdata = {28'd0, enable};
      7'h02: rdata = {16'd0, c_fstat[3], c_fstat[2], c_fstat[1], c_fstat[0]};
      7'h03: rdata = {24'd0, irq_flags};
      7'h04: rdata = {25'd0, imem_addr};
      7'h08: rdata = c_out[0];
      7'h09: rdata = c_out[1];
      7'h0A: rdata = c_out[2];
      7'h0B: rdata = c_out[3];
      7'h0C: rdata = c_oe[0];
      7'h0D: rdata = c_oe[1];
      7'h0E: rdata = c_oe[2];
      7'h0F: rdata = c_oe[3];
      default: rdata = 32'd0;
    endcase
  end

  wire _unused = &{ena, is_core, res_own, 1'b0};
endmodule
