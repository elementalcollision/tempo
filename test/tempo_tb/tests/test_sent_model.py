"""Self-tests of the SAE J2716 SENT peer model (tempo_tb/models/sent.py): no TEMPO, no ISS, no cocotb.  The model is written from
the application notes listed in its docstring, so these tests pin it to the printed facts before any firmware is judged by it:
every constant is checked against the fact text it comes from (T01, the facts re-typed below and parsed by this file), the CRC is
checked against a long-division oracle written separately here (T02..T06), encode -> ideal edges -> decode round trips cover
random messages (T10..T12), every limit is probed from both sides (T13..T22), the decoder resynchronises after errors (T24, T25),
never raises on a waveform (T29), and the last test (T32) runs source-mutated copies of the model through the same checks: a
model that cannot fail proves nothing.

Structure: every check is a function c_*(S) that takes the model MODULE; the pytest tests call it with the real module and T32
calls the whole BATTERY with mutated copies.  The CRC oracle uses its own constants (generator, seed) typed in this file.
"""

from __future__ import annotations

import ast
import itertools
import random
import re
import sys
import types
from pathlib import Path

import pytest

from tempo_tb.models import sent as S

# ---------------------------------------------------------------------------------------------------------------------
# Facts as the brief states them, with their sources, and a small parser of this file (T01)
# ---------------------------------------------------------------------------------------------------------------------

FACTS = {
    "sync":       ("A F T", "calibration/synchronisation pulse of 56 ticks"),
    "low":        ("F A",   "every pulse remains low for five or more unit times, typically 5 ticks"),
    "nibble":     ("A F",   "a nibble pulse is 12 + value ticks, value 0..15, 12..27 ticks"),
    "count":      ("A F",   "up to six data nibbles"),
    "tick":       ("W P",   "clock tick 3 to 90 us nominal"),
    "tick_2008":  ("F",     "clock tick 3 to 10 us nominal"),
    "tol":        ("F T",   "transmitter clock tolerance +/-20 %"),
    "tol_alt":    ("T",     "transmitter clock tolerance +/-25 %"),
    "succ":       ("T",     "a change greater than 1/64 between two successive calibration pulses"),
    "poly":       ("A F",   "polynomial x^4+x^3+x^2+1"),
    "seed":       ("A F",   "seed 0101"),
    "pause_min":  ("A",     "pause pulse of at least 12 ticks"),
    "pause_max":  ("ST",    "pause of at most 768 ticks"),
    "clock":      ("TEMPO", "50 MHz clock"),
}
_WORDS = {"five": 5, "six": 6}


def fact(key: str) -> str:
    return FACTS[key][1]


def parse_facts() -> dict:
    out = {}
    out["sync"] = int(re.search(r"(\d+) ticks", fact("sync")).group(1))
    out["low"] = _WORDS[re.search(r"low for (\w+) or more", fact("low")).group(1)]
    base, vmax, lo, hi = re.search(r"(\d+) \+ value ticks, value 0\.\.(\d+), (\d+)\.\.(\d+) ticks", fact("nibble")).groups()
    out["nibble"] = (int(base), int(vmax), int(lo), int(hi))
    out["count"] = _WORDS[re.search(r"up to (\w+) data nibbles", fact("count")).group(1)]
    out["tick"] = tuple(int(x) * 1e-6 for x in re.search(r"(\d+) to (\d+) us", fact("tick")).groups())
    out["tick_2008"] = tuple(int(x) * 1e-6 for x in re.search(r"(\d+) to (\d+) us", fact("tick_2008")).groups())
    out["tol"] = int(re.search(r"\+/-(\d+) %", fact("tol")).group(1)) / 100
    out["tol_alt"] = int(re.search(r"\+/-(\d+) %", fact("tol_alt")).group(1)) / 100
    num, den = re.search(r"greater than (\d+)/(\d+)", fact("succ")).groups()
    out["succ"] = int(num) / int(den)
    exps = [int(e) for e in re.findall(r"x\^(\d+)", fact("poly"))] + ([0] if fact("poly").endswith("+1") else [])
    out["poly"] = sum(1 << e for e in exps)
    out["seed"] = int(re.search(r"seed ([01]{4})", fact("seed")).group(1), 2)
    out["pause_min"] = int(re.search(r"at least (\d+) ticks", fact("pause_min")).group(1))
    out["pause_max"] = int(re.search(r"at most (\d+) ticks", fact("pause_max")).group(1))
    out["clock"] = int(re.search(r"(\d+) MHz", fact("clock")).group(1)) * 1_000_000
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Independent CRC oracle: plain integer long division over GF(2), own constants
# ---------------------------------------------------------------------------------------------------------------------

ORACLE_G = 0b11101          # x^4 + x^3 + x^2 + 1
ORACLE_SEED = 0b0101


def gf2_mod(value: int, g: int) -> int:
    """Remainder of the GF(2) polynomial `value` divided by `g`, by schoolbook long division."""
    while value.bit_length() >= g.bit_length():
        value ^= g << (value.bit_length() - g.bit_length())
    return value


def oracle_crc(nibbles, method: str) -> int:
    """(seed * x^(4n) + D(x)) mod G, D = the nibbles written side by side; "recommended" appends one zero nibble first."""
    nibs = list(nibbles) + ([0] if method == "recommended" else [])
    d = 0
    for n in nibs:
        d = (d << 4) | n
    return gf2_mod((ORACLE_SEED << (4 * len(nibs))) ^ d, ORACLE_G)


# ---------------------------------------------------------------------------------------------------------------------
# Waveform helpers
# ---------------------------------------------------------------------------------------------------------------------

def chain(M, parts):
    """Edges of consecutive pulse lists [(pulses, tick), ...]; each part starts where the previous one ends."""
    edges, t = [], 0.0
    for k, (pulses, tick) in enumerate(parts):
        edges += M.ideal_edges(pulses, tick=tick, t0=t, final_fall=(k == len(parts) - 1))
        t += tick * sum(pulses)
    return edges


def shift_pulse_start(edges, k, dx):
    """Move fall k and its rise by dx cycles: pulse k-1 grows by dx and pulse k shrinks by dx (its low is kept)."""
    out = list(edges)
    out[2 * k] = (out[2 * k][0] + dx, 0)
    out[2 * k + 1] = (out[2 * k + 1][0] + dx, 1)
    return out


