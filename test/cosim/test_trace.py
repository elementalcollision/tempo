"""Per-instruction ISS-vs-RTL trace comparison for one co-sim seed (SEED env,
same COSIM_LEN / COSIM_OPS / COSIM_H2C as test_cosim.py so the program is the
same). Records (pc, r1..r7) after every committed thread-0 instruction on the
RTL (hierarchical probes on commit_dbg/rf) and after every retired instruction
on the ISS, then prints the first divergence with the disassembled instruction."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, ReadOnly
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import disasm as tdis
from tempo_tb import SpiHost, CSR
from tempo_tb.pins import PinBus
from cosim.common import (DATA_WORD0, DATA_WORDS, RUN_WORD, RUN_WORD2, MAX_CYCLES, CSR_IRQ_MASK, ops_from_env,
                          make_program, iss_machine, irq_mask_for)
from cosim.stimulus import make_schedule, drive_schedule, STIM_PINS
from cosim import test_cosim as tc


def iss_trace(words, h2c, time0, threads=1, schedule=(), irq_mask=0):
    m = iss_machine(words, h2c, time0, threads, irq_mask)
    tr = []; last = m.retired(0)
    i = 0
    for _ in range(300000):
        prev = m.regs(0)[1:]
        while i < len(schedule) and schedule[i][0] <= m.time:
            m.set_input(schedule[i][1], schedule[i][2]); i += 1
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
    length = int(os.environ.get("COSIM_LEN", "60"))
    h2c_words = int(os.environ.get("COSIM_H2C", "3")); threads = int(os.environ.get("COSIM_THREADS", "2"))
    stim = os.environ.get("COSIM_STIM", "1") == "1"
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    src, words, h2c, _uses = make_program(seed, length, ops_from_env(), h2c_words, threads, stim)
    schedule = make_schedule(seed, MAX_CYCLES) if stim else []
    await tc.reset(dut)
    for p in STIM_PINS:
        pins.set_input(p, 0)
    await host.write_mem(DATA_WORD0 * 4, [0] * DATA_WORDS)
    await host.load_program(words, 0)
    await host.write_csr(CSR_IRQ_MASK, irq_mask_for(seed))
    if h2c:
        await host.push(h2c)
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
    stim_task = cocotb.start_soon(drive_schedule(dut, pins, schedule)) if schedule else None
    await host.write_csr(CSR.CTRL, RUN_WORD2 if threads == 2 else RUN_WORD)   # run0 + time_rst together
    await host.wait_halted(0, timeout_cycles=600000)
    if stim_task is not None:
        stim_task.kill()
    await ClockCycles(dut.clk, 4)
    iss, m = iss_trace(words, h2c, time0, threads, schedule, irq_mask_for(seed))
    dut._log.info(f"seed {seed}: RTL commits={len(rtl)} ISS retired={len(iss)}")
    n = min(len(rtl), len(iss))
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
