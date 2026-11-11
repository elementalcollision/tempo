"""The v0.1.5 spec clarifications on the ISS (ISA.md 1.2, 1.4, 1.5, 4.7; CHANGELOG.md): the
programs of errata_v015.py give the values the RTL gives (recorded in EXPECT from the
co-simulation harness, test/system/test_errata_v015.py runs the same cases on the RTL),
and those values show the rules the text now states. Nothing here is an ISS-vs-RTL finding:
the ISS matched the RTL on every case."""

import pytest

from tools.tempo import asm, iss
from tools.tempo.tests.errata_v015 import CASES, DATA_BASE, EXPECT

RUN_WORD = 1 | (1 << 16)
CSR_CTRL = 0x02


def cosim_boot(src):
    """cosim.common.iss_machine(words, [], 0): loaded and started, not run."""
    m = iss.Machine()
    m.load_words(asm.assemble(src))
    for i in range(19, 24):
        m.set_input(i, 0)
    m.set_input(16, 0)
    m.set_input(17, 1)          # ui[1] = CS_n, idle high
    m.set_input(18, 0)
    m.write_csr(CSR_CTRL, RUN_WORD)
    m.align_start(0)
    return m


def measured(name):
    """The values the case records, as test_errata_v015.measured gives them for the RTL."""
    src, pins = next((s, p) for n, s, p in CASES if n == name)
    m = cosim_boot(src)
    assert m.run_until_halted(100_000)
    m.run(2)
    data = [m.read_word((DATA_BASE + i) * 4) for i in range(256)]
    while data and data[-1] == 0:
        data.pop()
    events = [[t, p, v] for (t, p, v) in sorted(m.pin_log) if p in pins and t > 0]
    return {"data": data, "events": events}


@pytest.mark.parametrize("name", [c[0] for c in CASES])
def test_case_gives_the_rtl_values(name):
    assert measured(name) == EXPECT[name]


# ---- the rules, read off the recorded values -------------------------------------------
# Every program is `rdtime r1; addi r2, r1, K; <op> ... r2`: the op executes in cycle T =
# r1 + 4, so K - 4 is the stamp's distance from TIME in the push (arm) cycle.

LATE = 4                    # RDSTAT bit 2


def test_timed_output_late_iff_stamp_reached_in_the_push_cycle():
    """tempo_tio.v: toq_late_set = toq_push_accept && reached(time_q, toq_push_time), set
    into late_r. A stamp equal to TIME in the push cycle is late; one cycle later is not."""
    for name, ks in (("outt", (-100, 0, 3, 4, 5, 6)), ("setpt", (3, 4, 5)), ("clrpt", (3, 4, 5))):
        d = EXPECT[name]["data"] + [0] * 12
        for n, k in enumerate(ks):
            assert d[2 * n + 1] & LATE == (LATE if k <= 4 else 0), (name, k)


def test_timed_output_pin_changes_at_the_later_of_push_plus_2_and_stamp_plus_1():
    """tempo_tio.v: toq_fire reads registered state only, so an entry fires in the cycle
    after its push at the earliest, and the POUT register shows it one cycle after the
    fire cycle: late and on-time-by-one entries change the pad in the same cycle."""
    rows = (("outt", (-100, 0, 3, 4, 5, 6)), ("setpt", (3, 4, 5)), ("clrpt", (3, 4, 5)))
    for name, ks in rows:
        d = EXPECT[name]["data"]
        edges = [e for e in EXPECT[name]["events"] if e[0] > 4]
        for n, k in enumerate(ks):
            r1 = d[2 * n]
            push, stamp = r1 + 4, r1 + k
            assert edges[n][0] == max(push + 2, stamp + 1), (name, k)


def test_int_late_iff_stamp_reached_in_the_arm_cycle():
    """tempo_tio.v: int_late_set = int_arm && reached(time_q, u_a), set into late_r. The
    sample is taken in cycle max(arm + 1, stamp) and the INT completes at the first execute
    turn after that cycle."""
    d = EXPECT["int"]["data"]
    for n, k in enumerate((-100, 0, 3, 4, 5, 6, 8)):
        r1, r4, r5 = d[3 * n:3 * n + 3]
        assert r4 & LATE == (LATE if k <= 4 else 0), k
        capture = r1 + max(5, k)
        turn = capture + 1 if (capture + 1 - r1) % 2 == 0 else capture + 2
        assert r5 == turn + 4, k


