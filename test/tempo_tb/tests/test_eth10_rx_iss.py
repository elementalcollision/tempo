"""ISS-level proof of fw/examples/eth10_rx.s's receive clock recovery: thread 1
of the 10BASE-T receive firmware is driven by the independently clocked
Manchester sender in tempo_tb.models.eth10 (`drive_manchester_frame(..., ppm=)`)
against tools.tempo.iss.Machine -- unmodified, read only through its public
load_words/pop/read_word/threads/ser/step_cycle surface, the same one
test_can_iss.py and test_ps2_iss.py rely on. The ISS runs orders of magnitude
faster than RTL, so this covers frame lengths and ppm/phase/slot-parity
corners the RTL suite (test/system/test_fw_eth.py, the sign-off gate) does
not reach in its real-time budget.

The receiver tracks the sender's clock by decision-directed per-4-byte
bang-bang SPER trimming and ends the frame on loss of carrier, so any length
64..1518 bytes after the SFD (FCS included) is accepted (SPEC sections 3-6).
Every OK frame is checked for the same things (SPEC 9.3): exactly one
0x52000001 event, S_RXOK, S_RXLEN, S_RXFCS == S_RXFCSRX == zlib.crc32(body),
RXBUF == body[:60], the net slew S_RXSLEW within 64 (1/32 cycle) of
1.28e-3 * L * ppm, rx_overrun clear in S_RXSSTAT (the proof that no byte was
dropped) and S_RXFRAMES up by exactly one.

Cases in this file (SPEC 9.4 / 9.5 numbering). P* run on every push, S* only
with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):

  P1  the legacy driver (TEMPO's own 2/3-split transmitter on the DUT clock),
      the 72-byte reference frame then the same frame with its last byte
      flipped, slot parity 0 and 1: [OK] then [BAD], and the tracker barely
      moves (model S_RXSLEW +21)
  P2  1518 bytes at +-200 ppm, two phases, both parities
  P3  L in 64..67 at +150 ppm: all four `bto` exits of the end-of-frame poll
  P4  1518 bytes at 0 ppm, and edge-type-starved payloads (all 0x00 / all 0xFF)
  P5  rejects: valid-FCS 60/63 (length gate), 59 (framing), 1519 (length
      gate), 1530 (cap), a corrupted SFD followed by a good frame
  P6  back-to-back frames with a 96-bit-time IFG; SPER is nominal again when
      thread 1 waits (white-box), and that check kills MUT_SPER_AT_START
  P7  thread 0 (link integrity) running alongside
  P8  a TP_IDL plateau after the last bit
  P9  the previous firmware (data/eth10_rx_v0.s) against the new one: the
      cases the old one loses, the new one receives
  P10 mutants of the firmware, built in-process, must all be killed
  S1  L x ppm -700..+500 x 8 phases x 2 parities
  S2  1518 bytes, 11 payload patterns x 5 ppm x 4 phases
  S3  DCD, jitter and a 2/3-split sender
  S4  200 seeded random frames
  S5  the previous firmware's ppm map on the 72-byte reference frame

Run: pytest test/tempo_tb/tests/test_eth10_rx_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import pathlib
import random
import re
import struct
import sys
import time
import zlib
from dataclasses import dataclass, field
from functools import lru_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models.eth10 import (
    EVT_FRAME_BAD,
    EVT_FRAME_OK,
    build_reference_frame,
    build_udp_frame,
    drive_manchester_frame,
    frame_with_length,
    manchester_edge_schedule,
)

FW_PATH = REPO_ROOT / "fw" / "examples" / "eth10_rx.s"
V0_PATH = pathlib.Path(__file__).resolve().parent / "data" / "eth10_rx_v0.s"   # HEAD's firmware, verbatim
RXD_PIN, RXP_PIN = 20, 19          # ui_in[4] frame data (SER1); ui_in[3] link-integrity input (thread 0)
RXF_BASE_WORD = 0x120               # `.org 0x120`: thread 1 starts here (RXF_BASE)

# Host-readable memory map (the firmware's header), 0x400-0x458
S_RXFRAMES, S_RXFCS, S_RXFCSRX, S_RXOK = 0x400, 0x404, 0x408, 0x40C
RXBUF, RXBUF_LEN = 0x410, 60
S_RXLEN, S_RXSLEW, S_RXSSTAT = 0x450, 0x454, 0x458
S_LINK = 0x14                       # thread 0's link-state word
SSTAT_RX_OVERRUN = 0x2

SLEW_PER_BYTE_PPM = 1.28e-3          # 1/32 cycle per byte per ppm (8 bits * 5 cycles * 1e-6 * 32)
SLEW_TOL = 64                        # 1/32-cycle units (SPEC 9.3)
PRE_IDLE = 300                       # ticks before the frame; the test_fw_eth RTL test also waits 300
POST_IDLE = 1000                     # ticks after the frame for the finalisation to finish
IFG_CYCLES = 480                     # 96 bit times at 5 cycles/bit (P6)
SPER_NOMINAL = 0x500                 # 5.0 cycles/bit: SER1's period whenever thread 1 waits for a frame
LEGACY_REFERENCE_FCS = 0x38EF3C94    # CRC-32 of the reference frame's first 60 body bytes


class _Tick:
    def __await__(self):
        yield "tick"


class IssBus:
    """`resolved(pin)`/`set_input(pin, value)`/`.cycle`/`async wait_cycle()`
    over an `iss.Machine` (the adapter test_can_iss.py documents: structurally
    the same as test_ps2_iss.py's IssPinBus), so the peer model's
    `drive_manchester_frame` runs on it unmodified. Copied rather than
    imported, per module convention."""

    def __init__(self, m: "iss.Machine"):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}

    def set_input(self, pin: int, value) -> None:
        self._drive[pin] = value

    def _ext(self, pin: int) -> int:
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin: int) -> int:
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self) -> None:
        for pin in list(self._drive):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1


@lru_cache(maxsize=None)
def _fw_words(path: str = str(FW_PATH)) -> tuple[int, ...]:
    return tuple(tasm.assemble_file(path))


@lru_cache(maxsize=None)
def _v0_words() -> tuple[int, ...]:
    """The previous firmware (HEAD before the clock recovery), assembled from
    its verbatim snapshot."""
    return _fw_words(str(V0_PATH))


@lru_cache(maxsize=None)
def _frame(L: int, seed: int = 0) -> bytes:
    return frame_with_length(L, seed)


@dataclass
class Result:
    """Everything one frame left behind: the events it pushed and the debug
    memory map, plus the case that produced it (for failure messages)."""
    label: str
    L: int | None                 # bytes after the SFD, FCS included; None for the legacy frames' own length
    ppm: float | None
    phase: float | None
    parity: int
    events: list[int]
    frames: int
    frames_before: int
    ok: int
    fcs: int
    fcsrx: int
    rxbuf: bytes
    rxlen: int
    slew: int                     # signed, 1/32 cycle
    sstat: int
    period: int                   # m.ser[1].period once thread 1 waits again (white-box)
    wall: float                   # seconds of host time to drive + finalise this frame
    cycles: int
    period_end: int = -1          # m.ser[1].period the instant the sender returned (the trim in force at frame end)
    extra: dict = field(default_factory=dict)

    def __str__(self) -> str:
        ev = "[" + ", ".join(f"{e:#010x}" for e in self.events) + "]"
        return (f"{self.label}: L={self.L} ppm={self.ppm} phase={self.phase} parity={self.parity} "
                f"events={ev} S_RXOK={self.ok} S_RXLEN={self.rxlen} S_RXSLEW={self.slew:+d} "
                f"S_RXSSTAT={self.sstat:#x} S_RXFCS={self.fcs:#010x} S_RXFCSRX={self.fcsrx:#010x} "
                f"S_RXFRAMES={self.frames} period={self.period:#x} (at frame end {self.period_end:#x}) "
                f"wall={self.wall:.3f}s cycles={self.cycles}")


class Rig:
    """thread 1 of eth10_rx.s on a fresh ISS machine with RXD idle low
    (SPEC 9.3). `thread0=True` also starts thread 0 (link integrity, RXP idle
    low). `words` is the image to run (default: the firmware under test)."""

    def __init__(self, words=None, *, thread0: bool = False):
        self.m = iss.Machine()
        self.m.load_words(list(words if words is not None else _fw_words()))
        self.bus = IssBus(self.m)
        # RXD idle low *before* align_start: the default external level is a
        # pull-up 1, which would fake an edge (iss.align_start documents that
        # the synchronizer is loaded from the pads as they stand).
        self.bus.set_input(RXD_PIN, 0)
        if thread0:
            self.bus.set_input(RXP_PIN, 0)
        for pin in list(self.bus._drive):
            self.m._ext_drive[pin] = self.bus._ext(pin)
        self.m.align_start(0)
        if thread0:
            self.m.threads[0].run = True
        self.m.threads[1].pc = RXF_BASE_WORD
        self.m.threads[1].run = True

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            self.bus.tick()

    def read(self, addr: int) -> int:
        return self.m.read_word(addr)

    def drain(self) -> list[int]:
        out = []
        while (w := self.m.pop()) is not None:
            out.append(w)
        return out

    def send(self, frame: bytes, *, parity: int, label: str, L: int | None = None,
             ppm: float | None = None, phase: float | None = None,
             pre_idle: int = PRE_IDLE, post_idle: int = POST_IDLE, **kw) -> Result:
        """One frame: idle `pre_idle` ticks (one more if needed) so that the
        frame's start -- the sender's n=0 `set_input`, the idle line it begins
        with -- falls on a TIME of the given parity (SPEC 9.3: with a fresh
        machine and the default pre_idle this is exactly 300 + parity ticks;
        the first *edge* follows 5 cycles later for the legacy driver and
        ceil(5 + phase) for an independent one), pump `drive_manchester_frame`
        to completion, tick `post_idle` more, drain the C2H FIFO (it holds 4
        and PUSHNB drops silently), and read the debug map. `ppm=None` is the
        legacy driver. Extra keywords (`first_half`, `dcd_cycles`,
        `jitter_cycles`, `tp_idl_cycles`, `rng`) go to the sender."""
        t0 = time.perf_counter()
        c0 = self.bus.cycle
        frames_before = self.read(S_RXFRAMES)
        n = pre_idle
        if (self.m.time + n) & 1 != parity:
            n += 1
        self.tick(n)
        if ppm is not None:
            kw = dict(kw, ppm=ppm, phase=phase)
        coro = drive_manchester_frame(self.bus, RXD_PIN, frame, **kw)
        try:
            coro.send(None)
            while True:
                self.bus.tick()
                coro.send(None)
        except StopIteration:
            pass
        period_end = self.m.ser[1].period
        self.tick(post_idle)
        events = self.drain()
        rxbuf = b"".join(struct.pack("<I", self.read(RXBUF + 4 * i)) for i in range(RXBUF_LEN // 4))
        slew = self.read(S_RXSLEW)
        return Result(
            label=label, L=L, ppm=ppm, phase=phase, parity=parity, events=events,
            frames=self.read(S_RXFRAMES), frames_before=frames_before,
            ok=self.read(S_RXOK), fcs=self.read(S_RXFCS), fcsrx=self.read(S_RXFCSRX),
            rxbuf=rxbuf, rxlen=self.read(S_RXLEN),
            slew=slew - (1 << 32) if slew & 0x80000000 else slew,
            sstat=self.read(S_RXSSTAT), period=self.m.ser[1].period,
            wall=time.perf_counter() - t0, cycles=self.bus.cycle - c0, period_end=period_end,
        )


def expected_slew(L: int, ppm: float) -> float:
    return SLEW_PER_BYTE_PPM * L * ppm


def ok_problems(r: Result, body: bytes, L: int, ppm: float) -> list[str]:
    """The standard OK assertions of SPEC 9.3 for a frame whose body (the
    bytes after the SFD, FCS excluded) is `body`, as a list of the ones that
    fail (empty: the frame was received correctly)."""
    assert len(body) == L - 4
    crc = zlib.crc32(body)
    want = expected_slew(L, ppm)
    probs = []
    if r.events != [EVT_FRAME_OK]:
        probs.append("events")
    if r.ok != 1:
        probs.append("S_RXOK")
    if r.rxlen != L:
        probs.append("S_RXLEN")
    if r.fcs != crc:
        probs.append("S_RXFCS")
    if r.fcsrx != crc:
        probs.append("S_RXFCSRX")
    if r.rxbuf != body[:RXBUF_LEN]:
        probs.append("RXBUF")
    if abs(r.slew - want) > SLEW_TOL:
        probs.append(f"S_RXSLEW vs {want:+.1f}")
    if r.sstat & SSTAT_RX_OVERRUN:
        probs.append("rx_overrun set (a byte was dropped)")
    if r.frames != r.frames_before + 1:
        probs.append("S_RXFRAMES")
    return probs


def check_ok(r: Result, body: bytes, L: int, ppm: float) -> None:
    probs = ok_problems(r, body, L, ppm)
    assert not probs, f"{', '.join(probs)}: {r}"


def _report(r: Result) -> None:
    print(r)


# ---------------------------------------------------------------------------
# P1: the legacy driver (TEMPO's own 2/3-split transmitter, DUT clock)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parity", [0, 1])
def test_p1_legacy_driver_ok_then_bad(parity):
    """The 72-byte reference frame sent by the legacy driver (the waveform
    test_fw_eth.py::test_fw_eth10_rx_frame uses on RTL) is accepted, then the
    same frame with its last FCS byte flipped is rejected with S_RXFCS
    unchanged and S_RXFRAMES == 2. The tracker sees a sender whose clock is
    the DUT's own, so it trims a little (8 SPER changes) and the net slew is
    small: the model predicts S_RXSLEW == +21 (SPEC 7.4); a different value
    is reported as a model-fidelity signal, within +-64 it is not a failure."""
    rig = Rig()
    frame = build_reference_frame()
    body = frame[8:-4]
    assert len(frame) == 72 and zlib.crc32(body[:60]) == LEGACY_REFERENCE_FCS

    r1 = rig.send(frame, parity=parity, label=f"P1 legacy ok  par{parity}", L=64)
    _report(r1)
    bad = bytearray(frame)
    bad[-1] ^= 0xFF
    r2 = rig.send(bytes(bad), parity=parity, label=f"P1 legacy bad par{parity}", L=64)
    _report(r2)

    assert r1.events == [EVT_FRAME_OK], f"first frame: {r1}"
    assert r1.ok == 1 and r1.rxlen == 64, f"first frame: {r1}"
    assert r1.fcs == r1.fcsrx == LEGACY_REFERENCE_FCS, f"first frame FCS: {r1}"
    assert r1.rxbuf == body[:RXBUF_LEN] == frame[8:68], f"first frame RXBUF: {r1}"
    assert abs(r1.slew - 21) <= SLEW_TOL, f"first frame S_RXSLEW (model +21): {r1}"
    assert r1.sstat & SSTAT_RX_OVERRUN == 0, f"first frame rx_overrun: {r1}"
    assert r1.frames == 1, f"first frame: {r1}"

    assert r2.events == [EVT_FRAME_BAD], f"second frame: {r2}"
    assert r2.ok == 0 and r2.rxlen == 64, f"second frame: {r2}"
    assert r2.fcs == LEGACY_REFERENCE_FCS, f"second frame: S_RXFCS must be unchanged: {r2}"
    assert r2.fcsrx != r2.fcs, f"second frame: the corrupted on-wire FCS must differ: {r2}"
    assert r2.sstat & SSTAT_RX_OVERRUN == 0, f"second frame rx_overrun: {r2}"
    assert r2.frames == 2, f"S_RXFRAMES after two frames: {r2}"


# ---------------------------------------------------------------------------
# P2: 1518 bytes at +-200 ppm
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ppm,phase,parity", [
    (+200, 0.3, 0),
    (+200, 0.8, 1),
    (-200, 0.3, 1),
    (-200, 0.8, 0),
], ids=lambda v: str(v))
def test_p2_max_length_plus_minus_200ppm(ppm, phase, parity):
    """A maximum-length frame from a sender 200 ppm slow/fast: the tracker
    must follow the whole 1518 bytes (net slew about +-389 = 1.28e-3*1518*200
    in 1/32 cycle) with no byte dropped (SPEC 5)."""
    L = 1518
    rig = Rig()
    frame = frame_with_length(L)
    assert len(frame) == L + 8
    r = rig.send(frame, parity=parity, label=f"P2 {ppm:+d}ppm ph{phase} par{parity}",
                 L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


# ---------------------------------------------------------------------------
# P3: the four `bto` exits of the end-of-frame poll
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("L", [64, 65, 66, 67])
def test_p3_minimum_lengths_all_bto_exits(L):
    """L = 64..67 puts the loss of carrier on each of the four positions in
    the 4-byte decision group (p2_eof0..3), so each exit's S_RXLEN
    arithmetic (60 + 4*(366 - r5) + k) is exercised. Slot parity alternates
    with L (SPEC 9.4 does not fix it)."""
    ppm, phase, parity = +150, 0.4, L & 1
    rig = Rig()
    frame = frame_with_length(L)
    assert len(frame) == L + 8
    r = rig.send(frame, parity=parity, label=f"P3 L={L} {ppm:+d}ppm ph{phase} par{parity}",
                 L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


# ---------------------------------------------------------------------------
# P4: 0 ppm, and payloads that starve the detector of one edge type
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parity", [0, 1])
def test_p4_max_length_zero_ppm(parity):
    """1518 bytes from a sender with exactly the DUT's clock (but a true
    2.5/2.5 split, unlike the legacy driver): the tracker's 0-ppm limit cycle
    (SPEC 3.3: SPER toggles in about half the groups) must hold the net slew
    at about 0 and drop nothing."""
    L, ppm, phase = 1518, 0, 0.5
    frame = _frame(L)
    r = Rig().send(frame, parity=parity, label=f"P4 {ppm:+d}ppm ph{phase} par{parity}",
                   L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


@pytest.mark.parametrize("fill,ppm,parity", [(0x00, +200, 0), (0xFF, -200, 1)],
                         ids=["payload00_+200ppm", "payloadFF_-200ppm"])
def test_p4_edge_type_starved_payloads(fill, ppm, parity):
    """An all-0x00 payload has only boundary edges (between two 0s) and an
    all-0xFF one only mid-bit edges: the decision-directed detector must
    identify the edge type from the byte's own bits (SPEC 3.2) and still
    track at the +-200 ppm limit. The 1472-byte payload makes L == 1518."""
    L, phase = 1518, 0.6
    frame = build_udp_frame(bytes([fill]) * (L - 46))
    assert len(frame) == L + 8
    r = Rig().send(frame, parity=parity, label=f"P4 payload{fill:02X} {ppm:+d}ppm ph{phase} par{parity}",
                   L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


# ---------------------------------------------------------------------------
# P5: rejects
# ---------------------------------------------------------------------------

def _wire_fcs(frame: bytes) -> int:
    return struct.unpack("<I", frame[-4:])[0]


@pytest.mark.parametrize("L,ppm,phase,parity", [(60, +100, 0.35, 0), (63, -100, 0.65, 1)],
                         ids=["L60", "L63"])
def test_p5_valid_fcs_below_the_minimum_length_is_rejected(L, ppm, phase, parity):
    """60..63 bytes after the SFD with a *correct* FCS reach end of carrier
    normally (S_RXLEN, S_RXFCS and S_RXFCSRX are written) and are then
    rejected by the length gate alone (SPEC 6)."""
    frame = _frame(L)
    body = frame[8:-4]
    assert zlib.crc32(body) == _wire_fcs(frame)
    r = Rig().send(frame, parity=parity, label=f"P5 L={L} {ppm:+d}ppm ph{phase} par{parity}",
                   L=L, ppm=ppm, phase=phase)
    _report(r)
    assert r.events == [EVT_FRAME_BAD], f"events: {r}"
    assert r.ok == 0, f"S_RXOK: {r}"
    assert r.rxlen == L, f"S_RXLEN: {r}"
    assert r.fcs == zlib.crc32(body), f"S_RXFCS: {r}"
    assert r.fcsrx == _wire_fcs(frame), f"S_RXFCSRX is the on-wire FCS: {r}"
    assert r.rxbuf == frame[8:8 + RXBUF_LEN], f"RXBUF: {r}"
    assert r.sstat & SSTAT_RX_OVERRUN == 0, f"rx_overrun: {r}"
    assert r.frames == 1, f"S_RXFRAMES: {r}"


def test_p5_59_bytes_is_bad_and_writes_nothing_else():
    """Below 60 bytes the loss of carrier is caught in phase 1, so the
    `rx_bad_frame` path reports [BAD] and does not touch S_RXLEN/S_RXFCSRX
    (SPEC A5): they keep the previous good frame's values."""
    rig = Rig()
    good = _frame(64)
    r0 = rig.send(good, parity=0, label="P5 L=64 (priming)", L=64, ppm=+100, phase=0.2)
    check_ok(r0, good[8:-4], 64, +100)
    short = _frame(59)
    r1 = rig.send(short, parity=1, label="P5 L=59 +100ppm ph0.7 par1", L=59, ppm=+100, phase=0.7)
    _report(r1)
    assert r1.events == [EVT_FRAME_BAD], f"events: {r1}"
    assert r1.ok == 0, f"S_RXOK: {r1}"
    assert r1.frames == r0.frames + 1, f"S_RXFRAMES: {r1}"
    assert r1.rxlen == r0.rxlen and r1.fcsrx == r0.fcsrx, f"a 59-byte frame wrote the end-of-frame words: {r1} (was {r0})"


