"""Pure-Python unit tests for tempo_tb/models/usb.py's own primitives
(CRC5/CRC16, bit stuffing, NRZI) and tools/tempo/usb_pktgen.py's packet
records -- no simulator, no PinBus, matching the existing convention for
uart/spi/i2c/eth10 (test_uart_models.py, test_spi_models.py, etc.).

Regenerates every PKT_* record in fw/examples/usb_ls_device.s from the
descriptor bytes in test/system/test_fw_usb.py and checks both the
generated words (byte-for-byte against the firmware's own literal
constants) and the round-trip decode back to those descriptor bytes --
this is the actual proof that the generator and the committed firmware
agree, not just that the generator is internally consistent.

The `Usb*Gap*`/`Usb*Turnaround*` tests below cover UsbLsHostModel's own
timing model (host inter-packet gap scheduling, +/-0.25% bit rate, EOP
width, keep-alive chaining, device-turnaround checking) with FakePinBus
(no cocotb, no simulator) -- the model side of the host-gap fix in
fw/examples/usb_ls_device.s (see that file's header and
docs/spec/VERIFICATION.md).
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo.usb_pktgen import (
    PacketDecodeError,
    build_packet_record,
    decode_packet_record,
)
from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.usb import (
    BITPER,
    NOM_BIT,
    PID_BYTE,
    ImpairedHost,
    UsbLsHostModel,
    _bytes_to_bits,
    _crc_reflected,
    _sync_bits,
    bit_stuff,
    build_handshake_bits,
    crc5_usb,
    crc16_usb,
)

# ---------------------------------------------------------------------
# CRC check values (CRC RevEng catalogue: width=5/16, poly=0x05/0x8005,
# init=0x1F/0xFFFF, refin=refout=true, xorout=0x1F/0xFFFF, check value is
# the CRC of the ASCII bytes "123456789").
# ---------------------------------------------------------------------

def test_crc16_usb_catalogue_check_value():
    assert crc16_usb(b"123456789") == 0xB4C8


def test_crc5_usb_catalogue_check_value():
    # crc5_usb() itself only takes the 11-bit ADDR+ENDP field (its real
    # use in this design); the general-purpose byte-stream form the
    # catalogue's check value is defined over is the same _crc_reflected
    # primitive crc5_usb is built on, just over "123456789" instead of an
    # 11-bit token field.
    assert _crc_reflected(_bytes_to_bits(b"123456789"), 5, 0x05, 0x1F, 0x1F) == 0x19


def test_crc5_usb_worked_example():
    # USB 2.0 spec's own worked example: ADDR=0000000, ENDP=0000 -> CRC5 = 02h.
    assert crc5_usb([0] * 11) == 0x02


def test_crc5_usb_addr_ep_roundtrip():
    # Any 11-bit field must produce a 5-bit result and be stable/pure.
    for addr in (0x00, 0x3F, 0x7F):
        for ep in (0x0, 0x1, 0xF):
            bits11 = [(addr >> i) & 1 for i in range(7)] + [(ep >> i) & 1 for i in range(4)]
            c5 = crc5_usb(bits11)
            assert 0 <= c5 <= 0x1F
            assert crc5_usb(bits11) == c5  # pure function, same input -> same output


# ---------------------------------------------------------------------
# Bit stuffing (USB 2.0 7.1.9): a 0 is inserted after six consecutive 1s.
# ---------------------------------------------------------------------

def test_bit_stuff_inserts_after_six_ones():
    bits = [1, 1, 1, 1, 1, 1, 0, 1]
    stuffed = bit_stuff(bits)
    assert stuffed == [1, 1, 1, 1, 1, 1, 0, 0, 1]


def test_bit_stuff_no_stuffing_needed():
    bits = [1, 0, 1, 0, 1, 0, 1, 0]
    assert bit_stuff(bits) == bits


def test_bit_stuff_resets_run_after_a_zero():
    # five ones, a zero, five more ones: no run ever reaches six.
    bits = [1, 1, 1, 1, 1, 0, 1, 1, 1, 1, 1]
    assert bit_stuff(bits) == bits


def test_bit_stuff_destuff_round_trip():
    """The inverse of bit_stuff (as tools/tempo/usb_pktgen.decode_packet_record
    implements it): destuffing a stuffed sequence recovers the original."""
    def destuff(stuffed):
        out, run, i = [], 0, 0
        while i < len(stuffed):
            b = stuffed[i]
            if run == 6:
                assert b == 0, "mandatory stuff bit missing"
                run = 0
                i += 1
                continue
            out.append(b)
            run = run + 1 if b == 1 else 0
            i += 1
        return out

    import random
    rng = random.Random(0)
    for _ in range(50):
        bits = [rng.randint(0, 1) for _ in range(64)]
        assert destuff(bit_stuff(bits)) == bits


# ---------------------------------------------------------------------
# NRZI (USB 2.0 7.1.8): 0 = transition, 1 = hold.
# ---------------------------------------------------------------------

def _nrzi_encode(bits, start_level=1):
    level = start_level
    out = []
    for b in bits:
        if b == 0:
            level ^= 1
        out.append(level)
    return out


def _nrzi_decode(levels, start_level=1):
    prev = start_level
    bits = []
    for level in levels:
        bits.append(1 if level == prev else 0)
        prev = level
    return bits


def test_nrzi_round_trip():
    import random
    rng = random.Random(1)
    for _ in range(50):
        bits = [rng.randint(0, 1) for _ in range(96)]
        levels = _nrzi_encode(bits)
        assert _nrzi_decode(levels) == bits


def test_nrzi_sync_pattern():
    # SYNC = 0x80 LSB-first = 7 zeros then a one -> KJKJKJKK in NRZI
    # (K=0, J=1 by this module's own convention, idle J=1 before bit 0).
    sync_bits = _sync_bits()
    assert sync_bits == [0, 0, 0, 0, 0, 0, 0, 1]
    levels = _nrzi_encode(sync_bits, start_level=1)
    assert levels == [0, 1, 0, 1, 0, 1, 0, 0]  # K J K J K J K K


# ---------------------------------------------------------------------
# PID byte encoding (USB 2.0 8.3.1: high nibble is the low nibble's
# one's complement).
# ---------------------------------------------------------------------

def test_pid_bytes_are_self_complementary():
    for name, byte in PID_BYTE.items():
        hi, lo = byte >> 4, byte & 0xF
        assert hi == (~lo) & 0xF, f"{name}: 0x{byte:02x} fails the PID check nibble rule"


# ---------------------------------------------------------------------
# usb_pktgen: regenerate every PKT_* record in usb_ls_device.s and decode
# it back to the exact descriptor bytes it was built from.
# ---------------------------------------------------------------------

FW_PATH = REPO_ROOT / "fw" / "examples" / "usb_ls_device.s"

DEVICE_DESC = bytes([
    0x12, 0x01, 0x10, 0x01, 0x00, 0x00, 0x00, 0x08,
    0xFE, 0xCA, 0xBE, 0xBA, 0x00, 0x01, 0x00, 0x00,
    0x00, 0x01,
])
CONFIG_DESC = bytes([0x09, 0x02, 0x19, 0x00, 0x01, 0x01, 0x00, 0x80, 0x32])
INTERFACE_DESC = bytes([0x09, 0x04, 0x00, 0x00, 0x01, 0xFF, 0x00, 0x00, 0x00])
ENDPOINT_DESC = bytes([0x07, 0x05, 0x81, 0x03, 0x08, 0x00, 0x0A])
CONFIG_ALL = CONFIG_DESC + INTERFACE_DESC + ENDPOINT_DESC

# (label, pid, payload) for every PKT_* record usb_ls_device.s declares,
# split into words of at most 8 bytes each the same way setup_data_dispatch/
# td_in's SEQBASE sequencing does (see usb_ls_device.s's own PKT_* comment
# and sdd_dev_desc/sdd_cfg_desc/sdd_cfg9's SEQCOUNT values).
_RECORDS = [
    ("PKT_ACK", "ACK", b""),
    ("PKT_NAK", "NAK", b""),
    ("PKT_STALL", "STALL", b""),
    ("PKT_ZLP1", "DATA1", b""),
    ("PKT_DEV0", "DATA1", DEVICE_DESC[0:8]),
    ("PKT_DEV1", "DATA0", DEVICE_DESC[8:16]),
    ("PKT_DEV2", "DATA1", DEVICE_DESC[16:18]),
    ("PKT_CFG9_0", "DATA1", CONFIG_ALL[0:8]),
    ("PKT_CFG9_1", "DATA0", CONFIG_ALL[8:9]),
    ("PKT_CFG25_0", "DATA1", CONFIG_ALL[0:8]),
    ("PKT_CFG25_1", "DATA0", CONFIG_ALL[8:16]),
    ("PKT_CFG25_2", "DATA1", CONFIG_ALL[16:24]),
    ("PKT_CFG25_3", "DATA0", CONFIG_ALL[24:25]),
    # FIRMWARE 7: GET_STATUS/GET_CONFIGURATION/GET_INTERFACE responses.
    ("PKT_STATUS0", "DATA1", bytes([0x00, 0x00])),
    ("PKT_CONFIG0", "DATA1", bytes([0x00])),
    ("PKT_CONFIG1", "DATA1", bytes([0x01])),
    ("PKT_IFACE0", "DATA1", bytes([0x00])),
]


def _assemble_usb_fw():
    a = tasm.Assembler()
    text = FW_PATH.read_text()
    lines = tasm._flatten_text(text, str(FW_PATH), FW_PATH.parent, REPO_ROOT, (FW_PATH,))
    a.assemble_lines(lines)
    return a


@pytest.fixture(scope="module")
def fw_asm():
    return _assemble_usb_fw()


@pytest.mark.parametrize("label,pid,payload", _RECORDS)
def test_pkt_record_matches_firmware(fw_asm, label, pid, payload):
    """The generator's own output for this (pid, payload) is byte-for-byte
    identical to usb_ls_device.s's own literal .word constant."""
    addr = fw_asm.symbols[label]
    idx = addr // 4
    n = fw_asm.words[idx]
    nwords = fw_asm.words[idx + 4]
    committed = fw_asm.words[idx : idx + 5 + nwords]

    generated = build_packet_record(pid, payload)
    assert generated == committed, (
        f"{label}: generator produced {generated!r}, "
        f"firmware has {committed!r} (n={n})"
    )


