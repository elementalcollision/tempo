"""A fast assembler for the language test/cosim/gen.py emits.

``tools.tempo.asm`` is the reference: general, two-pass, and about 1.3 ms per
two-thread generated program. This module assembles the same text roughly an
order of magnitude faster and returns the *identical* word list, or raises
:class:`Unsupported` (the caller then falls back to ``tools.tempo.asm``) for
anything it does not handle exactly, including every input on which the
reference raises ``AsmError``. It never returns words where the reference
would fail.

Design
------
* Each source line is turned into an *action* that depends only on the line's
  text, so actions are cached per process (``_CACHE``, raw line -> action):
  a generator emits the same ``nop`` / ``add r1, r2, r3`` / ``L7:`` /
  ``beq r1, r2, L3`` lines over and over. Actions: a constant word (tuple) for
  anything position independent, a label definition, a fix-up (branch offset,
  BBS/BBC offset, J/JAL/CALL target, ``li rd, (L >> 2)``), ``.org``.
* One pass over the lines places words into segments (one per ``.org``),
  defines labels at byte addresses (as asm.py does) and records fix-ups, which
  are resolved at the end once every label is known -- asm.py's pass 2.
* ``li`` with a label expression reproduces asm.py's pass-1 sizing: 1 word if
  the label is already defined when the line is reached (value known), else
  the conservative 2-word LUI/ORI form even though the value would fit.
* Parsing a line (cache miss) mirrors asm.py's tokenizing: comment cut at the
  first ``;`` / ``#``, ``_LABEL_RE``, head = first whitespace-delimited token,
  operands split on top-level commas and stripped, register names through
  ``isa.REGISTERS`` (case-insensitive), immediates restricted to a plain
  (optionally signed) decimal / hex literal, symbols restricted to bare
  identifiers or ``(IDENT >> N)``. Any other expression, directive or syntax
  raises Unsupported. Encodings are table-driven from ``isa.BY_MNEMONIC`` with
  the same range checks as ``isa.encode`` / ``encode_raw``, and the
  mnemonic/arity dispatch follows ``asm.encode_instruction``
  (pseudo-instructions, memory operands, the special short forms, generic).
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

from .paths import ROOT  # noqa: F401  (tools.tempo importable)
from tools.tempo import isa                                  # noqa: E402
from tools.tempo import asm as _asm                          # noqa: E402

__all__ = ["Unsupported", "assemble", "assemble_two"]

MEM_WORDS = isa.MEM_WORDS


class Unsupported(Exception):
    """The fast path does not handle this text exactly (or the reference
    assembler would reject it): use tools.tempo.asm instead."""


# --------------------------------------------------------------------------
# actions (first element is the kind)
# --------------------------------------------------------------------------
K_WORDS = 0      # (K_WORDS, w0, w1, ...)             constant words
K_EMPTY = 1      # (K_EMPTY,)                         blank / comment only
K_LABEL = 2      # (K_LABEL, name)
K_FIX = 3        # (K_FIX, kind, base_word, label)    one word patched at the end
K_LILAB = 4      # (K_LILAB, rd, label, shift)        li rd, (label >> shift)
K_ORG = 5        # (K_ORG, word_address)
K_LABSTMT = 6    # (K_LABSTMT, name, action)          "label: statement"

F_OFF16 = 0      # simm16 word offset target - (pc + 1) in imm16
F_BBS = 1        # signed 11-bit offset in imm16[15:5] (bit already in the base word)
F_TGT = 2        # absolute word address 0..MEM_WORDS-1 in imm16

_IDENT_RE = re.compile(r"[A-Za-z_.$][A-Za-z0-9_.$]*\Z")
_SHIFT_RE = re.compile(r"\(\s*([A-Za-z_.$][A-Za-z0-9_.$]*)\s*>>\s*([0-9]{1,3})\s*\)\Z")
_NUM_RE = re.compile(r"([+-]?)\s*(?:0[xX]([0-9A-Fa-f]{1,40})|([0-9]{1,40}))\Z")
_LABEL_RE = _asm._LABEL_RE
_MEM_BRACKET_RE = _asm._MEM_BRACKET_RE
_MEM_INNER_RE = _asm._MEM_INNER_RE
_MEM_PAREN_RE = _asm._MEM_PAREN_RE

_REG: Dict[str, int] = dict(isa.REGISTERS)


def _reg(t: str) -> int:
    r = _REG.get(t)
    if r is None:
        r = _REG.get(t.lower())
        if r is None:
            raise Unsupported(f"register {t!r}")
    return r


def _num(t: str) -> int:
    """A literal the asm.py expression evaluator gives the same value for:
    [+|-] (decimal | 0x hex), whitespace allowed after the sign."""
    if t.isdigit() and len(t) <= 40:
        return int(t)
    m = _NUM_RE.match(t)
    if m is None:
        raise Unsupported(f"expression {t!r}")
    s, h, d = m.groups()
    v = int(h, 16) if h is not None else int(d)
    return -v if s == "-" else v


def _label(t: str) -> str:
    if _IDENT_RE.match(t) is None:
        raise Unsupported(f"label operand {t!r}")
    return t


def _split(rest: str) -> List[str]:
    """asm._split_top_level(rest, ',') for a non-empty, quote-free rest."""
    parts = rest.split(",")
    if "(" in rest or "[" in rest or ")" in rest or "]" in rest:
        for p in parts:
            if p.count("(") + p.count("[") != p.count(")") + p.count("]"):
                # a comma inside brackets: the reference's own splitter
                return _asm._split_top_level(rest, ",")
    return [p.strip() for p in parts]


# --------------------------------------------------------------------------
# immediate packers: values -> imm16, same range checks as isa._pack_*
# --------------------------------------------------------------------------

def _chk(ok: bool, what: str) -> None:
    if not ok:
        raise Unsupported(what)


def _p_simm16(v):
    _chk(-32768 <= v <= 32767, "simm16")
    return v & 0xFFFF


def _p_uimm16(v):
    _chk(0 <= v <= 0xFFFF, "uimm16")
    return v


def _p_uimm8(v):
    _chk(0 <= v <= 0xFF, "uimm8")
    return v


def _p_uimm5(v):
    _chk(0 <= v <= 31, "uimm5")
    return v


def _p_bfe(pos, width):
    _chk(0 <= pos <= 31 and 1 <= width <= 32, "bfe")
    return pos | ((width - 1) << 5)


def _p_watch(pin, cond, enable):
    _chk(0 <= pin <= 31 and 0 <= cond <= 3 and enable in (0, 1), "watch")
    return pin | (cond << 5) | (enable << 7)


def _p_waitp(pin, cond):
    _chk(0 <= pin <= 31 and 0 <= cond <= 3, "waitp")
    return pin | (cond << 5)


def _p_nbits5(n):
    _chk(1 <= n <= 32, "nbits")
    return n - 1


def _p_n4(n):
    _chk(1 <= n <= 8, "n4")
    return n


_PACKERS = {"none": lambda: 0, "simm16": _p_simm16, "uimm16": _p_uimm16, "uimm8": _p_uimm8, "uimm5": _p_uimm5,
            "bfe": _p_bfe, "watch": _p_watch, "waitp": _p_waitp, "nbits5": _p_nbits5, "n4": _p_n4}
_REG_SHIFT = {"rd": 23, "rs": 20, "rt": 17}


def _base(d: isa.InstrDef) -> int:
    f = 0 if d.f_value is None else d.f_value
    rt = 0 if d.sub is None else d.sub
    return (d.opcode << 26) | (rt << 17) | (f << 16)


def _base_of(mn: str) -> int:
    return _base(isa.BY_MNEMONIC[mn])


# --------------------------------------------------------------------------
# instruction handlers: operand texts -> action
# --------------------------------------------------------------------------

def _make_generic(d: isa.InstrDef):
    """asm._encode_generic + isa.encode for mnemonic `d`."""
    names = d.operand_names
    n = len(names)
    base = _base(d)
    kind = d.imm_kind

    if kind in ("none",) and all(x in _REG_SHIFT for x in names):
        shifts = [_REG_SHIFT[x] for x in names]
        if n == 3:
            s0, s1, s2 = shifts

            def h(ops):
                if len(ops) != 3:
                    raise Unsupported("arity")
                return (K_WORDS, base | (_reg(ops[0]) << s0) | (_reg(ops[1]) << s1) | (_reg(ops[2]) << s2))
            return h
        if n == 2:
            s0, s1 = shifts

            def h(ops):
                if len(ops) != 2:
                    raise Unsupported("arity")
                return (K_WORDS, base | (_reg(ops[0]) << s0) | (_reg(ops[1]) << s1))
            return h
        if n == 1:
            s0 = shifts[0]

            def h(ops):
                if len(ops) != 1:
                    raise Unsupported("arity")
                return (K_WORDS, base | (_reg(ops[0]) << s0))
            return h
        # n == 0

        def h(ops):
            if ops:
                raise Unsupported("arity")
            return (K_WORDS, base)
        return h

    if kind in ("simm16", "uimm16", "uimm8", "uimm5") and names[-1] not in ("off", "target") \
            and all(x in _REG_SHIFT for x in names[:-1]) and "u" not in names:
        shifts = [_REG_SHIFT[x] for x in names[:-1]]
        pack = _PACKERS[kind]

        def h(ops):
            if len(ops) != n:
                raise Unsupported("arity")
            w = base
            for s, t in zip(shifts, ops):
                w |= _reg(t) << s
            return (K_WORDS, w | pack(_num(ops[-1])))
        return h

    # everything else: operand by operand
    fix = None
    if "off" in names:
        fix = F_BBS if kind == "bbs" else F_OFF16
        assert names[-1] == "off"
    elif "target" in names:
        fix = F_TGT
        assert names[-1] == "target"

    def h(ops):
        if len(ops) != n:
            raise Unsupported("arity")
        w = base
        imms = []
        lab = None
        for name, t in zip(names, ops):
            s = _REG_SHIFT.get(name)
            if s is not None:
                w |= _reg(t) << s
            elif name == "u":
                u = _num(t)
                _chk(u in (0, 1), "u")
                w |= u << 16
            elif name == "off" or name == "target":
                lab = _label(t)
            else:
                imms.append(_num(t))
        if fix is None:
            return (K_WORDS, w | _PACKERS[kind](*imms))
        if fix == F_BBS:
            (bit,) = imms
            _chk(0 <= bit <= 31, "bbs bit")
            w |= bit
        return (K_FIX, fix, w, lab)
    return h


def _h_li(ops):
    if len(ops) != 2:
        raise Unsupported("arity")
    rd = _reg(ops[0])
    t = ops[1]
    m = _SHIFT_RE.match(t)
    if m is not None:
        return (K_LILAB, rd, m.group(1), int(m.group(2)))
    if _IDENT_RE.match(t) is not None:
        return (K_LILAB, rd, t, 0)
    return (K_WORDS,) + tuple(_li_words(rd, _num(t), None))


_ADDI = _base_of("ADDI")
_ORI = _base_of("ORI")
_LUI = _base_of("LUI")


def _li_words(rd: int, v: int, force2) -> List[int]:
    """asm._li_words (pass-1 size = asm._li_word_count(v) unless force2)."""
    if not (-0x80000000 <= v <= 0xFFFFFFFF):
        raise Unsupported("li range")
    u = v & 0xFFFFFFFF
    if not force2:
        if -32768 <= v <= 32767:
            return [_ADDI | (rd << 23) | (v & 0xFFFF)]
        if u <= 0xFFFF:
            return [_ORI | (rd << 23) | u]
    return [_LUI | (rd << 23) | (u >> 16), _ORI | (rd << 23) | (rd << 20) | (u & 0xFFFF)]


def _pseudo_rr(fn):
    def h(ops):
        if len(ops) != 2:
            raise Unsupported("arity")
        return (K_WORDS,) + fn(_reg(ops[0]), _reg(ops[1]))
    return h


def _pseudo_r(fn):
    def h(ops):
        if len(ops) != 1:
            raise Unsupported("arity")
        return (K_WORDS,) + fn(_reg(ops[0]))
    return h


_ADD, _SUB, _BEQ, _BNE, _JAL, _JR = (_base_of(x) for x in ("ADD", "SUB", "BEQ", "BNE", "JAL", "JR"))


def _h_b(ops):
    if len(ops) != 1:
        raise Unsupported("arity")
    return (K_FIX, F_OFF16, _BEQ, _label(ops[0]))


def _h_bz_bnz(base):
    def h(ops):
        if len(ops) != 2:
            raise Unsupported("arity")
        return (K_FIX, F_OFF16, base | (_reg(ops[0]) << 20), _label(ops[1]))
    return h


def _h_call(ops):
    if len(ops) != 1:
        raise Unsupported("arity")
    return (K_FIX, F_TGT, _JAL | (7 << 23), _label(ops[0]))


def _h_ret(ops):
    if ops:
        raise Unsupported("arity")
    return (K_WORDS, _JR | (7 << 20))


def _h_mem(gen):
    """asm: LW/SW/LB/SB reg, [rs +/- imm] | imm(rs) -> generic (reg, rs, imm)."""
    def h(ops):
        if len(ops) != 2:
            raise Unsupported("arity")
        t = ops[1]
        m = _MEM_BRACKET_RE.match(t)
        if m is not None:
            mm = _MEM_INNER_RE.match(m.group(1).strip())
            if mm is None:
                raise Unsupported("mem operand")
            rs, imm = mm.group(1), (mm.group(2) if mm.group(2) else "0")
        else:
            m = _MEM_PAREN_RE.match(t)
            if m is None:
                raise Unsupported("mem operand")
            rs, imm = m.group(2), (m.group(1).strip() or "0")
        return gen([ops[0], rs.strip(), imm.strip()])
    return h


def _with_special(n_special: Dict[int, object], gen):
    """asm._encode_special for the arities in `n_special`, else generic."""
    def h(ops):
        f = n_special.get(len(ops))
        return f(ops) if f is not None else gen(ops)
    return h


def _raw(mn: str, regs: Tuple[str, ...]):
    """encode_raw(mn, imm16, **regs) with the packed immediate last."""
    base = _base_of(mn)
    shifts = [_REG_SHIFT[x] for x in regs]

    def f(ops):
        w = base
        for s, t in zip(shifts, ops):
            w |= _reg(t) << s
        v = _num(ops[-1])
        _chk(0 <= v <= 0xFFFF, "packed imm16")
        return (K_WORDS, w | v)
    return f


def _build_handlers():
    H = {}
    gen = {mn: _make_generic(d) for mn, d in isa.BY_MNEMONIC.items()}
    H.update(gen)
    # asm.encode_instruction order: WAIT error, HALT with no operand, pseudos,
    # memory ops, unknown mnemonic, special forms, generic.
    H.pop("WAIT", None)
    halt_gen = gen["HALT"]
    H["HALT"] = lambda ops: (K_WORDS, _base_of("HALT")) if not ops else halt_gen(ops)
    H["LI"] = _h_li
    H["MOV"] = _pseudo_rr(lambda rd, rs: (_ADD | (rd << 23) | (rs << 20),))
    H["NOT"] = _pseudo_rr(lambda rd, rs: (_SUB | (rd << 23) | (rs << 17), _ADDI | (rd << 23) | (rd << 20) | 0xFFFF))
    H["NEG"] = _pseudo_rr(lambda rd, rs: (_SUB | (rd << 23) | (rs << 17),))
    H["INC"] = _pseudo_r(lambda rd: (_ADDI | (rd << 23) | (rd << 20) | 1,))
    H["DEC"] = _pseudo_r(lambda rd: (_ADDI | (rd << 23) | (rd << 20) | 0xFFFF,))
    H["B"] = _h_b
    H["BZ"] = _h_bz_bnz(_BEQ)
    H["BNZ"] = _h_bz_bnz(_BNE)
    H["CALL"] = _h_call
    H["RET"] = _h_ret
    for mn in ("LW", "SW", "LB", "SB"):
        H[mn] = _h_mem(gen[mn])

    def jal1(ops):
        return (K_FIX, F_TGT, _JAL | (7 << 23), _label(ops[0]))

    def waitt1(ops):
        return (K_WORDS, _base_of("WAITT") | (_reg(ops[0]) << 20))

    def watch2(ops):
        return (K_WORDS, _base_of("WATCH") | _p_watch(_num(ops[0]), _num(ops[1]), 1))

    H["JAL"] = _with_special({1: jal1}, gen["JAL"])
    H["WAITT"] = _with_special({1: waitt1}, gen["WAITT"])
    H["BFE"] = _with_special({3: _raw("BFE", ("rd", "rs"))}, gen["BFE"])
    H["WATCH"] = _with_special({1: _raw("WATCH", ()), 2: watch2}, gen["WATCH"])
    H["WAITP"] = _with_special({3: _raw("WAITP", ("rd", "rs"))}, gen["WAITP"])
    return H


_HANDLERS = _build_handlers()


# --------------------------------------------------------------------------
# line -> action
# --------------------------------------------------------------------------

def _parse_stmt(text: str):
    """A comment-free, stripped, label-free, non-empty statement."""
    parts = text.split(None, 1)
    head = parts[0]
    rest = parts[1].strip() if len(parts) == 2 else ""
    if head[0] == ".":
        d = head.lower()
        if d == ".org":
            if not rest:
                raise Unsupported(".org without operand")
            v = _num(rest)
            _chk(0 <= v * 4 < MEM_WORDS * 4, ".org range")
            return (K_ORG, v)
        if d == ".word":
            if not rest:
                raise Unsupported(".word without operand")
            return (K_WORDS,) + tuple(_num(p) & 0xFFFFFFFF for p in _split(rest))
        raise Unsupported(f"directive {head!r}")
    h = _HANDLERS.get(head.upper())
    if h is None:
        raise Unsupported(f"mnemonic {head!r}")
    return h(_split(rest) if rest else [])


def _parse_line(line: str):
    if not line.isascii() or '"' in line or "'" in line:
        raise Unsupported("quotes or non-ASCII")
    text = line.partition(";")[0]
    if "#" in text:
        text = text.partition("#")[0]
    text = text.strip()
    if not text:
        return (K_EMPTY,)
    if ":" in text:
        m = _LABEL_RE.match(text)
        if m is not None:
            name = m.group(1)
            text = m.group(2).strip()
            if not text:
                return (K_LABEL, name)
            return (K_LABSTMT, name, _parse_stmt(text))
    return _parse_stmt(text)


_CACHE: Dict[str, tuple] = {}
_CACHE_MAX = 1 << 18


def _action(line: str):
    a = _parse_line(line)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[line] = a
    return a


# --------------------------------------------------------------------------
# the pass
# --------------------------------------------------------------------------

class _State:
    __slots__ = ("segs", "base", "cur", "syms", "fix")

    def __init__(self):
        self.cur: List[int] = []
        self.base = 0
        self.segs = [[0, self.cur]]      # [base word, words]
        self.syms: Dict[str, int] = {}   # label -> byte address
        self.fix: list = []              # (words, index, pc, action)


def _run(lines, st: _State) -> None:
    get = _CACHE.get
    cur = st.cur
    append = cur.append
    extend = cur.extend
    base = st.base
    syms = st.syms
    fix = st.fix
    for line in lines:
        a = get(line)
        if a is None:
            a = _action(line)
        k = a[0]
        if k == 0:                              # K_WORDS
            if len(a) == 2:
                append(a[1])
            else:
                extend(a[1:])
            continue
        if k == 1:                              # K_EMPTY
            continue
        if k == 2:                              # K_LABEL
            name = a[1]
            if name in syms:
                raise Unsupported(f"label {name!r} redefined")
            syms[name] = (base + len(cur)) << 2
            continue
        label = None
        if k == 6:                              # K_LABSTMT: sized before the label is defined
            label = a[1]
            a = a[2]
            k = a[0]
            if k == 0:
                if label in syms:
                    raise Unsupported(f"label {label!r} redefined")
                syms[label] = (base + len(cur)) << 2
                extend(a[1:])
                continue
        if k == 3:                              # K_FIX
            fix.append((cur, len(cur), base + len(cur), a))
            append(0)
        elif k == 4:                            # K_LILAB (asm pass-1 sizing)
            rd, name, sh = a[1], a[2], a[3]
            if name in syms:
                if label is not None and label in syms:
                    raise Unsupported(f"label {label!r} redefined")
                if label is not None:
                    syms[label] = (base + len(cur)) << 2
                    label = None
                extend(_li_words(rd, syms[name] >> sh, False))
            else:
                fix.append((cur, len(cur), base + len(cur), a))
                append(0)
                append(0)
                if label is not None:           # defined after sizing, at the start address
                    if label in syms:
                        raise Unsupported(f"label {label!r} redefined")
                    syms[label] = (base + len(cur) - 2) << 2
                    label = None
                continue
        elif k == 5:                            # K_ORG
            if base + len(cur) > MEM_WORDS:
                raise Unsupported("program exceeds memory")
            base = a[1]
            cur = []
            append = cur.append
            extend = cur.extend
            st.segs.append([base, cur])
        elif k == 1:
            pass
        else:
            raise Unsupported("internal: action")
        if label is not None:
            # K_FIX / K_ORG / K_EMPTY after a label: start address is the
            # statement's (the new cursor for .org)
            if label in syms:
                raise Unsupported(f"label {label!r} redefined")
            if k == 3:
                syms[label] = (base + len(cur) - 1) << 2
            else:
                syms[label] = (base + len(cur)) << 2
    if base + len(cur) > MEM_WORDS:
        raise Unsupported("program exceeds memory")
    st.cur = cur
    st.base = base


def _resolve(st: _State, fixes) -> None:
    syms = st.syms
    for words, i, pc, a in fixes:
        if a[0] == K_LILAB:
            v = syms.get(a[2])
            if v is None:
                raise Unsupported(f"undefined label {a[2]!r}")
            words[i:i + 2] = _li_words(a[1], v >> a[3], True)
            continue
        _, kind, w, name = a
        tb = syms.get(name)
        if tb is None:
            raise Unsupported(f"undefined label {name!r}")
        if tb & 3:
            raise Unsupported("unaligned label")
        tw = tb >> 2
        if kind == F_OFF16:
            off = tw - (pc + 1)
            _chk(-32768 <= off <= 32767, "branch offset")
            words[i] = w | (off & 0xFFFF)
        elif kind == F_BBS:
            off = tw - (pc + 1)
            _chk(-1024 <= off <= 1023, "bbs offset")
            words[i] = w | ((off & 0x7FF) << 5)
        else:
            _chk(0 <= tw < MEM_WORDS, "jump target")
            words[i] = w | tw


def _image(segs) -> List[int]:
    if len(segs) == 1:
        return segs[0][1]
    out: List[int] = []
    for base, ws in segs:
        if not ws:
            continue
        end = base + len(ws)
        if end > len(out):
            out.extend([0] * (end - len(out)))
        out[base:end] = ws
    return out


def _extent(segs) -> int:
    return max((b + len(ws) for b, ws in segs if ws), default=0)


def assemble(text: str) -> List[int]:
    """== tools.tempo.asm.assemble(text), or raises Unsupported."""
    st = _State()
    _run(text.splitlines(), st)
    _resolve(st, st.fix)
    return _image(st.segs)


def assemble_two(src0: str, src1: str, org: int = 0x200) -> Tuple[List[int], int]:
    """(tools.tempo.asm.assemble(src0 + f"\\n.org {org:#x}\\n" + src1),
    len(tools.tempo.asm.assemble(src0))) in one pass, or raises Unsupported
    (also when either reference call would raise)."""
    if type(org) is not int or not (0 <= org < MEM_WORDS):
        raise Unsupported(".org range")
    st = _State()
    _run(src0.splitlines(), st)
    # src0 on its own: every fix-up of src0 must resolve with src0's labels
    # (src0's layout is the same alone or joined: a label src0 has not
    # defined yet is a forward reference either way)
    syms0 = st.syms
    for f in st.fix:
        a = f[3]
        if (a[2] if a[0] == K_LILAB else a[3]) not in syms0:
            raise Unsupported("src0 alone: undefined label")
    n0 = _extent(st.segs)
    st.cur = []
    st.base = org
    st.segs.append([org, st.cur])
    _run(src1.splitlines(), st)
    _resolve(st, st.fix)
    return _image(st.segs), n0
