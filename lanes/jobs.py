"""One seed's program, as test/cosim builds it (common.make_program with the
stimulus schedule and the IRQ_MASK of the seed); built in worker processes."""
from __future__ import annotations

import collections
from dataclasses import dataclass

from .paths import ROOT  # noqa: F401  (sys.path)
from tools.tempo import isa                                            # noqa: E402
from cosim.common import make_program, irq_mask_for, MAX_CYCLES, ALL_OPS   # noqa: E402
from . import stim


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
    src, words, h2c, uses = make_program(seed, length, set(ALL_OPS), h2c_words, threads, stim=True)
    # the events of make_schedule(seed, MAX_CYCLES) with t < horizon, as a list of [t, pin, level]
    sch = stim.schedule(seed, MAX_CYCLES, keep=horizon).tolist()
    static = collections.Counter(isa.decode(w).mnemonic for w in words if w)
    return Job(seed, threads, words, h2c, irq_mask_for(seed), sch, horizon or MAX_CYCLES, uses, dict(static), src)


