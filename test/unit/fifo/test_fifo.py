"""cocotb tests for tempo_fifo (src/tempo_fifo.v).

Drives push/pdata/pop directly (no unit bus involved) against a Python
deque reference model implementing the same accept rules:
  - push accepted unless full without a simultaneous pop
  - pop accepted unless empty (even with a simultaneous push)
  - qdata is the current (pre-update) head, combinationally

Every read of DUT state happens inside drive_cycle()'s own ReadOnly
sample, and callers chain off its returned snapshot dict rather than
issuing a standalone `await ReadOnly()` of their own: cocotb forbids
writing a signal while still inside the ReadOnly phase of the same time
step, so a bare "await ReadOnly(); <asserts>; <write dut.x.value>" always
crashes the simulator the moment it tries to write. Routing every check
through drive_cycle's snapshot (sampled, then immediately followed by
RisingEdge) avoids that trap entirely.
"""
import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tempo_bus import make_rng, reset_dut, start_clock  # noqa: E402

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge  # noqa: E402

DEPTH = 4
WIDTH = 32
MASK = (1 << WIDTH) - 1


async def reset_fifo(dut, cycles=3):
    """reset_dut(), but idle push/pop/pdata first.

    tempo_fifo's rst intentionally does not touch push/pop (they're
    stimulus, not state), so if a *previous* test left push or pop
    asserted (e.g. it aborted mid-assertion right after a drive_cycle
    call, whose signal writes persist), that stale value would still be
    live at the reset-release edge and could register as a real
    push/pop right then. Idling first, before rst is even asserted,
    means the release edge always sees a quiescent bus regardless of
    what an earlier test left behind.
    """
    dut.push.value  = 0
    dut.pdata.value = 0
    dut.pop.value   = 0
    await reset_dut(dut, cycles=cycles)


class FifoModel:
    """Reference model mirroring tempo_fifo's exact accept rules."""

    def __init__(self, depth):
        self.depth = depth
        self.q = collections.deque()

    @property
    def full(self):
        return len(self.q) == self.depth

    @property
    def empty(self):
        return len(self.q) == 0

    @property
    def level(self):
        return len(self.q)

    @property
    def head(self):
        return self.q[0] if self.q else None

    def step(self, push, pdata, pop):
        do_pop = pop and not self.empty
        do_push = push and (not self.full or pop)
        if do_pop:
            self.q.popleft()
        if do_push:
            self.q.append(pdata & MASK)


async def drive_cycle(dut, model, push, pdata, pop, msg=""):
    """Drive one cycle's push/pop/pdata; sample+check pre-edge outputs
    against the model's pre-step state; step the model; advance the clock.

    Returns a dict snapshot of the pre-edge dut outputs (full/empty/level/
    qdata) sampled this cycle, so callers can assert on it without issuing
    their own (unsafe) standalone ReadOnly.
    """
    dut.push.value  = 1 if push else 0
    dut.pdata.value = pdata & MASK
    dut.pop.value   = 1 if pop else 0

    await ReadOnly()
    full  = int(dut.full.value)
    empty = int(dut.empty.value)
    level = int(dut.level.value)

    assert full == int(model.full), f"full mismatch {msg}"
    assert empty == int(model.empty), f"empty mismatch {msg}"
    assert level == model.level, f"level mismatch {msg}: dut={level} model={model.level}"

    # qdata is only meaningful (defined) once something has been pushed;
    # storage isn't reset (no initial blocks / reset value for mem[]), so
    # an empty fifo's head word is genuinely X in simulation -- don't try
    # to int()-convert it in that case.
    qdata = None
    if not model.empty:
        qdata = int(dut.qdata.value)
        assert qdata == model.head, (
            f"qdata mismatch {msg}: dut=0x{qdata:x} model=0x{model.head:x}"
        )

    model.step(push, pdata, pop)
    await RisingEdge(dut.clk)
    return {"full": full, "empty": empty, "level": level, "qdata": qdata}


@cocotb.test()
async def test_reset_state(dut):
    """After reset the FIFO is empty, level 0, not full."""
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)
    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=False, msg="(reset)")
    assert snap["empty"] == 1 and snap["full"] == 0 and snap["level"] == 0


@cocotb.test()
async def test_fill_then_drain_in_order(dut):
    """Push DEPTH values with no pops, then pop them all: FIFO order."""
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)

    values = [0x1111_0001, 0x2222_0002, 0x3333_0003, 0x4444_0004]
    for v in values:
        await drive_cycle(dut, model, push=True, pdata=v, pop=False)

    # push on full (no pop) must be dropped; this call's pre-edge snapshot
    # reflects the state after the 4 pushes above have committed.
    snap = await drive_cycle(dut, model, push=True, pdata=0xBAD, pop=False)
    assert snap["full"] == 1 and snap["level"] == DEPTH

    popped = []
    for _ in range(DEPTH):
        snap = await drive_cycle(dut, model, push=False, pdata=0, pop=True)
        popped.append(snap["qdata"])
    assert popped == values, f"pop order mismatch: {[hex(v) for v in popped]}"

    # pop on empty must be a no-op
    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=True)
    assert snap["empty"] == 1 and snap["level"] == 0


