"""Classify a mismatching seed against the known causes (docs/spec/VERIFICATION.md
section 8), so a large sweep reports which mismatches are new.

A mismatch is re-run scalar with the whole schedule: one CPU netlist lane
(the reference, keeping its edge list) against

    base   cosim.common.iss_run as test_cosim runs it (post-halt window 2)
    A1     the same ISS with a post-halt window as long as the netlist's:
           a timed output still queued at HALT (a generator artefact, not a
           model disagreement) matches then
    F15    an ISS with finding 15's RTL behaviour (a word completing in the
           cycle a SIN pops the result register is dropped and sets overrun),
           window 2 and window long
    F16    an ISS with findings 15 and 16 (the receive register assembled in
           place at msb_first ? nbits-1-pos : pos, cleared only by the arm)
    F17    an ISS with findings 15-18 (17: the pad synchronizer settled at the
           start as the RTL's is after the boot; 18: the 5-bit transmit position
           counter of clocked modes)

The first variant that matches the netlist on every key names the cause;
"new" means none does and the seed needs a human. tools/tempo/iss.py itself is
not changed: F15Machine, F16Machine and F17Machine are subclasses used only here.

The netlist lane is ~95% of the cost of classifying a seed (a scalar netlist
cycle costs about as much for 64 lanes as for one), so classify_many runs up
to BATCH seeds in the lanes of one CPU netlist and reads each lane out in the
cycle it finishes: exactly the state classify's one-lane run reads, since the
lanes of sim_cpu are independent bit positions (tests/test_whatif.py).
"""
from __future__ import annotations

import numpy as np

from .paths import ROOT  # noqa: F401
from . import compare as cmp
from . import sim_cpu
from tools.tempo.iss import Machine          # noqa: E402
from cosim.common import (CSR_IRQ_MASK, CSR_CTRL, RUN_WORD, RUN_WORD2, MAX_CYCLES,   # noqa: E402
                          iss_state)
from cosim.stimulus import iss_run_schedule, make_schedule                              # noqa: E402


def _mask32(v):
    return v & 0xFFFFFFFF


