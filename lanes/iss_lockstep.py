"""Lockstep check of lanes.iss_vec.VecISS against scalar tools.tempo.iss
Machines, and a throughput benchmark.

    python -m lanes.iss_lockstep --seeds 1-256 [--threads 2] [--len 60] [--every 1] [--time0 1]
    python -m lanes.iss_lockstep --bench 4096 [--steps 3000] [--threads 2]

Lockstep: one scalar Machine (cosim.common.iss_machine) and one VecISS lane
per seed, both started from make_program(seed, len, ALL_OPS, 3, threads,
stim=True), make_schedule(seed, MAX_CYCLES) and irq_mask_for(seed). Each
VecISS.step() is mirrored on every scalar lane with exactly the
stimulus.iss_run_schedule + Machine.run(post) semantics (ScalarLane.tick),
and snapshot(lane) == machine_snapshot(m) is checked at load, every --every
cycles and at the end; a finished lane's result() is checked against
cosim.common.iss_state (pin_events hashed). A divergence prints the seed, the
cycle and the differing fields, and stops that seed. Exit status 1 on any
divergence.
"""
from __future__ import annotations

import argparse
import sys
import time as _time

import lanes.paths  # noqa: F401
from lanes import events as E
from lanes.iss_vec import (DONE, IDLE, POST, RUN, TIMEOUT, VecISS, diff_snapshots,  # noqa: F401
                           machine_snapshot)

from cosim.common import (ALL_OPS, MAX_CYCLES, iss_machine, iss_state, irq_mask_for,  # noqa: E402
                          make_program)
from cosim.stimulus import make_schedule  # noqa: E402

H2C_WORDS = 3


def build_case(seed, length=60, threads=2, stim=True):
    """(words, h2c, irq_mask, schedule) of a seed, as the co-simulation builds it."""
    _src, words, h2c, _uses = make_program(seed, length, ALL_OPS, H2C_WORDS, threads, stim)
    sched = make_schedule(seed, MAX_CYCLES) if stim else None
    return words, h2c, irq_mask_for(seed), sched


class ScalarLane:
    """A scalar Machine driven with VecISS.step()'s per-lane state machine,
    i.e. stimulus.iss_run_schedule(m, schedule, max_cycles) followed by
    m.run(post_cycles)."""

    def __init__(self, m, schedule, post_cycles=2, max_cycles=MAX_CYCLES):
        self.m = m
        self.sched = schedule or []
        self.i = 0
        self.post_cycles = post_cycles
        self.max_cycles = max_cycles
        self.state = RUN
        self.run_cycles = 0
        self.post = 0

    def tick(self):
        m = self.m
        if self.state == RUN:
            if m._all_started_halted():
                self.state = POST if self.post_cycles > 0 else DONE
                self.post = 0
            elif self.run_cycles >= self.max_cycles:
                self.state = TIMEOUT
        if self.state == RUN:
            s, n = self.sched, len(self.sched)
            while self.i < n and s[self.i][0] <= m.time:
                _, p, v = s[self.i]
                m.set_input(p, v)
                self.i += 1
            m.step_cycle()
            self.run_cycles += 1
        elif self.state == POST:
            m.step_cycle()
            self.post += 1
            if self.post >= self.post_cycles:
                self.state = DONE


def hashed_state(st):
    st = dict(st)
    ev = st.pop("pin_events")
    st["pin_hash"], st["pin_count"] = E.hash_events(ev)
    return st


def lockstep(seeds, threads=2, length=60, every=1, time0=1, max_cycles=MAX_CYCLES, out=print,
             cases=None, post_cycles=2):
    """Returns (n_divergent, n_checks, total_cycles)."""
    seeds = list(seeds)
    L = len(seeds)
    vec = VecISS(L, post_cycles=post_cycles, max_cycles=max_cycles)
    lanes = []
    for k, seed in enumerate(seeds):
        words, h2c, irq, sched = cases[k] if cases is not None else build_case(seed, length, threads)
        m = iss_machine(words, h2c, time0, threads, irq)
        vec.load(k, words, h2c, time0, threads, irq, sched)
        lanes.append(ScalarLane(m, sched, post_cycles, max_cycles))
    live = set(range(L))
    bad = set()
    for k, sl in enumerate(lanes):      # the start state: pins_prev and pins_tick as loaded are never read
        d = diff_snapshots(vec.snapshot(k), machine_snapshot(sl.m))
        if d:
            out(f"seed {seeds[k]}: DIVERGENCE at load: {len(d)} field(s)")
            for path, x, y in d[:20]:
                out(f"    {path}: vec={x} scalar={y}")
            bad.add(k)
            live.discard(k)
    checks = 0
    cyc = 0
    while live:
        vec.step(1)
        cyc += 1
        for k in sorted(live):
            sl = lanes[k]
            sl.tick()
            vstate = int(vec.state[k])
            fin = sl.state in (DONE, TIMEOUT)
            if vstate != sl.state:
                out(f"seed {seeds[k]}: cycle {cyc}: lane state vec={vstate} scalar={sl.state}")
                bad.add(k)
                live.discard(k)
                continue
            if fin or cyc % every == 0:
                a = vec.snapshot(k)
                b = machine_snapshot(sl.m)
                checks += 1
                if a != b:
                    d = diff_snapshots(a, b)
                    out(f"seed {seeds[k]}: DIVERGENCE at cycle {cyc} (TIME {b['time']}): {len(d)} field(s)")
                    for path, x, y in d[:20]:
                        out(f"    {path}: vec={x} scalar={y}")
                    bad.add(k)
                    live.discard(k)
                    continue
            if fin:
                live.discard(k)
                if sl.state == DONE:
                    rv = vec.result(k)
                    rs = hashed_state(iss_state(sl.m))
                    if rv != rs:
                        out(f"seed {seeds[k]}: result() differs from iss_state:")
                        for path, x, y in diff_snapshots(rv, rs)[:20]:
                            out(f"    {path}: vec={x} scalar={y}")
                        bad.add(k)
                else:
                    out(f"seed {seeds[k]}: TIMEOUT after {sl.run_cycles} cycles (both sides)")
    total = int(vec.cycles.sum())
    return len(bad), checks, total


