"""Host side of ``fw/examples/la.s`` (the two-channel timestamped logic
analyser): ring-buffer streaming and decoders for the captured records.

The chip records, per channel, ``[timestamp] [flags | pins]`` for every edge
(see la.s for the record format and memory map). Everything protocol-aware
lives here, on the host: this module turns the raw records into pulse
widths, UART bytes or SPI frames. It is pure Python apart from
``LaStream``, which drives any object offering ``async read_mem(addr, n)``
and ``async write_mem(addr, words)`` (the cocotb ``SpiHost``, or a real
host driver).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "Record", "RingSpec", "CHANNELS", "RECS",
    "parse_records", "LaStream", "pulse_widths", "decode_uart", "decode_spi",
]

RECS = 160          # records per ring (fw/examples/la.s .equ RECS)
FLAG_INEXACT = 1 << 31
FLAG_RISING = 1 << 30


@dataclass(frozen=True)
class Record:
    t: int          # watcher timestamp of the edge (TIME domain)
    rising: bool    # level after the edge
    inexact: bool   # the edge preceded the re-arm: t is the re-arm time
    pins: int       # PINS[23:0] snapshot a few cycles after the edge

    def pin(self, index: int) -> int:
        return (self.pins >> index) & 1


@dataclass(frozen=True)
class RingSpec:
    head: int       # byte address of the HEAD word (written by the chip)
    tail: int       # TAIL word (written by the host)
    drop: int       # DROP counter
    ring: int       # first record
    recs: int = RECS


CHANNELS = (
    RingSpec(head=0x0F00, tail=0x0F04, drop=0x0F08, ring=0x0200),
    RingSpec(head=0x0F10, tail=0x0F14, drop=0x0F18, ring=0x0700),
)


def parse_records(words: Sequence[int]) -> List[Record]:
    """Pairs of words as read from a ring -> Records."""
    if len(words) % 2:
        raise ValueError("record stream must have an even number of words")
    out = []
    for i in range(0, len(words), 2):
        t, w1 = words[i] & 0xFFFFFFFF, words[i + 1] & 0xFFFFFFFF
        out.append(Record(t=t, rising=bool(w1 & FLAG_RISING),
                          inexact=bool(w1 & FLAG_INEXACT), pins=w1 & 0xFFFFFF))
    return out


class LaStream:
    """Streams one channel's ring out of the chip while it captures:
    ``poll()`` reads HEAD, fetches the records between TAIL and HEAD in
    chunks, appends them to ``records`` and writes the new TAIL back (the
    chip drops records, counting them in DROP, only when the ring is full)."""

    def __init__(self, host, spec: RingSpec, chunk_records: int = 16) -> None:
        self.host = host
        self.spec = spec
        self.chunk = chunk_records
        self.tail = 0
        self.records: List[Record] = []

    async def poll(self) -> int:
        """Fetch everything captured since the last poll; returns how many
        records were added."""
        spec = self.spec
        head = (await self.host.read_mem(spec.head, 1))[0] % spec.recs
        added = 0
        while self.tail != head:
            n = (head - self.tail) % spec.recs
            n = min(n, spec.recs - self.tail, self.chunk)
            words = await self.host.read_mem(spec.ring + 8 * self.tail, 2 * n)
            self.records.extend(parse_records(words))
            self.tail = (self.tail + n) % spec.recs
            await self.host.write_mem(spec.tail, [self.tail])
            added += n
        return added

    async def dropped(self) -> int:
        return (await self.host.read_mem(self.spec.drop, 1))[0]


# ---------------------------------------------------------------------------
# decoders
# ---------------------------------------------------------------------------

def pulse_widths(records: Sequence[Record], level: int = 1) -> List[Tuple[int, int, bool]]:
    """(start time, width, inexact) of every pulse at `level` (1: high pulses
    delimited by a rising then a falling edge; 0: low pulses). `inexact` is
    set when either edge was flagged, in which case the width is approximate."""
    out = []
    for a, b in zip(records, records[1:]):
        if a.rising == bool(level) and b.rising != a.rising:
            out.append((a.t, b.t - a.t, a.inexact or b.inexact))
    return out


def _level_at(records: Sequence[Record], t: float, initial: int) -> int:
    level = initial
    for r in records:
        if r.t <= t:
            level = 1 if r.rising else 0
        else:
            break
    return level


def decode_uart(records: Sequence[Record], baud_cycles: float, data_bits: int = 8,
                stop_bits: int = 1) -> List[int]:
    """Decode 8N1-style frames (idle high, LSB first) from the edge records of
    a UART line: every falling edge outside a frame starts one; bits are read
    at their centres from the reconstructed level timeline. Frames with a bad
    start or stop bit are returned as ``0x100 | byte``."""
    if not records:
        return []
    initial = 0 if records[0].rising else 1
    nbits = 1 + data_bits + stop_bits
    out = []
    frame_end = None
    for r in records:
        if r.rising:
            continue
        if frame_end is not None and r.t < frame_end:
            continue                                   # a data-bit edge inside the frame
        t0 = r.t
        bits = [_level_at(records, t0 + (k + 0.5) * baud_cycles, initial) for k in range(nbits)]
        value = sum(b << i for i, b in enumerate(bits[1:1 + data_bits]))
        if bits[0] != 0 or any(b != 1 for b in bits[1 + data_bits:]):
            value |= 0x100
        out.append(value)
        frame_end = t0 + nbits * baud_cycles
    return out


def decode_spi(sck_records: Sequence[Record], cs_records: Sequence[Record], mosi_pin: int,
               cpol: int = 0, cpha: int = 0, msb_first: bool = True,
               cs_active_low: bool = True) -> List[List[int]]:
    """SPI frames (one list of bytes per chip-select assertion) from a clock
    channel and a chip-select channel: at every sampling edge of SCK inside
    an assertion, the data bit is the snapshot of `mosi_pin` (or any data pin)
    taken right after that edge. Sampling edge: the leading edge (away from
    the idle level cpol) for cpha=0, the trailing edge for cpha=1."""
    sample_rising = (cpol == 0) == (cpha == 0)
    # chip-select assertion intervals
    intervals: List[Tuple[int, Optional[int]]] = []
    for r in cs_records:
        asserted = (not r.rising) if cs_active_low else r.rising
        if asserted:
            intervals.append((r.t, None))
        elif intervals and intervals[-1][1] is None:
            intervals[-1] = (intervals[-1][0], r.t)
    frames = []
    for t_on, t_off in intervals:
        bits = [r.pin(mosi_pin) for r in sck_records
                if r.rising == sample_rising and r.t >= t_on and (t_off is None or r.t <= t_off)]
        frame = []
        for i in range(0, len(bits) - len(bits) % 8, 8):
            chunk = bits[i:i + 8]
            if not msb_first:
                chunk = chunk[::-1]
            frame.append(int("".join(str(b) for b in chunk), 2))
        frames.append(frame)
    return frames
