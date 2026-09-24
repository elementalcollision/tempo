"""M6: the RTL mutation campaign's fault catalogue (test/mutation/campaign.py,
docs/MUTATION.md) against thousands of random co-simulation programs.

Each mutant (one exact text substitution in one RTL file) is synthesized to
its own generic-gate netlist and run on the lanes with the same programs;
a program kills the mutant when the mutant's compared state differs from the
ISS's on a seed where the unmutated netlist matches the ISS (seeds with a
known ISS-vs-RTL difference are left out), or when its lane does not halt.
The campaign itself ran the co-simulation with 6 seeds per mutant; this
reports, per mutant, how many of N programs detect it.

    python -m lanes.mutation --seeds 1-4096 [--backend mlx] [--lanes 16384] [--only tio_]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing as mp
import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

from .paths import ROOT
from . import netlist as nlmod
from . import sim_cpu
from .jobs import parse_seeds, run_chunk
from .run import make_engine, calibrate_start

sys.path.insert(0, str(ROOT / "test"))
from mutation.campaign import CATALOGUE      # noqa: E402

OUT = ROOT / "lanes" / "build" / "mutation"
LIVE = (sim_cpu.BOOT, sim_cpu.RUN, sim_cpu.POST)


def build(m, work):
    """The mutant's compiled generic-gate program (or None if the text is
    not found), and whether its netlist equals the original's."""
    src = work / "src"
    if src.exists():
        shutil.rmtree(src)
    shutil.copytree(ROOT / "src", src)
    f = src / m.file
    text = f.read_text()
    if m.old not in text:
        return None, None
    f.write_text(text.replace(m.old, m.new))
    js = nlmod.synth_generic(out=work / f"{m.name}.json", src_dir=src)
    return nlmod.compile_json(js), js


def _digest(prog):
    h = hashlib.sha1()
    for g in prog.pre + prog.groups:
        h.update(bytes([g.op]))
        for a in (g.a, g.b, g.s):
            if a is not None:
                h.update(a.tobytes())
    h.update(prog.d.tobytes())
    return h.hexdigest()


def run_programs(prog, packets, backend, lanes, max_cycles, post=64, half=1):
    """Readout vectors of every packet on `prog` ([n, VLEN]; a lane that
    times out gets None) and the lane-cycles simulated."""
    eng = make_engine(prog, lanes, backend, post, max_cycles, half, 256 if backend == "mlx" else 64)
    L = eng.L
    out = [None] * len(packets)
    lane_i = [None] * L
    todo = list(range(len(packets)))[::-1]
    cyc = 0
    while True:
        st = eng.state
        for lane in np.nonzero(~np.isin(st, LIVE))[0]:
            if lane_i[lane] is not None or not todo:
                continue
            k = todo.pop()
            p = packets[k]
            eng.load_arrays(int(lane), p.words, p.wave, p.sch, p.threads, p.seed)
            lane_i[lane] = k
        if not np.isin(eng.state, LIVE).any():
            break
        c0 = eng.cycle.copy()
        eng.step(256 if backend == "mlx" else 64)
        cyc += int((eng.cycle - c0).sum())
        st = eng.state
        fin = [int(i) for i in np.nonzero((st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT))[0] if lane_i[i] is not None]
        done = [i for i in fin if st[i] == sim_cpu.DONE]
        if done:
            vec = eng.result_vectors(done)
            for i, v in zip(done, vec):
                out[lane_i[i]] = v
        for i in fin:
            lane_i[i] = None
    return out, cyc


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.mutation")
    ap.add_argument("--seeds", default="1-4096")
    ap.add_argument("--backend", default="mlx", choices=["cpu", "mlx"])
    ap.add_argument("--lanes", type=int, default=16384)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--only", default="", help="mutant names or name prefixes, comma separated")
    ap.add_argument("--threads", type=int, default=2, help="1: single-thread programs (incl. serializer slave mode)")
    ap.add_argument("--tag", default="", help="suffix of the report file")
    ap.add_argument("--max-cycles", type=int, default=12000, help="RUN cycles before a lane counts as hung")
    a = ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="lanes_mut_"))
    seeds = parse_seeds(a.seeds)
    t0 = time.perf_counter()
    base = nlmod.load_program("generic")
    time0 = calibrate_start(base)[0]
    with mp.get_context("spawn").Pool(a.workers) as pool:
        chunks = pool.map(run_chunk, [(seeds[i:i + 256], 60, 3, a.threads, 16384, 1, time0, 256)
                                      for i in range(0, len(seeds), 256)])
    packets = [p for c in chunks for p in c if p.iss_status == "done"]
    iss = np.stack([p.iss for p in packets])
    ref, _ = run_programs(base, packets, a.backend, a.lanes, a.max_cycles)
    clean = np.array([r is not None and np.array_equal(r, v) for r, v in zip(ref, iss)])
    print(f"{len(packets)} programs built, {int(clean.sum())} where the unmutated netlist matches the ISS "
          f"({len(packets) - int(clean.sum())} known mismatches left out); {time.perf_counter() - t0:.0f} s", flush=True)
    base_digest = _digest(base)
    rows = []
    for m in CATALOGUE:
        if a.only and not any(m.name.startswith(x) for x in a.only.split(",")):
            continue
        t = time.perf_counter()
        try:
            row = _run_mutant(m, work, packets, iss, clean, base_digest, a)
        except Exception as e:                      # report and go on with the next mutant
            row = {"mutant": m.name, "module": m.file, "fault": m.fault, "verdict": "error", "error": repr(e)}
            print(f"{m.name:24s} ERROR {e!r}", flush=True)
        rows.append(row)
    _finish(rows, work, clean, seeds, t0, a)
    return 0


