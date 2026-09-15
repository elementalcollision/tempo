"""TEMPO two-pass assembler.

Turns TEMPO assembly source (see ``docs/spec/ISA.md`` sections 2 and 6) into
a memory image. Pure standard library, no third-party dependencies.

Address model
--------------
Internally the assembler tracks a **byte** cursor (0..4095, TEMPO has 4 KB
of memory) -- this matches ISA.md 1.3 ("Data is byte-addressed") and means a
label's value is directly usable as a pointer for ``LW/SW/LB/SB`` (e.g. via
``li r1, mytable``). Branch offsets and ``J``/``JAL`` targets are
word-addressed per ISA.md 2/3, so the assembler converts label byte
addresses to word units automatically wherever an instruction's encoding
calls for it (this is entirely internal; source never writes word units for
a label). ``.org N`` takes a *word* address (PC is word-addressed) and sets
the byte cursor to ``N*4``. ``.align N`` pads with zero bytes to the next
multiple of ``N`` *words*.

Grammar (informal)
-------------------
    line       := [label ':'] [directive-or-insn] [';' comment | '#' comment]
    label      := identifier
    directive  := '.org' expr | '.word' expr (',' expr)*
                | '.byte' expr (',' expr)* | '.equ' identifier ',' expr
                | '.align' expr | '.string' STRING | '.include' STRING
    insn       := mnemonic [operand (',' operand)*]
    operand    := expr | 'zero'|'lr'|'rN' | '[' expr ']' | expr '(' expr ')'
    expr       := standard C-precedence expression over + - * / << >> & | ^ ~
                  (), decimal/0x/0b/'c' literals, identifiers, %lo()/%hi()

Public API
----------
``assemble_file(path) -> List[int]``
    Assemble a file (following its own ``.include``s) to a list of 32-bit
    words (memory image, word 0 first).
``assemble(text, include_base=None, source_name="<string>") -> List[int]``
    Assemble source text directly (``.include`` resolves against
    ``include_base`` as both "repo root" and "including file's directory";
    defaults to the actual repo root).
``Assembler``
    The class doing the work, exposing ``.words``, ``.listing_lines()``,
    and ``.symbols`` after a successful assemble.
``AsmError``
    Raised with a ``file:line: message`` string on any problem.
"""

from __future__ import annotations

import argparse
import re
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

from . import isa

__all__ = [
    "AsmError",
    "Assembler",
    "assemble",
    "assemble_file",
    "REPO_ROOT",
    "main",
]

# tools/tempo/asm.py -> tools/tempo -> tools -> <repo root>
REPO_ROOT = Path(__file__).resolve().parents[2]

MEM_BYTES = isa.MEM_WORDS * 4


class AsmError(Exception):
    """Assembly failure, always carrying file:line context."""

    def __init__(self, message: str, file: str = "?", line: int = 0):
        self.message = message
        self.file = file
        self.line = line
        super().__init__(f"{file}:{line}: {message}")


# ==========================================================================
# Source flattening (.include)
# ==========================================================================

@dataclass
class SourceLine:
    file: str       # display name (relative-ish, for error messages)
    lineno: int
    text: str
    dir: Path       # directory to resolve THIS line's own .include from


_INCLUDE_RE = re.compile(r'^\s*\.include\s+"([^"]*)"\s*(?:[;#].*)?$')


def _resolve_include(raw_path: str, including_dir: Path, repo_root: Path, file: str, lineno: int) -> Path:
    candidates = [repo_root / raw_path, including_dir / raw_path]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    raise AsmError(
        f".include \"{raw_path}\" not found (tried {candidates[0]} and {candidates[1]})",
        file, lineno,
    )


def _flatten_text(text: str, file: str, this_dir: Path, repo_root: Path,
                   stack: Tuple[Path, ...]) -> List[SourceLine]:
    out: List[SourceLine] = []
    for i, raw in enumerate(text.splitlines(), start=1):
        m = _INCLUDE_RE.match(raw)
        if not m:
            out.append(SourceLine(file, i, raw, this_dir))
            continue
        inc_path = _resolve_include(m.group(1), this_dir, repo_root, file, i)
        if inc_path in stack:
            chain = " -> ".join(str(p) for p in stack + (inc_path,))
            raise AsmError(f"circular .include: {chain}", file, i)
        try:
            inc_text = inc_path.read_text()
        except OSError as e:
            raise AsmError(f".include \"{m.group(1)}\": {e}", file, i) from e
        out.extend(_flatten_text(inc_text, str(inc_path), inc_path.parent, repo_root, stack + (inc_path,)))
    return out


# ==========================================================================
# Tokenizing helpers: comment stripping (quote-aware) and top-level comma
# splitting (paren/bracket/quote-aware).
# ==========================================================================

def _strip_comment(text: str) -> str:
    in_s = None
    for i, ch in enumerate(text):
        if in_s:
            if ch == "\\":
                continue  # skip escaped char (crude but sufficient: next
                          # iteration just sees the escaped char literally)
            if ch == in_s:
                in_s = None
            continue
        if ch in "\"'":
            in_s = ch
        elif ch in ";#":
            return text[:i]
    return text


