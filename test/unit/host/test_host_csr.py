"""CSR tests: SCRATCH/IRQ_MASK R/W, CTRL pulses (step/rst/resume/time_rst),
PC0/PC1 write gating and pc_init_1 update, STATUS layout + h2c_ovf
clear-on-read, FLAGS W1C, and debug register reads."""

import cocotb
from cocotb.triggers import ClockCycles

from host_common import (
    setup, le_bytes, from_le_bytes,
    write_csr_payload, read_csr_payload, read_csr,
    record_pulses, transfer_cycles, assert_single_pulse,
    HCMD_WRITE_CSR, HCMD_READ_CSR, HCMD_STATUS,
    CSR_CTRL, CSR_PC0, CSR_PC1, CSR_FLAGS, CSR_IRQ_MASK, CSR_SCRATCH,
    CSR_T0_R0, CSR_T1_R0,
    CTRL_RUN0, CTRL_RUN1, CTRL_STEP0, CTRL_STEP1, CTRL_RST0, CTRL_RST1,
    CTRL_TIME_RST, CTRL_CLR_ILLEG,
)


@cocotb.test()
async def test_scratch_rw(dut):
    spi = await setup(dut)
    for value in (0x00000000, 0xFFFFFFFF, 0x12345678, 0xA5A5A5A5):
        await spi.transfer(write_csr_payload(CSR_SCRATCH, value))
        got = await read_csr(spi, CSR_SCRATCH)
        assert got == value, f"SCRATCH: wrote {value:#010x}, read {got:#010x}"


@cocotb.test()
async def test_irq_mask_rw(dut):
    spi = await setup(dut)
    for value in (0x000, 0x3FF, 0x155, 0x0AA):
        await spi.transfer(write_csr_payload(CSR_IRQ_MASK, value))
        got = await read_csr(spi, CSR_IRQ_MASK)
        assert got == value, f"IRQ_MASK: wrote {value:#x}, read {got:#x}"
        assert int(dut.irq_mask.value) == value


@cocotb.test()
async def test_ctrl_run_level_persists(dut):
    """run[1:0] is a level that holds until the next CTRL write changes it."""
    spi = await setup(dut)

    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN0)))
    await ClockCycles(dut.clk, 5)
    assert int(dut.run.value) == 0b01

    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN1)))
    await ClockCycles(dut.clk, 5)
    assert int(dut.run.value) == 0b10, "writing run1 should also clear run0 (level write)"

    # holds across an unrelated read
    await read_csr(spi, CSR_SCRATCH)
    assert int(dut.run.value) == 0b10


