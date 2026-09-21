"""The mismatch classifier names the known causes (VERIFICATION.md section 8):
seed 1941 is the A1 artefact (a timed output still queued at HALT), 4656 is
finding 15 (a SIN pop in the cycle a word completes), 5 matches outright."""
import shutil

import pytest

from lanes.netlist import BUILD

from lanes import whatif
from lanes.jobs import make_job
from lanes.netlist import load_program

pytestmark = pytest.mark.skipif(shutil.which("yosys") is None and not (BUILD / "generic.json").exists(),
                                reason="neither yosys nor a compiled generic netlist")


@pytest.mark.parametrize("seed,cause", [(1941, "A1"), (4656, "F15"), (5, "base")])
def test_classify(seed, cause):
    prog = load_program("generic")
    got, diffs = whatif.classify(prog, make_job((seed, 60, 3, 2, None)))
    assert got == cause, diffs


F15_SRC = """
        li r3, 0x10060
        scfg 0, r3
        li r3, 0x480
        sper 0, r3
        rdtime r3
        addi r3, r3, 4
        sstart 0, r3
        sin r1, 0, 1
        sin r2, 0, 1
        nop
        nop
        nop
        sin r6, 0, 1
        sstat r4, 0
        halt 1
"""

F16_SRC = """
        li r1, 255
        pincfg r1
        clrp 1
        li r1, 0x10000
        scfg 1, r1
        li r1, 0x800
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8
        setp 1
        rdtime r4
        waitt r4, 28
        li r1, 0x210000
        scfg 1, r1
        clrp 1
        sin r3, 1, 8
        halt 0
"""


@pytest.mark.parametrize("src,reg,netlist,iss,fixed", [
    (F15_SRC, 3, 0x10012, 0x10011, "F15Machine"),       # SSTAT: overrun on the netlist
    (F16_SRC, 2, 0x18, 0xF8, "F16Machine"),              # the word after a mid-word msb_first flip
])
def test_directed_reproducers(src, reg, netlist, iss, fixed):
    """VERIFICATION.md 15 and 16: the netlist differs from iss.py as recorded,
    and the what-if ISS that models the finding matches it on every key."""
    from lanes import compare as cmp
    from lanes import sim_cpu
    from tools.tempo import asm
    from tools.tempo.iss import Machine
    prog = load_program("generic")
    w = asm.assemble(src)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, w, [], 1, 0, [])
    nl.run_until_done()
    got = nl.result(0)
    assert got["regs"][reg] == netlist
    assert whatif.iss_run_with(Machine, w, [], 0, 1, [], 0, 64)["regs"][reg] == iss
    assert cmp.compare(whatif.iss_run_with(getattr(whatif, fixed), w, [], 0, 1, [], 0, 64), got) == []


F17_WATCH = "watch 0, 2\nli r3, 40\nwaite r2, r3\nrdstat r4\nhalt 0\n"
F17_INP = "inp r1\ninp r2\nhalt 0\n"
F18_SRC = """
        li r1, 176226
        scfg 0, r1
        sstart 0, r0
        li r2, 0x89ABCDEF
        sout 0, r2, 32
        nop
        nop
        li r4, 31
L1:
        setp 0x1000
        clrp 0x1000
        djnz r4, L1
        nop
        nop
        sstat r3, 0
        halt 0
"""


@pytest.mark.parametrize("src,reg,netlist,iss", [
    (F17_WATCH, 1, 0x29, 0x2),        # 17: no phantom rising edge on a pulled-up pin at the first instruction
    (F17_INP, 0, 0x200FF, 0x0),       # 17: PINS already settled at TIME 1
    (F18_SRC, 2, 0x2014, 0x14),       # 18: tx_bits_left 32 after the 5-bit position counter wraps
])
def test_directed_reproducers_17_18(src, reg, netlist, iss):
    from lanes import compare as cmp
    from lanes import sim_cpu
    from tools.tempo import asm
    from tools.tempo.iss import Machine
    prog = load_program("generic")
    w = asm.assemble(src)
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, w, [], 1, 0, [])
    nl.run_until_done()
    got = nl.result(0)
    assert got["regs"][reg] == netlist
    assert whatif.iss_run_with(Machine, w, [], 0, 1, [], 0, 64)["regs"][reg] == iss
    assert cmp.compare(whatif.iss_run_with(whatif.F17Machine, w, [], 0, 1, [], 0, 64), got) == []


def _one_lane(prog, job, sch):
    from lanes import sim_cpu
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, sch)
    nl.run_until_done()
    st = int(nl.state[0])
    return st, (nl.result(0) if st == sim_cpu.DONE else None)


def test_classify_many_matches_classify():
    """Batched classification gives classify's verdict and diffs, seed by seed."""
    prog = load_program("generic")
    jobs = [make_job((s, 60, 3, 2, None)) for s in (1941, 4656, 10285, 5)]
    assert whatif.classify_many(prog, jobs) == [whatif.classify(prog, j) for j in jobs]


def test_netlist_results_lanes_independent():
    """A lane of the batched netlist reads exactly what a one-lane run reads,
    whatever lane (and 64-lane word) it sits in and whatever runs beside it:
    generated two-thread seeds and the single-thread directed reproducers of
    findings 15, 17 and 18, placed in the second and third words."""
    from types import SimpleNamespace
    from cosim.common import MAX_CYCLES
    from cosim.stimulus import make_schedule
    from tools.tempo import asm
    prog = load_program("generic")
    cases = []
    for s in (1941, 4656, 10285):
        cases.append((make_job((s, 60, 3, 2, None)), make_schedule(s, MAX_CYCLES)))
    for src in (F15_SRC, F17_WATCH, F17_INP, F18_SRC):
        cases.append((SimpleNamespace(words=asm.assemble(src), h2c=[], threads=1, irq_mask=0), []))
    filler = make_job((5, 60, 3, 2, None))
    fsch = make_schedule(5, MAX_CYCLES)
    jobs, schs, where = [filler] * 64, [fsch] * 64, []
    for k, (job, sch) in enumerate(cases):
        if k == 4:                              # the rest start in the third word
            jobs, schs = jobs + [filler] * (128 - len(jobs)), schs + [fsch] * (128 - len(schs))
        where.append(len(jobs))
        jobs.append(job)
        schs.append(sch)
    got = whatif.netlist_results(prog, jobs, schs)
    for (job, sch), i in zip(cases, where):
        assert got[i] == _one_lane(prog, job, sch), f"lane {i}"
    assert got[0] == got[63] == _one_lane(prog, filler, fsch)


def test_chunk_tasks():
    seeds = list(range(1000, 1700))
    for workers in (1, 3, 16, 1000):
        tasks = whatif.chunk_tasks(seeds, workers, 60, 3, 2, "generic", 0, 64, 1)
        assert [s for t in tasks for s in t[0]] == seeds
        assert all(1 <= len(t[0]) <= whatif.BATCH for t in tasks)
        if len(seeds) <= workers * whatif.BATCH:         # one round: no more chunks than workers
            assert len(tasks) <= workers
    assert whatif.chunk_tasks([], 16, 60, 3, 2, "generic", 0, 64, 1) == []
