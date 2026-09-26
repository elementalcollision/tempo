"""JtagTap / JtagChainModel unit tests, written directly from IEEE 1149.1
(clause 6's TAP state diagram, clause 7.2.1e's mandatory Capture-IR
pattern, clause 11.5's IDCODE/BYPASS rules) -- not from TEMPO firmware or
from fw/examples/jtag_probe.s. `JtagTap` is plain, pin-agnostic Python
(`rise(tms, tdi)` / `fall()`, no pinbus at all), so the state-walk, IR
capture and BYPASS/IDCODE shift tests below call it directly with no
asyncio, no FakePinBus and no simulator. Only the multi-TAP chain wiring
and setup-violation tests need `JtagChainModel`'s own pinbus-facing `run()`
loop, so those two use `FakePinBus` (see fake_pins.py's module docstring)
and drive `run()` as a plain asyncio Task, exactly like the UART/SPI/I2C
model tests in this directory.
"""

from __future__ import annotations

import asyncio

from fake_pins import FakePinBus
from tempo_tb.models.jtag import JtagChainModel, JtagTap

TCK, TMS, TDI, TDO = 0, 1, 2, 3


# =============================================================================
# TAP state walk (direct JtagTap.rise()/fall() calls -- no pins involved)
# =============================================================================

def test_jtag_tap_state_walk_full_diagram():
    """Walk every state in IEEE 1149.1 clause 6 figure 6-1 once, in the
    canonical order, and check `.state` after each TMS bit against the
    diagram -- independently re-derived from the standard, not copied from
    the model's own `_NEXT` table."""
    tap = JtagTap(irlen=4, idcode=0x1BA00477, idcode_instr=0b1110, state="TLR")
    # (tms, expected state after this bit)
    walk = [
        (0, "RTI"),
        (1, "SelDR"), (0, "CapDR"), (0, "ShDR"), (0, "ShDR"),
        (1, "Ex1DR"), (0, "PauDR"), (0, "PauDR"), (1, "Ex2DR"),
        (0, "ShDR"), (1, "Ex1DR"), (1, "UpdDR"), (0, "RTI"),
        (1, "SelDR"), (1, "SelIR"), (0, "CapIR"), (0, "ShIR"), (0, "ShIR"),
        (1, "Ex1IR"), (0, "PauIR"), (0, "PauIR"), (1, "Ex2IR"),
        (0, "ShIR"), (1, "Ex1IR"), (1, "UpdIR"), (0, "RTI"),
        (1, "SelDR"), (1, "SelIR"), (1, "TLR"),
        (1, "TLR"), (1, "TLR"),   # TLR self-loops on tms=1
    ]
    for tms, expected in walk:
        tap.rise(tms, tdi=1)
        tap.fall()
        assert tap.state == expected, (tms, tap.state, expected)


def test_jtag_tap_reset_reselects_default_instruction():
    """Clause 11.5 / annex: after Test-Logic-Reset a compliant TAP defaults
    to IDCODE if it has one, else BYPASS -- whatever instruction was
    loaded before the reset. A no-IDCODE device (idcode=None) always
    defaults to BYPASS."""
    idc = JtagTap(irlen=4, idcode=0x1BA00477, idcode_instr=0b1110, state="RTI")
    idc.instr = 0b0000  # simulate some other instruction having been loaded
    for tms in (1, 1, 1):   # RTI -> SelDR -> SelIR -> TLR
        idc.rise(tms, tdi=0)
        idc.fall()
    assert idc.state == "TLR"
    assert idc.instr == idc.idcode_instr

    byp = JtagTap(irlen=3, idcode=None, idcode_instr=0, state="RTI")
    for tms in (1, 1, 1):
        byp.rise(tms, tdi=0)
        byp.fall()
    assert byp.state == "TLR"
    assert byp.instr == (1 << byp.irlen) - 1   # BYPASS's mandatory all-1s opcode


# =============================================================================
# Mandatory Capture-IR pattern (clause 7.2.1e: LSB always 1)
# =============================================================================

def test_jtag_ir_capture_pattern_is_01():
    """Drive TLR -> RTI -> SelDR -> SelIR -> CapIR -> ShIR and read the
    first two bits shifted out of TDO: they must be 1 then 0 (the
    mandatory Capture-IR pattern, modelled as 0b01), regardless of what
    TDI supplies -- the capture happens before any of the caller's data
    has had a chance to shift in."""
    tap = JtagTap(irlen=5, idcode=0x2A55A0C7, idcode_instr=0b00001, state="TLR")
    for tms in (0, 1, 1, 0):        # TLR->RTI->SelDR->SelIR->CapIR
        tap.rise(tms, tdi=1)
        tap.fall()
    assert tap.state == "CapIR"

    tap.rise(0, tdi=1)              # CapIR -> ShIR: captures 0b01 this edge
    tap.fall()
    assert tap.state == "ShIR"
    assert tap.tdo == 1, "capture pattern's LSB must be 1 (clause 7.2.1e)"

    tap.rise(0, tdi=1)              # first shift within ShIR
    tap.fall()
    assert tap.tdo == 0, "capture pattern's bit 1 must be 0 (modelled as 0b01)"


