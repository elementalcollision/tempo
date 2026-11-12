"""Self-tests of the WS2812-family peer model (tempo_tb/models/ws2812.py): no TEMPO, no ISS, no cocotb (post-freeze addition,
2026-10-19; the RTL is unchanged since the v0.3-signoff tag).  The model is written from the vendors' datasheets, so these tests
pin it to the printed numbers before any firmware is judged by it: the timing rows of every modelled sheet are re-typed below as
the text the sheets print and parsed by a small parser of this file (M01), every window bound is probed one nanosecond outside
and on the bound (M02, table P), the named bad waveforms are decoded for every part (M03), and the decoder is cross-checked
against an independent window-arithmetic oracle over a grid of waveforms (M08, M09).  The last test (M12) runs source-mutated
copies of the model through the same checks: a model that cannot fail proves nothing.

Structure: every check is a function check_*(W) that takes the model MODULE; the pytest tests call it with the real module and
M12 calls it with mutated copies.  Constants taken from the firmware's published pulse widths (360 / 640 ns highs, 920 / 640 ns
lows) are datasheet-level numbers here: nothing is read from the firmware or the ISS.
"""

from __future__ import annotations

import ast
import dataclasses
import random
import re
import sys
import types
from decimal import Decimal
from pathlib import Path

import pytest

from tempo_tb.models import ws2812 as W

KEYS = ("WS2812", "WS2812B", "WS2812B-S7", "WS2812B-2017", "WS2812B-V5", "WS2812B-V6", "SK6812")
K_A, K_B, K_S7, K_2017, K_V5, K_V6, K_SK = KEYS

# The shipped waveform's published pulse widths (ns): highs 360 / 640, lows 920 / 640, bit period 1280.
SHIPPED = dict(t0h=360, t0l=920, t1h=640, t1l=640)
# The two builds' expected kinds for the frame [0x0F0F0F, 0xF0F0F0, 0x000001, 0xFFFFFE] + reset (SPEC 2.4).
KINDS_DEFAULT = {K_A: set(), K_B: {"HIGH_GAP"}, K_S7: {"HIGH_GAP"}, K_2017: {"HIGH_GAP"}, K_V5: set(), K_V6: set(), K_SK: set()}
KINDS_LEGACY = {K_A: set(), K_B: set(), K_S7: set(), K_2017: {"LOW_ABOVE"}, K_V5: {"LOW_BELOW"}, K_V6: {"LOW_BELOW"}, K_SK: set()}
LEGACY = dict(t0h=360, t0l=900, t1h=780, t1l=480)


# ---------------------------------------------------------------------------------------------------------------------
# M01 data: the timing rows as the sheets print them, and a parser of its own
# ---------------------------------------------------------------------------------------------------------------------

# rows are listed in the order the sheets print them (T0H T1H T0L T1L); the test maps them by name, never by position.
PRINTED = {
    K_A: dict(sources=("S1", "S2"), res="above 50us", cycle="1.25us +-600ns",
              rows=(("T0H", "0.35us +-150ns"), ("T1H", "0.7us +-150ns"), ("T0L", "0.8us +-150ns"), ("T1L", "0.6us +-150ns"))),
    K_B: dict(sources=("S3", "S4", "S5", "S6"), res="above 50us", cycle="1.25us +-600ns",
              rows=(("T0H", "0.4us +-150ns"), ("T1H", "0.8us +-150ns"), ("T0L", "0.85us +-150ns"), ("T1L", "0.45us +-150ns"))),
    K_S7: dict(sources=("S7",), res="above 50us", cycle="1.25us +-150ns",
               rows=(("T0H", "0.35us +-150ns"), ("T1H", "0.9us +-150ns"), ("T0L", "0.9us +-150ns"), ("T1L", "0.35us +-150ns"))),
    K_2017: dict(sources=("S8",), res=">300us", cycle="1.25us +-600ns",
                 rows=(("T0H", "220ns~380ns"), ("T1H", "750ns~1.6us"), ("T0L", "750ns~1.6us"), ("T1L", "220ns~420ns"))),
    K_V5: dict(sources=("S9", "S10", "S11"), res=">280us", cycle=None,
               rows=(("T0H", "220ns~380ns"), ("T1H", "580ns~1us"), ("T0L", "580ns~1us"), ("T1L", "580ns~1us"))),
    K_V6: dict(sources=("S12", "S13"), res=">280us", cycle=">=1.25us",
               rows=(("T0H", "220ns~380ns"), ("T1H", "580ns~1us"), ("T0L", "580ns~1us"), ("T1L", "580ns~1us"))),
    K_SK: dict(sources=("S14",), res=">80us", cycle="1.20/--/--us",
               rows=(("T0H", "0.2/0.3/0.4us"), ("T1H", "0.6/0.67/1.0us"), ("T0L", "0.8/--/--us"), ("T1L", "0.2/--/--us")),
               # Note 3 under the table: "The low time requirement of '0' code and '1' code is less than 20us."
               also=(("T0L", "<20us"), ("T1L", "<20us"))),
}
# The heading above the SK6812 table.  It is NOT applied to the cycle window (D10: it cannot hold together with Note 3, and the
# table's own code-period row has no maximum); the claimed waveforms meet it anyway.
SK_HEADING = "1.25us +-600ns"
# S8 prints a second reset figure in its timing diagram that contradicts its table (D2/D3); the model takes the table.
S8_FIGURE_RESET = ">=50us"

_NUM = r"(\d+(?:\.\d+)?)"
_UNIT = r"(ns|us)"
_FACTOR = {"ns": 1, "us": 1000}


def _to_ns(num: str, unit: str) -> int:
    value = Decimal(num) * _FACTOR[unit]
    assert value == int(value), (num, unit)
    return int(value)


def parse_window(text: str):
    """The forms the sheets print -> (lo_ns | None, hi_ns | None): 'X us +-Y ns', 'A~B', '>=X', '<X', 'min/typ/max' triples."""
    t = text.replace(" ", "")
    m = re.fullmatch(rf"{_NUM}{_UNIT}\+-{_NUM}{_UNIT}", t)
    if m:
        centre, tol = _to_ns(m[1], m[2]), _to_ns(m[3], m[4])
        return (centre - tol, centre + tol)
    m = re.fullmatch(rf"{_NUM}{_UNIT}~{_NUM}{_UNIT}", t)
    if m:
        return (_to_ns(m[1], m[2]), _to_ns(m[3], m[4]))
    m = re.fullmatch(rf">={_NUM}{_UNIT}", t)
    if m:
        return (_to_ns(m[1], m[2]), None)
    m = re.fullmatch(rf"<{_NUM}{_UNIT}", t)             # "less than": strict, so on integer ns the largest value is one below
    if m:
        return (None, _to_ns(m[1], m[2]) - 1)
    m = re.fullmatch(rf"({_NUM}|--)/({_NUM}|--)/({_NUM}|--){_UNIT}", t)
    if m:
        unit = m[7]
        lo, typ, hi = (None if s == "--" else _to_ns(s, unit) for s in (m[1], m[3], m[5]))
        assert typ is None or ((lo is None or lo <= typ) and (hi is None or typ <= hi)), text
        return (lo, hi)
    raise AssertionError(f"unparsed timing text {text!r}")


def parse_reset(text: str) -> int:
    """'above 50us', '>300us', '>=50us' -> the ns figure; every sheet writes a strict 'longer than' for its table."""
    m = re.fullmatch(rf"(?:above|>=|>){_NUM}{_UNIT}", text.replace(" ", ""))
    assert m, f"unparsed reset text {text!r}"
    return _to_ns(m[1], m[2])


def printed_window(key: str, param: str):
    """The window the sheet prints for T0H / T0L / T1H / T1L: its table row, narrowed by every further printed bound (`also`)."""
    lo, hi = parse_window(dict(PRINTED[key]["rows"])[param])
    for p, text in PRINTED[key].get("also", ()):
        if p == param:
            a, b = parse_window(text)
            lo = lo if a is None else a if lo is None else max(lo, a)
            hi = hi if b is None else b if hi is None else min(hi, b)
    return (lo, hi)


