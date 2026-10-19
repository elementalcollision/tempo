"""PinBus: TT boundary-port abstraction over TEMPO's 24-bit pin space.

Normative source: docs/spec/ISA.md section 1.4 ("Pin space") and
docs/spec/ARCH.md section 11 ("Top-level pin assignment").

Pin-space index -> TT port bit:

    0..7    uio[7:0]        bidirectional user pins (per-pin OE from uio_oe)
    8       uo_out[0]       host MISO   (host-owned; observe only)
    9       uo_out[1]       host IRQ    (host-owned; observe only)
    10..15  uo_out[7:2]     user outputs
    16      ui_in[0]        host SCK    (host-owned; observe only)
    17      ui_in[1]        host CS_n   (host-owned; observe only)
    18      ui_in[2]        host MOSI   (host-owned; observe only)
    19..23  ui_in[7:3]      user inputs (external driver via set_input)

uio[7:0] is the only genuinely bidirectional group: the chip drives it
through (uio_out, uio_oe) and an external "test" driver (this class, on
behalf of whatever protocol model / test code called set_input()) may
also drive it. Each cycle the two are resolved the way real silicon
would: the chip wins outright when its OE is asserted; a contending
external drive that disagrees with an asserted chip output is an error
(two totem-pole drivers fighting); otherwise the external drive wins;
absent both, a weak pull-up gives 1 (open-drain idle level).

ui_in[7:3] is a pure input to the chip: "driving" it just means the
testbench decides what value the pad sees, so there's never contention
there -- but the byte is shared with the host SPI driver (which owns
ui_in[2:0]); tb.v exposes ui_in[7:3] as the separate register ``ui_user``.
"""

from __future__ import annotations

import os

import cocotb
from cocotb.handle import LogicObject
from cocotb.triggers import NextTimeStep, ReadOnly, RisingEdge, Timer

__all__ = ["PinBus", "PinContention", "UIO_RANGE", "UO_RANGE", "UI_RANGE"]

# Pins are sampled this long after each rising clock edge: in RTL the flop
# outputs are already settled at the edge's read-only phase, but the
# gate-level models (test/models/gl/) give every flop a 50 ps clock-to-Q, so
# sampling exactly at the edge would see every chip output one cycle late.
# The wait is only taken against the gate-level netlist (test/Makefile sets
# TEMPO_GL_NETLIST for GATES=yes): in RTL it is one more simulator callback
# and task resume per sampler per cycle for nothing. Dropping it moves some
# input writes later within the same clock cycle (SpiHost's CS_n assert, from
# edge + 1 ns to the falling edge) but not what the chip samples at any
# rising edge, nor anything it outputs (test/tb.v `make REC=yes`, compared
# with scripts/sim_equiv/compare.py sampled).
SETTLE_NS = 1
# TEMPO_TB_NO_SHORTCUTS (make SHORTCUTS=no) restores the harness as it was
# before these two shortcuts (the wait in RTL too, and every uio_in write),
# for re-recording that comparison.
NO_SHORTCUTS = bool(os.environ.get("TEMPO_TB_NO_SHORTCUTS"))
SETTLE = bool(os.environ.get("TEMPO_GL_NETLIST")) or NO_SHORTCUTS

UIO_RANGE = range(0, 8)     # uio[7:0]
UO_HOST = (8, 9)            # uo_out[0], uo_out[1]  (MISO, IRQ)
UO_RANGE = range(10, 16)    # uo_out[7:2]
UI_HOST = (16, 17, 18)      # ui_in[0], ui_in[1], ui_in[2] (SCK, CS_n, MOSI)
UI_RANGE = range(19, 24)    # ui_in[7:3]


class PinContention(Exception):
    """Raised when the chip and an external driver disagree on a uio pin."""


def _bit(signal, i: int) -> int:
    """Bit i of a vector as 0/1, reading only that bit (an X or Z on another
    bit, as in gate-level simulation before reset, must not read as 0 here)."""
    return 1 if str(signal.value)[-1 - i] == "1" else 0