@cocotb.test()
async def test_simultaneous_push_pop_partial(dut):
    """Push+pop the same cycle while neither empty nor full: level unchanged."""
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)

    await drive_cycle(dut, model, push=True, pdata=0xAAAA0000, pop=False)
    await drive_cycle(dut, model, push=True, pdata=0xBBBB0001, pop=False)

    # Pre-edge snapshot reflects the 2 pushes above: level going INTO the
    # simultaneous push+pop cycle below.
    snap = await drive_cycle(dut, model, push=True, pdata=0xCCCC0002, pop=True)
    level_before = snap["level"]
    assert snap["qdata"] == 0xAAAA0000, "head is still the 1st push (pop takes effect this edge)"

    # Next call's pre-edge snapshot reflects the RESULT of that simultaneous
    # cycle: one out, one in -> level unchanged, head advanced to the 2nd push.
    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=False)
    assert snap["level"] == level_before, "level must be unchanged"
    assert snap["qdata"] == 0xBBBB0001


@cocotb.test()
async def test_push_into_full_with_simultaneous_pop(dut):
    """Push into a FULL fifo, rescued by a simultaneous pop: net level unchanged."""
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)

    values = [0x10, 0x20, 0x30, 0x40]
    for v in values:
        await drive_cycle(dut, model, push=True, pdata=v, pop=False)

    popped = []

    # full + push + pop -> both happen, level unchanged, new value (0x50)
    # queued. Pre-edge snapshot reflects the fill above (full, head 0x10);
    # this call's pop removes that head, so record it as the 1st pop.
    snap = await drive_cycle(dut, model, push=True, pdata=0x50, pop=True)
    assert snap["full"] == 1
    popped.append(snap["qdata"])

    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=False)
    assert snap["full"] == 1, "one out, one in -> still full"

    for _ in range(DEPTH):
        snap = await drive_cycle(dut, model, push=False, pdata=0, pop=True)
        popped.append(snap["qdata"])

    assert popped == [0x10, 0x20, 0x30, 0x40, 0x50], [hex(v) for v in popped]


@cocotb.test()
async def test_pop_on_empty_ignored_even_with_simultaneous_push(dut):
    """Empty + push + pop: pop is a no-op (nothing to remove); push proceeds."""
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)

    snap = await drive_cycle(dut, model, push=True, pdata=0xCAFEBABE, pop=True)
    assert snap["empty"] == 1, "pre-edge: still the reset (empty) state"

    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=False)
    assert snap["level"] == 1, "the push must have landed"
    assert snap["empty"] == 0
    assert snap["qdata"] == 0xCAFEBABE


@cocotb.test()
async def test_push_on_full_without_pop_dropped(dut):
    await start_clock(dut)
    await reset_fifo(dut)
    model = FifoModel(DEPTH)
    for v in (1, 2, 3, 4):
        await drive_cycle(dut, model, push=True, pdata=v, pop=False)

    snap = await drive_cycle(dut, model, push=True, pdata=0xDEAD, pop=False)
    head_before = snap["qdata"]
    level_before = snap["level"]

    snap = await drive_cycle(dut, model, push=False, pdata=0, pop=False)
    assert snap["level"] == level_before
    assert snap["qdata"] == head_before


@cocotb.test()
async def test_random_sequences(dut):
    """Randomized push/pop/pdata streams vs. the Python deque model,
    including the empty/full boundaries, for several independent runs."""
    await start_clock(dut)
    rng = make_rng("fifo-random")

    for run in range(6):
        await reset_fifo(dut)
        model = FifoModel(DEPTH)
        for i in range(400):
            # Bias sampling so we spend real time at/near empty and full.
            push = rng.random() < 0.55
            pop  = rng.random() < 0.55
            pdata = rng.getrandbits(WIDTH)
            await drive_cycle(dut, model, push=push, pdata=pdata, pop=pop,
                               msg=f"(run {run}, step {i})")


@cocotb.test()
async def test_level_and_full_empty_never_contradict(dut):
    """Sanity: full implies level==DEPTH, empty implies level==0, and the
    two are never simultaneously true (DEPTH>0), across a random run."""
    await start_clock(dut)
    await reset_fifo(dut)
    rng = make_rng("fifo-invariants")
    model = FifoModel(DEPTH)
    for _ in range(300):
        push = rng.random() < 0.5
        pop  = rng.random() < 0.5
        pdata = rng.getrandbits(WIDTH)
        snap = await drive_cycle(dut, model, push=push, pdata=pdata, pop=pop)
        assert not (snap["full"] and snap["empty"])
        assert snap["full"] == (snap["level"] == DEPTH)
        assert snap["empty"] == (snap["level"] == 0)
