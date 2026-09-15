"""UartDriver <-> UartMonitor round trip, using FakePinBus (no cocotb)."""

import asyncio
import random

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.uart import UartDriver, UartFramingError, UartMonitor, UartTimingError

PIN = 7
BAUD = 20  # cycles/bit -- small so tests run fast


def _margin_cycles(n_bytes, baud=BAUD, bits_per_frame=10, jitter=0, extra=100):
    """Cycles to keep FakePinBus's clock ticking for: generous on purpose --
    running the clock a bit too long is harmless (nothing is waiting once
    the coroutine under test completes), but running it even one cycle too
    short hangs everything downstream forever waiting for a tick that will
    never come."""
    return n_bytes * bits_per_frame * (baud + jitter) + extra


async def _round_trip(data, baud=BAUD, parity=None, jitter=0):
    pins = FakePinBus()
    monitor = UartMonitor(pins, PIN, baud, parity=parity)
    driver = UartDriver(pins, PIN, baud, parity=parity)
    bits_per_frame = 1 + 8 + (1 if parity else 0) + 1  # start + data + parity? + stop
    mon_task = asyncio.create_task(monitor.run())
    # Let the monitor observe a clean idle period before anything is sent
    # (mirrors a real testbench, where lines idle through reset before the
    # test starts driving) -- otherwise it cannot tell "already idle" from
    # "started mid transmission" and may misdetect the first start bit.
    await pins.run_cycles(baud)
    try:
        await run_with_clock(
            pins,
            driver.send(data, jitter_cycles=jitter),
            _margin_cycles(len(data), baud, bits_per_frame=bits_per_frame, jitter=jitter),
        )
        # let the monitor finish decoding the last frame's stop bit(s)
        await pins.run_cycles(baud * 2)
    finally:
        mon_task.cancel()
    return monitor


def test_uart_basic_round_trip():
    monitor = asyncio.run(_round_trip(bytes([0x55, 0xA3, 0x00, 0xFF])))
    assert monitor.received == [0x55, 0xA3, 0x00, 0xFF]
    assert monitor.errors == []


def test_uart_even_parity_round_trip():
    monitor = asyncio.run(_round_trip(bytes([0x55, 0x01, 0xFE]), parity="even"))
    assert monitor.received == [0x55, 0x01, 0xFE]
    assert monitor.errors == []


def test_uart_odd_parity_round_trip():
    monitor = asyncio.run(_round_trip(bytes([0x00, 0xFF, 0x81]), parity="odd"))
    assert monitor.received == [0x00, 0xFF, 0x81]
    assert monitor.errors == []


def test_uart_timing_violation_detected():
    random.seed(1234)
    # jitter (+-6 cycles) is far beyond the +-3% (~0.6 cycle) tolerance at
    # BAUD=20, and UartDriver's per-bit hold time is cumulative, so later
    # bit boundaries drift well past the ideal grid the monitor checks against.
    monitor = asyncio.run(_round_trip(bytes([0x55]), jitter=6))
    assert any(isinstance(e, UartTimingError) for e in monitor.errors)


def test_uart_bad_stop_bit_is_framing_error():
    async def main():
        pins = FakePinBus()
        monitor = UartMonitor(pins, PIN, BAUD)
        pins.set_input(PIN, 1)
        mon_task = asyncio.create_task(monitor.run())

        async def _hold(level, cycles):
            # NOTE: uses the passive pins.wait_cycle(), never pins.run_cycles()
            # -- this coroutine runs concurrently with run_with_clock()'s own
            # clock_task below, which is the sole active driver of time; two
            # concurrent active drivers would race each other's tick() calls.
            pins.set_input(PIN, level)
            for _ in range(cycles):
                await pins.wait_cycle()

        async def bad_frame():
            await _hold(1, BAUD)
            await _hold(0, BAUD)             # start bit
            for i in range(8):               # data 0xFF, LSB first
                await _hold(1, BAUD)
            await _hold(0, BAUD)              # stop bit driven low: violation
            await _hold(1, BAUD)

        try:
            # bad_frame() itself burns 12*BAUD cycles (leading idle wait +
            # 10 bit-periods + trailing idle release); budget generously.
            await run_with_clock(pins, bad_frame(), 20 * BAUD)
            await pins.run_cycles(BAUD * 2)
        finally:
            mon_task.cancel()
        return monitor

    monitor = asyncio.run(main())
    assert monitor.received == []
    assert any(isinstance(e, UartFramingError) for e in monitor.errors)


def test_uart_driver_defaults_to_idle_high():
    pins = FakePinBus()
    UartDriver(pins, PIN, BAUD)
    assert pins.resolved(PIN) == 1