def _split_top_level(text: str, sep: str = ",") -> List[str]:
    """Split on `sep` at paren/bracket depth 0, outside quotes."""
    parts: List[str] = []
    depth = 0
    in_s: Optional[str] = None
    cur = []
    for ch in text:
        if in_s:
            cur.append(ch)
            if ch == in_s:
                in_s = None
            continue
        if ch in "\"'":
            in_s = ch
            cur.append(ch)
        elif ch in "([":
            depth += 1
            cur.append(ch)
        elif ch in ")]":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    parts = [p.strip() for p in parts]
    if len(parts) == 1 and parts[0] == "":
        return []
    return parts


_LABEL_RE = re.compile(r'^([A-Za-z_.$][A-Za-z0-9_.$]*)\s*:\s*(.*)$')
_IDENT_RE = re.compile(r'^[A-Za-z_.$][A-Za-z0-9_.$]*$')


# ==========================================================================
# Expression parser (recursive descent, C-like precedence)
# ==========================================================================

_TOKEN_RE = re.compile(r"""
      (?P<ws>\s+)
    | (?P<hex>0[xX][0-9A-Fa-f]+)
    | (?P<bin>0[bB][01]+)
    | (?P<dec>[0-9]+)
    | (?P<char>'(\\.|[^'\\])')
    | (?P<pctlo>%lo\b)
    | (?P<pcthi>%hi\b)
    | (?P<ident>[A-Za-z_.$][A-Za-z0-9_.$]*)
    | (?P<op><<|>>|[-+*/&|^~()])
""", re.VERBOSE)

_CHAR_ESCAPES = {"n": 10, "t": 9, "r": 13, "0": 0, "\\": 92, "'": 39, '"': 34}


class _Tok:
    __slots__ = ("kind", "text", "pos")

    def __init__(self, kind: str, text: str, pos: int):
        self.kind = kind
        self.text = text
        self.pos = pos

    def __repr__(self):
        return f"Tok({self.kind!r},{self.text!r})"


def _tokenize_expr(text: str, file: str, lineno: int) -> List[_Tok]:
    toks: List[_Tok] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise AsmError(f"bad character {text[pos]!r} in expression {text!r}", file, lineno)
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        toks.append(_Tok(kind, m.group(), m.start()))
    return toks


class _ExprParser:
    """Recursive-descent parser/evaluator, precedence low->high:
    | , ^ , & , <</>> , +/- , */ , unary -/~/+ , primary."""

    def __init__(self, toks: List[_Tok], symbols: Dict[str, int], file: str, lineno: int,
                 allow_forward: bool = True):
        self.toks = toks
        self.i = 0
        self.symbols = symbols
        self.file = file
        self.lineno = lineno
        self.allow_forward = allow_forward
        self.saw_unresolved = False  # set True if an identifier was missing

    def _peek(self) -> Optional[_Tok]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def _next(self) -> _Tok:
        t = self._peek()
        if t is None:
            raise AsmError("unexpected end of expression", self.file, self.lineno)
        self.i += 1
        return t

    def _expect_op(self, text: str) -> None:
        t = self._peek()
        if t is None or t.text != text:
            raise AsmError(f"expected {text!r} in expression", self.file, self.lineno)
        self.i += 1

    def parse(self) -> int:
        v = self._or()
        if self._peek() is not None:
            raise AsmError(f"unexpected token {self._peek().text!r} in expression", self.file, self.lineno)
        return v

    def _or(self) -> int:
        v = self._xor()
        while self._peek() and self._peek().text == "|":
            self._next()
            v |= self._xor()
        return v

    def _xor(self) -> int:
        v = self._and()
        while self._peek() and self._peek().text == "^":
            self._next()
            v ^= self._and()
        return v

    def _and(self) -> int:
        v = self._shift()
        while self._peek() and self._peek().text == "&":
            self._next()
            v &= self._shift()
        return v

    def _shift(self) -> int:
        v = self._add()
        while self._peek() and self._peek().text in ("<<", ">>"):
            op = self._next().text
            rhs = self._add()
            v = (v << rhs) if op == "<<" else (v >> rhs)
        return v

    def _add(self) -> int:
        v = self._mul()
        while self._peek() and self._peek().text in ("+", "-"):
            op = self._next().text
            rhs = self._mul()
            v = v + rhs if op == "+" else v - rhs
        return v

    def _mul(self) -> int:
        v = self._unary()
        while self._peek() and self._peek().text in ("*", "/"):
            op = self._next().text
            rhs = self._unary()
            if op == "*":
                v = v * rhs
            else:
                if rhs == 0:
                    raise AsmError("division by zero in expression", self.file, self.lineno)
                q = abs(v) // abs(rhs)
                v = -q if (v < 0) != (rhs < 0) else q  # truncate toward zero
        return v

    def _unary(self) -> int:
        t = self._peek()
        if t and t.text == "-":
            self._next()
            return -self._unary()
        if t and t.text == "+":
            self._next()
            return self._unary()
        if t and t.text == "~":
            self._next()
            return ~self._unary()
        return self._primary()

    def _primary(self) -> int:
        t = self._peek()
        if t is None:
            raise AsmError("unexpected end of expression", self.file, self.lineno)
        if t.kind == "hex":
            self._next()
            return int(t.text, 16)
        if t.kind == "bin":
            self._next()
            return int(t.text, 2)
        if t.kind == "dec":
            self._next()
            return int(t.text, 10)
        if t.kind == "char":
            self._next()
            inner = t.text[1:-1]
            if inner.startswith("\\"):
                c = _CHAR_ESCAPES.get(inner[1])
                if c is None:
                    raise AsmError(f"unknown escape {inner!r}", self.file, self.lineno)
                return c
            return ord(inner)
        if t.kind in ("pctlo", "pcthi"):
            self._next()
            self._expect_op("(")
            v = self._or()
            self._expect_op(")")
            return (v & 0xFFFF) if t.kind == "pctlo" else ((v >> 16) & 0xFFFF)
        if t.text == "(":
            self._next()
            v = self._or()
            self._expect_op(")")
            return v
        if t.kind == "ident":
            self._next()
            if t.text not in self.symbols:
                if self.allow_forward:
                    self.saw_unresolved = True
                    return 0
                raise AsmError(f"undefined symbol {t.text!r}", self.file, self.lineno)
            return self.symbols[t.text]
        raise AsmError(f"unexpected token {t.text!r} in expression", self.file, self.lineno)


