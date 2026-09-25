"""lanes.fastiss (fastiss.c: tools/tempo/iss.py's Machine and the lane harness
in C) equals its references: every lane equal to the iss.py Machine it
mirrors in every state field after every cycle (gen.py programs with one and
two threads, random images, post windows, TIMEOUT, TIME near 2**31 and
2**32); the same readout vectors, status, cycles and coverage counters as
lanes.iss_vec.VecISS, directly and through the real supply workers; each
check catches the fault it is there for (planted with -DFI_MUTANT); and
without it (LANES_FASTISS=0, no compiler, a failed build or self-test, a
changed reference) the workers use VecISS. python -m lanes.fastiss runs the
big checks (README)."""
import collections
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from lanes import fastiss as F
from lanes import iss_vec as V
from lanes import pipeline
from lanes.paths import ROOT

need = pytest.mark.skipif(not F.available(), reason=f"fastiss unavailable: {F.reason()}")


def _ok(r):
    assert r["bad"] == 0, "\n".join(r["diffs"])


# --------------------------------------------------------------------------
# the library's tables, and the lockstep's comparator
# --------------------------------------------------------------------------

@need
def test_tables_match_the_references():
    """Checked at load too: the mnemonics, isa.py's opcode table, the decode table (all
    1024 keys against iss_vec.DECODE_TABLE, and against isa.decode), the readout length
    and the state's field list (every ThreadState / SerState field)."""
    from tools.tempo import isa
    lib = F._get()
    F._check_tables(lib)
    dec = np.zeros(1024, np.uint8)
    lib.fi_decode_table(dec.ctypes.data)
    for key in range(1024):
        op, rt, f = key >> 4, (key >> 1) & 7, key & 1
        d = isa.decode((op << 26) | (rt << 17) | (f << 16))
        name = V.MNEMONICS[dec[key]]
        if d.illegal:
            assert name == {isa.SER_OP: "ILL_SER", isa.CRC_OP: "ILL_CRC", isa.SYS_OP: "ILL_SYS"}.get(op, "ILL_OP")
        else:
            assert name == d.mnemonic
    assert F._lib_flat_names(lib) == F.flat_names()


@need
def test_machine_flat_is_machine_snapshot():
    """The lockstep's fast comparator (the Machine's flat state) holds exactly
    machine_snapshot's fields, on machines in every kind of state."""
    from cosim.common import iss_machine
    from lanes.iss_lockstep import ScalarLane
    cases = [F.gen_case(s, 60, 2 - s % 2, 1) for s in range(1, 9)] + [F.random_case(s, 2 - s % 2, 900)
                                                                     for s in range(1, 13)]
    seen = 0
    for w, h2c, t0, th, irq, sch in cases:
        m = iss_machine([int(x) for x in w], h2c, t0, th, irq)
        sl = ScalarLane(m, F._as_list(sch), 2, 900)
        hc = [0, 0, 0]
        for cyc in range(900):
            sl.tick()
            v = F.machine_flat(m, hc)
            if cyc % 37 == 0 or sl.state in (V.DONE, V.TIMEOUT):
                mem = np.frombuffer(bytes(m.mem), "<u4").tolist()
                assert F.flat_to_snapshot(v, mem) == V.machine_snapshot(m)
                seen += 1
            if sl.state in (V.DONE, V.TIMEOUT):
                break
    assert seen > 100


# --------------------------------------------------------------------------
# per-cycle lockstep against iss.py's Machine
# --------------------------------------------------------------------------

@need
def test_lockstep_gen_two_threads():
    r = F.lockstep([F.gen_case(s, 60, 2, 1) for s in range(1, 201)], 2, 16384)
    _ok(r)
    assert r["checks"] == r["lane_cycles"] > 150_000       # every cycle of every lane


@need
def test_lockstep_gen_one_thread():
    r = F.lockstep([F.gen_case(s, 60, 1, 1) for s in range(1, 101)], 2, 16384)
    _ok(r)
    assert r["checks"] == r["lane_cycles"] > 100_000


@need
@pytest.mark.parametrize("threads", [1, 2])
def test_lockstep_random_images(threads):
    """Random images (every encoding, serializer setups, timed outputs of both threads,
    waits near TIME; TIME near 2**31 and 2**32 and negative time0; H2C 0..4 words;
    random IRQ masks; packed schedules or events on every input pad), post windows of 0
    and 5, max_cycles 700 (TIMEOUTs); every mnemonic retires somewhere in them."""
    r5 = F.lockstep([F.random_case(s, threads, 700) for s in range(1, 97)], 5, 700)
    r0 = F.lockstep([F.random_case(s, threads, 700) for s in range(1001, 1097)], 0, 700)
    _ok(r5)
    _ok(r0)
    ret = r5["cov_retired"] + r0["cov_retired"]
    never = [m for i, m in enumerate(V.MNEMONICS) if not ret[2 * i] + ret[2 * i + 1]]
    assert len(never) <= 2, never          # WAITSIG(C) need the other thread's SIGSET first


@need
def test_lockstep_time0_post_and_timeout():
    """gen.py programs started at other TIMEs (the hash rule TIME > time0, TIME past
    2**32), with post windows 0 and 5, and runs cut by max_cycles."""
    cases = [F.gen_case(s, 40, 2 - s % 2, t0) for s, t0 in zip(range(300, 340), [0, 3, 30, (1 << 32) - 150, -5] * 8)]
    _ok(F.lockstep(cases, 0, 16384))
    _ok(F.lockstep(cases, 5, 16384))
    r = F.lockstep(cases, 2, 250)
    _ok(r)
    assert r["lane_cycles"] <= 40 * 252


