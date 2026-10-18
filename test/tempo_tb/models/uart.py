"""UART peer models (independent implementation from the UART standard,
per docs/spec/VERIFICATION.md section 4 -- not derived from TEMPO firmware).

Both classes talk to a single pin through a `pinbus`-shaped object exposing
``resolved(pin) -> int``, ``set_input(pin, value)``, ``cycle`` and
``async wait_cycle()`` -- satisfied by both the real
:class:`tempo_tb.pins.PinBus` and the pure-Python fake used in
``test/tempo_tb/tests``.

Frame: 1 start bit (0), `data_bits` data bits (LSB first), optional parity,
`stop_bits` stop bits (1). Idle line level is 1.

Two opt-in extensions serve the exact-timing proofs of fw/examples/uart_baud.s
(gapless frames at fractional bit periods, sender clock error); with their
defaults every existing caller behaves exactly as before:

* ``UartMonitor(..., resync=True)``: each frame ends at the centre of its last
  bit and the next start is hunted afresh, so a gapless stream is timed from
  every start bit's own falling edge (the default takes the previous frame's
  computed end as the next start, which is off by up to a cycle per frame at a
  fractional period);
* ``UartDriver.send_exact(...)``: every bit boundary is placed at
  ``round(t0 + k * baud_cycles * scale)`` from the start of the call (no
  per-bit rounding drift) so a sender whose clock is off by a given fraction
  can be modelled, with an optional gap after every frame.
"""

from __future__ import annotations

import cocotb

__all__ = ["UartMonitor", "UartDriver", "UartFramingError", "UartTimingError"]


class UartFramingError(Exception):
    pass


class UartTimingError(Exception):
    pass


class UartMonitor:
    """Decodes bytes from `pinbus.resolved(pin)`, sampling at bit centers
    relative to the start bit's falling edge, and separately validates that
    every observed bit-edge lands within `tolerance` of its ideal position
    (docs/spec/VERIFICATION.md: "±3% tolerance")."""

    def __init__(
        self,
        pinbus,
        pin: int,
        baud_cycles: float,
        data_bits: int = 8,
        parity: str | None = None,
        stop_bits: int = 1,
        tolerance: float = 0.03,
        idle_level: int = 1,
        resync: bool = False,
    ):
        if parity not in (None, "even", "odd"):
            raise ValueError("parity must be None, 'even' or 'odd'")
        self.pinbus = pinbus
        self.pin = pin
        self.baud_cycles = baud_cycles
        self.data_bits = data_bits
        self.parity = parity
        self.stop_bits = stop_bits
        self.tolerance = tolerance
        self.idle_level = idle_level
        self.resync = resync

        self.received: list[int] = []   # decoded, well-formed bytes/words, in order
        self.frames: list[dict] = []    # every frame attempted, well-formed or not
        self.errors: list[Exception] = []

        self._task = None

    @property
    def bits_per_frame(self) -> int:
        return 1 + self.data_bits + (1 if self.parity else 0) + self.stop_bits

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def run(self) -> None:
        """The decode loop. Public so it can be driven directly by plain
        asyncio in tests with no live cocotb scheduler."""
        idle = self.idle_level
        synced = False
        while True:
            if synced and not self.resync and self.pinbus.resolved(self.pin) != idle:
                # Back-to-back frames (no inter-byte gap): we stopped
                # watching the previous frame exactly at its end cycle,
                # which is already this frame's start bit -- there is no
                # idle period to wait through.
                pass
            else:
                # wait for idle, then for the start (falling) edge
                while self.pinbus.resolved(self.pin) != idle:
                    await self.pinbus.wait_cycle()
                while self.pinbus.resolved(self.pin) == idle:
                    await self.pinbus.wait_cycle()

            start_cycle = self.pinbus.cycle
            synced = True
            edges = [(start_cycle, 1 - idle)]
            last_level = 1 - idle
            nbits = self.bits_per_frame
            # Stop exactly at the frame's end: bit-center sampling never
            # needs to see past it, and back-to-back frames (no inter-byte
            # gap) mean anything beyond this cycle already belongs to the
            # *next* frame's start bit -- watching further would desync.
            end_cycle = start_cycle + nbits * self.baud_cycles
            if self.resync:
                # stop at the centre of the last bit: the line is then at (or, on a
                # framing error, still hunting for) its idle level and the next
                # start is found by its own falling edge
                end_cycle = start_cycle + (nbits - 0.5) * self.baud_cycles

            while self.pinbus.cycle < end_cycle:
                await self.pinbus.wait_cycle()
                level = self.pinbus.resolved(self.pin)
                if level != last_level:
                    edges.append((self.pinbus.cycle, level))
                    last_level = level

            self._decode_frame(start_cycle, edges, idle)

    def _level_at(self, edges: list[tuple[int, int]], cycle: float, idle: int) -> int:
        level = idle
        for c, lvl in edges:
            if c <= cycle:
                level = lvl
            else:
                break
        return level

    def _decode_frame(self, start_cycle: int, edges: list[tuple[int, int]], idle: int) -> None:
        bit_values = [
            self._level_at(edges, start_cycle + (k + 0.5) * self.baud_cycles, idle)
            for k in range(self.bits_per_frame)
        ]
        start_bit = bit_values[0]
        data_bits = bit_values[1:1 + self.data_bits]
        i = 1 + self.data_bits
        parity_bit = None
        if self.parity is not None:
            parity_bit = bit_values[i]
            i += 1
        stop_vals = bit_values[i:i + self.stop_bits]

        value = 0
        for bit_idx, b in enumerate(data_bits):
            value |= b << bit_idx

        ok = True
        errs = []
        if start_bit != 0:
            errs.append(UartFramingError(
                f"frame@{start_cycle}: start bit sampled {start_bit}, expected 0"))
        if any(b != 1 for b in stop_vals):
            errs.append(UartFramingError(
                f"frame@{start_cycle}: stop bit(s) sampled {stop_vals}, expected all 1"))
        if self.parity is not None:
            ones = bin(value).count("1") + parity_bit
            want_even_parity = 0 if self.parity == "even" else 1
            if (ones % 2) != want_even_parity:
                errs.append(UartFramingError(f"frame@{start_cycle}: parity error"))

        tol = self.tolerance * self.baud_cycles
        for c, _ in edges[1:]:
            offset = c - start_cycle
            n = round(offset / self.baud_cycles)
            err = abs(offset - n * self.baud_cycles)
            if err > tol:
                errs.append(UartTimingError(
                    f"frame@{start_cycle}: edge at cycle {c} is {err:.2f} cycles "
                    f"from the nearest bit boundary (tolerance {tol:.2f})"))

        ok = not errs
        self.errors.extend(errs)
        self.frames.append({
            "value": value, "start_cycle": start_cycle, "ok": ok, "edges": list(edges),
        })
        if ok:
            self.received.append(value)


