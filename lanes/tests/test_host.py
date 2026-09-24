"""host.boot_wave_np (a cached bit-timing template plus the data bits) is
cycle for cycle host.boot_wave (SpiHost's timing written out bit by bit)."""
import random

import numpy as np

from lanes import host


def test_boot_wave_np_matches_boot_wave():
    rng = random.Random(3)
    for _ in range(3000):
        nh = rng.choice([0, 1, 2, 3, 3, 3, 4, rng.randint(0, 9)])
        h2c = [rng.getrandbits(32) for _ in range(nh)]
        irq = rng.choice([rng.getrandbits(10), rng.getrandbits(32), rng.getrandbits(40), 0, 0x3FF])
        threads = rng.choice([1, 2, 2, 3])
        half = rng.choice([1, 1, 1, 2, 3, 4, rng.randint(0, 6)])
        rc, sc = rng.choice([(5, 5), (5, 5), (rng.randint(0, 8), rng.randint(0, 8))])
        got = host.boot_wave_np(h2c, irq, threads, half, rc, sc)
        exp = host.boot_wave(h2c, irq, threads, half, rc, sc)
        assert got.dtype == np.uint8 and np.array_equal(got, exp), (h2c, irq, threads, half, rc, sc)


def test_boot_wave_np_returns_a_fresh_array():
    a = host.boot_wave_np([1, 2, 3], 0x155, 2)
    a[:] = 0
    assert np.array_equal(host.boot_wave_np([1, 2, 3], 0x155, 2), host.boot_wave([1, 2, 3], 0x155, 2))
