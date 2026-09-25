"""VecISS (lanes/iss_vec.py) against the scalar golden model tools.tempo.iss."""
import os
import random

import numpy as np
import pytest

import lanes.paths  # noqa: F401
from lanes import iss_vec as V
from lanes.iss_lockstep import build_case, hashed_state, lockstep
from tools.tempo import isa

from cosim.common import iss_run  # noqa: E402

TIME0 = 1


# ---------------------------------------------------------------- (1) decode

def _check_words(words):
    got = V.decode_operands(words)
    for w, (mn, ill, ops) in zip(words, got):
        d = isa.decode(w)
        assert (mn, ill, ops) == (d.mnemonic, d.illegal, d.operands), hex(w)


def test_decode_every_opcode_rt_f():
    words = []
    rng = random.Random(7)
    for op in range(64):
        for rt in range(8):
            for f in range(2):
                for _ in range(4):
                    words.append((op << 26) | (rng.getrandbits(3) << 23) | (rng.getrandbits(3) << 20)
                                 | (rt << 17) | (f << 16) | rng.getrandbits(16))
    _check_words(words)
    # the table itself, entry by entry
    for key in range(1024):
        op, rt, f = key >> 4, (key >> 1) & 7, key & 1
        d = isa.decode((op << 26) | (rt << 17) | (f << 16))
        name = V.MNEMONICS[V.DECODE_TABLE[key]]
        if d.illegal:
            exp = {isa.SER_OP: "ILL_SER", isa.CRC_OP: "ILL_CRC", isa.SYS_OP: "ILL_SYS"}.get(op, "ILL_OP")
            assert name == exp
        else:
            assert name == d.mnemonic


def test_decode_random_words():
    rng = random.Random(11)
    _check_words([rng.getrandbits(32) for _ in range(20000)] + [0, 0xFFFFFFFF])


# ---------------------------------------------------------------- (2) lockstep

def _lockstep(seeds, threads):
    msgs = []
    nbad, checks, total = lockstep(seeds, threads=threads, every=1, time0=TIME0, out=msgs.append)
    assert nbad == 0, "\n".join(msgs)
    assert checks == total      # every cycle of every lane was compared


def test_lockstep_threads2():
    _lockstep(range(1, 17), 2)


def test_lockstep_threads1():
    _lockstep(range(1, 9), 1)


def test_lockstep_detects_a_bug():
    """The checker itself: a VecISS with a wrong ADD must be caught."""
    orig = V.VecISS._register_handlers

    def broken(self):
        orig(self)
        sub = self._handlers[V.MN["SUB"]]
        self._handlers[V.MN["ADD"]] = sub
        self._handlers[V.MN["ADDI"]] = self._handlers[V.MN["XORI"]]
    V.VecISS._register_handlers = broken
    try:
        msgs = []
        nbad, _, _ = lockstep([1, 2], threads=2, out=msgs.append)
    finally:
        V.VecISS._register_handlers = orig
    assert nbad == 2 and any("DIVERGENCE" in m for m in msgs)


# ---------------------------------------------------------------- (3) result

def _run_vec(cases, threads):
    vec = V.VecISS(len(cases))
    for k, (w, h, i, s) in enumerate(cases):
        vec.load(k, w, h, TIME0, threads, i, s)
    vec.run_until_done()
    assert (vec.state == V.DONE).all()
    return vec


@pytest.mark.parametrize("threads,seeds", [(2, range(1, 17)), (1, range(1, 9))])
def test_result_matches_iss_run(threads, seeds):
    cases = [build_case(s, 60, threads) for s in seeds]
    vec = _run_vec(cases, threads)
    for k, (w, h, i, s) in enumerate(cases):
        exp = hashed_state(iss_run(w, h, TIME0, threads, s, i))
        got = vec.result(k)
        assert got == exp, f"seed {list(seeds)[k]}"
        assert vec.result(k) == got           # result() does not disturb the lane


def test_keep_events():
    cases = [build_case(s, 60, 2) for s in (3, 4)]
    vec = V.VecISS(2, keep_events=True)
    for k, (w, h, i, s) in enumerate(cases):
        vec.load(k, w, h, TIME0, 2, i, s)
    vec.run_until_done()
    for k, (w, h, i, s) in enumerate(cases):
        exp = iss_run(w, h, TIME0, 2, s, i)
        got = vec.result(k)
        assert got["pin_events"] == exp["pin_events"]
        assert (got["pin_hash"], got["pin_count"]) == V.E.hash_events(exp["pin_events"])


# ---------------------------------------------------------------- (4) reload

