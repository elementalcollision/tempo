"""A serializer period below 2.0 (ISA.md 4.7, "must be >= 2.0"). Nothing in tempo_ser.v rejects or
clamps `period_q` (the SPER write is `period_q <= wdata`): the timeline accumulator
{t_next,frac} += period is used as written, so a transmitter at 1.5 or 1.8984 produces the
T_k = t0 + floor(k * period) waveform of the model, one bit per boundary, with the words
back to back, exactly as at a legal period. The accumulator advances one boundary per cycle at
the most (`bnd_ev` is one event per cycle), so any period below 1.0 behaves as 1.0 once the
timeline has fallen behind TIME: bits in consecutive cycles, a rate floor of one bit per cycle
(the waveform of a period of 0.5 equals that of 1.0 here).
"""
import cocotb

from ser_util import (
    LC_NRZ,
    Monitor,
    bit_order,
    compress,
    expected_nrz_nrzi,
    gen_boundaries,
    make_cfg,
    make_period,
    ovr_val_bit_getter,
    period_words,
    scfg,
    setup,
    sout,
    sper,
    sstart,
    sstop,
    wait_until_time,
)

OUT_PIN = 3
NBITS = 10


async def send(dut, period_word, nwords=3):
    """Three NBITS words back to back at SPER = period_word; returns (t0, [(time, level)])."""
    unit = 0
    await scfg(dut, unit, make_cfg(out_pin=OUT_PIN, tx_en=1, linecode=LC_NRZ, idle=0))
    await sper(dut, unit, period_word)
    mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()
    words = [(0x155 + 0x37 * i) & ((1 << NBITS) - 1) for i in range(nwords)]
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sout(dut, unit, words[0], NBITS - 1)
    await sstart(dut, unit, t0)
    for w in words[1:]:
        await sout(dut, unit, w, NBITS - 1)
    bits = []
    for w in words:
        bits += bit_order(w, NBITS, 0)
    return t0, bits, mon


async def check_model(dut, period_float):
    period_int, period_frac = period_words(period_float)
    t0, bits, mon = await send(dut, make_period(period_int, period_frac))
    boundaries = gen_boundaries(t0, period_int, period_frac, len(bits))
    expected = compress(expected_nrz_nrzi(bits, boundaries, idle=0, linecode=LC_NRZ), initial=0)
    await wait_until_time(dut, expected[-1][0])
    got = mon.since(t0)
    mon.stop()
    assert got == expected, f"period {period_float}: got {got[:6]}.. expected {expected[:6]}.."
    await sstop(dut, 0)
    return got


@cocotb.test()
async def test_period_1p0_is_used_as_written(dut):
    await setup(dut)
    got = await check_model(dut, 1.0)
    assert [t for t, _ in got[:6]] == [got[0][0] + i for i in range(6)]     # a bit per cycle


@cocotb.test()
async def test_period_1p5_is_used_as_written(dut):
    await setup(dut)
    await check_model(dut, 1.5)


@cocotb.test()
async def test_period_1p8984_is_used_as_written(dut):
    await setup(dut)
    await check_model(dut, 486 / 256)


@cocotb.test()
async def test_period_0p5_runs_at_one_bit_per_cycle(dut):
    """Half a cycle per bit: the timeline falls behind TIME and the boundaries are processed one
    per cycle, so the waveform is the one of period 1.0."""
    await setup(dut)
    t0, bits, mon = await send(dut, make_period(0, 0x80))
    boundaries = gen_boundaries(t0, 1, 0, len(bits))
    expected = compress(expected_nrz_nrzi(bits, boundaries, idle=0, linecode=LC_NRZ), initial=0)
    await wait_until_time(dut, expected[-1][0])
    got = mon.since(t0)
    mon.stop()
    assert got == expected, f"got {got[:6]}.. expected {expected[:6]}.."