def good(M, n=2, status=3, method="recommended", pause=None):
    return M.message_ticks(status, list(range(1, n + 1)), method=method, pause=pause)


def dec(M, edges, n=2, nominal=200, **kw):
    return M.decode(edges, n_data=n, tick_nominal=nominal, **kw)


def random_message(M, rng, n=None, method=None, pause=None):
    n = n or rng.randint(1, 6)
    method = method or rng.choice(M.METHODS)
    return (rng.randint(0, 15), [rng.randint(0, 15) for _ in range(n)], method, pause)


# ---------------------------------------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------------------------------------

def c_constants(M):
    f = parse_facts()
    assert M.SYNC_TICKS == f["sync"] == 56
    assert M.LOW_MIN_TICKS == f["low"] == 5
    assert (M.NIBBLE_BASE, M.NIBBLE_MAX_VALUE) == f["nibble"][:2] == (12, 15)
    assert (f["nibble"][2], f["nibble"][3]) == (M.NIBBLE_BASE, M.NIBBLE_BASE + M.NIBBLE_MAX_VALUE) == (12, 27)
    assert M.DATA_NIBBLES_MAX == f["count"] == 6
    assert (M.TICK_MIN_S, M.TICK_MAX_S) == pytest.approx(f["tick"])                 # D1: the wider 2010 range, not F's 3..10 us
    assert M.TICK_MAX_S > f["tick_2008"][1] and M.TICK_MIN_S == pytest.approx(f["tick_2008"][0])
    assert M.CLOCK_TOL == pytest.approx(f["tol"]) and M.CLOCK_TOL < f["tol_alt"]    # D2: 20 %, not T's 25 %
    assert M.CAL_SUCC_TOL == f["succ"] == 1 / 64
    assert M.POLY == f["poly"] == 0b11101
    assert M.SEED == f["seed"] == 0b0101
    assert M.PAUSE_MIN_TICKS == f["pause_min"] == 12
    assert M.PAUSE_MAX_TICKS == f["pause_max"] == 768
    assert M.CLK_HZ == f["clock"] == 50_000_000
    assert M.FRACTION_TOL == 0.25 and M.LOW_QUANT_CYCLES == 1.0                     # the model's own, not the standard's
    assert M.METHODS == ("recommended", "legacy")


def c_crc_oracle(M, extra=200):
    for method in M.METHODS:
        for n in (1, 2):
            for nibs in itertools.product(range(16), repeat=n):
                assert M.crc4(nibs, method) == oracle_crc(nibs, method), (method, nibs)
        rng = random.Random(7)
        for _ in range(extra):
            nibs = [rng.randint(0, 15) for _ in range(rng.randint(0, 6))]
            assert M.crc4(nibs, method) == oracle_crc(nibs, method), (method, nibs)
    assert M.crc4([], "legacy") == ORACLE_SEED          # the seed alone
    assert M.crc4([]) == M.crc4([0], "legacy") == oracle_crc([], "recommended")


def c_crc_properties(M):
    rng = random.Random(11)
    for method in M.METHODS:
        for _ in range(200):
            n = rng.randint(1, 6)
            a = [rng.randint(0, 15) for _ in range(n)]
            b = [rng.randint(0, 15) for _ in range(n)]
            z = [0] * n
            ab = [x ^ y for x, y in zip(a, b)]
            # affine over GF(2) given the seed: f(a) ^ f(b) ^ f(0) == f(a ^ b)
            assert M.crc4(a, method) ^ M.crc4(b, method) ^ M.crc4(z, method) == M.crc4(ab, method)
            assert 0 <= M.crc4(a, method) <= 15
            # recommended is one more zero-nibble step of legacy
            assert M.crc4(a, "recommended") == M.crc4(a + [0], "legacy")
            # every single-nibble error is detected, at every position
            k = rng.randrange(n)
            for wrong in range(16):
                if wrong != a[k]:
                    bad = list(a)
                    bad[k] = wrong
                    assert M.crc4(bad, method) != M.crc4(a, method), (method, a, k, wrong)
    assert any(M.crc4(d, "legacy") != M.crc4(d, "recommended") for d in ([1], [2, 3], [15, 0, 7]))


def c_message_ticks(M):
    assert M.message_ticks(3, [1, 2]) == [56, 15, 13, 14, 12 + M.crc4([1, 2])]
    assert M.message_ticks(0, [15], method="legacy") == [56, 12, 27, 12 + M.crc4([15], "legacy")]
    longest = M.message_ticks(15, [0] * 6, pause=20)
    assert longest[-1] == 20 and len(longest) == 1 + 1 + 6 + 1 + 1
    assert M.message_ticks(1, [2], crc=9) == [56, 13, 14, 21]
    assert M.message_ticks(1, [2], pause=1)[-1] == 1
    # the status nibble is not part of the CRC
    assert M.message_ticks(0, [5, 6])[-1] == M.message_ticks(15, [5, 6])[-1]
    for bad in (lambda: M.message_ticks(16, [1]), lambda: M.message_ticks(-1, [1]), lambda: M.message_ticks(0, []),
                lambda: M.message_ticks(0, [0] * 7), lambda: M.message_ticks(0, [16]), lambda: M.message_ticks(0, [1], crc=16),
                lambda: M.message_ticks(0, [1], pause=0), lambda: M.message_ticks(0, [1], method="x"),
                lambda: M.crc4([1], "x"), lambda: M.crc4([16]), lambda: M.crc4([-1]), lambda: M.crc4([1.0])):
        with pytest.raises(ValueError):
            bad()


def c_ideal_edges(M):
    # fractional tick: falls at 0, round(56 * 150.4) = 8422, 70 * 150.4 = 10528; rises 5 ticks after each fall
    assert M.ideal_edges([56, 14, 20], tick=150.4) == [(0, 0), (752, 1), (8422, 0), (9174, 1), (10528, 0), (11280, 1),
                                                       (13536, 0), (14288, 1)]
    assert M.ideal_edges([56, 14], tick=100, t0=7, final_fall=False) == [(7, 0), (507, 1), (5607, 0), (6107, 1)]
    # round half up, not to even: 5 ticks of 2.5 cycles is 12.5 -> 13
    assert M.ideal_edges([12, 12], tick=2.5, final_fall=False) == [(0, 0), (13, 1), (30, 0), (43, 1)]
    assert M.ideal_edges([], tick=10) == []
    e = M.ideal_edges(good(M), tick=137.3)
    assert [lv for _, lv in e] == [0, 1] * (len(good(M)) + 1)
    assert [c for c, _ in e] == sorted(c for c, _ in e)
    # the low part can be changed
    assert M.ideal_edges([20], tick=10, low_ticks=7, final_fall=False) == [(0, 0), (70, 1)]
    for bad in (lambda: M.ideal_edges([20], tick=0), lambda: M.ideal_edges([20], tick=-1),
                lambda: M.ideal_edges([5], tick=10), lambda: M.ideal_edges([20], tick=10, low_ticks=20)):
        with pytest.raises(ValueError):
            bad()