@need
def test_lockstep_findings_15_to_22():
    """VERIFICATION.md 15-22, 24 and 25: the directed reproducers and their controls
    (tools/tempo/tests/cosim_findings.py) stay equal to iss.py on every cycle at both
    slot phases and end with the RTL's values at TIME 0 (gen.py programs reach 15 and
    18 only on a few seeds and 16's transmit side, 19-22, 24 and 25 on none; the load-time
    self-test runs the reproducers too)."""
    from tools.tempo.tests.cosim_findings import CONTROLS, REPRODUCERS
    progs = REPRODUCERS + CONTROLS
    cases = F._directed_cases(progs)
    _ok(F.lockstep(cases, 2, 4096))
    fast = F.FastISS(len(progs), 2, 4096)
    for k, (w, h2c, t0, th, irq, sch) in enumerate(cases[::2]):
        assert t0 == 0
        fast.load(k, w, h2c, t0, th, irq, sch)
    fast.run_until_done()
    for k, (name, _, want) in enumerate(progs):
        regs = fast.result(k)["regs"]
        assert {r: regs[r - 1] for r, _ in want} == dict(want), name


# --------------------------------------------------------------------------
# each check catches the fault it is there for
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def mutant(tmp_path_factory):
    d = tmp_path_factory.mktemp("fastiss-mutants")
    return lambda k: F._open(F._build((f"-DFI_MUTANT={k}",), dirs=[d]))


@need
def test_checks_catch_planted_faults(mutant):
    """1 ADD computes SUB, 2 the Manchester violation test is inverted (rare in
    programs), 5 the post window is a cycle short: the lockstep catches them; 3 WAITT is
    left out of the coverage counters: only the comparison with VecISS sees it; 4 the
    readout's LATE bits are swapped: the result / readout check sees it. The load-time
    self-test catches every one."""
    gen2 = [F.gen_case(s, 60, 2, 1) for s in range(1, 25)]
    for k in (1, 2, 5):
        lib = mutant(k)
        assert F.lockstep(gen2 + [F.gen_case(7, 30, 2, 1)], 2, 16384, lib=lib)["bad"] > 0, k
    lib = mutant(3)
    assert F.lockstep(gen2, 2, 16384, lib=lib)["bad"] == 0
    d = F.harness_compare(range(1, 200), lib=lib)
    assert d["diff"] == 0 and not d["cov_equal"]
    lib = mutant(4)
    r = F.lockstep(gen2, 2, 16384, lib=lib)
    assert r["bad"] > 0 and any("result: status" in x for x in r["diffs"])
    for k in (1, 2, 3, 4, 5):
        with pytest.raises(F._Unavailable, match="self-test"):
            F._self_test(mutant(k))


# --------------------------------------------------------------------------
# the harness: against VecISS
# --------------------------------------------------------------------------

@need
@pytest.mark.parametrize("threads,time0", [(2, 0), (1, 0), (2, 1), (1, 1)])
def test_harness_equals_vecss(threads, time0):
    """The worker's loop on both engines: per seed the status, cycles and readout
    vector, and the coverage counters (retired per thread, blocked); at the sweeps' start
    TIME (SWEEP_TIME0, slot phase 0) and at the other slot phase."""
    n = (1200 if threads == 2 else 600) // (1 if time0 == F.SWEEP_TIME0 else 2)
    r = F.harness_compare(range(1, n + 1), threads, time0=time0, fast_lanes=256, vec_lanes=512)
    assert r["diff"] == 0, r["diffs"]
    assert r["cov_equal"] and r["cov_retired"].sum() > 0 and r["cov_blocked"].sum() > 0


def test_sweep_time0_is_the_sweeps_start_phase():
    """SWEEP_TIME0, the equivalence checks' default time0, is the TIME the sweeps start
    their lanes at (run.calibrate_start on the generic netlist); the load-time comparison
    with VecISS runs that slot phase and the other one."""
    from lanes import netlist, run
    from lanes.tests.buildenv import REASON, can_load
    if not can_load("generic"):
        pytest.skip(REASON)
    assert run.calibrate_start(netlist.load_program("generic"))[0] == F.SWEEP_TIME0
    assert {t0 & 1 for *_, t0 in F._SELF_VEC} == {0, 1} and F.SWEEP_TIME0 in {t0 for *_, t0 in F._SELF_VEC}


def _side_by_side(progs, post, max_cycles, time0=1, step=1, lanes=None):
    """progs [(words, h2c, threads, irq, sched)] in FastISS and VecISS, stepped together;
    lane states compared after every step -> (fast, vec)."""
    n = lanes or len(progs)
    fast, vec = F.FastISS(n, post, max_cycles), V.VecISS(n, post_cycles=post, max_cycles=max_cycles)
    for k, (w, h2c, th, irq, sch) in enumerate(progs):
        fast.load(k, w, h2c, time0, th, irq, sch)
        vec.load(k, w, h2c, time0, th, irq, sch)
    while ((vec.state == V.RUN) | (vec.state == V.POST)).any():
        fast.step(step)
        vec.step(step)
        assert np.array_equal(fast.state, vec.state)
        assert np.array_equal(fast.cycles, vec.cycles)
    for name in ("run_cycles", "post_count", "threads_used", "time0"):
        assert np.array_equal(getattr(fast, name), getattr(vec, name)[:n]), name
    return fast, vec


