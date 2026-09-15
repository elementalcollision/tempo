import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from tio_util import OP_OUTT, issue, setup, tick


@cocotb.test()
async def debug_late_flag(dut):
    sim = await setup(dut)
    for _ in range(5):
        await tick(sim)
    await ReadOnly()
    tid = 0
    now = int(dut.time_q.value)
    target = now
    dut._log.info(f"now={now} target={target}")

    # manual single attempt, dumping signals mid-cycle
    while (sim.n % 2) != tid:
        await tick(sim)
    dut.u_req.value = 1
    dut.u_first.value = 1
    dut.u_op.value = OP_OUTT
    dut.u_tid.value = tid
    dut.u_a.value = 0x00AA
    dut.u_b.value = target
    dut.u_imm.value = 0x00FF
    await ReadOnly()
    t_now = int(dut.time_q.value)
    done = int(dut.u_done.value)
    dut._log.info(f"push cycle: time_q={t_now} u_done={done}")
    try:
        push_accept = int(dut.thr[0].toq_push_accept.value)
        late_set = int(dut.thr[0].toq_late_set.value)
        push_time = int(dut.thr[0].toq_push_time.value)
        full = int(dut.thr[0].toq_full.value)
        dut._log.info(
            f"toq_push_accept={push_accept} toq_late_set={late_set} "
            f"toq_push_time={push_time} toq_full={full}"
        )
    except Exception as e:
        dut._log.info(f"hier access failed: {e!r}")

    await tick(sim)
    dut.u_req.value = 0
    await ReadOnly()
    late_q = int(dut.late_q.value)
    dut._log.info(f"after commit: time_q={int(dut.time_q.value)} late_q={late_q:#x}")

    for _ in range(5):
        await RisingEdge(dut.clk)
        await ReadOnly()
        dut._log.info(f"t={int(dut.time_q.value)} late_q={int(dut.late_q.value):#x} pout={int(dut.pout_q.value):#x}")
