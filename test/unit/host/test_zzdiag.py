import cocotb
from cocotb.triggers import RisingEdge

from host_common import setup, HCMD_ID


@cocotb.test()
async def diag_id(dut):
    spi = await setup(dut, sck_period_cycles=6)

    async def mon():
        for i in range(400):
            await RisingEdge(dut.clk)
            print(f"cyc={i:3d} sck={int(dut.sck.value)} cs={int(dut.cs_n.value)} "
                  f"mosi={int(dut.mosi.value)} miso={int(dut.miso.value)} "
                  f"st={int(dut.dut.st.value)} bitcnt={int(dut.dut.bit_cnt.value)} "
                  f"txshift={int(dut.dut.tx_shift.value):#04x} misoreg={int(dut.dut.miso_o.value)}")

    montask = cocotb.start_soon(mon())
    rsp = await spi.transfer([HCMD_ID, 0, 0, 0, 0])
    await montask
    print("RESPONSE:", rsp.hex())
