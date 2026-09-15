"""Independent TEMPO instruction encoder, written directly from
docs/spec/ISA.md (v0.1, encoding fix v0.1.1) for test/unit/core. Deliberately
does not import or consult tools/tempo/*.py -- this is meant to be an
independent check on the RTL, not a re-export of whatever the assembler
does.

Encoding (ISA.md section 2), 32 bits, field widths fixed regardless of
mnemonic:

    31      26 25    23 22    20 19    17 16 15                          0
    op(6)     rd(3)    rs(3)    rt(3)    f(1)  imm16(16)

Opcode values are from ISA.md section 3 / docs/spec/CHANGELOG.md v0.1.1:
SER/CRC/SYS live at three group opcodes (0x1D/0x1E/0x1F) with the `rt`
field reinterpreted as a 3-bit sub-opcode.
"""

MASK32 = 0xFFFFFFFF

# ---- opcodes -------------------------------------------------------------
OP_NOP, OP_ADD, OP_SUB, OP_AND, OP_OR, OP_XOR = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
OP_SLL, OP_SRL, OP_SRA, OP_SLT, OP_SLTU, OP_ROR = 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B
OP_BREV, OP_SEXT, OP_BFE = 0x0C, 0x0D, 0x0E
OP_ADDI, OP_ANDI, OP_ORI, OP_XORI = 0x10, 0x11, 0x12, 0x13
OP_SLLI, OP_SRLI, OP_SRAI, OP_LUI = 0x14, 0x15, 0x16, 0x17
OP_SLTI, OP_SLTIU, OP_RORI = 0x18, 0x19, 0x1A
OP_SER, OP_CRC, OP_SYS = 0x1D, 0x1E, 0x1F  # v0.1.1 group opcodes
OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU = 0x20, 0x21, 0x22, 0x23, 0x24, 0x25
OP_J, OP_JAL, OP_JR, OP_JALR, OP_DJNZ = 0x26, 0x27, 0x28, 0x29, 0x2A
OP_BTO, OP_BBS, OP_BBC, OP_HALT = 0x2B, 0x2C, 0x2D, 0x2E
OP_LW, OP_SW, OP_LB, OP_SB = 0x30, 0x31, 0x32, 0x33
OP_INP, OP_INT, OP_OUTP, OP_OUTT = 0x34, 0x35, 0x36, 0x37
OP_SETP, OP_CLRP, OP_PINCFG, OP_RDTIME = 0x38, 0x39, 0x3A, 0x3B
OP_WAITT, OP_WATCH, OP_WAITE, OP_WAITP = 0x3C, 0x3D, 0x3E, 0x3F

# sub-opcodes (ISA.md section 3, v0.1.1): carried in the `rt` field for
# OP_SER/OP_CRC/OP_SYS.
SUB_SCFG, SUB_SPER, SUB_SSTART, SUB_SOUT, SUB_SIN, SUB_SSTAT, SUB_SSTOP = range(7)
SUB_CRCCFG, SUB_CRCINIT, SUB_CRCPOLY, SUB_CRCFEED, SUB_CRCRD = range(5)
SUB_PUSH, SUB_POP, SUB_SIGSET, SUB_SIGCLR, SUB_WAITSIG, SUB_IRQ, SUB_RDSTAT = range(7)

# undefined opcodes, for the "illegal" tests
UNDEFINED_OPCODES = (0x0F, 0x1B, 0x1C, 0x2F)


def u16(v):
    return v & 0xFFFF


def s16(v):
    """Wrap a Python int into the two's-complement range of a 16-bit
    field, i.e. what an assembler would encode for a signed immediate."""
    return v & 0xFFFF


def enc(op, rd=0, rs=0, rt=0, f=0, imm=0):
    op &= 0x3F
    rd &= 0x7
    rs &= 0x7
    rt &= 0x7
    f &= 0x1
    imm &= 0xFFFF
    return ((op << 26) | (rd << 23) | (rs << 20) | (rt << 17) | (f << 16) | imm) & MASK32


# ---- R/I-form ALU + misc core ops ----------------------------------------
def nop():
    return enc(OP_NOP)


def add(rd, rs, rt):
    return enc(OP_ADD, rd=rd, rs=rs, rt=rt)


def sub(rd, rs, rt):
    return enc(OP_SUB, rd=rd, rs=rs, rt=rt)


def and_(rd, rs, rt):
    return enc(OP_AND, rd=rd, rs=rs, rt=rt)


def or_(rd, rs, rt):
    return enc(OP_OR, rd=rd, rs=rs, rt=rt)


def xor(rd, rs, rt):
    return enc(OP_XOR, rd=rd, rs=rs, rt=rt)


def sll(rd, rs, rt):
    return enc(OP_SLL, rd=rd, rs=rs, rt=rt)