@pytest.mark.parametrize("label,pid,payload", _RECORDS)
def test_pkt_record_decodes_to_original(label, pid, payload):
    """Decoding a freshly generated record (NRZI-inverse, destuff, CRC16
    check where applicable) recovers exactly the (pid, payload) it was
    built from -- the actual descriptor bytes, not just internal
    generator consistency."""
    record = build_packet_record(pid, payload)
    decoded_pid, decoded_payload = decode_packet_record(record)
    assert decoded_pid == pid
    assert decoded_payload == payload


def test_pkt_record_decode_rejects_bad_crc16():
    record = build_packet_record("DATA1", b"\x01\x02\x03\x04\x05\x06\x07\x08")
    # flip a low bit of the CRC16 field's own word to corrupt it.
    record = list(record)
    record[-1] ^= 0x00010000  # touches a bit inside the trailing CRC16 field
    with pytest.raises(PacketDecodeError):
        decode_packet_record(record)


def test_pkt_record_word_count_and_timing():
    """Every record's own T(n)/T(n+2)/T(n+3)/nwords fields follow
    usb_ls_device.s's documented formula exactly (floor(k*BITPER/256),
    nwords=ceil(n/32))."""
    for _label, pid, payload in _RECORDS:
        n, tn, tn2, tn3, nwords = build_packet_record(pid, payload)[:5]
        assert nwords == (n + 31) // 32
        assert tn == (n * BITPER) // 256
        assert tn2 == ((n + 2) * BITPER) // 256
        assert tn3 == ((n + 3) * BITPER) // 256


