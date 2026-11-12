"""cocotb tests for tempo_ser_block RX in timeline mode: parts
(e) RX NRZ timeline (SIN correctness + overrun), (f) Manchester RX incl.
viol.
"""
import cocotb

from ser_util import (
    LC_MANCH,
    LC_NRZ,
    assemble,
    bit_order,
    drive_pin,
    drive_rx_bit_pattern,
    gen_boundaries,
    half_offset,
    make_cfg,
    make_period,
    period_words,
    rx_arm_only,
    scfg,
    setup,
    sin,
    sper,
    sstart,
    sstop,
    sstat,
    ST_MANCH_VIOL,
    ST_RX_OVERRUN,
    stbit,
    wait_until_time,
)

IN_PIN = 7
NBITS = 10


@cocotb.test()
async def test_e_rx_nrz_back_to_back(dut):
    """Three words received back-to-back with SIN called promptly after
    each returns (software keeping up): verifies correct assembly and no
    spurious overrun."""
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(5.0)

    cfg = make_cfg(in_pin=IN_PIN, rx_en=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    words = [0b1011001101, 0b0110100101, 0b1111000010]
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)

    boundaries = gen_boundaries(t0, period_int, period_frac, len(words) * NBITS)
    all_bits = []
    for w in words:
        all_bits += bit_order(w, NBITS, msb_first=0)

    # Drive the whole pattern in the background while SIN calls (which
    # block until each word arrives) run concurrently in the foreground.
    driver = cocotb.start_soon(drive_rx_bit_pattern(dut, IN_PIN, all_bits, boundaries))

    for w in words:
        rd = await sin(dut, unit, NBITS - 1)
        assert rd == w, f"got {rd:#x} expected {w:#x}"

    await driver
    status = await sstat(dut, unit)
    assert stbit(status, ST_RX_OVERRUN) == 0, f"unexpected overrun, status={status:#x}"

    await sstop(dut, unit)


@cocotb.test()
async def test_e_rx_nrz_overrun(dut):
    """Arm the receiver without popping (rx_arm_only -- a real re-issued
    SIN always pops within ~2 cycles of rx_valid, too fast to observe an
    overrun that needs two full words' worth of separation), let two
    words land unpopped, and verify: the second is dropped (SIN still
    returns the first), and rx_overrun is set."""
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(4.0)

    cfg = make_cfg(in_pin=IN_PIN, rx_en=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    w0, w1 = 0b1010110010, 0b0101001101
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, NBITS - 1)

    boundaries = gen_boundaries(t0, period_int, period_frac, 2 * NBITS)
    all_bits = bit_order(w0, NBITS, 0) + bit_order(w1, NBITS, 0)
    await drive_rx_bit_pattern(dut, IN_PIN, all_bits, boundaries)
    await wait_until_time(dut, boundaries[-1] + period_int + 4)

    status = await sstat(dut, unit)
    assert stbit(status, ST_RX_OVERRUN) == 1, f"expected overrun, status={status:#x}"

    rd = await sin(dut, unit, NBITS - 1)
    assert rd == w0, f"overrun should drop the NEW word: got {rd:#x} expected w0={w0:#x}"

    await sstop(dut, unit)


async def _drive_manchester(dut, in_pin, bits, boundaries, half_off, inverted,
                             corrupt_bit=None, shadow=0):
    """Drive a valid Manchester waveform for `bits` (boundary_level at each
    T_k, transitioning to mid_level at T_k+half_off), matching TX's own
    encoding so RX's quarter/three-quarter sampling decodes it correctly.
    If corrupt_bit is given, that bit cell holds a constant level instead
    (no mid-transition) to provoke a manch_viol."""
    for k, (bit, tk) in enumerate(zip(bits, boundaries)):
        b_lvl = bit if inverted else (1 - bit)
        m_lvl = (1 - bit) if inverted else bit
        await wait_until_time(dut, tk)
        shadow = await drive_pin(dut, in_pin, b_lvl, shadow)
        if k == corrupt_bit:
            continue  # hold b_lvl through the whole cell: no transition
        await wait_until_time(dut, tk + half_off)
        shadow = await drive_pin(dut, in_pin, m_lvl, shadow)
    return shadow


@cocotb.test()
async def test_f_manchester_rx(dut):
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(8.0)
    half_off = half_offset(period_int, period_frac)

    cfg = make_cfg(in_pin=IN_PIN, rx_en=1, linecode=LC_MANCH)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    words = [0b10110010, 0b01101101]
    nbits = 8
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, nbits - 1)

    boundaries = gen_boundaries(t0, period_int, period_frac, len(words) * nbits)
    all_bits = []
    for w in words:
        all_bits += bit_order(w, nbits, msb_first=0)

    # Drive concurrently with popping (not drive-then-pop): SIN pops word0
    # as soon as it is ready while the driver is still shifting out word1,
    # exactly like test_e's back-to-back case. Driving the whole pattern
    # to completion before the first SIN would let word1 land on top of
    # an unpopped word0 and manufacture a spurious overrun.
    driver = cocotb.start_soon(
        _drive_manchester(dut, IN_PIN, all_bits, boundaries, half_off, inverted=False)
    )

    for w in words:
        rd = await sin(dut, unit, nbits - 1)
        assert rd == w, f"got {rd:#x} expected {w:#x}"

    await driver

    status = await sstat(dut, unit)
    assert stbit(status, ST_MANCH_VIOL) == 0, f"unexpected viol, status={status:#x}"

    await sstop(dut, unit)


