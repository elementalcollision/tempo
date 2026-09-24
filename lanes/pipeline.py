"""Streaming program supply for the harness: long-lived worker processes that
each build programs and run them on one many-lane ISS (lanes.fastiss, a C
port of tools/tempo/iss.py, or lanes.iss_vec's VecISS when fastiss is
unavailable), refilling its lanes as programs finish, and send finished
packets to the main process.

Why: a worker per chunk of seeds (jobs.run_chunk) restarts the vectorised ISS
for every chunk and waits for the chunk's slowest program with most lanes
idle; the ISS's per-cycle cost is mostly fixed, so it is only efficient with
thousands of busy lanes. Here each worker keeps L lanes busy for the whole
run. Building a program is also cheaper than jobs.make_job:

    fastgen       the program (image, H2C words, category counts) from
                  lanes.fastgen, a C port of gen.py's generation and of the
                  assembly of its text (identical results); when fastgen is
                  unavailable or declines a seed, gen.py's text assembled by
                  lanes.fastasm (identical words; tools.tempo.asm for anything
                  it does not cover)
    schedule      lanes.stim.schedule_packed straight into the packed format
                  both simulators load
    static counts from the ISS's decode table, vectorised
    ISS           lanes.fastiss.make_iss: a FastISS when fastiss is available
                  (built, self-tested, its reference unchanged), else a VecISS,
                  for the whole worker (never a mix); both give the same
                  packets and coverage (tests/test_fastiss.py), and the worker's
                  timing says which one ran ("iss")

Both simulators run the words a worker builds, so a wrong word would never
show as a mismatch: a sample of the seeds is checked, and a difference fails
that seed. A program from fastgen, every fastgen_check-th seed (default
FASTGEN_CHECK = 256), is rebuilt by the full reference path (gen.py assembled
by tools.tempo.asm: image, thread-0 length, category counts, H2C words); one
from gen.py, every asm_check-th seed (default 64), has its text assembled by
tools.tempo.asm too and the words compared (the rest is gen.py's own).

Everything a packet carries is exactly what jobs.make_job + run_chunk would
produce for the same seed (tests/test_pipeline.py), except the category and
static instruction counts: a worker sums them over its programs and sends the
totals once, on its final "cov" packet (the harness only reports totals).
"""
from __future__ import annotations

import array
import collections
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

# LANES_FASTASM=0: tools.tempo.asm instead of fastasm for gen.py's text (A/B runs; fastgen's programs do
# not go through an assembler, so a tools.tempo.asm-only run also needs LANES_FASTGEN=0)
if os.environ.get("LANES_FASTASM", "1") == "0":
    fastasm = None
else:
    try:
        from . import fastasm
    except ImportError:              # the fast assembler is optional: tools.tempo.asm is always right
        fastasm = None

try:                                 # LANES_FASTGEN=0 (or no C compiler): gen.py + fastasm, as before
    from . import fastgen            # compiled and self-tested on first use, not on import
except ImportError:
    fastgen = None

try:                                 # LANES_FASTISS=0 (or no C compiler): VecISS, as before
    from . import fastiss            # compiled and self-tested on first use (make_iss), not on import
