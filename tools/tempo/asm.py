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
