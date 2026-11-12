"""OUTT/SETPT/CLRPT timed-output FIFO: exactness, full-blocking, strict
FIFO order, late flag, same-cycle thread overlap, same-cycle
immediate-vs-timed precedence.
ISA.md 4.5; ARCH.md sec 6.
"""

import random

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import (
    OP_OUTP,
    OP_CLRP,
    OP_OUTT,
    OP_SETP,
    issue,
    predict_done_time,
    reached,
    setup,
    start_pout_monitor,
    tick,
    u32,
    wait_until_sampled,
)


@cocotb.test()
async def test_outt_exactness_random_both_threads(dut):
    """200 random (tid, offset in 3..100, val, mask) OUTT pushes, one at a
    time (fully resolved before the next begins), each checked cycle by
    cycle against a background pout monitor for exact-edge timing."""
    sim = await setup(dut, seed=0x7E51)
    samples = start_pout_monitor(sim)

    for case in range(200):
        await ReadOnly()
        tid = random.randint(0, 1)
        offset = random.randint(3, 100)
        val = random.randint(0, 0xFFFF)
        # keep host-owned bits 8,9 out of scope; that's covered in test_pins.py
        mask = random.randint(0, 0xFFFF) & ~0x0300

        predicted_attempt = predict_done_time(sim, tid, lambda t: True)
        target = u32(predicted_attempt + offset)

        pout_before = int(dut.pout_q.value)
        start_idx = len(samples)

        _, _, attempts, t_done = await issue(sim, OP_OUTT, tid, a=val, b=target, imm=mask)
        assert attempts == 1, f"case {case}: FIFO must be empty for a lone sequential push"
        assert t_done == predicted_attempt, (
            f"case {case}: t_done={t_done} predicted={predicted_attempt}"
        )
        assert (int(dut.late_q.value) >> tid) & 1 == 0, (
            f"case {case}: unexpectedly late (offset={offset} too small?)"
        )

        await wait_until_sampled(sim, samples, target, margin=3)

        exp_old = pout_before & mask
        exp_new = val & mask
        for tm, po in samples[start_idx:]:
            if tm <= target:
                assert (po & mask) == exp_old, (
                    f"case {case} tid={tid}: changed early at t={tm} target={target} "
                    f"got={po & mask:#06x} exp={exp_old:#06x}"
                )
            else:
                assert (po & mask) == exp_new, (
                    f"case {case} tid={tid}: not updated by t={tm} target={target} "
                    f"got={po & mask:#06x} exp={exp_new:#06x}"
                )


@cocotb.test()
async def test_outt_fifo_full_blocks_third_push(dut):
    sim = await setup(dut)
    await ReadOnly()
    now = int(dut.time_q.value)
    tid = 0

    target_a = u32(now + 50)
    target_b = u32(now + 60)
    target_c = u32(now + 70)

    _, _, aA, _ = await issue(sim, OP_OUTT, tid, a=0x1111, b=target_a, imm=0x00FF)
    assert aA == 1
    _, _, aB, _ = await issue(sim, OP_OUTT, tid, a=0x2222, b=target_b, imm=0x00FF)
    assert aB == 1

    level = (int(dut.toq_level.value) >> (tid * 2)) & 0x3
    assert level == 2, f"FIFO must report full (level=2), got {level}"

    predicted_c_attempt = predict_done_time(sim, tid, lambda t: reached(t, u32(target_a + 1)))

    _, _, aC, tC = await issue(sim, OP_OUTT, tid, a=0x3333, b=target_c, imm=0x00FF)
    assert aC > 1, "a third push into a full FIFO must block"
    assert tC == predicted_c_attempt, f"tC={tC} predicted={predicted_c_attempt}"

    assert (int(dut.pout_q.value) & 0x00FF) == 0x11, "A must have just fired, freeing the slot C used"
    level = (int(dut.toq_level.value) >> (tid * 2)) & 0x3
    assert level == 2, "B and C are now queued: full again"


