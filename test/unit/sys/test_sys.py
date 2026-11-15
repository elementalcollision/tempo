"""cocotb tests for tempo_sys (src/tempo_sys.v, which instantiates
src/tempo_fifo.v for its C2H/H2C queues).

Drives PUSH/POP/SIGSET/SIGCLR/WAITSIG/IRQ/RDSTAT over the unit bus
(OP_SYS=0x1F, sub-opcode u_sub per docs/spec/CHANGELOG.md v0.1.1) plus the
host-facing ports (h_push/h_pop/flags_clr/irq_mask/...) and the status
inputs tempo_sys takes from other blocks (to_q/late_q/w_pending_q/
w_overrun_q/toq_level/run_active/halted).

tempo_fifo's own push/pop/ordering correctness is already covered by
test/unit/fifo; these tests focus on tempo_sys's op semantics and wiring
(TO flags, W1C, atomic WAITSIGC clear, RDSTAT field packing, the
"room"/rescue logic documented in docs/spec/NOTES-sys.md).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tempo_bus import (  # noqa: E402
    OP_SYS,
    SUB_IRQ,
    SUB_POP,
    SUB_PUSH,
    SUB_RDSTAT,
    SUB_SIGCLR,
    SUB_SIGSET,
    SUB_WAITSIG,
    idle_unit_bus,
    make_rng,
    reset_dut,
    start_clock,
    unit_op,
)

import cocotb  # noqa: E402
from cocotb.triggers import ReadOnly, RisingEdge  # noqa: E402

NT = 2


def idle_host_bus(dut):
    dut.h_push.value        = 0
    dut.h_push_data.value   = 0
    dut.h_pop.value         = 0
    dut.h_h2c_ovf_clr.value = 0
    dut.flags_clr.value     = 0
    dut.irq_mask.value      = 0
    dut.to_q.value          = 0
    dut.late_q.value        = 0
    dut.w_pending_q.value   = 0
    dut.w_overrun_q.value   = 0
    dut.toq_level.value     = 0
    dut.run_active.value    = 0
    dut.halted.value        = 0


async def reset_sys(dut, cycles=3):
    idle_unit_bus(dut)
    idle_host_bus(dut)
    await reset_dut(dut, cycles=cycles)


async def sys_op(dut, sub, tid=0, f=0, a=0, imm=0, max_attempts=64):
    return await unit_op(dut, OP_SYS, sub=sub, tid=tid, f=f, a=a, imm=imm,
                          max_attempts=max_attempts)


async def do_push(dut, tid, val, nb=False, max_attempts=64):
    return await sys_op(dut, SUB_PUSH, tid=tid, f=1 if nb else 0, a=val,
                         max_attempts=max_attempts)


async def do_pop(dut, tid, nb=False, max_attempts=64):
    return await sys_op(dut, SUB_POP, tid=tid, f=1 if nb else 0,
                         max_attempts=max_attempts)


async def do_sigset(dut, tid, mask):
    return await sys_op(dut, SUB_SIGSET, tid=tid, imm=mask)


async def do_sigclr(dut, tid, mask):
    return await sys_op(dut, SUB_SIGCLR, tid=tid, imm=mask)


async def do_waitsig(dut, tid, mask, clear=False, max_attempts=64):
    return await sys_op(dut, SUB_WAITSIG, tid=tid, f=1 if clear else 0,
                         imm=mask, max_attempts=max_attempts)


async def do_irq(dut, tid, mask):
    return await sys_op(dut, SUB_IRQ, tid=tid, imm=mask)


async def do_rdstat(dut, tid, clear=False):
    rd, _, _ = await sys_op(dut, SUB_RDSTAT, tid=tid, f=1 if clear else 0)
    return rd


async def host_pop_word(dut):
    """Pulse h_pop for one cycle; return the word that was popped (sampled
    pre-edge, i.e. the head that this pulse removes).

    h_pop is set *before* the ReadOnly sample (not after): cocotb forbids
    writing a signal while already in the ReadOnly phase of the same time
    step, so every helper here follows drive_cycle's pattern from
    test/unit/fifo: write first, then ReadOnly, then RisingEdge.
    """
    dut.h_pop.value = 1
    await ReadOnly()
    assert int(dut.h_c2h_empty.value) == 0, "host_pop_word called while C2H empty"
    word = int(dut.h_pop_data.value)
    await RisingEdge(dut.clk)
    dut.h_pop.value = 0
    await RisingEdge(dut.clk)
    return word


async def host_push_word(dut, val):
    """Pulse h_push=val for one cycle; return h_push_ok sampled that cycle."""
    dut.h_push.value      = 1
    dut.h_push_data.value = val & 0xFFFFFFFF
    await ReadOnly()
    ok = int(dut.h_push_ok.value)
    await RisingEdge(dut.clk)
    dut.h_push.value = 0
    await RisingEdge(dut.clk)
    return ok


# ======================================================================
# Reset / basic wiring
# ======================================================================

@cocotb.test()
async def test_reset_state(dut):
    await start_clock(dut)
    await reset_sys(dut)
    await ReadOnly()
    assert int(dut.h_c2h_empty.value) == 1
    assert int(dut.h_h2c_full.value) == 0
    assert int(dut.h_c2h_level.value) == 0
    assert int(dut.h_h2c_level.value) == 0
    assert int(dut.flags_q.value) == 0
    assert int(dut.sig_q.value) == 0
    assert int(dut.h_h2c_ovf.value) == 0
    assert int(dut.irq.value) == 0
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_outside_sys_group_no_done(dut):
    await start_clock(dut)
    await reset_sys(dut)
    for op in (0x00, 0x1D, 0x1E, 0x08, 0x3F):
        dut.u_op.value    = op & 0x3F
        dut.u_sub.value   = 0
        dut.u_tid.value   = 0
        dut.u_f.value     = 0
        dut.u_a.value     = 0
        dut.u_imm.value   = 0
        dut.u_first.value = 1
        dut.u_req.value   = 1
        await ReadOnly()
        assert int(dut.u_done.value) == 0, f"u_done asserted for foreign op 0x{op:02x}"
        await RisingEdge(dut.clk)
        dut.u_req.value = 0
        await RisingEdge(dut.clk)


@cocotb.test()
async def test_undefined_subop_is_harmless_nop(dut):
    """u_sub==7 is undefined for SYS: must complete (u_done=1) with no effect."""
    await start_clock(dut)
    await reset_sys(dut)
    rd, flag, flag_we = await sys_op(dut, sub=7, tid=0)
    await ReadOnly()
    assert int(dut.sig_q.value) == 0
    assert int(dut.flags_q.value) == 0
    assert int(dut.h_c2h_level.value) == 0
    await RisingEdge(dut.clk)


# ======================================================================
# PUSH / PUSHNB (C2H) and POP / POPNB (H2C), levels, ordering, blocking
# ======================================================================

@cocotb.test()
async def test_push_pop_basic_levels_and_order(dut):
    await start_clock(dut)
    await reset_sys(dut)

    values = [0x1000, 0x2000, 0x3000, 0x4000]
    for i, v in enumerate(values):
        rd, flag, flag_we = await do_push(dut, tid=0, val=v)
        await ReadOnly()
        assert int(dut.h_c2h_level.value) == i + 1
        await RisingEdge(dut.clk)

    popped = []
    for _ in values:
        popped.append(await host_pop_word(dut))
    assert popped == values, [hex(v) for v in popped]
    await ReadOnly()
    assert int(dut.h_c2h_empty.value) == 1
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_fifo_words_are_32_bits_wide_both_directions(dut):
    """ISA.md (PUSH/POP, 0x1F.0 / 0x1F.1): PUSH rs sends the full 32-bit
    register to the host FIFO and POP returns a full 32-bit word; the host
    FIFOs carry 32-bit words (HOST.md PUSH/POP: 4 bytes per word). Words with
    bit 31 set, bit 0 set and every bit set must come through unchanged in
    both directions. Provenance: generated fault g021 (C2H FIFO width 31)."""
    await start_clock(dut)
    await reset_sys(dut)
    words = [0x80000000, 0xFFFFFFFF, 0xA5A5A5A5, 0x00000001]
    for v in words:
        await do_push(dut, tid=0, val=v)
    got = [await host_pop_word(dut) for _ in words]
    assert got == words, [hex(v) for v in got]

    for v in words:
        assert await host_push_word(dut, v) == 1
    back = []
    for _ in words:
        rd, _, _ = await do_pop(dut, tid=1)
        back.append(rd)
    assert back == words, [hex(v) for v in back]


@cocotb.test()
async def test_push_blocking_when_full_host_pop_releases(dut):
    await start_clock(dut)
    await reset_sys(dut)

    for v in (1, 2, 3, 4):
        await do_push(dut, tid=0, val=v)
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 4
    await RisingEdge(dut.clk)

    push_task = cocotb.start_soon(do_push(dut, tid=0, val=99))
    for _ in range(8):
        await RisingEdge(dut.clk)  # let it stall on several re-attempts

    popped0 = await host_pop_word(dut)
    assert popped0 == 1

    await push_task  # must now complete

    remaining = [await host_pop_word(dut) for _ in range(4)]
    assert remaining == [2, 3, 4, 99], remaining


@cocotb.test()
async def test_pushnb_to_flag(dut):
    await start_clock(dut)
    await reset_sys(dut)

    rd, flag, flag_we = await do_push(dut, tid=0, val=0xAA, nb=True)
    assert flag_we and not flag, "PUSHNB into non-full C2H must clear TO"
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 1
    await RisingEdge(dut.clk)

    for v in (2, 3, 4):
        await do_push(dut, tid=0, val=v, nb=True)
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 4
    await RisingEdge(dut.clk)

    rd, flag, flag_we = await do_push(dut, tid=0, val=0xBAD, nb=True)
    assert flag_we and flag, "PUSHNB into full C2H (no simultaneous host pop) must set TO"
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 4, "nothing pushed when TO"
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_pop_blocking_until_host_pushes(dut):
    await start_clock(dut)
    await reset_sys(dut)

    pop_task = cocotb.start_soon(do_pop(dut, tid=1))
    for _ in range(8):
        await RisingEdge(dut.clk)

    ok = await host_push_word(dut, 0x77)
    assert ok == 1

    rd, flag, flag_we = await pop_task
    assert rd == 0x77
    await ReadOnly()
    assert int(dut.h_h2c_level.value) == 0
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_popnb(dut):
    await start_clock(dut)
    await reset_sys(dut)

    rd, flag, flag_we = await do_pop(dut, tid=0, nb=True)
    assert flag_we and flag and rd == 0, "POPNB on empty H2C: TO set, rd=0"

    ok = await host_push_word(dut, 0x55)
    assert ok == 1

    rd, flag, flag_we = await do_pop(dut, tid=0, nb=True)
    assert flag_we and not flag and rd == 0x55, "POPNB on non-empty: pop, TO clear"

    rd, flag, flag_we = await do_pop(dut, tid=0, nb=True)
    assert flag_we and flag and rd == 0, "H2C empty again after the pop"


@cocotb.test()
async def test_host_ovf(dut):
    await start_clock(dut)
    await reset_sys(dut)

    for v in (1, 2, 3, 4):
        ok = await host_push_word(dut, v)
        assert ok == 1
    await ReadOnly()
    assert int(dut.h_h2c_full.value) == 1
    assert int(dut.h_h2c_ovf.value) == 0
    await RisingEdge(dut.clk)

    ok = await host_push_word(dut, 0xDEAD)
    assert ok == 0, "push into full H2C with no simultaneous core pop must be rejected"
    await ReadOnly()
    assert int(dut.h_h2c_ovf.value) == 1, "ovf must be set the cycle after the rejected push"
    await RisingEdge(dut.clk)

    # sticky: stays set across idle cycles
    await ReadOnly()
    assert int(dut.h_h2c_ovf.value) == 1
    await RisingEdge(dut.clk)

    dut.h_h2c_ovf_clr.value = 1
    await RisingEdge(dut.clk)
    dut.h_h2c_ovf_clr.value = 0
    await ReadOnly()
    assert int(dut.h_h2c_ovf.value) == 0, "clear pulse must clear it (no new event that cycle)"
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_simultaneous_rescue_c2h(dut):
    """Full C2H + thread PUSH + host pop in the SAME cycle: both happen."""
    await start_clock(dut)
    await reset_sys(dut)

    for v in (1, 2, 3, 4):
        await do_push(dut, tid=0, val=v)
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 4
    await RisingEdge(dut.clk)

    dut.u_op.value    = OP_SYS
    dut.u_sub.value   = SUB_PUSH
    dut.u_tid.value   = 0
    dut.u_f.value     = 0
    dut.u_a.value     = 0x99
    dut.u_req.value   = 1
    dut.u_first.value = 1
    dut.h_pop.value   = 1
    await ReadOnly()
    assert int(dut.u_done.value) == 1, "push must be rescued by the simultaneous host pop"
    assert int(dut.h_c2h_level.value) == 4, "one out, one in: level unchanged (pre-edge)"
    await RisingEdge(dut.clk)
    dut.u_req.value = 0
    dut.h_pop.value = 0
    await ReadOnly()
    assert int(dut.h_c2h_level.value) == 4
    await RisingEdge(dut.clk)

    remaining = [await host_pop_word(dut) for _ in range(4)]
    assert remaining == [2, 3, 4, 0x99], [hex(v) for v in remaining]


@cocotb.test()
async def test_simultaneous_rescue_h2c(dut):
    """Full H2C + host push + thread POP in the SAME cycle: both happen,
    h_push_ok=1 and no overflow is recorded."""
    await start_clock(dut)
    await reset_sys(dut)

    for v in (1, 2, 3, 4):
        await host_push_word(dut, v)
    await ReadOnly()
    assert int(dut.h_h2c_full.value) == 1
    await RisingEdge(dut.clk)

    dut.u_op.value        = OP_SYS
    dut.u_sub.value       = SUB_POP
    dut.u_tid.value       = 0
    dut.u_f.value         = 0
    dut.u_req.value       = 1
    dut.u_first.value     = 1
    dut.h_push.value      = 1
    dut.h_push_data.value = 0x88
    await ReadOnly()
    assert int(dut.u_done.value) == 1
    assert int(dut.u_rd.value) == 1, "pops the current head (1st pushed value)"
    assert int(dut.h_push_ok.value) == 1, "push must be rescued by the simultaneous core pop"
    await RisingEdge(dut.clk)
    dut.u_req.value  = 0
    dut.h_push.value = 0
    await ReadOnly()
    assert int(dut.h_h2c_ovf.value) == 0, "rescued push must not count as an overflow"
    assert int(dut.h_h2c_full.value) == 1, "one out, one in: still full"
    await RisingEdge(dut.clk)

    remaining = []
    for _ in range(4):
        rd, _, _ = await do_pop(dut, tid=1)
        remaining.append(rd)
    assert remaining == [2, 3, 4, 0x88], remaining


# ======================================================================
# SIGSET / SIGCLR / WAITSIG / WAITSIGC
# ======================================================================

@cocotb.test()
async def test_sigset_sigclr(dut):
    await start_clock(dut)
    await reset_sys(dut)

    await do_sigset(dut, tid=0, mask=0b0000_1111)
    await ReadOnly()
    assert int(dut.sig_q.value) == 0b0000_1111
    await RisingEdge(dut.clk)

    await do_sigset(dut, tid=1, mask=0b1000_0000)
    await ReadOnly()
    assert int(dut.sig_q.value) == 0b1000_1111
    await RisingEdge(dut.clk)

    await do_sigclr(dut, tid=0, mask=0b0000_0101)
    await ReadOnly()
    assert int(dut.sig_q.value) == 0b1000_1010
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_waitsig_blocks_until_set(dut):
    await start_clock(dut)
    await reset_sys(dut)

    wait_task = cocotb.start_soon(do_waitsig(dut, tid=0, mask=0b0010_0000))
    for _ in range(8):
        await RisingEdge(dut.clk)

    # unrelated bits don't release it
    await do_sigset(dut, tid=1, mask=0b0000_0001)
    for _ in range(6):
        await RisingEdge(dut.clk)

    await do_sigset(dut, tid=1, mask=0b0010_0000)
    rd, flag, flag_we = await wait_task
    assert not flag_we, "WAITSIG does not write TO"
    await ReadOnly()
    assert int(dut.sig_q.value) & 0b0010_0000, "WAITSIG (f=0) must not clear the bit"
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_waitsigc_atomic_clear_exact_bits(dut):
    await start_clock(dut)
    await reset_sys(dut)

    # sig_q gets extra bits beyond the WAITSIGC mask; only the
    # intersection (mask & set) may be cleared.
    await do_sigset(dut, tid=1, mask=0b0100_1001)

    wait_task = cocotb.start_soon(do_waitsig(dut, tid=0, mask=0b0000_1111, clear=True))
    for _ in range(6):
        await RisingEdge(dut.clk)

    rd, flag, flag_we = await wait_task
    await ReadOnly()
    # bit0 (0b0001) was in the mask and set -> cleared; bit6 (0b0100_0000)
    # was set but outside the mask -> untouched; bit3 (0b0000_1000) was in
    # the mask but never set -> stays clear.
    assert int(dut.sig_q.value) == 0b0100_0000, f"got 0b{int(dut.sig_q.value):08b}"
    await RisingEdge(dut.clk)


# ======================================================================
# IRQ / flags / W1C / irq output
# ======================================================================

@cocotb.test()
async def test_irq_flags_w1c(dut):
    await start_clock(dut)
    await reset_sys(dut)

    await do_irq(dut, tid=0, mask=0b0000_0011)
    await ReadOnly()
    assert int(dut.flags_q.value) == 0b0000_0011
    await RisingEdge(dut.clk)

    await do_irq(dut, tid=1, mask=0b0001_0000)
    await ReadOnly()
    assert int(dut.flags_q.value) == 0b0001_0011
    await RisingEdge(dut.clk)

    dut.flags_clr.value = 0b0000_0001
    await RisingEdge(dut.clk)
    dut.flags_clr.value = 0
    await ReadOnly()
    assert int(dut.flags_q.value) == 0b0001_0010
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_irq_output_mask_bits(dut):
    await start_clock(dut)
    await reset_sys(dut)

    # [7:0] flags & mask
    dut.irq_mask.value = 0
    await do_irq(dut, tid=0, mask=0b0000_0001)
    await ReadOnly()
    assert int(dut.irq.value) == 0, "flag set but mask bit clear -> no irq"
    await RisingEdge(dut.clk)

    dut.irq_mask.value = 0b00_0000_0001
    await ReadOnly()
    assert int(dut.irq.value) == 1
    await RisingEdge(dut.clk)
    dut.irq_mask.value = 0
    dut.flags_clr.value = 0xFF
    await RisingEdge(dut.clk)
    dut.flags_clr.value = 0

    # bit 8: C2H non-empty
    await ReadOnly()
    assert int(dut.irq.value) == 0
    await RisingEdge(dut.clk)
    dut.irq_mask.value = 1 << 8
    await do_push(dut, tid=0, val=1)
    await ReadOnly()
    assert int(dut.irq.value) == 1, "mask[8] & C2H non-empty -> irq"
    await RisingEdge(dut.clk)
    await host_pop_word(dut)
    dut.irq_mask.value = 0

    # bit 9: any halted
    dut.halted.value = 0
    await ReadOnly()
    assert int(dut.irq.value) == 0
    await RisingEdge(dut.clk)
    dut.irq_mask.value = 1 << 9
    dut.halted.value = 0b01
    await ReadOnly()
    assert int(dut.irq.value) == 1, "mask[9] & any halted -> irq"
    await RisingEdge(dut.clk)
    dut.halted.value = 0
    dut.irq_mask.value = 0


# ======================================================================
# RDSTAT / RDSTATC
# ======================================================================

@cocotb.test()
async def test_rdstat_fields(dut):
    await start_clock(dut)
    await reset_sys(dut)

    await do_sigset(dut, tid=0, mask=0b1010_0101)

    dut.to_q.value        = 0b01  # thread 0's TO=1, thread 1's TO=0
    dut.late_q.value      = 0b10  # thread 1's LATE=1
    dut.w_pending_q.value = 0b01  # thread 0 pending
    dut.w_overrun_q.value = 0b10  # thread 1 overrun
    dut.toq_level.value   = (0b10 << 2) | 0b01  # thread0=1, thread1=2
    dut.run_active.value  = 0b10  # thread 1 running, thread 0 not

    await do_push(dut, tid=0, val=1)
    await do_push(dut, tid=0, val=2)  # C2H level = 2
    await host_push_word(dut, 0xAA)   # H2C level = 1

    rd0 = await do_rdstat(dut, tid=0)
    assert (rd0 >> 0) & 1  == 0            # thread id
    assert (rd0 >> 1) & 1  == 1            # TO (to_q[0])
    assert (rd0 >> 2) & 1  == 0            # LATE (late_q[0])
    assert (rd0 >> 3) & 1  == 1            # watcher pending (w_pending_q[0])
    assert (rd0 >> 4) & 1  == 0            # watcher overrun (w_overrun_q[0])
    assert (rd0 >> 5) & 0x7 == 2           # C2H level
    assert (rd0 >> 8) & 0x7 == 1           # H2C level
    assert (rd0 >> 11) & 1 == 1            # other thread (1) running
    assert (rd0 >> 12) & 0xFF == 0b1010_0101  # signal flags
    assert (rd0 >> 20) & 0x3 == 0b01       # own toq level (thread 0)
    assert (rd0 >> 22) == 0                # reserved

    rd1 = await do_rdstat(dut, tid=1)
    assert (rd1 >> 0) & 1  == 1            # thread id
    assert (rd1 >> 1) & 1  == 0            # TO (to_q[1])
    assert (rd1 >> 2) & 1  == 1            # LATE (late_q[1])
    assert (rd1 >> 3) & 1  == 0            # watcher pending (w_pending_q[1])
    assert (rd1 >> 4) & 1  == 1            # watcher overrun (w_overrun_q[1])
    assert (rd1 >> 5) & 0x7 == 2           # C2H level (shared)
    assert (rd1 >> 8) & 0x7 == 1           # H2C level (shared)
    assert (rd1 >> 11) & 1 == 0            # other thread (0) running
    assert (rd1 >> 12) & 0xFF == 0b1010_0101
    assert (rd1 >> 20) & 0x3 == 0b10       # own toq level (thread 1)


@cocotb.test()
async def test_rdstatc_late_clr_pulse(dut):
    await start_clock(dut)
    await reset_sys(dut)

    dut.u_op.value    = OP_SYS
    dut.u_sub.value   = SUB_RDSTAT
    dut.u_tid.value   = 0
    dut.u_f.value     = 1  # RDSTATC
    dut.u_req.value   = 1
    dut.u_first.value = 1
    await ReadOnly()
    assert int(dut.u_done.value) == 1
    assert int(dut.late_clr.value) == 0b01, "late_clr[0] must pulse for tid=0's RDSTATC"
    await RisingEdge(dut.clk)
    dut.u_req.value = 0
    await ReadOnly()
    assert int(dut.late_clr.value) == 0b00, "pulse only, not held"
    await RisingEdge(dut.clk)

    dut.u_tid.value   = 1
    dut.u_req.value   = 1
    dut.u_first.value = 1
    await ReadOnly()
    assert int(dut.late_clr.value) == 0b10, "late_clr[1] must pulse for tid=1's RDSTATC"
    await RisingEdge(dut.clk)
    dut.u_req.value = 0
    await RisingEdge(dut.clk)


@cocotb.test()
async def test_random_push_pop_interleave(dut):
    """Randomized mix of core push/pop and host push/pop, tracking the
    two queues as plain Python lists (tempo_fifo's own semantics are unit
    tested elsewhere; this just checks tempo_sys wires things correctly
    over a longer, less scripted sequence)."""
    await start_clock(dut)
    await reset_sys(dut)
    rng = make_rng("sys-random")

    c2h = []  # thread pushes -> host pops
    h2c = []  # host pushes -> thread pops

    for step in range(60):
        action = rng.choice(["push", "pop_nb", "host_push", "host_pop_nb"])
        if action == "push" and len(c2h) < 4:
            val = rng.getrandbits(16)
            await do_push(dut, tid=step % 2, val=val, nb=True)
            # PUSHNB: only landed if it wasn't full; len<4 guarantees room
            c2h.append(val)
        elif action == "pop_nb":
            rd, flag, flag_we = await do_pop(dut, tid=step % 2, nb=True)
            if not flag:
                assert h2c, "popped without TO but our model thinks h2c is empty"
                expected = h2c.pop(0)
                assert rd == expected, f"pop order mismatch: got {rd:#x} want {expected:#x}"
            else:
                assert not h2c, f"TO set but our model still has {h2c}"
        elif action == "host_push" and len(h2c) < 4:
            val = rng.getrandbits(16)
            ok = await host_push_word(dut, val)
            assert ok == 1
            h2c.append(val)
        elif action == "host_pop_nb":
            await ReadOnly()
            empty = int(dut.h_c2h_empty.value)
            await RisingEdge(dut.clk)
            if not empty and c2h:
                # re-issue as a real pop now that we know it's non-empty
                popped = await host_pop_word(dut)
                expected = c2h.pop(0)
                assert popped == expected, f"host pop order mismatch: got {popped:#x} want {expected:#x}"

    await ReadOnly()
    assert int(dut.h_c2h_level.value) == len(c2h)
    assert int(dut.h_h2c_level.value) == len(h2c)
    await RisingEdge(dut.clk)


async def _waitsig_attempt(dut, tid, mask, first):
    """One attempt of WAITSIG on the unit bus (one cycle, then an idle cycle); returns u_done."""
    dut.u_op.value, dut.u_sub.value, dut.u_tid.value, dut.u_f.value = OP_SYS, SUB_WAITSIG, tid, 0
    dut.u_a.value, dut.u_b.value, dut.u_imm.value = 0, 0, mask
    dut.u_req.value, dut.u_first.value = 1, first
    await ReadOnly()
    done = bool(dut.u_done.value)
    await RisingEdge(dut.clk)
    dut.u_req.value, dut.u_first.value = 0, 0
    await RisingEdge(dut.clk)
    return done


@cocotb.test()
async def test_waitsig_not_done_while_no_masked_bit_is_set(dut):
    """ISA.md (WAITSIG): the instruction completes only once a signal bit in
    its mask is set. test_waitsig_blocks_until_set awaits the completion but
    does not check that it had not come earlier. Here every attempt is driven
    and its u_done read: not done with no bit set, not done after every bit
    outside the mask is set (by the other thread, between attempts, as the
    barrel interleaves them), done after one bit of the mask is set.
    Provenance: generated fault g020 of the second draw (wsig_hit forced
    to 1)."""
    await start_clock(dut)
    await reset_sys(dut)
    mask = 0b0001_0100

    assert not await _waitsig_attempt(dut, 0, mask, 1), "WAITSIG done with no signal bit set"
    for _ in range(3):
        assert not await _waitsig_attempt(dut, 0, mask, 0), "WAITSIG done with no signal bit set"

    await do_sigset(dut, tid=1, mask=0xFF & ~mask)
    for _ in range(3):
        assert not await _waitsig_attempt(dut, 0, mask, 0), "WAITSIG done on bits outside its mask"

    await do_sigset(dut, tid=1, mask=0b0000_0100)
    assert await _waitsig_attempt(dut, 0, mask, 0), "WAITSIG not done although a bit of its mask is set"
    assert int(dut.sig_q.value) == 0xFF & ~0b0001_0000, "WAITSIG (f=0) must not change the signal bits"
