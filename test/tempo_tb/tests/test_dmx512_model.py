"""Self-tests of the DMX512-A peer model (tempo_tb/models/dmx512.py): no TEMPO, no ISS, no cocotb.  The model is written from
secondary sources (Open Lighting wiki, The DMX Wiki, ETC FAQ, Microchip AN1076, SparkFun) and the UART convention, so these
tests pin it to the printed numbers before any firmware is judged by it: every constant is re-typed below as the text the source
prints and parsed by a small parser of this file, the encoder is pinned to hand-computed edges, encode -> decode round trips run
over random packets, every limit is probed on the limit and one cycle outside it for both roles, and the named bad waveforms
(framing errors, a break inside a slot, a cut observation) are decoded.  The last test (M12) runs source-mutated copies of the
model through the same checks: a model that cannot fail proves nothing.

Structure: every check is a function chk_*(M) that takes the model MODULE; the pytest tests call it with the real module and the
mutation test calls it with mutated copies.  Cycle counts below are at 50 MHz: 1 us = 50 cycles, one bit = 200 cycles.
"""

from __future__ import annotations

import random
import re
import sys
import types
from pathlib import Path

import pytest

from tempo_tb.models import dmx512 as D

CLK = 50_000_000


def sec(cycles):
    return cycles / CLK


# ---------------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------------

def kinds(M, edges, **kw):
    return M.decode(edges, **kw).kinds()


def both(M, edges, **kw):
    return {role: M.decode(edges, role=role, **kw) for role in ("tx", "rx")}


def two_packets(M, *, break_c=8800, mab_c=600, mbb_c=100_000, slots=(0,)):
    return M.ideal_edges([list(slots), list(slots)], break_s=sec(break_c), mab_s=sec(mab_c), mbb_s=sec(mbb_c))


def b2b_wave(M, total):
    """Two packets whose break-to-break is exactly `total` cycles: break 8800 + MAB 600 + 2 slots 4400 + mtbs + mbb."""
    mtbs = 0 if total <= 50_000_000 else 25_000_000
    mbb = total - 13_800 - mtbs
    return M.ideal_edges([[0, 0xFF], [0]], mtbs_s=sec(mtbs), mbb_s=sec(mbb))


def move(edges, cycle, delta):
    assert any(c == cycle for c, _ in edges), f"no edge at cycle {cycle}"
    return [(c + delta, lv) if c == cycle else (c, lv) for c, lv in edges]


# Hand-computed waveform used by several checks: break 0..8800, MAB 8800..9400, slot 0 (0x00) 9400..11600,
# slot 1 (0xFF) 11600..13800.
BASE = [(0, 0), (8800, 1), (9400, 0), (11200, 1), (11600, 0), (11800, 1)]
# Same with slot 1 = 0x01: fall 11600, rise at boundary 1, fall at 2, rise at boundary 9.
BASE01 = [(0, 0), (8800, 1), (9400, 0), (11200, 1), (11600, 0), (11800, 1), (12000, 0), (13400, 1)]


# ---------------------------------------------------------------------------------------------------------------------
# constants: the facts as the sources print them, and a parser of its own
# ---------------------------------------------------------------------------------------------------------------------

FACTS = {
    "BIT_S":              ("4 us", "bit time of 250 kbit/s"),
    "BIT_MIN_S":          ("3.92 us", "[MCHP] lower bound of 3.92 .. 4.02 us"),
    "BIT_MAX_PRINTED_S":  ("4.02 us", "[MCHP] upper bound as printed"),
    "BIT_MAX_S":          ("4.08 us", "D1: symmetric reading of [MCHP]"),
    "BREAK_TX_MIN_S":     ("92 us", "[TDW][ETC] transmitter break minimum"),
    "BREAK_TYP_S":        ("176 us", "[TDW] typical break"),
    "BREAK_RX_MIN_S":     ("88 us", "[OL][SF] receiver break minimum"),
    "MAB_TX_MIN_S":       ("12 us", "[TDW][ETC][MCHP] transmitter MAB minimum"),
    "MAB_RX_MIN_S":       ("8 us", "[OL] receiver MAB minimum (4 us for backward compatibility, D3)"),
    "MAB_MAX_S":          ("1 s", "[TDW][MCHP] MAB maximum, below 1 s"),
    "MTBS_MAX_S":         ("1 s", "[OL] mark time between slots, below 1 s"),
    "MBB_MAX_S":          ("1 s", "[OL] mark before break, below 1 s"),
    "B2B_TX_MIN_S":       ("1204 us", "[OL][MCHP] transmitter break to break minimum"),
    "B2B_TX_MAX_S":       ("1 s", "[OL][MCHP] transmitter break to break maximum"),
    "B2B_RX_MIN_S":       ("1196 us", "[OL] receiver break to break minimum"),
    "B2B_RX_MAX_S":       ("1.25 s", "[OL] receiver break to break maximum"),
}


def parse_time(text):
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(us|ms|s)\s*", text)
    assert m, f"cannot parse {text!r}"
    return float(m.group(1)) * {"us": 1e-6, "ms": 1e-3, "s": 1.0}[m.group(2)]


