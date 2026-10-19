// Thread isolation of tempo_core as a two-copy (self-composition) property --
// docs/spec/VERIFICATION.md section 2, item 2: "two copies of the core with
// thread 1 running arbitrary instructions vs. NOPs; thread 0's PC/regs sequence
// identical cycle by cycle (memory port granted identically)".
//
// Copies A and B of the same core. One thread is OBSERVED (OBS, thread 0 unless
// the file is read with -DISO_OBS=1) and driven identically in both copies; the
// other thread is the ADVERSARY: driven by two independent, arbitrary
// environments, its host control (run, step, resume, treset, pc_we/pc_wdata,
// and for thread 1 pc_init_1) and the words the SRAM returns to its accesses are
// free in each copy, so it may run anything, differently in A and in B, or be
// stopped, reset or rewritten in one and not the other (NOPs vs. arbitrary
// code are special cases).
//
// Environment (assumptions, all on the module's inputs; none on internal state):
//   * one reset in the first cycle, then none;
//   * the memory port grant is the same free input for both copies;
//   * the observed thread is running (run = 1), never reset, its PC never
//     written by the host; its step/resume pulses (and, for thread 1, its
//     initial PC) are the same in both copies;
//   * the SRAM word returned in a cycle in which the adversary is the slot
//     thread (phase != OBS) is the answer to the request the observed thread
//     made in the previous cycle, so it is the same in both copies ("the
//     adversary's stores do not change what the observed thread reads"); in
//     the other cycles it answers the adversary and is free in each copy;
//   * the unit bus answers the observed thread's operations (the slot cycles
//     with phase = OBS) with the same done/result/flag in both copies; the
//     adversary's are free in each copy;
//   * the debug read port reads the observed thread's register file, with the
//     same index.
// phase is the core's own register (reset to 0, toggles every cycle); the
// wrapper keeps its own shadow of it, which the proof does not assume equal:
// both are determined by the reset.
//
// SCOPE.  This is CORE-LEVEL thread isolation, GIVEN disjoint memory and thread-independent unit
// answers.  VERIFICATION.md section 2 item 2's plan said only "memory port granted identically"; the ties
// above (SRAM word and unit-bus answers seen by the observed thread equal in A and B) are more than
// that.  They remove the two places where one thread can legitimately reach the other from the
// proof: (1) the shared SRAM (a store by the adversary changing what the observed thread loads) and
// (2) the shared units (a unit result or flag that depends on what the other thread asked of it).
// Neither is covered by this file; both need a statement about the memory map / the units, not about
// tempo_core.  Within the core the ties do not hide bugs: a core that makes the observed thread's
// behaviour depend on the adversary (its registers, TO flag, lane select, the phase or the memory
// stall) is rejected, see the mutants leak_*, tm_cross_thread_mem_stall and tm_phase_hold_on_store
// in cost_mutants.py.
//
// Asserted, every cycle after reset: the observed thread's PC, its register
// file (through the debug port, any index), its halted/haltcode/TO state and the
// commit pulse are the same in A and B, and in the cycles in which it is the slot
// thread everything the core drives to the SRAM and to the units (request,
// address, byte enables, write data, unit op, operands, immediate, sub-opcode)
// is the same. Covers show that the two copies' adversary do diverge (different
// retired instructions) while the observed thread runs on.
//
// The k-induction variant (-DISO_PROVE, task iso_prove) is written for OBS = 0.
`default_nettype none
`include "tempo_defs.vh"

