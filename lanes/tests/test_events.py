import numpy as np

from lanes import events


def test_fold_np_matches_scalar():
    rng = np.random.default_rng(1)
    t = rng.integers(0, 1 << 32, 1000, dtype=np.uint64)
    pin = rng.integers(0, 16, 1000)
    lvl = rng.integers(0, 2, 1000)
    h0 = rng.integers(0, 1 << 63, 1000, dtype=np.uint64)
    got = events.fold_np(h0, t, pin, lvl)
    exp = [events.fold(int(a), int(b), int(c), int(d)) for a, b, c, d in zip(h0, t, pin, lvl)]
    assert [int(x) for x in got] == exp


def test_hash_order_sensitive():
    a = [(5, 1, 1), (7, 2, 0)]
    assert events.hash_events(a) != events.hash_events(a[::-1])
    assert events.hash_events(a)[1] == 2