def c_round_trip(M, ticks=(120, 150.4, 333.3, 1000, 2500.7, 5400), per_tick=6, seed=3):
    rng = random.Random(seed)
    for tick in ticks:
        for method in M.METHODS:
            for pause in (False, True):
                n = rng.randint(1, 6)
                msgs = [(rng.randint(0, 15), [rng.randint(0, 15) for _ in range(n)]) for _ in range(per_tick)]
                pulses = []
                for status, data in msgs:
                    pulses += M.message_ticks(status, data, method=method, pause=rng.randint(12, 40) if pause else None)
                edges = M.ideal_edges(pulses, tick=tick, t0=rng.randint(0, 1000))
                r = M.decode(edges, n_data=n, tick_nominal=tick, pause=pause, crc_method=method)
                r.require_clean()
                assert [(m.status, m.data) for m in r.messages] == [(s_, tuple(d)) for s_, d in msgs], (tick, method, pause)
                for got in r.messages:
                    assert got.crc == M.crc4(got.data, method) and got.crc_ok and got.errors == []
                    assert (got.pause is not None) == pause
                    assert got.max_dev < 0.02 and abs(got.tick - tick) < 0.01 * tick
                    assert min(got.low_ticks) > 4.99 and len(got.low_ticks) == n + 3 + (1 if pause else 0)


def c_round_trip_all_counts(M):
    rng = random.Random(5)
    for n in range(1, 7):
        for method in M.METHODS:
            data = [rng.randint(0, 15) for _ in range(n)]
            pulses = M.message_ticks(9, data, method=method) * 2
            r = M.decode(M.ideal_edges(pulses, tick=150.4), n_data=n, tick_nominal=150.4, crc_method=method)
            r.require_clean()
            assert [(m.status, m.data) for m in r.messages] == [(9, tuple(data))] * 2
            # message 1 is followed by message 2: its length is known, and it is the message's tick count
            assert r.messages[0].length_ticks == pytest.approx(sum(pulses) / 2, rel=1e-3)
            assert r.messages[0].span_ticks == r.messages[0].length_ticks and r.messages[1].length_ticks is None


def c_cal_range(M):
    msg = good(M)
    for tick2, accepted in ((1200, True), (1201, False), (800, True), (799, False)):
        r = M.decode(chain(M, [(msg, 1000), (msg, tick2)]), n_data=2, tick_nominal=1000)
        if accepted:
            assert len(r.messages) == 2 and "CAL_RANGE" not in r.kinds(), tick2
        else:
            assert len(r.messages) == 1 and "CAL_RANGE" in r.kinds(), tick2
            assert [v.cycle for v in r.violations if v.kind == "CAL_RANGE"] == [r.messages[0].t_close]
    # tol is an argument: 10 % rejects what 20 % accepts
    r = M.decode(chain(M, [(msg, 1000), (msg, 1150)]), n_data=2, tick_nominal=1000, tol=0.1)
    assert "CAL_RANGE" in r.kinds()
    # a single message at 25 % off is hunting, not an expected calibration pulse: nothing recorded, nothing decoded
    r = M.decode(chain(M, [(msg, 1250)]), n_data=2, tick_nominal=1000)
    assert r.messages == [] and r.violations == []


def c_tick_range(M):
    msg = good(M)
    for tick, bad in ((120, False), (119, True), (5400, False), (5401, True)):
        r = M.decode(M.ideal_edges(msg, tick=tick), n_data=2, tick_nominal=tick)
        assert ("TICK_RANGE" in r.kinds()) == bad, tick
        assert len(r.messages) == 1                      # a soft violation: the message is still returned
    # the limits follow tol: 3 us * (1 - tol) = 120 cycles at 0.2, 150 cycles at 0
    r = M.decode(M.ideal_edges(msg, tick=150), n_data=2, tick_nominal=150, tol=0.0)
    assert r.kinds() == []
    r = M.decode(M.ideal_edges(msg, tick=149), n_data=2, tick_nominal=149, tol=0.0)
    assert r.kinds() == ["TICK_RANGE"]


def c_low(M):
    msg = good(M)
    # tick 200: 5 ticks = 1000 cycles.  One cycle short is quantisation (the model allows it), more is LOW_SHORT.
    for low_ticks, flagged in ((5, False), (4.995, False), (4.99, True), (4.985, True), (3, True), (11, False)):
        r = M.decode(M.ideal_edges(msg, tick=200, low_ticks=low_ticks), n_data=2, tick_nominal=200)
        assert ("LOW_SHORT" in r.kinds()) == flagged, low_ticks
        assert r.kinds() in ([], ["LOW_SHORT"])
        assert len(r.messages) == 1
    # every pulse is judged, the calibration pulse and the pause included
    base = M.ideal_edges(good(M, pause=20), tick=200)
    r = M.decode(base, n_data=2, tick_nominal=200, pause=True)
    r.require_clean()
    bad = list(base)
    bad[1] = (bad[1][0] - 5, 1)                                    # the rise of the calibration pulse, 5 cycles early
    assert [v.cycle for v in dec(M, bad, pause=True).violations] == [bad[0][0]]
    bad = list(base)
    bad[-3] = (bad[-4][0] + 900, 1)                                # the rise of the pause pulse, 100 cycles early
    r = dec(M, bad, pause=True)
    assert r.kinds() == ["LOW_SHORT"] and r.violations[0].cycle == bad[-4][0]


def c_pause(M):
    for p, ok in ((12, True), (768, True), (11, False), (769, False), (13, True), (767, True)):
        r = M.decode(M.ideal_edges(good(M, pause=p), tick=200), n_data=2, tick_nominal=200, pause=True)
        assert ("PAUSE_RANGE" in r.kinds()) == (not ok), p
        assert len(r.messages) == 1 and r.messages[0].pause == p
        assert r.kinds() in ([], ["PAUSE_RANGE"])
    # without pause=True the same pulse is not a pause: it is the next calibration pulse (and, when odd, an error)
    r = M.decode(M.ideal_edges(good(M, pause=20), tick=200), n_data=2, tick_nominal=200, pause=False)
    assert r.messages[0].pause is None


