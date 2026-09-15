"""Shared helpers for tempo_tio cocotb unit tests.

tempo_tio is tested standalone (no tempo_core): this module emulates the
core's side of the unit-request bus (ARCH.md sec 5/6) directly, including
its re-issue protocol for blocking ops (ARCH.md sec 2: a thread's u_req is
asserted for exactly one cycle in its own execute-cycle parity, repeating
every NT=2 cycles with u_first=0 until u_done).

Opcodes below mirror src/tempo_defs.vh (OP_INP..OP_WAITP, 0x34-0x3F). Per
ISA.md CHANGELOG v0.1.1, the SER/CRC/SYS opcodes were regrouped to
0x1D/0x1E/0x1F with a u_sub sub-field; that does not touch tempo_tio or
this range, so those opcodes are not needed here.
"""

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

CLK_PERIOD_NS = 10
MAX_ATTEMPTS = 2000

# ---- opcodes (tempo_defs.vh) ----
OP_INP = 0x34
OP_INT = 0x35
OP_OUTP = 0x36
OP_OUTT = 0x37
OP_SETP = 0x38  # f=1 -> SETPT
OP_CLRP = 0x39  # f=1 -> CLRPT
OP_PINCFG = 0x3A
OP_RDTIME = 0x3B
OP_WAITT = 0x3C
OP_WATCH = 0x3D
OP_WAITE = 0x3E
OP_WAITP = 0x3F

# watcher conditions (ISA 4.6)
COND_LOW = 0
COND_HIGH = 1
COND_RISING = 2
COND_FALLING = 3

MASK32 = 0xFFFFFFFF
MASK16 = 0xFFFF


def u32(x):
    return x & MASK32


def u16(x):
    return x & MASK16


def sext16(imm):
    imm &= MASK16
    return imm - 0x10000 if imm & 0x8000 else imm


def reached(now, t):
    """Python model of tempo_tio's reached(): signed(now - t) >= 0."""
    return (((now - t) & MASK32) >> 31) == 0


def exp_uio_oe(dir_v, od_v, pin_drive_v):
    """Reference model of ARCH.md 6: uio_oe_q[i] = od[i] ? ~pin_drive[i] : dir[i]."""
    oe = 0
    for i in range(8):
        d = (dir_v >> i) & 1
        o = (od_v >> i) & 1
        pd = (pin_drive_v >> i) & 1
        bit = (1 - pd) if o else d
        oe |= bit << i
    return oe


def exp_uio_out(od_v, pin_drive_v):
    """Reference model: uio_out_q[i] = od[i] ? 0 : pin_drive[i]."""
    out = 0
    for i in range(8):
        o = (od_v >> i) & 1
        pd = (pin_drive_v >> i) & 1
        out |= (0 if o else pd) << i
    return out


class Sim:
    """Bundles the dut handle with the shared cycle counter that issue()
    uses to track each thread's execute-cycle parity. Only tick()/issue()
    increment sim.n; nothing else may, or the parity tracking races."""

    def __init__(self, dut):
        self.dut = dut
        self.n = 0


async def tick(sim):
    await RisingEdge(sim.dut.clk)
    sim.n += 1


async def start_clock(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_PERIOD_NS, unit="ns").start())


def _idle_inputs(dut):
    dut.rst.value = 0
    dut.time_rst.value = 0
    dut.uio_in.value = 0
    dut.ui_in.value = 0
    dut.ser_ovr_mask.value = 0
    dut.ser_ovr_val.value = 0
    dut.u_req.value = 0
    dut.u_first.value = 0
    dut.u_op.value = 0
    dut.u_f.value = 0
    dut.u_tid.value = 0
    dut.u_a.value = 0
    dut.u_b.value = 0
    dut.u_imm.value = 0
    dut.u_rs_zero.value = 0
    dut.treset.value = 0
    dut.late_clr.value = 0


async def setup(dut, seed=None):
    """Start the clock, apply reset, and return a fresh Sim. After this
    returns, dut.time_q reads 0 (the first post-reset cycle, ISA 1.5) and
    the simulation sits at a normal (writable) point -- deliberately NOT
    ReadOnly, so callers may immediately drive inputs (uio_in, u_req, ...).
    Reading a registered output (like time_q) here is safe without an
    extra ReadOnly: its value was already committed by the last RisingEdge.
    """
    if seed is not None:
        random.seed(seed)
    await start_clock(dut)
    _idle_inputs(dut)
    dut.rst.value = 1
    for _ in range(5):
        await RisingEdge(dut.clk)
    dut.rst.value = 0  # this same cycle (not yet advanced) is the first
    # post-reset cycle: rst was 1 through the last edge above, so time_q
    # was just committed to 0 and reads 0 from here until the next edge.
    return Sim(dut)


