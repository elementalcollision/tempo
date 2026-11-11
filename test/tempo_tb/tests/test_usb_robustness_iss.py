"""ISS-level acceptance sweep for the USB robustness round (risks 1-3 and
6, docs/USB_BRINGUP.md): the same ImpairedHost impairment knobs
(tempo_tb/models/usb.py) drive fw/examples/usb_ls_device.s through
tools.tempo.iss.Machine -- unmodified; this file only reads its public
`Machine`/`ThreadState` state (`load_words`, `threads[i].run`,
`step_cycle`, `align_start`, `read_word`, the pad/pin accessors), the same
surface test/cosim's own RTL-vs-ISS harness already relies on -- rather
than a cocotb RTL simulation.

test/system/test_fw_usb.py's own eop_margins/glitch_immunity/
control_recovery/foreign_traffic tests are representative, one or two
points each, to keep that file's RTL real-time budget under about ten
minutes; every one of those points is reproduced here, plus the rest of
each risk's own boundary, since the ISS runs orders of magnitude faster
than RTL. Every case below matches (or, for the EOP/glitch windows,
widens) a case the robustness-round design measured; docstrings quote
that measurement's own boundary values (docs/USB_BRINGUP.md has the fuller
before/after table this file's cases are drawn from).

Run: pytest test/tempo_tb/tests/test_usb_robustness_iss.py
     pytest test/tempo_tb/tests/test_usb_robustness_iss.py -k eop -q
"""
from __future__ import annotations

import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss
from tempo_tb.models.usb import NOM_BIT, TA_MAX, TA_MIN, ImpairedHost, UsbLsHostModel, UsbProtocolError

FW_PATH = REPO_ROOT / "fw" / "examples" / "usb_ls_device.s"
DM, DP = 0, 1

DEVICE_DESC = bytes([
    0x12, 0x01, 0x10, 0x01, 0x00, 0x00, 0x00, 0x08,
    0xFE, 0xCA, 0xBE, 0xBA, 0x00, 0x01, 0x00, 0x00,
    0x00, 0x01,
])
CONFIG_DESC = bytes([0x09, 0x02, 0x19, 0x00, 0x01, 0x01, 0x00, 0x80, 0x32])
INTERFACE_DESC = bytes([0x09, 0x04, 0x00, 0x00, 0x01, 0xFF, 0x00, 0x00, 0x00])
ENDPOINT_DESC = bytes([0x07, 0x05, 0x81, 0x03, 0x08, 0x00, 0x0A])
CONFIG_ALL = CONFIG_DESC + INTERFACE_DESC + ENDPOINT_DESC

BASE = dict(tok_data=7.3, hs=7.5, next_dev=7.3, next_host=7.3, ka=None, ka_pre=7.3, reset=8.0)
G2 = dict(tok_data=2.0, hs=2.0, next_dev=2.0, next_host=2.0, reset=2.0, ka=None, ka_pre=2.0)
G2K = dict(G2, ka=2.0)

CNT_CRCERR, CNT_STUFFERR, CNT_RESETS, CNT_PKTOK, CNT_LATE = 0x0F80, 0x0F84, 0x0F88, 0x0F8C, 0x0F54
CNT_EOPERR, CNT_RUNERR = 0x0F98, 0x0F9C  # FIRMWARE 6 diagnostics


# ---------------------------------------------------------------------
# IssPinBus: a pinbus-shaped adapter over tools.tempo.iss.Machine, driven
# without cocotb/asyncio's own scheduler -- a scenario coroutine is
# stepped by hand with coro.send(None) between simulated cycles, exactly
# like fake_pins.py's FakePinBus does for the pure-Python model self-
# tests, just backed by the real ISS instead of a hand-rolled bus.
# ---------------------------------------------------------------------

class _Tick:
    def __await__(self):
        yield "tick"


class IssPinBus:
    """`resolved(pin)`/`set_input(pin, value)`/`watch(*pins)`/`.cycle`/
    `async wait_cycle()` -- the same contract tempo_tb/models/uart.py's
    module docstring documents for PinBus/FakePinBus -- backed by an
    iss.Machine instead of a live RTL simulation or a hand-rolled bus.
    `watch()` is a no-op: the ISS has no separate "watched pins" concept
    to arm, `resolved()` is always live."""

    def __init__(self, m: "iss.Machine"):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}

    def set_input(self, pin: int, value) -> None:
        self._drive[pin] = value

    def _ext(self, pin: int) -> int:
        v = self._drive.get(pin)
        return 1 if v is None else v  # weak pull-up default, matching PinBus

    def resolved(self, pin: int) -> int:
        if self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    def watch(self, *pins: int) -> None:
        pass

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self) -> None:
        for pin in range(8):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1

    def run(self, coro, max_cycles: int = 2_000_000):
        """Step `coro` (a bare coroutine, e.g. a scenario function's own
        call) to completion, ticking the ISS once between every `await
        wait_cycle()` it performs -- the synchronous analogue of
        run_with_clock's background clock task in fake_pins.py, needed
        here because there is no real event loop driving anything else
        concurrently that a background task would need to interleave
        with."""
        while True:
            try:
                coro.send(None)
            except StopIteration as e:
                return e.value
            self.tick()
            if self.cycle > max_cycles:
                raise TimeoutError(f"ISS scenario exceeded {max_cycles} cycles")


def _boot(words):
    m = iss.Machine()
    m.load_words(words)
    bus = IssPinBus(m)
    return m, bus


def _start(m, bus):
    # settle the pads (the host model's constructor already drove J via
    # set_input before this runs -- see _run below), then start thread 0.
    for pin in range(8):
        m._ext_drive[pin] = bus._ext(pin)
    m.align_start(0)
    m.threads[0].run = True


def _run(fw_words, host_cls, host_kwargs, scenario):
    """Boot+start the firmware fresh, construct `host_cls(bus, DM, DP,
    **host_kwargs)` (driving J immediately, before the firmware even
    starts -- matching test/system/test_fw_usb.py's own boot() note on
    why that ordering matters), drive `scenario(host)` to completion, and
    return (machine, host) for the caller's own assertions."""
    m, bus = _boot(fw_words)
    host = host_cls(bus, DM, DP, **host_kwargs)
    _start(m, bus)
    bus.run(scenario(host))
    return m, host


def _counters(m):
    return dict(crc_err=m.read_word(CNT_CRCERR), stuff_err=m.read_word(CNT_STUFFERR),
                resets=m.read_word(CNT_RESETS), pkt_ok=m.read_word(CNT_PKTOK),
                late=m.read_word(CNT_LATE))


def _diag_counters(m):
    """FIRMWARE 6's two new diagnostics, read separately from _counters
    (a different SRAM range) since most existing tests don't care about
    them."""
    return dict(eop_err=m.read_word(CNT_EOPERR), run_err=m.read_word(CNT_RUNERR))


@pytest.fixture(scope="module")
def fw_words():
    return tasm.assemble_file(str(FW_PATH))


# ---------------------------------------------------------------------
# harness smoke test: the ISS adapter itself, independent of any
# impairment, reproduces test_fw_usb_enumeration -- everything below
# trusts this much of the harness.
# ---------------------------------------------------------------------

def test_iss_harness_enumeration_smoke(fw_words):
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()
        await h.bus_reset(gap_bits=g["next_host"])
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok, h.errors
        data, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, UsbLsHostModel, {}, sc)
    assert h.errors == []
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0
    assert c["resets"] == 2


# ---------------------------------------------------------------------
# Risk 1 (USB 2.0 7.1.13.2.1, T_LEOPR): every SE0 of at least 670 ns
# (33.5 cycles) must be accepted as an EOP, at every host bit rate in
# range (+/-0.25%, 7.1.11/Table 7-5).
# ---------------------------------------------------------------------

