import cocotb
from cocotb.triggers import RisingEdge, ReadOnly
import enc
from tb_util import setup, Asm
from test_isa import RESULT_BASE

@cocotb.test()
async def test_dbg_cost(dut):
    a_ = Asm()
    a_.emit(enc.li(1, 0)); a_.label("loop")
    a_.emit(enc.sw(1, 0, RESULT_BASE * 4)); a_.emit(enc.lw(2, 0, RESULT_BASE * 4)); a_.emit(enc.halt(0))
    await setup(dut, program=a_.resolve())
    dut.run.value = 1
    core = dut.u_core
    for n in range(40):
        await RisingEdge(dut.clk); await ReadOnly()
        dut._log.info(f"n={n} phase={int(core.phase.value)} commit={int(dut.commit_dbg.value)&1} pc0={int(core.pc_r[0].value):#x} irv={int(core.ir_valid_r[0].value)} fp={int(core.fetch_pending_r[0].value)} dp={int(core.data_pending_r[0].value)} wb={int(core.wb_pending_r[0].value)} req={int(dut.mem_req.value) if hasattr(dut,'mem_req') else '-'} grant={int(core.mem_grant.value)} we={int(core.mem_we.value)} addr={int(core.mem_addr.value):#x} halted={int(core.halted.value)&1}")
