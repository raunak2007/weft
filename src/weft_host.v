/*
 * Weft: host port. SPI target, mode 0, MSB first, SCK <= clk/8.
 * Transaction: CS low, {rd, addr[6:0]}, then N 32-bit words at the same address.
 * Read words are peeked when the word starts and "consumed" (rd_pop) only after the
 * host has clocked all 32 bits, so an aborted read never loses FIFO data.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_host (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        cs_n,
    input  wire        sck,
    input  wire        mosi,
    output wire        miso,
    output reg  [6:0]  addr,
    output reg         wr_stb,   // one-cycle pulse, wdata valid
    output reg  [31:0] wdata,
    output reg         rd_pop,   // one-cycle pulse: a read word at addr was completed
    input  wire [31:0] rdata     // combinational read of addr
);
  reg [2:0] cs_sync, sck_sync, mosi_sync;  // [0] first stage, [1] synced, [2] previous (sck)
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      cs_sync <= 3'b111; sck_sync <= 3'b000; mosi_sync <= 3'b000;
    end else begin
      cs_sync   <= {cs_sync[1:0], cs_n};
      sck_sync  <= {sck_sync[1:0], sck};
      mosi_sync <= {mosi_sync[1:0], mosi};
    end
  end
  wire cs_s   = cs_sync[1];
  wire mosi_s = mosi_sync[1];
  wire sck_rise = sck_sync[1] & ~sck_sync[2];

  reg        in_cmd, is_rd, load, load_pre;
  reg [4:0]  bitcnt;
  reg [31:0] shin, shout;
  assign miso = shout[31];

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      in_cmd <= 1'b1; is_rd <= 1'b0; load <= 1'b0; load_pre <= 1'b0; bitcnt <= 5'd0;
      shin <= 32'd0; shout <= 32'd0; addr <= 7'd0;
      wr_stb <= 1'b0; rd_pop <= 1'b0; wdata <= 32'd0;
    end else begin
      wr_stb <= 1'b0;
      rd_pop <= 1'b0;
      load_pre <= 1'b0;
      load     <= load_pre;  // after a pop, wait for the FIFO head to update
      if (load) shout <= rdata;   // peek the (possibly just popped) next word

      if (cs_s) begin
        in_cmd <= 1'b1;
        bitcnt <= 5'd0;
      end else if (sck_rise) begin
        shin <= {shin[30:0], mosi_s};
        if (in_cmd) begin
          if (bitcnt == 5'd7) begin
            in_cmd <= 1'b0;
            bitcnt <= 5'd0;
            is_rd  <= shin[6];
            addr   <= {shin[5:0], mosi_s};
            load   <= shin[6];
          end else begin
            bitcnt <= bitcnt + 5'd1;
          end
        end else begin
          if (bitcnt == 5'd31) begin
            bitcnt <= 5'd0;
            if (is_rd) begin
              rd_pop <= 1'b1;
              load_pre <= 1'b1;
            end else begin
              wr_stb <= 1'b1;
              wdata  <= {shin[30:0], mosi_s};
            end
          end else begin
            bitcnt <= bitcnt + 5'd1;
            if (is_rd) shout <= {shout[30:0], 1'b0};
          end
        end
      end
    end
  end
endmodule