def check_m01(W):
    assert W.VARIANT_KEYS == KEYS
    assert tuple(W.VARIANTS) == KEYS
    assert W.KINDS == ("HIGH_BELOW", "HIGH_GAP", "HIGH_ABOVE", "LOW_BELOW", "LOW_ABOVE", "CYCLE_BELOW", "CYCLE_ABOVE",
                       "PARTIAL_PIXEL", "STUCK_HIGH")
    assert W.PARAMS == ("T0H", "T0L", "T1H", "T1L", "TCYC")
    assert W.CLK_NS == 20
    assert W.Variant._fields == ("key", "part", "sources", "t0h", "t0l", "t1h", "t1l", "cycle", "res_ns", "notes")
    for key in KEYS:
        v, sheet = W.VARIANTS[key], PRINTED[key]
        rows = dict(sheet["rows"])
        assert sorted(rows) == ["T0H", "T0L", "T1H", "T1L"], key
        assert v.key == key and v.part and isinstance(v.notes, str) and "\n" not in v.notes
        assert v.sources and tuple(v.sources) == sheet["sources"], key
        assert tuple(v.t0h) == printed_window(key, "T0H"), (key, "T0H")
        assert tuple(v.t0l) == printed_window(key, "T0L"), (key, "T0L")
        assert tuple(v.t1h) == printed_window(key, "T1H"), (key, "T1H")
        assert tuple(v.t1l) == printed_window(key, "T1L"), (key, "T1L")
        want_cycle = None if sheet["cycle"] is None else parse_window(sheet["cycle"])
        assert (None if v.cycle is None else tuple(v.cycle)) == want_cycle, (key, "cycle")
        assert v.res_ns == parse_reset(sheet["res"]), (key, "RES")
        for name, win in (("t0h", v.t0h), ("t0l", v.t0l), ("t1h", v.t1h), ("t1l", v.t1l), ("cycle", v.cycle)):
            if win is None:
                continue
            assert len(win) == 2 and (win[0] is None or win[1] is None or win[0] <= win[1]), (key, name)
        assert v.t0h[1] < v.t1h[0], (key, "T0H and T1H must be disjoint and ordered")
    # the Mar-2017 sheet contradicts itself on RES; the model keeps the stricter table figure
    assert parse_reset(S8_FIGURE_RESET) == 50_000 and W.VARIANTS[K_2017].res_ns == 300_000
    # the cycle row is absent only on V5
    assert [k for k in KEYS if W.VARIANTS[k].cycle is None] == [K_V5]
    # SK6812 (S14), Note 3: T0L and T1L are bounded above by "less than 20us" (19999 ns), the only finite upper bound of its lows;
    # D10: the heading's 650-1850 ns is not applied (the code period stays a minimum), but both shipped builds meet it
    assert W.VARIANTS[K_SK].t0l == (800, 19999) and W.VARIANTS[K_SK].t1l == (200, 19999)
    assert W.VARIANTS[K_SK].cycle == (1200, None)
    heading = parse_window(SK_HEADING)
    assert heading == (650, 1850) and all(heading[0] <= c <= heading[1] for c in (1280, 1260))


# ---------------------------------------------------------------------------------------------------------------------
# M02 data: table P (SPEC section 4) -- the bound probes
# ---------------------------------------------------------------------------------------------------------------------

TABLE_P = """
 WS2812   centre T0H/T0L/T1H/T1L = 350/800/700/600 ns
    T0H  199:HIGH_BELOW  200:ok  500:ok  501:HIGH_GAP
    T0L  649:LOW_BELOW  650:ok  950:ok  951:LOW_ABOVE
    T1H  549:HIGH_GAP  550:ok  850:ok  851:HIGH_ABOVE
    T1L  449:LOW_BELOW  450:ok  750:ok  751:LOW_ABOVE
 WS2812B   centre T0H/T0L/T1H/T1L = 400/850/800/450 ns
    T0H  249:HIGH_BELOW  250:ok  550:ok  551:HIGH_GAP
    T0L  699:LOW_BELOW  700:ok  1000:ok  1001:LOW_ABOVE
    T1H  649:HIGH_GAP  650:ok  950:ok  951:HIGH_ABOVE
    T1L  299:LOW_BELOW  300:ok  600:ok  601:LOW_ABOVE
 WS2812B-S7   centre T0H/T0L/T1H/T1L = 350/900/900/350 ns
    T0H  199:HIGH_BELOW  200:ok  500:ok  501:HIGH_GAP
    T0L  749:CYCLE_BELOW+LOW_BELOW  750:ok  1050:ok  1051:CYCLE_ABOVE+LOW_ABOVE
    T1H  749:HIGH_GAP  750:ok  1050:ok  1051:HIGH_ABOVE
    T1L  199:CYCLE_BELOW+LOW_BELOW  200:ok  500:ok  501:CYCLE_ABOVE+LOW_ABOVE
 WS2812B-2017   centre T0H/T0L/T1H/T1L = 300/1000/1000/300 ns
    T0H  219:HIGH_BELOW  220:ok  380:ok  381:HIGH_GAP
    T0L  749:LOW_BELOW  750:ok  1600:CYCLE_ABOVE  1601:CYCLE_ABOVE+LOW_ABOVE
    T1H  749:HIGH_GAP  750:ok  1600:CYCLE_ABOVE  1601:HIGH_ABOVE
    T1L  219:LOW_BELOW  220:ok  420:ok  421:LOW_ABOVE
 WS2812B-V5   centre T0H/T0L/T1H/T1L = 300/800/800/800 ns
    T0H  219:HIGH_BELOW  220:ok  380:ok  381:HIGH_GAP
    T0L  579:LOW_BELOW  580:ok  1000:ok  1001:LOW_ABOVE
    T1H  579:HIGH_GAP  580:ok  1000:ok  1001:HIGH_ABOVE
    T1L  579:LOW_BELOW  580:ok  1000:ok  1001:LOW_ABOVE
 WS2812B-V6   centre T0H/T0L/T1H/T1L = 300/970/800/800 ns
    T0H  219:HIGH_BELOW  220:CYCLE_BELOW  380:ok  381:HIGH_GAP
    T0L  579:CYCLE_BELOW+LOW_BELOW  580:CYCLE_BELOW  1000:ok  1001:LOW_ABOVE
    T1H  579:HIGH_GAP  580:ok  1000:ok  1001:HIGH_ABOVE
    T1L  579:LOW_BELOW  580:ok  1000:ok  1001:LOW_ABOVE
 SK6812   centre T0H/T0L/T1H/T1L = 300/900/700/600 ns
    T0H  199:HIGH_BELOW  200:CYCLE_BELOW  400:ok  401:HIGH_GAP
    T0L  799:CYCLE_BELOW+LOW_BELOW  800:CYCLE_BELOW  19999:ok  20000:LOW_ABOVE
    T1H  599:HIGH_GAP  600:ok  1000:ok  1001:HIGH_ABOVE
    T1L  199:CYCLE_BELOW+LOW_BELOW  200:CYCLE_BELOW  19999:ok  20000:LOW_ABOVE
"""


def parse_table_p(text: str):
    """-> {key: (centre dict(t0h..t1l), [(param, [(value_ns, frozenset(kinds)), ...]), ...])}"""
    table, key, centre = {}, None, None
    for line in text.strip("\n").splitlines():
        head = re.match(r"^\s*(\S+)\s+centre T0H/T0L/T1H/T1L = (\d+)/(\d+)/(\d+)/(\d+) ns\s*$", line)
        if head:
            key = head[1]
            centre = dict(zip(("t0h", "t0l", "t1h", "t1l"), (int(head[i]) for i in range(2, 6))))
            table[key] = (centre, [])
            continue
        row = re.match(r"^\s+(T0H|T0L|T1H|T1L)\s+(.*\S)\s*$", line)
        assert row and key, f"bad table P line {line!r}"
        cases = []
        for token in row[2].split():
            value, kinds = token.split(":")
            cases.append((int(value), frozenset() if kinds == "ok" else frozenset(kinds.split("+"))))
        table[key][1].append((row[1], cases))
    return table


TABLE_P_PARSED = parse_table_p(TABLE_P)
CENTRE = {key: centre for key, (centre, _) in TABLE_P_PARSED.items()}

# Cycle-bound probes (hand-derived from the printed windows): (variant, durations in ns, expected kinds).  Only the four sheets
# whose cycle window can bind inside the T?H / T?L windows appear (WS2812, WS2812B: 850..1700 against 650..1850).
TABLE_C = [
    (K_S7, dict(t0h=200, t0l=900, t1h=900, t1l=350), set()),                       # 0 code cycle 1100 = lower bound
    (K_S7, dict(t0h=200, t0l=899, t1h=900, t1l=350), {"CYCLE_BELOW"}),            # 1099
    (K_S7, dict(t0h=500, t0l=900, t1h=900, t1l=350), set()),                       # 0 code cycle 1400 = upper bound
    (K_S7, dict(t0h=500, t0l=901, t1h=900, t1l=350), {"CYCLE_ABOVE"}),            # 1401
    (K_S7, dict(t0h=350, t0l=900, t1h=750, t1l=350), set()),                       # 1 code cycle 1100
    (K_S7, dict(t0h=350, t0l=900, t1h=750, t1l=349), {"CYCLE_BELOW"}),            # 1099
    (K_S7, dict(t0h=350, t0l=900, t1h=1050, t1l=350), set()),                      # 1 code cycle 1400
    (K_S7, dict(t0h=350, t0l=900, t1h=1050, t1l=351), {"CYCLE_ABOVE"}),           # 1401
    (K_2017, dict(t0h=380, t0l=1470, t1h=1000, t1l=300), set()),                   # 0 code cycle 1850 = upper bound
    (K_2017, dict(t0h=380, t0l=1471, t1h=1000, t1l=300), {"CYCLE_ABOVE"}),        # 1851
    (K_2017, dict(t0h=300, t0l=1000, t1h=1430, t1l=420), set()),                   # 1 code cycle 1850
    (K_2017, dict(t0h=300, t0l=1000, t1h=1431, t1l=420), {"CYCLE_ABOVE"}),        # 1851
    (K_V6, dict(t0h=300, t0l=950, t1h=800, t1l=800), set()),                       # 0 code cycle 1250 = lower bound
    (K_V6, dict(t0h=300, t0l=949, t1h=800, t1l=800), {"CYCLE_BELOW"}),            # 1249
    (K_V6, dict(t0h=300, t0l=970, t1h=650, t1l=600), set()),                       # 1 code cycle 1250
    (K_V6, dict(t0h=300, t0l=970, t1h=650, t1l=599), {"CYCLE_BELOW"}),            # 1249
    (K_V5, dict(t0h=220, t0l=580, t1h=580, t1l=580), set()),                       # no cycle row: 800 / 1160 is fine
    (K_SK, dict(t0h=300, t0l=900, t1h=600, t1l=600), set()),                       # 0 code 1200 = lower bound, 1 code 1200
    (K_SK, dict(t0h=300, t0l=899, t1h=600, t1l=600), {"CYCLE_BELOW"}),            # 1199
    (K_SK, dict(t0h=300, t0l=900, t1h=600, t1l=599), {"CYCLE_BELOW"}),            # 1199
]