class F15Machine(Machine):
    """Machine plus finding 15: the receive result register is still full in the
    cycle a SIN pops it (tempo_ser.v tests the registered rx_result_valid_q),
    so a word completing in that cycle is dropped and sets overrun."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        for s in self.ser:
            s.rx_pop_time = -1
        sin = self._exec_table["SIN"]

        def h_sin(m, tid, d, first):
            s = m.ser[d.operands["u"]]
            had = s.rx_valid
            out = sin(m, tid, d, first)
            if had and out.done and not s.rx_valid:
                s.rx_pop_time = m.time
            return out
        self._exec_table["SIN"] = h_sin

    def _ser_rx_push_bit(self, s, bit):
        if not s.rx_armed:
            return
        if s.msb_first:
            s.rx_shift = ((s.rx_shift << 1) | bit) & 0xFFFFFFFF
        else:
            s.rx_shift = (s.rx_shift | (bit << s.rx_count)) & 0xFFFFFFFF
        s.rx_count += 1
        if s.rx_count >= s.rx_nbits:
            word = s.rx_shift & (_mask32((1 << s.rx_nbits) - 1) if s.rx_nbits < 32 else 0xFFFFFFFF)
            if not s.rx_valid and getattr(s, "rx_pop_time", -1) != self.time:
                s.rx_data = word
                s.rx_valid = True
            else:
                s.rx_overrun = True
            s.rx_shift = 0
            s.rx_count = 0


class F16Machine(F15Machine):
    """Machine plus findings 15 and 16. 16: tempo_ser.v assembles a received
    word in place: each committed bit overwrites bit msb_first ? nbits-1-pos
    : pos of rx_shreg_q (msb_first read from the configuration in force at
    the commit), and rx_shreg_q is cleared only when SIN arms the receiver
    (h_sin clears rx_shift there too), not when a word completes; the
    completed word is the whole register."""

    def _ser_rx_push_bit(self, s, bit):
        if not s.rx_armed:
            return
        widx = ((s.rx_nbits - 1 - s.rx_count) if s.msb_first else s.rx_count) & 31
        s.rx_shift = ((s.rx_shift & ~(1 << widx)) | ((bit & 1) << widx)) & 0xFFFFFFFF
        s.rx_count += 1
        if s.rx_count >= s.rx_nbits:
            if not s.rx_valid and getattr(s, "rx_pop_time", -1) != self.time:   # finding 15
                s.rx_data = s.rx_shift
                s.rx_valid = True
            else:
                s.rx_overrun = True
            s.rx_count = 0


class F17Machine(F16Machine):
    """Machine plus findings 15-18. 17 (the ISS start state of the co-simulation):
    tempo_tio.v's pad synchronizers and pins_prev reset only with rst and clock
    through the host boot, so at the first instruction PINS and the edge-detect
    register hold the settled pads (0x0200ff); the Machine starts them at 0.
    Settled at align_start from the pad vector (bits [15:8] are POUT). 18: in
    clocked modes the RTL's transmit position counter is 5 bits and wraps
    after the 32nd bit of a 32-bit word (SSTAT tx_bits_left reads 32, 31, ...)."""

    def align_start(self, time0):
        super().align_start(time0)
        v = self._raw_pad_vector() & 0xFF00FF
        self._sync0 = v
        self._sync1 = v
        self._pins_tick = self.pins_q
        self._pins_prev = self.pins_q

    def _ser_tick_clocked(self, s, master):
        super()._ser_tick_clocked(s, master)
        s.tx_pos &= 31


def iss_run_with(cls, words, h2c, time0, threads, schedule, irq_mask, post=2):
    """cosim.common.iss_run with another Machine class and post-halt window."""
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
    m.run(post)
    return cmp.from_iss_state(iss_state(m))


VARIANTS = (("base", Machine, 2), ("A1", Machine, None), ("F15", F15Machine, 2), ("F15+A1", F15Machine, None),
            ("F16", F16Machine, 2), ("F16+A1", F16Machine, None),
            ("F17", F17Machine, 2), ("F17+A1", F17Machine, None))


BATCH = 256          # seeds per CPU netlist in classify_many (4 x 64 lanes)


def _verdict(job, sch, got, time0, post):
    """(cause, diffs of the base comparison) for a netlist result `got`."""
    base = None
    for name, cls, p in VARIANTS:
        exp = iss_run_with(cls, job.words, job.h2c, time0, job.threads, sch, job.irq_mask, post if p is None else p)
        d = cmp.compare(exp, got)
        if base is None:
            base = d
        if not d:
            return name, base
    return "new", base


def classify(prog, job, time0=0, post=64, half=1):
    """(cause, diffs of the base comparison): cause is the first variant of
    VARIANTS that matches the netlist ("base" means no mismatch on the
    scalar re-run), or "new"."""
    sch = make_schedule(job.seed, MAX_CYCLES)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=post, half=half, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    if nl.state[0] != sim_cpu.DONE:
        return "new", [f"netlist lane ended in {sim_cpu.STATE_NAMES[nl.state[0]]}"]
    return _verdict(job, sch, nl.result(0), time0, post)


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


def classify_many(prog, jobs, time0=0, post=64, half=1):
    """classify for each job (a list of (cause, diffs), in order), the netlist
    lanes run BATCH at a time."""
    out = []
    for k in range(0, len(jobs), BATCH):
        part = jobs[k:k + BATCH]
        schs = [make_schedule(job.seed, MAX_CYCLES) for job in part]
        for job, sch, (state, got) in zip(part, schs, netlist_results(prog, part, schs, post, half)):
            if state != sim_cpu.DONE:
                out.append(("new", [f"netlist lane ended in {sim_cpu.STATE_NAMES[state]}"]))
            else:
                out.append(_verdict(job, sch, got, time0, post))
    return out


_PROG = {}


def _prog(netlist):
    from .netlist import load_program
    if netlist not in _PROG:
        _PROG[netlist] = load_program(netlist)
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


def main(argv=None):
    """python -m lanes.whatif --seeds 1941,4656 [--json run.json] [--netlist generic] [--workers 8]:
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
    tasks = chunk_tasks(seeds, a.workers, a.len, a.h2c, a.threads, a.netlist, time0, a.post, half)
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
