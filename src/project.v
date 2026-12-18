/*
 * Weft: a small reprogrammable LUT fabric for protocol emulation on Tiny Tapeout.
 * See docs/architecture.md. The fabric itself is generated: src/weft_fabric.v.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module tt_um_raunak2007_weft (
    input  wire [7:0] ui_in,
    output wire [7:0] uo_out,
    input  wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe,
    input  wire       ena,
    input  wire       clk,
    input  wire       rst_n
);
  `include "weft_params.vh"   // WEFT_NCFG, WEFT_PORTS (generated)
  localparam P = WEFT_PORTS;

  // ---------------------------------------------------------------- host SPI port
  wire        miso;
  wire [6:0]  haddr;
  wire        wr_stb, rd_pop;
  wire [31:0] wdata;
  reg  [31:0] rdata;

  weft_host host (
      .clk(clk), .rst_n(rst_n),
      .cs_n(ui_in[4]), .sck(ui_in[5]), .mosi(ui_in[6]), .miso(miso),
      .addr(haddr), .wr_stb(wr_stb), .wdata(wdata), .rd_pop(rd_pop), .rdata(rdata));

  // The run bit is held in WEFT_NRST identical flip-flops (one per cluster plus one for
  // the hard blocks), all written by the same host write. Each copy resets only its own
  // part of the fabric, so leaving reset is timed like a short local net instead of
  // through one flip-flop driving the whole array. In the ASIC build the copies are
  // explicit cells, because synthesis would otherwise merge identical flip-flops.
  wire [WEFT_NRST-1:0] run;
  wire run_wr = wr_stb && haddr == 7'h01;
  genvar r;
  generate
    for (r = 0; r < WEFT_NRST; r = r + 1) begin : runrep
      wire d = run_wr ? wdata[0] : run[r];
`ifdef WEFT_ASIC
      (* keep *) sg13cmos5l_dfrbpq_1 ff (.CLK(clk), .RESET_B(rst_n), .D(d), .Q(run[r]));
`else
      reg q;
      always @(posedge clk or negedge rst_n)
        if (!rst_n) q <= 1'b0;
        else        q <= d;
      assign run[r] = q;
`endif
    end
  endgenerate
  reg [7:0] frame_addr;
  wire      frame_wr = wr_stb && haddr == 7'h04;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      frame_addr <= 8'd0;
    end else if (wr_stb) begin
      case (haddr)
        7'h03: frame_addr <= wdata[7:0];
        7'h04: frame_addr <= frame_addr + 8'd1;
        default: ;
      endcase
    end
  end
  wire [WEFT_NRST-1:0] frst = ~run;

  // ---------------------------------------------------------------- configuration
  wire [WEFT_NCFG-1:0] cfg;
  weft_cfgmem #(.NCFG(WEFT_NCFG)) cfgmem (
      .clk(clk), .rst_n(rst_n), .wr(frame_wr), .addr(frame_addr), .data(wdata), .cfg(cfg));

  // ---------------------------------------------------------------- host byte FIFOs
  wire [8*P-1:0] ptx_data, prx_data;
  wire [P-1:0]   ptx_valid, ptx_pop, prx_push, prx_ready;
  wire [P-1:0]   tx_full, tx_empty, rx_full, rx_empty;
  wire [8*P-1:0] rx_head;

  genvar p;
  generate
    for (p = 0; p < P; p = p + 1) begin : port
      weft_fifo #(.WIDTH(8), .ADDR(2)) txf (
          .clk(clk), .rst_n(rst_n), .clear(1'b0),
          .push(wr_stb && haddr == 7'h08 + p), .wdata(wdata[7:0]),
          .pop(ptx_pop[p]), .rdata(ptx_data[8*p +: 8]),
          .full(tx_full[p]), .empty(tx_empty[p]), .level());
      weft_fifo #(.WIDTH(8), .ADDR(2)) rxf (
          .clk(clk), .rst_n(rst_n), .clear(1'b0),
          .push(prx_push[p]), .wdata(prx_data[8*p +: 8]),
          .pop(rd_pop && haddr == 7'h0C + p), .rdata(rx_head[8*p +: 8]),
          .full(rx_full[p]), .empty(rx_empty[p]), .level());
      assign ptx_valid[p] = !tx_empty[p];
      assign prx_ready[p] = !rx_full[p];
    end
  endgenerate

  // ---------------------------------------------------------------- pads
  reg [7:0] ui_s1, ui_s2, uio_s1, uio_s2;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      ui_s1 <= 8'd0; ui_s2 <= 8'd0; uio_s1 <= 8'd0; uio_s2 <= 8'd0;
    end else begin
      ui_s1 <= ui_in;  ui_s2 <= ui_s1;
      uio_s1 <= uio_in; uio_s2 <= uio_s1;
    end
  end

  wire [22:0] pad_out;
  wire        hirq;
  weft_fabric fabric (
      .clk(clk), .frst(frst), .cfg(cfg),
      .pad_in({uio_s2, ui_s2}), .pad_out(pad_out), .hirq(hirq),
      .ptx_data(ptx_data), .ptx_valid(ptx_valid), .ptx_pop(ptx_pop),
      .prx_data(prx_data), .prx_push(prx_push), .prx_ready(prx_ready));

  assign uo_out  = {miso, pad_out[6:0]};
  assign uio_out = pad_out[14:7];
  assign uio_oe  = pad_out[22:15];

  // ---------------------------------------------------------------- host read mux
  always @* begin
    case (haddr)
      7'h00: rdata = 32'h5745_4654;  // "WEFT"
      7'h01: rdata = {31'd0, run[0]};
      7'h02: rdata = {23'd0, hirq, 4'd0, rx_full[1], rx_empty[1], tx_full[1], tx_empty[1],
                      rx_full[0], rx_empty[0], tx_full[0], tx_empty[0]} & {32{P == 2}} |
                     {23'd0, hirq, 4'd0, 4'd0, rx_full[0], rx_empty[0], tx_full[0], tx_empty[0]} & {32{P == 1}};
      7'h03: rdata = {24'd0, frame_addr};
      7'h05: rdata = WEFT_NCFG;
      7'h0C: rdata = {24'd0, rx_head[7:0]};
      7'h0D: rdata = {24'd0, rx_head[8*P-1 -: 8]};
      default: rdata = 32'd0;
    endcase
  end

  wire _unused = &{ena, tx_full, 1'b0};
endmodule
