"""M4: the Metal evaluator (lanes.sim_mlx) is bit-identical to the CPU
evaluator (lanes.sim_cpu): the whole flop state, the SRAM, every lane's
control state and edge hash, compared every few cycles over programs that
boot, run, halt and are refilled."""
import shutil

import numpy as np
import pytest

from lanes import sim_cpu
from lanes.jobs import make_job
from lanes.netlist import load_program

mx = pytest.importorskip("mlx.core")
pytestmark = pytest.mark.skipif(shutil.which("yosys") is None, reason="yosys not installed")
from lanes import sim_mlx  # noqa: E402


def _pair(prog, W, seeds, post=16):
    cpu = sim_cpu.NetlistLanes(prog, W, post_cycles=post, max_cycles=20_000)
    gpu = sim_mlx.MlxLanes(prog, W, post_cycles=post, max_cycles=20_000, K=16)
    jobs = [make_job((s, 60, 3, 2, 20_000)) for s in seeds]
    return cpu, gpu, jobs


def _same(cpu, gpu, where):
    p = cpu.p
    a = cpu.sim.V[p.q_lo:p.dout_hi]
    b = gpu.state_planes()
    if not np.array_equal(a, b):
        rows = np.nonzero((a != b).any(axis=1))[0][:5] + p.q_lo
        names = [n for n, v in p.names.items() if set(v.tolist()) & set(rows.tolist())][:5]
        raise AssertionError(f"{where}: state differs in nets {rows.tolist()} ({names})")
    assert np.array_equal(cpu.sim.mem, gpu.memv), f"{where}: SRAM differs"
    for name, x, y in (("state", cpu.state, gpu.state), ("cycle", cpu.cycle, gpu.cycle),
                       ("hash", cpu.h, gpu.hsh), ("edges", cpu.nev, gpu.ctlv[sim_mlx.F_NEV])):
        assert np.array_equal(np.asarray(x).astype(np.int64) if name != "hash" else x,
                              np.asarray(y).astype(np.int64) if name != "hash" else y), f"{where}: lane {name} differs"
    t_cpu = np.where(cpu.t < 0, -1, cpu.t)
    t_gpu = np.where(gpu.t < 0, -1, gpu.t)
    assert np.array_equal(t_cpu, t_gpu), f"{where}: TIME differs"


def test_bit_identical_with_refill():
    prog = load_program("generic")
    W = 2
    seeds = list(range(1, 129))
    cpu, gpu, jobs = _pair(prog, W, seeds)
    todo = list(jobs) + [make_job((s, 60, 3, 2, 20_000)) for s in range(129, 161)]
    for lane in range(cpu.L):
        j = todo.pop(0)
        for sim in (cpu, gpu):
            sim.load(lane, j.words, j.h2c, j.threads, j.irq_mask, j.schedule)
    steps = 0
    while cpu.busy() or todo:
        cpu.step(16)
        gpu.step(16)
        steps += 16
        _same(cpu, gpu, f"cycle {steps}")
        for lane in np.nonzero(cpu.state == sim_cpu.DONE)[0][:4]:       # refill a few finished lanes
            if todo:
                j = todo.pop(0)
                for sim in (cpu, gpu):
                    sim.load(int(lane), j.words, j.h2c, j.threads, j.irq_mask, j.schedule)
        assert steps < 20_000
    for lane in range(cpu.L):
        assert cpu.result(lane) == gpu.result(lane)
