"""The mismatch classifier names the known causes (VERIFICATION.md section 8).
5 matches outright, and so do 4656 and 10285 (findings 15 and 16) now that
iss.py has the fixes of findings 15-18; 1941 and 3846 used to be the A1
artefact (a timed output still queued at HALT) and now match too, since the
2026-09-25 fix (gen.py/fastgen.c drain a called subroutine's queued timed
output before HALT) -- A1 is retired from lanes/whatif.py's VARIANTS, so a
mismatch of that shape would now come out "new"."""

import pytest

from lanes.tests.buildenv import REASON, can_load

from lanes import whatif
from lanes.jobs import make_job
from lanes.netlist import load_program
from tools.tempo.iss import Machine
from tools.tempo.tests import cosim_findings as CF

pytestmark = pytest.mark.skipif(not can_load("generic"), reason=REASON)


@pytest.mark.parametrize("seed,cause", [(1941, "base"), (3846, "base"), (4656, "base"), (5, "base")])
def test_classify(seed, cause):
    prog = load_program("generic")
    got, diffs = whatif.classify(prog, make_job((seed, 60, 3, 2, None)))
    assert got == cause, diffs


# the directed reproducers of findings 15-22 and 24-26 (tools/tempo/tests/cosim_findings.py)
F15_SRC, F16_SRC, F17_WATCH, F17_INP, F18_SRC = CF.F15_SRC, CF.F16_SRC, CF.F17_WATCH_SRC, CF.F17_INP_SRC, CF.F18_SRC


@pytest.mark.parametrize("name,src,checks", [pytest.param(*c, id=c[0]) for c in CF.REPRODUCERS + CF.CONTROLS])
def test_directed_reproducers(name, src, checks):
    """VERIFICATION.md 15-22 and 24-26: the netlist gives the value recorded for the RTL, and
    iss.py, which has the fixes, matches it on every key at the co-simulation's
    window and at the netlist's (the controls: the same programs where the two
    always agreed)."""
    from lanes import compare as cmp
    from lanes import sim_cpu
    from cosim.common import iss_run
    from tools.tempo import asm
    prog = load_program("generic")
    w = asm.assemble(src)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, w, [], 1, 0, [])
    nl.run_until_done()
    got = nl.result(0)
    assert {r: got["regs"][r - 1] for r, _ in checks} == dict(checks)
    for exp in (cmp.from_iss_state(iss_run(w, [], 0, 1, [], 0)),
                whatif.iss_run_with(Machine, w, [], 0, 1, [], 0, 64)):
        assert cmp.compare(exp, got) == []


def _one_lane(prog, job, sch):
    from lanes import sim_cpu
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    st = int(nl.state[0])
    return st, (nl.result(0) if st == sim_cpu.DONE else None)


def test_classify_many_matches_classify():
    """Batched classification gives classify's verdict and diffs, seed by seed."""
    prog = load_program("generic")
    jobs = [make_job((s, 60, 3, 2, None)) for s in (1941, 3846, 7359, 4656, 10285, 5)]
    assert whatif.classify_many(prog, jobs) == [whatif.classify(prog, j) for j in jobs]


# every seed VERIFICATION.md names for findings 15-18
FINDING_SEEDS = {
    2: (4656, 7212, 9294,                                                       # 15
        10285, 11796, 24683, 26203, 42654, 44573, 59147, 64331, 67269, 74307, 86688, 87067),   # 16
    1: (4728, 10701, 10793, 14003, 20600, 21659, 26608, 30918, 44040, 45643,    # 17, first INP
        13245, 13309, 14083, 20314, 24784, 26741, 40212, 44647, 45161, 47133,   # 17, phantom edge
        3759, 4128, 18176, 22848, 35203, 37892, 41804, 46982),                  # 18
}