def c_cal_succ(M):
    msg = good(M)
    # first calibration pulse 56 * 128 = 7168 cycles; 1/64 of it is 112 cycles
    for cal2, flagged in ((7280, False), (7281, True), (7056, False), (7055, True)):
        r = M.decode(chain(M, [(msg, 128), (msg, cal2 / 56)]), n_data=2, tick_nominal=128)
        assert len(r.messages) == 2, cal2
        assert ("CAL_SUCC" in r.kinds()) == flagged, cal2
        assert r.messages[1].errors == (["CAL_SUCC"] if flagged else [])
        assert r.messages[0].cal_cycles == 7168 and r.messages[1].cal_cycles == cal2
    # not successive (something between them): no comparison
    r = M.decode(chain(M, [(msg, 128), ([20], 128), (msg, 150)]), n_data=2, tick_nominal=128)
    assert len(r.messages) == 2 and "CAL_SUCC" not in r.kinds() and "CAL_RANGE" in r.kinds()


def c_fraction(M):
    msg = good(M)
    edges = M.ideal_edges(msg, tick=120)
    for dx, flagged in ((30, False), (31, True), (-30, False), (-31, True), (0, False)):
        r = dec(M, shift_pulse_start(edges, 3, dx), nominal=120)
        assert len(r.messages) == 1 and (r.messages[0].status, r.messages[0].data) == (3, (1, 2)), dx
        assert ("NIBBLE_FRACTION" in r.kinds()) == flagged, dx
        assert r.messages[0].max_dev == pytest.approx(abs(dx) / 120, abs=1e-9), dx
        assert r.kinds() in ([], ["NIBBLE_FRACTION"])
    # the pause pulse is checked the same way
    pe = M.ideal_edges(good(M, pause=20), tick=120)
    assert dec(M, shift_pulse_start(pe, 5, 30), nominal=120, pause=True).kinds() == []
    assert dec(M, shift_pulse_start(pe, 5, 31), nominal=120, pause=True).kinds() == ["NIBBLE_FRACTION"]


def c_nibble_range(M):
    for bad_len in (28, 11, 40, 6):
        pulses = good(M)
        pulses[2] = bad_len
        r = dec(M, M.ideal_edges(pulses, tick=200))
        assert "NIBBLE_RANGE" in r.kinds() and r.messages == [], bad_len
    for ok_len in (12, 27):
        pulses = good(M)
        pulses[2] = ok_len
        r = dec(M, M.ideal_edges(pulses, tick=200))
        assert "NIBBLE_RANGE" not in r.kinds() and len(r.messages) == 1, ok_len
    pulses = good(M)
    pulses[1] = 28                                         # the status nibble too
    assert "NIBBLE_RANGE" in dec(M, M.ideal_edges(pulses, tick=200)).kinds()
    pulses = good(M)
    pulses[-1] = 28                                        # and the CRC nibble: no CRC kind on top, the range error says it
    assert dec(M, M.ideal_edges(pulses, tick=200)).kinds() == ["NIBBLE_RANGE"]


def c_crc_flag(M):
    right = M.crc4([1, 2])
    for crc, ok in ((right, True), ((right + 1) % 16, False), (right ^ 8, False)):
        r = dec(M, M.ideal_edges(M.message_ticks(3, [1, 2], crc=crc), tick=200))
        assert len(r.messages) == 1 and r.messages[0].crc_ok is ok and r.messages[0].crc == crc
        assert r.kinds() == ([] if ok else ["CRC"])
        assert r.messages[0].errors == ([] if ok else ["CRC"])
    # the status nibble is not covered: changing it keeps the CRC valid
    pulses = M.message_ticks(11, [1, 2], crc=right)
    assert dec(M, M.ideal_edges(pulses, tick=200)).kinds() == []
    # the method is the receiver's configuration
    data = next(d for d in ([1], [2, 3], [15, 0, 7]) if M.crc4(d, "legacy") != M.crc4(d, "recommended"))
    edges = M.ideal_edges(M.message_ticks(0, data, method="legacy"), tick=200)
    assert M.decode(edges, n_data=len(data), tick_nominal=200, crc_method="legacy").kinds() == []
    assert M.decode(edges, n_data=len(data), tick_nominal=200, crc_method="recommended").kinds() == ["CRC"]


def c_constant_len(M):
    total = 300
    pulses = []
    for data in ([1], [2], [3]) * 1:
        base = M.message_ticks(0, data)
        pulses += M.message_ticks(0, data, pause=total - sum(base))
    edges = M.ideal_edges(pulses, tick=200)
    kw = dict(n_data=1, tick_nominal=200, pause=True)
    r = M.decode(edges, constant_len=total, **kw)
    assert r.kinds() == [] and len(r.messages) == 3
    assert [m.span_ticks for m in r.messages] == [300.0] * 3 and [m.length_ticks for m in r.messages] == [300.0, 300.0, None]
    for const, flagged in ((300.5, False), (300.51, True), (299.5, False), (299.49, True), (301, True)):
        r = M.decode(edges, constant_len=const, **kw)
        assert ("LENGTH" in r.kinds()) == flagged, const
        assert r.kinds() in ([], ["LENGTH"])
        assert [v.kind for v in r.violations] == ["LENGTH"] * 3 if flagged else not r.violations
    # a message with another total is flagged, the others are not
    odd = (M.message_ticks(0, [1], pause=total + 1 - sum(M.message_ticks(0, [1])))
           + M.message_ticks(0, [2], pause=total - sum(M.message_ticks(0, [2]))))
    r = M.decode(M.ideal_edges(odd, tick=200), constant_len=300, **kw)
    assert [v.cycle for v in r.violations] == [r.messages[0].t_sync] and r.messages[0].errors == ["LENGTH"]
    assert M.decode(edges, **kw).kinds() == []             # no constant_len, no LENGTH


