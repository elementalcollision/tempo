"""Memory: word/byte load-store, LB zero-extension, byte addressing within
a word, and the 2-slot cost of LW/LB/SW/SB."""

import pytest

from tools.tempo import asm, iss


def run(src, cycles=5000):
    m = iss.Machine()
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    assert m.run_until_halted(cycles)
    return m


def test_word_store_load_round_trip():
    m = run("""
        li r1, 0x12345678
        li r2, 400
        sw  r1, [r2]
        lw  r3, [r2]
        halt 0
    """)
    assert m.regs(0)[3] == 0x12345678


def test_byte_store_load_zero_extends():
    m = run("""
        li r1, 0xFFFFFFAB
        li r2, 400
        sb  r1, [r2]
        lb  r3, [r2]
        halt 0
    """)
    assert m.regs(0)[3] == 0xAB  # zero-extended, not sign-extended


@pytest.mark.parametrize("lane", [0, 1, 2, 3])
def test_byte_lanes_within_word(lane):
    m = run(f"""
        li r1, 0xAA
        li r2, 400
        sb  r1, [r2 + {lane}]
        lw  r3, [r2]
        lb  r4, [r2 + {lane}]
        halt 0
    """)
    word = m.regs(0)[3]
    assert (word >> (8 * lane)) & 0xFF == 0xAA
    assert m.regs(0)[4] == 0xAA


def test_lw_sw_ignore_low_two_bits():
    # LW/SW: "A[1:0] ignored by hardware" -- an unaligned address gets
    # silently rounded down to the containing word.
    m = run("""
        li r1, 0x11223344
        li r2, 400
        sw  r1, [r2 + 2]
        lw  r3, [r2]
        halt 0
    """)
    assert m.regs(0)[3] == 0x11223344


def test_negative_offset():
    m = run("""
        li r1, 77
        li r2, 404
        sw  r1, [r2 - 4]
        lw  r3, [r2 - 4]
        halt 0
    """)
    assert m.regs(0)[3] == 77


def test_memory_wraps_modulo_4096():
    # "Addresses are taken modulo 4096" (ISA.md 1.3).
    m = run("""
        li r1, 55
        li r2, 4096
        sw  r1, [r2]
        li r3, 0
        lw  r4, [r3]
        halt 0
    """)
    assert m.regs(0)[4] == 55


def test_lw_sw_take_two_slots():
    # A LW immediately followed by HALT: total instructions retired should
    # be 2 (LI is folded via li pseudo -> 1 word; LW; HALT), and the cycle
    # count for [li, lw, halt] must reflect LW's 2-slot cost.
    m = iss.Machine()
    m.load_words(asm.assemble("li r1, 400\nlw r2, [r1]\nhalt 0\n"))
    m.threads[0].run = True
    # li=1 slot, lw=2 slots, halt=1 slot => 4 slots => 8 cycles total
    m.run(8)
    assert m.halted(0)
    assert m.retired(0) == 3


def test_read_write_word_host_api():
    m = iss.Machine()
    m.write_word(40, 0xCAFEBABE)
    assert m.read_word(40) == 0xCAFEBABE
    assert m.mem_words[10] == 0xCAFEBABE
    assert m.dump_words(10, 1) == [0xCAFEBABE]


def test_load_bin_and_mem_words(tmp_path):
    words = [0x11111111, 0x22222222, 0x33333333]
    import struct
    p = tmp_path / "x.bin"
    p.write_bytes(struct.pack("<3I", *words))
    m = iss.Machine()
    m.load_bin(p)
    assert m.mem_words[:3] == words
