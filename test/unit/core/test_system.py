"""Thread-scheduling, unit-op-bus, control-plane and host-arbiter tests
for tempo_core/tempo_arb (test/unit/core). See docs/spec/ARCH.md sections
2-5 and docs/spec/NOTES-core.md.
"""
import cocotb
from cocotb.triggers import RisingEdge, Timer

import enc
from tb_util import (
    Asm, assert_halts_ok, begin_reset, end_reset, haltcode_of, halted_bit,
    load_program, pc_of, prog, read_reg, run_to_halt, setup, start_clock,
)


# --------------------------------------------------------------- isolation
@cocotb.test()
async def test_thread_isolation_and_commit_cadence(dut):
    """Thread 0's fixed loop takes the same cycle count whether thread 1
    is idle or busy-looping, and each thread commits exactly one
    instruction every 2 cycles while both run."""
    a0 = Asm()
    a0.emit(enc.li(1, 40))
    a0.label("loop0")
    a0.emit(enc.addi(2, 2, 1))
    a0.branch(enc.djnz, "loop0", 1)
    a0.emit(enc.halt(0))
    words0 = a0.resolve()

    a1 = Asm()
    a1.label("spin")
    a1.jump(enc.j, "spin")
    words1 = a1.resolve()

    # scenario 1: thread 1 idle
    await setup(dut, program=words0)
    n_idle = await run_to_halt(dut, 0, run_value=0b01)
    assert haltcode_of(dut, 0) == 0

    # scenario 2: thread 1 busy-looping
    await setup(dut, program=words0, program1=words1, pc_init_1=0x100)
    n_busy = await run_to_halt(dut, 0, run_value=0b11)
    assert haltcode_of(dut, 0) == 0

    assert n_idle == n_busy, "thread 0 cycle count differs: idle=%d busy=%d" % (n_idle, n_busy)

    # commit cadence + non-overlap, sampled over a fresh bounded run
    await setup(dut, program=words0, program1=words1, pc_init_1=0x100)
    dut.run.value = 0b11
    t0, t1 = [], []
    both_same_cycle = False
    for n in range(1, 61):
        await RisingEdge(dut.clk)
        cd = int(dut.commit_dbg.value)
        if cd & 1:
            t0.append(n)
        if cd & 2:
            t1.append(n)
        if (cd & 1) and (cd & 2):
            both_same_cycle = True
    assert not both_same_cycle, "both threads committed on the same cycle"
    # drop the first couple of thread-0 commits (the LI pseudo-op) and
    # check steady-state ADDI/DJNZ spacing; thread 1's tight `j self` loop
    # commits every 2 cycles from the start.
    gaps0 = [t0[i + 1] - t0[i] for i in range(2, len(t0) - 1)]
    gaps1 = [t1[i + 1] - t1[i] for i in range(len(t1) - 1)]
    assert gaps0 and all(g == 2 for g in gaps0), "thread 0 commit gaps: %r" % gaps0
    assert gaps1 and all(g == 2 for g in gaps1), "thread 1 commit gaps: %r" % gaps1


# --------------------------------------------------------------- unit ops
@cocotb.test()
async def test_blocking_unit_op_stall_count_and_u_first(dut):
    """stall_count=5 takes exactly 6 attempts (12 cycles); u_first is 1
    only on the first. Also exercises rd <- u_rd on completion (v0.1.1:
    every completing unit op writes rd unconditionally)."""
    words = prog(enc.inp(3), enc.halt(0))
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 5
    dut.u_stub.stub_rd.value = 0xCAFEF00D
    dut.run.value = 1

    attempts = []
    n = 0
    while not (halted_bit(dut, 0)):
        await RisingEdge(dut.clk)
        n += 1
        if int(dut.u_req.value) == 1:
            attempts.append((n, int(dut.u_first.value)))
        assert n < 2000, "timed out waiting for HALT"

    assert len(attempts) == 6, "expected 6 attempts, got %r" % (attempts,)
    assert attempts[0][1] == 1, "u_first must be 1 on the first attempt: %r" % (attempts,)
    assert all(a[1] == 0 for a in attempts[1:]), "u_first must be 0 on re-issues: %r" % (attempts,)
    gaps = [attempts[i + 1][0] - attempts[i][0] for i in range(len(attempts) - 1)]
    assert gaps == [2, 2, 2, 2, 2], "attempts should be one execute-cycle (2 clk) apart: %r" % gaps
    assert haltcode_of(dut, 0) == 0
    assert await read_reg(dut, 0, 3) == 0xCAFEF00D


