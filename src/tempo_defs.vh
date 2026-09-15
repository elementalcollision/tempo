// TEMPO shared constants — generated from docs/spec/ISA.md v0.1. Keep in sync.
// Include with `include "tempo_defs.vh"` (COMPILE_ARGS has -I src).
`ifndef TEMPO_DEFS_VH
`define TEMPO_DEFS_VH

// ---- opcodes (instruction bits [31:26]) ----
`define OP_NOP     6'h00
`define OP_ADD     6'h01
`define OP_SUB     6'h02
`define OP_AND     6'h03
`define OP_OR      6'h04
`define OP_XOR     6'h05
`define OP_SLL     6'h06
`define OP_SRL     6'h07
`define OP_SRA     6'h08
`define OP_SLT     6'h09
`define OP_SLTU    6'h0A
`define OP_ROR     6'h0B
`define OP_BREV    6'h0C
`define OP_SEXT    6'h0D
`define OP_BFE     6'h0E
`define OP_ADDI    6'h10
`define OP_ANDI    6'h11
`define OP_ORI     6'h12
`define OP_XORI    6'h13
`define OP_SLLI    6'h14
`define OP_SRLI    6'h15
`define OP_SRAI    6'h16
`define OP_LUI     6'h17
`define OP_SLTI    6'h18
`define OP_SLTIU   6'h19
`define OP_RORI    6'h1A
`define OP_BEQ     6'h20
`define OP_BNE     6'h21
`define OP_BLT     6'h22
`define OP_BGE     6'h23
`define OP_BLTU    6'h24
`define OP_BGEU    6'h25
`define OP_J       6'h26
`define OP_JAL     6'h27
`define OP_JR      6'h28
`define OP_JALR    6'h29
`define OP_DJNZ    6'h2A
`define OP_BTO     6'h2B   // f=0 BTO, f=1 BNTO
`define OP_BBS     6'h2C
`define OP_BBC     6'h2D
`define OP_HALT    6'h2E
`define OP_LW      6'h30
`define OP_SW      6'h31
`define OP_LB      6'h32
`define OP_SB      6'h33
`define OP_INP     6'h34
`define OP_INT     6'h35
`define OP_OUTP    6'h36
`define OP_OUTT    6'h37
`define OP_SETP    6'h38   // f=1 SETPT
`define OP_CLRP    6'h39   // f=1 CLRPT
`define OP_PINCFG  6'h3A
`define OP_RDTIME  6'h3B
`define OP_WAITT   6'h3C
`define OP_WATCH   6'h3D
`define OP_WAITE   6'h3E
`define OP_WAITP   6'h3F
// Group opcodes (v0.1.1): the rt field [19:17] is the sub-opcode, exported as u_sub.
`define OP_SER     6'h1D   // f = unit index
`define OP_CRC     6'h1E
`define OP_SYS     6'h1F   // f = NB / C variant
// SER sub-opcodes
`define SUB_SCFG   3'd0
`define SUB_SPER   3'd1
`define SUB_SSTART 3'd2
`define SUB_SOUT   3'd3
`define SUB_SIN    3'd4
`define SUB_SSTAT  3'd5
`define SUB_SSTOP  3'd6
// CRC sub-opcodes
`define SUB_CRCCFG  3'd0
`define SUB_CRCINIT 3'd1
`define SUB_CRCPOLY 3'd2
`define SUB_CRCFEED 3'd3
`define SUB_CRCRD   3'd4
// SYS sub-opcodes
`define SUB_PUSH    3'd0   // f=1 PUSHNB
`define SUB_POP     3'd1   // f=1 POPNB
`define SUB_SIGSET  3'd2
`define SUB_SIGCLR  3'd3
`define SUB_WAITSIG 3'd4   // f=1 WAITSIGC
`define SUB_IRQ     3'd5
`define SUB_RDSTAT  3'd6   // f=1 RDSTATC

// ---- instruction field extraction ----
`define IR_OP(ir)  ir[31:26]
`define IR_RD(ir)  ir[25:23]
`define IR_RS(ir)  ir[22:20]
`define IR_RT(ir)  ir[19:17]
`define IR_F(ir)   ir[16]
`define IR_SUB(ir) ir[19:17]   // same bits as rt: sub-opcode for OP_SER/OP_CRC/OP_SYS
`define IR_IMM(ir) ir[15:0]

// ---- host SPI commands ----
`define HCMD_NOP       8'h00
`define HCMD_WRITE_MEM 8'h01
`define HCMD_READ_MEM  8'h02
`define HCMD_WRITE_CSR 8'h03
`define HCMD_READ_CSR  8'h04
`define HCMD_PUSH      8'h05
`define HCMD_POP       8'h06
`define HCMD_STATUS    8'h07
`define HCMD_ID        8'h08

// ---- CSR indices ----
`define CSR_ID        8'h00
`define CSR_VERSION   8'h01
`define CSR_CTRL      8'h02
`define CSR_STATUS    8'h03
`define CSR_PC0       8'h04
`define CSR_PC1       8'h05
`define CSR_HALTCODE  8'h06
`define CSR_TIME      8'h07
`define CSR_PINS      8'h08
`define CSR_POUT      8'h09
`define CSR_PINCFG    8'h0A
`define CSR_FLAGS     8'h0B
`define CSR_IRQ_MASK  8'h0C
`define CSR_SIGNALS   8'h0D
`define CSR_SCRATCH   8'h0E
`define CSR_H2C_FREE  8'h0F
`define CSR_T0_R0     8'h10
`define CSR_T1_R0     8'h18

`define TEMPO_ID_WORD 32'h504D4554   // "TEMP" little-endian
`define TEMPO_VERSION 32'h00000001   // major 0, minor 1

`endif