def test_pkt_all_committed_records_present():
    """No PKT_* label in usb_ls_device.s is missing from this test's own
    record list above (catches a future record this suite would silently
    not cover)."""
    text = FW_PATH.read_text()
    declared = set()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("PKT_") and ":" in line:
            declared.add(line.split(":", 1)[0].strip())
    covered = {label for label, _pid, _payload in _RECORDS}
    assert declared == covered, f"missing or extra: {declared ^ covered}"


# ---------------------------------------------------------------------
# UsbLsHostModel's own timing model (this file's module docstring): host
# inter-packet gap scheduling from the last SE0-to-J transition, +/-0.25%
# host bit rate, EOP width, keep-alive gap chaining, and device-turnaround
# checking. FakePinBus/run_with_clock (no cocotb) -- same convention as
# test_i2c_model.py's two-view I2C tests.
# ---------------------------------------------------------------------

SETUP_GD18 = bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x12, 0x00])


def _edges(events):
    """(cycle, (D-, D+)) line states from FakePinBus events on pins 0/1."""
    st = {0: 1, 1: 1}
    out = {}
    for c, pin, lv in events:
        st[pin] = lv
        out[c] = (st[0], st[1])
    return sorted(out.items())


@pytest.mark.parametrize("ppm", [-2500.0, 0.0, 2500.0])
@pytest.mark.parametrize("gap", [2.0, 3.5, 7.5])
def test_token_to_data_gap_is_se0j_to_jk(ppm, gap):
    """A token->data gap of `gap` bit times lands the next packet's J-to-K
    exactly `round(gap * period)` cycles after the token's own SE0-to-J,
    at every +/-0.25% rate corner (USB 2.0 7.1.11) -- not offset by any
    fixed "settling"/overhead cycles, which is exactly what the pre-fix
    host model got wrong (fw/examples/usb_ls_device.s's header note)."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1, rate_ppm=ppm, eop_se0_ns=1250.0)

    async def sc():
        await h.token("SETUP", 0, 0, 2.0, release=False)
        await h.data("DATA0", SETUP_GD18, gap)

    asyncio.run(run_with_clock(pins, sc(), 20000))
    st = _edges(pins.events)
    se0j = [c for (c, s), (_, p) in zip(st[1:], st) if s == (1, 0) and p == (0, 0)]
    jk = [c for (c, s), (_, p) in zip(st[1:], st) if s == (0, 1) and p == (1, 0)]
    period = NOM_BIT / (1 + ppm * 1e-6)
    first_jk_after = min(t for t in jk if t > se0j[0])
    assert first_jk_after - se0j[0] == round(gap * period)


def test_keepalive_gap_chains_from_previous_se0j():
    """Three keep-alives in a row each schedule from the *previous* one's
    own SE0-to-J, not from a fixed origin -- t_se0j chains correctly
    across repeated keepalive() calls."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1)

    async def sc():
        await h.token("SETUP", 0, 0, 2.0)  # establishes an initial t_se0j
        t0 = h.t_se0j
        for _ in range(3):
            await h.keepalive(3.0)
        return t0

    t0 = asyncio.run(run_with_clock(pins, sc(), 5000))
    period = NOM_BIT
    eop = h.eop_se0
    # each keep-alive's own SE0-to-J is 3.0 bit times after the previous
    # one's, so three chained keep-alives land at t0 + 3*(gap + eop).
    expected = t0
    for _ in range(3):
        expected = expected + round(3.0 * period) + eop
    assert h.t_se0j == expected
    assert h.last == "ka"