def chk_constants(M):
    for name, (text, _src) in FACTS.items():
        assert getattr(M, name) == pytest.approx(parse_time(text), rel=1e-12), name
    assert M.CLK_HZ == 50_000_000
    assert M.BIT_S == pytest.approx(1 / 250_000, rel=1e-12)          # 250 kbit/s
    assert M.SLOTS_MAX == 513 == 1 + 512                            # [SF] start code + 512 data slots
    assert M.NULL_START_CODE == 0x00                                 # [SF]
    assert M.BIT_MIN_S < M.BIT_S < M.BIT_MAX_S
    assert M.BREAK_RX_MIN_S < M.BREAK_TX_MIN_S < M.BREAK_TYP_S       # D2
    assert M.MAB_RX_MIN_S < M.MAB_TX_MIN_S
    assert M.B2B_RX_MIN_S < M.B2B_TX_MIN_S < M.B2B_TX_MAX_S < M.B2B_RX_MAX_S


def chk_slot_bits(M):
    assert M.slot_bits(0x00) == [0] + [0] * 8 + [1, 1]
    assert M.slot_bits(0xFF) == [0] + [1] * 8 + [1, 1]
    assert M.slot_bits(0x01) == [0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 1]          # bit 0 first
    assert M.slot_bits(0x80) == [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1]          # bit 7 last
    assert M.slot_bits(0xA5) == [0, 1, 0, 1, 0, 0, 1, 0, 1, 1, 1]          # 1010 0101 read from the right
    for b in range(256):
        bits = M.slot_bits(b)
        assert len(bits) == 11 and bits[0] == 0 and bits[9:] == [1, 1]
        assert sum(v << i for i, v in enumerate(bits[1:9])) == b
    for bad in (-1, 256, "a", None):
        with pytest.raises(ValueError):
            M.slot_bits(bad)


def chk_ideal_edges_exact(M):
    assert M.ideal_edges([[0x00]]) == [(0, 0), (8800, 1), (9400, 0), (11200, 1)]
    assert M.ideal_edges([[0xFF]]) == [(0, 0), (8800, 1), (9400, 0), (9600, 1)]
    assert M.ideal_edges([[0x00], [0x00]], mbb_s=sec(1000)) == [
        (0, 0), (8800, 1), (9400, 0), (11200, 1), (12600, 0), (21400, 1), (22000, 0), (23800, 1)]
    assert M.ideal_edges([[0xFF, 0xFF]], mtbs_s=sec(100)) == [(0, 0), (8800, 1), (9400, 0), (9600, 1), (11700, 0), (11900, 1)]
    assert M.ideal_edges([[0x00]], t0=7, break_s=100e-6, mab_s=20e-6)[:2] == [(7, 0), (5007, 1)]
    assert M.ideal_edges([[0x00, 0xFF]]) == BASE[:4] + [(11600, 0), (11800, 1)]
    assert M.ideal_edges([]) == []


def chk_ideal_edges_rounding(M):
    # a 1 MHz clock makes half cycles easy: round half up
    kw = dict(clk_hz=1_000_000, mab_s=1e-6)
    assert M.ideal_edges([[]], break_s=2.5e-6, **kw)[:2] == [(0, 0), (3, 1)]
    assert M.ideal_edges([[]], break_s=1.5e-6, **kw)[:2] == [(0, 0), (2, 1)]
    assert M.ideal_edges([[]], break_s=3.5e-6, **kw)[:2] == [(0, 0), (4, 1)]
    assert M.ideal_edges([[]], break_s=0.5e-6, **kw)[:2] == [(0, 0), (1, 1)]
    assert M.ideal_edges([[]], break_s=2.4e-6, **kw)[:2] == [(0, 0), (2, 1)]
    # float noise must not move an edge: 176 us at 50 MHz is exactly 8800 cycles
    assert M.ideal_edges([[0]])[1] == (8800, 1)


def chk_ideal_edges_levels(M):
    e = M.ideal_edges([[0xFF, 0xFF, 0x00, 0x81], [0xFF]], mbb_s=sec(70_000))
    lv = [x[1] for x in e]
    assert lv[0] == 0 and all(a != b for a, b in zip(lv, lv[1:]))
    assert [x[0] for x in e] == sorted(x[0] for x in e)


def chk_roundtrip_fixed(M):
    pk = [[0x00, 1, 2, 3, 0xFF], [0xCC, 0x55], [0x17]]
    e = M.ideal_edges(pk, mtbs_s=5e-6, mbb_s=2e-3)
    for role, r in both(M, e).items():
        r.require_clean()
        assert [p.slots for p in r.packets] == pk
        assert [p.start_code for p in r.packets] == [0x00, 0xCC, 0x17]
        assert [p.complete for p in r.packets] == [True, True, False]
        assert r.packets[0].t_break == 0 and r.packets[0].break_cycles == 8800 and r.packets[0].mab_cycles == 600
        assert r.packets[0].slot_starts == [9400 + i * 2450 for i in range(5)]
        assert r.packets[0].mtbs == [250] * 4
        assert r.packets[0].mbb == 100_000
        assert r.packets[0].b2b == 8800 + 600 + 5 * 2200 + 4 * 250 + 100_000
        assert r.packets[1].b2b == r.packets[1].mbb + 8800 + 600 + 2 * 2200 + 250
        assert r.packets[2].b2b is None and r.packets[2].mbb is None and r.packets[2].mtbs == []


