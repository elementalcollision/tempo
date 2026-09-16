// Formal ISA checks for tempo_core (riscv-formal style) over its TFI trace.
//
// Environment: the core alone, reset once, then every input free: the SRAM
// returns arbitrary words (so every instruction encoding is fetched
// somewhere), the arbiter grants arbitrarily, the units complete arbitrarily
// with arbitrary results and flags, the host may run/step/resume at will.
// Not modelled: host thread reset and PC writes (treset = pc_we = 0 after
// init) -- those are host-protocol properties, not instruction semantics.
//
// Checks, each on every retired instruction:
//   insn      what it read, wrote, addressed and where it went next equals
//             tempo_isa_spec (written from ISA.md), for all 45 core
//             instructions and, for unit ops, the unit-bus contract
//   pc_fwd    a thread's next instruction starts where the previous one ended
//   reg       a register read returns the last value the same thread wrote
//             to it (shadow of one arbitrary register of one arbitrary
//             thread, $anyconst), r0 reads 0
//   halt      HALT halts its thread with its imm8 as HALTCODE
//   illegal   an undefined opcode sets `illegal`
//   order     retirements are numbered consecutively
// plus one cover per instruction class so the checks are known not vacuous.
`default_nettype none
`include "tempo_defs.vh"

module isa_props (input wire clk);
  localparam AW = 10;

  reg rst  = 1'b1;
  reg init = 1'b1;
  always @(posedge clk) begin init <= 1'b0; rst <= 1'b0; end
  always @(*) if (init) assume(rst);

  // ---- free inputs ----
  reg        mem_grant, u_done, u_flag, u_flag_we, illegal_clr;
  reg [31:0] mem_rdata, u_rd;
  reg [1:0]  run, step, resume;
  always @(*) begin
    mem_grant = $anyseq; mem_rdata = $anyseq;
    u_done = $anyseq; u_rd = $anyseq; u_flag = $anyseq; u_flag_we = $anyseq;
    run = $anyseq; step = $anyseq; resume = $anyseq; illegal_clr = $anyseq;
  end
  reg [AW-1:0] pc_init_1;
  always @(*) pc_init_1 = $anyconst;

  wire        mem_req, mem_we, illegal, u_req, u_first, u_f, u_tid, u_rs_zero;
  wire [3:0]  mem_be;
  wire [AW-1:0] mem_addr;
  wire [31:0] mem_wdata, u_a, u_b, dbg_rdata;
  wire [5:0]  u_op;
  wire [15:0] u_imm;
  wire [2:0]  u_sub;
  wire [1:0]  halted, to_q, commit_dbg;
  wire [15:0] haltcode;
  wire [2*AW-1:0] pc_dbg;

  wire        tfi_valid, tfi_tid, tfi_to_rdata, tfi_to_wdata, tfi_u_flag_we, tfi_halt;
  wire [31:0] tfi_order, tfi_insn, tfi_rs_rdata, tfi_rt_rdata, tfi_rd_wdata, tfi_mem_rdata, tfi_mem_wdata, tfi_u_rd;
  wire [AW-1:0] tfi_pc_rdata, tfi_pc_wdata;
  wire [2:0]  tfi_rs_addr, tfi_rt_addr, tfi_rd_addr;
  wire [AW+1:0] tfi_mem_addr;
  wire [3:0]  tfi_mem_rmask, tfi_mem_wmask;

  tempo_core #(.NT(2), .AW(AW), .DEBUG_REGS(0)) dut (
    .clk(clk), .rst(rst),
    .mem_req(mem_req), .mem_we(mem_we), .mem_be(mem_be), .mem_addr(mem_addr), .mem_wdata(mem_wdata),
    .mem_grant(mem_grant), .mem_rdata(mem_rdata),
    .run(run), .step(step), .treset(2'b00), .resume(resume), .pc_init_1(pc_init_1),
    .halted(halted), .haltcode(haltcode), .pc_dbg(pc_dbg), .illegal(illegal), .illegal_clr(illegal_clr),
    .to_q(to_q), .pc_we(2'b00), .pc_wdata({AW{1'b0}}), .dbg_tid(1'b0), .dbg_ridx(3'b0), .dbg_rdata(dbg_rdata),
    .commit_dbg(commit_dbg),
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid), .u_a(u_a), .u_b(u_b),
    .u_imm(u_imm), .u_sub(u_sub), .u_rs_zero(u_rs_zero),
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we),
    .tfi_valid(tfi_valid), .tfi_order(tfi_order), .tfi_tid(tfi_tid), .tfi_insn(tfi_insn),
    .tfi_pc_rdata(tfi_pc_rdata), .tfi_pc_wdata(tfi_pc_wdata),
    .tfi_rs_addr(tfi_rs_addr), .tfi_rs_rdata(tfi_rs_rdata), .tfi_rt_addr(tfi_rt_addr), .tfi_rt_rdata(tfi_rt_rdata),
    .tfi_rd_addr(tfi_rd_addr), .tfi_rd_wdata(tfi_rd_wdata),
    .tfi_mem_addr(tfi_mem_addr), .tfi_mem_rmask(tfi_mem_rmask), .tfi_mem_wmask(tfi_mem_wmask),
    .tfi_mem_rdata(tfi_mem_rdata), .tfi_mem_wdata(tfi_mem_wdata),
    .tfi_to_rdata(tfi_to_rdata), .tfi_to_wdata(tfi_to_wdata),
    .tfi_u_rd(tfi_u_rd), .tfi_u_flag_we(tfi_u_flag_we), .tfi_halt(tfi_halt));

  // ---- the specification of the retired instruction ----
  wire        spec_known, spec_unit, spec_halt;
  wire [2:0]  spec_rs_addr, spec_rt_addr, spec_rd_addr;
  wire [31:0] spec_rd_wdata, spec_mem_wdata;
  wire [AW-1:0] spec_pc_wdata;
  wire [AW+1:0] spec_mem_addr;
  wire [3:0]  spec_mem_rmask, spec_mem_wmask;
  wire [7:0]  spec_haltcode;
  tempo_isa_spec #(.AW(AW)) spec (
    .insn(tfi_insn), .pc(tfi_pc_rdata), .rs(tfi_rs_rdata), .rt(tfi_rt_rdata), .to_flag(tfi_to_rdata),
    .mem_rdata(tfi_mem_rdata), .u_rd(tfi_u_rd),
    .spec_known(spec_known), .spec_unit(spec_unit),
    .spec_rs_addr(spec_rs_addr), .spec_rt_addr(spec_rt_addr), .spec_rd_addr(spec_rd_addr), .spec_rd_wdata(spec_rd_wdata),
    .spec_pc_wdata(spec_pc_wdata), .spec_mem_addr(spec_mem_addr), .spec_mem_rmask(spec_mem_rmask),
    .spec_mem_wmask(spec_mem_wmask), .spec_mem_wdata(spec_mem_wdata),
    .spec_halt(spec_halt), .spec_haltcode(spec_haltcode));

  wire [5:0] op = tfi_insn[31:26];

  // ---- insn: per-instruction effects ----
  integer lane;
  always @(*) if (!init && tfi_valid) begin
    assert(tfi_rs_addr == spec_rs_addr);
    assert(tfi_rt_addr == spec_rt_addr);
    assert(tfi_rd_addr == spec_rd_addr);
    assert(tfi_rd_wdata == spec_rd_wdata);
    assert(tfi_pc_wdata == spec_pc_wdata);
    assert(tfi_mem_rmask == spec_mem_rmask);
    assert(tfi_mem_wmask == spec_mem_wmask);
    if (spec_mem_rmask != 4'b0 || spec_mem_wmask != 4'b0)
      assert(tfi_mem_addr[AW+1:2] == spec_mem_addr[AW+1:2]);   // word address; the lane is in the mask
    for (lane = 0; lane < 4; lane = lane + 1)
      if (spec_mem_wmask[lane]) assert(tfi_mem_wdata[8*lane +: 8] == spec_mem_wdata[8*lane +: 8]);
    assert(tfi_halt == spec_halt);
    if (!spec_unit) assert(tfi_to_wdata == tfi_to_rdata);     // only unit ops touch TO
    assert(to_q[tfi_tid] == tfi_to_wdata);
  end

  // ---- halt / illegal (registered core outputs, visible in the trace cycle) ----
  always @(*) if (!init && tfi_valid) begin
    if (spec_halt) begin
      assert(halted[tfi_tid]);
      assert(haltcode[8*tfi_tid +: 8] == spec_haltcode);
    end
    if (!spec_known) assert(illegal);
  end

  // ---- pc_fwd: consecutive instructions of one thread chain through PC ----
  reg [1:0]    seen;
  reg [AW-1:0] last_pc_w [0:1];
  always @(posedge clk) begin
    if (rst) seen <= 2'b0;
    else if (tfi_valid) begin
      seen[tfi_tid]      <= 1'b1;
      last_pc_w[tfi_tid] <= tfi_pc_wdata;
    end
  end
  always @(*) if (!init && tfi_valid && seen[tfi_tid]) assert(tfi_pc_rdata == last_pc_w[tfi_tid]);

  // ---- reg: shadow one register of one thread (both chosen by the solver) ----
  reg [2:0] chk_reg;
  reg       chk_tid;
  always @(*) begin chk_reg = $anyconst; chk_tid = $anyconst; end
  reg [31:0] shadow;                 // registers reset to 0, so the shadow is known from reset
  always @(posedge clk) begin
    if (rst) shadow <= 32'b0;
    else if (tfi_valid && tfi_tid == chk_tid && tfi_rd_addr == chk_reg && chk_reg != 3'b0)
      shadow <= tfi_rd_wdata;
  end
  always @(*) if (!init && tfi_valid) begin
    if (tfi_rs_addr == 3'b0) assert(tfi_rs_rdata == 32'b0);
    if (tfi_rt_addr == 3'b0) assert(tfi_rt_rdata == 32'b0);
    if (tfi_tid == chk_tid && chk_reg != 3'b0) begin
      if (tfi_rs_addr == chk_reg) assert(tfi_rs_rdata == shadow);
      if (tfi_rt_addr == chk_reg) assert(tfi_rt_rdata == shadow);
    end
  end

  // ---- order ----
  reg [31:0] order_seen;
  always @(posedge clk) begin
    if (rst) order_seen <= 32'b0;
    else if (tfi_valid) order_seen <= tfi_order;
  end
  always @(*) if (!init && tfi_valid) assert(tfi_order == order_seen + 32'd1);

  // ---- covers: every instruction class retires (non-vacuity) ----
  always @(*) if (!init && tfi_valid) begin
    cover(op == `OP_ADD  && tfi_rd_addr != 0 && tfi_rs_rdata != 0 && tfi_rt_rdata != 0);
    cover(op == `OP_SRA  && tfi_rs_rdata[31]);
    cover(op == `OP_ROR  && tfi_rt_rdata[4:0] != 0);
    cover(op == `OP_SEXT && tfi_rs_rdata != 0);
    cover(op == `OP_BFE  && tfi_rs_rdata != 0);
    cover(op == `OP_SLTIU);
    cover(op == `OP_BEQ  && tfi_pc_wdata != tfi_pc_rdata + 1);
    cover(op == `OP_BGEU && tfi_pc_wdata == tfi_pc_rdata + 1);
    cover(op == `OP_JALR && tfi_rd_addr != 0);
    cover(op == `OP_DJNZ && tfi_pc_wdata != tfi_pc_rdata + 1);
    cover(op == `OP_BTO  && tfi_to_rdata);
    cover(op == `OP_BBS  && tfi_pc_wdata != tfi_pc_rdata + 1);
    cover(op == `OP_LW   && tfi_rd_addr != 0 && tfi_rd_wdata != 0);
    cover(op == `OP_LB   && tfi_mem_rmask == 4'b1000);
    cover(op == `OP_SW);
    cover(op == `OP_SB   && tfi_mem_wmask == 4'b0100);
    cover(op == `OP_HALT && halted[tfi_tid]);
    cover(op == `OP_WAITE && tfi_u_flag_we && tfi_to_wdata);
    cover(op == `OP_SYS  && tfi_rd_addr != 0);
    cover(!spec_known && illegal);
    cover(tfi_tid == 1'b1 && tfi_order > 32'd6);
  end
endmodule
