"""cocotb tests for tempo_ser_block: parts (i) diff output, (j) status
bits, (k) SSTOP, (l) ovr_mask contents / unit-1-wins merge -- plus a basic
smoke test exercising the SCFG/SPER/SSTART/SOUT/SSTAT/SSTOP sequence.
"""
import cocotb

from ser_util import (
    LC_MANCH,
    LC_NRZ,
    MASK32,
    ST_HOLD_FULL,
    ST_MANCH_VIOL,
    ST_RUNNING,
    ST_TX_BUSY,
    ST_TX_UNDERRUN,
    bit_order,
    drive_rx_bit_pattern,
    gen_boundaries,
    make_cfg,
    make_period,
    observed,
    period_words,
    read_bit,
    read_word,
    rx_arm_only,
    scfg,
    setup,
    sin,
    sout,
    sper,
    sstart,
    sstat,
    sstop,
    st_rx_bits_left,
    st_tx_bits_left,
    stbit,
    wait_cycles,
    wait_until_time,
)


@cocotb.test()
async def test_smoke_basic_sequence(dut):
    """SCFG/SPER/SSTART/SOUT/SSTAT/SSTOP on unit 0 complete and report
    sane status; validates the harness end to end before the detailed
    per-lettered-requirement tests below."""
    await setup(dut)

    cfg = make_cfg(out_pin=3, tx_en=1, linecode=LC_NRZ, idle=0)
    rd, flag, flag_we = await scfg(dut, 0, cfg)
    assert flag_we == 0

    per = make_period(10, 0)
    await sper(dut, 0, per)

    t_now = int(dut.time_q.value)
    t0 = (t_now + 20) & 0xFFFFFFFF
    await sstart(dut, 0, t0)

    status = await sstat(dut, 0)
    assert stbit(status, ST_RUNNING) == 1, f"status={status:#010x}"

    await sout(dut, 0, 0x1A5, 9)  # 10-bit word (nbits-1 = 9)

    status = await sstat(dut, 0)
    assert stbit(status, ST_HOLD_FULL) == 1 or stbit(status, ST_TX_BUSY) == 1

    # let the word fully ship (10 bits * 10 cycles + margin)
    await wait_cycles(dut, 200)

    status = await sstat(dut, 0)
    assert stbit(status, ST_TX_BUSY) == 0, f"status={status:#010x}"
    assert stbit(status, ST_HOLD_FULL) == 0, f"status={status:#010x}"

    await sstop(dut, 0)
    status = await sstat(dut, 0)
    assert status == 0, f"status after SSTOP should be all-clear, got {status:#010x}"


