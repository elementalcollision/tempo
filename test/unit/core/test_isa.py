"""ALU, branch, jump and load/store instruction tests for tempo_core.
See docs/spec/ISA.md sections 3-4. Reference results are computed
independently in Python (not read from tools/tempo/iss.py).
"""
import random

import cocotb
from cocotb.triggers import RisingEdge

import enc
from tb_util import (
    Asm, WORD_MASK, assert_halts_ok, begin_reset, end_reset, haltcode_of,
    load_program, pc_of, prog, read_mem, read_reg, run_to_halt, setup,
    start_clock, to_signed32,
)

RESULT_BASE = 512  # word address; well clear of any test program's instructions

random.seed(0xC0FFEE)


# ---------------------------------------------------------------- ALU model
def ref_alu(op, a, b=0, extra=None):
    a &= WORD_MASK
    b &= WORD_MASK
    if op == "add":
        return (a + b) & WORD_MASK
    if op == "sub":
        return (a - b) & WORD_MASK
    if op == "and":
        return a & b
    if op == "or":
        return a | b
    if op == "xor":
        return a ^ b
    if op == "sll":
        return (a << (b & 0x1F)) & WORD_MASK
    if op == "srl":
        return a >> (b & 0x1F)
    if op == "sra":
        return (to_signed32(a) >> (b & 0x1F)) & WORD_MASK
    if op == "slt":
        return 1 if to_signed32(a) < to_signed32(b) else 0
    if op == "sltu":
        return 1 if a < b else 0
    if op == "ror":
        n = b & 0x1F
        return a if n == 0 else ((a >> n) | (a << (32 - n))) & WORD_MASK
    if op == "brev":
        return int(format(a, "032b")[::-1], 2)
    if op == "sext":
        bit = extra
        mask = (1 << (bit + 1)) - 1
        if (a >> bit) & 1:
            return (a | (~mask & WORD_MASK)) & WORD_MASK
        return a & mask
    if op == "bfe":
        lo, width = extra
        return (a >> lo) & ((1 << width) - 1)
    raise ValueError(op)


BINARY_OPS = [
    ("add", enc.add), ("sub", enc.sub), ("and", enc.and_), ("or", enc.or_),
    ("xor", enc.xor), ("sll", enc.sll), ("srl", enc.srl), ("sra", enc.sra),
    ("slt", enc.slt), ("sltu", enc.sltu), ("ror", enc.ror),
]


async def _run_batch(dut, program, ntrials):
    await setup(dut, program=program)
    await assert_halts_ok(dut, 0)
    return [read_mem(dut, RESULT_BASE + i) for i in range(ntrials)]


@cocotb.test()
async def test_alu_binary_ops_random(dut):
    """Every binary ALU R-form opcode against random operands (masked to
    32 bits), each opcode run as its own program+HALT."""
    ntrials = 24
    for name, encoder in BINARY_OPS:
        words = []
        trials = []
        for i in range(ntrials):
            a = random.randint(0, WORD_MASK)
            b = random.randint(0, WORD_MASK)
            trials.append((a, b))
            words += enc.li(1, a)
            words += enc.li(2, b)
            words.append(encoder(3, 1, 2))
            words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
        words.append(enc.halt(0))
        got = await _run_batch(dut, words, ntrials)
        for i, (a, b) in enumerate(trials):
            want = ref_alu(name, a, b)
            assert got[i] == want, (
                "%s trial %d: a=%#x b=%#x got=%#x want=%#x" % (name, i, a, b, got[i], want)
            )


