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
"""
import random

import numpy as np

from .paths import ROOT  # noqa: F401
from cosim.stimulus import STIM_PINS   # noqa: E402

SEED_XOR = 0x5717
MIN_GAP, MAX_GAP = 2, 60


def _raw_stream(seed):
    st = random.Random(seed ^ SEED_XOR).getstate()[1]
    bg = np.random.MT19937()
    bg.state = {"bit_generator": "MT19937", "state": {"key": np.array(st[:624], dtype=np.uint32), "pos": st[624]}}
    return bg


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


def schedule_packed(seed, horizon, keep=None, pins=STIM_PINS):
    """schedule(seed, horizon, keep) as packed uint32 events, t << 4 |
    (pin - pins[0]) << 1 | level, in the same (t, pin) order, computed from
    one block of raw draws (a few times faster than schedule())."""
    keep = horizon if keep is None else keep
    bg = _raw_stream(seed)
    n = int(horizon * len(pins) / 29) + 2048          # expected draws (mean gap 31) with a margin
    v = (bg.random_raw(n) >> 26).astype(np.int32)
    acc = np.flatnonzero(v < MAX_GAP - MIN_GAP + 1)    # accepted gap draws (randint(2, 60): values 0..58)
    pos = 0
    out = []
    for k in range(len(pins)):
        while True:
            # first draw of the pin: randint(1, max_gap), values 0..59
            first = np.flatnonzero(v[pos:pos + 64] < MAX_GAP)
            if first.size == 0 or acc.size == 0:
                v, acc = _more(bg, v)
                continue
            j0 = pos + int(first[0])
            t0 = 1 + int(v[j0])
            if t0 >= horizon:
                pos = j0 + 1
                break
            a0 = int(np.searchsorted(acc, j0 + 1))
            # gaps needed to pass the horizon: at most (horizon - t0) / MIN_GAP, usually ~ (horizon - t0) / 31
            need = min(acc.size - a0, (horizon - t0) // 24 + 64)
            gaps = v[acc[a0:a0 + need]] + MIN_GAP
            times = t0 + np.concatenate(([0], np.cumsum(gaps)))
            m = int(np.searchsorted(times, horizon))         # events: times[:m], all < horizon
            if m >= len(times):                              # not enough draws yet
                if a0 + need < acc.size:
                    need = acc.size - a0                      # use every accepted draw left
                    gaps = v[acc[a0:a0 + need]] + MIN_GAP
                    times = t0 + np.concatenate(([0], np.cumsum(gaps)))
                    m = int(np.searchsorted(times, horizon))
                if m >= len(times):
                    v, acc = _more(bg, v)
                    continue
            pos = int(acc[a0 + m - 1]) + 1                    # m events consume m gap draws
            kk = int(np.searchsorted(times[:m], keep))       # events kept: t < keep
            t = times[:kk].astype(np.uint32)
            lvl = (np.arange(kk, dtype=np.uint32) + 1) & 1
            out.append((t << 4) | np.uint32(k << 1) | lvl)
            break
    if not out:
        return np.zeros(0, np.uint32)
    e = np.concatenate(out)
    return e[np.argsort(e, kind="stable")]           # t first, then pin, then level: make_schedule's order


def _more(bg, v):
    v = np.concatenate([v, (bg.random_raw(max(8192, v.size // 4)) >> 26).astype(np.int32)])
    return v, np.flatnonzero(v < MAX_GAP - MIN_GAP + 1)