def _run_mutant(m, work, packets, iss, clean, base_digest, a):
        t = time.perf_counter()
        prog, _ = build(m, work)
        if prog is None:
            return {"mutant": m.name, "module": m.file, "fault": m.fault, "verdict": "not applied"}
        if _digest(prog) == base_digest:
            print(f"{m.name:24s} netlist unchanged by the mutation", flush=True)
            return {"mutant": m.name, "module": m.file, "fault": m.fault, "verdict": "netlist unchanged",
                    "kills": 0, "programs": int(clean.sum())}
        vec, cyc = run_programs(prog, packets, a.backend, a.lanes, a.max_cycles)
        kills = [p.seed for k, (p, v) in enumerate(zip(packets, vec))
                 if clean[k] and (v is None or not np.array_equal(v, iss[k]))]
        hung = sum(1 for k, v in enumerate(vec) if clean[k] and v is None)
        row = {"mutant": m.name, "module": m.file, "fault": m.fault,
               "verdict": "killed" if kills else "survived", "kills": len(kills), "programs": int(clean.sum()),
               "hung": hung, "first": kills[:5], "seconds": round(time.perf_counter() - t, 1),
               "gates": prog.stats["gates"]}
        print(f"{m.name:24s} {row['verdict']:9s} {len(kills):5d}/{int(clean.sum())} programs"
              + (f" ({hung} hung)" if hung else "") + f", first seeds {kills[:3]}; {row['seconds']} s", flush=True)
        return row


def _finish(rows, work, clean, seeds, t0, a):
    shutil.rmtree(work, ignore_errors=True)
    applicable = [r for r in rows if r["verdict"] in ("killed", "survived")]
    killed = [r for r in applicable if r["verdict"] == "killed"]
    summary = {"seeds": len(seeds), "programs": int(clean.sum()), "threads": a.threads, "rows": rows,
               "applicable": len(applicable), "killed": len(killed),
               "wall_s": round(time.perf_counter() - t0, 1)}
    (OUT / f"mutation{a.tag}.json").write_text(json.dumps(summary, indent=1))
    print(f"\n{len(killed)}/{len(applicable)} mutants killed with {int(clean.sum())} programs each "
          f"({len(rows) - len(applicable)} not applicable to the netlist); {summary['wall_s']} s")


if __name__ == "__main__":
    sys.exit(main())
