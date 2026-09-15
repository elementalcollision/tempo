"""enc_min: a small local TEMPO instruction encoder, independent of tools/
(docs/spec/ISA.md is the sole source of truth; mirrors src/tempo_defs.vh's
opcode constants). Just enough mnemonics to build the system-test programs
in test_system.py -- not a general assembler (no labels/symbols): callers
compute branch/DJNZ offsets by hand (documented at each call site).

Encoding (ISA.md section 2, frozen v0.1 + the v0.1.1 group-opcode fix):

     31      26 25    23 22    20 19    17 16 15                          0
     |  op(6)  |  rd(3) |  rs(3) |  rt(3) |f |            imm16           |

Opcodes 0x00-0x3F only (6-bit field). The serializer, CRC and system
operations share three group opcodes, with the otherwise-unused `rt`
field as a sub-opcode (written op.sub in ISA.md section 3):

    0x1D = SER (f selects the unit, 0 or 1)
    0x1E = CRC
    0x1F = SYS (f selects the non-blocking/clearing variant)
"""

from __future__ import annotations

__all__ = [
    "instr", "words",
    "nop", "add", "sub", "AND", "OR", "XOR", "sll", "srl", "sra", "slt", "sltu",
    "ror", "brev", "sext", "bfe", "mov",
    "addi", "andi", "ori", "xori", "slli", "srli", "srai", "lui", "slti", "sltiu", "rori",
    "li",
    "beq", "bne", "blt", "bge", "bltu", "bgeu", "b",
    "j", "jal", "jr", "jalr", "call", "ret",
    "djnz", "bto", "bnto", "bbs", "bbc", "halt",
    "lw", "sw", "lb", "sb",
    "inp", "int_", "outp", "outt", "setp", "setpt", "clrp", "clrpt",
    "pincfg", "rdtime", "waitt", "watch", "waite", "waitp",
    "scfg", "sper", "sstart", "sout", "sin_", "sstat", "sstop",
    "crccfg", "crcinit", "crcpoly", "crcfeed", "crcrd",
    "push", "pushnb", "pop", "popnb", "sigset", "sigclr", "waitsig", "waitsigc",
    "irq", "rdstat", "rdstatc",
]

# ---- opcodes (mirrors src/tempo_defs.vh) -----------------------------------
OP_NOP, OP_ADD, OP_SUB, OP_AND, OP_OR, OP_XOR = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
OP_SLL, OP_SRL, OP_SRA, OP_SLT, OP_SLTU, OP_ROR = 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B
OP_BREV, OP_SEXT, OP_BFE = 0x0C, 0x0D, 0x0E
OP_ADDI, OP_ANDI, OP_ORI, OP_XORI = 0x10, 0x11, 0x12, 0x13
OP_SLLI, OP_SRLI, OP_SRAI, OP_LUI = 0x14, 0x15, 0x16, 0x17
OP_SLTI, OP_SLTIU, OP_RORI = 0x18, 0x19, 0x1A
OP_SER, OP_CRC, OP_SYS = 0x1D, 0x1E, 0x1F
OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU = 0x20, 0x21, 0x22, 0x23, 0x24, 0x25
OP_J, OP_JAL, OP_JR, OP_JALR, OP_DJNZ = 0x26, 0x27, 0x28, 0x29, 0x2A
OP_BTO, OP_BBS, OP_BBC, OP_HALT = 0x2B, 0x2C, 0x2D, 0x2E
OP_LW, OP_SW, OP_LB, OP_SB = 0x30, 0x31, 0x32, 0x33
OP_INP, OP_INT, OP_OUTP, OP_OUTT, OP_SETP, OP_CLRP = 0x34, 0x35, 0x36, 0x37, 0x38, 0x39
OP_PINCFG, OP_RDTIME, OP_WAITT, OP_WATCH, OP_WAITE, OP_WAITP = 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x3F

# SER (0x1D) sub-opcodes (rt field)
SUB_SCFG, SUB_SPER, SUB_SSTART, SUB_SOUT, SUB_SIN, SUB_SSTAT, SUB_SSTOP = range(7)
# CRC (0x1E) sub-opcodes
SUB_CRCCFG, SUB_CRCINIT, SUB_CRCPOLY, SUB_CRCFEED, SUB_CRCRD = range(5)
# SYS (0x1F) sub-opcodes
SUB_PUSH, SUB_POP, SUB_SIGSET, SUB_SIGCLR, SUB_WAITSIG, SUB_IRQ, SUB_RDSTAT = range(7)


