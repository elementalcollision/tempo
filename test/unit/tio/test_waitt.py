"""WAITT: positive offset, negative (already-due) offset, wrap-around.
ISA.md 1.5, 3 (0x3C); ARCH.md sec 6.
"""

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import (
    OP_WAITT,
    force_time,
    issue,
    predict_done_time,
    reached,
    setup,
    sext16,
    tick,
    u16,
    u32,
)


@cocotb.test()
async def test_waitt_positive_offset_blocks(dut):
    sim = await setup(dut)
    for _ in range(3):
        await tick(sim)
    await ReadOnly()

    a = int(dut.time_q.value)
    offset = 9
    target = u32(a + offset)
    predicted = predict_done_time(sim, 0, lambda t: reached(t, target))

    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 0, a=a, imm=offset)
    assert attempts > 1, "a future target must block for more than one attempt"
    assert t_done == predicted, f"t_done={t_done} predicted={predicted}"
    assert reached(t_done, target)


@cocotb.test()
async def test_waitt_small_positive_offset_thread1(dut):
    sim = await setup(dut)
    await ReadOnly()
    a = int(dut.time_q.value)
    offset = 3
    target = u32(a + offset)
    predicted = predict_done_time(sim, 1, lambda t: reached(t, target))

    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 1, a=a, imm=offset)
    assert t_done == predicted
    assert reached(t_done, target)


@cocotb.test()
async def test_waitt_negative_offset_already_due(dut):
    """A target already in the past completes on the very first attempt,
    regardless of thread parity, since reached() is already true."""
    sim = await setup(dut)
    for _ in range(20):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)

    imm = u16(-15)
    target = u32(now + sext16(imm))
    assert reached(now, target)

    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 1, a=now, imm=imm)
    assert attempts == 1, "an already-due target must complete on the first attempt"


@cocotb.test()
async def test_waitt_zero_offset_current_time(dut):
    """rs + 0 == the current-ish time: WAITT(a=now) must be immediately
    satisfiable as soon as TIME reaches 'now' again (it already has, since
    a was read from TIME itself one or more cycles ago)."""
    sim = await setup(dut)
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)
    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 0, a=now, imm=0)
    assert attempts == 1
    assert reached(t_done, now)


@cocotb.test()
async def test_waitt_wraparound(dut):
    """Force TIME to near 2**32 and confirm reached() handles the wrap."""
    sim = await setup(dut)
    forced = u32(2**32 - 10)
    await force_time(sim, forced)
    await ReadOnly()
    assert int(dut.time_q.value) == forced

    offset = 15  # a + offset wraps past 2**32
    target = u32(forced + offset)
    assert target < 10, "sanity: the wrapped target should be a small value"

    predicted = predict_done_time(sim, 0, lambda t: reached(t, target))
    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 0, a=forced, imm=offset)

    assert t_done == predicted, f"t_done={t_done} predicted={predicted}"
    assert reached(t_done, target)
    assert t_done < forced, "TIME must actually have wrapped through 0"


@cocotb.test()
async def test_waitt_wraparound_already_due(dut):
    """Force TIME just past the wrap point of an already-due (pre-wrap)
    target: reached() must still recognize it as due, not as ~2**32 late."""
    sim = await setup(dut)
    # A target set before the wrap (t = 2**32 - 5) ...
    target = u32(2**32 - 5)
    # ... and TIME forced to just after the wrap (5 counts later): due.
    forced = u32(target + 5)
    await force_time(sim, forced)
    await ReadOnly()
    assert int(dut.time_q.value) == forced
    assert reached(forced, target)

    rd, flag, attempts, t_done = await issue(sim, OP_WAITT, 1, a=target, imm=0)
    assert attempts == 1, "target already reached across the wrap: first attempt succeeds"