def test_p5_1519_bytes_is_rejected_by_the_length_gate():
    L = 1519
    frame = _frame(L)
    r = Rig().send(frame, parity=0, label="P5 L=1519 +100ppm ph0.5 par0", L=L, ppm=+100, phase=0.5)
    _report(r)
    assert r.events == [EVT_FRAME_BAD], f"events: {r}"
    assert r.ok == 0 and r.rxlen == L, f"{r}"
    assert r.fcs == zlib.crc32(frame[8:-4]) == r.fcsrx, f"the FCS itself is valid: {r}"
    assert r.sstat & SSTAT_RX_OVERRUN == 0, f"rx_overrun: {r}"
    assert r.frames == 1, f"S_RXFRAMES: {r}"


def test_p5_1530_bytes_hits_the_cap_then_a_good_frame_is_received():
    """1524 bytes or more never reach end of carrier: the group cap sends the
    frame through `rx_bad_frame`, which must report exactly one [BAD] for the
    whole over-long frame (the tail is waited out by `rx_quiet`, not
    re-anchored on) and then receive the next, good frame."""
    rig = Rig()
    long = _frame(1530)
    r1 = rig.send(long, parity=0, label="P5 L=1530 +100ppm ph0.5 par0", L=1530, ppm=+100, phase=0.5)
    _report(r1)
    assert r1.events == [EVT_FRAME_BAD], f"events: {r1}"
    assert r1.ok == 0 and r1.frames == 1, f"{r1}"
    good = _frame(64)
    r2 = rig.send(good, parity=1, label="P5 L=64 after the cap", L=64, ppm=-100, phase=0.3)
    _report(r2)
    check_ok(r2, good[8:-4], 64, -100)
    assert r2.frames == 2, f"S_RXFRAMES: {r2}"


