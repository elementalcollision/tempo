"""Self-tests for the 10BASE-T peer model (tempo_tb/models/eth10.py), using
FakePinBus (no cocotb, no RTL) -- see test/README.md and
test/tempo_tb/tests/fake_pins.py's docstring. These validate the model
itself (docs/spec/VERIFICATION.md: an independent peer model needs its own
tests), independent of any TEMPO firmware or RTL.
"""

from __future__ import annotations

import asyncio
import struct
import zlib

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.eth10 import (
    Eth10FcsError,
    Eth10FramingError,
    LinkIntegrityReference,
    NlpDriver,
    build_reference_frame,
    checksum16,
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