@cocotb.test()
async def test_unit_op_always_completes_when_stall_count_zero(dut):
    words = prog(enc.rdtime(2), enc.halt(0))
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 0
    dut.u_stub.stub_rd.value = 0x11223344
    dut.run.value = 1
    attempts = []
    n = 0
    while not halted_bit(dut, 0):
        await RisingEdge(dut.clk)
        n += 1
        if int(dut.u_req.value) == 1:
            attempts.append(int(dut.u_first.value))
        assert n < 2000
    assert attempts == [1], "always-complete op should be exactly one attempt: %r" % attempts
    assert await read_reg(dut, 0, 2) == 0x11223344


@cocotb.test()
async def test_alu_result_unaffected_by_unit_stub_state(dut):
    """A non-unit-op (ADD) must not be influenced by whatever the unit
    stub happens to be holding."""
    words = prog(enc.li(1, 3), enc.li(2, 4), enc.add(3, 1, 2), enc.halt(0))
    await setup(dut, program=words)
    dut.u_stub.stub_rd.value = 0xFFFFFFFF
    dut.u_stub.stall_count.value = 9  # would hang the test if it ever leaked into an ADD's done
    dut.run.value = 1
    await assert_halts_ok(dut, 0)
    assert await read_reg(dut, 0, 3) == 7


@cocotb.test()
async def test_to_flag_write_and_bto_bnto(dut):
    # TO set -> BTO taken
    a_ = Asm()
    a_.emit(enc.inp(1))
    a_.branch(enc.bto, "taken")
    a_.emit(enc.halt(1))
    a_.label("taken")
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 0
    dut.u_stub.stub_flag_we.value = 1
    dut.u_stub.stub_flag.value = 1
    dut.run.value = 1
    await assert_halts_ok(dut, 0)

    # TO clear -> BTO not taken
    words = a_.resolve()
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 0
    dut.u_stub.stub_flag_we.value = 1
    dut.u_stub.stub_flag.value = 0
    dut.run.value = 1
    await run_to_halt(dut, 0)
    assert haltcode_of(dut, 0) == 1, "BTO should not have taken the branch"

    # TO clear -> BNTO taken
    a_ = Asm()
    a_.emit(enc.inp(1))
    a_.branch(enc.bnto, "taken")
    a_.emit(enc.halt(1))
    a_.label("taken")
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 0
    dut.u_stub.stub_flag_we.value = 1
    dut.u_stub.stub_flag.value = 0
    dut.run.value = 1
    await assert_halts_ok(dut, 0)

    # to_q reflects the same flag directly
    assert int(dut.to_q.value) & 1 == 0


# ----------------------------------------------------------------- control
@cocotb.test()
async def test_halt_code_readback(dut):
    words = prog(enc.halt(0x2A))
    await setup(dut, program=words)
    await run_to_halt(dut, 0)
    assert haltcode_of(dut, 0) == 0x2A
    assert pc_of(dut, 0) == 1  # PC left at the instruction after HALT


