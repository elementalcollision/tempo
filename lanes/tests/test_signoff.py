"""M5: the signoff netlist (sg13cmos5l cells from the liberty file, the SRAM
macro as the per-lane array) as the simulated design: same start phase, the
same compared state as the generic-gate netlist lane for lane, the recovered
names trace like the generic netlist, and the Metal evaluator is bit-identical
to the CPU evaluator on it."""

import numpy as np
import pytest

from lanes import sim_cpu
from lanes.jobs import run_chunk
from lanes.netlist import load_program
from lanes.run import calibrate_start
from lanes.tests.buildenv import REASON, can_load

# built here, or copied with lanes/build/*.sources.json (load_program refuses a copy whose recorded
# sources are not the routed netlist and RTL here)
pytestmark = pytest.mark.skipif(not (can_load("generic") and can_load("signoff")), reason=REASON)


@pytest.fixture(scope="module")
def progs():
    return load_program("generic"), load_program("signoff")


def test_signoff_structure(progs):
    g, s = progs
    assert s.stats["flops"] >= g.stats["flops"]
    assert "u_top.pout_q" in s.stats["recovered_names"]        # placement renamed POUT[15:10]
    assert calibrate_start(s)[0] == 0


def test_signoff_equals_generic(progs):
    g, s = progs
    pk = run_chunk((list(range(1, 129)), 60, 3, 2, 16384, 1, 0, 128))
    vec = []
    for p in (g, s):
        nl = sim_cpu.NetlistLanes(p, 2, post_cycles=64, max_cycles=16384)
        for lane, q in enumerate(pk):
            nl.load_arrays(lane, q.words, q.wave, q.sch, q.threads, q.seed)
        nl.run_until_done()
        vec.append(nl.result_vectors(np.arange(128)))
    assert np.array_equal(vec[0], vec[1])


def test_signoff_mlx_bit_identical(progs):
    pytest.importorskip("mlx.core")
    from lanes import sim_mlx
    _, s = progs
    pk = run_chunk((list(range(200, 264)), 60, 3, 2, 16384, 1, 0, 64))
    cpu = sim_cpu.NetlistLanes(s, 1, post_cycles=16, max_cycles=16384)
    gpu = sim_mlx.MlxLanes(s, 1, post_cycles=16, max_cycles=16384, K=32)
    for lane, q in enumerate(pk):
        for sim in (cpu, gpu):
            sim.load_arrays(lane, q.words, q.wave, q.sch, q.threads, q.seed)
    while cpu.busy():
        cpu.step(32)
        gpu.step(32)
        assert np.array_equal(cpu.sim.V[s.q_lo:s.dout_hi], gpu.state_planes())
    assert np.array_equal(cpu.result_vectors(np.arange(64)), gpu.result_vectors(np.arange(64)))
