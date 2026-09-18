"""Lane-parallel co-simulation harness: random TEMPO programs, one per lane,
on the gate-level netlist and on the vectorised ISS, compared lane by lane
the way test/cosim/test_cosim.py compares one program.

    python -m lanes.run --seeds 1-10000 [--lanes 4096] [--netlist generic|signoff]
                        [--backend cpu|mlx] [--threads 2] [--len 60] [--h2c 3]
                        [--post 64] [--horizon 16384] [--workers 8] [--out DIR]

Per seed (test/cosim/common.py): make_program(seed, len, ALL_OPS, h2c,
threads, stim=True), the stimulus schedule make_schedule(seed, MAX_CYCLES)
(events before --horizon; a lane that runs past the horizon is re-run with
the whole schedule at the end), irq_mask_for(seed). The netlist lanes boot
over the SPI host port (lanes.host) and run until every started thread has
halted plus --post cycles; the ISS lanes start as cosim.common.iss_machine
does at the calibrated start time and run to the halt plus 2 cycles, as
cosim.common.iss_run does. The compared keys are cosim.common.COMPARE_KEYS,
the pad edges as a per-lane (hash, count) (lanes.events).

A mismatching seed is saved as <out>/fail_seed<N>.s and re-run scalar for
triage: cosim.common.iss_run on the scalar ISS against one netlist lane
keeping its full edge list, so the report names the first differing edge.
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing as mp
import os
import sys
import time

import numpy as np

from .paths import ROOT
from . import compare as cmp
from . import sim_cpu

from .jobs import Job, make_job, parse_seeds                           # noqa: F401
from tools.tempo import asm, isa                                      # noqa: E402
from cosim.common import MAX_CYCLES, PROBE_SRC, calibrate, iss_run    # noqa: E402
from cosim.stimulus import make_schedule                               # noqa: E402

MN_NAMES = [d.mnemonic for d in isa.OPCODE_TABLE]


# ==========================================================================
# engines: a lane pool with refill
# ==========================================================================

class NetlistEngine:
    """The compiled netlist on the CPU (lanes.sim_cpu) or the GPU (lanes.sim_mlx)."""

    def __init__(self, prog, lanes, backend="cpu", post=64, max_cycles=MAX_CYCLES, half=1):
        W = lanes // 64
        if backend == "cpu":
            self.sim = sim_cpu.NetlistLanes(prog, W, post_cycles=post, max_cycles=max_cycles, half=half)
        else:
            from . import sim_mlx
            self.sim = sim_mlx.MlxLanes(prog, W, post_cycles=post, max_cycles=max_cycles, half=half)
        self.L = self.sim.L
        self.jobs = [None] * self.L
        self.lane_cycles = 0
        self.busy_time = 0.0

    def free_lanes(self):
        st = self.sim.state
        return [int(i) for i in np.nonzero((st == sim_cpu.IDLE) | (st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT))[0]
                if self.jobs[i] is None]

    def feed(self, lane, job):
        self.jobs[lane] = job
        self.sim.load(lane, job.words, job.h2c, job.threads, job.irq_mask, job.schedule, tag=job.seed)

    def step(self, n):
        t = time.perf_counter()
        before = self.sim.cycle.copy()
        self.sim.step(n)
        self.lane_cycles += int((self.sim.cycle - before).sum())
        self.busy_time += time.perf_counter() - t

    def harvest(self):
        out = []
        st = self.sim.state
        for i in np.nonzero((st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT))[0]:
            i = int(i)
            job = self.jobs[i]
            if job is None:
                continue
            if st[i] == sim_cpu.DONE:
                res = self.sim.result(i)
                res["_time"] = int(self.sim.t[i])
                res["_cycles"] = int(self.sim.cycle[i])
            else:
                res = {"_timeout": True, "_time": int(self.sim.t[i]), "_cycles": int(self.sim.cycle[i])}
            out.append((job, res))
            self.jobs[i] = None
        return out

    def busy(self):
        return any(j is not None for j in self.jobs)


class IssEngine:
    """The vectorised ISS (lanes.iss_vec)."""

    def __init__(self, lanes, time0, max_cycles=MAX_CYCLES):
        from . import iss_vec
        self.iv = iss_vec
        self.sim = iss_vec.VecISS(lanes, post_cycles=2, max_cycles=max_cycles)
        self.L = lanes
        self.time0 = time0
        self.jobs = [None] * lanes
        self.lane_cycles = 0
        self.busy_time = 0.0

    def free_lanes(self):
        return [i for i in range(self.L) if self.jobs[i] is None]

    def feed(self, lane, job):
        self.jobs[lane] = job
        self.sim.load(lane, job.words, job.h2c, self.time0, job.threads, job.irq_mask, job.schedule)

    def step(self, n):
        t = time.perf_counter()
        before = self.sim.cycles.copy()
        self.sim.step(n)
        self.lane_cycles += int((self.sim.cycles - before).sum())
        self.busy_time += time.perf_counter() - t

    def harvest(self):
        out = []
        st = self.sim.state
        for i in np.nonzero((st == self.iv.DONE) | (st == self.iv.TIMEOUT))[0]:
            i = int(i)
            job = self.jobs[i]
            if job is None:
                continue
            if st[i] == self.iv.DONE:
                res = self.sim.result(i)
                res["_time"] = int(self.sim.time[i])
            else:
                res = {"_timeout": True, "_time": int(self.sim.time[i])}
            out.append((job, res))
            self.jobs[i] = None
            st[i] = self.iv.IDLE
        return out

    def busy(self):
        return any(j is not None for j in self.jobs)


# ==========================================================================
# calibration and triage
# ==========================================================================

def calibrate_start(prog, half=1):
    """Run PROBE_SRC on one netlist lane; the ISS start time that reproduces it."""
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=2, half=half)
    nl.load(0, asm.assemble(PROBE_SRC), [], 1, 0)
    nl.run_until_done(20_000)
    probe = nl.regs(0, 0)[:3]
    t0 = calibrate(probe)
    if t0 is None:
        raise RuntimeError(f"no ISS start time reproduces the netlist probe {probe}")
    return t0, probe


def triage(prog, job, time0, post=64, half=1):
    """Scalar re-run of one seed with full edge lists on both sides."""
    sch = make_schedule(job.seed, MAX_CYCLES)
    exp = cmp.from_iss_state(iss_run(job.words, job.h2c, time0, job.threads, sch, job.irq_mask))
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=post, half=half, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    if nl.state[0] != sim_cpu.DONE:
        return exp, None, [f"netlist lane ended in {sim_cpu.STATE_NAMES[nl.state[0]]}"]
    got = nl.result(0)
    return exp, got, cmp.compare(exp, got)


# ==========================================================================
# the run
# ==========================================================================

def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.run", description=__doc__.split("\n\n")[0])
    ap.add_argument("--seeds", default="1-64")
    ap.add_argument("--lanes", type=int, default=4096, help="netlist lanes (multiple of 64)")
    ap.add_argument("--iss-lanes", type=int, default=None, help="ISS lanes (default: --lanes)")
    ap.add_argument("--netlist", default="generic", choices=["generic", "signoff"])
    ap.add_argument("--backend", default="cpu", choices=["cpu", "mlx"])
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--post", type=int, default=64, help="netlist cycles recorded after the last HALT")
    ap.add_argument("--horizon", type=int, default=16384, help="stimulus events kept per lane (TIME < horizon)")
    ap.add_argument("--half", type=int, default=1, help="SCK half period in core clocks")
    ap.add_argument("--chunk", type=int, default=64, help="netlist cycles per scheduling step")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "run"))
    ap.add_argument("--no-triage", action="store_true")
    ap.add_argument("--json", default=None, help="write the summary as JSON here")
    a = ap.parse_args(argv)

    seeds = parse_seeds(a.seeds)
    os.makedirs(a.out, exist_ok=True)
    from .netlist import load_program
    t_start = time.perf_counter()
    prog = load_program(a.netlist)
    time0, probe = calibrate_start(prog, a.half)
    print(f"netlist {a.netlist}: {prog.stats['gates']} gates, {prog.stats['flops']} flops, "
          f"{prog.stats['levels']} levels; start-phase probe {tuple(probe)} -> ISS align_start({time0})", flush=True)

    max_cyc = a.horizon
    net = NetlistEngine(prog, a.lanes, a.backend, a.post, max_cyc, a.half)
    iss = IssEngine(a.iss_lanes or a.lanes, time0, max_cyc)

    ctx = mp.get_context("spawn")
    pool = ctx.Pool(a.workers) if a.workers > 1 else None
    jobargs = [(s, a.len, a.h2c, a.threads, a.horizon) for s in seeds]
    it = pool.imap(make_job, jobargs, chunksize=16) if pool else map(make_job, jobargs)

    net_q = collections.deque()      # jobs waiting for a netlist lane
    iss_q = collections.deque()
    got_iss, got_net = {}, {}
    jobs = {}
    matched, mismatched, long_jobs, timeouts = 0, [], [], []
    uses_total, static_total = collections.Counter(), collections.Counter()
    n_done = 0
    exhausted = False
    last_report = time.perf_counter()
    iss_lead = 2 * iss.L

    def pull(n):
        nonlocal exhausted
        k = 0
        while k < n and not exhausted:
            try:
                job = next(it)
            except StopIteration:
                exhausted = True
                break
            jobs[job.seed] = job
            net_q.append(job)
            iss_q.append(job)
            uses_total.update(job.uses)
            static_total.update(job.static)
            k += 1

    def settle(seed):
        nonlocal matched, n_done
        if seed not in got_iss or seed not in got_net:
            return
        job = jobs.pop(seed)
        e, g = got_iss.pop(seed), got_net.pop(seed)
        n_done += 1
        if e.get("_timeout") or g.get("_timeout"):
            if max(e.get("_time", 0), g.get("_time", 0)) >= a.horizon - 16:
                long_jobs.append(job)            # re-run with the whole schedule
            else:
                timeouts.append((seed, e.get("_timeout", False), g.get("_timeout", False)))
            return
        diffs = cmp.compare(e, g)
        if diffs:
            mismatched.append((job, diffs))
            with open(os.path.join(a.out, f"fail_seed{seed}.s"), "w") as f:
                f.write(job.src)
            print(f"seed {seed}: MISMATCH " + "; ".join(diffs), flush=True)
        else:
            matched += 1

    while True:
        # refill
        free_n = net.free_lanes()
        free_i = iss.free_lanes()
        need = max(len(free_n) - len(net_q), 0)
        if len(iss_q) < len(free_i):
            need = max(need, len(free_i) - len(iss_q))
        if need:
            pull(need)
        for lane in free_n:
            if not net_q:
                break
            net.feed(lane, net_q.popleft())
        # the ISS may run ahead of the netlist by at most iss_lead programs
        for lane in free_i:
            if not iss_q or len(got_iss) >= iss_lead:
                break
            iss.feed(lane, iss_q.popleft())
        if not net.busy() and not iss.busy() and exhausted and not net_q and not iss_q:
            break
        if net.busy():
            net.step(a.chunk)
        if iss.busy():
            iss.step(a.chunk)
        for job, res in net.harvest():
            got_net[job.seed] = res
            settle(job.seed)
        for job, res in iss.harvest():
            got_iss[job.seed] = res
            settle(job.seed)
        now = time.perf_counter()
        if now - last_report > 30:
            last_report = now
            el = now - t_start
            print(f"  {n_done}/{len(seeds)} seeds, {matched} match, {len(mismatched)} mismatch; "
                  f"netlist {net.lane_cycles / max(net.busy_time, 1e-9) / 1e6:.2f} M lane-cycles/s, "
                  f"ISS {iss.lane_cycles / max(iss.busy_time, 1e-9) / 1e6:.2f} M lane-cycles/s, "
                  f"{n_done / el:.0f} programs/s", flush=True)

    # lanes that ran past the stimulus horizon: again, with the whole schedule
    if long_jobs:
        print(f"{len(long_jobs)} seeds ran past the stimulus horizon {a.horizon}: re-running with the whole schedule", flush=True)
        for job in long_jobs:
            job.schedule = make_schedule(job.seed, MAX_CYCLES)
            e = cmp.from_iss_state(iss_run(job.words, job.h2c, time0, job.threads, job.schedule, job.irq_mask))
            nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=a.post, half=a.half)
            nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, job.schedule)
            nl.run_until_done()
            g = nl.result(0) if nl.state[0] == sim_cpu.DONE else None
            diffs = cmp.compare(e, g) if g else ["netlist lane did not finish"]
            if diffs:
                mismatched.append((job, diffs))
                with open(os.path.join(a.out, f"fail_seed{job.seed}.s"), "w") as f:
                    f.write(job.src)
            else:
                matched += 1

    if pool:
        pool.close()
    wall = time.perf_counter() - t_start

    triaged = {}
    if mismatched and not a.no_triage:
        for job, diffs in mismatched[:20]:
            _, _, td = triage(prog, job, time0, a.post, a.half)
            triaged[job.seed] = td
            print(f"triage seed {job.seed}: " + ("; ".join(td) if td else "no difference on the scalar re-run"), flush=True)

    summary = {
        "seeds": len(seeds), "matched": matched, "mismatched": [j.seed for j, _ in mismatched],
        "timeouts": timeouts, "long": [j.seed for j in long_jobs],
        "netlist": a.netlist, "backend": a.backend, "lanes": a.lanes, "threads": a.threads, "len": a.len,
        "post": a.post, "horizon": a.horizon, "half": a.half, "time0": time0,
        "wall_s": round(wall, 1),
        "netlist_lane_cycles": net.lane_cycles, "netlist_s": round(net.busy_time, 1),
        "netlist_lane_cycles_per_s": round(net.lane_cycles / max(net.busy_time, 1e-9)),
        "iss_lane_cycles": iss.lane_cycles, "iss_s": round(iss.busy_time, 1),
        "iss_lane_cycles_per_s": round(iss.lane_cycles / max(iss.busy_time, 1e-9)),
        "programs_per_s": round(len(seeds) / wall, 1),
        "categories": dict(sorted(uses_total.items())),
        "never_in_programs": [m for m in MN_NAMES if not static_total.get(m)],
        "diffs": {j.seed: d for j, d in mismatched}, "triage": triaged,
    }
    print(f"\n{matched}/{len(seeds)} seeds match, {len(mismatched)} mismatch"
          + (f" ({', '.join(str(j.seed) for j, _ in mismatched[:20])})" if mismatched else "")
          + (f", {len(timeouts)} timeouts" if timeouts else "") + f"; wall {wall:.1f} s, {len(seeds) / wall:.1f} programs/s")
    print(f"netlist ({a.backend}, {a.lanes} lanes): {net.lane_cycles:,} lane-cycles in {net.busy_time:.1f} s = "
          f"{summary['netlist_lane_cycles_per_s'] / 1e6:.2f} M lane-cycles/s")
    print(f"ISS ({iss.L} lanes): {iss.lane_cycles:,} lane-cycles in {iss.busy_time:.1f} s = "
          f"{summary['iss_lane_cycles_per_s'] / 1e6:.2f} M lane-cycles/s")
    print("category counts over all seeds: " + ", ".join(f"{k}={v}" for k, v in sorted(uses_total.items())))
    if summary["never_in_programs"]:
        print("mnemonics in no program: " + ", ".join(summary["never_in_programs"]))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(summary, f, indent=1, default=str)
    return 0 if not mismatched and not timeouts else 1


if __name__ == "__main__":
    sys.exit(main())
