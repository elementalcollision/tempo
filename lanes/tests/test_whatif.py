"""The mismatch classifier names the known causes (VERIFICATION.md section 8):
seed 1941 is the A1 artefact (a timed output still queued at HALT), 4656 is
finding 15 (a SIN pop in the cycle a word completes), 5 matches outright."""
import shutil

import pytest

from lanes.netlist import BUILD

from lanes import whatif
from lanes.jobs import make_job
from lanes.netlist import load_program

pytestmark = pytest.mark.skipif(shutil.which("yosys") is None and not (BUILD / "generic.json").exists(),
                                reason="neither yosys nor a compiled generic netlist")


@pytest.mark.parametrize("seed,cause", [(1941, "A1"), (4656, "F15"), (5, "base")])
def test_classify(seed, cause):
    prog = load_program("generic")
    got, diffs = whatif.classify(prog, make_job((seed, 60, 3, 2, None)))
    assert got == cause, diffs


F15_SRC = """
        li r3, 0x10060
        scfg 0, r3
        li r3, 0x480
        sper 0, r3
        rdtime r3
        addi r3, r3, 4
        sstart 0, r3
        sin r1, 0, 1
        sin r2, 0, 1
        nop
        nop
        nop
        sin r6, 0, 1
        sstat r4, 0
        halt 1
"""

F16_SRC = """
        li r1, 255
        pincfg r1
        clrp 1
        li r1, 0x10000
        scfg 1, r1
        li r1, 0x800
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8
        setp 1
        rdtime r4
        waitt r4, 28
        li r1, 0x210000
        scfg 1, r1
        clrp 1
        sin r3, 1, 8
        halt 0
"""


@pytest.mark.parametrize("src,reg,netlist,iss,fixed", [
    (F15_SRC, 3, 0x10012, 0x10011, "F15Machine"),       # SSTAT: overrun on the netlist
    (F16_SRC, 2, 0x18, 0xF8, "F16Machine"),              # the word after a mid-word msb_first flip
])
def test_directed_reproducers(src, reg, netlist, iss, fixed):
    """VERIFICATION.md 15 and 16: the netlist differs from iss.py as recorded,
    and the what-if ISS that models the finding matches it on every key."""
    from lanes import compare as cmp
    from lanes import sim_cpu
    from tools.tempo import asm
    from tools.tempo.iss import Machine
    prog = load_program("generic")
    w = asm.assemble(src)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, w, [], 1, 0, [])
    nl.run_until_done()
    got = nl.result(0)
    assert got["regs"][reg] == netlist
    assert whatif.iss_run_with(Machine, w, [], 0, 1, [], 0, 64)["regs"][reg] == iss
    assert cmp.compare(whatif.iss_run_with(getattr(whatif, fixed), w, [], 0, 1, [], 0, 64), got) == []


F17_WATCH = "watch 0, 2\nli r3, 40\nwaite r2, r3\nrdstat r4\nhalt 0\n"
F17_INP = "inp r1\ninp r2\nhalt 0\n"
F18_SRC = """
        li r1, 176226
        scfg 0, r1
        sstart 0, r0
        li r2, 0x89ABCDEF
        sout 0, r2, 32
        nop
        nop
        li r4, 31
L1:
        setp 0x1000
        clrp 0x1000
        djnz r4, L1
        nop
        nop
        sstat r3, 0
        halt 0
"""