def chk_roundtrip_random(M, trials=12):
    rnd = random.Random(20261027)
    for trial in range(trials):
        npk = rnd.randint(1, 3)
        pk = []
        for _ in range(npk):
            n = rnd.choice([1, 2, rnd.randint(1, 512), rnd.randint(1, 512), 512])
            sc = rnd.choice([0x00, 0x17, 0xCC, rnd.randrange(256)])
            pk.append([sc] + [rnd.randrange(256) for _ in range(n)])
        mtbs = rnd.choice([0, 0, rnd.randint(1, 3000)])
        mbb = 60_200 + rnd.randint(0, 5000)
        brk = rnd.choice([4600, 8800, 8800, rnd.randint(4600, 20_000)])
        mab = rnd.choice([600, rnd.randint(600, 5000)])
        e = M.ideal_edges(pk, t0=rnd.randint(0, 50), break_s=sec(brk), mab_s=sec(mab), mtbs_s=sec(mtbs), mbb_s=sec(mbb))
        t0 = e[0][0]
        for role, r in both(M, e).items():
            r.require_clean()
            assert [p.slots for p in r.packets] == pk, (trial, role)
            t = t0
            for i, p in enumerate(r.packets):
                assert p.t_break == t and p.break_cycles == brk and p.mab_cycles == mab
                assert p.start_code == pk[i][0]
                starts = [t + brk + mab + k * (2200 + mtbs) for k in range(len(pk[i]))]
                assert p.slot_starts == starts
                assert p.mtbs == [mtbs] * (len(pk[i]) - 1)
                end_of_last = starts[-1] + 2200
                if i < npk - 1:
                    assert p.complete and p.mbb == mbb and p.b2b == end_of_last + mbb - t
                    t = end_of_last + mbb
                else:
                    assert not p.complete and p.mbb is None and p.b2b is None


def chk_start_codes(M):
    assert M.NULL_START_CODE == 0
    for sc in (0x00, 0x17, 0xCC):
        r = M.decode(M.ideal_edges([[sc, 9, 8]]))
        r.require_clean()
        assert r.packets[0].start_code == sc and r.packets[0].slots == [sc, 9, 8]
    r = M.decode(M.ideal_edges([[]]))
    assert r.packets[0].slots == [] and r.packets[0].start_code is None and r.ok       # D4: no minimum slot count


def chk_bit_extremes(M):
    data = [0x00, 0xAA, 0x55, 0xFF, 0x01, 0x80, 0xA5, 0x5A, 0xC3]
    for bit_c in (196, 200, 204):
        e = M.ideal_edges([data], bit_s=sec(bit_c))
        for role, r in both(M, e).items():
            r.require_clean()
            assert r.packets[0].slots == data, (bit_c, role)
    # the MBB/MTBS a transmitter at 4.08 us shows is the slack of its slot over the nominal one
    r = M.decode(M.ideal_edges([[0, 0]], bit_s=sec(204)))
    assert r.packets[0].mtbs == [44]
    r = M.decode(M.ideal_edges([[0, 0]], bit_s=sec(196)))
    assert r.packets[0].mtbs == [0]
    # one cycle outside the bit-time range: 195 cycles = 3.90 us, 205 cycles = 4.10 us
    for bit_c in (195, 205):
        for role, r in both(M, M.ideal_edges([[0xAA, 0xAA]], bit_s=sec(bit_c))).items():
            assert "BIT_TIMING" in r.kinds(), (bit_c, role)


def chk_break_limits(M):
    for brk, tx, rx in ((4600, [], []), (4599, ["BREAK_SHORT"], []), (4400, ["BREAK_SHORT"], []), (6000, [], [])):
        e = two_packets(M, break_c=brk)
        assert kinds(M, e, role="tx") == tx, brk
        assert kinds(M, e, role="rx") == rx, brk
    e = two_packets(M, break_c=4399)                               # below 88 us: not a break at all
    for role in ("tx", "rx"):
        r = M.decode(e, role=role)
        assert r.packets == [] and r.kinds() == ["SPACE"]
    r = M.decode(two_packets(M, break_c=4400), role="rx")
    assert len(r.packets) == 2 and r.packets[0].break_cycles == 4400
    # no maximum on the break: 100 ms
    assert kinds(M, two_packets(M, break_c=5_000_000), role="tx") == []


def chk_mab_limits(M):
    for mab, tx, rx in ((600, [], []), (599, ["MAB_SHORT"], []), (400, ["MAB_SHORT"], []), (399, ["MAB_SHORT"], ["MAB_SHORT"]),
                        (10_000, [], [])):
        e = two_packets(M, mab_c=mab)
        assert kinds(M, e, role="tx") == tx, mab
        assert kinds(M, e, role="rx") == rx, mab
    # below 1 s: 49 999 999 cycles pass, 50 000 000 do not
    for role in ("tx", "rx"):
        assert kinds(M, M.ideal_edges([[0]], mab_s=sec(49_999_999)), role=role) == []
        r = M.decode(M.ideal_edges([[0]], mab_s=sec(50_000_000)), role=role)
        assert r.kinds() == ["MAB_LONG"] and r.packets[0].mab_cycles == 50_000_000