async def issue(sim, op, tid, a=0, b=0, imm=0, f=0, rs_zero=False):
    """Drive the u_* bus for one instruction, emulating the core's
    re-issue protocol. Asserts u_req for one cycle at thread tid's
    execute-cycle parity (sim.n % 2 == tid); if u_done sampled at ReadOnly
    is 0, deasserts u_req and retries every 2 cycles with u_first=0 until
    done. Returns (rd, flag, attempts, t_done) where t_done is time_q as
    sampled (at ReadOnly) in the same cycle u_done was observed high --
    this is what callers should use to reason about "time at completion"
    instead of counting ticks by hand.
    """
    dut = sim.dut
    attempts = 0
    first = True
    while True:
        await tick(sim)
        if (sim.n % 2) != tid:
            dut.u_req.value = 0
            continue

        dut.u_req.value = 1
        dut.u_first.value = 1 if first else 0
        dut.u_op.value = op
        dut.u_tid.value = tid
        dut.u_f.value = 1 if f else 0
        dut.u_a.value = u32(a)
        dut.u_b.value = u32(b)
        dut.u_imm.value = u16(imm)
        dut.u_rs_zero.value = 1 if rs_zero else 0
        attempts += 1
        first = False

        await ReadOnly()
        done = int(dut.u_done.value) == 1
        rd = int(dut.u_rd.value)
        flag = int(dut.u_flag.value)
        t_now = int(dut.time_q.value)

        if done:
            await tick(sim)
            dut.u_req.value = 0
            # Land at a ReadOnly-synced point, not just past the commit
            # edge: a bare post-RisingEdge read of a just-updated
            # registered signal can observe a stale (pre-edge) value on
            # this toolchain (VPI value queries are only guaranteed
            # settled once the ReadOnly/postponed region is reached).
            # Since reading dut state right after issue() returns is the
            # overwhelmingly common pattern in this suite, make that safe
            # by construction here; callers that need to WRITE immediately
            # after must first do an extra tick()/RisingEdge of their own.
            await ReadOnly()
            return rd, flag, attempts, t_now

        assert attempts < MAX_ATTEMPTS, (
            f"issue(op={op:#x}, tid={tid}) did not complete in "
            f"{MAX_ATTEMPTS} attempts"
        )


async def force_time(sim, value):
    """Testbench-only hierarchical deposit into the free-running TIME
    counter, used to reach the 2**32 wrap boundary without waiting for it."""
    await tick(sim)
    sim.dut.time_q.value = u32(value)


async def pulse_treset(sim, tid):
    """One-cycle treset[tid] pulse. Assumes treset is 0 on entry (true of
    every call in this suite: it is idle except during the pulse itself),
    so this never needs to read back a signal it just wrote -- a
    just-written value is not reliably readable until a later sync point
    on this toolchain (see the note in issue())."""
    dut = sim.dut
    await tick(sim)
    dut.treset.value = 1 << tid
    await tick(sim)
    dut.treset.value = 0


async def pulse_late_clr(sim, tid):
    """One-cycle late_clr[tid] pulse; see pulse_treset()'s note on why this
    does not read back the signal it just wrote."""
    dut = sim.dut
    await tick(sim)
    dut.late_clr.value = 1 << tid
    await tick(sim)
    dut.late_clr.value = 0


def start_pout_monitor(sim):
    """Start a background coroutine sampling (time_q, pout_q) every cycle
    (RisingEdge, then ReadOnly so combinational/registered state has
    settled) and return the growing list it appends to. Does not touch
    sim.n; safe to run concurrently with issue()."""
    samples = []

    async def _mon():
        dut = sim.dut
        while True:
            await RisingEdge(dut.clk)
            await ReadOnly()
            samples.append((int(dut.time_q.value), int(dut.pout_q.value)))

    cocotb.start_soon(_mon())
    return samples


def predict_done_time(sim, tid, ready_predicate):
    """Predict the time_q value at which a following
    ``issue(sim, ..., tid, ...)`` call will observe u_done, given a
    monotonic ready_predicate(time_value) (once true for some time value
    it stays true for all later ones -- e.g. reached()) and assuming
    dut.time_q free-runs (+1/cycle) from here on. This mirrors issue()'s
    own tick/parity loop as an independent model, without touching sim.n.
    Call it with sim settled (e.g. right after a ReadOnly) so
    int(dut.time_q.value) and sim.n % 2 are both current.
    """
    t = int(sim.dut.time_q.value)
    parity = sim.n % 2
    while True:
        t = u32(t + 1)
        parity ^= 1
        if parity == tid and ready_predicate(t):
            return t


async def wait_until_sampled(sim, samples, target_time, margin=3):
    """Advance the clock (plain RisingEdge; does not touch sim.n) until
    `samples` (from start_pout_monitor) has recorded at least up to
    target_time + margin. The margin absorbs any same-edge ordering slop
    between this coroutine and the monitor coroutine."""
    dut = sim.dut
    limit = 0
    while not (samples and samples[-1][0] >= target_time + margin):
        await RisingEdge(dut.clk)
        limit += 1
        assert limit < 5000, "pout monitor did not catch up"
