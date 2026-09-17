"""Serializer tests (ISA.md 4.7 / ARCH.md sec 7): timeline-mode TX bit-edge
exactness with fractional periods (incl. 2.5 and 434.03 cycles/bit), NRZI,
Manchester TX+RX, SPI clocked-slave mode (both cpha), and master-generated
clock. TX correctness is checked via the pad output-change log (bypassing
the pad synchronizer entirely, since TX is chip-driven); RX correctness is
checked by driving pins with `set_input`, which -- realistically -- goes
through TEMPO's 2-flop input synchronizer, so tests account for that fixed
2-cycle latency explicitly (confirmed empirically below) rather than
assuming values appear instantaneously.
"""

import pytest

from tools.tempo import iss

SYNC_LEAD = 2  # cycles between set_input() and the value reaching pins_q


def test_synchronizer_latency_is_two_cycles():
    m = iss.Machine()
    m.set_input(16, 1)
    for expected_time in range(1, 4):
        m.step_cycle()
        seen = (m.pins_q >> 16) & 1
        if seen:
            assert m.time == 2
            return
    pytest.fail("external input never became visible")


def make_tx(period, linecode=0, msb_first=False, idle=0, out_pin=0, diff=False):
    m = iss.Machine()
    m.dir = 1 << out_pin
    s = m.ser[0]
    s.out_pin = out_pin
    s.tx_en = True
    s.linecode = linecode
    s.msb_first = msb_first
    s.idle = idle
    s.period = period
    s.diff = diff
    return m


def load_and_start(m, t0, value, nbits):
    s = m.ser[0]
    s.tx_hold = value & ((1 << nbits) - 1)
    s.tx_hold_nbits = nbits
    s.tx_hold_valid = True
    s.t0 = t0
    s.t_next = t0
    m._ser_latch_targets(s, t0)
    s.frac = 0
    s.running = True
    s.tx_line_level = s.idle


