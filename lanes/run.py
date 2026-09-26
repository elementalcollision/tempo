"""Lane-parallel co-simulation harness: random TEMPO programs, one per lane,
on the gate-level netlist and on the vectorised ISS, compared lane by lane
the way test/cosim/test_cosim.py compares one program.

    python -m lanes.run --seeds 1-10000 [--lanes 4096] [--netlist generic|signoff]
                        [--backend cpu|mlx] [--threads 2] [--len 60] [--h2c 3]
                        [--post 64] [--horizon 16384] [--workers N] [--out DIR] [--json FILE]

Per seed (test/cosim/common.py): make_program(seed, len, ALL_OPS, h2c,
threads, stim=True), the stimulus schedule of make_schedule(seed,
MAX_CYCLES) (events before --horizon; lanes.stim reproduces it exactly),
irq_mask_for(seed). Long-lived worker processes (lanes.pipeline) build each
seed's program and run it on their vectorised ISS (lanes.iss_vec, started as
cosim.common.iss_machine does at the calibrated start time, to the last HALT
plus 2 cycles as cosim.common.iss_run does), and hand over a packet: the
image, the boot waveform, the packed schedule and the ISS's readout vector
(lanes.readout).
The main process keeps the netlist lanes (--backend cpu: lanes.sim_cpu, numpy;
mlx: lanes.sim_mlx, Metal) full: each lane boots over the SPI host port,
runs until every started thread has halted plus --post cycles, and its
readout vector is compared with the ISS's. The compared fields are
cosim.common.COMPARE_KEYS, the pad edges as a per-lane (hash, count).

A lane that runs past the stimulus horizon is re-run at the end with the
whole schedule (scalar ISS, one CPU netlist lane). A mismatching seed is
saved as <out>/fail_seed<N>.s and re-run scalar for triage: cosim.common's
iss_run on the scalar ISS against one CPU netlist lane keeping its full edge
list, so the report names the first differing edge.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import inspect
import json
import os
import sys
import time

import numpy as np

from .paths import ROOT
from . import compare as cmp
from . import sim_cpu
from .jobs import inputs_digest, make_job, parse_seeds
from .readout import from_vector
from tools.tempo import asm, isa                                      # noqa: E402
from cosim.common import MAX_CYCLES, PROBE_SRC, calibrate, iss_run    # noqa: E402
from cosim.stimulus import make_schedule                               # noqa: E402

MN_NAMES = [d.mnemonic for d in isa.OPCODE_TABLE]
LIVE = (sim_cpu.BOOT, sim_cpu.RUN, sim_cpu.POST)
assert LIVE == tuple(range(sim_cpu.BOOT, sim_cpu.POST + 1))


def _live(st):
    """np.isin(st, LIVE) for the lane states (LIVE is the range BOOT..POST)."""
    return (st >= sim_cpu.BOOT) & (st <= sim_cpu.POST)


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


def scalar_pair(prog, job, time0, post=64, half=1):
    """Scalar re-run of one seed with the whole schedule and full edge lists:
    (iss state, netlist state or None, diffs)."""
    sch = make_schedule(job.seed, MAX_CYCLES)
    try:
        exp = cmp.from_iss_state(iss_run(job.words, job.h2c, time0, job.threads, sch, job.irq_mask))
    except AssertionError as e:                  # iss_run asserts that every started thread halted
        return None, None, [f"ISS did not halt within MAX_CYCLES ({e})"]
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=post, half=half, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    if nl.state[0] != sim_cpu.DONE:
        return exp, None, [f"netlist lane ended in {sim_cpu.STATE_NAMES[nl.state[0]]}"]
    got = nl.result(0)
    return exp, got, cmp.compare(exp, got)


def make_engine(prog, lanes, backend, post, max_cycles, half, K):
    if backend == "cpu":
        return sim_cpu.NetlistLanes(prog, lanes // 64, post_cycles=post, max_cycles=max_cycles, half=half)
    from . import sim_mlx
    return sim_mlx.MlxLanes(prog, lanes // 64, post_cycles=post, max_cycles=max_cycles, half=half, K=K,
                            horizon=max_cycles)


def _sum_timing(ts):
    """The workers' own time split (seconds summed over workers): building
    programs, stepping the vectorised ISS, waiting for seeds, waiting for the
    main process to take packets."""
    ts = [t for t in ts if t]
    if not ts:
        return {}
    out = {k: round(sum(t[k] for t in ts), 1) for k in ("total_s", "build_s", "iss_s", "wait_s", "put_s")}
    out["built"] = sum(t["built"] for t in ts)
    out["built_by_fastgen"] = sum(t.get("fastgen", 0) for t in ts)      # the rest came from gen.py (fallback)
    out["iss_engines"] = dict(collections.Counter(t.get("iss", "VecISS") for t in ts))   # workers by ISS
    out["iss_lanes"] = ts[0]["lanes"]
    out["build_ms_per_program"] = round(1e3 * out["build_s"] / max(out["built"], 1), 2)
    out["iss_ms_per_program"] = round(1e3 * out["iss_s"] / max(out["built"], 1), 2)
    return out


def _takes_net(fn):
    """Whether a sink's mismatched() takes the third argument (net)."""
    try:
        inspect.signature(fn).bind(None, None, None)
    except (TypeError, ValueError):              # ValueError: no signature to inspect; call it the old way
        return False
    return True


