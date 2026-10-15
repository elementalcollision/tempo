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

__all__ = ["SpiSlaveModel", "SpiMasterModel", "SpiProtocolError", "SpiMasterPeer", "SpiFrame"]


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


# ---------------------------------------------------------------------------
# SpiMasterPeer: a cycle-quantised master with the timing of real master hardware
# ---------------------------------------------------------------------------

from dataclasses import dataclass, field  # noqa: E402  (kept here so SpiMasterModel above stays byte-for-byte)


@dataclass
class SpiFrame:
    """What one `SpiMasterPeer.frame()` did and saw (cycle numbers are pinbus cycles)."""
    tx: bytes
    rx: bytes                      # complete bytes sampled from MISO
    partial_bits: int              # bits of an unfinished byte (abort_after_bits)
    rx_bits: list[int]             # every sampled MISO bit, in order
    t_cs_fall: int                 # pinbus cycles (the step in which the pad change was applied)
    t_first_edge: int
    t_last_edge: int
    t_cs_rise: int
    sample_cycles: list[int] = field(default_factory=list)          # step of each MISO sample point
    sck_sets: list[tuple[int, int]] = field(default_factory=list)   # (step, level) of every SCK set_input
    miso_hist: list[int] = field(default_factory=list)              # resolved(miso) at every step of the frame


