"""Self-tests for the 10BASE-T peer model (tempo_tb/models/eth10.py), using
FakePinBus (no cocotb, no RTL) -- see test/README.md and
test/tempo_tb/tests/fake_pins.py's docstring. These validate the model
itself (docs/spec/VERIFICATION.md: an independent peer model needs its own
tests), independent of any TEMPO firmware or RTL.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import struct
import zlib
from fractions import Fraction

import pytest

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.eth10 import (
    DEFAULT_PAYLOAD,
    Eth10FcsError,
    Eth10FramingError,
    LinkIntegrityReference,
    NlpDriver,
    _bits_to_bytes,
    _decode_manchester,
    build_ethernet_frame,
    build_reference_frame,
    build_udp_frame,
    checksum16,
    drive_manchester_frame,
    frame_with_length,
    manchester_edge_schedule,
)
from tempo_tb.models.eth10 import Eth10Monitor

TD_PLUS, TD_MINUS = 10, 11

# ---------------------------------------------------------------------------
# build_reference_frame / checksum16
# ---------------------------------------------------------------------------

def test_reference_frame_matches_known_values():
    """Cross-checked against a from-scratch computation and zlib.crc32
    (docs for fw/examples/eth10_tx.s state the same three numbers)."""
    frame = build_reference_frame()
    assert len(frame) == 72
    assert frame[0:7] == bytes([0x55]) * 7
    assert frame[7] == 0xD5
    assert frame[8:14] == bytes([0xFF] * 6)
    assert frame[14:20] == bytes([0x02, 0x54, 0x45, 0x4D, 0x50, 0x4F])
    assert frame[20:22] == bytes([0x08, 0x00])
    ip_cksum = struct.unpack_from(">H", frame, 22 + 10)[0]
    assert ip_cksum == 0x9097, hex(ip_cksum)
    udp_cksum = struct.unpack_from(">H", frame, 42 + 6)[0]
    assert udp_cksum == 0x6584, hex(udp_cksum)
    fcs = struct.unpack_from("<I", frame, 68)[0]
    assert fcs == 0x38EF3C94, hex(fcs)
    assert frame[68:72] == bytes([0x94, 0x3C, 0xEF, 0x38])
    # checksum16 over a header/segment that includes its own valid checksum
    # field folds to 0 -- this is the verification method the monitor uses.
    assert checksum16(frame[22:42]) == 0
    pseudo = frame[34:38] + frame[38:42] + bytes([0, 17]) + struct.pack(">H", 26)
    assert checksum16(pseudo + frame[42:68]) == 0
    assert zlib.crc32(frame[8:68]) & 0xFFFFFFFF == fcs


def test_reference_frame_rejects_wrong_payload_length():
    import pytest
    with pytest.raises(ValueError):
        build_reference_frame(b"too short")


# ---------------------------------------------------------------------------
# Eth10Monitor: Manchester frame decode
# ---------------------------------------------------------------------------

async def _tx_manchester(pins, td_plus, td_minus, data: bytes, bit_cycles: int, idle_level: int = 0) -> None:
    """A from-scratch Manchester+differential transmitter (not derived from
    eth10_tx.s or the ISS): per ISA.md 4.7, "at T_k the output takes ~bit,
    ...takes bit at mid-bit" -- first half of each bit shows the bit's
    complement, second half (the mid-bit transition) shows the bit itself,
    LSB-first per byte (802.3's own transmission order). `idle_level` must
    equal ~bit0 for the very first mid-transition to be the stream's first
    edge (true for any real frame: the preamble's first bit is always 1) --
    which is exactly what a real 10BASE-T transmitter's own idle level is
    chosen to match (ISA.md/ARCH.md's own note on this)."""
    half = bit_cycles // 2

    def set_diff(level: int) -> None:
        pins.set_input(td_plus, level)
        pins.set_input(td_minus, 1 - level)

    pins.set_input(td_plus, idle_level)
    pins.set_input(td_minus, idle_level)   # true idle: both pins alike, not complementary
    for _ in range(bit_cycles):
        await pins.wait_cycle()
    for byte in data:
        for k in range(8):
            bit = (byte >> k) & 1
            set_diff(1 - bit)
            for _ in range(half):
                await pins.wait_cycle()
            set_diff(bit)
            for _ in range(half):
                await pins.wait_cycle()
    pins.set_input(td_plus, 0)
    pins.set_input(td_minus, 0)


def _margin(nbytes: int, bit_cycles: int, extra: int = 200) -> int:
    return nbytes * 8 * bit_cycles + extra


async def _decode_frame(data: bytes, bit_cycles: int = 10):
    pins = FakePinBus()
    monitor = Eth10Monitor(pins, TD_PLUS, TD_MINUS, bit_cycles=bit_cycles, tol_cycles=bit_cycles * 0.3)
    mon_task = asyncio.create_task(monitor.run())
    await pins.run_cycles(bit_cycles)  # a clean idle period before anything is sent
    try:
        await run_with_clock(
            pins,
            _tx_manchester(pins, TD_PLUS, TD_MINUS, data, bit_cycles),
            _margin(len(data), bit_cycles),
        )
        await pins.run_cycles(bit_cycles * 3)  # let the monitor's settle window close
    finally:
        mon_task.cancel()
    return monitor


def test_monitor_decodes_reference_frame():
    frame = build_reference_frame()
    monitor = asyncio.run(_decode_frame(frame))
    assert monitor.errors == [], monitor.errors
    assert len(monitor.frames) == 1
    rec = monitor.frames[0]
    assert rec["ok"] is True
    assert rec["nbits"] == 576
    assert rec["dst"] == bytes([0xFF] * 6)
    assert rec["src"] == bytes([0x02, 0x54, 0x45, 0x4D, 0x50, 0x4F])
    assert rec["payload"] == b"Hello from TEMPO!\n"
    assert rec["fcs_rx"] == 0x38EF3C94
    assert rec["fcs_calc"] == 0x38EF3C94
    assert rec["ip_checksum_ok"] and rec["udp_checksum_ok"]


def test_monitor_rejects_corrupted_fcs():
    frame = bytearray(build_reference_frame())
    frame[68] ^= 0x01  # flip one bit of the FCS -- the negative test firmware exercises
    monitor = asyncio.run(_decode_frame(bytes(frame)))
    assert len(monitor.frames) == 1
    assert monitor.frames[0]["ok"] is False
    assert any(isinstance(e, Eth10FcsError) for e in monitor.errors)


def test_monitor_rejects_bad_ip_checksum():
    """Mirrors test_monitor_rejects_corrupted_fcs, but for the IPv4 header
    checksum path: flip one bit of the checksum field itself and recompute
    the FCS over the corrupted body, so the FCS check still passes and only
    the IP-checksum check can fire."""
    frame = bytearray(build_reference_frame())
    frame[22 + 10] ^= 0x01                          # flip a bit of the IP header checksum
    fcs = zlib.crc32(bytes(frame[8:68])) & 0xFFFFFFFF
    frame[68:72] = struct.pack("<I", fcs)
    monitor = asyncio.run(_decode_frame(bytes(frame)))
    assert len(monitor.frames) == 1
    rec = monitor.frames[0]
    assert rec["ok"] is False
    assert rec["ip_checksum_ok"] is False
    assert rec["fcs_rx"] == rec["fcs_calc"]          # isolates the IP-checksum check
    assert any(
        isinstance(e, Eth10FramingError) and "bad IPv4 header checksum" in str(e)
        for e in monitor.errors
    ), monitor.errors


def test_monitor_rejects_bad_udp_checksum():
    """Mirrors test_monitor_rejects_corrupted_fcs, but for the UDP checksum
    path: flip one bit of the checksum field itself and recompute the FCS
    over the corrupted body, so the FCS (and IP) checks still pass and only
    the UDP-checksum check can fire."""
    frame = bytearray(build_reference_frame())
    frame[42 + 6] ^= 0x01                           # flip a bit of the UDP checksum
    fcs = zlib.crc32(bytes(frame[8:68])) & 0xFFFFFFFF
    frame[68:72] = struct.pack("<I", fcs)
    monitor = asyncio.run(_decode_frame(bytes(frame)))
    assert len(monitor.frames) == 1
    rec = monitor.frames[0]
    assert rec["ok"] is False
    assert rec["ip_checksum_ok"] is True
    assert rec["udp_checksum_ok"] is False
    assert rec["fcs_rx"] == rec["fcs_calc"]          # isolates the UDP-checksum check
    assert any(
        isinstance(e, Eth10FramingError) and "bad UDP checksum" in str(e)
        for e in monitor.errors
    ), monitor.errors


def test_monitor_rejects_bad_preamble():
    frame = bytearray(build_reference_frame())
    frame[3] = 0x11  # corrupt a preamble byte
    monitor = asyncio.run(_decode_frame(bytes(frame)))
    assert len(monitor.frames) == 1
    assert monitor.frames[0]["ok"] is False
    assert any(isinstance(e, Eth10FramingError) for e in monitor.errors)


def test_tp_idle_width_cycles_measures_last_edge_gap():
    """tp_idle_width_cycles() is the raw gap between the last two recorded
    edges -- TP_IDL's plateau rise and its fall to 0 V -- independent of
    frame content or bit count. This is the exact defect the fw-eth10
    review found uncovered: eth10_tx.s's committed test only decodes the
    72 fixed frame bytes (`raw`/`nbits` above), and the Manchester decoder
    stops at the first missing mid-transition -- i.e. at the *end* of real
    frame content, before TP_IDL even begins -- so it cannot see the
    plateau's shape at all, regardless of frame correctness."""
    monitor = Eth10Monitor(FakePinBus(), TD_PLUS, TD_MINUS, bit_cycles=5.0, tol_cycles=1.5)
    good_rec = {"start_cycle": 0, "edges": [(100, 1), (105, -1), (110, 1), (128, 0)]}
    assert monitor.tp_idle_width_cycles(good_rec) == 18

    # A regression that collapses TP_IDL back to a ~1-cycle plateau (the
    # exact defect this fix closes: eth10_tx.s computing the frame's end
    # from a stale t0-relative guess instead of polling SSTAT for the real
    # end of transmission) must be caught, not silently missed.
    bad_rec = {"start_cycle": 0, "edges": [(100, 1), (105, -1), (110, 1), (111, 0)]}
    assert monitor.tp_idle_width_cycles(bad_rec) == 1

    # No explicit rec: defaults to the most recently decoded frame.
    monitor.frames.append(good_rec)
    assert monitor.tp_idle_width_cycles() == 18


def test_tp_idle_width_cycles_rejects_too_few_edges():
    import pytest
    monitor = Eth10Monitor(FakePinBus(), TD_PLUS, TD_MINUS, bit_cycles=5.0, tol_cycles=1.5)
    rec = {"start_cycle": 0, "edges": [(100, 1)]}
    with pytest.raises(Eth10FramingError):
        monitor.tp_idle_width_cycles(rec)


def test_monitor_tolerates_jitter_within_bound():
    """A small, evenly-applied stretch of the bit period (well inside the
    monitor's tolerance window) still decodes cleanly -- the self-clocking
    decoder re-derives each bit's window from the *actual* first edge and a
    per-bit step, so it does not need the nominal bit_cycles to be exact,
    only close enough that tol_cycles covers one bit's worth of drift."""
    frame = build_reference_frame()
    monitor = asyncio.run(_decode_frame(frame, bit_cycles=20))
    assert monitor.frames[0]["ok"] is True


# ---------------------------------------------------------------------------
# NlpDriver + Eth10Monitor: link pulse width/interval
# ---------------------------------------------------------------------------

def test_monitor_measures_nlp_width_and_interval():
    async def main():
        pins = FakePinBus()
        monitor = Eth10Monitor(pins, TD_PLUS, TD_MINUS, bit_cycles=10, tol_cycles=3)
        driver = NlpDriver(pins, TD_PLUS, width=5, period=200)
        # NlpDriver only drives one (single-ended) pin; the monitor reads a
        # TD+/TD- pair, so pin TD_MINUS is tied low (true 10BASE-T pulses
        # are single-ended relative to a differential baseline of 0).
        pins.set_input(TD_MINUS, 0)
        mon_task = asyncio.create_task(monitor.run())
        await run_with_clock(pins, driver.run(count=4), 4 * 200 + 50)
        await pins.run_cycles(30)
        mon_task.cancel()
        return monitor

    monitor = asyncio.run(main())
    assert len(monitor.nlps) == 4, monitor.nlps
    assert monitor.nlp_widths() == [5, 5, 5, 5]
    assert monitor.nlp_intervals() == [200, 200, 200]


# ---------------------------------------------------------------------------
# LinkIntegrityReference (simplified IEEE 802.3 Figure 14-6, 14.2.1.7)
# ---------------------------------------------------------------------------

def _lir(lc_max=4, tmin=8, tmax=24, loss=100):
    return LinkIntegrityReference(link_test_min=tmin, link_test_max=tmax, lc_max=lc_max, link_loss=loss)


def test_link_comes_up_after_lc_max_good_pulses():
    lir = _lir()
    for i, t in enumerate([0, 16, 32, 48]):
        lir.observe(t, "pulse")
        if i < 3:
            assert not lir.up
    assert lir.up
    assert lir.up_history == [(48, True)]


def test_link_stays_down_if_a_pulse_is_too_close():
    lir = _lir()
    lir.observe(0, "pulse")
    lir.observe(16, "pulse")
    lir.observe(20, "pulse")   # gap 4 < link_test_min=8: restarts the count
    lir.observe(36, "pulse")
    lir.observe(52, "pulse")
    assert not lir.up   # only 3 consecutive good-spaced pulses since the restart


def test_link_drops_after_silence():
    lir = _lir()
    for t in (0, 16, 32, 48):
        lir.observe(t, "pulse")
    assert lir.up
    lir.expire(148)   # 100 cycles of silence since the last pulse (link_loss=100)
    assert not lir.up
    assert lir.up_history[-1] == (148, False)


def test_frame_while_down_brings_link_up_immediately():
    lir = _lir()
    lir.observe(1000, "frame")
    assert lir.up
    assert lir.up_history == [(1000, True)]


# ---------------------------------------------------------------------------
# Independently clocked Manchester transmitter (SPEC 8, 9.1):
# manchester_edge_schedule / drive_manchester_frame(ppm=...) and the frame
# builders. The receiver firmware's clock recovery (eth10_rx.s thread 1) is
# only as well tested as the sender that stresses it, so this model has its
# own pure-Python tests, independent of any firmware, ISS or RTL.
# ---------------------------------------------------------------------------

RXD_PIN = 20
# sha256(repr(calls))[:16] of the legacy driver's trace for the reference
# frame, captured from the driver as it was before the independent-clock API
# was added (task T0): every set_input() as (n, level), n = wait_cycle() calls
# so far.
LEGACY_TRACE_DIGEST = "e24fc3f5171c6a9c"


class _RecordingBus:
    """A `pinbus` that counts its own wait_cycle() calls and records every
    set_input() as (n, level). It deliberately has no `.cycle` attribute: the
    driver must count local wait_cycle() calls (so PinBus, FakePinBus and the
    ISS bus all behave alike), and this bus proves it by not offering one."""

    def __init__(self) -> None:
        self.n = 0
        self.calls: list[tuple[int, int]] = []

    def set_input(self, pin: int, value: int) -> None:
        assert pin == RXD_PIN, pin
        self.calls.append((self.n, value))

    async def wait_cycle(self) -> None:
        self.n += 1


def _drive(frame: bytes, **kw) -> list[tuple[int, int]]:
    bus = _RecordingBus()
    asyncio.run(drive_manchester_frame(bus, RXD_PIN, frame, **kw))
    return bus.calls


def _changes(entries, idle: int = 0) -> list[tuple[int, int]]:
    """`entries` reduced to the actual level changes, after the line sits at
    `idle` from cycle 0."""
    out = [(0, idle)]
    for n, level in entries:
        if level != out[-1][1]:
            out.append((n, level))
    return out


def test_legacy_driver_trace_is_unchanged():
    """SPEC 8.4: adding the independent-clock keywords must leave the default
    trace -- what test_fw_eth10_rx_frame and every legacy caller sees --
    byte-identical."""
    frame = build_reference_frame()
    calls = _drive(frame)
    assert len(calls) == 1158
    assert calls[-1] == (2885, 0)
    assert hashlib.sha256(repr(calls).encode()).hexdigest()[:16] == LEGACY_TRACE_DIGEST
    # keywords left at their defaults are not "independent-clock options"
    assert _drive(frame, first_half=0.5, jitter_cycles=0.0, dcd_cycles=0.0, tp_idl_cycles=0.0) == calls
    assert _drive(frame, bit_cycles=5.0, idle_level=0) == calls


@pytest.mark.parametrize("kw", [
    {"phase": 0.5}, {"first_half": 0.4}, {"jitter_cycles": 0.1}, {"dcd_cycles": 0.1},
    {"tp_idl_cycles": 10.0}, {"rng": random.Random(1)},
])
def test_independent_clock_options_need_ppm(kw):
    """Without ppm= the call would silently fall back to the legacy waveform
    and ignore the option: refuse instead."""
    with pytest.raises(ValueError, match="independent-clock options need ppm"):
        asyncio.run(drive_manchester_frame(_RecordingBus(), RXD_PIN, b"\x55", **kw))


# A frame plus a spread of byte values, so both level polarities and every
# neighbouring-bit pattern occur; tails end on a 0 bit and on a 1 bit.
_BODY = build_reference_frame() + bytes(range(0, 256, 7))
_TAILS = (b"\x38", b"\x80")                  # last bit (MSB) 0 / 1


def _expected_edges(data: bytes, ppm: int, phase: Fraction, idle: int = 0):
    """The (real time, level) of every level change of an independently
    clocked sender, written separately from the model under test: half-cell
    by half-cell with integer ppm arithmetic. Returns (edges, t_end)."""
    period = Fraction(5 * (1_000_000 + ppm), 1_000_000)
    origin = 5 + phase
    halves = []
    for i, bit in enumerate(b >> k & 1 for b in data for k in range(8)):
        halves.append((origin + i * period, 1 - bit))
        halves.append((origin + i * period + period / 2, bit))
    t_end = origin + 8 * len(data) * period
    halves.append((t_end, idle))
    edges, level = [], idle
    for x, lvl in halves:
        if lvl != level:
            edges.append((x, lvl))
            level = lvl
    return edges, t_end


@pytest.mark.parametrize("ppm", [-200, 0, 200])
@pytest.mark.parametrize("phase_num", [0, 3, 9])         # phase 0, 0.3, 0.9
@pytest.mark.parametrize("tail", _TAILS)
def test_edge_schedule_follows_the_exact_edge_rule(ppm, phase_num, tail):
    """Every entry is a real edge at DUT cycle n with n-1 < x <= n (the first
    cycle at or after the true time x); cycles strictly increase; levels
    alternate; the last entry is the frame end at idle."""
    data = _BODY + tail
    schedule = manchester_edge_schedule(data, 5.0, ppm=ppm, phase=phase_num / 10)
    edges, t_end = _expected_edges(data, ppm, Fraction(phase_num, 10))
    assert schedule[0] == (0, 0)
    body = schedule[1:1 + len(edges)]
    assert len(body) == len(edges)
    for (n, level), (x, want) in zip(body, edges):
        assert level == want
        assert n - 1 < x <= n, (n, float(x))
    ns = [n for n, _ in schedule]
    assert all(b > a for a, b in zip(ns, ns[1:])), "cycles must strictly increase"
    levels = [lvl for _, lvl in schedule[:1 + len(edges)]]
    assert all(a != b for a, b in zip(levels, levels[1:])), "levels must alternate"
    # the frame-end entry sets idle at ceil(t_end): a real fall (last bit 1)
    # or a repeat of the level the line already has (last bit 0)
    n_end, lvl_end = schedule[-1]
    assert lvl_end == 0 and n_end - 1 < t_end <= n_end
    assert len(schedule) == 1 + len(edges) + (1 if tail == b"\x38" else 0)


@pytest.mark.parametrize("ppm", [-200, 0, 200])
def test_ppm_scales_the_bit_period_over_a_long_frame(ppm):
    """ppm > 0 is a *slower* sender: over a 1518-byte frame the first and the
    last mid-bit edge are (nbits-1) bit periods apart to within one cycle."""
    data = frame_with_length(1518)
    nbits = 8 * len(data)
    period = 5 * (1 + ppm / 1e6)
    schedule = manchester_edge_schedule(data, 5.0, ppm=ppm, phase=0.25)
    first_mid = schedule[1][0]               # idle 0, first bit 1: the first edge is its mid-bit rise
    last_mid = schedule[-2][0]               # entry -1 is the frame end; -2 the last bit's mid edge
    assert abs((last_mid - first_mid) - (nbits - 1) * period) < 1.0
    assert abs((schedule[-1][0] - first_mid) - (nbits - 0.5) * period) < 1.5


def test_half_split_040_reproduces_the_legacy_level_changes():
    """first_half=0.4 at 5 cycles/bit, ppm=0, phase=0 is the legacy driver's
    2-then-3-cycle split: the same level changes at the same cycles."""
    for frame in (build_reference_frame(), frame_with_length(100, seed=3)):
        legacy = _changes(_drive(frame))
        mine = _changes(manchester_edge_schedule(frame, 5.0, ppm=0.0, phase=0.0, first_half=0.4))
        assert mine == legacy
    # ... and ppm=0 with the default 0.5 is *not* that waveform: a true 2.5/2.5 split
    frame = build_reference_frame()
    assert _changes(manchester_edge_schedule(frame, 5.0, ppm=0.0, phase=0.0)) != _changes(_drive(frame))
    assert _drive(frame, ppm=0.0, phase=0.0) != _drive(frame)


def test_tp_idl_plateau_adds_one_rise_and_one_fall():
    """After a final 0 bit the line is already low at the end of the last
    cell, so TP_IDL adds exactly one rising edge (at t_end) and one falling
    edge tp_idl cycles later; after a final 1 bit it only delays the fall."""
    frame = build_reference_frame()                        # last byte 0x38: last bit 0
    plain = _changes(manchester_edge_schedule(frame, 5.0, ppm=0.0, phase=0.0))
    plat = _changes(manchester_edge_schedule(frame, 5.0, ppm=0.0, phase=0.0, tp_idl_cycles=10))
    assert plat[:len(plain)] == plain
    extra = plat[len(plain):]
    assert extra == [(2885, 1), (2895, 0)]                 # t_end = 5 + 576*5 = 2885
    assert [lvl for _, lvl in extra] == [1, 0]
    assert plat[-1][0] - plat[-2][0] == 10

    ones = frame[:-1] + b"\x80"                            # last bit 1: line high at t_end
    plain1 = _changes(manchester_edge_schedule(ones, 5.0, ppm=0.0, phase=0.0))
    plat1 = _changes(manchester_edge_schedule(ones, 5.0, ppm=0.0, phase=0.0, tp_idl_cycles=10))
    assert plain1[-1] == (2885, 0)
    assert plat1[:-1] == plain1[:-1] and plat1[-1] == (2895, 0)
    # the schedule always ends with an entry that sets idle, at the frame's end
    assert manchester_edge_schedule(frame, 5.0, ppm=0.0, phase=0.0, tp_idl_cycles=10)[-1] == (2895, 0)


def test_dcd_moves_only_falling_edges():
    data = _BODY + b"\x38"
    base = manchester_edge_schedule(data, 5.0, ppm=37.0, phase=0.9)
    dcd = manchester_edge_schedule(data, 5.0, ppm=37.0, phase=0.9, dcd_cycles=0.2)
    assert len(base) == len(dcd)
    moved = 0
    for (n0, l0), (n1, l1) in zip(base, dcd):
        assert l0 == l1
        if l0 == 1:
            assert n1 == n0, "a rising edge must not move"
        else:
            assert n1 - n0 in (0, 1)
            moved += n1 != n0
    assert moved > 0, "phase 0.9 + 0.2 must push some falling edges over a cycle boundary"


@pytest.mark.parametrize("kw, limit", [
    ({}, 1.5),                                  # 5.0 * 0.5 - 1
    ({"ppm": 200000.0}, 2.0),                   # period 6.0: 6.0 * 0.5 - 1
    ({"ppm": -200000.0}, 1.0),                  # period 4.0: 4.0 * 0.5 - 1
    ({"first_half": 0.4}, 1.0),                 # 5.0 * 0.4 - 1 (the 2/3 split)
    ({"first_half": 0.6}, 1.0),                 # min(fh, 1 - fh) is symmetric
])
def test_dcd_at_or_beyond_the_limit_is_rejected(kw, limit):
    """|dcd_cycles| >= period * min(first_half, 1 - first_half) - 1 (the
    shortest gap between edges less one cycle for the quantisation) would
    reorder or merge edges: a ValueError naming the limit, for either sign.
    Just inside it the schedule keeps its edge count and strictly increasing
    cycles, at every sub-cycle phase."""
    for dcd in (limit, -limit, limit + 0.5, -(limit + 0.5), 100.0):
        with pytest.raises(ValueError, match=rf"dcd_cycles.*below {limit:g} cycles"):
            manchester_edge_schedule(_BODY, 5.0, dcd_cycles=dcd, **kw)
    for phase in (0.0, 0.25, 0.5, 0.75, 0.99):
        base = manchester_edge_schedule(_BODY, 5.0, phase=phase, **kw)
        for dcd in (limit - 0.01, -(limit - 0.01)):
            s = manchester_edge_schedule(_BODY, 5.0, phase=phase, dcd_cycles=dcd, **kw)
            assert len(s) == len(base) and [lv for _, lv in s] == [lv for _, lv in base]
            assert all(b > a for (a, _), (b, _) in zip(s, s[1:])), (phase, dcd)


def test_dcd_zero_is_always_accepted_even_with_no_gap_to_spare():
    """The limit applies to an actual impairment: a 2-cycle bit has exactly
    one cycle per half (limit 0) and is still a valid dcd-free schedule."""
    manchester_edge_schedule(b"\xff", 2.0, ppm=0.0, phase=0.0, dcd_cycles=0.0)
    with pytest.raises(ValueError, match="dcd_cycles"):
        manchester_edge_schedule(b"\xff", 2.0, ppm=0.0, phase=0.0, dcd_cycles=0.01)


def test_jitter_is_bounded_and_reproducible_by_seed():
    data = _BODY
    kw = dict(ppm=-120.0, phase=0.37)
    base = manchester_edge_schedule(data, 5.0, **kw)
    a = manchester_edge_schedule(data, 5.0, jitter_cycles=0.1, rng=random.Random(5), **kw)
    b = manchester_edge_schedule(data, 5.0, jitter_cycles=0.1, rng=random.Random(5), **kw)
    c = manchester_edge_schedule(data, 5.0, jitter_cycles=0.1, rng=random.Random(6), **kw)
    assert a == b and a != c
    assert len(a) == len(base)
    assert all(abs(na - nb) <= 1 and la == lb for (na, la), (nb, lb) in zip(a, base))
    # and symmetric: edges move both earlier and later than the clean ones
    assert any(na < nb for (na, _), (nb, _) in zip(a, base))
    assert any(na > nb for (na, _), (nb, _) in zip(a, base))
    # the rng is not consumed (nor a default one needed) when jitter is 0
    rng = random.Random(9)
    state = rng.getstate()
    assert manchester_edge_schedule(data, 5.0, rng=rng, **kw) == base
    assert rng.getstate() == state
    # the driver: ppm + jitter is reproducible from the rng alone, the phase
    # (when not given) drawn from it first
    d1 = _drive(data, ppm=-120.0, jitter_cycles=0.1, rng=random.Random(7))
    d2 = _drive(data, ppm=-120.0, jitter_cycles=0.1, rng=random.Random(7))
    r = random.Random(7)
    phase = r.random()
    assert d1 == d2 == manchester_edge_schedule(data, 5.0, ppm=-120.0, phase=phase, jitter_cycles=0.1, rng=r)


def test_colliding_edges_raise_unless_jittered():
    """A TP_IDL plateau of a quarter cycle puts the fall on the same DUT
    cycle as the end-of-frame rise: an error, since the cycle grid cannot
    show both; with jitter the later edge is moved to the next cycle instead.
    (A large dcd_cycles can no longer cause this: it is rejected up front, see
    test_dcd_at_or_beyond_the_limit_is_rejected.)"""
    kw = dict(ppm=0.0, phase=0.5, tp_idl_cycles=0.25)
    with pytest.raises(ValueError, match="collide"):
        manchester_edge_schedule(b"\x00", 2.0, **kw)
    s = manchester_edge_schedule(b"\x00", 2.0, jitter_cycles=0.01, rng=random.Random(0), **kw)
    assert all(b > a for (a, _), (b, _) in zip(s, s[1:]))


@pytest.mark.parametrize("kw", [
    {"phase": 1.0}, {"phase": -0.1}, {"first_half": 0.0}, {"first_half": 1.0},
    {"bit_cycles": 1.0},                    # a half-bit of 0.5 cycle
    {"first_half": 0.1},                    # a first half of 0.5 cycle
    {"ppm": -250000.0, "bit_cycles": 2.5},  # 2.5 cycles * 0.75 / 2 < 1
    {"idle_level": 2},
])
def test_edge_schedule_validates_its_arguments(kw):
    with pytest.raises(ValueError):
        manchester_edge_schedule(b"\x55", **kw)


def test_driver_replays_the_schedule_on_a_bus_without_cycle():
    """drive_manchester_frame(ppm=...) makes exactly the set_input() calls the
    schedule lists, at the right local wait_cycle() counts, and returns at the
    frame's end."""
    frame = build_reference_frame()
    for ppm, phase in ((0.0, 0.0), (200.0, 0.3), (-200.0, 0.8)):
        want = manchester_edge_schedule(frame, 5.0, ppm=ppm, phase=phase)
        assert _drive(frame, ppm=ppm, phase=phase) == want
        bus = _RecordingBus()
        asyncio.run(drive_manchester_frame(bus, RXD_PIN, frame, ppm=ppm, phase=phase))
        assert bus.n == want[-1][0]
    # a random phase (the default) is drawn from the seeded rng
    assert _drive(frame, ppm=50.0) == _drive(frame, ppm=50.0)
    assert _drive(frame, ppm=50.0) == manchester_edge_schedule(
        frame, 5.0, ppm=50.0, phase=random.Random(0).random())


def test_driver_runs_on_the_fake_pin_bus():
    """The same driver coroutine against the shared FakePinBus clock: it
    finishes, leaves the line at idle, and takes as long as the schedule says."""
    frame = build_reference_frame()

    async def main():
        pins = FakePinBus()
        pins.set_input(RXD_PIN, 0)
        want = manchester_edge_schedule(frame, 5.0, ppm=200.0, phase=0.3)
        await run_with_clock(
            pins, drive_manchester_frame(pins, RXD_PIN, frame, ppm=200.0, phase=0.3),
            want[-1][0] + 10)
        return pins, want

    pins, want = asyncio.run(main())
    assert pins.resolved(RXD_PIN) == 0
    assert pins.cycle >= want[-1][0]


@pytest.mark.parametrize("ppm", [-200, 200])
def test_manchester_decode_recovers_the_bytes_at_plus_minus_200_ppm(ppm):
    """The monitor's self-clocking decoder, given the sender's own bit period
    (B = 5 * (1 + ppm/1e6)), recovers the bytes from the schedule's edges --
    the quantised, independently clocked waveform is a valid Manchester stream."""
    for data in (build_reference_frame(), frame_with_length(1518, seed=1)):
        period = 5 * (1 + ppm / 1e6)
        schedule = manchester_edge_schedule(data, 5.0, ppm=ppm, phase=0.6)
        edges = _changes(schedule)[1:]
        levels = _decode_manchester(edges, period, 1.5)
        assert len(levels) == 8 * len(data)
        assert _bits_to_bytes(levels) == data


# ---------------------------------------------------------------------------
# Frame builders
# ---------------------------------------------------------------------------

PREAMBLE_SFD = bytes([0x55] * 7 + [0xD5])


def _check_fcs(frame: bytes, length: int) -> bytes:
    """`frame` is preamble+SFD, then `length` bytes (FCS included) with a
    valid little-endian CRC-32 over the body; returns the body."""
    assert frame[:8] == PREAMBLE_SFD
    assert len(frame) == length + 8
    body = frame[8:-4]
    assert struct.unpack("<I", frame[-4:])[0] == zlib.crc32(body) & 0xFFFFFFFF
    return body


def _check_udp_checksums(body: bytes) -> bytes:
    """IPv4 header and UDP checksums of an Ethernet II/IPv4/UDP body fold to
    0, the IP total-length and UDP length fields agree, and any padding past
    the datagram is zero. Returns the UDP payload."""
    assert body[12:14] == b"\x08\x00"
    ip_hdr = body[14:34]
    assert checksum16(ip_hdr) == 0
    total = struct.unpack_from(">H", ip_hdr, 2)[0]
    udp_len = struct.unpack_from(">H", body, 38)[0]
    assert total == 20 + udp_len
    assert len(body) == max(60, 14 + total)
    assert body[14 + total:] == bytes(len(body) - 14 - total)
    segment = body[34:34 + udp_len]
    pseudo = ip_hdr[12:16] + ip_hdr[16:20] + bytes([0, ip_hdr[9]]) + struct.pack(">H", udp_len)
    assert checksum16(pseudo + segment) == 0
    return segment[8:]


def test_build_udp_frame_reproduces_the_reference_frame():
    assert build_udp_frame(DEFAULT_PAYLOAD) == build_reference_frame()
    # same bytes whatever the payload length, up to the same builder
    ref = build_reference_frame(b"0123456789abcdefgh")
    assert build_udp_frame(b"0123456789abcdefgh") == ref


@pytest.mark.parametrize("n", [0, 1, 17, 18, 19, 100, 1472, 1473, 1500])
def test_build_udp_frame_any_payload_length(n):
    payload = bytes((i * 37 + 11) & 0xFF for i in range(n))
    frame = build_udp_frame(payload)
    body = _check_fcs(frame, max(60, 42 + n) + 4)
    assert _check_udp_checksums(body) == payload


def test_build_udp_frame_rejects_an_impossible_payload():
    with pytest.raises(ValueError):
        build_udp_frame(bytes(65508))


def test_build_ethernet_frame_adds_preamble_sfd_and_fcs_only():
    body = b"abcdefghij"
    frame = build_ethernet_frame(body)
    assert frame == PREAMBLE_SFD + body + struct.pack("<I", zlib.crc32(body))
    assert build_ethernet_frame(build_reference_frame()[8:68]) == build_reference_frame()


@pytest.mark.parametrize("length", [4, 59, 60, 63, 64, 65, 66, 67, 300, 1518, 1519, 1530])
def test_frame_with_length(length):
    frame = frame_with_length(length)
    body = _check_fcs(frame, length)
    if length >= 64:
        _check_udp_checksums(body)
    # seeded: same seed same frame, another seed another frame (a 4-byte
    # frame is just the FCS of an empty body: nothing to randomise)
    assert frame_with_length(length, seed=0) == frame
    if length > 4:
        assert frame_with_length(length, seed=1) != frame


def test_frame_with_length_of_64_is_a_udp_frame_with_the_reference_layout():
    frame = frame_with_length(64)
    body = _check_fcs(frame, 64)
    assert body[:14] == build_reference_frame()[8:22]
    assert len(_check_udp_checksums(body)) == 18


def test_frame_with_length_rejects_less_than_a_bare_fcs():
    for length in (-1, 0, 3):
        with pytest.raises(ValueError):
            frame_with_length(length)
