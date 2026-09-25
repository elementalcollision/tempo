"""Classify a mismatching seed against the known causes (docs/spec/VERIFICATION.md
section 8), so a large sweep reports which mismatches are new.

A mismatch is re-run scalar with the whole schedule: one CPU netlist lane
(the reference, keeping its edge list) against

    base   cosim.common.iss_run as test_cosim runs it (post-halt window 2)

The first variant that matches the netlist on every key names the cause;
"new" means none does and the seed needs a human. Findings 15-18 were
variants here (F15Machine, F16Machine, F17Machine) until tools/tempo/iss.py
took their fixes (17 in Machine.align_start, the co-simulation's start
state); their seeds now match (base). A1 (a timed output still queued at
HALT: matched only with a post-halt window as long as the netlist's) was a
variant here the same way, until the 2026-09-25 fix went into the generator
itself (test/cosim/gen.py, lanes/fastgen.c: a called subroutine's queued
timed output now gets the drain too, not only one the main body queued
directly) instead of widening the ISS's window -- VERIFICATION.md section 8.
A1 is retired from VARIANTS, not kept as a dead entry: keeping it would have
a genuine A1-like mismatch (a real regression of the fixed generator, or of
the drain window itself) still classify as the known, forgiven "A1" instead
of "new", which defeats the point of fixing it in the generator. A seed
classified "A1" in a report from before the fix is unaffected by this: no
code here parses or validates the cause string of a report already on disk
(sweep.py only special-cases "base"/"new"/"error"), so old reports remain
exactly as readable as they always were; only a *new* classification of an
A1-like mismatch now comes out "new" rather than "A1". A finding under
investigation is handled the same way: a Machine subclass here, one variant
at halt + 2 and one at halt + post, until the ISS (or, for a generator
artefact like A1, the generator) takes the fix.

The netlist lane is ~95% of the cost of classifying a seed (a scalar netlist
cycle costs about as much for 64 lanes as for one), so classify_many runs up
to BATCH seeds in the lanes of one CPU netlist and reads each lane out in the
cycle it finishes: exactly the state classify's one-lane run reads, since the
lanes of sim_cpu are independent bit positions (tests/test_whatif.py).

Each Machine class of VARIANTS is compared at halt + 2 and at halt + post,
so verdict() runs each class once (IssRuns): to halt + 2, where the state is
read from a copy (iss_state pops C2H and reads STATUS), then on to halt +
post. iss_run_with applies no stimulus after the halt and Machine.run is a
plain cycle loop, so this is exactly the separate runs of _verdict (the
reference, kept for the tests), with one ISS run to the halt per class
instead of one per variant.

vector_verdict() gives the verdict for a netlist readout vector
(lanes.readout) instead of a CPU re-run: lanes.sweep --classify vector uses the
vector a lane was harvested with (the pad edges then only as hash and count,
so a pin_events diff loses its first differing edge; the cause is the same).
"""
from __future__ import annotations

import copy

import numpy as np

from .paths import ROOT  # noqa: F401
from . import compare as cmp
from . import sim_cpu
from .jobs import whole_schedule
from .readout import from_vector
from tools.tempo.iss import Machine          # noqa: E402
from cosim.common import (CSR_IRQ_MASK, CSR_CTRL, RUN_WORD, RUN_WORD2, MAX_CYCLES,   # noqa: E402
                          iss_state)
from cosim.stimulus import iss_run_schedule                                             # noqa: E402


def _iss_to_halt(cls, words, h2c, time0, threads, schedule, irq_mask):
    """A `cls` machine started as cosim.common.iss_machine starts one, run with
    the schedule to the halt of every started thread (iss_run_schedule: no
    stimulus is applied after that)."""
    m = cls()
    m.threads_used = threads
    m.load_words(words, 0)
    m.write_csr(CSR_IRQ_MASK, irq_mask)
    for i in range(19, 24):
        m.set_input(i, 0)
    m.set_input(16, 0)
    m.set_input(17, 1)
    m.set_input(18, 0)
    for w in h2c:
        assert m.push(w)
    m.write_csr(CSR_CTRL, RUN_WORD2 if threads == 2 else RUN_WORD)
    m.align_start(time0)
    m.time0 = time0
    iss_run_schedule(m, schedule, MAX_CYCLES)
    return m


