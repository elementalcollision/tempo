"""lanes.fastgen (fastgen.c: gen.py's program generation and the assembly of
its text, in C) gives exactly what the Python path gives: random.Random's
primitives and seeding, gen.py's text and category counts for any Gen
arguments, make_program's words, thread-0 length, category counts and H2C
words (or its AssertionError) against the full reference (gen.py assembled by
tools.tempo.asm), and pipeline.Built's fields and the supply's packets with
and without it. Without it (LANES_FASTGEN=0, no compiler, a failed build or
self-test) nothing else changes. python -m lanes.fastgen --check runs the big
equivalence sweeps (README)."""
import collections
import ctypes
import itertools
import os
import random
import re
import struct
import subprocess
import sys
import time

import numpy as np
import pytest

from lanes import fastgen, pipeline
from lanes.paths import ROOT
from cosim.common import ALL_OPS
from cosim.gen import Gen
from tools.tempo import asm as tasm

need = pytest.mark.skipif(not fastgen.available(), reason=f"fastgen unavailable: {fastgen.reason()}")

SPECIAL_SEEDS = [0, 1, -1, 2, 2 ** 31 - 1, 2 ** 31, -2 ** 31, 2 ** 32 - 1, 2 ** 32, -2 ** 32, 2 ** 32 + 1,
                 2 ** 40 + 7, -(2 ** 40 + 7), 2 ** 53 + 1, 2 ** 63 - 1, 2 ** 63, -2 ** 63, -2 ** 63 - 1, 2 ** 64 - 1,
                 2 ** 64, 2 ** 64 + 1, 2 ** 96 - 1, 2 ** 128 + 12345, 0x7E1, 0xF1F0, 0x5EED, 0xF1F0 ^ 0x7E1,
                 2 ** (32 * 623), 2 ** (32 * 624) - 1, 2 ** (32 * 624), 2 ** (32 * 700) + 3, 2 ** 19937 - 1,
                 -(2 ** 20800 + 3)]


# --------------------------------------------------------------------------
# random.Random
# --------------------------------------------------------------------------