@pytest.mark.parametrize("src,reg,netlist,iss", [
    (F17_WATCH, 1, 0x29, 0x2),        # 17: no phantom rising edge on a pulled-up pin at the first instruction
    (F17_INP, 0, 0x200FF, 0x0),       # 17: PINS already settled at TIME 1
    (F18_SRC, 2, 0x2014, 0x14),       # 18: tx_bits_left 32 after the 5-bit position counter wraps
])
def test_directed_reproducers_17_18(src, reg, netlist, iss):
    from lanes import compare as cmp
    from lanes import sim_cpu
    from tools.tempo import asm
    from tools.tempo.iss import Machine
    prog = load_program("generic")
    w = asm.assemble(src)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, w, [], 1, 0, [])
    nl.run_until_done()
    got = nl.result(0)
    assert got["regs"][reg] == netlist
    assert whatif.iss_run_with(Machine, w, [], 0, 1, [], 0, 64)["regs"][reg] == iss
    assert cmp.compare(whatif.iss_run_with(whatif.F17Machine, w, [], 0, 1, [], 0, 64), got) == []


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
    jobs = [make_job((s, 60, 3, 2, None)) for s in (1941, 4656, 10285, 5)]
    assert whatif.classify_many(prog, jobs) == [whatif.classify(prog, j) for j in jobs]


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
    for s in (1941, 4656, 10285, 5):
        job = make_job((s, 60, 3, 2, None))
        out.append((str(s), job, job.schedule))
    for name, src in (("F15_SRC", F15_SRC), ("F16_SRC", F16_SRC), ("F17_WATCH", F17_WATCH), ("F17_INP", F17_INP),
                      ("F18_SRC", F18_SRC)):
        out.append((name, SimpleNamespace(seed=None, words=asm.assemble(src), h2c=[], threads=1, irq_mask=0), []))
    return out


CAUSES = {"1941": "A1", "4656": "F15", "10285": "F16", "5": "base",
          "F15_SRC": "F15", "F16_SRC": "F16", "F17_WATCH": "F17", "F17_INP": "F17", "F18_SRC": "F17"}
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
    """A result no variant matches (one data word flipped): the verdict tries all eight."""
    bad = dict(got)
    bad["data"] = [got["data"][0] ^ 1] + list(got["data"][1:])
    return bad


@pytest.mark.parametrize("post", [1, 2, 64])
def test_verdict_shares_runs_exactly(stepped, post):
    """verdict() gives _verdict's cause and diffs (one ISS run per variant) on
    every case, and on a perturbed result that makes it try all eight
    variants; it runs each Machine class once (a post-halt window below 2
    gets a run of its own)."""
    for name, job, sch, got, _ in stepped:
        for g in (got, _perturbed(got)):
            runs = whatif.IssRuns(job, sch, 0, post)
            v = whatif.verdict(job, sch, g, 0, post, runs)
            assert v == whatif._verdict(job, sch, g, 0, post), (name, post)
        assert v[0] == "new"
        assert runs.runs == (8 if post < 2 else 4)
    if post == 64:
        assert {name: whatif.verdict(job, sch, got, 0, 64)[0] for name, job, sch, got, _ in stepped} == CAUSES


def test_iss_runs_snapshot_then_continue(stepped):
    """IssRuns' halt + 2 state (read from a copy) and the state after going on
    to halt + 64 equal separate iss_run_with runs, for every Machine class,
    edge lists included."""
    for name, job, sch, _, _ in stepped:
        for cls in (whatif.Machine, whatif.F15Machine, whatif.F16Machine, whatif.F17Machine):
            runs = whatif.IssRuns(job, sch, 0, 64)
            for w in (2, 64):
                assert runs.state(cls, w) == whatif.iss_run_with(cls, job.words, job.h2c, 0, job.threads, sch,
                                                                 job.irq_mask, w), (name, cls.__name__, w)
            assert runs.runs == 1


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


def test_cpu_verdict_reuses_the_vector_verdicts_runs(stepped):
    """classify_many and classify reuse the IssRuns a vector_verdict of the
    same job filled (the sweep's --classify both, and a vector verdict sent
    to the CPU): the same Verdicts, no Machine class run again; an IssRuns
    of another job, schedule object, time0 or post is not used."""
    from lanes.jobs import whole_schedule
    from lanes.readout import to_vector
    prog = load_program("generic")
    jobs = [job for name, job, _, _, _ in stepped if name in ("1941", "4656", "10285", "5")]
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
    v = whatif.Verdict("A1", ["x"], {"pout": 1})
    assert v == ("A1", ["x"]) and tuple(v) == ("A1", ["x"]) and v.got == {"pout": 1}
    cause, diffs = v
    assert (cause, diffs) == ("A1", ["x"])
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