def test_waitt_never_sets_late_and_returns_at_its_first_turn_at_or_after_the_stamp():
    """tempo_tio.v: late_r has no WAITT term; the wait completes in the first execute turn
    (r1 + 2, + 4, ...) whose TIME has reached the stamp: a stamp already reached, or equal to
    TIME in the first attempt's cycle, completes that attempt."""
    d = EXPECT["waitt"]["data"]
    for n, k in enumerate((-100, 0, 2, 3, 4, 5, 6, 10)):
        r1, r4, r5 = d[3 * n:3 * n + 3]
        assert r4 == 0, k
        turn = r1 + 2
        while turn < r1 + k:
            turn += 2
        assert r5 == turn + 4, k


def test_sstart_in_the_past_sends_a_burst_and_never_sets_late():
    """tempo_ser.v: bnd_ev = tl_gate && !bnd_diff[31] (a >= compare) and t_next_q advances
    by one period per boundary, so a t0 behind TIME gives one boundary per cycle until the
    timeline has caught up; bit k is on the pad one cycle after its boundary is processed,
    in cycle max(T_k, previous boundary + 1), the first one no earlier than the cycle after
    the SSTART. tempo_tio.v's late_r has no serializer term and the serializer block has no
    flag output (u_flag_we = 0)."""
    d = EXPECT["sstart"]["data"]
    edges = EXPECT["sstart"]["events"]
    scenarios = ((40, 8), (0, 8), (-4, 8), (-20, 8), (-1000, 8), (-20, 2), (-1000, 2))
    for i, (k, period) in enumerate(scenarios):
        t0, rdstat, _, rdstat_end, _ = d[5 * i:5 * i + 5]
        assert rdstat == 0 and rdstat_end == 0, (k, "LATE")
        t0 -= 1 << 32 if t0 >> 31 else 0                # a negative t0 is stored as 2^32 - n
        cycle = (t0 - k + 4) + 1                      # the cycle after the SSTART executes
        for bit in range(8):
            cycle = max(cycle, t0 + bit * period)     # 8.0 and 2.0 have no fraction
            assert edges[8 * i + bit] == [cycle + 1, 10, 1 - bit % 2], (k, bit)
            cycle += 1
    assert [e[0] for e in edges[-8:]] == list(range(1279, 1287))     # far in the past: 1 per cycle


def test_serializer_level_is_not_in_pins_on_pin_10_and_is_on_pin_2_three_cycles_later():
    """tempo_tio.v: pins_q = {ui_sync1, pout_r[15:8], uio_sync1}, so pin 10 shows POUT and
    pin 2 the pad through two flops; pin_drive (the pad) takes the serializer override."""
    d10 = EXPECT["pin10"]["data"]
    t0, evt, to = d10[:3]
    assert (evt, to) == (t0 + 100, 2)                  # the watcher on pin 10 never fires: timeout
    assert d10[4:15:2] == [0] * 6                      # INT stamped t0 .. t0 + 5: bit 10 clear
    assert d10[16:21:2] == [0] * 3                     # a receiver on pin 10 reads 0s
    assert d10[21] == 0x400                            # the control: setp 0x400 is in PINS at once
    assert EXPECT["pin10"]["events"][0] == [t0 + 1, 10, 1]      # the pad does change, at t0 + 1
    d2 = EXPECT["pin2"]["data"]
    t0, evt, to = d2[:3]
    assert (evt, to) == (t0 + 3, 0)                    # the watcher: pad edge at t0 + 1, PINS at t0 + 3
    assert d2[4:15:2] == [0, 0, 0, 4, 4, 4]            # INT stamped t0 + d: set from d = 3
    assert d2[16:21:2] == [0xAA, 0x55, 0x55]           # a receiver: SER1 d = 2, 3, 4 after SER0