@pytest.mark.slow
@pytest.mark.parametrize("threads", [2, 1])
def test_finding_seeds_match(threads):
    """VERIFICATION.md 15-18: every seed the entries name matches the netlist on the
    scalar re-run (whatif: base) and in the lanes (the vectorised ISS's readout vector
    against the netlist's, as lanes.run compares them)."""
    import numpy as np
    from lanes import sim_cpu
    from lanes.jobs import run_chunk
    prog = load_program("generic")
    seeds = FINDING_SEEDS[threads]
    got = whatif.classify_many(prog, [make_job((s, 60, 3, threads, None)) for s in seeds])
    assert {s: v[0] for s, v in zip(seeds, got)} == dict.fromkeys(seeds, "base")
    pk = run_chunk((list(seeds), 60, 3, threads, 16384, 1, 0, 64))
    assert [q.seed for q in pk] == list(seeds) and all(q.iss_status == "done" for q in pk)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, max_cycles=16384)
    for lane, q in enumerate(pk):
        nl.load_arrays(lane, q.words, q.wave, q.sch, q.threads, q.seed)
    nl.run_until_done()
    vec = nl.result_vectors(np.arange(len(pk)))
    assert [q.seed for q, v in zip(pk, vec) if not np.array_equal(v, q.iss)] == []


def test_netlist_results_lanes_independent():
    """A lane of the batched netlist reads exactly what a one-lane run reads,
    whatever lane (and 64-lane word) it sits in and whatever runs beside it:
    generated two-thread seeds and the single-thread directed reproducers of
    findings 15, 17 and 18, placed in the second and third words."""
    from types import SimpleNamespace
    from cosim.common import MAX_CYCLES
    from cosim.stimulus import make_schedule
    from tools.tempo import asm
    prog = load_program("generic")
    cases = []
    for s in (1941, 4656, 10285):
        cases.append((make_job((s, 60, 3, 2, None)), make_schedule(s, MAX_CYCLES)))
    for src in (F15_SRC, F17_WATCH, F17_INP, F18_SRC):
        cases.append((SimpleNamespace(words=asm.assemble(src), h2c=[], threads=1, irq_mask=0), []))
    filler = make_job((5, 60, 3, 2, None))
    fsch = make_schedule(5, MAX_CYCLES)
    jobs, schs, where = [filler] * 64, [fsch] * 64, []
    for k, (job, sch) in enumerate(cases):
        if k == 4:                              # the rest start in the third word
            jobs, schs = jobs + [filler] * (128 - len(jobs)), schs + [fsch] * (128 - len(schs))
        where.append(len(jobs))
        jobs.append(job)
        schs.append(sch)
    got = whatif.netlist_results(prog, jobs, schs)
    for (job, sch), i in zip(cases, where):
        assert got[i] == _one_lane(prog, job, sch), f"lane {i}"
    assert got[0] == got[63] == _one_lane(prog, filler, fsch)


def test_chunk_tasks():
    seeds = list(range(1000, 1700))
    for workers in (1, 3, 16, 1000):
        tasks = whatif.chunk_tasks(seeds, workers, 60, 3, 2, "generic", 0, 64, 1)
        assert [s for t in tasks for s in t[0]] == seeds
        assert all(1 <= len(t[0]) <= whatif.BATCH for t in tasks)
        if len(seeds) <= workers * whatif.BATCH:         # one round: no more chunks than workers
            assert len(tasks) <= workers
    assert whatif.chunk_tasks([], 16, 60, 3, 2, "generic", 0, 64, 1) == []


# --------------------------------------------------------------------------
# verdict(): each Machine class run once; vector_verdict(): from a readout vector

def _cases():
    """(name, job, whole schedule): the generated seeds and the directed
    reproducers above, as classify sees them."""
    from types import SimpleNamespace
    from tools.tempo import asm
    out = []
    for s in (1941, 3846, 4656, 10285, 5):
        job = make_job((s, 60, 3, 2, None))
        out.append((str(s), job, job.schedule))
    for name, src in (("F15_SRC", F15_SRC), ("F16_SRC", F16_SRC), ("F17_WATCH", F17_WATCH), ("F17_INP", F17_INP),
                      ("F18_SRC", F18_SRC)):
        out.append((name, SimpleNamespace(seed=None, words=asm.assemble(src), h2c=[], threads=1, irq_mask=0), []))
    return out


