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


# ---------------------------------------------------------------------------
# The opt-in extensions used by the exact-timing proofs of fw/examples/uart_baud.s: UartDriver.send_exact and
# UartMonitor(resync=True).  With their defaults the classes behave as before (the tests above).
# ---------------------------------------------------------------------------

def _grid_pins(pins, pin, data, baud, scale=1.0, gap=0.0, parity=None, stop_bits=1):
    """Run send_exact on a fresh driver and return the pad edges it produced as (cycle - start, level)."""
    async def main():
        drv = UartDriver(pins, pin, baud, parity=parity, stop_bits=stop_bits)
        pins.watch(pin)
        await pins.run_cycles(3)
        t0 = pins.cycle
        await run_with_clock(pins, drv.send_exact(data, scale=scale, gap_cycles=gap), int((len(data) * 11 + 3) * baud * 1.2) + 50)
        return t0, drv
    return asyncio.run(main())


def test_send_exact_places_every_bit_boundary_on_the_rounded_grid():
    """Every edge is at t0 + round(k * baud): no drift from rounding each bit separately (the call waits one cycle for its
    t0, and the fake bus shows a driven level one tick after the call)."""
    baud = 17.3
    pins = FakePinBus()
    t0, drv = _grid_pins(pins, PIN, [0x55, 0x00, 0xFF], baud)
    levels = []
    for v in (0x55, 0x00, 0xFF):
        levels += drv.frame_levels(v)
    want = [(round(k * baud), lv) for k, (a, lv) in enumerate(zip([1] + levels, levels)) if a != lv]
    got = [(c - t0 - 2, lv) for c, p, lv in pins.events if c > t0]
    assert got == want, (got[:6], want[:6])


def test_send_exact_scale_models_a_slow_and_a_fast_sender():
    baud = 20.0
    for scale in (1.03, 0.97):
        pins = FakePinBus()
        t0, drv = _grid_pins(pins, PIN, [0x00], baud, scale=scale)
        want = [(round(k * baud * scale), lv) for k, (a, lv) in enumerate(zip([1] + drv.frame_levels(0), drv.frame_levels(0)))
                if a != lv]
        got = [(c - t0 - 2, lv) for c, p, lv in pins.events if c > t0]
        assert got == want, (scale, got, want)
        assert want[-1][0] == round(9 * baud * scale)               # the stop bit starts after 9 bit times of the sender


def _expected_edges(drv, data, baud, gap, parity_error=False):
    timeline, base = [], 0.0
    for v in data:
        lv = drv.frame_levels(v)
        if parity_error:
            lv[1 + drv.data_bits] ^= 1
        for k, level in enumerate(lv):
            timeline.append((round(base + k * baud), level))
        base += len(lv) * baud
        if gap:
            timeline.append((round(base), 1))
            base += gap
    edges, last = [], 1
    for t, level in timeline:
        if level != last:
            edges.append((t, level))
            last = level
    return edges


def test_send_exact_gap_and_parity_error():
    baud = 20.0
    for perr in (False, True):
        pins = FakePinBus()

        async def main():
            drv = UartDriver(pins, PIN, baud, parity="even")
            pins.watch(PIN)
            await pins.run_cycles(3)
            t0 = pins.cycle
            await run_with_clock(pins, drv.send_exact([0x01, 0x80], gap_cycles=40.0, parity_error=perr), 600)
            return t0, drv
        t0, drv = asyncio.run(main())
        got = [(c - t0 - 2, lv) for c, p, lv in pins.events if c > t0]
        assert got == _expected_edges(drv, [0x01, 0x80], baud, 40.0, perr), perr


def _resync_round_trip(baud, data, tolerance, **drv_kw):
    async def main():
        pins = FakePinBus()
        mon = UartMonitor(pins, PIN, baud, tolerance=tolerance, resync=True, **{k: v for k, v in drv_kw.items() if k in ("parity", "stop_bits")})
        drv = UartDriver(pins, PIN, baud, **drv_kw)
        task = asyncio.create_task(mon.run())
        await pins.run_cycles(int(baud))
        try:
            await run_with_clock(pins, drv.send_exact(data), int((len(data) * 12 + 4) * baud) + 100)
            await pins.run_cycles(int(baud * 2))
        finally:
            task.cancel()
        return mon
    return asyncio.run(main())


def test_resync_monitor_times_a_gapless_fractional_stream_to_one_cycle():
    """At 17.3 clocks per bit the default monitor takes each frame's start from the previous frame's computed end (up to a
    cycle late per frame); with resync every start bit is found by its own falling edge and a 1-clock tolerance holds."""
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E, 0x81]
    mon = _resync_round_trip(17.3, data, 1.0 / 17.3)
    assert mon.received == data and mon.errors == []
    assert len(mon.frames) == len(data)


def test_resync_monitor_parity_and_two_stop_bits():
    data = [0x55, 0xA3, 0x00, 0xFF]
    mon = _resync_round_trip(19.7, data, 1.0 / 19.7, parity="even", stop_bits=2)
    assert mon.received == data and mon.errors == []


def test_resync_monitor_reports_a_framing_error_and_finds_the_next_frame():
    async def main():
        baud = 20.0
        pins = FakePinBus()
        mon = UartMonitor(pins, PIN, baud, resync=True)
        drv = UartDriver(pins, PIN, baud)
        task = asyncio.create_task(mon.run())
        await pins.run_cycles(20)

        async def seq():
            bad = drv.frame_levels(0x42)
            bad[-1] = 0                                     # stop bit low
            for lv in bad + [1] + drv.frame_levels(0x43):
                pins.set_input(PIN, lv)
                for _ in range(20):
                    await pins.wait_cycle()
        try:
            await run_with_clock(pins, seq(), 25 * 20 + 100)
            await pins.run_cycles(60)
        finally:
            task.cancel()
        return mon
    mon = asyncio.run(main())
    assert mon.received == [0x43]
    assert any(isinstance(e, UartFramingError) for e in mon.errors)
