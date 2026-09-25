"""Directed ISS-vs-RTL check of co-simulation findings 15-22, 24 and 25 (VERIFICATION.md
section 8): each reproducer and control of tools/tempo/tests/cosim_findings.py
runs on the RTL through the co-simulation harness (run_rtl: the pad model, one
thread, no stimulus, IRQ mask 0) and on the ISS started at the calibrated TIME
(iss_run); the registers each entry records must hold the recorded RTL values,
and the two sides must match on every key (compare, pad edges included). Keeps
the RTL confirmation of the entries repeatable; prints a table of both sides.

Run: make -C test COCOTB_TEST_MODULES=cosim.test_findings_probe  (after `source scripts/env.sh`)
"""
import pathlib
import sys

import cocotb
from cocotb.clock import Clock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm                                          # noqa: E402
from tools.tempo.tests.cosim_findings import CONTROLS, REPRODUCERS          # noqa: E402
from tempo_tb import SpiHost                                                 # noqa: E402
from tempo_tb.pins import PinBus                                             # noqa: E402
from cosim.common import PAD_PINS, compare, iss_run                         # noqa: E402
from cosim import test_cosim as tc                                           # noqa: E402


def _regs(st, checks):
    return {r: st["regs"][r - 1] for r, _ in checks}


def _fmt(regs):
    return " ".join(f"r{r}={v:#x}" for r, v in regs.items())


@cocotb.test(timeout_time=2000, timeout_unit="ms")
async def test_findings_probe(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut)
    pins.start()
    pins.watch(*PAD_PINS)
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    bad = []
    for name, src, checks in REPRODUCERS + CONTROLS:
        words = tasm.assemble(src)
        iss = iss_run(words, [], time0)
        await tc.reset(dut)
        rtl = await tc.run_rtl(dut, host, words, [], 1, pins, None, 0)
        diffs = compare(iss, rtl)
        ok = _regs(rtl, checks) == dict(checks) and not diffs
        dut._log.info(f"{name:14s} RTL {_fmt(_regs(rtl, checks))} | ISS {_fmt(_regs(iss, checks))} | recorded "
                      f"{_fmt(dict(checks))}: {'MATCH' if not diffs else '; '.join(diffs)}"
                      f"{'' if ok else '   <-- differs'}")
        if not ok:
            bad.append(name)
    assert not bad, f"{len(bad)} of {len(REPRODUCERS + CONTROLS)} programs differ: {bad}"
