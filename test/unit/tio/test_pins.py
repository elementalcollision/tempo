"""Immediate pin ops (OUTP/SETP/CLRP), OUTPB broadcast (f=1), PINCFG->
uio_oe/uio_out, INP synchronized-input latency + POUT loopback, RDTIME.
ISA.md 1.4, 4.4, 3 (0x36 f=1 OUTPB, v0.1.2); ARCH.md sec 6.
"""

import cocotb
from cocotb.triggers import ReadOnly

from tio_util import (
    OP_CLRP,
    OP_INP,
    OP_OUTP,
    OP_PINCFG,
    OP_RDTIME,
    OP_SETP,
    exp_uio_oe,
    exp_uio_out,
    issue,
    setup,
    tick,
)


@cocotb.test()
async def test_outp_basic_and_host_bits_ignored(dut):
    sim = await setup(dut)

    _, _, attempts, _ = await issue(sim, OP_OUTP, 0, a=0xFFFF, imm=0xFFFF)
    assert attempts == 1, "OUTP must complete in 1 attempt"
    assert int(dut.pout_q.value) == 0xFCFF, (
        "bits 8,9 (host-owned) must stay 0 even with mask=all-ones"
    )

    # CLRP over a sub-mask
    await issue(sim, OP_CLRP, 0, imm=0x00F0)
    assert int(dut.pout_q.value) == 0xFC0F

    # SETP targeting only the host-owned bits 8,9: no visible effect
    await issue(sim, OP_SETP, 1, imm=0x0300)
    assert int(dut.pout_q.value) == 0xFC0F, "writes to bits 8,9 must be ignored"

    # OUTP back to a known all-zero state
    await issue(sim, OP_OUTP, 1, a=0x0000, imm=0xFFFF)
    assert int(dut.pout_q.value) == 0x0000


@cocotb.test()
async def test_setp_clrp_masks(dut):
    sim = await setup(dut)

    await issue(sim, OP_SETP, 0, imm=0x0F0F)
    assert int(dut.pout_q.value) == 0x0C0F, "bits 8,9 of the mask (part of 0x0F0F) must be dropped"

    await issue(sim, OP_SETP, 1, imm=0xF0F0)
    assert int(dut.pout_q.value) == 0xFCFF, "bits 8,9 of the new mask must be dropped"

    await issue(sim, OP_CLRP, 0, imm=0x00FF)
    assert int(dut.pout_q.value) == 0xFC00

    await issue(sim, OP_CLRP, 1, imm=0xFFFF)
    assert int(dut.pout_q.value) == 0x0000


@cocotb.test()
async def test_pincfg_combos_drive_oe_and_out(dut):
    sim = await setup(dut)

    # POUT[7:0] = 0xAA (no serializer override -> pin_drive[7:0] == pout[7:0])
    await issue(sim, OP_OUTP, 0, a=0x00AA, imm=0x00FF)

    # bit0: dir=0,od=0 (input) / bit1: dir=1,od=0 (push-pull, drives 1)
    # bit2: dir=0,od=1 (open-drain, POUT=0 -> pulls low) / bit3: dir=1,od=1 (open-drain, POUT=1 -> released)
    # bits4-7: dir=0,od=0 (plain inputs) to also exercise pass-through of pout onto uio_out when od=0
    dir_v = 0x0A  # 0b0000_1010
    od_v = 0x0C  # 0b0000_1100
    rs = (od_v << 8) | dir_v
    await issue(sim, OP_PINCFG, 1, a=rs)

    assert int(dut.pcfg_q.value) == rs, "pcfg_q must read back {OD,DIR}"

    pin_drive = int(dut.pin_drive.value)
    assert (pin_drive & 0xFF) == 0xAA

    exp_oe = exp_uio_oe(dir_v, od_v, pin_drive & 0xFF)
    exp_out = exp_uio_out(od_v, pin_drive & 0xFF)
    assert int(dut.uio_oe_q.value) == exp_oe, (
        f"uio_oe_q={int(dut.uio_oe_q.value):#x} expected {exp_oe:#x}"
    )
    assert int(dut.uio_out_q.value) == exp_out, (
        f"uio_out_q={int(dut.uio_out_q.value):#x} expected {exp_out:#x}"
    )