def test_p5_corrupted_sfd_gives_one_bad_then_a_good_frame_is_received():
    """A 300-byte frame whose SFD is 0x57 instead of 0xD5 is a framing error
    before the SFD: exactly one [BAD] for the whole frame (not one per
    re-anchor on its tail), then the following good frame is [OK]."""
    rig = Rig()
    good = _frame(300)
    bad = bytearray(good)
    assert bad[7] == 0xD5
    bad[7] = 0x57
    r1 = rig.send(bytes(bad), parity=0, label="P5 SFD=0x57 L=300 +100ppm ph0.2 par0", L=300, ppm=+100, phase=0.2)
    _report(r1)
    assert r1.events == [EVT_FRAME_BAD], f"events: {r1}"
    assert r1.ok == 0 and r1.frames == 1, f"{r1}"
    r2 = rig.send(good, parity=1, label="P5 L=300 after the bad SFD", L=300, ppm=-100, phase=0.6)
    _report(r2)
    check_ok(r2, good[8:-4], 300, -100)
    assert r2.frames == 2, f"S_RXFRAMES: {r2}"


# ---------------------------------------------------------------------------
# P6: back-to-back frames, SPER back to nominal between them
# ---------------------------------------------------------------------------

def _p6_sequence(words, frames):
    """Send (L, ppm, phase, parity) frames, or None for the legacy reference
    frame, back to back with a 96-bit-time IFG (`IFG_CYCLES`): half of it
    idle after the previous frame (thread 1 has finalised by then, so the
    result is read while it waits), the rest before the next. Returns the
    Results; the C2H FIFO is drained after every frame."""
    rig = Rig(words)
    half = IFG_CYCLES // 2
    out = []
    for i, spec in enumerate(frames):
        pre = PRE_IDLE if i == 0 else IFG_CYCLES - half
        if spec is None:
            frame = build_reference_frame()
            r = rig.send(frame, parity=i & 1, label=f"P6 #{i} legacy", L=64, pre_idle=pre, post_idle=half)
        else:
            L, ppm, phase, parity = spec
            frame = _frame(L)
            r = rig.send(frame, parity=parity, label=f"P6 #{i} L={L} {ppm:+d}ppm ph{phase} par{parity}",
                         L=L, ppm=ppm, phase=phase, pre_idle=pre, post_idle=half)
        out.append((frame, r))
    return out