class Stream:
    """The harness loop: keeps the netlist lanes full with the Supply's packets
    and settles every seed exactly once, calling

        sink.matched(p)              the lane's readout vector equals the ISS's
        sink.mismatched(p, diffs, net)  it does not (diffs: lanes.compare.compare);
                                     net, what a classifier needs to work from the
                                     lane instead of re-running it: {"vec": the
                                     lane's readout vector (a copy), "threads",
                                     "cycles": the lane's cycles from its load to
                                     DONE, "inputs": jobs.inputs_digest of the
                                     image, boot waveform and packed schedule
                                     the lane was given (the Packet's; an
                                     engine that loads a lane wrongly is not
                                     seen here)}. A sink whose mismatched()
                                     takes only (p, diffs), or whose
                                     wants_net is false, is called that way
                                     (net is not built).
        sink.long(p)                 the ISS ran past the stimulus horizon (never loaded)
        sink.net_timeout(p)          the netlist lane did (TIMEOUT)
        sink.error(seed, message)    the program could not be built
        sink.digest(seed, digest)    the readout vector's 8-byte digest (digests=True)
        sink.tick()                  once per loop iteration, if the sink has it

    and accumulating the run's statistics: netlist time and lane-cycles, the
    ISS's lane-cycles, and the workers' coverage, category counts and timing
    (their final "cov" packets).

    Free lanes are loaded in one eng.load_many call per iteration (exactly
    the per-lane load_arrays calls in lane order, batched); LANES_LOAD_MANY=0
    in the environment loads them one by one instead (A/B runs)."""

    def __init__(self, eng, supply, step, total=None, digests=False):
        self.eng, self.supply, self.step, self.total, self.digests = eng, supply, step, total, digests
        self.load_many = os.environ.get("LANES_LOAD_MANY", "1") != "0" and hasattr(eng, "load_many")
        self.L = eng.L
        self.useful = 0              # lane-cycles of live lanes
        self.net_time = 0.0
        self.net_cycles = 0          # cycles stepped (all lanes)
        self.idle_wait = 0.0
        self.iss_cycles = 0
        self.uses_total, self.static_total = collections.Counter(), collections.Counter()
        self.cov = {"retired": None, "blocked": None, "mnemonics": None}
        self.worker_timing = []
        self.n_settled = self.n_matched = self.n_mismatched = 0

    def _take(self, pks, queue, sink):
        for p in pks:
            if p.iss_status == "cov":            # a worker's coverage, timing and category totals at its end
                self.worker_timing.append(p.cov.get("timing"))
                self.uses_total.update(p.cov.get("uses", {}))
                self.static_total.update(p.cov.get("static", {}))
                self.cov["mnemonics"] = p.cov["mnemonics"]
                for k in ("retired", "blocked"):
                    self.cov[k] = p.cov[k] if self.cov[k] is None else self.cov[k] + p.cov[k]
                continue
            if p.iss_status == "error":
                self.n_settled += 1
                print(f"seed {p.seed}: ERROR building the program: {p.error}", flush=True)
                sink.error(p.seed, p.error)
                continue
            self.iss_cycles += p.iss_cycles
            if p.iss_status != "done":
                self.n_settled += 1
                sink.long(p)
            else:
                queue.append(p)

    def run(self, sink, t_start):
        eng, supply, step, L = self.eng, self.supply, self.step, self.L
        tick = getattr(sink, "tick", None)
        net_arg = _takes_net(sink.mismatched) and getattr(sink, "wants_net", True)
        queue = collections.deque()
        lane_pk = [None] * L
        held = np.zeros(L, bool)         # lane_pk[i] is not None
        exhausted = False
        last_report = time.perf_counter()
        while True:
            if tick is not None:
                tick()
            busy = _live(eng.state)
            # stock the queue: block only when every lane is idle
            while not exhausted and len(queue) < L // 2 + 1:
                w0 = time.perf_counter()
                # with nothing to run, wait for packets, but only a second at a time: the sink's tick
                # (a sweep collecting classifications) must go on, and with seeds handed out on the fly
                # (lanes.fleet) new ones may be waiting on exactly that
                items = supply.get(block=not busy.any() and not queue, timeout=1.0)
                if not busy.any():
                    self.idle_wait += time.perf_counter() - w0
                if items is None:
                    exhausted = True
                    break
                if not items:
                    break
                self._take(items, queue, sink)
            # the free lanes in lane order, each taking the next packet in the queue
            free = np.flatnonzero(~busy & ~held)[:len(queue)]
            if len(free):
                pks = [queue.popleft() for _ in range(len(free))]
                if self.load_many:
                    eng.load_many(free, pks)
                else:
                    for lane, p in zip(free.tolist(), pks):
                        eng.load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed)
                for lane, p in zip(free.tolist(), pks):
                    lane_pk[lane] = p
                held[free] = True
            busy = _live(eng.state)
            if not busy.any():
                if exhausted and not queue:
                    break
                continue
            c0 = eng.cycle.copy()
            t0 = time.perf_counter()
            eng.step(step)
            self.net_time += time.perf_counter() - t0
            self.net_cycles += step
            self.useful += int((eng.cycle - c0).sum())
            # harvest
            st = eng.state
            fin = np.flatnonzero(((st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT)) & held).tolist()
            if fin:
                st_fin = st[fin].tolist()
                done = [i for i, s in zip(fin, st_fin) if s == sim_cpu.DONE]
                for i, s in zip(fin, st_fin):
                    if s == sim_cpu.TIMEOUT:
                        sink.net_timeout(lane_pk[i])
                if done:
                    vec = eng.result_vectors(done)
                    if self.digests:
                        for i, row in zip(done, vec):
                            sink.digest(lane_pk[i].seed, hashlib.blake2b(row.tobytes(), digest_size=8).digest())
                    iss = np.stack([lane_pk[i].iss for i in done])
                    ok = (vec == iss).all(axis=1).tolist()
                    cyc = None
                    for k, i in enumerate(done):
                        p = lane_pk[i]
                        if ok[k]:
                            self.n_matched += 1
                            sink.matched(p)
                        else:
                            diffs = cmp.compare(from_vector(iss[k], p.threads), from_vector(vec[k], p.threads))
                            self.n_mismatched += 1
                            print(f"seed {p.seed}: MISMATCH " + "; ".join(diffs), flush=True)
                            if not net_arg:
                                sink.mismatched(p, diffs)
                                continue
                            if cyc is None:              # a DONE lane's cycle count stays as it was at DONE
                                cyc = np.asarray(eng.cycle)
                            sink.mismatched(p, diffs, {"vec": vec[k].copy(), "threads": p.threads,
                                                       "cycles": int(cyc[i]),
                                                       "inputs": inputs_digest(p.words, p.wave, p.sch)})
                for i in fin:
                    lane_pk[i] = None
                held[fin] = False
                self.n_settled += len(fin)
            now = time.perf_counter()
            if now - last_report > 30:
                last_report = now
                el = now - t_start
                print(f"  {self.n_settled}" + (f"/{self.total}" if self.total else "")
                      + f" seeds, {self.n_matched} match, {self.n_mismatched} mismatch; "
                      f"netlist {self.useful / max(self.net_time, 1e-9) / 1e6:.1f} M lane-cycles/s "
                      f"({self.useful / max(self.net_cycles * L, 1):.0%} of lanes busy), "
                      f"{self.n_settled / el:.0f} programs/s", flush=True)