def instr(op: int, rd: int = 0, rs: int = 0, rt: int = 0, f: int = 0, imm: int = 0) -> int:
    """Pack one 32-bit instruction word. `imm` is masked to 16 bits (pass a
    two's-complement value, e.g. `imm & 0xFFFF`, for negative immediates)."""
    return (
        ((op & 0x3F) << 26)
        | ((rd & 0x7) << 23)
        | ((rs & 0x7) << 20)
        | ((rt & 0x7) << 17)
        | ((f & 0x1) << 16)
        | (imm & 0xFFFF)
    )


def _s16(v: int) -> int:
    """Wrap a signed value into the 16-bit imm field."""
    return v & 0xFFFF


def words(*items) -> list[int]:
    """Flatten a mix of single words and lists-of-words (as returned by
    `li()`) into one flat program word list."""
    out: list[int] = []
    for item in items:
        if isinstance(item, (list, tuple)):
            out.extend(item)
        else:
            out.append(item)
    return out


# ---- R / I type ALU and bit ops --------------------------------------------
def nop() -> int:
    return instr(OP_NOP)


def add(rd: int, rs: int, rt: int) -> int:
    return instr(OP_ADD, rd, rs, rt)


def sub(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SUB, rd, rs, rt)


def AND(rd: int, rs: int, rt: int) -> int:
    return instr(OP_AND, rd, rs, rt)


def OR(rd: int, rs: int, rt: int) -> int:
    return instr(OP_OR, rd, rs, rt)


def XOR(rd: int, rs: int, rt: int) -> int:
    return instr(OP_XOR, rd, rs, rt)


def sll(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SLL, rd, rs, rt)


def srl(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SRL, rd, rs, rt)


def sra(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SRA, rd, rs, rt)


def slt(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SLT, rd, rs, rt)


def sltu(rd: int, rs: int, rt: int) -> int:
    return instr(OP_SLTU, rd, rs, rt)


def ror(rd: int, rs: int, rt: int) -> int:
    return instr(OP_ROR, rd, rs, rt)


def brev(rd: int, rs: int) -> int:
    return instr(OP_BREV, rd, rs)


def sext(rd: int, rs: int, bit: int) -> int:
    return instr(OP_SEXT, rd, rs, imm=bit & 0x1F)


def bfe(rd: int, rs: int, lo: int, width: int) -> int:
    return instr(OP_BFE, rd, rs, imm=((width - 1) & 0x1F) << 5 | (lo & 0x1F))


def mov(rd: int, rs: int) -> int:
    return add(rd, rs, 0)


def addi(rd: int, rs: int, imm: int) -> int:
    return instr(OP_ADDI, rd, rs, imm=_s16(imm))


def andi(rd: int, rs: int, imm: int) -> int:
    return instr(OP_ANDI, rd, rs, imm=imm & 0xFFFF)


def ori(rd: int, rs: int, imm: int) -> int:
    return instr(OP_ORI, rd, rs, imm=imm & 0xFFFF)


def xori(rd: int, rs: int, imm: int) -> int:
    return instr(OP_XORI, rd, rs, imm=imm & 0xFFFF)


def slli(rd: int, rs: int, sh: int) -> int:
    return instr(OP_SLLI, rd, rs, imm=sh & 0x1F)


def srli(rd: int, rs: int, sh: int) -> int:
    return instr(OP_SRLI, rd, rs, imm=sh & 0x1F)


def srai(rd: int, rs: int, sh: int) -> int:
    return instr(OP_SRAI, rd, rs, imm=sh & 0x1F)


def lui(rd: int, imm16: int) -> int:
    return instr(OP_LUI, rd, imm=imm16 & 0xFFFF)


def slti(rd: int, rs: int, imm: int) -> int:
    return instr(OP_SLTI, rd, rs, imm=_s16(imm))


def sltiu(rd: int, rs: int, imm: int) -> int:
    return instr(OP_SLTIU, rd, rs, imm=_s16(imm))


def rori(rd: int, rs: int, sh: int) -> int:
    return instr(OP_RORI, rd, rs, imm=sh & 0x1F)