def chk_b2b_short(M):
    for total, tx, rx in ((60_200, [], []), (60_199, ["B2B_SHORT"], []), (59_800, ["B2B_SHORT"], []),
                          (59_799, ["B2B_SHORT"], ["B2B_SHORT"]), (14_000, ["B2B_SHORT"], ["B2B_SHORT"])):
        e = b2b_wave(M, total)
        assert kinds(M, e, role="tx") == tx, total
        assert kinds(M, e, role="rx") == rx, total
        assert M.decode(e).packets[0].b2b == total


def chk_b2b_long(M):
    for total, tx, rx in ((50_000_000, [], []), (50_000_001, ["B2B_LONG"], []), (62_500_000, ["B2B_LONG"], []),
                          (62_500_001, ["B2B_LONG"], ["B2B_LONG"])):
        e = b2b_wave(M, total)
        assert kinds(M, e, role="tx") == tx, total
        assert kinds(M, e, role="rx") == rx, total


def chk_mtbs(M):
    for role in ("tx", "rx"):
        r = M.decode(M.ideal_edges([[0, 0]], mtbs_s=sec(49_999_999)), role=role)
        assert r.ok and r.packets[0].mtbs == [49_999_999]
        r = M.decode(M.ideal_edges([[0, 0]], mtbs_s=sec(50_000_000)), role=role)
        assert r.kinds() == ["MTBS_LONG"] and r.packets[0].mtbs == [50_000_000]


def chk_mbb(M):
    # the receiver limit is only the 1 s MBB; the transmitter's 1 s break-to-break bites first
    assert kinds(M, M.ideal_edges([[0], [0]], mbb_s=sec(49_999_999)), role="rx") == []
    assert kinds(M, M.ideal_edges([[0], [0]], mbb_s=sec(50_000_000)), role="rx") == ["MBB_LONG"]
    assert kinds(M, M.ideal_edges([[0], [0]], mbb_s=sec(49_988_400)), role="tx") == []             # b2b = 50 000 000
    assert kinds(M, M.ideal_edges([[0], [0]], mbb_s=sec(49_988_401)), role="tx") == ["B2B_LONG"]
    assert kinds(M, M.ideal_edges([[0], [0]], mbb_s=sec(50_000_000)), role="tx") == ["B2B_LONG", "MBB_LONG"]
    # with `end` given, the open mark after the last slot counts too
    e = M.ideal_edges([[0]])
    last_slot_end = 9400 + 2200
    assert kinds(M, e, role="rx", end=last_slot_end + 49_999_999) == []
    assert kinds(M, e, role="rx", end=last_slot_end + 50_000_000) == ["MBB_LONG"]
    assert kinds(M, e, role="rx") == []                              # end=None: no judgement of the open mark


def chk_slots_max(M):
    for role in ("tx", "rx"):
        r = M.decode(M.ideal_edges([[0xA5] * 513]), role=role)
        r.require_clean()
        assert len(r.packets[0].slots) == 513
        r = M.decode(M.ideal_edges([[0xA5] * 514]), role=role)
        assert r.kinds() == ["SLOTS"] and len(r.violations) == 1 and len(r.packets[0].slots) == 514
        assert r.violations[0].cycle == r.packets[0].slot_starts[513]


def chk_bit_timing(M):
    # slot 1 = 0x01: edges at boundaries 1 (rise, +200), 2 (fall, +400), 9 (rise, +1800) after the start fall at 11600
    for cycle, base_off, k in ((11800, 200, 1), (12000, 400, 2), (13400, 1800, 9)):
        lo, hi = k * 196 - base_off, k * 204 - base_off
        for d in (lo, hi, 0):
            r = M.decode(move(BASE01, cycle, d))
            r.require_clean()
            assert r.packets[0].slots == [0, 1]
        for d in (lo - 1, hi + 1):
            r = M.decode(move(BASE01, cycle, d))
            assert r.kinds() == ["BIT_TIMING"], (k, d)
            assert r.packets[0].slots == [0, 1] and len(r.violations) == 1


def chk_bit_timing_late_edges_still_read(M):
    # every edge of the slot late by its full allowance (a 4.08 us slot) and early by its full allowance: data intact
    for bit_c in (196, 204):
        data = [0, 0x69, 0x96, 0x0F, 0xF0, 0x7E]
        r = M.decode(M.ideal_edges([data], bit_s=sec(bit_c)))
        r.require_clean()
        assert r.packets[0].slots == data


def chk_framing_start(M):
    e = move(BASE, 11800, -120)                       # start bit low for 80 cycles = 1.6 us: reads 1 at its sample point
    r = M.decode(e)
    assert r.kinds() == ["BIT_TIMING", "FRAMING"] and r.packets[0].slots == [0, 0xFF]
    e = move(BASE, 11800, -160)                       # 40 cycles = 0.8 us, under a quarter bit: a glitch, not a slot
    r = M.decode(e)
    assert r.kinds() == ["SPACE"] and r.packets[0].slots == [0]
    e = move(BASE, 11800, -150)                       # 50 cycles: exactly a quarter bit starts a slot
    assert "FRAMING" in kinds(M, e)
    e = move(BASE, 11800, -151)
    assert kinds(M, e) == ["SPACE"]