def test_eop_se0_width_matches_param():
    """`eop_se0_ns` sets the actual driven SE0 width (cycles), independent
    of `rate_ppm` (USB 2.0 7.1.13.2's EOP is a fixed real-time interval,
    not a count of the host's own bit times)."""
    for eop_ns in (1250.0, 1333.3, 1500.0):
        pins = FakePinBus()
        h = UsbLsHostModel(pins, 0, 1, eop_se0_ns=eop_ns)

        async def sc():
            await h.token("SETUP", 0, 0, 2.0)

        asyncio.run(run_with_clock(pins, sc(), 5000))
        st = _edges(pins.events)
        se0_start = [c for (c, s), (_, p) in zip(st[1:], st) if s == (0, 0) and p != (0, 0)][0]
        se0j = [c for (c, s), (_, p) in zip(st[1:], st) if s == (1, 0) and p == (0, 0)][0]
        assert se0j - se0_start == round(eop_ns * 50_000_000 / 1e9)


def test_once_gap_override_used_exactly_once():
    """`once` overrides the very next token's gap (e.g. the reset-recovery
    gap after bus_reset()), then reverts to the profile's own gap."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1)
    g = dict(tok_data=7.3, hs=7.5, next_dev=7.3, next_host=7.3, ka=None, ka_pre=7.3, reset=8.0)

    async def sc():
        await h.token("SETUP", 0, 0, 2.0)
        h.once = 4.5
        first = h._tok_gap(g)     # consumes `once`
        second = h._tok_gap(g)    # falls back to the profile
        return first, second

    first, second = asyncio.run(run_with_clock(pins, sc(), 2000))
    assert first == 4.5
    assert second == g["next_host"]
    assert h.once is None


def test_check_turnaround_accepts_spec_range():
    """USB 2.0 7.1.18.1's device-turnaround window is [2, 6.5] bit times,
    inclusive, measured in *nominal* bit times regardless of this host's
    own rate_ppm (fw/examples/usb_ls_device.s's TURNAROUND comment)."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1, rate_ppm=2500.0)
    t_ref = 10_000
    # Just inside each edge, not exactly on it: an exact 2.0/6.5 bit-time
    # target quantizes to a whole cycle count that can round to a hair
    # over the boundary (e.g. 6.5 * NOM_BIT rounds up to 6.501 bit times);
    # the exact boundary's inclusiveness is covered by the "just outside"
    # cases in test_check_turnaround_flags_out_of_range below instead.
    for bits in (2.05, 4.0, 6.45):
        h.errors.clear()
        sync_edge = t_ref + round(bits * NOM_BIT)
        h._check_turnaround(t_ref, sync_edge)
        assert h.errors == [], (bits, h.errors)
        assert h.turnarounds[-1] == pytest.approx(bits, abs=0.02)


def test_check_turnaround_flags_out_of_range():
    """Just outside [2, 6.5] bit times on either side is flagged."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1)
    t_ref = 10_000
    for bits in (1.9, 6.6):
        h.errors.clear()
        sync_edge = t_ref + round(bits * NOM_BIT)
        h._check_turnaround(t_ref, sync_edge)
        assert len(h.errors) == 1, (bits, h.errors)
        assert "turnaround" in str(h.errors[0])


def test_expect_receives_device_response_at_the_spec_floor():
    """A second peer sharing the bus drives a handshake exactly 2.0 bit
    times (the USB 2.0 7.1.18.1 floor) after the host's own SE0-to-J;
    expect() receives it, measures the turnaround as in-range, and raises
    no protocol error."""
    host_pins = FakePinBus()
    dev_pins = FakePinBus(shared=host_pins.bus, who="dev")
    h = UsbLsHostModel(host_pins, 0, 1)
    dev = UsbLsHostModel(dev_pins, 0, 1)

    async def sc():
        await h.token("SETUP", 0, 0, 2.0, release=False)
        await h.data("DATA0", SETUP_GD18, 2.0)
        t_start = h.t_se0j + round(2.0 * NOM_BIT)
        dev_task = asyncio.create_task(dev._send(build_handshake_bits("ACK"), t_start))
        resp = await h.expect()
        await dev_task
        return resp

    resp = asyncio.run(run_with_clock(host_pins, sc(), 20000))
    assert resp["pid"] == "ACK"
    assert h.errors == []
    assert h.turnarounds[-1] == pytest.approx(2.0, abs=0.05)


def test_expect_times_out_when_device_silent():
    """A silent device: expect() gives up after its timeout and reports
    pid=None (not a hang) -- used by the negative tests in
    test/system/test_fw_usb.py."""
    pins = FakePinBus()
    h = UsbLsHostModel(pins, 0, 1)

    async def sc():
        await h.token("IN", 0, 0, 2.0)
        return await h.expect(timeout_bits=40)

    resp = asyncio.run(run_with_clock(pins, sc(), 5000))
    assert resp["pid"] is None
    assert h.silent is True


# ---------------------------------------------------------------------
# ImpairedHost's own impairment knobs (this file's/tempo_tb/models/usb.py's
# module docstring): each is checked in isolation, against a baseline
# ImpairedHost() run with every knob at its default (no impairment) --
# which is itself a regression check that the defaults really are inert.
# `dm`/`dp` below always drop each recording's synthetic leading entry (the
# constructor's own initial J drive, captured by FakePinBus on its very
# first clock tick before either host has done anything -- see
# fake_pins.py's module docstring on `_record()`), so index 0 is always the
# packet's own SOP (first real transition). Every recorded cycle also
# trails its true scheduled time by exactly one tick: `_SharedBus.tick()`
# runs `_record()` (capturing the *pre*-drive state) before waking the
# coroutine whose `_advance_to()` just completed, so a `_drive()` call
# issued right after `_advance_to(T)` returns is not itself visible until
# `_record()` runs again at T + 1. This offset is constant and so cancels
# out of every *difference* below (two edges, or the same edge across two
# otherwise-identical hosts); it only matters when a test compares a
# recorded cycle against an independently computed absolute prediction
# (`tx_events` stores the true, un-lagged scheduled times for exactly this
# reason -- see the eop_delay/se0 and glitch tests below).
# ---------------------------------------------------------------------

def _pin_events(events, pin):
    """[(cycle, level), ...] for one pin, dropping FakePinBus's synthetic
    leading entry (see this section's docstring above)."""
    return [(c, lv) for c, p, lv in events if p == pin][1:]


def test_impaired_host_defaults_match_base_model():
    """An ImpairedHost with every knob left at its default drives the bus
    identically to a plain UsbLsHostModel -- the knobs are opt-in."""
    base_pins = FakePinBus()
    base = UsbLsHostModel(base_pins, 0, 1)
    imp_pins = FakePinBus()
    imp = ImpairedHost(imp_pins, 0, 1)

    async def sc(h):
        await h.token("SETUP", 0, 0, 2.0, release=False)
        await h.data("DATA0", SETUP_GD18, 2.0)

    asyncio.run(run_with_clock(base_pins, sc(base), 20000))
    asyncio.run(run_with_clock(imp_pins, sc(imp), 20000))
    assert _pin_events(base_pins.events, 0) == _pin_events(imp_pins.events, 0)
    assert _pin_events(base_pins.events, 1) == _pin_events(imp_pins.events, 1)


def test_impaired_host_sop_shifts_only_the_first_edge():
    """`sop` (T_LSOP, Table 7-11) displaces the packet's own SOP -- its
    first J->K -- by exactly `sop` cycles and leaves every later edge
    (including the rest of SYNC) at its nominal position."""
    base_pins = FakePinBus()
    base = ImpairedHost(base_pins, 0, 1)
    shift_pins = FakePinBus()
    shift = ImpairedHost(shift_pins, 0, 1, sop=10)

    async def sc(h):
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(base_pins, sc(base), 3000))
    asyncio.run(run_with_clock(shift_pins, sc(shift), 3000))
    b = _pin_events(base_pins.events, 0)
    s = _pin_events(shift_pins.events, 0)
    assert len(b) == len(s) >= 8
    assert s[0][0] - b[0][0] == 10
    assert [c for c, _ in s[1:]] == [c for c, _ in b[1:]]
    assert [lv for _, lv in s] == [lv for _, lv in b]  # same bit pattern throughout


def test_impaired_host_jk_kj_shift_by_transition_direction():
    """`jk`/`kj` (consecutive-transition jitter, T_DJR1 Table 7-10) shift
    every J->K edge by `jk` and every K->J edge by `kj` -- independently of
    each other and of which bit position each transition falls on. Only
    the packet's payload toggles are compared: the trailing SE0/release
    pair that ends every packet is scheduled off the *last* payload edge,
    not through this per-bit jk/kj path, so it is excluded by count
    (`n_toggles`, the number of logical 0 bits `build_handshake_bits`
    actually produced -- every one of them is a real, distinct level
    change on both D- and D+, always before any EOP event)."""
    n_toggles = sum(1 for b in build_handshake_bits("ACK") if b == 0)
    base_pins = FakePinBus()
    base = ImpairedHost(base_pins, 0, 1)
    shift_pins = FakePinBus()
    shift = ImpairedHost(shift_pins, 0, 1, jk=8, kj=-5)

    async def sc(h):
        await h.idle_bits(10.0)  # runway: keep every jittered edge comfortably > cycle 0
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(base_pins, sc(base), 3000))
    asyncio.run(run_with_clock(shift_pins, sc(shift), 3000))
    b = _pin_events(base_pins.events, 0)[:n_toggles]
    s = _pin_events(shift_pins.events, 0)[:n_toggles]
    assert len(b) == len(s) == n_toggles
    for (bc, blv), (sc_c, slv) in zip(b, s):
        assert blv == slv
        assert sc_c - bc == (8 if blv == 0 else -5)  # level 0 = K: a J->K edge


