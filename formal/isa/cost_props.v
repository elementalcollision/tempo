// Fixed instruction cost and thread isolation (ISA.md 1.1), over the TFI
// trace of tempo_core: with the SRAM port always granted and the units never
// stalling, a thread's next instruction executes exactly cost(previous)
// slots after the previous one -- 1 slot (2 cycles) for every instruction
// except LW/LB/SW/SB (2 slots) -- whatever the other thread is doing (its
// instruction stream is arbitrary: the SRAM returns free words). Loads
// retire in their write-back slot, one slot after their execute slot, so the
// execute cycle of a retired load is its retirement cycle minus 2.
// Environment: both threads running, no HALT in either stream (a halted
// thread costs nothing until the host resumes it), no host reset/PC write.
//
// Three uses of this file (see isa.sby):
//  * `cost`, `cost_cover` (no define): the bounded check, BMC depth 26, and its covers.
//  * `cost_pdr` (no define: the file is read exactly as for `cost`): the same
//    property proved UNBOUNDED by ABC's property-directed reachability, which
//    finds the inductive invariant itself (about 2 minutes).
//  * `cost_prove`, `cost_prove_cover` (-DCOST_PROVE): the same environment, the
//    same monitor and the same assertion, proved UNBOUNDED by k-induction (a
//    few seconds) with explicit strengthening invariants about the core's
//    control state (which pipeline stage each thread is in). The job exposes
//    those registers of tempo_core as extra output ports with Yosys `expose`
//    (it only adds ports: expose_equiv.ys proves the module unchanged; src/ is
//    not edited; Yosys does not resolve hierarchical references) and the block
//    at the end of this file ASSERTS the invariants, so the induction proves
//    them together with the cost assertion; nothing about the core's internal
//    state is ever assumed. The only assumptions in this file are the
//    environment ones: reset in the first cycle, an SRAM port that is always
//    granted (mem_grant = 1) and returns arbitrary words that are never HALT,
//    units that always complete (u_done = 1) with arbitrary results,
//    run = 2'b11, treset = pc_we = 0.
`default_nettype none
`include "tempo_defs.vh"

