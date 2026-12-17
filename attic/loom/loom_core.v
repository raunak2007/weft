/*
 * Loom: one protocol engine ("shuttle"). See docs/isa.md for the architecture.
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module loom_core #(
    parameter [1:0] CORE_ID = 2'd0
) (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        en,
    input  wire        restart,
    // host config port
    input  wire        cfg_we,
    input  wire [3:0]  cfg_addr,
    input  wire [31:0] cfg_wdata,
    output reg  [31:0] cfg_rdata,
    input  wire        imem_we,
    input  wire [4:0]  imem_addr,
    input  wire [15:0] imem_wdata,
    // host FIFO port
    input  wire        tx_push,
    input  wire        rx_pop,
    output wire [3:0]  fstat,       // {rx_full, rx_empty, tx_full, tx_empty}
    // pins and IRQs
    input  wire [31:0] pins_in,
    input  wire [7:0]  irq_flags,
    output reg  [7:0]  irq_set,
    output reg  [7:0]  irq_clr,
    output reg  [31:0] pin_out,
    output reg  [31:0] pin_oe,
    output wire [31:0] own
);

  // ------------------------------------------------------------------ helpers
  function [31:0] mask32(input [5:0] n);  // n in 0..32
    mask32 = (n >= 6'd32) ? 32'hFFFF_FFFF : ((32'd1 << n) - 32'd1);
  endfunction

  function [31:0] rotl(input [31:0] v, input [4:0] s);
    rotl = (v << s) | (v >> (6'd32 - {1'b0, s}));
  endfunction

  function [31:0] rotr(input [31:0] v, input [4:0] s);
    rotr = (v >> s) | (v << (6'd32 - {1'b0, s}));
  endfunction

  function [31:0] bitrev(input [31:0] v);
    integer i;
    for (i = 0; i < 32; i = i + 1) bitrev[i] = v[31-i];
  endfunction

  function [31:0] wfield(input [31:0] cur, input [4:0] base, input [5:0] cnt, input [31:0] data);
    reg [31:0] m;
    begin
      m = rotl(mask32(cnt), base);
      wfield = (cur & ~m) | (rotl(data, base) & m);
    end
  endfunction

  function [5:0] sat32(input [5:0] a, input [5:0] b);  // min(a+b, 32)
    reg [6:0] s;
    begin
      s = {1'b0, a} + {1'b0, b};
      sat32 = (s > 7'd32) ? 6'd32 : s[5:0];
    end
  endfunction

  // up to 8 CRC steps. MSB-first CRCs are left-aligned (bit 31 is the CRC MSB).
  function [31:0] crc_feed(input [31:0] s_in, input [31:0] poly, input msb,
                           input [7:0] bits, input [3:0] cnt);
    integer i;
    reg [31:0] s;
    reg fb;
    begin
      s = s_in;
      for (i = 0; i < 8; i = i + 1) begin
        if (i < cnt) begin
          fb = (msb ? s[31] : s[0]) ^ bits[i];
          s  = (msb ? (s << 1) : (s >> 1)) ^ (poly & {32{fb}});
        end
      end
      crc_feed = s;
    end
  endfunction

  function [31:0] shr(input [31:0] v, input [5:0] n);  // n in 0..32
    shr = v >> n;
  endfunction

  function [31:0] shl(input [31:0] v, input [5:0] n);
    shl = v << n;
  endfunction

  // ------------------------------------------------------------------ config
  reg [15:0] clkdiv;
  reg [16:0] execctrl;
  reg [13:0] shiftctrl;
  reg [7:5]  crcctrl;
  reg [31:0] pinctrl, own_r, crcpoly;
  assign own = own_r;

  wire [4:0] wrap_bottom = execctrl[4:0];
  wire [4:0] wrap_top    = execctrl[9:5];
  wire [4:0] jmp_pin     = execctrl[14:10];
  wire       side_pindir = execctrl[15];
  wire       status_sel  = execctrl[16];

  wire       autopush    = shiftctrl[0];
  wire       autopull    = shiftctrl[1];
  wire       in_right    = shiftctrl[2];
  wire       out_right   = shiftctrl[3];
  wire [5:0] push_th     = (shiftctrl[8:4] == 5'd0) ? 6'd32 : {1'b0, shiftctrl[8:4]};
  wire [5:0] pull_th     = (shiftctrl[13:9] == 5'd0) ? 6'd32 : {1'b0, shiftctrl[13:9]};

  wire [4:0] out_base    = pinctrl[4:0];
  wire [5:0] out_count   = pinctrl[10:5];
  wire [4:0] set_base    = pinctrl[15:11];
  wire [2:0] set_count   = pinctrl[18:16];
  wire [4:0] side_base   = pinctrl[23:19];
  wire [2:0] side_count  = (pinctrl[26:24] > 3'd5) ? 3'd5 : pinctrl[26:24];
  wire [4:0] in_base     = pinctrl[31:27];

  wire       crc_msb     = crcctrl[5];
  wire       tap_out     = crcctrl[6];
  wire       tap_in      = crcctrl[7];

  // ------------------------------------------------------------------ state
  reg [15:0] imem [0:31];
  reg [4:0]  pc;
  reg [31:0] x, y, isr, osr, crc;
  reg [5:0]  isr_cnt, osr_cnt;
  reg [4:0]  delay_cnt;
  reg        irq_wait;
  reg [15:0] div_cnt;

  // ------------------------------------------------------------------ FIFOs
  reg         tx_pop, rx_push;
  reg  [31:0] rx_wdata;
  wire [31:0] tx_head, rx_head;
  wire        tx_full, tx_empty, rx_full, rx_empty;
  wire [2:0]  tx_level, rx_level;

  loom_fifo #(.WIDTH(32), .ADDR(2)) txf (
      .clk(clk), .rst_n(rst_n), .clear(restart),
      .push(tx_push), .wdata(cfg_wdata), .pop(tx_pop),
      .rdata(tx_head), .full(tx_full), .empty(tx_empty), .level(tx_level));

  loom_fifo #(.WIDTH(32), .ADDR(2)) rxf (
      .clk(clk), .rst_n(rst_n), .clear(restart),
      .push(rx_push), .wdata(rx_wdata), .pop(rx_pop),
      .rdata(rx_head), .full(rx_full), .empty(rx_empty), .level(rx_level));

  assign fstat = {rx_full, rx_empty, tx_full, tx_empty};

  // ------------------------------------------------------------------ decode
  wire [15:0] instr = imem[pc];
  wire [2:0]  op    = instr[15:13];
  wire [4:0]  dfld  = instr[12:8];
  wire [2:0]  a_hi  = instr[7:5];
  wire [4:0]  a_lo  = instr[4:0];
  wire [5:0]  nbits = (a_lo == 5'd0) ? 6'd32 : {1'b0, a_lo};

  wire [4:0]  delay_mask = 5'h1F >> side_count;
  wire [4:0]  delay_val  = dfld & delay_mask;
  wire [4:0]  side_val   = dfld >> (3'd5 - side_count);

  wire        tick    = en && ((clkdiv <= 16'd1) || (div_cnt == clkdiv - 16'd1));
  wire [31:0] pins_rot = rotr(pins_in, in_base);
  wire        osr_empty = (osr_cnt >= pull_th);
  wire        isr_full  = (isr_cnt >= push_th);
  wire [31:0] status    = {32{status_sel ? rx_full : tx_empty}};

  // IRQ index decode (relative mode rotates the low two bits by the core id)
  wire [2:0]  irq_idx = a_lo[4] ? {a_lo[2], a_lo[1:0] + CORE_ID} : a_lo[2:0];

  // ------------------------------------------------------------------ shared datapath
  // One source mux (IN and MOV use the same source encoding), one right and one left
  // barrel shifter shared by IN and OUT, one pin-field writer shared by OUT/MOV/SET.
  wire [2:0]  src_sel = (op == 3'd5) ? instr[2:0] : a_hi;
  reg  [31:0] src_val;
  always @* begin
    case (src_sel)
      3'd0: src_val = pins_rot;
      3'd1: src_val = x;
      3'd2: src_val = y;
      3'd4: src_val = crc;
      3'd5: src_val = status;
      3'd6: src_val = isr;
      3'd7: src_val = osr;
      default: src_val = 32'd0;
    endcase
  end

  wire        is_in     = (op == 3'd2);
  wire [5:0]  ninv      = 6'd32 - nbits;
  wire [31:0] nmask     = mask32(nbits);
  wire        refill    = autopull && osr_empty;
  wire [31:0] osr_src_w = refill ? tx_head : osr;
  wire [31:0] in_data   = src_val & nmask;
  wire [31:0] shr_o = shr(is_in ? isr : osr_src_w, (is_in || out_right) ? nbits : ninv);
  wire [31:0] shl_o = shl(is_in ? (in_right ? in_data : isr) : osr_src_w,
                          (is_in && in_right) ? ninv : nbits);
  wire [31:0] in_new  = in_right ? (shr_o | shl_o) : (shl_o | in_data);
  wire [31:0] out_dat = out_right ? (osr_src_w & nmask) : shr_o;
  wire [31:0] out_new = out_right ? shr_o : shl_o;

  // ------------------------------------------------------------------ execute
  reg [4:0]  nx_pc, nx_delay;
  reg [31:0] nx_x, nx_y, nx_isr, nx_osr, nx_crc, nx_out, nx_oe;
  reg [5:0]  nx_isr_cnt, nx_osr_cnt;
  reg        nx_irq_wait;

  reg        stall, jump;
  reg [4:0]  jaddr;
  reg [31:0] data;
  reg [5:0]  new_cnt;
  reg        pw_en, pw_dir;
  reg [4:0]  pw_base;
  reg [5:0]  pw_cnt;
  reg        cond, wv;
  reg        crc_do;
  reg [7:0]  crc_bits;
  reg [3:0]  crc_n;

  always @* begin
    nx_pc = pc; nx_delay = delay_cnt;
    nx_x = x; nx_y = y; nx_isr = isr; nx_osr = osr; nx_crc = crc;
    nx_out = pin_out; nx_oe = pin_oe;
    nx_isr_cnt = isr_cnt; nx_osr_cnt = osr_cnt; nx_irq_wait = irq_wait;
    tx_pop = 1'b0; rx_push = 1'b0; rx_wdata = isr;
    irq_set = 8'd0; irq_clr = 8'd0;
    stall = 1'b0; jump = 1'b0; jaddr = a_lo;
    data = 32'd0; new_cnt = isr_cnt; cond = 1'b0; wv = 1'b0;
    pw_en = 1'b0; pw_dir = 1'b0; pw_base = out_base; pw_cnt = out_count;
    crc_do = 1'b0; crc_bits = 8'd0; crc_n = 4'd0;

    if (tick && delay_cnt != 5'd0) begin
      nx_delay = delay_cnt - 5'd1;
    end else if (tick) begin
      case (op)
        3'd0: begin  // JMP
          case (a_hi)
            3'd0: cond = 1'b1;
            3'd1: cond = (x == 32'd0);
            3'd2: begin cond = (x != 32'd0); nx_x = x - 32'd1; end
            3'd3: cond = (y == 32'd0);
            3'd4: begin cond = (y != 32'd0); nx_y = y - 32'd1; end
            3'd5: cond = (x != y);
            3'd6: cond = pins_in[jmp_pin];
            default: cond = !osr_empty;
          endcase
          jump = cond;
        end

        3'd1: begin  // WAIT
          case (instr[6:5])
            2'd0: wv = pins_in[a_lo];
            2'd1: wv = pins_in[in_base + a_lo];
            2'd2: wv = irq_flags[irq_idx];
            default: wv = pins_in[jmp_pin];
          endcase
          if (wv != instr[7]) stall = 1'b1;
          else if (instr[6:5] == 2'd2 && instr[7]) irq_clr[irq_idx] = 1'b1;
        end

        3'd2: begin  // IN
          data = in_data;
          new_cnt = sat32(isr_cnt, nbits);
          if (autopush && new_cnt >= push_th) begin
            if (rx_full) stall = 1'b1;
            else begin
              rx_push = 1'b1; rx_wdata = in_new; nx_isr = 32'd0; nx_isr_cnt = 6'd0;
            end
          end else begin
            nx_isr = in_new; nx_isr_cnt = new_cnt;
          end
          if (!stall && a_hi == 3'd0 && tap_in) begin
            crc_do = 1'b1; crc_bits = data[7:0]; crc_n = (nbits > 6'd8) ? 4'd8 : nbits[3:0];
          end
        end

        3'd3: begin  // OUT
          if (refill) begin
            if (tx_empty) stall = 1'b1;
            else tx_pop = 1'b1;
          end
          if (!stall) begin
            data = out_dat;
            nx_osr = out_new;
            nx_osr_cnt = sat32(refill ? 6'd0 : osr_cnt, nbits);
            case (a_hi)
              3'd0: begin
                pw_en = 1'b1;
                if (tap_out) begin
                  crc_do = 1'b1; crc_bits = data[7:0]; crc_n = (nbits > 6'd8) ? 4'd8 : nbits[3:0];
                end
              end
              3'd1: nx_x = data;
              3'd2: nx_y = data;
              3'd4: begin pw_en = 1'b1; pw_dir = 1'b1; end
              3'd5: begin jump = 1'b1; jaddr = data[4:0]; end
              3'd6: begin nx_isr = data; nx_isr_cnt = nbits; end
              3'd7: begin crc_do = 1'b1; crc_bits = data[7:0]; crc_n = (nbits > 6'd8) ? 4'd8 : nbits[3:0]; end
              default: ;
            endcase
          end
        end

        3'd4: begin  // PUSH / PULL
          if (!instr[7]) begin  // PUSH
            if (instr[6] && !isr_full) ;  // iffull: no-op
            else if (rx_full && instr[5]) stall = 1'b1;
            else begin
              rx_push = !rx_full; rx_wdata = isr; nx_isr = 32'd0; nx_isr_cnt = 6'd0;
            end
          end else begin  // PULL
            if (instr[6] && !osr_empty) ;  // ifempty: no-op
            else if (tx_empty && instr[5]) stall = 1'b1;
            else if (tx_empty) begin nx_osr = x; nx_osr_cnt = 6'd0; end
            else begin nx_osr = tx_head; nx_osr_cnt = 6'd0; tx_pop = 1'b1; end
          end
        end

        3'd5: begin  // MOV
          case (instr[4:3])
            2'd1: data = ~src_val;
            2'd2: data = bitrev(src_val);
            default: data = src_val;
          endcase
          case (a_hi)
            3'd0: pw_en = 1'b1;
            3'd1: nx_x = data;
            3'd2: nx_y = data;
            3'd3: begin pw_en = 1'b1; pw_dir = 1'b1; end
            3'd4: nx_crc = data;
            3'd5: begin jump = 1'b1; jaddr = data[4:0]; end
            3'd6: begin nx_isr = data; nx_isr_cnt = 6'd0; end
            default: begin nx_osr = data; nx_osr_cnt = 6'd0; end
          endcase
        end

        3'd6: begin  // IRQ
          if (instr[6]) irq_clr[irq_idx] = 1'b1;
          else if (!instr[5]) irq_set[irq_idx] = 1'b1;
          else if (!irq_wait) begin
            irq_set[irq_idx] = 1'b1; nx_irq_wait = 1'b1; stall = 1'b1;
          end else if (irq_flags[irq_idx]) stall = 1'b1;
          else nx_irq_wait = 1'b0;
        end

        default: begin  // SET
          data = {27'd0, a_lo}; pw_base = set_base; pw_cnt = {3'd0, set_count};
          case (a_hi)
            3'd0: begin pw_en = 1'b1; end
            3'd1: nx_x = {27'd0, a_lo};
            3'd2: nx_y = {27'd0, a_lo};
            3'd4: begin pw_en = 1'b1; pw_dir = 1'b1; end
            default: ;
          endcase
        end
      endcase

      if (pw_en) begin
        if (pw_dir) nx_oe  = wfield(pin_oe,  pw_base, pw_cnt, data);
        else        nx_out = wfield(pin_out, pw_base, pw_cnt, data);
      end

      if (crc_do) nx_crc = crc_feed(crc, crcpoly, crc_msb, crc_bits, crc_n);

      if (!stall) begin
        nx_pc    = jump ? jaddr : ((pc == wrap_top) ? wrap_bottom : pc + 5'd1);
        nx_delay = delay_val;
      end

      // side-set: every tick the instruction is presented; wins over the instruction's own write
      if (side_count != 3'd0) begin
        if (side_pindir) nx_oe  = wfield(nx_oe, side_base, {3'd0, side_count}, {27'd0, side_val});
        else             nx_out = wfield(nx_out, side_base, {3'd0, side_count}, {27'd0, side_val});
      end
    end
  end

  // ------------------------------------------------------------------ registers
  always @(posedge clk) begin
    if (imem_we) imem[imem_addr] <= imem_wdata;
  end

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      clkdiv <= 16'd1;
      execctrl <= {7'd0, 5'd31, 5'd0};
      shiftctrl <= 14'h000C;
      pinctrl <= 32'd0; own_r <= 32'd0; crcpoly <= 32'd0; crcctrl <= 3'd0;
      pc <= 5'd0; x <= 32'd0; y <= 32'd0; isr <= 32'd0; osr <= 32'd0; crc <= 32'd0;
      isr_cnt <= 6'd0; osr_cnt <= 6'd32; delay_cnt <= 5'd0; irq_wait <= 1'b0;
      div_cnt <= 16'd0; pin_out <= 32'd0; pin_oe <= 32'd0;
    end else begin
      // execution
      pc <= nx_pc; delay_cnt <= nx_delay;
      x <= nx_x; y <= nx_y; isr <= nx_isr; osr <= nx_osr; crc <= nx_crc;
      isr_cnt <= nx_isr_cnt; osr_cnt <= nx_osr_cnt; irq_wait <= nx_irq_wait;
      pin_out <= nx_out; pin_oe <= nx_oe;
      if (en) div_cnt <= tick ? 16'd0 : div_cnt + 16'd1;

      if (restart) begin
        isr_cnt <= 6'd0; osr_cnt <= 6'd32; delay_cnt <= 5'd0; irq_wait <= 1'b0; div_cnt <= 16'd0;
      end

      // host writes win over execution
      if (cfg_we) begin
        case (cfg_addr)
          4'd2:  clkdiv <= cfg_wdata[15:0];
          4'd3:  execctrl <= cfg_wdata[16:0];
          4'd4:  shiftctrl <= cfg_wdata[13:0];
          4'd5:  pinctrl <= cfg_wdata;
          4'd6:  begin pc <= cfg_wdata[4:0]; delay_cnt <= 5'd0; irq_wait <= 1'b0; end
          4'd7:  own_r <= cfg_wdata;
          4'd8:  crcpoly <= cfg_wdata;
          4'd9:  crcctrl <= cfg_wdata[7:5];
          4'd10: x <= cfg_wdata;
          4'd11: y <= cfg_wdata;
          4'd12: begin isr <= cfg_wdata; isr_cnt <= 6'd0; end
          4'd13: begin osr <= cfg_wdata; osr_cnt <= 6'd0; end
          4'd14: crc <= cfg_wdata;
          default: ;
        endcase
      end
    end
  end

  always @* begin
    case (cfg_addr)
      4'd1:  cfg_rdata = rx_head;
      4'd2:  cfg_rdata = {16'd0, clkdiv};
      4'd3:  cfg_rdata = {15'd0, execctrl};
      4'd4:  cfg_rdata = {18'd0, shiftctrl};
      4'd5:  cfg_rdata = pinctrl;
      4'd6:  cfg_rdata = {27'd0, pc};
      4'd7:  cfg_rdata = own_r;
      4'd8:  cfg_rdata = crcpoly;
      4'd9:  cfg_rdata = {24'd0, crcctrl, 5'd0};
      4'd10: cfg_rdata = x;
      4'd11: cfg_rdata = y;
      4'd12: cfg_rdata = isr;
      4'd13: cfg_rdata = osr;
      4'd14: cfg_rdata = crc;
      4'd15: cfg_rdata = {2'd0, irq_wait, delay_cnt, 1'b0, rx_level, 1'b0, tx_level, 2'd0, osr_cnt, 2'd0, isr_cnt};
      default: cfg_rdata = 32'd0;
    endcase
  end

  wire _unused = &{1'b0, tx_full};
endmodule