def _same_results(fast, vec, progs):
    done = np.flatnonzero(vec.state == V.DONE)
    th = [progs[k][2] for k in done]
    assert np.array_equal(fast.readout_vectors(done, th), vec.readout_vectors(done, th))
    for k in done[:12]:
        assert fast.result(int(k)) == vec.result(int(k))
    for k in range(len(progs))[:12]:
        assert fast.snapshot(k) == vec.snapshot(k)
    assert np.array_equal(fast.cov_retired, vec.cov_retired) and np.array_equal(fast.cov_blocked, vec.cov_blocked)


def _progs(seeds, length=40):
    out = []
    for s in seeds:
        w, h2c, _, th, irq, sch = F.gen_case(s, length, 2 - s % 3 % 2, 1)
        out.append((w, h2c, th, irq, sch))
    return out


@need
@pytest.mark.parametrize("post", [0, 1, 5])
def test_post_window_and_timeout(post):
    """The lane state machine a step at a time: RUN -> POST (post cycles) -> DONE, or
    straight to DONE without a window, TIMEOUT at max_cycles (HALT wins over it)."""
    progs = _progs(range(1, 41))
    fast, vec = _side_by_side(progs, post, 16384)
    assert (vec.state == V.DONE).all()
    _same_results(fast, vec, progs)
    fast, vec = _side_by_side(progs, post, 300)
    assert (vec.state == V.TIMEOUT).any() and (vec.state == V.DONE).any()
    assert (fast.cycles[vec.state == V.TIMEOUT] == 300).all()
    _same_results(fast, vec, progs)


@need
def test_schedules_horizon_and_formats():
    """The horizon filter (events past (time0 & M32) + max_cycles are dropped, also from
    unsorted schedules), and a schedule given packed, as another integer array, or as
    (t, pin, level) triples (negative times, pins beyond 23) runs the same as on VecISS."""
    import random
    r = random.Random(5)
    base = _progs(range(50, 66), 30)
    progs = []
    for w, h2c, th, irq, sch in base:
        progs.append((w, h2c, th, irq, sch))                                  # packed uint32
        progs.append((w, h2c, th, irq, sch.astype(np.int64)))                 # another dtype
        ev = F._as_list(sch)
        progs.append((w, h2c, th, irq, ev))                                   # triples
        ev2 = list(ev)
        r.shuffle(ev2)                                                        # unsorted
        ev2 += [(-3, 16, 1), (2, 0, 0), (5, 27, 1), (400, 21, 1), (100_000, 19, 0)]
        progs.append((w, h2c, th, irq, ev2))
    for mc in (16384, 350):
        fast, vec = _side_by_side(progs, 2, mc, step=3)
        _same_results(fast, vec, progs)
    a = F.FastISS(6, 2, 16384)
    w, h2c, th, irq, sch = base[0]
    odd = np.frombuffer(b"\0" + sch.tobytes(), np.uint32, count=sch.size, offset=1)    # a misaligned view
    wodd = np.frombuffer(b"\0" + w.tobytes(), np.uint32, count=w.size, offset=1)
    assert not odd.flags.aligned and not wodd.flags.aligned
    for k, s in enumerate((sch, sch.astype(np.int64), F._as_list(sch), [tuple(x) for x in F._as_list(sch)], odd,
                           sch[::-1][::-1].copy())):
        a.load(k, wodd if k == 4 else w, h2c, 1, th, irq, s)
    a.run_until_done()
    v = a.readout_vectors(range(6), [th] * 6)
    assert (v == v[0]).all() and len(set(a.cycles.tolist())) == 1


@need
def test_schedule_copied_at_load():
    """load() copies a packed schedule, as VecISS copies it into its row store: changing
    the caller's array after the load changes neither engine's run."""
    w = [F._enc(0x3B, 1), F._enc(0x3C, rs=1, imm=20), F._enc(0x34, 2), F._enc(0x2E)]   # RDTIME, WAITT, INP, HALT
    sch = np.array([5 << 4 | 0 << 1 | 1], np.uint32)                                    # pin 19 high at TIME 5
    fast, vec = F.FastISS(2, 2, 200), V.VecISS(2, post_cycles=2, max_cycles=200)
    for iss in (fast, vec):
        iss.load(0, w, [], 1, 1, 0, sch)
    sch[0] = 5 << 4 | 1 << 1 | 1                                                        # now pin 20
    for iss in (fast, vec):
        iss.load(1, w, [], 1, 1, 0, np.array([5 << 4 | 0 << 1 | 1], np.uint32))
        iss.run_until_done()
    a, b = fast.readout_vectors([0, 1], 1), vec.readout_vectors([0, 1], 1)
    assert np.array_equal(a, b) and np.array_equal(a[0], a[1])
    assert (a[0][1] >> 19) & 1 == 1 and (a[0][1] >> 20) & 1 == 0                       # INP r2 saw pin 19


@need
def test_interrupted_load_leaves_no_stale_schedule():
    """A KeyboardInterrupt raised as fi_load returns (Ctrl-C during load()) leaves a lane
    that step() refuses ("bad schedule") until it is loaded again, never one that reads
    its new events through the previous, shorter schedule's address."""
    w, h2c, th, irq, sch = _progs([90])[0]
    fast = F.FastISS(1, 2, 16384)
    fast.load(0, w, h2c, 1, th, irq, sch[:2].copy())
    real = fast._lib

    class Interrupted:
        def __getattr__(self, name):
            return getattr(real, name)

        def fi_load(self, *args):
            real.fi_load(*args)
            raise KeyboardInterrupt

    fast._lib = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        fast.load(0, w, h2c, 1, th, irq, sch)
    fast._lib = real
    assert fast.state[0] == V.RUN and sch.size > 2
    with pytest.raises(RuntimeError, match="bad schedule"):
        fast.step(3000)
    assert fast.cycles[0] == 0
    ref = F.FastISS(1, 2, 16384)
    for iss in (fast, ref):
        iss.load(0, w, h2c, 1, th, irq, sch)
        iss.run_until_done()
    assert fast.flat(0) == ref.flat(0) and fast.cycles[0] == ref.cycles[0]