def _safe_int(signal, default: int = 0) -> int:
    """int(signal.value), tolerating unresolved ('x'/'z') bits at t=0."""
    try:
        return int(signal.value)
    except ValueError:
        return default


class PinBus:
    """Resolves TEMPO's bidirectional pin space against the DUT each cycle.

    Usage::

        pins = PinBus(dut)
        pins.start()                 # begin the per-cycle resolve coroutine
        ...
        pins.set_input(3, 0)         # drive uio[3]/pin3 low externally
        pins.set_input(21, 1)        # drive ui_in[5]/pin21 high
        level = pins.resolved(3)     # bus level an external observer sees

    Construct the PinBus before any other driver (e.g. SpiHost) touches
    ``ui_in``/``uio_in``: the constructor establishes a defined (0) baseline
    on both buses that other drivers read-modify-write against.
    """

    def __init__(self, dut) -> None:
        self.dut = dut
        self.cycle: int = 0

        # External ("test-side") drive state for uio[7:0]: None = released.
        self._uio_drive: list[int | None] = [None] * 8
        # External drive state for ui_in[7:3] (index 0 -> pin19 ... 4 -> pin23).
        self._ui_drive: list[int | None] = [None] * 5

        # Watched-pin transition log: list of (cycle, pin_index, level).
        self.events: list[tuple[int, int, int]] = []
        self._watched: set[int] = set()
        self._last_level: dict[int, int] = {}

        self._task = None

        # Defined baseline. tb.v splits ui_in into host_sck/host_cs_n/host_mosi
        # (owned by SpiHost) and ui_user[4:0] (owned here), so no driver ever
        # read-modify-writes a signal another driver also writes.
        self.dut.ui_user.value = 0
        self.dut.host_sck.value = 0
        self.dut.host_cs_n.value = 1
        self.dut.host_mosi.value = 0
        self.dut.uio_in.value = 0
        self._uio_in_last = 0

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(self):
        """Begin the per-cycle resolve/record coroutine. Call once, early
        (before releasing reset), from a running cocotb test."""
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def run(self) -> None:
        """The per-cycle resolve/record loop. Public (rather than a "private"
        `_run`) so it can also be driven directly by plain asyncio in tests
        that have no live cocotb scheduler (see test/tempo_tb/tests)."""
        while True:
            await RisingEdge(self.dut.clk)
            self.cycle += 1
            if SETTLE:
                await Timer(SETTLE_NS, unit="ns")   # past the gate-level flop delays
            await ReadOnly()
            resolved_uio = self._resolve_uio()
            self._record_watched()
            # NextTimeStep, not ReadWrite: cocotb 2.0's ReadWrite trigger
            # explicitly refuses to be awaited while the current reaction
            # is itself still a ReadOnly callback (see
            # cocotb._gpi_triggers.ReadWrite._prime). NextTimeStep has no
            # such restriction and is exactly "the next phase where writes
            # are legal again", which is what we actually want here.
            await NextTimeStep()
            self._apply_uio_in(resolved_uio)

    # ------------------------------------------------------------------
    # driving
    # ------------------------------------------------------------------
    def set_input(self, pin_index: int, value: int | None) -> None:
        """Drive (or release, with ``value=None``) an externally-controlled
        pin. Valid for uio pins (0..7, contends with the chip's own drive)
        and user input pins (19..23, ui_in[7:3], no contention possible).
        Takes effect from the next resolved cycle onward."""
        if pin_index in UIO_RANGE:
            if value is not None and value not in (0, 1):
                raise ValueError(f"uio value must be 0, 1 or None, got {value!r}")
            self._uio_drive[pin_index] = value
            return
        if pin_index in UI_RANGE:
            if value not in (0, 1):
                raise ValueError(
                    f"ui_in[{pin_index}] has no pull-up model; value must "
                    f"be 0 or 1 (got {value!r})"
                )
            idx = pin_index - UI_RANGE.start
            self._ui_drive[idx] = value
            # Applied by run() in the writable phase of the next timestep (callers
            # such as protocol drivers often call this from a ReadOnly phase).
            self._ui_dirty = True
            return
        raise ValueError(
            f"set_input: pin {pin_index} is not externally drivable "
            f"(valid ranges: 0..7 uio, 19..23 ui_in[7:3])"
        )

    # ------------------------------------------------------------------
    # observing
    # ------------------------------------------------------------------
    def get_output(self, pin_index: int) -> tuple[int, int]:
        """(value, oe) as *driven by the chip*, ignoring any external
        driver or pull-up. oe is always 1 for dedicated outputs."""
        if pin_index in UIO_RANGE:
            return _bit(self.dut.uio_out, pin_index), _bit(self.dut.uio_oe, pin_index)
        if pin_index in UO_HOST or pin_index in UO_RANGE:
            bit = 0 if pin_index == 8 else 1 if pin_index == 9 else (pin_index - 10 + 2)
            return _bit(self.dut.uo_out, bit), 1
        raise ValueError(f"get_output: pin {pin_index} is not a chip output")

    def resolved(self, pin_index: int) -> int:
        """The bus level as an external observer (a peripheral wired to
        this pin) would see it right now."""
        if pin_index in UIO_RANGE:
            oe = _bit(self.dut.uio_oe, pin_index)
            if oe:
                return _bit(self.dut.uio_out, pin_index)
            ext = self._uio_drive[pin_index]
            return ext if ext is not None else 1  # weak pull-up
        if pin_index in UO_HOST or pin_index in UO_RANGE:
            val, _ = self.get_output(pin_index)
            return val
        if pin_index in UI_HOST or pin_index in UI_RANGE:
            return _bit(self.dut.ui_in, pin_index - 16)
        raise ValueError(f"resolved: pin {pin_index} is out of range 0..23")

    def watch(self, *pin_indices: int) -> None:
        """Start recording (cycle, pin, level) transitions for these pins."""
        for p in pin_indices:
            self._watched.add(p)

    def unwatch(self, *pin_indices: int) -> None:
        for p in pin_indices:
            self._watched.discard(p)
            self._last_level.pop(p, None)

    def clear_events(self) -> None:
        self.events.clear()

    async def wait_cycle(self) -> int:
        """Await the point in the *next* clock cycle where resolved()/
        get_output() reflect fully settled values. Safe to await from any
        number of concurrent coroutines (protocol models included); each
        just performs its own RisingEdge+ReadOnly wait, which is always
        consistent because ReadOnly guarantees full settlement regardless
        of callback ordering."""
        await RisingEdge(self.dut.clk)
        if SETTLE:
            await Timer(SETTLE_NS, unit="ns")
        await ReadOnly()
        return self.cycle

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _resolve_uio(self) -> int:
        oe_word = _safe_int(self.dut.uio_oe)
        out_word = _safe_int(self.dut.uio_out)
        result = 0
        for pin in UIO_RANGE:
            oe = (oe_word >> pin) & 1
            chip_val = (out_word >> pin) & 1
            ext = self._uio_drive[pin]
            if oe:
                if ext is not None and ext != chip_val:
                    raise PinContention(
                        f"uio[{pin}] (pin {pin}): chip drives {chip_val} "
                        f"(oe=1) while external driver drives {ext}, "
                        f"cycle {self.cycle}"
                    )
                level = chip_val
            elif ext is not None:
                level = ext
            else:
                level = 1  # pull-up
            result |= level << pin
        return result

    def _apply_uio_in(self, resolved_uio: int) -> None:
        # PinBus is uio_in's only writer, so an unchanged value needs no
        # write: re-writing it is a no-op in the simulator but still costs a
        # ReadWrite callback and two task resumes.
        if NO_SHORTCUTS or resolved_uio != self._uio_in_last:
            self.dut.uio_in.value = resolved_uio
            self._uio_in_last = resolved_uio
        if getattr(self, "_ui_dirty", False):
            word = 0
            for i, v in enumerate(self._ui_drive):
                if v:
                    word |= 1 << i
            self.dut.ui_user.value = word
            self._ui_dirty = False

    def _record_watched(self) -> None:
        if not self._watched:
            return
        for pin in self._watched:
            level = self.resolved(pin)
            if self._last_level.get(pin) != level:
                self._last_level[pin] = level
                self.events.append((self.cycle, pin, level))
