"""System-level cocotb tests for tt_um_elementalcollision_tempo.

Written against docs/spec/{HOST,ARCH,ISA,VERIFICATION}.md before the RTL
exists (per docs/spec/VERIFICATION.md layer L3). Programs are encoded
locally (enc_min.py) and loaded via the SPI host driver's WRITE_MEM
command -- never through hierarchical access into the DUT.

Run with `make -C test` (RTL) or `make -C test GATES=yes` (gate level);
see test/README.md for environment variables (MEM=ihp, UPDATE_EXPECT, ...).
"""

from __future__ import annotations

import random

import cocotb
import enc_min as enc
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

from tempo_tb import CSR, PinBus, SpiHost, ascii_wave
from tempo_tb.models.i2c import I2cSlaveModel
from tempo_tb.models.uart import UartMonitor
from tempo_tb.spi_host import CTRL_RST0

CLK_PERIOD_NS = 20  # info.yaml clock_hz: 50_000_000
TEST_TIMEOUT = dict(timeout_time=20, timeout_unit="ms")


async def boot(dut) -> tuple[PinBus, SpiHost]:
    """Start the clock, hold reset (HOST.md 3.1: rst_n low >= 2 clocks),
    and bring up PinBus before any other driver touches ui_in/uio_in."""
    cocotb.start_soon(Clock(dut.clk, CLK_PERIOD_NS, unit="ns").start())
    dut.ena.value = 1
    dut.rst_n.value = 0

    pins = PinBus(dut)  # zeros ui_in/uio_in; construct before SpiHost
    pins.start()
    host = SpiHost(dut)

    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


async def _stop_and_reset_thread(host: SpiHost, thread: int) -> None:
    """Clear CTRL.run[thread] then pulse treset[thread] (HOST.md CSR map):
    required before PC0/PC1 or memory can be safely reloaded for a new
    mini-program, since HALT alone does not clear the host's run bit."""
    await host.write_csr(CSR.CTRL, 0)
    rst_bit = CTRL_RST0 if thread == 0 else (CTRL_RST0 << 1)
    await host.write_csr(CSR.CTRL, rst_bit)


# ---------------------------------------------------------------------------
@cocotb.test(**TEST_TIMEOUT)
async def test_id_and_csrs(dut):
    """Reset, ID == "TEMP", VERSION, SCRATCH round trip, TIME increments,
    STATUS reset value (HOST.md sections 2-3)."""
    pins, host = await boot(dut)

    assert (await host.id()) == b"TEMP"

    version = await host.read_csr(CSR.VERSION)
    assert version == 0x00000001, f"VERSION={version:#010x}, expected tempo_defs.vh TEMPO_VERSION"

    for scratch in (0x00000000, 0xDEADBEEF, 0x12345678, 0xFFFFFFFF):
        await host.write_csr(CSR.SCRATCH, scratch)
        assert (await host.read_csr(CSR.SCRATCH)) == scratch

    t0 = await host.read_csr(CSR.TIME)
    await ClockCycles(dut.clk, 50)
    t1 = await host.read_csr(CSR.TIME)
    assert t1 > t0, f"TIME did not increase: {t0} -> {t1}"

    # Nothing has run or been pushed/popped yet: every status bit (halted*,
    # run*, fifo levels, h2c_ovf, illegal, late*, irq, host flags, signals)
    # is defined to be 0 at this point.
    status = await host.status()
    assert status == 0, f"STATUS={status:#010x}, expected 0 before anything has run"


# ---------------------------------------------------------------------------
@cocotb.test(**TEST_TIMEOUT)
async def test_mem_roundtrip(dut):
    """WRITE_MEM 256 random words, READ_MEM them back (HOST.md section 1)."""
    _pins, host = await boot(dut)

    rng = random.Random(0xC0FFEE)
    words = [rng.getrandbits(32) for _ in range(256)]

    await host.write_mem(0, words)
    readback = await host.read_mem(0, len(words))
    assert readback == words


