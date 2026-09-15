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
* ``f``     1 bit,  bit  [16]     (selects an instruction variant, or is a
                                   free "unit select" operand -- see below)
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
    never raises. An unrecognised opcode decodes to a ``Decoded`` with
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
    "EXT_OPCODE",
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
# SPEC BUG (see docs/spec/NOTES-toolchain.md for the full writeup): the op
# field is unambiguously 6 bits (ISA.md's own diagram; tempo_defs.vh's
# `IR_OP(ir) = ir[31:26]`; ARCH.md's tempo_core port `output reg [5:0]
# u_op`; tempo_top.v's `wire [5:0] u_op`), yet ISA.md section 3 assigns
# opcodes up to 0x56 to the serializer/CRC/host-FIFO groups. Groups 1-4
# (0x00-0x3F) alone already use 57 of the 64 values a 6-bit field can hold
# (7 gaps remain: 0x0F, 0x1B-0x1F, 0x2F -- 0x0F is MOV, explicitly "not a
# distinct opcode"). The 19 opcode-groups documented at 0x40-0x56 cannot be
# renumbered into that leftover space (7 slots for 19 needed) or into any
# 6-bit encoding at all: 76 distinct opcode identities do not fit in 64
# slots, even with zero gaps. tempo_top.v's own range checks
# (`u_op >= 6'h40`) inherit the same bug and cannot be synthesized as
# written. This is a real inconsistency in the given materials, not a
# matter of interpretation.
#
# Resolution implemented here: reserve the one genuinely-unused 6-bit op
# value, 0x2F, as an internal "extended opcode" escape. Instructions in the
# 0x40-0x56 range are encoded with opcode=EXT_OPCODE and carry a 5-bit
# `ext_tag` (0..18, one per opcode-group, assigned in ISA.md document
# order) packed into imm16 bits [15:11] -- bits every one of these 19
# instructions leaves unused in its documented encoding (the largest real
# immediate among them is an 8-bit mask). rd/rs/rt/f and imm16[10:0] keep
# their normal, per-instruction documented meaning; f is still available
# as SER's real unit-select 'u' operand or as the usual variant selector.
# This is entirely internal to this module: `encode()`/`decode()` still
# take/return plain mnemonics and operand names, so asm.py/disasm.py/iss.py
# need no awareness of it. The other 57 opcodes (0x00-0x3F) are completely
# unaffected and match tempo_defs.vh bit-for-bit.
# --------------------------------------------------------------------------

EXT_OPCODE = 0x2F


@dataclass(frozen=True)
class InstrDef:
    mnemonic: str
    opcode: int                 # 6-bit opcode as actually encoded (see
                                 # EXT_OPCODE note above: for escaped instrs
                                 # this is EXT_OPCODE, not their ISA.md label)
    fmt: str                    # documentation only: R / I / B / J / P / '-'
    f_value: Optional[int]      # 0 or 1 if this mnemonic fixes f (a variant
                                 # selector); None if f is the free 'u' operand
    operand_names: Tuple[str, ...]  # asm-syntax operand order
    imm_kind: str                # key into _PACK / _UNPACK
    doc: str = ""
    ext_tag: Optional[int] = None   # see EXT_OPCODE note; None for the 57
                                     # opcodes that fit directly in 6 bits
    doc_opcode: Optional[int] = None  # the ISA.md-documented opcode number,
                                       # for escaped instructions only (info)


