// tempo_isa_spec — the ISA.md v0.1 semantics of one retired instruction,
// written from the specification text (not from the RTL) for the formal ISA
// checks in isa_props.v. Combinational: given the instruction word, its PC,
// the operand values it read, the TO flag, the memory word a load returned
// and the unit result a unit op completed with, produce what the ISA says the
// instruction must have done. Compare with the core's TFI trace.
`default_nettype none
`include "tempo_defs.vh"

module tempo_isa_spec #(
    parameter AW = 10
) (
    input  wire [31:0]   insn,
    input  wire [AW-1:0] pc,
    input  wire [31:0]   rs,          // value of the first operand register (rd for DJNZ)
    input  wire [31:0]   rt,
    input  wire          to_flag,
    input  wire [31:0]   mem_rdata,   // loads: the word the SRAM returned
    input  wire [31:0]   u_rd,        // unit ops: the unit's result
    output reg           spec_known,  // a defined opcode (core or unit)
    output reg           spec_unit,   // handled by a unit (result = u_rd, TO may change)
    output reg  [2:0]    spec_rs_addr,
    output reg  [2:0]    spec_rt_addr,
    output reg  [2:0]    spec_rd_addr, // 0: no register write
    output reg  [31:0]   spec_rd_wdata,
    output reg  [AW-1:0] spec_pc_wdata,
    output reg  [AW+1:0] spec_mem_addr,
    output reg  [3:0]    spec_mem_rmask,
    output reg  [3:0]    spec_mem_wmask,
    output reg  [31:0]   spec_mem_wdata,
    output reg           spec_halt,
    output reg  [7:0]    spec_haltcode
);
  // ---- ISA.md section 2: encoding ----
  wire [5:0]  op   = insn[31:26];
  wire [2:0]  rd_f = insn[25:23];
  wire [2:0]  rs_f = insn[22:20];
  wire [2:0]  rt_f = insn[19:17];
  wire        f    = insn[16];
  wire [15:0] imm  = insn[15:0];
  wire [31:0] simm = {{16{imm[15]}}, imm};
  wire [31:0] uimm = {16'b0, imm};
  wire [AW-1:0] pc1 = pc + {{(AW-1){1'b0}}, 1'b1};
  // branch offsets: words relative to PC+1; BBS/BBC carry an 11-bit offset in imm[15:5]
  wire [31:0] off16 = simm;
  wire [31:0] off11 = {{21{imm[15]}}, imm[15:5]};
  wire [AW-1:0] tgt16 = pc1 + off16[AW-1:0];     // modulo 2**AW
  wire [AW-1:0] tgt11 = pc1 + off11[AW-1:0];
  wire [AW-1:0] tgt_j = insn[AW-1:0];            // absolute word address (low bits of uimm16)
  wire [AW-1:0] tgt_r = rs[AW-1:0];
  wire [31:0]   link  = {{(32-AW){1'b0}}, pc1};

  // ---- ISA.md section 4.1: arithmetic and logic ----
  wire [4:0] sh  = rt[4:0];                       // R-form shift amount: rt[4:0]
  wire [4:0] shi = imm[4:0];                      // I-form: imm5
  function [31:0] brev32;
    input [31:0] x;
    integer i;
    begin
      for (i = 0; i < 32; i = i + 1) brev32[i] = x[31-i];
    end
  endfunction
  function [31:0] ror32;
    input [31:0] x;
    input [4:0]  n;
    begin
      ror32 = (x >> n) | (x << (6'd32 - {1'b0, n}));   // n == 0: x << 32 == 0 in a 32-bit context
    end
  endfunction
  function [31:0] lowbits;                        // ones in bits [n:0]
    input [4:0] n;
    begin
      lowbits = 32'hFFFF_FFFF >> (5'd31 - n);
    end
  endfunction
  wire [4:0]  sext_b   = imm[4:0];
  wire [31:0] sext_res = rs[sext_b] ? (rs | ~lowbits(sext_b)) : (rs & lowbits(sext_b));
  wire [31:0] bfe_res  = (rs >> imm[4:0]) & lowbits(imm[9:5]);
  wire        lt_s     = $signed(rs) < $signed(rt);
  wire        lt_u     = rs < rt;
  wire        lti_s    = $signed(rs) < $signed(simm);
  wire        lti_u    = rs < simm;               // unsigned compare with the sign-extended immediate

  // ---- ISA.md section 1.3 / 4.3: memory ----
  wire [31:0]   ea    = rs + simm;
  wire [AW+1:0] ea_lo = ea[AW+1:0];               // addresses modulo 4096
  wire [1:0]    lane  = ea[1:0];
  wire [7:0]    ld_byte = (lane == 2'd0) ? mem_rdata[7:0]   :
                          (lane == 2'd1) ? mem_rdata[15:8]  :
                          (lane == 2'd2) ? mem_rdata[23:16] : mem_rdata[31:24];

  wire is_unit = (op >= 6'h34) || (op == `OP_SER) || (op == `OP_CRC) || (op == `OP_SYS);

  always @(*) begin
    spec_known     = 1'b1;
    spec_unit      = 1'b0;
    spec_rs_addr   = rs_f;
    spec_rt_addr   = rt_f;
    spec_rd_addr   = 3'b0;
    spec_rd_wdata  = 32'b0;
    spec_pc_wdata  = pc1;
    spec_mem_addr  = ea_lo;
    spec_mem_rmask = 4'b0;
    spec_mem_wmask = 4'b0;
    spec_mem_wdata = 32'b0;
    spec_halt      = 1'b0;
    spec_haltcode  = imm[7:0];
    case (op)
      `OP_NOP:   ;
      `OP_ADD:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs + rt; end
      `OP_SUB:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs - rt; end
      `OP_AND:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs & rt; end
      `OP_OR:    begin spec_rd_addr = rd_f; spec_rd_wdata = rs | rt; end
      `OP_XOR:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs ^ rt; end
      `OP_SLL:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs << sh; end
      `OP_SRL:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs >> sh; end
      `OP_SRA:   begin spec_rd_addr = rd_f; spec_rd_wdata = $signed(rs) >>> sh; end
      `OP_SLT:   begin spec_rd_addr = rd_f; spec_rd_wdata = {31'b0, lt_s}; end
      `OP_SLTU:  begin spec_rd_addr = rd_f; spec_rd_wdata = {31'b0, lt_u}; end
      `OP_ROR:   begin spec_rd_addr = rd_f; spec_rd_wdata = ror32(rs, sh); end
      `OP_BREV:  begin spec_rd_addr = rd_f; spec_rd_wdata = brev32(rs); end
      `OP_SEXT:  begin spec_rd_addr = rd_f; spec_rd_wdata = sext_res; end
      `OP_BFE:   begin spec_rd_addr = rd_f; spec_rd_wdata = bfe_res; end
      `OP_ADDI:  begin spec_rd_addr = rd_f; spec_rd_wdata = rs + simm; end
      `OP_ANDI:  begin spec_rd_addr = rd_f; spec_rd_wdata = rs & uimm; end
      `OP_ORI:   begin spec_rd_addr = rd_f; spec_rd_wdata = rs | uimm; end
      `OP_XORI:  begin spec_rd_addr = rd_f; spec_rd_wdata = rs ^ uimm; end
      `OP_SLLI:  begin spec_rd_addr = rd_f; spec_rd_wdata = rs << shi; end
      `OP_SRLI:  begin spec_rd_addr = rd_f; spec_rd_wdata = rs >> shi; end
      `OP_SRAI:  begin spec_rd_addr = rd_f; spec_rd_wdata = $signed(rs) >>> shi; end
      `OP_LUI:   begin spec_rd_addr = rd_f; spec_rd_wdata = {imm, 16'b0}; end
      `OP_SLTI:  begin spec_rd_addr = rd_f; spec_rd_wdata = {31'b0, lti_s}; end
      `OP_SLTIU: begin spec_rd_addr = rd_f; spec_rd_wdata = {31'b0, lti_u}; end
      `OP_RORI:  begin spec_rd_addr = rd_f; spec_rd_wdata = ror32(rs, shi); end
      // ---- section 4.2: control flow (no delay slot, branches resolve in the slot) ----
      `OP_BEQ:   if (rs == rt)  spec_pc_wdata = tgt16;
      `OP_BNE:   if (rs != rt)  spec_pc_wdata = tgt16;
      `OP_BLT:   if (lt_s)      spec_pc_wdata = tgt16;
      `OP_BGE:   if (!lt_s)     spec_pc_wdata = tgt16;
      `OP_BLTU:  if (lt_u)      spec_pc_wdata = tgt16;
      `OP_BGEU:  if (!lt_u)     spec_pc_wdata = tgt16;
      `OP_J:     spec_pc_wdata = tgt_j;
      `OP_JAL:   begin spec_rd_addr = rd_f; spec_rd_wdata = link; spec_pc_wdata = tgt_j; end
      `OP_JR:    spec_pc_wdata = tgt_r;
      `OP_JALR:  begin spec_rd_addr = rd_f; spec_rd_wdata = link; spec_pc_wdata = tgt_r; end
      `OP_DJNZ:  begin                        // rd = rd - 1; branch if the result is not 0
        spec_rs_addr  = rd_f;                 // the loop register is read through the rd field
        spec_rd_addr  = rd_f;
        spec_rd_wdata = rs - 32'd1;
        if ((rs - 32'd1) != 32'b0) spec_pc_wdata = tgt16;
      end
      `OP_BTO:   if (f ? !to_flag : to_flag) spec_pc_wdata = tgt16;   // f=1: BNTO
      `OP_BBS:   if (rs[imm[4:0]])  spec_pc_wdata = tgt11;
      `OP_BBC:   if (!rs[imm[4:0]]) spec_pc_wdata = tgt11;
      `OP_HALT:  spec_halt = 1'b1;           // PC still advances past HALT (host `run` restarts after it)
      // ---- section 4.3: memory (byte-addressed, little-endian, LW/SW ignore A[1:0]) ----
      `OP_LW:    begin spec_rd_addr = rd_f; spec_rd_wdata = mem_rdata; spec_mem_rmask = 4'hF; end
      `OP_LB:    begin spec_rd_addr = rd_f; spec_rd_wdata = {24'b0, ld_byte}; spec_mem_rmask = 4'b0001 << lane; end
      `OP_SW:    begin spec_mem_wmask = 4'hF; spec_mem_wdata = rt; end
      `OP_SB:    begin spec_mem_wmask = 4'b0001 << lane; spec_mem_wdata = {4{rt[7:0]}}; end
      default: begin
        if (is_unit) begin                    // section 3: every unit op writes u_rd to rd (r0 dropped)
          spec_unit     = 1'b1;
          spec_rd_addr  = rd_f;
          spec_rd_wdata = u_rd;
        end else begin
          spec_known = 1'b0;                  // undefined opcode: executes as NOP, sets `illegal`
        end
      end
    endcase
    if (spec_rd_addr == 3'b0) spec_rd_wdata = 32'b0;   // writes to r0 are dropped
  end
endmodule
