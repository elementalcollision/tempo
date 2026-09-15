"""cocotb tests for tempo_ser_block master mode (clk_src=0, clk_gen=1):
part (h) generated clock edges and data timing relative to them for cpha
0/1, and that the clock idles at cpol once no word is in flight.
"""
import cocotb

from ser_util import (
    LC_NRZ,
    Monitor,
    bit_order,
    compress,
    drive_rx_bit_pattern,
    expected_master_clock,
    expected_nrz_nrzi,
    gen_boundaries,
    half_offset,
    make_cfg,
    make_period,
    observed,
    ovr_val_bit_getter,
    period_words,
    read_bit,
    rx_arm_only,
    scfg,
    setup,
    sin,
    sout,
    sper,
    sstart,
    sstop,
    wait_until_time,
)

CLK_PIN = 12
OUT_PIN = 4
IN_PIN = 9
NBITS = 8


async def _master_tx_probe(dut, cpol, cpha, unit=0):
    period_int, period_frac = period_words(6.0)
    half_off = half_offset(period_int, period_frac)

    cfg = make_cfg(out_pin=OUT_PIN, clk_pin=CLK_PIN, tx_en=1, rx_en=0,
                    clk_src=0, clk_gen=1, cpol=cpol, cpha=cpha, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    word = 0b10110101
    bits = bit_order(word, NBITS, msb_first=0)

    clk_mon = Monitor(dut, ovr_val_bit_getter(dut, CLK_PIN)).start()
    out_mon = Monitor(dut, ovr_val_bit_getter(dut, OUT_PIN)).start()

    await sout(dut, unit, word, NBITS - 1)
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)

    boundaries = gen_boundaries(t0, period_int, period_frac, NBITS + 2)

    if cpha == 1:
        # Bit k becomes visible exactly at boundaries[k] (drive_ev=leading,
        # same as pure timeline NRZ) -- no special-case needed.
        expected_tx = compress(
            expected_nrz_nrzi(bits, boundaries[:NBITS], idle=0, linecode=LC_NRZ), initial=0
        )
        await wait_until_time(dut, expected_tx[-1][0])
    else:
        # cpha=0: bit0 is on out_pin as soon as SOUT loads it (checked
        # directly, before any clock activity); bit(k+1) becomes visible
        # at boundaries[k]+half_off (the trailing/drive edge for cell k).
        await wait_until_time(dut, t0 - 5)
        bit0_seen = await read_bit(dut, "ovr_val", OUT_PIN)
        assert bit0_seen == bits[0], "bit0 not pre-loaded for cpha=0"
        tail_times = [boundaries[k] + half_off for k in range(NBITS - 1)]
        expected_tail = compress(
            expected_nrz_nrzi(bits[1:], tail_times, idle=0, linecode=LC_NRZ, start_level=bits[0]),
            initial=bits[0],
        )
        await wait_until_time(dut, expected_tail[-1][0])

    # Clock: active (both edges) for as many cells as the word actually
    # occupies, then idle at cpol. cpha=0's bit0 is "free" (pre-staged
    # before any edge, ARCH.md sec 7), so an n-bit word only consumes n-1
    # full clock cycles; cpha=1 has no such bypass and uses all n.
    n_active_cells = NBITS - 1 if cpha == 0 else NBITS
    expected_clk = compress(
        expected_master_clock(boundaries, half_off, cpol, n_active_cells), initial=cpol
    )
    await wait_until_time(dut, expected_clk[-1][0] + 2 * (period_int + 1))

    got_clk = clk_mon.since(t0)
    clk_mon.stop()
    out_mon.stop()
    assert got_clk == expected_clk, f"cpol={cpol} cpha={cpha}: clk got {got_clk} expected {expected_clk}"

    if cpha == 1:
        # Bounded above by the last real bit's time: after that the word
        # ends and out_lvl_q legitimately goes to idle_lvl at the next
        # boundary (an extra, correct transition outside this word's own
        # bit sequence, not part of what's being checked here).
        got_tx = [e for e in out_mon.events if t0 <= e[0] <= expected_tx[-1][0]]
        assert got_tx == expected_tx, f"cpol={cpol} cpha={cpha}: TX got {got_tx} expected {expected_tx}"
    else:
        got_tail = [e for e in out_mon.events if (t0 - 5) < e[0] <= expected_tail[-1][0]]
        assert got_tail == expected_tail, f"cpol={cpol} cpha={cpha}: TX tail got {got_tail} expected {expected_tail}"

    await sstop(dut, unit)


@cocotb.test()
async def test_h_master_tx_cpha0(dut):
    await setup(dut)
    await _master_tx_probe(dut, cpol=0, cpha=0)


@cocotb.test()
async def test_h_master_tx_cpha1(dut):
    await setup(dut)
    await _master_tx_probe(dut, cpol=1, cpha=1)


async def _master_rx_probe(dut, cpol, cpha, unit=0):
    period_int, period_frac = period_words(6.0)
    half_off = half_offset(period_int, period_frac)

    # rx_en alone (tx_en=0) still drives the generated clock (NOTES-ser.md
    # S ambiguity: master-mode clock gating includes RX-only sessions),
    # exercising that resolution directly.
    cfg = make_cfg(in_pin=IN_PIN, clk_pin=CLK_PIN, tx_en=0, rx_en=1,
                    clk_src=0, clk_gen=1, cpol=cpol, cpha=cpha, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    word = 0b01101110
    bits = bit_order(word, NBITS, msb_first=0)

    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, NBITS - 1)

    boundaries = gen_boundaries(t0, period_int, period_frac, NBITS)
    # samp_ev = leading (=boundaries) for cpha=0, trailing (=+half_off) for cpha=1.
    sample_times = boundaries if cpha == 0 else [t + half_off for t in boundaries]

    await drive_rx_bit_pattern(dut, IN_PIN, bits, sample_times)

    rd = await sin(dut, unit, NBITS - 1)
    assert rd == word, f"cpol={cpol} cpha={cpha}: RX got {rd:#x} expected {word:#x}"

    await sstop(dut, unit)


@cocotb.test()
async def test_h_master_rx_cpha0(dut):
    await setup(dut)
    await _master_rx_probe(dut, cpol=0, cpha=0)


@cocotb.test()
async def test_h_master_rx_cpha1(dut):
    await setup(dut)
    await _master_rx_probe(dut, cpol=1, cpha=1)
