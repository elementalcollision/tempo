"""Shared cocotb helpers for TEMPO unit-level block tests.

Common to test/unit/fifo, test/unit/crc and test/unit/sys. Each test file
adds this directory to sys.path:

    import os, sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tempo_bus import ...

Opcodes: per docs/spec/CHANGELOG.md v0.1.1, the 6-bit op field cannot hold
the original 0x40-0x56 range, so SER/CRC/SYS are three group opcodes
(OP_SER=0x1D, OP_CRC=0x1E, OP_SYS=0x1F) with a 3-bit sub-opcode carried on
the new u_sub bus signal (mirrors ir[19:17]/rt). See src/tempo_defs.vh.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

# ---------------------------------------------------------------- opcodes
OP_SER = 0x1D
OP_CRC = 0x1E
OP_SYS = 0x1F

SUB_CRCCFG  = 0
SUB_CRCINIT = 1
SUB_CRCPOLY = 2
SUB_CRCFEED = 3
SUB_CRCRD   = 4

SUB_PUSH    = 0  # f=1 -> PUSHNB
SUB_POP     = 1  # f=1 -> POPNB
SUB_SIGSET  = 2
SUB_SIGCLR  = 3
SUB_WAITSIG = 4  # f=1 -> WAITSIGC
SUB_IRQ     = 5
SUB_RDSTAT  = 6  # f=1 -> RDSTATC

# Random seed: fixed by default for reproducible regressions; override with
# TEMPO_TEST_SEED for a fresh random run.
DEFAULT_SEED = int(os.environ.get("TEMPO_TEST_SEED", "12345"))


def make_rng(salt=""):
    """A separate, reproducible RNG stream per test (salted by name)."""
    return random.Random(f"{DEFAULT_SEED}:{salt}")


async def start_clock(dut, period_ns=10):
    """Start a clock driver on dut.clk.

    Call this at the top of every @cocotb.test() function, not just once
    per module: cocotb tears down a test's background tasks (started via
    cocotb.start_soon, which is what Clock.start() runs under) when that
    test function returns, so a clock started by an earlier test is gone
    by the time a later test runs -- each test needs its own. (An earlier
    version of this helper tried to be "idempotent" and only start the
    clock once per simulation; that starved every test after the first of
    a clock entirely, hanging on the first RisingEdge. Confirmed by direct
    experiment: two tests each unconditionally starting their own Clock(...)
    behave identically to a single long-running clock -- redundant, but
    harmless, since both drive the same period/phase.)
    """
    cocotb.start_soon(Clock(dut.clk, period_ns, unit="ns").start())


async def reset_dut(dut, cycles=3):
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    for _ in range(cycles - 2 if cycles > 2 else 0):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def unit_op(dut, op, sub=0, tid=0, f=0, a=0, b=0, imm=0, max_attempts=64):
    """Drive one unit-bus operation using tempo_core's re-issue protocol.

    u_req/u_first/u_op/u_sub/u_f/u_tid/u_a/u_b/u_imm are set, then u_done
    (and u_rd/u_flag/u_flag_we) are sampled at ReadOnly of that same cycle.
    If not done, one idle cycle follows (u_req=0, standing in for the other
    thread's slot in the NT=2 barrel), then the op is re-attempted with
    u_first=0 -- i.e. one attempt every 2 cycles, exactly as ARCH.md's
    "issue cycle every NT cycles" cadence implies, until u_done=1.

    op/u_op is only 6 bits wide in hardware: masked here to match.

    Returns (rd, flag, flag_we) sampled the cycle u_done was seen high.
    """
    dut.u_op.value  = op & 0x3F
    dut.u_sub.value = sub & 0x7
    dut.u_tid.value = tid & 0x1
    dut.u_f.value   = f & 0x1
    dut.u_a.value   = a & 0xFFFFFFFF
    dut.u_b.value   = b & 0xFFFFFFFF
    dut.u_imm.value = imm & 0xFFFF

    first = 1
    for _ in range(max_attempts):
        dut.u_req.value   = 1
        dut.u_first.value = first
        await ReadOnly()
        done    = bool(dut.u_done.value)
        rd      = int(dut.u_rd.value)
        flag    = bool(dut.u_flag.value)
        flag_we = bool(dut.u_flag_we.value)
        await RisingEdge(dut.clk)
        if done:
            dut.u_req.value = 0
            return rd, flag, flag_we
        first = 0
        dut.u_req.value = 0
        await RisingEdge(dut.clk)  # one idle "other thread" slot

    raise TimeoutError(
        f"unit op 0x{op:02x}/sub{sub} (tid={tid}, f={f}) did not complete "
        f"after {max_attempts} attempts"
    )


def idle_unit_bus(dut):
    """Set the unit bus to its idle (no request) state."""
    dut.u_req.value   = 0
    dut.u_first.value = 0
    dut.u_op.value    = 0
    dut.u_sub.value   = 0
    dut.u_f.value     = 0
    dut.u_tid.value   = 0
    dut.u_a.value     = 0
    dut.u_b.value     = 0
    dut.u_imm.value   = 0


async def reset_unit(dut, cycles=3):
    """reset_dut(), but idle the unit bus first.

    unit_op() always leaves u_req=0 when it returns normally, but if a
    *previous* test aborted on an assertion taken from its returned
    (rd, flag, flag_we) -- i.e. after unit_op() already set u_req=0 -- the
    bus is already safely idle. The real risk is a test that reads/asserts
    on a raw dut signal *outside* unit_op() and aborts before calling it
    again; idling explicitly here, before rst is even asserted, means the
    reset-release edge always sees a quiescent bus regardless of what an
    earlier test left behind (mirrors test/unit/fifo's reset_fifo()).
    """
    idle_unit_bus(dut)
    await reset_dut(dut, cycles=cycles)
