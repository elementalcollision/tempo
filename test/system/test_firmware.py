"""Firmware-level system tests: assemble fw/examples/*.s with the real
assembler, load over SPI, run, and check against the independent protocol
peer models (VERIFICATION.md layer L3).

Run: make -C test COCOTB_TEST_MODULES=test_firmware
"""
from __future__ import annotations

import pathlib
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                       # noqa: E402
from tempo_tb import CSR, PinBus, SpiHost                 # noqa: E402
from tempo_tb.models.uart import UartMonitor, UartDriver  # noqa: E402
from tempo_tb.models.spi import SpiSlaveModel             # noqa: E402
from tempo_tb.models.i2c import I2cSlaveModel             # noqa: E402

CLK_NS = 20
BAUD = 434                       # 115200 at 50 MHz
PIN_TX, PIN_RX = 10, 19
TIMEOUT = dict(timeout_time=60, timeout_unit="ms")


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def boot(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_NS, unit="ns").start())
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut)
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


@cocotb.test(**TIMEOUT)
async def test_fw_blink(dut):
    """blink.s: 10 periods of exactly 1000/1000 cycles on pin 10 (timed writes)."""
    pins, host = await boot(dut)
    pins.watch(PIN_TX)
    await host.load_program(fw("blink"))
    await host.run((0,))
    await host.wait_halted(0, timeout_cycles=40_000)
    assert await host.haltcode(0) == 0
    ev = [(c, l) for c, p, l in pins.events if p == PIN_TX]
    assert len(ev) >= 20, ev
    ev = ev[-20:]                       # the last 20 edges: 10 periods
    gaps = [b[0] - a[0] for a, b in zip(ev, ev[1:])]
    assert all(g == 1000 for g in gaps), gaps
    assert ev[0][1] == 1 and ev[-1][1] == 0


@cocotb.test(**TIMEOUT)
async def test_fw_fifo_echo(dut):
    """fifo_echo.s: words come back +1; 0xFFFFFFFF ends with halt 0."""
    pins, host = await boot(dut)
    await host.load_program(fw("fifo_echo"))
    await host.run((0,))
    await host.push([1, 2, 3])
    got = []
    for _ in range(50):
        got += await host.pop()
        if len(got) >= 3:
            break
        await ClockCycles(dut.clk, 40)
    assert got == [2, 3, 4], got
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_uart_tx_bitbang(dut):
    """uart_tx_bitbang.s: bytes from the H2C FIFO appear on pin 10 at 115200."""
    pins, host = await boot(dut)
    await host.load_program(fw("uart_tx_bitbang"))
    await host.run((0,))
    await ClockCycles(dut.clk, 300)     # program has set the line idle-high by now
    mon = UartMonitor(pins, PIN_TX, BAUD)
    mon.start()
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E]
    await host.push(data[:4])
    await ClockCycles(dut.clk, 4 * 10 * BAUD)
    await host.push(data[4:] + [0x100])
    await host.wait_halted(0, timeout_cycles=8 * 10 * BAUD)
    await ClockCycles(dut.clk, 2 * BAUD)
    assert await host.haltcode(0) == 0
    assert mon.errors == [], mon.errors
    assert mon.received == data, mon.received


@cocotb.test(**TIMEOUT)
async def test_fw_uart_tx_ser(dut):
    """uart_tx_ser.s: same bytes through serializer 0 (fractional period 434.03)."""
    pins, host = await boot(dut)
    await host.load_program(fw("uart_tx_ser"))
    await host.run((0,))
    await ClockCycles(dut.clk, 300)
    mon = UartMonitor(pins, PIN_TX, 50_000_000 / 115200)
    mon.start()
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E, 0x81]
    await host.push(data[:4])
    await ClockCycles(dut.clk, 3 * 10 * BAUD)
    await host.push(data[4:] + [0x100])
    await host.wait_halted(0, timeout_cycles=10 * 10 * BAUD)
    await ClockCycles(dut.clk, 2 * BAUD)
    assert await host.haltcode(0) == 0
    assert mon.errors == [], mon.errors
    assert mon.received == data, mon.received


