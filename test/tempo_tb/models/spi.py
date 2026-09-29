"""SPI peer models supporting all four (cpol, cpha) modes, independent of
TEMPO firmware (docs/spec/VERIFICATION.md section 4).

Both classes talk through a `pinbus`-shaped object: `resolved(pin)`,
`set_input(pin, value)`, `cycle`, `async wait_cycle()` -- see
tempo_tb/models/uart.py for the full interface contract and why models
never touch a `dut` directly.

Mode convention (matches docs/spec/HOST.md and ISA.md 4.7 SCFG bits 20:19):
  cpha=0: sample on the leading edge, drive/shift on the trailing edge.
  cpha=1: drive/shift on the leading edge, sample on the trailing edge.
  "leading" = the transition away from the idle level (cpol); the idle
  level is high if cpol=1, low if cpol=0.
"""

from __future__ import annotations

import cocotb

__all__ = ["SpiSlaveModel", "SpiMasterModel", "SpiProtocolError"]


class SpiProtocolError(Exception):
    pass


def _bits_of(byte: int, msb_first: bool) -> list[int]:
    order = range(7, -1, -1) if msb_first else range(8)
    return [(byte >> i) & 1 for i in order]


def _byte_of(bits: list[int], msb_first: bool) -> int:
    value = 0
    if msb_first:
        for b in bits:
            value = (value << 1) | b
    else:
        for i, b in enumerate(bits):
            value |= b << i
    return value


class SpiSlaveModel:
    """Responds to a SPI master like a peripheral: drives `miso` per
    cpha, records received bytes, and flags protocol-sanity violations
    (CS deasserted mid-byte)."""

    def __init__(
        self,
        pinbus,
        sck: int,
        mosi: int,
        miso: int,
        cs: int,
        cpol: int = 0,
        cpha: int = 0,
        msb_first: bool = True,
        response_bytes: bytes = b"",
    ):
        self.pinbus = pinbus
        self.sck, self.mosi, self.miso, self.cs = sck, mosi, miso, cs
        self.cpol, self.cpha, self.msb_first = cpol, cpha, msb_first
        self.tx_queue = bytearray(response_bytes)
        self.received: list[int] = []
        self.errors: list[Exception] = []

        self._bitcnt = 0
        self._shift_in: list[int] = []
        self._out_bits: list[int] = []
        self._out_idx = 8  # force a fresh load on first drive

        self.pinbus.watch(sck, cs)
        self._task = None

    def queue_response(self, data: bytes) -> None:
        self.tx_queue.extend(data)

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _pop_tx(self) -> int:
        return self.tx_queue.pop(0) if self.tx_queue else 0x00

    def _load_out_byte(self) -> None:
        self._out_bits = _bits_of(self._pop_tx(), self.msb_first)
        self._out_idx = 0

    def _drive_next_bit(self) -> None:
        if self._out_idx >= 8:
            self._load_out_byte()
        bit = self._out_bits[self._out_idx]
        self._out_idx += 1
        self.pinbus.set_input(self.miso, bit)

    async def run(self) -> None:
        """The respond loop. Public so it can be driven directly by plain
        asyncio in tests with no live cocotb scheduler."""
        idle = self.cpol
        last_sck = idle
        last_cs = 1
        while True:
            await self.pinbus.wait_cycle()
            cs_now = self.pinbus.resolved(self.cs)
            sck_now = self.pinbus.resolved(self.sck)

            if cs_now == 1:
                if last_cs == 0 and self._bitcnt != 0:
                    self.errors.append(SpiProtocolError(
                        f"cycle {self.pinbus.cycle}: CS deasserted after only "
                        f"{self._bitcnt} bit(s) of a byte"))
                self.pinbus.set_input(self.miso, None)
                self._bitcnt = 0
                self._shift_in = []
                self._out_idx = 8
                last_sck, last_cs = idle, cs_now
                continue

            if last_cs == 1:  # CS just asserted this cycle
                self._bitcnt = 0
                self._shift_in = []
                self._out_idx = 8
                if self.cpha == 0:
                    self._drive_next_bit()

            if sck_now != last_sck:
                is_leading = sck_now != idle
                is_sample = is_leading == (self.cpha == 0)
                if is_sample:
                    bit = self.pinbus.resolved(self.mosi)
                    self._shift_in.append(bit)
                    self._bitcnt += 1
                    if self._bitcnt == 8:
                        self.received.append(_byte_of(self._shift_in, self.msb_first))
                        self._bitcnt = 0
                        self._shift_in = []
                else:
                    self._drive_next_bit()

            last_sck, last_cs = sck_now, cs_now