@pytest.mark.parametrize("rate_ppm", [-2500.0, -500.0, 0.0, 500.0, 2500.0])
def test_iss_eop_minimum_se0_always_accepted(fw_words, rate_ppm):
    """A 34-cycle (680 ns) SE0 -- at or just above the 670 ns spec floor
    -- must be accepted at every host rate in the +/-0.25% range, not just
    at nominal. Ported firmware minimum accepted SE0 (RX_T8=83, measured):
    23/23/24/24/26 cycles at -0.25/-0.05/0/+0.05/+0.25%% -- 34 clears every
    one of those with margin."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, se0=34), sc)
    assert h.errors == [], (rate_ppm, h.errors)
    c = _counters(m)
    assert c == dict(crc_err=0, stuff_err=0, resets=1, pkt_ok=3, late=0), (rate_ppm, c)


@pytest.mark.parametrize("rate_ppm,delays", [
    # the accepted window is asymmetric per rate corner (v8t83, measured:
    # -11..22 cycles at -0.25%, -8..31 at +0.25%, docs/USB_BRINGUP.md) --
    # each rate below samples its own interior, not a shared range.
    (2500.0, (-8, -4, 0, 10, 20, 31)),
    (-2500.0, (-11, -4, 0, 10, 20, 22)),
    (0.0, (-9, -4, 0, 10, 20, 27)),
])
def test_iss_eop_start_time_window_accepts_a_670ns_eop(fw_words, rate_ppm, delays):
    """A 670 ns SE0 (se0=34) delayed by `eop_delay` cycles from its
    nominal start must still be accepted anywhere inside the window a
    real hub's own delay/skew plus this device's own drift budget allows
    -- `delays` samples each rate's own measured interior (docs/
    USB_BRINGUP.md has the full measured window at every rate)."""
    for eop_delay in delays:
        async def sc(h):
            g = BASE
            await h.bus_reset()
            h.once = g["reset"]
            data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
            assert data == DEVICE_DESC, data.hex()

        m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, se0=34, eop_delay=eop_delay), sc)
        assert h.errors == [], (rate_ppm, eop_delay, h.errors)
        c = _counters(m)
        assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, eop_delay, c)


# ---------------------------------------------------------------------
# Risk 2: a single short glitch on D- between packets must not lose the
# following packet or force the 8-bit-time idle re-arm wait. dp=0 is an
# SE0-shaped disturbance (D- and D+ both low); dp=1 is K-shaped (D- low,
# D+ simultaneously high -- the same electrical pattern as a real SYNC
# start). The SYNC-hunt front end's RX_K/RX_J2 qualification (fw/examples/
# usb_ls_device.s CAPTURE FRONT END note) rejects an SE0-shaped glitch of
# any width tested here. Every dp=1 (K-shaped) case below is at offset=1,
# well before the SYNC hunt's own RX_K=17 vulnerability window: a
# K-shaped disturbance is only ever taken for a false SYNC anchor when it
# starts >= RX_K = 17 cycles after the previous packet's own SE0->J *and*
# the line is still K (not back to J) at the +RX_J2=50 sample measured
# from where it started -- an offset-dependent condition, not a flat
# "any K-shaped glitch up to 50 cycles wide" one. So these offset=1 cases
# are safe at every width tested here regardless of width, for a
# different reason than being narrower than some threshold. A K-shaped
# disturbance of 18 cycles or more starting at offset >= 17 is a
# confirmed, separate finding
# (test_iss_k_glitch_18_cycle_residual_recovers_via_retry below,
# docs/USB_BRINGUP.md "What is still not covered"): it is accepted as a
# false SYNC anchor, so it does NOT belong in this "never lose the
# packet" set.
# ---------------------------------------------------------------------

@pytest.mark.parametrize("offset,width,dp", [
    (1, 1, 0), (21, 1, 0), (21, 3, 0), (45, 1, 0), (45, 3, 0), (51, 1, 0), (99, 1, 0), (149, 1, 0),
    # K-shaped (dp=1): all at offset=1, well before the RX_K=17
    # vulnerability window (small offsets only -- a K-shaped pulse this
    # wide barely fits the 2-bit-time floor's own ~66.7-cycle gap at all).
    (1, 1, 1), (1, 45, 1), (1, 49, 1), (1, 50, 1),
])
def test_iss_glitch_offsets_never_lose_the_next_packet(fw_words, offset, width, dp):
    """Every one of these (offset, width, dp=0) triples is a case the
    pre-fix firmware lost the next packet at (docs/USB_BRINGUP.md, risk
    2's own measured offsets: +1, +21, +45, +51 for the 2-bit gap, +149
    for a wider one); the fixed SYNC-hunt front end must accept all of
    them. Every dp=1 (K-shaped) case here is at offset=1 -- outside the
    SYNC hunt's own RX_K=17 vulnerability window -- so it is safe at
    every width tested here; this is not "a K-shaped disturbance up to 50
    cycles wide is universally safe" (see docs/USB_BRINGUP.md "What is
    still not covered" for that residual's real, offset-dependent scope).
    At the 2-bit-time host-gap floor with CNT_LATE == 0."""
    async def sc(h):
        g = G2
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(offset, width, 0, dp)), sc)
    assert h.errors == [], (offset, width, dp, h.errors)
    c = _counters(m)
    assert c["late"] == 0, (offset, width, dp, c)
    assert c["resets"] == 1, (offset, width, dp, "a short glitch must never register as a reset", c)


def test_iss_k_glitch_above_threshold_recovers_via_retry(fw_words):
    """Confirmed post-robustness-round finding (docs/USB_BRINGUP.md "What
    is still not covered"): a K-shaped disturbance (D- low, D+
    simultaneously high) of RX_K + 1 = 18 cycles or more is committed as
    a false SYNC anchor whenever the line still reads K at the SYNC-hunt
    front end's own RX_J2=50 qualification sample -- because it lasts
    51 cycles or more, or because the next real SYNC starts within about
    50 cycles -- the same electrical pattern as a real SYNC start, not an
    SE0 or a sub-RX_K spurious pulse. The PID decode that follows fails
    (the bus is actually idle), and the device's own error-recovery path
    does not re-arm the watcher until 8 bit times of idle, so the real
    SETUP that follows can be missed entirely -- recoverable by one host
    retry (USB 2.0 10.2.6, `control_read_r`), not a hard failure. The
    glitch offset (195-206) is chosen so it fits before the *first*
    SETUP attempt (the 8-bit-time gap after bus_reset) but not before any
    later packet's own tighter gap, so it fires exactly once -- this
    isolates the RX_J2 boundary itself rather than a persistent source
    repeatedly defeating the host's own retry budget (that effect is
    pinned separately by
    test_iss_k_glitch_repeating_exhausts_setup_retries). width=50 (the RX_J2 boundary's safe side)
    must need no retry at all; width=51/60 must recover with exactly the
    cost of one retry and no CRC/stuffing/late side effects."""
    g = BASE

    def scenario(offset, width):
        async def sc(h):
            await h.bus_reset()
            h.once = g["reset"]
            data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
            assert data == DEVICE_DESC, data.hex()
        return sc

    for offset, width, expect_retry in [(205, 50, False), (205, 51, True),
                                         (195, 60, True), (206, 60, True)]:
        m, h = _run(fw_words, ImpairedHost, dict(glitch=(offset, width, 0, 1)), scenario(offset, width))
        assert h.errors == [], (offset, width, h.errors)
        c = _counters(m)
        assert c["crc_err"] == 0 and c["stuff_err"] == 0, (offset, width, c)
        assert c["resets"] == 1, (offset, width, "must not register as a bus reset", c)
        if expect_retry:
            assert h.retries >= 1, (offset, width, "expected the false anchor to cost a host retry")
        else:
            assert h.retries == 0, (offset, width, "a 50-cycle K glitch must stay on RX_J2's safe side")


# ---------------------------------------------------------------------
# In-packet SYNC glitch (confirmed post-round finding, docs/USB_BRINGUP.md
# "What is still not covered"): every glitch case above lands strictly
# between packets (`ImpairedHost.glitch`'s own definition). A transient on
# the wire does not know a SYNC field from an idle line, so this sweeps
# `sync_glitch` (tempo_tb/models/usb.py) -- a one-shot disturbance overlaid
# onto an actual, currently-transmitting SETUP token's own SYNC field --
# every 8 cycles across the whole field, 3 widths and both polarities (a
# finer, exhaustive 810-case sweep -- every 2 cycles -- was run once by
# hand to calibrate this file's own step size and is not itself committed,
# for runtime; both found the same two outcomes and no others). What must
# hold in *every* case: the transfer always eventually succeeds
# (`control_read_r`'s own host retry policy, USB 2.0 10.2.6), no spurious
# bus-reset is ever counted, and the host peer model itself never reports
# a protocol error -- but a genuine CRC5 mismatch *is* sometimes correctly
# caught and counted (below), which is the CRC unit doing exactly its job
# against a token whose bits really were corrupted, not the false-anchor
# failure mode this section's risk-2 tests characterize; it is not
# asserted against here.
#
#   - most offsets (about 90% of this sweep): the disturbance is either
#     absorbed with no observable effect, or the SETUP is silently
#     dropped (no ACK, no response, every counter unchanged) and
#     recovered by exactly one host retry -- the same "confirmed safe"
#     outcome docs/USB_BRINGUP.md already reports for the between-packet
#     glitch cases.
#   - a narrow band inside SYNC bit index 5 (offset ~184, i.e. shortly
#     before edge 6 -- "Capture front end", docs/USB_BRINGUP.md) instead
#     lands past PID decode: the front end anchors on a real edge, the
#     token comes out with the wrong CRC5, and the device correctly
#     rejects it (CNT_CRCERR += 1) rather than silently dropping it --
#     `test_iss_sync_glitch_near_edge6_is_correctly_crc_rejected` below
#     pins this specific case.
# ---------------------------------------------------------------------

SYNC_BIT_CYCLES = [round(b * NOM_BIT) for b in range(8)]  # SYNC's 8 bit-slot starts, nominal rate


def _assert_sync_glitch_recovered(h, m, label):
    assert h.errors == [], (label, h.errors)
    c = _counters(m)
    assert c["resets"] == 1, (label, "must not register as a spurious reset", c)
    return c


@pytest.mark.parametrize("dp", [0, 1])  # 0 = SE0-shaped (D-/D+ both low), 1 = K-shaped
@pytest.mark.parametrize("width", [1, 2, 3])
@pytest.mark.parametrize("offset", range(0, 268, 8))
def test_iss_sync_glitch_inside_sync_field_stays_safe(fw_words, offset, width, dp):
    """A disturbance at every 8th cycle across SYNC's own ~267-cycle
    field, width 1-3 cycles, both SE0- and K-shaped, onto a real SETUP
    token's own SYNC field -- 102 combinations. See this section's own
    header for what must hold, and why a CRC5 rejection is not itself a
    failure here."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        h.sync_glitch = (offset, width, 0, dp)
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    _assert_sync_glitch_recovered(h, m, (offset, width, dp))


@pytest.mark.parametrize("dp", [0, 1])
@pytest.mark.parametrize("width", [1, 2, 3])
def test_iss_sync_glitch_near_edge6_is_correctly_crc_rejected(fw_words, width, dp):
    """Offset 184 (inside SYNC bit index 5, ~16 cycles before edge 6 --
    "Capture front end", docs/USB_BRINGUP.md) is the one place in the
    810-point calibration sweep (this section's own header) where the
    disturbance does not vanish or cause a silent drop: the front end
    still anchors on a real SYNC edge, but the corrupted bits before it
    carry into the token's own ADDR/ENDP/CRC5 field, so the device
    decodes a real (wrong) CRC5, correctly rejects it (`CNT_CRCERR`), and
    the host's retry then succeeds cleanly -- the CRC unit catching a
    genuinely corrupted token, not a hidden failure mode."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        h.sync_glitch = (184, width, 0, dp)
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    c = _assert_sync_glitch_recovered(h, m, (184, width, dp))
    assert c["crc_err"] == 1 and c["stuff_err"] == 0, (184, width, dp, c)
    assert h.retries >= 1, (184, width, dp, "the rejected token must cost a host retry")


# ---------------------------------------------------------------------
# Risk 3 (USB 2.0 8.5.3.3, Table 8-6, 9.4.6): a lost or corrupted host or
# device handshake in a control transfer must not break the transfer.
# ---------------------------------------------------------------------

def test_iss_control_recovery_lost_or_corrupted_last_ack(fw_words):
    for fault in ("drop", "corrupt"):
        async def sc(h, fault=fault):
            g = BASE
            await h.bus_reset()
            h.once = g["reset"]
            h.hs_fault = {2: fault}
            data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
            assert data == DEVICE_DESC, data.hex()

        m, h = _run(fw_words, ImpairedHost, {}, sc)
        assert h.errors == [], (fault, h.errors)
        assert _counters(m)["resets"] == 1, fault


def test_iss_control_recovery_retried_status_out(fw_words):
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        h.miss_dev_hs = {4}
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    assert h.retries >= 1


def test_iss_control_recovery_set_address_status_ack_lost(fw_words):
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        h.hs_fault = {0: "drop"}
        ok = await h.control_write_nd_r(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok, h.errors
        h.hs_fault = {}
        data, _ = await h.control_read_r(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert data == DEVICE_DESC, ("address never applied", data.hex())

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors


@pytest.mark.parametrize("n", [0, 1, 2])
def test_iss_control_recovery_early_status_stage(fw_words, n):
    """The host ends the data stage after `n` of the 3 DATA packets
    (n=2 is the ordinary case: a full, healthy transfer) instead of
    waiting for a short packet or wLength bytes; the device must accept
    the status OUT regardless, and remain healthy for a follow-up read."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g, status_after=n)
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, ("unhealthy after early status", data.hex())

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], (n, h.errors)


