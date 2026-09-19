"""test/cosim/stimulus.make_schedule, reproduced exactly with numpy.

make_schedule(seed, MAX_CYCLES) draws ~48,000 events per seed from Python's
Mersenne Twister one randint at a time (~8 ms); the lanes need it for
thousands of seeds, usually only up to a horizon. Python's
random.Random(x).randint(a, b) for b - a < 64 takes 32-bit outputs of
MT19937 and keeps the top 6 bits, rejecting values >= b - a + 1; numpy's
MT19937, loaded with the same state, yields the same 32-bit outputs, so the
whole draw sequence is computed vectorised: per pin, the first accepted
6-bit value below 60 (the start, randint(1, 60)), then the accepted values
below 59 (the gaps, randint(2, 60)), cumulated until the horizon.

schedule(seed, horizon, keep) -> int64 array [n, 3] of (t, pin, level) in
make_schedule's order (sorted by t, pin), identical to
make_schedule(seed, horizon) restricted to t < keep (keep defaults to
horizon; the draws always run to `horizon`, which decides where each pin's
sequence stops and so which draws the next pin gets).

The generator's state: random.Random(x) for an int x runs MT19937's
init_by_array on |x| split into 32-bit words (least significant first; one
word 0 for x = 0), and numpy's MT19937._legacy_seeding(list) runs the same
init_by_array, so the state is set without building a Python Random and
copying its 625-word state (checked against random.Random on first use; the
copy is the fallback).
"""
import math
import operator
import random
import threading

import numpy as np

from .paths import ROOT  # noqa: F401
from cosim.stimulus import STIM_PINS   # noqa: E402

SEED_XOR = 0x5717
MIN_GAP, MAX_GAP = 2, 60


def _init_key(x):
    """The init_by_array key random.seed(x) uses for an int x: |x| as 32-bit
    words, least significant first ([0] for 0)."""
    x = abs(x)
    if x <= 0xFFFFFFFF:
        return [x]
    key = []
    while x:
        key.append(x & 0xFFFFFFFF)
        x >>= 32
    return key


def _copy_state(bg, x):
    st = random.Random(x).getstate()[1]
    bg.state = {"bit_generator": "MT19937", "state": {"key": np.array(st[:624], dtype=np.uint32), "pos": st[624]}}
    return bg


_LEGACY_OK = None      # MT19937._legacy_seeding reproduces random.seed(int) (decided on first use)


def _legacy_seeding_ok():
    global _LEGACY_OK
    if _LEGACY_OK is None:
        ok = False
        try:
            bg = np.random.MT19937()
            ok = True
            for x in (0, 1, 7 ^ SEED_XOR, 2 ** 31, 2 ** 32 - 1, 2 ** 32, 2 ** 63 + 12345, 2 ** 64 + 3, -5, -2 ** 40):
                bg._legacy_seeding(_init_key(x))
                st = bg.state["state"]
                ref = random.Random(x).getstate()[1]
                if st["pos"] != ref[624] or st["key"].tolist() != list(ref[:624]):
                    ok = False
                    break
        except Exception:              # a numpy without the method: copy the state instead
            ok = False
        _LEGACY_OK = ok
    return _LEGACY_OK


def _seed(bg, x):
    """Put numpy MT19937 `bg` in the state of random.Random(x)."""
    if type(x) is int and _legacy_seeding_ok():
        bg._legacy_seeding(_init_key(x))
        return bg
    return _copy_state(bg, x)          # anything else (and random.Random's errors) as random.Random has it


def _raw_stream(seed):
    """A new numpy MT19937 in the state of random.Random(seed ^ SEED_XOR)."""
    return _seed(np.random.MT19937(), seed ^ SEED_XOR)


_TLS = threading.local()


def _stream(seed):
    """_raw_stream(seed) on this thread's reused MT19937 (a new one costs 40 us)."""
    bg = getattr(_TLS, "bg", None)
    if bg is None:
        bg = _TLS.bg = np.random.MT19937()
    return _seed(bg, seed ^ SEED_XOR)


