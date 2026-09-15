"""UartDriver <-> UartMonitor round trip, using FakePinBus (no cocotb)."""

import asyncio
import random

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.uart import UartDriver, UartFramingError, UartMonitor, UartTimingError

PIN = 7
BAUD = 20  # cycles/bit -- small so tests run fast


def _margin_cycles(n_bytes, baud=BAUD, bits_per_frame=10, extra=40):
    return n_bytes * bits_per_frame * baud + extra


async def _round_trip(data, baud=BAUD, parity=None, jitter=0):
    pins = FakePinBus()
    monitor = UartMonitor(pins, PIN, baud, parity=parity)
    driver = UartDriver(pins, PIN, baud, parity=parity)
    mon_task = asyncio.create_task(monitor.run())
    try:
        await run_with_clock(
            pins,
            driver.send(data, jitter_cycles=jitter),
            _margin_cycles(len(data), baud),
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

        async def bad_frame():
            await pins.run_cycles(BAUD)
            pins.set_input(PIN, 0)          # start bit
            await pins.run_cycles(BAUD)
            for i in range(8):              # data 0xFF, LSB first
                pins.set_input(PIN, 1)
                await pins.run_cycles(BAUD)
            pins.set_input(PIN, 0)          # stop bit driven low: violation
            await pins.run_cycles(BAUD)
            pins.set_input(PIN, 1)
            await pins.run_cycles(BAUD)

        try:
            await run_with_clock(pins, bad_frame(), _margin_cycles(1))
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
