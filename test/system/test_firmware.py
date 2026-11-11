"""Firmware-level system tests: assemble fw/examples/*.s with the real
assembler, load (backdoor into the generic RTL memory; over SPI at gate
level and with MEM=ihp), run, and check against the independent protocol
peer models (VERIFICATION.md layer L3).

Run: make -C test COCOTB_TEST_MODULES=test_firmware
"""
from __future__ import annotations

import os
import pathlib
import random
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                       # noqa: E402
from tools.tempo import la as tla                         # noqa: E402
from tempo_tb import CSR, PinBus, SpiHost                 # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models.uart import UartMonitor, UartDriver  # noqa: E402
from tempo_tb.models.spi import SpiSlaveModel, SpiMasterModel  # noqa: E402
from tempo_tb.models.i2c import I2cSlaveModel             # noqa: E402

CLK_NS = 20
BAUD = 434                       # 115200 at 50 MHz
PIN_TX, PIN_RX = 10, 19
TIMEOUT = dict(timeout_time=60, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def boot(dut):
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:                       # gate level: give every flop a value before reset does
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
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


async def _pop_n(host, n: int, max_polls: int = 400, gap: int = 200):
    """Pop exactly n words from the C2H FIFO (polling)."""
    got: list[int] = []
    for _ in range(max_polls):
        got += await host.pop()
        if len(got) >= n:
            return got[:n]
        await ClockCycles(host.dut.clk, gap)
    raise TimeoutError(f"only {len(got)} of {n} words popped")


@cocotb.test(**TIMEOUT)
async def test_fw_trigger(dut):
    """trigger.s: when the UART bytes AB CD arrive on pin 19, a pulse of exactly WIDTH
    cycles starts OFFSET cycles after the end of the CD frame. Six trials with random
    frame phase and bit jitter, OFFSET/WIDTH changed by the host between trials, and
    the noise thread running for the last three: the pulse position relative to the
    start-bit edge is the same constant every time (no software jitter)."""
    random.seed(7)
    pins, host = await boot(dut)
    PIN_TRIG = 10
    pins.watch(PIN_RX, PIN_TRIG)
    drv = UartDriver(pins, PIN_RX, BAUD)
    await host.load_program(fw("trigger"))
    P = 0x0FE0                                   # parameter block
    await host.write_mem(P, [0xABCD, 0xFFFF, 0, 1, 0])   # pattern, mask, offset, width, count
    await host.set_pc1(0x200)
    await host.run((0,))
    await ClockCycles(dut.clk, 300)
    trials = [(0, 1), (100, 5), (1000, 50), (4321, 3), (7, 1), (0, 2)]
    placement, reported = set(), set()
    for i, (off, width) in enumerate(trials):
        if i == 3:
            await host.run((0, 1))               # thread 1: toggles pin 11, hammers memory
        if i == len(trials) - 1:
            await host.write_mem(P + 16, [len(trials)])   # halt after the last pulse
        await host.write_mem(P + 8, [off, width])
        await ClockCycles(dut.clk, random.randint(0, 9))
        await drv.send([0x11, 0xAB], jitter_cycles=5, gap_cycles=60)
        c0 = pins.cycle
        await drv.send([0xCD, 0x22], jitter_cycles=5, gap_cycles=60)
        await ClockCycles(dut.clk, off + 500)
        in_edge = next(c for c, p, l in pins.events if p == PIN_RX and l == 0 and c > c0)
        out = [(c, l) for c, p, l in pins.events if p == PIN_TRIG and c > c0]
        assert len(out) == 2 and out[0][1] == 1 and out[1][1] == 0, (i, out)
        rise, fall = out[0][0], out[1][0]
        assert fall - rise == width, (i, rise, fall, width)
        placement.add(rise - in_edge - 4340 - off)
        t_rise, stat = await _pop_n(host, 2)
        assert stat & 4 == 0, f"trial {i}: LATE"
        reported.add(rise - t_rise)
    # one constant, and the constant itself. `placement` is in PinBus labels, in which an
    # input edge is labelled one cycle after the cycle it was applied in (PinBus drives the
    # pad after the cycle's sample; the chip sees it at the next edge), so the true pad-to-pad
    # delay, from the cycle the input pad changes to the cycle the output pad changes, is
    # FRAME + OFFSET + 3: 2 for the input synchroniser (the watcher stamps the edge 2 cycles
    # after the pad) and 1 because a timed write shows on the pad from the cycle after its
    # stamp (ISA.md 4.5). A uniformly late timed write would keep the widths and the
    # constancy and only show up here (mutation campaign, tio_reached_late).
    assert placement == {2}, placement
    assert len(reported) == 1, reported             # the reported TIME matches the pad
    dut._log.info(f"trigger: pad-to-pad placement = FRAME + OFFSET + 3 cycles (+ 2 in PinBus labels, as asserted); "
                  f"pad rise - reported TIME = {reported.pop()}")
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0
    noise = [c for c, p, l in pins.events if p == 11]
    assert not noise                                # pin 11 was not watched; sanity
    await host.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_la_uart_pulses(dut):
    """la.s: channel 0 (pin 3) timestamps every edge of a UART stream exactly and the
    host decodes the bytes from the records; channel 1 (pin 0) measures pulses down
    to 12 cycles exactly and flags narrower ones INEXACT without losing their order.
    The host streams both rings over SPI while the capture is running."""
    pins, host = await boot(dut)
    CH0, CH1 = 3, 0
    pins.set_input(CH0, 1)
    pins.set_input(CH1, 1)
    pins.watch(CH0, CH1)
    await host.load_program(fw("la"))
    await host.set_pc1(0x40)
    await host.run((0, 1))
    await ClockCycles(dut.clk, 300)
    ch0 = tla.LaStream(host, tla.CHANNELS[0])
    ch1 = tla.LaStream(host, tla.CHANNELS[1])
    c_start = pins.cycle
    drv = UartDriver(pins, CH0, BAUD)
    widths = [1000, 500, 100, 40, 20, 12, 6, 3, 1]

    async def pulses():
        for w in widths:
            pins.set_input(CH1, 0)
            await ClockCycles(dut.clk, w)
            pins.set_input(CH1, 1)
            await ClockCycles(dut.clk, 300)

    task = cocotb.start_soon(pulses())
    data = [0x55, 0xA3, 0x0F]
    await drv.send(data[:2], gap_cycles=100)
    await ch0.poll()                                 # streaming while the capture runs
    await ch1.poll()
    await drv.send(data[2:], gap_cycles=100)
    await task
    await ClockCycles(dut.clk, 500)
    await ch0.poll()
    await ch1.poll()
    assert await ch0.dropped() == 0 and await ch1.dropped() == 0

    ev0 = [(c, l) for c, p, l in pins.events if p == CH0 and c > c_start]
    assert len(ch0.records) == len(ev0), (len(ch0.records), len(ev0))
    assert [r.rising for r in ch0.records] == [l == 1 for c, l in ev0]
    assert not any(r.inexact for r in ch0.records)
    assert len({r.t - c for r, (c, l) in zip(ch0.records, ev0)}) == 1   # exact, one constant
    dut._log.info(f"la: timestamp - pad edge cycle = {ch0.records[0].t - ev0[0][0]} (constant), "
                  f"{len(ch0.records)} records ch0, {len(ch1.records)} records ch1")
    assert tla.decode_uart(ch0.records, BAUD) == data

    ev1 = [(c, l) for c, p, l in pins.events if p == CH1 and c > c_start]
    assert len(ch1.records) == len(ev1) == 2 * len(widths)
    assert [r.rising for r in ch1.records] == [l == 1 for c, l in ev1]   # order preserved
    measured = tla.pulse_widths(ch1.records, level=0)
    actual = [b - a for (a, _), (b, _) in zip(ev1[0::2], ev1[1::2])]
    for w, (t, wm, inexact), wa in zip(widths, measured, actual):
        if w >= 12:
            assert wm == wa and not inexact, (w, wm, wa, inexact)
        else:
            assert inexact, (w, wm, wa)
    exact = [(r, c) for r, (c, l) in zip(ch1.records, ev1) if not r.inexact]
    assert len({r.t - c for r, c in exact}) == 1
    await host.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_la_spi_decode(dut):
    """la.s as a bus sniffer: channel 0 on SCK (pin 3), channel 1 on CS_n (pin 0); the
    host recovers the bytes an SPI master sent on MOSI (pin 1) from the pin snapshots
    at the sampling edges, and the clock period from the timestamps."""
    pins, host = await boot(dut)
    master = SpiMasterModel(pins, sck=3, mosi=1, miso=2, cs=0, cpol=0, cpha=0, period_cycles=200)
    await host.load_program(fw("la"))
    await host.set_pc1(0x40)
    await host.run((0, 1))
    await ClockCycles(dut.clk, 300)
    ch0 = tla.LaStream(host, tla.CHANNELS[0])
    ch1 = tla.LaStream(host, tla.CHANNELS[1])
    frames = [[0x9F, 0x00, 0xA5, 0x3C], [0x01, 0x02]]
    for f in frames:
        await master.transact(bytes(f))
        await ClockCycles(dut.clk, 400)
        await ch0.poll()
        await ch1.poll()
    assert await ch0.dropped() == 0 and await ch1.dropped() == 0
    assert not any(r.inexact for r in ch0.records + ch1.records)
    assert tla.decode_spi(ch0.records, ch1.records, mosi_pin=1, cpol=0, cpha=0) == frames
    rises = [r.t for r in ch0.records if r.rising]
    assert len(rises) == 8 * sum(len(f) for f in frames)
    diffs = [b - a for a, b in zip(rises, rises[1:])]
    assert diffs.count(200) == len(diffs) - 1, diffs          # every period exactly 200 but the inter-frame gap
    await host.stop()