@need
def test_refused_step_steps_nothing_and_failed_load_is_idle():
    """A step() refused because of one lane (here lane 1, interrupted as fi_load returns: RUN
    with no schedule address) advances no lane, not even the lanes before it; and a load that
    fails on its arguments leaves the lane IDLE instead of running its old program."""
    progs = _progs([90, 91])
    fast = F.FastISS(2, 2, 16384)
    for lane, (w, h2c, th, irq, sch) in enumerate(progs):
        fast.load(lane, w, h2c, 1, th, irq, sch)
    fast.step(16)
    before = fast.cycles.copy()
    real = fast._lib

    class Interrupted:
        def __getattr__(self, name):
            return getattr(real, name)

        def fi_load(self, *args):
            real.fi_load(*args)
            raise KeyboardInterrupt

    fast._lib = Interrupted()
    w, h2c, th, irq, sch = progs[1]
    with pytest.raises(KeyboardInterrupt):
        fast.load(1, w, h2c, 1, th, irq, sch)
    fast._lib = real
    with pytest.raises(RuntimeError, match="bad schedule"):
        fast.step(16)
    assert fast.cycles[0] == before[0] and fast.state[0] == V.RUN      # lane 0 was not stepped either
    w, h2c, th, irq, sch = progs[0]
    with pytest.raises(AssertionError):
        fast.load(0, w, [1, 2, 3, 4, 5], 1, th, irq, sch)               # more H2C words than the FIFO holds
    assert fast.state[0] == V.IDLE


@need
def test_step_takes_any_n_as_vecss():
    """step(n) with n past int64 (which ctypes would wrap silently) runs every lane to its
    end, as VecISS.step(n) does; n <= 0 steps nothing."""
    loop = [F._enc(0x26)]                                   # never halts: TIMEOUT at max_cycles
    for n in (1 << 63, (1 << 64) - 1, (1 << 64) + 5, 10 ** 30):
        fast = F.FastISS(1, 2, 500)
        fast.load(0, loop, [], 1, 1, 0, None)
        fast.step(0)
        fast.step(-(1 << 70))
        assert fast.cycles[0] == 0
        fast.step(n)
        assert fast.state[0] == V.TIMEOUT and fast.cycles[0] == 500, n
    vec = V.VecISS(1, post_cycles=2, max_cycles=500)
    vec.load(0, loop, [], 1, 1, 0, None)
    vec.step((1 << 64) + 5)
    assert vec.state[0] == V.TIMEOUT and vec.cycles[0] == 500


@need
def test_lockstep_unsorted_schedule_past_horizon():
    """An unsorted schedule whose first event lies past the horizon: the harness (VecISS,
    fastiss) drops that event and applies the later ones; the lockstep's scalar side runs
    on the events the harness keeps (harness_events), so the two agree. For a sorted
    schedule the reference driver applies exactly those events."""
    w, h2c, t0, th, irq, sch = F.gen_case(11, 30, 1, 1)
    ev = [(100_000, 19, 1), (5, 20, 1), (9, 21, 1)] + F._as_list(sch)[:50]
    assert F.harness_events(ev, t0, 500) == ev[1:]
    assert F.harness_events(sch, t0, 10 ** 9) == F._as_list(sch) and F.harness_events(None, 0, 1) is None
    r = F.lockstep([(w, h2c, t0, th, irq, ev)], 2, 500)
    _ok(r)
    fast, vec = F.FastISS(1, 2, 500), V.VecISS(1, post_cycles=2, max_cycles=500)
    for iss in (fast, vec):
        iss.load(0, w, h2c, t0, th, irq, ev)
        iss.run_until_done()
    assert fast.snapshot(0) == vec.snapshot(0)
    from cosim.common import iss_machine
    from lanes.iss_lockstep import ScalarLane
    m = iss_machine([int(x) for x in w], list(h2c), t0, th, irq)
    sl = ScalarLane(m, ev, 2, 500)                   # the reference driver on the list as given ...
    while sl.state not in (V.DONE, V.TIMEOUT):
        sl.tick()
    assert V.machine_snapshot(m) != fast.snapshot(0)     # ... stops at the dropped event: a real difference


@need
def test_step_size_lane_count_and_neighbours():
    """A lane's result does not depend on the step size, the number of lanes or its
    neighbours (lanes stepped one after another in C, cycle by cycle in VecISS)."""
    progs = [p[1:] for p in F.build_progs(range(400, 520))]
    ref = None
    for lanes, step in ((8, 1), (64, 16), (1000, 1000), (37, 7)):
        res, _ = F.drive(F.FastISS(lanes, 2, F.HORIZON), [(k,) + p for k, p in enumerate(progs)], 2, 1, step)
        if ref is None:
            ref = res
        assert res == ref, (lanes, step)