@cocotb.test()
async def test_f_manchester_rx_viol(dut):
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(8.0)
    half_off = half_offset(period_int, period_frac)

    cfg = make_cfg(in_pin=IN_PIN, rx_en=1, linecode=LC_MANCH)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    nbits = 8
    word0, word1 = 0b11001010, 0b00110101
    corrupt_bit = 3
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, nbits - 1)

    boundaries = gen_boundaries(t0, period_int, period_frac, 2 * nbits)
    bits0 = bit_order(word0, nbits, msb_first=0)
    bits1 = bit_order(word1, nbits, msb_first=0)

    # Corrupt bit index 3 of word0: no mid-cell transition -> both
    # Manchester sub-samples equal -> manch_viol. word1 follows normally,
    # to confirm reception continues back-to-back after the violation
    # rather than stalling. Drive both words as one continuous background
    # task and pop word0 via SIN while word1 is still arriving (not after
    # both finish), exactly as test_f_manchester_rx does -- otherwise
    # word1 lands on an unpopped word0 and manufactures a spurious
    # overrun/drop instead of exercising continuation.
    async def _drive_both():
        shadow = await _drive_manchester(dut, IN_PIN, bits0, boundaries[:nbits], half_off,
                                          inverted=False, corrupt_bit=corrupt_bit)
        await _drive_manchester(dut, IN_PIN, bits1, boundaries[nbits:], half_off,
                                 inverted=False, shadow=shadow)

    driver = cocotb.start_soon(_drive_both())

    # word0 is still received (only bit 3, whatever the corrupted cell
    # happened to sample as, is don't-care); word1 confirms continuation.
    rd0 = await sin(dut, unit, nbits - 1)
    mask = ~(1 << corrupt_bit) & 0xFF
    assert (rd0 & mask) == (word0 & mask), f"got {rd0:#x} expected ~{word0:#x} (bit {corrupt_bit} don't-care)"

    status = await sstat(dut, unit)
    assert stbit(status, ST_MANCH_VIOL) == 1, f"expected manch_viol, status={status:#x}"

    rd1 = await sin(dut, unit, nbits - 1)
    assert rd1 == word1, f"got {rd1:#x} expected {word1:#x}"

    await driver

    await sstop(dut, unit)


@cocotb.test()
async def test_f_manchester_rx_valid_stream_sets_no_viol(dut):
    """ISA.md 4.7: Manchester RX samples at T_k + period/4 and T_k + 3*period/4,
    the bit is the second sample, and viol is set only if both samples are
    equal. A valid stream, whose level changes at T_k and at T_k + period/2,
    must therefore decode correctly and leave viol clear, and a cell that holds
    one level must set it. Here the pin is written cycle by cycle from TIME,
    so every level change is a full quarter period (4 cycles) away from both
    sample points; the first sample must be the level at T_k + period/4, not
    the level of the cycle before the second sample.
    Provenance: generated fault g025 (the first-sample event fired every cycle
    while running)."""
    from cocotb.triggers import RisingEdge
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(16.0)
    half = half_offset(period_int, period_frac)
    nbits = 8
    word = 0b10110010

    cfg = make_cfg(in_pin=IN_PIN, rx_en=1, linecode=LC_MANCH)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, nbits - 1)

    bounds = gen_boundaries(t0, period_int, period_frac, nbits + 1)
    bits = bit_order(word, nbits, msb_first=0)

    async def driver(corrupt):
        # the value written after an edge is seen by the block at the next
        # edge, when time_q is one more than the value read now
        shadow = 0
        while True:
            await RisingEdge(dut.clk)
            t = (int(dut.time_q.value) + 1) & 0xFFFFFFFF
            k = max((i for i in range(nbits) if t >= bounds[i]), default=None)
            if k is None or t >= bounds[nbits]:
                lvl = 0
            else:
                bit = bits[k]
                lvl = (1 - bit) if t < bounds[k] + half else bit      # IEEE 802.3
                if k == corrupt:
                    lvl = 1 - bit                                       # no mid-cell change
            shadow = await drive_pin(dut, IN_PIN, lvl, shadow)
            if t > bounds[nbits] + 2:
                return

    drv = cocotb.start_soon(driver(corrupt=None))
    rd = await sin(dut, unit, nbits - 1)
    await drv
    assert rd == word, f"got {rd:#x} expected {word:#x}"
    status = await sstat(dut, unit)
    assert stbit(status, ST_MANCH_VIOL) == 0, f"valid stream flagged as a violation, status={status:#x}"
    await sstop(dut, unit)

    # the same stream with one cell held at a single level must set viol
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))
    t0 = (int(dut.time_q.value) + 20) & 0xFFFFFFFF
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, nbits - 1)
    bounds = gen_boundaries(t0, period_int, period_frac, nbits + 1)
    drv = cocotb.start_soon(driver(corrupt=3))
    await sin(dut, unit, nbits - 1)
    await drv
    status = await sstat(dut, unit)
    assert stbit(status, ST_MANCH_VIOL) == 1, f"held cell not flagged, status={status:#x}"
    await sstop(dut, unit)
