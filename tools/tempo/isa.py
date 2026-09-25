"""TEMPO instruction set: opcode table, bit-level encode()/decode(), and
register aliases.

This module is the **single source of truth** for how TEMPO instructions are
represented as 32-bit words. It is normative against ``docs/spec/ISA.md``
(sections 2 and 3) and ``src/tempo_defs.vh`` (opcode numbers) — do not modify
those files; if you need to change an encoding, change it here and record why
in ``docs/spec/NOTES-toolchain.md``.

It is deliberately free of any parsing (no labels, no expressions, no text) so
it can be imported standalone by the assembler, the disassembler, the
simulator, and (later) the cocotb RTL tests, without circular concerns.

Word layout (see ISA.md section 2)::

     31      26 25    23 22    20 19    17 16 15                          0
     +---------+--------+--------+--------+--+------------------------------+
     |   op    |   rd   |   rs   |   rt   |f |            imm16             |
     +---------+--------+--------+--------+--+------------------------------+

* ``op``    6 bits, bits [31:26]
* ``rd``    3 bits, bits [25:23]  (register 0..7)
* ``rs``    3 bits, bits [22:20]
* ``rt``    3 bits, bits [19:17]
* ``f``     1 bit,  bit  [16]     (selects between the two members of a
                                   defined pair, is SER's free "unit select"
                                   operand, or is ignored by every other
                                   instruction -- see below)
* ``imm16`` 16 bits, bits [15:0]  (meaning depends on the instruction; see
                                   the ``imm_kind`` codecs below)

Public API
----------
``encode(mnemonic, **operands) -> int``
    Assemble a single instruction into a 32-bit word. Strict: raises
    ``EncodeError`` (a ``ValueError``) on any out-of-range or missing/extra
    operand -- this is what lets the assembler "fail loudly".

``decode(word) -> Decoded``
    Take any 32-bit word apart. Lenient by design (mirrors the hardware,
    which simply *ignores* bits that a given instruction does not use): it
    never raises. f picks a mnemonic only in the defined pairs (BTO/BNTO,
    OUTP/OUTPB, OUTT/OUTTB, SETP/SETPT, CLRP/CLRPT, PUSH/PUSHNB, POP/POPNB,
    WAITSIG/WAITSIGC, RDSTAT/RDSTATC); every other mnemonic decodes with
    either f, as the RTL runs it (VERIFICATION.md section 8, findings 25
    and 26). An unrecognised opcode decodes to a ``Decoded`` with
    ``illegal=True`` and ``mnemonic="NOP"`` (undefined opcodes execute as
    NOP and set ``STATUS.illegal``, per ISA.md section 3).

``REGISTERS`` / ``REG_NAMES``
    Register name <-> number tables, including the ``zero`` and ``lr``
    aliases.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

__all__ = [
    "NUM_REGISTERS",
    "MEM_WORDS",
    "SER_OP",
    "CRC_OP",
    "SYS_OP",
    "GROUP_OPCODES",
    "REGISTERS",
    "REG_NAMES",
    "InstrDef",
    "Decoded",
    "EncodeError",
    "OPCODE_TABLE",
    "BY_MNEMONIC",
    "sign_extend",
    "mask32",
    "resolve_register",
    "encode",
    "encode_raw",
    "decode",
]


# --------------------------------------------------------------------------
# Small bit-manipulation helpers
# --------------------------------------------------------------------------

def sign_extend(value: int, bits: int) -> int:
    """Interpret the low ``bits`` bits of ``value`` as two's-complement and
    return the resulting (possibly negative) Python int."""
    value &= (1 << bits) - 1
    sign_bit = 1 << (bits - 1)
    return (value ^ sign_bit) - sign_bit


def mask32(value: int) -> int:
    """Wrap an arbitrary Python int into an unsigned 32-bit word."""
    return value & 0xFFFFFFFF


# --------------------------------------------------------------------------
# Registers (ISA.md 1.2): r0..r7, r0 hardwired to 0, r7 doubles as 'lr'.
# --------------------------------------------------------------------------

NUM_REGISTERS = 8
MEM_WORDS = 1024  # 4 KB / 4 bytes-per-word (ISA.md 1.3)

REG_NAMES: List[str] = [f"r{i}" for i in range(NUM_REGISTERS)]

REGISTERS: Dict[str, int] = {name: i for i, name in enumerate(REG_NAMES)}
REGISTERS["zero"] = 0
REGISTERS["lr"] = 7


def resolve_register(value) -> int:
    """Accept either an int 0..7 or a register name/alias and return the
    0..7 register number. Raises ``EncodeError`` if it cannot."""
    if isinstance(value, bool):  # bool is an int subclass; reject explicitly
        raise EncodeError(f"invalid register: {value!r}")
    if isinstance(value, int):
        if 0 <= value < NUM_REGISTERS:
            return value
        raise EncodeError(f"register number {value} out of range 0..{NUM_REGISTERS - 1}")
    if isinstance(value, str):
        key = value.strip().lower()
        if key in REGISTERS:
            return REGISTERS[key]
        raise EncodeError(f"unknown register {value!r}")
    raise EncodeError(f"invalid register operand {value!r}")


class EncodeError(ValueError):
    """Raised by :func:`encode` for any out-of-range, missing, or unknown
    operand. Always a plain, encode-time (not file/line-aware) message;
    ``asm.py`` wraps these with ``file:line`` context."""


# --------------------------------------------------------------------------
# Instruction definitions
# --------------------------------------------------------------------------

# The physical word layout only has five "slots": rd, rs, rt, f (each a
# register/1-bit field) and imm16. Every mnemonic below declares, in
# assembly-syntax order, which named operands it takes. The names 'rd',
# 'rs', 'rt' are register operands that map straight onto the identically
# named bit fields. The name 'u' is a free 0/1 "unit select" operand that
# maps onto the f bit (used by the serializer/CRC-adjacent opcodes that are
# not f-bit *mnemonic variants*). Every other operand name is carried inside
# imm16, packed/unpacked by the codec named in `imm_kind` (see the _PACK /
# _UNPACK tables further down) -- this is where all of ISA.md's "special
# packings" (BFE, BBS/BBC, WATCH/WAITP, SOUT/SIN, CRCFEED, J/JAL) live.


# --------------------------------------------------------------------------
# ISA.md v0.1.1 "encoding fix" (see docs/spec/CHANGELOG.md): the op field is
# 6 bits (ir[31:26]) and cannot hold the v0.1 draft's 0x40-0x56 opcodes for
# the serializer/CRC/host-FIFO groups (this was found and reported during
# toolchain development -- v0.1's 76 distinct opcode identities do not fit
# in a 6-bit field's 64 slots, even with zero gaps between groups). The spec
# now defines three GROUP opcodes -- 0x1D `SER`, 0x1E `CRC`, 0x1F `SYS` --
# with the `rt` field (bits [19:17], which none of these instructions needs
# as a register index) repurposed as a 3-bit sub-opcode ("op.sub" in
# ISA.md's table; the core exports it to the units as `u_sub[2:0]`). `f`
# keeps its normal per-instruction role (SER's unit select, or the usual
# blocking/clearing variant selector for the SYS pairs that have one); the
# CRC unit never reads it (u_f is unused, src/tempo_crc_block.v:40), nor
# does SYS for SIGSET, SIGCLR and IRQ (src/tempo_sys.v reads u_f only at
# :167, 199, 215, 226), so those decode with either f (VERIFICATION.md
# section 8, findings 25 and 26). Per ISA.md 2: unit ops without a real
# destination carry rd = 0; the RTL writes the unit's read data to a
# non-zero rd field (src/tempo_core.v:381-383, 397; finding 26), and so
# does the ISS (tools/tempo/iss.py, UNIT_OPS_WITHOUT_RD).
# --------------------------------------------------------------------------

SER_OP = 0x1D
CRC_OP = 0x1E
SYS_OP = 0x1F
GROUP_OPCODES = (SER_OP, CRC_OP, SYS_OP)


@dataclass(frozen=True)
class InstrDef:
    mnemonic: str
    opcode: int                 # 6-bit opcode (SER_OP/CRC_OP/SYS_OP for
                                 # group members -- see note above)
    fmt: str                    # documentation only: R / I / B / J / P / '-'
    f_value: Optional[int]      # 0 or 1 for the two members of a defined
                                 # pair (f selects between them: BTO/BNTO,
                                 # OUTP/OUTPB, OUTT/OUTTB, SETP/SETPT,
                                 # CLRP/CLRPT, PUSH/PUSHNB, POP/POPNB,
                                 # WAITSIG/WAITSIGC, RDSTAT/RDSTATC); None if
                                 # f is the free 'u' operand (SER) or is
                                 # ignored (every other mnemonic: the RTL
                                 # reads f only for those pairs and SER's
                                 # unit, src/tempo_core.v:310,
                                 # tempo_tio.v:175-183, 229, 455-459,
                                 # tempo_sys.v:167, 199, 215, 226,
                                 # tempo_ser_block.v:49-50; findings 25,
                                 # 26); encode() writes f = 0 for None
                                 # unless 'u' sets it
    operand_names: Tuple[str, ...]  # asm-syntax operand order
    imm_kind: str                # key into _PACK / _UNPACK
    doc: str = ""
    sub: Optional[int] = None   # 3-bit sub-opcode (0..6) carried in the rt
                                 # field for SER/CRC/SYS group members; None
                                 # for every other (ungrouped) instruction


# fmt: off
_TABLE_ROWS: List[InstrDef] = [
    # mnemonic   opcode  fmt f_value operands                          imm_kind   doc
    InstrDef("NOP",     0x00, "-", None, (),                            "none",   "no operation"),
    InstrDef("ADD",     0x01, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs + rt"),
    InstrDef("SUB",     0x02, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs - rt"),
    InstrDef("AND",     0x03, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs & rt"),
    InstrDef("OR",      0x04, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs | rt"),
    InstrDef("XOR",     0x05, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs ^ rt"),
    InstrDef("SLL",     0x06, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs << rt[4:0]"),
    InstrDef("SRL",     0x07, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs >> rt[4:0] (logical)"),
    InstrDef("SRA",     0x08, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rs >> rt[4:0] (arithmetic)"),
    InstrDef("SLT",     0x09, "R", None, ("rd", "rs", "rt"),             "none",   "rd = (signed rs < signed rt)"),
    InstrDef("SLTU",    0x0A, "R", None, ("rd", "rs", "rt"),             "none",   "rd = (rs < rt unsigned)"),
    InstrDef("ROR",     0x0B, "R", None, ("rd", "rs", "rt"),             "none",   "rd = rotate_right(rs, rt[4:0])"),
    InstrDef("BREV",    0x0C, "R", None, ("rd", "rs"),                   "none",   "rd = bit_reverse32(rs)"),
    InstrDef("SEXT",    0x0D, "I", None, ("rd", "rs", "bit"),             "uimm5",  "rd = sign-extend rs from bit `bit`"),
    InstrDef("BFE",     0x0E, "I", None, ("rd", "rs", "pos", "width"),    "bfe",    "bit-field extract"),
    # 0x0F is not a real opcode (MOV is an assembler pseudo -- see asm.py).
    InstrDef("ADDI",    0x10, "I", None, ("rd", "rs", "imm"),            "simm16", "rd = rs + simm16"),
    InstrDef("ANDI",    0x11, "I", None, ("rd", "rs", "imm"),            "uimm16", "rd = rs & uimm16"),
    InstrDef("ORI",     0x12, "I", None, ("rd", "rs", "imm"),            "uimm16", "rd = rs | uimm16"),
    InstrDef("XORI",    0x13, "I", None, ("rd", "rs", "imm"),            "uimm16", "rd = rs ^ uimm16"),
    InstrDef("SLLI",    0x14, "I", None, ("rd", "rs", "shamt"),          "uimm5",  "rd = rs << shamt"),
    InstrDef("SRLI",    0x15, "I", None, ("rd", "rs", "shamt"),          "uimm5",  "rd = rs >> shamt (logical)"),
    InstrDef("SRAI",    0x16, "I", None, ("rd", "rs", "shamt"),          "uimm5",  "rd = rs >> shamt (arithmetic)"),
    InstrDef("LUI",     0x17, "I", None, ("rd", "imm"),                  "uimm16", "rd = uimm16 << 16"),
    InstrDef("SLTI",    0x18, "I", None, ("rd", "rs", "imm"),            "simm16", "rd = (signed rs < simm16)"),
    InstrDef("SLTIU",   0x19, "I", None, ("rd", "rs", "imm"),            "simm16", "rd = (rs < sext(simm16) unsigned)"),
    InstrDef("RORI",    0x1A, "I", None, ("rd", "rs", "shamt"),          "uimm5",  "rd = rotate_right(rs, shamt)"),
    InstrDef("BEQ",     0x20, "B", None, ("rs", "rt", "off"),            "simm16", "if rs == rt: PC += 1+off"),
    InstrDef("BNE",     0x21, "B", None, ("rs", "rt", "off"),            "simm16", "if rs != rt"),
    InstrDef("BLT",     0x22, "B", None, ("rs", "rt", "off"),            "simm16", "if signed rs < rt"),
    InstrDef("BGE",     0x23, "B", None, ("rs", "rt", "off"),            "simm16", "if signed rs >= rt"),
    InstrDef("BLTU",    0x24, "B", None, ("rs", "rt", "off"),            "simm16", "if rs < rt unsigned"),
    InstrDef("BGEU",    0x25, "B", None, ("rs", "rt", "off"),            "simm16", "if rs >= rt unsigned"),
    InstrDef("J",       0x26, "J", None, ("target",),                   "target", "PC = target"),
    InstrDef("JAL",     0x27, "J", None, ("rd", "target"),               "target", "rd = PC+1; PC = target"),
    InstrDef("JR",      0x28, "R", None, ("rs",),                       "none",   "PC = rs[9:0]"),
    InstrDef("JALR",    0x29, "R", None, ("rd", "rs"),                   "none",   "rd = PC+1; PC = rs[9:0]"),
    InstrDef("DJNZ",    0x2A, "B", None, ("rd", "off"),                  "simm16", "rd -= 1; if rd != 0: PC += 1+off"),
    InstrDef("BTO",     0x2B, "B", 0,    ("off",),                      "simm16", "branch if TO flag set"),
    InstrDef("BNTO",    0x2B, "B", 1,    ("off",),                      "simm16", "branch if TO flag clear"),
    InstrDef("BBS",     0x2C, "B", None, ("rs", "bit", "off"),           "bbs",    "branch if rs[bit] == 1"),
    InstrDef("BBC",     0x2D, "B", None, ("rs", "bit", "off"),           "bbs",    "branch if rs[bit] == 0"),
    InstrDef("HALT",    0x2E, "I", None, ("imm",),                      "uimm8",  "halt; imm visible as HALTCODE"),
    InstrDef("LW",      0x30, "I", None, ("rd", "rs", "imm"),            "simm16", "rd = mem32[(rs+simm16) & ~3]"),
    InstrDef("SW",      0x31, "I", None, ("rt", "rs", "imm"),            "simm16", "mem32[(rs+simm16) & ~3] = rt"),
    InstrDef("LB",      0x32, "I", None, ("rd", "rs", "imm"),            "simm16", "rd = zero-extended byte"),
    InstrDef("SB",      0x33, "I", None, ("rt", "rs", "imm"),            "simm16", "byte store of rt[7:0]"),
    InstrDef("INP",     0x34, "R", None, ("rd",),                       "none",   "rd = PINS[23:0]"),
    InstrDef("INT",     0x35, "R", None, ("rd", "rs"),                   "none",   "rd = PINS sampled at TIME == rs"),
    InstrDef("OUTP",    0x36, "P", 0,    ("rs", "mask"),                 "uimm16", "POUT = (POUT & ~mask) | (rs & mask)"),
    InstrDef("OUTPB",   0x36, "P", 1,    ("rs", "mask"),                 "uimm16", "as OUTP, but broadcast rs[0] to every masked bit"),
    InstrDef("OUTT",    0x37, "P", 0,    ("rs", "rt", "mask"),            "uimm16", "as OUTP, at TIME == rt"),
    InstrDef("OUTTB",   0x37, "P", 1,    ("rs", "rt", "mask"),            "uimm16", "as OUTT, but broadcast rs[0] to every masked bit"),
    InstrDef("SETP",    0x38, "P", 0,    ("mask",),                     "uimm16", "POUT |= mask"),
    InstrDef("SETPT",   0x38, "P", 1,    ("rt", "mask"),                 "uimm16", "POUT |= mask at TIME == rt"),
    InstrDef("CLRP",    0x39, "P", 0,    ("mask",),                     "uimm16", "POUT &= ~mask"),
    InstrDef("CLRPT",   0x39, "P", 1,    ("rt", "mask"),                 "uimm16", "POUT &= ~mask at TIME == rt"),
    InstrDef("PINCFG",  0x3A, "R", None, ("rs",),                       "none",   "{OD,DIR} = rs[15:0]"),
    InstrDef("RDTIME",  0x3B, "R", None, ("rd",),                       "none",   "rd = TIME"),
    InstrDef("WAITT",   0x3C, "I", None, ("rs", "imm"),                  "simm16", "block until TIME reaches rs+simm16"),
    InstrDef("WATCH",   0x3D, "I", None, ("pin", "cond", "enable"),       "watch",  "configure watcher"),
    InstrDef("WAITE",   0x3E, "R", None, ("rd", "rs"),                   "none",   "block for watcher event"),
    InstrDef("WAITP",   0x3F, "I", None, ("rd", "rs", "pin", "cond"),     "waitp",  "one-shot WATCH+WAITE+disable"),
    # SER (0x1D), CRC (0x1E), SYS (0x1F) group members -- see the note
    # above. `sub` (0..6) is carried in the rt field, not chosen by the
    # caller of encode(); none of these declare 'rt' in operand_names.
    InstrDef("SCFG",    SER_OP, "R", None, ("u", "rs"),             "none",   "serializer u config = rs", sub=0),
    InstrDef("SPER",    SER_OP, "R", None, ("u", "rs"),             "none",   "serializer u period = rs", sub=1),
    InstrDef("SSTART",  SER_OP, "R", None, ("u", "rs"),             "none",   "anchor timeline at t0=rs, start", sub=2),
    InstrDef("SOUT",    SER_OP, "I", None, ("u", "rs", "nbits"),     "nbits5", "queue nbits of rs for TX", sub=3),
    InstrDef("SIN",     SER_OP, "I", None, ("rd", "u", "nbits"),     "nbits5", "arm/receive nbits into rd", sub=4),
    InstrDef("SSTAT",   SER_OP, "R", None, ("rd", "u"),             "none",   "rd = serializer status", sub=5),
    InstrDef("SSTOP",   SER_OP, "R", None, ("u",),                 "none",   "stop serializer u", sub=6),
    InstrDef("CRCCFG",  CRC_OP, "R", None, ("rs",),                "none",   "CRC config = rs", sub=0),
    InstrDef("CRCINIT", CRC_OP, "R", None, ("rs",),                "none",   "CRC value = rs", sub=1),
    InstrDef("CRCPOLY", CRC_OP, "R", None, ("rs",),                "none",   "CRC polynomial = rs", sub=2),
    InstrDef("CRCFEED", CRC_OP, "I", None, ("rs", "n"),             "n4",     "feed n bits of rs", sub=3),
    InstrDef("CRCRD",   CRC_OP, "R", None, ("rd",),                "none",   "rd = current CRC value", sub=4),
    InstrDef("PUSH",    SYS_OP, "R", 0,    ("rs",),                "none",   "push rs to C2H FIFO (blocking)", sub=0),
    InstrDef("PUSHNB",  SYS_OP, "R", 1,    ("rs",),                "none",   "push rs to C2H FIFO (non-blocking)", sub=0),
    InstrDef("POP",     SYS_OP, "R", 0,    ("rd",),                "none",   "pop H2C FIFO into rd (blocking)", sub=1),
    InstrDef("POPNB",   SYS_OP, "R", 1,    ("rd",),                "none",   "pop H2C FIFO into rd (non-blocking)", sub=1),
    InstrDef("SIGSET",  SYS_OP, "I", None, ("mask",),              "uimm8",  "set signal flags", sub=2),
    InstrDef("SIGCLR",  SYS_OP, "I", None, ("mask",),              "uimm8",  "clear signal flags", sub=3),
    InstrDef("WAITSIG", SYS_OP, "I", 0,    ("mask",),              "uimm8",  "block until any flag set", sub=4),
    InstrDef("WAITSIGC",SYS_OP, "I", 1,    ("mask",),              "uimm8",  "as WAITSIG, clears them atomically", sub=4),
    InstrDef("IRQ",     SYS_OP, "I", None, ("mask",),              "uimm8",  "set host flags", sub=5),
    InstrDef("RDSTAT",  SYS_OP, "R", 0,    ("rd",),                "none",   "rd = thread status word", sub=6),
    InstrDef("RDSTATC", SYS_OP, "R", 1,    ("rd",),                "none",   "as RDSTAT, clears sticky LATE", sub=6),
]
# fmt: on

OPCODE_TABLE: Tuple[InstrDef, ...] = tuple(_TABLE_ROWS)
BY_MNEMONIC: Dict[str, InstrDef] = {d.mnemonic: d for d in OPCODE_TABLE}

# Opcode -> InstrDef, or -> {0: InstrDef, 1: InstrDef} when f selects between
# two distinct mnemonics sharing one opcode (e.g. SETP/SETPT). For the three
# group opcodes (SER_OP/CRC_OP/SYS_OP), the top-level value is instead a
# second dict keyed by `sub` (0..6, from the rt field), each entry again
# being an InstrDef or an {f: InstrDef} pair -- e.g.
# _OPCODE_INDEX[SYS_OP][1] == {0: <POP>, 1: <POPNB>}.
_OPCODE_INDEX: Dict[int, object] = {}
for _d in OPCODE_TABLE:
    if _d.sub is not None:
        assert _d.opcode in GROUP_OPCODES, f"{_d.mnemonic}: sub set but opcode is not a group opcode"
        _group = _OPCODE_INDEX.setdefault(_d.opcode, {})
        assert isinstance(_group, dict)
        if _d.f_value is None:
            assert _d.sub not in _group, f"{_d.mnemonic}: sub 0x{_d.sub:X} already used in this group"
            _group[_d.sub] = _d
        else:
            slot = _group.setdefault(_d.sub, {})
            assert isinstance(slot, dict), f"{_d.mnemonic}: sub mixes f-variant and non-variant defs"
            slot[_d.f_value] = _d
    elif _d.f_value is None:
        _OPCODE_INDEX[_d.opcode] = _d
    else:
        slot = _OPCODE_INDEX.setdefault(_d.opcode, {})
        assert isinstance(slot, dict), f"opcode 0x{_d.opcode:02X} mixes f-variant and non-variant defs"
        slot[_d.f_value] = _d
del _d, slot, _group


# --------------------------------------------------------------------------
# imm16 codecs -- one pair of (pack, unpack) functions per `imm_kind`.
#
# pack(mnemonic, names, values) -> 16-bit unsigned int   (strict: may raise)
# unpack(names, imm16) -> dict of {operand_name: value}  (lenient: never raises)
# --------------------------------------------------------------------------

def _pack_none(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    return 0


def _unpack_none(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {}


def _pack_simm16(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    name = names[0]
    v = values[name]
    if not (-32768 <= v <= 32767):
        raise EncodeError(f"{mnemonic}: operand '{name}' = {v} out of signed 16-bit range (-32768..32767)")
    return v & 0xFFFF


def _unpack_simm16(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {names[0]: sign_extend(imm, 16)}


def _pack_uimm16(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    name = names[0]
    v = values[name]
    if not (0 <= v <= 0xFFFF):
        raise EncodeError(f"{mnemonic}: operand '{name}' = {v} out of unsigned 16-bit range (0..65535)")
    return v & 0xFFFF


def _unpack_uimm16(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {names[0]: imm}


def _pack_uimm8(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    name = names[0]
    v = values[name]
    if not (0 <= v <= 0xFF):
        raise EncodeError(f"{mnemonic}: operand '{name}' = {v} out of unsigned 8-bit range (0..255)")
    return v & 0xFF


def _unpack_uimm8(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {names[0]: imm & 0xFF}


def _pack_uimm5(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    name = names[0]
    v = values[name]
    if not (0 <= v <= 31):
        raise EncodeError(f"{mnemonic}: operand '{name}' = {v} out of unsigned 5-bit range (0..31)")
    return v & 0x1F


def _unpack_uimm5(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {names[0]: imm & 0x1F}


def _pack_target(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    name = names[0]
    v = values[name]
    if not (0 <= v < MEM_WORDS):
        raise EncodeError(f"{mnemonic}: target word address {v} out of range 0..{MEM_WORDS - 1}")
    return v & 0xFFFF


def _unpack_target(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    # PC is only 10 bits wide (ISA.md 1.2); bits above that are unused by
    # hardware, mirroring the "fields hardware ignores" convention.
    return {names[0]: imm & (MEM_WORDS - 1)}


def _pack_bfe(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    pos = values["pos"]
    width = values["width"]
    if not (0 <= pos <= 31):
        raise EncodeError(f"{mnemonic}: pos {pos} out of range 0..31")
    if not (1 <= width <= 32):
        raise EncodeError(f"{mnemonic}: width {width} out of range 1..32")
    return (pos & 0x1F) | (((width - 1) & 0x1F) << 5)


def _unpack_bfe(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"pos": imm & 0x1F, "width": ((imm >> 5) & 0x1F) + 1}


def _pack_bbs(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    bit = values["bit"]
    off = values["off"]
    if not (0 <= bit <= 31):
        raise EncodeError(f"{mnemonic}: bit {bit} out of range 0..31")
    if not (-1024 <= off <= 1023):
        raise EncodeError(f"{mnemonic}: branch offset {off} out of signed 11-bit range (-1024..1023)")
    return (bit & 0x1F) | ((off & 0x7FF) << 5)


def _unpack_bbs(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"bit": imm & 0x1F, "off": sign_extend((imm >> 5) & 0x7FF, 11)}


def _pack_watch(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    pin = values["pin"]
    cond = values["cond"]
    enable = values["enable"]
    if not (0 <= pin <= 31):
        raise EncodeError(f"{mnemonic}: pin {pin} out of range 0..31")
    if not (0 <= cond <= 3):
        raise EncodeError(f"{mnemonic}: cond {cond} out of range 0..3")
    if enable not in (0, 1):
        raise EncodeError(f"{mnemonic}: enable {enable} must be 0 or 1")
    return (pin & 0x1F) | ((cond & 0x3) << 5) | ((enable & 1) << 7)


def _unpack_watch(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"pin": imm & 0x1F, "cond": (imm >> 5) & 0x3, "enable": (imm >> 7) & 1}


def _pack_waitp(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    # Same physical layout as WATCH, but WAITP is a one-shot: hardware
    # forces enable=1 internally regardless of bit 7 (ARCH.md section 6:
    # "on u_first write config from u_imm (enable = 1)"), so that bit is
    # unused by WAITP -- encoded 0, per the general "fields not used by an
    # instruction are encoded as 0" rule (ISA.md section 2), same as
    # encode_raw()'s packed-immediate spelling of WAITP would leave it.
    pin = values["pin"]
    cond = values["cond"]
    if not (0 <= pin <= 31):
        raise EncodeError(f"{mnemonic}: pin {pin} out of range 0..31")
    if not (0 <= cond <= 3):
        raise EncodeError(f"{mnemonic}: cond {cond} out of range 0..3")
    return (pin & 0x1F) | ((cond & 0x3) << 5)


def _unpack_waitp(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"pin": imm & 0x1F, "cond": (imm >> 5) & 0x3}


def _pack_nbits5(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    nbits = values["nbits"]
    if not (1 <= nbits <= 32):
        raise EncodeError(f"{mnemonic}: nbits {nbits} out of range 1..32")
    return (nbits - 1) & 0x1F


def _unpack_nbits5(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"nbits": (imm & 0x1F) + 1}


def _pack_n4(mnemonic: str, names: Tuple[str, ...], values: Dict[str, int]) -> int:
    n = values["n"]
    if not (1 <= n <= 8):
        raise EncodeError(f"{mnemonic}: n {n} out of range 1..8")
    return n & 0xF


def _unpack_n4(names: Tuple[str, ...], imm: int) -> Dict[str, int]:
    return {"n": imm & 0xF}


_PACK: Dict[str, Callable[[str, Tuple[str, ...], Dict[str, int]], int]] = {
    "none": _pack_none,
    "simm16": _pack_simm16,
    "uimm16": _pack_uimm16,
    "uimm8": _pack_uimm8,
    "uimm5": _pack_uimm5,
    "target": _pack_target,
    "bfe": _pack_bfe,
    "bbs": _pack_bbs,
    "watch": _pack_watch,
    "waitp": _pack_waitp,
    "nbits5": _pack_nbits5,
    "n4": _pack_n4,
}

_UNPACK: Dict[str, Callable[[Tuple[str, ...], int], Dict[str, int]]] = {
    "none": _unpack_none,
    "simm16": _unpack_simm16,
    "uimm16": _unpack_uimm16,
    "uimm8": _unpack_uimm8,
    "uimm5": _unpack_uimm5,
    "target": _unpack_target,
    "bfe": _unpack_bfe,
    "bbs": _unpack_bbs,
    "watch": _unpack_watch,
    "waitp": _unpack_waitp,
    "nbits5": _unpack_nbits5,
    "n4": _unpack_n4,
}

_REGISTER_FIELD_NAMES = ("rd", "rs", "rt")


def _imm_operand_names(d: InstrDef) -> Tuple[str, ...]:
    return tuple(n for n in d.operand_names if n not in ("rd", "rs", "rt", "u"))


# --------------------------------------------------------------------------
# Public encode / decode
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Decoded:
    """Result of :func:`decode`. Raw bit fields are always present;
    ``operands`` carries the semantically-decoded (signed/composite-unpacked)
    operand values keyed by the same names ``encode()`` accepts."""

    word: int
    opcode: int
    f: int
    rd: int
    rs: int
    rt: int
    imm: int  # raw 16-bit field, unsigned
    mnemonic: str
    illegal: bool
    operands: Dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, object]:
        return {
            "word": self.word,
            "opcode": self.opcode,
            "f": self.f,
            "rd": self.rd,
            "rs": self.rs,
            "rt": self.rt,
            "imm": self.imm,
            "mnemonic": self.mnemonic,
            "illegal": self.illegal,
            "operands": dict(self.operands),
        }


def encode(mnemonic: str, **operands: int) -> int:
    """Assemble one instruction into a 32-bit word.

    ``operands`` are keyword-only and must exactly match the mnemonic's
    ``operand_names`` (see ``OPCODE_TABLE`` / ``BY_MNEMONIC``); register
    operands ('rd'/'rs'/'rt') accept either an int 0..7 or a register
    name/alias string. Raises :class:`EncodeError` on any problem —
    unknown mnemonic, missing/extra operand, or an operand out of range.
    """
    key = mnemonic.strip().upper()
    d = BY_MNEMONIC.get(key)
    if d is None:
        raise EncodeError(f"unknown mnemonic {mnemonic!r}")

    provided = dict(operands)
    rd = rs = rt = 0
    f_bit = 0 if d.f_value is None else d.f_value

    if "rd" in d.operand_names:
        if "rd" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rd'")
        rd = resolve_register(provided.pop("rd"))
    if "rs" in d.operand_names:
        if "rs" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rs'")
        rs = resolve_register(provided.pop("rs"))
    if "rt" in d.operand_names:
        if "rt" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rt'")
        rt = resolve_register(provided.pop("rt"))
    if "u" in d.operand_names:
        if "u" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'u' (unit select)")
        u = provided.pop("u")
        if u not in (0, 1):
            raise EncodeError(f"{d.mnemonic}: unit select 'u' = {u!r} must be 0 or 1")
        f_bit = u

    imm_names = _imm_operand_names(d)
    imm_values: Dict[str, int] = {}
    for name in imm_names:
        if name not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand '{name}'")
        imm_values[name] = provided.pop(name)

    if provided:
        raise EncodeError(f"{d.mnemonic}: unexpected operand(s) {sorted(provided)}")

    imm16 = _PACK[d.imm_kind](d.mnemonic, imm_names, imm_values)
    if d.sub is not None:
        # SER/CRC/SYS group member: rt carries the sub-opcode, not a
        # register (none of these declare 'rt' in operand_names, so rt is
        # still 0 here -- override it).
        rt = d.sub

    word = (
        ((d.opcode & 0x3F) << 26)
        | ((rd & 0x7) << 23)
        | ((rs & 0x7) << 20)
        | ((rt & 0x7) << 17)
        | ((f_bit & 0x1) << 16)
        | (imm16 & 0xFFFF)
    )
    return word


def encode_raw(mnemonic: str, imm16: int, **reg_operands: int) -> int:
    """Like :func:`encode`, but the caller supplies the pre-packed 16-bit
    ``imm16`` field directly instead of the decomposed named operands.

    Used by the assembler for the "packed immediate" spelling that a few
    instructions accept as an alternative to their friendly decomposed
    operands (e.g. ``watch imm`` alongside ``watch pin, cond``; ``bfe rd,
    rs, imm`` alongside ``bfe rd, rs, pos, width``). Register/unit operands
    ('rd'/'rs'/'rt'/'u') are still passed by name and validated normally.
    """
    key = mnemonic.strip().upper()
    d = BY_MNEMONIC.get(key)
    if d is None:
        raise EncodeError(f"unknown mnemonic {mnemonic!r}")
    if not (0 <= imm16 <= 0xFFFF):
        raise EncodeError(f"{d.mnemonic}: packed immediate {imm16} out of range 0..65535")

    provided = dict(reg_operands)
    rd = rs = rt = 0
    f_bit = 0 if d.f_value is None else d.f_value

    if "rd" in d.operand_names:
        if "rd" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rd'")
        rd = resolve_register(provided.pop("rd"))
    if "rs" in d.operand_names:
        if "rs" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rs'")
        rs = resolve_register(provided.pop("rs"))
    if "rt" in d.operand_names:
        if "rt" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'rt'")
        rt = resolve_register(provided.pop("rt"))
    if "u" in d.operand_names:
        if "u" not in provided:
            raise EncodeError(f"{d.mnemonic}: missing operand 'u' (unit select)")
        u = provided.pop("u")
        if u not in (0, 1):
            raise EncodeError(f"{d.mnemonic}: unit select 'u' = {u!r} must be 0 or 1")
        f_bit = u
    if provided:
        raise EncodeError(f"{d.mnemonic}: unexpected operand(s) {sorted(provided)}")

    if d.sub is not None:
        rt = d.sub

    return (
        ((d.opcode & 0x3F) << 26)
        | ((rd & 0x7) << 23)
        | ((rs & 0x7) << 20)
        | ((rt & 0x7) << 17)
        | ((f_bit & 0x1) << 16)
        | (imm16 & 0xFFFF)
    )


def decode(word: int) -> Decoded:
    """Take a 32-bit word apart. Never raises -- unknown opcodes decode to
    ``mnemonic='NOP', illegal=True`` per ISA.md section 3."""
    word = mask32(word)
    op = (word >> 26) & 0x3F
    rd = (word >> 23) & 0x7
    rs = (word >> 20) & 0x7
    rt = (word >> 17) & 0x7
    f_bit = (word >> 16) & 0x1
    imm = word & 0xFFFF

    entry = _OPCODE_INDEX.get(op)
    if op in GROUP_OPCODES:
        # SER/CRC/SYS: entry is a dict keyed by the sub-opcode in rt; drill
        # down one more level before the usual f-variant handling below.
        entry = entry.get(rt) if entry is not None else None
    if entry is None:
        return Decoded(word, op, f_bit, rd, rs, rt, imm, mnemonic="NOP", illegal=True, operands={})

    if isinstance(entry, dict):
        d = entry.get(f_bit)
        if d is None:
            # Should not happen (both variants are always defined in the
            # table), but stay lenient rather than raise.
            return Decoded(word, op, f_bit, rd, rs, rt, imm, mnemonic="NOP", illegal=True, operands={})
    else:
        d = entry

    operand_values: Dict[str, int] = {}
    if "rd" in d.operand_names:
        operand_values["rd"] = rd
    if "rs" in d.operand_names:
        operand_values["rs"] = rs
    if "rt" in d.operand_names:
        operand_values["rt"] = rt
    if "u" in d.operand_names:
        operand_values["u"] = f_bit

    imm_names = _imm_operand_names(d)
    operand_values.update(_UNPACK[d.imm_kind](imm_names, imm))

    return Decoded(word, op, f_bit, rd, rs, rt, imm, d.mnemonic, False, operand_values)