def eval_expr(text: str, symbols: Dict[str, int], file: str, lineno: int,
              allow_forward: bool = True) -> Tuple[int, bool]:
    """Evaluate `text`. Returns (value, had_unresolved_forward_ref)."""
    toks = _tokenize_expr(text, file, lineno)
    if not toks:
        raise AsmError("empty expression", file, lineno)
    p = _ExprParser(toks, symbols, file, lineno, allow_forward=allow_forward)
    v = p.parse()
    return v, p.saw_unresolved


def _parse_string_literal(text: str, file: str, lineno: int) -> bytes:
    text = text.strip()
    m = re.match(r'^"((?:[^"\\]|\\.)*)"$', text)
    if not m:
        raise AsmError(f".string expects a double-quoted string, got {text!r}", file, lineno)
    raw = m.group(1)
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            nc = raw[i + 1]
            out.append(_CHAR_ESCAPES.get(nc, ord(nc)) & 0xFF)
            i += 2
        else:
            out.append(ord(c) & 0xFF)
            i += 1
    return bytes(out)


def _resolve_reg(text: str, file: str, lineno: int) -> int:
    text = text.strip()
    try:
        return isa.resolve_register(text)
    except isa.EncodeError as e:
        raise AsmError(str(e), file, lineno) from e


def _try_encode(mnemonic: str, file: str, lineno: int, **operands: int) -> int:
    try:
        return isa.encode(mnemonic, **operands)
    except isa.EncodeError as e:
        raise AsmError(str(e), file, lineno) from e


def _try_encode_raw(mnemonic: str, imm16: int, file: str, lineno: int, **reg_operands: int) -> int:
    try:
        return isa.encode_raw(mnemonic, imm16, **reg_operands)
    except isa.EncodeError as e:
        raise AsmError(str(e), file, lineno) from e


def _check_n(operand_texts: Sequence[str], n: int, mnemonic: str, file: str, lineno: int) -> None:
    if len(operand_texts) != n:
        raise AsmError(f"{mnemonic}: expected {n} operand(s), got {len(operand_texts)}", file, lineno)


def _byte_to_word(byte_addr: int, file: str, lineno: int) -> int:
    if byte_addr % 4 != 0:
        raise AsmError(f"address {byte_addr} (0x{byte_addr & 0xFFFFFFFF:x}) is not word-aligned", file, lineno)
    return byte_addr // 4


def _resolve_off(text: str, symbols: Dict[str, int], this_word_addr: int, file: str, lineno: int) -> int:
    byte_addr, _ = eval_expr(text, symbols, file, lineno, allow_forward=False)
    word_addr = _byte_to_word(byte_addr, file, lineno)
    return word_addr - (this_word_addr + 1)


def _resolve_target(text: str, symbols: Dict[str, int], file: str, lineno: int) -> int:
    byte_addr, _ = eval_expr(text, symbols, file, lineno, allow_forward=False)
    return _byte_to_word(byte_addr, file, lineno)


_MEM_BRACKET_RE = re.compile(r'^\[\s*(.+?)\s*\]$')
_MEM_PAREN_RE = re.compile(r'^(.*)\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)$')
_MEM_INNER_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*([+\-].*)?$')