CAUSES = {"1941": "base", "3846": "base", "4656": "base", "10285": "base", "5": "base",
          "F15_SRC": "base", "F16_SRC": "base", "F17_WATCH": "base", "F17_INP": "base", "F18_SRC": "base"}
DELAYS = (0, 63, 255)                  # cycles after DONE: the CPU backend's worst harvest delay, the GPU's


@pytest.fixture(scope="module")
def stepped():
    """The cases in the lanes of one CPU netlist (--post 64), stepped a cycle at
    a time: each lane's result in the cycle it reaches DONE (with its edge
    list: what classify reads) and its readout vectors (result_vectors) at
    DONE + DELAYS."""
    from lanes import sim_cpu
    prog = load_program("generic")
    cases = _cases()
    n = len(cases)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    for i, (_, job, sch) in enumerate(cases):
        nl.load(i, job.words, job.h2c, job.threads, job.irq_mask, sch)
    got, vecs, done_at, t = [None] * n, [{} for _ in range(n)], [None] * n, 0
    while any(len(v) < len(DELAYS) for v in vecs):
        nl.step(1)
        t += 1
        assert not (nl.state[:n] == sim_cpu.TIMEOUT).any()
        for i in range(n):
            if done_at[i] is None and nl.state[i] == sim_cpu.DONE:
                done_at[i], got[i] = t, nl.result(i)
            if done_at[i] is not None and t - done_at[i] in DELAYS:
                vecs[i][t - done_at[i]] = nl.result_vectors([i])[0]
    return [(name, job, sch, g, v) for (name, job, sch), g, v in zip(cases, got, vecs)]


def _perturbed(got):
    """A result no variant matches (one data word flipped): the verdict tries every variant."""
    bad = dict(got)
    bad["data"] = [got["data"][0] ^ 1] + list(got["data"][1:])
    return bad


class _R1Flipped(Machine):
    """A what-if ISS for the tests (as a finding under investigation gets one):
    thread 0's r1 read back with bit 0 flipped. regs() is an accessor only
    iss_state reads, so the run is Machine's."""

    def regs(self, tid):
        r = super().regs(tid)
        if tid == 0:
            r[1] ^= 1
        return r


def _flip_r1(got):
    """The result _R1Flipped gives where Machine gives `got`."""
    bad = dict(got)
    bad["regs"] = [got["regs"][0] ^ 1] + list(got["regs"][1:])
    return bad


X = (("X", _R1Flipped, 2), ("X2", _R1Flipped, None))    # a second what-if needing the full window, as A1 once did


# to-halt ISS runs verdict() makes when it tries every variant: Machine once (at
# halt + 2); with X, _R1Flipped once more, going on from halt + 2 to a longer
# window and run afresh for one shorter than a window already read (post 1)
RUNS = {((), 1): 1, ((), 2): 1, ((), 64): 1, (X, 1): 3, (X, 2): 2, (X, 64): 2}


@pytest.mark.parametrize("extra", [(), X], ids=["variants", "with_whatif"])
@pytest.mark.parametrize("post", [1, 2, 64])
def test_verdict_shares_runs_exactly(stepped, post, extra, monkeypatch):
    """verdict() gives _verdict's cause and diffs (one ISS run per variant) on
    every case, and on a perturbed result that makes it try every variant:
    the ISS runs of RUNS and no more, also with a what-if class added to
    VARIANTS."""
    monkeypatch.setattr(whatif, "VARIANTS", whatif.VARIANTS + extra)
    for name, job, sch, got, _ in stepped:
        for g in (got, _flip_r1(got), _perturbed(got)):
            runs = whatif.IssRuns(job, sch, 0, post)
            v = whatif.verdict(job, sch, g, 0, post, runs)
            assert v == whatif._verdict(job, sch, g, 0, post), (name, post)
        assert v[0] == "new"
        assert runs.runs == RUNS[extra, post]
    if post == 64:
        assert {name: whatif.verdict(job, sch, got, 0, 64)[0] for name, job, sch, got, _ in stepped} == CAUSES
        if extra:
            # every real case here already matches "base" at halt + 2 (A1 is retired: gen.py/
            # fastgen.c now drain a called subroutine's queued timed output before HALT, so
            # nothing real needs the longer window any more), so an r1 flip on top always
            # resolves at the near synthetic variant ("X"); the far one (X2, post=None -> the
            # full window) is exercised directly by test_iss_runs_snapshot_then_continue.
            assert ({name: whatif.verdict(job, sch, _flip_r1(got), 0, 64)[0] for name, job, sch, got, _ in stepped}
                    == {n: "X" for n in CAUSES})