@cocotb.test()
async def test_halted_thread_frees_memory_port_for_host(dut):
    words = prog(enc.halt(0))
    await setup(dut, program=words)
    await run_to_halt(dut, 0)  # thread 1 never ran either -> core fully idle
    await RisingEdge(dut.clk)
    dut.h_req.value = 1
    dut.h_we.value = 0
    dut.h_addr.value = 5
    await Timer(1, unit="ns")
    assert int(dut.h_grant.value) == 1, "host should be granted immediately when the core is idle"
    dut.h_req.value = 0


@cocotb.test()
async def test_host_steal_after_16_cycles(dut):
    a_ = Asm()
    a_.label("spin")
    a_.jump(enc.j, "spin")
    words0 = a_.resolve()
    words1 = a_.resolve()
    await setup(dut, program=words0, program1=words1, pc_init_1=0x100)
    dut.run.value = 0b11
    # let both threads get going so c_req is asserted continuously
    for _ in range(4):
        await RisingEdge(dut.clk)

    dut.h_req.value = 1
    dut.h_we.value = 0
    dut.h_addr.value = 7
    n = 0
    while True:
        await Timer(1, unit="ns")
        if int(dut.h_grant.value) == 1:
            break
        await RisingEdge(dut.clk)
        n += 1
        assert n <= 20, "host was not granted within STEAL(=16)+margin cycles"
    assert n == 16, "expected the host to be denied for exactly 16 cycles, got %d" % n
    dut.h_req.value = 0


@cocotb.test()
async def test_step_completes_exactly_one_instruction(dut):
    words = prog(enc.addi(1, 1, 1), enc.addi(1, 1, 1), enc.addi(1, 1, 1), enc.halt(0))
    await setup(dut, program=words)
    assert dut.run.value == 0

    dut.step.value = 0b01
    await RisingEdge(dut.clk)
    dut.step.value = 0b00
    for _ in range(6):
        await RisingEdge(dut.clk)
    assert await read_reg(dut, 0, 1) == 1
    assert pc_of(dut, 0) == 1

    # idle for many more cycles with no further step/run: nothing changes
    for _ in range(20):
        await RisingEdge(dut.clk)
    assert await read_reg(dut, 0, 1) == 1
    assert pc_of(dut, 0) == 1

    dut.step.value = 0b01
    await RisingEdge(dut.clk)
    dut.step.value = 0b00
    for _ in range(6):
        await RisingEdge(dut.clk)
    assert await read_reg(dut, 0, 1) == 2
    assert pc_of(dut, 0) == 2


@cocotb.test()
async def test_treset(dut):
    a_ = Asm()
    a_.emit(enc.li(1, 0x1234))
    a_.label("spin")
    a_.jump(enc.j, "spin")
    words = a_.resolve()
    await setup(dut, program=words)
    dut.run.value = 0b01
    for _ in range(10):
        await RisingEdge(dut.clk)
    assert await read_reg(dut, 0, 1) == 0x1234
    assert pc_of(dut, 0) != 0

    dut.run.value = 0b00
    dut.treset.value = 0b01
    await RisingEdge(dut.clk)
    dut.treset.value = 0b00
    await RisingEdge(dut.clk)
    assert pc_of(dut, 0) == 0
    assert await read_reg(dut, 0, 1) == 0
    assert halted_bit(dut, 0) == 0


@cocotb.test()
async def test_pc_we(dut):
    # thread 0 never run; park a HALT(0x55) at word 20 and redirect PC there
    await setup(dut, program=None)
    load_program(dut, [enc.halt(0x55)], base=20)
    dut.pc_we.value = 0b01
    dut.pc_wdata.value = 20
    await RisingEdge(dut.clk)
    dut.pc_we.value = 0b00
    await Timer(1, unit="ns")
    assert pc_of(dut, 0) == 20
    await run_to_halt(dut, 0)
    assert haltcode_of(dut, 0) == 0x55

    # pc_we is ignored while running: redirecting mid-loop must not divert it
    a_ = Asm()
    a_.emit(enc.li(1, 3))
    a_.label("loop")
    a_.branch(enc.djnz, "loop", 1)
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await setup(dut, program=words)
    load_program(dut, [enc.halt(0x99)], base=900)
    dut.run.value = 0b01
    await RisingEdge(dut.clk)
    dut.pc_we.value = 0b01
    dut.pc_wdata.value = 900
    await RisingEdge(dut.clk)
    dut.pc_we.value = 0b00
    await run_to_halt(dut, 0)
    assert haltcode_of(dut, 0) == 0, "pc_we must be ignored while the thread is running"