def test_reload_while_running():
    cases = [build_case(s, 60, 2) for s in (5, 6, 7, 8)]
    late = build_case(9, 60, 2)
    ref = _run_vec([late], 2).result(0)
    vec = V.VecISS(4)
    for k, (w, h, i, s) in enumerate(cases):
        vec.load(k, w, h, TIME0, 2, i, s)
    vec.step(137)
    vec.result(1)
    vec.snapshot(2)
    w, h, i, s = late
    vec.load(2, w, h, TIME0, 2, i, s)           # lane 2 restarts; the others keep running
    vec.step(50)
    snap = vec.snapshot(0)
    assert vec.snapshot(0) == snap
    vec.run_until_done()
    assert (vec.state == V.DONE).all()
    assert vec.result(2) == ref
    ref_all = _run_vec(cases, 2)
    for k in (0, 1, 3):
        assert vec.result(k) == ref_all.result(k)
    # a finished lane is refilled with the same schedule list object (row reuse)
    vec.load(0, w, h, TIME0, 2, i, s)
    vec.run_until_done()
    assert vec.result(0) == ref


def test_timeout_state():
    w, h, i, s = build_case(1, 60, 2)
    vec = V.VecISS(1, max_cycles=50)
    vec.load(0, w, h, TIME0, 2, i, s)
    vec.run_until_done()
    assert vec.state[0] == V.TIMEOUT and vec.cycles[0] == 50


# ---------------------------------------------------------------- (5) large

