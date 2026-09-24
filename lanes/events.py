"""Per-lane pad-edge fingerprint shared by every simulator in lanes/.

test/cosim compares the full, TIME-sorted list of pad edges (TIME, pin,
level) of a run (common.PAD_PINS: uio 0..7, the IRQ line 9, uo 10..15). At
thousands of lanes the lists are not kept: each lane folds its edges, in the
order they happen (TIME, then pin), into a 64-bit rolling hash and a count.
Two lanes agree on the edge list iff (with overwhelming probability) they
agree on (hash, count); a mismatching lane is re-run scalar for the list.

    h_0 = 0,  h_{n+1} = mix64(h_n ^ code(TIME, pin, level))
    code = (TIME & 0xFFFFFFFF) << 16 | pin << 8 | level
    mix64 = the splitmix64 finaliser (full avalanche, invertible)

Everything is uint64 arithmetic modulo 2**64, so numpy, MLX and Metal give
the same bits.
"""
import numpy as np

C1 = 0xBF58476D1CE4E5B9
C2 = 0x94D049BB133111EB
M64 = (1 << 64) - 1


def code(t, pin, level):
    return ((t & 0xFFFFFFFF) << 16) | (pin << 8) | level


def mix64(x):
    """splitmix64 finaliser on a Python int."""
    x &= M64
    x ^= x >> 30
    x = (x * C1) & M64
    x ^= x >> 27
    x = (x * C2) & M64
    x ^= x >> 31
    return x


def fold(h, t, pin, level):
    return mix64(h ^ code(t, pin, level))


def hash_events(events, h=0):
    """(hash, count) of an iterable of (TIME, pin, level) in order."""
    n = 0
    for t, p, v in events:
        h = fold(h, t, p, v)
        n += 1
    return h, n


_C1 = np.uint64(C1)
_C2 = np.uint64(C2)
_S30, _S27, _S31 = np.uint64(30), np.uint64(27), np.uint64(31)


def mix64_np(x):
    """splitmix64 finaliser on a numpy uint64 array (wrapping multiply)."""
    x = x ^ (x >> _S30)
    x = x * _C1
    x = x ^ (x >> _S27)
    x = x * _C2
    return x ^ (x >> _S31)


def code_np(t, pin, level):
    t = np.asarray(t).astype(np.uint64) & np.uint64(0xFFFFFFFF)
    return (t << np.uint64(16)) | (np.asarray(pin).astype(np.uint64) << np.uint64(8)) | np.asarray(level).astype(np.uint64)


def fold_np(h, t, pin, level):
    """Vectorised fold: h (uint64 array) with one event per element."""
    with np.errstate(over="ignore"):
        return mix64_np(h ^ code_np(t, pin, level))
