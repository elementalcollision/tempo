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
    dut._log.info(f"ID before load: {await host.id()!r} TIME={await host.read_csr(CSR.TIME):#x}")
    await host.load_program(words, 0)
    dut._log.info(f"ID after load: {await host.id()!r} TIME={await host.read_csr(CSR.TIME):#x} mem[0]={(await host.read_mem(0, 1))[0]:#x}")
    up = dut.user_project
    probes = {
        "rst": up.rst, "rst_n": dut.rst_n, "host_cs_n": dut.host_cs_n, "host_sck": dut.host_sck,
        "st": up.u_top.u_host.st, "cs_s": up.u_top.u_host.cs_s, "run": up.u_top.u_host.run,
        "treset": up.u_top.u_host.treset, "time_rst": up.u_top.u_host.time_rst,
        "time_q": up.u_top.u_tio.time_q, "pc0": up.u_top.u_core.pc_r[0] if hasattr(up.u_top.u_core, "pc_r") else up.u_top.u_core.pc_dbg,
        "halted": up.u_top.u_core.halted, "uio_oe": dut.uio_oe, "uio_out": dut.uio_out, "uo_out": dut.uo_out,
        "u_req": up.u_top.u_core.u_req, "u_op": up.u_top.u_core.u_op, "u_done": up.u_top.u_core.u_done,
    }
    async def monitor(n):
        from cocotb.triggers import RisingEdge, ReadOnly
        last = {}
        for i in range(n):
            await RisingEdge(dut.clk); await ReadOnly()
            cur = {}
            for k, sig in probes.items():
                try: cur[k] = int(sig.value)
                except Exception: cur[k] = str(sig.value)
            diff = {k: v for k, v in cur.items() if last.get(k) != v and k not in ("time_q", "host_sck")}
            if diff:
                dut._log.info(f"c{i}: " + " ".join(f"{k}={v:#x}" if isinstance(v, int) else f"{k}={v}" for k, v in diff.items()))
            last = cur
    mon = cocotb.start_soon(monitor(1400))
    await host.write_csr(CSR.CTRL, 1)
    await ClockCycles(dut.clk, 200)
    dut._log.info(f"after run: ID={await host.id()!r} STATUS={await host.status():#x} TIME={await host.read_csr(CSR.TIME):#x} PC0={await host.read_csr(CSR.PC0):#x}")
    if os.environ.get("DBG_EARLY"):
        return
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
