"""Directed ISS-vs-RTL probe of serializer receive timing (loopback on a uio
pin): sweeps period, receive length, line code and the delay before SIN, and
compares the received word, the SIN completion time and SSTAT. A triage tool
for co-simulation mismatches around SIN; prints a table of mismatching combos."""
import os, pathlib, sys
import cocotb
from cocotb.clock import Clock
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))
from tools.tempo import asm as tasm
from tempo_tb import SpiHost
from tempo_tb.pins import PinBus
from cosim.common import iss_machine, MAX_CYCLES
from cosim import test_cosim as tc

PIN = 2


def program(per, nb_tx, nb_rx, delay, linecode, msb, data=0xA5C3F10E, clk_gen=0, cpol=0, cpha=0):
    cfg = (PIN | (PIN << 5) | (3 << 10) | (1 << 15) | (1 << 16) | (clk_gen << 18) | (cpol << 19)
           | (cpha << 20) | (msb << 21) | (linecode << 22))
    nops = "\n".join(["        nop"] * delay)
    return f"""        li r1, {cfg}
        scfg 0, r1
        li r1, {per}
        sper 0, r1
        li r1, 255
        pincfg r1
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        li r2, {data}
        sout 0, r2, {nb_tx}
{nops}
        sin r3, 0, {nb_rx}
        rdtime r4
        sstat r5, 0
        sub r4, r4, r1
        halt 0
"""


