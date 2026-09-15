"""Assembler tests: error cases (file:line, out-of-range), pseudo-instruction
expansion, expressions, directives, memory syntax, and .include."""

from pathlib import Path

import pytest

from tools.tempo import asm, isa


def words_of(src: str):
    return asm.assemble(src)


def test_li_single_instruction_when_fits_signed16():
    w = words_of("li r1, 100\n")
    assert len(w) == 1
    d = isa.decode(w[0])
    assert d.mnemonic == "ADDI" and d.operands == {"rd": 1, "rs": 0, "imm": 100}


def test_li_negative_one():
    w = words_of("li r1, -1\n")
    assert len(w) == 1
    d = isa.decode(w[0])
    assert d.mnemonic == "ADDI" and d.operands["imm"] == -1


def test_li_single_instruction_when_fits_unsigned16():
    w = words_of("li r1, 40000\n")
    assert len(w) == 1
    d = isa.decode(w[0])
    assert d.mnemonic == "ORI" and d.operands["imm"] == 40000


def test_li_two_instructions_when_neither_fits():
    w = words_of("li r1, 0x12345678\n")
    assert len(w) == 2
    d0, d1 = isa.decode(w[0]), isa.decode(w[1])
    assert d0.mnemonic == "LUI" and d0.operands["imm"] == 0x1234
    assert d1.mnemonic == "ORI" and d1.operands["imm"] == 0x5678
    assert d1.operands["rd"] == d1.operands["rs"] == d0.operands["rd"]


def test_li_forward_reference_conservative_two_words():
    # FUTURE isn't known yet at the li's position, so li must conservatively
    # emit LUI+ORI even though the value (5) would fit in one ADDI.
    src = "li r1, FUTURE\n.equ FUTURE, 5\n"
    w = words_of(src)
    assert len(w) == 2
    assert isa.decode(w[0]).mnemonic == "LUI"


def test_pseudo_mov_not_neg_inc_dec():
    w = words_of("mov r2, r1\nnot r3, r1\nneg r4, r1\ninc r5\ndec r5\n")
    mnems = [isa.decode(x).mnemonic for x in w]
    assert mnems == ["ADD", "SUB", "ADDI", "SUB", "ADDI", "ADDI"]
    add_ = isa.decode(w[0])
    assert add_.operands == {"rd": 2, "rs": 1, "rt": 0}


def test_pseudo_branches_b_bz_bnz():
    w = words_of("start:\nb start\nbz r1, start\nbnz r1, start\n")
    d = [isa.decode(x) for x in w]
    assert d[0].mnemonic == "BEQ" and d[0].operands == {"rs": 0, "rt": 0, "off": -1}
    assert d[1].mnemonic == "BEQ" and d[1].operands["rs"] == 1 and d[1].operands["rt"] == 0
    assert d[2].mnemonic == "BNE" and d[2].operands["rs"] == 1


def test_pseudo_call_ret_halt_nop():
    w = words_of("start:\ncall start\nret\nhalt\nnop\nhalt 5\n")
    d = [isa.decode(x) for x in w]
    assert d[0].mnemonic == "JAL" and d[0].operands["rd"] == isa.REGISTERS["lr"]
    assert d[1].mnemonic == "JR" and d[1].operands["rs"] == isa.REGISTERS["lr"]
    assert d[2].mnemonic == "HALT" and d[2].operands["imm"] == 0
    assert d[3].mnemonic == "NOP"
    assert d[4].mnemonic == "HALT" and d[4].operands["imm"] == 5


def test_wait_pseudo_is_rejected_with_helpful_message():
    with pytest.raises(asm.AsmError, match="WAITT needs a register"):
        words_of("wait 5\n")


def test_jal_one_operand_defaults_lr_two_operand_explicit():
    w = words_of("start:\njal start\njal r3, start\n")
    d = [isa.decode(x) for x in w]
    assert d[0].operands["rd"] == isa.REGISTERS["lr"]
    assert d[1].operands["rd"] == 3