def test_p6_back_to_back_frames_with_nominal_sper_between_them():
    """(1518, +200), (300, -200), then the legacy reference frame, 96 bit
    times apart: all three [OK], and whenever thread 1 waits for the next
    frame SER1's period is back at 0x500 -- the tracker leaves it trimmed
    (0x4FF/0x501) at the end of a frame, and `rx_wait_frame` rewrites it
    because the period survives SSTOP (SPEC F9)."""
    seq = _p6_sequence(None, [(1518, +200, 0.3, 0), (300, -200, 0.7, 1), None])
    for (frame, r), (L, ppm) in zip(seq, [(1518, +200), (300, -200), (64, 0)]):
        _report(r)
        check_ok(r, frame[8:-4], L, ppm)
        assert r.period == SPER_NOMINAL, f"SER1 period while waiting: {r}"


# four 300-byte frames at +400 ppm: the tracker is steadily trimming, so some
# frame ends with a non-nominal period in force (verified below)
P6_TRIM_SEQUENCE = [(300, +400, 0.15, 0), (300, +400, 0.4, 1), (300, +400, 0.65, 0), (300, +400, 0.9, 1)]


def test_p6_sper_white_box_check_has_something_to_catch():
    """The white-box check above is only a check if some frame really ends
    with a non-zero trim in force; four 300-byte frames at +400 ppm do
    (gate note 6). All four are [OK] and all four leave SER1 at 0x500."""
    seq = _p6_sequence(None, P6_TRIM_SEQUENCE)
    for frame, r in seq:
        _report(r)
        check_ok(r, frame[8:-4], 300, +400)
        assert r.period == SPER_NOMINAL, f"SER1 period while waiting: {r}"
    ends = [r.period_end for _, r in seq]
    assert any(p != SPER_NOMINAL for p in ends), f"no frame ended with a trim in force: {[hex(p) for p in ends]}"


