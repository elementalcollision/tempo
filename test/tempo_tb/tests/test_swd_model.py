"""SwDpModel unit tests, written directly from ARM IHI 0031 ("ADIv5.2":
SWJ-DP switch sequence section B5.3, SW-DP protocol section B4.3, DPv1
register file) -- not from TEMPO firmware or from fw/examples/swd_probe.s.

SwDpModel's own `_edge(c, bit, oe)` is a plain, synchronous method (no
pinbus, no asyncio) that the real `run()` coroutine calls once per SWCLK
rising edge, computed from the DUT's own output-enable. FakePinBus (see
fake_pins.py) always reports `oe=1` for every driven pin -- accurate
enough for the UART/SPI/I2C models, which don't gate correctness on it,
but SwDpModel's turnaround/host-drive checks specifically flag `oe==True`
as a *violation* during the ACK and read-data phases (the host must have
released SWDIO by then); bit-banging this model through FakePinBus would
therefore report a spurious "host driving" error on every single read.
So these tests call `_edge()` directly with an explicit, correct `oe` for
every cycle -- exercising the real violation-detection logic (with
accurate inputs) instead of working around a fixture limitation that has
nothing to do with the model itself.
"""

from __future__ import annotations

from tempo_tb.models.swd import (
    MEMAP_IDR_STUB,
    _SWITCH_SEQ,
    SwDpModel,
)

SWCLK, SWDIO = 0, 1   # pin numbers are irrelevant to _edge(); never used below


class _NullPins:
    """SwDpModel.__init__ calls `pinbus.watch(...)` and
    `pinbus.set_input(...)` up front (before `start()`/`run()` are ever
    called); these tests drive `_edge()` directly and never touch a real
    pinbus, so this just satisfies that constructor contract with no-ops."""

    def watch(self, *pins: int) -> None:
        pass

    def set_input(self, pin: int, value: int | None) -> None:
        pass


def _parity(x: int) -> int:
    return bin(x).count("1") & 1


class _Wire:
    """Feeds SwDpModel._edge() one rising edge at a time, tracking what
    the model itself is driving so a "released" cycle presents whatever
    is actually on the wire (the model's own output, or a pull-up 1 if
    nothing is driving) -- exactly what `run()` does for a real pinbus,
    just with an `oe` this test controls precisely instead of trusting a
    fixture that cannot represent it."""

    def __init__(self, dp: SwDpModel):
        self.dp = dp
        self.c = 0
        self.drive_val: int | None = None

    def _step(self, bit: int, oe: bool) -> int:
        self.c += 1
        self.dp._edge(self.c, bit, oe)
        self.drive_val = self.dp._drive_val
        return bit

    def host_drive(self, bit: int) -> int:
        return self._step(bit, True)

    def host_release(self) -> int:
        bit = 1 if self.drive_val is None else self.drive_val
        return self._step(bit, False)


def _switch_and_line_reset(w: _Wire) -> None:
    """JTAG->SWD switch (>=50 ones, 0xE79E LSB-first, >=2 more cycles)
    immediately followed by a line reset (>=50 ones, >=2 zeros) -- the
    exact sequence ARM IHI 0031 B5.3 mandates before the first SWD
    transaction."""
    for _ in range(56):
        w.host_drive(1)
    for b in _SWITCH_SEQ:
        w.host_drive(b)
    for _ in range(56):
        w.host_drive(1)
    for _ in range(8):
        w.host_drive(0)


def _request(w: _Wire, apndp: int, rnw: int, a: int) -> None:
    a2, a3 = (a >> 2) & 1, (a >> 3) & 1
    parity = apndp ^ rnw ^ a2 ^ a3
    for b in (1, apndp, rnw, a2, a3, parity, 0, 1):
        w.host_drive(b)


def _read_ack(w: _Wire) -> int:
    w.host_release()          # R_8: request->ACK turnaround
    a0 = w.host_release()
    a1 = w.host_release()
    a2 = w.host_release()
    return a0 | (a1 << 1) | (a2 << 2)


def _read_data_after_ok_ack(w: _Wire) -> tuple[int, int]:
    """Only valid right after `_read_ack` returned OK (0b001) for an
    RnW=1 request. Returns (data, parity_ok)."""
    bits = [w.host_release() for _ in range(32)]
    parity_bit = w.host_release()
    w.host_release()          # trailing turnaround
    data = sum(b << i for i, b in enumerate(bits))
    return data, _parity(data) == parity_bit


def _write_data_after_ok_ack(w: _Wire, data: int) -> None:
    """Only valid right after `_read_ack` returned OK (0b001) for an
    RnW=0 request."""
    w.host_release()          # write turnaround
    for i in range(32):
        w.host_drive((data >> i) & 1)
    w.host_drive(_parity(data))


def _idle(w: _Wire, n: int = 4) -> None:
    for _ in range(n):
        w.host_drive(0)


