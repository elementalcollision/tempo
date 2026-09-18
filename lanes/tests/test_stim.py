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
