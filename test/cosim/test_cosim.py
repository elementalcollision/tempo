"""ISS-vs-RTL co-simulation (VERIFICATION.md L2).

For each seed: generate a random program (gen.py), assemble it, run it on the
Python ISS and on the RTL (loaded over the SPI host port), then compare the
architectural state after HALT: r1..r7 of thread 0, POUT, PINCFG, HALTCODE,
the data area (words 0x300..0x3FF), the C2H FIFO contents, FLAGS and STATUS,
and the full list of pad edges (TIME, pin, level) seen by the PinBus pad model
against the ISS's pin log, so output timing is checked cycle by cycle; the
IRQ line is one of the compared pads, under a random IRQ_MASK per seed.
Both sides start with the same words pre-loaded into H2C, the same pad
baseline (PinBus: uio loopback with pull-ups, ui_in[7:3] = 0) and, after a
one-off calibration (common.py), the same TIME and thread-slot phase.

Run: make -C test COCOTB_TEST_MODULES=test_cosim  (after `source scripts/env.sh`)
Env: COSIM_SEEDS (default 8), COSIM_LEN (default 60), COSIM_SEED0 (default 1),
     COSIM_OPS (comma list of pins,time,mem,fifo,crc,ser,ser_rx,ser_slave,sig,timed; default all),
     COSIM_H2C (words pre-loaded into H2C, default 3),
     COSIM_THREADS (1: thread 0 only; 2: a second program on thread 1, default 2),
     COSIM_STIM (1, default: the harness toggles ui_in[7:3] at scheduled TIMEs on both
     sides, stimulus.py; 0: the user inputs stay 0).
"""
import os
import sys
import pathlib

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, ReadOnly

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))

from tools.tempo import asm as tasm                         # noqa: E402
from tempo_tb.spi_host import SpiHost                       # noqa: E402
from tempo_tb.pins import PinBus                            # noqa: E402
from cosim.common import (                                  # noqa: E402
    CSR_CTRL, CSR_STATUS, CSR_HALTCODE, CSR_POUT, CSR_PINCFG, CSR_FLAGS, CSR_T0_R0, CSR_T1_R0,
    DATA_WORD0, DATA_WORDS, MAX_CYCLES, RUN_WORD, RUN_WORD2, PROBE_SRC, PAD_PINS,
    ops_from_env, make_program, iss_run, calibrate, compare, rtl_pin_events, irq_mask_for, CSR_IRQ_MASK,
)
from cosim.stimulus import make_schedule, drive_schedule, STIM_PINS   # noqa: E402


async def reset(dut):
    """Pulse rst_n. The pad buses belong to PinBus (constructed once per test)."""
    dut.ena.value = 1
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


async def time_anchor(dut, pins):
    """TIME - PinBus cycle, read in one cycle: maps PinBus events to TIME."""
    await RisingEdge(dut.clk)
    await ReadOnly()
    return int(dut.user_project.u_top.time_q.value) - pins.cycle


async def run_rtl(dut, host, words, h2c, threads=1, pins=None, schedule=None, irq_mask=0):
    # Match the ISS's zero-initialised memory: zero the data area the generator
    # may read before writing (real SRAM powers up random; sim memory is X).
    await host.write_mem(DATA_WORD0 * 4, [0] * DATA_WORDS)
    await host.load_program(words, 0)
    await host.write_csr(CSR_IRQ_MASK, irq_mask)
    if h2c:
        await host.push(h2c)
    if pins is not None:
        pins.clear_events()
        for p in STIM_PINS:
            pins.set_input(p, 0)          # the stimulus baseline (also the ISS's)
    stim = cocotb.start_soon(drive_schedule(dut, pins, schedule)) if schedule else None
    await host.write_csr(CSR_CTRL, RUN_WORD2 if threads == 2 else RUN_WORD)
    await host.wait_halted(0, timeout_cycles=MAX_CYCLES * 2)
    if threads == 2:
        await host.wait_halted(1, timeout_cycles=MAX_CYCLES * 2)
    if stim is not None:
        stim.kill()
    offset = await time_anchor(dut, pins) if pins is not None else 0
    # The pad edges of the run end here: the readout below pops C2H (which
    # drops the IRQ line when IRQ_MASK bit 8 is set) and PinBus keeps recording.
    events = list(pins.events) if pins is not None else []
    regs = [await host.read_csr(CSR_T0_R0 + i) for i in range(1, 8)]
    haltcode = await host.read_csr(CSR_HALTCODE)
    st = {
        "regs": regs,
        "pout": await host.read_csr(CSR_POUT),
        "pincfg": await host.read_csr(CSR_PINCFG),
        "haltcode": haltcode & 0xFF,
        "data": await host.read_mem(DATA_WORD0 * 4, DATA_WORDS),
        "c2h": await host.pop(),
        "status": await host.read_csr(CSR_STATUS),
        "flags": await host.read_csr(CSR_FLAGS),
    }
    if threads == 2:
        st["regs1"] = [await host.read_csr(CSR_T1_R0 + i) for i in range(1, 8)]
        st["haltcode1"] = (haltcode >> 8) & 0xFF
    if pins is not None:
        st["pin_events"] = rtl_pin_events(events, offset)
    return st


