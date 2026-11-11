"""Which operations set LATE, and when: the exact "already reached" rule, WAITT, a queued
entry that becomes overdue. ISA.md 1.2, 1.5, 4.5 (clarified in v0.1.5, CHANGELOG.md).

Distances below are stamp - T, where T is time_q in the cycle the op is pushed (arms, for INT)
-- predicted with predict_done_time() for the op's first attempt, and cross-checked against the
t_done issue() returns. LATE is judged in that one cycle:

  tempo_tio.v  toq_late_set = toq_push_accept && reached(time_q, toq_push_time)
  tempo_tio.v  int_late_set = int_arm && reached(time_q, u_a)
  tempo_tio.v  late_r is set by toq_late_set || int_late_set and by nothing else
"""

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import (
    OP_CLRP,
    OP_INT,
    OP_OUTP,
    OP_OUTT,
    OP_SETP,
    OP_WAITT,
    issue,
    predict_done_time,
    pulse_late_clr,
    setup,
    start_pout_monitor,
    tick,
    u32,
    wait_until_sampled,
)

DISTANCES = (-100, -5, -1, 0, 1, 2, 3, 10)


def late(dut, tid):
    return (int(dut.late_q.value) >> tid) & 1


async def first_change(sim, samples, start, mask, old, until):
    """time_q of the first sample after `start` in which (pout & mask) != old."""
    await wait_until_sampled(sim, samples, until, margin=3)
    for tm, po in samples[start:]:
        if (po & mask) != old:
            return tm
    return None


async def timed_push(dut, sim, samples, kind, tid, dist, mask):
    """Push one timed-output entry whose stamp is `dist` cycles after T; return
    (late, T, cycle the POUT register first shows the change)."""
    await tick(sim)
    await ReadOnly()
    T = predict_done_time(sim, tid, lambda t: True)
    stamp = u32(T + dist)
    old = int(dut.pout_q.value) & mask
    start = len(samples)
    if kind == "outt":
        op = issue(sim, OP_OUTT, tid, a=0xFFFF, b=stamp, imm=mask)
    elif kind == "setpt":
        op = issue(sim, OP_SETP, tid, b=stamp, imm=mask, f=1)
    else:
        op = issue(sim, OP_CLRP, tid, b=stamp, imm=mask, f=1)
    _, _, attempts, t_done = await op
    assert attempts == 1 and t_done == T, f"{kind} dist={dist}: pushed at {t_done}, predicted {T}"
    flag = late(dut, tid)
    changed = await first_change(sim, samples, start, mask, old, T + max(dist, 0) + 6)
    return flag, T, changed


async def run_timed_kind(dut, kind, tid):
    sim = await setup(dut)
    samples = start_pout_monitor(sim)
    for dist in DISTANCES:
        # the pin starts at the level the entry will change it from
        await issue(sim, OP_OUTP, tid, a=0xFFFF if kind == "clrpt" else 0x0000, imm=0x0400)
        flag, T, changed = await timed_push(dut, sim, samples, kind, tid, dist, 0x0400)
        # LATE iff the stamp is not after TIME in the push cycle: dist <= 0 (a stamp equal to
        # TIME in the push cycle is late, a stamp one later is not)
        assert flag == (1 if dist <= 0 else 0), f"{kind} tid={tid} dist={dist}: late={flag}"
        # toq_fire reads registered state only (never in the push cycle): the entry fires at
        # the earliest in T+1; the POUT register shows it one cycle after its fire cycle. A
        # late entry and one due in T+1 therefore change the pin in the same cycle, T+2.
        assert changed == max(T + 2, T + dist + 1), (
            f"{kind} tid={tid} dist={dist}: pin changed at {changed}, T={T}")
        await pulse_late_clr(sim, tid)
        await ReadOnly()
        assert late(dut, tid) == 0


@cocotb.test()
async def test_outt_late_rule_thread0(dut):
    await run_timed_kind(dut, "outt", 0)


@cocotb.test()
async def test_outt_late_rule_thread1(dut):
    await run_timed_kind(dut, "outt", 1)


@cocotb.test()
async def test_setpt_late_rule(dut):
    await run_timed_kind(dut, "setpt", 0)


@cocotb.test()
async def test_clrpt_late_rule(dut):
    await run_timed_kind(dut, "clrpt", 1)


@cocotb.test()
async def test_int_late_rule(dut):
    """An INT sets LATE iff its stamp is not after TIME in the arming cycle (the first attempt,
    u_first = 1); the capture cycle is max(arm + 1, stamp), so a late INT and one due one cycle
    after the arm are captured, and complete, in the same cycle."""
    sim = await setup(dut)
    done_at = {}
    for tid in (0, 1):
        for dist in DISTANCES:
            await ReadOnly()
            T = predict_done_time(sim, tid, lambda t: True)
            stamp = u32(T + dist)
            _, _, attempts, t_done = await issue(sim, OP_INT, tid, a=stamp)
            assert attempts >= 2
            assert late(dut, tid) == (1 if dist <= 0 else 0), f"INT tid={tid} dist={dist}"
            done_at[(tid, dist)] = t_done - T
            await pulse_late_clr(sim, tid)
    for tid in (0, 1):
        # arm in T, capture in max(T + 1, T + dist); the same completion turn for dist <= 1
        assert len({done_at[(tid, d)] for d in (-100, -5, -1, 0, 1)}) == 1
        assert done_at[(tid, 10)] > done_at[(tid, 1)]


@cocotb.test()
async def test_waitt_never_sets_late(dut):
    """WAITT has no LATE: late_r has no term for it. A stamp equal to or before TIME in the
    first attempt's cycle completes that attempt; a later one blocks."""
    sim = await setup(dut)
    for tid in (0, 1):
        for dist in DISTANCES:
            await tick(sim)
            await ReadOnly()
            T = predict_done_time(sim, tid, lambda t: True)
            stamp = u32(T + dist)
            _, _, attempts, t_done = await issue(sim, OP_WAITT, tid, a=stamp, imm=0)
            assert (attempts == 1) == (dist <= 0), f"WAITT tid={tid} dist={dist}: {attempts} attempts"
            assert late(dut, tid) == 0, f"WAITT tid={tid} dist={dist} set LATE"
    assert int(dut.late_q.value) == 0


@cocotb.test()
async def test_entry_overdue_behind_the_head_is_not_late(dut):
    """LATE is judged once, at the push: an entry that is due in the future when pushed and
    then waits behind an earlier-pushed head until its own time has passed fires after the
    head (the cycle after it, as an overdue head) without LATE."""
    sim = await setup(dut)
    samples = start_pout_monitor(sim)
    tid = 0
    await ReadOnly()
    T = predict_done_time(sim, tid, lambda t: True)
    head, behind = u32(T + 60), u32(T + 20)
    _, _, a1, t1 = await issue(sim, OP_SETP, tid, b=head, imm=0x0400, f=1)
    _, _, a2, _ = await issue(sim, OP_SETP, tid, b=behind, imm=0x0800, f=1)
    assert (a1, a2, t1) == (1, 1, T)
    assert late(dut, tid) == 0
    assert (int(dut.toq_level.value) >> (tid * 2)) & 3 == 2
    await wait_until_sampled(sim, samples, head, margin=8)
    first = {m: next(tm for tm, po in samples if po & m) for m in (0x0400, 0x0800)}
    assert first[0x0400] == head + 1
    assert first[0x0800] == head + 2          # overdue by 40 cycles, fired right after the head
    assert late(dut, tid) == 0
