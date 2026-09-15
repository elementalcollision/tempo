"""cocotb tests for tempo_ser_block: part (d) Manchester TX both
polarities (linecode 2 = IEEE 802.3, 3 = inverted), verifying half-bit
transitions against the Python timeline model.
"""
import cocotb

from ser_util import (
    LC_MANCH,
    LC_MANCH_INV,
    Monitor,
    bit_order,
    compress,
    expected_manchester,
    gen_boundaries,
    half_offset,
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

OUT_PIN = 5
NBITS = 8


async def _manchester_probe(dut, period_float, inverted, unit=0):
    period_int, period_frac = period_words(period_float)
    linecode = LC_MANCH_INV if inverted else LC_MANCH

    cfg = make_cfg(out_pin=OUT_PIN, tx_en=1, linecode=linecode, idle=0)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()

    words = [0b10110010, 0b01001101]
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sout(dut, unit, words[0], NBITS - 1)
    await sstart(dut, unit, t0)
    await sout(dut, unit, words[1], NBITS - 1)

    total_bits = len(words) * NBITS
    boundaries = gen_boundaries(t0, period_int, period_frac, total_bits)
    half_off = half_offset(period_int, period_frac)
    all_bits = []
    for w in words:
        all_bits += bit_order(w, NBITS, msb_first=0)

    expected = compress(
        expected_manchester(all_bits, boundaries, half_off, inverted), initial=0
    )
    await wait_until_time(dut, expected[-1][0])

    observed_events = mon.since(t0)
    mon.stop()
    assert observed_events == expected, (
        f"inverted={inverted} period={period_float}: got {observed_events} "
        f"expected {expected}"
    )

    # Every bit cell must show exactly one transition at its own boundary
    # (start-of-cell level) and one at its mid-point (half_off later) --
    # i.e. twice as many candidate edges as plain NRZ would have. Confirm
    # the mid-bit offset actually lands where predicted for a couple of
    # bits, not just that *some* compressed sequence matches (belt and
    # suspenders on top of the exact list comparison above).
    for k in (0, 1, total_bits - 1):
        mid_time = (boundaries[k] + half_off + 1) & 0xFFFFFFFF
        assert any(t == mid_time for t, _ in expected), (
            f"expected a mid-bit candidate at {mid_time} for bit {k}"
        )

    await sstop(dut, unit)


@cocotb.test()
async def test_d_manchester_tx_mode2(dut):
    await setup(dut)
    await _manchester_probe(dut, 8.0, inverted=False)


@cocotb.test()
async def test_d_manchester_tx_mode3_inverted(dut):
    await setup(dut)
    await _manchester_probe(dut, 6.5, inverted=True)