except ImportError:
    fastiss = None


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
    (undefined encodings count as NOP), in the order of first mnemonic index."""
    global _MN
    from .iss_vec import DECODE_TABLE, MNEMONICS
    if _MN is None:
        _MN = [m if not m.startswith("ILL_") else "NOP" for m in MNEMONICS]
    w = words[words != 0]
    ids = DECODE_TABLE[((w >> 22) & 0x3F0) | ((w >> 16) & 0xF)]
    n = np.bincount(ids, minlength=len(_MN))
    nz = np.flatnonzero(n)
    c = {}
    for i, k in zip(nz.tolist(), n[nz].tolist()):
        m = _MN[i]
        c[m] = c.get(m, 0) + k
    return c


_U32 = next((c for c in "IL" if array.array(c).itemsize == 4), None)     # array.array's uint32 typecode


def _uint32(words):
    """np.asarray(words, dtype=np.uint32) for the assembler's list of words,
    through array.array (a quarter of the cost; anything it refuses goes the
    numpy way)."""
    if _U32 is not None and type(words) is list:
        try:
            return np.array(array.array(_U32, words), dtype=np.uint32)
        except (TypeError, OverflowError, ValueError):
            pass
    return np.asarray(words, dtype=np.uint32)


BUILT_BY = collections.Counter()      # programs this process built, by source: "fastgen" / "gen.py"

# a worker checks every FASTGEN_CHECK-th program from fastgen against the full reference path
# (~2.6 ms a check on a loaded M5 Max: 1 in 64 was 16% of a program's build, 1 in 256 is ~4%);
# fastgen was verified on 7.1 million seeds and is off whenever its reference changes (fastgen.REFERENCE)
FASTGEN_CHECK = 256


def build_program(seed, length, h2c_words, threads, asm_check=0, fastgen_check=None):
    """(words, h2c, uses) of make_program(seed, length, ALL_OPS, h2c_words,
    threads, stim_on=True), or its AssertionError: from lanes.fastgen when it
    is available and reproduces the seed, else gen.py + fastasm.

    Both simulators run these words, so a wrong word would not show as a
    mismatch: a result from fastgen, when fastgen_check (default: asm_check)
    and seed % fastgen_check == 0, is compared with the full reference path
    (fastgen.reference_program: cosim.common.make_program itself, gen.py
    assembled by tools.tempo.asm; words, thread-0 length, category counts, H2C
    words, or the same AssertionError), and any difference raises
    AssertionError; on the fallback path, when asm_check and seed % asm_check
    == 0, fastasm's words are compared with tools.tempo.asm's, as before."""
    fcheck = asm_check if fastgen_check is None else fastgen_check
    check = bool(asm_check) and seed % asm_check == 0
    if fastgen is not None and fastgen.available():
        fast = err = None
        try:
            fast = fastgen.make_program(seed, length, ALL_OPS, h2c_words, threads, True, array=True)
        except fastgen.Unsupported:
            pass
        except AssertionError as e:          # make_program's layout checks, reproduced
            err = e
        if fast is not None or err is not None:
            if fcheck and seed % fcheck == 0:
                _check_fastgen(seed, length, h2c_words, threads, fast, err)
            if err is not None:
                raise err
            BUILT_BY["fastgen"] += 1
            return fast[1], fast[2], fast[3]
    src, words, h2c, uses = make_program(seed, length, ALL_OPS, h2c_words, threads, True)
    if check and fastasm is not None:
        ref = tasm.assemble(src)
        if list(words) != list(ref):
            raise AssertionError(f"lanes.fastasm disagrees with tools.tempo.asm on seed {seed}")
    BUILT_BY["gen.py"] += 1
    return words, h2c, uses


def _check_fastgen(seed, length, h2c_words, threads, fast, err):
    """fastgen's result (fast, or the AssertionError err) against the full reference path."""
    try:
        ref, rerr = fastgen.reference_program(seed, length, ALL_OPS, h2c_words, threads, True), None
    except Exception as e:                   # noqa: BLE001  (compared below)
        ref, rerr = None, e
    what = "lanes.fastgen disagrees with the reference (gen.py + tools.tempo.asm)"
    if err is not None or rerr is not None:
        if err is None or rerr is None or repr(err) != repr(rerr):
            fa = repr(err) if err is not None else "a program"
            ra = repr(rerr) if rerr is not None else "a program"
            raise AssertionError(f"{what} on seed {seed}: fastgen gives {fa}, the reference {ra}")
        return
    d = fastgen.diff(fast, ref)
    if d:
        raise AssertionError(f"{what} on seed {seed}: " + "; ".join(d))


class Built:
    """One seed's program, ready for the ISS and the netlist lanes."""
    __slots__ = ("seed", "threads", "words", "h2c", "irq_mask", "sch", "wave", "uses", "static")

    def __init__(self, seed, length, h2c_words, threads, horizon, half, asm_check=0, fastgen_check=None):
        words, h2c, uses = build_program(seed, length, h2c_words, threads, asm_check, fastgen_check)
        self.seed, self.threads, self.h2c, self.uses = seed, threads, h2c, uses
        self.words = _uint32(words)
        self.irq_mask = irq_mask_for(seed)
        self.sch = stim.schedule_packed(seed, MAX_CYCLES, keep=horizon)
        self.wave = host.boot_wave_np(h2c, self.irq_mask, threads, half)
        self.static = static_counts(self.words)


def _exit_with_parent():
    """A worker blocked in a pipe (waiting for seeds, or for the main
    process to take a batch) would outlive a main process killed by SIGTERM
    or SIGKILL; this thread ends it when the parent goes."""
    import multiprocessing as mp
    import multiprocessing.connection
    import os
    import threading
    parent = mp.parent_process()
    if parent is None:
        return

    def watch():
        multiprocessing.connection.wait([parent.sentinel])
        os._exit(1)
    threading.Thread(target=watch, name="lanes-parent-watch", daemon=True).start()