def test_iss_runs_snapshot_then_continue(stepped, monkeypatch):
    """IssRuns' halt + 2 state (read from a copy) and the state after going on
    to halt + 64 equal separate iss_run_with runs, for every Machine class,
    edge lists included; asking for a window a class is not registered at
    (VARIANTS + X) costs a fresh run instead of continuing one (Machine is
    only ever registered at 2 now that A1, which also registered it at the
    wide window, is retired; _R1Flipped still is, via X/X2)."""
    monkeypatch.setattr(whatif, "VARIANTS", whatif.VARIANTS + X)
    for name, job, sch, _, _ in stepped:
        for cls in (whatif.Machine, _R1Flipped):
            runs = whatif.IssRuns(job, sch, 0, 64)
            for w in (2, 64):
                assert runs.state(cls, w) == whatif.iss_run_with(cls, job.words, job.h2c, 0, job.threads, sch,
                                                                 job.irq_mask, w), (name, cls.__name__, w)
            registered = {p if p is not None else 64 for _, c, p in whatif.VARIANTS if c is cls}
            assert runs.runs == (1 if {2, 64} <= registered else 2), (name, cls.__name__)


def test_vector_verdict_after_done(stepped):
    """The readout vector of a finished lane is to_vector of its result, and
    stays so 63 and 255 cycles after DONE; vector_verdict on it gives
    classify's cause (the verdict on the result read at DONE), with the diffs
    of that result without its edge list (the pad edges as hash and count)."""
    from lanes import compare as cmp
    from lanes.readout import from_vector, to_vector
    for name, job, sch, got, vecs in stepped:
        v0 = to_vector(got, job.threads)
        for d in DELAYS:
            assert (vecs[d] == v0).all(), (name, d)
        exp = whatif.verdict(job, sch, from_vector(v0, job.threads), 0, 64)
        assert exp[0] == whatif.verdict(job, sch, got, 0, 64)[0] == CAUSES[name]
        for d in DELAYS:
            assert whatif.vector_verdict(job, vecs[d], job.threads, 0, 64, sch) == exp, (name, d)
        base = whatif.iss_run_with(whatif.Machine, job.words, job.h2c, 0, job.threads, sch, job.irq_mask, 2)
        assert exp[1] == cmp.compare(base, from_vector(v0, job.threads))


def test_whatif_starts_the_iss_as_cosim_does(stepped):
    """whatif's base run is cosim.common.iss_run: the same start (finding 17's
    settled pad synchronizers included) and window."""
    from lanes import compare as cmp
    from cosim.common import iss_run
    for name, job, sch, _, _ in stepped:
        assert (whatif.iss_run_with(whatif.Machine, job.words, job.h2c, 0, job.threads, sch, job.irq_mask, 2)
                == cmp.from_iss_state(iss_run(job.words, job.h2c, 0, job.threads, sch, job.irq_mask))), name