def _probe_frame(W, key, durations, *, words=(0x555555,)):
    v = W.VARIANTS[key]
    edges, end = W.ideal_edges(list(words), reset=v.res_ns + 1000, clk_ns=1, **durations)
    return v, W.decode(edges, v, end=end, clk_ns=1)


def check_m02(W):
    probes = 0
    for key, (centre, params) in TABLE_P_PARSED.items():
        v = W.VARIANTS[key]
        for param, cases in params:
            for value, expected in cases:
                d = dict(centre)
                d[param.lower()] = value
                _, r = _probe_frame(W, key, d)
                assert set(r.kinds()) == set(expected), (key, param, value, r.kinds(), sorted(expected))
                assert W.predict_kinds(v, **d) == expected, (key, param, value, "predict_kinds")
                probes += 1
    assert probes == 112, probes
    for key, d, expected in TABLE_C:
        v, r = _probe_frame(W, key, d)
        assert set(r.kinds()) == expected, (key, d, r.kinds(), sorted(expected))
        assert W.predict_kinds(v, **d) == frozenset(expected), (key, d, "predict_kinds")


def check_table_p_covers_every_printed_bound():
    """The probes must really sit on every finite bound of the four pulse windows (the printed rows and the further printed
    bounds): one ns outside and on the bound."""
    for key, (centre, params) in TABLE_P_PARSED.items():
        by_param = {p: dict(c) for p, c in params}
        for param in ("T0H", "T0L", "T1H", "T1L"):
            lo, hi = printed_window(key, param)
            seen = {value: kinds for value, kinds in by_param[param].items()}
            for bound, step in ((lo, -1), (hi, +1)):
                if bound is None:
                    continue
                outside = bound + step
                assert bound in seen and outside in seen, (key, param, bound)
                assert seen[outside], (key, param, outside, "one ns outside a window must be a violation")


# ---------------------------------------------------------------------------------------------------------------------
# M03: named bad waveforms
# ---------------------------------------------------------------------------------------------------------------------

B1_KINDS = {K_A: {"LOW_BELOW"}, K_B: set(), K_S7: set(), K_2017: {"HIGH_GAP", "LOW_ABOVE"},
            K_V5: {"HIGH_GAP", "LOW_BELOW"}, K_V6: {"CYCLE_BELOW", "HIGH_GAP", "LOW_BELOW"}, K_SK: set()}
B2_KINDS = {K_A: set(), K_B: {"HIGH_GAP"}, K_S7: {"HIGH_GAP"}, K_2017: {"HIGH_GAP"}, K_V5: set(), K_V6: set(), K_SK: set()}
B3_KINDS = {K_A: set(), K_B: {"HIGH_GAP"}, K_S7: {"HIGH_GAP"}, K_2017: {"HIGH_GAP"}, K_V5: set(), K_V6: {"CYCLE_BELOW"}, K_SK: set()}
# a stretched low after bit 12 of [0x555555, 0xAAAAAA] at 360 / 920 / 640 / 640 ns (bit 12 is a 1: its normal low is 640 ns).
# On WS2812B, S7 and the 2017 table the 640 ns high of a 1 is HIGH_GAP, so that bit's low is never judged against T1L or the
# cycle row: only the reset threshold (PARTIAL_PIXEL when it splits the frame) is visible there.
# SK6812 (S14, Note 3): a low of less than 20 us is fine, so stretches of 5000 and 19340 ns (low 19980 ns, the largest 20 ns step
# below the bound) pass and 19360 ns (low exactly 20000 ns) and 60000 ns are LOW_ABOVE; 290000 ns exceeds its 80 us reset.
_1F = [(48, 0)]
_SPLIT = [(12, 12), (36, 12)]
B5_EXPECTED = {   # key -> {stretch_ns: (kinds, [(bits, partial) of each frame])}
    K_A: {5000: ({"CYCLE_ABOVE", "LOW_ABOVE"}, _1F), 19340: ({"CYCLE_ABOVE", "LOW_ABOVE"}, _1F),
          19360: ({"CYCLE_ABOVE", "LOW_ABOVE"}, _1F), 60000: ({"PARTIAL_PIXEL"}, _SPLIT), 290000: ({"PARTIAL_PIXEL"}, _SPLIT)},
    K_B: {5000: ({"HIGH_GAP"}, _1F), 19340: ({"HIGH_GAP"}, _1F), 19360: ({"HIGH_GAP"}, _1F),
          60000: ({"HIGH_GAP", "PARTIAL_PIXEL"}, _SPLIT), 290000: ({"HIGH_GAP", "PARTIAL_PIXEL"}, _SPLIT)},
    K_S7: {5000: ({"HIGH_GAP"}, _1F), 19340: ({"HIGH_GAP"}, _1F), 19360: ({"HIGH_GAP"}, _1F),
           60000: ({"HIGH_GAP", "PARTIAL_PIXEL"}, _SPLIT), 290000: ({"HIGH_GAP", "PARTIAL_PIXEL"}, _SPLIT)},
    K_2017: {5000: ({"HIGH_GAP"}, _1F), 19340: ({"HIGH_GAP"}, _1F), 19360: ({"HIGH_GAP"}, _1F), 60000: ({"HIGH_GAP"}, _1F),
             290000: ({"HIGH_GAP"}, _1F)},
    K_V5: {5000: ({"LOW_ABOVE"}, _1F), 19340: ({"LOW_ABOVE"}, _1F), 19360: ({"LOW_ABOVE"}, _1F), 60000: ({"LOW_ABOVE"}, _1F),
           290000: ({"PARTIAL_PIXEL"}, _SPLIT)},
    K_V6: {5000: ({"LOW_ABOVE"}, _1F), 19340: ({"LOW_ABOVE"}, _1F), 19360: ({"LOW_ABOVE"}, _1F), 60000: ({"LOW_ABOVE"}, _1F),
           290000: ({"PARTIAL_PIXEL"}, _SPLIT)},
    K_SK: {5000: (set(), _1F), 19340: (set(), _1F), 19360: ({"LOW_ABOVE"}, _1F), 60000: ({"LOW_ABOVE"}, _1F),
           290000: ({"PARTIAL_PIXEL"}, _SPLIT)},
}


def _run(W, key, edges, end, **kw):
    return W.decode(edges, W.VARIANTS[key], end=end, **kw)


def check_m03_b1(W):
    edges, end = W.ideal_edges([0x555555, 0xAAAAAA], t0h=400, t0l=840, t1h=800, t1l=440, reset=60500)
    for key in KEYS:
        r = _run(W, key, edges, end)
        assert set(r.kinds()) == B1_KINDS[key], (key, r.kinds())
        assert len(r.frames) == 1 and len(r.frames[0].bits) == 48, key
        if key in (K_A, K_B, K_S7):
            assert r.frames[0].latched and r.frames[0].reset_low_ns == 60500 and not r.unlatched, key
        else:   # 60.5 us is not > 80 / 280 / 300 us
            assert not r.frames[0].latched and r.frames[0].reset_low_ns is None and r.unlatched, key
    # an undecodable pulse poisons its pixel and is not read as a 0
    r = _run(W, K_V5, edges, end)
    assert r.pixels() == [None, None] and all(b.value is None for b in r.bits if b.high_ns == 400)
    assert "T0H" not in r.stats and r.stats["T1H"][2] == 24


def check_m03_b2(W):
    for key in KEYS:
        v = W.VARIANTS[key]
        for reset, latched in ((v.res_ns, False), (v.res_ns + 20, True)):
            edges, end = W.ideal_edges([0x123456], reset=reset, **SHIPPED)
            r = _run(W, key, edges, end)
            assert set(r.kinds()) == B2_KINDS[key], (key, reset, r.kinds())
            assert len(r.frames) == 1, key
            f = r.frames[0]
            assert f.latched is latched and r.unlatched is (not latched), (key, reset)
            assert f.reset_low_ns == (reset if latched else None), (key, reset)
            assert r.pixels() == ([None] if B2_KINDS[key] else [0x123456]), (key, r.pixels())


def check_m03_b3(W):
    edges, end = W.ideal_edges([0x555555], t0h=360, t0l=880, t1h=640, t1l=600, reset=400000)
    for key in KEYS:
        assert set(_run(W, key, edges, end).kinds()) == B3_KINDS[key], key


def check_m03_b4(W):
    v = W.VARIANTS[K_V6]
    e1, _ = W.ideal_edges([0xABC], reset=400000, **SHIPPED)
    first = e1[:24]
    fall12 = first[-1][0]
    e2, end = W.ideal_edges([0x123456], reset=400000, start=fall12 + 20000, **SHIPPED)
    r = W.decode(first + e2, v, end=end)
    assert r.kinds() == ["PARTIAL_PIXEL"]
    assert [(len(f.bits), f.partial, f.latched) for f in r.frames] == [(12, 12, True), (24, 0, True)]
    assert r.pixels() == [0x123456]
    assert r.violations == [W.Violation("PARTIAL_PIXEL", 0, 12, fall12, None, None, None)]
    assert r.frames[0].words == [] and r.frames[0].reset_low_ns == 400000 and r.frames[1].lead_low_ns == 400000
    assert not r.unlatched