def parse_seeds(s):
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def bench(L, steps=3000, threads=2, length=60, pool=256, time0=1, max_cycles=20_000, out=print, refill=True):
    """Throughput of VecISS alone: L lanes of make_program(seed, length,
    ALL_OPS, 3, threads, True) programs with their schedules (truncated at
    TIME time0 + max_cycles), finished lanes refilled from a pool of `pool`
    seeds. Returns lane-cycles per second of step() time (loads excluded)."""
    t = _time.time()
    cases = [build_case(s, length, threads) for s in range(1, pool + 1)]
    horizon = time0 + max_cycles
    cases = [(w, h, i, [e for e in sc if e[0] <= horizon]) for (w, h, i, sc) in cases]
    out(f"built {pool} programs in {_time.time() - t:.1f}s")
    vec = VecISS(L, max_cycles=max_cycles)
    nxt = 0
    for k in range(L):
        w, h, i, sc = cases[nxt % pool]
        vec.load(k, w, h, time0, threads, i, sc)
        nxt += 1
    t_step = t_load = 0.0
    done_lanes = 0
    c0 = int(vec.cycles.sum())
    lane_cycles = 0
    for _ in range(steps):
        a = _time.perf_counter()
        before = vec.cycles.copy()
        vec.step(1)
        b = _time.perf_counter()
        t_step += b - a
        lane_cycles += int((vec.cycles - before).sum())
        if refill:
            fin = [int(x) for x in ((vec.state == DONE) | (vec.state == TIMEOUT)).nonzero()[0]]
            for k in fin:
                w, h, i, sc = cases[nxt % pool]
                vec.load(k, w, h, time0, threads, i, sc)
                nxt += 1
            done_lanes += len(fin)
            t_load += _time.perf_counter() - b
    del c0
    rate = lane_cycles / t_step
    out(f"L={L}: {steps} steps, {lane_cycles} lane-cycles in {t_step:.2f}s step time "
        f"-> {rate / 1e6:.2f} M lane-cycles/s ({t_step / steps * 1e3:.2f} ms/step); "
        f"{done_lanes} lanes finished+reloaded, load time {t_load:.2f}s")
    return rate


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.iss_lockstep", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", default="1-16")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--time0", type=int, default=1)
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES)
    ap.add_argument("--bench", type=int, default=0, metavar="L", help="throughput only, L lanes")
    ap.add_argument("--steps", type=int, default=3000, help="--bench: cycles to step")
    ap.add_argument("--profile", action="store_true", help="--bench under cProfile")
    a = ap.parse_args(argv)
    if a.bench:
        if a.profile:
            import cProfile
            import pstats
            pr = cProfile.Profile()
            pr.enable()
            bench(a.bench, a.steps, a.threads, a.len, time0=a.time0)
            pr.disable()
            pstats.Stats(pr).sort_stats("tottime").print_stats(30)
        else:
            bench(a.bench, a.steps, a.threads, a.len, time0=a.time0)
        return 0
    seeds = parse_seeds(a.seeds)
    t = _time.time()
    nbad, checks, total = lockstep(seeds, a.threads, a.len, a.every, a.time0, a.max_cycles)
    print(f"lockstep: {len(seeds)} seeds (threads={a.threads}, len={a.len}), {total} lane-cycles, "
          f"{checks} snapshot checks, {nbad} divergent seed(s), {time_fmt(_time.time() - t)}")
    return 1 if nbad else 0


def time_fmt(s):
    return f"{s:.1f}s"


if __name__ == "__main__":
    sys.exit(main())