`ifndef ISO_OBS
`define ISO_OBS 0
`endif

module iso_props (input wire clk);
  localparam AW  = 10;
  localparam OBS = `ISO_OBS;             // the observed thread
  localparam OTH = 1 - `ISO_OBS;         // the adversary

  reg rst  = 1'b1;
  reg init = 1'b1;
  reg ph   = 1'b0;                       // shadow of the core's phase
  always @(posedge clk) begin init <= 1'b0; rst <= 1'b0; ph <= rst ? 1'b0 : ~ph; end
  always @(*) if (init) assume(rst);

  // ---- shared by both copies
  reg        mem_grant;
  reg        steps, resumes;              // the observed thread's step/resume pulses
  reg [2:0]  dbg_ridx;
  always @(*) begin mem_grant = $anyseq; steps = $anyseq; resumes = $anyseq; dbg_ridx = $anyseq; end

  reg [AW-1:0] pc_init_s;                  // the observed thread's initial PC when it is thread 1
  always @(*) pc_init_s = $anyconst;

  // ---- free in each copy (run/step/resume/treset/pc_we: of the adversary)
  reg [31:0] mem_rdata_a, mem_rdata_b, u_rd_a, u_rd_b;
  reg        u_flag_a, u_flag_b, u_flag_we_a, u_flag_we_b, u_done_a, u_done_b, illegal_clr_a, illegal_clr_b;
  reg        runo_a, runo_b, stepo_a, stepo_b, resumeo_a, resumeo_b, treseto_a, treseto_b, pc_weo_a, pc_weo_b;
  reg [AW-1:0] pc_wdata_a, pc_wdata_b;
  reg [AW-1:0] pc_init_1_a, pc_init_1_b;
  always @(*) begin
    mem_rdata_a = $anyseq; mem_rdata_b = $anyseq; u_rd_a = $anyseq; u_rd_b = $anyseq;
    u_flag_a = $anyseq; u_flag_b = $anyseq; u_flag_we_a = $anyseq; u_flag_we_b = $anyseq;
    u_done_a = $anyseq; u_done_b = $anyseq; illegal_clr_a = $anyseq; illegal_clr_b = $anyseq;
    runo_a = $anyseq; runo_b = $anyseq; stepo_a = $anyseq; stepo_b = $anyseq;
    resumeo_a = $anyseq; resumeo_b = $anyseq; treseto_a = $anyseq; treseto_b = $anyseq;
    pc_weo_a = $anyseq; pc_weo_b = $anyseq; pc_wdata_a = $anyseq; pc_wdata_b = $anyseq;
  end
  always @(*) begin pc_init_1_a = $anyconst; pc_init_1_b = $anyconst; end
  wire [AW-1:0] pci_a = OBS ? pc_init_s : pc_init_1_a;
  wire [AW-1:0] pci_b = OBS ? pc_init_s : pc_init_1_b;

  // ---- the ties that make the observed thread's environment the same in A and B
  always @(*) if (ph != OBS) assume(mem_rdata_a == mem_rdata_b);
  always @(*) if (ph == OBS) assume(u_done_a == u_done_b && u_rd_a == u_rd_b && u_flag_a == u_flag_b && u_flag_we_a == u_flag_we_b);

`ifdef ISO_PROVE
  // registers of tempo_core exposed by isa.sby for the unbounded proof (iso_prove)
  wire  ea_ph;
  wire [31:0] ea_xir;
  wire [31:0] ea_xa;
  wire [31:0] ea_xb;
  wire [9:0] ea_pc0;
  wire [31:0] ea_ir0;
  wire  ea_iv0;
  wire  ea_if0;
  wire  ea_fp0;
  wire  ea_dp0;
  wire  ea_wp0;
  wire [31:0] ea_wd0;
  wire [2:0] ea_mr0;
  wire  ea_mb0;
  wire [1:0] ea_ml0;
  wire  ea_h0;
  wire [7:0] ea_hc0;
  wire  ea_to0;
  wire  ea_sa0;
  wire [31:0] ea_rf0;
  wire [31:0] ea_rf1;
  wire [31:0] ea_rf2;
  wire [31:0] ea_rf3;
  wire [31:0] ea_rf4;
  wire [31:0] ea_rf5;
  wire [31:0] ea_rf6;
  wire [31:0] ea_rf7;
  wire  eb_ph;
  wire [31:0] eb_xir;
  wire [31:0] eb_xa;
  wire [31:0] eb_xb;
  wire [9:0] eb_pc0;
  wire [31:0] eb_ir0;
  wire  eb_iv0;
  wire  eb_if0;
  wire  eb_fp0;
  wire  eb_dp0;
  wire  eb_wp0;
  wire [31:0] eb_wd0;
  wire [2:0] eb_mr0;
  wire  eb_mb0;
  wire [1:0] eb_ml0;
  wire  eb_h0;
  wire [7:0] eb_hc0;
  wire  eb_to0;
  wire  eb_sa0;
  wire [31:0] eb_rf0;
  wire [31:0] eb_rf1;
  wire [31:0] eb_rf2;
  wire [31:0] eb_rf3;
  wire [31:0] eb_rf4;
  wire [31:0] eb_rf5;
  wire [31:0] eb_rf6;
  wire [31:0] eb_rf7;
