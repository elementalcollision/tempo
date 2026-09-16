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

  tempo_core #(.NT(2), .AW(AW), .DEBUG_REGS(0)) dut (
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
    .tfi_u_rd(tfi_u_rd), .tfi_u_flag_we(tfi_u_flag_we), .tfi_halt(tfi_halt));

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
endmodule
