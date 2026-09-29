"""eth10.py -- independent 10BASE-T (IEEE 802.3-2008 clause 14) peer model
(docs/spec/VERIFICATION.md section 4: independent from TEMPO's firmware and
RTL, built from the standard). Two roles:

  Eth10Monitor           a signal-level receiver: watches a TD+/TD- pin pair,
                         tells Normal Link Pulses (14.2.1.1) apart from a
                         frame by their shape, measures NLP width/interval,
                         and decodes a Manchester frame (preamble/SFD, the
                         payload bytes, the FCS) with a tolerant, self-
                         clocking bit sampler -- then checks the FCS
                         (CRC-32) and the IPv4/UDP header checksums.
  NlpDriver              drives Normal Link Pulses onto one pin (RXP is
                         single-ended at TEMPO's pins -- an external
                         comparator's output, ISA.md 1.4/PROGRAMMING.md), for
                         exercising a receiver's link-integrity logic.
  LinkIntegrityReference a free-standing implementation of the simplified
                         IEEE 802.3 Figure 14-6 link-integrity state machine
                         (14.2.1.7): given the same pulse/frame arrival
                         times a receiver saw, it independently computes
                         when the link should be considered up or down, to
                         cross-check firmware's own conclusion.
  build_reference_frame  builds the on-the-wire bytes of the fixed test
                         frame fw/examples/eth10_tx.s sends (preamble..FCS),
                         computing the checksums and the FCS from scratch
                         (zlib.crc32 for the CRC-32, per ISA.md 4.8's own
                         note that BREV(CRCRD)^0xFFFFFFFF is exactly that).
  drive_manchester_frame the independent transmitter side: drives a frame's
                         bytes onto one pin as Manchester bits, for
                         exercising a receiver (eth10_rx.s's thread 1,
                         PRD S2's Manchester frame receive) from a source
                         that shares no code with this chip's own SER0.

Both classes talk to a `pinbus`-shaped object exposing ``resolved(pin) ->
int``, ``set_input(pin, value)``, ``cycle`` and ``async wait_cycle()`` (see
tempo_tb/models/uart.py), so they run unmodified against the real
:class:`tempo_tb.pins.PinBus` and the pure-Python ``FakePinBus`` used in
test/tempo_tb/tests.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

import cocotb

__all__ = [
    "Eth10Monitor",
    "Eth10FramingError",
    "Eth10FcsError",
    "NlpDriver",
    "LinkIntegrityReference",
    "build_reference_frame",
    "checksum16",
    "drive_manchester_frame",
    "EVT_FRAME_OK",
    "EVT_FRAME_BAD",
]

# C2H event codes from eth10_rx.s's thread 1 (Manchester frame receive) --
# see that file's own header for the full protocol.
EVT_FRAME_OK = 0x52000001
EVT_FRAME_BAD = 0x52000000

DEFAULT_PAYLOAD = b"Hello from TEMPO!\n"
DST_MAC = bytes([0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
SRC_MAC = bytes([0x02, 0x54, 0x45, 0x4D, 0x50, 0x4F])
SRC_IP = bytes([169, 254, 0, 42])
DST_IP = bytes([255, 255, 255, 255])
UDP_SRC_PORT = 4660
UDP_DST_PORT = 3341


class Eth10FramingError(Exception):
    pass


class Eth10FcsError(Exception):
    pass


def checksum16(data: bytes) -> int:
    """RFC 1071 one's-complement checksum: the ones'-complement of the
    end-around-carry sum of `data` as big-endian 16-bit words (a trailing
    odd byte is padded with a zero low byte). Computed over a header/segment
    *with its own checksum field included* (whatever value that field
    holds), this is 0 exactly when the checksum is valid."""
    if len(data) % 2:
        data = data + b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def build_reference_frame(payload: bytes = DEFAULT_PAYLOAD) -> bytes:
    """The 72-byte on-the-wire frame fw/examples/eth10_tx.s's default
    template sends: preamble+SFD, Ethernet II/IPv4/UDP with correct
    checksums, FCS. `payload` must be 18 bytes (the template's fixed size).
    Independent of the firmware: computed here from scratch."""
    if len(payload) != 18:
        raise ValueError(f"payload must be 18 bytes, got {len(payload)}")
    udp_len = 8 + len(payload)
    ip_total_len = 20 + udp_len
    ip_hdr = (
        bytes([0x45, 0x00])
        + struct.pack(">H", ip_total_len)
        + struct.pack(">H", 0)
        + bytes([0x40, 0x00])
        + bytes([64, 17])
        + bytes([0, 0])
        + SRC_IP
        + DST_IP
    )
    ip_cksum = checksum16(ip_hdr)  # header currently has a zero checksum field
    ip_hdr = ip_hdr[:10] + struct.pack(">H", ip_cksum) + ip_hdr[12:]

    udp_hdr = (
        struct.pack(">H", UDP_SRC_PORT) + struct.pack(">H", UDP_DST_PORT)
        + struct.pack(">H", udp_len) + bytes([0, 0])
    )
    pseudo = SRC_IP + DST_IP + bytes([0, 17]) + struct.pack(">H", udp_len)
    udp_cksum = checksum16(pseudo + udp_hdr + payload)
    if udp_cksum == 0:
        udp_cksum = 0xFFFF  # RFC 768: an all-zero checksum is sent as all-ones
    udp_hdr = udp_hdr[:6] + struct.pack(">H", udp_cksum)

    body = DST_MAC + SRC_MAC + bytes([0x08, 0x00]) + ip_hdr + udp_hdr + payload
    assert len(body) == 60, len(body)
    fcs = zlib.crc32(body) & 0xFFFFFFFF
    preamble = bytes([0x55] * 7 + [0xD5])
    frame = preamble + body + struct.pack("<I", fcs)
    assert len(frame) == 72, len(frame)
    return frame


async def drive_manchester_frame(
    pinbus, pin: int, data: bytes, bit_cycles: float = 5.0, idle_level: int = 0
) -> None:
    """Drives `data` (on-the-wire bytes, e.g. from `build_reference_frame`)
    onto a single pin as Manchester-encoded bits, LSB-first per byte
    (802.3's convention, ISA.md 4.7's own description of linecode 2: the
    first half of a bit shows its complement, the second half -- the
    mid-bit transition -- shows the bit itself). This is the "genuinely
    independent transmitter" half of this peer model, for exercising a
    *receiver* (eth10_rx.s's thread 1, `S_MANCH | S_RXEN` on SER1): unlike
    looping this chip's own TD+ back to an RX pin, driving from here proves
    the receiver against a source built from scratch against the standard,
    sharing no code with this chip's own serializer -- the same
    independence principle as every other peer model in this codebase
    (VERIFICATION.md section 4). One pin only (not a TD+/TD- differential
    pair): SER1's `in_pin` is a single sample point (ISA.md 4.7), matching
    how eth10_rx.s's own link-integrity RXP is already a single-ended
    stand-in for a differential input (ISA.md 1.4).

    `idle_level` must be the complement of the frame's first bit (always 1,
    the preamble's leading `1` of 0x55) so the very first mid-transition is
    this waveform's first edge -- true by construction here since the idle
    level defaults to 0. Awaits until the line has settled back to
    `idle_level` after the frame's last bit."""
    for _ in range(int(bit_cycles)):
        pinbus.set_input(pin, idle_level)
        await pinbus.wait_cycle()
    for byte in data:
        for k in range(8):
            bit = (byte >> k) & 1
            pinbus.set_input(pin, 1 - bit)
            for _ in range(int(bit_cycles) // 2):
                await pinbus.wait_cycle()
            pinbus.set_input(pin, bit)
            for _ in range(int(bit_cycles) - int(bit_cycles) // 2):
                await pinbus.wait_cycle()
    pinbus.set_input(pin, idle_level)


# ---------------------------------------------------------------------------
# Signal-level monitor
# ---------------------------------------------------------------------------

def _decode_manchester(edges: list[tuple[float, int]], bit_cycles: float, tol: float) -> list[int]:
    """Self-clocking Manchester decode (IEEE 802.3: the level immediately
    after a bit's mid-bit transition *is* the bit). `edges` is the full
    (cycle, level) transition log of one active period, in order; the first
    entry is bit 0's mid-transition (idle sits at the pre-frame level right
    up to it -- ISA.md/ARCH.md "idle before the first bit"). Consecutive
    mid-transitions are exactly `bit_cycles` apart regardless of any
    intervening boundary transition (Manchester's defining property), so
    re-deriving the expected time from the *first* transition and stepping
    by `bit_cycles` needs no re-synchronisation and stays exact for a clean
    signal while still tolerating +-`tol` cycles of jitter per edge.
    Decoding stops (returns however many bits were found) at the first
    expected mid-point with no transition within `tol` -- i.e. at TP_IDL."""
    if not edges:
        return []
    bits: list[int] = []
    t_mid = float(edges[0][0])
    i, n = 0, len(edges)
    while True:
        while i < n and edges[i][0] < t_mid - tol:
            i += 1
        if i >= n or edges[i][0] > t_mid + tol:
            return bits
        bits.append(edges[i][1])
        i += 1
        t_mid += bit_cycles


def _bits_to_bytes(bits: list[int]) -> bytes:
    """LSB-first per byte (802.3's own convention -- and this repo's SCFG
    default, msb_first=0), truncating any trailing partial byte."""
    out = bytearray()
    for i in range(0, len(bits) - 7, 8):
        v = 0
        for k in range(8):
            v |= bits[i + k] << k
        out.append(v)
    return bytes(out)


@dataclass
class Eth10Monitor:
    """Watches a TD+/TD- pin pair (a single-ended digital abstraction of the
    differential pair: `diff = resolved(td_plus) - resolved(td_minus)` is
    +1/0/-1) and independently classifies and decodes what it sees.

    `bit_cycles` is the receiver's own nominal bit period (5.0 cycles = 10
    Mbit/s at 50 MHz here), exactly as a real 10BASE-T receiver's local
    clock is nominal, not slaved to the transmitter's; `tol_cycles` bounds
    how far a real transition may land from the expected grid and still be
    accepted (the decoder is self-clocking -- see `_decode_manchester` --
    so this does not need to cover a whole frame's worth of accumulated
    drift, only one bit's jitter).
    """

    pinbus: object
    td_plus: int
    td_minus: int
    bit_cycles: float = 5.0
    tol_cycles: float = 1.5
    nlp_max_edges: int = 2
    nlp_max_active_cycles: float = None  # default: 3*bit_cycles, see __post_init__

    frames: list[dict] = field(default_factory=list)
    nlps: list[dict] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)

    def __post_init__(self):
        if self.nlp_max_active_cycles is None:
            self.nlp_max_active_cycles = 3 * self.bit_cycles
        self._task = None

    def diff(self) -> int:
        return self.pinbus.resolved(self.td_plus) - self.pinbus.resolved(self.td_minus)

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def nlp_widths(self) -> list[int]:
        return [p["fall_cycle"] - p["rise_cycle"] for p in self.nlps]

    def nlp_intervals(self) -> list[int]:
        rises = [p["rise_cycle"] for p in self.nlps]
        return [b - a for a, b in zip(rises, rises[1:])]

    async def run(self) -> None:
        """The classify/decode loop. Public so it can be driven directly by
        plain asyncio in tests with no live cocotb scheduler."""
        settle = int(round(2 * self.bit_cycles)) or 1
        while True:
            while self.diff() == 0:
                await self.pinbus.wait_cycle()
            t_start = self.pinbus.cycle
            edges: list[tuple[int, int]] = [(t_start, self.diff())]
            last = edges[0][1]
            zero_since = None
            while True:
                await self.pinbus.wait_cycle()
                d = self.diff()
                if d != last:
                    edges.append((self.pinbus.cycle, d))
                    last = d
                    zero_since = self.pinbus.cycle if d == 0 else None
                if last == 0 and zero_since is not None and self.pinbus.cycle - zero_since >= settle:
                    break
            duration = edges[-1][0] - edges[0][0]
            if len(edges) <= self.nlp_max_edges and duration <= self.nlp_max_active_cycles:
                self._handle_nlp(edges)
            else:
                self._handle_frame(edges)

    def _handle_nlp(self, edges: list[tuple[int, int]]) -> None:
        rise = edges[0]
        fall = edges[1] if len(edges) > 1 else edges[0]
        self.nlps.append({"rise_cycle": rise[0], "fall_cycle": fall[0], "level": rise[1]})

    def _handle_frame(self, edges: list[tuple[int, int]]) -> None:
        # A real transmitter can show a transition or two before the
        # preamble's own first mid-bit transition (e.g. TEMPO's tx_en
        # connecting the differential driver a few cycles ahead of the
        # timeline's first boundary -- a real, if easily overlooked, gap
        # between "the pins are now driven by the serializer" and "the
        # first bit's encoding begins"). A real receiver does not trust the
        # very first edge either: it locks onto the preamble's *regular*
        # alternating pattern. So try a handful of candidate starting edges
        # and keep whichever gives the best-matching preamble+SFD -- this
        # also means the trailing edge(s) that only carry the TP_IDL
        # settle-to-zero transition(s) never matter, since the Manchester
        # decoder finds its own natural stop (the first missing
        # mid-transition, i.e. the *start* of TP_IDL) regardless of them.
        best = None
        for start in range(min(len(edges), 6)):
            levels = _decode_manchester(edges[start:], self.bit_cycles, self.tol_cycles)
            bits = [1 if lvl > 0 else 0 for lvl in levels]  # diff +1/-1 -> IEEE bit 1/0
            raw = _bits_to_bytes(bits)
            score = 0
            for b in raw[:7]:
                if b != 0x55:
                    break
                score += 1
            if len(raw) > 7 and raw[7] == 0xD5:
                score += 1
            if best is None or score > best[0]:
                best = (score, bits, raw)
            if score == 8:
                break
        _, bits, raw = best
        rec: dict = {
            "start_cycle": edges[0][0], "end_cycle": edges[-1][0],
            "nbits": len(bits), "raw": raw, "ok": False,
            # Full raw (cycle, level) transition log for this active period,
            # kept so tp_idle_width_cycles() can measure TP_IDL's plateau
            # directly off the wire -- the Manchester decode above stops at
            # the first missing mid-transition (frame content, i.e. before
            # TP_IDL even starts) and so cannot see the plateau at all.
            "edges": edges,
        }
        try:
            if len(raw) < 8 or raw[:7] != bytes([0x55]) * 7:
                raise Eth10FramingError(f"frame@{rec['start_cycle']}: bad preamble {raw[:8].hex()}")
            if raw[7] != 0xD5:
                raise Eth10FramingError(f"frame@{rec['start_cycle']}: bad SFD 0x{raw[7]:02x}")
            body = raw[8:]
            if len(body) < 64:
                raise Eth10FramingError(
                    f"frame@{rec['start_cycle']}: only {len(body)} bytes after SFD, need >= 64"
                )
            dst, src = body[0:6], body[6:12]
            ethertype = body[12:14]
            ip_hdr = body[14:34]
            udp_hdr = body[34:42]
            payload = body[42:60]
            fcs_rx = struct.unpack_from("<I", body, 60)[0]
            fcs_calc = zlib.crc32(body[0:60]) & 0xFFFFFFFF
            rec.update(dst=dst, src=src, ethertype=ethertype, ip_header=ip_hdr,
                       udp_header=udp_hdr, payload=payload, fcs_rx=fcs_rx, fcs_calc=fcs_calc)
            if fcs_rx != fcs_calc:
                raise Eth10FcsError(
                    f"frame@{rec['start_cycle']}: FCS mismatch, wire=0x{fcs_rx:08x} calc=0x{fcs_calc:08x}"
                )
            rec["ip_checksum_ok"] = checksum16(ip_hdr) == 0
            if not rec["ip_checksum_ok"]:
                raise Eth10FramingError(f"frame@{rec['start_cycle']}: bad IPv4 header checksum")
            src_ip, dst_ip = ip_hdr[12:16], ip_hdr[16:20]
            proto = ip_hdr[9]
            udp_len = struct.unpack_from(">H", udp_hdr, 4)[0]
            pseudo = src_ip + dst_ip + bytes([0, proto]) + struct.pack(">H", udp_len)
            rec["udp_checksum_ok"] = checksum16(pseudo + udp_hdr + payload) == 0
            if not rec["udp_checksum_ok"]:
                raise Eth10FramingError(f"frame@{rec['start_cycle']}: bad UDP checksum")
            rec["ok"] = True
        except (Eth10FramingError, Eth10FcsError) as e:
            self.errors.append(e)
        self.frames.append(rec)

    def tp_idle_width_cycles(self, rec: dict | None = None) -> int:
        """The width, in cycles, of TP_IDL's single positive-hold plateau
        (14.3.1.2.1) directly before the differential settles to 0 V: the
        gap between the last two transitions this monitor recorded for the
        frame -- the rise into the plateau and the fall to idle. Measured
        straight off the raw wire edges, *not* derived from the Manchester
        bit count: the decoder in `_handle_frame` stops at the first
        missing mid-transition, i.e. at the end of real frame content,
        before TP_IDL even begins, so `nbits`/`raw` carry no information
        about the plateau's shape at all -- a regression that collapses
        the plateau to ~1 cycle (eth10_tx.s computing T_end from a stale
        t0 instead of polling SSTAT for the real end of transmission, see
        eth10_tx.s's header comment and TX_IDL_HOLD) still decodes a
        byte-exact frame and would otherwise pass unnoticed."""
        rec = rec if rec is not None else self.frames[-1]
        edges = rec["edges"]
        if len(edges) < 2:
            raise Eth10FramingError(
                f"frame@{rec['start_cycle']}: only {len(edges)} edge(s) recorded, "
                "can't measure a TP_IDL plateau"
            )
        return edges[-1][0] - edges[-2][0]


# ---------------------------------------------------------------------------
# Link pulse driver (for testing a receiver's link-integrity logic)
# ---------------------------------------------------------------------------

class NlpDriver:
    """Drives Normal Link Pulses (14.2.1.1) onto one pin: `width`-cycle
    positive pulses every `period` cycles. TEMPO's RXP is single-ended (an
    external comparator's digital output, ISA.md 1.4), so unlike the
    transmit side this does not need a differential pair."""

    def __init__(self, pinbus, pin: int, width: int = 5, period: int = 800_000, idle_level: int = 0):
        self.pinbus = pinbus
        self.pin = pin
        self.width = width
        self.period = period
        self.idle_level = idle_level
        self.pulse_cycles: list[int] = []  # rise cycle of each pulse actually sent
        self.pinbus.set_input(self.pin, self.idle_level)

    async def _hold(self, level: int, cycles: int) -> None:
        self.pinbus.set_input(self.pin, level)
        for _ in range(max(int(round(cycles)), 1)):
            await self.pinbus.wait_cycle()

    async def pulse(self) -> None:
        self.pulse_cycles.append(self.pinbus.cycle)
        await self._hold(1 - self.idle_level, self.width)
        self.pinbus.set_input(self.pin, self.idle_level)

    async def run(self, count: int | None = None, period: int | None = None, gap_first: int = 0) -> None:
        """Send `count` pulses (or forever, if None) `period` cycles apart
        (each pulse's rise to the next), waiting `gap_first` cycles before
        the first one."""
        period = self.period if period is None else period
        if gap_first:
            await self._hold(self.idle_level, gap_first)
        n = 0
        while count is None or n < count:
            t0 = self.pinbus.cycle
            await self.pulse()
            n += 1
            remaining = period - (self.pinbus.cycle - t0)
            if remaining > 0:
                await self._hold(self.idle_level, remaining)


# ---------------------------------------------------------------------------
# Link-integrity reference (simplified IEEE 802.3 Figure 14-6, 14.2.1.7)
# ---------------------------------------------------------------------------

@dataclass
class LinkIntegrityReference:
    """Independent link-integrity state machine: feed it the arrival time
    (in cycles) of every pulse or frame the receiver saw (`observe`), and it
    tracks link up/down exactly as 14.2.1.7's simplified state diagram does:
    `lc_max` consecutive pulses spaced within [`link_test_min`,
    `link_test_max`] bring the link up; a pulse closer than `link_test_min`
    restarts the count; the link drops after `link_loss` cycles of silence.
    A frame arriving while the link is down brings it up immediately (and,
    per UNH-IOL 14.3.6, would itself be dropped by a real receiver -- that
    is a firmware/receiver behaviour, not something this reference
    computes).

    This does not run against a pinbus; a test computes the expected verdict
    by calling `observe(cycle, kind)` for every pulse/frame it drove, in
    order, and compares `up_history`/`.up` against the firmware's own
    reported link state."""

    link_test_min: int
    link_test_max: int
    lc_max: int
    link_loss: int

    up: bool = False
    up_history: list[tuple[int, bool]] = field(default_factory=list)  # (cycle, new_state)
    _count: int = 0
    _last_activity: int | None = None
    _last_pulse: int | None = None

    def _set_up(self, cycle: int, value: bool) -> None:
        if self.up != value:
            self.up = value
            self.up_history.append((cycle, value))

    def observe(self, cycle: int, kind: str = "pulse") -> None:
        """`kind` is "pulse" (a Normal Link Pulse) or "frame" (any received
        frame's start). Call `expire(cycle)` first if time has advanced
        since the last observation and you want link-loss to apply between
        events, or just call `expire` before reading `.up`."""
        if kind == "frame":
            self._last_activity = cycle
            if not self.up:
                self._set_up(cycle, True)
                self._count = 0
                self._last_pulse = None
            return
        self._last_activity = cycle
        if self._last_pulse is None:
            self._count = 1
        else:
            gap = cycle - self._last_pulse
            if self.link_test_min <= gap <= self.link_test_max:
                self._count += 1
            else:
                self._count = 1  # too close (or a stray late one): restart the count
        self._last_pulse = cycle
        if not self.up and self._count >= self.lc_max:
            self._set_up(cycle, True)

    def expire(self, cycle: int) -> None:
        """Apply link-loss: call with the current cycle to let a silent
        link go down (no observe() call implies no pulse/frame arrived).
        `link_loss` silence also abandons an *in-progress* count that never
        reached `lc_max` (a receiver has no reason to keep counting towards
        link-up indefinitely once pulses have stopped arriving), even
        though the link was not yet up."""
        if self._last_activity is not None and cycle - self._last_activity >= self.link_loss:
            if self.up:
                self._set_up(cycle, False)
            self._count = 0
            self._last_pulse = None