`endif

  // ---- copy A
  wire        mem_req_a, mem_we_a, illegal_a, u_req_a, u_first_a, u_f_a, u_tid_a, u_rs_zero_a;
  wire [3:0]  mem_be_a;
  wire [AW-1:0] mem_addr_a;
  wire [31:0] mem_wdata_a, u_a_a, u_b_a, dbg_a;
  wire [5:0]  u_op_a;
  wire [15:0] u_imm_a;
  wire [2:0]  u_sub_a;
  wire [1:0]  halted_a, to_a, commit_a;
  wire [15:0] hcode_a;
  wire [2*AW-1:0] pc_a;
`ifdef ISO_PROVE
  tempo_core core_a (   // NT = 2, AW = 10, DEBUG_REGS = 1 are the module defaults
`else
  tempo_core #(.NT(2), .AW(AW), .DEBUG_REGS(1)) core_a (
`endif
    .clk(clk), .rst(rst),
    .mem_req(mem_req_a), .mem_we(mem_we_a), .mem_be(mem_be_a), .mem_addr(mem_addr_a), .mem_wdata(mem_wdata_a),
    .mem_grant(mem_grant), .mem_rdata(mem_rdata_a),
    .run(OBS ? {1'b1, runo_a} : {runo_a, 1'b1}), .step(OBS ? {steps, stepo_a} : {stepo_a, steps}),
    .treset(OBS ? {1'b0, treseto_a} : {treseto_a, 1'b0}), .resume(OBS ? {resumes, resumeo_a} : {resumeo_a, resumes}),
    .pc_init_1(pci_a),
    .halted(halted_a), .haltcode(hcode_a), .pc_dbg(pc_a), .illegal(illegal_a), .illegal_clr(illegal_clr_a),
    .to_q(to_a), .pc_we(OBS ? {1'b0, pc_weo_a} : {pc_weo_a, 1'b0}), .pc_wdata(pc_wdata_a), .dbg_tid(OBS != 0), .dbg_ridx(dbg_ridx), .dbg_rdata(dbg_a),
    .commit_dbg(commit_a),
    .u_req(u_req_a), .u_first(u_first_a), .u_op(u_op_a), .u_f(u_f_a), .u_tid(u_tid_a), .u_a(u_a_a), .u_b(u_b_a),
    .u_imm(u_imm_a), .u_sub(u_sub_a), .u_rs_zero(u_rs_zero_a),
    .u_done(u_done_a), .u_rd(u_rd_a), .u_flag(u_flag_a), .u_flag_we(u_flag_we_a)
`ifdef ISO_PROVE
    ,
    .phase(ea_ph), .x_ir(ea_xir), .x_a(ea_xa), .x_b(ea_xb), .\pc_r[0] (ea_pc0), .\ir_r[0] (ea_ir0),
    .\ir_valid_r[0] (ea_iv0), .\ir_fresh_r[0] (ea_if0), .\fetch_pending_r[0] (ea_fp0),
    .\data_pending_r[0] (ea_dp0), .\wb_pending_r[0] (ea_wp0), .\wb_data_r[0] (ea_wd0), .\mem_rd_r[0] (ea_mr0),
    .\mem_byte_r[0] (ea_mb0), .\mem_lo_r[0] (ea_ml0), .\halted_r[0] (ea_h0), .\haltcode_r[0] (ea_hc0),
    .\to_flag_r[0] (ea_to0), .\step_arm_r[0] (ea_sa0), .\rf[0] (ea_rf0), .\rf[1] (ea_rf1), .\rf[2] (ea_rf2),
    .\rf[3] (ea_rf3), .\rf[4] (ea_rf4), .\rf[5] (ea_rf5), .\rf[6] (ea_rf6), .\rf[7] (ea_rf7)
`endif
`ifdef TEMPO_FORMAL
    , .tfi_valid(), .tfi_order(), .tfi_tid(), .tfi_insn(), .tfi_pc_rdata(), .tfi_pc_wdata(), .tfi_rs_addr(),
    .tfi_rs_rdata(), .tfi_rt_addr(), .tfi_rt_rdata(), .tfi_rd_addr(), .tfi_rd_wdata(), .tfi_mem_addr(),
    .tfi_mem_rmask(), .tfi_mem_wmask(), .tfi_mem_rdata(), .tfi_mem_wdata(), .tfi_to_rdata(), .tfi_to_wdata(),
    .tfi_u_rd(), .tfi_u_flag_we(), .tfi_halt()
`endif
    );

  // ---- copy B
  wire        mem_req_b, mem_we_b, illegal_b, u_req_b, u_first_b, u_f_b, u_tid_b, u_rs_zero_b;
  wire [3:0]  mem_be_b;
  wire [AW-1:0] mem_addr_b;
  wire [31:0] mem_wdata_b, u_a_b, u_b_b, dbg_b;
  wire [5:0]  u_op_b;
  wire [15:0] u_imm_b;
  wire [2:0]  u_sub_b;
  wire [1:0]  halted_b, to_b, commit_b;
  wire [15:0] hcode_b;
  wire [2*AW-1:0] pc_b;