# ---------------------------------------------------------------------------
# P7: thread 0 (link integrity) running alongside
# ---------------------------------------------------------------------------

def test_p7_with_thread0_running():
    """Thread 0 (RXP idle low, the default parameter block) shares the slots
    with thread 1 while it receives a 1518-byte frame at +200 ppm: still
    [OK], no link event (0x4C......) and S_LINK stays 0."""
    L, ppm, phase = 1518, +200, 0.3
    rig = Rig(thread0=True)
    frame = _frame(L)
    r = rig.send(frame, parity=0, label="P7 thread0 +200ppm ph0.3 par0", L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)
    assert not any(e >> 24 == 0x4C for e in r.events), f"link events: {r}"
    assert rig.read(S_LINK) == 0, f"S_LINK: {r}"


# ---------------------------------------------------------------------------
# P8: TP_IDL plateau
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("L,ppm,phase,parity", [
    (64, +200, 0.35, 0),
    (64, -200, 0.65, 1),
    (67, +200, 0.65, 1),
    (67, -200, 0.35, 0),
], ids=lambda v: str(v))
def test_p8_tp_idl_plateau(L, ppm, phase, parity):
    """The sender ends the frame with a 10-cycle TP_IDL plateau (a rising edge
    at the last cell's end when the last bit is 0): it must not be mistaken
    for a further byte, so S_RXLEN is exact (SPEC 6)."""
    frame = _frame(L)
    r = Rig().send(frame, parity=parity, label=f"P8 L={L} {ppm:+d}ppm ph{phase} par{parity} tp_idl=10",
                   L=L, ppm=ppm, phase=phase, tp_idl_cycles=10)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


# ---------------------------------------------------------------------------
# P9: the previous firmware against the new one
# ---------------------------------------------------------------------------

def _evs(r: Result) -> str:
    return "[" + ",".join(f"{e:#x}" for e in r.events) + "]"


@pytest.mark.parametrize("parity", [0, 1])
@pytest.mark.parametrize("ppm,phase", [(-600, 0.5), (+500, 0.25)], ids=lambda v: str(v))
def test_p9_old_firmware_loses_what_the_new_one_receives(ppm, phase, parity):
    """The 72-byte reference frame from a sender 600 ppm fast / 500 ppm slow
    (SPEC 9.7: the old firmware, anchored once, loses every phase at -600 and
    the +500 / phase 2/8 corner; the new one receives all of them)."""
    frame = build_reference_frame()
    body = frame[8:-4]
    old = Rig(_v0_words()).send(frame, parity=parity, label=f"P9 v0  {ppm:+d}ppm ph{phase} par{parity}",
                                L=64, ppm=ppm, phase=phase)
    new = Rig().send(frame, parity=parity, label=f"P9 new {ppm:+d}ppm ph{phase} par{parity}",
                     L=64, ppm=ppm, phase=phase)
    print(f"P9 {ppm:+d} ppm phase {phase} parity {parity}: v0 events={_evs(old)}  new events={_evs(new)} "
          f"S_RXSLEW={new.slew:+d} (expected {expected_slew(64, ppm):+.1f})")
    assert EVT_FRAME_OK not in old.events, f"the previous firmware received it: {old}"
    check_ok(new, body, 64, ppm)


@pytest.mark.parametrize("parity", [0, 1])
@pytest.mark.parametrize("ppm,phase", [(None, None), (+200, 0.5)], ids=["legacy_driver", "+200ppm_ph0.5"])
def test_p9_controls_old_firmware_receives_the_easy_cases(ppm, phase, parity):
    """Control for P9: the previous firmware is [OK] for the legacy driver and
    at +200 ppm / phase 0.5 -- so its failures above are the clock offset, not
    a broken snapshot or harness -- and the new firmware is [OK] there too."""
    frame = build_reference_frame()
    body = frame[8:-4]
    tag = "legacy" if ppm is None else f"{ppm:+d}ppm ph{phase}"
    old = Rig(_v0_words()).send(frame, parity=parity, label=f"P9c v0  {tag} par{parity}",
                                L=64, ppm=ppm, phase=phase)
    new = Rig().send(frame, parity=parity, label=f"P9c new {tag} par{parity}", L=64, ppm=ppm, phase=phase)
    print(f"P9 control {tag} parity {parity}: v0 events={_evs(old)}  new events={_evs(new)}")
    assert old.events == [EVT_FRAME_OK] and old.ok == 1, f"{old}"
    assert old.fcs == old.fcsrx == LEGACY_REFERENCE_FCS and old.rxbuf == frame[8:68], f"{old}"
    check_ok(new, body, 64, 0 if ppm is None else ppm)


# ---------------------------------------------------------------------------
# P10: mutants of the firmware must all be killed
# ---------------------------------------------------------------------------
#
# Every mutant is built in-process by regex substitution on the thread-1 text
# only (SPEC A7: `li r2, 1` and friends also occur in thread 0), with the hit
# count asserted, then assembled with tools.tempo.asm.

_RX_START_RE = re.compile(r"^rx_start:", re.M)
_THREAD1_CONSTS_RE = re.compile(r"^\.equ[ \t]+RXD_PIN,", re.M)   # the first thread-1 constant

