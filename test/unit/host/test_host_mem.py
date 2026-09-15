"""WRITE_MEM / READ_MEM tests: round-trip of random data (with 0 and 17-cycle
arbiter grant delays), 4KB address wrap, and low-address-bit alignment."""

import random

import cocotb
from cocotb.triggers import ClockCycles

from host_common import (
    setup, le_bytes, from_le_bytes, addr_bytes,
    HCMD_WRITE_MEM, HCMD_READ_MEM,
)

NWORDS = 64


async def _write_read_roundtrip(dut, grant_delay, base_word_addr):
    spi = await setup(dut, sck_period_cycles=6, grant_delay=grant_delay)

    rng = random.Random(0xC0FFEE ^ grant_delay)
    words = [rng.getrandbits(32) for _ in range(NWORDS)]

    base_byte_addr = (base_word_addr * 4) & 0xFFFF

    wr_payload = [HCMD_WRITE_MEM] + addr_bytes(base_byte_addr)
    for w in words:
        wr_payload += le_bytes(w)
    await spi.transfer(wr_payload)

    # let any in-flight write with the worst-case grant delay resolve well
    # before starting the read
    await ClockCycles(dut.clk, 64)

    rd_payload = [HCMD_READ_MEM] + addr_bytes(base_byte_addr) + [0] + [0] * (NWORDS * 4)
    rsp = await spi.transfer(rd_payload)

    assert rsp[0] == 0 and rsp[1] == 0 and rsp[2] == 0 and rsp[3] == 0

    got = [from_le_bytes(rsp[4 + 4 * k: 4 + 4 * k + 4]) for k in range(NWORDS)]
    for k, (exp, act) in enumerate(zip(words, got)):
        assert exp == act, (
            f"word {k} (word addr {(base_word_addr + k) & 0x3FF:#x}): "
            f"expected {exp:#010x}, got {act:#010x}"
        )

    assert int(dut.rd_underrun.value) == 0, "rd_underrun asserted unexpectedly"


@cocotb.test()
async def test_write_read_roundtrip_grant0(dut):
    """64 random words, immediate (same-cycle) arbiter grant, across the 4KB
    address wrap (base chosen so the run crosses word 1023 -> 0)."""
    await _write_read_roundtrip(dut, grant_delay=0, base_word_addr=1024 - 32)


@cocotb.test()
async def test_write_read_roundtrip_grant17(dut):
    """Same, but with the worst-case 17-cycle arbiter grant delay (STEAL=16
    + 1), at the fastest allowed SCK (clk/6) -- the tight case where the
    READ_MEM prefetch pipeline must never underrun."""
    await _write_read_roundtrip(dut, grant_delay=17, base_word_addr=1024 - 32)


@cocotb.test()
async def test_read_mem_alignment_low_bits_ignored(dut):
    """READ_MEM/WRITE_MEM address low 2 bits (byte-within-word) are ignored;
    all four byte addresses in a word alias to the same word."""
    spi = await setup(dut)

    word_addr = 0x055
    byte_addr = word_addr * 4  # 0x154, low 2 bits = 00
    value = 0xA5A5F00D

    await spi.transfer([HCMD_WRITE_MEM] + addr_bytes(byte_addr) + le_bytes(value))
    await ClockCycles(dut.clk, 8)

    for lo in range(4):
        rsp = await spi.transfer(
            [HCMD_READ_MEM] + addr_bytes(byte_addr + lo) + [0] + [0, 0, 0, 0]
        )
        got = from_le_bytes(rsp[4:8])
        assert got == value, (
            f"byte addr {byte_addr + lo:#x} (low bits {lo:02b}): "
            f"expected {value:#010x}, got {got:#010x}"
        )