`ifdef ISO_PROVE
  tempo_core core_b (   // NT = 2, AW = 10, DEBUG_REGS = 1 are the module defaults
`else
  tempo_core #(.NT(2), .AW(AW), .DEBUG_REGS(1)) core_b (
`endif
    .clk(clk), .rst(rst),
    .mem_req(mem_req_b), .mem_we(mem_we_b), .mem_be(mem_be_b), .mem_addr(mem_addr_b), .mem_wdata(mem_wdata_b),
    .mem_grant(mem_grant), .mem_rdata(mem_rdata_b),
    .run(OBS ? {1'b1, runo_b} : {runo_b, 1'b1}), .step(OBS ? {steps, stepo_b} : {stepo_b, steps}),
    .treset(OBS ? {1'b0, treseto_b} : {treseto_b, 1'b0}), .resume(OBS ? {resumes, resumeo_b} : {resumeo_b, resumes}),
    .pc_init_1(pci_b),
    .halted(halted_b), .haltcode(hcode_b), .pc_dbg(pc_b), .illegal(illegal_b), .illegal_clr(illegal_clr_b),
    .to_q(to_b), .pc_we(OBS ? {1'b0, pc_weo_b} : {pc_weo_b, 1'b0}), .pc_wdata(pc_wdata_b), .dbg_tid(OBS != 0), .dbg_ridx(dbg_ridx), .dbg_rdata(dbg_b),
    .commit_dbg(commit_b),
    .u_req(u_req_b), .u_first(u_first_b), .u_op(u_op_b), .u_f(u_f_b), .u_tid(u_tid_b), .u_a(u_a_b), .u_b(u_b_b),
    .u_imm(u_imm_b), .u_sub(u_sub_b), .u_rs_zero(u_rs_zero_b),
    .u_done(u_done_b), .u_rd(u_rd_b), .u_flag(u_flag_b), .u_flag_we(u_flag_we_b)
`ifdef ISO_PROVE
    ,
    .phase(eb_ph), .x_ir(eb_xir), .x_a(eb_xa), .x_b(eb_xb), .\pc_r[0] (eb_pc0), .\ir_r[0] (eb_ir0),
    .\ir_valid_r[0] (eb_iv0), .\ir_fresh_r[0] (eb_if0), .\fetch_pending_r[0] (eb_fp0),
    .\data_pending_r[0] (eb_dp0), .\wb_pending_r[0] (eb_wp0), .\wb_data_r[0] (eb_wd0), .\mem_rd_r[0] (eb_mr0),
    .\mem_byte_r[0] (eb_mb0), .\mem_lo_r[0] (eb_ml0), .\halted_r[0] (eb_h0), .\haltcode_r[0] (eb_hc0),
    .\to_flag_r[0] (eb_to0), .\step_arm_r[0] (eb_sa0), .\rf[0] (eb_rf0), .\rf[1] (eb_rf1), .\rf[2] (eb_rf2),
    .\rf[3] (eb_rf3), .\rf[4] (eb_rf4), .\rf[5] (eb_rf5), .\rf[6] (eb_rf6), .\rf[7] (eb_rf7)
`endif
`ifdef TEMPO_FORMAL
    , .tfi_valid(), .tfi_order(), .tfi_tid(), .tfi_insn(), .tfi_pc_rdata(), .tfi_pc_wdata(), .tfi_rs_addr(),
    .tfi_rs_rdata(), .tfi_rt_addr(), .tfi_rt_rdata(), .tfi_rd_addr(), .tfi_rd_wdata(), .tfi_mem_addr(),
    .tfi_mem_rmask(), .tfi_mem_wmask(), .tfi_mem_rdata(), .tfi_mem_wdata(), .tfi_to_rdata(), .tfi_to_wdata(),
    .tfi_u_rd(), .tfi_u_flag_we(), .tfi_halt()