# =============================================================================
# BYPASS / IDCODE shift (direct JtagTap calls)
# =============================================================================

def _shift_dr(tap: JtagTap, tdi_bits: list[int]) -> list[int]:
    """From CapDR, shift len(tdi_bits) bits through ShDR (tms=0 throughout,
    so the tap stays in ShDR -- the caller is responsible for Exit1/Update
    afterward if it cares). Returns the TDO bit captured after each rise."""
    out = []
    for bit in tdi_bits:
        tap.rise(0, tdi=bit)
        tap.fall()
        out.append(tap.tdo)
    return out


def test_jtag_idcode_shifts_out_lsb_first():
    """An IDCODE-selected TAP's Capture-DR loads the 32-bit IDCODE
    (mandatory bit 0 = 1); shifting it out reproduces the value bit for
    bit, LSB first."""
    idcode = 0x1BA00477
    tap = JtagTap(irlen=4, idcode=idcode, idcode_instr=0b1110, state="TLR")
    for tms in (0, 1, 0):           # TLR -> RTI -> SelDR -> CapDR
        tap.rise(tms, tdi=1)
        tap.fall()
    assert tap.state == "CapDR"
    tap.rise(0, tdi=1)              # CapDR -> ShDR: captures the IDCODE
    tap.fall()
    assert tap.state == "ShDR"
    bits = [tap.tdo] + _shift_dr(tap, [1] * 31)
    seen = sum(b << i for i, b in enumerate(bits))
    assert seen == idcode, hex(seen)


def test_jtag_bypass_dr_captures_zero_then_passes_tdi_straight_through():
    """A BYPASS-selected TAP's Capture-DR loads a single 0 bit (clause
    11.5), whatever TDI supplies -- and because BYPASS's DR is exactly
    that one bit long, every bit shifted in after the capture reappears on
    TDO immediately (this rise's TDI is this fall's TDO), with no
    multi-bit register behind it to delay or mix it with anything else."""
    tap = JtagTap(irlen=4, idcode=None, idcode_instr=0, state="TLR")
    for tms in (0, 1, 0):           # TLR -> RTI -> SelDR -> CapDR
        tap.rise(tms, tdi=1)
        tap.fall()
    tap.rise(0, tdi=1)              # CapDR -> ShDR: captures BYPASS's 0
    tap.fall()
    assert tap.tdo == 0, "BYPASS's Capture-DR must load 0 (clause 11.5)"
    assert _shift_dr(tap, [1, 0, 1, 1, 0]) == [1, 0, 1, 1, 0]


def test_jtag_idcode_tap_selects_bypass_when_not_addressed():
    """An IDCODE-capable TAP whose current instruction is *not* its
    IDCODE opcode (e.g. the mandatory all-1s BYPASS instruction) captures
    BYPASS's single 0 bit too, not its IDCODE -- `_bypass_selected()`
    depends on the loaded instruction, not just whether the device has an
    IDCODE register."""
    tap = JtagTap(irlen=4, idcode=0x1BA00477, idcode_instr=0b1110, state="TLR")
    tap.instr = 0b1111  # BYPASS opcode (all-1s), not idcode_instr
    for tms in (0, 1, 0):
        tap.rise(tms, tdi=1)
        tap.fall()
    tap.rise(0, tdi=1)
    tap.fall()
    assert tap.tdo == 0, "BYPASS instruction selected: DR capture must be 0, not the IDCODE"


# =============================================================================
# JtagChainModel: multi-TAP wiring and setup-violation detection (needs the
# pinbus-facing run() loop, so these use FakePinBus).
# =============================================================================

IDCODE_A = 0x1BA00477   # nearest TDI
IDCODE_B = 0x2A55A0C7   # nearest TDO


async def _tck_cycle(pins, tms, tdi, half=2):
    """One full TCK period: set TMS/TDI while TCK is low (comfortable
    setup margin), rise, then fall. Returns TDO as observed right after
    the fall (when JtagChainModel.fall() has updated it)."""
    pins.set_input(TMS, tms)
    pins.set_input(TDI, tdi)
    await pins.run_cycles(half)
    pins.set_input(TCK, 1)
    await pins.run_cycles(half)
    pins.set_input(TCK, 0)
    await pins.run_cycles(half)
    return pins.resolved(TDO)


def _two_tap_chain(pins) -> JtagChainModel:
    taps = [
        JtagTap(irlen=4, idcode=IDCODE_A, idcode_instr=0b1110, state="TLR"),
        JtagTap(irlen=5, idcode=IDCODE_B, idcode_instr=0b00001, state="TLR"),
    ]
    return JtagChainModel(pins, tck=TCK, tms=TMS, tdi=TDI, tdo=TDO, taps=taps)