@cocotb.test(**TIMEOUT)
async def test_fw_uart_rx(dut):
    """uart_rx.s: bytes driven on pin 19 (with jitter) are pushed to the C2H FIFO;
    0x04 (EOT) halts."""
    pins, host = await boot(dut)
    drv = UartDriver(pins, PIN_RX, BAUD)
    await host.load_program(fw("uart_rx"))
    await host.run((0,))
    await ClockCycles(dut.clk, 200)
    data = [0x55, 0xA3, 0x00, 0xFF]
    await drv.send(data, jitter_cycles=6, gap_cycles=200)
    got = []
    for _ in range(50):
        got += await host.pop()
        if len(got) >= len(data):
            break
        await ClockCycles(dut.clk, 100)
    assert got == data, got
    await drv.send([0x04])
    await host.wait_halted(0, timeout_cycles=20 * BAUD)
    got += await host.pop()
    assert got[-1] == 0x04
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_uart_echo(dut):
    """uart_echo.s: two threads; bytes sent on pin 19 come back on pin 10."""
    pins, host = await boot(dut)
    drv = UartDriver(pins, PIN_RX, BAUD)
    await host.load_program(fw("uart_echo"))
    await host.set_pc1(0x200)
    await host.run((0, 1))
    await ClockCycles(dut.clk, 300)
    mon = UartMonitor(pins, PIN_TX, 50_000_000 / 115200)
    mon.start()
    data = [0x48, 0x69, 0x21, 0x0A]
    await drv.send(data, gap_cycles=50)
    await ClockCycles(dut.clk, 6 * 10 * BAUD)
    assert mon.errors == [], mon.errors
    assert mon.received == data, mon.received
    await host.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_spi_master(dut):
    """spi_master.s: descriptor-driven transfers checked by an SPI slave model, modes 0..3."""
    pins, host = await boot(dut)
    await host.load_program(fw("spi_master"))
    await host.run((0,))
    for cpol in (0, 1):
        for cpha in (0, 1):
            slave = SpiSlaveModel(pins, sck=3, mosi=1, miso=2, cs=0, cpol=cpol, cpha=cpha,
                                  msb_first=True, response_bytes=bytes([0xA5, 0x5A, 0x0F, 0xF0]))
            slave.start()
            tx = [0x11, 0x22, 0x33, 0x44]
            desc = len(tx) | (cpol << 8) | (cpha << 9) | (1 << 10) | (100 << 16)  # 500 kHz
            await host.push([desc] + tx)
            got = []
            for _ in range(200):
                got += await host.pop()
                if len(got) >= len(tx):
                    break
                await ClockCycles(dut.clk, 200)
            assert got == [0xA5, 0x5A, 0x0F, 0xF0], (cpol, cpha, got)
            assert slave.received == tx, (cpol, cpha, slave.received)
            assert slave.errors == [], slave.errors
            slave.stop()
            await ClockCycles(dut.clk, 500)
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_i2c_master(dut):
    """i2c_master.s: write then read a register of an I2C slave model at 100 kHz,
    with and without clock stretching; NACK on a wrong address."""
    pins, host = await boot(dut)
    regs = bytearray(range(256))
    slave = I2cSlaveModel(pins, scl_pin=2, sda_pin=3, address=0x50, registers=regs, stretch_cycles=0)
    slave.start()
    await host.load_program(fw("i2c_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 200)

    async def status():
        for _ in range(400):
            w = await host.pop()
            if w:
                return w
            await ClockCycles(dut.clk, 500)
        raise TimeoutError("no status from i2c_master")

    # write: addr 0x50 W, 3 bytes: reg index 0x10, values 0xAA, 0xBB
    await host.push([(0x50 << 1) | (3 << 8), 0x10, 0xAA, 0xBB])
    assert (await status()) == [0]
    assert slave.registers[0x10] == 0xAA and slave.registers[0x11] == 0xBB
    # read 2 bytes from 0x10: write the index, then read (two descriptors)
    await host.push([(0x50 << 1) | (1 << 8), 0x10])
    assert (await status()) == [0]
    await host.push([(0x50 << 1) | 1 | (2 << 8) | (1 << 16)])
    words = []
    for _ in range(400):
        words += await host.pop()
        if len(words) >= 3:
            break
        await ClockCycles(dut.clk, 500)
    assert words == [0xAA, 0xBB, 0], words
    # wrong address -> NACK status 0x100
    await host.push([(0x51 << 1) | (1 << 8), 0x00])
    assert (await status()) == [0x100]
    assert slave.errors == [], slave.errors
    slave.stop()
    # clock stretching slave
    slave2 = I2cSlaveModel(pins, scl_pin=2, sda_pin=3, address=0x50, registers=regs, stretch_cycles=900)
    slave2.start()
    await host.push([(0x50 << 1) | (2 << 8), 0x20, 0xCC])
    assert (await status()) == [0]
    assert slave2.registers[0x20] == 0xCC
    assert slave2.errors == [], slave2.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0
