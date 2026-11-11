"""ISS-level sanity sweep for fw/examples/ps2_keyboard.s: the same
Ps2HostModel that test/system/test_fw_ps2.py drives against real RTL, here
driven against tools.tempo.iss.Machine instead -- unmodified, read only
through its public load_words/write_word/read_word/push/pop/threads/
step_cycle surface (the same one test/cosim's RTL-vs-ISS harness and
test_usb_robustness_iss.py already rely on). The ISS runs orders of
magnitude faster than RTL, so this sweeps more of the parameter space and
more scan-code/command combinations than the RTL suite's real-time budget
allows; test_fw_ps2.py stays the sign-off gate (it runs the actual RTL, and
GATES=yes the post-synthesis netlist).

`Ps2HostModel` needs nothing ISS-specific: it only ever calls `resolved`/
`set_input`/`cycle`/`wait_cycle` on its `pinbus` argument, so `IssPinBus`
below (structurally the same adapter test_usb_robustness_iss.py uses) is
enough to reuse it unmodified.

Run: pytest test/tempo_tb/tests/test_ps2_iss.py -q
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
from tempo_tb.models.ps2 import SAMPLE_WINDOW, Ps2HostModel, Ps2ProtocolError

FW_PATH = REPO_ROOT / "fw" / "examples" / "ps2_keyboard.s"
CLK, DATA = 0, 1

A_LOW, A_HIGH, A_T1, A_IDLE, A_SAMP, A_LEAD, A_ACC, A_BAT, A_POR = \
    0x04, 0x08, 0x0C, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x24
S_EN, S_LEDS = 0xE08, 0xE00
S_TYPM, S_SET = 0xE20, 0xE34
C_TX, C_TXAB, C_RX, C_PAR, C_FRM, C_HAB, C_OVR, C_LATE, C_DROP = \
    0xE40, 0xE44, 0xE48, 0xE4C, 0xE50, 0xE54, 0xE58, 0xE5C, 0xE60

FAST = dict(acc=400, bat=800, por=800)   # cycles; keeps the ISS sweep fast


class _Tick:
    def __await__(self):
        yield "tick"


class IssPinBus:
    """`resolved(pin)`/`set_input(pin, value)`/`watch(*pins)`/`.cycle`/
    `async wait_cycle()` over an `iss.Machine` -- see
    test_usb_robustness_iss.py's copy of the same small adapter.

    Unlike that file's UsbLsHostModel (purely reactive: every capture is
    awaited explicitly from the scenario, so driving one coroutine by hand
    is enough), Ps2HostModel needs its `run()` monitor alive at all times
    to catch a device frame the device starts on its own schedule -- the
    real cocotb/RTL tests get that from `cocotb.start_soon`, which needs a
    live cocotb scheduler this harness doesn't have. `add_background`
    registers such a coroutine; `run()` hand-steps it in lockstep with the
    scenario every tick, the same interleaving an asyncio loop would give
    two tasks that only ever block on the same per-cycle event."""

    def __init__(self, m: "iss.Machine"):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}
        self._background: list = []

    def set_input(self, pin: int, value) -> None:
        self._drive[pin] = value

    def _ext(self, pin: int) -> int:
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin: int) -> int:
        if self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    def watch(self, *pins: int) -> None:
        pass

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def add_background(self, coro) -> None:
        """Register a persistent coroutine (e.g. `Ps2HostModel.run()`) to be
        pumped to its next `await wait_cycle()` every tick, alongside
        whatever `run()` is driving."""
        self._background.append(coro)

    def _pump_background(self) -> None:
        alive = []
        for coro in self._background:
            try:
                coro.send(None)
                alive.append(coro)
            except StopIteration:
                pass
        self._background = alive

    def tick(self) -> None:
        for pin in range(8):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1

    def run(self, coro, max_cycles: int = 4_000_000):
        self._pump_background()
        while True:
            try:
                coro.send(None)
            except StopIteration as e:
                return e.value
            self.tick()
            self._pump_background()
            if self.cycle > max_cycles:
                raise TimeoutError(f"ISS scenario exceeded {max_cycles} cycles")


@pytest.fixture(scope="module")
def fw_words():
    return tasm.assemble_file(str(FW_PATH))


def _boot(words, *, acc=FAST["acc"], bat=FAST["bat"], por=FAST["por"]):
    m = iss.Machine()
    m.load_words(words)
    m.write_word(A_ACC, acc)
    m.write_word(A_BAT, bat)
    m.write_word(A_POR, por)
    bus = IssPinBus(m)
    for pin in range(8):
        m._ext_drive[pin] = bus._ext(pin)
    m.align_start(0)
    m.threads[0].run = True
    ps2 = Ps2HostModel(bus, CLK, DATA, cyc_per_us=50)
    bus.add_background(ps2.run())          # no live cocotb scheduler here to start() it
    return m, bus, ps2


def _run(m, bus, coro, **kw):
    return bus.run(coro, **kw)


def test_iss_power_on_bat_and_scan_codes(fw_words):
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        m.push(0x1C)
        assert await ps2.recv() == 0x1C
        m.push(0x1C | (1 << 8))
        assert await ps2.recv() == 0xF0
        assert await ps2.recv() == 0x1C
        m.push(0x1C | (1 << 9))
        assert await ps2.recv() == 0xE0
        assert await ps2.recv() == 0x1C

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    # tb_bit still waits SETTLE (not CHK_REL) cycles past the 11th bit's own
    # rise before the post-loop bookkeeping runs, so C_TX for the byte that
    # just unblocked recv() is not yet incremented at this exact instant --
    # unlike test_fw_ps2_power_on_and_scan_codes, which reads C_TX only
    # after a whole SPI read_mem transaction has elapsed.
    assert m.read_word(C_TX) == 5
    assert m.read_word(C_LATE) == 0   # no timed op was ever queued after its own deadline


def test_iss_reset_bat_ack_and_leds(fw_words):
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA                  # power-on
        assert await ps2.send(0xFF) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.recv() == 0xAA                   # post-reset BAT
        assert await ps2.send(0xED) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0b011) is True               # Scroll + Num
        assert await ps2.recv() == 0xFA

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(S_LEDS) == 0b011
    assert m.read_word(S_EN) == 1


def test_iss_scan_set_and_typematic_commands(fw_words):
    """0xF0 (get/set scan-code set) and 0xF3 (store typematic value) --
    IBM "Commands from the System" Fig 1. None of P2's command bytes had
    any test coverage before this."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        assert await ps2.send(0xF0) is True     # F0 sub-command 0: get the
        assert await ps2.recv() == 0xFA         # current set (default 2)
        assert await ps2.send(0x00) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.recv() == 2
        assert await ps2.send(0xF0) is True     # F0 sub-command 1: select set 1
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x01) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF3) is True     # F3: store a typematic value
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x2B) is True
        assert await ps2.recv() == 0xFA

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(S_SET) == 1
    assert m.read_word(S_TYPM) == 0x2B