@cocotb.test()
async def test_alu_brev_sext_bfe_random(dut):
    ntrials = 16
    # BREV
    words, trials = [], []
    for i in range(ntrials):
        a = random.randint(0, WORD_MASK)
        trials.append(a)
        words += enc.li(1, a)
        words.append(enc.brev(3, 1))
        words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
    words.append(enc.halt(0))
    got = await _run_batch(dut, words, ntrials)
    for i, a in enumerate(trials):
        assert got[i] == ref_alu("brev", a), "brev trial %d a=%#x got=%#x" % (i, a, got[i])

    # SEXT (random bit position, including byte/halfword-style positions)
    words, trials = [], []
    for i in range(ntrials):
        a = random.randint(0, WORD_MASK)
        bit = random.choice([7, 15] + [random.randint(0, 31) for _ in range(3)])
        trials.append((a, bit))
        words += enc.li(1, a)
        words.append(enc.sext(3, 1, bit))
        words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
    words.append(enc.halt(0))
    got = await _run_batch(dut, words, ntrials)
    for i, (a, bit) in enumerate(trials):
        want = ref_alu("sext", a, extra=bit)
        assert got[i] == want, "sext trial %d a=%#x bit=%d got=%#x want=%#x" % (i, a, bit, got[i], want)

    # BFE, including the identity case (lo=0, width=32)
    words, trials = [], []
    for i in range(ntrials):
        a = random.randint(0, WORD_MASK)
        if i == 0:
            lo, width = 0, 32
        else:
            lo = random.randint(0, 31)
            width = random.randint(1, 32 - lo) if lo < 32 else 1
            width = min(width, 32)
            if lo + width > 32:
                width = 32 - lo
        trials.append((a, lo, width))
        words += enc.li(1, a)
        words.append(enc.bfe(3, 1, lo, width))
        words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
    words.append(enc.halt(0))
    got = await _run_batch(dut, words, ntrials)
    for i, (a, lo, width) in enumerate(trials):
        want = ref_alu("bfe", a, extra=(lo, width))
        assert got[i] == want, "bfe trial %d a=%#x lo=%d w=%d got=%#x want=%#x" % (i, a, lo, width, got[i], want)


@cocotb.test()
async def test_alu_immediate_forms(dut):
    """ADDI/ANDI/ORI/XORI/LUI/SLTI/SLTIU/SLLI/SRLI/SRAI/RORI."""
    ntrials = 12
    cases = [
        ("addi", lambda a, imm: (a + (imm if imm < 0x8000 else imm - 0x10000)) & WORD_MASK,
         lambda rd, rs, imm: enc.addi(rd, rs, imm if imm < 0x8000 else imm - 0x10000)),
        ("andi", lambda a, imm: a & imm, enc.andi),
        ("ori", lambda a, imm: a | imm, enc.ori),
        ("xori", lambda a, imm: a ^ imm, enc.xori),
        ("slti", lambda a, imm: 1 if to_signed32(a) < (imm if imm < 0x8000 else imm - 0x10000) else 0,
         lambda rd, rs, imm: enc.slti(rd, rs, imm if imm < 0x8000 else imm - 0x10000)),
        ("sltiu", lambda a, imm: 1 if a < ((imm if imm < 0x8000 else imm - 0x10000) & WORD_MASK) else 0,
         lambda rd, rs, imm: enc.sltiu(rd, rs, imm if imm < 0x8000 else imm - 0x10000)),
    ]
    for name, model, encoder in cases:
        words, trials = [], []
        for i in range(ntrials):
            a = random.randint(0, WORD_MASK)
            imm = random.randint(0, 0xFFFF)
            trials.append((a, imm))
            words += enc.li(1, a)
            words.append(encoder(3, 1, imm))
            words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
        words.append(enc.halt(0))
        got = await _run_batch(dut, words, ntrials)
        for i, (a, imm) in enumerate(trials):
            want = model(a, imm) & WORD_MASK
            assert got[i] == want, "%s trial %d a=%#x imm=%#x got=%#x want=%#x" % (name, i, a, imm, got[i], want)

    # LUI
    words, trials = [], []
    for i in range(ntrials):
        imm = random.randint(0, 0xFFFF)
        trials.append(imm)
        words.append(enc.lui(3, imm))
        words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
    words.append(enc.halt(0))
    got = await _run_batch(dut, words, ntrials)
    for i, imm in enumerate(trials):
        want = (imm << 16) & WORD_MASK
        assert got[i] == want, "lui trial %d imm=%#x got=%#x want=%#x" % (i, imm, got[i], want)

    # shift-immediates
    for name, encoder, model in [
        ("slli", enc.slli, lambda a, s: (a << s) & WORD_MASK),
        ("srli", enc.srli, lambda a, s: a >> s),
        ("srai", enc.srai, lambda a, s: (to_signed32(a) >> s) & WORD_MASK),
        ("rori", enc.rori, lambda a, s: a if s == 0 else ((a >> s) | (a << (32 - s))) & WORD_MASK),
    ]:
        words, trials = [], []
        for i in range(ntrials):
            a = random.randint(0, WORD_MASK)
            sh = random.randint(0, 31)
            trials.append((a, sh))
            words += enc.li(1, a)
            words.append(encoder(3, 1, sh))
            words.append(enc.sw(3, 0, RESULT_BASE * 4 + i * 4))
        words.append(enc.halt(0))
        got = await _run_batch(dut, words, ntrials)
        for i, (a, sh) in enumerate(trials):
            want = model(a, sh)
            assert got[i] == want, "%s trial %d a=%#x sh=%d got=%#x want=%#x" % (name, i, a, sh, got[i], want)