@need
def test_reload_and_idle_lanes():
    """load() resets every field: a lane reloaded mid-run, or after a finished program,
    equals a fresh lane cycle for cycle; IDLE lanes are never stepped."""
    progs = _progs(range(70, 76))
    a, b = F.FastISS(3, 2, 16384), F.FastISS(3, 2, 16384)
    w, h2c, th, irq, sch = progs[0]
    a.load(0, *progs[1][:2], 1, progs[1][2], progs[1][3], progs[1][4])
    a.step(137)
    a.load(1, *progs[2][:2], 1, progs[2][2], progs[2][3], progs[2][4])
    a.run_until_done()
    for lane in (0, 1):
        a.load(lane, w, h2c, 1, th, irq, sch)
    b.load(0, w, h2c, 1, th, irq, sch)
    b.load(1, w, h2c, 1, th, irq, sch)
    idle = a.flat(2), a.memory(2).copy()
    for _ in range(3000):
        a.step(1)
        b.step(1)
        assert a.flat(0) == b.flat(0) == a.flat(1) and np.array_equal(a.memory(0), b.memory(0))
        if a.state[0] == V.DONE:
            break
    assert a.state[0] == V.DONE and (a.flat(2), a.memory(2).tolist()) == (idle[0], idle[1].tolist())
    a.state[0] = V.IDLE                   # the worker's write: the lane is not stepped again
    before = a.flat(0)
    a.step(50)
    assert a.flat(0) == before and a.cycles[0] == b.cycles[0]


@need
def test_load_arguments_as_vecss():
    """load() takes what VecISS.load takes: an image longer than 1024 words wraps (the
    last write wins), words and H2C words are masked to 32 bits, the IRQ mask to 10
    bits, more than 4 H2C words is VecISS's AssertionError; the thread count mismatch of
    readout_vectors is VecISS's ValueError."""
    rng = np.random.default_rng(3)
    w = [int(x) for x in rng.integers(0, 1 << 32, 1500)] + [-1, (1 << 40) + 5]
    fast, vec = F.FastISS(2, 2, 400), V.VecISS(2, post_cycles=2, max_cycles=400)
    for iss in (fast, vec):
        iss.load(1, w, [-1, 1 << 33], 5, 2, -1, None)
    assert fast.snapshot(1) == vec.snapshot(1)
    with pytest.raises(AssertionError, match="H2C pre-load"):
        fast.load(0, [0], [1, 2, 3, 4, 5], 1, 1, 0)
    with pytest.raises(IndexError):
        fast.load(2, [0], [], 1, 1, 0)
    fast.run_until_done()
    vec.run_until_done()
    with pytest.raises(ValueError, match="threads do not match"):
        fast.readout_vectors([1], [1])
    assert np.array_equal(fast.readout_vectors([1], 2), vec.readout_vectors([1], 2))


@need
def test_c_side_checks():
    """The C side refuses a bad buffer, lane or schedule instead of reading past it."""
    fast = F.FastISS(2, 2, 400)
    w, h2c, th, irq, sch = _progs([80])[0]
    fast.load(0, w, h2c, 1, th, irq, sch)
    fast._sched_addr[0] = 0                     # a lost schedule address
    with pytest.raises(RuntimeError, match="bad schedule"):
        fast.step(1)
    fast._sched_addr[0] = sch.ctypes.data
    fast.step(1)
    lib = fast._lib
    assert lib.fi_load(fast._p, fast._size, 2, None, 0, None, 0, 0, 1, 0, 0, 0) == -3
    assert lib.fi_load(fast._p, fast._size, 0, None, 0, None, 5, 0, 1, 0, 0, 0) == -1
    assert lib.fi_step(fast._p, fast._size - 1, fast._sched_addr.ctypes.data, 2, 1) == -2
    out = np.zeros(10, np.int64)
    assert lib.fi_flat(fast._p, fast._size, 0, out.ctypes.data, 10) == -5
    bad = np.zeros(fast._size, np.uint8)
    assert lib.fi_step(bad.ctypes.data, fast._size, fast._sched_addr.ctypes.data, 2, 1) == -2


@need
def test_header_checked_by_every_entry_point():
    """Every field of the buffer's header but the coverage counters is checked by every
    entry point: a corrupt one (post_cycles and max_cycles too) is FI_EBUF, never a
    changed run. Nothing else in the buffer outside the lanes steers execution (the decode
    table is the library's, not a header field): bytes between the counters and the
    state changed at will change nothing."""
    w, h2c, th, irq, sch = _progs([80])[0]
    fast, ref = F.FastISS(2, 2, 400), F.FastISS(2, 2, 400)
    lib = fast._lib
    hdr = fast._state_mem[:80].view(np.int64)
    assert fast._lay["hdr.cov_retired"] == 80
    lanes = np.zeros(1, np.int64)
    vec = np.zeros((1, F.R.VLEN), np.uint32)
    flat = np.zeros(F._NFLAT, np.int64)

    def calls():
        return (lib.fi_step(fast._p, fast._size, fast._sched_addr.ctypes.data, 2, 0),
                lib.fi_load(fast._p, fast._size, 1, None, 0, None, 0, 0, 1, 0, 0, 0),
                lib.fi_readout(fast._p, fast._size, lanes.ctypes.data, 1, vec.ctypes.data),
                lib.fi_flat(fast._p, fast._size, 0, flat.ctypes.data, F._NFLAT))
    # magic, abi, L, post_cycles, max_cycles, size, off_state, off_cycles, off_lanes, lane_size
    corrupt = {0: [0], 1: [2], 2: [0, 3], 3: [-1, (1 << 31) + 1], 4: [-1, (1 << 40) + 1], 5: [fast._size + 64],
               6: [0], 7: [8], 8: [8], 9: [8]}
    for i, values in corrupt.items():
        keep = int(hdr[i])
        for v in values:
            hdr[i] = v
            assert calls() == (-2, -2, -2, -2), (i, v)
        hdr[i] = keep
    assert calls() == (0, 0, 0, F._NFLAT)
    end = fast._lay["hdr.cov_blocked"] + 8 * F.NMN               # where the header used to keep a decode table
    assert end <= fast._lay["off_state"]
    fast._state_mem[end:fast._lay["off_state"]] = 0xFF
    for iss in (fast, ref):
        iss.load(0, w, h2c, 1, th, irq, sch)
        iss.state[1] = V.IDLE
        iss.run_until_done()
    assert fast.flat(0) == ref.flat(0) and fast.cycles[0] == ref.cycles[0]
    assert np.array_equal(fast.cov_retired, ref.cov_retired) and np.array_equal(fast.cov_blocked, ref.cov_blocked)