def iss_run_with(cls, words, h2c, time0, threads, schedule, irq_mask, post=2):
    """cosim.common.iss_run with another Machine class and post-halt window."""
    m = _iss_to_halt(cls, words, h2c, time0, threads, schedule, irq_mask)
    m.run(post)
    return cmp.from_iss_state(iss_state(m))


VARIANTS = (("base", Machine, 2),)


BATCH = 256          # seeds per CPU netlist in classify_many (4 x 64 lanes)


def _verdict(job, sch, got, time0, post):
    """(cause, diffs of the base comparison) for a netlist result `got`, one
    ISS run per variant: the reference verdict() is tested against."""
    base = None
    for name, cls, p in VARIANTS:
        exp = iss_run_with(cls, job.words, job.h2c, time0, job.threads, sch, job.irq_mask, post if p is None else p)
        d = cmp.compare(exp, got)
        if base is None:
            base = d
        if not d:
            return name, base
    return "new", base


class IssRuns:
    """The ISS states the variants of VARIANTS compare with, for one job and
    post-halt window, each Machine class run to the halt once. A class's
    windows are read in VARIANTS order (2, then post): the machine runs to
    halt + 2, that state is read from a copy (iss_state changes the machine:
    it pops C2H and reads STATUS, which clears h2c_ovf), and the machine goes
    on to halt + post. m.run(a) then m.run(b) is m.run(a + b), and no stimulus
    is applied after the halt, so every state equals iss_run_with's for the
    same window (lanes/tests/test_whatif.py). A window shorter than one read
    already (post < 2) gets a run of its own. States are computed on demand
    and kept."""

    def __init__(self, job, sch, time0, post):
        self.job, self.sch, self.time0, self.post = job, sch, time0, post
        self.windows = {}
        for _, cls, p in VARIANTS:
            self.windows.setdefault(cls, set()).add(post if p is None else p)
        self.states = {}                  # (cls, window) -> state
        self.at = {}                      # cls -> (machine, cycles past the halt), kept for a later window
        self.runs = 0                     # machines run to the halt

    def state(self, cls, w):
        key = (cls, w)
        if key in self.states:
            return self.states[key]
        m, t = self.at.pop(cls, (None, 0))
        if m is None or w < t:
            j = self.job
            m, t = _iss_to_halt(cls, j.words, j.h2c, self.time0, j.threads, self.sch, j.irq_mask), 0
            self.runs += 1
        m.run(w - t)
        later = [x for x in self.windows[cls] if x > w and (cls, x) not in self.states]
        if later:                         # read a copy; the machine goes on to the later window
            self.states[key] = cmp.from_iss_state(iss_state(copy.deepcopy(m)))
            self.at[cls] = (m, w)
        else:
            self.states[key] = cmp.from_iss_state(iss_state(m))
        return self.states[key]


def _runs_for(runs, job, sch, time0, post):
    """`runs` if it is an IssRuns of this very job and schedule (the same
    objects) with this time0 and post, so that its states are the ones
    verdict() needs, else a new IssRuns."""
    if runs is not None and runs.job is job and runs.sch is sch and runs.time0 == time0 and runs.post == post:
        return runs
    return IssRuns(job, sch, time0, post)


def verdict(job, sch, got, time0, post, runs=None):
    """_verdict's (cause, diffs of the base comparison) for a netlist result
    `got` (a lanes.compare dict), each Machine class run once (IssRuns;
    `runs` to reuse the states of an earlier verdict of the same job, sch,
    time0 and post: one made for another job, schedule object, time0 or
    post is not used)."""
    runs = _runs_for(runs, job, sch, time0, post)
    base = None
    for name, cls, p in VARIANTS:
        d = cmp.compare(runs.state(cls, post if p is None else p), got)
        if base is None:
            base = d
        if not d:
            return name, base
    return "new", base