def test_iss_control_recovery_duplicate_data_discarded(fw_words):
    """8.6.4/Table 8-6: if the device misses our ACK for a data packet, it
    resends the *same* PID; the host must discard the duplicate (not
    double-count it) and ACK it again. Modelled here by having the host
    itself corrupt its own ACK for the first DATA packet (hs_fault), which
    makes the device resend PKT_DEV0 with the same DATA1 PID next."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        h.hs_fault = {0: "corrupt"}
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    assert any(e[0] == "dup_data" for e in h.events), h.events


# ---------------------------------------------------------------------
# Combined ("hub stack") impairment: several knobs at once, at the
# +/-0.25% rate corners, the worst realistic combination this design
# round measured (docs/USB_BRINGUP.md's hub-stack cases).
# ---------------------------------------------------------------------

@pytest.mark.parametrize("rate_ppm", [-2500.0, 2500.0])
def test_iss_hub_stack_combined_impairment(fw_words, rate_ppm):
    """SOP distortion, asymmetric consecutive-edge jitter, EOP dribble and
    a spec-floor SE0, all at once, at both rate corners -- the "hub A"
    style stack docs/USB_BRINGUP.md reports passing for this firmware."""
    async def sc(h):
        g = G2
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    hk = dict(rate_ppm=rate_ppm, sop=-3, jk=2, kj=-2, eop_delay=13, se0=34)
    m, h = _run(fw_words, ImpairedHost, hk, sc)
    assert h.errors == [], (rate_ppm, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, c)


# ---------------------------------------------------------------------
# Foreign traffic (part of the acceptance matrix, docs/USB_BRINGUP.md):
# another LS device's own downstream packets, relayed by the hub to every
# port including ours, must be silently ignored (CRC5 mismatch on
# ADDR+ENDP) at gaps down to the 2-bit-time floor.
# ---------------------------------------------------------------------

@pytest.mark.parametrize("gap_after", [2.0, 25.0])
def test_iss_foreign_traffic(fw_words, gap_after):
    async def sc(h):
        g = G2
        other = 0x05

        async def foreign():
            await h.token("SETUP", other, 0, g["next_host"], release=False)
            await h.data("DATA0", bytes([0x80, 6, 0, 1, 0, 0, 0x40, 0]), g["tok_data"])
            await h.idle_bits(gap_after)
            await h.token("OUT", other, 1, 2.0, release=False)
            await h.data("DATA1", bytes([0xFF, 0x7F, 0xFE, 0x00, 0x55, 0xAA, 0x01, 0x80]), g["tok_data"])
            await h.idle_bits(gap_after)
            await h.token("IN", other, 1, 2.0)
            await h.idle_bits(gap_after)
            await h.handshake("ACK", 2.0)
            h.once = 2.0

        await h.bus_reset()
        h.once = g["reset"]
        await foreign()
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], (gap_after, h.errors)
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, (gap_after, c)


# ---------------------------------------------------------------------
# Regression: the host-gap floor across the previous round's own matrix
# (every gap in [2.0, 7.5] bit times, both rate corners, both source EOP
# widths) must still pass -- this is what the robustness-round changes to
# the capture front end and EOP judgement must not break.
# ---------------------------------------------------------------------

@pytest.mark.parametrize("gap", [2.0, 3.5, 5.0, 7.5])
@pytest.mark.parametrize("rate_ppm,eop_ns", [(0.0, 1333.3), (2500.0, 1250.0), (-2500.0, 1500.0)])
def test_iss_regression_gap_matrix(fw_words, gap, rate_ppm, eop_ns):
    g = dict(tok_data=gap, hs=max(gap, 2.0), next_dev=gap, next_host=gap,
             reset=max(gap, 2.0), ka=None, ka_pre=gap)

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()
        await h.bus_reset(gap_bits=g["next_host"])
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok, h.errors
        data, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, eop_se0_ns=eop_ns), sc)
    assert h.errors == [], (gap, rate_ppm, eop_ns, h.errors)
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, (gap, rate_ppm, eop_ns, c)
    assert c["resets"] == 2, (gap, rate_ppm, eop_ns, c)
    for ta in h.turnarounds:
        assert 2.0 <= ta <= 6.5, (gap, rate_ppm, eop_ns, "turnaround out of range", ta)


# ---------------------------------------------------------------------
# Sampling margins (docs/USB_BRINGUP.md "Receive sampling"): random
# jitter, D+ skew, J->K/K->J edge offset, host rate and SOP distortion,
# each guarding one of that section's measured numbers against silent
# regression. A "stuffed" variant of several repeats the same knob
# against a maximally bit-stuffed 8-byte SETUP (0x80, 0x06, 0xFFFF,
# 0xFFFF, 0xFFFF -- every payload byte after the opcode all-1s, the
# worst case for the SYNC-anchor's own byte/stuff-bit count arithmetic),
# which the critic's own harness confirmed narrows several of these
# margins slightly.
# ---------------------------------------------------------------------

def _stuffed_setup_scenario(g):
    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        await h.control_read(0x00, 0, 0x80, 0x06, 0xFFFF, 0xFFFF, 0xFFFF, g)
    return sc


@pytest.mark.parametrize("seed", range(1, 9))
@pytest.mark.parametrize("rate_ppm,jit", [
    (-2500.0, 3), (2500.0, 3),   # +/-0.25% corners: measured margin +/-4
    (-500.0, 6), (500.0, 6),     # +/-0.05% corners: measured margin +/-7
])
def test_iss_sampling_random_jitter_enumeration(fw_words, rate_ppm, jit, seed):
    """Random per-edge jitter must not lose a packet on ordinary
    enumeration, for every one of 8 seeds, at +/-3 cycles on the
    +/-0.25% rate corners and +/-6 at +/-0.05% -- inside the measured
    +/-4/+/-7 margins (docs/USB_BRINGUP.md "Receive sampling")."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, jit=jit, seed=seed), sc)
    assert h.errors == [], (rate_ppm, jit, seed, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, jit, seed, c)