def _read(w: _Wire, apndp: int, a: int) -> tuple[int, int | None, bool | None]:
    _request(w, apndp, rnw=1, a=a)
    ack = _read_ack(w)
    if ack != 0b001:
        w.host_release()      # no-data-phase trailing turnaround
        _idle(w, 2)
        return ack, None, None
    data, parity_ok = _read_data_after_ok_ack(w)
    _idle(w, 2)
    return ack, data, parity_ok


def _write(w: _Wire, apndp: int, a: int, data: int) -> int:
    _request(w, apndp, rnw=0, a=a)
    ack = _read_ack(w)
    if ack != 0b001:
        w.host_release()
        _idle(w, 2)
        return ack
    _write_data_after_ok_ack(w, data)
    _idle(w, 2)
    return ack


# =============================================================================
# Switch sequence
# =============================================================================

def test_switch_sequence_enters_swd_mode():
    dp = SwDpModel(pinbus=_NullPins(), swclk=SWCLK, swdio=SWDIO)  # pinbus unused by _edge
    w = _Wire(dp)
    assert dp.mode == "JTAG"
    _switch_and_line_reset(w)
    assert dp.mode == "SWD"
    assert any("switch recognised" in msg for _, msg in dp.log)
    assert any("line reset" in msg for _, msg in dp.log), dp.log


def test_switch_sequence_not_recognised_without_the_magic_pattern():
    """56 ones followed by 16 *wrong* bits (not 0xE79E) must not flip the
    front end into SWD mode -- proving the detector checks the actual
    pattern, not just the leading run of ones."""
    dp = SwDpModel(pinbus=_NullPins(), swclk=SWCLK, swdio=SWDIO)
    w = _Wire(dp)
    for _ in range(56):
        w.host_drive(1)
    for _ in range(16):
        w.host_drive(0)     # not 0xE79E
    assert dp.mode == "JTAG"


# =============================================================================
# Request/ACK/data protocol: DPIDR read, parity, WAIT/FAULT injection,
# posted-read / RDBUFF
# =============================================================================

def _connected(dpidr=0x2BA01477, **kw):
    """Mirrors swd_probe.s's real CONNECT sequence: switch + line reset,
    then the mandatory DPIDR read (ADIv5 B4.3.2) that clears the model's
    post-reset lockout -- not just the switch/reset alone."""
    dp = SwDpModel(pinbus=_NullPins(), swclk=SWCLK, swdio=SWDIO, dpidr=dpidr, **kw)
    w = _Wire(dp)
    _switch_and_line_reset(w)
    ack, got, _ = _read(w, apndp=0, a=0x0)
    assert ack == 0b001 and got == dpidr, "test setup: DPIDR read after CONNECT must succeed"
    return dp, w


def test_read_dpidr_ok_with_correct_parity():
    dp, w = _connected(dpidr=0x2BA01477)
    ack, data, parity_ok = _read(w, apndp=0, a=0x0)
    assert ack == 0b001
    assert data == 0x2BA01477
    assert parity_ok
    assert dp.errors == [], dp.errors


def test_write_then_read_back_ctrlstat():
    dp, w = _connected()
    CDBGPWRUPREQ, CSYSPWRUPREQ = 1 << 28, 1 << 30
    CDBGPWRUPACK, CSYSPWRUPACK = 1 << 29, 1 << 31
    ack = _write(w, apndp=0, a=0x4, data=CDBGPWRUPREQ | CSYSPWRUPREQ)
    assert ack == 0b001
    ack, ctrl, _ = _read(w, apndp=0, a=0x4)
    assert ack == 0b001
    assert ctrl & (CDBGPWRUPACK | CSYSPWRUPACK) == (CDBGPWRUPACK | CSYSPWRUPACK), hex(ctrl)
    assert dp.errors == [], dp.errors


def test_wait_injection_then_ok():
    """`wait_count` WAIT ACKs, then OK -- matching xact's own retry loop
    in swd_probe.s, but exercised here directly against the model."""
    dp, w = _connected()
    dp.wait_count = 3
    for _ in range(3):
        ack, data, _ = _read(w, apndp=0, a=0x0)
        assert ack == 0b010, f"expected WAIT, got {ack:#05b}"
        assert data is None
    ack, data, parity_ok = _read(w, apndp=0, a=0x0)
    assert ack == 0b001 and data == dp.dpidr and parity_ok
    assert dp.errors == [], dp.errors


def test_fault_sets_sticky_stickyerr():
    dp, w = _connected()
    STICKYERR = 1 << 5
    dp.fault_once = True
    ack, data, _ = _read(w, apndp=0, a=0x4)
    assert ack == 0b100, f"expected FAULT, got {ack:#05b}"
    assert data is None
    assert dp.ctrl & STICKYERR, "FAULT must set the sticky STICKYERR bit (ADIv5 B4.3.4)"
    assert dp.errors == [], dp.errors