def test_impaired_host_jit_is_bounded_and_deterministic():
    """`jit` (paired jitter, T_DJR2 Table 7-10) displaces every edge by a
    seeded-random amount in [-jit, jit]; the same seed reproduces the same
    displacements run to run (needed for a reproducible regression). The
    runway (`idle_bits`) keeps every jittered edge time comfortably above
    cycle 0, so a negative draw can never collapse two distinct edges onto
    the same simulated cycle."""
    base_pins = FakePinBus()
    base = ImpairedHost(base_pins, 0, 1)
    j1_pins = FakePinBus()
    j1 = ImpairedHost(j1_pins, 0, 1, jit=6, seed=7)
    j2_pins = FakePinBus()
    j2 = ImpairedHost(j2_pins, 0, 1, jit=6, seed=7)

    async def sc(h):
        await h.idle_bits(10.0)
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(base_pins, sc(base), 3000))
    asyncio.run(run_with_clock(j1_pins, sc(j1), 3000))
    asyncio.run(run_with_clock(j2_pins, sc(j2), 3000))
    b = _pin_events(base_pins.events, 0)
    e1 = _pin_events(j1_pins.events, 0)
    e2 = _pin_events(j2_pins.events, 0)
    assert e1 == e2  # same seed -> identical displacements
    assert len(b) == len(e1)
    for (bc, _), (jc, _) in zip(b, e1):
        assert abs(jc - bc) <= 6