def _parse_mem_operand(text: str, file: str, lineno: int) -> Tuple[str, str]:
    """Parse `[rs]` / `[rs + imm]` / `[rs - imm]` / `imm(rs)` -> (rs_text, imm_text)."""
    text = text.strip()
    m = _MEM_BRACKET_RE.match(text)
    if m:
        mm = _MEM_INNER_RE.match(m.group(1).strip())
        if not mm:
            raise AsmError(f"bad memory operand {text!r} (expected [rs] or [rs +/- imm])", file, lineno)
        return mm.group(1), (mm.group(2) if mm.group(2) else "0")
    m = _MEM_PAREN_RE.match(text)
    if m:
        imm_text = m.group(1).strip() or "0"
        return m.group(2), imm_text
    raise AsmError(f"expected a memory operand like [rs + imm] or imm(rs), got {text!r}", file, lineno)


def _is_mem_syntax(text: str) -> bool:
    text = text.strip()
    return text.startswith("[") or bool(_MEM_PAREN_RE.match(text))


def _li_word_count(value: int) -> int:
    if -32768 <= value <= 32767:
        return 1
    uval = value & 0xFFFFFFFF
    if 0 <= uval <= 0xFFFF:
        return 1
    return 2


def _li_words(rd: int, value: int, file: str, lineno: int, force_words: Optional[int] = None) -> List[int]:
    """`force_words`, when given, must be pass 1's `_li_word_count` result
    for this exact statement (computed with whatever was resolvable at the
    time -- see `_stmt_word_count`). It is needed because pass 1 may have
    conservatively reserved 2 words for a forward-referenced value that
    later turns out to fit in 1: pass 2 must still emit 2 words in that
    case, or this instruction's actual size would no longer match the
    address pass 1 already committed every later label/instruction to."""
    if not (-0x80000000 <= value <= 0xFFFFFFFF):
        raise AsmError(f"li: value {value} does not fit in 32 bits", file, lineno)
    uval = value & 0xFFFFFFFF
    fits_one_word = (-32768 <= value <= 32767) or (0 <= uval <= 0xFFFF)
    if fits_one_word and force_words != 2:
        if -32768 <= value <= 32767:
            return [_try_encode("ADDI", file, lineno, rd=rd, rs=0, imm=value)]
        return [_try_encode("ORI", file, lineno, rd=rd, rs=0, imm=uval)]
    hi = (uval >> 16) & 0xFFFF
    lo = uval & 0xFFFF
    return [
        _try_encode("LUI", file, lineno, rd=rd, imm=hi),
        _try_encode("ORI", file, lineno, rd=rd, rs=rd, imm=lo),
    ]


# Pseudo-instructions with a FIXED word count regardless of operand value
# (everything except LI, which is sized dynamically -- see _li_word_count).
_PSEUDO_FIXED_WORDS = {
    "MOV": 1, "NOT": 2, "NEG": 1, "INC": 1, "DEC": 1,
    "B": 1, "BZ": 1, "BNZ": 1, "CALL": 1, "RET": 1,
}