@cocotb.test()
async def test_outt_fifo_strict_order_earlier_time_waits_for_head(dut):
    sim = await setup(dut)
    await ReadOnly()
    now = int(dut.time_q.value)
    tid = 1

    target_a = u32(now + 30)  # head; pushed first
    target_b = u32(now + 10)  # earlier time, but queued second -> must wait for A

    val_a, mask_a = 0x00AA, 0x00FF
    val_b, mask_b = 0xFC00, 0xFC00

    pout_before = int(dut.pout_q.value)

    _, _, aA, tA = await issue(sim, OP_OUTT, tid, a=val_a, b=target_a, imm=mask_a)
    assert aA == 1
    assert not reached(tA, target_a)

    _, _, aB, tB = await issue(sim, OP_OUTT, tid, a=val_b, b=target_b, imm=mask_b)
    assert aB == 1
    assert not reached(tB, target_b), "sanity: B is pushed normally, not already-due"

    both_mask = mask_a | mask_b
    while int(dut.time_q.value) <= target_a:
        assert (int(dut.pout_q.value) & both_mask) == (pout_before & both_mask), (
            "neither entry may fire before A (the head) reaches its target, "
            "even though B's own target has already passed"
        )
        assert (int(dut.late_q.value) >> tid) & 1 == 0
        await tick(sim)
        await ReadOnly()

    assert int(dut.time_q.value) == target_a + 1
    assert (int(dut.pout_q.value) & mask_a) == (val_a & mask_a), "A must have fired"
    assert (int(dut.pout_q.value) & mask_b) == (pout_before & mask_b), "B must not have fired yet"

    await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == target_a + 2
    assert (int(dut.pout_q.value) & mask_b) == (val_b & mask_b), (
        "B, now head and already overdue, must fire the very next cycle"
    )

    assert (int(dut.late_q.value) >> tid) & 1 == 0, (
        "late is an append-time check only -- B's target passing while merely "
        "queued (not yet head) must never set it"
    )


@cocotb.test()
async def test_outt_late_flag_and_fires_in_push_cycle_successor(dut):
    sim = await setup(dut)
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    tid = 0
    now = int(dut.time_q.value)
    target = now  # guaranteed <= the actual push/attempt cycle below
    val, mask = 0x00AA, 0x00FF

    pout_before = int(dut.pout_q.value)
    assert (int(dut.late_q.value) >> tid) & 1 == 0

    _, _, attempts, t_done = await issue(sim, OP_OUTT, tid, a=val, b=target, imm=mask)
    assert attempts == 1
    assert reached(t_done, target), "push landed after the target: this is the late case"
    assert (int(dut.late_q.value) >> tid) & 1 == 1, "late flag must be set"

    # never fires in the push cycle (t_done); being late, it fires in the
    # push cycle's successor (t_done+1), which -- by the general exactness
    # rule -- becomes visible in pout starting (t_done+1)+1 = t_done+2.
    assert int(dut.time_q.value) == t_done + 1
    assert (int(dut.pout_q.value) & mask) == (pout_before & mask), (
        "must not be visible yet at t_done+1"
    )

    await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == t_done + 2
    assert (int(dut.pout_q.value) & mask) == (val & mask), (
        "late entry must be visible by t_done+2 (fires in the push cycle's successor)"
    )


@cocotb.test()
async def test_outt_same_cycle_thread_overlap_thread1_wins(dut):
    sim = await setup(dut)
    await ReadOnly()
    now = int(dut.time_q.value)
    T = u32(now + 40)

    val0, mask0 = 0x00FF, 0x00FF
    val1, mask1 = 0x0000, 0x000F

    _, _, a0, td0 = await issue(sim, OP_OUTT, 0, a=val0, b=T, imm=mask0)
    assert a0 == 1
    assert not reached(td0, T)

    _, _, a1, td1 = await issue(sim, OP_OUTT, 1, a=val1, b=T, imm=mask1)
    assert a1 == 1
    assert not reached(td1, T)

    while int(dut.time_q.value) <= T:
        assert (int(dut.pout_q.value) & 0xFF) == 0x00, "must not fire before T"
        await tick(sim)
        await ReadOnly()

    assert int(dut.time_q.value) == T + 1
    got = int(dut.pout_q.value) & 0xFF
    assert got == 0xF0, f"thread 1 must win the overlapping nibble: got={got:#x} expected 0xf0"


@cocotb.test()
async def test_outt_same_cycle_immediate_vs_timed_timed_wins(dut):
    sim = await setup(dut)
    await ReadOnly()
    now = int(dut.time_q.value)

    T = now + 20
    if T % 2 == 0:
        T += 1  # T odd -> thread 1 (odd-parity cycles) can land an op exactly on T

    val_t, mask_t = 0x00F0, 0x00FF
    _, _, attempts, t_done = await issue(sim, OP_OUTT, 0, a=val_t, b=T, imm=mask_t)
    assert attempts == 1
    assert not reached(t_done, T)

    while int(dut.time_q.value) < T - 1:
        await tick(sim)
        await ReadOnly()
    assert int(dut.time_q.value) == T - 1

    val_i, mask_i = 0x000F, 0x00FF
    _, _, attempts_i, t_done_i = await issue(sim, OP_OUTP, 1, a=val_i, imm=mask_i)
    assert attempts_i == 1
    assert t_done_i == T, f"the immediate op must land exactly on the fire cycle T (got {t_done_i})"

    got = int(dut.pout_q.value) & 0xFF
    assert got == (val_t & mask_t), (
        f"the timed write must win over a same-cycle immediate write: "
        f"got={got:#x} expected={val_t & mask_t:#x}"
    )


