"""The mismatch classifier names the known causes (VERIFICATION.md section 8):
seed 1941 is the A1 artefact (a timed output still queued at HALT), 4656 is
finding 15 (a SIN pop in the cycle a word completes), 5 matches outright."""
import shutil

import pytest

from lanes import whatif
from lanes.jobs import make_job
from lanes.netlist import load_program

pytestmark = pytest.mark.skipif(shutil.which("yosys") is None, reason="yosys not installed")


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