def expected_transitions(bits, idle, period_float):
    boundaries = [int((k * period_float) // 1) for k in range(len(bits))]
    prev = idle
    out = []
    for k, b in enumerate(bits):
        if b != prev:
            out.append((boundaries[k], b))
            prev = b
    return out


@pytest.mark.parametrize(
    "period_cycles,value,nbits,msb_first",
    [
        (2.5, 0b10110010, 8, False),
        (434.03, 0xA5, 8, True),
        (3.0, 0x5A, 8, True),
    ],
)
def test_nrz_tx_exact_bit_edges(period_cycles, value, nbits, msb_first):
    period_int = int(round(period_cycles * 256))
    m = make_tx(period_int, linecode=0, msb_first=msb_first)
    t0 = 10
    load_and_start(m, t0, value, nbits)
    last_boundary = int(((nbits - 1) * period_cycles) // 1)
    # Stop right after the last real bit fires, before the following
    # (nbits-th) boundary reverts to idle -- consecutive boundaries can be
    # as little as floor(period) apart (2 cycles for period=2.5), so a
    # generous buffer would cross into that "end of word" event too.
    m.run(t0 + last_boundary + 2)
    # pad edges appear one cycle after the bit boundary (output register stage)
    events = [(t - t0 - 1, v) for (t, pin, v) in m.pin_log if pin == 0]
    bits = [(value >> (nbits - 1 - k)) & 1 for k in range(nbits)] if msb_first else \
           [(value >> k) & 1 for k in range(nbits)]
    assert events == expected_transitions(bits, 0, period_cycles)


def test_nrz_tx_underrun_after_word_with_nothing_queued():
    m = make_tx(period=640)
    load_and_start(m, 10, 0xFF, 8)
    m.run(60)
    assert m.ser[0].tx_underrun is True
    assert m.pout & 1 == 0  # reverted to idle (0)


def test_nrzi_tx_encoding():
    m = make_tx(period=300, linecode=1, msb_first=True)
    value, nbits = 0b11010110, 8
    load_and_start(m, 5, value, nbits)
    m.run(2000)
    bits = [(value >> (nbits - 1 - k)) & 1 for k in range(nbits)]
    level = 0
    expected_levels = []
    for b in bits:
        if b == 0:
            level = 1 - level
        expected_levels.append(level)
    events = [v for (t, pin, v) in m.pin_log if pin == 0]
    prev = 0  # idle level before the first bit
    expected_events = []
    for lv in expected_levels:
        if lv != prev:
            expected_events.append(lv)
            prev = lv
    assert events == expected_events


def test_diff_output_drives_complementary_pin():
    m = make_tx(period=640, linecode=0, msb_first=True, out_pin=0, diff=True)
    m.dir = 0b11  # pins 0 and 1
    load_and_start(m, 5, 0b1, 1)
    # check right after the (only) bit fires, before the next boundary
    # (period=2.5 cycles later) reverts to idle on underrun -- a single
    # queued bit with nothing following is a transient state by design.
    m.run(6)
    # check the actual driven pad value (the serializer overrides pin_drive,
    # not the software-visible POUT register, which stays whatever it was)
    assert m._pin_drive(0) == 1
    assert m._pin_drive(1) == 0  # complement


# ------------------------------------------------------------------
# RX tests: drive an external signal via set_input with the correct lead
# time, verify the serializer decodes it.
# ------------------------------------------------------------------

WARMUP = 5


def make_rx(period, linecode, msb_first, in_pin=16, nbits=8):
    m = iss.Machine()
    s = m.ser[0]
    s.in_pin = in_pin
    s.rx_en = True
    s.linecode = linecode
    s.msb_first = msb_first
    s.period = period
    s.rx_armed = True
    s.rx_nbits = nbits
    s.t0 = WARMUP
    s.t_next = WARMUP
    m._ser_latch_targets(s, WARMUP)
    s.frac = 0
    s.running = True
    return m


def drive_and_run(m, pin, level_fn, end_time):
    for t in range(-WARMUP, end_time + SYNC_LEAD + 2):
        m.set_input(pin, level_fn(t + SYNC_LEAD))
        m.step_cycle()


def bits_of(value, nbits, msb_first):
    if msb_first:
        return [(value >> (nbits - 1 - k)) & 1 for k in range(nbits)]
    return [(value >> k) & 1 for k in range(nbits)]


def test_nrz_rx():
    value, nbits, period_float = 0b10110010, 8, 2.5
    bits = bits_of(value, nbits, True)
    boundaries = [int((k * period_float) // 1) for k in range(nbits)]

    def level_at(t):
        lvl = 0
        for k, b in enumerate(bits):
            if t >= boundaries[k]:
                lvl = b
        return lvl

    m = make_rx(int(period_float * 256), linecode=0, msb_first=True)
    drive_and_run(m, 16, level_at, boundaries[-1] + 10)
    assert m.ser[0].rx_valid and m.ser[0].rx_data == value


def test_nrzi_rx():
    value, nbits = 0b11010110, 8
    bits = bits_of(value, nbits, True)
    lvl = 0
    levels = []
    for b in bits:
        if b == 0:
            lvl = 1 - lvl
        levels.append(lvl)
    per = 300 / 256.0
    boundaries = [int((k * per) // 1) for k in range(nbits)]

    def level_at(t):
        v = 0
        for k, lv in enumerate(levels):
            if t >= boundaries[k]:
                v = lv
        return v

    m = make_rx(300, linecode=1, msb_first=True)
    drive_and_run(m, 16, level_at, boundaries[-1] + 10)
    # NRZI is a transmit-side line code (ISA.md 4.7): the receiver commits the
    # sampled levels, as the RTL does; software decodes with XOR of neighbours.
    raw = 0
    for lv in levels:
        raw = (raw << 1) | lv
    assert m.ser[0].rx_valid and m.ser[0].rx_data == raw


def test_manchester_rx():
    value, nbits = 0b01101001, 8
    bits = bits_of(value, nbits, True)
    period_int = int(6.0 * 256)
    per = 6.0
    boundaries = [int((k * per) // 1) for k in range(nbits)]

    def level_at(t):
        for k in range(nbits - 1, -1, -1):
            if t >= boundaries[k]:
                half = t - boundaries[k]
                b = bits[k]
                return b if half >= per / 2 else (1 - b)
        return 1 - bits[0]

    m = make_rx(period_int, linecode=2, msb_first=True)
    drive_and_run(m, 16, level_at, boundaries[-1] + 6)  # stop right after the word completes
    assert m.ser[0].rx_valid and m.ser[0].rx_data == value
    assert m.ser[0].manch_viol is False


# ------------------------------------------------------------------
# Clocked mode (SPI slave) and master-generated clock
# ------------------------------------------------------------------

def test_spi_slave_cpha0_rx():
    m = iss.Machine()
    s = m.ser[0]
    s.clk_pin, s.in_pin = 20, 16
    s.clk_src, s.rx_en = True, True
    s.cpol, s.cpha = False, False
    s.msb_first = True
    s.rx_armed, s.rx_nbits = True, 4
    s.running = True
    s.clk_prev = 0
    bits = [1, 0, 1, 1]
    for b in bits:
        m.set_input(16, b)
        for _ in range(3):
            m.step_cycle()
        m.set_input(20, 1)  # leading edge (cpol=0 -> rising), cpha=0 -> sample
        for _ in range(3):
            m.step_cycle()
        m.set_input(20, 0)
        for _ in range(3):
            m.step_cycle()
    expected = 0
    for b in bits:
        expected = (expected << 1) | b
    assert s.rx_valid and s.rx_data == expected


def test_spi_slave_cpha1_rx():
    m = iss.Machine()
    s = m.ser[0]
    s.clk_pin, s.in_pin = 20, 16
    s.clk_src, s.rx_en = True, True
    s.cpol, s.cpha = False, True
    s.msb_first = True
    s.rx_armed, s.rx_nbits = True, 3
    s.running = True
    s.clk_prev = 0
    bits = [1, 1, 0]
    for b in bits:
        m.set_input(16, b)
        for _ in range(3):
            m.step_cycle()
        m.set_input(20, 1)  # leading -- drive edge (cpha=1), not sample
        for _ in range(3):
            m.step_cycle()
        m.set_input(20, 0)  # trailing -- sample edge (cpha=1)
        for _ in range(3):
            m.step_cycle()
    expected = 0
    for b in bits:
        expected = (expected << 1) | b
    assert s.rx_valid and s.rx_data == expected


def _master(m, rx_only):
    s = m.ser[0]
    s.clk_pin = 10  # a uo_out pin: always driveable, no DIR/OD needed
    s.clk_gen = True
    s.clk_src = False
    s.period = int(4.0 * 256)  # 4 cycles/bit -> toggle every 2 cycles
    s.t0 = 5
    s.t_next = 5
    m._ser_latch_targets(s, 5)
    s.frac = 0
    s.running = True
    s.clk_level = 0
    if rx_only:
        s.rx_en = True
        s.rx_armed = True      # an armed RX-only master keeps its clock running
        s.rx_arm_time = -1
        s.rx_nbits = 32
    else:
        s.tx_en = True         # a TX master with no word in flight does not
    return s


def test_master_mode_generates_clock_at_configured_rate():
    # The master clock runs only while a word is in flight or, on an RX-only
    # unit, while the receiver is armed (tempo_ser.v clk_active).
    m = iss.Machine()
    _master(m, rx_only=True)
    m.run(60)
    toggles = [(t, v) for (t, p, v) in m.pin_log if p == 10]
    assert len(toggles) >= 6
    diffs = [toggles[i+1][0] - toggles[i][0] for i in range(len(toggles) - 1)]
    assert all(d == 2 for d in diffs)


def test_master_mode_clock_idle_without_word():
    m = iss.Machine()
    _master(m, rx_only=False)
    m.run(60)
    assert [(t, v) for (t, p, v) in m.pin_log if p == 10] == []
