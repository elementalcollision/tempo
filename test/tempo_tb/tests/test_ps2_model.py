"""Ps2HostModel vs. a small hand-rolled PS/2 device stub (open-drain, both
link directions), using two FakePinBus *views* of one shared bus -- no
cocotb involved. The stub is independent of TEMPO firmware: just enough of
the device role (IBM Figures 8/9) to exercise the host model, plus
deliberate timing knobs for the negative tests.
"""

from __future__ import annotations

import asyncio

from fake_pins import FakePinBus, run_with_clock
import pytest

from tempo_tb.models.ps2 import SAMPLE_WINDOW, Ps2HostModel

CLK, DATA = 0, 1
US = 6                        # cycles per simulated microsecond: fast, still >> one FakePinBus tick
CLOCK_BUDGET = 30_000


def _parity(byte: int) -> int:
    return 1 ^ (bin(byte & 0xFF).count("1") & 1)


class Ps2DeviceStub:
    """Just enough of a PS/2 keyboard device, written independently of
    Ps2HostModel, to exercise it: generates its own clock in both
    directions (IBM: the device always does), device->host frames with
    overridable bit timing (for the negative tests) and host->device frame
    reception with a line-control (ACK) reply."""

    def __init__(self, pins, clk=CLK, data=DATA, us=US, t_low=40, t_high=40, t1=20):
        self.pins = pins
        self.clk, self.data = clk, data
        self.us = us
        self.t_low, self.t_high, self.t1 = t_low, t_high, t1
        self.rx_bytes: list[int] = []
        self.rx_ok: list[bool] = []
        pins.set_input(clk, None)
        pins.set_input(data, None)

    async def _cycles(self, n: float) -> None:
        for _ in range(int(n)):
            await self.pins.wait_cycle()

    async def _wait(self, predicate, limit: int = 20_000) -> None:
        for _ in range(limit):
            await self.pins.wait_cycle()
            if predicate():
                return
        raise TimeoutError("Ps2DeviceStub: timed out waiting for a bus condition")

    async def send_byte(self, byte: int, *, t1=None, t3=None, t4=None, idle_before_us=0) -> None:
        """Device -> host (Figure 8): start, d0..d7 LSB first, odd parity,
        stop. `t1`/`t3`/`t4` override this frame's own DATA-change-to-fall /
        CLK-low / CLK-high timing in microseconds, for negative tests."""
        t1 = self.t1 if t1 is None else t1
        t3 = self.t_low if t3 is None else t3
        t4 = self.t_high if t4 is None else t4
        if idle_before_us:
            await self._cycles(idle_before_us * self.us)
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [_parity(byte), 1]
        for i, bit in enumerate(bits):
            if i > 0:
                await self._cycles((t4 - t1) * self.us)     # T2 portion (rise -> DATA change)
            self.pins.set_input(self.data, 0 if bit == 0 else None)
            await self._cycles(t1 * self.us)                 # T1 portion (DATA change -> fall)
            self.pins.set_input(self.clk, 0)
            await self._cycles(t3 * self.us)                 # T3 (CLK low)
            self.pins.set_input(self.clk, None)
        self.pins.set_input(self.data, None)          # released with the stop bit's own rise; the
                                                        # caller's idle_before_us on the NEXT frame is
                                                        # then exactly the T5 gap, nothing hidden here

    async def serve_host_frame(self, *, t_sample_us: float = 15) -> tuple[bool, int]:
        """Host -> device (Figure 9): wait for inhibit+RTS, clock 10 bits
        in (data, parity, stop), then drive the line-control (ACK) bit.
        Returns (good-frame, byte); `good-frame` is False on a bad parity
        or framing (stop=0) byte, exactly as real hardware still ACKs the
        link (it received 10 clocks) while flagging the content."""
        await self._wait(lambda: self.pins.resolved(self.clk) == 0)     # host inhibits
        await self._wait(lambda: self.pins.resolved(self.clk) == 1)     # host releases: RTS
        bits = []
        for _ in range(10):
            self.pins.set_input(self.clk, 0)
            await self._cycles(self.t_low * self.us)
            self.pins.set_input(self.clk, None)
            await self._cycles(t_sample_us * self.us)
            bits.append(self.pins.resolved(self.data))
            await self._cycles(self.t_high * self.us - t_sample_us * self.us)
        ok = bits[9] == 1 and (sum(bits[:9]) & 1) == 1
        byte = sum(b << i for i, b in enumerate(bits[:8]))
        self.rx_bytes.append(byte)
        self.rx_ok.append(ok)
        self.pins.set_input(self.clk, 0)
        self.pins.set_input(self.data, 0)          # line-control (ACK): unconditional once clocked in
        await self._cycles(self.t_low * self.us)
        self.pins.set_input(self.clk, None)
        await self._cycles(self.t_high * self.us)
        self.pins.set_input(self.data, None)
        return ok, byte


def _make_pair(**stub_kwargs):
    host_view = FakePinBus(who="host")
    dev_view = FakePinBus(shared=host_view.bus, who="device")
    host = Ps2HostModel(host_view, CLK, DATA, cyc_per_us=US)
    stub = Ps2DeviceStub(dev_view, us=US, **stub_kwargs)
    return host, stub, host_view