def test_iss_disable_drops_keys_and_enable_resumes(fw_words):
    """0xF4/0xF5 (enable/disable scanning) -- IBM "Commands from the
    System" Fig 1. A key event while disabled is dropped (C_DROP), not
    queued; the same event after F4 re-enables is delivered normally."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        assert await ps2.send(0xF5) is True     # disable
        assert await ps2.recv() == 0xFA
        m.push(0x1C)                            # dropped while disabled
        for _ in range(500):
            await bus.wait_cycle()
        assert await ps2.send(0xF4) is True     # re-enable
        assert await ps2.recv() == 0xFA
        m.push(0x1C)
        assert await ps2.recv() == 0x1C         # delivered now that it's enabled

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(S_EN) == 1
    assert m.read_word(C_DROP) == 1


async def _push_all(bus, m, codes):
    """Push every word in `codes` into H2C, waiting a cycle and retrying
    whenever `m.push` reports the FIFO full (HOST_FIFO_DEPTH=4 in
    tools/tempo/iss.py) rather than assuming any particular drain rate."""
    for code in codes:
        while not m.push(code):
            await bus.wait_cycle()


def test_iss_scan_ring_overrun_replaces_last_slot(fw_words):
    """The 16-entry scan-code ring's IBM overrun rule (fw/examples/
    ps2_keyboard.s ke_ovr's own comment: "the whole key event is
    discarded ... or replaces the last byte when the ring is full"): a
    key event that arrives with the ring already full is discarded
    whole, and the ring's last slot is replaced with the overrun code
    0x00. All 17 raw single-byte key events are pushed before the
    power-on AA is even read, so the 16-entry ring is never drained by
    the device in between (the scan ring only starts transmitting once
    its own P_IDLE gap elapses, which the pending AA response's own IDLE
    gap check is still waiting out)."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        await _push_all(bus, m, list(range(1, 17)) + [0x99])  # 16 fill the
                                                                # ring; the
                                                                # 17th overruns
        assert await ps2.recv() == 0xAA
        for code in range(1, 16):              # the first 15 queued bytes
            assert await ps2.recv() == code     # are unaffected
        assert await ps2.recv() == 0x00         # the 16th (code 16) was replaced
                                                 # by the IBM overrun code

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(C_OVR) == 1


