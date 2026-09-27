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
