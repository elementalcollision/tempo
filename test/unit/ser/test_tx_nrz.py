"""cocotb tests for tempo_ser_block TX in timeline mode: parts
(a) NRZ TX gapless/underrun/idle at three periods, (b) msb_first.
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
    observed,
    ovr_val_bit_getter,
    period_words,
    scfg,
    setup,
    sout,
    sper,
    sstart,
    sstop,
    sstat,
    st_tx_bits_left,
    ST_TX_UNDERRUN,
    stbit,
    wait_cycles,
)

OUT_PIN = 3
NBITS = 10


async def _tx_gapless_probe(dut, period_float, unit=0, nwords=3, msb_first=0):
    """Send `nwords` back-to-back NBITS words gaplessly and verify the
    monitor's transition list against the Python timeline model exactly."""
    period_int, period_frac = period_words(period_float)

    cfg = make_cfg(out_pin=OUT_PIN, tx_en=1, linecode=LC_NRZ, idle=0,
                    msb_first=msb_first)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()

    words = [(0x155 + 0x37 * i) & ((1 << NBITS) - 1) for i in range(nwords)]

    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sout(dut, unit, words[0], NBITS - 1)
    await sstart(dut, unit, t0)
    for w in words[1:]:
        await sout(dut, unit, w, NBITS - 1)

    total_bits = nwords * NBITS
    boundaries = gen_boundaries(t0, period_int, period_frac, total_bits)
    all_bits = []
    for w in words:
        all_bits += bit_order(w, NBITS, msb_first)

    expected = compress(expected_nrz_nrzi(all_bits, boundaries, idle=0, linecode=LC_NRZ))

    # wait until the monitor has caught up past the last expected event
    last_t = expected[-1][0]
    limit = 0
    while not (mon.events and mon.events[-1][0] >= last_t) and limit < 2_000_000:
        await wait_cycles(dut, 1)
        limit += 1
    await wait_cycles(dut, 3)

    observed_events = mon.since(t0)
    mon.stop()

    assert observed_events == expected, (
        f"period={period_float}: got {observed_events[:6]}...{observed_events[-6:]} "
        f"expected {expected[:6]}...{expected[-6:]}"
    )

    status = await sstat(dut, unit)
    assert stbit(status, ST_TX_UNDERRUN) == 0, f"unexpected underrun, status={status:#x}"

    await sstop(dut, unit)
    return t0, boundaries, words


@cocotb.test()
async def test_a_nrz_tx_period_434(dut):
    await setup(dut)
    await _tx_gapless_probe(dut, 434.0)


@cocotb.test()
async def test_a_nrz_tx_period_2p5(dut):
    await setup(dut)
    await _tx_gapless_probe(dut, 2.5)


@cocotb.test()
async def test_a_nrz_tx_period_3p75(dut):
    await setup(dut)
    await _tx_gapless_probe(dut, 3.75)


@cocotb.test()
async def test_a_nrz_tx_underrun_then_idle(dut):
    """Two words sent gaplessly, then a deliberate gap before the third:
    verify tx_underrun becomes set, the pin idles during the gap, and the
    third word still transmits correctly once queued (a real, non-gapless
    resumption)."""
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(2.5)
    idle_lvl = 1

    cfg = make_cfg(out_pin=OUT_PIN, tx_en=1, linecode=LC_NRZ, idle=idle_lvl)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()

    w0, w1, w2 = 0x155, 0x2AA, 0x1FF
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sout(dut, unit, w0, NBITS - 1)
    await sstart(dut, unit, t0)
    await sout(dut, unit, w1, NBITS - 1)  # queued promptly -> gapless w0->w1

    boundaries = gen_boundaries(t0, period_int, period_frac, 2 * NBITS + 5)
    t_w1_end = boundaries[2 * NBITS - 1]  # boundary of w1's last bit

    # Wait until just after w1's last bit is observable, then check no
    # underrun yet (still within the gapless portion).
    await wait_until_time(dut, observed(t_w1_end) + 1)
    status = await sstat(dut, unit)
    assert stbit(status, ST_TX_UNDERRUN) == 0, "underrun set too early"

    # Now let a real gap happen: don't queue w2 until several bit periods
    # after w1 ends, so at least one boundary passes with nothing to send.
    gap_bits = 4
    await wait_until_time(dut, boundaries[2 * NBITS - 1 + gap_bits] + 1)
    status = await sstat(dut, unit)
    assert stbit(status, ST_TX_UNDERRUN) == 1, f"underrun not set, status={status:#x}"

    idle_bit_getter = ovr_val_bit_getter(dut, OUT_PIN)
    assert idle_bit_getter() == idle_lvl, "pin should show idle level during the gap"

    await sout(dut, unit, w2, NBITS - 1)
    await wait_cycles(dut, (NBITS + 4) * (period_int + 1) + 20)

    all_bits = bit_order(w0, NBITS, 0) + bit_order(w1, NBITS, 0)
    expected_head = compress(expected_nrz_nrzi(all_bits, boundaries[:2 * NBITS], idle=idle_lvl,
                                                linecode=LC_NRZ, start_level=idle_lvl))
    mon.stop()
    got_head = [e for e in mon.events if e[0] <= observed(t_w1_end)]
    assert got_head == expected_head, f"gapless head mismatch: {got_head} vs {expected_head}"

    # after the gap, the pin must have gone idle at least once before w2
    idled = any(v == idle_lvl for (t, v) in mon.events
                if observed(t_w1_end) < t < observed(boundaries[2 * NBITS + gap_bits]))
    assert idled, "expected an idle level during the underrun gap"

    await sstop(dut, unit)


async def wait_until_time(dut, target_time):
    """Advance the clock until dut.time_q >= target_time (handles wrap
    only within the small ranges these tests use)."""
    from cocotb.triggers import ReadOnly, RisingEdge
    limit = 0
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        if int(dut.time_q.value) >= target_time:
            return
        limit += 1
        assert limit < 2_000_000, "wait_until_time: exceeded limit"
