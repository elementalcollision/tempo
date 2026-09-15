"""Basic protocol-level tests for tempo_host: ID, NOP, CS_n abort, MISO idle
level, and SCK rate variants."""

import cocotb
from cocotb.triggers import ClockCycles

from host_common import (
    setup, le_bytes, from_le_bytes, addr_bytes,
    HCMD_NOP, HCMD_ID, HCMD_WRITE_MEM, HCMD_READ_MEM,
)


@cocotb.test()
async def test_id(dut):
    """ID command returns 'TEMP' (0x54 0x45 0x4D 0x50) after the command byte."""
    spi = await setup(dut)
    rsp = await spi.transfer([HCMD_ID, 0, 0, 0, 0])
    assert rsp[0] == 0x00, f"cmd-byte response slot should be 0, got {rsp[0]:#x}"
    assert list(rsp[1:5]) == [0x54, 0x45, 0x4D, 0x50], f"ID mismatch: {rsp.hex()}"


@cocotb.test()
async def test_id_repeats_are_stable(dut):
    """Two back-to-back ID transactions both return the same value."""
    spi = await setup(dut)
    for _ in range(2):
        rsp = await spi.transfer([HCMD_ID, 0, 0, 0, 0])
        assert list(rsp[1:5]) == [0x54, 0x45, 0x4D, 0x50]


@cocotb.test()
async def test_nop(dut):
    """NOP returns all zero bytes, including extra clocked-out bytes."""
    spi = await setup(dut)
    rsp = await spi.transfer([HCMD_NOP, 0xAA, 0xAA, 0xAA, 0xAA, 0xFF])
    assert all(b == 0 for b in rsp), f"NOP should echo all zero, got {rsp.hex()}"


@cocotb.test()
async def test_miso_idle_zero(dut):
    """MISO stays 0 while CS_n is high, including before the first and after
    the last transaction."""
    spi = await setup(dut)
    await ClockCycles(dut.clk, 20)
    assert int(dut.miso.value) == 0

    await spi.transfer([HCMD_ID, 0, 0, 0, 0])

    await ClockCycles(dut.clk, 20)
    assert int(dut.miso.value) == 0


@cocotb.test()
async def test_cs_abort_mid_write_no_partial(dut):
    """Deasserting CS_n before the 4th data byte of a WRITE_MEM word must not
    write anything -- a later readback must show the previous (sentinel)
    value, not a mix of old/new bytes."""
    spi = await setup(dut)
    addr = 0x100  # byte address, word-aligned

    sentinel = 0xDEADBEEF
    await spi.transfer([HCMD_WRITE_MEM] + addr_bytes(addr) + le_bytes(sentinel))

    # start a new write to the same word, then abort after 3 of 4 data bytes
    poison = 0x11223344
    spi.cs_n.value = 0
    for b in [HCMD_WRITE_MEM] + addr_bytes(addr) + le_bytes(poison)[:3]:
        await spi._clock_byte(b)
    spi.cs_n.value = 1
    await ClockCycles(dut.clk, 4)

    # give any (incorrectly) in-flight memory op time to resolve before checking
    await ClockCycles(dut.clk, 40)

    rsp = await spi.transfer([HCMD_READ_MEM] + addr_bytes(addr) + [0] +
                              [0, 0, 0, 0])
    readback = from_le_bytes(rsp[3:7])
    assert readback == sentinel, (
        f"partial write corrupted memory: expected {sentinel:#x}, got {readback:#x}"
    )


@cocotb.test()
async def test_sck_rate_clk_div_6(dut):
    """Protocol works correctly at the fastest allowed SCK (clk/6)."""
    spi = await setup(dut, sck_period_cycles=6)
    rsp = await spi.transfer([HCMD_ID, 0, 0, 0, 0])
    assert list(rsp[1:5]) == [0x54, 0x45, 0x4D, 0x50]


@cocotb.test()
async def test_sck_rate_clk_div_12(dut):
    """Protocol also works at a slower SCK (clk/12)."""
    spi = await setup(dut, sck_period_cycles=12)
    rsp = await spi.transfer([HCMD_ID, 0, 0, 0, 0])
    assert list(rsp[1:5]) == [0x54, 0x45, 0x4D, 0x50]