def test_iss_buffer_clear_commands_ack_and_bad_command_gets_resend(fw_words):
    """0xF6-0xFD (Set Default and the typematic/make-break lock commands)
    are all acknowledged and clear the scan buffer, whatever the specific
    code -- IBM "Commands from the System" Fig 1; a code below 0xF6 that
    isn't one of the named commands (0xEF, 0xF1) is answered FE like any
    other bad input."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        for code in (0xF6, 0xF7, 0xFB, 0xFD):
            assert await ps2.send(code) is True
            assert await ps2.recv() == 0xFA
        assert await ps2.send(0xEF) is True
        assert await ps2.recv() == 0xFE
        assert await ps2.send(0xF1) is True
        assert await ps2.recv() == 0xFE

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors


def test_iss_default_disable_and_set_default_reset_scan_set_and_typematic(fw_words):
    """0xF5 (Default Disable) and 0xF6 (Set Default) must reset the
    scan-code set and typematic value to their power-on defaults, not
    just ACK and clear the buffer like the other 0xF6-0xFD commands (IBM
    "Commands to the System": both "reset[] all conditions to the
    power-on default state ... sets the default key types ... and
    typematic rate/delay"). Unlike F5, which stops scanning, F6
    "continues scanning" (if it was previously enabled)."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        assert await ps2.send(0xF0) is True     # move the scan set away from its default (2)
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x03) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF3) is True     # move typematic away from its default (0x2B)
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x00) is True
        assert await ps2.recv() == 0xFA

        assert await ps2.send(0xF5) is True     # Default Disable
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF0) is True     # query: must read back the power-on default
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x00) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.recv() == 2

        assert await ps2.send(0xF0) is True     # move away from defaults again
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x03) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF3) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x00) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF4) is True     # re-enable (F5 above stopped scanning)
        assert await ps2.recv() == 0xFA

        assert await ps2.send(0xF6) is True     # Set Default
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0xF0) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.send(0x00) is True
        assert await ps2.recv() == 0xFA
        assert await ps2.recv() == 2

        m.push(0x1C)                            # F6 keeps scanning enabled, unlike F5
        assert await ps2.recv() == 0x1C

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(S_SET) == 2
    assert m.read_word(S_TYPM) == 0x2B


def test_iss_bad_parity_and_framing_error_get_resend(fw_words):
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        assert await ps2.send(0xEE, bad_parity=True) is True
        assert await ps2.recv() == 0xFE
        assert await ps2.send(0xEE, framing_error=True) is True
        assert await ps2.recv() == 0xFE

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(C_PAR) == 1
    assert m.read_word(C_FRM) == 1


def test_iss_host_abort_of_its_own_frame_gets_no_response(fw_words):
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        ack = await ps2.send(0xEE, abort_after=4)
        assert ack is None
        with pytest.raises(Ps2ProtocolError):
            await ps2.recv(timeout_us=25_000)          # the device never answers its own abort
        assert await ps2.send(0xEE) is True             # the line is not wedged: a fresh EE still works
        assert await ps2.recv() == 0xEE                 # Echo (IBM "Commands from the System" Fig 1)

    _run(m, bus, scenario())
    assert m.read_word(C_HAB) == 1


