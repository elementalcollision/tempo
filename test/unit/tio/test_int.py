"""INT rd, rs: timed sample arming, capture, late flag, cost >= 2 slots.
ISA.md 4.5; ARCH.md sec 6.
"""

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from tio_util import OP_INT, issue, reached, setup, tick, u32


@cocotb.test()
async def test_int_arm_and_capture_basic(dut):
    sim = await setup(dut)
    tid = 0
    dut.uio_in.value = 0x3C
    dut.ui_in.value = 0xC3
    for _ in range(10):
        await tick(sim)  # let the 2-flop synchronizer settle well before target
    await ReadOnly()
    now = int(dut.time_q.value)
    target = u32(now + 20)

    rd, flag, attempts, t_done = await issue(sim, OP_INT, tid, a=target)
    assert attempts >= 2, "INT must cost at least 2 slots (arm, then poll)"
    assert reached(t_done, target)

    exp = ((0xC3 & 0xFF) << 16) | (0x3C & 0xFF)  # pins_q[23:16]=ui, [15:8]=pout(0), [7:0]=uio
    assert (rd & 0xFFFFFF) == exp, f"rd={rd:#x} expected pins={exp:#x}"
    assert (rd >> 24) == 0, "bits [31:24] of rd must read 0"


@cocotb.test()
async def test_int_capture_exact_cycle(dut):
    """Capture must reflect PINS as of exactly cycle `target`: pins_q holds
    0xAA through `target` and flips to 0x55 starting `target`+1, so an
    off-by-one-late capture bug is caught (an off-by-one-early bug is
    structurally precluded the same way as the OUTT FIFO's fire logic:
    capture only ever reads already-registered, prior-cycle state)."""
    sim = await setup(dut)
    tid = 1
    dut.uio_in.value = 0xAA
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)
    target = u32(now + 20)

    task = cocotb.start_soon(issue(sim, OP_INT, tid, a=target))

    # NOTE: the background task above owns sim.n (via its internal tick()
    # calls) while it runs, so this coroutine must not call tick() itself.
    # It also must not settle at ReadOnly and then write (illegal: writes
    # need a normal/writable phase, and once ReadOnly is reached for a
    # time step the only way onward is the next time step). So advance a
    # deterministic, precomputed number of raw RisingEdges -- no read of
    # dut state needed -- landing exactly in cycle target-1 in a
    # write-safe (just-past-RisingEdge) instant, then write immediately.
    for _ in range(target - 1 - now):
        await RisingEdge(dut.clk)
    dut.uio_in.value = 0x55  # 2-cycle sync -> pins_q shows 0x55 starting target+1

    rd, flag, attempts, t_done = await task
    assert attempts >= 2
    got = rd & 0xFF
    assert got == 0xAA, f"INT must capture PINS as of cycle target (0xAA), got {got:#x}"


@cocotb.test()
async def test_int_late_flag(dut):
    sim = await setup(dut)
    tid = 0
    for _ in range(10):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)
    target = now  # guaranteed <= the actual arm/attempt cycle

    assert (int(dut.late_q.value) >> tid) & 1 == 0

    rd, flag, attempts, t_done = await issue(sim, OP_INT, tid, a=target)
    assert attempts >= 2, "cost is >=2 slots even when the arm is already due"
    assert reached(t_done, target)
    assert (int(dut.late_q.value) >> tid) & 1 == 1, "late must be set for an already-due arm"


@cocotb.test()
async def test_int_two_threads_independent(dut):
    """Each thread's INT state is independent (separate armed/ready/val),
    exercised through the same u_tid-indexed response mux. Run one after
    the other -- issue() is not safe to run concurrently with itself since
    both instances would race incrementing the shared sim.n parity counter."""
    sim = await setup(dut)
    dut.uio_in.value = 0x01
    dut.ui_in.value = 0x80
    for _ in range(5):
        await tick(sim)
    await ReadOnly()

    now = int(dut.time_q.value)
    t0 = u32(now + 12)
    rd0, _, attempts0, td0 = await issue(sim, OP_INT, 0, a=t0)

    now = int(dut.time_q.value)
    t1 = u32(now + 12)
    rd1, _, attempts1, td1 = await issue(sim, OP_INT, 1, a=t1)

    exp = ((0x80 & 0xFF) << 16) | (0x01 & 0xFF)
    assert (rd0 & 0xFFFFFF) == exp
    assert (rd1 & 0xFFFFFF) == exp
    assert attempts0 >= 2 and attempts1 >= 2
    assert reached(td0, t0) and reached(td1, t1)


@cocotb.test()
async def test_int_capture_not_stale(dut):
    """The complement of test_int_capture_exact_cycle: pins_q flips to 0x55
    starting exactly at cycle `target`, so a capture that reads the previous
    cycle's pins (mutation campaign survivor tio_int_stale) returns 0xAA
    while a correct one returns 0x55."""
    sim = await setup(dut)
    tid = 0
    dut.uio_in.value = 0xAA
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)
    target = u32(now + 20)

    task = cocotb.start_soon(issue(sim, OP_INT, tid, a=target))
    for _ in range(target - 2 - now):
        await RisingEdge(dut.clk)
    dut.uio_in.value = 0x55  # 2-cycle sync -> pins_q shows 0x55 starting at target

    rd, flag, attempts, t_done = await task
    assert attempts >= 2
    got = rd & 0xFF
    assert got == 0x55, f"INT must capture PINS as of cycle target (0x55), got {got:#x}"