@cocotb.test()
async def test_pincfg_all_input_and_all_output(dut):
    sim = await setup(dut)

    await issue(sim, OP_OUTP, 0, a=0x00F0, imm=0x00FF)  # pout[7:0] = 0xF0

    # all inputs: dir=0, od=0 -> oe=0 regardless of pout
    await issue(sim, OP_PINCFG, 1, a=0x0000)
    assert int(dut.uio_oe_q.value) == 0x00
    assert int(dut.uio_out_q.value) == 0xF0

    # all push-pull outputs: dir=0xFF, od=0
    await issue(sim, OP_PINCFG, 0, a=0x00FF)
    assert int(dut.uio_oe_q.value) == 0xFF
    assert int(dut.uio_out_q.value) == 0xF0

    # all open-drain: dir=don't care, od=0xFF
    await issue(sim, OP_PINCFG, 1, a=0xFF00)
    exp_oe = exp_uio_oe(0x00, 0xFF, 0xF0)
    assert int(dut.uio_oe_q.value) == exp_oe
    assert int(dut.uio_out_q.value) == 0x00, "open-drain always drives uio_out=0"


@cocotb.test()
async def test_inp_pout_loopback_no_delay(dut):
    sim = await setup(dut)
    # 0xA4 (bit0=0) placed at bits [15:8] so it doesn't touch host-owned
    # bit 8; pins_q[15:8] mirrors POUT[15:8] directly (ARCH 6), no sync delay.
    await issue(sim, OP_OUTP, 0, a=0xA400, imm=0xFF00)
    rd, _, _, _ = await issue(sim, OP_INP, 1)
    pins = rd & 0xFFFFFF
    assert (pins >> 8) & 0xFF == 0xA4, "pins_q[15:8] must mirror POUT[15:8] with no delay"


@cocotb.test()
async def test_inp_synchronizer_latency(dut):
    sim = await setup(dut)

    await tick(sim)
    dut.uio_in.value = 0xA5
    dut.ui_in.value = 0x5A

    # immediately: still old (0) -- 2-flop synchronizer has not moved yet
    await ReadOnly()
    pins = int(dut.pins_q.value)
    assert (pins & 0xFF) == 0x00
    assert ((pins >> 16) & 0xFF) == 0x00

    await tick(sim)
    await ReadOnly()
    pins = int(dut.pins_q.value)
    assert (pins & 0xFF) == 0x00, "1 cycle after the pad change: still not visible"
    assert ((pins >> 16) & 0xFF) == 0x00

    await tick(sim)
    await ReadOnly()
    pins = int(dut.pins_q.value)
    assert (pins & 0xFF) == 0xA5, "2 cycles after the pad change: now visible"
    assert ((pins >> 16) & 0xFF) == 0x5A

    rd, _, _, _ = await issue(sim, OP_INP, 0)
    assert (rd & 0xFF) == 0xA5
    assert ((rd >> 16) & 0xFF) == 0x5A


@cocotb.test()
async def test_rdtime(dut):
    sim = await setup(dut)
    for _ in range(7):
        await tick(sim)

    rd, _, attempts, t_done = await issue(sim, OP_RDTIME, 0)
    assert attempts == 1
    assert rd == t_done, f"RDTIME must return time_q of its own completion cycle: rd={rd} t_done={t_done}"


@cocotb.test()
async def test_outpb_broadcast(dut):
    """ISA v0.1.2: OUTP with f=1 (OUTPB) broadcasts bit 0 of rs to every
    masked pin instead of taking value bits at the mask positions."""
    sim = await setup(dut)
    mask = 0x0C03  # pins 0,1,10,11

    _, _, attempts, _ = await issue(sim, OP_OUTP, 0, a=1, imm=mask, f=1)
    assert attempts == 1, "OUTPB must complete in 1 attempt, same as OUTP"
    assert int(dut.pout_q.value) & mask == mask, "rs[0]=1 must set every masked pin"
    assert int(dut.pout_q.value) & ~mask & 0xFFFF == 0, "unmasked bits must be untouched"

    await issue(sim, OP_OUTP, 1, a=0, imm=mask, f=1)
    assert int(dut.pout_q.value) & mask == 0, "rs[0]=0 must clear every masked pin"

    # f=1 with a value whose bit 0 is 0 but other bits are 1 still broadcasts 0
    await issue(sim, OP_OUTP, 0, a=0xFFFE, imm=mask, f=1)
    assert int(dut.pout_q.value) & mask == 0, "only rs[0] matters for the broadcast, not the rest of rs"

    # f=0 on the same opcode is plain OUTP: value bits at the mask positions
    await issue(sim, OP_OUTP, 1, a=mask, imm=mask, f=0)
    assert int(dut.pout_q.value) & mask == mask & ~0x0300, (
        "f=0 must still behave as plain OUTP (host bits 8,9 forced 0)"
    )
