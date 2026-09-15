"""cocotb tests for tempo_ser_block clocked (SPI-like) slave mode: part
(g) all four cpol/cpha combinations, TX and RX simultaneously, driven by
a test-side SPI master.
"""
import cocotb

from ser_util import (
    LC_NRZ,
    bit_order,
    make_cfg,
    rx_arm_only,
    scfg,
    setup,
    sin,
    sout,
    spi_master_exchange,
    sstart,
    sstop,
    wait_cycles,
)

CLK_PIN = 10
IN_PIN = 6
OUT_PIN = 3
NBITS = 8


async def _clocked_probe(dut, cpol, cpha, unit=0):
    cfg = make_cfg(out_pin=OUT_PIN, in_pin=IN_PIN, clk_pin=CLK_PIN,
                    tx_en=1, rx_en=1, clk_src=1, cpol=cpol, cpha=cpha,
                    linecode=LC_NRZ)
    await scfg(dut, unit, cfg)

    # Idle the external clock at cpol before anything starts running, so
    # the slave's edge-detector history (clkpin_prev_q) is already
    # settled to cpol by the time SSTART enables edge processing.
    idle_shadow = (cpol & 1) << CLK_PIN
    dut.pins_q.value = idle_shadow
    await wait_cycles(dut, 3)

    tx_word = 0b10110101
    rx_word = 0b01101001
    tx_bits = bit_order(tx_word, NBITS, msb_first=0)
    rx_bits = bit_order(rx_word, NBITS, msb_first=0)

    await sout(dut, unit, tx_word, NBITS - 1)
    await sstart(dut, unit, 0)          # clk_src=1: just enables edge processing
    await rx_arm_only(dut, unit, NBITS - 1)
    await wait_cycles(dut, 5)            # let cpha=0's immediate bit0 load settle

    got_tx, _shadow = await spi_master_exchange(
        dut, CLK_PIN, IN_PIN, OUT_PIN, cpol, cpha, rx_bits, shadow=idle_shadow
    )

    assert got_tx == tx_bits, f"cpol={cpol} cpha={cpha}: TX got {got_tx} expected {tx_bits}"

    rd = await sin(dut, unit, NBITS - 1)
    assert rd == rx_word, f"cpol={cpol} cpha={cpha}: RX got {rd:#x} expected {rx_word:#x}"

    await sstop(dut, unit)


@cocotb.test()
async def test_g_clocked_cpol0_cpha0(dut):
    await setup(dut)
    await _clocked_probe(dut, cpol=0, cpha=0)


@cocotb.test()
async def test_g_clocked_cpol0_cpha1(dut):
    await setup(dut)
    await _clocked_probe(dut, cpol=0, cpha=1)


@cocotb.test()
async def test_g_clocked_cpol1_cpha0(dut):
    await setup(dut)
    await _clocked_probe(dut, cpol=1, cpha=0)


@cocotb.test()
async def test_g_clocked_cpol1_cpha1(dut):
    await setup(dut)
    await _clocked_probe(dut, cpol=1, cpha=1)
