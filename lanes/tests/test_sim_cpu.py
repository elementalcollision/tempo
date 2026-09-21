"""M1: the compiled generic-gate netlist of the RTL on the bit-sliced CPU
evaluator reproduces cosim.common.iss_run (the ISS equals the RTL on these
seeds, so it is a valid oracle): one lane per seed for seeds 1..8, then 64
lanes carrying 64 different seeds; plus the boot over SPI and the start-phase
calibration."""
import shutil

import pytest

from lanes.netlist import BUILD

from lanes import compare as cmp
from lanes import sim_cpu
from lanes.jobs import make_job
from lanes.netlist import load_program
from lanes.run import calibrate_start
from tools.tempo import asm
from cosim.common import iss_run, PROBE_SRC, calibrate

pytestmark = pytest.mark.skipif(shutil.which("yosys") is None and not (BUILD / "generic.json").exists(),
                                reason="neither yosys nor a compiled generic netlist")


@pytest.fixture(scope="module")
def prog():
    return load_program("generic")


@pytest.mark.parametrize("half", [1, 4])
@pytest.mark.parametrize("h2c", [[], [7, 8, 9]])
def test_start_phase(prog, half, h2c):
    """The probe gives the RTL harness's calibration (the first instruction sees
    TIME 1) at any SCK rate and whatever traffic precedes the CTRL write."""
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=2, half=half)
    nl.check_time = True
    nl.load(0, asm.assemble(PROBE_SRC), h2c, 1, 0)
    nl.run_until_done(20_000)
    assert nl.state[0] == sim_cpu.DONE
    assert calibrate(nl.regs(0, 0)[:3]) == 0


def test_boot_writes_arrive(prog):
    """IRQ_MASK, the H2C words and the run bits land at SCK = clk/2."""
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=2)
    nl.load(0, asm.assemble("waitt r0, 400\nhalt 0\n"), [0xDEADBEEF, 1, 0x80000000], 2, 0x2A5)
    while nl.state[0] == sim_cpu.BOOT:
        nl.step()
    g = lambda n: nl._get(n, 0)  # noqa: E731
    assert g("u_top.irq_mask") == 0x2A5
    assert g("u_top.run") == 3
    assert g("u_top.h_h2c_level") == 3
    head = g("u_top.u_sys.u_h2c_fifo.head_r")
    assert [g(f"u_top.u_sys.u_h2c_fifo.mem[{(head + i) % 4}]") for i in range(3)] == [0xDEADBEEF, 1, 0x80000000]


def _check(prog, seeds, W, post=2):
    nl = sim_cpu.NetlistLanes(prog, W, post_cycles=post, keep_events=True)
    exp = {}
    for lane, seed in enumerate(seeds):
        job = make_job((seed, 60, 3, 2, 30_000))
        exp[seed] = cmp.from_iss_state(iss_run(job.words, job.h2c, 0, 2, job.schedule, job.irq_mask))
        nl.load(lane, job.words, job.h2c, 2, job.irq_mask, job.schedule)
    nl.run_until_done()
    bad = {}
    for lane, seed in enumerate(seeds):
        assert nl.state[lane] == sim_cpu.DONE, f"seed {seed}: {sim_cpu.STATE_NAMES[nl.state[lane]]}"
        d = cmp.compare(exp[seed], nl.result(lane))
        if d:
            bad[seed] = d
    assert not bad, bad
    assert sum(len(v["pin_events"]) for v in exp.values()) > 10 * len(seeds)     # the edges are really compared


def test_m1_seeds_1_to_8(prog):
    _check(prog, range(1, 9), 1)


@pytest.mark.slow
def test_m1_64_lanes(prog):
    _check(prog, range(1, 65), 1, post=64)


def test_refill_matches_fresh(prog):
    """A lane reloaded while its neighbours run ends in the same state as a
    lane loaded into an idle simulator."""
    a, b = make_job((11, 60, 3, 2, 30_000)), make_job((12, 60, 3, 2, 30_000))
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=8)
    nl.load(0, a.words, a.h2c, 2, a.irq_mask, a.schedule)
    nl.load(1, b.words, b.h2c, 2, b.irq_mask, b.schedule)
    nl.step(300)
    nl.load(1, a.words, a.h2c, 2, a.irq_mask, a.schedule)       # lane 1 restarts seed 11 mid-run
    nl.run_until_done()
    ra, rb = nl.result(0), nl.result(1)
    assert cmp.compare(ra, rb) == []


def test_calibrate_start(prog):
    assert calibrate_start(prog)[0] == 0