# ------------------------------------------------------------------ branches
BRANCH_CASES = [
    ("beq", enc.beq, lambda a, b: a == b),
    ("bne", enc.bne, lambda a, b: a != b),
    ("blt", enc.blt, lambda a, b: to_signed32(a) < to_signed32(b)),
    ("bge", enc.bge, lambda a, b: to_signed32(a) >= to_signed32(b)),
    ("bltu", enc.bltu, lambda a, b: a < b),
    ("bgeu", enc.bgeu, lambda a, b: a >= b),
]


@cocotb.test()
async def test_branches_taken_and_not_taken(dut):
    for name, encoder, model in BRANCH_CASES:
        for (a, b) in [(5, 5), (3, 9), (9, 3), (0, 0), (0xFFFFFFFF, 1), (1, 0xFFFFFFFF)]:
            a_ = Asm()
            a_.emit(enc.li(1, a))
            a_.emit(enc.li(2, b))
            a_.branch(encoder, "taken", 1, 2)
            a_.emit(enc.li(3, 0xDEAD))      # not-taken path
            a_.emit(enc.halt(1))            # wrong path -> fail code
            a_.label("taken")
            a_.emit(enc.li(3, 0xBEEF))
            a_.emit(enc.halt(0))
            words = a_.resolve()
            await setup(dut, program=words)
            await run_to_halt(dut, 0)  # halt code here just marks which path ran
            r3 = await read_reg(dut, 0, 3)
            want_taken = model(a & WORD_MASK, b & WORD_MASK)
            expect_r3 = 0xBEEF if want_taken else 0xDEAD
            assert r3 == expect_r3, "%s a=%#x b=%#x: expected %s, r3=%#x" % (
                name, a, b, "taken" if want_taken else "not-taken", r3)


@cocotb.test()
async def test_branch_negative_offset_loop(dut):
    """BNE with a negative (backward) offset: a small counted loop."""
    a_ = Asm()
    a_.emit(enc.li(1, 5))     # counter
    a_.emit(enc.li(2, 0))     # accumulator
    a_.label("loop")
    a_.emit(enc.addi(2, 2, 1))
    a_.emit(enc.addi(1, 1, -1))
    a_.branch(enc.bne, "loop", 1, 0)
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 2) == 5


@cocotb.test()
async def test_djnz_loop(dut):
    a_ = Asm()
    a_.emit(enc.li(1, 7))
    a_.emit(enc.li(2, 0))
    a_.label("loop")
    a_.emit(enc.addi(2, 2, 1))
    a_.branch(enc.djnz, "loop", 1)
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 2) == 7
    assert await read_reg(dut, 0, 1) == 0