# ---------------------------------------------------------------------------
@cocotb.test(**TEST_TIMEOUT)
async def test_run_halt(dut):
    """`ADDI r1, r0, 5; HALT 5` on thread 0: haltcode == 5, T0_R1 == 5."""
    _pins, host = await boot(dut)

    prog = enc.words(enc.addi(1, 0, 5), enc.halt(5))
    await host.load_program(prog, base=0)
    await host.run(threads=(0,))
    await host.wait_halted(0, timeout_cycles=5_000)

    assert (await host.haltcode(0)) == 5
    t0_r1 = await host.read_csr(CSR.T0_R0 + 1)  # 0x11: thread 0's r1
    assert t0_r1 == 5


# ---------------------------------------------------------------------------
@cocotb.test(**TEST_TIMEOUT)
async def test_fifo_echo(dut):
    """Thread 0 loops: POP r1; ADDI r1,r1,1; PUSH r1; B loop (ISA.md 4.9).
    Host pushes 4 words and reads back each one incremented by 1."""
    _pins, host = await boot(dut)

    # loop: pop r1 / addi r1,r1,1 / push r1 / b loop  -- a fixed 4-instruction
    # body, so the branch back to its own start is always PC+1-4 = -4 words,
    # independent of where the loop is actually loaded.
    prog = enc.words(enc.pop(1), enc.addi(1, 1, 1), enc.push(1), enc.b(-4))
    await host.load_program(prog, base=0)
    await host.run(threads=(0,))  # thread immediately blocks on POP (H2C empty)

    sent = [10, 20, 30, 40]
    await host.push(sent)

    received: list[int] = []
    for _ in range(200):
        if len(received) >= len(sent):
            break
        received.extend(await host.pop())
        if len(received) < len(sent):
            await ClockCycles(dut.clk, 50)

    assert received == [w + 1 for w in sent]


# ---------------------------------------------------------------------------
UART_BAUD_115200 = round(50_000_000 / 115200)  # 434 cycles/bit
UART_TX_PIN = 10  # pin-space 10 = uo_out[2] = POUT bit 10 = mask 0x0400
UART_TX_MASK = 1 << UART_TX_PIN


def _uart_tx_program(byte0: int, byte1: int, period: int = UART_BAUD_115200) -> list[int]:
    """The OUTT bit-bang loop from ISA.md section 5, run twice (unrolled),
    once per byte. r2 holds the (shared) bit period; r1/r3/r4/r5 are
    reused/re-initialized per byte exactly as in the worked example."""
    prog = enc.words(enc.setp(UART_TX_MASK), enc.li(2, period))  # idle high, then period
    for byte in (byte0, byte1):
        prog += enc.words(
            enc.li(1, byte),
            enc.ori(4, 1, 0x100),          # frame = {stop=1, data, start=0}
            enc.slli(4, 4, 1 + UART_TX_PIN),  # frame aligned to the pin position (OUTT masks value bits in place)
            enc.rdtime(3),
            enc.addi(3, 3, 600),           # idle high > 1 bit time before the start bit
            enc.li(5, 10),                 # 10 bits
            enc.outt(4, 3, UART_TX_MASK),  # loop: pin <- bit 0 of r4 at TIME==r3
            enc.srli(4, 4, 1),
            enc.add(3, 3, 2),              # next edge time
            enc.djnz(5, -4),               # 4-instruction loop body
            enc.waitt(3, 0),               # wait for the stop bit to complete
        )
    prog.append(enc.halt(0))
    return prog


