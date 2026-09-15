// tempo_ser_block.v -- TEMPO serializer block: two tempo_ser instances
// (SER0, SER1), decode of the group opcode 0x1D (`u_op == OP_SER`, unit
// index = u_f, sub-opcode = u_sub per tempo_defs.vh SUB_S*), and merge of
// the two units' pin-override outputs.
//
// Normative reference: docs/spec/ISA.md secs 1.4, 2, 3 (0x1D.0-0x1D.6),
// 4.7; docs/spec/ARCH.md secs 5, 7. See docs/spec/NOTES-ser.md for
// ambiguity resolutions, including S5 (rx_arm strobed unconditionally on
// u_first; tempo_ser itself is idempotent while already armed, since no
// "armed" status is exposed on its port list to gate on here) and S6
// (u_sub==7 / opcodes outside 0x1D: u_done=0 or 1 with no side effects,
// per the coordinator's v0.1.1 spec-fix message).
`default_nettype none
`include "tempo_defs.vh"

module tempo_ser_block (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] time_q,
  input  wire [23:0] pins_q,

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
  output wire        u_flag_we,

  output wire [15:0] ovr_mask,
  output wire [15:0] ovr_val
);

  /* verilator lint_off UNUSEDSIGNAL */
  // u_tid: serializers are unit-indexed (by u_f), not per-thread state.
  // u_b: no SER op uses rt. u_imm[15:5]: nbits is imm[4:0] only.
  wire _unused_ports = &{u_tid, u_b, u_imm[15:5], 1'b0};
  /* verilator lint_on UNUSEDSIGNAL */

  // ---------------------------------------------------------------- decode
  wire active = u_req && (u_op == `OP_SER);
  wire sel0   = !u_f;
  wire sel1   = u_f;

  wire is_scfg   = active && (u_sub == `SUB_SCFG);
  wire is_sper   = active && (u_sub == `SUB_SPER);
  wire is_sstart = active && (u_sub == `SUB_SSTART);
  wire is_sout   = active && (u_sub == `SUB_SOUT);
  wire is_sin    = active && (u_sub == `SUB_SIN);
  wire is_sstat  = active && (u_sub == `SUB_SSTAT);
  wire is_sstop  = active && (u_sub == `SUB_SSTOP);
  // u_sub == 3'd7 (undefined): none of the above match, so no strobe fires
  // for either unit and u_done falls through to the unconditional-1 case
  // below -- "undefined (u_done=1, no effect)".

  wire [31:0] wdata = u_a;

  // per-unit outputs from the two tempo_ser instances
  wire        tx_ready_0, tx_ready_1;
  wire        rx_valid_0, rx_valid_1;
  wire [31:0] rx_data_0,  rx_data_1;
  wire [31:0] status_0,   status_1;
  wire [15:0] ovr_mask_0, ovr_mask_1;
  wire [15:0] ovr_val_0,  ovr_val_1;

  // ------------------------------------------------------------- strobes
  wire cfg_we_0   = is_scfg   && sel0;
  wire cfg_we_1   = is_scfg   && sel1;
  wire per_we_0   = is_sper   && sel0;
  wire per_we_1   = is_sper   && sel1;
  wire start_we_0 = is_sstart && sel0;
  wire start_we_1 = is_sstart && sel1;
  wire stop_0     = is_sstop  && sel0;
  wire stop_1     = is_sstop  && sel1;

  // SOUT: strobe tx_we exactly on the cycle it completes (tx_ready already
  // true), so the new word lands in the same cycle the core commits.
  wire tx_we_0 = is_sout && sel0 && tx_ready_0;
  wire tx_we_1 = is_sout && sel1 && tx_ready_1;

  // SIN: arm on the first attempt only; tempo_ser ignores rx_arm while
  // already armed, so no re-arm happens on a later SIN to the same unit.
  wire rx_arm_0 = u_first && is_sin && sel0;
  wire rx_arm_1 = u_first && is_sin && sel1;

  wire rx_pop_0 = is_sin && sel0 && rx_valid_0;
  wire rx_pop_1 = is_sin && sel1 && rx_valid_1;

  tempo_ser u_ser0 (
    .clk(clk), .rst(rst), .time_q(time_q), .pins_q(pins_q),
    .cfg_we(cfg_we_0), .per_we(per_we_0), .start_we(start_we_0), .stop(stop_0),
    .wdata(wdata),
    .tx_we(tx_we_0), .tx_nbits(u_imm[4:0]), .tx_ready(tx_ready_0),
    .rx_arm(rx_arm_0), .rx_nbits(u_imm[4:0]), .rx_pop(rx_pop_0),
    .rx_valid(rx_valid_0), .rx_data(rx_data_0),
    .status(status_0),
    .ovr_mask(ovr_mask_0), .ovr_val(ovr_val_0)
  );

  tempo_ser u_ser1 (
    .clk(clk), .rst(rst), .time_q(time_q), .pins_q(pins_q),
    .cfg_we(cfg_we_1), .per_we(per_we_1), .start_we(start_we_1), .stop(stop_1),
    .wdata(wdata),
    .tx_we(tx_we_1), .tx_nbits(u_imm[4:0]), .tx_ready(tx_ready_1),
    .rx_arm(rx_arm_1), .rx_nbits(u_imm[4:0]), .rx_pop(rx_pop_1),
    .rx_valid(rx_valid_1), .rx_data(rx_data_1),
    .status(status_1),
    .ovr_mask(ovr_mask_1), .ovr_val(ovr_val_1)
  );

  // ----------------------------------------------------------- unit bus
  assign u_done = !active ? 1'b0 :
                  is_sout ? (sel0 ? tx_ready_0 : tx_ready_1) :
                  is_sin  ? (sel0 ? rx_valid_0 : rx_valid_1) :
                  1'b1;   // SCFG/SPER/SSTART/SSTOP/SSTAT/undefined sub-op

  assign u_rd = is_sstat ? (sel0 ? status_0  : status_1) :
                is_sin   ? (sel0 ? rx_data_0 : rx_data_1) :
                32'd0;

  assign u_flag    = 1'b0;
  assign u_flag_we = 1'b0;

  // ------------------------------------------------------- override merge
  assign ovr_mask = ovr_mask_0 | ovr_mask_1;
  assign ovr_val  = (ovr_val_1 & ovr_mask_1) | (ovr_val_0 & ovr_mask_0 & ~ovr_mask_1);

endmodule
