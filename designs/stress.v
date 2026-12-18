// Routability stress design: CRC + counter + comparator + shift register of width W.
// W=8/12/16 uses 46/67/85 of the 96 BLEs. Used to compare fabric variants.

module stress #(parameter W = 8) (input wire clk, input wire [7:0] ui, output wire [7:0] uo);
  reg [W-1:0] crc, cnt, sh;
  wire fb = crc[W-1] ^ ui[0];
  always @(posedge clk) begin
    crc <= {crc[W-2:0], 1'b0} ^ ({W{fb}} & {{(W-4){1'b0}}, 4'b1011} ^ {{(W-3){1'b0}}, ui[3:1]});
    cnt <= cnt + {{(W-1){1'b0}}, ui[2]};
    sh  <= {sh[W-2:0], ui[1] ^ crc[W/2]};
  end
  wire eq = (cnt == crc);
  wire [W-1:0] mix = crc ^ sh ^ (cnt & {W{ui[7]}});
  assign uo[6:0] = eq ? sh[6:0] : mix[W-1 -: 7] ^ mix[6:0];
  assign uo[7] = 1'b0;
endmodule