@cocotb.test(timeout_time=2000, timeout_unit="ms")
async def test_ser_probe(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    periods = [int(x, 0) for x in os.environ.get("PROBE_PERIODS", "0x200,0x280,0x300,0x400,0x59f").split(",")]
    lengths = [int(x) for x in os.environ.get("PROBE_NBRX", "2,4,8").split(",")]
    delays = [int(x) for x in os.environ.get("PROBE_DELAYS", "0,1,2,3").split(",")]
    linecodes = [int(x) for x in os.environ.get("PROBE_LINECODES", "0,1").split(",")]
    clk_gen = int(os.environ.get("PROBE_CLKGEN", "0"))
    msb = int(os.environ.get("PROBE_MSB", "0"))
    nb_tx = int(os.environ.get("PROBE_NBTX", "8"))
    modes = [(0, 0)] if not clk_gen else [(c, h) for c in (0, 1) for h in (0, 1)]
    bad = []
    n = 0
    for lc in linecodes:
      for cpol, cpha in modes:
        for per in periods:
            for nb in lengths:
                for d in delays:
                    src = program(per, nb_tx, nb, d, lc, msb, clk_gen=clk_gen, cpol=cpol, cpha=cpha)
                    words = tasm.assemble(src)
                    m = iss_machine(words, [], time0); m.run_until_halted(MAX_CYCLES)
                    assert m.halted(0), f"ISS did not halt: per={per:#x} nb={nb} d={d} lc={lc}"
                    ir = m.regs(0)
                    await tc.reset(dut)
                    await host.load_program(words, 0)
                    await host.write_csr(tc.CSR_CTRL, tc.RUN_WORD)
                    await host.wait_halted(0, timeout_cycles=MAX_CYCLES)
                    rr = [await host.read_csr(tc.CSR_T0_R0 + i) for i in range(8)]
                    n += 1
                    if (ir[3], ir[4], ir[5]) != (rr[3], rr[4], rr[5]):
                        bad.append((lc, cpol, cpha, per, nb, d, ir[3], rr[3], ir[4], rr[4], ir[5], rr[5]))
    dut._log.info(f"{n} combos, {len(bad)} mismatching (clk_gen={clk_gen})")
    dut._log.info("lc pol pha  per   nb d | word iss/rtl      | t-t0 iss/rtl | sstat iss/rtl")
    for lc, cpol, cpha, per, nb, d, wi, wr, ti, tr, si, sr in bad:
        dut._log.info(f"{lc}  {cpol}   {cpha}  {per:#05x} {nb:2d} {d} | {wi:#010x}/{wr:#010x} | {ti:4d}/{tr:4d} | {si:#08x}/{sr:#08x}")
    assert not bad, f"{len(bad)} of {n} combos mismatch"


def latency_program(kind, k):
    """Drive uio pin 2 at TIME t (timed set, or a 1-bit serializer word '1'
    with idle 0 at period 4) and capture PINS with INT at TIME t + k."""
    cfg = PIN | (PIN << 5) | (3 << 10) | (1 << 15)   # tx_en, NRZ, idle 0
    if kind == "setpt":
        drive = f"        setpt r1, {1 << PIN}\n"
    elif kind == "setp":
        # immediate write: executes at TIME t+4 (rdtime, addi, [nop], setp each one slot);
        # capture at t + 4 + k
        drive = f"        setp {1 << PIN}\n"
    elif kind == "setp10":
        drive = f"        setp {1 << 10}\n"
    else:
        drive = (f"        li r2, {cfg}\n        scfg 0, r2\n        li r2, {4 << 8}\n        sper 0, r2\n"
                 f"        li r2, 1\n        sout 0, r2, 1\n        sstart 0, r1\n")
    if kind in ("setp", "setp10"):
        pin = PIN if kind == "setp" else 10
        return (f"        li r6, 255\n        pincfg r6\n        rdtime r1\n        addi r3, r1, {4 + k}\n"
                + drive +
                f"        int r4, r3\n        andi r4, r4, {1 << pin}\n        halt 0\n")
    return (f"        li r6, 255\n        pincfg r6\n        rdtime r1\n        addi r1, r1, 40\n"
            + drive +
            f"        addi r3, r1, {k}\n        int r4, r3\n        andi r4, r4, {1 << PIN}\n        halt 0\n")


@cocotb.test(timeout_time=1000, timeout_unit="ms")
async def test_pad_latency(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    rows = []
    for kind in ("setpt", "ser", "setp", "setp10"):
        pin = 10 if kind == "setp10" else PIN
        for k in range(0, 6):
            words = tasm.assemble(latency_program(kind, k))
            m = iss_machine(words, [], time0); m.run_until_halted(MAX_CYCLES)
            assert m.halted(0)
            await tc.reset(dut)
            await host.load_program(words, 0)
            await host.write_csr(tc.CSR_CTRL, tc.RUN_WORD)
            await host.wait_halted(0, timeout_cycles=MAX_CYCLES)
            rr = await host.read_csr(tc.CSR_T0_R0 + 4)
            rows.append((kind, k, (m.regs(0)[4] >> pin) & 1, (rr >> pin) & 1))
    dut._log.info("pin 2 seen by INT at t+k (1 = high): kind k iss rtl")
    for kind, k, a, b in rows:
        dut._log.info(f"  {kind:6s} {k} {a} {b}{'' if a == b else '   <-- differs'}")
    assert all(a == b for _, _, a, b in rows), "pad latency differs between ISS and RTL"


THREAD_PROBE_SRC = (
    "        rdtime r1\n        waitt r1, 3\n        rdtime r2\n        halt 0\n"
    ".org 0x200\n"
    "        rdtime r1\n        waitt r1, 3\n        rdtime r2\n        halt 0\n"
)


@cocotb.test(timeout_time=1000, timeout_unit="ms")
async def test_thread1_phase(dut):
    """Thread 1's first RDTIME relative to thread 0's, ISS vs RTL (both started
    by one CTRL write with run0, run1 and time_rst)."""
    from cosim.common import RUN_WORD2, CSR_T1_R0
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    words = tasm.assemble(THREAD_PROBE_SRC)
    m = iss_machine(words, [], time0, threads=2); m.run_until_halted(MAX_CYCLES)
    assert m.halted(0) and m.halted(1)
    await tc.reset(dut)
    await host.load_program(words, 0)
    await host.write_csr(tc.CSR_CTRL, RUN_WORD2)
    await host.wait_halted(0, timeout_cycles=MAX_CYCLES)
    await host.wait_halted(1, timeout_cycles=MAX_CYCLES)
    r0 = [await host.read_csr(tc.CSR_T0_R0 + i) for i in (1, 2)]
    r1 = [await host.read_csr(CSR_T1_R0 + i) for i in (1, 2)]
    dut._log.info(f"thread 0 (r1, r2): ISS {m.regs(0)[1:3]} RTL {r0}")
    dut._log.info(f"thread 1 (r1, r2): ISS {m.regs(1)[1:3]} RTL {r1}")
    assert m.regs(0)[1:3] == r0 and m.regs(1)[1:3] == r1, "thread start phases differ"