# fmt: off
_TABLE_ROWS: List[InstrDef] = [
    # mnemonic   opcode  fmt f_value operands                          imm_kind   doc
    InstrDef("NOP",     0x00, "-", 0, (),                               "none",   "no operation"),
    InstrDef("ADD",     0x01, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs + rt"),
    InstrDef("SUB",     0x02, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs - rt"),
    InstrDef("AND",     0x03, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs & rt"),
    InstrDef("OR",      0x04, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs | rt"),
    InstrDef("XOR",     0x05, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs ^ rt"),
    InstrDef("SLL",     0x06, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs << rt[4:0]"),
    InstrDef("SRL",     0x07, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs >> rt[4:0] (logical)"),
    InstrDef("SRA",     0x08, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rs >> rt[4:0] (arithmetic)"),
    InstrDef("SLT",     0x09, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = (signed rs < signed rt)"),
    InstrDef("SLTU",    0x0A, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = (rs < rt unsigned)"),
    InstrDef("ROR",     0x0B, "R", 0, ("rd", "rs", "rt"),                "none",   "rd = rotate_right(rs, rt[4:0])"),
    InstrDef("BREV",    0x0C, "R", 0, ("rd", "rs"),                      "none",   "rd = bit_reverse32(rs)"),
    InstrDef("SEXT",    0x0D, "I", 0, ("rd", "rs", "bit"),                "uimm5",  "rd = sign-extend rs from bit `bit`"),
    InstrDef("BFE",     0x0E, "I", 0, ("rd", "rs", "pos", "width"),       "bfe",    "bit-field extract"),
    # 0x0F is not a real opcode (MOV is an assembler pseudo -- see asm.py).
    InstrDef("ADDI",    0x10, "I", 0, ("rd", "rs", "imm"),               "simm16", "rd = rs + simm16"),
    InstrDef("ANDI",    0x11, "I", 0, ("rd", "rs", "imm"),               "uimm16", "rd = rs & uimm16"),
    InstrDef("ORI",     0x12, "I", 0, ("rd", "rs", "imm"),               "uimm16", "rd = rs | uimm16"),
    InstrDef("XORI",    0x13, "I", 0, ("rd", "rs", "imm"),               "uimm16", "rd = rs ^ uimm16"),
    InstrDef("SLLI",    0x14, "I", 0, ("rd", "rs", "shamt"),             "uimm5",  "rd = rs << shamt"),
    InstrDef("SRLI",    0x15, "I", 0, ("rd", "rs", "shamt"),             "uimm5",  "rd = rs >> shamt (logical)"),
    InstrDef("SRAI",    0x16, "I", 0, ("rd", "rs", "shamt"),             "uimm5",  "rd = rs >> shamt (arithmetic)"),
    InstrDef("LUI",     0x17, "I", 0, ("rd", "imm"),                     "uimm16", "rd = uimm16 << 16"),
    InstrDef("SLTI",    0x18, "I", 0, ("rd", "rs", "imm"),               "simm16", "rd = (signed rs < simm16)"),
    InstrDef("SLTIU",   0x19, "I", 0, ("rd", "rs", "imm"),               "simm16", "rd = (rs < sext(simm16) unsigned)"),
    InstrDef("RORI",    0x1A, "I", 0, ("rd", "rs", "shamt"),             "uimm5",  "rd = rotate_right(rs, shamt)"),
    InstrDef("BEQ",     0x20, "B", 0, ("rs", "rt", "off"),               "simm16", "if rs == rt: PC += 1+off"),
    InstrDef("BNE",     0x21, "B", 0, ("rs", "rt", "off"),               "simm16", "if rs != rt"),
    InstrDef("BLT",     0x22, "B", 0, ("rs", "rt", "off"),               "simm16", "if signed rs < rt"),
    InstrDef("BGE",     0x23, "B", 0, ("rs", "rt", "off"),               "simm16", "if signed rs >= rt"),
    InstrDef("BLTU",    0x24, "B", 0, ("rs", "rt", "off"),               "simm16", "if rs < rt unsigned"),
    InstrDef("BGEU",    0x25, "B", 0, ("rs", "rt", "off"),               "simm16", "if rs >= rt unsigned"),
    InstrDef("J",       0x26, "J", 0, ("target",),                      "target", "PC = target"),
    InstrDef("JAL",     0x27, "J", 0, ("rd", "target"),                  "target", "rd = PC+1; PC = target"),
    InstrDef("JR",      0x28, "R", 0, ("rs",),                          "none",   "PC = rs[9:0]"),
    InstrDef("JALR",    0x29, "R", 0, ("rd", "rs"),                      "none",   "rd = PC+1; PC = rs[9:0]"),
    InstrDef("DJNZ",    0x2A, "B", 0, ("rd", "off"),                     "simm16", "rd -= 1; if rd != 0: PC += 1+off"),
    InstrDef("BTO",     0x2B, "B", 0, ("off",),                         "simm16", "branch if TO flag set"),
    InstrDef("BNTO",    0x2B, "B", 1, ("off",),                         "simm16", "branch if TO flag clear"),
    InstrDef("BBS",     0x2C, "B", 0, ("rs", "bit", "off"),              "bbs",    "branch if rs[bit] == 1"),
    InstrDef("BBC",     0x2D, "B", 0, ("rs", "bit", "off"),              "bbs",    "branch if rs[bit] == 0"),
    InstrDef("HALT",    0x2E, "I", 0, ("imm",),                         "uimm8",  "halt; imm visible as HALTCODE"),
    InstrDef("LW",      0x30, "I", 0, ("rd", "rs", "imm"),               "simm16", "rd = mem32[(rs+simm16) & ~3]"),
    InstrDef("SW",      0x31, "I", 0, ("rt", "rs", "imm"),               "simm16", "mem32[(rs+simm16) & ~3] = rt"),
    InstrDef("LB",      0x32, "I", 0, ("rd", "rs", "imm"),               "simm16", "rd = zero-extended byte"),
    InstrDef("SB",      0x33, "I", 0, ("rt", "rs", "imm"),               "simm16", "byte store of rt[7:0]"),
    InstrDef("INP",     0x34, "R", 0, ("rd",),                          "none",   "rd = PINS[23:0]"),
    InstrDef("INT",     0x35, "R", 0, ("rd", "rs"),                      "none",   "rd = PINS sampled at TIME == rs"),
    InstrDef("OUTP",    0x36, "P", 0, ("rs", "mask"),                    "uimm16", "POUT = (POUT & ~mask) | (rs & mask)"),
    InstrDef("OUTT",    0x37, "P", 0, ("rs", "rt", "mask"),               "uimm16", "as OUTP, at TIME == rt"),
    InstrDef("SETP",    0x38, "P", 0, ("mask",),                        "uimm16", "POUT |= mask"),
    InstrDef("SETPT",   0x38, "P", 1, ("rt", "mask"),                    "uimm16", "POUT |= mask at TIME == rt"),
    InstrDef("CLRP",    0x39, "P", 0, ("mask",),                        "uimm16", "POUT &= ~mask"),
    InstrDef("CLRPT",   0x39, "P", 1, ("rt", "mask"),                    "uimm16", "POUT &= ~mask at TIME == rt"),
    InstrDef("PINCFG",  0x3A, "R", 0, ("rs",),                          "none",   "{OD,DIR} = rs[15:0]"),
    InstrDef("RDTIME",  0x3B, "R", 0, ("rd",),                          "none",   "rd = TIME"),
    InstrDef("WAITT",   0x3C, "I", 0, ("rs", "imm"),                     "simm16", "block until TIME reaches rs+simm16"),
    InstrDef("WATCH",   0x3D, "I", 0, ("pin", "cond", "enable"),          "watch",  "configure watcher"),
    InstrDef("WAITE",   0x3E, "R", 0, ("rd", "rs"),                      "none",   "block for watcher event"),
    InstrDef("WAITP",   0x3F, "I", 0, ("rd", "rs", "pin", "cond"),        "waitp",  "one-shot WATCH+WAITE+disable"),
    # The 19 opcode-groups below are documented at 0x40-0x56, which does not
    # fit in the 6-bit op field -- see the EXT_OPCODE note above. `opcode`
    # is EXT_OPCODE for all of them; `doc_opcode` records ISA.md's original
    # (unencodable) label and `ext_tag` (0..18, document order) is the real
    # discriminator, packed into imm16[15:11] by encode()/decode().
    InstrDef("SCFG",    EXT_OPCODE, "R", None, ("u", "rs"),             "none",   "serializer u config = rs", ext_tag=0, doc_opcode=0x40),
    InstrDef("SPER",    EXT_OPCODE, "R", None, ("u", "rs"),             "none",   "serializer u period = rs", ext_tag=1, doc_opcode=0x41),
    InstrDef("SSTART",  EXT_OPCODE, "R", None, ("u", "rs"),             "none",   "anchor timeline at t0=rs, start", ext_tag=2, doc_opcode=0x42),
    InstrDef("SOUT",    EXT_OPCODE, "I", None, ("u", "rs", "nbits"),     "nbits5", "queue nbits of rs for TX", ext_tag=3, doc_opcode=0x43),
    InstrDef("SIN",     EXT_OPCODE, "I", None, ("rd", "u", "nbits"),     "nbits5", "arm/receive nbits into rd", ext_tag=4, doc_opcode=0x44),
    InstrDef("SSTAT",   EXT_OPCODE, "R", None, ("rd", "u"),             "none",   "rd = serializer status", ext_tag=5, doc_opcode=0x45),
    InstrDef("SSTOP",   EXT_OPCODE, "R", None, ("u",),                 "none",   "stop serializer u", ext_tag=6, doc_opcode=0x46),
    InstrDef("CRCCFG",  EXT_OPCODE, "R", 0, ("rs",),                   "none",   "CRC config = rs", ext_tag=7, doc_opcode=0x48),
    InstrDef("CRCINIT", EXT_OPCODE, "R", 0, ("rs",),                   "none",   "CRC value = rs", ext_tag=8, doc_opcode=0x49),
    InstrDef("CRCPOLY", EXT_OPCODE, "R", 0, ("rs",),                   "none",   "CRC polynomial = rs", ext_tag=9, doc_opcode=0x4A),
    InstrDef("CRCFEED", EXT_OPCODE, "I", 0, ("rs", "n"),                "n4",     "feed n bits of rs", ext_tag=10, doc_opcode=0x4B),
    InstrDef("CRCRD",   EXT_OPCODE, "R", 0, ("rd",),                   "none",   "rd = current CRC value", ext_tag=11, doc_opcode=0x4C),
    InstrDef("PUSH",    EXT_OPCODE, "R", 0, ("rs",),                   "none",   "push rs to C2H FIFO (blocking)", ext_tag=12, doc_opcode=0x50),
    InstrDef("PUSHNB",  EXT_OPCODE, "R", 1, ("rs",),                   "none",   "push rs to C2H FIFO (non-blocking)", ext_tag=12, doc_opcode=0x50),
    InstrDef("POP",     EXT_OPCODE, "R", 0, ("rd",),                   "none",   "pop H2C FIFO into rd (blocking)", ext_tag=13, doc_opcode=0x51),
    InstrDef("POPNB",   EXT_OPCODE, "R", 1, ("rd",),                   "none",   "pop H2C FIFO into rd (non-blocking)", ext_tag=13, doc_opcode=0x51),
    InstrDef("SIGSET",  EXT_OPCODE, "I", 0, ("mask",),                 "uimm8",  "set signal flags", ext_tag=14, doc_opcode=0x52),
    InstrDef("SIGCLR",  EXT_OPCODE, "I", 0, ("mask",),                 "uimm8",  "clear signal flags", ext_tag=15, doc_opcode=0x53),
    InstrDef("WAITSIG", EXT_OPCODE, "I", 0, ("mask",),                 "uimm8",  "block until any flag set", ext_tag=16, doc_opcode=0x54),
    InstrDef("WAITSIGC",EXT_OPCODE, "I", 1, ("mask",),                 "uimm8",  "as WAITSIG, clears them atomically", ext_tag=16, doc_opcode=0x54),
    InstrDef("IRQ",     EXT_OPCODE, "I", 0, ("mask",),                 "uimm8",  "set host flags", ext_tag=17, doc_opcode=0x55),
    InstrDef("RDSTAT",  EXT_OPCODE, "R", 0, ("rd",),                   "none",   "rd = thread status word", ext_tag=18, doc_opcode=0x56),
    InstrDef("RDSTATC", EXT_OPCODE, "R", 1, ("rd",),                   "none",   "as RDSTAT, clears sticky LATE", ext_tag=18, doc_opcode=0x56),
]
# fmt: on

OPCODE_TABLE: Tuple[InstrDef, ...] = tuple(_TABLE_ROWS)
BY_MNEMONIC: Dict[str, InstrDef] = {d.mnemonic: d for d in OPCODE_TABLE}

# Opcode -> InstrDef, or -> {0: InstrDef, 1: InstrDef} when f selects between
# two distinct mnemonics sharing one opcode (e.g. SETP/SETPT). Instructions
# with ext_tag set (see EXT_OPCODE above) are indexed separately by tag
# rather than here by opcode, since they all share opcode == EXT_OPCODE.
_OPCODE_INDEX: Dict[int, object] = {}
_EXT_TAG_INDEX: Dict[int, object] = {}
for _d in OPCODE_TABLE:
    if _d.ext_tag is not None:
        assert _d.opcode == EXT_OPCODE, f"{_d.mnemonic}: ext_tag set but opcode != EXT_OPCODE"
        _index, _key = _EXT_TAG_INDEX, _d.ext_tag
    else:
        _index, _key = _OPCODE_INDEX, _d.opcode
    if _d.f_value is None:
        _index[_key] = _d
    else:
        slot = _index.setdefault(_key, {})
        assert isinstance(slot, dict), f"{_d.mnemonic}: opcode/tag mixes f-variant and non-variant defs"
        slot[_d.f_value] = _d
del _d, _index, _key, slot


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
    # Same physical layout as WATCH, but WAITP is a one-shot: the enable bit
    # is forced to 1 (ARCH.md section 6: "on u_first write config from
    # u_imm (enable = 1)") -- the assembler does not expose it as an operand.
    pin = values["pin"]
    cond = values["cond"]
    if not (0 <= pin <= 31):
        raise EncodeError(f"{mnemonic}: pin {pin} out of range 0..31")
    if not (0 <= cond <= 3):
        raise EncodeError(f"{mnemonic}: cond {cond} out of range 0..3")
    return (pin & 0x1F) | ((cond & 0x3) << 5) | (1 << 7)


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
    if d.ext_tag is not None:
        # See EXT_OPCODE note: pack the escape tag into imm16[15:11]. Every
        # escaped instruction's imm_kind fits in imm16[7:0], so this can
        # never collide with the packer's own output.
        imm16 = (imm16 & 0x07FF) | ((d.ext_tag & 0x1F) << 11)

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

    if d.ext_tag is not None:
        imm16 = (imm16 & 0x07FF) | ((d.ext_tag & 0x1F) << 11)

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

    if op == EXT_OPCODE:
        # See EXT_OPCODE note: the real discriminator is the 5-bit tag in
        # imm[15:11], not (op, f) alone.
        entry = _EXT_TAG_INDEX.get((imm >> 11) & 0x1F)
    else:
        entry = _OPCODE_INDEX.get(op)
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
