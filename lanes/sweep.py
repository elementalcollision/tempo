"""A long unattended sweep: blocks of seeds through the lane-parallel harness,
every mismatch classified by lanes.whatif, one JSON report per block and a
running total, so a night's run ends with the seeds whose cause is new.

    python -m lanes.sweep --start 100001 --blocks 10 [--block 100000] [--threads 2] [--len 60]
                          [--netlist generic] [--lanes 16384] [--workers 16] [--classify-workers 4]
                          [--classify vector|cpu|both] [--classify-sample 16] [--out lanes/build/sweep]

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

--classify says where a mismatching seed's verdict comes from.
  cpu     the CPU re-run of every seed (whatif.classify_many), as before.
  vector  whatif.vector_verdict on the readout vector the lane was harvested
          with (run.Stream's net), which saves the CPU netlist re-run: a
          lane's compared state does not change after DONE with --post 64,
          so that vector is the one the re-run reads at DONE (lanes/README.md).
          The CPU re-run still runs, and gives the recorded verdict, for: a
          vector verdict "base" or "new" (so those mean what they always
          meant, and "new" keeps the edge-list diffs); a lane whose inputs
          digest (of the image, boot waveform and packed schedule the lane was
          given: its Packet's, not read back from the engine) differs from
          the rebuilt seed's; a lane whose cycles from load to DONE
          reached --horizon (TIME < cycles, so a lane below it applied only
          stimulus events the horizon keeps: its run is the whole-schedule
          run); and an exception in the vector path. A deterministic 1 in
          --classify-sample of the other seeds, chosen by a hash of the
          seed, keeps its vector verdict and is re-run on the CPU as a check,
          64 seeds to one CPU netlist during the run (a netlist costs nearly
          as much for a few lanes as for 64), the rest in one round once the
          last classifications are back: off the block's critical path (the
          checks are reported in sweep_report.json, not the block reports),
          though the sweep waits for them at its end.
  both    the CPU re-run is recorded for every seed, and the vector verdict
          is computed too (the default until 2026-09-22, when 7,549 mismatches
          of 7,000,000 seeds on the M5 Max and the mini gave 0 disagreements).
Wherever both verdicts exist, the vector is compared word by word with the
re-run's readout and the causes with each other. With --post below 64 the
sweep says so and classifies on the CPU. Each block report, and
sweep_report.json, has a "classify" summary beside the recorded fields
(which are the same in every mode): verdicts from the vector, CPU re-runs by
reason, the seeds sampled and the checks made, and every disagreement
{seed, fields, cause by vector, cause by CPU}, digest mismatch, failed
vector verdict and failed check.

Nothing is dropped quietly: a classification that fails is retried seed by
seed, and a seed that still fails is reported under "classify_errors" with its
diffs; a block that cannot complete (a supply worker died, or the sweep was
aborted) still gets its JSON, marked "incomplete", with what it found. Exit
status: 2 if any seed could not be built, run or classified, a block is
incomplete, or the vector and the CPU re-run disagree, a digest differs, or
a vector verdict or a sampled check failed (raised); else 1 if a mismatch
has a new cause or does not reproduce on the scalar re-run; else 0.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import hashlib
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
MODES = ("vector", "cpu", "both")
VECTOR_MIN_POST = 64     # --classify vector/both: the post-halt window verified (latest change after a HALT ~49 cycles)
SAMPLE = 16              # --classify vector: 1 in SAMPLE of the seeds with a known vector cause re-run on the CPU
CHECK_TASK = 64          # at most this many sampled seeds per check task: one 64-lane word of one CPU netlist


def sampled(seed, rate):
    """Whether `seed` is in the deterministic 1-in-`rate` sample: by a hash of
    the seed, not seed % rate (the generator's choices depend on the low bits
    of the seed, e.g. its parity)."""
    if rate <= 1:
        return True
    h = hashlib.blake2b(int(seed).to_bytes(8, "little", signed=True), digest_size=4).digest()
    return int.from_bytes(h, "little") % rate == 0


def rebuilt_inputs(job, half, horizon):
    """jobs.inputs_digest of what a harness lane is given for `job` (make_job):
    its words, boot waveform and schedule cut at the horizon, the schedule
    drawn as make_job draws it (lanes.stim.schedule, not the workers'
    schedule_packed; as an array: packing job.schedule's list of the whole
    schedule's ~48,000 events costs 4.6 ms, this 0.5 ms)."""
    from . import host, stim
    from .jobs import inputs_digest
    from .sim_cpu import pack_schedule
    from cosim.common import MAX_CYCLES
    return inputs_digest(job.words, host.boot_wave_np(job.h2c, job.irq_mask, job.threads, half),
                         pack_schedule(stim.schedule(job.seed, MAX_CYCLES, keep=horizon)))


def _vector_path(seed, job, net, info, time0, post, half, horizon, mode, sample, runs=None):
    """--classify vector / both for one seed with a readout vector: fills info
    (why the CPU re-run is needed, the digests if they differ, the vector
    verdict's cause, whether the seed is in the sample) and returns the vector
    verdict when it is the one to record (vector mode, a known cause), else
    None. runs: the whatif.IssRuns the vector verdict uses and fills (for
    the CPU verdict of the same seed)."""
    try:
        got = rebuilt_inputs(job, half, horizon)
        if got != net["inputs"]:
            info["why"] = "digest"
            info["digest"] = {"lane": net["inputs"], "rebuilt": got}
            return None
        if net["cycles"] >= horizon:
            info["why"] = "horizon"
            return None
        cause, cdiffs = whatif.vector_verdict(job, net["vec"], net["threads"], time0, post, runs=runs)
    except Exception:
        info["why"] = "error"
        info["error"] = traceback.format_exc(limit=4)
        return None
    info["cause_vector"] = cause
    if mode == "both":
        info["why"] = "both"
    elif cause in ("base", "new"):
        info["why"] = cause
    else:
        info["path"] = "vector"
        if sampled(seed, sample):
            info["sample"] = True          # _Blocks re-runs it on the CPU later (check_items)
        return cause, cdiffs
    return None


def _check(net, cause_vector, v):
    """The CPU re-run's verdict v (a whatif.Verdict) against the vector
    verdict: {"cause_vector", "cause_cpu", "fields"}, fields the
    lanes.readout fields in which the lane's vector and the re-run's readout
    differ."""
    from .readout import diff_fields, to_vector
    got = getattr(v, "got", None)
    fields = (diff_fields(net["vec"], to_vector(got, net["threads"])) if got is not None
              else ["(the re-run's netlist lane did not finish)"])
    return {"cause_vector": cause_vector, "cause_cpu": v[0], "fields": fields}


def _cpu_verdicts(prog, jobs, time0, post, half, runs=None):
    """whatif.classify_many for the jobs, or, if that fails, whatif.classify
    one at a time (("error", traceback) for a job that still fails). runs:
    None or a list beside jobs of the IssRuns (or None) their vector
    verdicts filled, reused so that the ISS variants run once per seed."""
    runs = [None] * len(jobs) if runs is None else runs
    try:
        return whatif.classify_many(prog, jobs, time0, post, half, runs)
    except Exception:
        res = []
        for job, r in zip(jobs, runs):          # isolate the seed that fails
            try:
                res.append(whatif.classify(prog, job, time0, post, half, r))
            except Exception:
                res.append(("error", traceback.format_exc(limit=4)))
        return res


def check_items(items, length, h2c_words, threads, netlist, time0, post, half):
    """Pool worker: the CPU re-runs of sampled seeds whose recorded verdict
    came from their vector. items: [(seed, net, cause by vector)]. Returns
    [(seed, check)], check as _check gives it, or {"error": traceback}."""
    from .jobs import make_job
    prog = whatif._prog(netlist)
    out, todo = [], []
    for seed, net, cause in items:
        try:
            todo.append((seed, net, cause, make_job((seed, length, h2c_words, threads, None))))
        except Exception:
            out.append((seed, {"error": traceback.format_exc(limit=4)}))
    for (seed, net, cause, _), v in zip(todo, _cpu_verdicts(prog, [t[3] for t in todo], time0, post, half)):
        out.append((seed, {"error": v[1]} if v[0] == "error" else _check(net, cause, v)))
    return out


def classify_items(items, length, h2c_words, threads, netlist, time0, post, half, horizon=None, mode="cpu",
                   sample=SAMPLE):
    """Pool worker. items: [(seed, block dir, diffs[, net])], diffs None for a
    seed that ran past the stimulus horizon (re-run scalar with the whole
    schedule first), net the lane's run.Stream net (or None). Saves each
    mismatching seed's program as fail_seed<N>.s in its block's directory and
    classifies them: from the lane's readout vector where --classify (`mode`)
    allows it, the others together on the CPU (whatif.classify_many), falling
    back to one seed at a time if that fails. Returns [(seed, result)], result
    {"long_matched": True}, {"diffs", "cause", "cause_diffs"} or {"diffs",
    "classify_error"}, each with "classify": {"path": "vector" or "cpu", "why"
    (the CPU's reason: mode, both, long, no_vector, digest, horizon, error,
    base, new; setup_failed when the seed's job or fail_seed file could not
    be made, a classify_error), "cause_vector" (the vector verdict's cause,
    when there is one), "sample": True for a vector verdict to be checked on
    the CPU later (check_items), "check" (_check) when the CPU re-run
    checked a vector verdict here, "digest" {"lane", "rebuilt"} when the
    inputs differ, "error" (a traceback) when the vector verdict failed}."""
    from .jobs import make_job, whole_schedule
    if mode not in MODES:
        raise ValueError(f"classify mode {mode!r}: one of {MODES}")
    if mode != "cpu" and horizon is None:
        raise ValueError("classifying from readout vectors needs the stimulus horizon")
    prog = whatif._prog(netlist)
    out, todo = [], []
    for item in items:
        seed, bdir, diffs = item[:3]
        net = item[3] if len(item) > 3 else None
        info = {"path": "cpu"}
        try:
            job = make_job((seed, length, h2c_words, threads, None))
            if diffs is None:
                info["why"] = "long"
                _, _, diffs = lrun.scalar_pair(prog, job, time0, post, half)
                if not diffs:
                    out.append((seed, {"long_matched": True, "classify": info}))
                    continue
            os.makedirs(bdir, exist_ok=True)
            with open(os.path.join(bdir, f"fail_seed{seed}.s"), "w") as f:
                f.write(job.src)
        except Exception:                       # diffs None: a long seed whose re-run failed
            info.setdefault("why", "setup_failed")   # its job or fail_seed file could not be made: nothing ran
            out.append((seed, {"diffs": diffs, "classify_error": traceback.format_exc(limit=4), "classify": info}))
            continue
        runs = None
        if "why" not in info:
            if mode == "cpu":
                info["why"] = "mode"
            elif net is None:
                info["why"] = "no_vector"
            else:
                runs = whatif.IssRuns(job, whole_schedule(job), time0, post)
                v = _vector_path(seed, job, net, info, time0, post, half, horizon, mode, sample, runs)
                if v is not None:
                    out.append((seed, {"diffs": diffs, "cause": v[0], "cause_diffs": v[1], "classify": info}))
                    continue
                if "cause_vector" not in info:  # no vector verdict (digest, horizon, error): the CPU starts afresh
                    runs = None
        todo.append((seed, job, diffs, net, info, runs))
    for (seed, _, diffs, net, info, _), v in zip(todo, _cpu_verdicts(prog, [t[1] for t in todo], time0, post, half,
                                                                     [t[5] for t in todo])):
        cause, cdiffs = v
        if cause == "error":
            out.append((seed, {"diffs": diffs, "classify_error": cdiffs, "classify": info}))
            continue
        if "cause_vector" in info:              # the CPU re-run checks the vector verdict
            info["check"] = _check(net, info["cause_vector"], v)
        out.append((seed, {"diffs": diffs, "cause": cause, "cause_diffs": cdiffs, "classify": info}))
    return out


def disagrees(check):
    """A vector verdict the CPU re-run contradicts: another cause, or a lane
    vector that is not the re-run's readout word for word."""
    return bool(check["fields"]) or check["cause_vector"] != check["cause_cpu"]


def classify_summary(results, mode, sample):
    """The "classify" part of a block report from its seeds' results (the
    sampled seeds' checks come later: _Blocks adds them to the sweep's)."""
    s = {"mode": mode, "sample": sample, "vector": 0, "cpu": {}, "sampled": 0, "checks": 0, "disagreements": [],
         "digest_mismatches": [], "vector_errors": [], "check_errors": []}
    for seed in sorted(results):
        info = results[seed].get("classify")
        if info is None:                        # the whole classification task failed
            s["cpu"]["task_failed"] = s["cpu"].get("task_failed", 0) + 1
            continue
        if info["path"] == "vector":
            s["vector"] += 1
            s["sampled"] += bool(info.get("sample"))
        else:
            why = info.get("why", "unknown")
            s["cpu"][why] = s["cpu"].get(why, 0) + 1
        if info.get("check") is not None:
            add_check(s, seed, info["check"])
        if "digest" in info:
            s["digest_mismatches"].append({"seed": seed, **info["digest"]})
        if "error" in info:
            s["vector_errors"].append({"seed": seed, "error": info["error"]})
    return s


def add_check(s, seed, chk):
    """Count a check (a vector verdict against the CPU re-run) in a summary."""
    s["checks"] += 1
    if disagrees(chk):
        s["disagreements"].append({"seed": seed, "fields": chk["fields"], "cause_vector": chk["cause_vector"],
                                   "cause_cpu": chk["cause_cpu"]})


def add_summary(total, s):
    """Add a classify summary (a block's, or a sweep's in lanes.fleet) to a
    running one: counts add up, lists are joined."""
    for k, v in s.items():
        if k == "mode":
            total[k] = v if total.get(k) in (None, v) else "mixed"
        elif k == "sample":
            total[k] = v
        elif isinstance(v, dict):
            d = total.setdefault(k, {})
            for kk, vv in v.items():
                d[kk] = d.get(kk, 0) + vv
        elif isinstance(v, list):
            total.setdefault(k, []).extend(v)
        else:
            total[k] = total.get(k, 0) + v
    return total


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
        self.netlist_digest = self.netlist_sources = None     # set by main from the loaded program
        self.pool_factory = pool_factory
        self.pool = pool_factory()
        self.blocks = {}
        self.buf = []                     # items not yet sent to the pool
        self.inflight = []                # (future, items)
        self.total = collections.Counter()
        self.new, self.not_reproduced, self.errors, self.classify_errors = [], [], [], []
        self.mode, self.sample = getattr(a, "classify", "cpu"), getattr(a, "classify_sample", SAMPLE)
        self.wants_net = self.mode != "cpu"     # run.Stream builds a mismatch's net only if it is used
        self.classify = add_summary({}, classify_summary({}, self.mode, self.sample))
        self.check_buf = []               # (seed, net, cause by vector) of sampled seeds not yet sent
        self.check_inflight = []          # (future, items) of check_items tasks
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

    def _netlist(self):
        """What the classification workers load: the run's program by name and
        source digest, so a worker never uses (or rebuilds) another."""
        return self.a.netlist if self.netlist_digest is None else (self.a.netlist, self.netlist_digest)

    def _pool_submit(self, fn, *args):
        try:
            return self.pool.submit(fn, *args)
        except cf.process.BrokenProcessPool:     # a classification worker died earlier: start afresh
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = self.pool_factory()
            return self.pool.submit(fn, *args)

    def _submit(self, items):
        a = self.a
        fut = self._pool_submit(classify_items, items, a.len, a.h2c, a.threads, self._netlist(), self.time0,
                                a.post, a.half, a.horizon, self.mode, self.sample)
        self.inflight.append((fut, items))
        print(f"   classifying {len(items)} seeds ({sum(1 for i in items if i[2] is None)} past the horizon, "
              f"re-run scalar first); {len(self.inflight)} tasks in flight", flush=True)

    def _queue(self, blk, seed, diffs, net=None):
        blk["queued"].append(seed)
        self.buf.append((seed, str(self.out / self.tag(blk)), diffs, net))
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

    def mismatched(self, p, diffs, net=None):
        b, blk = self._block(p.seed)
        self._queue(blk, p.seed, diffs, net)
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
        ready, waiting = [], []
        for fi in self.check_inflight:
            (ready if fi[0].done() else waiting).append(fi)
        self.check_inflight = waiting
        for fut, items in ready:
            self._apply_checks(fut, items)

    def finish(self, parts):
        """After the stream: send what is left in `parts` pieces, wait for
        everything, then send every sampled seed not checked yet in one
        round (_submit_checks) and wait for the checks."""
        if self.buf:
            k = -(-len(self.buf) // max(1, parts))
            for i in range(0, len(self.buf), k):
                self._submit(self.buf[i:i + k])
            self.buf = []
        # a task leaves its list only once it is back, so an abort while waiting (SIGTERM, Ctrl-C) leaves it
        # counted: report()'s "unchecked", close_incomplete's "unclassified"
        while self.inflight:
            fut, items = self.inflight[0]
            cf.wait([fut])
            self.inflight.pop(0)
            self._apply(fut, items)
        self._submit_checks(final=True)         # one round, the last classifications' samples included
        while self.check_inflight:
            fut, items = self.check_inflight[0]
            cf.wait([fut])
            self.check_inflight.pop(0)
            self._apply_checks(fut, items)

    def _submit_checks(self, final=False):
        """Send sampled seeds for their CPU check (check_items: one CPU
        netlist a task, which steps until its slowest lane is done, so a few
        seeds cost nearly as much as 64). During the run: a task of
        CHECK_TASK seeds whenever that many wait, so few are left for the
        end. final (after the stream): all of them, in as few tasks as
        CHECK_TASK allows, of even size, which the workers run side by side."""
        a = self.a
        n = len(self.check_buf)
        if final:
            size = -(-n // max(1, -(-n // CHECK_TASK)))
        else:
            size, n = CHECK_TASK, n - n % CHECK_TASK
        while n > 0:
            items = self.check_buf[:min(size, n)]
            fut = self._pool_submit(check_items, items, a.len, a.h2c, a.threads, self._netlist(), self.time0,
                                    a.post, a.half)
            self.check_buf = self.check_buf[len(items):]    # only once sent: an abort leaves them "unchecked"
            n -= len(items)
            self.check_inflight.append((fut, items))
            print(f"   checking {len(items)} sampled vector verdicts on the CPU", flush=True)

    def _apply_checks(self, fut, items):
        try:
            results = fut.result()
        except Exception:                       # the task raised, or its worker died
            err = traceback.format_exc(limit=4)
            results = [(seed, {"error": err}) for seed, _, _ in items]
        for seed, chk in results:
            if "error" in chk:
                self.classify["check_errors"].append({"seed": seed, "error": chk["error"]})
                print(f"seed {seed}: the sampled check on the CPU failed: {chk['error']}", flush=True)
                continue
            add_check(self.classify, seed, chk)
            if disagrees(chk):
                print(f"seed {seed}: VECTOR/CPU DISAGREEMENT (sampled check): fields {chk['fields']}, cause by "
                      f"vector {chk['cause_vector']}, by the CPU re-run {chk['cause_cpu']}", flush=True)
        self.write_report()

    def _apply(self, fut, items):
        try:
            results = fut.result()
        except Exception:                       # the task raised, or its worker died
            err = traceback.format_exc(limit=4)
            results = [(seed, {"diffs": diffs, "classify_error": err}) for seed, _, diffs, *_ in items]
        nets = {i[0]: i[3] for i in items if len(i) > 3}
        touched = set()
        for seed, res in results:
            b, blk = self._block(seed)
            blk["results"][seed] = res
            touched.add(b)
            info = res.get("classify", {})
            if info.get("sample"):
                self.check_buf.append((seed, nets[seed], info["cause_vector"]))
            if "digest" in info:
                print(f"seed {seed}: INPUTS DIGEST MISMATCH: the lane was given {info['digest']['lane']}, the "
                      f"rebuilt seed gives {info['digest']['rebuilt']} (classified on the CPU)", flush=True)
            if "error" in info:
                print(f"seed {seed}: the vector verdict failed (classified on the CPU): {info['error']}", flush=True)
            chk = info.get("check")
            if chk is not None and disagrees(chk):
                print(f"seed {seed}: VECTOR/CPU DISAGREEMENT: fields {chk['fields']}, cause by vector "
                      f"{chk['cause_vector']}, by the CPU re-run {chk['cause_cpu']}", flush=True)
        self._submit_checks()
        for b in sorted(touched):
            self._maybe_record(b)

    def _maybe_record(self, b, force=False):
        blk = self.blocks[b]
        complete = blk["settled"] == self.a.block and all(s in blk["results"] for s in blk["queued"])
        if not (complete or force):
            return
        a, tag = self.a, self.tag(blk)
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
             "netlist": a.netlist, "netlist_digest": self.netlist_digest,
             "backend": a.backend, "lanes": a.lanes, "threads": a.threads, "len": a.len,
             "h2c": a.h2c, "post": a.post, "horizon": a.horizon, "half": a.half, "time0": self.time0,
             "workers": a.workers, "classify": classify_summary(res, self.mode, self.sample)}
        if not complete:
            d["incomplete"] = True
            d["settled"] = blk["settled"]
            d["unclassified"] = sorted(s for s in blk["queued"] if s not in res)
        _write_json(self.out / f"{tag}.json", d)
        # only now does the block leave self.blocks: if building or writing its report raised, it is still
        # there for close_incomplete
        del self.blocks[b]
        self.recorded.add(b)
        if not complete:
            self.incomplete[tag] = {"settled": blk["settled"], "unclassified": d["unclassified"]}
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
        add_summary(self.classify, d["classify"])
        self.write_report()
        print(f"== block {tag}: {d['matched']}/{a.block} match, causes {dict(causes)}"
              + (f", {len(cerr)} NOT CLASSIFIED" if cerr else "") + ("" if complete else " (INCOMPLETE)")
              + f"; total {dict(self.total)}; {self.hours()} h", flush=True)

    def close_incomplete(self):
        """Record every block of the sweep not recorded yet (a supply worker
        died, or the sweep was aborted), including blocks no seed of which
        settled. A block whose report cannot be built or written is listed
        in incomplete_blocks with the error, and the others are still
        recorded."""
        for b in self.expected_blocks():
            if b not in self.recorded:
                self._block(self.a.start + b * self.a.block)
                try:
                    self._maybe_record(b, force=True)
                except Exception:
                    err = traceback.format_exc(limit=4)
                    blk = self.blocks.pop(b, None)
                    self.recorded.add(b)
                    if blk is None:        # its JSON was written; what raised came after it (the running report)
                        print(f"block {b}: recorded, but the report after it failed: {err}", flush=True)
                        continue
                    self.incomplete[self.tag(blk)] = {
                        "settled": blk["settled"], "unclassified": sorted(s for s in blk["queued"]
                                                                          if s not in blk["results"]),
                        "error": err}
                    print(f"block {self.tag(blk)}: its report could not be written: {err}", flush=True)

    def expected_blocks(self):
        """The blocks this sweep runs: all of --blocks, or those lanes.fleet assigned."""
        src = getattr(self, "source", None)
        return list(src.assigned) if src is not None else range(self.a.blocks)

    def hours(self):
        return round((time.perf_counter() - self.t0) / 3600, 3)

    def report(self):
        cl = dict(self.classify)
        unchecked = len(self.check_buf) + sum(len(items) for _, items in self.check_inflight)
        if unchecked:                           # sampled seeds whose check is still to come (or was aborted)
            cl["unchecked"] = unchecked
        rep = {"blocks_done": self.done, "total": dict(self.total), "new": self.new,
               "not_reproduced": self.not_reproduced, "errors": self.errors,
               "classify_errors": self.classify_errors, "classify": cl, "hours": self.hours(),
               "netlist_digest": self.netlist_digest, "netlist_sources": self.netlist_sources}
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
    ap.add_argument("--classify", default="vector", choices=MODES,
                    help="where a mismatch's verdict comes from: the lane's readout vector (vector), the CPU "
                         "re-run (cpu), or the CPU re-run with the vector verdict checked against it (both)")
    ap.add_argument("--classify-sample", type=int, default=SAMPLE,
                    help="--classify vector: re-run 1 in this many of the seeds with a known vector cause on the "
                         "CPU and compare (1: every one)")
    ap.add_argument("--out", default=str(ROOT / "lanes" / "build" / "sweep.noindex"))  # .noindex: Spotlight skips it
    ap.add_argument("--assign-dir", default=None,
                    help="take whole blocks from lanes.fleet's assignment files in this directory "
                         "(--start and --block number them; --blocks is only the fleet's total)")
    a = ap.parse_args(argv)
    if a.blocks < 1 or a.block < 1:
        ap.error("--blocks and --block must be positive")
    if a.classify_sample < 1:
        ap.error("--classify-sample must be positive")
    if a.classify != "cpu" and a.post < VECTOR_MIN_POST:
        print(f"--classify {a.classify} needs --post {VECTOR_MIN_POST} or more (the post-halt window in which a "
              f"lane's compared state is verified to settle); --post {a.post}: classifying on the CPU", flush=True)
        a.classify = "cpu"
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
        sink.netlist_digest, sink.netlist_sources = prog.stats["source_digest"], prog.stats["sources"]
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
    cl = sink.classify
    print(f"classification ({cl['mode']}): {cl['vector']} verdicts from the lanes' vectors ({cl['sampled']} of "
          f"them sampled), CPU re-runs {cl['cpu']}, {cl['checks']} vector verdicts checked on the CPU, "
          f"{len(cl['disagreements'])} disagreements, {len(cl['digest_mismatches'])} digest mismatches, "
          f"{len(cl['vector_errors'])} vector verdicts and {len(cl['check_errors'])} checks that failed", flush=True)
    for x in cl["disagreements"]:
        print(f"  DISAGREEMENT seed {x['seed']}: fields {x['fields']}, cause by vector {x['cause_vector']}, "
              f"by the CPU re-run {x['cause_cpu']}", flush=True)
    for x in cl["digest_mismatches"]:
        print(f"  DIGEST MISMATCH seed {x['seed']}: lane {x['lane']}, rebuilt {x['rebuilt']}", flush=True)
    return exit_status(sink, n_seeds, supply.dead)


def classify_failed(cl):
    """Whether a classify summary (a sweep's, or the fleet's merged one) holds
    a problem that fails the run: a vector/CPU disagreement, a digest
    mismatch, a vector verdict that raised (the seed was classified on the
    CPU, but a vector path that fails for every seed would otherwise turn
    --classify vector into cpu unnoticed) or a sampled check that failed."""
    return bool(cl.get("disagreements") or cl.get("digest_mismatches") or cl.get("vector_errors")
                or cl.get("check_errors"))


def exit_status(sink, n_seeds, dead):
    """2 if a seed could not be built, run or classified, a block is
    incomplete, a supply worker died, or classify_failed (the vector and CPU
    verdicts disagree, a lane's inputs digest differs from the rebuilt
    seed's, a vector verdict or a sampled check failed); else 1 if a
    mismatch has a new cause or does not reproduce on the CPU re-run; else 0."""
    if sink.errors or sink.classify_errors or sink.incomplete or dead or sink.total["seeds"] != n_seeds \
            or classify_failed(sink.classify):
        return 2
    return 1 if (sink.new or sink.not_reproduced) else 0


if __name__ == "__main__":
    sys.exit(main())