class _Collect:
    """run.main's sink: the lists its summary is built from."""

    def __init__(self):
        self.matched_n, self.mismatched_l, self.long_pk, self.net_timeouts, self.errors = 0, [], [], [], []
        self.digests = {}

    def matched(self, p):
        self.matched_n += 1

    def mismatched(self, p, diffs):              # no net: run.main re-runs its mismatches on the CPU
        self.mismatched_l.append((p.seed, diffs))

    def long(self, p):
        self.long_pk.append(p)

    def net_timeout(self, p):
        self.net_timeouts.append(p)

    def error(self, seed, message):
        self.errors.append((seed, message))

    def digest(self, seed, d):
        self.digests[seed] = d


def stream_stats(stream, wall, n_seeds):
    """The run's throughput, the workers' timing, category counts and ISS
    coverage, as run.main's summary (and lanes.sweep's report) records them."""
    L = stream.L
    useful, net_time = stream.useful, stream.net_time
    cov = stream.cov
    coverage = {}
    if cov["mnemonics"] is not None:
        for i, mn in enumerate(cov["mnemonics"]):
            r0, r1 = int(cov["retired"][2 * i]), int(cov["retired"][2 * i + 1])
            coverage[mn] = {"static": stream.static_total.get(mn, 0), "retired_t0": r0, "retired_t1": r1,
                            "blocked": int(cov["blocked"][i])}
    return {
        "wall_s": round(wall, 1), "programs_per_s": round(n_seeds / wall, 1),
        "netlist_s": round(net_time, 1), "netlist_useful_lane_cycles": useful,
        "netlist_lane_cycles_per_s": round(useful / max(net_time, 1e-9)),
        "netlist_raw_lane_cycles_per_s": round(stream.net_cycles * L / max(net_time, 1e-9)),
        "lane_utilisation": round(useful / max(stream.net_cycles * L, 1), 3),
        "main_waiting_for_workers_s": round(stream.idle_wait, 1),
        "iss_lane_cycles": stream.iss_cycles,
        "workers_timing": _sum_timing(stream.worker_timing),
        "categories": dict(sorted(stream.uses_total.items())),
        "never_in_programs": [m for m in MN_NAMES if not stream.static_total.get(m)],
        "never_retired": [m for m in MN_NAMES
                          if coverage and not (coverage[m]["retired_t0"] + coverage[m]["retired_t1"])],
        "coverage": coverage,
    }


