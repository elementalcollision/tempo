"""Watcher (WATCH/WAITE/WAITP): rising/falling/level conditions, timestamp
exactness, overrun, timeout path, u_rs_zero disabling the timeout, and
WAITP's one-shot arm-then-disable behavior.
ISA.md 4.6; ARCH.md sec 6.
"""

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from tio_util import (
    COND_FALLING,
    COND_HIGH,
    COND_LOW,
    COND_RISING,
    OP_WAITE,
    OP_WAITP,
    OP_WATCH,
    issue,
    predict_done_time,
    reached,
    setup,
    tick,
    u32,
)


def watch_imm(en, cond, pin):
    return ((1 if en else 0) << 7) | ((cond & 0x3) << 5) | (pin & 0x1F)


@cocotb.test()
async def test_watch_rising_edge_timestamp(dut):
    sim = await setup(dut)
    tid = 0
    pin = 3
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)

    _, _, attempts, _ = await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_RISING, pin))
    assert attempts == 1

    for _ in range(5):
        await tick(sim)  # comfortably past "arming takes effect next cycle"
    c = sim.n  # == time_q: only tick() has advanced the clock so far
    dut.uio_in.value = 1 << pin

    # 2-flop sync: pins_q[pin] (and hence the edge) is detected during
    # cycle c+2; pending (a registered flop set combinationally from that
    # detection) is therefore only visible starting c+3. Count ticks
    # directly (sim.n stays in lockstep with time_q) rather than looping
    # on a ReadOnly-less read of time_q, which can observe a stale
    # pre-edge value on this toolchain (see issue()'s docstring).
    for _ in range(3):
        await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == c + 3
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 1

    rd, flag, _, _ = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert rd == c + 2, f"evt_time must be the cycle of the edge: rd={rd} expected={c + 2}"
    assert flag == 0, "event path: TO must be 0"
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 0, "WAITE must clear pending on done"


@cocotb.test()
async def test_watch_falling_edge_timestamp(dut):
    sim = await setup(dut)
    tid = 1
    pin = 2
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await tick(sim)

    await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_FALLING, pin))
    for _ in range(5):
        await tick(sim)
    c = sim.n  # == time_q: only tick() has advanced the clock so far
    dut.uio_in.value = 0x00

    # see test_watch_rising_edge_timestamp for the c+2 (detect) / c+3
    # (pending visible) distinction and why this counts instead of
    # polling time_q
    for _ in range(3):
        await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == c + 3
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 1

    rd, flag, _, _ = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert rd == c + 2
    assert flag == 0


@cocotb.test()
async def test_watch_level_high_retriggers(dut):
    sim = await setup(dut)
    tid = 0
    pin = 4
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await tick(sim)  # pins_q[pin] stably 1

    await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_HIGH, pin))

    _, flag1, _, t1 = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert flag1 == 0

    # the level still holds -> pending must reassert on its own; a second
    # WAITE completes again, strictly later (ISA 4.6: "level conditions
    # re-trigger every cycle the level holds").
    _, flag2, _, t2 = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert flag2 == 0
    assert t2 > t1


@cocotb.test()
async def test_watch_level_low(dut):
    sim = await setup(dut)
    tid = 1
    pin = 0
    dut.uio_in.value = 0x00  # bit0 low
    for _ in range(5):
        await tick(sim)

    await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_LOW, pin))
    _, flag, _, _ = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert flag == 0


@cocotb.test()
async def test_watch_overrun_on_second_edge_before_consumption(dut):
    sim = await setup(dut)
    tid = 0
    pin = 3
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)

    imm = watch_imm(1, COND_RISING, pin)
    await issue(sim, OP_WATCH, tid, imm=imm)
    for _ in range(3):
        await tick(sim)

    c1 = sim.n  # == time_q: only tick() has advanced the clock so far
    dut.uio_in.value = 1 << pin
    evt1_expected = c1 + 2  # the edge is detected during cycle c1+2 (2-flop sync)
    # pending (registered from that detection) is visible starting c1+3;
    # see test_watch_rising_edge_timestamp. Count ticks directly rather
    # than polling a ReadOnly-less read of time_q.
    for _ in range(3):
        await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == c1 + 3
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 1
    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 0

    # a second edge (fall, then rise again) before edge 1 is consumed
    await tick(sim)  # advance out of the ReadOnly phase left by the asserts above before writing
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await tick(sim)
    await ReadOnly()

    assert (int(dut.w_pending_q.value) >> tid) & 1 == 1, "pending must remain set, not re-armed"
    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 1, "a second edge before consumption must set overrun"

    rd, flag, _, _ = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert rd == evt1_expected, "evt_time must still be edge 1's timestamp"
    assert flag == 0

    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 1, (
        "overrun is sticky: WAITE consumption clears pending only, not overrun"
    )

    await issue(sim, OP_WATCH, tid, imm=imm)
    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 0, "a fresh WATCH re-arm must clear overrun"


