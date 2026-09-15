/*
 * tempo_crc — one programmable CRC engine. See docs/spec/ARCH.md §8 and
 * docs/spec/ISA.md §4.8. Copyright (c) 2026 Dave Graham. SPDX-License-Identifier: Apache-2.0
 *
 * The register is kept left-aligned internally (`crc_l`) so that a single
 * fixed 32-bit shift/XOR datapath serves every configured width 1..32: bit
 * (width-1) of the logical CRC always lives at crc_l[31]. `poly` is stored
 * the same way (poly_l = poly << (32-width)) so the XOR term lines up. This
 * module does not know about `refin`: bit-order reflection is entirely the
 * caller's (tempo_crc_block's) job -- it must present `feed_bits` with
 * feed_bits[0] as the bit to be fed first.
 */
`default_nettype none

module tempo_crc (
  input  wire        clk,
  input  wire        rst,
  input  wire        cfg_we,
  input  wire        init_we,
  input  wire        poly_we,
  input  wire [31:0] wdata,
  input  wire        feed_we,
  input  wire [3:0]  feed_n,     // number of steps to apply, 0..8 (block clamps CRCFEED to 1..8)
  input  wire [7:0]  feed_bits,  // bits already ordered by the caller; feed_bits[0] fed first
  output wire [31:0] value
);

  reg [4:0]  width_m1;  // logical width = width_m1 + 1 (1..32)
  reg [31:0] crc_l;     // left-aligned CRC register
  reg [31:0] poly_l;    // left-aligned polynomial (implicit top bit omitted, as stored by CRCPOLY)

  wire [4:0] shift_amt = 5'd31 - width_m1;  // 32 - width

  // One MSB-first shift/XOR step, operating on the left-aligned register so
  // it is correct for every configured width without per-width datapaths.
  function [31:0] crc_step;
    input [31:0] c;
    input [31:0] p;
    input        b;
    reg          fb;
    begin
      fb = c[31] ^ b;
      crc_step = {c[30:0], 1'b0} ^ (fb ? p : 32'd0);
    end
  endfunction

  // Eight combinationally unrolled steps; feed_n selects how many are kept.
  wire [31:0] stage0 = crc_l;
  wire [31:0] stage1 = crc_step(stage0, poly_l, feed_bits[0]);
  wire [31:0] stage2 = crc_step(stage1, poly_l, feed_bits[1]);
  wire [31:0] stage3 = crc_step(stage2, poly_l, feed_bits[2]);
  wire [31:0] stage4 = crc_step(stage3, poly_l, feed_bits[3]);
  wire [31:0] stage5 = crc_step(stage4, poly_l, feed_bits[4]);
  wire [31:0] stage6 = crc_step(stage5, poly_l, feed_bits[5]);
  wire [31:0] stage7 = crc_step(stage6, poly_l, feed_bits[6]);
  wire [31:0] stage8 = crc_step(stage7, poly_l, feed_bits[7]);

  reg [31:0] feed_result;
  always @(*) begin
    case (feed_n)
      4'd0:    feed_result = stage0;
      4'd1:    feed_result = stage1;
      4'd2:    feed_result = stage2;
      4'd3:    feed_result = stage3;
      4'd4:    feed_result = stage4;
      4'd5:    feed_result = stage5;
      4'd6:    feed_result = stage6;
      4'd7:    feed_result = stage7;
      default: feed_result = stage8; // 8 and (defensively) anything above clamps to 8
    endcase
  end

  always @(posedge clk) begin
    if (rst) begin
      width_m1 <= 5'd31; // width 32
      crc_l    <= 32'd0; // value 0
      poly_l   <= 32'd0; // poly 0
    end else begin
      if (cfg_we)
        width_m1 <= wdata[4:0];

      if (init_we)
        crc_l <= wdata << shift_amt;
      else if (feed_we)
        crc_l <= feed_result;

      if (poly_we)
        poly_l <= wdata << shift_amt;
    end
  end

  assign value = crc_l >> shift_amt;

endmodule