def print_stream_stats(st, a):
    """The lines run.main prints after its verdict line, from stream_stats."""
    wt = st["workers_timing"]
    if wt:
        engines = ", ".join(f"{n} {e}" for e, n in sorted(wt.get("iss_engines", {}).items()))
        print(f"workers ({a.workers} x {wt['iss_lanes']} ISS lanes; {engines}): {wt['build_ms_per_program']} ms "
              f"building and {wt['iss_ms_per_program']} ms of ISS per program; of {wt['total_s']} worker-s, "
              f"{wt['build_s']} building, {wt['iss_s']} ISS, {wt['wait_s']} waiting for seeds, "
              f"{wt['put_s']} waiting for the main process")
    print(f"netlist ({a.netlist}, {a.backend}, {a.lanes} lanes): {st['netlist_useful_lane_cycles']:,} useful lane-cycles "
          f"in {st['netlist_s']:.1f} s = {st['netlist_lane_cycles_per_s'] / 1e6:.2f} M lane-cycles/s "
          f"({st['lane_utilisation']:.0%} of lane-cycles useful; raw {st['netlist_raw_lane_cycles_per_s'] / 1e6:.2f} M); "
          f"ISS {st['iss_lane_cycles']:,} lane-cycles in the workers")
    print("category counts over all seeds: " + ", ".join(f"{k}={v}" for k, v in st["categories"].items()))
    if st["never_in_programs"]:
        print("mnemonics in no program: " + ", ".join(st["never_in_programs"]))
    coverage = st["coverage"]
    if coverage:
        ret = sum(v["retired_t0"] + v["retired_t1"] for v in coverage.values())
        print(f"ISS coverage: {ret:,} instructions retired; never retired: "
              + (", ".join(st["never_retired"]) or "none") + "; blocked attempts: "
              + ", ".join(f"{m}={v['blocked']}" for m, v in coverage.items() if v["blocked"]))


