"""Diagnose a co-sim seed that hangs on the RTL: run it and dump PC/regs via CSRs."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm
from tempo_tb import PinBus, SpiHost, CSR
from cosim.gen import Gen

@cocotb.test(timeout_time=200, timeout_unit="ms")
async def test_cosim_dbg(dut):
    seed = int(os.environ.get("SEED", "2"))
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.ena.value = 1; dut.rst_n.value = 0
    pins = PinBus(dut); pins.start(); host = SpiHost(dut)
    await ClockCycles(dut.clk, 10); dut.rst_n.value = 1; await ClockCycles(dut.clk, 10)
    src = Gen(seed, 60, pins=True, time_ops=True, mem=True).generate()
    words = tasm.assemble(src)
    await host.load_program(words, 0)
    await host.write_csr(CSR.CTRL, 1)
    halted = False
    for i in range(60):
        st = await host.status()
        if st & 1:
            halted = True; break
        await ClockCycles(dut.clk, 5000)
    pc = await host.read_csr(CSR.PC0)
    st = await host.status()
    dut._log.info(f"seed {seed}: halted={halted} status={st:#x} pc={pc:#x} (word) instr={words[pc] if pc < len(words) else None:#010x}")
    await host.write_csr(CSR.CTRL, 0)   # stop so debug regs are valid
    await ClockCycles(dut.clk, 20)
    regs = [await host.read_csr(CSR.T0_R0 + i) for i in range(8)]
    dut._log.info(f"regs: {[hex(r) for r in regs]}")
    dut._log.info(f"time={await host.read_csr(CSR.TIME):#x} pout={await host.read_csr(CSR.POUT):#x}")
    assert halted