@cocotb.test()
async def test_dbg_rdata_r0_and_per_thread(dut):
    words0 = prog(enc.li(1, 0x1111), enc.halt(0))
    words1 = prog(enc.li(1, 0x2222), enc.halt(0))
    await setup(dut, program=words0, program1=words1, pc_init_1=0x100)
    dut.run.value = 0b11
    await run_to_halt(dut, 0, run_value=0b11)
    await run_to_halt(dut, 1, run_value=0b11)
    assert await read_reg(dut, 0, 0) == 0
    assert await read_reg(dut, 1, 0) == 0
    assert await read_reg(dut, 0, 1) == 0x1111
    assert await read_reg(dut, 1, 1) == 0x2222


@cocotb.test()
async def test_illegal_opcode_is_nop_and_sticky(dut):
    bad = enc.enc(0x1B)  # undefined opcode, all other fields 0
    words = prog(bad, enc.halt(0))
    await setup(dut, program=words)
    assert int(dut.illegal.value) == 0
    await run_to_halt(dut, 0)
    assert haltcode_of(dut, 0) == 0, "the illegal opcode should execute as a NOP, not block HALT"
    assert int(dut.illegal.value) == 1

    dut.illegal_clr.value = 1
    await RisingEdge(dut.clk)
    dut.illegal_clr.value = 0
    await RisingEdge(dut.clk)
    assert int(dut.illegal.value) == 0


@cocotb.test()
async def test_program_unaffected_by_host_port_contention(dut):
    """ARCH.md section 4 (arbiter) and NOTES-core.md: the host may take the
    memory port from the core after STEAL=16 cycles of waiting; a request the
    core makes and is not granted is simply made again, so a program computes
    the same result however host accesses interleave with its loads and
    fetches. Thread 0 sums 12 words with LW/ADD pairs, thread 1 spins (so the core
    requests every cycle and the host can reach its steal), while the host reads
    continuously (h_req held), for every start phase of the host against the
    program (0..35 cycles); the host's steal falls on a different cycle of the
    load sequence in each, including the cycle after a load, in which the
    core's next fetch request can be denied.
    Provenance: generated fault g049 (fetch_pending set by `||` instead of
    `&&` of fetch_issued and mem_grant in the load write-back cycle)."""
    vals = [3 * i + 1 for i in range(12)]
    expected = sum(vals) & 0xFFFFFFFF
    a_ = Asm()
    a_.emit(enc.li(2, 0x200))
    for i in range(12):
        a_.emit(enc.lw(1, 2, 4 * i))
        a_.emit(enc.add(3, 3, 1))
    a_.emit(enc.halt(0))
    words = a_.resolve()
    spin = Asm()
    spin.label("spin")
    spin.jump(enc.j, "spin")
    words1 = spin.resolve()

    await start_clock(dut)
    for phase in range(36):
        await begin_reset(dut)
        dut.pc_init_1.value = 0x100
        load_program(dut, words)
        load_program(dut, words1, base=0x100)
        load_program(dut, vals, base=0x80)
        await end_reset(dut)
        dut.run.value = 0b11     # thread 1 spins, so the core requests every cycle
        for _ in range(phase):
            await RisingEdge(dut.clk)
        dut.h_req.value = 1
        dut.h_we.value = 0
        dut.h_addr.value = 0x3F0 >> 2
        n = 0
        while not halted_bit(dut, 0):
            await RisingEdge(dut.clk)
            n += 1
            assert n < 4000, f"phase {phase}: thread 0 did not halt under host contention"
        dut.h_req.value = 0
        assert haltcode_of(dut, 0) == 0, f"phase {phase}: halt code {haltcode_of(dut, 0)}"
        got = await read_reg(dut, 0, 3)
        assert got == expected, f"phase {phase}: r3={got} expected {expected}"
        dut.run.value = 0