class sigterm_as_exit:
    """SIGTERM (a plain kill) raises SystemExit in the main thread, so the
    cleanup of an exception runs (workers stopped, reports written) instead of
    the process vanishing and leaving its workers behind."""

    def __enter__(self):
        import signal
        import threading
        self.old = None
        if threading.current_thread() is threading.main_thread():
            def term(signum, frame):
                raise SystemExit(128 + signum)
            self.old = signal.signal(signal.SIGTERM, term)
        return self

    def __exit__(self, et, e, tb):
        import signal
        if self.old is not None:
            signal.signal(signal.SIGTERM, self.old)
        return False


class aborting:
    """Around a run: any exception (or SIGTERM, under sigterm_as_exit) stops
    the program supply's workers before it propagates, so nothing is left
    running or hanging at exit."""

    def __init__(self, supply):
        self.supply = supply

    def __enter__(self):
        return self

    def __exit__(self, et, e, tb):
        if et is not None:
            print(f"aborting ({et.__name__}): stopping the program supply", flush=True)
            self.supply.terminate()
        return False


# the default ISS lanes per worker at most. For VecISS (the fallback) 8,192 amortizes a cycle's fixed cost
# over twice the lanes of 4,096 (a million-seed sweep on the mini 168 s against 173-182 s, ~40 MB more per
# worker); fastiss's cost per program does not depend on the lane count (0.040 ms of ISS at 1,024 lanes,
# 0.041 at 8,192: lanes/README.md), so the default is chosen for VecISS
ISS_LANES_MAX = 8192


