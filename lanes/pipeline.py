"""Streaming program supply for the harness: long-lived worker processes that
each build programs and run them on one large vectorised ISS, refilling its
lanes as programs finish, and send finished packets to the main process.

Why: a worker per chunk of seeds (jobs.run_chunk) restarts the vectorised ISS
for every chunk and waits for the chunk's slowest program with most lanes
idle; the ISS's per-cycle cost is mostly fixed, so it is only efficient with
thousands of busy lanes. Here each worker keeps L lanes busy for the whole
run. Building a program is also cheaper than jobs.make_job:

    fastasm       the generator's text assembled by lanes.fastasm (identical
                  words; tools.tempo.asm for anything it does not cover)
    schedule      lanes.stim.schedule_packed straight into the packed format
                  both simulators load
    static counts from the ISS's decode table, vectorised

Everything a packet carries is exactly what jobs.make_job + run_chunk would
produce for the same seed (tests/test_pipeline.py), except the category and
static instruction counts: a worker sums them over its programs and sends the
totals once, on its final "cov" packet (the harness only reports totals).
"""
from __future__ import annotations

import collections
import queue as queue_mod
import random
import time

import numpy as np

from .paths import ROOT  # noqa: F401
from . import host, stim
from .jobs import Packet
from tools.tempo import asm as tasm                                    # noqa: E402
from cosim.gen import Gen, FIFO_DEPTH, gen_kwargs                       # noqa: E402
from cosim.common import T1_ORG, DATA_WORD0, MAX_CYCLES, ALL_OPS, irq_mask_for   # noqa: E402

import os

if os.environ.get("LANES_FASTASM", "1") == "0":     # LANES_FASTASM=0: tools.tempo.asm only (A/B runs)
    fastasm = None
else:
    try:
        from . import fastasm
    except ImportError:              # the fast assembler is optional: tools.tempo.asm is always right
        fastasm = None


def _assemble_two(src0, src1):
    """(words, thread-0 length) of src0 + .org 0x200 + src1."""
    if fastasm is not None:
        try:
            return fastasm.assemble_two(src0, src1, T1_ORG)
        except fastasm.Unsupported:
            pass
    from .jobs import _words_before_end
    return tasm.assemble(src0 + f"\n.org {T1_ORG:#x}\n" + src1), _words_before_end(src0)


def _assemble(src):
    if fastasm is not None:
        try:
            return fastasm.assemble(src)
        except fastasm.Unsupported:
            pass
    return tasm.assemble(src)


