// weft_serdes: a loaded byte comes out bit by bit (MSB- or LSB-first as configured),
// shifted-in bits form the byte that push hands to the host, a byte is popped from the
// host TX FIFO only on load with tx_valid, and nothing moves while rst.
module serdes_props (input wire clk, input wire rst, input wire load, input wire shift,
                     input wire si, input wire push, input wire [7:0] tx_data, input wire tx_valid);
  (* anyconst *) reg msb;
  wire so, tx_pop, rx_push; wire [7:0] rx_data;
  weft_serdes dut (.clk(clk), .rst(rst), .msb(msb), .load(load), .shift(shift), .si(si), .push(push),
      .so(so), .tx_data(tx_data), .tx_valid(tx_valid), .tx_pop(tx_pop), .rx_data(rx_data), .rx_push(rx_push));
  reg init = 1'b1; always @(posedge clk) init <= 1'b0;
  always @* if (init) assume(rst);
  reg [7:0] s;                          // spec register
  always @(posedge clk)
    if (rst)                    s <= 8'd0;
    else if (load && tx_valid)  s <= tx_data;
    else if (shift)             s <= msb ? {s[6:0], si} : {si, s[7:1]};
  always @* if (!init) begin
    assert(tx_pop == (!rst && load && tx_valid));
    assert(rx_push == (!rst && push));
    assert(rx_data == s);               // rx_data is the whole register: makes this inductive
    assert(so == (!rst && (msb ? s[7] : s[0])));
  end
endmodule