def _py_script(seed, script, r=None):
    """fastgen.c fg_rng_script's op codes on random.Random(seed) (or r) -> (values or None, state)."""
    r = random.Random(seed) if r is None else r
    out = []
    i = 0
    s64 = lambda v: v - (1 << 64) if v >= 1 << 63 else v       # noqa: E731
    try:
        while i < len(script):
            op = script[i]
            i += 1
            if op == 0:
                out.append(r.getrandbits(32))
            elif op == 1:
                out.append(struct.unpack("<q", struct.pack("<d", r.random()))[0])
            elif op == 2:
                out.append(s64(r.getrandbits(script[i])))
                i += 1
            elif op == 3:
                k = script[i]
                i += 1
                v = r.getrandbits(k)
                out.extend((v >> (32 * j)) & 0xFFFFFFFF for j in range((k + 31) // 32))
            elif op == 4:
                out.append(s64(r._randbelow(script[i] & ((1 << 64) - 1))))
                i += 1
            elif op == 5:
                out.append(r.randint(script[i], script[i + 1]))
                i += 2
            elif op == 6:
                out.append(r.choice(range(script[i])))
                i += 1
            elif op == 7:
                n = script[i]
                w, k = script[i + 1:i + 1 + n], script[i + 1 + n]
                i += n + 2
                out.extend(r.choices(range(n), weights=w, k=k))
            elif op == 8:
                out.extend(r.sample(range(script[i]), script[i + 1]))
                i += 2
            elif op == 9:
                out.append(r.randrange(*script[i:i + 3]))
                i += 3
            elif op == 10:
                x = list(range(script[i]))
                i += 1
                r.shuffle(x)
                out.extend(x)
            elif op == 11:
                out.extend(r.choices(range(script[i]), k=script[i + 1]))
                i += 2
            elif op == 12:
                out.append(r.randrange(script[i]))
                i += 1
    except (ValueError, IndexError):
        return None, r.getstate()[1]
    return out, r.getstate()[1]


def _random_script(rng):
    sc = []
    for _ in range(rng.randint(1, 50)):
        op = rng.randrange(13)
        if op in (0, 1):
            sc += [op]
        elif op == 2:
            sc += [2, rng.randint(0, 64)]
        elif op == 3:
            sc += [3, rng.choice([0, 1, 17, 31, 32, 33, 63, 64, 65, 70, 96, 97, 191, 192, 193, 255, 256, 257, 1000])]
        elif op == 4:
            sc += [4, rng.choice([1, 2, 3, 4, 5, 6, 7, 8, 9, 31, 32, 33, 60, 65536, 2 ** 31 - 1, 2 ** 31, 2 ** 31 + 1,
                                  2 ** 32 - 1, 2 ** 32, 2 ** 32 + 1, 2 ** 33, 3 ** 30, 2 ** 63 - 1, 2 ** 63,
                                  rng.randint(1, 2 ** 62)])]
        elif op == 5:
            a = rng.choice([0, 1, 5, -5, -32768, 0x200, 2 ** 31, -(2 ** 40)])
            sc += [5, a, a + rng.choice([0, 1, 2, 3, 4, 7, 31, 255, 1024, 65535, 2 ** 31 - 1, 2 ** 31, 2 ** 32, 2 ** 40])]
        elif op == 6:
            sc += [6, rng.randint(1, 40)]
        elif op == 7:
            n = rng.randint(1, 25)
            w = [rng.choice([0, 1, 2, 3, 4, 5, 8, 10, 20, 30]) for _ in range(n)]
            if not sum(w):
                w[-1] = 1
            sc += [7, n] + w + [rng.choice([0, 1, 2, 5])]
        elif op == 8:
            n = rng.choice([1, 3, 6, 8, 21, 22, 50, 100, 1000, 10 ** 6, 0, -5])
            sc += [8, n, rng.randint(0, min(max(n, 0), 30))]
        elif op == 9:
            a = rng.randint(-100, 100)
            sc += [9, a, a + rng.randint(-50, 200), rng.choice([1, 2, 3, 7, -1, -2, -3])]
        elif op == 10:
            sc += [10, rng.randint(0, 30)]
        elif op == 11:
            sc += [11, rng.randint(1, 30), rng.randint(0, 4)]
        else:
            sc += [12, rng.choice([1, 2, 3, 60, 1000, 2 ** 31, 2 ** 40])]
    return sc


def test_key_words_byte_order(monkeypatch):
    """random.seed's key words, least significant first, on a host of either byte order
    (array.array(bytes) reads machine values: a big-endian host is simulated)."""
    import array

    class BigEndianArray:
        @staticmethod
        def array(tc, init=()):
            a = array.array(tc, init)
            if isinstance(init, (bytes, bytearray)) and sys.byteorder == "little":
                a.byteswap()
            return a
    monkeypatch.setattr(fastgen, "_array", BigEndianArray, raising=False)
    for x in (0, 1, -1, 2 ** 32 - 1, 2 ** 32, 2 ** 63, 2 ** 64 + 5, -(2 ** 64 + 5), 2 ** (32 * 700) + 3):
        n = max(1, (abs(x).bit_length() + 31) // 32)
        assert list(fastgen._key_words(x)) == [(abs(x) >> 32 * i) & 0xFFFFFFFF for i in range(n)], x


def test_self_test_covers_the_key_path():
    """The load-time self-test includes a seed outside int64 (make_program's keys path,
    seeded from _key_words), not only seeds fg_make_program splits itself."""
    assert any(not -(1 << 63) <= t[0] < (1 << 63) for t in fastgen._SELF_TEST)


@need
def test_rng_golden_vectors():
    v, st = fastgen.rng_script(0, [0, 0, 0, 0])
    assert v == [0xd82c07cd, 0x629f6fbe, 0xc2094cac, 0xe3e70682]
    assert fastgen.rng_script(-1, [0, 0, 0, 0])[0] == fastgen.rng_script(1, [0, 0, 0, 0])[0] == \
        [0x2265b1f5, 0x91b7584a, 0xd8f16adf, 0xcd613e30]
    assert fastgen.rng_script(2 ** 32, [0, 0])[0] == [0x1ced31d7, 0x59ef8bbc]
    assert fastgen.rng_script(-1 ^ 0xF1F0, [0])[0] == [0xa09972f3]
    s0 = fastgen.seed_states([0])[0]
    assert (s0[0], s0[1], s0[2], s0[623], s0[624]) == (0x80000000, 0x2db73a62, 0x1dae48d2, 0xad040189, 624)


@need
def test_rng_seeding_states():
    """getstate() after seeding, keys seeded together in groups (as make_program does) or alone."""
    rng = random.Random(1)
    seeds = SPECIAL_SEEDS + [rng.getrandbits(rng.randint(0, 200)) * rng.choice([1, -1]) for _ in range(200)]
    seeds += list(range(-100, 400))
    for i in range(0, len(seeds), 7):
        group = seeds[i:i + 7]
        assert fastgen.seed_states(group) == [random.Random(s).getstate()[1] for s in group]


@need
def test_rng_primitives():
    """random(), getrandbits, _randbelow, randint, randrange, choice, choices (weighted and
    not), sample (pool and set branches), shuffle: every value and the final state."""
    rng = random.Random(2)
    seeds = SPECIAL_SEEDS + [rng.getrandbits(rng.randint(0, 130)) * rng.choice([1, -1]) for _ in range(300)]
    seeds += list(range(-200, 800))
    for s in seeds:
        sc = _random_script(rng)
        assert fastgen.rng_script(s, sc) == _py_script(s, sc), (s, sc)


@need
def test_rng_raising_calls():
    """A call that raises in Python (empty ranges, zero-weight choices, k > n) raises in C
    at the same point, with no draw of its own."""
    for sc in ([0, 5, 3, 2], [6, 0], [0, 8, 3, 4], [7, 2, 0, 0, 1], [9, 0, 0, 1], [9, 5, 0, 1], [12, 0],
               [0, 9, 1, 5, 0], [1, 5, 10, 9], [2, -1], [8, -5, 1], [8, 0, 1], [0, 8, 3, -1],
               [3, 20000, 1, 5, 3, 2], [3, 19937, 3, 40000, 7, 3, 0, 0, 0, 1]):     # after regenerations
        got = fastgen.rng_script(7, sc)
        assert got[0] is None and got == _py_script(7, sc), sc
    # len(range(n)) is 0 for n < 0: sample(range(-5), 0) is [] (no raise)
    for sc in ([8, -5, 0], [0, 8, -1, 0, 0], [8, 0, 0]):
        got = fastgen.rng_script(7, sc)
        assert got[0] is not None and got == _py_script(7, sc), sc


@need
def test_rng_beyond_the_port():
    """A call Python answers but the port does not model is refused (ValueError), never
    reported as a raise: randint over 2**64 values."""
    assert isinstance(random.Random(1).randint(-2 ** 63, 2 ** 63 - 1), int)
    with pytest.raises(ValueError):
        fastgen.rng_script(1, [5, -2 ** 63, 2 ** 63 - 1])
    # the widest range the port models, and an empty one (Python raises)
    assert fastgen.rng_script(1, [5, -2 ** 63, 2 ** 63 - 2]) == _py_script(1, [5, -2 ** 63, 2 ** 63 - 2])
    assert fastgen.rng_script(1, [0, 5, 2 ** 63 - 1, -2 ** 63])[0] is None


def _untemper(y):
    """The MT19937 state word whose (tempered) output is y."""
    def right(y, s):
        x = y
        for _ in range(32 // s + 1):
            x = y ^ (x >> s)
        return x

    def left(y, s, m):
        x = y
        for _ in range(32 // s + 1):
            x = y ^ ((x << s) & m)
        return x
    return right(left(left(right(y, 18), 15, 0xEFC60000), 7, 0x9D2C5680), 11)


def _state_with_randoms(ms, rng):
    """A getstate()[1] whose next len(ms) random() calls return m / 2**53 for m in ms
    (random() = ((w0 >> 5) * 2**26 + (w1 >> 6)) / 2**53 of the next two outputs)."""
    assert len(ms) <= 312
    mt = [rng.getrandbits(32) for _ in range(624)]
    for t, m in enumerate(ms):
        mt[2 * t] = _untemper((m >> 26) << 5 | rng.getrandbits(5))
        mt[2 * t + 1] = _untemper((m & ((1 << 26) - 1)) << 6 | rng.getrandbits(6))
    return tuple(mt) + (0,)


def _simple_weight_sets():
    """The category weights of every Gen.simple() draw (as gen.py lists them: 9 always,
    then mem, pins, time, timed, fifo, crc (2), ser, ser_slave, sig, watch, illegal)."""
    base = [30, 20, 8, 6, 6, 4, 4, 4, 1]
    opt = [[10], [5], [3], [4], [5], [3, 2], [3], [2], [4], [4], [1]]
    for mask in range(1 << len(opt)):
        yield base + [w for i, ws in enumerate(opt) if mask >> i & 1 for w in ws]


@need
def test_rng_choices_at_cumulative_weights():
    """choices(weights=...) where random() * total lands exactly on a cumulative weight
    (bisect_right: the next category) or next to it: for every weight set Gen.simple()
    draws from, states whose random() returns m / 2**53 for m around each boundary."""
    rng = random.Random(5)
    exact = checks = 0
    for w in list(_simple_weight_sets()) + [[1, 2], [3, 0, 3], [7] * 25, [1, 10 ** 6, 3]]:
        cum = list(itertools.accumulate(w))
        total = float(cum[-1])
        ms = []
        for c in cum[:-1]:
            m0 = round(c * 2 ** 53 / cum[-1])
            ms += [m for m in range(m0 - 3, m0 + 4) if 0 <= m < 2 ** 53]
        state = _state_with_randoms(ms, rng)
        r = random.Random()
        r.setstate((3, state, None))
        assert [r.random() for _ in ms] == [m / 2 ** 53 for m in ms]           # the crafted stream
        r.setstate((3, state, None))
        want = r.choices(range(len(w)), weights=w, k=len(ms))
        assert fastgen.rng_script(0, [7, len(w)] + w + [len(ms)], state=state) == (want, r.getstate()[1]), w
        cums = set(cum)
        exact += sum(m / 2 ** 53 * total in cums for m in ms)
        checks += len(ms)
    assert checks > 150000 and exact > 20000, (checks, exact)


@need
def test_rng_script_from_a_state():
    rng = random.Random(6)
    for _ in range(50):
        st = tuple(rng.getrandbits(32) for _ in range(624)) + (rng.choice([0, 1, 300, 623, 624]),)
        sc = _random_script(rng)
        r = random.Random()
        r.setstate((3, st, None))
        want = _py_script(0, sc, r)
        assert fastgen.rng_script(None, sc, state=st) == want, sc
    with pytest.raises(ValueError):
        fastgen.rng_script(None, [0], state=(0,) * 624 + (625,))         # setstate refuses it too


# --------------------------------------------------------------------------
# Gen, any arguments: text, uses, and the words asm.py assembles the text to
# --------------------------------------------------------------------------

def _random_gen_kwargs(rng):
    kw = {k: rng.random() < 0.5 for k in ("pins", "time_ops", "mem", "fifo", "crc", "ser", "ser_rx", "ser_slave",
                                          "sig", "timed", "watch", "illegal", "phase_exact", "stim",
                                          "blocking_fifo")}
    kw["length"] = rng.choice([-3, 0, 1, 5, 20, 60, 100, 250])
    kw["h2c_words"] = rng.randint(-1, 6)
    # mostly asm names; the others are text gen.py writes but asm.py rejects (or reads otherwise)
    kw["label_prefix"] = rng.choice(["L", "T1L", "X_", "q", "L", "T1L", ".L", "$", "r"] +
                                    ["", "0x", "L-", "a b", "X:nop;"] * (rng.random() < 0.3))
    kw["ser_units"] = rng.choice([(0, 1), (0,), (1,), (1, 0), (0, 1, 1), (2, 3)])
    kw["sig_bits"] = rng.choice([tuple(range(8)), (0, 1, 2), (4, 5, 6), (3,), (7, 7), tuple(range(30))])
    kw["handshake_bit"] = rng.choice([None, 0, 3, 7])
    kw["wait_bits"] = rng.choice([(), (7,), (3,), (1, 2)])
    kw["fifo_quota"] = rng.choice([None, None, (0, 0), (2, 2), (3, 1), (5, 4), (-1, 2), ()])
    return kw


@need
def test_gen_text_any_arguments():
    rng = random.Random(3)
    encoded = 0
    for i in range(700):
        kw = _random_gen_kwargs(rng)
        seed = rng.choice([rng.randint(0, 10 ** 6), -rng.randint(1, 1000), 2 ** 32 + rng.randint(0, 99),
                           2 ** 70 + rng.randint(0, 9)])
        g = Gen(seed, **kw)
        src = g.generate()
        text, uses, words = fastgen.gen_text(seed, words=True, **kw)
        assert text == src, (seed, kw, fastgen.text_diff(text, src))
        assert list(uses.items()) == list(g.uses.items())
        try:
            ref = tasm.assemble(src)
        except tasm.AsmError:
            ref = None
        if g.nlabel and not _asm_name(kw["label_prefix"]):
            assert words is None, (seed, kw)       # labels asm.py rejects or reads otherwise: cannot tell
        else:
            # the encoder declines exactly where asm.py fails (sig masks > 255, units > 1, > 1024 words)
            assert words == ref, (seed, kw)
        encoded += words is not None
    assert encoded > 450


def _asm_name(p):
    return re.fullmatch(r"[A-Za-z_.$][A-Za-z0-9_.$]*", p) is not None


# label prefixes: asm names (prefix + N is a label; register, mnemonic and directive names
# included), and others, which make text asm.py rejects (the first group) or reads as the same
# labels (leading blanks) or, in a program with one label, as other statements ('X:nop;'),
# so that the encoder cannot tell
GOOD_PREFIXES = ["L", "T1L", "r", "R", "x", "pc", "zero", "lr", "sp", ".", "..", "$", "_", ".L", "L.", "L$", "nop",
                 "li", "halt", "call", "ret", ".org", ".word", ".equ", ".include", "r0x", "L" * 300]
BAD_PREFIXES = ["", "1", "0x", "0b", "9L", "a b", "L ", "L;", "L#", "L:", "L,", "L[", "L-", "L+1", "%lo", "x(",
                "\t", "L\n", "\u00e9", "L\u00e9", "\u65e5\u672c", "'L", "L'", 'L"', "X:nop;"]
OTHER_PREFIXES = [" L", "\tL"]


@need
def test_gen_text_label_prefixes():
    """words=True gives words only where they are asm.py's: for any label prefix the text is
    gen.py's, but only an asm name makes prefix + N a label."""
    for p in GOOD_PREFIXES + BAD_PREFIXES + OTHER_PREFIXES:
        encoded = assembled = 0
        for seed in range(12):
            kw = dict(length=30, label_prefix=p, sig=True, fifo=True, sig_bits=(0, 1, 2))
            g = Gen(seed, **kw)
            src = g.generate()
            text, uses, words = fastgen.gen_text(seed, words=True, **kw)
            assert text == src and g.nlabel > 0, (p, seed)
            try:
                ref = tasm.assemble(src)
            except tasm.AsmError:
                ref = None
            assert words == (ref if p in GOOD_PREFIXES else None), (p, seed)
            encoded += words is not None
            assembled += ref is not None
        assert encoded == (12 if p in GOOD_PREFIXES else 0), p
        assert assembled == (0 if p in BAD_PREFIXES else 12), p
    # a program without labels does not show its prefix: the words are asm.py's
    for seed in range(40):
        g = Gen(seed, 1, label_prefix="0x")
        src = g.generate()
        if g.nlabel == 0:
            assert fastgen.gen_text(seed, words=True, length=1, label_prefix="0x") == (src, g.uses, tasm.assemble(src))
            break
    else:
        raise AssertionError("no program without labels")
    # asm.py assembles this one without an error, but reads the label line 'X:nop;1:' as a
    # label X and a nop: 8 words, not the port's 7
    g = Gen(12, 3, label_prefix="X:nop;")
    src = g.generate()
    assert len(tasm.assemble(src)) == 8
    assert fastgen.gen_text(12, words=True, length=3, label_prefix="X:nop;") == (src, g.uses, None)
    # any str gen.py's f-strings take, a lone surrogate too
    for p in ("L\udc80", "\ud800x"):
        g = Gen(3, 40, label_prefix=p)
        assert fastgen.gen_text(3, words=True, length=40, label_prefix=p) == (g.generate(), g.uses, None)


@need
def test_text_buffer_not_kept_large():
    """A long text gets a buffer of its own; the thread keeps only the default one, so later
    calls do not copy megabytes (the text is read with string_at, ntext bytes)."""
    g = Gen(1, 250, label_prefix="L" * 20000)
    assert fastgen.gen_text(1, length=250, label_prefix="L" * 20000) == (g.generate(), g.uses)
    g = Gen(2)
    assert fastgen.gen_text(2) == (g.generate(), g.uses)
    assert len(fastgen._tls.text) == 1 << 18


@need
def test_gen_defaults():
    for seed in (0, 1, 12345):
        g = Gen(seed)
        assert fastgen.gen_text(seed) == (g.generate(), g.uses)


# --------------------------------------------------------------------------
# make_program against the full reference
# --------------------------------------------------------------------------

def _compare(seed, length, ops, h2c, threads, stim_on):
    try:
        fast, ferr = fastgen.program_text(seed, length, ops, h2c, threads, stim_on), None
    except AssertionError as e:
        fast, ferr = None, e
    try:
        ref, rerr = fastgen.reference_program(seed, length, ops, h2c, threads, stim_on), None
    except AssertionError as e:
        ref, rerr = None, e
    assert repr(ferr) == repr(rerr), (seed, length, threads, ferr, rerr)
    if ferr is None:
        assert fastgen.diff(fast, ref, text=True) == [], (seed, length, ops, h2c, threads, stim_on)
        # make_program's own result: the same words / H2C / uses as the text-producing call
        _, w, h, u, n0 = fastgen.make_program(seed, length, ops, h2c, threads, stim_on)
        assert (w, h, list(u.items()), n0) == (fast[1], fast[2], list(fast[3].items()), fast[4])
        wa = fastgen.make_program(seed, length, ops, h2c, threads, stim_on, array=True)[1]
        assert wa.dtype == np.uint32 and wa.tolist() == w
    return ferr


OPS_SUBSETS = [("time", "mem", "fifo", "ser", "ser_rx", "ser_slave", "sig", "illegal"),
               ("mem", "ser_rx", "ser_slave"), ("pins", "fifo", "crc", "sig", "timed"),
               ("mem", "fifo", "crc", "ser_slave"),
               ("pins", "time", "mem", "fifo", "crc", "ser", "ser_rx", "sig", "watch"), ()]


@need
@pytest.mark.parametrize("threads", [2, 1])
def test_make_program_harness_default(threads):
    for seed in range(1, 700 if threads == 2 else 400):
        _compare(seed, 60, ALL_OPS, 3, threads, True)


@need
def test_make_program_configurations():
    rng = random.Random(4)
    n = 0
    for threads in (1, 2):
        for stim_on in (True, False):
            for seed in rng.sample(range(10 ** 6), 60):
                _compare(seed, 60, ALL_OPS, 3, threads, stim_on)
                n += 1
        for ops in OPS_SUBSETS:
            for seed in rng.sample(range(10 ** 6), 50):
                _compare(seed, 60, ops, 3, threads, rng.random() < 0.5)
                n += 1
        for length in (8, 20, 120, 200):
            for seed in rng.sample(range(10 ** 6), 40):
                _compare(seed, length, ALL_OPS, 3, threads, True)
                n += 1
        for h2c in range(5):
            for seed in rng.sample(range(10 ** 6), 40):
                _compare(seed, 60, ALL_OPS, h2c, threads, True)
                n += 1
        for seed in (SPECIAL_SEEDS + [2 ** 32 + k for k in range(20)] + list(range(-20, 0))
                     + [2 ** 100 + k for k in range(6)]):
            _compare(seed, 40, ALL_OPS, 2, threads, True)
            n += 1
    assert n > 1500


@need
def test_make_program_layout_errors():
    """Where make_program's layout assertions fire (long programs), fastgen raises the same
    AssertionError, with the same length in the message; both kinds occur."""
    kinds = collections.Counter()
    for threads, length, seeds in ((2, 200, range(1, 160)), (2, 170, range(500, 560)), (1, 250, range(1, 200))):
        for seed in seeds:
            err = _compare(seed, length, ALL_OPS, 3, threads, True)
            if err is not None:
                kinds["n0" if "thread 0" in str(err) else "image"] += 1
    assert kinds["n0"] >= 3 and kinds["image"] >= 3, kinds


@need
def test_unsupported_and_edge_arguments():
    # longer than the 1024-word memory (the reference raises AsmError): the Python path
    for length, threads in ((1500, 1), (3000, 2), (40000, 1)):
        with pytest.raises(fastgen.Unsupported):
            fastgen.make_program(11, length, ALL_OPS, 3, threads)
    with pytest.raises(tasm.AsmError):
        pipeline.build_program(11, 1500, 3, 1)
    for bad in (dict(h2c_words=-1), dict(h2c_words=fastgen.H2C_MAX + 1), dict(seed=1.0), dict(length=60.0)):
        args = dict(seed=5, length=60, ops=ALL_OPS, h2c_words=3, threads=2)
        args.update(bad)
        with pytest.raises(fastgen.Unsupported):
            fastgen.make_program(**args)
    # threads other than 1 is the two-thread layout, as in make_program; ops may be any iterable
    assert fastgen.make_program(9, 60, ALL_OPS, 3, 3)[1:] == fastgen.make_program(9, 60, ALL_OPS, 3, 2)[1:]
    assert fastgen.make_program(9, 60, set(ALL_OPS), 3, 2)[1:] == fastgen.make_program(9, 60, list(ALL_OPS), 3, 2)[1:]
    # lengths down to negative ones, a bool seed, a large H2C count
    for length in (-5, 0, 1, 8):
        for threads in (1, 2):
            _compare(21, length, ALL_OPS, 3, threads, True)
    _compare(True, 30, ALL_OPS, 1, 2, True)
    _compare(22, 30, ALL_OPS, 300, 2, True)


@need
def test_op_table_matches_isa():
    from lanes import fastasm
    fixed = {"bz": fastasm._base_of("BEQ"), "bnz": fastasm._base_of("BNE"),
             "call": fastasm._base_of("JAL") | (7 << 23), "ret": fastasm._base_of("JR") | (7 << 20)}
    seen = 0
    for name, base, _ in fastgen.op_table():
        if name in ("li", ".word", ""):
            continue
        assert base == (fixed[name] if name in fixed else fastasm._base_of(name.upper())), name
        seen += 1
    assert seen == 88


def test_sigsetjmp_only_where_c_allows_it():
    """C11 7.13.1.1p4 (and POSIX for sigsetjmp): the call is the whole controlling
    expression, or compared with a constant as that whole expression; not assigned."""
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", fastgen.SRC.read_text(), flags=re.S)
    calls = [line.strip() for line in code.splitlines() if "sigsetjmp" in line]
    assert len(calls) >= 4
    for c in calls:
        assert re.fullmatch(r"if \(sigsetjmp\(\w+(\.\w+)?, 0\) != 0\)( \{)?", c), c


# --------------------------------------------------------------------------
# the supply: Built and packets with and without fastgen
# --------------------------------------------------------------------------

def _built_fields(b):
    return (b.seed, b.threads, b.words.dtype, b.words.tolist(), b.h2c, list(b.uses.items()), b.irq_mask,
            b.sch.tolist(), b.wave.tolist(), b.static)


@need
def test_built_identical_without_fastgen(monkeypatch):
    fast = {}
    for threads in (1, 2):
        for seed in list(range(1, 50)) + [2 ** 33 + 5]:
            fast[threads, seed] = _built_fields(pipeline.Built(seed, 60, 3, threads, 16384, 1, asm_check=1))
    monkeypatch.setattr(pipeline, "fastgen", None)
    for (threads, seed), f in fast.items():
        assert f == _built_fields(pipeline.Built(seed, 60, 3, threads, 16384, 1, asm_check=1)), (threads, seed)


@need
def test_built_errors_identical(monkeypatch):
    errs = {}
    for seed in range(1, 60):
        try:
            pipeline.Built(seed, 200, 3, 2, 16384, 1, asm_check=1)
        except AssertionError as e:
            errs[seed] = repr(e)
    assert errs
    monkeypatch.setattr(pipeline, "fastgen", None)
    for seed, e in errs.items():
        with pytest.raises(AssertionError) as ei:
            pipeline.Built(seed, 200, 3, 2, 16384, 1)
        assert repr(ei.value) == e


@need
def test_spot_check_catches_a_wrong_word(monkeypatch):
    real = fastgen.make_program

    def corrupt(*a, **k):
        src, w, h, u, n0 = real(*a, **k)
        w = w.copy()
        w[3] ^= 1 << 5
        return src, w, h, u, n0
    monkeypatch.setattr(fastgen, "make_program", corrupt)
    pipeline.Built(129, 60, 3, 2, 16384, 1, asm_check=64)          # 129 % 64 != 0: not checked
    with pytest.raises(AssertionError, match="lanes.fastgen disagrees with the reference"):
        pipeline.Built(128, 60, 3, 2, 16384, 1, asm_check=64)

    def wrong_uses(*a, **k):
        src, w, h, u, n0 = real(*a, **k)
        return src, w, h, {**u, "nop": u.get("nop", 0) + 1}, n0
    monkeypatch.setattr(fastgen, "make_program", wrong_uses)
    with pytest.raises(AssertionError, match="uses"):
        pipeline.Built(64, 60, 3, 1, 16384, 1, asm_check=64)


@need
def test_fastgen_check_rate(monkeypatch):
    """Results from fastgen are checked every fastgen_check-th seed (the workers' default
    FASTGEN_CHECK = 256), or every asm_check-th when fastgen_check is not given."""
    checked = []
    monkeypatch.setattr(pipeline, "_check_fastgen", lambda seed, *a: checked.append(seed))
    for seed in range(1, 600):
        pipeline.build_program(seed, 60, 3, 2, asm_check=64, fastgen_check=pipeline.FASTGEN_CHECK)
    assert pipeline.FASTGEN_CHECK == 256 and checked == [256, 512]
    checked.clear()
    for seed in range(1, 300):
        pipeline.build_program(seed, 60, 3, 2, asm_check=64)
    assert checked == [64, 128, 192, 256]


def _supply_packets(seeds, threads):
    cfg = {"iss_lanes": 64, "horizon": 16384, "len": 60, "h2c": 3, "threads": threads, "half": 1, "time0": 0,
           "asm_check": 8, "fastgen_check": 8}
    sup = pipeline.Supply(seeds, cfg, 2, chunk=16)
    out, uses, by = {}, collections.Counter(), collections.Counter()
    while True:
        items = sup.get(block=True)
        if items is None:
            break
        for p in items:
            if p.iss_status == "cov":
                uses.update(p.cov["uses"])
                by.update(fastgen=p.cov["timing"]["fastgen"], gen_py=p.cov["timing"]["gen_py"])
            else:
                out[p.seed] = p
    sup.close()
    return out, uses, by


@need
def test_supply_packets_with_and_without_fastgen(monkeypatch):
    seeds = list(range(700, 760))
    a, ua, by_a = _supply_packets(seeds, 2)
    monkeypatch.setenv("LANES_FASTGEN", "0")          # the spawned workers inherit it
    b, ub, by_b = _supply_packets(seeds, 2)
    assert by_a == {"fastgen": len(seeds), "gen_py": 0} and by_b == {"fastgen": 0, "gen_py": len(seeds)}
    assert sorted(a) == sorted(b) == seeds and ua == ub
    for s in seeds:
        assert a[s].iss_status == b[s].iss_status == "done"
        for f in ("words", "wave", "sch", "iss"):
            assert np.array_equal(getattr(a[s], f), getattr(b[s], f)), (s, f)
        assert a[s].iss_cycles == b[s].iss_cycles


# --------------------------------------------------------------------------
# unavailable: disabled, no compiler, failed build, failed self-test
# --------------------------------------------------------------------------

def _run_py(code, **env):
    e = {**os.environ, **env}
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=e, capture_output=True, text=True, timeout=300)


_FALLBACK = """
from lanes import fastgen, pipeline
assert not fastgen.available()
print("REASON", fastgen.reason())
try:
    fastgen.make_program(5, 60, ("mem",), 3, 2)
    raise SystemExit("no Unsupported")
except fastgen.Unsupported:
    pass
b = pipeline.Built(5, 60, 3, 2, 16384, 1, asm_check=5)
assert b.words.tolist() == pipeline.make_program(5, 60, pipeline.ALL_OPS, 3, 2, True)[1]
fastgen.available(); fastgen.reason()
print("OK")
"""


def test_disabled_by_environment():
    p = _run_py(_FALLBACK, LANES_FASTGEN="0")
    assert p.returncode == 0, p.stderr
    assert "REASON disabled by LANES_FASTGEN=0" in p.stdout and "OK" in p.stdout
    assert "unavailable" not in p.stderr                   # an explicit choice is not reported


def test_no_compiler_falls_back(tmp_path):
    p = _run_py(_FALLBACK, LANES_FASTGEN_CC=str(tmp_path / "no-such-cc"))
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout and "not usable" in p.stdout
    assert p.stderr.count("lanes.fastgen: unavailable") == 1          # said once


def test_failed_build_falls_back(tmp_path):
    cc = tmp_path / "fakecc"
    cc.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "fakecc 1.0 $$"; exit 0; fi\n'
                  'echo "fakecc: error: cannot compile" >&2\nexit 1\n')
    cc.chmod(0o755)
    p = _run_py(_FALLBACK, LANES_FASTGEN_CC=str(cc), XDG_CACHE_HOME=str(tmp_path / "cache"))
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout and "build failed" in p.stdout and "cannot compile" in p.stdout
    assert p.stderr.count("lanes.fastgen: unavailable") == 1


# --------------------------------------------------------------------------
# the reference the port follows: recorded, and a change turns fastgen off
# --------------------------------------------------------------------------

def test_reference_fingerprint_is_current():
    """fastgen.REFERENCE is this checkout's reference. A change to gen.py, asm.py, isa.py or
    make_program's construction fails here (and makes fastgen unavailable) until fastgen.c is
    brought up to date, --check passes and --fingerprint is recorded (README)."""
    assert fastgen.reference_fingerprint() == fastgen.REFERENCE


@need
def test_reference_program_is_live(monkeypatch):
    """--check and the workers' spot check compare with cosim.common.make_program as it is now
    (not a copy of its construction): a change there shows as a difference."""
    import cosim.common
    real = cosim.common.make_program

    def edited(*a, **k):                 # stands in for an edit to make_program's construction
        src, words, h2c, uses = real(*a, **k)
        return src, words, h2c + [0], uses
    monkeypatch.setattr(cosim.common, "make_program", edited)
    fast = fastgen.make_program(64, 60, ALL_OPS, 3, 2)
    assert fastgen.diff(fast, fastgen.reference_program(64, 60, ALL_OPS, 3, 2))
    with pytest.raises(AssertionError, match="disagrees with the reference"):
        pipeline.build_program(64, 60, 3, 2, asm_check=64)
    monkeypatch.undo()
    assert not fastgen.diff(fast, fastgen.reference_program(64, 60, ALL_OPS, 3, 2))


@need
def test_changed_reference_disables_fastgen(tmp_path, monkeypatch, capsys):
    """An edit to gen.py that the load-time self-test misses (the last undefined SUB encoding:
    ~7% of harness programs change) makes fastgen unavailable, so programs come from the
    current gen.py, not from a port of the old one."""
    text = (ROOT / "test" / "cosim" / "gen.py").read_text()
    edited = text.replace("(0x1E, 7), (0x1F, 7))", "(0x1E, 7), (0x1F, 6))")
    assert edited != text
    (tmp_path / "gen.py").write_text(edited)
    # the fingerprint reads the file of the cosim.gen this process imported
    monkeypatch.setattr(sys.modules["cosim.gen"], "__file__", str(tmp_path / "gen.py"))
    monkeypatch.setattr(fastgen, "_ignore_reference", False)
    try:
        fastgen._reset()
        assert not fastgen.available()
        assert "reference changed" in fastgen.reason() and "test/cosim/gen.py" in fastgen.reason()
        assert capsys.readouterr().err.count("lanes.fastgen: unavailable") == 1
        with pytest.raises(fastgen.Unsupported):
            fastgen.make_program(3, 60, ALL_OPS, 3, 2)
        assert pipeline.build_program(3, 60, 3, 2)[0] == pipeline.make_program(3, 60, ALL_OPS, 3, 2)[1]
        # --check compares with the reference as it is, recorded or not; --fingerprint shows the change
        assert fastgen.main(["--check", "1-3", "--processes", "1"]) == 0
        out = capsys.readouterr().out
        assert "mismatches 0" in out and "differs from fastgen.REFERENCE (test/cosim/gen.py)" in out
        assert fastgen.main(["--fingerprint"]) == 1
        assert "# changed: recorded" in capsys.readouterr().out
    finally:
        monkeypatch.undo()
        fastgen._ignore_reference = False
        fastgen._reset()
    assert fastgen.available()


@need
def test_op_table_checked_at_load(monkeypatch):
    """The C op table is compared with tools/tempo/isa.py when the library loads, not only here."""
    import dataclasses
    from tools.tempo import isa
    lib = ctypes.CDLL(str(fastgen.library_path()))
    fastgen._bind(lib)
    assert fastgen._op_table_check(lib) == 88
    d = isa.BY_MNEMONIC["XOR"]
    monkeypatch.setitem(isa.BY_MNEMONIC, "XOR", dataclasses.replace(d, opcode=d.opcode ^ 1))
    with pytest.raises(fastgen._Unavailable, match="'xor'"):
        fastgen._op_table_check(lib)


# the build cache: every directory searched first, then the first writable one; stale
# temporaries swept; the hashed bytes compiled; a timed-out compiler's group killed

@need
def test_build_falls_back_past_a_read_only_cache_dir(tmp_path, monkeypatch):
    ro, xdg = tmp_path / "ro", tmp_path / "xdg"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("a read-only directory is writable here (root?)")
        monkeypatch.setattr(fastgen, "_cache_dirs", lambda: iter([ro, xdg]))
        path = fastgen._build()
        assert path.parent == xdg and path.name == fastgen.library_path().name and path.stat().st_size > 0
        assert list(ro.iterdir()) == []
    finally:
        ro.chmod(0o755)


@need
def test_build_found_in_a_later_cache_dir(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    b.mkdir()
    lib = fastgen.library_path()
    (b / lib.name).write_bytes(lib.read_bytes())
    monkeypatch.setattr(fastgen, "_cache_dirs", lambda: iter([a, b]))
    assert fastgen._build() == b / lib.name
    assert not a.exists() or list(a.iterdir()) == []            # nothing compiled into the first


@need
def test_build_sweeps_stale_temporaries(tmp_path, monkeypatch):
    lib = fastgen.library_path()
    (tmp_path / lib.name).write_bytes(lib.read_bytes())
    old, new = tmp_path / f".{lib.name}.123.ab.tmp", tmp_path / f".{lib.name}.456.cd.tmp"
    for f in (old, new):
        f.write_bytes(b"x")
    os.utime(old, (time.time() - 2 * fastgen._STALE_TMP,) * 2)
    monkeypatch.setattr(fastgen, "_cache_dirs", lambda: iter([tmp_path]))
    assert fastgen._build() == tmp_path / lib.name
    assert not old.exists() and new.exists()              # a live builder's file stays


@need
def test_build_compiles_the_hashed_source(tmp_path, monkeypatch):
    """An edit saved between hashing the source and compiling it is not compiled under
    the old source's name: the compiler gets the bytes that were hashed."""
    src = tmp_path / "fastgen.c"
    src.write_bytes(fastgen.SRC.read_bytes())
    real = fastgen._compiler

    def compiler_then_edit():
        r = real()
        src.write_text('#error "edited after hashing"\n')
        return r
    monkeypatch.setattr(fastgen, "SRC", src)
    monkeypatch.setattr(fastgen, "_compiler", compiler_then_edit)
    monkeypatch.setattr(fastgen, "_cache_dirs", lambda: iter([tmp_path / "cache"]))
    path = fastgen._build()
    assert path.name == fastgen.library_path().name
    lib = ctypes.CDLL(str(path))
    assert lib.fg_abi() == fastgen.ABI


def test_build_timeout_kills_the_compiler_group(tmp_path, monkeypatch):
    """On a timeout the whole compiler (driver and its children, which write the output)
    is killed, not only the driver."""
    mark = tmp_path / "late"
    cc = tmp_path / "slowcc"
    cc.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "slowcc $$"; exit 0; fi\n'
                  f'(sleep 1.5; echo late > "{mark}") &\nwait\n')
    cc.chmod(0o755)
    monkeypatch.setenv("LANES_FASTGEN_CC", str(cc))
    monkeypatch.setattr(fastgen, "_BUILD_TIMEOUT", 0.3)
    monkeypatch.setattr(fastgen, "_cache_dirs", lambda: iter([tmp_path / "cache"]))
    with pytest.raises(fastgen._Unavailable, match="no result after"):
        fastgen._build()
    time.sleep(2)
    assert not mark.exists()
    assert list((tmp_path / "cache").iterdir()) == []         # its temporary file removed


@need
def test_failed_self_test_falls_back(monkeypatch, capsys):
    real = fastgen.reference_program

    def off_by_one(*a, **k):
        src, w, h, u, n0 = real(*a, **k)
        return src, w, h, u, n0 + 1
    try:
        monkeypatch.setattr(fastgen, "reference_program", off_by_one)
        fastgen._reset()
        assert not fastgen.available()
        assert "self-test" in fastgen.reason() and "n0" in fastgen.reason()
        with pytest.raises(fastgen.Unsupported):
            fastgen.make_program(3, 60, ALL_OPS, 3, 2)
        assert capsys.readouterr().err.count("lanes.fastgen: unavailable") == 1
        assert pipeline.build_program(3, 60, 3, 2, asm_check=3)[0] == pipeline.make_program(3, 60, ALL_OPS, 3, 2)[1]
    finally:
        monkeypatch.undo()
        fastgen._reset()
    assert fastgen.available()


def test_cli_check_small():
    p = subprocess.run([sys.executable, "-m", "lanes.fastgen", "--check", "1-40,-3..3,4294967296+3", "--processes",
                        "1"], cwd=ROOT, capture_output=True, text=True, timeout=300)
    if not fastgen.available():
        assert p.returncode != 0
        return
    assert p.returncode == 0, p.stdout + p.stderr
    assert "ok 50, both raise 0, unsupported 0, mismatches 0" in p.stdout


def _cli(*args, **env):
    return subprocess.run([sys.executable, "-m", "lanes.fastgen", *args], cwd=ROOT, env={**os.environ, **env},
                          capture_output=True, text=True, timeout=300)


@need
def test_cli_check_fails_when_nothing_was_compared():
    """Seeds fastgen declines were not compared: --check fails on them unless told otherwise."""
    p = _cli("--check", "1-3", "--h2c", "5000", "--processes", "1")
    assert p.returncode == 1 and "unsupported 3, mismatches 0" in p.stdout and "not compared" in p.stdout
    p = _cli("--check", "1-3", "--h2c", "5000", "--processes", "1", "--allow-unsupported")
    assert p.returncode == 0, p.stdout + p.stderr


def test_cli_check_unavailable():
    p = _cli("--check", "1-3", "--processes", "1", LANES_FASTGEN="0")
    assert p.returncode == 1 and "Traceback" not in p.stderr
    assert "cannot check, fastgen is unavailable: disabled by LANES_FASTGEN=0" in p.stderr
