"""TIME counter: reset value, free-running increment, time_rst pulse.
ISA.md 1.5; ARCH.md sec 6 (time_q).
"""

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import setup, tick


@cocotb.test()
async def test_time_zero_after_reset(dut):
    sim = await setup(dut)
    assert int(dut.time_q.value) == 0


@cocotb.test()
async def test_time_free_running(dut):
    sim = await setup(dut)
    for i in range(1, 50):
        await tick(sim)
        await ReadOnly()
        got = int(dut.time_q.value)
        assert got == i, f"cycle {i}: time_q={got}"


@cocotb.test()
async def test_time_rst_pulse(dut):
    sim = await setup(dut)
    for _ in range(10):
        await tick(sim)
    await ReadOnly()
    assert int(dut.time_q.value) == 10

    await tick(sim)
    dut.time_rst.value = 1
    await tick(sim)
    dut.time_rst.value = 0
    await ReadOnly()
    assert int(dut.time_q.value) == 0, "time_rst pulse must restart TIME at 0"

    for i in range(1, 10):
        await tick(sim)
        await ReadOnly()
        assert int(dut.time_q.value) == i


@cocotb.test()
async def test_time_rst_mid_run_then_resumes(dut):
    """time_rst is a one-shot pulse; TIME keeps counting normally after."""
    sim = await setup(dut)
    for _ in range(3):
        await tick(sim)
    await tick(sim)
    dut.time_rst.value = 1
    await tick(sim)
    dut.time_rst.value = 0
    await ReadOnly()
    base = int(dut.time_q.value)
    assert base == 0
    for i in range(1, 20):
        await tick(sim)
        await ReadOnly()
        assert int(dut.time_q.value) == base + i