def c_edge_rules(M):
    msg = good(M)
    edges = M.ideal_edges(msg * 2, tick=200)
    ref = dec(M, edges)
    ref.require_clean()
    assert len(ref.messages) == 2

    def same(other):
        r = dec(M, other)
        assert [(m.t_sync, m.status, m.data) for m in r.messages] == [(m.t_sync, m.status, m.data) for m in ref.messages]
        assert r.violations == []

    shuffled = list(edges)
    random.Random(1).shuffle(shuffled)
    same(shuffled)                                              # R1: stably sorted by cycle
    same(edges + [(edges[-1][0] + 5, 1)])                       # an equal-level repeat is a no-op
    same(edges[:1] + [(edges[0][0] + 10, 0)] + edges[1:])       # a fall while already low: a no-op
    h = edges[1][0] + 100                                       # a glitch pair at one cycle inside a high: the last one wins
    same(sorted(edges + [(h, 0), (h, 1)], key=lambda e: e[0]))
    same([(-5, 1)] + edges)                                     # a rise before the first edge: the line is already high
    same(edges[:-1])                                            # a lone fall after the last message: the start of the next sync pulse
    # `end` drops later edges and keeps an edge AT end
    last_fall = edges[-2][0]
    assert len(dec(M, edges, end=last_fall).messages) == 2
    assert len(dec(M, edges, end=last_fall - 1).messages) == 1
    # a stream of only repeats, no edges, or only one level decodes to nothing without raising
    for degenerate in ([], [(5, 1)], [(5, 0)], [(5, 0), (6, 0)], [(3, 1), (3, 0), (3, 1)]):
        r = dec(M, degenerate)
        assert r.messages == [] and r.violations == []


def c_resync(M):
    msg = good(M)
    rng = random.Random(21)
    for trial in range(20):
        garbage = [rng.randint(6, 40) for _ in range(rng.randint(1, 12))]
        # garbage pulses of 6..40 ticks can never be taken for a calibration pulse (56 +-20 % = 44.8..67.2 ticks)
        r = dec(M, chain(M, [(garbage, 200), (msg, 200), (msg, 200)]))
        assert [(m.status, m.data) for m in r.messages] == [(3, (1, 2))] * 2, trial
        assert r.violations == [], trial                       # hunting is silent
    # garbage at another tick before the first message
    r = dec(M, chain(M, [([13, 40, 9], 77), (msg, 200)]))
    assert len(r.messages) == 1 and r.violations == []


def c_resync_after_errors(M):
    msg = good(M)
    # a bad CRC: the message is returned with crc_ok False, the next one is decoded and nothing is said about its calibration pulse
    bad_crc = M.message_ticks(3, [1, 2], crc=(M.crc4([1, 2]) + 1) % 16)
    r = dec(M, chain(M, [(bad_crc, 200), (msg, 200)]))
    assert [m.crc_ok for m in r.messages] == [False, True] and r.kinds() == ["CRC"]
    # a nibble out of range: the first is dropped, the next is decoded
    bad_nib = list(msg)
    bad_nib[2] = 30
    r = dec(M, chain(M, [(bad_nib, 200), (msg, 200)]))
    assert len(r.messages) == 1 and r.messages[0].t_sync > 0 and r.kinds() == ["NIBBLE_RANGE"]
    # a message that lost its tail: the following calibration pulse is read as an oversize nibble, then found again
    cut = msg[:3]
    r = dec(M, chain(M, [(cut, 200), (msg, 200), (msg, 200)]))
    assert len(r.messages) == 2 and set(r.kinds()) <= {"NIBBLE_RANGE"}
    # a bad calibration pulse in the middle of a stream: CAL_RANGE, then the stream is found again
    r = dec(M, chain(M, [(msg, 200), (msg, 400), (msg, 200)]))
    assert len(r.messages) == 2 and r.kinds() == ["CAL_RANGE"]
    # after a message with a violation the next pulse is hunted silently: no CAL_RANGE for a bad calibration pulse after a CRC error
    r = dec(M, chain(M, [(bad_crc, 200), (msg, 400), (msg, 200)]))
    assert len(r.messages) == 2 and r.kinds() == ["CRC"]
    # wrong n_data: a clean stream becomes a stream of errors, never an exception
    r = dec(M, M.ideal_edges(msg * 3, tick=200), n=4)
    assert isinstance(r.violations, list)


def c_truncated(M):
    msg = good(M)
    edges = M.ideal_edges(msg * 2, tick=200)
    cut = M.ideal_edges(msg * 2, tick=200, final_fall=False)          # no closing fall for the second message
    r = dec(M, cut)
    assert len(r.messages) == 1 and r.kinds() == ["TRUNCATED"]
    assert r.violations[0].cycle == r.messages[0].t_close
    r = dec(M, edges, end=edges[-2][0] - 1)
    assert len(r.messages) == 1 and r.kinds() == ["TRUNCATED"]
    r = dec(M, edges, end=edges[-2][0])
    assert len(r.messages) == 2 and r.kinds() == []
    # cut at every edge: never raises, never more than 2 messages, TRUNCATED only when the second message is incomplete
    for k in range(len(edges) + 1):
        r = dec(M, edges[:k])
        assert len(r.messages) <= 2 and set(r.kinds()) <= {"TRUNCATED", "NO_RISE"}
    # a pause that is cut is a truncated message too
    p = M.ideal_edges(good(M, pause=30), tick=200, final_fall=False)
    assert dec(M, p, pause=True).kinds() == ["TRUNCATED"]
    assert dec(M, p, pause=False).kinds() == []                       # without a pause the message ends at the CRC pulse's fall


def c_no_rise(M):
    msg = good(M)
    e = M.ideal_edges(msg, tick=200, final_fall=False)[:-1]           # the last pulse's rise is missing: the line stays low
    r = dec(M, e)
    assert r.kinds() == ["NO_RISE", "TRUNCATED"] and r.messages == []
    assert [v.cycle for v in r.violations if v.kind == "NO_RISE"] == [e[-1][0]]
    # a lone low at the end after a complete message is the start of the next sync pulse, not a fault
    full = M.ideal_edges(msg, tick=200)
    assert dec(M, full[:-1]).kinds() == []
    # a line that rises is not NO_RISE
    assert "NO_RISE" not in dec(M, M.ideal_edges(msg, tick=200, final_fall=False)).kinds()


BATTERY = (c_constants, c_crc_oracle, c_crc_properties, c_message_ticks, c_ideal_edges, c_round_trip, c_round_trip_all_counts,
           c_cal_range, c_tick_range, c_low, c_pause, c_cal_succ, c_fraction, c_nibble_range, c_crc_flag, c_constant_len,
           c_edge_rules, c_resync, c_resync_after_errors, c_truncated, c_no_rise)


