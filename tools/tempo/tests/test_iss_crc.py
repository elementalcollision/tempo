"""CRC engine tests: CRC-8, CRC-5-USB, CRC-16-USB, CRC-32 against a
bitwise reference CRC implementation written independently here (not
reusing any TEMPO code), per ISA.md 4.8: the hardware/ISS keeps the value
left-aligned and right-aligns it on read; reflected-OUTPUT and xorout are
explicitly a software job (BREV/SRLI + XOR), not done by CRCRD."""

import pytest

from tools.tempo import asm, iss


# --------------------------------------------------------------------
# Independent bitwise reference (MSB-first shift register), written from
# first principles -- NOT derived from tools/tempo/iss.py's implementation.
# --------------------------------------------------------------------

def ref_crc_raw(data_bytes, width, poly, init, refin):
    mask = (1 << width) - 1
    crc = init & mask
    for byte in data_bytes:
        bit_order = range(0, 8) if refin else range(7, -1, -1)
        for i in bit_order:
            bit = (byte >> i) & 1
            msb = (crc >> (width - 1)) & 1
            fb = msb ^ bit
            crc = (crc << 1) & mask
            if fb:
                crc ^= poly
    return crc


def reflect(value, width):
    bits = format(value & ((1 << width) - 1), "0{}b".format(width))
    return int(bits[::-1], 2)


def ref_crc_final(data_bytes, width, poly, init, refin, refout, xorout):
    raw = ref_crc_raw(data_bytes, width, poly, init, refin)
    if refout:
        raw = reflect(raw, width)
    return raw ^ xorout


CHECK_DATA = b"123456789"


def iss_crc_raw(data_bytes, width, poly, init, refin):
    """Drive the ISS's CRC engine exactly as firmware would and return the
    raw (right-aligned, not reflected/xored) CRCRD value."""
    cfg = ((width - 1) & 0x1F) | ((1 if refin else 0) << 8)
    lines = [f"li r1, {cfg}", "crccfg r1", f"li r2, {init}", "crcinit r2", f"li r3, {poly}", "crcpoly r3"]
    for byte in data_bytes:
        lines.append(f"li r4, {byte}")
        lines.append("crcfeed r4, 8")
    lines.append("crcrd r5")
    lines.append("halt 0")
    m = iss.Machine()
    m.load_words(asm.assemble("\n".join(lines) + "\n"))
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    return m.regs(0)[5]


@pytest.mark.parametrize(
    "name,width,poly,init,refin,refout,xorout,expected_check",
    [
        ("CRC-8", 8, 0x07, 0x00, False, False, 0x00, 0xF4),
        ("CRC-5-USB", 5, 0x05, 0x1F, True, True, 0x1F, 0x19),
        ("CRC-16-USB", 16, 0x8005, 0xFFFF, True, True, 0xFFFF, 0xB4C8),
        ("CRC-32", 32, 0x04C11DB7, 0xFFFFFFFF, True, True, 0xFFFFFFFF, 0xCBF43926),
    ],
)
def test_crc_against_independent_reference_and_iss(name, width, poly, init, refin, refout, xorout, expected_check):
    # 1. self-consistency: two independently-written implementations agree
    #    (this file's ref_crc_raw is not derived from iss.py's CRC code).
    ref_raw = ref_crc_raw(CHECK_DATA, width, poly, init, refin)
    iss_raw = iss_crc_raw(CHECK_DATA, width, poly, init, refin)
    assert iss_raw == ref_raw, (name, hex(iss_raw), hex(ref_raw))

    # 2. the well-known "check" value for each named CRC (all four are
    #    standard catalogue entries with refin=refout, i.e. the raw
    #    register happens to already be the reflected form for our test
    #    vectors here since refin==refout for all four -- reflect+xor
    #    still applied explicitly to mirror what real firmware must do).
    final = ref_crc_final(CHECK_DATA, width, poly, init, refin, refout, xorout)
    assert final == expected_check, (name, hex(final))


def test_crc32_end_to_end_including_software_reflect_and_xor():
    # Full pipeline including the BREV+SRLI+XOR software step (ISA.md 4.8),
    # done IN ASSEMBLY, matching how real firmware would compute a
    # standard (reflected-output) CRC-32.
    lines = [
        "li r1, 31",          # width-1=31 (width 32), refin=1 (bit8)
        "ori r1, r1, 0x100",
        "crccfg r1",
        "li r2, 0xFFFFFFFF",
        "crcinit r2",
    ]
    poly = 0x04C11DB7
    lines += [f"li r3, %lo({poly})", f"lui r6, %hi({poly})", "or r3, r3, r6", "crcpoly r3"]
    for byte in CHECK_DATA:
        lines.append(f"li r4, {byte}")
        lines.append("crcfeed r4, 8")
    lines += [
        "crcrd r5",
        "brev r5, r5",         # reflect all 32 bits (refout, width=32 -> no shift needed)
        "li r6, 0xFFFFFFFF",
        "xor r5, r5, r6",      # xorout
        "halt 0",
    ]
    m = iss.Machine()
    m.load_words(asm.assemble("\n".join(lines) + "\n"))
    m.threads[0].run = True
    assert m.run_until_halted(20000)
    assert m.regs(0)[5] == 0xCBF43926


def test_crc_reset_defaults():
    m = iss.Machine()
    th = m.threads[0]
    assert th.crc_width == 32
    assert th.crc_poly == 0
    assert th.crc_l == 0
    assert th.crc_refin is False


def test_crc_is_per_thread_independent():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        li  r1, 7
        crccfg r1
        li  r2, 0x07
        crcpoly r2
        li  r3, 0xAB
        crcfeed r3, 8
        crcrd r4
        halt 0
    """), 0)
    m.load_words(asm.assemble("""
        li  r1, 7
        crccfg r1
        li  r2, 0x07
        crcpoly r2
        li  r3, 0xCD
        crcfeed r3, 8
        crcrd r4
        halt 0
    """), iss.MEM_WORDS // 2)
    m.threads[1].pc = iss.MEM_WORDS // 2
    m.threads[0].run = True
    m.threads[1].run = True
    assert m.run_until_halted(20000)
    assert m.regs(0)[4] != m.regs(1)[4]
    assert m.regs(0)[4] == ref_crc_raw([0xAB], 8, 0x07, 0, False)
    assert m.regs(1)[4] == ref_crc_raw([0xCD], 8, 0x07, 0, False)


def test_crc_survives_thread_reset_unaffected():
    # ARCH.md sec 5: a thread reset clears armed samples/watcher/timed-FIFO
    # but CRC state is explicitly unaffected.
    m = iss.Machine()
    m.load_words(asm.assemble("""
        li  r1, 7
        crccfg r1
        li  r2, 0x07
        crcpoly r2
        li  r3, 0xAB
        crcfeed r3, 8
    """))
    m.threads[0].run = True
    m.run(60)
    before = m.threads[0].crc_l
    assert before != 0
    m.write_csr(0x02, 1 << 8)  # rst0 pulse
    assert m.threads[0].crc_l == before
    assert m.threads[0].regs[1] == 0  # but registers ARE cleared
