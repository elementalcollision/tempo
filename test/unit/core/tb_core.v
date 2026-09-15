/*
 * tb_core — cocotb harness for test/unit/core: tempo_core + tempo_arb +
 * tempo_mem(generic) + unit_stub, plus the arbiter's host port brought to
 * the top for host-memory-access / steal tests. See docs/spec/ARCH.md and
 * docs/spec/NOTES-core.md.
 */
`default_nettype none

module tb_core #(
    parameter AW = 10,
    parameter NT = 2
) (
    input  wire        clk,
    input  wire        rst,

    // thread control (ARCH.md section 3, plus NOTES-core.md additions)
    input  wire [NT-1:0]    run,
    input  wire [NT-1:0]    step,
    input  wire [NT-1:0]    treset,
    input  wire [NT-1:0]    resume,
    input  wire [AW-1:0]    pc_init_1,
    output wire [NT-1:0]    halted,
    output wire [NT*8-1:0]  haltcode,
    output wire [NT*AW-1:0] pc_dbg,
    output wire              illegal,
    input  wire              illegal_clr,
    output wire [NT-1:0]    to_q,
    input  wire [NT-1:0]    pc_we,
    input  wire [AW-1:0]    pc_wdata,
    input  wire              dbg_tid,
    input  wire [2:0]        dbg_ridx,
    output wire [31:0]       dbg_rdata,
    output wire [NT-1:0]    commit_dbg,

    // host port straight onto the arbiter (memory access + steal tests)
    input  wire          h_req,
    input  wire          h_we,
    input  wire [3:0]    h_be,
    input  wire [AW-1:0] h_addr,
    input  wire [31:0]   h_wdata,
    output wire          h_grant,
    output wire          h_rvalid,
    output wire [31:0]   h_rdata
);

  wire          c_req, c_we, c_grant;
  wire [3:0]    c_be;
  wire [AW-1:0] c_addr;
  wire [31:0]   c_wdata;
  wire          m_en, m_we;
  wire [3:0]    m_be;
  wire [AW-1:0] m_addr;
  wire [31:0]   m_wdata, m_rdata;

  assign h_rdata = m_rdata;

  tempo_arb #(.AW(AW), .STEAL(16)) u_arb (
      .clk(clk), .rst(rst),
      .c_req(c_req), .c_we(c_we), .c_be(c_be), .c_addr(c_addr), .c_wdata(c_wdata), .c_grant(c_grant),
      .h_req(h_req), .h_we(h_we), .h_be(h_be), .h_addr(h_addr), .h_wdata(h_wdata),
      .h_grant(h_grant), .h_rvalid(h_rvalid),
      .m_en(m_en), .m_we(m_we), .m_be(m_be), .m_addr(m_addr), .m_wdata(m_wdata)
  );

  tempo_mem #(.AW(AW), .IMPL("generic")) u_mem (
      .clk(clk), .rst(rst),
      .en(m_en), .we(m_we), .be(m_be), .addr(m_addr), .wdata(m_wdata), .rdata(m_rdata)
  );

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

  unit_stub u_stub (
      .clk(clk), .rst(rst),
      .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
      .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub), .u_rs_zero(u_rs_zero),
      .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we)
  );

endmodule
