"""Debug: decode the RTL SPI master's SCK/MOSI edges directly from PinBus events."""
import pathlib, sys
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.tempo import asm as tasm
from tempo_tb import PinBus, SpiHost

@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_spi_dbg(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.ena.value = 1; dut.rst_n.value = 0
    pins = PinBus(dut); pins.start(); host = SpiHost(dut)
    await ClockCycles(dut.clk, 10); dut.rst_n.value = 1; await ClockCycles(dut.clk, 10)
    pins.watch(0, 1, 3)   # CS, MOSI, SCK
    pins.set_input(2, 1)  # MISO pulled high (no slave)
    await host.load_program(tasm.assemble_file(str(ROOT / "fw/examples/spi_master.s")))
    await host.run((0,))
    tx = [0x11, 0x22, 0x33, 0x44]
    await host.push([len(tx) | (1 << 10) | (100 << 16)] + tx)
    await ClockCycles(dut.clk, 8000)
    got = []
    for _ in range(20):
        got += await host.pop()
        if len(got) >= 4: break
        await ClockCycles(dut.clk, 200)
    ev = sorted([(c, p, l) for c, p, l in pins.events if p in (0, 1, 3)])
    lvl = {0: 1, 1: 0, 3: 0}; bits = []
    for c, p, l in ev:
        if p == 3 and l == 1 and lvl[3] == 0 and lvl[0] == 0:
            bits.append((c, lvl[1]))
        lvl[p] = l
    bytes_ = []
    for i in range(0, len(bits) - 7, 8):
        v = 0
        for _, b in bits[i:i + 8]: v = (v << 1) | b
        bytes_.append(v)
    gaps = [b[0] - a[0] for a, b in zip(bits, bits[1:])]
    dut._log.info(f"rising SCK edges while CS low: {len(bits)}; decoded MOSI bytes: {[hex(x) for x in bytes_]}")
    dut._log.info(f"gaps: {gaps[:40]}")
    dut._log.info(f"MISO words popped: {got}")
    cs_ev = [(c, l) for c, p, l in ev if p == 0]
    dut._log.info(f"CS events: {cs_ev[:6]}")
    mosi_ev = [(c, l) for c, p, l in ev if p == 1][:20]
    dut._log.info(f"MOSI events: {mosi_ev}")
    sck_ev = [(c, l) for c, p, l in ev if p == 3][:12]
    dut._log.info(f"SCK events: {sck_ev}")
