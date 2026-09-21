"""The Metal kernel's threadgroups (sim_mlx: PARTS SIMD groups over 32 words)
with several of them in one launch, a partial last one, and other part counts
than the default: still bit-identical to the CPU evaluator, state and results."""
import shutil

import numpy as np
import pytest

from lanes.netlist import BUILD

from lanes import sim_cpu
from lanes.jobs import make_job
from lanes.netlist import load_program

mx = pytest.importorskip("mlx.core")
pytestmark = pytest.mark.skipif(shutil.which("yosys") is None and not (BUILD / "generic.json").exists(),
                                reason="neither yosys nor a compiled generic netlist")
from lanes import sim_mlx  # noqa: E402


def _run(prog, W, parts, n_jobs, max_steps, K=32):
    cpu = sim_cpu.NetlistLanes(prog, W, post_cycles=16, max_cycles=20_000)
    gpu = sim_mlx.MlxLanes(prog, W, post_cycles=16, max_cycles=20_000, K=K, parts=parts)
    jobs = [make_job((s, 60, 3, 2, 20_000)) for s in range(1, n_jobs + 1)]
    for lane in range(cpu.L):
        j = jobs[lane % n_jobs]
        for sim in (cpu, gpu):
            sim.load(lane, j.words, j.h2c, j.threads, j.irq_mask, j.schedule)
    p = prog
    steps = 0
    while cpu.busy() and steps < max_steps:
        cpu.step(K)
        gpu.step(K)
        steps += 1
        assert np.array_equal(cpu.sim.V[p.q_lo:p.dout_hi], gpu.state_planes()), f"state differs, step {steps}"
        assert np.array_equal(cpu.sim.mem, gpu.memv), f"SRAM differs, step {steps}"
        assert np.array_equal(cpu.h, gpu.hsh) and np.array_equal(cpu.state, gpu.state), f"lanes differ, step {steps}"
        assert gpu.last_live == int(((cpu.state == sim_cpu.BOOT) | (cpu.state == sim_cpu.RUN)
                                     | (cpu.state == sim_cpu.POST)).sum())
    lanes = np.arange(cpu.L)
    assert np.array_equal(cpu.result_vectors(lanes), gpu.result_vectors(lanes))
    return steps


def test_several_threadgroups_to_the_end():
    """48 words: one full threadgroup and a partial one (16 words), run until every lane is done."""
    prog = load_program("generic")
    steps = _run(prog, 24, None, 40, 10_000, K=64)
    assert steps > 20


@pytest.mark.parametrize("parts", [1, 5])
def test_other_part_counts(parts):
    """One SIMD group doing all the logic, and a part count that does not divide 32 (the lane
    machinery's chunks are shared unevenly between the SIMD groups)."""
    prog = load_program("generic")
    _run(prog, 2, parts, 16, 24)
