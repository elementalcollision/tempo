import numpy as np
import pytest

from lanes import stim
from cosim.stimulus import make_schedule
from cosim.common import MAX_CYCLES


@pytest.mark.parametrize("seed", [1, 2, 3, 17, 255, 1000, 65535, 123456789])
def test_matches_make_schedule_full(seed):
    exp = make_schedule(seed, MAX_CYCLES)
    got = stim.schedule(seed, MAX_CYCLES)
    assert [tuple(map(int, r)) for r in got] == exp


@pytest.mark.parametrize("horizon", [1, 2, 30, 61, 100, 5000])
def test_matches_make_schedule_short(horizon):
    for seed in range(1, 40):
        assert [tuple(map(int, r)) for r in stim.schedule(seed, horizon)] == make_schedule(seed, horizon)


def test_keep_is_a_prefix():
    full = make_schedule(7, MAX_CYCLES)
    got = stim.schedule(7, MAX_CYCLES, keep=16384)
    assert [tuple(map(int, r)) for r in got] == [e for e in full if e[0] < 16384]


def _packed(sch):
    return [(int(e) >> 4, 19 + ((int(e) >> 1) & 7), int(e) & 1) for e in sch]


@pytest.mark.parametrize("seed", [1, 2, 3, 17, 255, 1000, 65535, 123456789, 2 ** 31 - 5])
def test_packed_matches_make_schedule(seed):
    full = make_schedule(seed, MAX_CYCLES)
    assert _packed(stim.schedule_packed(seed, MAX_CYCLES)) == full
    assert _packed(stim.schedule_packed(seed, MAX_CYCLES, keep=16384)) == [e for e in full if e[0] < 16384]


@pytest.mark.parametrize("horizon", [1, 2, 30, 61, 100, 5000])
def test_packed_short_horizons(horizon):
    for seed in range(1, 60):
        assert _packed(stim.schedule_packed(seed, horizon)) == make_schedule(seed, horizon)