@cocotb.test()
async def test_waite_timeout_path(dut):
    sim = await setup(dut)
    tid = 0
    pin = 2
    await ReadOnly()
    now = int(dut.time_q.value)

    # en=0: watcher configured but disabled, so it can never contribute
    # `pending` -- a clean, deterministic way to force the timeout path.
    await issue(sim, OP_WATCH, tid, imm=watch_imm(0, COND_RISING, pin))

    target = u32(now + 15)
    predicted = predict_done_time(sim, tid, lambda t: reached(t, target))
    rd, flag, attempts, t_done = await issue(sim, OP_WAITE, tid, a=target, rs_zero=False)

    assert t_done == predicted
    assert flag == 1, "timeout path: TO must be 1"
    assert rd == t_done, "timeout path: rd = TIME (not evt_time)"


@cocotb.test()
async def test_waite_rs_zero_disables_timeout(dut):
    sim = await setup(dut)
    tid = 1
    pin = 5
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)

    await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_RISING, pin))

    timeout_target = u32(now + 2)  # would fire almost immediately if honored
    task = cocotb.start_soon(issue(sim, OP_WAITE, tid, a=timeout_target, rs_zero=True))

    # NOTE: `task` owns sim.n while pending; use raw RisingEdge here, never
    # tick()/issue(), to avoid racing its internal parity counter.
    for _ in range(60):
        await RisingEdge(dut.clk)
    assert not task.done(), "u_rs_zero=1 must disable the timeout path entirely"

    dut.uio_in.value = 1 << pin
    for _ in range(6):
        await RisingEdge(dut.clk)

    rd, flag, attempts, t_done = await task
    assert flag == 0, "must complete via the event path, not a timeout"


@cocotb.test()
async def test_waitp_one_shot_event_then_disabled(dut):
    sim = await setup(dut)
    tid = 1
    pin = 6
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)

    imm = watch_imm(0, COND_RISING, pin)  # en bit is irrelevant; WAITP forces en=1 on arm
    task = cocotb.start_soon(issue(sim, OP_WAITP, tid, a=0, imm=imm, rs_zero=True))

    for _ in range(5):
        await RisingEdge(dut.clk)
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await RisingEdge(dut.clk)

    rd, flag, attempts, t_done = await task
    assert flag == 0, "must complete via the rising edge"

    # the watcher must now be disabled: further edges must not set pending
    await tick(sim)  # advance out of the ReadOnly phase left by `await task` before writing
    dut.uio_in.value = 0x00
    for _ in range(5):
        await tick(sim)
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 0, "WAITP must disable the watcher (en<=0) on completion"


@cocotb.test()
async def test_waitp_timeout_then_disabled(dut):
    sim = await setup(dut)
    tid = 0
    pin = 1
    await ReadOnly()
    now = int(dut.time_q.value)
    target = u32(now + 15)
    imm = watch_imm(0, COND_HIGH, pin)

    rd, flag, attempts, t_done = await issue(sim, OP_WAITP, tid, a=target, imm=imm, rs_zero=False)
    assert flag == 1, "must time out (pin never goes high)"
    assert rd == t_done

    assert (int(dut.w_pending_q.value) >> tid) & 1 == 0

    await tick(sim)  # advance out of the ReadOnly phase left by issue() before writing
    dut.uio_in.value = 1 << pin
    for _ in range(10):
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 0, (
        "WAITP must disable the watcher on timeout completion too"
    )


@cocotb.test()
async def test_waitp_first_attempt_never_done(dut):
    """WAITP always returns done=0 on its arming (u_first) attempt, even
    if the condition would already be satisfiable that instant."""
    sim = await setup(dut)
    tid = 0
    pin = 7
    dut.uio_in.value = 1 << pin  # level already high before arming
    for _ in range(5):
        await tick(sim)

    while (sim.n % 2) != tid:
        await tick(sim)
    dut.u_req.value = 1
    dut.u_first.value = 1
    dut.u_op.value = OP_WAITP
    dut.u_tid.value = tid
    dut.u_a.value = 0
    dut.u_rs_zero.value = 1
    dut.u_imm.value = watch_imm(0, COND_HIGH, pin)
    await ReadOnly()
    assert int(dut.u_done.value) == 0, "the u_first (arming) attempt must never complete combinationally"
    await tick(sim)
    dut.u_req.value = 0


@cocotb.test()
async def test_watch_level_never_sets_overrun(dut):
    """ISA 4.6: `overrun` is an edge-condition flag only. A level condition
    that keeps holding re-triggers `pending` every cycle but must never set
    `overrun` (mutation campaign survivor tio_overrun_on_level)."""
    sim = await setup(dut)
    tid = 0
    pin = 4
    dut.uio_in.value = 1 << pin
    for _ in range(5):
        await tick(sim)

    await issue(sim, OP_WATCH, tid, imm=watch_imm(1, COND_HIGH, pin))
    for _ in range(12):          # the level holds for many cycles with pending already set
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_pending_q.value) >> tid) & 1 == 1
    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 0, "a level condition must not set overrun"

    await tick(sim)
    _, flag, _, _ = await issue(sim, OP_WAITE, tid, a=0, rs_zero=True)
    assert flag == 0
    for _ in range(6):
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_overrun_q.value) >> tid) & 1 == 0, "still no overrun after consuming and re-triggering"