@pytest.mark.skipif(not os.environ.get("LANES_LOCKSTEP_N"), reason="set LANES_LOCKSTEP_N=256")
def test_lockstep_large():
    n = int(os.environ["LANES_LOCKSTEP_N"])
    _lockstep(range(1, n + 1), 2)
    _lockstep(range(1, n // 4 + 1), 1)


def test_packed_schedule_load_matches_list():
    """A packed schedule (lanes.stim.schedule_packed) loads exactly like the
    tuple list, and schedule rows are reused through the free list."""
    from lanes import stim
    from lanes.iss_vec import VecISS
    from lanes.jobs import make_job
    a, b = VecISS(16, max_cycles=16384), VecISS(16, max_cycles=16384)
    for rnd in range(2):
        for lane in range(16):
            j = make_job((100 * rnd + lane + 1, 60, 3, 2, 16384))
            a.load(lane, j.words, j.h2c, 0, 2, j.irq_mask, j.schedule)
            b.load(lane, j.words, j.h2c, 0, 2, j.irq_mask, stim.schedule_packed(j.seed, 300_000, keep=16384))
        a.run_until_done()
        b.run_until_done()
        for lane in range(16):
            assert a.result(lane) == b.result(lane)


def _lane_state(vec, lane):
    """Every per-lane and per-thread array of `vec` at `lane`, and its schedule row."""
    out = {}
    for k, x in vars(vec).items():
        if isinstance(x, np.ndarray) and not k.startswith("_"):
            if x.shape[:1] == (vec.L,):
                out[k] = x[lane].tolist()
            elif x.shape[:1] == (2 * vec.L,):
                out[k] = x[2 * lane:2 * lane + 2].tolist()
    r = int(vec.sched_row[lane])
    out["schedule"] = vec._rows[r, :int(vec.sched_end[lane])].tolist() if r >= 0 else None
    return out


def test_reload_resets_every_field():
    """A lane loaded after other programs ran in it (and in its neighbours) is
    in exactly the state of a lane loaded fresh, field by field, and runs the
    same; thread / serializer fields are rows of shared blocks (_reset_lane)."""
    from lanes import stim
    from lanes.jobs import make_job
    L = 6
    dirty, fresh = V.VecISS(L, max_cycles=16384), V.VecISS(L, max_cycles=16384)
    for rnd in range(3):
        for lane in range(L):
            j = make_job((1000 * rnd + lane + 7, 60, 3, 2 - (lane % 2), 16384))
            dirty.load(lane, j.words, j.h2c, 0, j.threads, j.irq_mask, stim.schedule_packed(j.seed, 300_000,
                                                                                            keep=16384))
        dirty.run_until_done()
    names = _lane_state(fresh, 0)
    assert len(names) > 140 and {"t_pc", "t_crc_width", "s_msb_first", "s_tx_hold_time", "s_rx_pop_time",
                                 "s_tx_pos", "s_clk_prev", "time", "ext"} <= set(names)
    for lane, (seed, threads, time0) in enumerate([(5, 2, 0), (6, 1, 1), (7, 2, 5), (8, 1, 0), (9, 2, 3), (10, 2, 0)]):
        j = make_job((seed, 60, 3, threads, 16384))
        sch = stim.schedule_packed(seed, 300_000, keep=16384)
        dirty.load(lane, j.words, j.h2c, time0, threads, j.irq_mask, sch)
        fresh.load(lane, j.words, j.h2c, time0, threads, j.irq_mask, sch)
        assert _lane_state(dirty, lane) == _lane_state(fresh, lane)
    dirty.run_until_done()
    fresh.run_until_done()
    for lane in range(L):
        assert dirty.result(lane) == fresh.result(lane)
        assert _lane_state(dirty, lane) == _lane_state(fresh, lane)


# ---------------------------------------------------------------- (6) cycle paths, readout

def _all_arrays(vec):
    return {k: x for k, x in vars(vec).items() if isinstance(x, np.ndarray)}


def test_cycle_paths_identical():
    """The whole-array cycle (_cycle_full, with and without inactive lanes) and
    the gathered one (_cycle) leave every state array identical after every
    step: one- and two-thread programs, finished lanes refilled, some lanes
    idle, reloads while running."""
    from lanes import pipeline
    L = 48
    rng = random.Random(4)
    vs = [V.VecISS(L, max_cycles=16384) for _ in range(3)]
    for v, mode in zip(vs, ("auto", "full", "idx")):
        v.cycle_mode = mode
    seed = [9000]

    def load(lane):
        th = rng.choice([1, 2])
        b = pipeline.Built(seed[0], 60, 3, th, 16384, 1, 0)
        seed[0] += 1
        t0 = rng.choice([0, 1, 3])
        for v in vs:
            v.load(lane, b.words, b.h2c, t0, th, b.irq_mask, b.sch)

    for lane in range(L):
        if lane % 7:
            load(lane)
    loaded, steps = L, 0
    while True:
        k = rng.randint(1, 12)
        for v in vs:
            v.step(k)
        steps += 1
        ref = _all_arrays(vs[0])
        for v in vs[1:]:
            got = _all_arrays(v)
            for name, x in ref.items():
                assert np.array_equal(x, got[name]), f"{name} differs after step {steps} ({v.cycle_mode})"
        st = vs[0].state
        for lane in np.flatnonzero((st == V.DONE) | (st == V.TIMEOUT)).tolist():
            for v in vs:
                v.state[lane] = V.IDLE
            if loaded < 160:
                load(lane)
                loaded += 1
        if loaded < 160 and steps % 9 == 0:
            load(int(rng.randrange(L)))
            loaded += 1
        if loaded >= 160 and not ((st == V.RUN) | (st == V.POST)).any():
            break
    assert steps > 50


def test_readout_vectors_match_result():
    """readout_vectors (the supply worker's bulk readout) is row for row
    readout.to_vector(result(lane), threads)."""
    from lanes import pipeline
    from lanes.readout import to_vector
    L = 40
    vec = V.VecISS(L, max_cycles=16384)
    for lane in range(L):
        th = 1 + lane % 2
        b = pipeline.Built(7000 + lane, 60, 3, th, 16384, 1, 0)
        vec.load(lane, b.words, b.h2c, lane % 3, th, b.irq_mask, b.sch)
    rng = random.Random(5)
    for _ in range(60):
        vec.step(rng.randint(1, 40))
        lanes = sorted(rng.sample(range(L), rng.randint(1, L)))
        th = [int(vec.threads_used[lane]) for lane in lanes]
        got = vec.readout_vectors(lanes, th)
        for k, lane in enumerate(lanes):
            exp = to_vector(vec.result(lane), th[k])
            assert got.dtype == exp.dtype and np.array_equal(got[k], exp), lane


# ---------------------------------------------------------------- (7) findings 15-22, 24, 25

def test_lockstep_findings_15_22():
    """VERIFICATION.md 15-22, 24 and 25: the directed reproducers and their controls (one thread,
    no stimulus, IRQ mask 0, tools/tempo/tests/cosim_findings.py) stay equal to iss.py
    on every cycle at both start phases and end with the RTL's values at TIME 0; so do
    sweep seeds that exercise them (15: a SIN pop in the cycle a word completes, two
    threads; 18: the 5-bit clocked transmit position, one thread; 16's receive side in
    both, its transmit side, 19-22, 24 and 25 in no sweep seed; 17 is in every lane's start
    state)."""
    from tools.tempo import asm
    from tools.tempo.tests.cosim_findings import CONTROLS, REPRODUCERS
    progs = REPRODUCERS + CONTROLS
    cases = [(asm.assemble(src), [], 0, None) for _, src, _ in progs]
    for time0 in (0, 1):
        msgs = []
        nbad, checks, total = lockstep(range(len(cases)), threads=1, every=1, time0=time0, out=msgs.append,
                                       cases=cases)
        assert nbad == 0 and checks == total, "\n".join(msgs)
    vec = V.VecISS(len(cases))
    for k, (w, h, i, s) in enumerate(cases):
        vec.load(k, w, h, 0, 1, i, s)
    vec.run_until_done()
    for k, (name, _, want) in enumerate(progs):
        regs = vec.result(k)["regs"]
        assert {r: regs[r - 1] for r, _ in want} == dict(want), name
    for threads, seeds in ((2, [4656, 7212, 9294]), (1, [18176, 41804, 46982])):
        _lockstep(seeds, threads)