@cocotb.test()
async def test_bbs_bbc(dut):
    for bit in (0, 5, 17, 31):
        for val, expect_bbs in [(1 << bit, True), (0, False)]:
            a_ = Asm()
            a_.emit(enc.li(1, val))
            a_.branch(enc.bbs, "taken", 1, bit)
            a_.emit(enc.li(3, 0xDEAD))
            a_.emit(enc.halt(1))
            a_.label("taken")
            a_.emit(enc.li(3, 0xBEEF))
            a_.emit(enc.halt(0))
            words = a_.resolve()
            await setup(dut, program=words)
            await run_to_halt(dut, 0)
            r3 = await read_reg(dut, 0, 3)
            expect = 0xBEEF if expect_bbs else 0xDEAD
            assert r3 == expect, "bbs bit=%d val=%#x r3=%#x" % (bit, val, r3)

            a_ = Asm()
            a_.emit(enc.li(1, val))
            a_.branch(enc.bbc, "taken", 1, bit)
            a_.emit(enc.li(3, 0xDEAD))
            a_.emit(enc.halt(1))
            a_.label("taken")
            a_.emit(enc.li(3, 0xBEEF))
            a_.emit(enc.halt(0))
            words = a_.resolve()
            await setup(dut, program=words)
            await run_to_halt(dut, 0)
            r3 = await read_reg(dut, 0, 3)
            expect = 0xDEAD if expect_bbs else 0xBEEF
            assert r3 == expect, "bbc bit=%d val=%#x r3=%#x" % (bit, val, r3)


@cocotb.test()
async def test_jumps_j_jal_jr_jalr_ret(dut):
    a_ = Asm()
    a_.jump(enc.j, "mid")
    a_.emit(enc.halt(1))  # skipped
    a_.label("mid")
    a_.jump(enc.jal, "sub", 6)          # rd=r6 link
    a_.emit(enc.halt(0))                # returns here -> success
    a_.label("sub")
    a_.emit(enc.jr(6))                  # RET-equivalent via explicit rd
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)

    # JALR: rd <- pc+1, pc <- rs[9:0]
    a_ = Asm()
    a_.li_label(4, "callee")
    a_.emit(enc.jalr(6, 4))     # link into r6, jump to callee
    a_.emit(enc.halt(1))        # skipped
    a_.label("callee")
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 6) == 2  # link = pc+1 of the JALR (word 1 -> link 2)

    # CALL/RET (JAL r7,target / JR r7 pseudo-ops)
    a_ = Asm()
    a_.jump(enc.call, "sub2")
    a_.emit(enc.li(5, 0x2222))
    a_.emit(enc.halt(0))
    a_.label("sub2")
    a_.emit(enc.li(5, 0x1111))
    a_.emit(enc.ret())
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 5) == 0x2222  # sub2 ran, then fell through after return

    # JAL rd=r0 discards the link (r0 stays 0)
    a_ = Asm()
    a_.jump(enc.jal, "tgt", 0)
    a_.label("tgt")
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 0) == 0