@need
def test_queue_count_checked_before_stepping():
    """fi_step checks the lane fields that index memory before it steps a lane: a timed-output
    queue count outside 0..2 (only a raw write into the buffer makes one) is FI_EBUF."""
    w, h2c, th, irq, sch = _progs([82])[0]
    fast = F.FastISS(1, 2, 400)
    fast.load(0, w, h2c, 1, th, irq, sch)
    toq_n = fast._lay["off_lanes"] + fast._lay["lane.th"] + 8 * (len(F._TH_NAMES) + 8)   # after scalars, regs
    for t in (0, 1):
        at = toq_n + t * fast._lay["th_size"]
        cell = fast._state_mem[at:at + 8].view(np.int64)
        keep = int(cell[0])
        for v in (-3, 3):
            cell[0] = v
            assert dict(zip(F._FLAT, fast.flat(0)))[(1 + t, "toq#n")] == v
            with pytest.raises(RuntimeError, match="bad state buffer"):
                fast.step(1)
        cell[0] = keep
    assert fast.cycles[0] == 0
    fast.step(1)
    assert fast.cycles[0] == 1


@need
def test_counters_wrap_as_vecss():
    """The counters the wrapper exposes writable (cycles, coverage) wrap at 2**63 as
    VecISS's int64 arrays do (no signed overflow in C)."""
    w, h2c, th, irq, sch = _progs([81])[0]
    fast, vec = F.FastISS(1, 2, 16384), V.VecISS(1, post_cycles=2, max_cycles=16384)
    big = np.iinfo(np.int64).max
    for iss in (fast, vec):
        iss.load(0, w, h2c, 1, th, irq, sch)
        iss.cycles[0] = big
        iss.cov_retired[:] = big
        iss.cov_blocked[:] = big
        iss.step(40)
    assert fast.cycles[0] == vec.cycles[0] == np.iinfo(np.int64).min + 39
    assert np.array_equal(fast.cov_retired, vec.cov_retired) and np.array_equal(fast.cov_blocked, vec.cov_blocked)
    assert (fast.cov_retired < 0).any()


@need
def test_misaligned_pointers_refused():
    """Every entry point refuses a pointer misaligned for its type (FI_EARG; for
    fi_mnemonic NULL) instead of dereferencing it, as fi_step refuses a misaligned schedule."""
    fast = F.FastISS(2, 2, 400)
    lib = fast._lib
    raw = np.zeros(1 << 16, np.uint8)
    a = raw.ctypes.data + (-raw.ctypes.data) % 64               # 64-aligned scratch memory
    p, n = fast._p, fast._size
    assert lib.fi_load(p, n, 0, a + 1, 4, None, 0, 0, 1, 0, 0, 0) == -1           # words
    assert lib.fi_load(p, n, 0, a, 4, a + 4096 + 2, 2, 0, 1, 0, 0, 0) == -1       # h2c
    assert lib.fi_load(p, n, 0, a, 4, a + 4096 + 4, 2, 0, 1, 0, 0, 0) == 0
    assert lib.fi_readout(p, n, a + 4, 1, a + 8192) == -1                          # lanes (int64)
    assert lib.fi_readout(p, n, a, 1, a + 8192 + 2) == -1                          # out (uint32)
    assert lib.fi_readout(p, n, a, 1, a + 8192) == 0
    assert lib.fi_flat(p, n, 0, a + 8192 + 4, F._NFLAT) == -1
    assert lib.fi_flat(p, n, 0, a + 8192, F._NFLAT) == F._NFLAT
    assert lib.fi_step(p, n, fast._sched_addr.ctypes.data + 4, 2, 1) == -1
    assert lib.fi_layout(2, a + 4, 64) == -1 and lib.fi_layout(2, a, 64) == len(F._LAYOUT_NAMES)
    assert lib.fi_flat_names(a + 2, None, 0) == -1 and lib.fi_flat_names(None, a + 4, 0) == -1
    assert lib.fi_flat_names(None, None, 0) == F._NFLAT
    assert lib.fi_mnemonic(0, a + 2, None, None) is None and lib.fi_mnemonic(0, a, None, None) == b"NOP"


def test_keep_events_is_vecss():
    with pytest.raises(F.Unsupported):
        F.FastISS(4, 2, 100, keep_events=True)
    assert isinstance(F.make_iss(4, 2, 100, keep_events=True), V.VecISS)
    assert F.engine_name(F.make_iss(4, 2, 100)) == ("fastiss" if F.available() else "VecISS")


# --------------------------------------------------------------------------
# through the real supply workers
# --------------------------------------------------------------------------