@cocotb.test(**TEST_TIMEOUT)
async def test_uart_tx_bitbang(dut):
    """UART TX (8N1, 115200 baud) on pin 10 via the OUTT timed-output loop;
    decoded by UartMonitor with exact edge-timing checks (ISA.md section 5,
    VERIFICATION.md section 4)."""
    pins, host = await boot(dut)

    monitor = UartMonitor(pins, UART_TX_PIN, UART_BAUD_115200)
    monitor.start()
    pins.watch(UART_TX_PIN)

    prog = _uart_tx_program(0x55, 0xA3)
    await host.load_program(prog, base=0)
    await host.run(threads=(0,))
    await host.wait_halted(0, timeout_cycles=2 * 10 * UART_BAUD_115200 + 20_000)
    assert (await host.haltcode(0)) == 0

    # let the monitor finish decoding the trailing stop bit
    await ClockCycles(dut.clk, UART_BAUD_115200 * 2)

    assert monitor.errors == []
    assert monitor.received == [0x55, 0xA3]

    text = ascii_wave.render(
        pins.events, pins=[UART_TX_PIN], names={UART_TX_PIN: "TX10"},
        cycles_per_char=UART_BAUD_115200 // 8 or 1,
    )
    ascii_wave.expect("uart_tx_0x55_0xa3", text)


# ---------------------------------------------------------------------------
@cocotb.test(**TEST_TIMEOUT)
async def test_pins_oe(dut):
    """PINCFG DIR/OD and SETP/CLRP observed through PinBus, both in
    push-pull (OD=0) and open-drain (OD=1) modes (ISA.md section 1.4)."""
    pins, host = await boot(dut)

    # Phase 1: push-pull (DIR=0xFF, OD=0x00): every uio pin actively driven.
    prog1 = enc.words(
        enc.li(1, 0x00FF),  # {OD=0x00, DIR=0xFF}
        enc.pincfg(1),
        enc.setp(0x00FF),   # uio[7:0] <- 1
        enc.clrp(0x000F),   # uio[3:0] <- 0
        enc.halt(0),
    )
    await host.load_program(prog1, base=0)
    await host.run(threads=(0,))
    await host.wait_halted(0, timeout_cycles=2_000)

    for pin in range(0, 4):
        assert pins.get_output(pin) == (0, 1), f"uio[{pin}] expected driven low"
        assert pins.resolved(pin) == 0
    for pin in range(4, 8):
        assert pins.get_output(pin) == (1, 1), f"uio[{pin}] expected driven high"
        assert pins.resolved(pin) == 1

    # Phase 2: open-drain (DIR=don't-care, OD=0xFF): POUT=1 -> released
    # (pulled up externally to 1), POUT=0 -> driven low.
    await _stop_and_reset_thread(host, 0)
    prog2 = enc.words(
        enc.li(1, 0xFF00),  # {OD=0xFF, DIR=0x00}
        enc.pincfg(1),
        enc.setp(0x00FF),
        enc.clrp(0x000F),
        enc.halt(0),
    )
    await host.load_program(prog2, base=0)
    await host.run(threads=(0,))
    await host.wait_halted(0, timeout_cycles=2_000)

    for pin in range(0, 4):
        value, oe = pins.get_output(pin)
        assert oe == 1 and value == 0, f"uio[{pin}] expected driven low under OD"
        assert pins.resolved(pin) == 0
    for pin in range(4, 8):
        _value, oe = pins.get_output(pin)
        assert oe == 0, f"uio[{pin}] expected released (open-drain high) under OD"
        assert pins.resolved(pin) == 1, "released uio pin must read 1 via the pull-up"


# ---------------------------------------------------------------------------
@cocotb.test(skip=True)
async def test_i2c_master_smoke(dut):
    """Placeholder: TEMPO acting as I2C master (bit-banged via PINCFG
    open-drain + OUTP/INP, since I2C's ack/clock-stretch semantics don't
    map onto the generic serializer) against tempo_tb.models.i2c.I2cSlaveModel.

    Skipped until an I2C-master firmware example exists under fw/examples/
    (docs/spec/VERIFICATION.md L3 test list); the model side is already
    validated independently in test/tempo_tb/tests/test_i2c_model.py.
    """
    pins, host = await boot(dut)
    slave = I2cSlaveModel(pins, scl_pin=0, sda_pin=1, address=0x50, registers=bytearray(16))
    slave.start()
    # TODO: await host.load_program(<i2c master firmware>, base=0); run;
    # wait_halted; assert slave.log matches the expected transaction shape.
    assert False, "pending: no I2C-master firmware example yet"
