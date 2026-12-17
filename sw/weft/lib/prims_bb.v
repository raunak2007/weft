// Weft hard-block primitives, as seen by user designs (blackboxes for synthesis).
(* blackbox, keep *)
module WEFT_TIMER #(parameter PERIOD = 0, parameter PHASE = 0) (
    input  wire restart,  // load PHASE into the counter
    output wire tick      // high one cycle in every PERIOD+1
);
endmodule

(* blackbox, keep *)
module WEFT_SERDES #(parameter PORT = 0, parameter MSB = 0) (
    input  wire load,     // R <= next host TX byte (pops it) when txv
    input  wire shift,    // shift R, si enters
    input  wire si,
    input  wire push,     // push R to the host RX FIFO
    output wire so,       // R[0] (or R[7] if MSB)
    output wire txv,      // host TX FIFO has a byte
    output wire rxr       // host RX FIFO has room
);
endmodule