def _supply(seeds, threads):
    cfg = {"iss_lanes": 64, "horizon": 16384, "len": 60, "h2c": 3, "threads": threads, "half": 1, "time0": 1}
    sup = pipeline.Supply(seeds, cfg, 2, chunk=16)
    out, retired, blocked, engines = {}, 0, 0, collections.Counter()
    while True:
        items = sup.get(block=True)
        if items is None:
            break
        for p in items:
            if p.iss_status == "cov":
                retired = retired + p.cov["retired"]
                blocked = blocked + p.cov["blocked"]
                engines[p.cov["timing"]["iss"]] += 1
            else:
                out[p.seed] = p
    sup.close()
    return out, retired, blocked, engines


@need
def test_supply_packets_with_and_without_fastiss(monkeypatch):
    seeds = list(range(900, 1060))
    a, ra, ba, ea = _supply(seeds, 2)
    monkeypatch.setenv("LANES_FASTISS", "0")          # the spawned workers inherit it
    b, rb, bb, eb = _supply(seeds, 2)
    assert ea == {"fastiss": 2} and eb == {"VecISS": 2}
    assert sorted(a) == sorted(b) == seeds
    for s in seeds:
        assert a[s].iss_status == b[s].iss_status == "done"
        assert np.array_equal(a[s].iss, b[s].iss) and a[s].iss_cycles == b[s].iss_cycles, s
    assert np.array_equal(ra, rb) and np.array_equal(ba, bb) and ra.sum() > 0 and ba.sum() > 0


# --------------------------------------------------------------------------
# unavailable: disabled, no compiler, failed build, failed self-test, changed reference
# --------------------------------------------------------------------------

def _run_py(code, **env):
    e = {**os.environ, **env}
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=e, capture_output=True, text=True, timeout=300)


_FALLBACK = """
from lanes import fastiss, iss_vec
assert not fastiss.available()
print("REASON", fastiss.reason())
try:
    fastiss.FastISS(4)
    raise SystemExit("no Unsupported")
except fastiss.Unsupported:
    pass
iss = fastiss.make_iss(4, 2, 100)
assert isinstance(iss, iss_vec.VecISS) and fastiss.engine_name(iss) == "VecISS"
fastiss.available(); fastiss.reason()
print("OK")
"""


def test_disabled_by_environment():
    p = _run_py(_FALLBACK, LANES_FASTISS="0")
    assert p.returncode == 0, p.stderr
    assert "REASON disabled by LANES_FASTISS=0" in p.stdout and "OK" in p.stdout
    assert "unavailable" not in p.stderr                   # an explicit choice is not reported


def test_no_compiler_falls_back(tmp_path):
    p = _run_py(_FALLBACK, LANES_FASTISS_CC=str(tmp_path / "no-such-cc"))
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout and "not usable" in p.stdout
    assert p.stderr.count("lanes.fastiss: unavailable") == 1          # said once


def test_failed_build_falls_back(tmp_path):
    cc = tmp_path / "fakecc"
    cc.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "fakecc 1.0 $$"; exit 0; fi\n'
                  'echo "fakecc: error: cannot compile" >&2\nexit 1\n')
    cc.chmod(0o755)
    p = _run_py(_FALLBACK, LANES_FASTISS_CC=str(cc), XDG_CACHE_HOME=str(tmp_path / "cache"))
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout and "build failed" in p.stdout and "cannot compile" in p.stdout
    assert p.stderr.count("lanes.fastiss: unavailable") == 1


@need
def test_failed_self_test_falls_back(monkeypatch, capsys, tmp_path):
    """A build that fails the self-test (here: ADD computes SUB) is not used: the workers
    run VecISS."""
    d = tmp_path / "m"
    path = F._build(("-DFI_MUTANT=1",), dirs=[d])
    try:
        monkeypatch.setattr(F, "_build", lambda *a, **k: path)
        F._reset()
        assert not F.available()
        assert "self-test" in F.reason() and "lockstep against iss.py" in F.reason()
        assert capsys.readouterr().err.count("lanes.fastiss: unavailable") == 1
        assert isinstance(F.make_iss(8, 2, 100), V.VecISS)
        with pytest.raises(F.Unsupported):
            F.FastISS(8)
    finally:
        monkeypatch.undo()
        F._reset()
    assert F.available()


@need
def test_failed_load_falls_back(monkeypatch, capsys, tmp_path):
    """A cached file that does not load (truncated, not a library) makes fastiss unavailable."""
    bad = tmp_path / "fastiss-0123.so"
    bad.write_bytes(b"not a library")
    try:
        monkeypatch.setattr(F, "_build", lambda *a, **k: bad)
        F._reset()
        assert not F.available() and "cannot load" in F.reason()
        assert capsys.readouterr().err.count("lanes.fastiss: unavailable") == 1
        assert isinstance(F.make_iss(8, 2, 100), V.VecISS)
    finally:
        monkeypatch.undo()
        F._reset()
    assert F.available()


def _module_names_read(path, names):
    """Module-level names of the file that the top-level definitions `names` (Class.member
    for a class's) read, directly or through other module-level definitions, and are not
    among `names` themselves (a name that shares an assignment with one of them counts as
    hashed)."""
    import ast
    tree = ast.parse(Path(path).read_text())
    top = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            top[node.name] = node
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                for x in ast.walk(t):
                    if isinstance(x, ast.Name):
                        top[x.id] = node

    def node_of(n):
        if "." not in n:
            return top.get(n)
        cls, member = n.split(".", 1)
        for sub in top[cls].body:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == member:
                return sub
            if isinstance(sub, ast.Assign) and any(isinstance(x, ast.Name) and x.id == member
                                                   for t in sub.targets for x in ast.walk(t)):
                return sub
        return None

    hashed = {id(node_of(n)) for n in names}
    classes = {n.split(".", 1)[0] for n in names if "." in n}      # a class whose members are listed
    todo, seen, missing = list(names), set(names), {}
    while todo:
        n = todo.pop()
        node = node_of(n)
        assert node is not None, f"{n} is not defined in {path}"
        for x in ast.walk(node):
            if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and x.id in top and x.id not in seen \
                    and id(top[x.id]) not in hashed and x.id not in classes:
                seen.add(x.id)
                missing.setdefault(x.id, n)
                todo.append(x.id)
    return missing