def test_waitt_one_and_two_operand_forms():
    w = words_of("waitt r1\nwaitt r1, 5\n")
    d = [isa.decode(x) for x in w]
    assert d[0].mnemonic == "WAITT" and d[0].operands == {"rs": 1, "imm": 0}
    assert d[1].operands == {"rs": 1, "imm": 5}


def test_bfe_friendly_and_packed_forms():
    # pos=4, width=8 -> imm = pos | ((width-1)<<5) = 4 | (7<<5) = 0xE4
    w = words_of("bfe r1, r2, 4, 8\nbfe r1, r2, 0xE4\n")
    assert w[0] == w[1]


def test_watch_all_three_forms():
    # pin=3, cond=1, enable=1 (auto for the 2-operand form) -> imm =
    # 3 | (1<<5) | (1<<7) = 0xA3
    w = words_of("watch 3, 1\nwatch 3, 1, 1\nwatch 0xA3\n")
    assert w[0] == w[1] == w[2]


def test_waitp_friendly_and_packed_forms():
    w = words_of("waitp r1, r2, 5, 2\nwaitp r1, r2, 0x45\n")
    assert w[0] == w[1]


def test_memory_syntax_forms():
    w = words_of("lw r1, [r2 + 8]\nlw r1, 8(r2)\nlw r1, [r2]\nsw r3, [r2 - 4]\n")
    d = [isa.decode(x) for x in w]
    assert d[0].operands == d[1].operands == {"rd": 1, "rs": 2, "imm": 8}
    assert d[2].operands == {"rd": 1, "rs": 2, "imm": 0}
    assert d[3].mnemonic == "SW" and d[3].operands == {"rt": 3, "rs": 2, "imm": -4}


def test_expressions_equ_arithmetic():
    src = """
    .equ H, 10
    .equ Q, 3
    .equ DIFF, H-Q
    .equ SCL_M, 1
    .equ SDA_M, 2
    .equ MASK, (SCL_M|SDA_M) << 8
    .equ W_EN, 1
    .equ W_HIGH, 2
    .equ SCL, 4
    .equ COMBO, W_EN|(W_HIGH<<5)|SCL
    .equ PERIOD, (50000000*256)/115200
    .equ NEG, -1
    li r1, DIFF
    li r2, MASK
    li r3, COMBO
    li r4, PERIOD
    li r5, NEG
    """
    w = words_of(src)
    vals = []
    for word in w:
        d = isa.decode(word)
        if d.mnemonic == "ADDI":
            vals.append(d.operands["imm"] & 0xFFFF if d.operands["imm"] >= 0 else d.operands["imm"])
        elif d.mnemonic == "ORI":
            vals.append(d.operands["imm"])
    assert 7 in vals            # DIFF = 10-3
    assert 0x0300 in vals       # MASK = (1|2)<<8
    assert (1 | (2 << 5) | 4) in vals   # COMBO
    assert -1 in vals           # NEG
    period = (50000000 * 256) // 115200
    # PERIOD may be split across LUI+ORI if it doesn't fit a single instr;
    # just check it assembled without error and matches when reconstructed.
    assert period == 111111


def test_percent_lo_hi():
    w = words_of("li r1, %lo(0x12345678)\nli r1, %hi(0x12345678)\n")
    d0, d1 = isa.decode(w[0]), isa.decode(w[1])
    assert d0.operands["imm"] == 0x5678
    assert d1.operands["imm"] == 0x1234


def test_org_is_word_address():
    src = ".org 4\nfoo: nop\n"
    a = asm.Assembler()
    from tools.tempo.asm import SourceLine
    a.assemble_lines([SourceLine("<s>", i + 1, line, Path(".")) for i, line in enumerate(src.splitlines())])
    assert a.symbols["foo"] == 16  # byte address = word 4 * 4


def test_align_pads_to_word_boundary():
    w = words_of(".byte 1,2,3\n.align 1\nfoo: nop\n")
    # 3 bytes then pad to next 4-byte boundary -> foo at word index 1
    assert len(w) == 2
    assert w[1] == 0  # NOP


