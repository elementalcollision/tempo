"""A long unattended sweep: blocks of seeds through lanes.run on the GPU, every
mismatch classified by lanes.whatif, one JSON report per block and a running
total, so a night's run ends with the seeds whose cause is new.

    python -m lanes.sweep --start 100001 --blocks 10 [--block 100000] [--threads 2] [--len 60]
                          [--netlist generic] [--lanes 16384] [--workers 16] [--out lanes/build/sweep]
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing as mp
import sys
import time
from pathlib import Path

from .paths import ROOT
from . import run as lrun
from . import whatif


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.sweep")
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--blocks", type=int, default=1)
    ap.add_argument("--block", type=int, default=100_000)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--netlist", default="generic")
    ap.add_argument("--backend", default="mlx")
    ap.add_argument("--lanes", type=int, default=16384)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "sweep"))
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    total = collections.Counter()
    new_seeds, not_reproduced, errors = [], [], []
    t0 = time.perf_counter()
    for b in range(a.blocks):
        s0 = a.start + b * a.block
        s1 = s0 + a.block - 1
        tag = f"{a.netlist}_t{a.threads}_l{a.len}_{s0}-{s1}"
        js = out / f"{tag}.json"
        rc = lrun.main(["--seeds", f"{s0}-{s1}", "--netlist", a.netlist, "--backend", a.backend, "--lanes", str(a.lanes),
                   "--workers", str(a.workers), "--threads", str(a.threads), "--len", str(a.len),
                   "--triage", "0", "--json", str(js), "--out", str(out / tag)])
        d = json.loads(js.read_text())
        if rc == 2:
            errors.extend(d.get("errors", []))
        tasks = whatif.chunk_tasks(d["mismatched"], a.workers, a.len, d.get("h2c", 3), a.threads, a.netlist,
                                   d["time0"], d["post"], d["half"])
        causes = collections.Counter()
        if tasks:
            with mp.get_context("spawn").Pool(a.workers) as pool:
                for seed, cause, diffs in (r for chunk in pool.imap_unordered(whatif.classify_chunk_task, tasks)
                                           for r in chunk):
                    causes[cause] += 1
                    if cause == "new":
                        new_seeds.append({"seed": seed, "threads": a.threads, "len": a.len, "diffs": diffs})
                    elif cause == "base":        # mismatched in the lanes, matches scalar: a harness problem
                        not_reproduced.append({"seed": seed, "threads": a.threads, "len": a.len})
        d["causes"] = dict(causes)
        js.write_text(json.dumps(d, indent=1, default=str))
        total["seeds"] += d["seeds"]
        total["matched"] += d["matched"]
        total.update({f"cause:{k}": v for k, v in causes.items()})
        rep = {"blocks_done": b + 1, "total": dict(total), "new": new_seeds, "not_reproduced": not_reproduced,
               "errors": errors,
               "hours": round((time.perf_counter() - t0) / 3600, 3)}
        (out / "sweep_report.json").write_text(json.dumps(rep, indent=1, default=str))
        print(f"== block {tag}: {d['matched']}/{d['seeds']} match, causes {dict(causes)}; "
              f"total {dict(total)}; {rep['hours']} h", flush=True)
    return 0 if not (new_seeds or not_reproduced or errors) else 1


if __name__ == "__main__":
    sys.exit(main())