def test_reference_hashes_what_the_hashed_code_reads():
    """A REFERENCE key that hashes some definitions of a file hashes every module-level
    name they read too (VecISS's BIG_T, M32, PAD_PINS, decode table, snapshot field
    lists; cosim.common's MAX_CYCLES), so editing one of those changes the fingerprint."""
    import importlib
    from lanes import cbuild
    for key, (module, names) in F._REFERENCE_SOURCES.items():
        if names is not None:
            path = importlib.import_module(module).__file__
            assert _module_names_read(path, names) == {}, key
    text = (ROOT / "lanes" / "iss_vec.py").read_bytes()
    for old, new in ((b"BIG_T = np.int64(1) << np.int64(62)", b"BIG_T = np.int64(1) << np.int64(20)"),
                     (b"PAD_PINS = tuple(range(0, 8)) + (9,)", b"PAD_PINS = tuple(range(0, 8)) + (8,)")):
        assert text.count(old) == 1
        assert (cbuild.top_level_source(text.replace(old, new), F._VEC_HARNESS)
                != cbuild.top_level_source(text, F._VEC_HARNESS)), old


def test_reference_fingerprint_is_current():
    """fastiss.REFERENCE is this checkout's reference. A change to iss.py, isa.py, VecISS's
    harness, readout.py, events.py or cosim's start / read-out of a run fails here (and
    makes fastiss unavailable) until fastiss.c is brought up to date, --lockstep and
    --harness pass and --fingerprint is recorded (README)."""
    assert F.reference_fingerprint() == F.REFERENCE


@need
def test_changed_reference_disables_fastiss(tmp_path, monkeypatch, capsys):
    """An edit to iss.py the self-test would not see (a comment) makes fastiss
    unavailable; --lockstep still checks the port against the reference as it is and
    says the record differs; --fingerprint shows the change."""
    text = (ROOT / "tools" / "tempo" / "iss.py").read_text()
    (tmp_path / "iss.py").write_text(text + "\n# edited\n")
    monkeypatch.setattr(sys.modules["tools.tempo.iss"], "__file__", str(tmp_path / "iss.py"))
    monkeypatch.setattr(F, "_ignore_reference", False)
    try:
        F._reset()
        assert not F.available()
        assert "reference changed" in F.reason() and "tools/tempo/iss.py" in F.reason()
        assert capsys.readouterr().err.count("lanes.fastiss: unavailable") == 1
        assert isinstance(F.make_iss(4, 2, 100), V.VecISS)
        assert F.main(["--lockstep", "1-3", "--processes", "1"]) == 0
        out = capsys.readouterr().out
        assert "0 divergent" in out and "differs from fastiss.REFERENCE (tools/tempo/iss.py)" in out
        assert F.main(["--fingerprint"]) == 1
        assert "# changed: recorded" in capsys.readouterr().out
    finally:
        monkeypatch.undo()
        F._ignore_reference = False
        F._reset()
    assert F.available()


def test_worker_bench_verdict():
    """--worker-bench compares only when each run used the engine asked for: a worker that
    fell back to VecISS (fastiss unavailable in it) is said so, not reported as a
    difference or as identical."""
    tm = {}
    r = {"VecISS": ("VecISS", tm, "p", "c", 5), "fastiss": ("fastiss", tm, "p", "c", 5)}
    assert F.bench_verdict(r) == (True, "packets and coverage identical between the two engines")
    r["fastiss"] = ("fastiss", tm, "q", "c", 5)
    ok, line = F.bench_verdict(r)
    assert not ok and "DIFFER" in line
    r["fastiss"] = ("VecISS", tm, "p", "c", 5)
    ok, line = F.bench_verdict(r)
    assert not ok and "asked for fastiss ran VecISS" in line and "nothing compared" in line


def test_bench_child_checks_the_reference_as_the_cli_does(monkeypatch):
    """The worker --worker-bench spawns checks fastiss against the reference as it is now,
    as the CLI's own process does (a changed but unrecorded reference does not turn
    fastiss off in it)."""
    seen = {}
    monkeypatch.setattr(pipeline, "worker", lambda cfg, t, o: seen.update(
        env=os.environ["LANES_FASTISS"], ignore=F._ignore_reference))
    monkeypatch.setenv("LANES_FASTISS", "0")
    monkeypatch.setattr(F, "_ignore_reference", False)
    F._bench_child(True, {}, None, None)
    assert seen == {"env": "1", "ignore": True}


def test_cli_small():
    p = subprocess.run([sys.executable, "-m", "lanes.fastiss", "--lockstep", "1-12", "--harness", "1-400",
                        "--processes", "1"], cwd=ROOT, capture_output=True, text=True, timeout=300)
    if not F.available():
        assert p.returncode != 0
        return
    assert p.returncode == 0, p.stdout + p.stderr
    assert "12 programs" in p.stdout and "0 divergent" in p.stdout
    assert "400 seeds, 0 differ" in p.stdout and "0 tasks with coverage differences" in p.stdout