@pytest.mark.parametrize("seed", range(1, 9))
@pytest.mark.parametrize("rate_ppm,jit", [
    (-2500.0, 3), (2500.0, 3),
    (-500.0, 6), (500.0, 6),
])
def test_iss_sampling_random_jitter_stuffed_setup(fw_words, rate_ppm, jit, seed):
    """Same margin as test_iss_sampling_random_jitter_enumeration, against
    a maximally bit-stuffed SETUP -- the stuffed-SETUP jitter margin
    measured is +/-3 at -0.25% (docs/USB_BRINGUP.md "Receive sampling"),
    so this stays inside it at every corner tested here."""
    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, jit=jit, seed=seed),
                _stuffed_setup_scenario(BASE))
    assert h.errors == [], (rate_ppm, jit, seed, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, jit, seed, c)


@pytest.mark.parametrize("dp_skew", [-12, 12])
@pytest.mark.parametrize("rate_ppm", [-2500.0, -500.0, 0.0, 500.0, 2500.0])
def test_iss_sampling_dp_skew_margin(fw_words, rate_ppm, dp_skew):
    """D+ skew of +/-12 cycles, at every rate corner, must not lose a
    packet -- inside the measured -15..+17 cycle margin (T_LST 210 ns,
    docs/USB_BRINGUP.md "Receive sampling")."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, dp_skew=dp_skew), sc)
    assert h.errors == [], (rate_ppm, dp_skew, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, dp_skew, c)


@pytest.mark.parametrize("offset", [-6, 6])
@pytest.mark.parametrize("rate_ppm", [-2500.0, -500.0, 0.0, 500.0, 2500.0])
def test_iss_sampling_jk_kj_margin(fw_words, rate_ppm, offset):
    """J->K and K->J edge offsets of +/-6 cycles, each on its own (the
    other left at 0), at every rate corner, must not lose a packet --
    inside the measured -8..+15 (at -0.25%) / -16..+8 (at +0.25%) cycle
    margin (T_DJR1 75 ns, docs/USB_BRINGUP.md "Receive sampling")."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    for hk in (dict(rate_ppm=rate_ppm, jk=offset), dict(rate_ppm=rate_ppm, kj=offset)):
        m, h = _run(fw_words, ImpairedHost, hk, sc)
        assert h.errors == [], (rate_ppm, offset, hk, h.errors)
        c = _counters(m)
        assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, offset, hk, c)


@pytest.mark.parametrize("rate_ppm", [-4000.0, 4000.0])
def test_iss_sampling_rate_margin_enumeration(fw_words, rate_ppm):
    """Host bit rate of +/-0.4% (four times the USB 2.0 full-speed-host
    tolerance of +/-0.25%, 7.1.11) must not lose a packet on ordinary
    enumeration -- inside the measured -0.50..+0.55% margin (docs/
    USB_BRINGUP.md "Receive sampling")."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm), sc)
    assert h.errors == [], (rate_ppm, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, c)


@pytest.mark.parametrize("rate_ppm", [-4000.0, 4000.0])
def test_iss_sampling_rate_margin_stuffed_setup(fw_words, rate_ppm):
    """Same +/-0.4% margin as test_iss_sampling_rate_margin_enumeration,
    against a maximally bit-stuffed SETUP -- inside the measured
    -0.45..+0.50% stuffed-SETUP margin (docs/USB_BRINGUP.md "Receive
    sampling")."""
    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm), _stuffed_setup_scenario(BASE))
    assert h.errors == [], (rate_ppm, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, c)


@pytest.mark.parametrize("sop", [-10, 10])
@pytest.mark.parametrize("rate_ppm", [-2500.0, -500.0, 0.0, 500.0, 2500.0])
def test_iss_sampling_sop_margin(fw_words, rate_ppm, sop):
    """SOP (first-edge) distortion of +/-10 cycles, at every rate corner,
    must not lose a packet -- inside the measured -17..at least +30
    cycle margin (T_LSOP +/-3 cycles/+/-60 ns, docs/USB_BRINGUP.md
    "Receive sampling")."""
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=rate_ppm, sop=sop), sc)
    assert h.errors == [], (rate_ppm, sop, h.errors)
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, (rate_ppm, sop, c)


def test_iss_stuffed_setup_eop_window_edge(fw_words):
    """docs/USB_BRINGUP.md's EOP start-time window narrows to [-11, 20]
    at -0.25% for a maximally bit-stuffed SETUP (against [-11, 22] for an
    ordinary packet); delay 20 must still pass, confirmed on RTL (delay
    22 fails -- not asserted here, since this file only pins the
    documented-safe edge, not the failing one)."""
    m, h = _run(fw_words, ImpairedHost, dict(rate_ppm=-2500.0, se0=34, eop_delay=20),
                _stuffed_setup_scenario(BASE))
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["late"] == 0 and c["crc_err"] == 0 and c["stuff_err"] == 0, c