class SpiMasterPeer:
    """A cycle-quantised SPI master that behaves like real master hardware and so can find a target's real
    speed ceiling and framing weaknesses, which SpiMasterModel cannot:

      * MISO is sampled ON the sampling edge (default), not half a period after it.  `miso_sample` is the
        sample point in cycles after the edge ("edge" == 0, "mid" == period/2 reproduces SpiMasterModel);
        `miso_setup` / `miso_hold` are the cycles MISO must already be stable before / stay stable after the
        sample point -- a window that is not stable is recorded in `.violations` (the bit read is still the
        value at the sample point), so a margin is a measured number of cycles (20 ns each at 50 MHz).
      * MOSI is changed on the drive edge (cpol/cpha rule) by default; `mosi_delay` cycles after it (the
        master's clock-to-out: CPHA 1 -> after the bit's leading edge, CPHA 0 -> after the previous bit's
        trailing edge, and after the CS fall for a frame's first bit), or `mosi_lead` cycles before the
        sampling edge.  The two are mutually exclusive.  A target that ignores CPHA samples the wrong MOSI
        bit only when mosi_delay >= 1 (a bit that changes together with the leading edge is read correctly
        by accident).
      * CS timing is explicit: `cs_setup` (CS fall -> first SCK edge, tCSS), `cs_hold` (last SCK edge -> CS
        rise), `cs_high` (CS high time after a frame, tCSH), `byte_gap` (idle SCK cycles between bytes).
      * Frames of any length, bit order, modes 0-3, a frame cut short after N bits (`abort_after_bits`: the
        clock returns to idle, then CS rises), and SCK activity with CS high (`junk_clocks`).

    Cycle bookkeeping: in the coroutine "step n" (the n-th wait_cycle()), `resolved(miso)` is MISO's pad
    level in cycle n, and `set_input(sck, v)` puts SCK on the pad in cycle n + `drive_delay` (0 on
    tempo_tb.pins.PinBus and on the ISS adapters: the chip's MISO follows a set_input(SCK) by 3 steps on
    both, measured).  A flop sampling at the SCK edge that reaches the pad in cycle e captures MISO(e-1).
    With a target whose MISO changes at cycle m, the data has been stable for e - m cycles at that edge,
    which is the number `miso_setup` is compared with.

    Usage:
        m = SpiMasterPeer(bus, sck=3, mosi=1, miso=2, cs=0, cpol=0, cpha=0, period_cycles=10, miso_setup=1)
        fr = await m.frame(b"\\x9f\\x00\\x00")           # -> SpiFrame
        assert fr.rx == ... and not m.violations
    Construct it BEFORE the target starts (it drives SCK to cpol, CS high, MOSI low immediately; an undriven
    pad reads as a weak pull-up 1 on PinBus, which a running slave would see as an SCK edge).
    """

    def __init__(self, pinbus, sck: int, mosi: int, miso: int, cs: int, *,
                 cpol: int = 0, cpha: int = 0, msb_first: bool = True,
                 period_cycles: int = 10, lead_cycles: int | None = None,
                 miso_sample: int | str = "edge", miso_setup: int = 0, miso_hold: int = 0,
                 mosi_lead: int | None = None, mosi_delay: int = 0, drive_delay: int = 0,
                 cs_setup: int = 8, cs_hold: int = 8, cs_high: int = 16, byte_gap: int = 0):
        if period_cycles < 2 or period_cycles % 2:
            raise ValueError("period_cycles must be a positive even number")
        if mosi_lead is not None and mosi_delay:
            raise ValueError("mosi_lead and mosi_delay are mutually exclusive")
        if mosi_delay < 0:
            raise ValueError("mosi_delay must be >= 0")
        self.pinbus = pinbus
        self.sck, self.mosi, self.miso, self.cs = sck, mosi, miso, cs
        self.cpol, self.cpha, self.msb_first = cpol, cpha, msb_first
        self.period = period_cycles
        self.lead = period_cycles // 2 if lead_cycles is None else lead_cycles    # cycles SCK spends away from idle
        if not 1 <= self.lead < self.period:
            raise ValueError("lead_cycles must be in 1..period-1")
        self.trail = self.period - self.lead                                      # cycles at idle
        self.set_miso_sample(miso_sample)
        self.miso_setup, self.miso_hold = miso_setup, miso_hold
        self.mosi_lead = mosi_lead
        self.mosi_delay = mosi_delay
        self.drive_delay = drive_delay
        self.cs_setup, self.cs_hold, self.cs_high, self.byte_gap = cs_setup, cs_hold, cs_high, byte_gap
        self.violations: list[tuple[int, str, int]] = []   # (cycle, kind, bit index within the call)
        self.frames: list[SpiFrame] = []
        self.received: list[int] = []
        self._hist: list[int] = []
        pinbus.set_input(sck, cpol)
        pinbus.set_input(cs, 1)
        pinbus.set_input(mosi, 0)

    def set_miso_sample(self, miso_sample: int | str) -> None:
        if miso_sample == "edge":
            self.sample_delay = 0
        elif miso_sample == "mid":
            self.sample_delay = self.period // 2
        elif isinstance(miso_sample, int) and miso_sample >= 0:
            self.sample_delay = miso_sample
        else:
            raise ValueError("miso_sample: 'edge', 'mid' or a non-negative cycle count")

    # ------------------------------------------------------------------ plan
    def _plan(self, nbits: int, mosi_bits: list[int], *, cs_setup: int, byte_gap: int):
        """Per-step actions for nbits clocks.  Returns (events, t_first, t_last, sample_steps)."""
        events: dict[int, list] = {}

        def at(t, *act):
            events.setdefault(t, []).append(act)

        idle, active = self.cpol, 1 - self.cpol
        at(0, "cs", 0)
        t_first = max(cs_setup, 1)
        leads, trails = [], []
        for j in range(nbits):
            t_lead = t_first + j * self.period + (j // 8) * byte_gap
            leads.append(t_lead)
            trails.append(t_lead + self.lead)
            at(leads[j], "sck", active)
            at(trails[j], "sck", idle)
        sample_steps = trails[:] if self.cpha else leads[:]        # sampling edge of each bit
        last = trails[-1] if nbits else t_first
        # MOSI: bit j must be valid at its sampling edge; default = changed on the drive edge
        for j in range(nbits):
            if self.mosi_lead is not None:
                t = max(sample_steps[j] - self.mosi_lead, 0)
            else:
                if self.cpha == 1:
                    t = leads[j]                                   # leading edge of this very bit
                else:
                    t = 0 if j == 0 else trails[j - 1]             # trailing edge of the previous bit
                t += self.mosi_delay
                if t >= sample_steps[j]:
                    raise ValueError(f"mosi_delay {self.mosi_delay} puts bit {j} at/after its sampling edge")
            at(t, "mosi", mosi_bits[j])
        return events, t_first, last, sample_steps

    # ------------------------------------------------------------------ api
    async def frame(self, tx: bytes, *, abort_after_bits: int | None = None,
                    cs_setup: int | None = None, cs_hold: int | None = None,
                    cs_high: int | None = None, byte_gap: int | None = None,
                    keep_cs_low: bool = False) -> SpiFrame:
        """CS low, clock `tx` (or only `abort_after_bits` bits of it), CS high.  Returns the sampled MISO."""
        cs_setup = self.cs_setup if cs_setup is None else cs_setup
        cs_hold = self.cs_hold if cs_hold is None else cs_hold
        cs_high = self.cs_high if cs_high is None else cs_high
        byte_gap = self.byte_gap if byte_gap is None else byte_gap
        nbits = 8 * len(tx) if abort_after_bits is None else abort_after_bits
        if nbits > 8 * len(tx):
            raise ValueError("abort_after_bits exceeds the frame")
        mosi_bits = [b for byte in tx for b in _bits_of(byte, self.msb_first)][:nbits]
        events, t_first, t_last, sample_steps = self._plan(nbits, mosi_bits, cs_setup=cs_setup, byte_gap=byte_gap)
        t_rise = t_last + max(cs_hold, 0)
        if not keep_cs_low:
            events.setdefault(t_rise, []).append(("cs", 1))
        end = t_rise + (0 if keep_cs_low else cs_high)
        # MISO sample points
        samples: dict[int, list[int]] = {}
        qs = []
        for j, s in enumerate(sample_steps):
            q = s + self.drive_delay - 1 + self.sample_delay        # hist index of the sampled cycle
            qs.append(q)
            samples.setdefault(max(q, s), []).append(j)
        hold_at: dict[int, list[int]] = {}
        if self.miso_hold:
            for j, q_ in enumerate(qs):
                hold_at.setdefault(max(q_ + self.miso_hold, sample_steps[j]), []).append(j)
        end = max(end, max(samples, default=0), max(hold_at, default=0))
        bits = [0] * nbits
        sample_at = [0] * nbits
        sck_sets: list[tuple[int, int]] = []
        self._hist = []
        t0_bus = None
        for step in range(end + 1):
            cyc = self.pinbus.cycle
            if t0_bus is None:
                t0_bus = cyc
            self._hist.append(self.pinbus.resolved(self.miso))              # MISO(step)
            for act in events.get(step, ()):
                if act[0] == "sck":
                    self.pinbus.set_input(self.sck, act[1])
                    sck_sets.append((t0_bus + step, act[1]))
                elif act[0] == "mosi":
                    self.pinbus.set_input(self.mosi, act[1])
                elif act[0] == "cs":
                    self.pinbus.set_input(self.cs, act[1])
            for j in samples.get(step, ()):
                q = qs[j]
                v = self._hist[q]
                if self.miso_setup and any(h != v for h in self._hist[max(q - self.miso_setup + 1, 0):q + 1]):
                    self.violations.append((t0_bus + q, "miso_setup", j))
                bits[j] = v
                sample_at[j] = t0_bus + q
            # hold window is checked once the cycles after the sample point exist
            for j in hold_at.get(step, ()):
                q = qs[j]
                if any(h != bits[j] for h in self._hist[q + 1:q + self.miso_hold + 1]):
                    self.violations.append((t0_bus + q, "miso_hold", j))
            await self.pinbus.wait_cycle()
        rx = bytes(_byte_of(bits[i:i + 8], self.msb_first) for i in range(0, nbits - nbits % 8, 8))
        fr = SpiFrame(bytes(tx), rx, nbits % 8, bits, t0_bus, t0_bus + t_first, t0_bus + t_last,
                      t0_bus + t_rise, sample_at, sck_sets, list(self._hist))
        self.frames.append(fr)
        self.received.extend(rx)
        return fr

    async def transact(self, tx: bytes) -> bytes:
        """SpiMasterModel-compatible convenience: the sampled MISO bytes of one frame."""
        return (await self.frame(tx)).rx

    async def junk_clocks(self, pulses: int, *, gap: int | None = None) -> None:
        """`pulses` full SCK cycles with CS high (e.g. SD-card style wake-up clocks)."""
        gap = self.trail if gap is None else gap
        for _ in range(pulses):
            self.pinbus.set_input(self.sck, 1 - self.cpol)
            for _ in range(self.lead):
                await self.pinbus.wait_cycle()
            self.pinbus.set_input(self.sck, self.cpol)
            for _ in range(gap):
                await self.pinbus.wait_cycle()

    async def idle(self, cycles: int) -> None:
        for _ in range(cycles):
            await self.pinbus.wait_cycle()
