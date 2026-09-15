"""FakePinBus: a pure-Python, cocotb-free stand-in for tempo_tb.pins.PinBus,
with a manually driven cycle clock -- used to unit test the protocol peer
models (UartMonitor/UartDriver, SpiSlaveModel/SpiMasterModel,
I2cSlaveModel) under plain pytest, without a real cocotb simulation.

The models only ever talk to a `pinbus`-shaped object through
`resolved(pin)`, `set_input(pin, value)`, `watch(*pins)`, `.cycle` and
`await wait_cycle()` (see tempo_tb/models/uart.py's module docstring for
the full contract) -- never `cocotb.*` or a real `dut` -- so this fake
satisfies every model unmodified. `model.start()` (which calls
`cocotb.start_soon`, unavailable outside a live simulation) is not used
here; instead the test drives `model.run()` directly as a plain asyncio
Task, and drives simulated time itself via `FakePinBus.run_cycles()`.

Pin resolution is a simple open-drain wired-AND across however many
named "drivers" are currently active on a pin (0 wins; else 1 if anyone
is driving; else a pull-up of 1 when idle). A single FakePinBus behaves
like the common case (one driver per pin: e.g. a UartDriver driving its
TX pin while a UartMonitor only ever reads). Two FakePinBus *views* that
share one underlying bus (`FakePinBus(shared=other.bus, who="...")`)
correctly model two independent peers driving the *same* open-drain pin,
as real I2C requires for SDA (and SCL, for clock stretching).
"""

from __future__ import annotations

import asyncio
import contextlib

__all__ = ["FakePinBus", "run_with_clock"]


class _SharedBus:
    def __init__(self) -> None:
        self.cycle = 0
        self._drivers: dict[int, dict[str, int | None]] = {}
        self.events: list[tuple[int, int, int]] = []
        self._watched: set[int] = set()
        self._last: dict[int, int] = {}
        self._changed = asyncio.Event()

    def resolved(self, pin: int) -> int:
        vals = [v for v in self._drivers.get(pin, {}).values() if v is not None]
        if any(v == 0 for v in vals):
            return 0
        return 1  # driven high, or nobody driving (pull-up)

    def set_input(self, pin: int, value: int | None, who: str) -> None:
        self._drivers.setdefault(pin, {})[who] = value

    def watch(self, *pins: int) -> None:
        self._watched.update(pins)

    def _record(self) -> None:
        for pin in self._watched:
            level = self.resolved(pin)
            if self._last.get(pin) != level:
                self._last[pin] = level
                self.events.append((self.cycle, pin, level))

    async def tick(self) -> int:
        """Advance simulated time by one cycle and let every waiter that
        was blocked in wait_cycle() run until it blocks again."""
        self.cycle += 1
        self._record()
        old_event, self._changed = self._changed, asyncio.Event()
        old_event.set()
        await asyncio.sleep(0)
        return self.cycle

    async def run_cycles(self, n: int) -> int:
        for _ in range(n):
            await self.tick()
        return self.cycle

    async def wait_cycle(self) -> int:
        target = self.cycle + 1
        while self.cycle < target:
            await self._changed.wait()
        return self.cycle


class FakePinBus:
    def __init__(self, shared: "_SharedBus | None" = None, who: str = "a"):
        self.bus = shared if shared is not None else _SharedBus()
        self.who = who

    @property
    def cycle(self) -> int:
        return self.bus.cycle

    @property
    def events(self) -> list[tuple[int, int, int]]:
        return self.bus.events

    def set_input(self, pin: int, value: int | None) -> None:
        self.bus.set_input(pin, value, self.who)

    def resolved(self, pin: int) -> int:
        return self.bus.resolved(pin)

    def get_output(self, pin: int) -> tuple[int, int]:
        """No real "chip" exists in the fake; treat the resolved bus level
        as authoritative, always-driven (oe=1)."""
        return self.bus.resolved(pin), 1

    def watch(self, *pins: int) -> None:
        self.bus.watch(*pins)

    async def wait_cycle(self) -> int:
        return await self.bus.wait_cycle()

    async def run_cycles(self, n: int) -> int:
        return await self.bus.run_cycles(n)


async def run_with_clock(pins: "FakePinBus", coro, total_cycles: int):
    """Run `coro` (e.g. a model's finite `transact()`/`send()`/`pop()` call)
    to completion while a background task ticks `pins`' shared clock for up
    to `total_cycles` cycles -- enough for `coro` and any `model.run()`
    background tasks it depends on to make progress. The clock task is
    cancelled once `coro` completes."""
    bus = pins.bus if isinstance(pins, FakePinBus) else pins
    clock_task = asyncio.create_task(bus.run_cycles(total_cycles))
    try:
        return await coro
    finally:
        clock_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await clock_task