# name -> (region, [(pattern, replacement, expected hits), ...]); region "tail"
# is the text from `rx_start:` on, "consts" the text from thread 1's constant
# block on (RX_K3 is defined exactly once, there, and used only in thread 1)
MUTANTS: dict[str, tuple[str, list[tuple[str, str, int]]]] = {
    # the tracker decides "hold" and credits nothing: the pre-recovery receiver with a SPER that never moves
    "MUT_UNTRACKED": ("tail", [(r"^([ \t]+li[ \t]+r2,[ \t]+)-?1\b", r"\g<1>0", 4)]),
    # the model's Ff bookkeeping never sees the trim in force
    "MUT_NOCREDIT": ("tail", [(r"^([ \t]+add[ \t]+r4,[ \t]*r4,[ \t]*)r2\b", r"\g<1>r0", 8)]),
    # always read the captured edge as n = 3 (no edge-type identification)
    "MUT_NOID": ("tail", [(r"^([ \t]+)bbs[ \t]+r7,[ \t]*17,[ \t]*(p[12]_b_n3\b)", r"\g<1>b       \g<2>", 2)]),
    # the n = 3 constant moved by one half-bit's worth (80): K3 := K2
    "MUT_K3": ("consts", [(r"^(\.equ[ \t]+RX_K3,[ \t]*)4\b", r"\g<1>84", 1)]),
    # the trim direction inverted (li r2, 1 <-> li r2, -1, through a placeholder)
    "MUT_SIGN": ("tail", [(r"^([ \t]+li[ \t]+r2,[ \t]+)1\b", r"\g<1>__ONE__", 2),
                          (r"^([ \t]+li[ \t]+r2,[ \t]+)-1\b", r"\g<1>1", 2),
                          (r"__ONE__", "-1", 2)]),
    # SPER written once in rx_start (the previous firmware's placement), not per frame
    "MUT_SPER_AT_START": ("tail", [
        (r"^(rx_wait_frame:\n)[ \t]+li[ \t]+r1,[ \t]*SPER_10M_RXF[^\n]*\n[ \t]+sper[ \t]+1,[ \t]*r1[^\n]*\n",
         r"\g<1>", 1),
        (r"^(rx_wait_frame:)", "        li      r1, SPER_10M_RXF\n        sper    1, r1\n\\g<1>", 1)]),
    # four NOPs in p1_b: over the 20-slot byte budget (killed by the static test, not by the ISS)
    "MUT_SLOW": ("tail", [(r"^p1_b_join:\n", "p1_b_join:\n" + "        nop\n" * 4, 1)]),
}
BEHAVIOURAL_MUTANTS = ["MUT_UNTRACKED", "MUT_NOCREDIT", "MUT_NOID", "MUT_K3", "MUT_SIGN"]


def mutant_source(name: str, source: str | None = None) -> str:
    region, edits = MUTANTS[name]
    source = FW_PATH.read_text() if source is None else source
    anchor = (_RX_START_RE if region == "tail" else _THREAD1_CONSTS_RE).search(source)
    assert anchor, f"{name}: no {region} anchor"
    head, text = source[:anchor.start()], source[anchor.start():]
    for pattern, repl, hits in edits:
        text, n = re.subn(pattern, repl, text, flags=re.M)
        assert n == hits, f"{name}: {pattern!r}: {n} hits, expected {hits}"
    return head + text


@lru_cache(maxsize=None)
def mutant_words(name: str) -> tuple[int, ...]:
    return tuple(tasm.assemble(mutant_source(name), include_base=REPO_ROOT))


def test_p10_every_mutant_builds_with_its_expected_hit_count():
    base = _fw_words()
    seen = {base}
    for name in MUTANTS:
        words = mutant_words(name)             # asserts the hit counts
        assert words != base, f"{name} assembles to the unmutated image"
        assert words not in seen, f"{name} is identical to another mutant"
        seen.add(words)
    assert len(mutant_words("MUT_SLOW")) == len(base) + 4
    for name in set(MUTANTS) - {"MUT_SLOW"}:
        assert len(mutant_words(name)) == len(base), name


P10_CASES = [(+200, 0.3, 0), (-200, 0.8, 1)]


@pytest.mark.parametrize("ppm,phase,parity", P10_CASES, ids=lambda v: str(v))
@pytest.mark.parametrize("name", BEHAVIOURAL_MUTANTS)
def test_p10_behavioural_mutant_is_killed(name, ppm, phase, parity):
    """1518 bytes at the +-200 ppm limit through each mutant: it must not
    receive the frame correctly (SPEC 9.6). The printed line says by what."""
    L = 1518
    frame = _frame(L)
    r = Rig(mutant_words(name)).send(frame, parity=parity, label=f"P10 {name} {ppm:+d}ppm ph{phase} par{parity}",
                                     L=L, ppm=ppm, phase=phase)
    probs = ok_problems(r, frame[8:-4], L, ppm)
    print(f"P10 {name} {ppm:+d} ppm phase {phase} parity {parity}: "
          f"{'KILLED by ' + ', '.join(probs) if probs else 'SURVIVED'}; events={_evs(r)} S_RXLEN={r.rxlen} S_RXSLEW={r.slew:+d}")
    assert r.events != [EVT_FRAME_OK], f"{name} still receives the frame (events): {r}"
    assert probs, f"{name} survived: {r}"


def test_p10_control_untracked_mutant_is_ok_at_zero_ppm():
    """MUT_UNTRACKED is the receiver with its trim disabled: at exactly the
    DUT's clock there is nothing to track, so it must still be [OK] -- the
    mutant is dead at +-200 ppm because of the tracking, not because it is
    broken (SPEC 9.4 P10 control)."""
    L, ppm, phase = 1518, 0, 0.5
    frame = _frame(L)
    r = Rig(mutant_words("MUT_UNTRACKED")).send(frame, parity=0, label="P10 control MUT_UNTRACKED 0ppm ph0.5 par0",
                                                L=L, ppm=ppm, phase=phase)
    _report(r)
    check_ok(r, frame[8:-4], L, ppm)


def test_p10_mut_sper_at_start_is_killed_by_the_p6_white_box_check():
    """SPER written once in rx_start instead of every frame: the trim in force
    at the end of a frame is then never undone, so the P6 white-box check
    (SER1's period is 0x500 when thread 1 waits) fails -- on the same
    four-frame sequence the real firmware passes."""
    seq = _p6_sequence(mutant_words("MUT_SPER_AT_START"), P6_TRIM_SEQUENCE)
    periods = [r.period for _, r in seq]
    print(f"P10 MUT_SPER_AT_START: SER1 period while waiting after each frame: {[hex(p) for p in periods]}; "
          f"events {[_evs(r) for _, r in seq]}")
    assert any(p != SPER_NOMINAL for p in periods), f"not killed: {[hex(p) for p in periods]}"


# ---------------------------------------------------------------------------
# Slow sweeps (S1-S5): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------

