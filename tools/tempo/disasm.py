"""TEMPO disassembler: 32-bit words -> canonical assembly text.

Built directly on ``isa.decode()``; the only real work here is formatting,
plus two conversions needed so the output *round-trips through
``asm.py``* byte-for-byte:

* ``LW``/``SW``/``LB``/``SB`` are printed with bracket memory syntax
  (``[rs + imm]``), since ``asm.py`` requires that syntax for these four
  mnemonics (see its module docstring).
* Branch offsets and ``J``/``JAL`` targets are stored by ``isa.decode()``
  in raw hardware units (word-relative-to-PC+1, and absolute word address,
  respectively). ``asm.py`` instead expects a plain numeric operand to be
  an absolute *byte* address (its universal "address currency" -- see its
  docstring), so this module converts back: a branch/jump instruction's own
  *word* address must be supplied via ``addr`` for this conversion to be
  correct, which is why every function here takes one.

Undefined opcodes/sub-opcodes decode to ``illegal=True``; since there is no
sensible mnemonic to print for those (and hardware executes them as NOP,
which would NOT reproduce the original word if reassembled), they are
printed as ``.word 0x........`` with an explanatory comment -- this still
round-trips exactly via ``asm.py``'s ``.word`` directive.

Fields an instruction does not use are not printed: a non-canonical word
(f = 1 outside the f pairs and SER, which the hardware ignores; a non-zero
rd on a unit op without a destination, which the hardware writes with the
unit's read data; VERIFICATION.md section 8, finding 26) disassembles to its
mnemonic and reassembles to the canonical encoding, those fields 0.
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from . import isa

__all__ = ["disassemble_word", "disassemble_words", "disassemble_bin", "main"]

_MEM_LOAD = ("LW", "LB")
_MEM_STORE = ("SW", "SB")


def _reg(n: int) -> str:
    return isa.REG_NAMES[n]


def _fmt_mem(rs_text: str, imm: int) -> str:
    if imm == 0:
        return f"[{rs_text}]"
    if imm > 0:
        return f"[{rs_text} + {imm}]"
    return f"[{rs_text} - {-imm}]"


def disassemble_word(word: int, addr: int = 0) -> str:
    """Disassemble one 32-bit word. `addr` is this instruction's *word*
    address (needed only to resolve branch/jump targets to the absolute
    byte addresses asm.py expects)."""
    d = isa.decode(word)
    if d.illegal:
        return f".word 0x{d.word:08X}          ; illegal opcode 0x{d.opcode:02X} (executes as NOP)"

    mnem = d.mnemonic
    defn = isa.BY_MNEMONIC[mnem]

    if mnem in _MEM_LOAD:
        reg = _reg(d.operands["rd"])
        mem = _fmt_mem(_reg(d.operands["rs"]), d.operands["imm"])
        return f"{mnem.lower()} {reg}, {mem}"
    if mnem in _MEM_STORE:
        reg = _reg(d.operands["rt"])
        mem = _fmt_mem(_reg(d.operands["rs"]), d.operands["imm"])
        return f"{mnem.lower()} {reg}, {mem}"

    parts: List[str] = []
    for name in defn.operand_names:
        v = d.operands[name]
        if name in ("rd", "rs", "rt"):
            parts.append(_reg(v))
        elif name == "off":
            parts.append(str((addr + 1 + v) * 4))
        elif name == "target":
            parts.append(str(v * 4))
        else:
            parts.append(str(v))

    if not parts:
        return mnem.lower()
    return f"{mnem.lower()} {', '.join(parts)}"


def disassemble_words(words: Sequence[int], base_addr: int = 0) -> List[str]:
    """Disassemble a sequence of words; `base_addr` is the word address of
    ``words[0]``."""
    return [disassemble_word(w, base_addr + i) for i, w in enumerate(words)]


def disassemble_bin(data: bytes, base_addr: int = 0) -> List[str]:
    if len(data) % 4 != 0:
        raise ValueError(f"binary image length {len(data)} is not a multiple of 4")
    n = len(data) // 4
    words = struct.unpack(f"<{n}I", data) if n else ()
    return disassemble_words(words, base_addr)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.tempo.disasm", description="TEMPO disassembler")
    ap.add_argument("input", help="binary image (.bin, little-endian 32-bit words)")
    ap.add_argument("-o", "--output", help="write listing here instead of stdout")
    ap.add_argument("--addr", action="store_true", help="prefix each line with its word address")
    args = ap.parse_args(argv)

    data = Path(args.input).read_bytes()
    try:
        lines = disassemble_bin(data)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.addr:
        lines = [f"{i:04X}: {line}" for i, line in enumerate(lines)]

    out = "\n".join(lines) + ("\n" if lines else "")
    if args.output:
        Path(args.output).write_text(out)
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