class SpiMasterModel:
    """Generates SPI transactions to a peripheral (chip or SpiSlaveModel)
    acting as slave, at a given clock period, and records the bytes shifted
    back on `miso`."""

    def __init__(
        self,
        pinbus,
        sck: int,
        mosi: int,
        miso: int,
        cs: int,
        cpol: int = 0,
        cpha: int = 0,
        msb_first: bool = True,
        period_cycles: int = 8,
    ):
        if period_cycles < 2 or period_cycles % 2:
            raise ValueError("period_cycles must be a positive even number")
        self.pinbus = pinbus
        self.sck, self.mosi, self.miso, self.cs = sck, mosi, miso, cs
        self.cpol, self.cpha, self.msb_first = cpol, cpha, msb_first
        self.half = period_cycles // 2
        self.received: list[int] = []

        self.pinbus.set_input(sck, cpol)
        self.pinbus.set_input(cs, 1)
        self.pinbus.set_input(mosi, 0)

    async def _settle(self) -> None:
        for _ in range(self.half):
            await self.pinbus.wait_cycle()

    async def transact(self, tx_bytes: bytes) -> bytes:
        self.pinbus.set_input(self.cs, 0)
        await self._settle()
        rx = bytearray()
        for b in tx_bytes:
            rx.append(await self._xfer_byte(b))
        await self._settle()
        self.pinbus.set_input(self.cs, 1)
        await self._settle()
        self.received.extend(rx)
        return bytes(rx)

    async def _xfer_byte(self, tx_byte: int) -> int:
        out_bits = _bits_of(tx_byte, self.msb_first)
        in_bits = [0] * 8
        idle = self.cpol
        active = 1 - self.cpol

        async def edge(to_level: int, is_leading: bool) -> bool:
            self.pinbus.set_input(self.sck, to_level)
            await self._settle()
            return is_leading == (self.cpha == 0)  # True => this was a sample edge

        # cpha=0: data must already be valid going into the very first
        # (leading/sample) edge, since there is no earlier drive edge to
        # set it up. cpha=1 drives for the first time on the first leading
        # edge itself (handled inside the loop below), matching HOST.md /
        # ISA.md 4.7 ("with cpha=0 the first bit is driven as soon as the
        # word is loaded").
        if self.cpha == 0:
            self.pinbus.set_input(self.mosi, out_bits[0])

        for i in range(8):
            # Driving and sampling are never bundled into the same
            # synchronous burst as each other's edge: each is separated by
            # a full _settle() from the *other* side's reaction to that
            # edge, exactly as cpol/cpha naturally guarantees on a real
            # bus. Doing otherwise (e.g. driving bit i+1 in the same burst
            # as sampling bit i) races the slave's own read of the still-
            # settling old value.
            if await edge(active, True):  # leading edge
                in_bits[i] = self.pinbus.resolved(self.miso)
            else:
                self.pinbus.set_input(self.mosi, out_bits[i])
            if await edge(idle, False):  # trailing edge
                in_bits[i] = self.pinbus.resolved(self.miso)
            elif i + 1 < 8:
                self.pinbus.set_input(self.mosi, out_bits[i + 1])

        return _byte_of(in_bits, self.msb_first)