def worker(cfg, task_conn, out_conn):
    """A long-lived worker: seed chunks from its own pipe task_conn (None
    ends), packets to its own pipe out_conn in batches (None after the last)."""
    _exit_with_parent()
    if cfg.get("nice"):
        import os
        os.nice(cfg["nice"])
    from .iss_vec import VecISS, DONE, TIMEOUT, IDLE
    L, horizon, length, h2c_words, threads, half, time0 = (cfg[k] for k in (
        "iss_lanes", "horizon", "len", "h2c", "threads", "half", "time0"))
    step = cfg.get("iss_step", 16)
    asm_check = cfg.get("asm_check", 64)
    fastgen_check = cfg.get("fastgen_check", FASTGEN_CHECK)
    # one engine for the whole worker: FastISS when fastiss is available, else VecISS
    iss = fastiss.make_iss(L, post_cycles=2, max_cycles=horizon) if fastiss is not None else \
        VecISS(L, post_cycles=2, max_cycles=horizon)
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
                    if busy and not task_conn.poll(0):
                        break
                    if not busy and batch and not task_conn.poll(0):
                        # about to wait for seeds with nothing running: send what is finished first,
                        # or a block the fleet is waiting on could never complete
                        out_conn.send(batch)
                        batch = []
                    item = task_conn.recv()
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
                b = Built(seed, length, h2c_words, threads, horizon, half, asm_check, fastgen_check)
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
        fin = [lane for lane in np.flatnonzero((st == DONE) | (st == TIMEOUT)).tolist() if lane_job[lane] is not None]
        done = [lane for lane in fin if st[lane] == DONE]
        # the finished lanes' readout vectors in one go (row k = to_vector(iss.result(lane), threads))
        vecs = dict(zip(done, iss.readout_vectors(done, [lane_job[lane].threads for lane in done]))) if done else {}
        for lane in fin:
            b = lane_job[lane]
            if lane in vecs:
                vec, status = vecs[lane], "done"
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
            out_conn.send(batch)
            tm["put_s"] += time.perf_counter() - p0
            batch = []
    if batch:
        out_conn.send(batch)
    # the worker's whole coverage, once, on an empty marker packet
    tm["total_s"] = time.perf_counter() - t_start
    tm["lanes"] = L
    tm["fastgen"] = BUILT_BY["fastgen"]           # programs that came from lanes.fastgen (the rest: gen.py)
    tm["gen_py"] = BUILT_BY["gen.py"]
    tm["iss"] = getattr(iss, "engine", "VecISS")    # the ISS this worker ran: "fastiss" or "VecISS"
    out_conn.send([Packet(-1, threads, None, None, None, None, "cov", 0, {}, {}, cov={**_cov(iss), "timing": tm,
                                                                                "uses": dict(uses_total),
                                                                                "static": dict(static_total)})])
    out_conn.send(None)
    out_conn.close()


def _cov(iss):
    from .iss_vec import MNEMONICS
    return {"mnemonics": MNEMONICS, "retired": iss.cov_retired.copy(), "blocked": iss.cov_blocked.copy()}


class SeedRange:
    """A seed sequence (e.g. a range) as a SeedSource: next_chunk(n) gives the
    next n seeds, None when they are all given out."""

    def __init__(self, seeds):
        self.seeds, self.pos = seeds, 0

    def __len__(self):
        return len(self.seeds)

    def next_chunk(self, n):
        if self.pos >= len(self.seeds):
            return None
        c = list(self.seeds[self.pos:self.pos + n])
        self.pos += n
        return c