def check_m03_b5(W):
    edges, end = W.ideal_edges([0x555555, 0xAAAAAA], reset=400000, **SHIPPED)
    for key in KEYS:
        for stretch, (kinds, shape) in B5_EXPECTED[key].items():
            s = stretch // 20
            shifted = edges[:24] + [(c + s, lv) for c, lv in edges[24:]]
            r = _run(W, key, shifted, end + s)
            assert set(r.kinds()) == kinds, (key, stretch, r.kinds())
            assert [(len(f.bits), f.partial) for f in r.frames] == shape, (key, stretch)
            assert r.frames[-1].latched, (key, stretch)


def check_m03_b6(W):
    v = W.VARIANTS[K_V6]
    r = W.decode([(100, 1)], v, end=5000)
    assert r.kinds() == ["STUCK_HIGH"] and r.bits == [] and r.frames == [] and r.unlatched is False
    assert r.violations == [W.Violation("STUCK_HIGH", 0, 0, 100, 98000, None, None)]
    # a line already high at t_start is an open pulse from t_start: with no edge at all it is stuck high from cycle 0
    r = W.decode([], v, end=5000, start_level=1)
    assert r.kinds() == ["STUCK_HIGH"] and r.violations == [W.Violation("STUCK_HIGH", 0, 0, 0, 100000, None, None)]
    r = W.decode([(100, 0)], v, end=5000, start_level=1)
    assert r.kinds() == ["HIGH_ABOVE"] and r.bits[0].high_ns == 2000 and r.bits[0].rise == 0
    assert r.frames[0].lead_low_ns is None
    # a pulse left open after complete bits: the open pulse is not a bit and the frame is unlatched
    edges, _ = W.ideal_edges([0x555555], reset=400000, **SHIPPED)
    r = W.decode(edges[:-1], v, end=edges[-1][0] + 1000)
    assert r.kinds() == ["STUCK_HIGH"] and len(r.bits) == 23 and r.unlatched
    assert r.violations[0].frame == 0 and r.violations[0].bit == 23 and r.violations[0].cycle == edges[-2][0]
    # a complete pulse followed by an open pulse: the low between them is judged against its T?L window (not measured to `end`)
    v5 = W.VARIANTS[K_V5]
    for rise2, kind, low_ns, bound in ((46, "LOW_BELOW", 560, 580), (69, "LOW_ABOVE", 1020, 1000)):   # a 0 (360 ns), then the low
        r = W.decode([(0, 1), (18, 0), (rise2, 1)], v5, end=2000)
        assert r.kinds() == sorted([kind, "STUCK_HIGH"]) and r.bits[0].low_ns == low_ns, (rise2, r.violations)
        assert r.violations == [W.Violation(kind, 0, 0, 18, low_ns, bound, "T0L"),
                                W.Violation("STUCK_HIGH", 0, 1, rise2, (2000 - rise2) * 20, None, None)], (rise2, r.violations)
        assert r.stats["T0L"] == (low_ns, low_ns, 1) and r.unlatched
    r = W.decode([(0, 1), (18, 0), (50, 1)], v5, end=2000)                                     # 640 ns after a 0 is inside T0L
    assert r.kinds() == ["STUCK_HIGH"] and r.bits[0].low_ns == 640
    # an open pulse after a reset starts a new frame
    r = W.decode([(10, 1), (28, 0), (20000, 1)], v, end=21000)
    assert r.violations == [W.Violation("PARTIAL_PIXEL", 0, 1, 28, None, None, None),
                            W.Violation("STUCK_HIGH", 1, 0, 20000, 20000, None, None)]
    assert [(f.latched, len(f.bits)) for f in r.frames] == [(True, 1)] and not r.unlatched


def check_m03_b7(W):
    v = W.VARIANTS[K_V6]
    edges, end = W.ideal_edges([0x555555], reset=400000, start=10, lead=1000, **SHIPPED)
    r = W.decode(edges, v, end=end, t_start=10)
    f = r.frames[0]
    assert f.lead_low_ns == 1000 and f.first_rise == 60 and f.reset_low_ns == 400000
    assert r.ok and r.pixels() == [0x555555]
    # a later frame's lead is the low since the previous fall (the reset), not the time since t_start
    e2, end2 = W.ideal_edges([0xAAAAAA], reset=400000, start=end, **SHIPPED)
    r = W.decode(edges + e2, v, end=end2, t_start=10)
    assert [f.lead_low_ns for f in r.frames] == [1000, 400000]
    assert r.frames[1].first_rise == end
    # t_start is the reference of the first lead whatever its value
    r = W.decode(edges, v, end=end, t_start=0)
    assert r.frames[0].lead_low_ns == 1200
    # ideal_edges: the exact trailing low, the exact end
    assert end == edges[-1][0] + 400000 // 20


def _decode_accepting(W, *args, **kw):
    """`W.decode`, with the model's own refusal of a waveform (ValueError, its documented argument error) reported
    as a failed check: a waveform that is valid must be decoded, not refused."""
    try:
        return W.decode(*args, **kw)
    except ValueError as e:
        raise AssertionError(f"decode refused a valid waveform: {e}") from e


def check_m03_b8(W):
    v = W.VARIANTS[K_V6]
    r = _decode_accepting(W, [(10, 1), (10, 0), (50, 1), (68, 0)], v, end=60000)
    assert len(r.bits) == 1 and r.bits[0].high_ns == 360 and r.bits[0].rise == 50
    r = _decode_accepting(W, [(10, 1), (12, 1), (28, 0)], v, end=60000)
    assert len(r.bits) == 1 and r.bits[0].rise == 10 and r.bits[0].high_ns == 360
    r = _decode_accepting(W, [(10, 1), (10, 0), (10, 1), (28, 0)], v, end=60000)
    assert len(r.bits) == 1 and r.bits[0].rise == 10
    r = _decode_accepting(W, [(10, 0), (10, 1), (28, 0)], v, end=60000)
    assert len(r.bits) == 1 and r.bits[0].rise == 10
    # an edge after `end` is ignored, an edge AT end counts
    r = W.decode([(10, 1), (28, 0), (70, 1)], v, end=60)
    assert len(r.bits) == 1 and r.kinds() == [] and r.unlatched
    r = W.decode([(10, 1), (28, 0)], v, end=28)
    assert len(r.bits) == 1 and r.bits[0].fall == 28 and r.kinds() == []
    r = W.decode([(10, 1), (28, 0)], v, end=27)
    assert r.bits == [] and r.kinds() == ["STUCK_HIGH"]
    r = W.decode([(10, 1), (28, 0), (74, 1)], v, end=74)           # a clean first bit (360 / 920 ns), then a rise AT end
    assert len(r.bits) == 1 and r.violations == [W.Violation("STUCK_HIGH", 0, 1, 74, 0, None, None)]
    # an edge to the level the line already has changes nothing
    r = W.decode([(5, 0), (10, 1), (28, 0), (30, 0)], v, end=60)
    assert len(r.bits) == 1 and r.bits[0].low_ns == 640
    # nothing at all
    r = W.decode([], v, end=100)
    assert (r.bits, r.frames, r.violations, r.unlatched, r.stats) == ([], [], [], False, {})


def check_m03_misuse(W):
    v = W.VARIANTS[K_V6]
    for args, kw in (([(5, 1), (3, 0)], dict(end=100)), ([(5, 1)], dict(end=100, t_start=10)),
                     ([(5, 2)], dict(end=100)), ([(5, 1)], dict(end=100, start_level=2)),
                     ([(5, 1)], dict(end=100, clk_ns=0)), ([(5, 1), (3, 0)], dict(end=1))):
        try:
            W.decode(args, v, **kw)
        except ValueError:
            continue
        raise AssertionError(f"decode({args}, {kw}) did not raise ValueError")
    for kw in (dict(t0h=350), dict(reset=50010), dict(lead=10)):
        d = dict(SHIPPED, reset=400000, lead=0)
        d.update(kw)
        try:
            W.ideal_edges([0x1], **d)
        except ValueError:
            continue
        raise AssertionError(f"ideal_edges({kw}) did not raise ValueError")
    for word in (-1, 0x1000000):
        try:
            W.ideal_edges([word], reset=400000, **SHIPPED)
        except ValueError:
            continue
        raise AssertionError(f"ideal_edges([{word:#x}]) did not raise ValueError")
    assert W.ideal_edges([], reset=400000, start=7, **SHIPPED) == ([], 7 + 20000)


def check_m03(W):
    for fn in (check_m03_b1, check_m03_b2, check_m03_b3, check_m03_b4, check_m03_b5, check_m03_b6, check_m03_b7,
               check_m03_b8, check_m03_misuse):
        fn(W)


# ---------------------------------------------------------------------------------------------------------------------
# M04: bit order and pixel words
# ---------------------------------------------------------------------------------------------------------------------

POOL = [0x000000, 0xFFFFFF, 0x800000, 0x000001, 0xA5C3E1, 0x0F0F0F]


def _bits(value, n):
    return [(value >> k) & 1 for k in range(n - 1, -1, -1)]


def _sequences():
    rng = random.Random(4)
    seqs = [[w] for w in POOL] + [[a, b] for a in POOL for b in POOL]
    for n in (3, 4, 5):
        seqs += [[rng.choice(POOL) for _ in range(n)] for _ in range(4)]
    return seqs