class UartDriver:
    """Sends bytes on `pin`: start(0), data_bits data bits LSB first,
    optional parity, stop bit(s) high. Idle line level is 1."""

    def __init__(
        self,
        pinbus,
        pin: int,
        baud_cycles: float,
        data_bits: int = 8,
        parity: str | None = None,
        stop_bits: int = 1,
        idle_level: int = 1,
    ):
        if parity not in (None, "even", "odd"):
            raise ValueError("parity must be None, 'even' or 'odd'")
        self.pinbus = pinbus
        self.pin = pin
        self.baud_cycles = baud_cycles
        self.data_bits = data_bits
        self.parity = parity
        self.stop_bits = stop_bits
        self.idle_level = idle_level
        self.pinbus.set_input(self.pin, self.idle_level)

    async def _hold(self, level: int, cycles: float) -> None:
        self.pinbus.set_input(self.pin, level)
        n = int(round(cycles))
        for _ in range(max(n, 1)):
            await self.pinbus.wait_cycle()

    async def send_byte(self, value: int, jitter_cycles: float = 0, gap_cycles: float = 0) -> None:
        """Send one byte. `jitter_cycles` (>=0) adds up to that many cycles
        of uniform random jitter to each bit's hold time (for timing-
        tolerance tests); `gap_cycles` idles the line after the stop bit(s)."""
        import random

        def dt():
            return random.uniform(-jitter_cycles, jitter_cycles) if jitter_cycles else 0.0

        await self._hold(0, self.baud_cycles + dt())  # start bit
        ones = 0
        for i in range(self.data_bits):
            bit = (value >> i) & 1
            ones += bit
            await self._hold(bit, self.baud_cycles + dt())
        if self.parity is not None:
            data_parity = ones % 2  # 1 if the data bits contain an odd number of 1s
            parity_bit = data_parity if self.parity == "even" else 1 - data_parity
            await self._hold(parity_bit, self.baud_cycles + dt())
        for _ in range(self.stop_bits):
            await self._hold(1, self.baud_cycles + dt())
        if gap_cycles:
            await self._hold(self.idle_level, gap_cycles)

    async def send(self, data: bytes | list[int], jitter_cycles: float = 0, gap_cycles: float = 0) -> None:
        for b in data:
            await self.send_byte(b, jitter_cycles=jitter_cycles, gap_cycles=gap_cycles)

    def frame_levels(self, value: int) -> list[int]:
        """The line levels of one frame, bit by bit: start, data (LSB first), parity, stop bit(s)."""
        lv = [1 - self.idle_level]
        ones = 0
        for i in range(self.data_bits):
            bit = (value >> i) & 1
            ones += bit
            lv.append(bit)
        if self.parity is not None:
            data_parity = ones % 2
            lv.append(data_parity if self.parity == "even" else 1 - data_parity)
        lv += [1] * self.stop_bits
        return lv

    async def send_exact(self, data: bytes | list[int], scale: float = 1.0, gap_cycles: float = 0.0,
                         parity_error: bool = False) -> None:
        """Send `data` with every bit boundary at ``round(t0 + k * baud_cycles * scale)`` from the start of the call
        (t0 = the cycle it is called in), so there is no per-bit rounding drift: `scale` = 1.03 models a sender whose
        bit time is 3 % long.  `gap_cycles` (float, >= 0) idles the line after every frame, counted from the end of
        its last stop bit.  `parity_error` inverts the parity bit of every frame.  Returns at the end of the last
        frame (and its gap).

        The call first waits one cycle: on the cocotb PinBus a level set from a ReadOnly phase (where every `wait_cycle()`
        returns) reaches the pad one cycle earlier than one set from any other phase (a ClockCycles wait, say), so a first
        edge set at once would be a cycle late against the grid of all the others -- a start bit one cycle short, which is
        a sender 0.2-0.4 % fast for the first frame, enough to move a floor measured in single clocks."""
        await self.pinbus.wait_cycle()
        t0 = self.pinbus.cycle
        pos = 0.0
        bit = self.baud_cycles * scale
        for value in data:
            lv = self.frame_levels(value)
            if parity_error and self.parity is not None:
                lv[1 + self.data_bits] ^= 1
            for level in lv:
                self.pinbus.set_input(self.pin, level)
                pos += bit
                while self.pinbus.cycle < t0 + round(pos):
                    await self.pinbus.wait_cycle()
            if gap_cycles:
                self.pinbus.set_input(self.pin, self.idle_level)
                pos += gap_cycles
                while self.pinbus.cycle < t0 + round(pos):
                    await self.pinbus.wait_cycle()
        self.pinbus.set_input(self.pin, self.idle_level)