def test_impaired_host_dp_skew_offsets_dplus_from_dminus():
    """`dp_skew` (T_LST <= 210 ns, 7.1.4.1) offsets every D+ edge from its
    own D- edge by exactly `dp_skew` cycles, for every payload transition
    in the packet (SYNC included; the trailing SE0/release pair is
    excluded by count for the same reason as the jk/kj test above -- it is
    driven directly at the packet's own SE0/release times, with no
    dp_skew applied)."""
    n_toggles = sum(1 for b in build_handshake_bits("ACK") if b == 0)
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, dp_skew=7)

    async def sc():
        await h.idle_bits(10.0)
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(pins, sc(), 3000))
    dm = _pin_events(pins.events, 0)[:n_toggles]
    dp = _pin_events(pins.events, 1)[:n_toggles]
    assert len(dm) == len(dp) == n_toggles
    for (dmc, _), (dpc, _) in zip(dm, dp):
        assert dpc - dmc == 7


def test_impaired_host_eop_delay_and_se0_override():
    """`eop_delay` (T_LEOPD dribble, Table 7-11) delays the SE0 start by
    exactly that many cycles past the packet's nominal end; `se0`
    overrides the driven SE0 width (T_LEOPR/T_LEOPT) independently of
    `eop_se0_ns`. Read directly from `tx_events` (t_sop, t_se0, t_se0j),
    the model's own bookkeeping for exactly this purpose, rather than
    reconstructed from the raw bus trace -- D- alone does not always show
    the SE0 transition (it is a no-op on D- when the last payload bit
    already held D- low)."""
    base_pins = FakePinBus()
    base = ImpairedHost(base_pins, 0, 1)
    imp_pins = FakePinBus()
    imp = ImpairedHost(imp_pins, 0, 1, eop_delay=15, se0=40)

    async def sc(h):
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(base_pins, sc(base), 3000))
    asyncio.run(run_with_clock(imp_pins, sc(imp), 3000))
    _b_sop, b_se0, b_j = base.tx_events[0]
    _i_sop, i_se0, i_j = imp.tx_events[0]
    assert i_se0 - b_se0 == 15
    assert (b_j - b_se0) == base.eop_se0
    assert (i_j - i_se0) == 40


def test_impaired_host_glitch_fires_between_packets():
    """`glitch` (offset, width, dm, dp) drives (dm, dp) for `width` cycles
    starting `offset` cycles after the previous packet's own SE0-to-J,
    when that fits strictly before the next packet's SOP -- modelling a
    single disturbance on the idle bus (7.1.4.1) rather than anything tied
    to either packet's own encoding. (FakePinBus records a driven level
    one cycle after the coroutine that drove it resumes -- `_record()`
    runs once per tick, before the waiter it just released does anything
    -- so every predicted cycle below is the scheduled time plus one; see
    `_pin_events`'s own note on the same one-tick recording lag.)"""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, glitch=(100, 5, 0, 1))  # a spurious K pulse

    async def sc():
        await h.handshake("ACK", 2.0)
        await h.handshake("NAK", 20.0)  # a generous gap: room for the glitch

    asyncio.run(run_with_clock(pins, sc(), 4000))
    t_se0j1 = h.tx_events[0][2]
    dm = [(c, lv) for c, p, lv in pins.events if p == 0]
    dp = [(c, lv) for c, p, lv in pins.events if p == 1]
    assert (t_se0j1 + 101, 0) in dm and (t_se0j1 + 106, 1) in dm
    assert (t_se0j1 + 101, 1) in dp and (t_se0j1 + 106, 0) in dp
    # this path (offset >= 60, injected by _glitch_before ahead of the
    # *next* packet) does not itself append to self.events -- only the
    # "immediately after this host EOP" path (offset < 60, exercised
    # below) does.
    assert h.events == []


def test_impaired_host_glitch_logged_when_injected_right_after_own_eop():
    """A glitch offset under the 2-bit-time floor (60 cycles) is instead
    injected by `_send` itself, right after the packet it follows (every
    packet, since this path runs unconditionally at the end of `_send`
    whenever `glitch[0] < 60`) -- the only path that logs a
    ("glitch", cycle) entry to `self.events`."""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, glitch=(20, 3, 0, 1))

    async def sc():
        await h.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(pins, sc(), 3000))
    t_se0j1 = h.tx_events[0][2]
    assert h.events == [("glitch", t_se0j1 + 20)]