def test_iss_inhibit_mid_scan_frame_aborts_and_retransmits(fw_words):
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        m.push(0x76)
        for _ in range(8000):
            await bus.wait_cycle()
            if bus.resolved(DATA) == 0 and bus.resolved(CLK) == 1:
                break
        await ps2.inhibit(150)
        assert await ps2.recv(timeout_us=3000) == 0x76

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert m.read_word(C_TXAB) == 1
    assert [b for _, b in ps2.received].count(0x76) == 1     # not duplicated


async def _wait_for_nth_clk_fall(bus, pin: int, n: int, max_cycles: int = 60_000) -> int:
    """Advance until the nth 1->0 transition of `pin`, counted from now."""
    count = 0
    prev = bus.resolved(pin)
    for _ in range(max_cycles):
        await bus.wait_cycle()
        cur = bus.resolved(pin)
        if prev == 1 and cur == 0:
            count += 1
            if count == n:
                return bus.cycle
        prev = cur
    raise TimeoutError(f"CLK fall {n} not seen within {max_cycles} cycles")


def test_iss_inhibit_after_frame_completes_is_not_an_abort(fw_words):
    """The normal IBM 8042 post-frame inhibit (fw/examples/ps2_keyboard.s
    header, "the 11th-clock race"): a host inhibit that starts after the
    device's 11th CLK fall -- here, 2 us after it -- is not a protocol
    violation and does not abort anything. The byte was already delivered
    at that fall, C_TXAB does not move, and it is not resent."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        m.push(0x76)
        base = len(ps2.received)
        for _ in range(50_000):
            await bus.wait_cycle()
            if len(ps2.received) > base:
                break
        else:
            raise TimeoutError("byte never delivered")
        for _ in range(2 * 50):                 # 2 us at 50 cycles/us
            await bus.wait_cycle()
        before_txab = m.read_word(C_TXAB)
        await ps2.inhibit(150)
        for _ in range(2000):
            await bus.wait_cycle()
        assert m.read_word(C_TXAB) == before_txab

    _run(m, bus, scenario())
    assert ps2.errors == [], ps2.errors
    assert ps2.aborted == []
    assert [b for _, b in ps2.received].count(0x76) == 1


def test_iss_inhibit_10_cycles_before_11th_fall_is_not_caught(fw_words):
    """Pinned race (fw/examples/ps2_keyboard.s header, "the 11th-clock
    race"): a host inhibit landing 10 cycles before the device's own 11th
    CLK fall is inside the missed window (tb_bit's last contention check,
    CHK_PRE=16 cycles before the fall it is about to drive, runs off the
    *previous* release, not the fall itself). The firmware counts the
    frame delivered -- C_TX advances once, C_TXAB does not move -- and
    never resends, even though this peer model, watching the raw bus,
    only ever saw 10 CLK falls before the host took the line."""
    m, bus, ps2 = _boot(fw_words)

    async def scenario():
        assert await ps2.recv() == 0xAA
        m.push(0x76)
        fall10 = await _wait_for_nth_clk_fall(bus, CLK, 10)
        target = fall10 + 4000 - 10          # one bit period (P_LOW+P_HIGH) is fixed at 4000 cycles
        while bus.cycle < target:
            await bus.wait_cycle()
        before_tx, before_txab = m.read_word(C_TX), m.read_word(C_TXAB)
        await ps2.inhibit(150)
        for _ in range(2000):
            await bus.wait_cycle()
        assert m.read_word(C_TXAB) == before_txab
        assert m.read_word(C_TX) == before_tx + 1     # counted once: not resent

    _run(m, bus, scenario())


def test_iss_inhibit_with_short_p_idle_gives_t5_error(fw_words):
    """T5 negative (IBM Fig 8: CLK held high > 50 us before the next start
    bit): with P_IDLE patched well below the 50 us floor, the gap between
    an inhibit's release (the model's own T5 baseline, `inhibit()` sets
    `_last_frame_end` there) and the next frame's start bit is too short,
    and the model's own T5 check must catch it."""
    m, bus, ps2 = _boot(fw_words)
    m.write_word(A_IDLE, 500)          # 10 us -- below T5_MIN_US (50 us)

    async def scenario():
        assert await ps2.recv() == 0xAA
        await ps2.inhibit(150)               # establishes a known T5 baseline at release
        errors_before = len(ps2.errors)
        m.push(0x76)
        assert await ps2.recv(timeout_us=5000) == 0x76
        return errors_before

    errors_before = _run(m, bus, scenario())
    new_errors = ps2.errors[errors_before:]
    assert any("T5" in e for e in new_errors), ps2.errors