def add_harness_args(ap):
    """The options run.main and lanes.sweep share."""
    ap.add_argument("--lanes", type=int, default=4096, help="netlist lanes (multiple of 64)")
    ap.add_argument("--netlist", default="generic", choices=["generic", "signoff", "retrace"])
    ap.add_argument("--backend", default="cpu", choices=["cpu", "mlx"])
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--post", type=int, default=64, help="netlist cycles recorded after the last HALT")
    ap.add_argument("--horizon", type=int, default=16384, help="stimulus events kept per lane (TIME < horizon)")
    ap.add_argument("--half", type=int, default=1, help="SCK half period in core clocks")
    ap.add_argument("--step", type=int, default=None, help="netlist cycles between refills (default 64 cpu, 256 mlx)")
    ap.add_argument("--chunk", type=int, default=256, help="seeds per worker request")
    ap.add_argument("--iss-lanes", type=int, default=None,
                    help=f"ISS lanes per worker, fastiss or VecISS (default: seeds / (3 x workers), "
                         f"256..{ISS_LANES_MAX}: VecISS amortizes a fixed cost per cycle over them, fastiss has none)")
    ap.add_argument("--iss-step", type=int, default=16, help="ISS cycles between refills in a worker")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--nice", type=int, default=0,
                    help="niceness of the supply workers (and a sweep's classification processes): above 0 "
                         "the main loop that drives the netlist gets the CPU first")


