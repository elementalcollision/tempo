"""A long unattended sweep: blocks of seeds through the lane-parallel harness,
every mismatch classified by lanes.whatif, one JSON report per block and a
running total, so a night's run ends with the seeds whose cause is new.

    python -m lanes.sweep --start 100001 --blocks 10 [--block 100000] [--threads 2] [--len 60]
                          [--netlist generic] [--lanes 16384] [--workers 16] [--classify-workers 4]
                          [--out lanes/build/sweep]

All blocks stream through one program supply and one netlist loop (run.Stream),
so the pipeline fills and drains once per sweep, not once per block.
Mismatching seeds go to a small process pool 64 at a time as they come (with
the seeds that ran past the stimulus horizon, re-run scalar there first),
which writes their fail_seed<N>.s files and classifies them together
(whatif.classify_many) while the run goes on. A block is recorded (its JSON
report, the running total in sweep_report.json) once all its seeds have
settled and all its classifications are back. The workers' coverage, category
counts and timing are totals over the sweep, in sweep_report.json at the end
(the workers send them when they finish).

Nothing is dropped quietly: a classification that fails is retried seed by
seed, and a seed that still fails is reported under "classify_errors" with its
diffs; a block that cannot complete (a supply worker died, or the sweep was
aborted) still gets its JSON, marked "incomplete", with what it found. Exit
status: 2 if any seed could not be built, run or classified, or a block is
incomplete; else 1 if a mismatch has a new cause or does not reproduce on the
scalar re-run; else 0.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import json
import multiprocessing as mp
import os
import sys
import time
import traceback
from pathlib import Path

from .paths import ROOT
from . import run as lrun
from . import whatif

CLASSIFY_CHUNK = 64      # mismatching seeds per classification task (one CPU netlist)


def classify_items(items, length, h2c_words, threads, netlist, time0, post, half):
    """Pool worker. items: [(seed, block dir, diffs)], diffs None for a seed
    that ran past the stimulus horizon (re-run scalar with the whole schedule
    first). Saves each mismatching seed's program as fail_seed<N>.s in its
    block's directory and classifies them together (whatif.classify_many),
    falling back to one seed at a time if that fails. Returns [(seed, result)],
    result {"long_matched": True}, {"diffs", "cause", "cause_diffs"} or
    {"diffs", "classify_error"}."""
    from .jobs import make_job
    prog = whatif._prog(netlist)
    out, todo = [], []
    for seed, bdir, diffs in items:
        try:
            job = make_job((seed, length, h2c_words, threads, None))
            if diffs is None:
                _, _, diffs = lrun.scalar_pair(prog, job, time0, post, half)
                if not diffs:
                    out.append((seed, {"long_matched": True}))
                    continue
            os.makedirs(bdir, exist_ok=True)
            with open(os.path.join(bdir, f"fail_seed{seed}.s"), "w") as f:
                f.write(job.src)
            todo.append((seed, job, diffs))
        except Exception:                       # diffs None: a long seed whose re-run failed
            out.append((seed, {"diffs": diffs, "classify_error": traceback.format_exc(limit=4)}))
    try:
        res = whatif.classify_many(prog, [job for _, job, _ in todo], time0, post, half)
    except Exception:
        res = []
        for _, job, _ in todo:                  # isolate the seed that fails
            try:
                res.append(whatif.classify(prog, job, time0, post, half))
            except Exception:
                res.append(("error", traceback.format_exc(limit=4)))
    for (seed, _, diffs), (cause, cdiffs) in zip(todo, res):
        if cause == "error":
            out.append((seed, {"diffs": diffs, "classify_error": cdiffs}))
        else:
            out.append((seed, {"diffs": diffs, "cause": cause, "cause_diffs": cdiffs}))
    return out


def _classify_init(nice):
    """A classification process: exit with the parent, run at the workers' niceness."""
    from .pipeline import _exit_with_parent
    _exit_with_parent()
    if nice:
        os.nice(nice)


def _kill_pool(pool):
    """Abort: cancel what is queued and stop the classification processes now
    (shutdown alone would still wait at exit for a task that is running)."""
    procs = list((getattr(pool, "_processes", None) or {}).values())    # shutdown() clears _processes
    pool.shutdown(wait=False, cancel_futures=True)
    for p in procs:
        if p.is_alive():
            p.terminate()


