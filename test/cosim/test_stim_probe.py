"""Directed ISS-vs-RTL probe of the external pin stimulus (stimulus.py):
random toggle schedules on ui_in[7:3] on both sides, programs that watch a
stimulus pin's edges (WAITE without timeout: the schedule keeps toggling),
sample it with INT at a chosen TIME and read it with INP, and compare the
event times and samples. Confirms the "applied at TIME t, in PINS from
t + 2" rule of the schedule on the real synchronizer path.

Env: PROBE_SEEDS (default 12), PROBE_PINS (default 19,20,21,22,23)."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm
from tempo_tb import SpiHost
from tempo_tb.pins import PinBus
from cosim.common import iss_machine, MAX_CYCLES
from cosim.stimulus import make_schedule, iss_run_schedule, drive_schedule, STIM_PINS
from cosim import test_cosim as tc


def program(pin, k):
    return f"""        rdtime r6
        watch {pin}, 2
        waite r1, r0
        watch {pin}, 3
        waite r2, r0
        addi r3, r2, {k}
        int r3, r3
        bfe r3, r3, 19, 5
        inp r4
        bfe r4, r4, 19, 5
        waitp r5, r0, {pin | (2 << 5)}
        sub r1, r1, r6
        sub r2, r2, r6
        sub r5, r5, r6
        halt 0
"""


@cocotb.test(timeout_time=2000, timeout_unit="ms")
async def test_stim_probe(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    seeds = int(os.environ.get("PROBE_SEEDS", "12"))
    probe_pins = [int(x) for x in os.environ.get("PROBE_PINS", ",".join(map(str, STIM_PINS))).split(",")]
    bad = []
    n = 0
    for seed in range(1, seeds + 1):
        schedule = make_schedule(seed, 20_000)
        for pin in probe_pins:
            for k in (1, 2, 3):
                words = tasm.assemble(program(pin, k))
                m = iss_machine(words, [], time0)
                assert iss_run_schedule(m, schedule, MAX_CYCLES), "ISS did not halt"
                ir = m.regs(0)
                await tc.reset(dut)
                for p in STIM_PINS:
                    pins.set_input(p, 0)
                await host.load_program(words, 0)
                task = cocotb.start_soon(drive_schedule(dut, pins, schedule))
                await host.write_csr(tc.CSR_CTRL, tc.RUN_WORD)
                await host.wait_halted(0, timeout_cycles=MAX_CYCLES)
                task.kill()
                rr = [await host.read_csr(tc.CSR_T0_R0 + i) for i in range(8)]
                n += 1
                if ir[1:6] != rr[1:6]:
                    bad.append((seed, pin, k, ir[1:6], rr[1:6]))
    dut._log.info(f"{n} combos, {len(bad)} mismatching")
    for seed, pin, k, a, b in bad:
        dut._log.info(f"seed {seed} pin {pin} k={k}: iss {a} rtl {b}")
    assert not bad, f"{len(bad)} of {n} stimulus probe combos differ between ISS and RTL"
