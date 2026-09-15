"""treset clears per-thread state only; serializer pin-override merging;
late_clr. ARCH.md sec 5/6.
"""

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import (
    OP_INT,
    OP_OUTP,
    OP_OUTT,
    OP_PINCFG,
    OP_WATCH,
    COND_HIGH,
    issue,
    pulse_late_clr,
    pulse_treset,
    setup,
    tick,
    u32,
)


def watch_imm(en, cond, pin):
    return ((1 if en else 0) << 7) | ((cond & 0x3) << 5) | (pin & 0x1F)


@cocotb.test()
async def test_treset_clears_thread_state_only(dut):
    sim = await setup(dut)

    uio_val = 0x01
    dut.uio_in.value = uio_val
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now = int(dut.time_q.value)

    # --- thread 0: build up FIFO / late / watcher-pending state ---
    await issue(sim, OP_OUTT, 0, a=0x00AA, b=u32(now + 200), imm=0x00FF)
    await issue(sim, OP_INT, 0, a=int(dut.time_q.value))  # already-due -> sets late[0]
    await issue(sim, OP_WATCH, 0, imm=watch_imm(1, COND_HIGH, 0))
    for _ in range(3):
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_pending_q.value) >> 0) & 1 == 1
    assert (int(dut.late_q.value) >> 0) & 1 == 1
    assert ((int(dut.toq_level.value) >> 0) & 0x3) == 1

    # --- thread 1: independent state that must survive treset[0] ---
    uio_val |= 1 << 1
    await tick(sim)  # advance out of the ReadOnly phase left by the asserts above before writing
    dut.uio_in.value = uio_val
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    now1 = int(dut.time_q.value)
    await issue(sim, OP_OUTT, 1, a=0x5500, b=u32(now1 + 200), imm=0xFC00)
    await issue(sim, OP_WATCH, 1, imm=watch_imm(1, COND_HIGH, 1))
    for _ in range(3):
        await tick(sim)
    await ReadOnly()
    assert (int(dut.w_pending_q.value) >> 1) & 1 == 1
    assert ((int(dut.toq_level.value) >> 2) & 0x3) == 1

    # --- pulse treset[0] ---
    await pulse_treset(sim, 0)
    await ReadOnly()

    assert ((int(dut.toq_level.value) >> 0) & 0x3) == 0, "thread 0 FIFO must be cleared"
    assert (int(dut.late_q.value) >> 0) & 1 == 0, "thread 0 late must be cleared"
    assert (int(dut.w_pending_q.value) >> 0) & 1 == 0, "thread 0 watcher pending must be cleared"
    assert (int(dut.w_overrun_q.value) >> 0) & 1 == 0

    # a genuinely-empty FIFO, not just level==0 by coincidence: a fresh
    # push must be accepted immediately
    _, _, attempts0, _ = await issue(
        sim, OP_OUTT, 0, a=0x1234, b=u32(int(dut.time_q.value) + 200), imm=0x00FF
    )
    assert attempts0 == 1

    # thread 1 must be completely unaffected by treset[0]
    assert ((int(dut.toq_level.value) >> 2) & 0x3) == 1, "thread 1 FIFO must be untouched"
    assert (int(dut.w_pending_q.value) >> 1) & 1 == 1, "thread 1 watcher pending must be untouched"


@cocotb.test()
async def test_treset_does_not_clear_shared_pout_dir_od(dut):
    """POUT/DIR/OD are shared registers driving the physical pins for both
    threads; a single thread's reset must not glitch them (ISA 1.4 / ARCH
    6 describe them as single registers, and only global rst -- not
    treset -- is documented as clearing the timed-output FIFO/sample/
    watcher/late per-thread state)."""
    sim = await setup(dut)
    await issue(sim, OP_OUTP, 0, a=0x00AA, imm=0x00FF)
    await issue(sim, OP_PINCFG, 1, a=0x00FF)
    pout_before = int(dut.pout_q.value)
    pcfg_before = int(dut.pcfg_q.value)

    await pulse_treset(sim, 0)
    await pulse_treset(sim, 1)
    await ReadOnly()

    assert int(dut.pout_q.value) == pout_before
    assert int(dut.pcfg_q.value) == pcfg_before


@cocotb.test()
async def test_ser_override_merging(dut):
    sim = await setup(dut)
    await issue(sim, OP_OUTP, 0, a=0x00F0, imm=0x00FF)  # pout[7:0] = 0xF0

    await tick(sim)  # advance out of issue()'s ReadOnly-ending phase before writing
    dut.ser_ovr_mask.value = 0x000F
    dut.ser_ovr_val.value = 0x0005
    await tick(sim)
    await ReadOnly()

    pd = int(dut.pin_drive.value) & 0xFF
    assert pd == 0xF5, f"pin_drive={pd:#x}: low nibble from override, high nibble from POUT"

    await issue(sim, OP_PINCFG, 1, a=0x00FF)  # dir=0xFF push-pull, od=0
    assert int(dut.uio_out_q.value) == 0xF5, "uio_out_q must follow the overridden pin_drive"

    await tick(sim)  # advance out of issue()'s ReadOnly-ending phase before writing
    dut.ser_ovr_mask.value = 0x0000
    dut.ser_ovr_val.value = 0x0000
    await tick(sim)
    await ReadOnly()
    assert (int(dut.pin_drive.value) & 0xFF) == 0xF0, "override removed: pin_drive reverts to raw POUT"


@cocotb.test()
async def test_late_clr(dut):
    sim = await setup(dut)
    tid = 0
    await ReadOnly()
    now = int(dut.time_q.value)

    await issue(sim, OP_INT, tid, a=now)  # already-due arm -> sets late
    assert (int(dut.late_q.value) >> tid) & 1 == 1

    await pulse_late_clr(sim, tid)
    await ReadOnly()
    assert (int(dut.late_q.value) >> tid) & 1 == 0, "late_clr must clear the sticky late flag"


@cocotb.test()
async def test_late_clr_only_affects_its_own_thread(dut):
    sim = await setup(dut)
    await ReadOnly()
    now0 = int(dut.time_q.value)
    await issue(sim, OP_INT, 0, a=now0)
    now1 = int(dut.time_q.value)
    await issue(sim, OP_INT, 1, a=now1)
    assert (int(dut.late_q.value) & 0x3) == 0x3

    await pulse_late_clr(sim, 0)
    await ReadOnly()
    assert (int(dut.late_q.value) >> 0) & 1 == 0
    assert (int(dut.late_q.value) >> 1) & 1 == 1, "late_clr[0] must not affect thread 1"