def test_impaired_host_glitch_skipped_when_it_would_overlap_next_packet():
    """The same glitch configuration is silently skipped (this file's
    `_glitch_before`, called at the very start of the next packet's own
    `_send`) when the gap to that next packet is too short for the glitch
    to fit without overlapping its SOP -- it must never corrupt a packet
    it wasn't asked to. `_glitch_before` itself is what decides this (its
    guard: `t + width >= t_start`), and the only observable trace of it
    firing is the ("glitch", cycle) entry it would otherwise leave in
    self.events (checked directly, rather than scanning the bus trace,
    which a real edge of the next packet's own SYNC could coincidentally
    share a cycle number with -- offset 100 is well inside that packet's
    own SYNC/PID span at a 2-bit-time gap)."""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, glitch=(100, 5, 0, 1))

    async def sc():
        await h.handshake("ACK", 2.0)
        await h.handshake("NAK", 2.0)  # 2-bit-time floor: offset 100 doesn't fit

    asyncio.run(run_with_clock(pins, sc(), 3000))
    assert h.events == []
    assert h.errors == []  # the second handshake itself was still sent cleanly


def test_impaired_host_glitch_holds_a_wide_k_disturbance_past_rx_j2():
    """glitch (offset, width, dm, dp) must hold a K-shaped (dm=0, dp=1)
    disturbance for the full requested width, including widths well past
    fw/examples/usb_ls_device.s's own RX_J2=50 SYNC-hunt qualification
    sample -- exactly the class of disturbance a confirmed post-
    robustness-round finding showed the firmware's two-point (RX_K,
    RX_J2) qualification cannot always tell apart from a genuine SYNC
    edge 6 (docs/USB_BRINGUP.md "What is still not covered"). Every
    existing glitch self-test in this file used a width of 5 or fewer
    cycles; this checks only the model's own mechanics (the pins stay
    driven K, not released or re-driven, for the whole width), not the
    firmware's response to it -- that is
    test_iss_k_glitch_above_threshold_recovers_via_retry (ISS,
    test_usb_robustness_iss.py) and test_fw_usb_k_glitch_recovery (RTL,
    test_fw_usb.py)."""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, glitch=(100, 60, 0, 1))

    async def sc():
        await h.handshake("ACK", 2.0)
        await h.handshake("NAK", 20.0)  # a generous gap: room for the glitch

    asyncio.run(run_with_clock(pins, sc(), 4000))
    t_se0j1 = h.tx_events[0][2]
    dm = [(c, lv) for c, p, lv in pins.events if p == 0]
    dp = [(c, lv) for c, p, lv in pins.events if p == 1]
    # driven K at the glitch's own start (+101, this file's one-tick
    # recording lag), released back to J only at its own end (+161 = 100
    # + 60 + 1), not anywhere in between -- no event on either pin
    # between those two cycles.
    assert (t_se0j1 + 101, 0) in dm and (t_se0j1 + 161, 1) in dm
    assert (t_se0j1 + 101, 1) in dp and (t_se0j1 + 161, 0) in dp
    assert not any(t_se0j1 + 101 < c < t_se0j1 + 161 for c, _ in dm)
    assert not any(t_se0j1 + 101 < c < t_se0j1 + 161 for c, _ in dp)


def test_impaired_host_sync_glitch_overlays_and_restores_within_a_packet():
    """`sync_glitch` (offset, width, dm, dp) is the in-packet counterpart
    of `glitch`: a one-shot disturbance overlaid onto the very next
    transmitted packet's own encoding (e.g. inside its SYNC field) while
    it is genuinely on the wire, instead of only on the idle bus between
    packets -- the primitive docs/USB_BRINGUP.md's "What is still not
    covered" named as missing (a confirmed finding: real electrical noise
    does not know a SYNC field from an idle line, and this model could
    previously only inject between packets). Checked by comparing two
    otherwise-identical SETUP-token transmissions bit for bit: with no
    `sync_glitch` armed, and with one armed at an offset inside the
    token's own SYNC field (bit index 1's J span, ~33-66 cycles in) --
    the bus trace must match exactly everywhere outside the glitch's own
    [offset, offset+width) window (the real SYNC bits resume unchanged
    once it lifts) and show the forced (dm, dp) level, not the packet's
    own real one, strictly inside it. `test_iss_sync_glitch_inside_sync_field_stays_safe`
    (ISS, test_usb_robustness_iss.py) checks the firmware's own response."""
    def trace(sync_glitch):
        pins = FakePinBus()
        h = ImpairedHost(pins, 0, 1, sync_glitch=sync_glitch)

        async def sc():
            await h.token("SETUP", 0x3F, 0, 2.0)

        asyncio.run(run_with_clock(pins, sc(), 2000))
        return h, list(pins.events)

    h0, base = trace(None)
    t_start = h0.tx_events[0][0]
    off, width = 40, 5  # inside SYNC bit index 1's J span (~33-66 cycles)
    h1, glitched = trace((off, width, 0, 1))  # K-shaped overlay (dm=0, dp=1)

    # self.events logs the raw (unlagged) schedule time; FakePinBus records
    # a driven level one cycle after the coroutine that drove it resumes
    # (this file's own note, above), so the two on-bus event pairs (force,
    # then restore to the real J level bit index 1 holds) land one cycle
    # later than the schedule.
    t_g0 = t_start + off
    force_at, restore_at = t_g0 + 1, t_g0 + width + 1
    assert h1.events == [("sync_glitch", t_g0, width)]
    extra = [(force_at, 0, 0), (force_at, 1, 1), (restore_at, 0, 1), (restore_at, 1, 0)]
    assert glitched == sorted(base + extra, key=lambda e: e[0]), \
        "the real SYNC bits must resume unchanged once the glitch lifts"


