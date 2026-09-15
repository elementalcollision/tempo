"""disasm.py round-trips through asm.py: disassemble(word) then reassemble
at the same address must reproduce the identical word, for every canonical
(assembler-produced) encoding."""

import random

import pytest

from tools.tempo import asm, disasm, isa


def _reassemble_at(line: str, addr: int) -> int:
    words = asm.assemble(f".org {addr}\n{line}\n")
    return words[addr]


@pytest.mark.parametrize("d", list(isa.OPCODE_TABLE), ids=lambda d: d.mnemonic)
def test_round_trip_random(d):
    rng = random.Random(f"disasm-{d.mnemonic}")
    from tools.tempo.tests.test_isa import _random_operands

    for _ in range(10):
        ops = _random_operands(d, rng)
        addr = rng.randint(0, 100)
        word = isa.encode(d.mnemonic, **ops)
        if "off" in ops:
            # keep the branch target in range for this addr
            target_word = addr + 1 + ops["off"]
            if not (0 <= target_word < isa.MEM_WORDS):
                continue
        if "target" in ops and not (0 <= ops["target"] < isa.MEM_WORDS):
            continue
        text = disasm.disassemble_word(word, addr)
        got = _reassemble_at(text, addr)
        assert got == word, (d.mnemonic, ops, text, hex(got), hex(word))


def test_memory_ops_use_bracket_syntax():
    word = isa.encode("LW", rd=3, rs=2, imm=8)
    text = disasm.disassemble_word(word)
    assert "[" in text and "]" in text
    assert _reassemble_at(text, 0) == word


def test_illegal_opcode_disassembles_to_dot_word():
    word = 0x0F << 26
    text = disasm.disassemble_word(word)
    assert text.startswith(".word 0x")
    words = asm.assemble(text + "\n")
    assert words[0] == word


def test_disassemble_words_and_bin(tmp_path):
    words = [isa.encode("ADDI", rd=1, rs=0, imm=5), isa.encode("HALT", imm=0)]
    lines = disasm.disassemble_words(words)
    assert len(lines) == 2
    import struct
    data = struct.pack("<2I", *words)
    lines2 = disasm.disassemble_bin(data)
    assert lines == lines2


def test_cli_writes_output(tmp_path):
    from tools.tempo import iss
    src_words = [isa.encode("ADDI", rd=1, rs=0, imm=5), isa.encode("HALT", imm=0)]
    binf = tmp_path / "p.bin"
    import struct
    binf.write_bytes(struct.pack("<2I", *src_words))
    outf = tmp_path / "out.s"
    rc = disasm.main([str(binf), "-o", str(outf)])
    assert rc == 0
    text = outf.read_text()
    assert "addi" in text and "halt" in text