def run_case(L, ppm, phase, parity, *, frame=None, words=None, **kw) -> tuple[Result, list[str]]:
    """One frame on a fresh machine (so the slot parity is exactly `parity`
    and no earlier frame can disturb it) and its list of failed OK checks."""
    frame = _frame(L) if frame is None else frame
    r = Rig(words).send(frame, parity=parity, label=f"L={L} {ppm:+g}ppm ph{phase} par{parity}",
                        L=L, ppm=ppm, phase=phase, **kw)
    return r, ok_problems(r, frame[8:-4], L, ppm)


def sweep(label: str, cases) -> list[str]:
    """Run `cases` (dicts of run_case's arguments), print one summary line and
    return the failures, each with the full diagnostic line."""
    t0 = time.perf_counter()
    fails, n = [], 0
    for c in cases:
        r, probs = run_case(**c)
        n += 1
        if probs:
            fails.append(f"{', '.join(probs)}: {r}")
    print(f"{label}: {n - len(fails)}/{n} OK in {time.perf_counter() - t0:.1f}s")
    return fails


def assert_sweep(label: str, cases) -> None:
    fails = sweep(label, cases)
    assert not fails, f"{label}: {len(fails)} failures:\n" + "\n".join(fails[:8])


def print_sweep(label: str, cases) -> None:
    """Informational: print the failures, never fail the test."""
    fails = sweep(label, cases)
    for f in fails[:4]:
        print(f"  {f}")


PHASES8 = [k / 8 for k in range(8)]


# --- S1: length x ppm x phase x parity ---------------------------------------

S1_LENGTHS = (64, 67, 300, 1518)
S1_PPM = tuple(range(-700, 501, 100))
S1_PRINTED_PPM = (+600, +700, -800)


def _s1_cases(L, ppm):
    return [dict(L=L, ppm=ppm, phase=ph, parity=par) for ph in PHASES8 for par in (0, 1)]


@pytest.mark.slow
@pytest.mark.parametrize("L", S1_LENGTHS)
@pytest.mark.parametrize("ppm", S1_PPM)
def test_s1_grid(L, ppm):
    """Every length class x every 100 ppm from -700 to +500 x the 8 phases x
    both slot parities is received (the model's range is -780/+605)."""
    assert_sweep(f"S1 L={L} {ppm:+d}ppm", _s1_cases(L, ppm))


@pytest.mark.slow
@pytest.mark.parametrize("ppm", S1_PRINTED_PPM)
def test_s1_beyond_the_asserted_range_is_printed(ppm):
    """+600 and +700 are at / past the model's edge (margin 0.01 at +600) and
    -800 is past -780: the pass counts are printed, not asserted."""
    for L in S1_LENGTHS:
        print_sweep(f"S1 (printed) L={L} {ppm:+d}ppm", _s1_cases(L, ppm))


# --- S2: payload patterns at 1518 bytes --------------------------------------

S2_PATTERNS = {
    "00": lambda n: bytes(n), "FF": lambda n: b"\xff" * n, "55": lambda n: b"\x55" * n,
    "AA": lambda n: b"\xaa" * n, "0F": lambda n: b"\x0f" * n, "F0": lambda n: b"\xf0" * n,
    "01": lambda n: b"\x01" * n, "80": lambda n: b"\x80" * n, "03": lambda n: b"\x03" * n,
    "counter": lambda n: bytes(i & 0xFF for i in range(n)),
    "random": lambda n: random.Random(2).randbytes(n),
}
S2_PPM = (-500, -200, 0, 200, 500)
S2_PHASES = (0.1, 0.35, 0.6, 0.85)          # parity alternates with the phase index


def _s2_frame(name: str) -> bytes:
    return build_udp_frame(S2_PATTERNS[name](1518 - 46))


@pytest.mark.slow
@pytest.mark.parametrize("name", list(S2_PATTERNS))
def test_s2_payload_patterns(name):
    """1518 bytes of each pattern (which starve the detector of one or other
    edge type in different ways) x 5 ppm x 4 phases."""
    frame = _s2_frame(name)
    cases = [dict(L=1518, ppm=ppm, phase=ph, parity=i & 1, frame=frame)
             for ppm in S2_PPM for i, ph in enumerate(S2_PHASES)]
    assert_sweep(f"S2 payload {name}", cases)


# --- S3: DCD, jitter and a 2/3-split sender ----------------------------------

def _s3_cases(ppm, **kw):
    out = []
    for k, ph in enumerate(PHASES8):
        kk = dict(kw)
        if "jitter_cycles" in kk:
            kk["rng"] = random.Random(1000 * (ppm + 1000) + k)         # seeded, per case
        out.append(dict(L=1518, ppm=ppm, phase=ph, parity=k & 1, **kk))
    return out


S3_ASSERTED = {
    "dcd+0.2": dict(dcd_cycles=+0.2),
    "dcd-0.2": dict(dcd_cycles=-0.2),
    "jitter0.1": dict(jitter_cycles=0.1),
    "first_half0.4": dict(first_half=0.4),
}


@pytest.mark.slow
@pytest.mark.parametrize("name", list(S3_ASSERTED))
def test_s3_impairments_at_plus_minus_200ppm(name):
    """1518 bytes at +-200 ppm x 8 phases with +-0.2 cycle duty-cycle
    distortion on the falling edges, 0.1 cycle of seeded edge jitter, or a
    TEMPO-style 2/3 split (model margin >= 0.17)."""
    for ppm in (-200, +200):
        assert_sweep(f"S3 {name} {ppm:+d}ppm", _s3_cases(ppm, **S3_ASSERTED[name]))


@pytest.mark.slow
@pytest.mark.parametrize("ppm", [-400, +400])
def test_s3_two_thirds_split_at_plus_minus_400ppm(ppm):
    assert_sweep(f"S3 first_half0.4 {ppm:+d}ppm", _s3_cases(ppm, first_half=0.4))


@pytest.mark.slow
def test_s3_beyond_the_model_margin_is_printed():
    """Jitter 0.2 cycle at +-200 ppm and +-0.2 DCD at +-400 ppm: the model
    loses some phases there, so the pass counts are printed, not asserted."""
    for ppm in (-200, +200):
        print_sweep(f"S3 (printed) jitter0.2 {ppm:+d}ppm", _s3_cases(ppm, jitter_cycles=0.2))
    for ppm in (-400, +400):
        for dcd in (-0.2, +0.2):
            print_sweep(f"S3 (printed) dcd{dcd:+g} {ppm:+d}ppm", _s3_cases(ppm, dcd_cycles=dcd))


# --- S4: seeded random frames -------------------------------------------------

S4_SEED, S4_COUNT, S4_CHUNKS = 2026, 200, 10