# ---------------------------------------------------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------------------------------------------------

def test_t01_constants_against_source_facts():
    """Every constant is re-derived from the fact text it comes from (A, F, T, W, P, ST) and from the disputes' choices."""
    assert all(sources for sources, _ in FACTS.values())
    c_constants(S)
    # the parser itself is checked on a hand case
    assert S.POLY == sum(1 << e for e in (4, 3, 2, 0))


def test_t02_crc_matches_long_division_oracle():
    """crc4 equals (seed x^4n + D(x)) mod G computed by plain long division in this file: all 1- and 2-nibble inputs, 200 more."""
    c_crc_oracle(S)


def test_t03_crc_oracle_is_itself_sane():
    """The oracle: G = (x+1)(x^3+x+1) as products of polynomials, seed alone is the seed, division leaves a remainder of degree < 4."""
    def clmul(a, b):
        out = 0
        while b:
            if b & 1:
                out ^= a
            a, b = a << 1, b >> 1
        return out
    assert clmul(0b11, 0b1011) == ORACLE_G
    assert gf2_mod(0b0101, ORACLE_G) == 0b0101
    assert gf2_mod(ORACLE_G, ORACLE_G) == 0 and gf2_mod(ORACLE_G << 7, ORACLE_G) == 0
    assert all(gf2_mod(v, ORACLE_G) < 16 for v in range(1 << 12))


def test_t04_crc_properties():
    """GF(2) affinity given the seed, every single-nibble error detected at every position, recommended == legacy + zero nibble."""
    c_crc_properties(S)


def test_t05_crc_table_is_derived_and_register_stays_4_bits():
    """The step table is built from POLY in code (no typed table), has 16 entries of 4 bits, and x^4 * x^-4 style identities hold."""
    src = Path(S.__file__).read_text(encoding="utf-8")
    assert "_TABLE = tuple(_mul_x4(" in src
    assert len(S._TABLE) == 16 and all(0 <= v <= 15 for v in S._TABLE)
    assert S._TABLE[0] == 0 and S._TABLE[1] == gf2_mod(1 << 4, ORACLE_G)
    assert all(S._TABLE[r] == gf2_mod(r << 4, ORACLE_G) for r in range(16))
    assert all(S._TABLE[a] ^ S._TABLE[b] == S._TABLE[a ^ b] for a in range(16) for b in range(16))     # linear


def test_t06_message_ticks_layout_and_argument_errors():
    """Pulse list: sync 56, 12 + status, 12 + data, 12 + crc, optional pause; the status is outside the CRC; bad arguments raise."""
    c_message_ticks(S)


def test_t07_ideal_edges_exact_values():
    """Hand-computed edges, fractional tick, round-half-up (not to even), t0, final fall on and off, low_ticks, argument errors."""
    c_ideal_edges(S)


def test_t08_round_trip_ticks_120_to_5400():
    """Random messages, both CRC methods, with and without pause, ticks 120 / 150.4 / 333.3 / 1000 / 2500.7 / 5400 cycles."""
    c_round_trip(S)


def test_t09_round_trip_every_data_count():
    """1..6 data nibbles with both methods; the first of two messages knows its length, the last does not."""
    c_round_trip_all_counts(S)


def test_t10_round_trip_with_start_offset_and_many_messages():
    """A long back-to-back stream with a start offset decodes message for message, with the same tick each time."""
    rng = random.Random(99)
    msgs = [(rng.randint(0, 15), [rng.randint(0, 15) for _ in range(3)]) for _ in range(40)]
    pulses = []
    for status, data in msgs:
        pulses += S.message_ticks(status, data)
    r = S.decode(S.ideal_edges(pulses, tick=137.77, t0=12345), n_data=3, tick_nominal=137.77)
    r.require_clean()
    assert [(m.status, m.data) for m in r.messages] == [(s, tuple(d)) for s, d in msgs]
    lo, hi = S.stats(r)["tick"]
    assert abs(lo - 137.77) < 0.5 and abs(hi - 137.77) < 0.5
    assert r.messages[0].t_sync == 12345 and all(m.t_close == n.t_sync for m, n in zip(r.messages, r.messages[1:]))


def test_t11_cal_range_probed_from_both_sides():
    """A tick at nominal * (1 + tol) and * (1 - tol) is accepted, one cycle-tick beyond is CAL_RANGE; tol is an argument."""
    c_cal_range(S)


def test_t12_tick_range():
    """A tick of 3 us * (1 - tol) = 120 cycles and 90 us * (1 + tol) = 5400 cycles is accepted, one cycle beyond is TICK_RANGE."""
    c_tick_range(S)


def test_t13_low_limit():
    """A low of 5 ticks is accepted, one cycle less is quantisation, three cycles less is LOW_SHORT; every pulse is judged."""
    c_low(S)


