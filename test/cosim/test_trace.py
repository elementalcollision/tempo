"""Per-instruction ISS-vs-RTL trace comparison for one co-sim seed (SEED env).
Records (pc, r1..r7) after every committed thread-0 instruction on the RTL
(hierarchical probes on commit_dbg/rf) and after every retired instruction on
the ISS, then prints the first divergence with the disassembled instruction."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, ReadOnly
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm, disasm as tdis
from tools.tempo.iss import Machine
from tempo_tb import SpiHost, CSR
from cosim.gen import Gen

DATA_WORD0, DATA_WORDS = 0x300, 256

def iss_trace(words):
    m = Machine(); m.load_words(words, 0); m.write_csr(2, 1 | (1 << 16))
    tr = []; last = m.retired(0)
    for _ in range(300000):
        prev = m.regs(0)[1:]
        m.step_cycle()
        r = m.retired(0)
        if r != last:
            last = r
            tr.append((None, prev))   # state before the retiring instruction executed
        if m.halted(0): break
    return tr, m

@cocotb.test(timeout_time=400, timeout_unit="ms")
async def test_trace(dut):
    seed = int(os.environ.get("SEED", "10"))
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.ena.value = 1; dut.rst_n.value = 0
    dut.ui_user.value = 0; dut.host_sck.value = 0; dut.host_cs_n.value = 1; dut.host_mosi.value = 0; dut.uio_in.value = 0
    await ClockCycles(dut.clk, 5); dut.rst_n.value = 1; await ClockCycles(dut.clk, 5)
    src = Gen(seed, 60, pins=True, time_ops=True, mem=True).generate()
    words = tasm.assemble(src)
    host = SpiHost(dut)
    await host.write_mem(DATA_WORD0 * 4, [0] * DATA_WORDS)
    await host.load_program(words, 0)
    core = dut.user_project.u_top.u_core
    rtl = []
    async def mon():
        while True:
            await RisingEdge(dut.clk); await ReadOnly()
            if int(core.commit_dbg.value) & 1:
                pc = int(core.pc_r[0].value)          # for loads this is already pc+1
                regs = [int(core.rf[i].value) for i in range(1, 8)]   # pre-writeback = state before this instr
                rtl.append((pc, regs))
    cocotb.start_soon(mon())
    await host.write_csr(CSR.CTRL, 1 | (1 << 16))   # run0 + time_rst together
    await host.wait_halted(0, timeout_cycles=400000)
    await ClockCycles(dut.clk, 4)
    iss, m = iss_trace(words)
    dut._log.info(f"seed {seed}: RTL commits={len(rtl)} ISS retired={len(iss)}")
    n = min(len(rtl), len(iss))
    lines = src.splitlines()
    for i in range(n):
        if rtl[i][1] != iss[i][1]:
            pc = rtl[i][0]
            dut._log.info(f"FIRST DIVERGENCE at commit #{i} (state before the instruction committing here differs -> instruction #{i-1} misbehaved): pc={pc:#x} instr={tdis.disassemble_word(words[pc])} prev={tdis.disassemble_word(words[pc-1])} prev2={tdis.disassemble_word(words[pc-2])}")
            for j in range(max(0, i - 3), min(n, i + 2)):
                dut._log.info(f"  #{j} pc={rtl[j][0]:#x} RTL={[hex(x) for x in rtl[j][1]]}")
                dut._log.info(f"  #{j}          ISS={[hex(x) for x in iss[j][1]]}")
            break
    else:
        dut._log.info("no divergence within the common prefix")
