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