def srl(rd, rs, rt):
    return enc(OP_SRL, rd=rd, rs=rs, rt=rt)


def sra(rd, rs, rt):
    return enc(OP_SRA, rd=rd, rs=rs, rt=rt)


def slt(rd, rs, rt):
    return enc(OP_SLT, rd=rd, rs=rs, rt=rt)


def sltu(rd, rs, rt):
    return enc(OP_SLTU, rd=rd, rs=rs, rt=rt)


def ror(rd, rs, rt):
    return enc(OP_ROR, rd=rd, rs=rs, rt=rt)


def brev(rd, rs):
    return enc(OP_BREV, rd=rd, rs=rs)


def sext(rd, rs, bit):
    return enc(OP_SEXT, rd=rd, rs=rs, imm=bit & 0x1F)


def bfe(rd, rs, lo, width):
    """width in 1..32; imm[9:5] = width-1, imm[4:0] = lo."""
    return enc(OP_BFE, rd=rd, rs=rs, imm=((width - 1) & 0x1F) << 5 | (lo & 0x1F))


def addi(rd, rs, imm):
    return enc(OP_ADDI, rd=rd, rs=rs, imm=s16(imm))


def andi(rd, rs, imm):
    return enc(OP_ANDI, rd=rd, rs=rs, imm=u16(imm))


def ori(rd, rs, imm):
    return enc(OP_ORI, rd=rd, rs=rs, imm=u16(imm))


def xori(rd, rs, imm):
    return enc(OP_XORI, rd=rd, rs=rs, imm=u16(imm))


def slli(rd, rs, sh):
    return enc(OP_SLLI, rd=rd, rs=rs, imm=sh & 0x1F)


def srli(rd, rs, sh):
    return enc(OP_SRLI, rd=rd, rs=rs, imm=sh & 0x1F)


def srai(rd, rs, sh):
    return enc(OP_SRAI, rd=rd, rs=rs, imm=sh & 0x1F)


def lui(rd, imm):
    return enc(OP_LUI, rd=rd, imm=u16(imm))


def slti(rd, rs, imm):
    return enc(OP_SLTI, rd=rd, rs=rs, imm=s16(imm))


def sltiu(rd, rs, imm):
    return enc(OP_SLTIU, rd=rd, rs=rs, imm=s16(imm))


def rori(rd, rs, sh):
    return enc(OP_RORI, rd=rd, rs=rs, imm=sh & 0x1F)


def li(rd, value):
    """Pseudo-op: rd <- 32-bit `value` (LUI + ORI). Returns a list of 2
    encoded words."""
    value &= MASK32
    return [lui(rd, (value >> 16) & 0xFFFF), ori(rd, rd, value & 0xFFFF)]


def mov(rd, rs):
    return add(rd, rs, 0)


# ---- branches / jumps -----------------------------------------------------
def beq(rs, rt, off):
    return enc(OP_BEQ, rs=rs, rt=rt, imm=s16(off))


def bne(rs, rt, off):
    return enc(OP_BNE, rs=rs, rt=rt, imm=s16(off))


def blt(rs, rt, off):
    return enc(OP_BLT, rs=rs, rt=rt, imm=s16(off))


def bge(rs, rt, off):
    return enc(OP_BGE, rs=rs, rt=rt, imm=s16(off))


def bltu(rs, rt, off):
    return enc(OP_BLTU, rs=rs, rt=rt, imm=s16(off))


def bgeu(rs, rt, off):
    return enc(OP_BGEU, rs=rs, rt=rt, imm=s16(off))


def j(target):
    return enc(OP_J, imm=target & 0xFFFF)


def jal(rd, target):
    return enc(OP_JAL, rd=rd, imm=target & 0xFFFF)


def jr(rs):
    return enc(OP_JR, rs=rs)


def jalr(rd, rs):
    return enc(OP_JALR, rd=rd, rs=rs)


def ret():
    return jr(7)


def call(target):
    return jal(7, target)


def djnz(rd, off):
    return enc(OP_DJNZ, rd=rd, imm=s16(off))


def bto(off):
    return enc(OP_BTO, f=0, imm=s16(off))


def bnto(off):
    return enc(OP_BTO, f=1, imm=s16(off))


def bbs(rs, bit, off11):
    return enc(OP_BBS, rs=rs, imm=((off11 & 0x7FF) << 5) | (bit & 0x1F))


def bbc(rs, bit, off11):
    return enc(OP_BBC, rs=rs, imm=((off11 & 0x7FF) << 5) | (bit & 0x1F))


def halt(code=0):
    return enc(OP_HALT, imm=code & 0xFF)


# ---- memory ----------------------------------------------------------------
def lw(rd, rs, off):
    return enc(OP_LW, rd=rd, rs=rs, imm=s16(off))