def chk_framing_stop1(M):
    e = BASE + [(13400, 0), (13600, 1)]               # 0xFF slot, first stop bit forced low (boundary 9 to 10)
    r = M.decode(e)
    assert r.kinds() == ["FRAMING"] and r.packets[0].slots == [0, 0xFF]
    e = [x for x in BASE01 if x[0] != 13400] + [(13600, 1)]      # 0x01 slot with stop 1 low: the low runs to boundary 10
    r = M.decode(e)
    assert r.kinds() == ["FRAMING"] and r.packets[0].slots == [0, 1]


def chk_framing_stop2(M):
    e = BASE + [(13600, 0), (13800, 1)]               # second stop bit forced low (boundary 10 to 11)
    r = M.decode(e)
    assert r.kinds() == ["STOP2"] and r.packets[0].slots == [0, 0xFF]
    e = BASE + [(13400, 0), (13800, 1)]               # both
    assert kinds(M, e) == ["FRAMING", "STOP2"]


def chk_glitch_between_slots(M):
    e = M.ideal_edges([[0, 0xFF, 0x55]], mtbs_s=sec(1000))
    # slot 0 ends 11600, slot 1 starts 12600; a 30-cycle low at 12000 in the mark between them
    e2 = sorted(e + [(12000, 0), (12030, 1)])
    r = M.decode(e2)
    assert r.kinds() == ["SPACE"] and r.packets[0].slots == [0, 0xFF, 0x55]
    assert r.violations[0].cycle == 12000
    # a low before the first break is a space outside any packet
    r = M.decode([(0, 0), (30, 1)] + [(c + 1000, lv) for c, lv in M.ideal_edges([[0]])])
    assert r.kinds() == ["SPACE"] and len(r.packets) == 1


def chk_partial(M):
    first = [x for x in M.ideal_edges([[0, 0xFF]]) if x[0] <= 12599]
    second = M.ideal_edges([[0, 7]], t0=12600)
    for role, r in both(M, first + second).items():
        assert "PARTIAL" in r.kinds() and len(r.packets) == 2
        p = r.packets[0]
        assert p.slots == [0] and p.complete and "PARTIAL" in p.errors and p.mbb is None and p.b2b == 12600
        assert r.packets[1].slots == [0, 7] and r.packets[1].errors == []
        assert [v.cycle for v in r.violations if v.kind == "PARTIAL"] == [12600]
    # a break exactly at the earliest slot end is not inside the slot
    second = M.ideal_edges([[0, 7]], t0=11600 + 2156)
    first = [x for x in M.ideal_edges([[0, 0xFF]]) if x[0] <= 11600 + 2155]
    assert "PARTIAL" not in kinds(M, first + second, role="rx")
    second = M.ideal_edges([[0, 7]], t0=11600 + 2155)
    first = [x for x in M.ideal_edges([[0, 0xFF]]) if x[0] <= 11600 + 2154]
    assert "PARTIAL" in kinds(M, first + second, role="rx")


def chk_truncated(M):
    e = M.ideal_edges([[0, 0xFF]])
    r = M.decode(e, end=12600)
    assert r.kinds() == ["TRUNCATED"] and r.packets[0].slots == [0] and not r.packets[0].complete
    assert kinds(M, e, end=11600 + 2155) == ["TRUNCATED"]
    assert kinds(M, e, end=11600 + 2156) == []
    assert kinds(M, e) == []                                         # end=None: the observation ends at the last edge
    # end counts the edge AT end and ignores later ones
    r = M.decode(M.ideal_edges([[0]]), end=9400)
    assert r.kinds() == ["TRUNCATED"]
    r = M.decode(M.ideal_edges([[0]]), end=9399)
    assert r.ok and r.packets[0].slots == [] and r.packets[0].mab_cycles == 9399 - 8800


def chk_roles_differ(M):
    e = M.ideal_edges([[0], [0]], break_s=sec(4500), mab_s=sec(500), mbb_s=sec(52_800))     # 90 us, 10 us, 1200 us
    assert M.decode(e, role="tx").kinds() == ["B2B_SHORT", "BREAK_SHORT", "MAB_SHORT"]
    assert M.decode(e, role="rx").kinds() == []
    # a break with no slots, then another break
    e = M.ideal_edges([[], []], mbb_s=sec(60_000))
    r = M.decode(e)
    assert len(r.packets) == 2 and r.packets[0].slots == [] and r.packets[0].b2b == 69_400


def chk_normalisation(M):
    base = M.ideal_edges([[0, 0xA5, 0x00], [0x17, 1]], mtbs_s=sec(100), mbb_s=sec(70_000))
    ref = M.decode(base)
    ref.require_clean()
    mess = []
    for c, lv in base:
        mess += [(c, lv), (c, lv), (c + 1, lv)]          # duplicates and an equal-level repeat one cycle later
    mess += [(base[2][0], 1 - base[2][1]), (base[2][0], base[2][1])]       # same cycle, the later wins
    mess.reverse()
    mess = [(c, lv) for c, lv in mess]
    r = M.decode(mess)
    assert r.packets == ref.packets and r.violations == ref.violations
    assert M.decode([(c + 0.0, lv) for c, lv in base]).packets[0].slots == [0, 0xA5, 0x00]


