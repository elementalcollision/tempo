"""cocotb capture module for the docs "time is an operand" timing diagram.

Not part of the CI test suite -- it is driven only by
gen_timing_diagram.py, which invokes it through the existing test/Makefile
(same DUT, same tb.v, same tempo_tb harness as test/system/test_firmware.py)
with PYTHONPATH extended to include this directory.

It boots the real RTL, runs two of the frozen fw/examples/*.s firmware
images unmodified, and records:
  * every edge of pin 10 (uo_out[2], PIN_UO2) that the DUT itself produces,
    time-stamped in host clock cycles (tempo_tb.PinBus.events);
  * two live TIME-CSR samples per run (HOST.md READ_CSR), each bracketed by
    the PinBus cycle count at the moment of the read, giving a real
    (not assumed) cycles-to-TIME calibration.

Output: timing_capture.json next to this file, consumed by
gen_timing_diagram.py to render the PNG. Re-run with:

    make -C ../../test COCOTB_TEST_MODULES=capture_timing \
         PYTHONPATH=$(pwd) MODULE_DIR=$(pwd)
"""
from __future__ import annotations

import json
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test" / "system"))

from tools.tempo import asm as tasm        # noqa: E402
from tempo_tb import CSR, SpiHost          # noqa: E402
from test_firmware import boot             # noqa: E402  (reuse the frozen boot() sequence, read-only)

OUT = pathlib.Path(__file__).resolve().parent / "timing_capture.json"
PIN_TX = 10          # uo_out[2]; blink.s and uart_tx_ser.s both drive it (PIN_UO2 in fw/lib/tempo.inc)
BAUD434 = 434         # 115200 baud at 50 MHz core clock (bit-bang reference)


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def _time_calibration(host: SpiHost, pins) -> dict:
    """Two live READ_CSR(TIME) samples, each bracketed by the PinBus cycle
    count around the transaction, so cycle->TIME conversion for the plot
    comes from the real hardware register, not an assumption."""
    c0a = pins.cycle
    t0 = await host.read_csr(CSR.TIME)
    c0b = pins.cycle
    await ClockCycles(host.dut.clk, 500)
    c1a = pins.cycle
    t1 = await host.read_csr(CSR.TIME)
    c1b = pins.cycle
    return {"c0": (c0a + c0b) / 2, "t0": t0, "c1": (c1a + c1b) / 2, "t1": t1}


def _dump(name: str, cal: dict, events: list[tuple[int, int, int]]) -> None:
    data = {}
    if OUT.exists():
        data = json.loads(OUT.read_text())
    data[name] = {"calibration": cal, "events": [list(e) for e in events]}
    OUT.write_text(json.dumps(data, indent=2))
    print(f"capture_timing: wrote {name} ({len(events)} events) -> {OUT}")


@cocotb.test()
async def capture_blink(dut):
    """blink.s: SETPT/CLRPT timed writes -- exact 1000-cycle half-periods,
    scheduled ahead of time from a single RDTIME (ISA.md 4.7/4.8)."""
    pins, host = await boot(dut)
    cal = await _time_calibration(host, pins)
    pins.watch(PIN_TX)
    await host.load_program(fw("blink"))
    await host.run((0,))
    await host.wait_halted(0, timeout_cycles=40_000)
    assert await host.haltcode(0) == 0
    _dump("blink", cal, pins.events)


@cocotb.test()
async def capture_uart_ser(dut):
    """uart_tx_ser.s: the same pin, driven by serializer 0 in timeline mode
    (NRZ, fractional 24.8 period) instead of direct OUTT writes."""
    pins, host = await boot(dut)
    cal = await _time_calibration(host, pins)
    pins.watch(PIN_TX)
    await host.load_program(fw("uart_tx_ser"))
    await host.run((0,))
    await ClockCycles(dut.clk, 300)
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E, 0x81]
    await host.push(data[:4])
    await ClockCycles(dut.clk, 3 * 10 * BAUD434)
    await host.push(data[4:] + [0x100])
    await host.wait_halted(0, timeout_cycles=10 * 10 * BAUD434)
    await ClockCycles(dut.clk, 2 * BAUD434)
    assert await host.haltcode(0) == 0
    _dump("uart_ser", cal, pins.events)