@cocotb.test()
async def test_outtb_broadcast_exactness(dut):
    """ISA v0.1.2: OUTT with f=1 (OUTTB) broadcasts bit 0 of rs to every
    masked pin, at the same exact scheduled cycle as plain OUTT."""
    sim = await setup(dut)
    samples = start_pout_monitor(sim)
    mask = 0x0C03  # pins 0,1,10,11 (matches the ISA v0.1.2 example)

    await ReadOnly()
    predicted_set = predict_done_time(sim, 0, lambda t: True)
    target_set = u32(predicted_set + 10)

    pout_before = int(dut.pout_q.value)
    start_idx = len(samples)
    _, _, attempts, t_done = await issue(sim, OP_OUTT, 0, a=1, b=target_set, imm=mask, f=1)
    assert attempts == 1, "OUTTB must complete in 1 attempt into an empty FIFO, same as OUTT"
    assert t_done == predicted_set

    await wait_until_sampled(sim, samples, target_set, margin=3)
    for tm, po in samples[start_idx:]:
        if tm <= target_set:
            assert (po & mask) == (pout_before & mask), f"set: changed early at t={tm}"
        else:
            assert (po & mask) == mask, f"set: rs=1 must broadcast-set every masked pin by t={tm}"

    # rs=0 clears the same pins, timed on the other thread
    await ReadOnly()
    predicted_clr = predict_done_time(sim, 1, lambda t: True)
    target_clr = u32(predicted_clr + 10)
    start_idx2 = len(samples)
    _, _, attempts2, t_done2 = await issue(sim, OP_OUTT, 1, a=0, b=target_clr, imm=mask, f=1)
    assert attempts2 == 1
    assert t_done2 == predicted_clr

    await wait_until_sampled(sim, samples, target_clr, margin=3)
    for tm, po in samples[start_idx2:]:
        if tm <= target_clr:
            assert (po & mask) == mask, f"clr: changed early at t={tm}"
        else:
            assert (po & mask) == 0, f"clr: rs=0 must broadcast-clear every masked pin by t={tm}"


async def _full_fifo_case(dut, op, f):
    """ISA.md 4.5: SETPT and CLRPT (f=1) append an entry to the timed-output
    FIFO, so with the FIFO full they block like OUTT; SETP and CLRP (f=0) are
    immediate, never touch the FIFO and complete in one attempt even when it
    is full (2-deep FIFO filled with two OUTT)."""
    name = "SETP" if op == OP_SETP else "CLRP"
    sim = await setup(dut)
    await ReadOnly()
    now = int(dut.time_q.value)
    tid = 0
    _, _, aA, _ = await issue(sim, OP_OUTT, tid, a=0x0001, b=u32(now + 60), imm=0x0001)
    _, _, aB, _ = await issue(sim, OP_OUTT, tid, a=0x0002, b=u32(now + 70), imm=0x0002)
    assert aA == 1 and aB == 1
    assert (int(dut.toq_level.value) >> (tid * 2)) & 0x3 == 2, "FIFO must be full"
    if f:
        _, _, att, _ = await issue(sim, op, tid, a=u32(now + 90), imm=0x0004, f=1)
        assert att > 1, f"{name}T into a full timed-output FIFO must block"
    else:
        _, _, att, _ = await issue(sim, op, tid, imm=0x0004, f=0)
        assert att == 1, f"{name} (immediate) must not wait for the FIFO, took {att} attempts"


@cocotb.test()
async def test_setpt_blocks_when_fifo_full(dut):
    """Provenance: generated fault g063 family (SETP/CLRP wait condition)."""
    await _full_fifo_case(dut, OP_SETP, 1)


@cocotb.test()
async def test_clrpt_blocks_when_fifo_full(dut):
    """Provenance: generated fault g063 (CLRP's wait condition on f inverted)."""
    await _full_fifo_case(dut, OP_CLRP, 1)


@cocotb.test()
async def test_setp_immediate_does_not_wait_when_fifo_full(dut):
    """Provenance: generated fault g063 family (SETP/CLRP wait condition)."""
    await _full_fifo_case(dut, OP_SETP, 0)


@cocotb.test()
async def test_clrp_immediate_does_not_wait_when_fifo_full(dut):
    """Provenance: generated fault g063 (CLRP's wait condition on f inverted)."""
    await _full_fifo_case(dut, OP_CLRP, 0)
