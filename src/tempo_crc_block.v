/*
 * tempo_crc_block — one tempo_crc per thread (NT=2 fixed, matching u_tid
 * being a single bit per tempo_core's contract), decoding the CRC group
 * opcode (u_op == OP_CRC = 6'h1E) with sub-opcode u_sub[2:0] from the
 * shared unit bus. See docs/spec/ARCH.md §5, §8, docs/spec/ISA.md §3,
 * §4.8, and the v0.1.1 encoding-fix note in docs/spec/CHANGELOG.md (the
 * original 0x48-0x4C opcode range didn't fit the 6-bit op field and was
 * replaced by this group-opcode + sub-opcode scheme).
 * Copyright (c) 2026 Dave Graham. SPDX-License-Identifier: Apache-2.0
 *
 * All CRC ops complete in the same cycle they are requested (u_done=1
 * whenever u_req is high and u_op==OP_CRC, for every u_sub value including
 * the undefined 5..7, which are harmless no-ops) -- there is no per-attempt
 * arming state, so u_first is not needed. A thread reset does not affect
 * CRC state (ARCH.md §5: "CRC unaffected"), so this block has no treset
 * input.
 */
`default_nettype none
`include "tempo_defs.vh"

module tempo_crc_block (
  input  wire        clk,
  input  wire        rst,
  input  wire        u_req,
  input  wire        u_first,
  input  wire [5:0]  u_op,
  input  wire        u_f,
  input  wire        u_tid,
  input  wire [31:0] u_a,
  input  wire [31:0] u_b,
  input  wire [15:0] u_imm,
  input  wire [2:0]  u_sub,
  output wire        u_done,
  output wire [31:0] u_rd,
  output wire        u_flag,
  output wire        u_flag_we
);

  /* verilator lint_off UNUSEDSIGNAL */
  wire _unused_ports = &{u_first, u_f, u_b, u_imm[15:4], 1'b0};
  /* verilator lint_on UNUSEDSIGNAL */

  wire active   = u_req && (u_op == `OP_CRC);

  wire is_cfg  = active && (u_sub == `SUB_CRCCFG);
  wire is_init = active && (u_sub == `SUB_CRCINIT);
  wire is_poly = active && (u_sub == `SUB_CRCPOLY);
  wire is_feed = active && (u_sub == `SUB_CRCFEED);

  // Per-thread reflect-in config. tempo_crc itself is width-only; bit-order
  // reflection is entirely this block's job, so refin is stored here.
  reg refin_q0, refin_q1;
  always @(posedge clk) begin
    if (rst) begin
      refin_q0 <= 1'b0;
      refin_q1 <= 1'b0;
    end else begin
      if (is_cfg && !u_tid) refin_q0 <= u_a[8];
      if (is_cfg &&  u_tid) refin_q1 <= u_a[8];
    end
  end
  wire refin_sel = u_tid ? refin_q1 : refin_q0;

  // CRCFEED n = imm[3:0], clamped 0->1, >8->8.
  wire [3:0] n_raw     = u_imm[3:0];
  wire [3:0] n_clamped = (n_raw == 4'd0) ? 4'd1 : (n_raw > 4'd8) ? 4'd8 : n_raw;

  // Order the low n_clamped bits of u_a into feed_bits[0]-first order:
  // refin=0 -> MSB-first from bit n-1 down to 0; refin=1 -> LSB-first from
  // bit 0 up. Bits at index >= n_clamped are don't-care (tempo_crc only
  // consumes the first feed_n stages) and are defined as 0 here.
  function [7:0] make_feed_bits;
    input [31:0] a;
    input [3:0]  n;
    input        refin;
    reg    [4:0] i;    // 5 bits: exactly indexes the 32-bit `a` with no expansion
    reg    [4:0] idx;
    reg    [7:0] fb;
    begin
      for (i = 5'd0; i < 5'd8; i = i + 5'd1) begin
        if (i < {1'b0, n}) begin
          idx          = {1'b0, n} - 5'd1 - i;
          fb[i[2:0]]   = refin ? a[i] : a[idx];  // i < 8 always, so i[2:0] is exact
        end else begin
          fb[i[2:0]] = 1'b0;
        end
      end
      make_feed_bits = fb;
    end
  endfunction

  wire [7:0] feed_bits_c = make_feed_bits(u_a, n_clamped, refin_sel);

  wire cfg_we0  = is_cfg  && !u_tid;
  wire init_we0 = is_init && !u_tid;
  wire poly_we0 = is_poly && !u_tid;
  wire feed_we0 = is_feed && !u_tid;

  wire cfg_we1  = is_cfg  && u_tid;
  wire init_we1 = is_init && u_tid;
  wire poly_we1 = is_poly && u_tid;
  wire feed_we1 = is_feed && u_tid;

  wire [31:0] value0, value1;

  tempo_crc u_crc0 (
    .clk(clk), .rst(rst),
    .cfg_we(cfg_we0), .init_we(init_we0), .poly_we(poly_we0), .wdata(u_a),
    .feed_we(feed_we0), .feed_n(n_clamped), .feed_bits(feed_bits_c),
    .value(value0)
  );

  tempo_crc u_crc1 (
    .clk(clk), .rst(rst),
    .cfg_we(cfg_we1), .init_we(init_we1), .poly_we(poly_we1), .wdata(u_a),
    .feed_we(feed_we1), .feed_n(n_clamped), .feed_bits(feed_bits_c),
    .value(value1)
  );

  assign u_done    = active;
  assign u_rd      = u_tid ? value1 : value0;
  assign u_flag    = 1'b0;
  assign u_flag_we = 1'b0;

endmodule
