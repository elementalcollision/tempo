"""FIFO access tests: PUSH -> h_push pulses with data, POP with C2H levels
0..4 -> h_pop pulses after each word's 4th byte with correct data."""

import random

import cocotb

from host_common import (
    setup, le_bytes, from_le_bytes,
    record_pulses, transfer_cycles,
    HCMD_PUSH, HCMD_POP,
)


@cocotb.test()
async def test_push_single_word(dut):
    spi = await setup(dut)
    value = 0x89ABCDEF
    payload = [HCMD_PUSH] + le_bytes(value)

    rec_push = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_push.value), transfer_cycles(len(payload))))
    rec_data = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_push_data.value), transfer_cycles(len(payload))))
    await spi.transfer(payload)

    push_samples = await rec_push
    data_samples = await rec_data
    assert len(push_samples) == 1, f"expected 1 h_push pulse, got {push_samples}"
    idx = push_samples[0][0]
    data_at_idx = dict(data_samples).get(idx)
    assert data_at_idx == value, f"h_push_data at push cycle: expected {value:#010x}, got {data_at_idx}"


@cocotb.test()
async def test_push_multiple_words_in_order(dut):
    spi = await setup(dut)
    rng = random.Random(0x5EED)
    words = [rng.getrandbits(32) for _ in range(3)]

    payload = [HCMD_PUSH]
    for w in words:
        payload += le_bytes(w)

    rec_push = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_push.value), transfer_cycles(len(payload))))
    rec_data = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_push_data.value), transfer_cycles(len(payload))))
    await spi.transfer(payload)

    push_samples = await rec_push
    data_by_cycle = dict(await rec_data)
    assert len(push_samples) == 3, f"expected 3 h_push pulses, got {push_samples}"

    pushed_values = [data_by_cycle[idx] for idx, _ in push_samples]
    assert pushed_values == words, f"push order/data mismatch: expected {words}, got {pushed_values}"


async def _pop_level_test(dut, n):
    spi = await setup(dut)
    rng = random.Random(0xFEED0 + n)
    words = [rng.getrandbits(32) for _ in range(4)]
    for i in range(4):
        dut.pop_fifo_mem[i].value = words[i]
    dut.c2h_level.value = n

    payload = [HCMD_POP] + [0] * (1 + 1 + 4 * n)
    rec_pop = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_pop.value), transfer_cycles(len(payload))))
    rsp = await spi.transfer(payload)
    pop_samples = await rec_pop

    assert rsp[2] == n, f"level byte: expected {n}, got {rsp[2]}"
    assert len(pop_samples) == n, f"expected {n} h_pop pulses, got {pop_samples}"

    for k in range(n):
        got = from_le_bytes(rsp[3 + 4 * k: 3 + 4 * k + 4])
        assert got == words[k], f"word {k}: expected {words[k]:#010x}, got {got:#010x}"


@cocotb.test()
async def test_pop_level_0(dut):
    await _pop_level_test(dut, 0)


@cocotb.test()
async def test_pop_level_1(dut):
    await _pop_level_test(dut, 1)


@cocotb.test()
async def test_pop_level_2(dut):
    await _pop_level_test(dut, 2)


@cocotb.test()
async def test_pop_level_3(dut):
    await _pop_level_test(dut, 3)


@cocotb.test()
async def test_pop_level_4(dut):
    await _pop_level_test(dut, 4)


@cocotb.test()
async def test_pop_extra_clocks_after_last_word_output_zero(dut):
    """Clocking beyond the n-th word must not issue extra h_pop pulses and
    must output zero bytes."""
    spi = await setup(dut)
    n = 2
    words = [0x11111111, 0x22222222, 0x33333333, 0x44444444]
    for i in range(4):
        dut.pop_fifo_mem[i].value = words[i]
    dut.c2h_level.value = n

    extra = 8
    payload = [HCMD_POP] + [0] * (1 + 1 + 4 * n + extra)
    rec_pop = cocotb.start_soon(record_pulses(dut, lambda: int(dut.h_pop.value), transfer_cycles(len(payload))))
    rsp = await spi.transfer(payload)
    pop_samples = await rec_pop

    assert len(pop_samples) == n
    tail = rsp[3 + 4 * n:]
    assert all(b == 0 for b in tail), f"expected zero padding after last word, got {tail.hex()}"