def s4_cases(count: int = S4_COUNT, seed: int = S4_SEED) -> list[dict]:
    """`count` random cases from one seeded generator: L uniform in 64..1518,
    ppm uniform in +-500, a random phase, slot parity and payload."""
    rng = random.Random(seed)
    cases = []
    for i in range(count):
        L = rng.randint(64, 1518)
        ppm = round(rng.uniform(-500, 500), 1)
        phase = rng.randrange(10000) / 10000
        parity = rng.randint(0, 1)
        cases.append(dict(i=i, L=L, ppm=ppm, phase=phase, parity=parity, payload_seed=rng.randrange(1 << 32)))
    return cases


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(S4_CHUNKS))
def test_s4_random_frames(chunk):
    """200 seeded random frames (seed 2026), run as 10 chunks of 20: every
    one [OK] with the exact S_RXLEN and a slew within tolerance."""
    cases = []
    for c in s4_cases()[chunk::S4_CHUNKS]:
        L = c["L"]
        cases.append(dict(L=L, ppm=c["ppm"], phase=c["phase"], parity=c["parity"],
                          frame=frame_with_length(L, seed=c["payload_seed"])))
    assert_sweep(f"S4 chunk {chunk}", cases)


# --- S5: the previous firmware's ppm map ---------------------------------------

S5_PPM = (-600, -450, -300, -250, -200, +200, +300, +400, +450, +500, +600)


def s5_row(ppm: float, phases=PHASES8, parities=(0, 1)) -> tuple[int, int]:
    """(old firmware failures, new firmware failures) for the 72-byte
    reference frame at `ppm` over the given phases and slot parities. The
    old one "fails" without an [OK] event, the new one without the standard
    OK assertions."""
    frame = build_reference_frame()
    body = frame[8:-4]
    old_fail = new_fail = 0
    for ph in phases:
        for par in parities:
            old = Rig(_v0_words()).send(frame, parity=par, label="S5 v0", L=64, ppm=ppm, phase=ph)
            old_fail += old.events != [EVT_FRAME_OK]
            new = Rig().send(frame, parity=par, label="S5 new", L=64, ppm=ppm, phase=ph)
            new_fail += bool(ok_problems(new, body, 64, ppm))
    return old_fail, new_fail


@pytest.mark.slow
def test_s5_old_firmware_ppm_map_on_the_reference_frame():
    """SPEC 9.7 on the ISS: the 72-byte reference frame over 8 phases x 2
    parities per ppm, the previous firmware and the new one. Asserted: the
    old one fails every case at -600 and none at +-200, the new one none at
    +-200; the other rows are printed (the model: new fails 0 everywhere,
    old fails 12/16 at -450 down to 2/16 at -250 and +400, 10/16 at +600)."""
    rows = {ppm: s5_row(ppm) for ppm in S5_PPM}
    print("S5 ppm : v0 fails / new fails (of 16)")
    for ppm, (o, n) in rows.items():
        print(f"S5 {ppm:+5d} : {o:2d} / {n:2d}")
    assert rows[-600][0] == 16, f"v0 at -600: {rows[-600]}"
    assert rows[-200][0] == 0 and rows[+200][0] == 0, f"v0 at +-200: {rows[-200]} {rows[+200]}"
    assert rows[-200][1] == 0 and rows[+200][1] == 0, f"new at +-200: {rows[-200]} {rows[+200]}"


# ---------------------------------------------------------------------------
# The slow sets are well formed (cheap: no simulation)
# ---------------------------------------------------------------------------

def test_slow_sets_are_well_formed():
    """A typo in a slow sweep would otherwise only show when someone next
    runs --runslow: check the inputs of S1-S4 here, on every push, without
    simulating (the schedules are built exactly as the sender builds them)."""
    # S1/S5: phases are valid and the grids are what SPEC 9.5 lists
    assert len(S1_PPM) == 13 and S1_PPM[0] == -700 and S1_PPM[-1] == +500
    assert all(0 <= p < 1 for p in PHASES8) and len(PHASES8) == 8
    # S2: every pattern is a valid 1518-byte frame (valid FCS, the right length)
    assert len(S2_PATTERNS) == 11
    for name in S2_PATTERNS:
        f = _s2_frame(name)
        assert len(f) == 1518 + 8 and zlib.crc32(f[8:-4]) == _wire_fcs(f), name
    # S3: each impairment is accepted by the sender and changes its schedule
    data = _frame(64)[:40]
    plain = manchester_edge_schedule(data, ppm=+200, phase=0.375)
    for name, kw in S3_ASSERTED.items():
        c = _s3_cases(+200, **kw)[3]
        assert c["phase"] == 0.375 and c["ppm"] == +200
        sched = manchester_edge_schedule(data, ppm=c["ppm"], phase=c["phase"],
                                         **{k: v for k, v in c.items() if k in ("first_half", "dcd_cycles", "jitter_cycles", "rng")})
        assert sched != plain, name
    # S4: the generator is seeded (reproducible), in range, and 200 long
    cases = s4_cases()
    assert cases == s4_cases() and len(cases) == S4_COUNT
    assert all(64 <= c["L"] <= 1518 and abs(c["ppm"]) <= 500 and 0 <= c["phase"] < 1 and c["parity"] in (0, 1)
               for c in cases)
    assert len({c["L"] for c in cases}) > 100
    assert sorted(c["i"] for k in range(S4_CHUNKS) for c in cases[k::S4_CHUNKS]) == list(range(S4_COUNT))
    for c in cases[:3]:
        f = frame_with_length(c["L"], seed=c["payload_seed"])
        assert len(f) == c["L"] + 8 and zlib.crc32(f[8:-4]) == _wire_fcs(f)


def test_slow_sweep_helpers_run_on_a_minimum_frame():
    """The helpers the slow sweeps share (`run_case`, `sweep`, and the sender
    options S3 passes through: DCD, seeded jitter, the 2/3 split; a prebuilt
    frame as in S2/S4; `s5_row`) run end to end on 64-byte frames, so a
    plumbing error shows on every push instead of in the next --runslow."""
    ph = 0.3
    cases = [
        dict(L=64, ppm=0, phase=ph, parity=0),
        dict(L=64, ppm=+200, phase=ph, parity=1, dcd_cycles=+0.2),
        dict(L=64, ppm=-200, phase=ph, parity=0, jitter_cycles=0.1, rng=random.Random(7)),
        dict(L=64, ppm=+200, phase=ph, parity=1, first_half=0.4),
        dict(L=64, ppm=-200, phase=ph, parity=0, frame=frame_with_length(64, seed=99)),
    ]
    assert sweep("sweep helper smoke", cases) == []
    assert s5_row(-600, phases=[0.5], parities=(0,)) == (1, 0)