# ---------------------------------------------------------------------
# Documented-limitation regressions (docs/USB_BRINGUP.md "What is still
# not covered"): both false-SYNC-anchor residuals recover via one host
# retry with every counter clean, and must keep doing exactly that (not
# silently start losing the packet outright, and not silently stop
# needing the retry at all, which would mean the residual had vanished
# and this test should be tightened).
# ---------------------------------------------------------------------

def test_iss_k_glitch_18_cycle_residual_recovers_via_retry(fw_words):
    """A K-shaped disturbance of 18 cycles or more, starting >= RX_K = 17
    cycles after the previous packet's own SE0->J (so it is still K, not
    yet back to J, at the SYNC hunt's own +50 sample), is a confirmed
    false-SYNC anchor in a 2-bit-time host gap (docs/USB_BRINGUP.md "What
    is still not covered"). glitch=(20, 20, 0, 1): the disturbance only
    actually lands before the very first SETUP after bus_reset (self.last
    == "host" there); every retried SETUP that follows is preceded by the
    device's own ACK/NAK (self.last == "dev"), where the same offset is
    inside the 1.2-bit-time guard that keeps a glitch from overlapping
    the device's own trailing EOP drive, so it is not re-injected -- the
    single occurrence costs exactly one host retry, not the host's whole
    budget."""
    g = G2

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(20, 20, 0, 1)), sc)
    assert h.errors == [], h.errors
    assert h.retries == 1, ("expected exactly one retry", h.retries)
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c
    assert c["resets"] == 1, c


def test_iss_se0_glitch_late_kj_residual_recovers_via_retry(fw_words):
    """A 1-cycle SE0-shaped glitch 16-17 cycles before the next SYNC, with
    the host's K->J edges 2 cycles (40 ns) late, is the second confirmed
    false-SYNC-anchor residual (docs/USB_BRINGUP.md "What is still not
    covered"; confirmed on RTL, kj=+2 with a glitch at +50). Unlike the
    K-shaped residual above, this offset (50) is past the 1.2-bit-time
    device-EOP guard, so with `kj` held constant the disturbance recurs
    identically before every retried SETUP too, losing the SETUP's own
    ACK every time -- bounded by `control_read`'s SETUP retry loop, so it
    still exhausts the host's retry budget and reports an error rather
    than recovering (unlike the K-shaped residual's own repeating case,
    docs/USB_BRINGUP.md "What is still not covered", which livelocks the
    IN-stage dup-DATA loop instead of tripping any retry count) -- this
    test isolates one occurrence instead, clearing the glitch once the
    first attempt has failed, and checks that the very next attempt then
    recovers cleanly, exactly like a real, non-repeating transient
    would."""
    g = G2

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert h.errors, "expected the first attempt to lose the packet (SETUP not ACKed)"
        h.errors = []
        h.glitch = None
        data2, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data2 == DEVICE_DESC, data2.hex()

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(50, 1, 0, 0), kj=2), sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c
    assert c["resets"] == 1, c


def test_iss_glitch_repeats_before_every_packet_can_livelock(fw_words):
    """Review-3 confirmed finding, more severe than the two false-anchor
    residuals above (docs/USB_BRINGUP.md "What is still not covered"):
    `ImpairedHost.glitch` is not one-shot, so a K-shaped disturbance
    positioned at the same offset after every packet's own SE0-to-J fires
    before every retried packet too, not just the first. At width 18-26
    cycles and offset ~40-48 cycles after the previous SE0-to-J (in a
    2-bit-time gap; the same phase in wider gaps too) this makes the
    device re-send the identical DATA1 response forever: the host's own
    8.6.4 duplicate-DATA rule (discard, ACK, ask again) never advances
    `control_read_r`'s per-transaction error count, so its 3-try budget
    (USB 2.0 10.2.6) never trips -- a livelock, not "one extra retry" or
    even "exhausts the host's three tries". glitch=(44, 20, 0, 1) at G2
    pins this exact band. `control_read_r` now bounds a run of
    consecutive duplicate-DATA responses (like its NAK limit), so this
    must end with a `UsbProtocolError` once that bound is hit -- not
    hang forever -- and must NOT report success (the device never
    delivers the actual descriptor)."""
    g = G2

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        return await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(44, 20, 0, 1)), sc)
    assert h.errors, "expected the repeating false anchor to eventually raise a UsbProtocolError, not recover silently"
    assert any(isinstance(e, UsbProtocolError) for e in h.errors), h.errors


def test_iss_k_glitch_repeating_exhausts_setup_retries(fw_words):
    """Known limitation, pinned so it cannot change silently
    (docs/USB_BRINGUP.md "What is still not covered"): a K-shaped
    disturbance (D- low, D+ high) that repeats at the same phase before
    every host packet, and is committed as a false SYNC anchor each time
    (18 cycles or more, with the line still K at the hunt's RX_J2 = 50
    sample: it lasts 51 cycles or more, or the real SYNC starts within
    about 50 cycles), takes the SETUP token of every attempt, so the host
    never sees an ACK and gives up after its own 3 tries (USB 2.0 10.2.6,
    `control_read_r`'s max_errors). This differs from
    test_iss_k_glitch_above_threshold_recovers_via_retry, whose glitch
    fits only before the first SETUP and so costs exactly one retry, and
    from test_iss_glitch_repeats_before_every_packet_can_livelock, where a
    narrower band lets the SETUP through and loops the data stage instead.
    Points from the ISS sweep of width x offset (BASE: widths >= 51 from
    about 50 cycles after the previous SE0-to-J to where they still end
    before the next SYNC; widths 18-40 only in the last ~50 cycles before
    it; G2: widths >= 18 at offset ~50). What must hold at each: the
    failure is the bounded "SETUP not ACKed after retries" (no hang, no
    false success), the descriptor is never delivered, nothing is taken
    for a bus reset or counted as CRC/stuffing/late, and every attempt's
    false anchor is visible in CNT_RUNERR or CNT_EOPERR. Control: the same
    disturbance at 50 cycles, back to J at the RX_J2 sample, costs nothing."""
    cases = [
        ("BASE", BASE, (150, 51, 0, 1)),
        ("BASE", BASE, (150, 60, 0, 1)),
        ("BASE", BASE, (100, 51, 0, 1)),
        ("BASE", BASE, (190, 51, 0, 1)),
        ("BASE", BASE, (210, 26, 0, 1)),
        ("G2", G2, (50, 18, 0, 1)),
        ("G2", G2, (50, 60, 0, 1)),
    ]
    for name, g, glitch in cases:
        result = {}

        async def sc(h, g=g, result=result):
            await h.bus_reset()
            h.once = g["reset"]
            result["r"] = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)

        m, h = _run(fw_words, ImpairedHost, dict(glitch=glitch), sc)
        where = (name, glitch)
        assert [str(e) for e in h.errors] == ["SETUP not ACKed after retries"], (where, h.errors)
        assert h.retries == h.max_errors == 3, (where, h.retries)
        assert result["r"][0] == b"", (where, "the descriptor must not be delivered")
        c, d = _counters(m), _diag_counters(m)
        assert c["resets"] == 1, (where, "must not register as a bus reset", c)
        assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, (where, c)
        assert c["pkt_ok"] == 0, (where, c)
        assert d["run_err"] + d["eop_err"] >= h.max_errors, (where, "each attempt's false anchor must be counted", d)

    # control: a 50-cycle K disturbance at the same phase is back to J by the RX_J2 sample
    result = {}

    async def sc_ok(h, result=result):
        await h.bus_reset()
        h.once = BASE["reset"]
        result["r"] = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, BASE)

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(150, 50, 0, 1)), sc_ok)
    assert h.errors == [] and h.retries == 0, (h.errors, h.retries)
    assert result["r"][0] == DEVICE_DESC, result["r"][0].hex()