def vector_verdict(job, vec, threads, time0=0, post=64, sch=None, runs=None):
    """verdict() for a netlist readout vector (lanes.readout, e.g. the one a
    lane of the main run was harvested with) instead of a CPU re-run's result.
    The cause is what verdict() gives for the state the vector holds;
    compare() then sees the pad edges only as hash and count, so a
    pin_events difference is worded without its first differing edge.
    `runs`: an IssRuns of the job and schedule (whole_schedule(job) when sch
    is None) to use and fill, e.g. so that the CPU verdict of the same seed
    (classify_many's runs) does not run the ISS variants again."""
    sch = whole_schedule(job) if sch is None else sch
    return verdict(job, sch, from_vector(vec, threads), time0, post, runs)


class Verdict(tuple):
    """What classify and classify_many return: the tuple (cause, diffs of the
    base comparison), as always, with the netlist state it was reached from
    as an attribute, .got (a lanes.compare dict; None when the netlist lane
    did not finish). It equals and unpacks as the plain tuple; lanes.sweep
    compares .got with the readout vector the lane was harvested with."""

    def __new__(cls, cause, diffs, got=None):
        v = super().__new__(cls, (cause, diffs))
        v.got = got
        return v

    def __reduce__(self):
        return Verdict, (self[0], self[1], self.got)


def classify(prog, job, time0=0, post=64, half=1, runs=None):
    """(cause, diffs of the base comparison): cause is the first variant of
    VARIANTS that matches the netlist ("base" means no mismatch on the
    scalar re-run), or "new". A Verdict (.got: the netlist result). `runs`:
    an IssRuns of the job, its whole schedule, time0 and post to reuse (an
    earlier vector_verdict's; verdict())."""
    sch = whole_schedule(job)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=post, half=half, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    if nl.state[0] != sim_cpu.DONE:
        return Verdict("new", [f"netlist lane ended in {sim_cpu.STATE_NAMES[nl.state[0]]}"])
    got = nl.result(0)
    return Verdict(*verdict(job, sch, got, time0, post, runs), got)