def check_m04(W):
    for key in KEYS:
        v, d = W.VARIANTS[key], CENTRE[key]
        # the generator itself: 0x12 = 00010010 goes out first, MSB first, as short and long highs
        edges, end = W.ideal_edges([0x123456], reset=v.res_ns + 1000, clk_ns=1, **d)
        highs = [edges[i + 1][0] - edges[i][0] for i in range(0, 48, 2)]
        assert highs[:8] == [d["t1h"] if b else d["t0h"] for b in _bits(0x12, 8)], key
        assert highs[8:16] == [d["t1h"] if b else d["t0h"] for b in _bits(0x34, 8)], key
        assert highs[16:] == [d["t1h"] if b else d["t0h"] for b in _bits(0x56, 8)], key
        # the decoder: G first, then R, then B
        r = W.decode(edges, v, end=end, clk_ns=1)
        assert r.ok, (key, r.violations[:3])
        assert r.pixels() == [0x123456], (key, r.pixels())
        assert [b.value for b in r.bits[:8]] == _bits(0x12, 8)
        assert [b.value for b in r.bits[8:16]] == _bits(0x34, 8)
        assert [b.value for b in r.bits[16:]] == _bits(0x56, 8)
        assert r.pixels() not in ([0x345612], [0x563412]), key
        # one-hot words: bit k of the word is the (23 - k)-th pulse of the pixel
        for k in range(23, -1, -1):
            e, end = W.ideal_edges([1 << k], reset=v.res_ns + 1000, clk_ns=1, **d)
            r = W.decode(e, v, end=end, clk_ns=1)
            assert r.ok and r.pixels() == [1 << k], (key, k, r.pixels())
            assert [b.value for b in r.bits].index(1) == 23 - k
        # sequences of 1..5 pixels
        for seq in _sequences():
            e, end = W.ideal_edges(seq, reset=v.res_ns + 1000, clk_ns=1, **d)
            r = W.decode(e, v, end=end, clk_ns=1)
            assert r.ok and r.pixels() == seq and len(r.frames) == 1 and r.frames[0].partial == 0, (key, seq)
        # two frames separated by a reset low
        e1, end1 = W.ideal_edges([0x123456, 0xA5C3E1], reset=v.res_ns + 1000, clk_ns=1, **d)
        e2, end2 = W.ideal_edges([0x0F0F0F], reset=v.res_ns + 1000, clk_ns=1, start=end1, **d)
        r = W.decode(e1 + e2, v, end=end2, clk_ns=1)
        assert len(r.frames) == 2 and r.pixels() == [0x123456, 0xA5C3E1, 0x0F0F0F] and r.ok, key
        assert [f.words for f in r.frames] == [[0x123456, 0xA5C3E1], [0x0F0F0F]]
        assert r.frames[1].lead_low_ns == v.res_ns + 1000 and r.frames[0].reset_low_ns == v.res_ns + 1000


# ---------------------------------------------------------------------------------------------------------------------
# M05: reset strictness
# ---------------------------------------------------------------------------------------------------------------------

# a low of exactly res_ns after bit 12 of [0x555555, 0xAAAAAA]: LOW_ABOVE / CYCLE_ABOVE where the sheet has an upper bound
# (SK6812: Note 3, less than 20 us)
M05_STRETCH_KINDS = {K_A: {"CYCLE_ABOVE", "LOW_ABOVE"}, K_B: {"CYCLE_ABOVE", "LOW_ABOVE"}, K_S7: {"CYCLE_ABOVE", "LOW_ABOVE"},
                     K_2017: {"CYCLE_ABOVE", "LOW_ABOVE"}, K_V5: {"LOW_ABOVE"}, K_V6: {"LOW_ABOVE"}, K_SK: {"LOW_ABOVE"}}


def check_m05(W):
    for key in KEYS:
        v = W.VARIANTS[key]
        for clk in (20, 1):
            # clk 20: the shipped waveform (its 1s are HIGH_GAP on three parts); clk 1: the variant's centre durations
            d = dict(SHIPPED) if clk == 20 else dict(CENTRE[key])
            gap = B2_KINDS[key] if clk == 20 else set()
            # trailing low: res_ns is not a reset, res_ns + one clock is
            for extra, latched in ((0, False), (clk, True)):
                e, end = W.ideal_edges([0x555555], reset=v.res_ns + extra, clk_ns=clk, **d)
                r = W.decode(e, v, end=end, clk_ns=clk)
                assert r.unlatched is (not latched) and r.frames[0].latched is latched, (key, clk, extra)
                assert r.frames[0].reset_low_ns == (v.res_ns + extra if latched else None), (key, clk, extra)
            # inside a frame: the same low after bit 12 stretches it (ONE frame) or splits it (TWO frames)
            e, end = W.ideal_edges([0x555555, 0xAAAAAA], reset=400000, clk_ns=clk, **d)
            for extra, split in ((0, False), (clk, True)):
                s = (v.res_ns + extra - d["t1l"]) // clk
                shifted = e[:24] + [(c + s, lv) for c, lv in e[24:]]
                r = W.decode(shifted, v, end=end + s, clk_ns=clk)
                if split:
                    assert set(r.kinds()) == {"PARTIAL_PIXEL"} | gap, (key, clk, r.kinds())
                    assert [(len(f.bits), f.partial) for f in r.frames] == [(12, 12), (36, 12)], (key, clk)
                    assert r.frames[0].reset_low_ns == v.res_ns + extra
                else:
                    assert set(r.kinds()) == (gap or M05_STRETCH_KINDS[key]), (key, clk, r.kinds())
                    assert [(len(f.bits), f.partial) for f in r.frames] == [(48, 0)], (key, clk)
                    assert r.bits[11].low_ns == v.res_ns


# ---------------------------------------------------------------------------------------------------------------------
# M06: record fields, ordering, margins
# ---------------------------------------------------------------------------------------------------------------------

def check_m06(W):
    V = W.Violation
    assert V._fields == ("kind", "frame", "bit", "cycle", "measured_ns", "bound_ns", "param")
    assert W.Bit._fields == ("frame", "index", "rise", "fall", "high_ns", "low_ns", "value")
    assert [f.name for f in dataclasses.fields(W.Frame)] == ["index", "bits", "words", "partial", "first_rise", "last_fall",
                                                             "latched", "reset_low_ns", "lead_low_ns"]
    assert [f.name for f in dataclasses.fields(W.Result)] == ["variant", "bits", "frames", "violations", "unlatched", "stats"]

    # (1) a clean sample: every field of the first, a middle and the last bit, the frame and the statistics
    centre = CENTRE[K_A]
    v = W.VARIANTS[K_A]
    res = v.res_ns + 1000
    edges, end = W.ideal_edges([0x555555], reset=res, clk_ns=1, **centre)
    r = W.decode(edges, v, end=end, clk_ns=1)
    assert r.ok is True and r.kinds() == [] and r.violations == [] and r.unlatched is False
    assert r.variant is v and len(r.bits) == 24
    last_fall = 12 * (350 + 800) + 11 * (700 + 600) + 700
    assert r.bits[0] == W.Bit(0, 0, 0, 350, 350, 800, 0)
    assert r.bits[1] == W.Bit(0, 1, 1150, 1850, 700, 600, 1)
    assert r.bits[23] == W.Bit(0, 23, last_fall - 700, last_fall, 700, res, 1)
    f = r.frames[0]
    assert (f.index, f.bits, f.words, f.partial) == (0, r.bits, [0x555555], 0)
    assert (f.first_rise, f.last_fall, f.latched, f.reset_low_ns, f.lead_low_ns) == (0, last_fall, True, res, 0)
    assert r.stats == {"T0H": (350, 350, 12), "T1H": (700, 700, 12), "T0L": (800, 800, 12), "T1L": (600, 600, 11),
                       "TCYC": (1150, 1300, 23)}
    assert r.pixels() == [0x555555]
    r.require_clean()
    assert r.margin("T0H") == 150 and r.margin("T1L") == 150 and r.margin("TCYC") == 500

    # (2) one sample per kind: the full violation record
    samples = [
        (K_A, dict(t0h=199), 12, V("HIGH_BELOW", 0, 0, 0, 199, 200, "T0H")),
        (K_A, dict(t0h=501), 12, V("HIGH_GAP", 0, 0, 0, 501, None, None)),
        (K_A, dict(t1h=851), 12, V("HIGH_ABOVE", 0, 1, 1150, 851, 850, "T1H")),
        (K_A, dict(t1l=449), 11, V("LOW_BELOW", 0, 1, 1850, 449, 450, "T1L")),
        (K_A, dict(t0l=951), 12, V("LOW_ABOVE", 0, 0, 350, 951, 950, "T0L")),
    ]
    for key, change, count, first in samples:
        d = dict(CENTRE[key])
        d.update(change)
        v, r = _probe_frame(W, key, d)
        assert len(r.violations) == count and r.violations[0] == first, (key, change, r.violations[:2])
        assert {x.kind for x in r.violations} == {first.kind}
        assert r.kinds() == [first.kind]
        assert isinstance(r.violations[0], tuple)
        if first.kind.startswith("HIGH"):
            assert r.pixels() == [None]                                # the undecodable pulse poisons the pixel
            assert r.bits[first.bit].value is None
    # CYCLE_* and LOW_* of one bit: the cycle row starts at the rise, the low row at the fall, and the list is in time order
    d = dict(CENTRE[K_S7], t0l=749)
    _, r = _probe_frame(W, K_S7, d)
    assert r.violations[:2] == [V("CYCLE_BELOW", 0, 0, 0, 1099, 1100, "TCYC"), V("LOW_BELOW", 0, 0, 350, 749, 750, "T0L")]
    assert len(r.violations) == 24 and r.kinds() == ["CYCLE_BELOW", "LOW_BELOW"]
    d = dict(CENTRE[K_S7], t0l=1051)
    _, r = _probe_frame(W, K_S7, d)
    assert r.violations[:2] == [V("CYCLE_ABOVE", 0, 0, 0, 1401, 1400, "TCYC"), V("LOW_ABOVE", 0, 0, 350, 1051, 1050, "T0L")]
    assert r.kinds() == ["CYCLE_ABOVE", "LOW_ABOVE"]
    keys = [(x.cycle, W.KINDS.index(x.kind)) for x in r.violations]
    assert keys == sorted(keys)

    # (3) kinds() is sorted and distinct; the other kinds' records are pinned in M03 (PARTIAL_PIXEL, STUCK_HIGH)
    edges, end = W.ideal_edges([0x555555, 0xAAAAAA], t0h=400, t0l=840, t1h=800, t1l=440, reset=60500)
    r = _run(W, K_V6, edges, end)
    assert r.kinds() == ["CYCLE_BELOW", "HIGH_GAP", "LOW_BELOW"] and len(r.violations) > 3
    order = [(x.cycle, W.KINDS.index(x.kind)) for x in r.violations]
    assert order == sorted(order)

    # (4) require_clean: silent when clean, an AssertionError naming at most 5 violations otherwise
    assert len(r.violations) > 5
    try:
        r.require_clean()
    except AssertionError as e:
        message = str(e)
    else:
        raise AssertionError("require_clean did not raise")
    assert message.count("HIGH_GAP") + message.count("LOW_BELOW") + message.count("CYCLE_BELOW") == 5, message
    _, bad = _probe_frame(W, K_A, dict(CENTRE[K_A], t0h=199))
    assert len(bad.violations) == 12
    try:
        bad.require_clean()
    except AssertionError as e:
        assert str(e).count("HIGH_BELOW") == 5, str(e)
    else:
        raise AssertionError("require_clean did not raise")

    # (5) margins of the shipped waveform (360 / 920 / 640 / 640, cycle 1280)
    edges, end = W.ideal_edges([0x555555, 0xAAAAAA], reset=400000, **SHIPPED)
    want = {K_V6: (20, 80, 60, 60, 30), K_A: (140, 30, 90, 110, 570), K_SK: (40, 120, 40, 440, 80), K_V5: (20, 80, 60, 60, None)}
    for key, margins in want.items():
        r = _run(W, key, edges, end)
        assert tuple(r.margin(p) for p in W.PARAMS) == margins, (key, [r.margin(p) for p in W.PARAMS])
    # the upper bound binds: S7 with T0H at its maximum and a 0 code cycle of exactly 1400
    _, r = _probe_frame(W, K_S7, dict(t0h=500, t0l=900, t1h=900, t1l=350))
    assert r.ok and r.margin("T0H") == 0 and r.margin("TCYC") == 0 and r.margin("T0L") == 150 and r.margin("T1L") == 150
    # a negative margin is outside the window; a parameter with no data has none
    edges, end = W.ideal_edges([0x555555], t0h=400, t0l=840, t1h=800, t1l=440, reset=400000)
    r = _run(W, K_A, edges, end)
    assert r.margin("T1L") == -10 and r.margin("T0H") == 100
    r = W.decode([(0, 1), (18, 0)], W.VARIANTS[K_V6], end=18)
    assert r.margin("T0L") is None and r.margin("TCYC") is None and r.margin("T0H") == 20
    try:
        r.margin("T2H")
    except ValueError:
        pass
    else:
        raise AssertionError("margin of an unknown parameter did not raise")