# ---------------------------------------------------------------------
# FIRMWARE 4 (fw/examples/usb_ls_device.s td_setup, PENDACT cleared on
# every new SETUP, 9.4.6): a host that ACKs SET_ADDRESS's own SETUP+DATA0
# stage but never sends the status-stage IN abandons the pending address
# change (docs/USB_BRINGUP.md "What is still not covered", "Abandoned
# SET_ADDRESS"). Before the fix, PENDACT stayed set and the very next
# transfer -- still addressed to 0, since the new address never took
# effect -- had its own status stage fail when PENDACT applied the
# address mid-transfer. After the fix this now passes.
# ---------------------------------------------------------------------

def test_iss_abandoned_set_address_then_get_descriptor_at_addr0(fw_words):
    """Now passing (FIRMWARE 4): td_setup clears PENDACT on every new
    SETUP, so an abandoned SET_ADDRESS no longer strands the next
    transfer's own status stage."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        setup = bytes([0x00, 0x05, 0x3F, 0x00, 0x00, 0x00, 0x00, 0x00])
        await h._pre_token(g)
        await h.token("SETUP", 0x00, 0, h._tok_gap(g), release=False)
        await h.data("DATA0", setup, g["tok_data"])
        hs = await h.expect()
        assert hs["pid"] == "ACK", hs
        data, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c
    assert c["resets"] == 1, c


# ---------------------------------------------------------------------
# FIRMWARE 7 (GET_STATUS/GET_CONFIGURATION/GET_INTERFACE, precomputed via
# tools/tempo/usb_pktgen.py -- test_usb_model.py's own regenerate/decode
# test covers the PKT_STATUS0/PKT_CONFIG0/PKT_CONFIG1/PKT_IFACE0 records;
# and the control-write-data-stage STALL, sdd_wcheck): enumeration
# sequences the way Linux and Windows actually issue them, not just this
# file's own minimal GET_DESCRIPTOR/SET_ADDRESS/SET_CONFIGURATION script.
# ---------------------------------------------------------------------

def test_iss_enumeration_sequence_linux_style(fw_words):
    """GET_DESCRIPTOR(device, wLength=64); SET_ADDRESS; GET_DESCRIPTOR
    (device, 18); GET_DESCRIPTOR(config, 9); GET_DESCRIPTOR(config, 255);
    GET_DESCRIPTOR(string index 0, the language-ID list, 255) -- STALLed,
    since this device declares no strings; GET_STATUS(device) -- 0x0000;
    SET_CONFIGURATION(1); GET_CONFIGURATION -- now 1."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        d, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert d == DEVICE_DESC, d.hex()
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok, h.errors
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert d == DEVICE_DESC, d.hex()
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 9, g)
        assert d == CONFIG_DESC, d.hex()
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 255, g)
        assert d == CONFIG_ALL, d.hex()
        d, pids = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0300, 0x0000, 255, g)
        assert "STALL" in pids, pids
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()
        ok = await h.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x08, 0x0000, 0x0000, 1, g)
        assert d == b"\x01", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c
    assert c["resets"] == 1, c