module cost_props (input wire clk);
  localparam AW = 10;

  reg rst  = 1'b1;
  reg init = 1'b1;
  always @(posedge clk) begin init <= 1'b0; rst <= 1'b0; end
  always @(*) if (init) assume(rst);

  reg [31:0] mem_rdata, u_rd;
  reg        u_flag, u_flag_we, illegal_clr;
  reg [1:0]  step, resume;
  always @(*) begin
    mem_rdata = $anyseq; u_rd = $anyseq; u_flag = $anyseq; u_flag_we = $anyseq;
    step = $anyseq; resume = $anyseq; illegal_clr = $anyseq;
  end
  reg [AW-1:0] pc_init_1;
  always @(*) pc_init_1 = $anyconst;
  // the program may contain anything but HALT
  always @(*) assume(mem_rdata[31:26] != `OP_HALT);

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

  // state of tempo_core exposed for the unbounded proof (see the instance)
`ifdef COST_PROVE
  wire        x_phase, x_iv0, x_iv1, x_fp0, x_fp1, x_dp0, x_dp1, x_wp0, x_wp1;
  wire [31:0] x_ir, x_ldi0, x_ldi1;
`endif

`ifdef COST_PROVE
  // NT = 2 and AW = 10 are the module defaults; isa.sby sets DEBUG_REGS to 0
  // with chparam (as the parameter below does for `cost`) before exposing the
  // state, because a parameter override here would re-elaborate the module
  // from source and drop the exposed ports.
  tempo_core dut (
`else
  tempo_core #(.NT(2), .AW(AW), .DEBUG_REGS(0)) dut (
`endif
    .clk(clk), .rst(rst),
    .mem_req(mem_req), .mem_we(mem_we), .mem_be(mem_be), .mem_addr(mem_addr), .mem_wdata(mem_wdata),
    .mem_grant(1'b1), .mem_rdata(mem_rdata),
    .run(2'b11), .step(step), .treset(2'b00), .resume(resume), .pc_init_1(pc_init_1),
    .halted(halted), .haltcode(haltcode), .pc_dbg(pc_dbg), .illegal(illegal), .illegal_clr(illegal_clr),
    .to_q(to_q), .pc_we(2'b00), .pc_wdata({AW{1'b0}}), .dbg_tid(1'b0), .dbg_ridx(3'b0), .dbg_rdata(dbg_rdata),
    .commit_dbg(commit_dbg),
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid), .u_a(u_a), .u_b(u_b),
    .u_imm(u_imm), .u_sub(u_sub), .u_rs_zero(u_rs_zero),
    .u_done(1'b1), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we),
    .tfi_valid(tfi_valid), .tfi_order(tfi_order), .tfi_tid(tfi_tid), .tfi_insn(tfi_insn),
    .tfi_pc_rdata(tfi_pc_rdata), .tfi_pc_wdata(tfi_pc_wdata),
    .tfi_rs_addr(tfi_rs_addr), .tfi_rs_rdata(tfi_rs_rdata), .tfi_rt_addr(tfi_rt_addr), .tfi_rt_rdata(tfi_rt_rdata),
    .tfi_rd_addr(tfi_rd_addr), .tfi_rd_wdata(tfi_rd_wdata),
    .tfi_mem_addr(tfi_mem_addr), .tfi_mem_rmask(tfi_mem_rmask), .tfi_mem_wmask(tfi_mem_wmask),
    .tfi_mem_rdata(tfi_mem_rdata), .tfi_mem_wdata(tfi_mem_wdata),
    .tfi_to_rdata(tfi_to_rdata), .tfi_to_wdata(tfi_to_wdata),
    .tfi_u_rd(tfi_u_rd), .tfi_u_flag_we(tfi_u_flag_we), .tfi_halt(tfi_halt)
`ifdef COST_PROVE
    ,
    // registers of tempo_core exposed by isa.sby (names as in src/tempo_core.v;
    // the per-thread ones are the scalar registers Yosys makes of the arrays)
    .phase(x_phase), .x_ir(x_ir),
    .\ir_valid_r[0] (x_iv0),        .\ir_valid_r[1] (x_iv1),
    .\fetch_pending_r[0] (x_fp0),   .\fetch_pending_r[1] (x_fp1),
    .\data_pending_r[0] (x_dp0),    .\data_pending_r[1] (x_dp1),
    .\wb_pending_r[0] (x_wp0),      .\wb_pending_r[1] (x_wp1),
    .\tfi_ld_insn_r[0] (x_ldi0),    .\tfi_ld_insn_r[1] (x_ldi1)
`endif
    );

  wire [5:0] op = tfi_insn[31:26];
  wire is_load  = (op == `OP_LW) || (op == `OP_LB);
  wire is_mem   = is_load || (op == `OP_SW) || (op == `OP_SB);

  reg [31:0] cyc;
  always @(posedge clk) if (rst) cyc <= 32'b0; else cyc <= cyc + 32'd1;
  // execute cycle of the instruction being reported (retirement is one cycle
  // after the committing edge; a load commits two cycles after it executed)
  wire [31:0] exec_cyc = cyc - 32'd1 - (is_load ? 32'd2 : 32'd0);

  reg [1:0]  seen;
  reg [31:0] last_exec [0:1];
  reg [31:0] last_cost [0:1];        // in cycles
  always @(posedge clk) begin
    if (rst) seen <= 2'b0;
    else if (tfi_valid) begin
      seen[tfi_tid]      <= 1'b1;
      last_exec[tfi_tid] <= exec_cyc;
      last_cost[tfi_tid] <= is_mem ? 32'd4 : 32'd2;
    end
  end
  always @(*) if (!init && tfi_valid && seen[tfi_tid])
    assert(exec_cyc - last_exec[tfi_tid] == last_cost[tfi_tid]);

  // both threads keep retiring: the run never stalls (the arbiter is granting)
  always @(*) if (!init && tfi_valid) begin
    cover(tfi_tid == 1'b0 && tfi_order > 32'd8);
    cover(tfi_tid == 1'b1 && is_load);
  end

`ifdef COST_PROVE
  // =====================================================================
  // Unbounded proof by k-induction: strengthening invariants (all ASSERTED).
  //
  // Why the bare assertion is not inductive: it compares the 32-bit cycle
  // counter with the cycle recorded at the thread's previous retirement. A
  // solver that starts the induction step in an arbitrary state can pick any
  // difference there, so the state must say how far each thread's pipeline
  // has progressed. Per thread T (slot = phase == T), in the slot cycle the
  // control registers (ir_valid, fetch_pending, data_pending, wb_pending) are
  // in one of
  //     E  1000  executes its instruction now                 (next: L, I' or D)
  //     I  0000  idle: fetches the PC now (start-up, after a store)   (-> L)
  //     W  0001  load write-back, fetches the next instruction now  (-> L)
  // and in the off cycle (the other thread's slot) in one of
  //     L  0100  the fetched word arrives, latched into IR           (-> E)
  //     I' 0000  after a store: nothing in flight                     (-> I)
  //     D  0010  after a load's execute: the data word arrives       (-> W)
  // so a thread alternates E -L-> E (2 cycles), E -I'-I-L-> E for a store and
  // E -D-W-L-> E for a load (4 cycles). The invariants below say exactly that,
  // plus where the monitor stands: with age = cyc - last_exec[T] (mod 2^32)
  // and dd = age - last_cost[T], dd is a fixed function of the stage
  //     E: 0    I: -2    W: 2    D: 1    I' (retiring store): 1
  //     L retiring (tfi_valid for T): 1, or 3 when the retiring word is a load
  //     L after I (nothing retiring): -1
  // The assertion above is the L / I' row (age - 1 - 2*load == cost). The
  // invariants of thread T mention only the phase, T's own registers, x_ir in
  // T's own slot and the TFI channel when it carries T: nothing of the other
  // thread, which is the isolation statement (the other thread's state is
  // unconstrained and its instruction stream arbitrary).
  // =====================================================================
  function is_ld(input [31:0] i);
    is_ld = (i[31:26] == `OP_LW) || (i[31:26] == `OP_LB);
  endfunction
  function is_st(input [31:0] i);
    is_st = (i[31:26] == `OP_SW) || (i[31:26] == `OP_SB);
  endfunction

  // the trace channel reports the thread whose slot was the previous cycle
  always @(*) if (!init && tfi_valid) assert(tfi_tid == ~x_phase);

  wire [3:0] x_iv = {2'b0, x_iv1, x_iv0};
  wire [3:0] x_fp = {2'b0, x_fp1, x_fp0};
  wire [3:0] x_dp = {2'b0, x_dp1, x_dp0};
  wire [3:0] x_wp = {2'b0, x_wp1, x_wp0};

  genvar gt;
  generate for (gt = 0; gt < 2; gt = gt + 1) begin : g_inv
    wire        slot = (x_phase == gt);
    wire        iv = x_iv[gt], fp = x_fp[gt], dp = x_dp[gt], wp = x_wp[gt];
    wire        u  = tfi_valid && (tfi_tid == gt);     // T's commit is being reported now
    wire [31:0] ldi = (gt == 0) ? x_ldi0 : x_ldi1;
    wire [31:0] dd  = (cyc - last_exec[gt]) - last_cost[gt];

    // (Yosys cannot label the asserts of a generate block twice; they are
    // told apart by the line in its report. Names in the comments.)
    // ---- control-state shape: [shape_slot] in the slot cycle only E, I, W; [shape_off] in the off cycle only L, I', D
    always @(*) if (!init &&  slot) assert(!fp && !dp && !(iv && wp));
    always @(*) if (!init && !slot) assert(!iv && !wp && !(fp && dp));
    // ---- the environment never lets a thread halt (the SRAM returns no HALT word): [not_halted], [no_halt_word]
    always @(*) if (!init)          assert(!halted[gt]);
    always @(*) if (!init && slot && iv) assert(x_ir[31:26] != `OP_HALT);
    // ---- what the trace remembers of an in-flight load is that load: [ld_insn]
    always @(*) if (!init && ((!slot && dp) || (slot && wp))) assert(is_ld(ldi));
    // ---- what a commit being reported says about the stage: [tfi_store], [tfi_other]
    always @(*) if (!init && u &&  is_st(tfi_insn)) assert(!fp && !dp);
    always @(*) if (!init && u && !is_st(tfi_insn)) assert(fp);
    // ---- where the monitor stands in each stage (once T has a recorded retirement):
    //      [age_exec] [age_idle] [age_wb] [age_fetch] [age_data] [age_store]; the L-retiring row is the cost assertion itself
    always @(*) if (!init && seen[gt]) begin
      if ( slot &&  iv)              assert(dd == 32'd0);
      if ( slot && !iv && !wp)       assert(dd == 32'd0 - 32'd2);
      if ( slot &&  wp)              assert(dd == 32'd2);
      // (the row `L retiring: dd == 1 (+2 for a load)` is the cost assertion above, age - 1 - 2*load == cost)
      if (!slot &&  fp && !u)        assert(dd == 32'd0 - 32'd1);
      if (!slot &&  dp)              assert(dd == 32'd1);
      if (!slot && !fp && !dp)       assert(u && dd == 32'd1);
    end

    // ---- non-vacuity of the invariants: every stage is visited with a recorded retirement
    always @(*) if (!init && seen[gt]) begin
      cover( slot &&  iv);
      cover( slot && !iv && !wp);
      cover( slot &&  wp);
      cover(!slot &&  fp &&  u && !is_ld(tfi_insn));
      cover(!slot &&  fp &&  u &&  is_ld(tfi_insn));
      cover(!slot &&  fp && !u);
      cover(!slot &&  dp);
      cover(!slot && !fp && !dp);
    end
    // ... and the assertion is reached for every thread, previous cost and kind of
    // the retiring instruction (non-memory / load / store)
    always @(*) if (!init && tfi_valid && tfi_tid == gt && seen[gt]) begin
      cover(last_cost[gt] == 32'd2 && !is_mem);
      cover(last_cost[gt] == 32'd2 &&  is_load);
      cover(last_cost[gt] == 32'd2 &&  is_mem && !is_load);
      cover(last_cost[gt] == 32'd4 && !is_mem);
      cover(last_cost[gt] == 32'd4 &&  is_load);
      cover(last_cost[gt] == 32'd4 &&  is_mem && !is_load);
    end
  end endgenerate
`endif
endmodule
