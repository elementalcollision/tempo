"""A serializer's line level on the output-only pins (8..15) and on the bidirectional pins (0..7).
ISA.md 1.4, 4.7 (clarified in v0.1.5, CHANGELOG.md).

The serializer block drives ser_ovr_mask/ser_ovr_val; tempo_tio puts them on the pad:

  tempo_tio.v  pin_drive = (pout_r & ~ser_ovr_mask) | (ser_ovr_val & ser_ovr_mask)
  tempo_tio.v  pins_q    = {ui_sync1, pout_r[15:8], uio_sync1}

so PINS[15:8] is POUT, whatever the serializer drives, and PINS[7:0] is the pad through the
two-flop synchronizer. The tests close the loop the way the pad does: uio_in follows uio_out_q
(where uio_oe_q is set) in the same cycle, from the falling edge.
"""

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from tio_util import OP_OUTP, OP_PINCFG, issue, setup, tick


async def pad_loop(dut):
    """uio_in follows the driven pad level; a released pin reads 0."""
    while True:
        await FallingEdge(dut.clk)
        dut.uio_in.value = int(dut.uio_out_q.value) & int(dut.uio_oe_q.value)


async def watch_cycles(dut, n):
    """(pin_drive, pins_q, pout_q, uio_out_q, uio_oe_q) per cycle, `n` cycles."""
    rows = []
    for _ in range(n):
        await RisingEdge(dut.clk)
        await ReadOnly()
        rows.append(tuple(int(x.value) for x in (dut.pin_drive, dut.pins_q, dut.pout_q,
                                                 dut.uio_out_q, dut.uio_oe_q)))
    return rows


@cocotb.test()
async def test_pin_10_shows_pout_not_the_serializer(dut):
    """The pad level of pin 10 follows the serializer (pin_drive), PINS[10] stays POUT[10]."""
    sim = await setup(dut)
    await tick(sim)
    dut.ser_ovr_mask.value = 0x0400
    dut.ser_ovr_val.value = 0x0400
    rows = await watch_cycles(dut, 8)
    for pd, pins, pout, _, _ in rows[1:]:
        assert pd & 0x0400, "the serializer's level is on the pad"
        assert not (pins & 0x0400), "PINS[10] is POUT[10]: the serializer's level is not in it"
        assert not (pout & 0x0400)

    # POUT = 1 with the serializer driving 0: the pad is low, PINS[10] reads 1
    await tick(sim)
    await issue(sim, OP_OUTP, 0, a=0xFFFF, imm=0x0400)
    await tick(sim)
    dut.ser_ovr_val.value = 0x0000
    rows = await watch_cycles(dut, 4)
    for pd, pins, pout, _, _ in rows[1:]:
        assert not (pd & 0x0400)
        assert pins & 0x0400 and pout & 0x0400


@cocotb.test()
async def test_pin_2_shows_the_pad_three_cycles_after_the_event(dut):
    """A driven bidirectional pin: the serializer level is registered at the end of the event
    cycle E (the override changes in E+1: pin_drive, uio_out_q), so the pad is in E+1, the first
    synchronizer flop holds it in E+2 and PINS[2] shows it in E+3."""
    sim = await setup(dut)
    cocotb.start_soon(pad_loop(dut))
    await issue(sim, OP_PINCFG, 0, a=0x0004)         # DIR[2] = 1
    await tick(sim)
    await tick(sim)
    # The override is written right after an edge, so the pad changes in this cycle (call it
    # X = E+1); watch_cycles() starts at X+1: row 0 is X+1, row 1 is X+2 = E+3.
    dut.ser_ovr_mask.value = 0x0004
    dut.ser_ovr_val.value = 0x0004
    rows = await watch_cycles(dut, 6)
    assert rows[0][3] & 4 and rows[0][4] & 4, "X+1: the pad is driven high"
    assert not rows[0][1] & 4, "X+1: PINS[2] still low (the first flop holds the pad)"
    assert rows[1][1] & 4, "X+2 = E+3: PINS[2] shows the serializer level"
    assert all(r[1] & 4 for r in rows[1:])

    # a falling level takes the same three cycles
    await tick(sim)
    dut.ser_ovr_val.value = 0x0000
    rows = await watch_cycles(dut, 6)
    assert not rows[0][3] & 4 and rows[0][1] & 4
    assert not rows[1][1] & 4 and not any(r[1] & 4 for r in rows[1:])


@cocotb.test()
async def test_pin_2_not_driven_carries_no_serializer_level(dut):
    """With DIR[2] and OD[2] clear the override does not enable the pad's output driver:
    uio_oe_q[2] stays 0 (tempo_tio.v: uio_oe_q = (od_q & ~pin_drive[7:0]) | (~od_q & dir_q))."""
    sim = await setup(dut)
    await tick(sim)
    dut.ser_ovr_mask.value = 0x0004
    dut.ser_ovr_val.value = 0x0004
    rows = await watch_cycles(dut, 4)
    for _, _, _, out, oe in rows:
        assert not (oe & 4)