def netlist_results(prog, jobs, schedules, post=64, half=1):
    """The netlist side of classify for many jobs at once: job i in lane i of
    one CPU netlist, stepped a cycle at a time, and read out in the cycle it
    finishes (as classify's run_until_done reads its one lane). A list of
    (final state, result or None)."""
    n = len(jobs)
    nl = sim_cpu.NetlistLanes(prog, max(1, (n + 63) // 64), post_cycles=post, half=half, keep_events=True)
    for i, (job, sch) in enumerate(zip(jobs, schedules)):
        nl.load(i, job.words, job.h2c, job.threads, job.irq_mask, sch)
    out = [None] * n
    open_ = np.ones(n, bool)
    while open_.any():
        nl.step(1)
        st = nl.state[:n]
        for i in np.nonzero(open_ & (st != sim_cpu.BOOT) & (st != sim_cpu.RUN) & (st != sim_cpu.POST))[0]:
            i = int(i)
            out[i] = (int(st[i]), nl.result(i) if st[i] == sim_cpu.DONE else None)
            open_[i] = False
    return out


def classify_many(prog, jobs, time0=0, post=64, half=1, runs=None):
    """classify for each job (a list of (cause, diffs), in order: Verdicts),
    the netlist lanes run BATCH at a time. runs: None, or a list beside jobs
    of IssRuns (or None) to reuse, as classify's."""
    runs = [None] * len(jobs) if runs is None else list(runs)
    assert len(runs) == len(jobs)
    out = []
    for k in range(0, len(jobs), BATCH):
        part = jobs[k:k + BATCH]
        schs = [whole_schedule(job) for job in part]
        for job, sch, r, (state, got) in zip(part, schs, runs[k:k + BATCH],
                                             netlist_results(prog, part, schs, post, half)):
            if state != sim_cpu.DONE:
                out.append(Verdict("new", [f"netlist lane ended in {sim_cpu.STATE_NAMES[state]}"]))
            else:
                out.append(Verdict(*verdict(job, sch, got, time0, post, r), got))
    return out


_PROG = {}


def _prog(netlist):
    """The program of `netlist`: a name ("generic", "signoff"), or (name,
    source digest) to require the program the calling run loaded (a sweep's
    classification workers): then nothing is rebuilt here, and other sources
    are an error (netlist.load_program's `expect`)."""
    from .netlist import load_program
    if netlist not in _PROG:
        name, expect = (netlist, None) if isinstance(netlist, str) else netlist
        _PROG[netlist] = load_program(name, expect=expect)
    return _PROG[netlist]


def classify_task(args):
    """Worker: (seed, cause, diffs) for one mismatching seed."""
    from .jobs import make_job
    seed, length, h2c_words, threads, netlist, time0, post, half = args
    job = make_job((seed, length, h2c_words, threads, None))
    cause, diffs = classify(_prog(netlist), job, time0, post, half)
    return seed, cause, diffs


def classify_chunk_task(args):
    """Worker: [(seed, cause, diffs)] for a list of mismatching seeds, their
    netlist lanes run together (classify_many)."""
    from .jobs import make_job
    seeds, length, h2c_words, threads, netlist, time0, post, half = args
    jobs = [make_job((s, length, h2c_words, threads, None)) for s in seeds]
    res = classify_many(_prog(netlist), jobs, time0, post, half)
    return [(s, cause, diffs) for s, (cause, diffs) in zip(seeds, res)]


def chunk_tasks(seeds, workers, length, h2c_words, threads, netlist, time0, post, half):
    """classify_chunk_task arguments: the seeds in about `workers` chunks of at
    most BATCH (one netlist each)."""
    seeds = list(seeds)
    if not seeds:
        return []
    size = max(1, min(BATCH, -(-len(seeds) // max(1, workers))))
    return [(seeds[i:i + size], length, h2c_words, threads, netlist, time0, post, half)
            for i in range(0, len(seeds), size)]


def report_netlist(d, default="generic"):
    """What to classify a run report's seeds with: (netlist, source digest)
    when the report records the digest (the run's own program, never another
    one), else the netlist's name."""
    name = d.get("netlist", default)
    return (name, d["netlist_digest"]) if d.get("netlist_digest") else name


def main(argv=None):
    """python -m lanes.whatif --seeds 1941,3846 [--json run.json] [--netlist generic] [--workers 8]:
    classify seeds (or the "mismatched" list of a lanes.run --json summary)."""
    import argparse
    import collections
    import json
    import multiprocessing as mp
    from .jobs import parse_seeds
    ap = argparse.ArgumentParser(prog="python -m lanes.whatif")
    ap.add_argument("--seeds", default="")
    ap.add_argument("--json", default=None)
    ap.add_argument("--netlist", default="generic")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--post", type=int, default=64)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    seeds = parse_seeds(a.seeds)
    d = {}
    if a.json:
        d = json.load(open(a.json))
        seeds += d["mismatched"]
        a.netlist, a.threads, a.len, a.post = d.get("netlist", a.netlist), d.get("threads", a.threads), d.get("len", a.len), d.get("post", a.post)
        a.h2c = d.get("h2c", a.h2c)
    time0 = d.get("time0", 0) if a.json else 0
    half = d.get("half", 1) if a.json else 1
    netlist = report_netlist(d, a.netlist) if a.json else a.netlist
    if isinstance(netlist, tuple):
        print(f"classifying with the run's {netlist[0]} program (sources {netlist[1][:16]})", flush=True)
    elif a.json:
        print(f"warning: {a.json} does not record its netlist's sources: classifying with the {a.netlist} "
              "program as the sources here make it", flush=True)
    tasks = chunk_tasks(seeds, a.workers, a.len, a.h2c, a.threads, netlist, time0, a.post, half)
    with mp.get_context("spawn").Pool(a.workers) as pool:
        res = [r for chunk in pool.imap_unordered(classify_chunk_task, tasks) for r in chunk]
    by = collections.defaultdict(list)
    for seed, cause, diffs in res:
        by[cause].append(seed)
        if cause == "new":
            print(f"seed {seed}: NEW: " + "; ".join(diffs))
        elif cause == "base":
            print(f"seed {seed}: mismatched in the lanes but not on the scalar re-run (a harness problem?)")
    for cause in [v[0] for v in VARIANTS] + ["new"]:
        if by[cause]:
            print(f"{cause}: {len(by[cause])} seeds: {sorted(by[cause])}")
    return 0 if not by["new"] and not by["base"] else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
