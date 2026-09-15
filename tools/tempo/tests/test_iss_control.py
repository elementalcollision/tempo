"""Control flow: branches, DJNZ/BBS/BBC/BTO, JAL/JR/RET, and the NT=2
barrel cost model (an N-instruction ALU loop on thread 0 costs exactly 2N
cycles, regardless of whether thread 1 is idle or busy)."""

import pytest

from tools.tempo import asm, iss


def run(src, cycles=5000):
    m = iss.Machine()
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    ok = m.run_until_halted(cycles)
    assert ok, "program did not halt"
    return m


@pytest.mark.parametrize(
    "mnem,a,b,taken",
    [
        ("beq", 5, 5, True), ("beq", 5, 6, False),
        ("bne", 5, 6, True), ("bne", 5, 5, False),
        ("blt", -1, 1, True), ("blt", 1, -1, False),
        ("bge", 1, -1, True), ("bge", -1, 1, False),
        ("bltu", 1, 0xFFFFFFFF, True), ("bltu", 0xFFFFFFFF, 1, False),
        ("bgeu", 0xFFFFFFFF, 1, True), ("bgeu", 1, 0xFFFFFFFF, False),
    ],
)
def test_conditional_branches(mnem, a, b, taken):
    src = f"""
        li r1, {a & 0xFFFFFFFF}
        li r2, {b & 0xFFFFFFFF}
        {mnem} r1, r2, taken
        halt 1
taken:  halt 2
    """
    m = run(src)
    assert m.haltcode(0) == (2 if taken else 1)


def test_djnz_counts_down_and_stops_at_zero():
    m = run("""
        li r1, 3
loop:   djnz r1, loop
        halt 0
    """)
    assert m.regs(0)[1] == 0
    assert m.haltcode(0) == 0


def test_djnz_single_iteration():
    m = run("li r1, 1\ndjnz r1, here\nhalt 1\nhere: halt 2\n")
    # rd=1 decremented to 0 -> branch NOT taken (0 means stop)
    assert m.haltcode(0) == 1


@pytest.mark.parametrize("bit,val,expect_set", [(0, 1, True), (0, 0, False), (7, 0x80, True), (31, 0x80000000, True)])
def test_bbs_bbc(bit, val, expect_set):
    src = f"""
        li r1, {val}
        bbs r1, {bit}, is_set
        halt 1
is_set: halt 2
    """
    m = run(src)
    assert m.haltcode(0) == (2 if expect_set else 1)

    src2 = f"""
        li r1, {val}
        bbc r1, {bit}, is_clear
        halt 1
is_clear: halt 2
    """
    m2 = run(src2)
    assert m2.haltcode(0) == (1 if expect_set else 2)


def test_bto_bnto():
    # POPNB on empty H2C sets TO=1; blocking POP afterwards would hang, so
    # just check the flag/branch directly.
    m = run("""
        popnb r1
        bto  to_set
        halt 1
to_set: halt 2
    """)
    assert m.haltcode(0) == 2

    m2 = iss.Machine()
    m2.load_words(asm.assemble("""
        popnb r1
        bnto to_clear
        halt 1
to_clear: halt 2
    """))
    m2.push(99)  # host-side: fills H2C, which popnb (core-side) reads
    m2.threads[0].run = True
    assert m2.run_until_halted(5000)
    assert m2.haltcode(0) == 2
    assert m2.regs(0)[1] == 99


def test_jal_sets_link_and_jumps_jr_returns():
    m = run("""
        jal r7, sub
        halt 9
sub:    addi r1, r1, 1
        jr   r7
    """)
    # jr r7 jumps back to word after `jal` (halt 9), so it halts with code 9
    assert m.haltcode(0) == 9
    assert m.regs(0)[1] == 1


def test_jalr_and_ret_pseudo():
    m = run("""
        call sub
        halt 9
sub:    inc  r1
        ret
    """)
    assert m.haltcode(0) == 9
    assert m.regs(0)[1] == 1


def test_j_absolute_target():
    m = run("""
        j target
        halt 1
        .org 10
target: halt 2
    """)
    assert m.haltcode(0) == 2


@pytest.mark.parametrize("n", [1, 5, 50, 200])
def test_cost_model_thread1_idle(n):
    src = "li r1, 0\n" + "addi r1, r1, 1\n" * n + "halt 0\n"
    m = iss.Machine()
    m.load_words(asm.assemble(src))
    m.threads[0].run = True
    n_instrs = n + 2  # li + n*addi + halt
    m.run(2 * n_instrs)
    assert m.halted(0)
    assert m.regs(0)[1] == n
    assert m.time == 2 * n_instrs


@pytest.mark.parametrize("n", [1, 5, 50, 200])
def test_cost_model_thread1_busy_does_not_perturb_thread0(n):
    src = "li r1, 0\n" + "addi r1, r1, 1\n" * n + "halt 0\n"
    busy = "busy: addi r1, r1, 1\nb busy\n"
    m = iss.Machine()
    m.load_words(asm.assemble(src), 0)
    m.load_words(asm.assemble(busy), iss.MEM_WORDS // 2)
    m.threads[0].run = True
    m.threads[1].pc = iss.MEM_WORDS // 2
    m.threads[1].run = True
    n_instrs = n + 2
    m.run(2 * n_instrs)
    assert m.halted(0)
    assert m.regs(0)[1] == n
    assert m.time == 2 * n_instrs
    # thread 1 made independent progress too (never stalled by thread 0)
    assert m.regs(1)[1] > 0


def test_retired_counts_instructions_committed():
    m = run("li r1, 0\naddi r1,r1,1\naddi r1,r1,1\nhalt 0\n")
    assert m.retired(0) == 4  # li(1 word)+2 addi+halt


def test_halt_pc_points_after_halt_for_resume():
    m = iss.Machine()
    m.load_words(asm.assemble("halt 5\naddi r1,r1,1\nhalt 6\n"))
    m.threads[0].run = True
    m.run(10)
    assert m.halted(0) and m.haltcode(0) == 5
    assert m.pc(0) == 1  # points at the instruction after HALT
    # host resumes: run bit is independent, but must clear halted explicitly
    m.threads[0].halted = False
    m.run_until_halted(1000)
    assert m.haltcode(0) == 6
    assert m.regs(0)[1] == 1
