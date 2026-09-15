"""ISS-vs-RTL co-simulation (VERIFICATION.md L2).

For each seed: generate a random program (gen.py), assemble it, run it on the
Python ISS and on the RTL (loaded over the SPI host port), then compare the
architectural state after HALT: r1..r7 of thread 0, POUT, PINCFG, HALTCODE and
the data area (words 0x300..0x3FF).

Run: make -C test COCOTB_TEST_MODULES=test_cosim  (after `source scripts/env.sh`)
Env: COSIM_SEEDS (default 8), COSIM_LEN (default 60), COSIM_SEED0 (default 1).
"""
import os
import sys
import pathlib

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))

from tools.tempo import asm as tasm          # noqa: E402
from tools.tempo.iss import Machine          # noqa: E402
from tempo_tb.spi_host import SpiHost        # noqa: E402
from cosim.gen import Gen                    # noqa: E402

CSR_CTRL, CSR_STATUS, CSR_HALTCODE, CSR_POUT, CSR_PINCFG = 0x02, 0x03, 0x06, 0x09, 0x0A
CSR_T0_R0 = 0x10
DATA_WORD0, DATA_WORDS = 0x300, 256
MAX_CYCLES = 200_000


def run_iss(words):
    m = Machine()
    m.load_words(words, 0)
    m.write_csr(CSR_CTRL, 1 | (1 << 16))
    m.run_until_halted(MAX_CYCLES)
    assert m.halted(0), "ISS: program did not halt"
    return {
        "regs": m.regs(0)[1:],
        "pout": m.pout,
        "pincfg": m.pincfg,
        "haltcode": m.haltcode(0),
        "data": [m.read_word((DATA_WORD0 + i) * 4) for i in range(DATA_WORDS)],
    }


async def run_rtl(dut, words):
    host = SpiHost(dut)
    # Match the ISS's zero-initialised memory: zero the data area the generator
    # may read before writing (real SRAM powers up random; sim memory is X).
    await host.write_mem(DATA_WORD0 * 4, [0] * DATA_WORDS)
    await host.load_program(words, 0)
    await host.write_csr(CSR_CTRL, 1 | (1 << 16))
    await host.wait_halted(0, timeout_cycles=MAX_CYCLES * 2)
    regs = [await host.read_csr(CSR_T0_R0 + i) for i in range(1, 8)]
    return {
        "regs": regs,
        "pout": await host.read_csr(CSR_POUT),
        "pincfg": await host.read_csr(CSR_PINCFG),
        "haltcode": (await host.read_csr(CSR_HALTCODE)) & 0xFF,
        "data": await host.read_mem(DATA_WORD0 * 4, DATA_WORDS),
    }


async def reset(dut):
    dut.ena.value = 1
    dut.ui_user.value = 0
    dut.host_sck.value = 0
    dut.host_cs_n.value = 1
    dut.host_mosi.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


@cocotb.test()
async def test_cosim(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    seeds = int(os.environ.get("COSIM_SEEDS", "8"))
    seed0 = int(os.environ.get("COSIM_SEED0", "1"))
    length = int(os.environ.get("COSIM_LEN", "60"))
    failures = []
    for seed in range(seed0, seed0 + seeds):
        src = Gen(seed, length, pins=True, time_ops=True, mem=True).generate()
        words = tasm.assemble(src)
        exp = run_iss(words)
        await reset(dut)
        got = await run_rtl(dut, words)
        diffs = []
        for k in ("regs", "pout", "pincfg", "haltcode", "data"):
            if exp[k] != got[k]:
                if isinstance(exp[k], list):
                    idx = [i for i, (a, b) in enumerate(zip(exp[k], got[k])) if a != b][:8]
                    diffs.append(f"{k} differs at {idx}: iss={[hex(exp[k][i]) for i in idx]} rtl={[hex(got[k][i]) for i in idx]}")
                else:
                    diffs.append(f"{k}: iss={exp[k]:#x} rtl={got[k]:#x}")
        if diffs:
            path = ROOT / "test" / "cosim" / f"fail_seed{seed}.s"
            path.write_text(src)
            failures.append((seed, diffs))
            dut._log.error(f"seed {seed}: " + "; ".join(diffs) + f" (program saved to {path})")
        else:
            dut._log.info(f"seed {seed}: match ({len(words)} words)")
    assert not failures, f"{len(failures)} of {seeds} seeds mismatched: {failures}"
