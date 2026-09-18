"""Directed ISS-vs-RTL probe of the watcher (ISA.md 4.6): for a uo pin (PINS
is POUT itself) and a uio pin (pad loopback through the synchronizer), every
condition, edges made by immediate and timed writes, a gap of 0..3 NOPs
between the last write and the wait, and a sweep of timeouts around the event
time; compares the value WAITE/WAITP returns (relative to a reference RDTIME),
TO, pending and overrun (RDSTAT). A triage tool for co-simulation mismatches
around WATCH/WAITE/WAITP; prints a table of the mismatching combos.

Env: PROBE_KINDS (uo,uio), PROBE_CONDS (0..3), PROBE_SEQS (imm,timed,two,waitp),
     PROBE_K (timed-write offsets), PROBE_GAPS, PROBE_TIMEOUTS (r0 allowed: no timeout).
"""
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

PINS = {"uo": 10, "uio": 2}


def program(kind, cond, seq, k, gap, timeout):
    """Level starts opposite to what the condition looks for; the sequence
    then makes one edge (imm: SETP/CLRP, timed: SETPT/CLRPT at r1 + k) or two
    of the same sense (two: immediate edge, immediate return, timed edge at
    r1 + k), and waits with WAITE after WATCH, or with a one-shot WAITP armed
    after the writes (waitp: timed edge only). r4 = wait result - r1 (a time),
    r5 = RDSTAT afterwards."""
    p = PINS[kind]
    want = 1 if cond in (1, 2) else 0          # level the condition looks for / edges to
    start = 1 - want
    w_set = "setp" if want else "clrp"
    w_clr = "clrp" if want else "setp"
    t_set = "setpt" if want else "clrpt"
    lines = ["        li r6, 255", "        pincfg r6",
             f"        {'setp' if start else 'clrp'} {1 << p}",
             "        rdtime r1"]
    if seq != "waitp":
        lines.append(f"        watch {p}, {cond}")
    if seq == "imm":
        lines.append(f"        {w_set} {1 << p}")
    elif seq == "timed":
        lines += [f"        addi r2, r1, {k}", f"        {t_set} r2, {1 << p}"]
    elif seq == "two":
        lines += [f"        {w_set} {1 << p}", f"        {w_clr} {1 << p}",
                  f"        addi r2, r1, {k}", f"        {t_set} r2, {1 << p}"]
    else:  # waitp: the arm comes after the write, so only the timed edge can be seen
        lines += [f"        addi r2, r1, {k}", f"        {t_set} r2, {1 << p}"]
    lines += ["        nop"] * gap
    if timeout == "r0":
        rs = "r0"
    else:
        rs = "r3"
        lines.append(f"        addi r3, r1, {timeout}")
    if seq == "waitp":
        lines.append(f"        waitp r4, {rs}, {p | (cond << 5)}")
    else:
        lines.append(f"        waite r4, {rs}")
    lines += ["        rdstat r5", "        sub r4, r4, r1", "        rdtime r6", "        waitt r6, 24", "        halt 0"]
    return "\n".join(lines) + "\n"


def _list(name, default, conv=str):
    return [conv(x) for x in os.environ.get(name, default).split(",")]


@cocotb.test(timeout_time=4000, timeout_unit="ms")
async def test_watch_probe(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    pins = PinBus(dut); pins.start()
    host = SpiHost(dut)
    time0 = await tc.calibrate_rtl(dut, host)
    kinds = _list("PROBE_KINDS", "uo,uio")
    conds = _list("PROBE_CONDS", "2,3,1,0", int)
    seqs = _list("PROBE_SEQS", "imm,timed,two,waitp")
    ks = _list("PROBE_K", "6,9,12", int)
    gaps = _list("PROBE_GAPS", "0,1,2,3", int)
    timeouts = [x if x == "r0" else int(x) for x in _list("PROBE_TIMEOUTS", "6,8,10,12,14,16,20")]
    bad = []
    n = 0
    for kind in kinds:
        for cond in conds:
            for seq in seqs:
                for k in (ks if seq != "imm" else [0]):
                    for gap in gaps:
                        for to in timeouts:
                            if to == "r0" and not (cond in (0, 1)):
                                continue        # a level wait is certain to complete; an edge wait is not
                            src = program(kind, cond, seq, k, gap, to)
                            words = tasm.assemble(src)
                            m = iss_machine(words, [], time0); m.run_until_halted(MAX_CYCLES)
                            assert m.halted(0), f"ISS did not halt: {kind} cond={cond} {seq} k={k} gap={gap} to={to}"
                            ir = m.regs(0)
                            await tc.reset(dut)
                            await host.load_program(words, 0)
                            await host.write_csr(tc.CSR_CTRL, tc.RUN_WORD)
                            await host.wait_halted(0, timeout_cycles=MAX_CYCLES)
                            rr = [await host.read_csr(tc.CSR_T0_R0 + i) for i in range(8)]
                            n += 1
                            if (ir[4], ir[5]) != (rr[4], rr[5]):
                                bad.append((kind, cond, seq, k, gap, to, ir[4], rr[4], ir[5], rr[5]))
    dut._log.info(f"{n} combos, {len(bad)} mismatching")
    dut._log.info("kind cond seq   k gap to  | t-r1 iss/rtl | rdstat iss/rtl")
    for kind, cond, seq, k, gap, to, ti, tr, si, sr in bad:
        dut._log.info(f"{kind:4s} {cond}    {seq:5s} {k:2d} {gap}  {str(to):3s} | {ti:3d}/{tr:3d} | {si:#08x}/{sr:#08x}")
    assert not bad, f"{len(bad)} of {n} watcher probe combos differ between ISS and RTL"