@cocotb.test()
async def test_ctrl_step_pulse(dut):
    spi = await setup(dut)
    payload = write_csr_payload(CSR_CTRL, (1 << CTRL_STEP0))
    rec = cocotb.start_soon(record_pulses(dut, lambda: dut.step.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    samples = await rec
    assert_single_pulse(samples, 0b01)


@cocotb.test()
async def test_ctrl_rst_pulse_clears_run(dut):
    """rst0 is a pulse; it also clears host's run0 bit (HOST.md 2)."""
    spi = await setup(dut)
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN0)))
    await ClockCycles(dut.clk, 5)
    assert int(dut.run.value) == 0b01

    payload = write_csr_payload(CSR_CTRL, (1 << CTRL_RST0))
    rec = cocotb.start_soon(record_pulses(dut, lambda: dut.treset.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    samples = await rec
    assert_single_pulse(samples, 0b01)

    assert int(dut.run.value) == 0b00, "rst0 should clear run0"


@cocotb.test()
async def test_ctrl_resume_pulse_on_run_write(dut):
    """Writing CTRL with a run bit = 1 also pulses resume for that thread."""
    spi = await setup(dut)
    payload = write_csr_payload(CSR_CTRL, (1 << CTRL_RUN1))
    rec = cocotb.start_soon(record_pulses(dut, lambda: dut.resume.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    samples = await rec
    assert_single_pulse(samples, 0b10)


@cocotb.test()
async def test_ctrl_time_rst_and_clr_illegal_pulse(dut):
    spi = await setup(dut)
    payload = write_csr_payload(CSR_CTRL, (1 << CTRL_TIME_RST) | (1 << CTRL_CLR_ILLEG))
    rec_t = cocotb.start_soon(record_pulses(dut, lambda: dut.time_rst.value, transfer_cycles(len(payload))))
    rec_i = cocotb.start_soon(record_pulses(dut, lambda: dut.illegal_clr.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    assert_single_pulse(await rec_t, 1)
    assert_single_pulse(await rec_i, 1)


@cocotb.test()
async def test_pc0_write_gated_by_run(dut):
    spi = await setup(dut)

    # run0 = 0: PC0 write must pulse pc_we[0] and present pc_wdata
    payload = write_csr_payload(CSR_PC0, 0x123)
    rec_we = cocotb.start_soon(record_pulses(dut, lambda: dut.pc_we.value, transfer_cycles(len(payload))))
    rec_wd = cocotb.start_soon(record_pulses(dut, lambda: dut.pc_wdata.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    assert_single_pulse(await rec_we, 0b01)
    wd_samples = await rec_wd
    assert any(v == 0x123 for _, v in wd_samples), f"pc_wdata never showed 0x123: {wd_samples}"

    # run0 = 1: PC0 write must NOT pulse pc_we[0]
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN0)))
    await ClockCycles(dut.clk, 5)

    payload2 = write_csr_payload(CSR_PC0, 0x1AB)
    rec_we2 = cocotb.start_soon(record_pulses(dut, lambda: dut.pc_we.value, transfer_cycles(len(payload2))))
    await spi.transfer(payload2)
    samples2 = await rec_we2
    assert samples2 == [], f"pc_we pulsed while run0=1: {samples2}"


@cocotb.test()
async def test_pc1_write_updates_pc_init_1_and_gated_pc_we(dut):
    spi = await setup(dut)

    # reset default per spec
    assert int(dut.pc_init_1.value) == 0x200

    payload = write_csr_payload(CSR_PC1, 0x0AB)
    rec_we = cocotb.start_soon(record_pulses(dut, lambda: dut.pc_we.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    assert_single_pulse(await rec_we, 0b10)
    await ClockCycles(dut.clk, 2)
    assert int(dut.pc_init_1.value) == 0x0AB

    # set run1, then PC1 write should still update pc_init_1 but NOT pulse pc_we[1]
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN1)))
    await ClockCycles(dut.clk, 5)

    payload2 = write_csr_payload(CSR_PC1, 0x155)
    rec_we2 = cocotb.start_soon(record_pulses(dut, lambda: dut.pc_we.value, transfer_cycles(len(payload2))))
    await spi.transfer(payload2)
    samples2 = await rec_we2
    assert samples2 == [], f"pc_we pulsed while run1=1: {samples2}"
    await ClockCycles(dut.clk, 2)
    assert int(dut.pc_init_1.value) == 0x155, "pc_init_1 must update regardless of run1"


@cocotb.test()
async def test_status_layout(dut):
    spi = await setup(dut)

    dut.halted.value = 0b01
    dut.late_q.value = 0b10
    dut.illegal.value = 1
    dut.h2c_level.value = 3
    dut.c2h_level.value = 2
    dut.irq.value = 1
    dut.flags_q.value = 0x5A
    dut.sig_q.value = 0xC3
    dut.h2c_ovf.value = 1
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN1)))
    await ClockCycles(dut.clk, 5)

    rsp = await spi.transfer([HCMD_STATUS, 0, 0, 0, 0])
    status = from_le_bytes(rsp[1:5])

    expected = 0
    expected |= 0b01          # halted[0]=1, halted[1]=0 -> bits[1:0]
    expected |= (0b10) << 2   # run0=0, run1=1 -> bits[3:2]
    expected |= (3) << 4      # h2c_level
    expected |= (2) << 8      # c2h_level
    expected |= (1) << 11     # h2c_ovf
    expected |= (1) << 12     # illegal
    expected |= (0) << 13     # late0
    expected |= (1) << 14     # late1
    expected |= (1) << 15     # irq
    expected |= (0x5A) << 16  # flags
    expected |= (0xC3) << 24  # signals

    assert status == expected, f"STATUS mismatch: expected {expected:#010x}, got {status:#010x}"


@cocotb.test()
async def test_status_clears_h2c_ovf(dut):
    spi = await setup(dut)
    dut.h2c_ovf.value = 1
    await ClockCycles(dut.clk, 2)

    rsp = await spi.transfer([HCMD_STATUS, 0, 0, 0, 0])
    status = from_le_bytes(rsp[1:5])
    assert (status >> 11) & 1 == 1, "first STATUS read should still show h2c_ovf=1"

    payload = [HCMD_STATUS, 0, 0, 0, 0]
    rec = cocotb.start_soon(record_pulses(dut, lambda: dut.h2c_ovf_clr.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    assert_single_pulse(await rec, 1)


@cocotb.test()
async def test_flags_w1c(dut):
    spi = await setup(dut)
    payload = write_csr_payload(CSR_FLAGS, 0b0010_1001)
    rec = cocotb.start_soon(record_pulses(dut, lambda: dut.flags_clr.value, transfer_cycles(len(payload))))
    await spi.transfer(payload)
    assert_single_pulse(await rec, 0b0010_1001)


@cocotb.test()
async def test_debug_register_read(dut):
    spi = await setup(dut)

    for idx, expect_tid, expect_ridx in (
        (CSR_T0_R0 + 0, 0, 0),
        (CSR_T0_R0 + 5, 0, 5),
        (CSR_T1_R0 + 0, 1, 0),
        (CSR_T1_R0 + 7, 1, 7),
    ):
        dut.dbg_rdata.value = 0x1000_0000 | (idx << 4)
        await ClockCycles(dut.clk, 2)
        rsp = await spi.transfer(read_csr_payload(idx))
        got = from_le_bytes(rsp[3:7])

        assert int(dut.dbg_tid.value) == expect_tid
        assert int(dut.dbg_ridx.value) == expect_ridx
        assert got == (0x1000_0000 | (idx << 4)), f"idx {idx:#x}: got {got:#010x}"


@cocotb.test()
async def test_unlisted_csr_reads_zero_and_ignores_write(dut):
    spi = await setup(dut)
    unlisted = 0x1A  # inside 0x00-0x1F range but not listed and not a debug reg (0x10-0x1F IS debug though)
    unlisted = 0x20   # clearly unlisted
    await spi.transfer(write_csr_payload(unlisted, 0xFFFFFFFF))
    got = await read_csr(spi, unlisted)
    assert got == 0, f"unlisted CSR {unlisted:#x} should read 0, got {got:#010x}"


@cocotb.test()
async def test_ctrl_readback_bit_positions(dut):
    """CTRL reads back run0 in bit 0 and run1 in bit 1 (HOST.md CSR map);
    mutation campaign survivor host_ctrl_swap: nothing else reads CTRL back."""
    spi = await setup(dut)
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN0)))
    assert (await read_csr(spi, CSR_CTRL)) == 0b01
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN1)))
    assert (await read_csr(spi, CSR_CTRL)) == 0b10
    await spi.transfer(write_csr_payload(CSR_CTRL, (1 << CTRL_RUN0) | (1 << CTRL_RUN1)))
    assert (await read_csr(spi, CSR_CTRL)) == 0b11
    await spi.transfer(write_csr_payload(CSR_CTRL, 0))
    assert (await read_csr(spi, CSR_CTRL)) == 0