def chk_api_misuse(M):
    with pytest.raises(ValueError):
        M.decode([], role="master")
    with pytest.raises(ValueError):
        M.decode([], clk_hz=0)
    assert M.decode([]).packets == [] and M.decode([]).ok


def chk_no_raise_random(M, n=300):
    rnd = random.Random(512)
    kinds_all = set(M.KINDS)
    for i in range(n):
        scale = rnd.choice([3, 60, 250, 3000, 70_000, 60_000_000])
        k = rnd.randint(0, 30)
        edges, t = [], rnd.choice([0, 0, -5, 17])
        for _ in range(k):
            t += rnd.randint(0, scale)
            edges.append((t if rnd.random() < 0.8 else t + 0.5, rnd.choice([0, 1])))
        if rnd.random() < 0.3:
            rnd.shuffle(edges)
        end = rnd.choice([None, None, rnd.randint(0, scale * 5)])
        r = M.decode(edges, role=rnd.choice(["tx", "rx"]), end=end, clk_hz=rnd.choice([CLK, CLK, 1e6, 123_456_789]))
        assert set(r.kinds()) <= kinds_all
        assert [v.cycle for v in r.violations] == sorted(v.cycle for v in r.violations)
        for p in r.packets:
            assert all(0 <= s <= 255 for s in p.slots) and len(p.mtbs) == max(0, len(p.slots) - 1)
            assert len(p.slot_starts) == len(p.slots)
            assert (p.start_code is None) == (not p.slots)
    # perturbed valid waveforms
    base = M.ideal_edges([[0, 0x12, 0xFE], [0xCC, 3]], mtbs_s=sec(300), mbb_s=sec(70_000))
    for i in range(n):
        e = list(base)
        for _ in range(rnd.randint(1, 4)):
            j = rnd.randrange(len(e))
            e[j] = (e[j][0] + rnd.randint(-250, 250), e[j][1])
        if rnd.random() < 0.2:
            e.insert(rnd.randrange(len(e)), (rnd.randint(0, 100_000), rnd.choice([0, 1])))
        M.decode(e, role=rnd.choice(["tx", "rx"]), end=rnd.choice([None, rnd.randint(0, 120_000)]))


def chk_violation_order_and_listing(M):
    e = M.ideal_edges([[0, 0xFF, 0xFF]], break_s=sec(4500), mab_s=sec(500))
    e = e + [(26_000, 0), (26_030, 1)]
    r = M.decode(sorted(move(e, 7400, 5)))
    assert [v.cycle for v in r.violations] == sorted(v.cycle for v in r.violations)
    assert r.kinds() == sorted(set(r.kinds())) and len(r.kinds()) >= 4
    with pytest.raises(AssertionError) as ei:
        r.require_clean()
    assert "BREAK_SHORT" in str(ei.value) and "violation" in str(ei.value)
    M.decode(M.ideal_edges([[0, 1]])).require_clean()


def chk_stats(M):
    r = M.decode(M.ideal_edges([[0, 0xFF, 0x55]], mtbs_s=sec(250)))
    assert r.stats["break_min"] == r.stats["break_max"] == 8800
    assert r.stats["mab_min"] == r.stats["mab_max"] == 600
    assert r.stats["mtbs_min"] == r.stats["mtbs_max"] == 250
    assert r.stats["edge_dev_max"] == 0
    r = M.decode(M.ideal_edges([[0xAA]], bit_s=sec(204)))
    assert r.stats["edge_dev_max"] == pytest.approx(32)            # last edge at boundary 8, 4 cycles late per bit
    assert M.decode([]).stats == {}


CHECKS = [
    chk_constants, chk_slot_bits, chk_ideal_edges_exact, chk_ideal_edges_rounding, chk_ideal_edges_levels,
    chk_roundtrip_fixed, chk_roundtrip_random, chk_start_codes, chk_bit_extremes, chk_break_limits, chk_mab_limits,
    chk_b2b_short, chk_b2b_long, chk_mtbs, chk_mbb, chk_slots_max, chk_bit_timing, chk_bit_timing_late_edges_still_read,
    chk_framing_start, chk_framing_stop1, chk_framing_stop2, chk_glitch_between_slots, chk_partial, chk_truncated,
    chk_roles_differ, chk_normalisation, chk_api_misuse, chk_no_raise_random, chk_violation_order_and_listing, chk_stats,
]


# ---------------------------------------------------------------------------------------------------------------------
# M12: the model's mutants
# ---------------------------------------------------------------------------------------------------------------------