def test_iss_enumeration_sequence_windows_style(fw_words):
    """GET_DESCRIPTOR(device, wLength=8) -- the old-style first-8-bytes
    probe before a bus reset; SET_ADDRESS; GET_DESCRIPTOR(device, 18);
    GET_DESCRIPTOR(config, 9); GET_DESCRIPTOR(config, 255);
    GET_DESCRIPTOR(string 0xEE, the Microsoft OS descriptor, 255) --
    STALLed; GET_DESCRIPTOR(string 0, 255) -- also STALLed;
    SET_CONFIGURATION(1); GET_INTERFACE(0) -- now 0."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        d, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 8, g)
        assert d == DEVICE_DESC[:8], d.hex()
        await h.bus_reset(gap_bits=g["next_host"])
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok, h.errors
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert d == DEVICE_DESC, d.hex()
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 9, g)
        assert d == CONFIG_DESC, d.hex()
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 255, g)
        assert d == CONFIG_ALL, d.hex()
        d, pids = await h.control_read(0x3F, 0, 0x80, 0x06, 0x03EE, 0x0409, 255, g)
        assert "STALL" in pids, pids
        d, pids = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0300, 0x0000, 255, g)
        assert "STALL" in pids, pids
        ok = await h.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors
        d, _ = await h.control_read(0x3F, 0, 0x81, 0x0A, 0x0000, 0x0000, 1, g)
        assert d == b"\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c
    assert c["resets"] == 2, c


def test_iss_get_status_get_configuration_get_interface(fw_words):
    """GET_STATUS(device/endpoint) always reads 0x0000 (bus-powered, no
    remote wakeup, nothing halted); GET_STATUS(interface 0) STALLs in the
    Address state, since the interface does not exist until the device is
    configured (USB 2.0 9.4.5 Request Error), and reads 0x0000 once
    configured. GET_CONFIGURATION reads 0 in the Address state and 1 once
    configured; GET_INTERFACE is STALLed before configuration and reads 0
    (the only interface's only alternate setting) after (USB 2.0
    9.4.2/9.4.4/9.4.5)."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        for bm in (0x80, 0x82):
            d, _ = await h.control_read(0x00, 0, bm, 0x00, 0x0000, 0x0000, 2, g)
            assert d == b"\x00\x00", (bm, d.hex())
        # GET_STATUS(interface 0) in the Address state: no interface
        # exists yet, so this is a Request Error (9.4.5) -- STALL, not
        # 0x0000.
        d, pids = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0000, 2, g)
        assert "STALL" in pids, pids
        d, _ = await h.control_read(0x00, 0, 0x80, 0x08, 0x0000, 0x0000, 1, g)
        assert d == b"\x00", d.hex()
        d, pids = await h.control_read(0x00, 0, 0x81, 0x0A, 0x0000, 0x0000, 1, g)
        assert "STALL" in pids, pids
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors
        d, _ = await h.control_read(0x00, 0, 0x80, 0x08, 0x0000, 0x0000, 1, g)
        assert d == b"\x01", d.hex()
        d, _ = await h.control_read(0x00, 0, 0x81, 0x0A, 0x0000, 0x0000, 1, g)
        assert d == b"\x00", d.hex()
        # GET_STATUS(interface 0) now that the device is configured.
        d, _ = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_get_status_get_interface_invalid_recipient_stalls(fw_words):
    """Confirmed-finding regression: GET_STATUS and GET_INTERFACE must
    validate wIndex, not just bmRequestType's device-to-host bit (USB 2.0
    9.4.4/9.4.5 Request Error). Before this fix, a GET_STATUS naming a
    nonexistent interface/endpoint or using the Other recipient encoding
    (bmRequestType bits 1:0 == 3; USB 2.0 Table 9-2 names recipient 3
    "Other", not "reserved" -- 4-31 are reserved), and a GET_INTERFACE
    naming any interface but 0, were all answered 0x0000/0x00 as if they
    named the device's one real interface/endpoint -- instead of the
    required protocol STALL."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors  # SET_CONFIGURATION(1): interface/endpoint 0 now exist

        # GET_STATUS, interface recipient, a nonexistent interface (5).
        d, pids = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0005, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_STATUS, the Other recipient (bmRequestType bits 1:0 == 3;
        # USB 2.0 Table 9-2 -- not "reserved", which is 4-31).
        d, pids = await h.control_read(0x00, 0, 0x83, 0x00, 0x0000, 0x0000, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_STATUS, endpoint recipient, a nonexistent endpoint (EP1 IN).
        d, pids = await h.control_read(0x00, 0, 0x82, 0x00, 0x0000, 0x0081, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_STATUS, endpoint recipient, EP0 IN (0x80) still answers --
        # not to be confused with the Other-recipient encoding above.
        d, _ = await h.control_read(0x00, 0, 0x82, 0x00, 0x0000, 0x0080, 2, g)
        assert d == b"\x00\x00", d.hex()
        # GET_INTERFACE naming any interface but 0.
        d, pids = await h.control_read(0x00, 0, 0x81, 0x0A, 0x0000, 0x0009, 1, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_INTERFACE(0) still answers normally right afterwards.
        d, _ = await h.control_read(0x00, 0, 0x81, 0x0A, 0x0000, 0x0000, 1, g)
        assert d == b"\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_get_status_get_interface_windex_high_byte_stalls(fw_words):
    """Confirmed-finding regression: the wIndex validation above only
    checked wIndex's low byte (RXBUF+20); it never looked at the high
    byte (RXBUF+24), so a GET_STATUS(interface/endpoint) or
    GET_INTERFACE naming a wIndex with a non-zero high byte -- e.g.
    0x0100 or 0x0180, neither of which names interface 0 or endpoint 0
    -- was answered as if wIndex were 0 instead of STALLed (USB 2.0
    9.4.4/9.4.5 Request Error)."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors  # SET_CONFIGURATION(1): interface/endpoint 0 now exist

        # GET_STATUS, interface recipient, wIndex low byte 0 (names
        # interface 0) but a non-zero high byte.
        d, pids = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0100, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_STATUS, endpoint recipient, wIndex low byte 0x80 (names
        # EP0 IN) but a non-zero high byte.
        d, pids = await h.control_read(0x00, 0, 0x82, 0x00, 0x0000, 0x0180, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        # GET_INTERFACE, wIndex low byte 0 (names the only interface)
        # but a non-zero high byte.
        d, pids = await h.control_read(0x00, 0, 0x81, 0x0A, 0x0000, 0x0100, 1, g)
        assert pids == ["STALL"], (pids, d.hex())
        # A plain GET_STATUS(interface 0) still answers right afterwards.
        d, _ = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_get_status_type_and_reserved_recipient_stalls(fw_words):
    """Confirmed-finding regression: GET_STATUS must validate
    bmRequestType's type field (bits 6:5), not just its recipient (USB
    2.0 9.4 Request Error). Before this fix, only bmRequestType bits 1:0
    were checked, so a class (0xA0/0xA1, type bits == 1) or vendor
    (0xC0/0xC1/0xC2, type bits == 2) or reserved-type (0xE0, type bits ==
    3) request whose bRequest happened to be 0, and the reserved
    recipient value 4 (0x84; USB 2.0 Table 9-2 names only 0-3 -- device,
    interface, endpoint, Other -- so 4-31 are reserved), were all
    answered 0x0000 as if they were a standard-type GET_STATUS naming a
    real recipient."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors  # SET_CONFIGURATION(1): interface/endpoint 0 now exist

        for bm in (0x84, 0xA0, 0xA1, 0xC0, 0xC1, 0xC2, 0xE0):
            d, pids = await h.control_read(0x00, 0, bm, 0x00, 0x0000, 0x0000, 2, g)
            assert pids == ["STALL"], (bm, pids, d.hex())
        # A plain GET_STATUS(device) still answers right afterwards.
        d, _ = await h.control_read(0x00, 0, 0x80, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_get_status_interface_address_state_stalls(fw_words):
    """Confirmed-finding regression: GET_STATUS(interface 0) in the
    Address state (before SET_CONFIGURATION) is a Request Error (USB 2.0
    9.4.5 -- an interface does not exist until the device is configured).
    Before this fix it answered 0x0000 as if interface 0 already existed;
    GET_STATUS(device/endpoint) is unaffected either way."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        d, pids = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0000, 2, g)
        assert pids == ["STALL"], (pids, d.hex())
        d, _ = await h.control_read(0x00, 0, 0x80, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()
        d, _ = await h.control_read(0x00, 0, 0x82, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()
        ok = await h.control_write_no_data(0x00, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok, h.errors  # SET_CONFIGURATION(1): interface 0 now exists
        d, _ = await h.control_read(0x00, 0, 0x81, 0x00, 0x0000, 0x0000, 2, g)
        assert d == b"\x00\x00", d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_control_write_data_stage_stalled(fw_words):
    """FIRMWARE 7 (sdd_wcheck/td_out_wstall/dd_wstall): a control write
    this device does not implement (bRequest 7, SET_DESCRIPTOR, chosen
    only because it is unused here) with a 1..8-byte data stage is ACKed
    at its own SETUP, then explicitly STALLed on the OUT DATA packet that
    carries the write's data, instead of the pre-existing silent timeout
    (docs/USB_BRINGUP.md "Standard requests"). An ordinary transfer right
    afterwards, with no intervening bus reset, still completes cleanly."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        setup = bytes([0x00, 0x07, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00])
        await h._pre_token(g)
        await h.token("SETUP", 0x00, 0, h._tok_gap(g), release=False)
        await h.data("DATA0", setup, g["tok_data"])
        hs = await h.expect()
        assert hs["pid"] == "ACK", hs
        await h.token("OUT", 0x00, 0, h._tok_gap(g), release=False)
        await h.data("DATA1", bytes([1, 2, 3, 4]), g["tok_data"])
        hs2 = await h.expect()
        assert hs2["pid"] == "STALL", hs2
        d, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert d == DEVICE_DESC, d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


# ---------------------------------------------------------------------
# FIRMWARE 6 (CNT_EOPERR/CNT_RUNERR, tl_bad/rxpid_err): every clean
# transfer elsewhere in this file already implicitly exercises both
# staying 0; here they must actually increment for the error each is
# meant to catch, and only that one.
# ---------------------------------------------------------------------

def test_iss_diagnostic_counters_stay_clean_on_clean_traffic(fw_words):
    async def sc(h):
        g = BASE
        await h.bus_reset()
        h.once = g["reset"]
        d, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert d == DEVICE_DESC, d.hex()

    m, h = _run(fw_words, ImpairedHost, {}, sc)
    assert h.errors == [], h.errors
    d = _diag_counters(m)
    assert d == dict(eop_err=0, run_err=0), d


def test_iss_cnt_eoperr_counts_a_rejected_eop(fw_words):
    """A packet whose PID/data decodes cleanly (no CRC/stuffing error) but
    whose EOP lands well outside every sample's acceptance window (a gross
    `eop_delay`, far past the measured windows in docs/USB_BRINGUP.md)
    increments CNT_EOPERR."""
    g = BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)

    m, h = _run(fw_words, ImpairedHost, dict(se0=34, eop_delay=100), sc)
    d = _diag_counters(m)
    c = _counters(m)
    assert d["eop_err"] >= 1, d
    assert c["crc_err"] == 0 and c["stuff_err"] == 0, c


def test_iss_cnt_runerr_counts_a_pid_decode_error(fw_words):
    """The K-glitch false-SYNC-anchor residual (docs/USB_BRINGUP.md "What
    is still not covered") anchors on noise, not a real SYNC; the "PID"
    decoded off the back of it is really idle J and fails as a run-length
    overrun -- CNT_RUNERR (or, depending on exactly where the noise lands,
    CNT_EOPERR) counts it, and the transfer still recovers via one host
    retry (test_iss_k_glitch_18_cycle_residual_recovers_via_retry)."""
    g = G2

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        data, _ = await h.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert data == DEVICE_DESC, data.hex()

    m, h = _run(fw_words, ImpairedHost, dict(glitch=(20, 20, 0, 1)), sc)
    assert h.errors == [], h.errors
    d = _diag_counters(m)
    assert d["run_err"] >= 1 or d["eop_err"] >= 1, d


# ---------------------------------------------------------------------
# EP1 (review R-26): the configuration descriptor declares endpoint 0x81
# (interrupt IN). Once SET_CONFIGURATION(1) has been accepted an IN token
# to address, EP1 must be answered (NAK: nothing to send, USB 2.0 8.4.5 /
# 5.7.1) inside the low-speed turnaround window the host model checks
# ([2, 6.5] bit times, 7.1.18.1); before configuration, and for any other
# endpoint, token PID or address, the device stays silent.
# ---------------------------------------------------------------------

async def _ep1_script(h, g, out):
    """Drive the whole EP1 sequence on host `h` with gap profile `g`;
    `out` collects the measured turnarounds (bit times)."""
    async def silent(pid, addr, ep, what):
        await h.token(pid, addr, ep, g["next_host"])
        r = await h.expect(timeout_bits=40)
        assert r["pid"] is None, f"{what}: device answered {r}"

    await h.bus_reset()
    h.once = g["reset"]
    ok = await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
    assert ok, h.errors
    # addressed but not configured: EP1 does not exist yet
    await silent("IN", 0x3F, 1, "IN EP1 before SET_CONFIGURATION")
    ok = await h.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
    assert ok, h.errors
    n0 = len(h.turnarounds)
    for i in range(3):          # NAK is stateless: repeated polls all NAK
        await h.token("IN", 0x3F, 1, g["next_dev"])
        r = await h.expect()
        assert r["pid"] == "NAK", f"IN EP1 poll {i} after SET_CONFIGURATION: {r}"
    out["ep1"] = list(h.turnarounds[n0:])
    # everything else stays silent
    await silent("IN", 0x3F, 2, "IN EP2")
    await silent("IN", 0x05, 1, "IN EP1 of another address")
    await silent("OUT", 0x3F, 1, "OUT EP1")
    await silent("SETUP", 0x3F, 1, "SETUP EP1")
    await silent("IN", 0x00, 1, "IN EP1 of address 0 after SET_ADDRESS")
    # EP0 untouched; an EP1 poll in the middle of a control read does not
    # disturb it: SETUP+DATA, IN EP1 (NAK), then the EP0 IN sequence.
    await h.token("SETUP", 0x3F, 0, g["next_host"], release=False)
    await h.data("DATA0", bytes([0x80, 6, 0, 1, 0, 0, 0x12, 0]), g["tok_data"])
    r = await h.expect()
    assert r["pid"] == "ACK", r
    await h.token("IN", 0x3F, 1, g["next_dev"])
    r = await h.expect()
    assert r["pid"] == "NAK", r
    out["ep1_mid"] = h.turnarounds[-1]
    got = None
    for _ in range(4):          # EP0: NAK-then-retry, then DATA1
        await h.token("IN", 0x3F, 0, g["next_dev"])
        r = await h.expect()
        if r["pid"] == "DATA1":
            got = r["payload"]
            break
        assert r["pid"] == "NAK", r
    assert got == DEVICE_DESC[:8], got
    # a bus reset returns to the Default state: EP1 is silent again
    await h.bus_reset(gap_bits=g["next_host"])
    h.once = g["reset"]
    await silent("IN", 0x00, 1, "IN EP1 after bus reset")


@pytest.mark.parametrize("gap", [2.0, 3.5, 7.5])
@pytest.mark.parametrize("rate_ppm,eop_ns", [(0.0, 1333.3), (2500.0, 1250.0), (-2500.0, 1500.0)])
def test_iss_ep1_nak_after_configuration(fw_words, gap, rate_ppm, eop_ns):
    g = dict(tok_data=gap, hs=max(gap, 2.0), next_dev=gap, next_host=gap, ka=None, ka_pre=gap, reset=8.0)
    out = {}

    async def sc(h):
        await _ep1_script(h, g, out)

    m, h = _run(fw_words, UsbLsHostModel, dict(rate_ppm=rate_ppm, eop_se0_ns=eop_ns), sc)
    assert h.errors == [], (gap, rate_ppm, h.errors)
    seen = out["ep1"] + [out["ep1_mid"]]
    assert len(seen) == 4 and all(TA_MIN <= t <= TA_MAX for t in seen), seen
    c = _counters(m)
    assert c["crc_err"] == 0 and c["stuff_err"] == 0 and c["late"] == 0, c


def test_iss_ep1_nak_turnaround_report(fw_words, capsys):
    """Prints the measured EP1-NAK turnarounds next to the EP0 NAK's (same
    anchor: they must agree) at the 2-bit floor and a relaxed gap."""
    rows = []
    for gap in (2.0, 7.5):
        g = dict(tok_data=gap, hs=max(gap, 2.0), next_dev=gap, next_host=gap, ka=None, ka_pre=gap, reset=8.0)
        out = {}

        async def sc(h):
            await _ep1_script(h, g, out)
            # EP0 NAK for comparison: SETUP, ACK, IN EP0 (first IN is a NAK)
            await h.token("SETUP", 0x00, 0, g["next_host"], release=False)
            await h.data("DATA0", bytes([0x80, 6, 0, 1, 0, 0, 0x12, 0]), g["tok_data"])
            assert (await h.expect())["pid"] == "ACK"
            await h.token("IN", 0x00, 0, g["next_dev"])
            assert (await h.expect())["pid"] == "NAK"
            out["ep0"] = h.turnarounds[-1]

        m, h = _run(fw_words, UsbLsHostModel, {}, sc)
        assert h.errors == [], h.errors
        rows.append((gap, min(out["ep1"]), max(out["ep1"]), out["ep0"]))
        assert abs(out["ep1"][0] - out["ep0"]) < 0.25, (out["ep1"], out["ep0"])
    with capsys.disabled():
        for gap, lo, hi, ep0 in rows:
            print(f"ep1_nak gap={gap}: EP1 turnaround {lo:.3f}..{hi:.3f} bit times, EP0 NAK {ep0:.3f}"
                  f" (limit [{TA_MIN}, {TA_MAX}])")


# Planted faults: the EP1 script above must fail on each of these, so a
# green run is evidence about the firmware and not about the script. The
# last one delays the NAK by 12 loop iterations (about 36 cycles): the
# real path has slack for 10 (measured), after which sstart lands behind
# the response anchor and the packet is garbled, so the host model sees no
# valid NAK (on this ISS the "too late" failure shows up as a missing
# NAK, not as a turnaround over 6.5 bit times).
def _ep1_mutant(old, new):
    src = FW_PATH.read_text()
    assert src.count(old) == 1, old
    return tasm.assemble(src.replace(old, new), include_base=REPO_ROOT)


EP1_MUTANTS = {
    "ep1_unanswered": ("bne     r4, r2, td_pend\n", "b       td_pend\n", "NAK"),
    "ep1_acked_not_nak": ("li      r1, PKT_NAK             ; no data to send",
                          "li      r1, PKT_ACK             ; no data to send", "NAK"),
    "ep1_answered_before_configuration": ("bz      r2, td_tokstate         ; before that",
                                          "nop                             ; before that",
                                          "before SET_CONFIGURATION"),
    "ep1_response_misses_anchor": ("add     r2, r7, r0              ; response anchor (from the EOP tail)\n"
                              "        li      r1, PKT_NAK             ; no data to send",
                              "add     r2, r7, r0              ; response anchor (from the EOP tail)\n"
                              + "        li      r3, 12\nplant_dly:\n        addi    r3, r3, -1\n        bnz     r3, plant_dly\n"
                              + "        li      r1, PKT_NAK             ; no data to send",
                              "NAK"),
}


@pytest.mark.parametrize("name", sorted(EP1_MUTANTS))
def test_iss_ep1_script_fails_on_planted_fault(name):
    old, new, msg = EP1_MUTANTS[name]
    words = _ep1_mutant(old, new)
    g = dict(tok_data=7.3, hs=7.5, next_dev=7.3, next_host=7.3, ka=None, ka_pre=7.3, reset=8.0)
    out = {}

    async def sc(h):
        await _ep1_script(h, g, out)

    with pytest.raises(AssertionError) as ei:
        m, h = _run(words, UsbLsHostModel, {}, sc)
        # the script's own asserts did not fire: the fault is still caught
        # if the model flagged the response itself
        assert h.errors == [], f"{name}: model flagged {h.errors[0]}"
        raise AssertionError(f"{name}: planted fault not detected")
    assert msg in str(ei.value), (name, str(ei.value))


def test_image_stays_below_the_state_area(fw_words):
    """The firmware keeps its state and RXBUF at 0x0F00..0x0FFF, in the same
    1024-word memory as the image: the image must end before MYADDR. (The
    EP1 NAK left 2 words of headroom, which is why the transmit-record
    build-on-chip idea does not fit; see the commit message.)"""
    myaddr = 0x0F00
    assert len(fw_words) * 4 <= myaddr, (len(fw_words), myaddr // 4)