def li(rd: int, imm32: int) -> list[int]:
    """`li rd, imm32` (ISA.md section 6 pseudo-op): LUI+ORI, or a single
    ADDI/ORI when it fits in 16 bits."""
    imm32 &= 0xFFFFFFFF
    if imm32 < 0x1_0000:
        return [ori(rd, 0, imm32)]
    hi, lo = (imm32 >> 16) & 0xFFFF, imm32 & 0xFFFF
    if lo == 0:
        return [lui(rd, hi)]
    return [lui(rd, hi), ori(rd, rd, lo)]


# ---- branches / jumps / HALT -----------------------------------------------
def beq(rs: int, rt: int, off: int) -> int:
    return instr(OP_BEQ, rs=rs, rt=rt, imm=_s16(off))


def bne(rs: int, rt: int, off: int) -> int:
    return instr(OP_BNE, rs=rs, rt=rt, imm=_s16(off))


def blt(rs: int, rt: int, off: int) -> int:
    return instr(OP_BLT, rs=rs, rt=rt, imm=_s16(off))


def bge(rs: int, rt: int, off: int) -> int:
    return instr(OP_BGE, rs=rs, rt=rt, imm=_s16(off))


def bltu(rs: int, rt: int, off: int) -> int:
    return instr(OP_BLTU, rs=rs, rt=rt, imm=_s16(off))


def bgeu(rs: int, rt: int, off: int) -> int:
    return instr(OP_BGEU, rs=rs, rt=rt, imm=_s16(off))


def b(off: int) -> int:
    """Unconditional branch (assembler pseudo-op: BEQ r0, r0, off)."""
    return beq(0, 0, off)


def j(target: int) -> int:
    return instr(OP_J, imm=target & 0xFFFF)


def jal(rd: int, target: int) -> int:
    return instr(OP_JAL, rd, imm=target & 0xFFFF)


def jr(rs: int) -> int:
    return instr(OP_JR, rs=rs)


def jalr(rd: int, rs: int) -> int:
    return instr(OP_JALR, rd, rs)


def call(target: int) -> int:
    return jal(7, target)


def ret() -> int:
    return jr(7)


def djnz(rd: int, off: int) -> int:
    return instr(OP_DJNZ, rd, imm=_s16(off))


def bto(off: int) -> int:
    return instr(OP_BTO, imm=_s16(off))


def bnto(off: int) -> int:
    return instr(OP_BTO, f=1, imm=_s16(off))


def bbs(rs: int, bit: int, off11: int) -> int:
    return instr(OP_BBS, rs=rs, imm=(off11 & 0x7FF) << 5 | (bit & 0x1F))


def bbc(rs: int, bit: int, off11: int) -> int:
    return instr(OP_BBC, rs=rs, imm=(off11 & 0x7FF) << 5 | (bit & 0x1F))


def halt(code: int = 0) -> int:
    return instr(OP_HALT, imm=code & 0xFF)


# ---- memory -----------------------------------------------------------------
def lw(rd: int, rs: int, off: int) -> int:
    return instr(OP_LW, rd, rs, imm=_s16(off))


def sw(rt: int, rs: int, off: int) -> int:
    return instr(OP_SW, rs=rs, rt=rt, imm=_s16(off))


def lb(rd: int, rs: int, off: int) -> int:
    return instr(OP_LB, rd, rs, imm=_s16(off))


def sb(rt: int, rs: int, off: int) -> int:
    return instr(OP_SB, rs=rs, rt=rt, imm=_s16(off))


# ---- pins / time (ISA.md section 4.4-4.6) ----------------------------------
def inp(rd: int) -> int:
    return instr(OP_INP, rd)


def int_(rd: int, rs: int) -> int:
    return instr(OP_INT, rd, rs)


def outp(rs: int, mask16: int) -> int:
    return instr(OP_OUTP, rs=rs, imm=mask16 & 0xFFFF)


def outt(rs: int, rt: int, mask16: int) -> int:
    return instr(OP_OUTT, rs=rs, rt=rt, imm=mask16 & 0xFFFF)


def setp(mask16: int) -> int:
    return instr(OP_SETP, imm=mask16 & 0xFFFF)


def setpt(rt: int, mask16: int) -> int:
    return instr(OP_SETP, rt=rt, f=1, imm=mask16 & 0xFFFF)


def clrp(mask16: int) -> int:
    return instr(OP_CLRP, imm=mask16 & 0xFFFF)