def make_program(seed, length, ops, h2c_words, threads=1, stim_on=True):
    """cosim.common.make_program (same source, words, H2C words and category
    counts), with the fast assembler."""
    ops = set(ops)
    if threads == 1:
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, stim=stim_on, **gen_kwargs(ops))
        src = g0.generate()
        uses = dict(g0.uses)
        words = _assemble(src)
    else:
        ops0 = ops - {"ser_slave"}
        if seed % 2 == 0:
            n0 = random.Random(seed ^ 0xF1F0).randint(0, h2c_words)
            fifo0 = dict(fifo_quota=(n0, FIFO_DEPTH // 2))
            fifo1 = dict(fifo_quota=(h2c_words - n0, FIFO_DEPTH - FIFO_DEPTH // 2))
        else:
            fifo0 = fifo1 = dict(blocking_fifo=False)
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, label_prefix="L", ser_units=(0,),
                 sig_bits=(0, 1, 2), handshake_bit=3, wait_bits=(7,), stim=stim_on, **fifo0, **gen_kwargs(ops0))
        g1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L", ser_units=(1,),
                 sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim_on, **fifo1, **gen_kwargs(ops0))
        src0 = g0.generate()
        src1 = g1.generate()
        words, n0 = _assemble_two(src0, src1)
        assert n0 <= T1_ORG, f"thread 0 program too long ({n0} words) for the .org {T1_ORG:#x} layout"
        src = src0 + f"\n.org {T1_ORG:#x}\n" + src1
        uses = dict(g0.uses)
        for k, v in g1.uses.items():
            uses["t1:" + k] = v
    assert len(words) <= DATA_WORD0, f"program image ({len(words)} words) overlaps the data area"
    rng = random.Random(seed ^ 0x5EED)
    h2c = [rng.getrandbits(32) for _ in range(h2c_words)]
    return src, words, h2c, uses


_MN = None


def static_counts(words):
    """{mnemonic: count} of the nonzero words, as isa.decode names them
    (undefined encodings count as NOP)."""
    global _MN
    from .iss_vec import DECODE_TABLE, MNEMONICS
    if _MN is None:
        _MN = [m if not m.startswith("ILL_") else "NOP" for m in MNEMONICS]
    w = words[words != 0].astype(np.int64)
    ids = DECODE_TABLE[((w >> 22) & 0x3F0) | ((w >> 16) & 0xF)]
    c = collections.Counter()
    for i, n in enumerate(np.bincount(ids, minlength=len(_MN))):
        if n:
            c[_MN[i]] += int(n)
    return dict(c)


class Built:
    """One seed's program, ready for the ISS and the netlist lanes."""
    __slots__ = ("seed", "threads", "words", "h2c", "irq_mask", "sch", "wave", "uses", "static")

    def __init__(self, seed, length, h2c_words, threads, horizon, half, asm_check=0):
        src, words, h2c, uses = make_program(seed, length, ALL_OPS, h2c_words, threads, True)
        if asm_check and fastasm is not None and seed % asm_check == 0:
            # both simulators run these words, so a wrong word would not show as a mismatch: spot-check
            # the fast assembler against the reference on a sample of the run
            ref = tasm.assemble(src)
            if list(words) != list(ref):
                raise AssertionError(f"lanes.fastasm disagrees with tools.tempo.asm on seed {seed}")
        self.seed, self.threads, self.h2c, self.uses = seed, threads, h2c, uses
        self.words = np.asarray(words, dtype=np.uint32)
        self.irq_mask = irq_mask_for(seed)
        self.sch = stim.schedule_packed(seed, MAX_CYCLES, keep=horizon)
        self.wave = host.boot_wave_np(h2c, self.irq_mask, threads, half)
        self.static = static_counts(self.words)


def worker(cfg, task_q, out_q):
    """A long-lived worker: seed chunks from task_q (None ends), packets to
    out_q in batches (None after the last)."""
    from .iss_vec import VecISS, DONE, TIMEOUT, IDLE
    from .readout import to_vector
    L, horizon, length, h2c_words, threads, half, time0 = (cfg[k] for k in (
        "iss_lanes", "horizon", "len", "h2c", "threads", "half", "time0"))
    step = cfg.get("iss_step", 16)
    asm_check = cfg.get("asm_check", 64)
    iss = VecISS(L, post_cycles=2, max_cycles=horizon)
    lane_job = [None] * L
    free = list(range(L))[::-1]
    pending = collections.deque()
    tasks_done = False
    batch = []
    busy = 0
    tm = {"build_s": 0.0, "iss_s": 0.0, "wait_s": 0.0, "put_s": 0.0, "built": 0, "iss_cycles": 0}
    uses_total, static_total = collections.Counter(), collections.Counter()   # sent once, at the end
    t_start = time.perf_counter()
    while True:
        # refill: build programs for the free lanes
        while free and not (tasks_done and not pending):
            if not pending:
                w0 = time.perf_counter()
                try:
                    item = task_q.get(block=(busy == 0), timeout=None if busy == 0 else 0)
                except queue_mod.Empty:
                    break
                finally:
                    tm["wait_s"] += time.perf_counter() - w0
                if item is None:
                    tasks_done = True
                    break
                pending.extend(item)
                continue
            seed = pending.popleft()
            b0 = time.perf_counter()
            try:
                b = Built(seed, length, h2c_words, threads, horizon, half, asm_check)
            except Exception as e:           # e.g. make_program's layout assertions at long lengths
                batch.append(Packet(seed, threads, None, None, None, None, "error", 0, {}, {}, error=repr(e)))
                continue
            lane = free.pop()
            iss.load(lane, b.words, b.h2c, time0, threads, b.irq_mask, b.sch)
            tm["build_s"] += time.perf_counter() - b0
            tm["built"] += 1
            uses_total.update(b.uses)
            static_total.update(b.static)
            lane_job[lane] = b
            busy += 1
        if busy == 0:
            if tasks_done and not pending:
                break
            continue
        s0 = time.perf_counter()
        iss.step(step)
        tm["iss_s"] += time.perf_counter() - s0
        tm["iss_cycles"] += step
        st = iss.state
        for lane in np.nonzero((st == DONE) | (st == TIMEOUT))[0]:
            lane = int(lane)
            b = lane_job[lane]
            if b is None:
                continue
            if st[lane] == DONE:
                vec, status = to_vector(iss.result(lane), b.threads), "done"
            else:
                vec, status = None, "timeout"
            pk = Packet(b.seed, b.threads, b.words, b.wave, b.sch, vec, status, int(iss.cycles[lane]), {}, {})
            batch.append(pk)
            lane_job[lane] = None
            st[lane] = IDLE
            free.append(lane)
            busy -= 1
        if len(batch) >= cfg.get("batch", 64):
            p0 = time.perf_counter()
            out_q.put(batch)
            tm["put_s"] += time.perf_counter() - p0
            batch = []
    if batch:
        out_q.put(batch)
    # the worker's whole coverage, once, on an empty marker packet
    tm["total_s"] = time.perf_counter() - t_start
    tm["lanes"] = L
    out_q.put([Packet(-1, threads, None, None, None, None, "cov", 0, {}, {}, cov={**_cov(iss), "timing": tm,
                                                                                "uses": dict(uses_total),
                                                                                "static": dict(static_total)})])
    out_q.put(None)


def _cov(iss):
    from .iss_vec import MNEMONICS
    return {"mnemonics": MNEMONICS, "retired": iss.cov_retired.copy(), "blocked": iss.cov_blocked.copy()}


class Supply:
    """The main process's end: start the workers, hand out seed chunks, and
    yield packet batches (get(block) -> a list, [] if none is ready, None
    when every worker has finished).

    A reader thread drains the workers' queue continuously into a bounded
    buffer. Without it the pipe is read only between netlist steps: a worker's
    batch (about 1 MB) moves through the pipe only while the main process is
    reading, so most of the lanes went unfilled for lack of packets that were
    already built (workers blocked in put)."""

    def __init__(self, seeds, cfg, workers, chunk=256, buffered=None):
        import multiprocessing as mp
        import threading
        ctx = mp.get_context("spawn")
        self.task_q = ctx.Queue()
        self.out_q = ctx.Queue(maxsize=4 * workers + 8)
        for i in range(0, len(seeds), chunk):
            self.task_q.put(list(seeds[i:i + chunk]))
        for _ in range(workers):
            self.task_q.put(None)
        self.procs = [ctx.Process(target=worker, args=(cfg, self.task_q, self.out_q), daemon=True)
                      for _ in range(workers)]
        for p in self.procs:
            p.start()
        self.workers = workers
        self.buffered = buffered or 4 * workers + 8     # batches held in the main process
        self._buf = collections.deque()
        self._cv = threading.Condition()
        self._done = False
        self._error = None
        self._reader = threading.Thread(target=self._drain, name="lanes-supply", daemon=True)
        self._reader.start()
        self.t0 = time.perf_counter()

    def _drain(self):
        try:
            running = self.workers
            while running:
                item = self.out_q.get()
                if item is None:
                    running -= 1
                    continue
                with self._cv:
                    while len(self._buf) >= self.buffered:
                        self._cv.wait()
                    self._buf.append(item)
                    self._cv.notify_all()
        except BaseException as e:              # surfaced by get()
            self._error = e
        with self._cv:
            self._done = True
            self._cv.notify_all()

    def get(self, block):
        """A batch of packets, [] if none is ready (block=False), None when
        every worker has finished."""
        with self._cv:
            while not self._buf and not self._done:
                if not block:
                    return []
                self._cv.wait()
            if self._buf:
                item = self._buf.popleft()
                self._cv.notify_all()
                return item
        if self._error is not None:
            raise RuntimeError("the program supply's reader failed") from self._error
        return None

    def close(self):
        for p in self.procs:
            p.join(timeout=5)
