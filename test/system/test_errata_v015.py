"""RTL side of the v0.1.5 spec clarifications (ISA.md 1.2, 1.4, 1.5, 4.7; CHANGELOG.md): runs
every case of tools/tempo/tests/errata_v015.py on the chip through the co-simulation
harness (the pad model, one thread, no stimulus, IRQ mask 0, the start the harness
calibrates to) and requires the values the case records: the words it stores in the data
area and the pad edges of the pins it names. The same cases run on the ISS in
tools/tempo/tests/test_iss_errata_v015.py with the same expected values.

Run: make -C test COCOTB_TEST_MODULES=test_errata_v015  (after `source scripts/env.sh`)
Set ERRATA_ONLY=name,name to run just those cases. Set ERRATA_PRINT=1 to print the measured values of every case as Python literals (the way
EXPECT was filled in) instead of comparing them.

Simulators: Icarus, or Verilator with VLT_PUBLIC=all. The co-simulation
harness reads internal registers (TIME among them), which the default
Verilator build (VLT_PUBLIC=tb) does not publish; the test then stops with
an AttributeError before it compares anything. tempo-slow runs it under
Icarus. The same rules are pinned per push by test/unit/tio/test_late.py,
test/unit/tio/test_serpins.py, test/unit/ser/test_late_start.py and, on the
ISS, tools/tempo/tests/test_iss_errata_v015.py.
"""
import os
import pathlib
import sys

import cocotb
from cocotb.clock import Clock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm                                   # noqa: E402
from tools.tempo.tests.errata_v015 import CASES, EXPECT, STIM         # noqa: E402
from tempo_tb import SpiHost                                          # noqa: E402
from tempo_tb.pins import PinBus                                      # noqa: E402
from cosim.common import PAD_PINS, iss_run                            # noqa: E402
from cosim import test_cosim as tc                                    # noqa: E402


def measured(st, pins):
    """The values a case records, from a run_rtl() state: the data words up to the last
    non-zero one, and the listed pins' pad edges as [TIME, pin, level]."""
    data = list(st["data"])
    while data and data[-1] == 0:
        data.pop()
    events = [list(e) for e in st["pin_events"] if e[1] in pins]
    return {"data": data, "events": events}


@cocotb.test(timeout_time=3000, timeout_unit="ms")
async def test_errata_v015(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut)
    pins.start()
    pins.watch(*PAD_PINS)
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    bad = []
    only = os.environ.get("ERRATA_ONLY")            # comma-separated case names, for a partial run
    for name, src, edge_pins in CASES:
        if only and name not in only.split(","):
            continue
        words = tasm.assemble(src)
        await tc.reset(dut)
        schedule = STIM.get(name)
        rtl = await tc.run_rtl(dut, host, words, [], 1, pins, schedule, 0)
        got = measured(rtl, edge_pins)
        if os.environ.get("ERRATA_PRINT"):
            iss = measured(iss_run(words, [], time0, 1, schedule), edge_pins)
            dut._log.info(f"ERRATA {name} rtl={got!r}")
            dut._log.info(f"ERRATA {name} iss_equal={iss == got}")
            continue
        if got != EXPECT.get(name):
            bad.append(name)
            dut._log.error(f"{name}: RTL {got!r} != expected {EXPECT.get(name)!r}")
        else:
            dut._log.info(f"{name}: RTL values as recorded")
    assert not bad, f"RTL differs from the recorded values in {bad}"