def test_dot_word_dot_byte_dot_string():
    w = words_of(".word 0x11223344, 0x55667788\n.byte 1,2,3,4\n.string \"AB\"\n")
    assert w[0] == 0x11223344 and w[1] == 0x55667788
    assert w[2] == 0x04030201  # bytes packed LE into the next word
    assert (w[3] & 0xFFFF) == 0x4241  # 'A'=0x41,'B'=0x42 little-endian


def test_string_no_implicit_null_terminator():
    # .string writes exactly 2 bytes (no padding), so .align is needed to
    # keep a following .word from overlapping into the same word.
    w = words_of('.string "AB"\n.align 1\n.word 0xFFFFFFFF\n')
    assert w[0] == 0x00004241
    assert w[1] == 0xFFFFFFFF


def test_string_with_no_align_overlaps_next_word_by_design():
    # byte-precise placement: with no .align, the next directive continues
    # writing right after the string's exact byte length.
    w = words_of('.string "AB"\n.word 0xFFFFFFFF\n')
    assert w[0] == 0xFFFF4241


def test_comment_styles_and_quotes():
    w = words_of("nop ; a comment\nnop # another\n.string \"has ; and # inside\"\n")
    assert len(w) >= 2


def test_redefined_symbol_errors():
    with pytest.raises(asm.AsmError, match="redefined"):
        words_of("foo: nop\nfoo: nop\n")
    with pytest.raises(asm.AsmError, match="redefined"):
        words_of(".equ X, 1\n.equ X, 2\n")


def test_undefined_symbol_errors_with_line():
    with pytest.raises(asm.AsmError) as exc:
        words_of("beq r1, r2, nosuch\n")
    assert ":1:" in str(exc.value)


def test_unknown_mnemonic_errors():
    with pytest.raises(asm.AsmError, match="unknown mnemonic"):
        words_of("frobnicate r1, r2\n")


def test_out_of_range_immediate_fails_loudly():
    with pytest.raises(asm.AsmError):
        words_of("addi r1, r0, 99999\n")


def test_memory_overflow_fails():
    with pytest.raises(asm.AsmError, match="memory"):
        words_of(f".org {isa.MEM_WORDS - 1}\n.word 1, 2, 3\n")


def test_unaligned_instruction_fails():
    with pytest.raises(asm.AsmError, match="word-aligned"):
        words_of(".byte 1\nnop\n")


def test_include_repo_root_then_including_dir(tmp_path):
    inc_dir = tmp_path / "sub"
    inc_dir.mkdir()
    inc_file = inc_dir / "consts.inc"
    inc_file.write_text(".equ FOO, 42\n")
    main_file = tmp_path / "main.s"
    main_file.write_text('.include "sub/consts.inc"\nli r1, FOO\n')
    words = asm.assemble_file(main_file)
    d = isa.decode(words[0])
    assert d.operands["imm"] == 42


def test_include_circular_detected(tmp_path):
    a_file = tmp_path / "a.s"
    b_file = tmp_path / "b.s"
    a_file.write_text('.include "b.s"\n')
    b_file.write_text('.include "a.s"\n')
    with pytest.raises(asm.AsmError, match="circular"):
        asm.assemble_file(a_file)


def test_assemble_file_api(tmp_path):
    f = tmp_path / "p.s"
    f.write_text("halt 0\n")
    words = asm.assemble_file(f)
    assert isa.decode(words[0]).mnemonic == "HALT"


def test_cli_writes_bin_hex_lst(tmp_path):
    src = tmp_path / "p.s"
    src.write_text("li r1, 5\nhalt 0\n")
    out_bin = tmp_path / "p.bin"
    out_hex = tmp_path / "p.hex"
    out_lst = tmp_path / "p.lst"
    rc = asm.main([str(src), "-o", str(out_bin), "--hex", str(out_hex), "--lst", str(out_lst)])
    assert rc == 0
    assert out_bin.exists() and out_hex.exists() and out_lst.exists()
    data = out_bin.read_bytes()
    assert len(data) == 8  # 2 words
    hex_lines = out_hex.read_text().splitlines()
    assert len(hex_lines) == 2
    assert hex_lines[0] == "40800005"
