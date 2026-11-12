"""Self-tests of the receive-direction helpers added to the SENT peer model (tempo_tb/models/sent.py, 2026-11-12): stream_edges()
and Drive.  No TEMPO, no ISS, no cocotb.  They only generate waveforms; what a receiver must report stays with decode(), so the
checks here are against decode() and against ideal_edges(), the model's older encoder.
"""
from __future__ import annotations

import random

import pytest

from tempo_tb.models import sent as S


def test_one_tick_equals_ideal_edges():
    rnd = random.Random(1)
    for tick in (120.0, 150.0, 172.5, 259.3, 5400.0):
        pulses = S.message_ticks(rnd.randrange(16), [rnd.randrange(16) for _ in range(6)]) + \
            S.message_ticks(3, [1, 2], pause=40)
        assert S.stream_edges([(pulses, tick)], t0=1000) == S.ideal_edges(pulses, tick=tick, t0=1000)


def test_split_items_at_one_tick_equal_one_item():
    a, b = S.message_ticks(1, [2, 3]), S.message_ticks(4, [5, 6])
    assert S.stream_edges([(a, 150.0), (b, 150.0)], t0=7) == S.stream_edges([(a + b, 150.0)], t0=7)


def test_messages_are_back_to_back_with_their_own_tick():
    a, b = S.message_ticks(1, [2, 3]), S.message_ticks(4, [5, 6])
    edges = S.stream_edges([(a, 120.0), (b, 180.0)], t0=100)
    falls = [t for t, v in edges if v == 0]
    assert falls[len(a)] == round(100 + 120.0 * sum(a))            # the second sync starts where the first message ended
    assert falls[len(a) + 1] - falls[len(a)] == 56 * 180           # at its own tick
    res = S.decode(edges, n_data=2, tick_nominal=150)
    assert [(m.status, tuple(m.data), m.crc_ok) for m in res.messages] == [(1, (2, 3), True), (4, (5, 6), True)]
    assert [round(m.tick) for m in res.messages] == [120, 180]
    assert res.kinds() == ["CAL_SUCC"]                              # a 50 % step: the model's own successive-pulse check


def test_final_fall_optional():
    a = S.message_ticks(1, [2])
    assert len(S.stream_edges([(a, 150.0)], final_fall=True)) == len(S.stream_edges([(a, 150.0)], final_fall=False)) + 2


def test_random_walk_round_trips_through_decode():
    rnd = random.Random(2)
    items, want, tick = [], [], 150.0
    for _ in range(20):
        tick = min(180.0, max(120.0, tick * rnd.choice((0.9875, 1.0, 1.0125))))
        st, data = rnd.randrange(16), [rnd.randrange(16) for _ in range(3)]
        items.append((S.message_ticks(st, data), tick))
        want.append((st, tuple(data)))
    res = S.decode(S.stream_edges(items, t0=500), n_data=3, tick_nominal=150)
    assert res.kinds() == [] and [(m.status, tuple(m.data)) for m in res.messages] == want


def test_bad_arguments():
    with pytest.raises(ValueError):
        S.stream_edges([])
    with pytest.raises(ValueError):
        S.stream_edges([(S.message_ticks(1, [2]), 0)])
    with pytest.raises(ValueError):
        S.stream_edges([([5], 150.0)])                              # not longer than its low


def test_drive_levels():
    d = S.Drive([(10, 0), (20, 1), (30, 0), (30, 1), (40, 0)])
    assert [d.level(c) for c in (-5, 9, 10, 19, 20, 29, 30, 39, 40, 10**9)] == [1, 1, 0, 0, 1, 1, 1, 1, 0, 0]
    assert S.Drive([]).level(5) == 1


def test_drive_matches_the_edge_list_of_a_stream():
    edges = S.stream_edges([(S.message_ticks(3, [4, 5]), 150.0)], t0=40)
    d = S.Drive(edges)
    for c, v in edges:
        assert d.level(c) == v
    assert d.level(0) == 1 and d.level(edges[-1][0] + 100) == 1


def test_drive_unsorted_input():
    assert S.Drive([(20, 1), (10, 0)]).level(15) == 0