def sw(rt, rs, off):
    return enc(OP_SW, rs=rs, rt=rt, imm=s16(off))


def lb(rd, rs, off):
    return enc(OP_LB, rd=rd, rs=rs, imm=s16(off))


def sb(rt, rs, off):
    return enc(OP_SB, rs=rs, rt=rt, imm=s16(off))


# ---- TIO (0x34-0x3F), used generically via unit_stub -----------------------
def inp(rd):
    return enc(OP_INP, rd=rd)


def intop(rd, rs):
    return enc(OP_INT, rd=rd, rs=rs)


def outp(rs, mask):
    return enc(OP_OUTP, rs=rs, imm=u16(mask))


def outt(rs, rt, mask):
    return enc(OP_OUTT, rs=rs, rt=rt, imm=u16(mask))


def setp(mask):
    return enc(OP_SETP, f=0, imm=u16(mask))


def setpt(rt, mask):
    return enc(OP_SETP, f=1, rt=rt, imm=u16(mask))


def clrp(mask):
    return enc(OP_CLRP, f=0, imm=u16(mask))


def clrpt(rt, mask):
    return enc(OP_CLRP, f=1, rt=rt, imm=u16(mask))


def pincfg(rs):
    return enc(OP_PINCFG, rs=rs)


def rdtime(rd):
    return enc(OP_RDTIME, rd=rd)


def waitt(rs, imm):
    return enc(OP_WAITT, rs=rs, imm=s16(imm))


def watch(imm):
    return enc(OP_WATCH, imm=imm & 0xFF)


def waite(rd, rs):
    return enc(OP_WAITE, rd=rd, rs=rs)


def waitp(rd, rs, imm):
    return enc(OP_WAITP, rd=rd, rs=rs, imm=imm & 0xFF)


# ---- SER (0x1D), sub-opcode in rt, unit index in f -------------------------
def scfg(unit, rs):
    return enc(OP_SER, rs=rs, rt=SUB_SCFG, f=unit)


def sper(unit, rs):
    return enc(OP_SER, rs=rs, rt=SUB_SPER, f=unit)


def sstart(unit, rs):
    return enc(OP_SER, rs=rs, rt=SUB_SSTART, f=unit)


def sout(unit, rs, nbits):
    return enc(OP_SER, rs=rs, rt=SUB_SOUT, f=unit, imm=(nbits - 1) & 0x1F)


def sin_(rd, unit, nbits):
    return enc(OP_SER, rd=rd, rt=SUB_SIN, f=unit, imm=(nbits - 1) & 0x1F)


def sstat(rd, unit):
    return enc(OP_SER, rd=rd, rt=SUB_SSTAT, f=unit)


def sstop(unit):
    return enc(OP_SER, rt=SUB_SSTOP, f=unit)


# ---- CRC (0x1E), sub-opcode in rt ------------------------------------------
def crccfg(rs):
    return enc(OP_CRC, rs=rs, rt=SUB_CRCCFG)


def crcinit(rs):
    return enc(OP_CRC, rs=rs, rt=SUB_CRCINIT)


def crcpoly(rs):
    return enc(OP_CRC, rs=rs, rt=SUB_CRCPOLY)


def crcfeed(rs, n):
    return enc(OP_CRC, rs=rs, rt=SUB_CRCFEED, imm=n & 0xF)


def crcrd(rd):
    return enc(OP_CRC, rd=rd, rt=SUB_CRCRD)


# ---- SYS (0x1F), sub-opcode in rt ------------------------------------------
def push(rs):
    return enc(OP_SYS, rs=rs, rt=SUB_PUSH, f=0)


def pushnb(rs):
    return enc(OP_SYS, rs=rs, rt=SUB_PUSH, f=1)


def pop(rd):
    return enc(OP_SYS, rd=rd, rt=SUB_POP, f=0)


def popnb(rd):
    return enc(OP_SYS, rd=rd, rt=SUB_POP, f=1)


def sigset(mask):
    return enc(OP_SYS, rt=SUB_SIGSET, imm=mask & 0xFF)


def sigclr(mask):
    return enc(OP_SYS, rt=SUB_SIGCLR, imm=mask & 0xFF)


def waitsig(mask):
    return enc(OP_SYS, rt=SUB_WAITSIG, f=0, imm=mask & 0xFF)


def waitsigc(mask):
    return enc(OP_SYS, rt=SUB_WAITSIG, f=1, imm=mask & 0xFF)


def irq(mask):
    return enc(OP_SYS, rt=SUB_IRQ, imm=mask & 0xFF)


def rdstat(rd):
    return enc(OP_SYS, rd=rd, rt=SUB_RDSTAT, f=0)


def rdstatc(rd):
    return enc(OP_SYS, rd=rd, rt=SUB_RDSTAT, f=1)