def clrpt(rt: int, mask16: int) -> int:
    return instr(OP_CLRP, rt=rt, f=1, imm=mask16 & 0xFFFF)


def pincfg(rs: int) -> int:
    return instr(OP_PINCFG, rs=rs)


def rdtime(rd: int) -> int:
    return instr(OP_RDTIME, rd)


def waitt(rs: int, off: int) -> int:
    return instr(OP_WAITT, rs=rs, imm=_s16(off))


def watch(pin: int, cond: int, enable: int) -> int:
    imm = (pin & 0x1F) | ((cond & 0x3) << 5) | ((enable & 0x1) << 7)
    return instr(OP_WATCH, imm=imm)


def waite(rd: int, rs: int) -> int:
    return instr(OP_WAITE, rd, rs)


def waitp(rd: int, rs: int, pin: int, cond: int) -> int:
    imm = (pin & 0x1F) | ((cond & 0x3) << 5)
    return instr(OP_WAITP, rd, rs, imm=imm)


# ---- serializers (group 0x1D; f = unit 0/1) --------------------------------
def scfg(unit: int, rs: int) -> int:
    return instr(OP_SER, rs=rs, rt=SUB_SCFG, f=unit)


def sper(unit: int, rs: int) -> int:
    return instr(OP_SER, rs=rs, rt=SUB_SPER, f=unit)


def sstart(unit: int, rs: int) -> int:
    return instr(OP_SER, rs=rs, rt=SUB_SSTART, f=unit)


def sout(unit: int, rs: int, nbits: int) -> int:
    return instr(OP_SER, rs=rs, rt=SUB_SOUT, f=unit, imm=(nbits - 1) & 0x1F)


def sin_(rd: int, unit: int, nbits: int) -> int:
    return instr(OP_SER, rd, rt=SUB_SIN, f=unit, imm=(nbits - 1) & 0x1F)


def sstat(rd: int, unit: int) -> int:
    return instr(OP_SER, rd, rt=SUB_SSTAT, f=unit)


def sstop(unit: int) -> int:
    return instr(OP_SER, rt=SUB_SSTOP, f=unit)


# ---- CRC (group 0x1E) -------------------------------------------------------
def crccfg(rs: int) -> int:
    return instr(OP_CRC, rs=rs, rt=SUB_CRCCFG)


def crcinit(rs: int) -> int:
    return instr(OP_CRC, rs=rs, rt=SUB_CRCINIT)


def crcpoly(rs: int) -> int:
    return instr(OP_CRC, rs=rs, rt=SUB_CRCPOLY)


def crcfeed(rs: int, n: int) -> int:
    return instr(OP_CRC, rs=rs, rt=SUB_CRCFEED, imm=n & 0xF)


def crcrd(rd: int) -> int:
    return instr(OP_CRC, rd, rt=SUB_CRCRD)


# ---- host FIFOs / signals / flags / status (group 0x1F) --------------------
def push(rs: int) -> int:
    return instr(OP_SYS, rs=rs, rt=SUB_PUSH)


def pushnb(rs: int) -> int:
    return instr(OP_SYS, rs=rs, rt=SUB_PUSH, f=1)


def pop(rd: int) -> int:
    return instr(OP_SYS, rd, rt=SUB_POP)


def popnb(rd: int) -> int:
    return instr(OP_SYS, rd, rt=SUB_POP, f=1)


def sigset(mask8: int) -> int:
    return instr(OP_SYS, rt=SUB_SIGSET, imm=mask8 & 0xFF)


def sigclr(mask8: int) -> int:
    return instr(OP_SYS, rt=SUB_SIGCLR, imm=mask8 & 0xFF)


def waitsig(mask8: int) -> int:
    return instr(OP_SYS, rt=SUB_WAITSIG, imm=mask8 & 0xFF)


def waitsigc(mask8: int) -> int:
    return instr(OP_SYS, rt=SUB_WAITSIG, f=1, imm=mask8 & 0xFF)


def irq(mask8: int) -> int:
    return instr(OP_SYS, rt=SUB_IRQ, imm=mask8 & 0xFF)


def rdstat(rd: int) -> int:
    return instr(OP_SYS, rd, rt=SUB_RDSTAT)


def rdstatc(rd: int) -> int:
    return instr(OP_SYS, rd, rt=SUB_RDSTAT, f=1)