`endif
    );

  // ---- the observed thread is the same in both copies, every cycle
  always @(*) if (!init) begin
    assert(pc_a[OBS*AW +: AW] == pc_b[OBS*AW +: AW]);
    assert(dbg_a == dbg_b);
    assert(halted_a[OBS] == halted_b[OBS]);
    assert(hcode_a[OBS*8 +: 8] == hcode_b[OBS*8 +: 8]);
    assert(to_a[OBS] == to_b[OBS]);
    assert(commit_a[OBS] == commit_b[OBS]);
  end
  // ... and, in its slot, what the core drives to the SRAM and the units is the same
  always @(*) if (!init && ph == OBS) begin
    assert(mem_req_a == mem_req_b);
    assert(mem_we_a == mem_we_b);
    assert(mem_be_a == mem_be_b);
    assert(mem_addr_a == mem_addr_b);
    assert(mem_wdata_a == mem_wdata_b);
    assert(u_req_a == u_req_b);
    assert(u_first_a == u_first_b);
    assert(u_op_a == u_op_b);
    assert(u_f_a == u_f_b);
    assert(u_tid_a == u_tid_b);
    assert(u_a_a == u_a_b);
    assert(u_b_a == u_b_b);
    assert(u_imm_a == u_imm_b);
    assert(u_sub_a == u_sub_b);
    assert(u_rs_zero_a == u_rs_zero_b);
  end

`ifdef ISO_PROVE
  // =====================================================================
  // Unbounded proof by k-induction (task iso_prove). The assertions above are
  // not inductive on their own (a state in which the copies' thread 0 differ
  // is not excluded); these invariants, ASSERTED and proven together with
  // them, say what makes thread 0 independent of thread 1: everything that
  // belongs to thread 0 is the same in A and B, the shared pipeline registers
  // (x_ir, x_a, x_b) hold thread 0's word and operands in thread 0's slot, and
  // the SRAM only answers thread 0 in thread 1's slot (so the one cycle class in
  // which the two copies' SRAM words may differ never reaches thread 0). The
  // registers are exposed from tempo_core by isa.sby with Yosys `expose`; it only
  // adds ports. Nothing about internal state is assumed.
  // =====================================================================
  always @(*) if (!init) begin
    inv_phase:    assert(ea_ph == ph && eb_ph == ph);
    inv_t0_ctrl:  assert({ea_pc0, ea_iv0, ea_if0, ea_fp0, ea_dp0, ea_wp0, ea_mr0, ea_mb0, ea_ml0, ea_h0, ea_hc0, ea_to0, ea_sa0} ==
                         {eb_pc0, eb_iv0, eb_if0, eb_fp0, eb_dp0, eb_wp0, eb_mr0, eb_mb0, eb_ml0, eb_h0, eb_hc0, eb_to0, eb_sa0});
    inv_t0_words: assert({ea_ir0, ea_wd0} == {eb_ir0, eb_wd0});
    inv_t0_regs:  assert({ea_rf0, ea_rf1, ea_rf2, ea_rf3, ea_rf4, ea_rf5, ea_rf6, ea_rf7} ==
                         {eb_rf0, eb_rf1, eb_rf2, eb_rf3, eb_rf4, eb_rf5, eb_rf6, eb_rf7});
    if (ph == 1'b0) begin
      inv_no_return: assert(!ea_fp0 && !ea_dp0 && !eb_fp0 && !eb_dp0);
      inv_slot_pipe: assert({ea_xir, ea_xa, ea_xb} == {eb_xir, eb_xa, eb_xb});
    end
  end
`endif

  // ---- non-vacuity: the observed thread does work, the adversary diverges between the copies
  reg [7:0] n0;                           // commits of the observed thread seen
  always @(posedge clk) if (rst) n0 <= 8'd0; else if (commit_a[OBS] && n0 != 8'd255) n0 <= n0 + 8'd1;
  always @(*) if (!init) begin
    cover(n0 > 8'd6);
    cover(n0 > 8'd6 && pc_a[OTH*AW +: AW] != pc_b[OTH*AW +: AW]);    // the adversary's PC differs
    cover(n0 > 8'd6 && commit_a[OTH] && !commit_b[OTH]);              // the adversary commits in A, not in B
    cover(ph == OBS && mem_req_a && mem_we_a);                        // the observed thread stores
    cover(ph == OBS && u_req_a);                                      // the observed thread issues a unit op
    cover(dbg_a != 32'd0);                                            // an observed-thread register is nonzero
    cover(halted_a[OBS] && n0 > 8'd2);                                // the observed thread halts
  end
endmodule