# ---------------------------------------------------------------------------------------------------------------------
# M07: adapters, large cycle numbers
# ---------------------------------------------------------------------------------------------------------------------

def check_m07(W):
    edges, end = W.ideal_edges([0x123456, 0xFEDCBA], reset=400000, **SHIPPED)
    plain = {key: _run(W, key, edges, end) for key in KEYS}
    # a PinBus.events list: other pins interleaved, the baseline event kept
    events = [(0, 10, 0), (0, 9, 0), (3, 11, 1)]
    for c, lv in edges:
        events.append((c, 10, lv))
        if c % 7 == 0:
            events.append((c, 9, 1 - lv))
    events.append((end + 5, 9, 1))
    got = W.edges_from_events(events, 10)
    assert got == [(0, 0)] + edges
    log = [(t, p, v) for (t, p, v) in events if p in (9, 10)]
    got_log = W.edges_from_pin_log(log, 10)
    assert got_log == got and W.edges_from_pin_log(log, 9) == [(t, v) for (t, p, v) in log if p == 9]
    assert W.edges_from_events(events, 12) == [] and W.edges_from_pin_log(log, 11) == []
    for key in KEYS:
        assert _run(W, key, got, end) == plain[key], key
        assert _run(W, key, got_log, end) == plain[key], key
    # ISS-sized cycle numbers decode like small ones
    shift = 2 ** 32 + 7
    big = [(c + shift, lv) for c, lv in edges]
    for key in KEYS:
        a = _run(W, key, big, end + shift, t_start=shift)
        b = plain[key]
        assert a.kinds() == b.kinds() and a.pixels() == b.pixels() and a.stats == b.stats, key
        assert [(x.rise - shift, x.fall - shift, x.high_ns, x.low_ns, x.value) for x in a.bits] == \
               [(x.rise, x.fall, x.high_ns, x.low_ns, x.value) for x in b.bits]
        assert [(x.cycle - shift, x.kind, x.measured_ns) for x in a.violations] == \
               [(x.cycle, x.kind, x.measured_ns) for x in b.violations]
        assert [f.lead_low_ns for f in a.frames] == [f.lead_low_ns for f in b.frames]


# ---------------------------------------------------------------------------------------------------------------------
# M08, M09: the oracle
# ---------------------------------------------------------------------------------------------------------------------

def _grid(pers):
    for per in pers:
        for t0h in range(8, 30):
            for t1h in range(24, 50):
                yield per, t0h, t1h, dict(t0h=t0h * 20, t0l=(per - t0h) * 20, t1h=t1h * 20, t1l=(per - t1h) * 20)


def check_m08(W, pers=(62, 63, 64, 65)):
    points = 0
    for per, t0h, t1h, d in _grid(pers):
        for key in KEYS:
            v = W.VARIANTS[key]
            edges, end = W.ideal_edges([0x555555], reset=v.res_ns + 20, **d)
            got = sorted(W.decode(edges, v, end=end).kinds())
            want = sorted(W.predict_kinds(v, **d))
            assert got == want, (key, per, t0h, t1h, got, want)
            points += 1
    assert points == 7 * 22 * 26 * len(pers)


def _feasible(W, pers=range(56, 72)):
    table = {}
    for per, t0h, t1h, d in _grid(pers):
        table[(per, t0h, t1h)] = {key: not W.predict_kinds(W.VARIANTS[key], **d) for key in KEYS}
    return table


def check_m09(W):
    table = _feasible(W)

    def clean(keys):
        return [p for p, r in table.items() if all(r[k] for k in keys)]

    assert len(table) == 16 * 22 * 26
    assert clean(KEYS) == []                                                          # (a)
    assert clean([K_A, K_B, K_S7, K_V5]) == []                                        # (b)
    assert clean([K_A, K_B, K_S7, K_2017]) == []
    assert clean([K_B, K_2017, K_V5]) == []
    both = clean([K_B, K_V5, K_V6])                                                   # (c)
    assert len(both) == 56 and {(per - t1h) * 20 for per, _, t1h in both} <= {580, 600}
    default = clean([K_A, K_V5, K_V6, K_SK])                                          # (d)
    assert len(default) == 60 and (64, 18, 32) in default
    legacy = clean([K_A, K_B, K_S7, K_SK])                                            # (e)
    assert len(legacy) == 60 and (63, 18, 39) in legacy
    for (per, t0h, t1h), expected in (((64, 18, 32), KINDS_DEFAULT), ((63, 18, 39), KINDS_LEGACY)):      # (f)
        d = dict(t0h=t0h * 20, t0l=(per - t0h) * 20, t1h=t1h * 20, t1l=(per - t1h) * 20)
        assert {k: set(W.predict_kinds(W.VARIANTS[k], **d)) for k in KEYS} == expected


# ---------------------------------------------------------------------------------------------------------------------
# M10, M11: independence, fuzz, partition
# ---------------------------------------------------------------------------------------------------------------------

ALLOWED_IMPORTS = {"__future__", "dataclasses", "typing", "collections", "enum", "math", "functools", "itertools"}
FORBIDDEN_TEXT = ("tools.tempo", "iss.py", "ws2812.s", "fw/examples")


def check_independence(source: str):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import"
            roots = [(node.module or "").split(".")[0]]
        else:
            continue
        assert set(roots) <= ALLOWED_IMPORTS, f"import outside the allowed set: {roots}"
    doc = tree.body[0]
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant) and isinstance(doc.value.value, str)
    assert "NOT from fw/examples/ws2812.s" in doc.value.value
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node is not doc.value:
            low = node.value.lower()
            for bad in FORBIDDEN_TEXT:
                assert bad not in low, f"{bad!r} in string constant {node.value!r}"


