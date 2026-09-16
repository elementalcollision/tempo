/*
 * tempo_core — barrel-threaded fetch/execute core for TEMPO.
 * Microarchitecture v0.3 ("slot operand capture"): see docs/spec/ARCH.md
 * sections 2-3 (normative) and docs/spec/NOTES-core.md for every design
 * decision summarized in the comments below (ambiguity resolutions, the
 * additional host-facing ports, commit_dbg semantics, and the v0.3 "slot
 * operand capture" correctness argument).
 *
 * NT==2 ONLY in this version: the phase/issue/execute scheduling below is
 * written directly for two threads (see the "§2 phase" section). Per-thread
 * STATE is generated over NT so a future NT==1 (or other) variant mainly
 * needs new scheduling in that one section; everywhere else already
 * generalizes.
 */
`default_nettype none
`include "tempo_defs.vh"

module tempo_core #(
    parameter NT          = 2,
    parameter AW           = 10,
    parameter DEBUG_REGS   = 1
) (
    input  wire        clk,
    input  wire        rst,

    // memory request (issue cycle); rdata is valid in the next cycle
    output reg          mem_req,
    output reg          mem_we,
    output reg  [3:0]   mem_be,
    output reg  [AW-1:0] mem_addr,
    output reg  [31:0]  mem_wdata,
    input  wire          mem_grant,
    input  wire [31:0]   mem_rdata,

    // thread control (from host CSRs)
    input  wire [NT-1:0] run,
    input  wire [NT-1:0] step,
    input  wire [NT-1:0] treset,
    input  wire [NT-1:0] resume,
    input  wire [AW-1:0] pc_init_1,
    output wire [NT-1:0] halted,
    output wire [NT*8-1:0] haltcode,
    output wire [NT*AW-1:0] pc_dbg,
    output reg          illegal,
    input  wire          illegal_clr,

    // task additions beyond ARCH.md §3 (see NOTES-core.md)
    output wire [NT-1:0] to_q,
    input  wire [NT-1:0] pc_we,
    input  wire [AW-1:0] pc_wdata,
    input  wire          dbg_tid,
    input  wire [2:0]    dbg_ridx,
    output wire [31:0]   dbg_rdata,
    output wire [NT-1:0] commit_dbg,

    // unit request bus (execute cycle of the requesting thread)
    output reg          u_req,
    output reg          u_first,
    output reg  [5:0]   u_op,
    output reg          u_f,
    output reg          u_tid,
    output reg  [31:0]  u_a,
    output reg  [31:0]  u_b,
    output reg  [15:0]  u_imm,
    output reg  [2:0]   u_sub,
    output reg          u_rs_zero,
    input  wire          u_done,
    input  wire [31:0]   u_rd,
    input  wire          u_flag,
    input  wire          u_flag_we
`ifdef TEMPO_FORMAL
    ,
    // ---- TFI: trace interface for the formal ISA checks (formal/isa/), in
    // the style of riscv-formal's RVFI. One retirement channel: every
    // instruction that completes is reported once, one cycle after the
    // clock edge that committed it, with what it read and what it wrote.
    // Compiled only with TEMPO_FORMAL; formal/isa/equiv.ys proves the core
    // with and without this block equivalent on every production output.
    output reg           tfi_valid,
    output reg  [31:0]   tfi_order,     // retirement count, both threads
    output reg           tfi_tid,
    output reg  [31:0]   tfi_insn,
    output reg  [AW-1:0] tfi_pc_rdata,  // PC of the instruction
    output reg  [AW-1:0] tfi_pc_wdata,  // PC after it
    output reg  [2:0]    tfi_rs_addr,   // first operand register read (rd for DJNZ)
    output reg  [31:0]   tfi_rs_rdata,
    output reg  [2:0]    tfi_rt_addr,
    output reg  [31:0]   tfi_rt_rdata,
    output reg  [2:0]    tfi_rd_addr,   // 0: no register written
    output reg  [31:0]   tfi_rd_wdata,
    output reg  [AW+1:0] tfi_mem_addr,  // byte address of a load/store
    output reg  [3:0]    tfi_mem_rmask, // byte lanes read (loads)
    output reg  [3:0]    tfi_mem_wmask, // byte lanes written (stores)
    output reg  [31:0]   tfi_mem_rdata, // word returned by the SRAM (loads)
    output reg  [31:0]   tfi_mem_wdata, // word driven to the SRAM (stores)
    output reg           tfi_to_rdata,  // TO flag before / after
    output reg           tfi_to_wdata,
    output reg  [31:0]   tfi_u_rd,      // unit result sampled at completion (unit ops)
    output reg           tfi_u_flag_we,
    output reg           tfi_halt       // the instruction was HALT
`endif
);

  // ---------------------------------------------------------------------
  // §2 phase: NT==2 only. `phase` toggles every cycle; the issuing thread
  // this cycle is `phase`, the executing thread is the other one (it
  // issued last cycle, and mem_rdata now holds its registered SRAM read).
  // ---------------------------------------------------------------------
  reg phase;
  always @(posedge clk) begin
    if (rst) phase <= 1'b0;
    else     phase <= ~phase;
  end
  // Pipeline (v0.3): F -> SRAM -> IR -> X-capture -> X. Thread T's slot
  // cycle (phase == T) executes from the operand/instruction registers
  // x_ir/x_a/x_b, captured at the clock edge just before the slot (see the
  // "slot operand capture" block below), and, in the same cycle, issues T's
  // next memory request (fetch of next_pc, or the data access of a
  // load/store). The SRAM output is only ever latched into a register, so
  // neither the SRAM access time nor the register-file read/thread-select
  // mux sits in the execute path (both were on the v0.2 signoff slow-corner
  // critical path: phase -> ir_r mux -> decode -> rf read -> ALU ->
  // mem_addr). Each thread still executes at most one instruction per NT
  // cycles with the same costs.
  wire exe_t = phase;   // the slot thread: executes and issues in the same cycle
  wire nt    = ~phase;  // the thread whose slot comes next: after this edge,
                         // exe_t will equal today's nt (NT==2 only, like phase)

  // ---------------------------------------------------------------------
  // Per-thread state (ARCH.md §3 "Per-thread state").
  // ---------------------------------------------------------------------
  reg [AW-1:0] pc_r           [0:NT-1];
  reg [31:0]   ir_r           [0:NT-1];
  reg          ir_valid_r     [0:NT-1];
  reg          ir_fresh_r     [0:NT-1];   // IR holds a not-yet-attempted instruction (u_first)
  reg          fetch_pending_r[0:NT-1];   // a fetch was granted last cycle: latch IR now
  reg          data_pending_r [0:NT-1];   // a load's data access was granted last cycle: latch data now
  reg          wb_pending_r   [0:NT-1];   // load data latched, register write-back in the next slot
  reg [31:0]   wb_data_r      [0:NT-1];
  reg [2:0]    mem_rd_r       [0:NT-1];
  reg          mem_byte_r     [0:NT-1];
  reg [1:0]    mem_lo_r       [0:NT-1];
  reg          halted_r       [0:NT-1];
  reg [7:0]    haltcode_r     [0:NT-1];
  reg          to_flag_r      [0:NT-1];
  reg          step_arm_r     [0:NT-1];

  // Register file (ARCH.md §3): declared here (rather than next to the read/
  // write logic below, where it reads more naturally) because Icarus
  // Verilog requires a memory array's declaration to textually precede
  // every reference to it within the module.
  reg [31:0] rf [0:NT*8-1];

  assign halted   = {halted_r[1],   halted_r[0]};   // NT==2: thread0 in low bits
  assign haltcode = {haltcode_r[1], haltcode_r[0]};
  assign pc_dbg   = {pc_r[1],       pc_r[0]};
  assign to_q     = {to_flag_r[1],  to_flag_r[0]};

  // ---------------------------------------------------------------------
  // Slot operand capture (v0.3; see docs/spec/NOTES-core.md "v0.3 slot
  // operand capture" for the full correctness argument). At every clock
  // edge, thread nt's instruction word and both register-file read
  // operands are captured into x_ir/x_a/x_b -- one slot ahead of nt
  // becoming exe_t -- so the §3 execute logic below reads flops
  // (x_ir/x_a/x_b) instead of muxing ir_r[] by exe_t and reading the
  // register file combinationally within the slot cycle itself. This is
  // what removes the thread-select mux and the register-file read from
  // the execute path (see the "Pipeline (v0.3)" comment above).
  //
  // Invariant: thread nt's register file is never written at this same
  // edge -- the sole RF write port (below) writes rf[{exe_t,...}], and
  // exe_t == phase != nt this cycle, except for rst/treset[nt], which also
  // invalidate nt's IR (ir_valid_r[nt] <= 0) so a captured operand from
  // that edge is never consumed. nt's own most recent RF write (its
  // previous instruction, or a load's write-back) committed at an earlier
  // edge and is therefore already visible to this read. And nt's IR is
  // either already valid in ir_r[nt] (a stalled/waiting instruction,
  // unchanged since no write of nt's registers can occur before nt's next
  // slot) or is arriving from the SRAM on this exact edge
  // (fetch_pending_r[nt]), in which case mem_rdata *is* that instruction,
  // since at most one SRAM access is granted per cycle -- ir_next below
  // resolves the same way g_thread_state latches ir_r[nt], so x_ir always
  // equals what ir_r[nt] becomes. Holds for both memory models (generic
  // tempo_mem and the IHP macro): both present read data registered, one
  // cycle after the granted access.
  // ---------------------------------------------------------------------
  wire [31:0] ir_next = fetch_pending_r[nt] ? mem_rdata : ir_r[nt];
  wire [5:0]  op_n     = `IR_OP(ir_next);
  wire [2:0]  rd_n     = `IR_RD(ir_next);
  wire [2:0]  rs_n     = `IR_RS(ir_next);
  wire [2:0]  rt_n     = `IR_RT(ir_next);
  // DJNZ reads/writes its "rd" field as the loop register (rs/rt are 0,
  // unused, per ISA.md §2); every other opcode reads rs normally -- the
  // same rule the execute-path register-file read applies below.
  wire [2:0]  ra_sel_n = (op_n == `OP_DJNZ) ? rd_n : rs_n;

  reg [31:0] x_ir, x_a, x_b;
  always @(posedge clk) begin
    if (rst) begin
      x_ir <= 32'b0;
      x_a  <= 32'b0;
      x_b  <= 32'b0;
    end else begin
      // if the SRAM is returning nt's fetch this cycle, the IR is being
      // latched from mem_rdata at this same edge (g_thread_state below):
      // use the same value so x_ir equals what ir_r[nt] becomes.
      x_ir <= ir_next;
      x_a  <= (ra_sel_n == 3'b0) ? 32'b0 : rf[{nt, ra_sel_n}];
      x_b  <= (rt_n     == 3'b0) ? 32'b0 : rf[{nt, rt_n}];
    end
  end

  // ---------------------------------------------------------------------
  // §3 execute logic (combinational): decode whatever instruction word is
  // available for the executing thread (exe_t) this cycle, drive the ALU
  // and unit bus, and compute the commit values consumed by the per-thread
  // sequential block below.
  // ---------------------------------------------------------------------
  wire ir_valid_cur   = ir_valid_r[exe_t];
  wire wb_pending_cur = wb_pending_r[exe_t];
  wire active_cur     = (run[exe_t] | step_arm_r[exe_t]) && !halted_r[exe_t];
  // execute only from the IR, only while the thread is active, and not in the
  // write-back slot of a load (which has no instruction to execute)
  wire decode_active  = ir_valid_cur && active_cur && !wb_pending_cur;
  wire [31:0] instr   = x_ir;   // v0.3: captured the edge before this slot (see above), not ir_r[exe_t]

  wire [5:0]  op    = `IR_OP(instr);
  wire [2:0]  rd_f  = `IR_RD(instr);
  wire [2:0]  rs_f  = `IR_RS(instr);
  wire [2:0]  rt_f  = `IR_RT(instr);
  wire        f_bit = `IR_F(instr);
  wire [15:0] imm16 = `IR_IMM(instr);

  wire [31:0] simm32 = {{16{imm16[15]}}, imm16};
  wire [31:0] uimm32 = {16'b0, imm16};

  // ---- register file read ports (§3: two combinational read ports;
  // v0.3: consumed here as x_a/x_b, flops captured a slot ahead by the
  // "slot operand capture" block above -- ra_sel's DJNZ rule now lives
  // there as ra_sel_n) -----------------------------------------------
  wire [31:0] a_val = x_a;
  wire [31:0] b_val = x_b;

  // ---- ALU operand mux: `b` carries the already-extended immediate for
  // I-form ops (tempo_alu.v header / NOTES-core.md "ALU / core division of
  // labour"); DJNZ asks the ALU for a-1 via a synthetic OP_SUB request.
  reg [5:0]  alu_op_sel;
  reg [31:0] alu_b;
  always @(*) begin
    alu_op_sel = op;
    alu_b      = b_val;
    case (op)
      `OP_ADDI, `OP_SLTI, `OP_SLTIU, `OP_LW, `OP_SW, `OP_LB, `OP_SB:
        alu_b = simm32;
      `OP_ANDI, `OP_ORI, `OP_XORI, `OP_LUI,
      `OP_SLLI, `OP_SRLI, `OP_SRAI, `OP_RORI:
        alu_b = uimm32; // shift-immediates only need the low 5 bits of this
      `OP_DJNZ: begin
        alu_op_sel = `OP_SUB;
        alu_b      = 32'd1;
      end
      default: ; // R-form ops keep alu_b = b_val; branches/jumps/unit ops/
                 // BREV/SEXT/BFE/HALT/NOP/LW,SW,LB,SB-address-calc(above)
                 // don't need this mux at all (y unused, or default-add).
    endcase
  end

  wire [31:0] alu_y;
  wire        alu_eq, alu_lt, alu_ltu;
  tempo_alu u_alu (
      .a   (a_val),
      .b   (alu_b),
      .op  (alu_op_sel),
      .imm (imm16),
      .y   (alu_y),
      .eq  (alu_eq),
      .lt  (alu_lt),
      .ltu (alu_ltu)
  );

  // ---- branch/jump target (a plain adder, not routed through tempo_alu;
  // see NOTES-core.md "branch target adder") -----------------------------
  wire is_bbx = (op == `OP_BBS) || (op == `OP_BBC);
  wire is_j   = (op == `OP_J)   || (op == `OP_JAL);
  wire is_jr  = (op == `OP_JR)  || (op == `OP_JALR);

  wire [AW-1:0] pc_plus1 = pc_r[exe_t] + {{(AW-1){1'b0}}, 1'b1};
  wire [31:0]   off_sext = is_bbx ? {{21{imm16[15]}}, imm16[15:5]} : {{16{imm16[15]}}, imm16};
  wire [31:0]   branch_target32 = {{(32-AW){1'b0}}, pc_plus1} + off_sext;
  wire [AW-1:0] branch_target   = branch_target32[AW-1:0];
  // verilator lint_off UNUSEDSIGNAL
  // Only the low AW bits of the 32-bit add are kept: this is the PC wrap
  // (mod 2**AW), computed by widening then truncating rather than with
  // explicit modulo arithmetic (see NOTES-core.md "branch target adder").
  wire _unused_branch_target32_hi = |branch_target32[31:AW];
  // verilator lint_on UNUSEDSIGNAL
  wire [AW-1:0] jump_target     = instr[AW-1:0];
  wire [AW-1:0] reg_target      = a_val[AW-1:0];
  wire [31:0]   link_val        = {{(32-AW){1'b0}}, pc_plus1};

  reg branch_cond;
  always @(*) begin
    case (op)
      `OP_BEQ:  branch_cond = alu_eq;
      `OP_BNE:  branch_cond = !alu_eq;
      `OP_BLT:  branch_cond = alu_lt;
      `OP_BGE:  branch_cond = !alu_lt;
      `OP_BLTU: branch_cond = alu_ltu;
      `OP_BGEU: branch_cond = !alu_ltu;
      `OP_BTO:  branch_cond = f_bit ? !to_flag_r[exe_t] : to_flag_r[exe_t]; // f=0 BTO, f=1 BNTO
      `OP_BBS:  branch_cond = a_val[imm16[4:0]];
      `OP_BBC:  branch_cond = !a_val[imm16[4:0]];
      `OP_DJNZ: branch_cond = (alu_y != 32'b0); // alu_y = rd-1 (forced OP_SUB above)
      default:  branch_cond = 1'b0;
    endcase
  end
  wire is_branch_op = (op==`OP_BEQ)||(op==`OP_BNE)||(op==`OP_BLT)||(op==`OP_BGE)||
                       (op==`OP_BLTU)||(op==`OP_BGEU)||(op==`OP_BTO)||(op==`OP_BBS)||
                       (op==`OP_BBC)||(op==`OP_DJNZ);

  wire [AW-1:0] next_pc = (is_branch_op && branch_cond) ? branch_target :
                           is_j                          ? jump_target   :
                           is_jr                          ? reg_target    :
                                                             pc_plus1;

  // ---- unit bus (ARCH.md §5, v0.1.1 encoding fix): unit ops are 0x34-0x3F
  // (TIO; op is only 6 bits wide so this range needs no upper bound, see
  // NOTES-core.md "opcode field overflow") plus the three group opcodes
  // OP_SER/OP_CRC/OP_SYS (0x1D/0x1E/0x1F), whose `rt` field is a sub-opcode
  // exported as u_sub. The always-complete ops (their owning unit must
  // return u_done=1) are still routed through here uniformly. ---------
  wire is_unit_op = (op >= 6'h34) || (op == `OP_SER) || (op == `OP_CRC) || (op == `OP_SYS);

  always @(*) begin
    u_req     = decode_active && is_unit_op;
    u_first   = u_req && ir_fresh_r[exe_t];
    u_op      = op;
    u_f       = f_bit;
    u_tid     = exe_t;
    u_a       = a_val;
    u_b       = b_val;
    u_imm     = imm16;
    u_sub     = rt_f;
    u_rs_zero = (rs_f == 3'b0);
  end

  wire is_mem_op = (op==`OP_LW)||(op==`OP_SW)||(op==`OP_LB)||(op==`OP_SB);
  wire done = decode_active && (is_unit_op ? u_done : (is_mem_op ? mem_grant : 1'b1));
  // Grant-free completion of a non-memory instruction, used only by the fetch
  // decision below. Logically identical there (the fetch branch is already
  // excluded when is_mem_op), but it keeps mem_req independent of mem_grant so
  // the netlist has no mem_req -> arbiter -> mem_grant -> done -> mem_req
  // combinational cycle (Yosys/OpenSTA reported it as a logic loop; STA breaks
  // such loops by disabling an arc, which can hide a real path).
  wire done_nomem = decode_active && (is_unit_op ? u_done : 1'b1);

  // ---- memory op (LW/SW/LB/SB) address/data staging --------------------
  wire is_store  = (op==`OP_SW)||(op==`OP_SB);
  wire is_byte   = (op==`OP_LB)||(op==`OP_SB);
  wire [31:0]   eff_addr32     = alu_y; // default ALU case: a+b = rs+simm16
  wire [AW-1:0] eff_word_addr  = eff_addr32[AW+1:2];
  // verilator lint_off UNUSEDSIGNAL
  // ISA.md §1.3: "addresses are taken modulo 4096" (2**(AW+2) bytes) -- only
  // the low AW+2 bits of the computed byte address are architecturally
  // meaningful; the rest is deliberately dropped, not an oversight.
  wire _unused_eff_addr32_hi = |eff_addr32[31:AW+2];
  // verilator lint_on UNUSEDSIGNAL
  wire [3:0]    mem_be_sel     = is_byte ? (4'b0001 << eff_addr32[1:0]) : 4'hF;
  wire [31:0]   mem_wdata_sel  = is_byte ? {4{b_val[7:0]}} : b_val;
  wire          is_halt        = (op == `OP_HALT);

  // ---- rd write-back (non-load case; loads are handled in the register-
  // file section below, completing later at the data_pending cycle).
  // v0.1.1 simplification (ARCH.md §3 execute rule 5): every unit op
  // writes u_rd to rd unconditionally -- instructions without a
  // destination encode rd=r0, which the write-enable guard drops -- so no
  // per-unit-opcode list is needed here any more.
  // ----------------------------------------------------------------------
  reg rd_we_op;
  always @(*) begin
    if (is_unit_op) begin
      rd_we_op = 1'b1;
    end else begin
      case (op)
        `OP_ADD,`OP_SUB,`OP_AND,`OP_OR,`OP_XOR,`OP_SLL,`OP_SRL,`OP_SRA,
        `OP_SLT,`OP_SLTU,`OP_ROR,`OP_BREV,`OP_SEXT,`OP_BFE,
        `OP_ADDI,`OP_ANDI,`OP_ORI,`OP_XORI,`OP_SLLI,`OP_SRLI,`OP_SRAI,
        `OP_LUI,`OP_SLTI,`OP_SLTIU,`OP_RORI,
        `OP_DJNZ, `OP_JAL, `OP_JALR:
          rd_we_op = 1'b1;
        default:
          rd_we_op = 1'b0;
      endcase
    end
  end
  wire is_link = (op == `OP_JAL) || (op == `OP_JALR);
  wire [31:0] reg_wdata = is_unit_op ? u_rd : (is_link ? link_val : alu_y);

  // ---- illegal-opcode detection (sticky `illegal`, ARCH.md §3 rule 6) --
  reg is_known_core_op;
  always @(*) begin
    case (op)
      `OP_NOP,`OP_ADD,`OP_SUB,`OP_AND,`OP_OR,`OP_XOR,`OP_SLL,`OP_SRL,`OP_SRA,
      `OP_SLT,`OP_SLTU,`OP_ROR,`OP_BREV,`OP_SEXT,`OP_BFE,
      `OP_ADDI,`OP_ANDI,`OP_ORI,`OP_XORI,`OP_SLLI,`OP_SRLI,`OP_SRAI,`OP_LUI,
      `OP_SLTI,`OP_SLTIU,`OP_RORI,
      `OP_BEQ,`OP_BNE,`OP_BLT,`OP_BGE,`OP_BLTU,`OP_BGEU,`OP_J,`OP_JAL,`OP_JR,
      `OP_JALR,`OP_DJNZ,`OP_BTO,`OP_BBS,`OP_BBC,`OP_HALT,
      `OP_LW,`OP_SW,`OP_LB,`OP_SB:
        is_known_core_op = 1'b1;
      default:
        is_known_core_op = 1'b0;
    endcase
  end
  wire illegal_pulse = decode_active && !is_known_core_op && !is_unit_op;

  always @(posedge clk) begin
    if (rst) illegal <= 1'b0;
    else if (illegal_pulse) illegal <= 1'b1;          // a fresh illegal wins over a same-cycle clear
    else if (illegal_clr || (|treset)) illegal <= 1'b0;
  end

  // ---- commit_dbg (task addition, NT==2 only; see NOTES-core.md) -------
  // Pulses combinationally in the execute cycle whose clock edge commits
  // an instruction: either a load/store's data phase completing, or any
  // other instruction's single execute phase completing (done, and not a
  // memory op, whose "done" cycle is only the address-compute half).
  // loads commit in their write-back slot; everything else (incl. stores, whose
  // data access is issued in the execute cycle) at `done`
  wire commit_now = wb_pending_cur || (done && !(is_mem_op && !is_store));
  assign commit_dbg[0] = commit_now && (exe_t == 1'b0);
  assign commit_dbg[1] = commit_now && (exe_t == 1'b1);

  // ---------------------------------------------------------------------
  // Register file (ARCH.md §3): 7x32 flops per thread (r0 hardwired 0 via
  // the read muxes above/below and a write-enable guard), NT*8 entries
  // indexed {tid, regnum} (NT==2 => tid is 1 bit; `rf` itself is declared
  // near the top of the module, see the comment there). One write port,
  // shared by the ordinary rd write-back above and load completion below
  // (they are mutually exclusive per cycle: data_pending_cur gates §3
  // execute rule 1 vs rule 2-5, so `done` is never simultaneously true
  // for the same thread). No forwarding needed: a thread's next read is
  // >= NT-1 cycles after its write.
  // ---------------------------------------------------------------------

  wire [31:0] wb_word = wb_data_r[exe_t];
  wire [7:0] byte_lane_sel = (mem_lo_r[exe_t]==2'b00) ? wb_word[7:0]   :
                              (mem_lo_r[exe_t]==2'b01) ? wb_word[15:8]  :
                              (mem_lo_r[exe_t]==2'b10) ? wb_word[23:16] :
                                                          wb_word[31:24];
  wire [31:0] load_result = mem_byte_r[exe_t] ? {24'b0, byte_lane_sel} : wb_word;

  wire        rf_we_load = wb_pending_cur;
  wire        rf_we_done = done && rd_we_op && !is_mem_op;
  wire [2:0]  rf_waddr   = wb_pending_cur ? mem_rd_r[exe_t] : rd_f;
  wire [31:0] rf_wdata   = wb_pending_cur ? load_result     : reg_wdata;
  wire        rf_we      = (rf_we_load || rf_we_done) && (rf_waddr != 3'b0);

  integer ri;
  always @(posedge clk) begin
    if (rst) begin
      for (ri = 0; ri < NT*8; ri = ri + 1) rf[ri] <= 32'b0;
    end else begin
      if (rf_we) rf[{exe_t, rf_waddr}] <= rf_wdata;
      // treset clears its thread's registers last, so it wins over a
      // same-cycle write to the same address (see NOTES-core.md).
      if (treset[0]) for (ri = 0; ri < 8;      ri = ri + 1) rf[ri] <= 32'b0;
      if (NT > 1 && treset[1]) for (ri = 8; ri < 16; ri = ri + 1) rf[ri] <= 32'b0;
    end
  end

  // ---------------------------------------------------------------------
  // Memory request of the slot thread (combinational, ARCH.md §3 v0.2):
  //   * a load/store being executed issues its data access now;
  //   * otherwise, when the thread is active and has no valid IR (or is
  //     completing the instruction in its IR), it fetches next_pc;
  //   * a stalled instruction issues nothing (the slot is free for the host).
  // ---------------------------------------------------------------------
  wire want_fetch = active_cur && !wb_pending_cur && (!ir_valid_cur || (done_nomem && !is_halt)) &&
                    !(decode_active && is_mem_op);
  wire want_fetch_wb = active_cur && wb_pending_cur;   // write-back slot: fetch the next instruction
  wire [AW-1:0] fetch_addr = (ir_valid_cur && done_nomem) ? next_pc : pc_r[exe_t];
  always @(*) begin
    mem_req   = 1'b0;
    mem_we    = 1'b0;
    mem_be    = 4'hF;
    mem_addr  = fetch_addr;
    mem_wdata = 32'b0;
    if (decode_active && is_mem_op) begin
      mem_req   = 1'b1;
      mem_we    = is_store;
      mem_be    = mem_be_sel;
      mem_addr  = eff_word_addr;
      mem_wdata = mem_wdata_sel;
    end else if (want_fetch || want_fetch_wb) begin
      mem_req  = 1'b1;
    end
  end
  wire fetch_issued = mem_req && !(decode_active && is_mem_op);

  // ---- host debug read port (task addition) -----------------------------
  generate
    if (DEBUG_REGS) begin : g_dbg_regs
      assign dbg_rdata = (dbg_ridx == 3'b0) ? 32'b0 : rf[{dbg_tid, dbg_ridx}];
    end else begin : g_dbg_regs_off
      assign dbg_rdata = 32'b0;
    end
  endgenerate

  // ---------------------------------------------------------------------
  // Per-thread state (sequential). One always block per thread (generated
  // over NT) covers everything that mutates that thread's state: host
  // pulses (pc_we/resume/step/treset), the issue-cycle consequence of a
  // grant, and the execute-cycle commit. iss_t/exe_t never equal the same
  // value for a given thread in a given cycle (NT==2), so the issue- and
  // execute-cycle sections below never race on the same field.
  // ---------------------------------------------------------------------
  genvar gt;
  generate
    for (gt = 0; gt < NT; gt = gt + 1) begin : g_thread_state
      always @(posedge clk) begin
        if (rst || treset[gt]) begin
          pc_r[gt]            <= (gt == 0) ? {AW{1'b0}} : pc_init_1;
          ir_r[gt]            <= 32'b0;
          ir_valid_r[gt]      <= 1'b0;
          ir_fresh_r[gt]      <= 1'b0;
          fetch_pending_r[gt] <= 1'b0;
          data_pending_r[gt]  <= 1'b0;
          wb_pending_r[gt]    <= 1'b0;
          wb_data_r[gt]       <= 32'b0;
          mem_rd_r[gt]        <= 3'b0;
          mem_byte_r[gt]      <= 1'b0;
          mem_lo_r[gt]        <= 2'b0;
          halted_r[gt]        <= 1'b0;
          haltcode_r[gt]      <= 8'b0;
          to_flag_r[gt]       <= 1'b0;
          step_arm_r[gt]      <= 1'b0;
        end else begin
          // ---- returns from the SRAM (any cycle): latch, never decode ----
          if (fetch_pending_r[gt]) begin
            fetch_pending_r[gt] <= 1'b0;
            ir_r[gt]            <= mem_rdata;
            ir_valid_r[gt]      <= 1'b1;
            ir_fresh_r[gt]      <= 1'b1;
          end
          if (data_pending_r[gt]) begin
            data_pending_r[gt] <= 1'b0;
            wb_data_r[gt]      <= mem_rdata;
            wb_pending_r[gt]   <= 1'b1;
          end

          // ---- host resume / step pulses -------------------------------
          if (resume[gt]) halted_r[gt] <= 1'b0;
          if (step[gt])   step_arm_r[gt] <= 1'b1;

          // ---- host PC write: only while stopped; discards a prefetched IR
          if (pc_we[gt] && !run[gt] && !data_pending_r[gt] && !wb_pending_r[gt]) begin
            pc_r[gt]            <= pc_wdata;
            ir_valid_r[gt]      <= 1'b0;
            ir_fresh_r[gt]      <= 1'b0;
            fetch_pending_r[gt] <= 1'b0;
          end

          // ---- this thread's slot: execute from IR and issue the next request
          if (exe_t == gt) begin
            if (wb_pending_r[gt]) begin
              wb_pending_r[gt] <= 1'b0;           // register write-back done above
              if (fetch_issued && mem_grant) fetch_pending_r[gt] <= 1'b1;
            end else if (decode_active) begin
              if (done) begin
                ir_valid_r[gt] <= 1'b0;
                ir_fresh_r[gt] <= 1'b0;
                pc_r[gt]       <= next_pc;
                if (step_arm_r[gt] && !step[gt]) step_arm_r[gt] <= 1'b0;
                if (is_mem_op) begin              // data access granted this cycle
                  if (!is_store) begin
                    data_pending_r[gt] <= 1'b1;
                    mem_rd_r[gt]       <= rd_f;
                    mem_byte_r[gt]     <= is_byte;
                    mem_lo_r[gt]       <= eff_addr32[1:0];
                  end
                end else if (fetch_issued && mem_grant) begin
                  fetch_pending_r[gt] <= 1'b1;
                end
                if (is_halt) begin
                  halted_r[gt]   <= 1'b1;
                  haltcode_r[gt] <= imm16[7:0];
                end
                if (is_unit_op && u_flag_we) to_flag_r[gt] <= u_flag;
              end else begin
                ir_fresh_r[gt] <= 1'b0;           // stalled: re-attempt next slot
              end
            end else if (fetch_issued && mem_grant) begin
              fetch_pending_r[gt] <= 1'b1;        // idle thread: plain fetch of pc
            end
          end
        end
      end
    end
  endgenerate

`ifdef TEMPO_FORMAL
  // ---------------------------------------------------------------------
  // TFI trace (formal builds only; see the port comment). Observation only:
  // nothing below feeds back into the logic above. A load retires in its
  // write-back slot, two slots after its execute slot, so what the execute
  // slot saw is remembered per thread until then.
  // ---------------------------------------------------------------------
  reg [31:0]   tfi_ld_insn_r [0:NT-1];
  reg [AW-1:0] tfi_ld_pc_r   [0:NT-1];
  reg [2:0]    tfi_ld_rs_r   [0:NT-1];
  reg [31:0]   tfi_ld_a_r    [0:NT-1];
  reg [2:0]    tfi_ld_rt_r   [0:NT-1];
  reg [31:0]   tfi_ld_b_r    [0:NT-1];
  reg [AW+1:0] tfi_ld_addr_r [0:NT-1];
  reg [3:0]    tfi_ld_be_r   [0:NT-1];
  reg          tfi_ld_to_r   [0:NT-1];
  wire [2:0]   tfi_ra_sel = (op == `OP_DJNZ) ? rd_f : rs_f;   // what x_a holds (ra_sel_n a slot ago)
  wire         tfi_commit  = commit_now && !treset[exe_t];

  always @(posedge clk) begin
    if (done && is_mem_op && !is_store) begin
      tfi_ld_insn_r[exe_t] <= instr;
      tfi_ld_pc_r[exe_t]   <= pc_r[exe_t];
      tfi_ld_rs_r[exe_t]   <= tfi_ra_sel;
      tfi_ld_a_r[exe_t]    <= a_val;
      tfi_ld_rt_r[exe_t]   <= rt_f;
      tfi_ld_b_r[exe_t]    <= b_val;
      tfi_ld_addr_r[exe_t] <= eff_addr32[AW+1:0];
      tfi_ld_be_r[exe_t]   <= mem_be_sel;
      tfi_ld_to_r[exe_t]   <= to_flag_r[exe_t];
    end
  end

  always @(posedge clk) begin
    if (rst) begin
      tfi_valid <= 1'b0;
      tfi_order <= 32'b0;
    end else begin
      tfi_valid <= tfi_commit;
      if (tfi_commit) begin
        tfi_order <= tfi_order + 32'd1;
        tfi_tid   <= exe_t;
        if (wb_pending_cur) begin                     // a load retiring
          tfi_insn      <= tfi_ld_insn_r[exe_t];
          tfi_pc_rdata  <= tfi_ld_pc_r[exe_t];
          tfi_pc_wdata  <= pc_r[exe_t];               // advanced at its execute slot
          tfi_rs_addr   <= tfi_ld_rs_r[exe_t];
          tfi_rs_rdata  <= tfi_ld_a_r[exe_t];
          tfi_rt_addr   <= tfi_ld_rt_r[exe_t];
          tfi_rt_rdata  <= tfi_ld_b_r[exe_t];
          tfi_rd_addr   <= rf_we ? rf_waddr : 3'b0;
          tfi_rd_wdata  <= rf_we ? rf_wdata : 32'b0;
          tfi_mem_addr  <= tfi_ld_addr_r[exe_t];
          tfi_mem_rmask <= tfi_ld_be_r[exe_t];
          tfi_mem_wmask <= 4'b0;
          tfi_mem_rdata <= wb_word;
          tfi_mem_wdata <= 32'b0;
          tfi_to_rdata  <= tfi_ld_to_r[exe_t];
          tfi_to_wdata  <= to_flag_r[exe_t];
          tfi_u_rd      <= 32'b0;
          tfi_u_flag_we <= 1'b0;
          tfi_halt      <= 1'b0;
        end else begin                                // everything else retires at `done`
          tfi_insn      <= instr;
          tfi_pc_rdata  <= pc_r[exe_t];
          tfi_pc_wdata  <= next_pc;
          tfi_rs_addr   <= tfi_ra_sel;
          tfi_rs_rdata  <= a_val;
          tfi_rt_addr   <= rt_f;
          tfi_rt_rdata  <= b_val;
          tfi_rd_addr   <= rf_we ? rf_waddr : 3'b0;
          tfi_rd_wdata  <= rf_we ? rf_wdata : 32'b0;
          tfi_mem_addr  <= eff_addr32[AW+1:0];
          tfi_mem_rmask <= 4'b0;
          tfi_mem_wmask <= (is_mem_op && is_store) ? mem_be_sel : 4'b0;
          tfi_mem_rdata <= 32'b0;
          tfi_mem_wdata <= (is_mem_op && is_store) ? mem_wdata_sel : 32'b0;
          tfi_to_rdata  <= to_flag_r[exe_t];
          tfi_to_wdata  <= (is_unit_op && u_flag_we) ? u_flag : to_flag_r[exe_t];
          tfi_u_rd      <= u_rd;
          tfi_u_flag_we <= is_unit_op && u_flag_we;
          tfi_halt      <= is_halt;
        end
      end
    end
  end
`endif

endmodule
