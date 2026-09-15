/*
 * tempo_alu — combinational ALU for TEMPO. See docs/spec/ARCH.md section 3
 * and docs/spec/NOTES-core.md ("ALU / core division of labour", "ALU
 * shifter sharing") for the design rationale summarized here.
 *
 * `op` is the raw 6-bit instruction opcode (tempo_defs.vh `OP_*`). Both the
 * R-form and I-form encodings of an operation (e.g. OP_ADD / OP_ADDI) select
 * the same behaviour here; tempo_core presents `b` as either the rt
 * register value (R-form) or the immediate already sign/zero-extended per
 * ISA.md section 2 (I-form), and picks `a` appropriately (e.g. rd's current
 * value for DJNZ, which the core requests via OP_SUB with b=32'd1).
 *
 * `imm` is always the raw imm16 instruction field (not extended); only
 * SEXT (bit position) and BFE (shift amount + width) need it in that form.
 *
 * eq/lt/ltu are unconditional combinational comparisons of a/b, independent
 * of `op`, so the core can reuse this one ALU instance for branch compares
 * (a=rs, b=rt) while any op value is parked on the `op` input.
 *
 * Opcodes not listed in the case (branches, jumps, unit ops, LW/SW/LB/SB)
 * fall to the default arm, which computes a+b; the core relies on this for
 * memory effective-address computation (rs + simm16) and simply leaves `y`
 * unused when it does not apply (branches/jumps/unit ops).
 */
`default_nettype none
`include "tempo_defs.vh"

module tempo_alu (
    input  wire [31:0] a,
    input  wire [31:0] b,
    input  wire [5:0]  op,
    input  wire [15:0] imm,
    output reg  [31:0] y,
    output wire        eq,
    output wire        lt,
    output wire        ltu
);

  assign eq  = (a == b);
  assign lt  = ($signed(a) < $signed(b));
  assign ltu = (a < b);

  // verilator lint_off UNUSED
  // BFE/SEXT only consume imm[9:0] (shift amount + width / bit position);
  // imm[15:10] is architecturally don't-care for every opcode this ALU
  // implements (the I-form ALU ops take their extended immediate via `b`,
  // prepared by tempo_core, not via `imm`).
  wire _unused_imm_hi = |imm[15:10];
  // verilator lint_on UNUSED

  // ---------------------------------------------------------------------
  // Shared funnel-shift primitive: ({hi,lo} >> amt)[31:0]. SRL/SRA/ROR use
  // it directly; SLL uses it on bit-reversed operands (left-shift(a,n) ==
  // brev(right-shift(brev(a),n))); BFE's field extract and BFE/SEXT's
  // low-N-bits masks are also built from it (shifting an all-ones word).
  // This is the "ONE funnel shifter" shared by SLL/SRL/SRA/ROR/BFE.
  // ---------------------------------------------------------------------
  function [31:0] rshift64;
    input [31:0] hi;
    input [31:0] lo;
    input [4:0]  amt;
    reg   [63:0] wide;
    reg   [63:0] shifted;
    begin
      wide      = {hi, lo};
      shifted   = wide >> amt;
      rshift64  = shifted[31:0];
    end
  endfunction

  function [31:0] brev32;
    input [31:0] x;
    integer i;
    begin
      for (i = 0; i < 32; i = i + 1)
        brev32[i] = x[31-i];
    end
  endfunction

  // Low `width` bits set (width in 1..32), via the same funnel: shift an
  // all-ones word right by (32-width).
  function [31:0] lowmask;
    input [5:0] width;
    begin
      lowmask = rshift64(32'h0000_0000, 32'hFFFF_FFFF, (6'd32 - width));
    end
  endfunction

  wire [4:0] shamt     = b[4:0];   // R-form: rt[4:0]; I-form: core zero-extends imm5 into b
  wire [4:0] bfe_shamt = imm[4:0]; // BFE shift amount
  wire [5:0] bfe_width = {1'b0, imm[9:5]} + 6'd1; // BFE field width, 1..32
  wire [4:0] sext_bit  = imm[4:0]; // SEXT bit position

  wire [31:0] sll_res = brev32(rshift64(32'h0, brev32(a), shamt));
  wire [31:0] srl_res = rshift64(32'h0, a, shamt);
  wire [31:0] sra_res = rshift64({32{a[31]}}, a, shamt);
  wire [31:0] ror_res = rshift64(a, a, shamt);
  wire [31:0] bfe_res = rshift64(32'h0, a, bfe_shamt) & lowmask(bfe_width);

  wire [31:0] sext_mask = lowmask({1'b0, sext_bit} + 6'd1); // keep low (bit+1) bits
  wire [31:0] sext_res  = a[sext_bit] ? (a | ~sext_mask) : (a & sext_mask);

  always @(*) begin
    case (op)
      `OP_ADD,  `OP_ADDI:  y = a + b;
      `OP_SUB:             y = a - b;
      `OP_AND,  `OP_ANDI:  y = a & b;
      `OP_OR,   `OP_ORI:   y = a | b;
      `OP_XOR,  `OP_XORI:  y = a ^ b;
      `OP_SLL,  `OP_SLLI:  y = sll_res;
      `OP_SRL,  `OP_SRLI:  y = srl_res;
      `OP_SRA,  `OP_SRAI:  y = sra_res;
      `OP_SLT,  `OP_SLTI:  y = {31'b0, lt};
      `OP_SLTU, `OP_SLTIU: y = {31'b0, ltu};
      `OP_ROR,  `OP_RORI:  y = ror_res;
      `OP_BREV:            y = brev32(a);
      `OP_SEXT:            y = sext_res;
      `OP_BFE:             y = bfe_res;
      `OP_LUI:             y = b << 16; // core presents b = zero-extended imm16
      default:             y = a + b;   // LW/SW/LB/SB address calc; branches/jumps/unit ops leave y unused
    endcase
  end

endmodule