def _write_json(path, obj):
    """Write atomically: lanes.fleet reads these files while the sweep runs."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    os.replace(tmp, path)


class AssignedBlocks:
    """A SeedSource (lanes.pipeline) of whole blocks handed out by lanes.fleet
    as files in a directory: assign-NNNNNN.json ({"blocks": [indices]}, read in
    name order) and, once nothing more will come, "done". Block b is seeds
    start + b * block ... start + (b + 1) * block - 1."""

    def __init__(self, d, start, block):
        self.d, self.start, self.block = Path(d), start, block
        self.assigned = []                # block indices, in the order they were taken
        self.files = set()
        self.k = 0                        # blocks of self.assigned started
        self.pos = None                   # next seed of the current block
        self.end = None
        self.next_poll = 0.0

    def _poll(self):
        new = sorted(f for f in os.listdir(self.d) if f.startswith("assign-") and f.endswith(".json")
                     and f not in self.files)
        for f in new:
            self.assigned.extend(int(b) for b in json.loads((self.d / f).read_text())["blocks"])
            self.files.add(f)
        return bool(new)

    def next_chunk(self, n):
        """The next seeds of the assigned blocks: a list, [] if none is assigned
        yet, None once "done" is there and every assigned block is given out."""
        if self.pos is None or self.pos >= self.end:
            if self.k >= len(self.assigned):
                now = time.monotonic()
                if now < self.next_poll:
                    return []
                self.next_poll = now + 0.5
                done = (self.d / "done").exists()      # before the poll: every file written before it is seen
                self._poll()
                if self.k >= len(self.assigned):
                    return None if done else []
            b = self.assigned[self.k]
            self.k += 1
            self.pos = self.start + b * self.block
            self.end = self.pos + self.block
        c = list(range(self.pos, min(self.pos + n, self.end)))
        self.pos += len(c)
        return c


class _Blocks:
    """The sweep's sink for run.Stream. Settles seeds into their blocks and
    sends mismatching (and long) seeds to the pool CLASSIFY_CHUNK at a time as
    they come, whatever their block, so classification keeps pace with the
    run; a block is recorded once all its seeds have settled and all its
    classifications are back."""

    def __init__(self, a, time0, pool_factory, out, t0):
        self.a, self.time0, self.out, self.t0 = a, time0, out, t0
        self.pool_factory = pool_factory
        self.pool = pool_factory()
        self.blocks = {}
        self.buf = []                     # items not yet sent to the pool
        self.inflight = []                # (future, items)
        self.total = collections.Counter()
        self.new, self.not_reproduced, self.errors, self.classify_errors = [], [], [], []
        self.incomplete = {}
        self.recorded = set()
        self.done = 0

    def _block(self, seed):
        b = (seed - self.a.start) // self.a.block
        if b not in self.blocks:
            s0 = self.a.start + b * self.a.block
            self.blocks[b] = {"first": s0, "last": s0 + self.a.block - 1, "settled": 0, "matched": 0,
                              "long": [], "errors": [], "queued": [], "results": {}}
        return b, self.blocks[b]

    def tag(self, blk):
        return f"{self.a.netlist}_t{self.a.threads}_l{self.a.len}_{blk['first']}-{blk['last']}"

    def _submit(self, items):
        a = self.a
        args = (items, a.len, a.h2c, a.threads, a.netlist, self.time0, a.post, a.half)
        try:
            fut = self.pool.submit(classify_items, *args)
        except cf.process.BrokenProcessPool:     # a classification worker died earlier: start afresh
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = self.pool_factory()
            fut = self.pool.submit(classify_items, *args)
        self.inflight.append((fut, items))
        print(f"   classifying {len(items)} seeds ({sum(1 for i in items if i[2] is None)} past the horizon, "
              f"re-run scalar first); {len(self.inflight)} tasks in flight", flush=True)

    def _queue(self, blk, seed, diffs):
        blk["queued"].append(seed)
        self.buf.append((seed, str(self.out / self.tag(blk)), diffs))
        if len(self.buf) >= CLASSIFY_CHUNK:
            self._submit(self.buf)
            self.buf = []

    def _settled(self, b, blk):
        blk["settled"] += 1
        if blk["settled"] == self.a.block:
            blk["settled_s"] = round(time.perf_counter() - self.t0, 1)
            if any((i[0] - self.a.start) // self.a.block == b for i in self.buf):
                self._submit(self.buf)       # its last mismatches must not wait for a full chunk
                self.buf = []
            self._maybe_record(b)

    # run.Stream's sink
    def matched(self, p):
        b, blk = self._block(p.seed)
        blk["matched"] += 1
        self._settled(b, blk)

    def mismatched(self, p, diffs):
        b, blk = self._block(p.seed)
        self._queue(blk, p.seed, diffs)
        self._settled(b, blk)

    def long(self, p):
        b, blk = self._block(p.seed)
        blk["long"].append(p.seed)
        self._queue(blk, p.seed, None)
        self._settled(b, blk)

    net_timeout = long

    def error(self, seed, message):
        b, blk = self._block(seed)
        blk["errors"].append({"seed": seed, "error": message})
        self._settled(b, blk)

    def tick(self):
        src = getattr(self, "source", None)
        if src is not None and time.monotonic() >= getattr(self, "_next_progress", 0.0):
            # for lanes.fleet: how many assigned blocks this sweep has started (it hands out more on that)
            self._next_progress = time.monotonic() + 2.0
            _write_json(self.out / "progress.json", {"assigned": len(src.assigned), "started": src.k,
                                                     "recorded": self.done})
        ready, waiting = [], []
        for fi in self.inflight:                # one done() per future: it can finish at any moment
            (ready if fi[0].done() else waiting).append(fi)
        self.inflight = waiting
        for fut, items in ready:
            self._apply(fut, items)

    def finish(self, parts):
        """After the stream: send what is left in `parts` pieces, wait for everything."""
        if self.buf:
            k = -(-len(self.buf) // max(1, parts))
            for i in range(0, len(self.buf), k):
                self._submit(self.buf[i:i + k])
            self.buf = []
        while self.inflight:
            fut, items = self.inflight.pop(0)
            cf.wait([fut])
            self._apply(fut, items)

    def _apply(self, fut, items):
        try:
            results = fut.result()
        except Exception:                       # the task raised, or its worker died
            err = traceback.format_exc(limit=4)
            results = [(seed, {"diffs": diffs, "classify_error": err}) for seed, _, diffs in items]
        touched = set()
        for seed, res in results:
            b, blk = self._block(seed)
            blk["results"][seed] = res
            touched.add(b)
        for b in sorted(touched):
            self._maybe_record(b)

    def _maybe_record(self, b, force=False):
        blk = self.blocks[b]
        complete = blk["settled"] == self.a.block and all(s in blk["results"] for s in blk["queued"])
        if not (complete or force):
            return
        a, tag = self.a, self.tag(blk)
        del self.blocks[b]
        self.recorded.add(b)
        res = blk["results"]
        mism = sorted(s for s, r in res.items() if "cause" in r)
        cerr = sorted(s for s, r in res.items() if "classify_error" in r)
        causes = collections.Counter(res[s]["cause"] for s in mism)
        new = [{"seed": s, "threads": a.threads, "len": a.len, "diffs": res[s]["cause_diffs"]}
               for s in mism if res[s]["cause"] == "new"]
        not_reproduced = [{"seed": s, "threads": a.threads, "len": a.len}  # mismatched in the lanes only
                          for s in mism if res[s]["cause"] == "base"]
        classify_errors = [{"seed": s, "threads": a.threads, "len": a.len, "diffs": res[s]["diffs"],
                            "error": res[s]["classify_error"]} for s in cerr]
        d = {"block": tag, "seeds": a.block, "first": blk["first"], "last": blk["last"],
             "matched": blk["matched"] + sum(1 for r in res.values() if r.get("long_matched")),
             "mismatched": mism + [s for s in cerr if res[s]["diffs"] is not None],
             "long": sorted(blk["long"]), "errors": blk["errors"],
             "causes": dict(causes), "diffs": {s: res[s]["diffs"] for s in mism + cerr if res[s]["diffs"] is not None},
             "new": new,
             "not_reproduced": not_reproduced, "classify_errors": classify_errors,
             "settled_s": blk.get("settled_s"), "recorded_s": round(time.perf_counter() - self.t0, 1),
             "netlist": a.netlist, "backend": a.backend, "lanes": a.lanes, "threads": a.threads, "len": a.len,
             "h2c": a.h2c, "post": a.post, "horizon": a.horizon, "half": a.half, "time0": self.time0,
             "workers": a.workers}
        if not complete:
            d["incomplete"] = True
            d["settled"] = blk["settled"]
            d["unclassified"] = sorted(s for s in blk["queued"] if s not in res)
            self.incomplete[tag] = {"settled": blk["settled"], "unclassified": d["unclassified"]}
        _write_json(self.out / f"{tag}.json", d)
        if complete:                          # the totals count whole blocks only; findings count always
            self.done += 1
            self.total["seeds"] += a.block
            self.total["matched"] += d["matched"]
            self.total.update({f"cause:{k}": v for k, v in causes.items()})
            if cerr:
                self.total["classify_errors"] += len(cerr)
        self.new.extend(new)
        self.not_reproduced.extend(not_reproduced)
        self.errors.extend(blk["errors"])
        self.classify_errors.extend(classify_errors)
        self.write_report()
        print(f"== block {tag}: {d['matched']}/{a.block} match, causes {dict(causes)}"
              + (f", {len(cerr)} NOT CLASSIFIED" if cerr else "") + ("" if complete else " (INCOMPLETE)")
              + f"; total {dict(self.total)}; {self.hours()} h", flush=True)

    def close_incomplete(self):
        """Record every block of the sweep not recorded yet (a supply worker
        died, or the sweep was aborted), including blocks no seed of which settled."""
        for b in self.expected_blocks():
            if b not in self.recorded:
                self._block(self.a.start + b * self.a.block)
                self._maybe_record(b, force=True)

    def expected_blocks(self):
        """The blocks this sweep runs: all of --blocks, or those lanes.fleet assigned."""
        src = getattr(self, "source", None)
        return list(src.assigned) if src is not None else range(self.a.blocks)

    def hours(self):
        return round((time.perf_counter() - self.t0) / 3600, 3)

    def report(self):
        rep = {"blocks_done": self.done, "total": dict(self.total), "new": self.new,
               "not_reproduced": self.not_reproduced, "errors": self.errors,
               "classify_errors": self.classify_errors, "hours": self.hours()}
        if self.incomplete:
            rep["incomplete_blocks"] = self.incomplete
        return rep

    def write_report(self, extra=None):
        rep = self.report()
        if extra:
            rep.update(extra)
        _write_json(self.out / "sweep_report.json", rep)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.sweep", description=__doc__.split("\n\n")[0])
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--blocks", type=int, default=1)
    ap.add_argument("--block", type=int, default=100_000)
    lrun.add_harness_args(ap)
    ap.set_defaults(backend="mlx", lanes=16384, workers=16)
    ap.add_argument("--classify-workers", type=int, default=4,
                    help="processes classifying mismatches (and re-running long seeds) during the sweep")
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "sweep.noindex"))  # .noindex: Spotlight skips it
    ap.add_argument("--assign-dir", default=None,
                    help="take whole blocks from lanes.fleet's assignment files in this directory "
                         "(--start and --block number them; --blocks is only the fleet's total)")
    a = ap.parse_args(argv)
    if a.blocks < 1 or a.block < 1:
        ap.error("--blocks and --block must be positive")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with lrun.sigterm_as_exit():
        return _sweep(a, out)


def _sweep(a, out):
    source = AssignedBlocks(a.assign_dir, a.start, a.block) if a.assign_dir else None
    seeds = source if source is not None else range(a.start, a.start + a.blocks * a.block)
    t0 = time.perf_counter()
    supply = sink = None
    try:
        prog, time0, eng, supply, step = lrun.start(a, seeds)

        def pool():
            return cf.ProcessPoolExecutor(max_workers=a.classify_workers, mp_context=mp.get_context("spawn"),
                                          initializer=_classify_init, initargs=(a.nice,))
        sink = _Blocks(a, time0, pool, out, t0)
        sink.source = source
        stream = lrun.Stream(eng, supply, step, total=None if source is not None else len(seeds))
        stream.run(sink, t0)
        supply.close()
        sink.finish(a.classify_workers)
        sink.pool.shutdown()
    except BaseException as e:
        print(f"aborting ({type(e).__name__}): stopping the workers", flush=True)
        if supply is not None:
            supply.terminate()
        if sink is not None:
            _kill_pool(sink.pool)
            sink.close_incomplete()
            sink.write_report({"aborted": f"{type(e).__name__}: {e}"})
        raise
    if supply.dead:
        print(f"program supply workers died: {supply.dead}; their seeds never settled", flush=True)
    sink.close_incomplete()
    wall = time.perf_counter() - t0
    n_seeds = len(sink.expected_blocks()) * a.block
    stats = lrun.stream_stats(stream, wall, n_seeds)
    if supply.dead:
        stats["dead_workers"] = supply.dead
    sink.write_report(stats)
    lrun.print_stream_stats(stats, a)
    print(f"sweep: {n_seeds} seeds in {wall:.1f} s ({n_seeds / wall:.0f} programs/s, classification "
          f"included); {dict(sink.total)}; new {len(sink.new)}, not reproduced {len(sink.not_reproduced)}, "
          f"errors {len(sink.errors)}, classification errors {len(sink.classify_errors)}, "
          f"incomplete blocks {len(sink.incomplete)}", flush=True)
    if sink.errors or sink.classify_errors or sink.incomplete or supply.dead \
            or sink.total["seeds"] != n_seeds:
        return 2
    return 1 if (sink.new or sink.not_reproduced) else 0


if __name__ == "__main__":
    sys.exit(main())
