"""ISS ALU correctness against independent Python arithmetic, with random
operands plus explicit edge cases for SRA/ROR/BFE/SEXT/BREV/SLT/SLTU/SLTIU."""

import random

import pytest

from tools.tempo import asm, isa, iss


def run_one(mnemonic, rd, rs, rt=None, imm=None, r1=0, r2=0):
    """Assemble+run a single R- or I-type ALU instruction on thread 0 and
    return rd's resulting value."""
    lines = [f"li r1, {r1 & 0xFFFFFFFF}", f"li r2, {r2 & 0xFFFFFFFF}"]
    if rt is not None:
        lines.append(f"{mnemonic.lower()} r3, r1, r2")
    else:
        lines.append(f"{mnemonic.lower()} r3, r1, {imm}")
    lines.append("halt 0")
    m = iss.Machine()
    m.load_words(asm.assemble("\n".join(lines) + "\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    return m.regs(0)[3]


def s32(v):
    return isa.sign_extend(v, 32)


def u32(v):
    return v & 0xFFFFFFFF


RNG = random.Random("alu-tests")


@pytest.mark.parametrize("trial", range(200))
def test_add_sub_and_or_xor(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    b = RNG.randint(0, 0xFFFFFFFF)
    assert run_one("add", 3, 1, rt=2, r1=a, r2=b) == u32(a + b)
    assert run_one("sub", 3, 1, rt=2, r1=a, r2=b) == u32(a - b)
    assert run_one("and", 3, 1, rt=2, r1=a, r2=b) == (a & b)
    assert run_one("or", 3, 1, rt=2, r1=a, r2=b) == (a | b)
    assert run_one("xor", 3, 1, rt=2, r1=a, r2=b) == (a ^ b)


@pytest.mark.parametrize("trial", range(100))
def test_shifts_random(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    n = RNG.randint(0, 31)
    assert run_one("sll", 3, 1, rt=2, r1=a, r2=n) == u32(a << n)
    assert run_one("srl", 3, 1, rt=2, r1=a, r2=n) == (a >> n)
    assert run_one("sra", 3, 1, rt=2, r1=a, r2=n) == u32(s32(a) >> n)


@pytest.mark.parametrize("n", [0, 1, 5, 31])
def test_sra_edge_cases_negative_and_positive(n):
    # SRA of a negative number must sign-extend (fill with 1s).
    assert run_one("sra", 3, 1, rt=2, r1=0x80000000, r2=n) == u32(s32(0x80000000) >> n)
    assert run_one("sra", 3, 1, rt=2, r1=0x7FFFFFFF, r2=n) == (0x7FFFFFFF >> n)
    assert run_one("sra", 3, 1, rt=2, r1=0xFFFFFFFF, r2=n) == 0xFFFFFFFF  # -1 >> n == -1


@pytest.mark.parametrize("trial", range(100))
def test_ror_random(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    n = RNG.randint(0, 31)
    expected = u32((a >> n) | (a << (32 - n))) if n else a
    assert run_one("ror", 3, 1, rt=2, r1=a, r2=n) == expected


def test_ror_zero_amount_is_identity():
    assert run_one("ror", 3, 1, rt=2, r1=0xDEADBEEF, r2=0) == 0xDEADBEEF


@pytest.mark.parametrize("trial", range(100))
def test_slt_sltu(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    b = RNG.randint(0, 0xFFFFFFFF)
    assert run_one("slt", 3, 1, rt=2, r1=a, r2=b) == (1 if s32(a) < s32(b) else 0)
    assert run_one("sltu", 3, 1, rt=2, r1=a, r2=b) == (1 if a < b else 0)


@pytest.mark.parametrize(
    "a,b",
    [(0, 0), (0xFFFFFFFF, 0), (0, 0xFFFFFFFF), (0x80000000, 0x7FFFFFFF), (5, 5)],
)
def test_slt_sltu_edge_cases(a, b):
    assert run_one("slt", 3, 1, rt=2, r1=a, r2=b) == (1 if s32(a) < s32(b) else 0)
    assert run_one("sltu", 3, 1, rt=2, r1=a, r2=b) == (1 if a < b else 0)


@pytest.mark.parametrize("trial", range(100))
def test_sltiu_edge_cases_sign_extend_then_unsigned_compare(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    imm = RNG.randint(-32768, 32767)
    expected = 1 if a < u32(imm) else 0
    assert run_one("sltiu", 3, 1, imm=imm, r1=a) == expected


@pytest.mark.parametrize("imm", [-1, -32768, 32767, 0])
def test_sltiu_specific(imm):
    # sext(imm) as a big unsigned number when imm is negative.
    assert run_one("sltiu", 3, 1, imm=imm, r1=0) == (1 if 0 < u32(imm) else 0)
    assert run_one("sltiu", 3, 1, imm=imm, r1=0xFFFFFFFF) == (1 if 0xFFFFFFFF < u32(imm) else 0)


@pytest.mark.parametrize("trial", range(50))
def test_brev(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    expected = int(format(a, "032b")[::-1], 2)
    m = iss.Machine()
    m.load_words(asm.assemble(f"li r1, {a}\nbrev r2, r1\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[2] == expected


@pytest.mark.parametrize("bit", [0, 1, 7, 15, 31])
def test_sext(bit):
    for val in (0, 1, (1 << bit), 0xFFFFFFFF):
        m = iss.Machine()
        m.load_words(asm.assemble(f"li r1, {val}\nsext r2, r1, {bit}\nhalt 0\n"))
        m.threads[0].run = True
        assert m.run_until_halted(1000)
        width = bit + 1
        expected = isa.sign_extend(val & ((1 << width) - 1), width) & 0xFFFFFFFF
        assert m.regs(0)[2] == expected, (bit, val)


def test_sext_byte_matches_python_int8():
    for val in (0x7F, 0x80, 0xFF, 0x00, 0x55, 0xAA):
        m = iss.Machine()
        m.load_words(asm.assemble(f"li r1, {val}\nsext r2, r1, 7\nhalt 0\n"))
        m.threads[0].run = True
        assert m.run_until_halted(1000)
        expected = (val - 256 if val >= 128 else val) & 0xFFFFFFFF
        assert m.regs(0)[2] == expected


@pytest.mark.parametrize("trial", range(50))
def test_bfe_random(trial):
    a = RNG.randint(0, 0xFFFFFFFF)
    pos = RNG.randint(0, 31)
    width = RNG.randint(1, 32 - pos) if pos < 32 else 1
    width = min(width, 32)
    m = iss.Machine()
    m.load_words(asm.assemble(f"li r1, {a}\nbfe r2, r1, {pos}, {width}\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    expected = (a >> pos) & ((1 << width) - 1)
    assert m.regs(0)[2] == expected


def test_bfe_identity():
    a = 0xCAFEBABE
    m = iss.Machine()
    m.load_words(asm.assemble(f"li r1, {a}\nbfe r2, r1, 0, 32\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[2] == a


def test_lui_addi_ori_immediates():
    m = iss.Machine()
    m.load_words(asm.assemble("lui r1, 0x1234\nori r1, r1, 0x5678\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[1] == 0x12345678


def test_r0_hardwired_zero():
    m = iss.Machine()
    m.load_words(asm.assemble("addi r0, r0, 5\nadd r1, r0, r0\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.regs(0)[0] == 0
    assert m.regs(0)[1] == 0
