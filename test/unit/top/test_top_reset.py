"""cocotb tests for the reset synchronizer in the Tiny Tapeout wrapper
(src/tt_um_elementalcollision_tempo.v):

    rst_sync <= {rst_sync[0], ~rst_n};      // two flops on clk
    wire rst = rst_sync[1] | ~rst_n;        // assert immediately, release synchronously

Two cycle-exact properties, both functional (not just timing):

  * assert: rst_n low drives the internal reset high at once, with no clock
    edge in between (the pad is not waited on a clock);
  * release: after rst_n rises, the internal reset stays high through the
    next TWO rising clock edges and is low only after the second one. The
    first edge clears rst_sync[0], the second clears rst_sync[1].

The observable is the wrapper's internal `rst` wire (RTL simulation only: this
block is not run on the gate-level netlist, where the name is gone). It is the
net the whole design is reset by, so asserting on it states the property
directly; `rst_sync` is read as well to show that the assert needs no clock.

This is the test that kills the mutant `top_rst_unsynced` (rst = ~rst_n) of
test/mutation/campaign.py, which no other suite can see.
"""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer


SETTLE = Timer(1, unit="ns")   # clock period is 10 ns; 1 ns lets non-blocking updates land


async def start(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    for _ in range(4):               # long enough to fill both synchronizer flops
        await RisingEdge(dut.clk)
    await SETTLE
    assert dut.rst.value == 1 and dut.rst_sync.value == 0b11


@cocotb.test()
async def test_release_takes_two_clock_edges(dut):
    """rst stays high for exactly two rising edges after rst_n rises."""
    await start(dut)
    for phase_ns in (3, 8):          # release early and late in the clock cycle
        dut.rst_n.value = 0
        for _ in range(3):
            await RisingEdge(dut.clk)
        await Timer(phase_ns, unit="ns")
        assert dut.rst.value == 1
        dut.rst_n.value = 1          # released between edges, asynchronously to clk
        await SETTLE
        assert dut.rst.value == 1, "rst fell with rst_n instead of waiting for the clock"
        await RisingEdge(dut.clk)    # edge 1: rst_sync[0] clears, rst_sync[1] still holds the old 1
        await SETTLE
        assert dut.rst_sync.value == 0b10
        assert dut.rst.value == 1, "rst released after one clock edge, two are required"
        await RisingEdge(dut.clk)    # edge 2: the 0 reaches rst_sync[1]
        await SETTLE
        assert dut.rst_sync.value == 0b00
        assert dut.rst.value == 0, "rst still high after two clock edges"
        for _ in range(3):           # and it stays released
            await RisingEdge(dut.clk)
            await SETTLE
            assert dut.rst.value == 0


@cocotb.test()
async def test_assert_is_immediate(dut):
    """rst_n low raises rst without any clock edge (rst_sync has not moved)."""
    await start(dut)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    await SETTLE
    assert dut.rst.value == 0 and dut.rst_sync.value == 0
    await Timer(3, unit="ns")        # mid-cycle, well away from any edge
    dut.rst_n.value = 0
    await SETTLE
    assert dut.rst_sync.value == 0, "the flops cannot have seen rst_n yet"
    assert dut.rst.value == 1, "rst did not assert until a clock edge"
    # a low pulse that never spans a rising edge is still a reset of that width
    await Timer(2, unit="ns")
    dut.rst_n.value = 1
    await SETTLE
    assert dut.rst_sync.value == 0
    assert dut.rst.value == 0, "with no edge seen, rst follows rst_n straight back"