MUTANTS = [
    ("m01", "transmitter break minimum 92 us -> 88 us", "BREAK_TX_MIN_S = 92e-6", "BREAK_TX_MIN_S = 88e-6"),
    ("m02", "data most significant bit first (decode)", "value |= b[1 + i] << i", "value |= b[1 + i] << (7 - i)"),
    ("m03", "sample at k * bit instead of (k + 0.5) * bit", "level_at(f + (i + 0.5) * lim.nom)", "level_at(f + i * lim.nom)"),
    ("m04", "transmitter break-to-break minimum 1204 -> 1196 us", "B2B_TX_MIN_S = 1204e-6", "B2B_TX_MIN_S = 1196e-6"),
    ("m05", "second stop bit unchecked", "if b[10] != 1:", "if False:"),
    ("m06", "receiver MAB minimum 8 us -> 4 us", "MAB_RX_MIN_S = 8e-6", "MAB_RX_MIN_S = 4e-6"),
    ("m07", "slot limit 513 -> 514", "SLOTS_MAX = 513", "SLOTS_MAX = 514"),
    ("m08", "MTBS limit exclusive -> inclusive", "if mtbs >= lim.mtbs_max:", "if mtbs > lim.mtbs_max:"),
    ("m09", "a low of exactly the receiver break minimum is not a break", "if low_len >= lim.brk_rx:", "if low_len > lim.brk_rx:"),
    ("m10", "bit time upper bound 4.08 -> 4.02 us", "BIT_MAX_S = 4.08e-6", "BIT_MAX_S = 4.02e-6"),
    ("m11", "receiver break-to-break maximum 1.25 -> 1.0 s", "B2B_RX_MAX_S = 1.25", "B2B_RX_MAX_S = 1.0"),
    ("m12", "a break inside a slot not detected", "if cut is not None:", "if False:"),
    ("m13", "first stop bit must read 0", "if b[9] != 1:", "if b[9] != 0:"),
    ("m14", "no glitch filter", "self.glitch = self.nom / 4", "self.glitch = 0"),
    ("m15", "BREAK_SHORT at exactly the transmitter minimum", "if brk < lim.brk_tx:", "if brk <= lim.brk_tx:"),
    ("m16", "MAB_LONG exclusive -> inclusive swapped", "if mab >= lim.mab_max:", "if mab > lim.mab_max:"),
    ("m17", "B2B_LONG at exactly the maximum", "elif b2b > lim.b2b_max:", "elif b2b >= lim.b2b_max:"),
    ("m18", "TRUNCATED at exactly the earliest slot end", "if end is not None and end < win_end:",
     "if end is not None and end <= win_end:"),
    ("m19", "bit grid never checked", "if not any(i * lim.bmin - _EPS <= d <= i * lim.bmax + _EPS for i in range(1, 11)):",
     "if False:"),
    ("m20", "slot_bits most significant bit first", "[(byte >> i) & 1 for i in range(8)]", "[(byte >> i) & 1 for i in range(7, -1, -1)]"),
    ("m21", "slot window = nominal 11 bits instead of the earliest end", "win_end = f + lim.slot_min", "win_end = f + lim.slot_nom"),
    ("m22", "receiver uses the transmitter MAB minimum", "self.mab_min = c(MAB_TX_MIN_S) if tx else c(MAB_RX_MIN_S)",
     "self.mab_min = c(MAB_TX_MIN_S)"),
]