def test_ps2_device_frame_well_formed():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        try:
            await run_with_clock(pins, stub.send_byte(0x5A, idle_before_us=60), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
        return host

    host = asyncio.run(main())
    assert host.errors == [], host.errors
    assert [b for _, b in host.received] == [0x5A]


def test_ps2_device_frame_t3_violation_flagged():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        try:
            # CLK low held only 10 us: outside the IBM 30-50 us window.
            await run_with_clock(pins, stub.send_byte(0x1C, t3=10, idle_before_us=60), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
        return host

    host = asyncio.run(main())
    assert any("T3" in e for e in host.errors), host.errors


def test_ps2_device_frame_short_idle_flagged():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        try:
            await run_with_clock(pins, stub.send_byte(0x22, idle_before_us=60), CLOCK_BUDGET)
            # Back-to-back with only 10 us of CLK-high idle: T5 needs > 50 us.
            await run_with_clock(pins, stub.send_byte(0x23, idle_before_us=10), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
        return host

    host = asyncio.run(main())
    assert any("T5" in e for e in host.errors), host.errors
    assert [b for _, b in host.received] == [0x22, 0x23]   # both frames still well-formed byte-wise


def test_ps2_host_send_good():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame())
        try:
            ack = await run_with_clock(pins, host.send(0xED), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return host, stub, ack

    host, stub, ack = asyncio.run(main())
    assert ack is True
    assert stub.rx_bytes == [0xED]
    assert stub.rx_ok == [True]
    assert host.errors == [], host.errors


def test_ps2_host_send_bad_parity_still_acked_at_link_level():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame())
        try:
            ack = await run_with_clock(pins, host.send(0xF3, bad_parity=True), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return stub, ack

    stub, ack = asyncio.run(main())
    assert ack is True                 # line-control bit: the device got its 10 clocks
    assert stub.rx_ok == [False]       # content check: bad parity, the device would answer FE


def test_ps2_host_send_framing_error_detected():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame())
        try:
            ack = await run_with_clock(pins, host.send(0x76, framing_error=True), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return stub, ack

    stub, ack = asyncio.run(main())
    assert ack is True
    assert stub.rx_ok == [False]       # stop bit read 0: a framing error


def test_ps2_host_send_self_abort():
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame())
        try:
            ack = await run_with_clock(pins, host.send(0x33, abort_after=5), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return host, ack

    host, ack = asyncio.run(main())
    assert ack is None
    assert host.log[-1][0] == "host_abort"


def test_ps2_inhibit_mid_device_frame_recorded_as_abort_not_error():
    async def scenario(host, stub, pins):
        stub_task = asyncio.create_task(stub.send_byte(0x41, idle_before_us=60))
        try:
            # Past the 60 us idle plus a couple of bit periods, so the start
            # bit has already been seen and `_capture_frame` is mid-frame
            # (wait_cycle-based, not run_cycles: that would double-drive the
            # shared clock alongside run_with_clock's own background task).
            for _ in range(120 * US):
                await pins.wait_cycle()
            await host.inhibit(80)
        finally:
            stub_task.cancel()

    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        try:
            await run_with_clock(pins, scenario(host, stub, pins), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
        return host

    host = asyncio.run(main())
    assert host.received == []
    assert len(host.aborted) >= 1
    assert host.errors == [], host.errors


@pytest.mark.parametrize("t_sample_us,reads_right", [
    (3, False),         # before the 5 us edge: the host still drives the complement
    (4.5, False),
    (5.5, True),
    (15, True),
    (24.5, True),
    (26, False),        # after the 25 us edge: the complement again
    (35, False),
])
def test_ps2_strict_host_shows_a_device_sampling_outside_the_window(t_sample_us, reads_right):
    """`data_window=SAMPLE_WINDOW` drives each data bit only 5-25 us after the CLK rise. A stub that samples at
    `t_sample_us` reads bits 0 to 8 wrong outside that window (the stop bit is held and released at the end of the
    window, so it is not a late-sample check)."""
    async def main():
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame(t_sample_us=t_sample_us))
        try:
            ack = await run_with_clock(pins, host.send(0xA5, data_window=SAMPLE_WINDOW), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return host, stub, ack

    host, stub, ack = asyncio.run(main())
    assert ack is True                                  # the clocks and the line-control bit are unaffected
    if reads_right:
        assert stub.rx_bytes == [0xA5] and stub.rx_ok == [True]
    else:
        assert stub.rx_bytes == [0xA5 ^ 0xFF] and stub.rx_ok == [False]
    assert host.errors == [], host.errors


def test_ps2_default_host_is_read_right_at_any_sample_point():
    """The default host (no `data_window`) holds the bit through the whole CLK-high phase."""
    async def main(t_sample_us):
        host, stub, pins = _make_pair()
        run_task = asyncio.create_task(host.run())
        stub_task = asyncio.create_task(stub.serve_host_frame(t_sample_us=t_sample_us))
        try:
            await run_with_clock(pins, host.send(0xA5), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            run_task.cancel()
            stub_task.cancel()
        return stub

    for t in (3, 15, 26, 35):
        assert asyncio.run(main(t)).rx_bytes == [0xA5], t