def random_waveform(seed: int):
    """(edges, decode kwargs) of a seeded random waveform: repeated cycles, zero widths, redundant edges, pulses of 1..400 cycles
    and lows of 1..30000 cycles mixed with datasheet-like pulses; sorted, never before t_start."""
    rng = random.Random(seed)
    noise = rng.choice((0.002, 0.02, 0.3, 0.8))
    t_start = rng.choice((0, 0, rng.randint(1, 1000)))
    start_level = rng.choice((0, 0, 0, 1))
    t = t_start + rng.randint(0, 40)
    level = start_level
    edges = []
    for _ in range(rng.randint(0, 150)):
        if rng.random() < noise:
            roll = rng.random()
            if roll < 0.2:
                level = rng.randint(0, 1)                 # a second edge at the same cycle: the later one wins
            elif roll < 0.4:
                pass                                      # an edge to the level the line already has
            else:
                level ^= 1
            edges.append((t, level))
            t += rng.choice((0, rng.randint(1, 400), rng.randint(1, 30000), rng.randint(1, 5)))
            continue
        level ^= 1
        edges.append((t, level))
        if level:
            t += rng.choice((16, 18, 32, 34, rng.randint(1, 400)) if noise > 0.1 else (16, 18, 32, 34))
        else:
            long_low = rng.random() < 0.02
            t += rng.randint(2400, 30000) if long_low else rng.choice((30, 40, 44, 46))
    end = t + rng.randint(0, 30000)
    return edges, dict(end=end, t_start=t_start, start_level=start_level)


def check_m10_fuzz(W, seeds=range(300)):
    for seed in seeds:
        edges, kw = random_waveform(seed)
        for key in KEYS:
            W.decode(edges, W.VARIANTS[key], **kw)