def test_jtag_chain_model_shifts_two_idcodes_through_the_wire():
    """A hand bit-banged host (this test), talking only through
    JtagChainModel's own pinbus interface, walks TLR -> RTI -> SelDR ->
    CapDR -> (64-bit ShDR) -> Ex1DR -> UpdDR -> RTI and reads back
    IDCODE_B (nearest TDO) then IDCODE_A (nearest TDI) -- proving the
    chain wires `taps[i-1].tdo` into `taps[i]`'s TDI correctly, which the
    single-TAP tests above cannot exercise at all.

    All 64 data bits are clocked with TMS=0 (staying in ShDR so each bit
    is exposed by its own, untainted `fall()`); Exit1 is a separate,
    dedicated clock afterward. `JtagTap.fall()` only drives TDO while the
    state is ShDR/ShIR (matching real TDO's clause-6.1.1.1 tri-state
    outside Shift), so a bit clocked on the *same* edge as the Exit1
    transition would never actually be revealed on TDO -- a real host
    reads that last bit off the wire before it drives the Exit1 TMS, and
    this test does the same."""
    async def main():
        pins = FakePinBus()
        chain = _two_tap_chain(pins)
        pins.set_input(TCK, 0)
        pins.set_input(TMS, 0)
        pins.set_input(TDI, 0)
        task = asyncio.create_task(chain.run())
        try:
            await _tck_cycle(pins, 0, 1)                    # TLR -> RTI
            await _tck_cycle(pins, 1, 1)                    # RTI -> SelDR
            await _tck_cycle(pins, 0, 1)                    # SelDR -> CapDR
            bits = []
            for _ in range(64):
                bits.append(await _tck_cycle(pins, 0, 1))   # stays in ShDR every time
            await _tck_cycle(pins, 1, 0)                    # ShDR -> Ex1DR
            await _tck_cycle(pins, 1, 0)                    # Ex1DR -> UpdDR
            await _tck_cycle(pins, 0, 0)                    # UpdDR -> RTI
        finally:
            task.cancel()
        return chain, bits

    chain, bits = asyncio.run(main())
    seen_b = sum(b << i for i, b in enumerate(bits[0:32]))
    seen_a = sum(b << i for i, b in enumerate(bits[32:64]))
    assert seen_b == IDCODE_B, hex(seen_b)
    assert seen_a == IDCODE_A, hex(seen_a)
    assert chain.errors == [], chain.errors
    assert chain.states == ["RTI", "RTI"]


def test_jtag_chain_model_flags_same_cycle_setup_violation():
    """TMS changing in the very same cycle as the TCK rise that samples it
    is a setup-time violation the model must record (`.errors`), not
    silently accept."""
    async def main():
        pins = FakePinBus()
        chain = _two_tap_chain(pins)
        pins.set_input(TCK, 0)
        pins.set_input(TMS, 0)
        pins.set_input(TDI, 0)
        task = asyncio.create_task(chain.run())
        try:
            await pins.run_cycles(3)          # let the watcher observe a clean idle period
            # change TMS and raise TCK in the SAME tick -- no setup margin at all.
            pins.set_input(TMS, 1)
            pins.set_input(TCK, 1)
            await pins.run_cycles(1)
            pins.set_input(TCK, 0)
            await pins.run_cycles(2)
        finally:
            task.cancel()
        return chain

    chain = asyncio.run(main())
    assert len(chain.errors) == 1, chain.errors
    assert "setup violation" in chain.errors[0]


def test_jtag_chain_model_flags_hold_violation():
    """TMS held stable through the TCK rise (a clean setup), then changed
    on the very next cycle -- less than one full cycle of hold past the
    edge -- must also be recorded, distinctly from a setup violation."""
    async def main():
        pins = FakePinBus()
        chain = _two_tap_chain(pins)
        pins.set_input(TCK, 0)
        pins.set_input(TMS, 0)
        pins.set_input(TDI, 0)
        task = asyncio.create_task(chain.run())
        try:
            await pins.run_cycles(3)
            pins.set_input(TCK, 1)
            await pins.run_cycles(1)          # clean rise: TMS unchanged, no setup violation
            pins.set_input(TMS, 1)            # changed on the very next cycle: no hold margin
            await pins.run_cycles(1)
            pins.set_input(TCK, 0)
            await pins.run_cycles(2)
        finally:
            task.cancel()
        return chain

    chain = asyncio.run(main())
    assert len(chain.errors) == 1, chain.errors
    assert "hold violation" in chain.errors[0]


def test_jtag_chain_model_clean_walk_has_no_errors():
    """The same walk as test_jtag_chain_model_shifts_two_idcodes_through_the_wire,
    but only checking `.errors` -- a comfortable setup margin (TMS/TDI
    always set while TCK is low) must never be flagged."""
    async def main():
        pins = FakePinBus()
        chain = _two_tap_chain(pins)
        pins.set_input(TCK, 0)
        pins.set_input(TMS, 0)
        pins.set_input(TDI, 0)
        task = asyncio.create_task(chain.run())
        try:
            for _ in range(20):
                await _tck_cycle(pins, 0, 1)
        finally:
            task.cancel()
        return chain

    chain = asyncio.run(main())
    assert chain.errors == [], chain.errors