def test_impaired_host_sync_glitch_is_one_shot_and_skipped_if_it_does_not_fit():
    """`sync_glitch` is consumed (cleared) by the very next `_send` call
    whether or not it actually fits inside that packet's own body (before
    its SE0) -- a caller always knows exactly which packet it applied to,
    and a second packet is never silently glitched by a knob left over
    from a mis-sized request for the first."""
    pins = FakePinBus()
    # width (1000) far exceeds a handshake's own 16-bit (~533-cycle) body:
    # does not fit, so it is dropped with no effect, but still consumed.
    h = ImpairedHost(pins, 0, 1, sync_glitch=(10, 1000, 0, 1))

    async def sc():
        await h.handshake("ACK", 2.0)
        await h.handshake("NAK", 2.0)

    asyncio.run(run_with_clock(pins, sc(), 3000))
    assert h.sync_glitch is None
    assert h.events == []
    assert h.errors == []


def test_impaired_host_hs_fault_drops_nth_handshake():
    """hs_fault={n: 'drop'}: the n-th host handshake this host sends never
    touches the bus at all (8.6.4's "the function did not receive the
    ACK" scenario, from the host's own dropped-handshake side); a later
    handshake is unaffected and scheduled exactly as if the dropped one
    had never been attempted."""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, hs_fault={0: "drop"})
    ref_pins = FakePinBus()
    ref = ImpairedHost(ref_pins, 0, 1)

    async def sc_dropped(host):
        await host.handshake("ACK", 2.0)  # n=0: dropped
        await host.handshake("NAK", 2.0)  # n=1: sent normally

    async def sc_lone(host):
        await host.handshake("NAK", 2.0)

    asyncio.run(run_with_clock(pins, sc_dropped(h), 5000))
    asyncio.run(run_with_clock(ref_pins, sc_lone(ref), 5000))
    assert h.events == [("hs_dropped", 0)]
    assert h.n_hs == 2
    # the surviving NAK is scheduled exactly as if it were the very first
    # (and only) packet the host ever sent -- the dropped ACK left no
    # trace on the bus and did not advance t_se0j/last.
    assert _pin_events(pins.events, 0) == _pin_events(ref_pins.events, 0)


def test_impaired_host_hs_fault_corrupts_nth_handshake_pid():
    """hs_fault={n: 'corrupt'}: the n-th handshake is sent with its PID
    check nibble flipped (bit 4, 0x10) -- a malformed PID a compliant
    device must never answer to, exercising the same negative path a bad
    CRC5/CRC16 does but for a handshake, which carries no CRC field of its
    own."""
    pins = FakePinBus()
    h = ImpairedHost(pins, 0, 1, hs_fault={0: "corrupt"})
    ref_pins = FakePinBus()
    ref = ImpairedHost(ref_pins, 0, 1)

    async def sc(host):
        await host.handshake("ACK", 2.0)

    asyncio.run(run_with_clock(pins, sc(h), 5000))
    asyncio.run(run_with_clock(ref_pins, sc(ref), 5000))
    assert h.events == [("hs_corrupted", 0)]
    assert h.n_hs == 1
    dm = _pin_events(pins.events, 0)
    ref_dm = _pin_events(ref_pins.events, 0)
    assert dm[:7] == ref_dm[:7]   # SYNC (7 toggles) is untouched
    assert dm != ref_dm            # the corrupted PID's own toggles differ


def test_impaired_host_miss_dev_hs_drops_nth_device_handshake():
    """miss_dev_hs={n}: expect() reports the n-th device handshake
    (ACK/NAK/STALL) this host receives as pid=None ("missed"), even though
    the real edges are still on the bus and still update t_se0j/turnaround
    -- modelling the host itself failing to apply a handshake it actually
    received (8.6.4/Table 8-6), the mirror image of hs_fault above."""
    host_pins = FakePinBus()
    dev_pins = FakePinBus(shared=host_pins.bus, who="dev")
    h = ImpairedHost(host_pins, 0, 1, miss_dev_hs={0})
    dev = UsbLsHostModel(dev_pins, 0, 1)

    async def sc():
        await h.token("SETUP", 0, 0, 2.0, release=False)
        await h.data("DATA0", SETUP_GD18, 2.0)
        t_start = h.t_se0j + round(2.0 * NOM_BIT)
        dev_task = asyncio.create_task(dev._send(build_handshake_bits("ACK"), t_start))
        resp = await h.expect()
        await dev_task
        return resp

    resp = asyncio.run(run_with_clock(host_pins, sc(), 20000))
    assert resp == {"pid": None, "missed": "ACK"}
    assert h.n_dev_hs == 1
    assert h.events == [("dev_hs_missed", 0, "ACK")]
    assert h.t_se0j is not None and h.last == "dev"
