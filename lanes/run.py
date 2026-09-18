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
import json
import os
import sys
import time

import numpy as np

from .paths import ROOT
from . import compare as cmp
from . import sim_cpu
from .jobs import make_job, parse_seeds
from .readout import from_vector
from tools.tempo import asm, isa                                      # noqa: E402
from cosim.common import MAX_CYCLES, PROBE_SRC, calibrate, iss_run    # noqa: E402
from cosim.stimulus import make_schedule                               # noqa: E402

MN_NAMES = [d.mnemonic for d in isa.OPCODE_TABLE]
LIVE = (sim_cpu.BOOT, sim_cpu.RUN, sim_cpu.POST)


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
    out["iss_lanes"] = ts[0]["lanes"]
    out["build_ms_per_program"] = round(1e3 * out["build_s"] / max(out["built"], 1), 2)
    out["iss_ms_per_program"] = round(1e3 * out["iss_s"] / max(out["built"], 1), 2)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.run", description=__doc__.split("\n\n")[0])
    ap.add_argument("--seeds", default="1-64")
    ap.add_argument("--lanes", type=int, default=4096, help="netlist lanes (multiple of 64)")
    ap.add_argument("--netlist", default="generic", choices=["generic", "signoff"])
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
                    help="vectorised-ISS lanes per worker (default: seeds / (3 x workers), 256..4096)")
    ap.add_argument("--iss-step", type=int, default=16, help="ISS cycles between refills in a worker")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "run"))
    ap.add_argument("--triage", type=int, default=20, help="mismatching seeds re-run scalar (0: none)")
    ap.add_argument("--json", default=None, help="write the summary as JSON here")
    ap.add_argument("--save-vectors", default=None,
                    help="write every seed's netlist readout-vector digest here (.npz), to compare netlists")
    a = ap.parse_args(argv)
    if a.lanes < 64 or a.lanes % 64:
        ap.error("--lanes must be a positive multiple of 64")
    step = a.step or (256 if a.backend == "mlx" else 64)

    seeds = parse_seeds(a.seeds)
    os.makedirs(a.out, exist_ok=True)
    from .netlist import load_program
    t_start = time.perf_counter()
    prog = load_program(a.netlist)
    time0, probe = calibrate_start(prog, a.half)
    print(f"netlist {a.netlist}: {prog.stats['gates']} gates, {prog.stats['flops']} flops, "
          f"{prog.stats['levels']} levels; start-phase probe {tuple(probe)} -> ISS align_start({time0}); "
          f"{a.backend}, {a.lanes} lanes, {a.workers} workers", flush=True)
    eng = make_engine(prog, a.lanes, a.backend, a.post, a.horizon, a.half, step)
    L = eng.L

    from .pipeline import Supply
    iss_lanes = a.iss_lanes or int(min(4096, max(256, len(seeds) // (3 * a.workers))))
    cfg = {"iss_lanes": iss_lanes, "horizon": a.horizon, "len": a.len, "h2c": a.h2c, "threads": a.threads,
           "half": a.half, "time0": time0, "iss_step": a.iss_step}
    supply = Supply(seeds, cfg, a.workers, chunk=a.chunk)
    exhausted = False

    queue = collections.deque()
    lane_pk = [None] * L
    digests = {}
    matched, mismatched, long_pk, net_timeouts, errors = 0, [], [], [], []
    uses_total, static_total = collections.Counter(), collections.Counter()
    cov = {"retired": None, "blocked": None, "mnemonics": None}
    worker_timing = []
    iss_cycles = 0
    net_time = 0.0
    net_cycles = 0          # cycles stepped (all lanes)
    useful = 0              # lane-cycles of live lanes
    idle_wait = 0.0
    last_report = time.perf_counter()
    n_settled = 0

    def take(pks):
        nonlocal iss_cycles
        for p in pks:
            if p.iss_status == "cov":            # a worker's coverage, timing and category totals at its end
                worker_timing.append(p.cov.get("timing"))
                uses_total.update(p.cov.get("uses", {}))
                static_total.update(p.cov.get("static", {}))
                cov["mnemonics"] = p.cov["mnemonics"]
                for k in ("retired", "blocked"):
                    cov[k] = p.cov[k] if cov[k] is None else cov[k] + p.cov[k]
                continue
            if p.iss_status == "error":
                errors.append((p.seed, p.error))
                print(f"seed {p.seed}: ERROR building the program: {p.error}", flush=True)
                continue
            iss_cycles += p.iss_cycles
            if p.iss_status != "done":
                long_pk.append(p)
            else:
                queue.append(p)

    while True:
        st = eng.state
        busy = np.isin(st, LIVE)
        # stock the queue: block only when every lane is idle
        while not exhausted and len(queue) < L // 2 + 1:
            w0 = time.perf_counter()
            items = supply.get(block=not busy.any() and not queue)
            if not busy.any():
                idle_wait += time.perf_counter() - w0
            if items is None:
                exhausted = True
                break
            if not items:
                break
            take(items)
        free = [i for i in np.nonzero(~busy)[0] if lane_pk[i] is None]
        for lane in free:
            if not queue:
                break
            p = queue.popleft()
            eng.load_arrays(int(lane), p.words, p.wave, p.sch, p.threads, p.seed)
            lane_pk[lane] = p
        st = eng.state
        busy = np.isin(st, LIVE)
        if not busy.any():
            if exhausted and not queue:
                break
            continue
        c0 = eng.cycle.copy()
        t0 = time.perf_counter()
        eng.step(step)
        net_time += time.perf_counter() - t0
        net_cycles += step
        useful += int((eng.cycle - c0).sum())
        # harvest
        st = eng.state
        fin = [int(i) for i in np.nonzero((st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT))[0] if lane_pk[i] is not None]
        if fin:
            done = [i for i in fin if st[i] == sim_cpu.DONE]
            for i in fin:
                if st[i] == sim_cpu.TIMEOUT:
                    net_timeouts.append(lane_pk[i])
            if done:
                vec = eng.result_vectors(done)
                if a.save_vectors:
                    for i, row in zip(done, vec):
                        digests[lane_pk[i].seed] = hashlib.blake2b(row.tobytes(), digest_size=8).digest()
                iss = np.stack([lane_pk[i].iss for i in done])
                ok = (vec == iss).all(axis=1)
                matched += int(ok.sum())
                for k in np.nonzero(~ok)[0]:
                    p = lane_pk[done[k]]
                    diffs = cmp.compare(from_vector(iss[k], p.threads), from_vector(vec[k], p.threads))
                    mismatched.append((p.seed, diffs))
                    print(f"seed {p.seed}: MISMATCH " + "; ".join(diffs), flush=True)
            for i in fin:
                lane_pk[i] = None
            n_settled += len(fin)
        now = time.perf_counter()
        if now - last_report > 30:
            last_report = now
            el = now - t_start
            print(f"  {n_settled}/{len(seeds)} seeds, {matched} match, {len(mismatched)} mismatch; netlist "
                  f"{useful / max(net_time, 1e-9) / 1e6:.1f} M lane-cycles/s ({useful / max(net_cycles * L, 1):.0%} "
                  f"of lanes busy), {n_settled / el:.0f} programs/s", flush=True)

    supply.close()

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

    rate = useful / max(net_time, 1e-9)
    coverage = {}
    if cov["mnemonics"] is not None:
        mns = cov["mnemonics"]
        for i, mn in enumerate(mns):
            r0, r1 = int(cov["retired"][2 * i]), int(cov["retired"][2 * i + 1])
            coverage[mn] = {"static": static_total.get(mn, 0), "retired_t0": r0, "retired_t1": r1,
                            "blocked": int(cov["blocked"][i])}
    summary = {
        "seeds": len(seeds), "matched": matched, "mismatched": [s for s, _ in mismatched],
        "long": [p.seed for p in long_all],
        "netlist": a.netlist, "backend": a.backend, "lanes": L, "threads": a.threads, "len": a.len,
        "post": a.post, "horizon": a.horizon, "half": a.half, "time0": time0, "workers": a.workers, "h2c": a.h2c,
        "errors": [{"seed": s, "error": e} for s, e in errors],
        "wall_s": round(wall, 1), "programs_per_s": round(len(seeds) / wall, 1),
        "netlist_s": round(net_time, 1), "netlist_useful_lane_cycles": useful,
        "netlist_lane_cycles_per_s": round(rate), "netlist_raw_lane_cycles_per_s": round(net_cycles * L / max(net_time, 1e-9)),
        "lane_utilisation": round(useful / max(net_cycles * L, 1), 3), "main_waiting_for_workers_s": round(idle_wait, 1),
        "iss_lane_cycles": iss_cycles,
        "workers_timing": _sum_timing(worker_timing),
        "categories": dict(sorted(uses_total.items())),
        "never_in_programs": [m for m in MN_NAMES if not static_total.get(m)],
        "never_retired": [m for m in MN_NAMES if coverage and not (coverage[m]["retired_t0"] + coverage[m]["retired_t1"])],
        "coverage": coverage,
        "diffs": {s: d for s, d in mismatched}, "triage": triaged,
    }
    print(f"\n{matched}/{len(seeds)} seeds match, {len(mismatched)} mismatch"
          + (f" ({', '.join(str(s) for s, _ in mismatched[:30])})" if mismatched else "")
          + f"; wall {wall:.1f} s, {len(seeds) / wall:.1f} programs/s")
    wt = summary["workers_timing"]
    if wt:
        print(f"workers ({a.workers} x {wt['iss_lanes']} ISS lanes): {wt['build_ms_per_program']} ms building and "
              f"{wt['iss_ms_per_program']} ms of ISS per program; of {wt['total_s']} worker-s, {wt['build_s']} building, "
              f"{wt['iss_s']} ISS, {wt['wait_s']} waiting for seeds, {wt['put_s']} waiting for the main process")
    print(f"netlist ({a.netlist}, {a.backend}, {L} lanes): {useful:,} useful lane-cycles in {net_time:.1f} s = "
          f"{rate / 1e6:.2f} M lane-cycles/s ({summary['lane_utilisation']:.0%} of lane-cycles useful; raw "
          f"{summary['netlist_raw_lane_cycles_per_s'] / 1e6:.2f} M); ISS {iss_cycles:,} lane-cycles in the workers")
    print("category counts over all seeds: " + ", ".join(f"{k}={v}" for k, v in sorted(uses_total.items())))
    if summary["never_in_programs"]:
        print("mnemonics in no program: " + ", ".join(summary["never_in_programs"]))
    if coverage:
        ret = sum(v["retired_t0"] + v["retired_t1"] for v in coverage.values())
        print(f"ISS coverage: {ret:,} instructions retired; never retired: "
              + (", ".join(summary["never_retired"]) or "none") + "; blocked attempts: "
              + ", ".join(f"{m}={v['blocked']}" for m, v in coverage.items() if v["blocked"]))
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
    return 2 if errors else (1 if mismatched else 0)


if __name__ == "__main__":
    sys.exit(main())