def test_bad_rdata_parity_is_detectable_by_the_reader():
    """`bad_parity_count` flips the parity bit the model drives, so a
    reader that checks parity (as the firmware does) can tell -- proving
    the injection actually corrupts what's on the wire, not just an
    internal flag nothing reads."""
    dp, w = _connected(dpidr=0x2BA01477)
    dp.bad_parity_count = 1
    ack, data, parity_ok = _read(w, apndp=0, a=0x0)
    assert ack == 0b001
    assert data == 0x2BA01477
    assert not parity_ok, "bad_parity_count=1 must corrupt the driven parity bit"
    assert dp.bad_parity_count == 0, "the injected corruption is one-shot"


def test_ap_read_is_posted_previous_value_then_rdbuff():
    """ADIv5 B2.2.2: an AP read's data phase returns the *previous*
    posted value, not the one just requested; RDBUFF (DP A=0xC) delivers
    the one actually requested."""
    dp, w = _connected()
    ack = _write(w, apndp=0, a=0x8, data=0x00000000)   # SELECT: APSEL=0 bank=0
    assert ack == 0b001
    ack = _write(w, apndp=1, a=0x4, data=0xDEADBEEF)   # AP write: TAR
    assert ack == 0b001
    ack, first, _ = _read(w, apndp=1, a=0x4)            # AP read: posted, stale
    assert ack == 0b001
    ack, rdbuff, _ = _read(w, apndp=0, a=0xC)           # RDBUFF: the real value
    assert ack == 0b001 and rdbuff == 0xDEADBEEF, hex(rdbuff)
    assert dp.errors == [], dp.errors


def test_ap_bank_0xf_reads_the_memap_idr_stub():
    dp, w = _connected()
    ack = _write(w, apndp=0, a=0x8, data=0x000000F0)   # SELECT: bank 0xF
    assert ack == 0b001
    ack, _first, _ = _read(w, apndp=1, a=0xC)           # posted (stale)
    assert ack == 0b001
    ack, idr, _ = _read(w, apndp=0, a=0xC)              # RDBUFF
    assert ack == 0b001 and idr == MEMAP_IDR_STUB, hex(idr)
    assert dp.errors == [], dp.errors


def test_resend_repeats_the_last_read_with_no_side_effect():
    """ADIv5 B4.3.4: RESEND (DP A=0x8) repeats the last read's data,
    without re-triggering an AP transaction (checked here by reading
    RESEND twice in a row and getting the same value both times, with no
    AP access having advanced anything in between)."""
    dp, w = _connected(dpidr=0x2BA01477)
    ack, dpidr, _ = _read(w, apndp=0, a=0x0)
    assert ack == 0b001 and dpidr == 0x2BA01477
    ack, resend1, _ = _read(w, apndp=0, a=0x8)
    ack2, resend2, _ = _read(w, apndp=0, a=0x8)
    assert ack == 0b001 and ack2 == 0b001
    assert resend1 == 0x2BA01477 and resend2 == 0x2BA01477


def test_host_still_driving_at_turnaround_is_flagged():
    """The model's own violation check: if the host keeps driving SWDIO
    into the request->ACK turnaround (oe=True where it must be False),
    that must land in `.errors`, not be silently accepted."""
    dp, w = _connected()
    _request(w, apndp=0, rnw=1, a=0x0)
    w.host_drive(0)          # should have released (oe=False) here -- a real violation
    assert any("turnaround" in e for e in dp.errors), dp.errors


# =============================================================================
# Model hardening: DPIDR-first after line reset (ADIv5 B4.3.2)
# =============================================================================

def test_dpidr_first_is_enforced_after_line_reset():
    """A regression that skips the mandatory post-reset DPIDR read and
    goes straight to some other DP/AP access must be caught, not silently
    accepted -- this is exactly the gap the model used to have."""
    dp = SwDpModel(pinbus=_NullPins(), swclk=SWCLK, swdio=SWDIO)
    w = _Wire(dp)
    _switch_and_line_reset(w)
    ack, _, _ = _read(w, apndp=0, a=0x4)   # CTRL/STAT, not DPIDR: a real violation
    assert any("before DPIDR was read" in e for e in dp.errors), dp.errors


def test_dpidr_first_lockout_clears_once_dpidr_is_read():
    """The lockout is a one-shot gate, not a standing restriction: once
    DPIDR has been read, any further DP/AP access is unrestricted."""
    dp = SwDpModel(pinbus=_NullPins(), swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    w = _Wire(dp)
    _switch_and_line_reset(w)
    ack, dpidr, _ = _read(w, apndp=0, a=0x0)
    assert ack == 0b001 and dpidr == 0x2BA01477
    ack, _, _ = _read(w, apndp=0, a=0x4)   # CTRL/STAT: fine now
    assert ack == 0b001
    assert dp.errors == [], dp.errors
