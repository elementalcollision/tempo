import random

import numpy as np
import pytest

from lanes import stim
from cosim.stimulus import make_schedule, STIM_PINS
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


# ---------------------------------------------------------------- the seeding, and many seeds
# (the few-thousand-seed version of the 228,000-seed proof against make_schedule and the previous
# implementation)

def _seeds(n_small, n_random, rng):
    s = list(range(1, n_small + 1)) + [rng.randrange(2 ** 63) for _ in range(n_random)]
    s += [b + d for b in (2 ** 31, 2 ** 32, 2 ** 64) for d in range(-40, 40)]   # key word boundaries (^ 0x5717)
    s += [0, -1, -5, -(2 ** 40) - 3, rng.randrange(2 ** 64, 2 ** 200)]            # negative (|x|), multi-word keys
    return s


def test_seeding_matches_random():
    """numpy's MT19937 as _raw_stream and _stream seed it is in the state of random.Random(seed ^ 0x5717)."""
    for s in _seeds(500, 1500, random.Random(1)):
        ref = random.Random(s ^ stim.SEED_XOR).getstate()[1]
        for bg in (stim._raw_stream(s), stim._stream(s)):
            st = bg.state["state"]
            assert st["pos"] == ref[624] and st["key"].tolist() == list(ref[:624]), s
    assert stim._legacy_seeding_ok()


def _pack_rows(rows):
    rows = np.asarray(rows, dtype=np.int64).reshape(-1, 3)
    return ((rows[:, 0] << 4) | ((rows[:, 1] - 19) << 1) | rows[:, 2]).astype(np.uint32)


def test_packed_matches_schedule_many_seeds():
    """The harness's call on ~2,700 seeds, identical to schedule() (the draw-by-draw version)."""
    for s in _seeds(1000, 1500, random.Random(2)):
        got = stim.schedule_packed(s, MAX_CYCLES, keep=16384)
        assert got.dtype == np.uint32
        assert np.array_equal(got, _pack_rows(stim.schedule(s, MAX_CYCLES, keep=16384))), s


def test_packed_matches_make_schedule_sample():
    for s in _seeds(40, 60, random.Random(3))[::4]:
        full = _pack_rows(make_schedule(s, MAX_CYCLES))
        assert np.array_equal(stim.schedule_packed(s, MAX_CYCLES), full), s
        assert np.array_equal(stim.schedule_packed(s, MAX_CYCLES, keep=16384), full[(full >> 4) < 16384]), s


def _random_case(rng):
    h = rng.choice([rng.randint(-3, 70), rng.randint(70, 3000), rng.randint(3000, 20000)])
    keep = rng.choice([None, rng.randint(-5, 61), h + rng.randint(-2, 2), rng.randint(h + 1, 2 * h + 200),
                       rng.randint(-5, max(h, 0) + 5)])
    pins = STIM_PINS if rng.random() < 0.8 else tuple(sorted(rng.sample(range(19, 27), rng.randint(1, 8))))
    return h, keep, pins


def _expect(s, h, keep, pins):
    k = {p: i for i, p in enumerate(pins)}
    return [(t << 4) | (k[p] << 1) | lv for (t, p, lv) in make_schedule(s, h, pins) if keep is None or t < keep]


def test_packed_random_horizon_and_keep():
    """Horizons before the first event and up to 20,000; keep before the first event, around the
    horizon and beyond it (keep > horizon); pin subsets: make_schedule restricted to t < keep."""
    rng = random.Random(4)
    for _ in range(1500):
        s = rng.choice([rng.randint(1, 10 ** 6), rng.randrange(2 ** 63), -rng.randint(1, 10 ** 6)])
        h, keep, pins = _random_case(rng)
        assert stim.schedule_packed(s, h, keep, pins).tolist() == _expect(s, h, keep, pins), (s, h, keep, pins)


def test_packed_extension_paths(monkeypatch):
    """With the first block of draws and the event windows forced tiny, every schedule goes through
    _Draws.more() (from start, cross and kept) and kept()'s doubling: still make_schedule's."""
    calls = {"more": 0}
    more = stim._Draws.more

    def counting_more(self):
        calls["more"] += 1
        more(self)
    monkeypatch.setattr(stim, "_n_draws", lambda *a: 128)
    monkeypatch.setattr(stim, "_window", lambda span: 1)
    monkeypatch.setattr(stim._Draws, "more", counting_more)
    rng = random.Random(5)
    for s in list(range(1, 41)) + [rng.randrange(2 ** 63) for _ in range(20)]:
        full = make_schedule(s, MAX_CYCLES)
        assert _packed(stim.schedule_packed(s, MAX_CYCLES, keep=16384)) == [e for e in full if e[0] < 16384], s
        h, keep, pins = _random_case(rng)
        assert stim.schedule_packed(s, h, keep, pins).tolist() == _expect(s, h, keep, pins), (s, h, keep, pins)
    assert calls["more"] > 100


def test_packed_argument_types():
    """numpy integer horizons/keeps (int16/uint16 would wrap in numpy arithmetic) and a float keep
    (t < keep is t < ceil(keep)) give what Python ints give."""
    import numpy as np
    for seed in (77, 5, 123456):
        ref = stim.schedule_packed(seed, 32767, keep=16384)
        for dt in (np.uint16, np.int16, np.int32, np.int64):
            assert np.array_equal(stim.schedule_packed(seed, dt(32767), keep=dt(16384)), ref)
        assert np.array_equal(stim.schedule_packed(seed, 32767, keep=16383.5), ref)