@cocotb.test()
async def test_unit_op_sub_field_all_eight_values(dut):
    """ISA.md: in the SER, CRC and SYS groups the rt field is the sub-opcode,
    which the core passes to the units as the 3-bit u_sub. Eight SYS
    instructions with rt = 5, 2, 7, 0, 4, 1, 6, 3 must reach the unit bus
    with those values, in that order.
    Provenance: generated fault g052 of the second draw (rt_f declared two
    bits wide, so sub-opcodes 4..7 arrived as 0..3)."""
    subs = [5, 2, 7, 0, 4, 1, 6, 3]
    words = prog(*[enc.enc(enc.OP_SYS, rt=s) for s in subs], enc.halt(0))
    await setup(dut, program=words)
    dut.u_stub.stall_count.value = 0
    dut.run.value = 1
    seen = []
    n = 0
    while not halted_bit(dut, 0):
        await RisingEdge(dut.clk)
        n += 1
        if int(dut.u_req.value) == 1:
            seen.append((int(dut.u_op.value), int(dut.u_sub.value)))
        assert n < 2000, "timed out waiting for HALT"
    assert seen == [(enc.OP_SYS, s) for s in subs], "u_op/u_sub seen on the unit bus: %r" % (seen,)


@cocotb.test()
async def test_memory_read_data_holds_between_reads(dut):
    """src/tempo_mem.v (header) and ARCH.md section 4: rdata is registered
    and holds its value until the next enabled read. A program of loads and
    stores runs on thread 0 and then halts (thread 1 is not started), so the
    memory sees reads, writes and many cycles in which it is not enabled.
    Checked on every clock edge: unless the cycle was an enabled read, rdata
    after the edge equals rdata before it. The loop also requires that it saw
    a disabled cycle whose address held a word different from rdata, so the
    check is not vacuous.
    Provenance: generated fault g041 of the second draw (rdata_r loaded on
    `en || !we` instead of `en && !we`)."""
    a_ = Asm()
    a_.emit(enc.li(2, 0x200))
    for i in range(6):
        a_.emit(enc.lw(1, 2, 4 * i))
        a_.emit(enc.add(3, 3, 1))
        a_.emit(enc.sw(3, 2, 4 * (i + 8)))
    a_.emit(enc.halt(0))
    words = a_.resolve()
    await start_clock(dut)
    await begin_reset(dut)
    load_program(dut, words)
    load_program(dut, [0x1000_0001 * (i + 3) & 0xFFFFFFFF for i in range(8)], base=0x200 // 4)
    await end_reset(dut)
    dut.run.value = 1
    mem = dut.u_mem
    could_show = 0
    prev = None
    for n in range(600):
        await RisingEdge(dut.clk)
        en, we, addr, rdata = int(mem.en.value), int(mem.we.value), int(mem.addr.value), int(mem.rdata.value)
        if prev is not None:
            p_en, p_we, p_addr, p_rdata, p_word = prev
            if not (p_en and not p_we):
                assert rdata == p_rdata, "cycle %d: rdata changed from %#x to %#x without an enabled read (en=%d we=%d addr=%#x)" % (
                    n, p_rdata, rdata, p_en, p_we, p_addr)
                if not p_en and not p_we and p_word != p_rdata:
                    could_show += 1
        prev = (en, we, addr, rdata, int(mem.mem[addr].value))
    assert halted_bit(dut, 0), "the program did not halt"
    assert could_show > 0, "no disabled cycle addressed a word different from rdata: the check cannot fail"