def schedule(seed, horizon, keep=None, pins=STIM_PINS):
    keep = horizon if keep is None else keep
    bg = _raw_stream(seed)
    buf = np.empty(0, np.int64)
    pos = 0
    out_t, out_p, out_l = [], [], []
    for p in pins:
        # draws needed for this pin: ~ horizon / mean gap (31) plus rejections; extend on demand
        while True:
            need = pos + int(horizon / 29) + 64
            if buf.size < need:
                more = (bg.random_raw(need - buf.size + 4096) >> 26).astype(np.int64)
                buf = np.concatenate([buf, more])
            # first draw: randint(1, max_gap): values 0..59 accepted
            j0 = pos + int(np.argmax(buf[pos:] < MAX_GAP))
            if buf[j0] >= MAX_GAP:
                buf = np.concatenate([buf, (bg.random_raw(8192) >> 26).astype(np.int64)])
                continue
            t0 = 1 + int(buf[j0])
            if t0 >= horizon:
                pos = j0 + 1
                break
            rest = buf[j0 + 1:]
            acc = np.nonzero(rest < MAX_GAP - MIN_GAP + 1)[0]
            gaps = MIN_GAP + rest[acc]
            times = t0 + np.concatenate([[0], np.cumsum(gaps)])
            m = int(np.searchsorted(times, horizon))          # events: times[:m] (all < horizon)
            if m >= len(times):                               # ran out of draws before the horizon
                buf = np.concatenate([buf, (bg.random_raw(max(8192, horizon // 8)) >> 26).astype(np.int64)])
                continue
            # m events consume m gap draws; the m-th gap takes t to >= horizon
            pos = j0 + 1 + int(acc[m - 1]) + 1
            ts = times[:m]
            sel = ts < keep
            out_t.append(ts[sel])
            out_p.append(np.full(int(sel.sum()), p, np.int64))
            out_l.append(((np.arange(m) + 1) & 1)[sel])
            break
    if not out_t:
        return np.zeros((0, 3), np.int64)
    t = np.concatenate(out_t)
    pn = np.concatenate(out_p)
    lv = np.concatenate(out_l)
    order = np.lexsort((lv, pn, t))
    return np.stack([t[order], pn[order], lv[order]], axis=1).astype(np.int64)


# --------------------------------------------------------------------------
# schedule_packed: the running time of each pin's sequence from block sums
# --------------------------------------------------------------------------

_B = 128                   # draws per block of the running sums


class _Draws:
    """The 6-bit candidates of the stream's draws (v: randint's top bits of
    each 32-bit output), each draw's gap (w: v + 2 if randint(2, 60) accepts
    it, else 0), and running sums of w at block boundaries (P[b] = w[:b*_B].sum()),
    extended on demand. Draws are generated in whole blocks."""
    __slots__ = ("bg", "v", "w", "P")

    def __init__(self, bg, n):
        self.bg = bg
        self.v, self.w, self.P = self._make(n, 0)

    def _make(self, n, p0):
        v = (self.bg.random_raw(n) >> 26).astype(np.uint8)
        w = (v + MIN_GAP) * (v < MAX_GAP - MIN_GAP + 1)          # uint8: gap or 0 (rejected)
        P = np.empty(n // _B + 1, np.int64)
        P[0] = p0
        np.cumsum(w.reshape(-1, _B).sum(axis=1, dtype=np.uint16), out=P[1:])
        P[1:] += p0
        return v, w, P

    def more(self):
        n = max(4096, self.v.size // 2) // _B * _B
        v, w, P = self._make(n, int(self.P[-1]))
        self.v = np.concatenate([self.v, v])
        self.w = np.concatenate([self.w, w])
        self.P = np.concatenate([self.P, P[1:]])

    def start(self, pos):
        """The first draw at or after pos that randint(1, 60) accepts (v < 60)."""
        while True:
            if pos >= self.v.size:
                self.more()
            if self.v[pos] < MAX_GAP:
                return pos
            pos += 1

    def cross(self, j0, need):
        """The first draw j > j0 with w[j0 + 1:j + 1].sum() >= need (need >= 1):
        the gap that takes a pin's time from t0 (drawn at j0) to t0 + need or beyond."""
        x0 = j0 + 1
        b0 = x0 // _B
        target = int(self.P[b0]) + int(self.w[b0 * _B:x0].sum()) + need     # w[:j + 1].sum() >= target
        while True:
            b = int(self.P.searchsorted(target))      # first block boundary with P[b] >= target (b > b0)
            if b < self.P.size:
                break
            self.more()
        lo = (b - 1) * _B                             # the crossing is in block b - 1
        c = np.cumsum(self.w[lo:lo + _B], dtype=np.int64)
        return lo + int(c.searchsorted(target - int(self.P[b - 1])))

    def kept(self, j0, t0, lim):
        """The times of a pin's events below lim (t0 < lim, drawn at j0; int64)
        and the draw whose gap takes its time to lim or beyond."""
        n = _window(lim - t0)
        while True:
            end = j0 + 1 + n
            while end > self.v.size:
                self.more()
            win = self.w[j0:end]                      # the start draw, then the gap draws
            cs = np.cumsum(win, dtype=np.int64)       # time after draw j0 + i: t0 + cs[i] - cs[0] (i >= 1)
            c0 = int(cs[0])
            m = int(cs.searchsorted(lim - t0 + c0))   # draws j0 .. j0 + m - 1 leave the time below lim
            if m < cs.size:
                break
            n *= 2
        ev = win[:m] != 0                             # the accepted gap draws, and the start
        ev[0] = True
        t = cs[:m][ev]
        t += t0 - c0
        return t, j0 + m


_CODES = {}


def _codes(k, n):
    """(k << 1) | level of a pin's events 0..n-1 (levels 1, 0, 1, ...), uint32."""
    c = _CODES.get(k)
    if c is None or c.size < n:
        m = max(n, 1 << 14)
        c = _CODES[k] = (np.uint32(k << 1) | (np.arange(1, m + 1, dtype=np.uint32) & 1)).astype(np.uint32)
    return c[:n]


def schedule_packed(seed, horizon, keep=None, pins=STIM_PINS):
    """schedule(seed, horizon, keep) as packed uint32 events, t << 4 |
    (pin - pins[0]) << 1 | level, in the same (t, pin) order.

    Pin k's draws start at the first accepted randint(1, 60) (t0) after the
    draws of pins 0..k-1; its events are at t0 and after each accepted gap
    draw until the time reaches the horizon, and that gap draw is the pin's
    last. So only two things are needed per pin: where its time first
    reaches `horizon` (found in the running sums of the gaps at block
    boundaries, then inside one block) and the kept events (t < keep: a
    cumulative sum over the few hundred draws before the time first reaches
    keep). The last pin's draws are only needed up to its kept events."""
    # Python ints: numpy int16/uint16 arithmetic would wrap silently; t < keep is t < ceil(keep)
    horizon = operator.index(horizon)
    keep = horizon if keep is None else (math.ceil(keep) if isinstance(keep, float) else operator.index(keep))
    lim = min(keep, horizon)                         # events kept: t < lim
    npins = len(pins)
    d = _Draws(_stream(seed), _n_draws(npins, horizon, lim))
    pos = 0
    out = []
    for k in range(npins):
        j0 = d.start(pos)
        t0 = 1 + int(d.v[j0])
        if t0 >= horizon:
            pos = j0 + 1
            continue
        jh = None
        if t0 < lim:
            t, jk = d.kept(j0, t0, lim)              # jk: the gap draw that takes the time to >= lim
            if lim == horizon:
                jh = jk
            e = t.astype(np.uint32)
            e <<= 4
            e |= _codes(k, e.size)
            out.append(e)
        if k + 1 < npins:
            if jh is None:
                jh = d.cross(j0, horizon - t0)       # the pin's last draw
            pos = jh + 1
    if not out:
        return np.zeros(0, np.uint32)
    e = np.concatenate(out) if len(out) > 1 else out[0]
    # make_schedule's order: t, then pin (then level); the values are distinct, and each pin's are increasing
    if lim <= 1 << 16 and npins <= 8:
        return e[np.argsort((e >> 4).astype(np.uint16), kind="stable")]   # radix sort by t; pins stay in order
    e.sort()
    return e


def _n_draws(npins, horizon, lim):
    """Draws for pins 0..npins-2 to the horizon and the last pin to lim, with
    a margin (a pin's time advances 31 per accepted gap on average, 59 of 64
    draws are accepted): almost always enough, else _Draws.more()."""
    span = max(npins - 1, 0) * max(horizon, 0) + max(min(lim, horizon), 0)
    return (span * 64 // (59 * 31) + 1024 + _B - 1) // _B * _B


def _window(span):
    """Draws for a pin's time to advance by span, with a margin (almost always
    enough, else _Draws.kept doubles it)."""
    return span * 64 // (59 * 31) + span // 512 + 96