def exec_copy(source: str, name: str):
    """A module object built from `source`, registered in sys.modules while it runs (dataclasses looks its module up)."""
    mod = types.ModuleType(name)
    mod.__file__ = f"<{name}>"
    sys.modules[name] = mod
    try:
        exec(compile(source, mod.__file__, "exec"), mod.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def _caught_by(mod):
    caught = []
    for chk in CHECKS:
        try:
            if chk is chk_roundtrip_random:
                chk(mod, trials=3)
            elif chk is chk_no_raise_random:
                chk(mod, n=40)
            else:
                chk(mod)
        except AssertionError:      # the check rejected the result; any other exception type is a harness error and propagates
            caught.append(chk.__name__)
    return caught


# ---------------------------------------------------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------------------------------------------------

def test_constants_are_the_printed_facts():
    """Every constant against the text its source prints (OL, TDW, ETC, MCHP, SF), parsed by this file."""
    chk_constants(D)


def test_parse_time_reads_the_forms_used():
    assert parse_time("92 us") == pytest.approx(92e-6)
    assert parse_time("1.25 s") == 1.25
    assert parse_time("3 ms") == pytest.approx(3e-3)
    with pytest.raises(AssertionError):
        parse_time("fast")


def test_slot_bits_vectors():
    """0x00, 0xFF, 0x01, 0x80, 0xA5 and all 256 values: start 0, LSB first, two stop bits of 1; out-of-range raises."""
    chk_slot_bits(D)


def test_ideal_edges_hand_computed():
    """Break, MAB, slot, MTBS and MBB edges against numbers worked out by hand at 50 MHz."""
    chk_ideal_edges_exact(D)


def test_ideal_edges_round_half_up():
    """An edge at x.5 cycles goes up; float noise on 176 us does not move an edge."""
    chk_ideal_edges_rounding(D)


def test_ideal_edges_only_level_changes():
    """Consecutive edges alternate in level and cycles never decrease."""
    chk_ideal_edges_levels(D)


def test_roundtrip_fixed_packets():
    """Three packets with mark gaps decode to the same slots, start codes, slot starts, MTBS, MBB and break-to-break."""
    chk_roundtrip_fixed(D)


def test_roundtrip_random_packets():
    """Random packets of 1..512 data slots with random start codes, break and MAB lengths and gaps decode back exactly."""
    chk_roundtrip_random(D)


def test_start_codes_and_empty_packet():
    """0x00, 0x17 and 0xCC are read as slot 0; a packet with no slot is allowed (D4: no minimum slot count in any source)."""
    chk_start_codes(D)


def test_bit_time_extremes_and_one_cycle_beyond():
    """3.92 and 4.08 us bits decode clean with the data intact; 3.90 and 4.10 us raise BIT_TIMING."""
    chk_bit_extremes(D)


def test_break_limits_both_roles():
    """tx 92 us / 4599 cycles; rx 88 us / 4399 cycles (below it the low is no break); tx also flags 88..92 us."""
    chk_break_limits(D)


def test_mab_limits_both_roles():
    """tx 12 us, rx 8 us, each probed one cycle below; MAB at 1 s is MAB_LONG, one cycle less is not."""
    chk_mab_limits(D)


def test_break_to_break_minimum_both_roles():
    """tx 1204 us (60 200 cycles), rx 1196 us (59 800 cycles), each with one cycle less."""
    chk_b2b_short(D)


def test_break_to_break_maximum_both_roles():
    """tx 1 s, rx 1.25 s, each with one cycle more."""
    chk_b2b_long(D)


def test_mtbs_limit():
    """Mark time between slots: just under 1 s passes, 1 s is MTBS_LONG; the reported value is exact."""
    chk_mtbs(D)


def test_mbb_limit():
    """Mark before break: 1 s is MBB_LONG for rx; for tx the 1 s break-to-break maximum bites first; the open mark counts with end."""
    chk_mbb(D)


def test_slot_count_limit():
    """513 slots (start code + 512) pass in both roles, 514 raise SLOTS once, at the 514th slot."""
    chk_slots_max(D)


def test_bit_edge_tolerance_both_sides():
    """Edges at boundaries 1, 2 and 9 pass at k*3.92 and k*4.08 us from the start bit, and fail one cycle beyond either."""
    chk_bit_timing(D)


def test_slots_at_the_tolerance_edges_still_read():
    """A slot whose every edge sits at the late or early limit decodes to the right byte."""
    chk_bit_timing_late_edges_still_read(D)


def test_start_bit_glitch():
    """A start bit that reads 1 at its sample point is FRAMING; a low under a quarter bit is a SPACE glitch, no slot."""
    chk_framing_start(D)


def test_first_stop_bit_low():
    """A first stop bit forced low is FRAMING, the byte is still recorded."""
    chk_framing_stop1(D)


def test_second_stop_bit_low():
    """A second stop bit forced low is STOP2 and not FRAMING; both low is both."""
    chk_framing_stop2(D)


def test_glitch_between_slots_and_before_first_break():
    """A 0.6 us low in the mark between slots is SPACE and costs no slot; a low before the first break is SPACE."""
    chk_glitch_between_slots(D)


def test_break_inside_a_slot_is_partial():
    """D6: a break whose fall is inside a slot ends the packet as PARTIAL and starts the next; at the slot end it is not partial."""
    chk_partial(D)


def test_observation_cut_inside_a_slot_is_truncated():
    """TRUNCATED only when `end` is given and falls before the slot's earliest end; an edge AT end counts."""
    chk_truncated(D)


def test_tx_and_rx_judge_differently():
    """A 90 us break, 10 us MAB and 1200 us break-to-break pass rx and fail tx; zero-slot packets decode."""
    chk_roles_differ(D)


def test_edge_list_normalisation():
    """Unsorted, duplicated, same-cycle and equal-level edges decode exactly as the clean list."""
    chk_normalisation(D)


def test_api_misuse_raises_only_for_role_and_clock():
    chk_api_misuse(D)


def test_random_edge_lists_never_raise():
    """300 seeded random edge lists (unsorted, floats, negative cycles, odd clocks) and 300 perturbed valid waveforms."""
    chk_no_raise_random(D)


def test_violations_in_time_order_and_require_clean():
    chk_violation_order_and_listing(D)


def test_stats():
    """Break, MAB, MTBS minima and maxima and the largest edge deviation from the nominal grid."""
    chk_stats(D)


def test_m12_unmutated_copy_passes_every_check():
    src = Path(D.__file__).read_text(encoding="utf-8")
    mod = exec_copy(src, "dmx512_copy_clean")
    try:
        assert _caught_by(mod) == []
    finally:
        sys.modules.pop("dmx512_copy_clean", None)


def test_m12_planted_faults_are_caught():
    """Each source mutation of the model must make at least one check fail."""
    src = Path(D.__file__).read_text(encoding="utf-8")
    survivors, report = [], []
    for key, what, old, new in MUTANTS:
        assert src.count(old) == 1, f"{key}: old text must occur exactly once, found {src.count(old)}: {old!r}"
        name = f"dmx512_{key}"
        mod = exec_copy(src.replace(old, new), name)
        try:
            caught = _caught_by(mod)
        finally:
            sys.modules.pop(name, None)
        report.append((key, what, caught))
        if not caught:
            survivors.append(f"{key}: {what}")
    assert not survivors, f"mutants that no check caught: {survivors}"
    assert len(MUTANTS) >= 6