async def calibrate_rtl(dut, host):
    """Run the RDTIME probe on the RTL (twice, with different amounts of prior
    host traffic, which must not matter) and return the matching ISS start time."""
    words = tasm.assemble(PROBE_SRC)
    probes = []
    for fill in (0, DATA_WORDS):
        await reset(dut)
        if fill:
            await host.write_mem(DATA_WORD0 * 4, [0] * fill)
        await host.load_program(words, 0)
        await host.write_csr(CSR_CTRL, RUN_WORD)
        await host.wait_halted(0, timeout_cycles=20_000)
        probes.append(tuple([await host.read_csr(CSR_T0_R0 + i) for i in (1, 2, 3)]))
    assert probes[0] == probes[1], f"RTL start phase depends on prior host traffic: {probes}"
    time0 = calibrate(probes[0])
    assert time0 is not None, f"no ISS start time reproduces the RTL probe {probes[0]}"
    dut._log.info(f"start-phase calibration: RTL probe (r1, r2, r3) = {probes[0]} -> ISS align_start({time0})")
    return time0


@cocotb.test()
async def test_cosim(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    seeds = int(os.environ.get("COSIM_SEEDS", "8"))
    seed0 = int(os.environ.get("COSIM_SEED0", "1"))
    length = int(os.environ.get("COSIM_LEN", "60"))
    h2c_words = int(os.environ.get("COSIM_H2C", "3"))
    threads = int(os.environ.get("COSIM_THREADS", "2"))
    stim = os.environ.get("COSIM_STIM", "1") == "1"
    ops = ops_from_env()

    pins = PinBus(dut)      # pad model shared with the system tests; construct before SpiHost
    pins.start()
    pins.watch(*PAD_PINS)   # every pad edge of every run is compared with the ISS's pin log
    host = SpiHost(dut)
    time0 = await calibrate_rtl(dut, host)

    failures = []
    uses_total = {}
    for seed in range(seed0, seed0 + seeds):
        src, words, h2c, uses = make_program(seed, length, ops, h2c_words, threads, stim)
        for k, v in uses.items():
            uses_total[k] = uses_total.get(k, 0) + v
        schedule = make_schedule(seed, MAX_CYCLES) if stim else None
        irq_mask = irq_mask_for(seed)
        exp = iss_run(words, h2c, time0, threads, schedule, irq_mask)
        await reset(dut)
        got = await run_rtl(dut, host, words, h2c, threads, pins, schedule, irq_mask)
        diffs = compare(exp, got)
        if diffs:
            path = ROOT / "test" / "cosim" / f"fail_seed{seed}.s"
            path.write_text(src)
            failures.append((seed, diffs))
            dut._log.error(f"seed {seed}: " + "; ".join(diffs) + f" (program saved to {path})")
        else:
            dut._log.info(f"seed {seed}: match ({len(words)} words, c2h={len(got['c2h'])} words, halt={got['haltcode']}" + (f"/{got['haltcode1']}" if threads == 2 else "") + f", {len(got['pin_events'])} pad edges)")
    dut._log.info("category counts over all seeds: " + ", ".join(f"{k}={v}" for k, v in sorted(uses_total.items())))
    assert not failures, f"{len(failures)} of {seeds} seeds mismatched: {failures}"