def test_cpu_verdict_reuses_the_vector_verdicts_runs(stepped):
    """classify_many and classify reuse the IssRuns a vector_verdict of the
    same job filled (the sweep's --classify both, and a vector verdict sent
    to the CPU): the same Verdicts, no Machine class run again; an IssRuns
    of another job, schedule object, time0 or post is not used."""
    from lanes.jobs import whole_schedule
    from lanes.readout import to_vector
    prog = load_program("generic")
    jobs = [job for name, job, _, _, _ in stepped if name in ("1941", "3846", "4656", "10285", "5")]
    exp = whatif.classify_many(prog, jobs)
    runs = [whatif.IssRuns(j, whole_schedule(j), 0, 64) for j in jobs]
    for j, e, r in zip(jobs, exp, runs):
        assert whatif.vector_verdict(j, to_vector(e.got, 2), 2, 0, 64, runs=r)[0] == e[0]
    n = [r.runs for r in runs]
    assert all(n)
    got = whatif.classify_many(prog, jobs, 0, 64, 1, runs)
    assert got == exp and [g.got == e.got for g, e in zip(got, exp)] == [True] * len(jobs)
    assert [r.runs for r in runs] == n                          # every state came from the vector verdict
    assert whatif.classify(prog, jobs[0], 0, 64, 1, runs[0]) == exp[0] and runs[0].runs == n[0]
    j = jobs[0]
    for other in (whatif.IssRuns(jobs[1], whole_schedule(j), 0, 64), whatif.IssRuns(j, list(j.schedule), 0, 64),
                  whatif.IssRuns(j, whole_schedule(j), 3, 64), whatif.IssRuns(j, whole_schedule(j), 0, 32)):
        assert whatif.verdict(j, whole_schedule(j), exp[0].got, 0, 64, other) == exp[0] and other.runs == 0


def test_verdict_tuple():
    """classify's Verdict equals, unpacks and pickles as the plain (cause, diffs), with .got beside it."""
    import pickle
    v = whatif.Verdict("X", ["x"], {"pout": 1})
    assert v == ("X", ["x"]) and tuple(v) == ("X", ["x"]) and v.got == {"pout": 1}
    cause, diffs = v
    assert (cause, diffs) == ("X", ["x"])
    w = pickle.loads(pickle.dumps(v))
    assert w == v and w.got == v.got and whatif.Verdict("new", []).got is None


def test_readout_settles_after_done():
    """The guard under --classify vector: in the harness's default
    configuration (two threads, len 60, 3 H2C words, the stimulus, --post 64,
    half 1, the generic netlist), a lane's readout vector at DONE equals the
    one 255 cycles later (the GPU backend harvests up to 255 cycles after
    DONE, the CPU backend up to 63), for 2,048 seeds. A generator or netlist
    change that lets compared state change after DONE (a timed output queued
    more than ~60 cycles past the last HALT, say) fails here."""
    import numpy as np
    from lanes import sim_cpu
    from lanes.pipeline import Built
    prog = load_program("generic")
    nl = sim_cpu.NetlistLanes(prog, 16, post_cycles=64, max_cycles=16384)
    todo = list(range(40001, 42049))[::-1]
    lane_seed = [None] * nl.L
    done_at = np.full(nl.L, -1, np.int64)
    v0, changed, checked, timeouts, now = {}, [], 0, [], 0

    def fill(lanes):
        for i in lanes:
            lane_seed[i] = todo.pop() if todo else None
            if lane_seed[i] is not None:
                b = Built(lane_seed[i], 60, 3, 2, 16384, 1)
                nl.load_arrays(i, b.words, b.wave, b.sch, 2, b.seed)
    fill(range(nl.L))
    while any(s is not None for s in lane_seed):
        nl.step(1)
        now += 1
        st = nl.state
        new = [i for i in np.flatnonzero((st == sim_cpu.DONE) & (done_at < 0)).tolist() if lane_seed[i] is not None]
        if new:
            v0.update(zip(new, nl.result_vectors(new)))
            done_at[new] = now
        ripe = np.flatnonzero((done_at >= 0) & (now - done_at == 255)).tolist()
        for i, v in zip(ripe, nl.result_vectors(ripe) if ripe else []):
            checked += 1
            if not np.array_equal(v, v0.pop(i)):
                changed.append(lane_seed[i])
        done_at[ripe] = -1
        tmo = [i for i in np.flatnonzero(st == sim_cpu.TIMEOUT).tolist() if lane_seed[i] is not None]
        timeouts += [lane_seed[i] for i in tmo]
        if ripe or tmo:
            fill(ripe + tmo)
    assert changed == [], f"readout changed after DONE in seeds {changed[:20]}"
    assert checked + len(timeouts) == 2048 and checked >= 2000