class Supply:
    """The main process's end: start the workers, hand out seed chunks, and
    yield packet batches (get(block) -> a list, [] if none is ready, None
    when every worker has finished).

    Each worker has its own pipe for seeds and its own pipe for packets, so a
    worker that dies (OOM kill, crash), even in the middle of sending a 1 MB
    batch, only closes its own pipes: the reader sees end of file there,
    records the worker in .dead (its seeds in flight are lost, and the
    callers report them), and every other worker goes on. A reader thread
    receives the batches into a bounded buffer as they come (read only
    between netlist steps, most lanes went unfilled) and keeps each worker
    holding about iss_lanes + chunk seeds, counting the packets that come back."""

    def __init__(self, seeds, cfg, workers, chunk=256, buffered=None):
        import multiprocessing as mp
        import threading
        ctx = mp.get_context("spawn")
        # seed chunks are made as needed, so a sweep over millions of seeds
        # (a range) is never materialised at once; a source (SeedSource) may
        # also have none yet and more later (lanes.fleet hands out blocks)
        self._source = seeds if hasattr(seeds, "next_chunk") else SeedRange(seeds)
        self._chunk = chunk
        self._limit = cfg["iss_lanes"] + chunk        # seeds a worker holds (in its ISS and queued)
        self.procs, self._task, self._out = [], [], []
        for _ in range(workers):
            r_task, w_task = ctx.Pipe(duplex=False)
            r_out, w_out = ctx.Pipe(duplex=False)
            p = ctx.Process(target=worker, args=(cfg, r_task, w_out), daemon=True)
            p.start()
            r_task.close()                # the worker holds these ends alone, so its death is EOF here
            w_out.close()
            self.procs.append(p)
            self._task.append(w_task)
            self._out.append(r_out)
        self.workers = workers
        self.dead = []                    # workers that exited without finishing
        self._held = [0] * workers        # seeds sent to a worker whose packets have not come back
        self._fed = [False] * workers     # the worker has its final None
        self._exhausted = False
        self.buffered = buffered or 4 * workers + 8     # batches held in the main process
        self._buf = collections.deque()
        self._cv = threading.Condition()
        self._done = False
        self._error = None
        for i in range(workers):
            self._top_up(i)
        self._reader = threading.Thread(target=self._drain, name="lanes-supply", daemon=True)
        self._reader.start()
        self.t0 = time.perf_counter()

    def _top_up(self, i):
        """Send worker i seed chunks until it holds about _limit seeds; once
        the seeds run out, every worker gets its final None."""
        while not self._fed[i] and not self._exhausted and self._held[i] < self._limit:
            c = self._source.next_chunk(self._chunk)
            if c is None:
                self._exhausted = True
                break
            if not len(c):                         # none yet: tried again on the next packet or timeout
                break
            if not self._send(i, c):
                return
            self._held[i] += len(c)
        if self._exhausted:
            for j in range(self.workers):
                if not self._fed[j]:
                    self._fed[j] = True
                    self._send(j, None)

    def _send(self, i, item):
        try:
            self._task[i].send(item)
            return True
        except (BrokenPipeError, EOFError, OSError):   # the worker is gone; its reader side reports it
            self._fed[i] = True
            return False

    def _drain(self):
        from multiprocessing.connection import wait
        try:
            live = dict(enumerate(self._out))          # worker -> packet pipe still open
            while live:
                conns = {c: i for i, c in live.items()}
                sents = {self.procs[i].sentinel: i for i in live}
                ready = wait(list(conns) + list(sents), timeout=1.0)
                if not ready and not self._exhausted:   # idle workers wait for seeds a source may now have
                    for i in live:
                        self._top_up(i)
                for obj in ready:
                    i = conns.get(obj, sents.get(obj))
                    if i not in live:
                        continue
                    exited = obj in sents
                    while True:                # an exited worker's pipe holds only whole messages and EOF
                        try:
                            item = live[i].recv()
                        except (EOFError, OSError):
                            self._lost(i)
                            del live[i]
                            break
                        if item is None:       # the worker finished
                            live.pop(i).close()
                            break
                        self._held[i] -= sum(1 for p in item if p.seed >= 0)
                        self._top_up(i)
                        self._put(item)
                        if not exited:
                            break
        except BaseException as e:              # surfaced by get()
            self._error = e
        with self._cv:
            self._done = True
            self._cv.notify_all()

    def _lost(self, i):
        p = self.procs[i]
        p.join(timeout=2)
        self.dead.append({"pid": p.pid, "exitcode": p.exitcode, "seeds_lost": self._held[i]})
        self._fed[i] = True
        print(f"program supply: worker {p.pid} exited with code {p.exitcode} before finishing; "
              f"the {self._held[i]} seeds it held are lost", flush=True)

    def _put(self, item):
        with self._cv:
            while len(self._buf) >= self.buffered:
                self._cv.wait()
            self._buf.append(item)
            self._cv.notify_all()

    def get(self, block, timeout=None):
        """A batch of packets, [] if none is ready (block=False, or none came
        within timeout seconds), None when every worker has finished (or died:
        see .dead)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while not self._buf and not self._done:
                if not block:
                    return []
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return []
                self._cv.wait(left)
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

    def terminate(self):
        """Abort: stop the workers now (after an exception or a signal)."""
        for p in self.procs:
            if p.is_alive():
                p.terminate()
        for p in self.procs:
            p.join(timeout=5)
