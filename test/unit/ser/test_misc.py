"""cocotb tests for tempo_ser_block: parts (i) diff output, (j) status
bits, (k) SSTOP, (l) ovr_mask contents / unit-1-wins merge -- plus a basic
smoke test exercising the SCFG/SPER/SSTART/SOUT/SSTAT/SSTOP sequence.
"""
import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from ser_util import (
    LC_NRZ,
    ST_HOLD_FULL,
    ST_RUNNING,
    ST_TX_BUSY,
    ST_TX_UNDERRUN,
    make_cfg,
    make_period,
    scfg,
    setup,
    sout,
    sper,
    sstart,
    sstat,
    sstop,
    st_tx_bits_left,
    stbit,
    wait_cycles,
)


@cocotb.test()
async def test_smoke_basic_sequence(dut):
    """SCFG/SPER/SSTART/SOUT/SSTAT/SSTOP on unit 0 complete and report
    sane status; validates the harness end to end before the detailed
    per-lettered-requirement tests below."""
    await setup(dut)

    cfg = make_cfg(out_pin=3, tx_en=1, linecode=LC_NRZ, idle=0)
    rd, flag, flag_we = await scfg(dut, 0, cfg)
    assert flag_we == 0

    per = make_period(10, 0)
    await sper(dut, 0, per)

    t_now = int(dut.time_q.value)
    t0 = (t_now + 20) & 0xFFFFFFFF
    await sstart(dut, 0, t0)

    status = await sstat(dut, 0)
    assert stbit(status, ST_RUNNING) == 1, f"status={status:#010x}"

    await sout(dut, 0, 0x1A5, 9)  # 10-bit word (nbits-1 = 9)

    status = await sstat(dut, 0)
    assert stbit(status, ST_HOLD_FULL) == 1 or stbit(status, ST_TX_BUSY) == 1

    # let the word fully ship (10 bits * 10 cycles + margin)
    await wait_cycles(dut, 200)

    status = await sstat(dut, 0)
    assert stbit(status, ST_TX_BUSY) == 0, f"status={status:#010x}"
    assert stbit(status, ST_HOLD_FULL) == 0, f"status={status:#010x}"

    await sstop(dut, 0)
    status = await sstat(dut, 0)
    assert status == 0, f"status after SSTOP should be all-clear, got {status:#010x}"