@pytest.mark.parametrize("low,high,t1,samp", [
    (1500, 1500, 250, 350),
    (1500, 1500, 1100, 350),
    (2500, 2500, 1250, 1200),
    (2000, 2000, 1000, 750),
    (1500, 2500, 1000, 1250),
    (2500, 1500, 1000, 400),
])
def test_iss_valid_parameter_corners(fw_words, low, high, t1, samp):
    m, bus, ps2 = _boot(fw_words)
    m.write_word(A_LOW, low)
    m.write_word(A_HIGH, high)
    m.write_word(A_T1, t1)
    m.write_word(A_SAMP, samp)

    async def scenario():
        assert await ps2.recv(timeout_us=5000) == 0xAA
        m.push(0x1C)
        assert await ps2.recv(timeout_us=5000) == 0x1C

    _run(m, bus, scenario(), max_cycles=2_000_000)
    assert ps2.errors == [], (low, high, t1, samp, ps2.errors)


# ---------------------------------------------------------------------------
# The host -> device sample point (review R-33)
#
# The default host holds each DATA bit from 5 us after the device's CLK fall to
# 5 us after the next fall, so a device could sample anywhere in the CLK-high
# phase and read the right bit: P_SAMP was unobservable. `data_window` makes the
# host drive the bit only inside IBM Figure 9's 5-25 us sample window (SAMPLE_WINDOW
# in the model) and the complement outside it.
#
# What the wire can and cannot show. After each CLK rise the firmware first does
# an INT at CHK_REL (300 cycles = 6 us) for its own contention check, and that INT
# blocks the thread, so the sample at P_SAMP happens no earlier than CHK_REL
# whatever P_SAMP is. A P_SAMP below CHK_REL therefore reads the right bit on
# the wire (the sample is at ~6 us, inside the window) but arms its INT after
# its deadline, and C_LATE counts it. At the shipped defaults the other end is
# P_HIGH - P_T1 - 50 = 950 cycles (the ACK bit's T1 deadline), also visible
# only through C_LATE; beyond the window (> 1250 cycles) the strict host's
# complement is read.
# ---------------------------------------------------------------------------

SRC = FW_PATH.read_text()
P_SAMP_LINE = "        .word   750             ; P_SAMP  RX sample after CLK rise, 15 us"
CHK_REL_LINE = ".equ CHK_REL, 300 "
STRICT_BYTES = (0xEE, 0xF2)                         # Echo -> EE; Read ID -> FA AB 83
STRICT_REPLY = {0xEE: [0xEE], 0xF2: [0xFA, 0xAB, 0x83]}


def planted_words(p_samp: int | None = None, chk_rel: int | None = None):
    """The firmware assembled from its source with P_SAMP and/or CHK_REL replaced."""
    text = SRC
    if p_samp is not None:
        assert text.count(P_SAMP_LINE) == 1
        text = text.replace(P_SAMP_LINE, P_SAMP_LINE.replace("750 ", f"{p_samp:<4}"))
    if chk_rel is not None:
        assert text.count(CHK_REL_LINE) == 1
        text = text.replace(CHK_REL_LINE, f".equ CHK_REL, {chk_rel} ")
    assert (p_samp is None and chk_rel is None) == (text == SRC)
    return tasm.assemble(text)