def start(a, seeds):
    """Load the netlist, calibrate the start phase, build the netlist engine and
    start the program supply for `seeds`: (prog, time0, eng, supply, step)."""
    from .netlist import load_program
    from .pipeline import Supply
    if a.lanes < 64 or a.lanes % 64:
        raise SystemExit("--lanes must be a positive multiple of 64")
    step = a.step or (256 if a.backend == "mlx" else 64)
    if os.nice(0) > 0:          # zsh runs "&" jobs at nice 5 (BG_NICE): throughput suffers on a busy machine
        print(f"warning: running at nice {os.nice(0)}; the main loop and the workers lose the CPU to other "
              "programs (zsh: setopt NO_BG_NICE, or start the job from bash)", flush=True)
    prog = load_program(a.netlist)
    time0, probe = calibrate_start(prog, a.half)
    print(f"netlist {a.netlist} (sources {prog.stats['source_digest'][:16]}): {prog.stats['gates']} gates, "
          f"{prog.stats['flops']} flops, "
          f"{prog.stats['levels']} levels; start-phase probe {tuple(probe)} -> ISS align_start({time0}); "
          f"{a.backend}, {a.lanes} lanes, {a.workers} workers", flush=True)
    eng = make_engine(prog, a.lanes, a.backend, a.post, a.horizon, a.half, step)
    n = len(seeds) if hasattr(seeds, "__len__") else None             # a SeedSource may not know
    iss_lanes = a.iss_lanes or (ISS_LANES_MAX if n is None else int(min(ISS_LANES_MAX, max(256, n // (3 * a.workers)))))
    cfg = {"iss_lanes": iss_lanes, "horizon": a.horizon, "len": a.len, "h2c": a.h2c, "threads": a.threads,
           "half": a.half, "time0": time0, "iss_step": a.iss_step, "nice": a.nice}
    supply = Supply(seeds, cfg, a.workers, chunk=a.chunk)
    return prog, time0, eng, supply, step


def main(argv=None):
    with sigterm_as_exit():
        return _main(argv)


def _main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.run", description=__doc__.split("\n\n")[0])
    ap.add_argument("--seeds", default="1-64")
    add_harness_args(ap)
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "run.noindex"))    # .noindex: Spotlight skips it
    ap.add_argument("--triage", type=int, default=20, help="mismatching seeds re-run scalar (0: none)")
    ap.add_argument("--json", default=None, help="write the summary as JSON here")
    ap.add_argument("--save-vectors", default=None,
                    help="write every seed's netlist readout-vector digest here (.npz), to compare netlists")
    a = ap.parse_args(argv)
    if a.lanes < 64 or a.lanes % 64:
        ap.error("--lanes must be a positive multiple of 64")

    seeds = parse_seeds(a.seeds)
    os.makedirs(a.out, exist_ok=True)
    t_start = time.perf_counter()
    prog, time0, eng, supply, step = start(a, seeds)
    L = eng.L
    sink = _Collect()
    stream = Stream(eng, supply, step, total=len(seeds), digests=bool(a.save_vectors))
    with aborting(supply):
        stream.run(sink, t_start)
    supply.close()
    matched, mismatched, long_pk, net_timeouts, errors = (sink.matched_n, sink.mismatched_l, sink.long_pk,
                                                           sink.net_timeouts, sink.errors)
    digests = sink.digests
    # every seed settles exactly once; short only if a supply worker died (supply.dead)
    unsettled = len(seeds) - (matched + len(mismatched) + len(long_pk) + len(net_timeouts) + len(errors))
    if unsettled:
        print(f"{unsettled} seeds never settled: program supply workers died {supply.dead}", flush=True)

    # the lanes that ran past the stimulus horizon (either side): the whole schedule, scalar
    long_all = long_pk + net_timeouts
    if long_all:
        print(f"{len(long_all)} seeds ran past the stimulus horizon {a.horizon}: re-running them scalar "
              "with the whole schedule", flush=True)
    for p in long_all:
        job = make_job((p.seed, a.len, a.h2c, a.threads, None))
        _, got, diffs = scalar_pair(prog, job, time0, a.post, a.half)
        if a.save_vectors:
            from .readout import to_vector
            row = to_vector(got, job.threads) if got is not None else np.full(1, 0xFFFFFFFF, np.uint32)
            digests[p.seed] = hashlib.blake2b(row.tobytes(), digest_size=8).digest()
        if diffs:
            mismatched.append((p.seed, diffs))
        else:
            matched += 1
    wall = time.perf_counter() - t_start

    triaged = {}
    for seed, diffs in mismatched:
        job = make_job((seed, a.len, a.h2c, a.threads, None))
        with open(os.path.join(a.out, f"fail_seed{seed}.s"), "w") as f:
            f.write(job.src)
        if len(triaged) < a.triage:
            _, _, td = scalar_pair(prog, job, time0, a.post, a.half)
            triaged[seed] = td
            print(f"triage seed {seed}: " + ("; ".join(td) if td else "no difference on the scalar re-run"),
                  flush=True)

    summary = {
        "seeds": len(seeds), "matched": matched, "mismatched": [s for s, _ in mismatched],
        "long": [p.seed for p in long_all],
        "netlist": a.netlist, "netlist_digest": prog.stats["source_digest"], "netlist_sources": prog.stats["sources"],
        "backend": a.backend, "lanes": L, "threads": a.threads, "len": a.len,
        "post": a.post, "horizon": a.horizon, "half": a.half, "time0": time0, "workers": a.workers, "h2c": a.h2c,
        "errors": [{"seed": s, "error": e} for s, e in errors],
        **stream_stats(stream, wall, len(seeds)),
        "diffs": {s: d for s, d in mismatched}, "triage": triaged,
    }
    if unsettled:
        summary["unsettled"] = unsettled
        summary["dead_workers"] = supply.dead
    print(f"\n{matched}/{len(seeds)} seeds match, {len(mismatched)} mismatch"
          + (f" ({', '.join(str(s) for s, _ in mismatched[:30])})" if mismatched else "")
          + f"; wall {wall:.1f} s, {len(seeds) / wall:.1f} programs/s")
    print_stream_stats(summary, a)
    if a.save_vectors:
        ks = np.array(sorted(digests), dtype=np.int64)
        np.savez_compressed(a.save_vectors, seeds=ks,
                            digests=np.frombuffer(b"".join(digests[k] for k in ks), dtype=np.uint64),
                            long=np.array(sorted(p.seed for p in long_all), dtype=np.int64),
                            errors=np.array(sorted(s for s, _ in errors), dtype=np.int64))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(summary, f, indent=1, default=str)
    if errors:
        print(f"{len(errors)} seeds could not be built: {[s for s, _ in errors][:20]}")
    # 2: some seed could not be run at all; 1: mismatches; 0: every seed matches
    return 2 if (errors or unsettled) else (1 if mismatched else 0)


if __name__ == "__main__":
    sys.exit(main())