# --------------------------------------------------------------- (i) diff
@cocotb.test()
async def test_i_diff_output(dut):
    """diff=1: out_pin+1 always shows the complement of out_pin, and both
    pins appear in ovr_mask, throughout a whole transmission (idle
    stretches included, not just while actively shifting)."""
    await setup(dut)
    unit, out_pin = 0, 5
    period_int, period_frac = period_words(4.0)

    cfg = make_cfg(out_pin=out_pin, tx_en=1, diff=1, idle=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    mask = await read_word(dut, "ovr_mask")
    assert (mask >> out_pin) & 1 == 1
    assert (mask >> (out_pin + 1)) & 1 == 1

    word = 0b10110101
    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sout(dut, unit, word, 7)
    await sstart(dut, unit, t0)

    for _ in range(70):  # spans idle-before-t0, all 8 bits, and idle-after
        await wait_cycles(dut, 1)
        val = int(dut.ovr_val.value)
        b0 = (val >> out_pin) & 1
        b1 = (val >> (out_pin + 1)) & 1
        assert b1 == (1 - b0), f"diff pin not complementary: out={b0} out+1={b1}"

    await sstop(dut, unit)


@cocotb.test()
async def test_i_diff_output_out_of_range(dut):
    """diff=1 with out_pin=15 (out_pin+1=16): pin 16 never appears in the
    16-bit ovr_mask/ovr_val (ARCH.md sec 7: "indexes >=16 are ignored")."""
    await setup(dut)
    unit, out_pin = 0, 15

    cfg = make_cfg(out_pin=out_pin, tx_en=1, diff=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(4, 0))

    mask = await read_word(dut, "ovr_mask")
    assert mask == (1 << out_pin), f"expected only bit {out_pin} set, got {mask:#06x}"

    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sout(dut, unit, 0xFF, 7)
    await sstart(dut, unit, t0)
    await wait_cycles(dut, 60)

    mask = await read_word(dut, "ovr_mask")
    assert mask == (1 << out_pin), f"expected only bit {out_pin} set, got {mask:#06x}"

    await sstop(dut, unit)


# ------------------------------------------------------------- (j) status
@cocotb.test()
async def test_j_status_fields(dut):
    """Exact tx_bits_left/rx_bits_left values at known points, and that
    every documented status bit position (ISA.md sec 4.7) reflects the
    right condition, not just "some" bit changing."""
    await setup(dut)
    unit = 0
    nbits = 10
    period_int, period_frac = period_words(10.0)

    cfg = make_cfg(out_pin=2, in_pin=8, tx_en=1, rx_en=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    status = await sstat(dut, unit)
    assert status == 0, f"status before SSTART should be all-clear, got {status:#x}"

    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sout(dut, unit, 0x155, nbits - 1)
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, nbits - 1)

    status = await sstat(dut, unit)
    assert stbit(status, ST_RUNNING) == 1
    # t0 is still ~20 cycles away: the word is queued but pure-timeline
    # mode only moves holding -> shifter exactly at t0 (unlike clocked
    # mode's cpha=0 bypass), so it is still sitting in holding here.
    assert stbit(status, ST_HOLD_FULL) == 1
    assert stbit(status, ST_TX_BUSY) == 0
    assert st_tx_bits_left(status) == 0

    boundaries = gen_boundaries(t0, period_int, period_frac, nbits)

    # Right after t0 (T_0): TX has loaded bit 0 (bypass, no bnd_ev needed
    # to "consume" it) and RX has -- unlike TX -- no such bypass, so its
    # very first sample IS taken at this same T_0 boundary. Both leave 9
    # of 10 bits remaining.
    await wait_until_time(dut, observed(boundaries[0]))
    status = await sstat(dut, unit)
    assert stbit(status, ST_TX_BUSY) == 1
    assert st_tx_bits_left(status) == nbits - 1, f"status={status:#x}"
    assert st_rx_bits_left(status) == nbits - 1, f"status={status:#x}"

    # At boundary index 4 (5th boundary, k=0..4): both TX and RX have each
    # consumed 5 bits.
    await wait_until_time(dut, observed(boundaries[4]))
    status = await sstat(dut, unit)
    assert st_tx_bits_left(status) == nbits - 5, f"status={status:#x}"
    assert st_rx_bits_left(status) == nbits - 5, f"status={status:#x}"

    # After the whole word ships, tx_busy clears and hold stays empty.
    await wait_cycles(dut, nbits * (period_int + 1) + 10)
    status = await sstat(dut, unit)
    assert stbit(status, ST_TX_BUSY) == 0
    assert stbit(status, ST_HOLD_FULL) == 0
    assert stbit(status, ST_TX_UNDERRUN) == 1  # nothing was queued to follow

    await sstop(dut, unit)


# --------------------------------------------------------------- (k) SSTOP
@cocotb.test()
async def test_k_sstop_clears_everything(dut):
    """SSTOP mid-word, mid-reception, with every sticky flag set: status
    goes to exactly 0 and ovr_mask goes to 0."""
    await setup(dut)
    unit = 0
    period_int, period_frac = period_words(8.0)

    cfg = make_cfg(out_pin=6, in_pin=9, tx_en=1, rx_en=1, linecode=LC_MANCH, diff=1)
    await scfg(dut, unit, cfg)
    await sper(dut, unit, make_period(period_int, period_frac))

    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sout(dut, unit, 0b10101010, 7)
    await sstart(dut, unit, t0)
    await rx_arm_only(dut, unit, 7)

    # Let the TX word ship (setting tx_underrun once it runs out) while RX
    # sits armed but unfed (pin floats at 0, which will not decode a clean
    # Manchester pattern -- fine, we only need manch_viol to latch, not a
    # correct word).
    await wait_cycles(dut, 30 * (period_int + 1))

    status = await sstat(dut, unit)
    assert status != 0, "expected some sticky/live status before SSTOP"
    assert stbit(status, ST_MANCH_VIOL) == 1, "in_pin floats at a constant level: expected manch_viol"
    assert await read_word(dut, "ovr_mask") != 0, "expected a pin claim before SSTOP"

    await sstop(dut, unit)

    status = await sstat(dut, unit)
    assert status == 0, f"status after SSTOP should be exactly 0, got {status:#010x}"
    assert await read_word(dut, "ovr_mask") == 0, "ovr_mask should be released after SSTOP"
    assert await read_word(dut, "ovr_val") == 0

    # A fresh SCFG/SPER/SSTART/SIN session afterward re-arms and receives
    # cleanly (SSTOP does not brick the unit): confirms the sticky flags
    # and armed/valid state were genuinely cleared, not just masked.
    cfg2 = make_cfg(in_pin=9, rx_en=1, linecode=LC_NRZ)
    await scfg(dut, unit, cfg2)
    await sper(dut, unit, make_period(period_int, period_frac))
    t1 = (int(dut.time_q.value) + 20) & MASK32
    await sstart(dut, unit, t1)
    await rx_arm_only(dut, unit, 7)

    word = 0b11000011
    bits = bit_order(word, 8, msb_first=0)
    boundaries2 = gen_boundaries(t1, period_int, period_frac, 8)
    await drive_rx_bit_pattern(dut, 9, bits, boundaries2)
    rd = await sin(dut, unit, 7)
    assert rd == word, f"post-SSTOP session: got {rd:#x} expected {word:#x}"

    await sstop(dut, unit)


# --------------------------------------------------------- (l) ovr merge
@cocotb.test()
async def test_l_ovr_mask_contents_no_overlap(dut):
    """Two units claiming disjoint pins: ovr_mask is the plain union, each
    with its own level."""
    await setup(dut)
    cfg0 = make_cfg(out_pin=3, diff=1, tx_en=1, idle=0, linecode=LC_NRZ)
    cfg1 = make_cfg(clk_pin=7, clk_src=0, clk_gen=1, cpol=1, tx_en=0, rx_en=1)
    await scfg(dut, 0, cfg0)
    await scfg(dut, 1, cfg1)
    await sper(dut, 0, make_period(*period_words(10.0)))
    await sper(dut, 1, make_period(*period_words(10.0)))

    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sstart(dut, 0, t0)
    await sstart(dut, 1, t0)
    await rx_arm_only(dut, 1, 7)

    mask = await read_word(dut, "ovr_mask")
    assert mask == (1 << 3) | (1 << 4) | (1 << 7), f"mask={mask:#06x}"

    val = await read_word(dut, "ovr_val")
    assert (val >> 3) & 1 == 0        # unit0 idle=0
    assert (val >> 4) & 1 == 1        # diff complement
    assert (val >> 7) & 1 == 1        # unit1's generated clock parks at cpol=1

    await sstop(dut, 0)
    await sstop(dut, 1)


@cocotb.test()
async def test_l_unit1_wins_on_overlap(dut):
    """Both units claim the same out_pin: ovr_mask is still the union (one
    bit), but unit 1's level wins over unit 0's."""
    await setup(dut)
    pin = 6
    cfg0 = make_cfg(out_pin=pin, tx_en=1, idle=0, linecode=LC_NRZ)
    cfg1 = make_cfg(out_pin=pin, tx_en=1, idle=1, linecode=LC_NRZ)
    await scfg(dut, 0, cfg0)
    await scfg(dut, 1, cfg1)
    await sper(dut, 0, make_period(*period_words(20.0)))
    await sper(dut, 1, make_period(*period_words(20.0)))

    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sstart(dut, 0, t0)
    await sstart(dut, 1, t0)

    mask = await read_word(dut, "ovr_mask")
    assert mask == (1 << pin), f"mask={mask:#06x}"

    val = await read_word(dut, "ovr_val")
    assert (val >> pin) & 1 == 1, "unit 1 (idle=1) should win over unit 0 (idle=0)"

    # Confirm unit 0 alone (mask_1 no longer covering the pin) is visible
    # once unit 1 releases it. A registered signal (out_lvl_q / cfg_q's
    # enable bits, feeding ovr_val/ovr_mask combinationally) that changes
    # on SSTOP's own commit edge is not guaranteed settled to a plain
    # Normal-phase VPI read immediately following that edge (the same
    # reason Monitor/wait_until_time always re-sync with ReadOnly()); an
    # explicit ReadOnly() here (sstop() already leaves us just past the
    # commit edge) avoids sampling a stale pre-SSTOP value. See
    # NOTES-ser.md S13.
    await sstop(dut, 1)
    val = await read_word(dut, "ovr_val")
    assert (val >> pin) & 1 == 0, "with unit 1 stopped, unit 0's level should show"

    await sstop(dut, 0)


@cocotb.test()
async def test_i_diff_output_top_pin_pair(dut):
    """ISA.md SCFG bit 24 (diff): pin out_pin+1 is driven with the complement
    of out_pin whenever that pin exists; ARCH.md sec 7 ignores indexes >= 16.
    So out_pin=14 drives pin 15 (the highest pin), out_pin=0 drives pin 1, and
    out_pin=15 drives none (covered by the out-of-range test). ovr_mask must
    claim both pins and ovr_val[out_pin+1] must be ~ovr_val[out_pin].
    Provenance: generated fault g034 (pin 15 left undriven by diff)."""
    await setup(dut)
    for out_pin in (0, 13, 14):
        cfg = make_cfg(out_pin=out_pin, tx_en=1, diff=1, idle=1, linecode=LC_NRZ)
        await scfg(dut, 0, cfg)
        await sper(dut, 0, make_period(4, 0))
        mask = await read_word(dut, "ovr_mask")
        assert mask == (1 << out_pin) | (1 << (out_pin + 1)), \
            f"out_pin={out_pin}: ovr_mask={mask:#06x}"
        val = int(dut.ovr_val.value)
        assert (val >> (out_pin + 1)) & 1 == 1 - ((val >> out_pin) & 1), \
            f"out_pin={out_pin}: diff pin not the complement, ovr_val={val:#06x}"
        await sstop(dut, 0)


@cocotb.test()
async def test_j_non_reading_serializer_ops_return_zero(dut):
    """ISA.md 2 (unused fields): every unit op writes its read data u_rd to rd;
    "with a non-zero rd it writes that register: 0 for the TIO, SER and SYS
    ops" other than the ones that return data (SIN, SSTAT). So SCFG, SPER,
    SSTART, SOUT, SSTOP and the undefined sub-op 7 must return 0 on u_rd, for
    both units. Provenance: generated fault g085 (default u_rd 1)."""
    from ser_util import OP_SER, unit_op, SUB_SCFG, SUB_SPER, SUB_SSTART, SUB_SOUT, SUB_SSTOP
    await setup(dut)
    for unit in (0, 1):
        cfg = make_cfg(out_pin=3 + unit, tx_en=1, linecode=LC_NRZ)
        rd, _, _ = await unit_op(dut, OP_SER, sub=SUB_SCFG, f=unit, a=cfg)
        assert rd == 0, f"SCFG u{unit}: u_rd={rd:#x}"
        rd, _, _ = await unit_op(dut, OP_SER, sub=SUB_SPER, f=unit, a=make_period(8, 0))
        assert rd == 0, f"SPER u{unit}: u_rd={rd:#x}"
        t0 = (int(dut.time_q.value) + 50) & MASK32
        rd, _, _ = await unit_op(dut, OP_SER, sub=SUB_SSTART, f=unit, a=t0)
        assert rd == 0, f"SSTART u{unit}: u_rd={rd:#x}"
        rd, _, _ = await unit_op(dut, OP_SER, sub=SUB_SOUT, f=unit, a=0x5A, imm=7)
        assert rd == 0, f"SOUT u{unit}: u_rd={rd:#x}"
        rd, _, _ = await unit_op(dut, OP_SER, sub=7, f=unit)
        assert rd == 0, f"undefined sub-op 7 u{unit}: u_rd={rd:#x}"
        rd, _, _ = await unit_op(dut, OP_SER, sub=SUB_SSTOP, f=unit)
        assert rd == 0, f"SSTOP u{unit}: u_rd={rd:#x}"


@cocotb.test()
async def test_k_units_start_and_stop_separately(dut):
    """ISA.md sec 4.7: SSTART and SSTOP act on the serializer the f bit
    selects. Neither runs after reset; starting unit 0 leaves unit 1 stopped;
    unit 1 runs after its own SSTART and stays stopped after its own SSTOP,
    while unit 0 keeps running.
    Provenance: generated fault g086 of the second draw (serializer 1's start
    write enable forced to 1)."""
    await setup(dut)
    assert stbit(await sstat(dut, 0), ST_RUNNING) == 0
    assert stbit(await sstat(dut, 1), ST_RUNNING) == 0, "unit 1 runs after reset"

    for unit in (0, 1):
        await scfg(dut, unit, make_cfg(out_pin=3 + unit, tx_en=1, linecode=LC_NRZ))
        await sper(dut, unit, make_period(10, 0))
    await sstart(dut, 0, (int(dut.time_q.value) + 20) & MASK32)
    assert stbit(await sstat(dut, 0), ST_RUNNING) == 1
    assert stbit(await sstat(dut, 1), ST_RUNNING) == 0, "SSTART of unit 0 started unit 1"

    await sstart(dut, 1, (int(dut.time_q.value) + 20) & MASK32)
    assert stbit(await sstat(dut, 1), ST_RUNNING) == 1
    await sstop(dut, 1)
    await wait_cycles(dut, 4)
    assert stbit(await sstat(dut, 1), ST_RUNNING) == 0, "unit 1 runs again after its SSTOP"
    assert stbit(await sstat(dut, 0), ST_RUNNING) == 1, "SSTOP of unit 1 stopped unit 0"


@cocotb.test()
async def test_m_period_top_integer_bit_is_used(dut):
    """ISA.md sec 4.7: the period is 24.8 fixed point, so its integer part
    has 24 bits. With a period of 2**23 + 16 cycles the first bit of a word
    must still be on the pin 400 cycles after its start, and no bit may have
    been consumed; a design that drops the top integer bit shows the second
    bit after 16 cycles. The full cell (8.4 million cycles) is not simulated.
    Provenance: generated fault g030 of the second draw (period_q[31:8] read
    as period_q[30:8] in the boundary adder)."""
    await setup(dut)
    await scfg(dut, 0, make_cfg(out_pin=3, tx_en=1, linecode=LC_NRZ, idle=0))
    await sper(dut, 0, make_period((1 << 23) + 16, 0))
    t0 = (int(dut.time_q.value) + 20) & MASK32
    await sout(dut, 0, 0b01, 1)            # two bits, LSB first: 1 then 0
    await sstart(dut, 0, t0)
    await wait_until_time(dut, t0 + 4)
    left = st_tx_bits_left(await sstat(dut, 0))
    for _ in range(200):
        assert await read_bit(dut, "ovr_val", 3) == 1, "the first bit left the pin before its cell ended"
        await wait_cycles(dut, 1)
    assert st_tx_bits_left(await sstat(dut, 0)) == left, "a bit was consumed before the first cell ended"