def test_t13b_low_at_every_fraction_of_a_tick():
    """Edges at floor() of their exact times (whole cycles, as any clocked transmitter makes them), a low of exactly 5 ticks, at
    every 1/256-cycle fraction of a 120-cycle tick and of a 127-cycle tick (127.1992 = 32563 / 256 among them): no violation.
    The tick is measured from the 56-tick pulse, which is itself whole cycles, so the low must be allowed 5/56 cycle more than
    the one cycle of its own quantisation (the review case of 2026-11-10)."""
    for base in (120, 127):
        for frac in range(256):
            tq = base * 256 + frac
            pulses = S.message_ticks(5, [6, 5, 11, 11, 6, 0]) + S.message_ticks(1, [15, 11, 12, 4, 0, 0])
            edges, a = [], 0
            for p in pulses + [0]:
                edges += [(1000 + a // 256, 0), (1000 + (a + 5 * tq) // 256, 1)]
                a += p * tq
            r = S.decode(edges, n_data=6, tick_nominal=tq / 256)
            assert r.kinds() == [], (tq, r.violations[:2])
            assert len(r.messages) == 2, tq


def test_t14_pause_limits():
    """A pause of 12 and of 768 ticks is accepted, 11 and 769 are PAUSE_RANGE; the message is still returned."""
    c_pause(S)


def test_t15_successive_calibration_change():
    """A change of exactly 1/64 either way is accepted, one cycle beyond is CAL_SUCC; not compared across a gap."""
    c_cal_succ(S)


def test_t16_nibble_fraction():
    """A pulse 0.25 tick off a whole number is accepted, beyond is NIBBLE_FRACTION; the value is still rounded correctly."""
    c_fraction(S)


def test_t17_nibble_range():
    """Nibble pulses of 12 and 27 ticks are accepted; 11, 28 and others are NIBBLE_RANGE and the message is dropped."""
    c_nibble_range(S)


def test_t18_crc_flag_and_methods():
    """A wrong CRC nibble is CRC with crc_ok False; the status is outside the CRC; the method is the receiver's configuration."""
    c_crc_flag(S)


def test_t19_constant_length():
    """constant_len matches within 0.5 tick, differs beyond; every message is checked, the last one included."""
    c_constant_len(S)


def test_t20_edge_reduction_rules():
    """Unsorted edges, repeats, glitch pairs at one cycle, a rise before the first edge, edges after `end`, degenerate lists."""
    c_edge_rules(S)


def test_t21_resync_after_garbage():
    """Random short garbage pulses before and between messages are skipped silently and the good messages are decoded."""
    c_resync(S)


def test_t22_resync_after_errors():
    """After CRC, NIBBLE_RANGE, a cut-short message and a bad calibration pulse the receiver finds the next message."""
    c_resync_after_errors(S)


def test_t23_truncated_by_edges_and_by_end():
    """A message with no closing fall is TRUNCATED and not returned; an edge AT `end` counts; a cut at every edge never raises."""
    c_truncated(S)


def test_t24_no_rise_only_inside_a_truncated_message():
    """NO_RISE is the line still low where the edges end inside a message; a trailing low after a complete message is clean."""
    c_no_rise(S)


def test_t25_result_api():
    """Result.kinds() is sorted and unique, require_clean() raises AssertionError naming the violations, stats() gives min / max."""
    msg = good(S)
    r = dec(S, S.ideal_edges(msg, tick=200))
    assert r.kinds() == [] and r.require_clean() is None
    bad = S.message_ticks(3, [1, 2], crc=(S.crc4([1, 2]) + 1) % 16)
    r = dec(S, S.ideal_edges(bad * 3, tick=200))
    assert r.kinds() == ["CRC"] and len(r.violations) == 3
    with pytest.raises(AssertionError, match="CRC"):
        r.require_clean()
    r = dec(S, chain(S, [(msg, 128), (msg, 131), ([20, 20], 128)]), nominal=128)
    assert r.kinds() == sorted(set(r.kinds())) and len(r.kinds()) >= 1
    st = S.stats(dec(S, S.ideal_edges(good(S, pause=20), tick=200), pause=True))
    assert st["tick"] == (200.0, 200.0) and st["pause"] == (20, 20)
    assert st["nibble"] == (13.0, 12.0 + max(2, S.crc4([1, 2]))) and st["low"] == (5.0, 5.0)
    assert S.stats(S.Result()) == {}
    assert len(set(S.KINDS)) == len(S.KINDS) == 11


def test_t26_argument_errors_are_the_only_exceptions():
    """decode() raises ValueError for bad n_data, tick_nominal, crc_method, tol; ideal_edges / crc4 / message_ticks likewise."""
    e = S.ideal_edges(good(S), tick=200)
    for kw in (dict(n_data=0, tick_nominal=200), dict(n_data=7, tick_nominal=200), dict(n_data=2, tick_nominal=0),
               dict(n_data=2, tick_nominal=-5), dict(n_data=2, tick_nominal=200, crc_method="x"),
               dict(n_data=2, tick_nominal=200, tol=1.0), dict(n_data=2, tick_nominal=200, tol=-0.1),
               dict(n_data=True, tick_nominal=200)):
        with pytest.raises(ValueError):
            S.decode(e, **kw)


def _fuzz_edges(rng, seed):
    mode = seed % 3
    if mode == 0:
        return [(rng.randint(-50, 30000), rng.randint(0, 1)) for _ in range(rng.randint(0, 80))]
    n = rng.randint(1, 6)
    tick = rng.choice([120, 150.4, 1000, 33.3])
    pulses = []
    for _ in range(rng.randint(1, 3)):
        pulses += S.message_ticks(rng.randint(0, 15), [rng.randint(0, 15) for _ in range(n)],
                                  method=rng.choice(S.METHODS), pause=rng.choice([None, 20]))
    edges = S.ideal_edges(pulses, tick=tick)
    for _ in range(rng.randint(0, 8)):
        op = rng.choice(("drop", "insert", "shift", "dup", "flip"))
        k = rng.randrange(len(edges))
        c, lv = edges[k]
        if op == "drop":
            del edges[k]
        elif op == "insert":
            edges.insert(k, (c + rng.randint(-5, 5000), rng.randint(0, 1)))
        elif op == "shift":
            edges[k] = (c + rng.randint(-int(tick), int(tick) * 3), lv)
        elif op == "dup":
            edges.insert(k, (c, lv))
        else:
            edges[k] = (c, 1 - lv)
        if not edges:
            break
    if mode == 2:
        rng.shuffle(edges)
    return edges


def test_t27_fuzz_300_waveforms_never_raise():
    """300 seeded random and mutated edge lists (unsorted, duplicated, random levels, random `end`) never raise and keep the invariants."""
    for seed in range(300):
        rng = random.Random(seed)
        edges = _fuzz_edges(rng, seed)
        n = rng.randint(1, 6)
        kw = dict(n_data=n, tick_nominal=rng.choice([120, 150.4, 1000, 33.3, 7.5]), pause=rng.random() < 0.5,
                  crc_method=rng.choice(S.METHODS), constant_len=rng.choice([None, 300, 120.5]),
                  end=rng.choice([None, rng.randint(0, 30000)]), tol=rng.choice([0.2, 0.25, 0.0, 0.5]))
        r = S.decode(edges, **kw)
        cycles = [v.cycle for v in r.violations]
        assert cycles == sorted(cycles), seed
        assert all(v.kind in S.KINDS for v in r.violations), seed
        assert r.kinds() == sorted({v.kind for v in r.violations})
        syncs = [m.t_sync for m in r.messages]
        assert syncs == sorted(set(syncs)), seed
        for m in r.messages:
            assert len(m.data) == n and all(0 <= x <= 15 for x in (m.status, m.crc, *m.data)), seed
            assert m.tick > 0 and m.t_close > m.t_sync
            assert (m.pause is not None) == kw["pause"]
            if m.crc_ok:
                assert m.crc == S.crc4(m.data, kw["crc_method"])
        if kw["end"] is not None:
            assert all(m.t_close <= kw["end"] for m in r.messages)
        with pytest.raises(AssertionError) if r.violations else _nullcontext():
            r.require_clean()


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def test_t28_independence_of_the_model_source():
    """The model imports only the standard library pieces it needs and names no firmware, ISS or TEMPO tool file."""
    src = Path(S.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert mods <= {"__future__", "math", "dataclasses", "typing"}, mods
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for text in strings:
        for needle in ("fw/", ".s ", "tools.tempo", "iss.py", "sent_tx"):
            assert needle not in text, (needle, text[:60])
    for key, name in (("A", "Allegro AN296244"), ("F", "AN4432"), ("T", "SPRAB22"), ("S", "2011-01-1034"), ("W", "Wikipedia"),
                      ("P", "PEAK-System"), ("ST", "AN6024")):
        assert re.search(rf"^  {key}\s+.*{name}|^  .*\s{key}\s+.*{name}", src, re.M), key   # every source key is listed in the docstring
    for d in range(1, 7):
        assert f"D{d}" in src
    for r_ in range(1, 11):
        assert f"R{r_} " in src or f"R{r_}  " in src


# ---------------------------------------------------------------------------------------------------------------------
# Planted faults
# ---------------------------------------------------------------------------------------------------------------------

def exec_copy(source: str, name: str):
    """A module object built from `source` and registered in sys.modules while it runs (dataclasses looks its module up)."""
    mod = types.ModuleType(name)
    mod.__file__ = f"<{name}>"
    sys.modules[name] = mod
    try:
        exec(compile(source, mod.__file__, "exec"), mod.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def run_battery(M) -> None:
    for check in BATTERY:
        check(M)


# (id, what is planted, old text (occurs exactly once), new text)
MUTANTS = (
    ("m01", "CRC seed 0101 -> 1010", "SEED = 0b0101", "SEED = 0b1010"),
    ("m02", "calibration pulse 56 -> 55 ticks", "SYNC_TICKS = 56", "SYNC_TICKS = 55"),
    ("m03", "successive-calibration limit 1/64 -> 1/32", "CAL_SUCC_TOL = 1 / 64", "CAL_SUCC_TOL = 1 / 32"),
    ("m04", "minimum low 5 -> 4 ticks", "LOW_MIN_TICKS = 5", "LOW_MIN_TICKS = 4"),
    ("m05", "recommended method loses its zero nibble", 'if method == "recommended":', 'if method == "never":'),
    ("m06", "rounding replaced by truncation", "return math.floor(x + 0.5)", "return int(x)"),
    ("m07", "generator polynomial x^4+x+1 instead of x^4+x^3+x^2+1", "POLY = 0b11101", "POLY = 0b10011"),
    ("m08", "no one-cycle quantisation allowance on the low", "LOW_QUANT_CYCLES = 1.0", "LOW_QUANT_CYCLES = 0.0"),
    ("m09", "pause maximum 768 -> 769", "PAUSE_MAX_TICKS = 768           #", "PAUSE_MAX_TICKS = 769           #"),
    ("m10", "pause minimum 12 -> 11", "PAUSE_MIN_TICKS = 12            #", "PAUSE_MIN_TICKS = 11            #"),
    ("m11", "fraction threshold 0.25 -> 0.5", "FRACTION_TOL = 0.25             #", "FRACTION_TOL = 0.5              #"),
    ("m12", "calibration window twice as wide above", "cal_hi = tick_nominal * (1 + tol)", "cal_hi = tick_nominal * (1 + 2 * tol)"),
    ("m13", "crc_ok always true", "crc_ok = crc4(data, crc_method) == crc", "crc_ok = True"),
    ("m14", "constant-length slack 0.5 -> 1.5 ticks", "> 0.5 + _EPS", "> 1.5 + _EPS"),
    ("m15", "equal-cycle edges no longer merged", "if merged and merged[-1][0] == cycle:", "if False and merged and merged[-1][0] == cycle:"),
    ("m16", "successive-calibration test inverted", "abs(d_cal - prev_cal) > CAL_SUCC_TOL", "abs(d_cal - prev_cal) < CAL_SUCC_TOL"),
    ("m17", "CAL_RANGE never recorded", "expect = not errs", "expect = False"),
    ("m18", "tick upper limit 90 us -> 10 us (the 2008 range)", "TICK_MAX_S = 90e-6", "TICK_MAX_S = 10e-6"),
    ("m19", "status nibble included in the CRC", "status, data, crc = vals[0], tuple(vals[1:-1]), vals[-1]",
     "status, data, crc = vals[0], tuple(vals[0:-1]), vals[-1]"),
    ("m20", "data count limit 6 -> 8", "DATA_NIBBLES_MAX = 6", "DATA_NIBBLES_MAX = 8"),
)


def _killed(source: str, old: str, new: str, name: str) -> bool:
    assert source.count(old) == 1, f"{name}: the old text must occur exactly once, found {source.count(old)}: {old!r}"
    mod = exec_copy(source.replace(old, new), name)
    try:
        try:
            run_battery(mod)
        except AssertionError:      # the battery rejected the result; any other exception type is a harness error and propagates
            return True
        return False
    finally:
        sys.modules.pop(name, None)


def test_t29_unmutated_copy_passes_every_check():
    """The battery passes on a fresh exec copy of the source, so a mutant failing it fails because of the mutation."""
    mod = exec_copy(Path(S.__file__).read_text(encoding="utf-8"), "sent_clean_copy")
    try:
        assert mod is not S
        run_battery(mod)
    finally:
        sys.modules.pop("sent_clean_copy", None)


def test_t30_planted_faults_are_killed():
    """Twenty source mutations (seed, 56, 1/64, minimum low, dropped zero nibble, truncating round, polynomial, bounds, ...) each fail the battery."""
    source = Path(S.__file__).read_text(encoding="utf-8")
    ids = [row[0] for row in MUTANTS]
    assert len(ids) == len(set(ids)) >= 12
    survivors = [f"{mid} ({what})" for mid, what, old, new in MUTANTS if not _killed(source, old, new, f"sent_mutant_{mid}")]
    assert not survivors, "mutants not killed by the battery:\n  " + "\n  ".join(survivors)
