"""One seed's program, as test/cosim builds it (common.make_program with the
stimulus schedule and the IRQ_MASK of the seed); built in worker processes."""
from __future__ import annotations

import collections
from dataclasses import dataclass

from .paths import ROOT  # noqa: F401  (sys.path)
from tools.tempo import isa                                            # noqa: E402
from cosim.common import make_program, irq_mask_for, MAX_CYCLES, ALL_OPS   # noqa: E402
from . import stim
import random  # noqa: E402

from tools.tempo import asm as tasm                                   # noqa: E402
from cosim.gen import Gen, FIFO_DEPTH, gen_kwargs                      # noqa: E402
from cosim.common import T1_ORG, DATA_WORD0                           # noqa: E402


def _words_before_end(src):
    """len(tasm.assemble(src)) for generator output (instructions and data
    words from address 0, no .org), from the assembler's first pass only:
    the address of a label appended at the end."""
    text = src + "\n__lanes_end__:\n"
    lines = tasm._flatten_text(text, "<string>", tasm.REPO_ROOT, tasm.REPO_ROOT, ())
    a = tasm.Assembler()
    a._pass1(tasm._classify(lines))
    return a.symbols["__lanes_end__"] // 4


def fast_make_program(seed, length, ops, h2c_words, threads=1, stim=False):
    """cosim.common.make_program, with the thread-0 length check done by the
    assembler's first pass instead of a second full assembly (the same
    source, words, H2C words and category counts: lanes/tests/test_jobs.py)."""
    ops = set(ops)
    if threads == 1:
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, stim=stim, **gen_kwargs(ops))
        src = g0.generate()
        uses = dict(g0.uses)
    else:
        ops0 = ops - {"ser_slave"}
        if seed % 2 == 0:
            n0 = random.Random(seed ^ 0xF1F0).randint(0, h2c_words)
            fifo0 = dict(fifo_quota=(n0, FIFO_DEPTH // 2))
            fifo1 = dict(fifo_quota=(h2c_words - n0, FIFO_DEPTH - FIFO_DEPTH // 2))
        else:
            fifo0 = fifo1 = dict(blocking_fifo=False)
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, label_prefix="L", ser_units=(0,),
                 sig_bits=(0, 1, 2), handshake_bit=3, wait_bits=(7,), stim=stim, **fifo0, **gen_kwargs(ops0))
        g1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L", ser_units=(1,),
                 sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim, **fifo1, **gen_kwargs(ops0))
        src0 = g0.generate()
        src1 = g1.generate()
        n0 = _words_before_end(src0)
        assert n0 <= T1_ORG, f"thread 0 program too long ({n0} words) for the .org {T1_ORG:#x} layout"
        src = src0 + f"\n.org {T1_ORG:#x}\n" + src1
        uses = dict(g0.uses)
        for k, v in g1.uses.items():
            uses["t1:" + k] = v
    words = tasm.assemble(src)
    assert len(words) <= DATA_WORD0, f"program image ({len(words)} words) overlaps the data area"
    rng = random.Random(seed ^ 0x5EED)
    h2c = [rng.getrandbits(32) for _ in range(h2c_words)]
    return src, words, h2c, uses


def parse_seeds(s):
    """"1-100,200,300-310" -> list of ints."""
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


@dataclass
class Job:
    seed: int
    threads: int
    words: list
    h2c: list
    irq_mask: int
    schedule: list
    horizon: int
    uses: dict
    static: dict
    src: str = ""


def make_job(args):
    seed, length, h2c_words, threads, horizon = args
    src, words, h2c, uses = fast_make_program(seed, length, set(ALL_OPS), h2c_words, threads, stim=True)
    # the events of make_schedule(seed, MAX_CYCLES) with t < horizon (all of them for None), as a list
    # of [t, pin, level]; job.horizon is that cut (0 keeps no event), which whole_schedule relies on
    horizon = MAX_CYCLES if horizon is None else horizon
    sch = stim.schedule(seed, MAX_CYCLES, keep=horizon).tolist()
    static = collections.Counter(isa.decode(w).mnemonic for w in words if w)
    return Job(seed, threads, words, h2c, irq_mask_for(seed), sch, horizon, uses, dict(static), src)


def whole_schedule(job):
    """The seed's whole stimulus schedule, make_schedule(seed, MAX_CYCLES):
    job.schedule when the job carries all of it (make_job without a horizon,
    or with one of MAX_CYCLES or more: job.horizon is the cut its schedule
    was made with; the same events as [t, pin, level] lists,
    lanes/tests/test_stim.py), so the classifier does not draw it a second
    time; else make_schedule."""
    if getattr(job, "horizon", 0) >= MAX_CYCLES and getattr(job, "schedule", None) is not None:
        return job.schedule
    from cosim.stimulus import make_schedule                           # noqa: E402
    return make_schedule(job.seed, MAX_CYCLES)


def inputs_digest(words, wave, sch):
    """A short digest (16 hex digits) of everything a netlist lane is given:
    the program image, the boot waveform and the packed stimulus schedule
    (a Packet's words, wave and sch, as handed to the engine, not read back
    from it). lanes.sweep compares it with its own rebuild of the seed
    before it classifies from the lane's readout vector."""
    import hashlib
    import numpy as np
    h = hashlib.blake2b(digest_size=8)
    for a, dt in ((words, "<u4"), (wave, "u1"), (sch, "<u4")):
        a = np.ascontiguousarray(a, dtype=dt).ravel()
        h.update(len(a).to_bytes(8, "little"))
        h.update(a.tobytes())
    return h.hexdigest()




# ==========================================================================
# packets: what a worker process hands the netlist lanes
# ==========================================================================

@dataclass
class Packet:
    """One seed, ready for a netlist lane, with the ISS's verdict attached."""
    seed: int
    threads: int
    words: object            # np.uint32 program image
    wave: object             # np.uint8 boot waveform (lanes.host)
    sch: object              # np.uint32 packed stimulus events (sim_cpu.pack_schedule), t < horizon
    iss: object              # np.uint32 readout vector (lanes.readout) or None
    iss_status: str          # "done" | "timeout" (ran past the horizon: re-run with the whole schedule)
    iss_cycles: int
    uses: dict
    static: dict
    cov: object = None       # on the first packet of a chunk: the chunk's dynamic coverage
    error: str = ""          # iss_status "error": why the program could not be built


_ISS = {}


def _vec_iss(L, max_cycles):
    from .iss_vec import VecISS
    key = (L, max_cycles)
    if key not in _ISS:
        _ISS.clear()
        _ISS[key] = VecISS(L, post_cycles=2, max_cycles=max_cycles)
    return _ISS[key]


def run_chunk(args):
    """Worker: build the jobs of `seeds` and run them on the vectorised ISS
    (L lanes, refilled as programs finish); returns their Packets."""
    import numpy as np
    from . import host
    from .iss_vec import DONE, TIMEOUT, IDLE
    from .readout import to_vector
    from .sim_cpu import pack_schedule
    seeds, length, h2c_words, threads, horizon, half, time0, L = args
    jobs, failed = [], []
    for s in seeds:
        try:
            jobs.append(make_job((s, length, h2c_words, threads, horizon)))
        except Exception as e:           # e.g. make_program's layout assertions at long --len
            failed.append(Packet(s, threads, None, None, None, None, "error", 0, {}, {}, error=repr(e)))
    iss = _vec_iss(min(L, max(64, len(jobs))), horizon)
    iss.state[:] = IDLE
    iss.cov_retired[:] = 0
    iss.cov_blocked[:] = 0
    lane_job = [None] * iss.L
    out = {}
    todo = list(range(len(jobs)))
    while todo or any(j is not None for j in lane_job):
        for lane in range(iss.L):
            if lane_job[lane] is None and todo:
                k = todo.pop()
                j = jobs[k]
                iss.load(lane, j.words, j.h2c, time0, j.threads, j.irq_mask, j.schedule)
                lane_job[lane] = k
        iss.step(64)
        for lane in np.nonzero((iss.state == DONE) | (iss.state == TIMEOUT))[0]:
            k = lane_job[lane]
            if k is None:
                continue
            j = jobs[k]
            if iss.state[lane] == DONE:
                out[k] = ("done", to_vector(iss.result(int(lane)), j.threads), int(iss.cycles[lane]))
            else:
                out[k] = ("timeout", None, int(iss.cycles[lane]))
            lane_job[lane] = None
            iss.state[lane] = IDLE
    pk = []
    for k, j in enumerate(jobs):
        status, vec, cyc = out[k]
        pk.append(Packet(j.seed, j.threads, np.asarray(j.words, dtype=np.uint32),
                         host.boot_wave(j.h2c, j.irq_mask, j.threads, half), pack_schedule(j.schedule),
                         vec, status, cyc, j.uses, j.static))
    pk += failed
    if pk:
        from .iss_vec import MNEMONICS
        pk[0].cov = {"mnemonics": MNEMONICS, "retired": iss.cov_retired.copy(), "blocked": iss.cov_blocked.copy()}
    return pk