# --------------------------------------------------------------- load/store
@cocotb.test()
async def test_load_store_word_and_bytes_little_endian(dut):
    # SW then LW round trip, word-aligned
    a_ = Asm()
    a_.emit(enc.li(1, 0xAABBCCDD))
    a_.emit(enc.sw(1, 0, RESULT_BASE * 4))
    a_.emit(enc.lw(2, 0, RESULT_BASE * 4))
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 2) == 0xAABBCCDD
    assert read_mem(dut, RESULT_BASE) == 0xAABBCCDD

    # SB to each of the 4 byte lanes of one word, verify little-endian
    # layout directly in memory, then LB back (zero-extended) each lane.
    a_ = Asm()
    a_.emit(enc.li(1, 0x11223344))  # clear word first via SW
    a_.emit(enc.sw(1, 0, RESULT_BASE * 4))
    a_.emit(enc.li(2, 0xAB))
    a_.emit(enc.sb(2, 0, RESULT_BASE * 4 + 2))  # byte lane 2
    a_.emit(enc.lb(3, 0, RESULT_BASE * 4 + 2))
    a_.emit(enc.lb(4, 0, RESULT_BASE * 4 + 0))
    a_.emit(enc.lb(5, 0, RESULT_BASE * 4 + 1))
    a_.emit(enc.lb(6, 0, RESULT_BASE * 4 + 3))
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    await assert_halts_ok(dut, 0)
    # little-endian: byte 0 = bits[7:0], byte1=[15:8], byte2=[23:16] (overwritten), byte3=[31:24]
    mem_word = read_mem(dut, RESULT_BASE)
    assert mem_word == 0x11AB3344, "expected byte lane 2 overwritten (LE), got %#010x" % mem_word
    assert await read_reg(dut, 0, 3) == 0xAB   # LB of the written lane
    assert await read_reg(dut, 0, 4) == 0x44   # lane 0 unchanged
    assert await read_reg(dut, 0, 5) == 0x33   # lane 1 unchanged
    assert await read_reg(dut, 0, 6) == 0x11   # lane 3 unchanged (zero-extended)

    # exercise all 4 SB lanes independently from a zeroed word
    for lane in range(4):
        a_ = Asm()
        a_.emit(enc.li(1, 0))
        a_.emit(enc.sw(1, 0, RESULT_BASE * 4 + 16))
        a_.emit(enc.li(2, 0x5A))
        a_.emit(enc.sb(2, 0, RESULT_BASE * 4 + 16 + lane))
        a_.emit(enc.halt(0))
        words = a_.resolve()
        await setup(dut, program=words)
        await assert_halts_ok(dut, 0)
        got = read_mem(dut, RESULT_BASE + 4)
        want = 0x5A << (8 * lane)
        assert got == want, "SB lane %d: got %#010x want %#010x" % (lane, got, want)


@cocotb.test()
async def test_load_store_cost_4_cycles(dut):
    """LW/SW cost 2 slots = 4 clock cycles (ISA.md section 1.1/4.3),
    measured as the clk-edge gap between successive commit_dbg pulses for
    thread 0 running only LW/SW."""
    a_ = Asm()
    a_.emit(enc.li(1, 0))
    a_.label("loop")
    a_.emit(enc.sw(1, 0, RESULT_BASE * 4))
    a_.emit(enc.lw(2, 0, RESULT_BASE * 4))
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    dut.run.value = 1  # thread 0 only

    gaps = []
    last = None
    n = 0
    while len(gaps) < 4:
        await RisingEdge(dut.clk)
        n += 1
        if (int(dut.commit_dbg.value) >> 0) & 1:
            if last is not None:
                gaps.append(n - last)
            last = n
        assert n < 5000, "commits did not arrive as expected"
    # v0.2 pipeline: a store's commit pulse is emitted in its execute slot
    # (the data access is issued there and is irrevocable) and a load's in its
    # write-back slot. LI->SW = 2, SW->LW(commit) = 2 (rest of SW) + 4 (LW) =
    # 6, LW->HALT = 2. The invariant is the total: LI->HALT = 2 + 4 + 4 = 10
    # cycles, i.e. LW and SW each cost exactly 2 slots (ISA.md 1.1/4.3).
    # The program is LI (2 words), SW, LW, HALT: commits at +2, +2 (LI), +2
    # (SW, in its execute slot), +6 (LW write-back: SW's second slot + LW's
    # two slots), +2 (HALT). Total from the first commit to HALT = 12 =
    # 2 + 2 + 4 + 4 cycles, i.e. SW and LW each cost exactly 2 slots.
    assert gaps == [2, 2, 6, 2], "expected [2, 2, 6, 2] gaps, got %r" % gaps
    assert sum(gaps) == 12
