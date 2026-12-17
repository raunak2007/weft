/*
 * Weft SERDES hard block: 8-bit shift register between the fabric and a host FIFO pair.
 *   load : R <= host TX byte and pop it (only if tx_valid)       [wins over shift]
 *   shift: R <= {R[6:0], si} (msb) or {si, R[7:1]} (lsb first)
 *   push : push the current R (value before this cycle's shift) to the host RX FIFO
 *   so   : R[7] (msb) or R[0]
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module weft_serdes (
    input  wire       clk,
    input  wire       rst,
    input  wire       msb,
    input  wire       load,
    input  wire       shift,
    input  wire       si,
    input  wire       push,
    output wire       so,
    input  wire [7:0] tx_data,
    input  wire       tx_valid,
    output wire       tx_pop,
    output wire [7:0] rx_data,
    output wire       rx_push
);
  reg [7:0] r;
  assign so      = !rst & (msb ? r[7] : r[0]);
  assign tx_pop  = !rst & load & tx_valid;
  assign rx_push = !rst & push;
  assign rx_data = r;
  always @(posedge clk) begin
    if (rst)                    r <= 8'd0;
    else if (load && tx_valid)  r <= tx_data;
    else if (shift)             r <= msb ? {r[6:0], si} : {si, r[7:1]};
  end
endmodule