def _expand_pseudo(mnemonic: str, operand_texts: Sequence[str], symbols: Dict[str, int],
                    this_word_addr: int, file: str, lineno: int,
                    expected_words: Optional[int] = None) -> List[int]:
    """Expand a pseudo-instruction (ISA.md section 6) into real encoded
    words. Called only in pass 2, once every symbol is known. `expected_words`
    is pass 1's word count for this statement -- see `_li_words`."""
    if mnemonic == "LI":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        value, _ = eval_expr(operand_texts[1], symbols, file, lineno, allow_forward=False)
        return _li_words(rd, value, file, lineno, force_words=expected_words)
    if mnemonic == "MOV":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        rs = _resolve_reg(operand_texts[1], file, lineno)
        return [_try_encode("ADD", file, lineno, rd=rd, rs=rs, rt=0)]
    if mnemonic == "NOT":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        rs = _resolve_reg(operand_texts[1], file, lineno)
        return [
            _try_encode("SUB", file, lineno, rd=rd, rs=0, rt=rs),
            _try_encode("ADDI", file, lineno, rd=rd, rs=rd, imm=-1),
        ]
    if mnemonic == "NEG":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        rs = _resolve_reg(operand_texts[1], file, lineno)
        return [_try_encode("SUB", file, lineno, rd=rd, rs=0, rt=rs)]
    if mnemonic == "INC":
        _check_n(operand_texts, 1, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        return [_try_encode("ADDI", file, lineno, rd=rd, rs=rd, imm=1)]
    if mnemonic == "DEC":
        _check_n(operand_texts, 1, mnemonic, file, lineno)
        rd = _resolve_reg(operand_texts[0], file, lineno)
        return [_try_encode("ADDI", file, lineno, rd=rd, rs=rd, imm=-1)]
    if mnemonic == "B":
        _check_n(operand_texts, 1, mnemonic, file, lineno)
        off = _resolve_off(operand_texts[0], symbols, this_word_addr, file, lineno)
        return [_try_encode("BEQ", file, lineno, rs=0, rt=0, off=off)]
    if mnemonic == "BZ":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rs = _resolve_reg(operand_texts[0], file, lineno)
        off = _resolve_off(operand_texts[1], symbols, this_word_addr, file, lineno)
        return [_try_encode("BEQ", file, lineno, rs=rs, rt=0, off=off)]
    if mnemonic == "BNZ":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        rs = _resolve_reg(operand_texts[0], file, lineno)
        off = _resolve_off(operand_texts[1], symbols, this_word_addr, file, lineno)
        return [_try_encode("BNE", file, lineno, rs=rs, rt=0, off=off)]
    if mnemonic == "CALL":
        _check_n(operand_texts, 1, mnemonic, file, lineno)
        target = _resolve_target(operand_texts[0], symbols, file, lineno)
        return [_try_encode("JAL", file, lineno, rd=isa.REGISTERS["lr"], target=target)]
    if mnemonic == "RET":
        _check_n(operand_texts, 0, mnemonic, file, lineno)
        return [_try_encode("JR", file, lineno, rs=isa.REGISTERS["lr"])]
    raise AsmError(f"unknown pseudo-instruction {mnemonic!r}", file, lineno)


def _encode_special(mnemonic: str, operand_texts: Sequence[str], symbols: Dict[str, int],
                     this_word_addr: int, file: str, lineno: int) -> Optional[int]:
    """Alternate/shorthand operand forms (see the coordinator's addendum to
    ISA.md section 6). Returns None if `mnemonic`/arity doesn't match one of
    these -- the caller then falls through to the fully-specified generic
    path, which already handles the "friendly, fully spelled out" form for
    every one of these mnemonics via isa.BY_MNEMONIC's operand_names."""
    n = len(operand_texts)
    if mnemonic == "JAL" and n == 1:
        target = _resolve_target(operand_texts[0], symbols, file, lineno)
        return _try_encode("JAL", file, lineno, rd=isa.REGISTERS["lr"], target=target)
    if mnemonic == "WAITT" and n == 1:
        rs = _resolve_reg(operand_texts[0], file, lineno)
        return _try_encode("WAITT", file, lineno, rs=rs, imm=0)
    if mnemonic == "BFE" and n == 3:
        rd = _resolve_reg(operand_texts[0], file, lineno)
        rs = _resolve_reg(operand_texts[1], file, lineno)
        imm, _ = eval_expr(operand_texts[2], symbols, file, lineno, allow_forward=False)
        return _try_encode_raw("BFE", imm, file, lineno, rd=rd, rs=rs)
    if mnemonic == "WATCH" and n == 1:
        imm, _ = eval_expr(operand_texts[0], symbols, file, lineno, allow_forward=False)
        return _try_encode_raw("WATCH", imm, file, lineno)
    if mnemonic == "WATCH" and n == 2:
        pin, _ = eval_expr(operand_texts[0], symbols, file, lineno, allow_forward=False)
        cond, _ = eval_expr(operand_texts[1], symbols, file, lineno, allow_forward=False)
        return _try_encode("WATCH", file, lineno, pin=pin, cond=cond, enable=1)
    if mnemonic == "WAITP" and n == 3:
        rd = _resolve_reg(operand_texts[0], file, lineno)
        rs = _resolve_reg(operand_texts[1], file, lineno)
        imm, _ = eval_expr(operand_texts[2], symbols, file, lineno, allow_forward=False)
        return _try_encode_raw("WAITP", imm, file, lineno, rd=rd, rs=rs)
    return None


def _encode_generic(mnemonic: str, operand_texts: Sequence[str], symbols: Dict[str, int],
                     this_word_addr: int, file: str, lineno: int) -> int:
    """Fully-specified real-instruction encode, driven entirely by
    isa.BY_MNEMONIC[mnemonic].operand_names -- handles every real mnemonic
    whose friendly form isn't ambiguous in operand count (the vast
    majority), including memory ops once _parse_mem_operand has already
    reordered their operand_texts to match (rd|rt, rs, imm)."""
    d = isa.BY_MNEMONIC[mnemonic]
    if len(operand_texts) != len(d.operand_names):
        want = ", ".join(d.operand_names) or "no operands"
        raise AsmError(
            f"{mnemonic}: expected {len(d.operand_names)} operand(s) ({want}), got {len(operand_texts)}",
            file, lineno,
        )
    values: Dict[str, int] = {}
    for name, text in zip(d.operand_names, operand_texts):
        text = text.strip()
        if name in ("rd", "rs", "rt"):
            values[name] = _resolve_reg(text, file, lineno)
        elif name == "off":
            values[name] = _resolve_off(text, symbols, this_word_addr, file, lineno)
        elif name == "target":
            values[name] = _resolve_target(text, symbols, file, lineno)
        else:  # 'u' and every plain immediate-ish operand name
            v, _ = eval_expr(text, symbols, file, lineno, allow_forward=False)
            values[name] = v
    return _try_encode(mnemonic, file, lineno, **values)


_MEM_MNEMONICS = ("LW", "SW", "LB", "SB")


def encode_instruction(mnemonic: str, operand_texts: Sequence[str], symbols: Dict[str, int],
                        this_word_addr: int, file: str, lineno: int,
                        expected_words: Optional[int] = None) -> List[int]:
    """Encode one source instruction line (already pseudo-op-aware) into
    one or more 32-bit words. `expected_words`: see `_li_words`."""
    mnemonic = mnemonic.upper()
    if mnemonic == "WAIT":
        raise AsmError(
            "`wait imm` is not a valid instruction (WAITT needs a register operand) -- "
            "use `rdtime rX` then `waitt rX, imm`",
            file, lineno,
        )
    if mnemonic == "HALT" and len(operand_texts) == 0:
        return [_try_encode("HALT", file, lineno, imm=0)]
    if mnemonic in _PSEUDO_FIXED_WORDS or mnemonic == "LI":
        return _expand_pseudo(mnemonic, operand_texts, symbols, this_word_addr, file, lineno, expected_words)
    if mnemonic in _MEM_MNEMONICS:
        if len(operand_texts) != 2:
            raise AsmError(f"{mnemonic}: expected 2 operands (reg, memory), got {len(operand_texts)}", file, lineno)
        rs_text, imm_text = _parse_mem_operand(operand_texts[1], file, lineno)
        return [_encode_generic(mnemonic, [operand_texts[0], rs_text, imm_text], symbols, this_word_addr, file, lineno)]
    if mnemonic not in isa.BY_MNEMONIC:
        raise AsmError(f"unknown mnemonic {mnemonic!r}", file, lineno)
    special = _encode_special(mnemonic, operand_texts, symbols, this_word_addr, file, lineno)
    if special is not None:
        return [special]
    return [_encode_generic(mnemonic, operand_texts, symbols, this_word_addr, file, lineno)]


def _stmt_word_count(mnemonic: str, operand_texts: Sequence[str], symbols: Dict[str, int],
                      file: str, lineno: int) -> int:
    """Pass-1 sizing: word count for an 'insn' statement. Every real
    instruction and every pseudo except LI/NOT is exactly 1 word; NOT is
    always 2; LI is 1 or 2 depending on its value -- resolved eagerly
    against symbols known so far, falling back to the safe/conservative
    2-word form only for a genuine forward reference (see module
    docstring)."""
    mnemonic = mnemonic.upper()
    if mnemonic == "LI":
        _check_n(operand_texts, 2, mnemonic, file, lineno)
        value, unresolved = eval_expr(operand_texts[1], symbols, file, lineno, allow_forward=True)
        return 2 if unresolved else _li_word_count(value)
    return _PSEUDO_FIXED_WORDS.get(mnemonic, 1)


# ==========================================================================
# Statement classification
# ==========================================================================

@dataclass
class Stmt:
    file: str
    lineno: int
    kind: str  # label_only | equ | org | word | byte | align | string | insn
    label: Optional[str] = None
    mnemonic: Optional[str] = None      # .equ's NAME, or an insn's mnemonic
    operand_texts: List[str] = field(default_factory=list)
    raw_text: str = ""
    byte_pos: int = 0                   # filled in by pass 1
    nwords: int = 0                     # filled in by pass 1 (insn only)


_DIRECTIVES = (".equ", ".org", ".word", ".byte", ".align", ".string", ".include")


def _classify(lines: Sequence[SourceLine]) -> List[Stmt]:
    stmts: List[Stmt] = []
    for sl in lines:
        text = _strip_comment(sl.text).strip()
        if not text:
            continue
        label = None
        m = _LABEL_RE.match(text)
        if m:
            label = m.group(1)
            text = m.group(2).strip()
        if not text:
            stmts.append(Stmt(sl.file, sl.lineno, "label_only", label=label, raw_text=sl.text))
            continue

        m2 = re.match(r"^(\S+)\s*(.*)$", text, re.DOTALL)
        head, rest = m2.group(1), m2.group(2).strip()

        if head.startswith("."):
            directive = head.lower()
            if directive == ".equ":
                parts = _split_top_level(rest, ",")
                if len(parts) != 2 or not _IDENT_RE.match(parts[0]):
                    raise AsmError(".equ expects NAME, EXPR", sl.file, sl.lineno)
                stmts.append(Stmt(sl.file, sl.lineno, "equ", label=label, mnemonic=parts[0], operand_texts=[parts[1]], raw_text=sl.text))
            elif directive == ".org":
                if not rest:
                    raise AsmError(".org expects a word-address expression", sl.file, sl.lineno)
                stmts.append(Stmt(sl.file, sl.lineno, "org", label=label, operand_texts=[rest], raw_text=sl.text))
            elif directive == ".word":
                parts = _split_top_level(rest, ",")
                if not parts:
                    raise AsmError(".word expects at least one value", sl.file, sl.lineno)
                stmts.append(Stmt(sl.file, sl.lineno, "word", label=label, operand_texts=parts, raw_text=sl.text))
            elif directive == ".byte":
                parts = _split_top_level(rest, ",")
                if not parts:
                    raise AsmError(".byte expects at least one value", sl.file, sl.lineno)
                stmts.append(Stmt(sl.file, sl.lineno, "byte", label=label, operand_texts=parts, raw_text=sl.text))
            elif directive == ".align":
                if not rest:
                    raise AsmError(".align expects a word-count expression", sl.file, sl.lineno)
                stmts.append(Stmt(sl.file, sl.lineno, "align", label=label, operand_texts=[rest], raw_text=sl.text))
            elif directive == ".string":
                stmts.append(Stmt(sl.file, sl.lineno, "string", label=label, operand_texts=[rest], raw_text=sl.text))
            elif directive == ".include":
                raise AsmError("internal error: .include should already have been expanded", sl.file, sl.lineno)
            else:
                raise AsmError(f"unknown directive {head!r}", sl.file, sl.lineno)
        else:
            operand_texts = _split_top_level(rest, ",") if rest else []
            stmts.append(Stmt(sl.file, sl.lineno, "insn", label=label, mnemonic=head.upper(), operand_texts=operand_texts, raw_text=sl.text))
    return stmts


# ==========================================================================
# Two-pass assembler
# ==========================================================================

class Assembler:
    """Two-pass TEMPO assembler. Use :func:`assemble` / :func:`assemble_file`
    for the common case; construct this directly for access to
    ``.symbols``/``.listing_lines()`` alongside ``.words``."""

    def __init__(self) -> None:
        self.symbols: Dict[str, int] = {}
        self.buf = bytearray(MEM_BYTES)
        self.max_byte = -1
        # listing entries: (byte_pos, kind, values, file, lineno, raw_text)
        self._listing: List[Tuple[int, str, List[int], str, int, str]] = []

    def assemble_lines(self, lines: Sequence[SourceLine]) -> None:
        stmts = _classify(lines)
        self._pass1(stmts)
        self._pass2(stmts)

    # -- pass 1: symbol table + addresses -------------------------------

    def _pass1(self, stmts: Sequence[Stmt]) -> None:
        byte_pos = 0
        for st in stmts:
            start_pos = byte_pos
            if st.kind == "org":
                value, _ = eval_expr(st.operand_texts[0], self.symbols, st.file, st.lineno, allow_forward=False)
                byte_pos = value * 4
                if not (0 <= byte_pos < MEM_BYTES):
                    raise AsmError(f".org {value} out of range (memory is {isa.MEM_WORDS} words)", st.file, st.lineno)
                start_pos = byte_pos
            elif st.kind == "align":
                value, _ = eval_expr(st.operand_texts[0], self.symbols, st.file, st.lineno, allow_forward=False)
                if value <= 0:
                    raise AsmError(f".align: word count must be positive, got {value}", st.file, st.lineno)
                align_bytes = value * 4
                rem = byte_pos % align_bytes
                if rem:
                    byte_pos += align_bytes - rem
                start_pos = byte_pos
            elif st.kind == "word":
                byte_pos += 4 * len(st.operand_texts)
            elif st.kind == "byte":
                byte_pos += len(st.operand_texts)
            elif st.kind == "string":
                byte_pos += len(_parse_string_literal(st.operand_texts[0], st.file, st.lineno))
            elif st.kind == "insn":
                st.nwords = _stmt_word_count(st.mnemonic, st.operand_texts, self.symbols, st.file, st.lineno)
                byte_pos += 4 * st.nwords
            # 'equ' and 'label_only' don't move byte_pos.

            st.byte_pos = start_pos

            if st.label is not None:
                if st.label in self.symbols:
                    raise AsmError(f"symbol {st.label!r} redefined", st.file, st.lineno)
                self.symbols[st.label] = start_pos
            if st.kind == "equ":
                if st.mnemonic in self.symbols:
                    raise AsmError(f"symbol {st.mnemonic!r} redefined", st.file, st.lineno)
                value, _ = eval_expr(st.operand_texts[0], self.symbols, st.file, st.lineno, allow_forward=False)
                self.symbols[st.mnemonic] = value

            if byte_pos > MEM_BYTES:
                raise AsmError(f"program exceeds memory size ({isa.MEM_WORDS} words)", st.file, st.lineno)

    # -- pass 2: encode + emit -------------------------------------------

    def _pass2(self, stmts: Sequence[Stmt]) -> None:
        for st in stmts:
            if st.kind in ("label_only", "equ", "org", "align"):
                continue
            pos = st.byte_pos
            if st.kind == "word":
                words = []
                for text in st.operand_texts:
                    v, _ = eval_expr(text, self.symbols, st.file, st.lineno, allow_forward=False)
                    words.append(isa.mask32(v))
                self._write(pos, b"".join(struct.pack("<I", w) for w in words), st.file, st.lineno)
                self._listing.append((pos, "word", words, st.file, st.lineno, st.raw_text))
            elif st.kind == "byte":
                vals = []
                for text in st.operand_texts:
                    v, _ = eval_expr(text, self.symbols, st.file, st.lineno, allow_forward=False)
                    if not (-128 <= v <= 255):
                        raise AsmError(f".byte: value {v} does not fit in a byte", st.file, st.lineno)
                    vals.append(v & 0xFF)
                self._write(pos, bytes(vals), st.file, st.lineno)
                self._listing.append((pos, "byte", vals, st.file, st.lineno, st.raw_text))
            elif st.kind == "string":
                data = _parse_string_literal(st.operand_texts[0], st.file, st.lineno)
                self._write(pos, data, st.file, st.lineno)
                self._listing.append((pos, "byte", list(data), st.file, st.lineno, st.raw_text))
            elif st.kind == "insn":
                if pos % 4 != 0:
                    raise AsmError(f"instruction not word-aligned (byte offset {pos}) -- insert .align before it", st.file, st.lineno)
                words = encode_instruction(st.mnemonic, st.operand_texts, self.symbols, pos // 4, st.file, st.lineno, st.nwords)
                data = b"".join(struct.pack("<I", isa.mask32(w)) for w in words)
                self._write(pos, data, st.file, st.lineno)
                self._listing.append((pos, "word", words, st.file, st.lineno, st.raw_text))

    def _write(self, pos: int, data: bytes, file: str, lineno: int) -> None:
        end = pos + len(data)
        if end > MEM_BYTES:
            raise AsmError(f"write at byte {pos} (len {len(data)}) exceeds memory size ({MEM_BYTES} bytes)", file, lineno)
        self.buf[pos:end] = data
        if data and end - 1 > self.max_byte:
            self.max_byte = end - 1

    # -- output -----------------------------------------------------------

    @property
    def words(self) -> List[int]:
        """Memory image as a list of 32-bit words, word 0 first, padded up
        to (and including) the last word anything was written to."""
        if self.max_byte < 0:
            return []
        n = self.max_byte // 4 + 1
        return list(struct.unpack(f"<{n}I", bytes(self.buf[: n * 4])))

    def write_bin(self, path) -> None:
        words = self.words
        Path(path).write_bytes(struct.pack(f"<{len(words)}I", *words) if words else b"")

    def write_hex(self, path) -> None:
        with open(path, "w") as f:
            for w in self.words:
                f.write(f"{w:08x}\n")

    def listing_lines(self) -> List[str]:
        out: List[str] = []
        for pos, kind, values, file, lineno, raw_text in self._listing:
            src = raw_text.strip()
            if kind == "word":
                addr = pos
                for i, w in enumerate(values):
                    tag = f"{file}:{lineno}" if i == 0 else ""
                    text = src if i == 0 else ""
                    out.append(f"{addr:04X}: {w:08X}  {tag:<24} {text}")
                    addr += 4
            else:  # byte
                addr = pos
                for i, b in enumerate(values):
                    tag = f"{file}:{lineno}" if i == 0 else ""
                    text = src if i == 0 else ""
                    out.append(f"{addr:04X}: {b:02X}        {tag:<24} {text}")
                    addr += 1
        return out


# ==========================================================================
# Public API
# ==========================================================================

def assemble_file(path) -> List[int]:
    """Assemble a file (following its own .include directives) to a list
    of 32-bit words."""
    p = Path(path).resolve()
    text = p.read_text()
    lines = _flatten_text(text, str(p), p.parent, REPO_ROOT, (p,))
    a = Assembler()
    a.assemble_lines(lines)
    return a.words


def assemble(text: str, include_base: Optional[Union[str, Path]] = None,
             source_name: str = "<string>") -> List[int]:
    """Assemble source text directly. ``.include "x"`` inside `text` (or
    anything it transitively includes) resolves against `include_base` as
    both "repo root" and the "including file's directory" (defaults to the
    actual repository root)."""
    base = Path(include_base).resolve() if include_base is not None else REPO_ROOT
    lines = _flatten_text(text, source_name, base, base, ())
    a = Assembler()
    a.assemble_lines(lines)
    return a.words


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.tempo.asm", description="TEMPO assembler")
    ap.add_argument("input", help="source file (.s)")
    ap.add_argument("-o", "--output", required=True, help="output .bin path")
    ap.add_argument("--hex", dest="hex_out", help="also write a $readmemh .hex file")
    ap.add_argument("--lst", dest="lst_out", help="also write a .lst listing")
    args = ap.parse_args(argv)

    try:
        p = Path(args.input).resolve()
        lines = _flatten_text(p.read_text(), str(args.input), p.parent, REPO_ROOT, (p,))
        a = Assembler()
        a.assemble_lines(lines)
    except AsmError as e:
        print(str(e), file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    a.write_bin(args.output)
    if args.hex_out:
        a.write_hex(args.hex_out)
    if args.lst_out:
        Path(args.lst_out).write_text("\n".join(a.listing_lines()) + ("\n" if a._listing else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