def check_m11(W, seeds=range(300)):
    for seed in seeds:
        edges, kw = random_waveform(seed)
        for key in KEYS:
            v = W.VARIANTS[key]
            r = W.decode(edges, v, **kw)
            flat = [b for f in r.frames for b in f.bits]
            assert flat == r.bits, (seed, key)                                          # every bit in exactly one frame, in order
            assert all(len(f.bits) >= 1 for f in r.frames)
            assert sum(len(f.words) for f in r.frames) * 24 + sum(f.partial for f in r.frames) == len(r.bits), (seed, key)
            assert all(f.partial == len(f.bits) % 24 and len(f.words) == len(f.bits) // 24 for f in r.frames)
            assert [f.index for f in r.frames] == list(range(len(r.frames)))
            assert all((b.frame, b.index) == (f.index, i) for f in r.frames for i, b in enumerate(f.bits))
            assert all(f.latched for f in r.frames[:-1]), (seed, key)                   # only the last frame can be unlatched
            assert r.unlatched == bool(r.frames and not r.frames[-1].latched)
            stuck = [x for x in r.violations if x.kind == "STUCK_HIGH"]
            for i, f in enumerate(r.frames):
                assert (f.reset_low_ns is not None) == f.latched
                assert f.first_rise == f.bits[0].rise and f.last_fall == f.bits[-1].fall
                if not f.latched:
                    continue
                assert f.reset_low_ns > v.res_ns and f.reset_low_ns == f.bits[-1].low_ns
                nxt = f.last_fall + f.reset_low_ns // W.CLK_NS
                follow = {kw["end"]}
                if i + 1 < len(r.frames):
                    follow.add(r.frames[i + 1].first_rise)
                follow.update(x.cycle for x in stuck)
                assert nxt in follow, (seed, key, i, nxt, follow)
                assert f.partial == 0 or any(x.kind == "PARTIAL_PIXEL" and x.frame == i for x in r.violations)
            assert all(x.kind in W.KINDS for x in r.violations)
            order = [(x.cycle, W.KINDS.index(x.kind)) for x in r.violations]
            assert order == sorted(order), (seed, key)
            assert r.kinds() == sorted(set(x.kind for x in r.violations))


# ---------------------------------------------------------------------------------------------------------------------
# M12: the model's mutants
# ---------------------------------------------------------------------------------------------------------------------

CHECKS = {
    "m01": check_m01, "m02": check_m02, "m03_b1": check_m03_b1, "m03_b2": check_m03_b2, "m03_b3": check_m03_b3,
    "m03_b4": check_m03_b4, "m03_b5": check_m03_b5, "m03_b6": check_m03_b6, "m03_b7": check_m03_b7, "m03_b8": check_m03_b8,
    "m03_misuse": check_m03_misuse, "m04": check_m04, "m05": check_m05, "m06": check_m06, "m07": check_m07,
    "m08": lambda W: check_m08(W, pers=(64,)), "m09": check_m09,
    "m10_fuzz": lambda W: check_m10_fuzz(W, range(40)), "m11": lambda W: check_m11(W, range(40)),
}

# (id, intent, old text, new text, killing check).  Each `old` must occur exactly once in ws2812.py.
# The first fourteen rows are the required intents (i01..i14), the rest are extra.
MODEL_MUTANTS = [
    ("i01", "reset test '>' -> '>='",
     "is_reset = low_ns > res_ns", "is_reset = low_ns >= res_ns", "m05"),
    ("i02", "window lower bound inclusive -> exclusive",
     "return lo is not None and x < lo", "return lo is not None and x <= lo", "m02"),
    ("i03", "window upper bound inclusive -> exclusive",
     "return hi is not None and x > hi", "return hi is not None and x >= hi", "m02"),
    ("i04", "bit order MSB first -> LSB first",
     "        x = (x << 1) | v\n", "        x = (x >> 1) | (v << 7)\n", "m04"),
    ("i05", "G,R,B packing -> R,G,B",
     "words.append((g << 16) | (r << 8) | b)", "words.append((r << 16) | (g << 8) | b)", "m04"),
    ("i06", "a '1' judged against the t0l window",
     '(variant.t0l, "T0L") if value == 0 else (variant.t1l, "T1L")',
     '(variant.t0l, "T0L") if value in (0, 1) else (variant.t1l, "T1L")', "m02"),
    ("i07", "an undecodable high counted as a 0",
     "            value = None\n            if _below(high_ns, variant.t0h[0]):",
     "            value = 0\n            if _below(high_ns, variant.t0h[0]):", "m03_b1"),
    ("i08", "HIGH_GAP merged into HIGH_BELOW",
     'Violation("HIGH_GAP", *where, rise, high_ns, None, None)',
     'Violation("HIGH_BELOW", *where, rise, high_ns, None, None)', "m02"),
    ("i09", "cycle check skipped",
     "            if variant.cycle is not None:\n", "            if False:\n", "m03_b3"),
    ("i10", "PARTIAL_PIXEL not recorded",
     "if latched and partial:", "if False and partial:", "m03_b4"),
    ("i11", "STUCK_HIGH not recorded",
     "    if open_rise is not None:\n        violations.append(Violation(\"STUCK_HIGH\"",
     "    if False:\n        violations.append(Violation(\"STUCK_HIGH\"", "m03_b6"),
    ("i12", "same-cycle edges not merged (zero-width pulse)",
     "if merged and merged[-1][0] == cycle:", "if False and merged and merged[-1][0] == cycle:", "m03_b8"),
    ("i13", "the last bit's low judged against T?L before a reset",
     "if not is_reset and nxt is not None and value is not None:", "if value is not None:", "m02"),
    ("i14", "lead_low_ns measured from t_start always",
     "lead = None if prev_fall is None else (rise - prev_fall) * clk_ns",
     "lead = None if prev_fall is None else (rise - t_start) * clk_ns", "m03_b7"),
    # -- extra: the same families, other sites ------------------------------------------------------------------------
    ("x01", "a reset-length low with a following rise judged against T?L",
     "if not is_reset and nxt is not None and value is not None:", "if nxt is not None and value is not None:", "m04"),
    ("x02", "an unlatched trailing low judged against T?L",
     "if not is_reset and nxt is not None and value is not None:", "if not is_reset and value is not None:", "m03_b2"),
    ("x03", "first lead measured from cycle 0, not t_start",
     "prev_fall = t_start if start_level == 0 else None", "prev_fall = 0 if start_level == 0 else None", "m03_b7"),
    ("x04", "an edge AT end ignored",
     "        if cycle > end:\n            continue", "        if cycle >= end:\n            continue", "m03_b8"),
    ("x05", "an edge after end counted",
     "        if cycle > end:\n            continue", "        if cycle > end + 1000:\n            continue", "m03_b8"),
    ("x06", "equal cycles rejected as unsorted",
     "        if cycle < last:", "        if cycle <= last:", "m03_b8"),
    ("x07", "unsorted edges accepted",
     "        if cycle < last:", "        if cycle < last - 10 ** 12:", "m03_misuse"),
    ("x08", "a pulse open at t_start ignored",
     "open_rise = t_start if start_level == 1 else None", "open_rise = None", "m03_b6"),
    ("x09", "STUCK_HIGH measured in cycles, not ns",
     "(end - open_rise) * clk_ns", "(end - open_rise)", "m03_b6"),
    ("x10", "partial pixel count modulo 12",
     "partial = len(cur) % 24", "partial = len(cur) % 12", "m03_b4"),
    ("x11", "the unlatched flag never set",
     "unlatched = bool(cur)", "unlatched = False", "m03_b2"),
    ("x12", "a poisoned pixel read as 0",
     "        if None in vals:\n            words.append(None)", "        if None in vals:\n            words.append(0)", "m03_b1"),
    ("x13", "HIGH_ABOVE tested against the T0H window",
     "elif _above(high_ns, variant.t1h[1]):", "elif _above(high_ns, variant.t0h[1]):", "m02"),
    ("x14", "LOW_ABOVE tested against the lower bound",
     "elif _above(low_ns, lwin[1]):", "elif _above(low_ns, lwin[0]):", "m02"),
    ("x15", "CYCLE_ABOVE tested against the lower bound",
     "elif _above(high_ns + low_ns, variant.cycle[1]):", "elif _above(high_ns + low_ns, variant.cycle[0]):", "m02"),
    ("x16", "cycle lower bound off by one",
     "if _below(high_ns + low_ns, variant.cycle[0]):", "if _below(high_ns + low_ns, variant.cycle[0] + 1):", "m02"),
    ("x17", "violations left unsorted",
     "violations.sort(key=lambda v: (v.cycle, KINDS.index(v.kind)))", "violations.sort(key=lambda v: 0)", "m06"),
    ("x18", "statistics keep the wrong extreme",
     "stats[param] = (x, x, 1) if old is None else (min(old[0], x), max(old[1], x), old[2] + 1)",
     "stats[param] = (x, x, 1) if old is None else (max(old[0], x), min(old[1], x), old[2] + 1)", "m06"),
    ("x19", "statistics count not incremented",
     "max(old[1], x), old[2] + 1)", "max(old[1], x), old[2])", "m06"),
    ("x20", "margin from the wrong end of the observed range (lower bound)",
     "gaps.append(seen[0] - win[0])", "gaps.append(seen[1] - win[0])", "m06"),
    ("x21", "margin from the wrong end of the observed range (upper bound)",
     "gaps.append(win[1] - seen[1])", "gaps.append(win[1] - seen[0])", "m06"),
    ("x22", "margin without the upper bound",
     "        if win[1] is not None:\n            gaps.append", "        if False:\n            gaps.append", "m06"),
    ("x23", "kinds() not distinct",
     "return sorted({v.kind for v in self.violations})", "return sorted([v.kind for v in self.violations])", "m06"),
    ("x24", "require_clean names six violations",
     "self.violations[:5])", "self.violations[:6])", "m06"),
    ("x25", "require_clean never raises",
     "        if not self.violations:\n            return\n", "        if True:\n            return\n", "m06"),
    ("x26", "pixels() drops the poisoned pixels",
     "return [w for f in self.frames for w in f.words]", "return [w for f in self.frames for w in f.words if w is not None]", "m03_b1"),
    ("x27", "events adapter keeps the wrong pins",
     "for (cycle, p, level) in events if p == pin]", "for (cycle, p, level) in events if p != pin]", "m07"),
    ("x28", "pin_log adapter keeps the wrong pins",
     "for (t, p, level) in pin_log if p == pin]", "for (t, p, level) in pin_log if p != pin]", "m07"),
    ("x29", "ideal_edges swaps the 0 and 1 highs",
     "t += c_t1h if one else c_t0h", "t += c_t0h if one else c_t1h", "m04"),
    ("x30", "ideal_edges sends the low byte first",
     "for k in range(23, -1, -1):", "for k in range(24):", "m04"),
    ("x31", "ideal_edges reset one clock too long",
     "return edges, last_fall + c_reset", "return edges, last_fall + c_reset + 1", "m03_b7"),
    ("x32", "ideal_edges ignores the lead",
     "t = start + c_lead", "t = start", "m03_b7"),
    ("x33", "ideal_edges accepts a duration that is not a clock multiple",
     "    if ns % clk_ns:\n", "    if False:\n", "m03_misuse"),
    ("x34", "predict_kinds: lower bound exclusive",
     "return (lo is None or lo <= x) and (hi is None or x <= hi)", "return (lo is None or lo < x) and (hi is None or x <= hi)", "m02"),
    ("x35", "predict_kinds: upper bound exclusive",
     "return (lo is None or lo <= x) and (hi is None or x <= hi)", "return (lo is None or lo <= x) and (hi is None or x < hi)", "m02"),
    ("x36", "predict_kinds: cycle lower bound exclusive",
     "if high + low < cyc[0]:", "if high + low <= cyc[0]:", "m02"),
    ("x37", "predict_kinds: cycle upper bound exclusive",
     "elif cyc[1] is not None and high + low > cyc[1]:", "elif cyc[1] is not None and high + low >= cyc[1]:", "m02"),
    ("x38", "predict_kinds: a 1 judged against the T0L window",
     "win = variant.t0l if within(high, variant.t0h) else variant.t1l", "win = variant.t0l", "m02"),
    ("x39", "predict_kinds: HIGH_GAP reported as HIGH_ABOVE",
     '                found.add("HIGH_GAP")', '                found.add("HIGH_ABOVE")', "m02"),
    ("x40", "the lead of a frame after a reset lost",
     "            close_frame(True, low_ns)", "            close_frame(True, low_ns)\n            prev_fall = None", "m03_b7"),
    ("x41", "SK6812: the printed upper bound of T0L (Note 3) dropped",
     "(200, 400), (800, _LT_20US), (600, 1000)", "(200, 400), (800, None), (600, 1000)", "m01"),
    ("x42", "SK6812: the printed upper bound of T1L (Note 3) dropped",
     "(600, 1000), (200, _LT_20US), (1200, None)", "(600, 1000), (200, None), (1200, None)", "m02"),
    ("x43", "SK6812: 'less than 20 us' read as inclusive (20000 ns)",
     "_LT_20US = 19_999", "_LT_20US = 20_000", "m02"),
    ("x44", "SK6812: the heading's 1850 ns applied to the code period (D10)",
     "(200, _LT_20US), (1200, None), 80_000", "(200, _LT_20US), (1200, 1850), 80_000", "m01"),
    ("x45", "the low before a pulse still open at `end` measured to `end`, not to that rise",
     "nxt = pulses[i + 1][0] if i + 1 < len(pulses) else open_rise", "nxt = pulses[i + 1][0] if i + 1 < len(pulses) else None",
     "m03_b6"),
]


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


def _model_source() -> str:
    return Path(W.__file__).read_text(encoding="utf-8")


def _killed(source: str, old: str, new: str, check, name: str) -> bool:
    assert source.count(old) == 1, f"{name}: the old text must occur exactly once, found {source.count(old)}: {old!r}"
    mutated = source.replace(old, new)
    assert mutated != source
    mod = exec_copy(mutated, name)
    try:
        try:
            check(mod)
        except AssertionError:      # the check rejected the result; any other exception type is a harness error and propagates
            return True
        return False
    finally:
        sys.modules.pop(name, None)


# ---------------------------------------------------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------------------------------------------------

def test_m01_table_is_the_printed_text():
    check_m01(W)


def test_m01_parser_reads_every_printed_form():
    assert parse_window("0.35us +-150ns") == (200, 500)
    assert parse_window("1.25us +-150ns") == (1100, 1400)
    assert parse_window("1.25us +-600ns") == (650, 1850)
    assert parse_window("220ns~380ns") == (220, 380)
    assert parse_window("750ns~1.6us") == (750, 1600)
    assert parse_window("580ns~1us") == (580, 1000)
    assert parse_window(">=1.25us") == (1250, None)
    assert parse_window("0.2/0.3/0.4us") == (200, 400)
    assert parse_window("0.8/--/--us") == (800, None)
    assert parse_window("0.6/0.67/1.0us") == (600, 1000)
    assert parse_window("1.20/--/--us") == (1200, None)
    assert parse_window("<20us") == (None, 19999)
    assert [parse_reset(t) for t in ("above 50us", ">300us", ">280us", ">80us", ">=50us")] == [50_000, 300_000, 280_000, 80_000, 50_000]
    with pytest.raises(AssertionError):
        parse_window("about 1us")


def test_m02_window_bounds():
    check_m02(W)


def test_m02_table_p_probes_every_finite_bound():
    check_table_p_covers_every_printed_bound()


def test_m03_named_bad_waveforms():
    check_m03(W)


def test_m04_order_and_words():
    check_m04(W)


def test_m05_reset_strictness():
    check_m05(W)


def test_m06_records():
    check_m06(W)


def test_m07_adapters():
    check_m07(W)


def test_m08_predict_matches_decode():
    check_m08(W)


def test_m09_feasibility():
    check_m09(W)


def test_m10_independence():
    source = _model_source()
    check_independence(source)
    check_m10_fuzz(W)
    # the guard is real: a source that imports the ISS, or names the firmware in a string, is refused
    for bad in ("import tools.tempo.iss\n", "from tools.tempo import isa\n", "import os\n"):
        with pytest.raises(AssertionError):
            check_independence(source.replace("from __future__ import annotations\n", "from __future__ import annotations\n" + bad, 1))
    for text in ("fw/examples/ws2812.s", "tools.tempo", "iss.py", "ws2812.s"):
        with pytest.raises(AssertionError):
            check_independence(source + f"\n_X = {text!r}\n")


def test_m11_fuzz_partition():
    check_m11(W)


def test_m12_unmutated_copy_passes_every_check():
    mod = exec_copy(_model_source(), "ws2812_clean_copy")
    try:
        assert mod is not W
        for name, check in CHECKS.items():
            check(mod)
    finally:
        sys.modules.pop("ws2812_clean_copy", None)


def test_m12_model_mutants_are_killed():
    source = _model_source()
    ids = [row[0] for row in MODEL_MUTANTS]
    assert len(ids) == len(set(ids))
    assert [i for i in ids if i.startswith("i")] == [f"i{n:02d}" for n in range(1, 15)], "the 14 required intents"
    assert len(MODEL_MUTANTS) >= 14
    survivors = []
    for mid, intent, old, new, killer in MODEL_MUTANTS:
        assert killer in CHECKS, (mid, killer)
        if not _killed(source, old, new, CHECKS[killer], f"ws2812_mutant_{mid}"):
            survivors.append(f"{mid} ({intent}) survived {killer}")
    assert not survivors, "model mutants not killed by their designated check:\n  " + "\n  ".join(survivors)


@pytest.mark.slow
def test_s_m08_full():
    check_m08(W, pers=range(56, 72))


@pytest.mark.slow
def test_s_m11_fuzz_5000():
    check_m10_fuzz(W, range(5000))
    check_m11(W, range(5000))