def strict_problems(words, *, window=SAMPLE_WINDOW, corner=None):
    """Host -> device frames from the strict host (EE and F2), on the given firmware words;
    the reply bytes, the model's errors and the firmware's own error and LATE counters.
    A reply that never comes (Ps2ProtocolError from `recv`) is a problem too."""
    m, bus, ps2 = _boot(words)
    if corner is not None:
        for addr, value in zip((A_LOW, A_HIGH, A_T1, A_SAMP), corner):
            m.write_word(addr, value)
    got = {}

    async def scenario():
        assert await ps2.recv(timeout_us=5000) == 0xAA
        for byte in STRICT_BYTES:
            ack = await ps2.send(byte, data_window=window)
            replies = []
            try:
                for _ in STRICT_REPLY[byte]:
                    replies.append(await ps2.recv(timeout_us=2000))
            except Ps2ProtocolError:
                pass
            got[byte] = (ack, replies)

    _run(m, bus, scenario(), max_cycles=2_000_000)
    problems = [f"{b:#04x}: ack {a}, replies {[hex(x) for x in r]}, expected {[hex(x) for x in STRICT_REPLY[b]]}"
                for b, (a, r) in got.items() if not a or r != STRICT_REPLY[b]]
    problems += ps2.errors
    for name, addr in (("C_PAR", C_PAR), ("C_FRM", C_FRM), ("C_LATE", C_LATE)):
        if m.read_word(addr):
            problems.append(f"{name} = {m.read_word(addr)}")
    return problems


def test_iss_strict_host_accepts_the_shipped_sample_point():
    """P_SAMP = 750 (15 us): both bytes arrive intact when DATA is valid only in 5-25 us after the rise."""
    assert strict_problems(planted_words()) == []


@pytest.mark.parametrize("low,high,t1,samp", [
    (1500, 1500, 250, 350),
    (1500, 1500, 1100, 350),
    (2500, 2500, 1250, 1200),
    (2000, 2000, 1000, 750),
    (1500, 2500, 1000, 1250),
    (2500, 1500, 1000, 400),
])
def test_iss_strict_host_valid_parameter_corners(low, high, t1, samp):
    """The corners of test_iss_valid_parameter_corners, against the strict host, with no LATE and no error counted."""
    assert strict_problems(planted_words(), corner=(low, high, t1, samp)) == []


# (id, what is planted, words, what must show)
PLANTED = [
    ("P_SAMP=150", "P_SAMP 750 -> 150 (3 us, the review's experiment): sampled at ~6 us all the same, INT armed late",
     lambda: planted_words(p_samp=150), "C_LATE"),
    ("P_SAMP=299", "P_SAMP 750 -> 299 (just below CHK_REL)", lambda: planted_words(p_samp=299), "C_LATE"),
    ("CHK_REL=100,P_SAMP=150", "contention check at 2 us and sample at 3 us: a real early sample, before the 5 us edge",
     lambda: planted_words(p_samp=150, chk_rel=100), "ack True, replies"),
    ("CHK_REL=100,P_SAMP=200", "contention check at 2 us and sample at 4 us",
     lambda: planted_words(p_samp=200, chk_rel=100), "ack True, replies"),
    ("P_SAMP=1300", "P_SAMP 750 -> 1300 (26 us, past the 25 us edge)", lambda: planted_words(p_samp=1300), "ack True, replies"),
    ("P_SAMP=1750", "P_SAMP 750 -> 1750 (35 us)", lambda: planted_words(p_samp=1750), "ack True, replies"),
]


@pytest.mark.parametrize("pid,what,build,shows", PLANTED, ids=[p[0] for p in PLANTED])
def test_iss_strict_host_catches_planted_sample_point(pid, what, build, shows):
    problems = strict_problems(build())
    assert problems, f"{pid} ({what}) was not caught"
    assert any(shows in p for p in problems), (pid, problems)


def test_iss_default_host_alone_does_not_see_a_wrong_sample_point():
    """Why the strict host exists: the default host's DATA is valid through the whole CLK-high phase, so a
    sample at 26 us reads the right bit (and so does P_SAMP = 1300 at the wire; only C_LATE moves)."""
    problems = strict_problems(planted_words(p_samp=1300), window=None)
    assert [p.split(" =")[0] for p in problems] == ["C_LATE"], problems       # one LATE per frame; nothing on the wire
