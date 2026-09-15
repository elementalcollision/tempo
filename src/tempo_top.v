/*
 * tempo_top — glue for the TEMPO core, memory, units and host port.
 * See docs/spec/ARCH.md. Copyright (c) 2026 Dave Graham. SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none
`include "tempo_defs.vh"

module tempo_top #(
    parameter NT       = 2,
    parameter AW       = 10,
    parameter MEM_IMPL = "generic"
) (
    input  wire        clk,
    input  wire        rst,
    // host SPI pads
    input  wire        host_sck,
    input  wire        host_cs_n,
    input  wire        host_mosi,
    output wire        host_miso,
    output wire        irq,
    // user pins
    input  wire [7:0]  ui_in,
    input  wire [7:0]  uio_in,
    output wire [15:0] pin_drive,
    output wire [7:0]  uio_out_q,
    output wire [7:0]  uio_oe_q
);

  // ------------------------------------------------------------------ memory
  wire          c_req, c_we, c_grant;
  wire [3:0]    c_be;
  wire [AW-1:0] c_addr;
  wire [31:0]   c_wdata;
  wire          h_req, h_we, h_grant, h_rvalid;
  wire [3:0]    h_be;
  wire [AW-1:0] h_addr;
  wire [31:0]   h_wdata;
  wire          m_en, m_we;
  wire [3:0]    m_be;
  wire [AW-1:0] m_addr;
  wire [31:0]   m_wdata, m_rdata;

  tempo_arb #(.AW(AW), .STEAL(16)) u_arb (
      .clk(clk), .rst(rst),
      .c_req(c_req), .c_we(c_we), .c_be(c_be), .c_addr(c_addr), .c_wdata(c_wdata), .c_grant(c_grant),
      .h_req(h_req), .h_we(h_we), .h_be(h_be), .h_addr(h_addr), .h_wdata(h_wdata), .h_grant(h_grant), .h_rvalid(h_rvalid),
      .m_en(m_en), .m_we(m_we), .m_be(m_be), .m_addr(m_addr), .m_wdata(m_wdata)
  );

  tempo_mem #(.AW(AW), .IMPL(MEM_IMPL)) u_mem (
      .clk(clk), .rst(rst),
      .en(m_en), .we(m_we), .be(m_be), .addr(m_addr), .wdata(m_wdata), .rdata(m_rdata)
  );

  // ------------------------------------------------------------------ core
  wire [NT-1:0]    run, step, treset, resume, halted, to_q, pc_we, commit_dbg;
  wire [NT*8-1:0]  haltcode;
  wire [NT*AW-1:0] pc_dbg;
  wire [AW-1:0]    pc_init_1, pc_wdata;
  wire             illegal, illegal_clr;
  wire             dbg_tid;
  wire [2:0]       dbg_ridx;
  wire [31:0]      dbg_rdata;

  wire        u_req, u_first, u_f, u_tid, u_rs_zero;
  wire [5:0]  u_op;
  wire [2:0]  u_sub;
  wire [31:0] u_a, u_b;
  wire [15:0] u_imm;
  wire        u_done;
  wire [31:0] u_rd;
  wire        u_flag, u_flag_we;

  tempo_core #(.NT(NT), .AW(AW)) u_core (
      .clk(clk), .rst(rst),
      .mem_req(c_req), .mem_we(c_we), .mem_be(c_be), .mem_addr(c_addr), .mem_wdata(c_wdata),
      .mem_grant(c_grant), .mem_rdata(m_rdata),
      .run(run), .step(step), .treset(treset), .resume(resume), .pc_init_1(pc_init_1),
      .halted(halted), .haltcode(haltcode), .pc_dbg(pc_dbg), .illegal(illegal), .illegal_clr(illegal_clr),
      .to_q(to_q), .pc_we(pc_we), .pc_wdata(pc_wdata),
      .dbg_tid(dbg_tid), .dbg_ridx(dbg_ridx), .dbg_rdata(dbg_rdata), .commit_dbg(commit_dbg),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub), .u_rs_zero(u_rs_zero),
      .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we)
  );

  // ------------------------------------------------------------------ units
  wire [31:0] time_q;
  wire [15:0] pout_q, pcfg_q;
  wire [23:0] pins_q;
  wire [15:0] ser_ovr_mask, ser_ovr_val;
  wire [NT-1:0] late_q, w_pending_q, w_overrun_q, late_clr;
  wire [NT*2-1:0] toq_level;
  wire        time_rst;

  wire        tio_done, ser_done, crc_done, sys_done;
  wire [31:0] tio_rd, ser_rd, crc_rd, sys_rd;
  wire        tio_flag, ser_flag, crc_flag, sys_flag;
  wire        tio_flag_we, ser_flag_we, crc_flag_we, sys_flag_we;

  tempo_tio #(.NT(NT), .TOQ_DEPTH(2)) u_tio (
      .clk(clk), .rst(rst), .time_rst(time_rst), .time_q(time_q),
      .uio_in(uio_in), .ui_in(ui_in),
      .pout_q(pout_q), .pcfg_q(pcfg_q), .pins_q(pins_q),
      .pin_drive(pin_drive), .uio_oe_q(uio_oe_q), .uio_out_q(uio_out_q),
      .ser_ovr_mask(ser_ovr_mask), .ser_ovr_val(ser_ovr_val),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_rs_zero(u_rs_zero), .treset(treset),
      .u_done(tio_done), .u_rd(tio_rd), .u_flag(tio_flag), .u_flag_we(tio_flag_we),
      .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q),
      .toq_level(toq_level), .late_clr(late_clr)
  );

  tempo_ser_block u_ser (
      .clk(clk), .rst(rst), .time_q(time_q), .pins_q(pins_q),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub),
      .u_done(ser_done), .u_rd(ser_rd), .u_flag(ser_flag), .u_flag_we(ser_flag_we),
      .ovr_mask(ser_ovr_mask), .ovr_val(ser_ovr_val)
  );

  tempo_crc_block u_crc (
      .clk(clk), .rst(rst),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub),
      .u_done(crc_done), .u_rd(crc_rd), .u_flag(crc_flag), .u_flag_we(crc_flag_we)
  );

  // ------------------------------------------------------------------ sys + host
  wire        h_push, h_push_ok, h_pop, h2c_ovf, h2c_ovf_clr;
  wire [31:0] h_push_data, h_pop_data;
  wire [2:0]  h_c2h_level, h_h2c_level;
  wire        h_h2c_full, h_c2h_empty;
  wire [7:0]  flags_q, flags_clr, sig_q;
  wire [9:0]  irq_mask;
  wire [NT-1:0] run_active = run & ~halted;
  wire        host_rd_underrun;   // diagnostic only (READ_MEM prefetch missed); not exposed in v0.1

  tempo_sys #(.NT(NT)) u_sys (
      .clk(clk), .rst(rst),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub), .u_rs_zero(u_rs_zero),
      .u_done(sys_done), .u_rd(sys_rd), .u_flag(sys_flag), .u_flag_we(sys_flag_we),
      .h_push(h_push), .h_push_data(h_push_data), .h_push_ok(h_push_ok),
      .h_pop(h_pop), .h_pop_data(h_pop_data),
      .h_c2h_level(h_c2h_level), .h_h2c_level(h_h2c_level),
      .h_h2c_full(h_h2c_full), .h_c2h_empty(h_c2h_empty),
      .h_h2c_ovf(h2c_ovf), .h_h2c_ovf_clr(h2c_ovf_clr),
      .flags_q(flags_q), .flags_clr(flags_clr), .irq_mask(irq_mask), .irq(irq), .sig_q(sig_q),
      .to_q(to_q), .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q),
      .toq_level(toq_level), .run_active(run_active), .halted(halted), .late_clr(late_clr)
  );

  tempo_host u_host (
      .clk(clk), .rst(rst),
      .sck_i(host_sck), .cs_n_i(host_cs_n), .mosi_i(host_mosi), .miso_o(host_miso),
      .h_req(h_req), .h_we(h_we), .h_be(h_be), .h_addr(h_addr), .h_wdata(h_wdata),
      .h_grant(h_grant), .h_rvalid(h_rvalid), .mem_rdata(m_rdata),
      .run(run), .step(step), .treset(treset), .resume(resume), .pc_init_1(pc_init_1),
      .pc_we(pc_we), .pc_wdata(pc_wdata), .illegal_clr(illegal_clr), .time_rst(time_rst),
      .halted(halted), .haltcode(haltcode), .pc_dbg(pc_dbg), .illegal(illegal),
      .dbg_tid(dbg_tid), .dbg_ridx(dbg_ridx), .dbg_rdata(dbg_rdata),
      .time_q(time_q), .pins_q(pins_q), .pout_q(pout_q), .pcfg_q(pcfg_q), .late_q(late_q),
      .flags_q(flags_q), .sig_q(sig_q), .h2c_level(h_h2c_level), .c2h_level(h_c2h_level),
      .h2c_ovf(h2c_ovf), .h2c_ovf_clr(h2c_ovf_clr), .irq(irq),
      .h_push(h_push), .h_push_data(h_push_data), .h_push_ok(h_push_ok),
      .h_pop(h_pop), .h_pop_data(h_pop_data), .flags_clr(flags_clr), .irq_mask(irq_mask),
      .rd_underrun(host_rd_underrun)
  );

  // ------------------------------------------------------------------ unit response mux (ARCH.md §5)
  wire sel_tio = (u_op >= 6'h34);            // 0x34..0x3F
  wire sel_ser = (u_op == `OP_SER);          // 0x1D, sub-op in u_sub
  wire sel_crc = (u_op == `OP_CRC);          // 0x1E
  wire sel_sys = (u_op == `OP_SYS);          // 0x1F

  assign u_done    = sel_tio ? tio_done    : sel_ser ? ser_done    : sel_crc ? crc_done    : sel_sys ? sys_done    : 1'b1;
  assign u_rd      = sel_tio ? tio_rd      : sel_ser ? ser_rd      : sel_crc ? crc_rd      : sel_sys ? sys_rd      : 32'd0;
  assign u_flag    = sel_tio ? tio_flag    : sel_ser ? ser_flag    : sel_crc ? crc_flag    : sel_sys ? sys_flag    : 1'b0;
  assign u_flag_we = sel_tio ? tio_flag_we : sel_ser ? ser_flag_we : sel_crc ? crc_flag_we : sel_sys ? sys_flag_we : 1'b0;

  wire _unused = &{commit_dbg, h_h2c_full, h_c2h_empty, host_rd_underrun, 1'b0};

endmodule
