"""The v0.1.5 spec clarifications on the ISS (ISA.md 1.2, 1.4, 1.5, 4.7; CHANGELOG.md): the
programs of errata_v015.py give the values the RTL gives (recorded in EXPECT from the
co-simulation harness, test/system/test_errata_v015.py runs the same cases on the RTL),
and those values show the rules the text now states. Nothing here is an ISS-vs-RTL finding:
the ISS matched the RTL on every case."""

import pytest

from tools.tempo import asm, iss
from tools.tempo.tests.errata_v015 import CASES, DATA_BASE, EXPECT, STIM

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


def run_with_stimulus(m, schedule):
    """test/cosim/stimulus.iss_run_schedule: an event (t, pin, level) is applied before the
    cycle whose TIME is t is stepped."""
    i = 0
    for _ in range(100_000):
        if all(th.halted or not th.run for th in m.threads):
            return
        while i < len(schedule) and schedule[i][0] <= m.time:
            m.set_input(schedule[i][1], schedule[i][2])
            i += 1
        m.step_cycle()
    raise AssertionError("did not halt")


def measured(name):
    """The values the case records, as test_errata_v015.measured gives them for the RTL."""
    src, pins = next((s, p) for n, s, p in CASES if n == name)
    m = cosim_boot(src)
    if name in STIM:
        run_with_stimulus(m, STIM[name])
    else:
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


# ---- the follow-up questions of 2026-11-11 (CHANGELOG.md, v0.1.5): same cases, same recorded values ----

LEVEL = 0x300000            # RDSTAT bits 21:20, the timed-output fill level


def test_stamp_2p31_minus_1_behind_is_late_but_held():
    """tempo_tio.v: a stamp 2^31 - 1 behind the push cycle T is reached in T (LATE set) but is
    2^31 behind in T+1, where signed(TIME - stamp) is negative: toq_fire does not see it, and the
    entry stays queued until TIME comes round to the stamp. 2^31 - 2 and 2^31 - 3 behind fire in
    T+1 (pad in T+2). Push cycle T = r1 + 8 (rdtime; lui; add; addi; setpt)."""
    d, ev = EXPECT["far"]["data"], EXPECT["far"]["events"]
    for n in (0, 1):                                    # deltas 11 and 10: 2^31 - 3, 2^31 - 2 behind
        r1, r4 = d[2 * n:2 * n + 2]
        assert r4 & LATE and r4 & LEVEL == 0, n
        assert ev[n] == [r1 + 8 + 2, 10 + n, 1], n
    r1, r4 = d[4:6]                                     # delta 9: 2^31 - 1 behind
    assert r4 & LATE and r4 & LEVEL == 0x100000         # LATE set, the entry still queued
    assert [e[1] for e in ev] == [10, 11]               # and pin 12 never changed
    r1, r4 = EXPECT["far_ahead"]["data"]                # delta 8: 2^31 ahead: not late, held
    assert r4 & LATE == 0 and r4 & LEVEL == 0x100000 and EXPECT["far_ahead"]["events"] == []


def test_immediate_pin_write_shows_on_the_pad_in_the_next_cycle():
    """tempo_tio.v: pad = pin_drive, combinational from pout_r, which an immediate write loads at
    the end of its execute cycle e = r1 + 2: the pad shows it from e + 1."""
    d, ev = EXPECT["imm"]["data"], EXPECT["imm"]["events"]
    assert ev == [[d[0] + 3, 10, 1], [d[1] + 3, 10, 0]]     # the clrp executes in r2 + 2


def test_timed_write_pad_to_pad_is_k_plus_3():
    """An input edge applied in the cycle whose TIME is c is stamped c + 2 (the 2-flop
    synchronizer); a SETPT at stamp + K shows on the pad from stamp + K + 1: K + 3 clock edges
    after the input pad changed (STIM applies the edge in cycle c)."""
    for c in (60, 61):
        for k in (7, 20):
            name = f"pad_{c}_k{k}"
            assert STIM[name] == [(c, 19, 1)]
            assert EXPECT[name]["data"][0] == c + 2
            assert EXPECT[name]["events"] == [[c + k + 3, 10, 1]]


@pytest.mark.parametrize("per", [0x080, 0x100, 0x180, 0x1E6, 0x200])
def test_serializer_period_below_2_is_used_as_written(per):
    """tempo_ser.v uses SPER as written: bit k of 0x55, 0xaa (8 bits each, LSB first) is processed
    at max(T_k, previous + 1) with T_k = t0 + floor(k * period), one boundary per cycle at the most,
    and shows on the pad one cycle later (a period of 0.5 gives the waveform of 1.0); the boundary after
    the last bit finds no word and takes the idle level."""
    t0 = EXPECT[f"tx_{per:#x}"]["data"][0]
    assert EXPECT[f"tx_{per:#x}"]["data"][1] == EXPECT["tx_0x200"]["data"][1]   # SSTAT: the same as at 2.0
    p256 = per
    cycle, level, edges = -1, 0, []
    for k, bit in enumerate([(0x55 >> i) & 1 for i in range(8)] + [(0xAA >> i) & 1 for i in range(8)] + [0]):     # [0]: idle
        cycle = max(cycle + 1, t0 + (k * p256) // 256)
        if bit != level:
            edges.append([cycle + 1, 10, bit])
            level = bit
    assert EXPECT[f"tx_{per:#x}"]["events"] == edges


@pytest.mark.parametrize("per", [0x100, 0x180, 0x1E6, 0x200])
def test_receiver_below_2_decodes_an_aligned_stream(per):
    """SER1 receiving the pad on pin 2, its timeline 3 cycles after the sender's (the receive
    path adds 3 cycles to the transmitter's event) reads 0x55 at every period down to 1.0."""
    assert EXPECT[f"rx_{per:#x}_d3"]["data"][1] == 0x55


def test_one_watcher_holds_one_pending_event():
    """Two rising edges S cycles apart on pin 19 (one cycle wide each), the second wait timing out
    at TIME 300: WATCH + two WAITE catch both edges for S >= 3 and, depending on the slot phase
    of the first edge, for S = 2 (edge in 60) or not (edge in 61: the second edge finds the first
    still pending, so it is lost and `overrun` is set); two re-armed WAITP catch both for S >= 5,
    for S = 4 in one phase (edge in 60) and not for S = 2, 3. RDSTAT bit 1 is TO, bit 4 overrun."""
    caught = {("watch", 60): {2, 3, 4, 5}, ("watch", 61): {3, 4, 5},
              ("waitp", 60): {4, 5}, ("waitp", 61): {5}}
    for (kind, c), good in caught.items():
        for s in (2, 3, 4, 5):
            d = EXPECT[f"two_{kind}_{c}_s{s}"]["data"]
            if s in good:
                assert d == [c + 2, c + 2 + s], (kind, c, s)           # both stamps, TO clear
            else:
                assert d[0] == c + 2 and d[2] & 2, (kind, c, s)         # second wait timed out
                assert bool(d[2] & 16) == (kind == "watch"), (kind, c, s)   # overrun only if the watcher was armed
