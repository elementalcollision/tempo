"""Firmware-level system tests for the JTAG and SWD debug-probe master (PRD
S3): assemble fw/examples/jtag_probe.s and fw/examples/swd_probe.s with the
real assembler, load (backdoor into the generic RTL memory; over SPI at
gate level and with MEM=ihp), run, and check against the independent peer
models in tempo_tb/models/{jtag,swd}.py (VERIFICATION.md layer L3).

This module does not import test_firmware (per the task's isolation rules);
boot() below is the same pattern, copied locally.

Run: make -C test COCOTB_TEST_MODULES=test_fw_jtag_swd
"""
from __future__ import annotations

import os
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                        # noqa: E402
from tempo_tb import PinBus, SpiHost, CSR                   # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                    # noqa: E402
from tempo_tb.models.jtag import JtagChainModel, JtagTap, _CAPTURE_IR_PATTERN   # noqa: E402
from tempo_tb.models.swd import SwDpModel                   # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- JTAG probe: pin-space indices (fw/examples/jtag_probe.s) --------------
TCK, TDI, TDO, TMS = 10, 11, 1, 0
J_SETUP, J_RESET, J_DISCOVER, J_SCAN_IR, J_SCAN_DR = 1, 2, 3, 4, 5
J_TDI_BASE, J_TMS_BASE, J_TDO_BASE = 0x0C00, 0x0C40, 0x0C90
J_RESULT = 0x0D10

# ---- SWD probe: pin-space indices (fw/examples/swd_probe.s) ----------------
SWCLK, SWDIO = 10, 0
S_SETUP, S_CONNECT, S_READ_DP, S_WRITE_DP, S_READ_AP, S_WRITE_AP, S_WRITE_SELECT, S_WRITE_ABORT = \
    1, 2, 3, 4, 5, 6, 7, 8


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def boot(dut):
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


async def cmd(host, op: int, arg: int = 0, data: list[int] | None = None) -> tuple[int, int]:
    """Send one probe command word (op | arg<<16), optionally followed by a
    second H2C word, and return the {status, value} reply."""
    words = [op | ((arg & 0xFFFF) << 16)] + (data or [])
    await host.push(words)
    got: list[int] = []
    for _ in range(400):
        got += await host.pop()
        if len(got) >= 2:
            break
        await ClockCycles(host.dut.clk, 100)
    assert len(got) >= 2, f"no {{status,value}} reply to op {op:#x}"
    return got[0], got[1]


# =============================================================================
# JTAG
# =============================================================================

IDCODE_A = 0x1BA00477   # nearest TDI, 4-bit IR (an arbitrary-but-fixed test value)
IDCODE_B = 0x2A55A0C7   # nearest TDO, 5-bit IR


def _two_tap_chain(pins) -> JtagChainModel:
    taps = [
        JtagTap(irlen=4, idcode=IDCODE_A, idcode_instr=0b1110, state="TLR"),
        JtagTap(irlen=5, idcode=IDCODE_B, idcode_instr=0b00001, state="TLR"),
    ]
    return JtagChainModel(pins, tck=TCK, tms=TMS, tdi=TDI, tdo=TDO, taps=taps)


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_discover(dut):
    """jtag_probe.s DISCOVER against a 2-TAP chain with distinct IDCODEs and
    IR lengths: device count, total IR length and per-device IDCODEs, cross
    checked three independent ways, with no chain-timing violations."""
    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, J_SETUP, arg=10)
    assert status == 0
    status, value = await cmd(host, J_DISCOVER)
    assert status == 0, f"DISCOVER status {status}"
    ndev = value & 0xFF
    ir_total = (value >> 8) & 0xFF
    ndev_bypass = (value >> 16) & 0xFF
    assert (ndev, ir_total, ndev_bypass) == (2, 9, 2), (ndev, ir_total, ndev_bypass)

    result = await host.read_mem(J_RESULT, 12)
    assert result[0] == 0                          # status (again, in the block)
    assert result[1:4] == [2, 9, 2]
    assert result[4] == IDCODE_B and result[5] == IDCODE_A, [hex(x) for x in result[4:6]]
    assert result[6:12] == [0] * 6                 # only 2 real devices

    assert chain.errors == [], chain.errors
    assert chain.states == ["RTI", "RTI"]

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_scan_ir_dr(dut):
    """SCAN_IR selects BYPASS on both TAPs (an all-zero, non-IDCODE
    instruction), then SCAN_DR reads back two single 0 bits (BYPASS) instead
    of the IDCODEs -- proving the host-driven generic scan path, not just
    DISCOVER's own internal scans, walks the chain correctly."""
    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    await cmd(host, J_SETUP, arg=8)
    await cmd(host, J_RESET)

    # IR = 9 bits, all 0 (neither TAP's idcode_instr) -> BYPASS on both.
    await host.write_mem(J_TDI_BASE + 4, [0x00000000])
    status, value = await cmd(host, J_SCAN_IR, arg=9)
    assert status == 0 and value == 0

    # DR scan of 2 bits, TDI = 1s: each BYPASS device contributes its
    # captured 0 first, so TDO should read back 0b00 (both bits 0).
    await host.write_mem(J_TDI_BASE + 4, [0xFFFFFFFF])
    status, value = await cmd(host, J_SCAN_DR, arg=2)
    assert status == 0
    tdo = (await host.read_mem(J_TDO_BASE + 4, 1))[0]
    assert (tdo & 0x3) == 0, hex(tdo)

    assert chain.errors == [], chain.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_scan_after_longer_scan_ends_in_idle(dut):
    """A scan must end in Run-Test/Idle whatever ran before it.  The TMS
    stream of a scan of n bits occupies TMS words 0..W, W = (n+65)/32,
    because SER1 runs 16 bits ahead of SER0; scan_common used to clear only
    words 0..W-1, so a shorter scan whose last 16 TCK edges fall in word W
    replayed the Exit1/Update TMS=1 bits an earlier, longer scan had left
    there (DISCOVER's 94-bit BYPASS scan leaves them in word 4, its 158-bit
    IR flush in word 6).  The TAPs then left Run-Test/Idle after the scan was
    complete, with status 0 and correct data.  Found on 2026-11-12 by the
    sigrok cross-check (docs/SIGROK.md); fixed in sc_zero_tms the same day.
    Lengths: 64 and 127 hit word 4 and word 6; 31 hits word 3."""
    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, _ = await cmd(host, J_SETUP, arg=10)
    assert status == 0
    status, _ = await cmd(host, J_DISCOVER)
    assert status == 0
    assert chain.states == ["RTI", "RTI"]

    for n in (64, 127, 31, 129, 2):
        await host.write_mem(J_TDI_BASE + 4, [0] * 5)
        status, _ = await cmd(host, J_SCAN_DR, arg=n)
        assert status == 0, f"SCAN_DR {n}: status {status}"
        await ClockCycles(dut.clk, 2000)       # any stray TCK edges would have run by now
        assert chain.states == ["RTI", "RTI"], f"after SCAN_DR {n}: TAP states {chain.states}"

    # and the next scan still works: BYPASS on both, two captured zeros come back
    await host.write_mem(J_TDI_BASE + 4, [0x00000000])
    status, value = await cmd(host, J_SCAN_IR, arg=9)
    assert status == 0 and value == 0
    await host.write_mem(J_TDI_BASE + 4, [0xFFFFFFFF])
    status, _ = await cmd(host, J_SCAN_DR, arg=2)
    assert status == 0
    tdo = (await host.read_mem(J_TDO_BASE + 4, 1))[0]
    assert (tdo & 0x3) == 0, hex(tdo)
    assert chain.states == ["RTI", "RTI"]
    assert chain.errors == [], chain.errors

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_p5_floor(dut):
    """SETUP's validated floor, P=5: a plain, direct P-sweep measurement
    (not a hand-derived number -- see jtag_probe.s's module doc) found P=4
    corrupts every scan (TDO's fixed 2-cycle pad synchronizer, ISA.md 1.4/
    4.7, eats the whole half-bit window) while P=5..10 are all clean.
    SETUP(5) must be accepted and DISCOVER must come back exactly as clean
    as the P=8/P=10 cases exercised elsewhere in this module."""
    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, J_SETUP, arg=5)
    assert status == 0
    status, value = await cmd(host, J_DISCOVER)
    assert status == 0, f"DISCOVER status {status} at the P=5 floor"
    ndev = value & 0xFF
    ir_total = (value >> 8) & 0xFF
    ndev_bypass = (value >> 16) & 0xFF
    assert (ndev, ir_total, ndev_bypass) == (2, 9, 2), (ndev, ir_total, ndev_bypass)
    assert chain.errors == [], chain.errors

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_p4_below_floor(dut):
    """One below the validated floor: SETUP itself now rejects P=4 with
    BAD_ARG (it used to be accepted and only failed later, at DISCOVER, by
    tripping DISCOVER's own three-way cross-check into CHAIN_BROKEN -- see
    jtag_probe.s's module doc for the corruption mechanism). The thread
    must still be alive and usable afterward (SETUP back to a valid P and
    DISCOVER both still work), proving the rejected SETUP left no bad
    state behind."""
    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, J_SETUP, arg=4)
    assert status == 4, f"expected BAD_ARG for P=4 (below the floor), got status={status}"

    status, value = await cmd(host, J_SETUP, arg=8)
    assert status == 0
    status, value = await cmd(host, J_DISCOVER)
    assert status == 0, f"DISCOVER status {status} after a rejected SETUP"
    ndev = value & 0xFF
    ir_total = (value >> 8) & 0xFF
    ndev_bypass = (value >> 16) & 0xFF
    assert (ndev, ir_total, ndev_bypass) == (2, 9, 2), (ndev, ir_total, ndev_bypass)
    assert chain.errors == [], chain.errors

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


def _three_tap_chain_with_bypass_only(pins) -> JtagChainModel:
    """Nearest TDI to nearest TDO: an IDCODE device, a device with no
    IDCODE register at all (permitted by IEEE 1149.1; always BYPASS,
    JtagTap(idcode=None)), then another IDCODE device -- exercising the
    bypass-only case DISCOVER's own doc claims to handle but which the
    original 2-TAP fixture (both devices with an IDCODE) never touched."""
    taps = [
        JtagTap(irlen=4, idcode=IDCODE_A, idcode_instr=0b1110, state="TLR"),
        JtagTap(irlen=3, idcode=None, idcode_instr=0, state="TLR"),
        JtagTap(irlen=5, idcode=IDCODE_B, idcode_instr=0b00001, state="TLR"),
    ]
    return JtagChainModel(pins, tck=TCK, tms=TMS, tdi=TDI, tdo=TDO, taps=taps)


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_discover_bypass_only_and_scan_dr_crosses_word(dut):
    """DISCOVER against a 3-TAP chain where the middle device has no
    IDCODE register at all (JtagTap(idcode=None)) -- proving DISCOVER's
    device count and per-device IDCODE table handle a bypass-only device
    correctly, not just chains where every device has an IDCODE (the
    original 2-TAP fixture's blind spot). Then a host SCAN_DR of 65 bits
    (>=64) re-reads the nearest-TDI device's IDCODE directly off the wire
    at DR bit positions 33..64, which straddle the 32-bit
    TDO_BASE+4/TDO_BASE+8 word boundary in the host read-back buffer --
    proving the generic scan path assembles a multi-word capture
    correctly, not just the single-word captures every other test here
    uses."""
    pins, host = await boot(dut)
    chain = _three_tap_chain_with_bypass_only(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, J_SETUP, arg=8)
    assert status == 0
    status, value = await cmd(host, J_DISCOVER)
    assert status == 0, f"DISCOVER status {status}"
    ndev = value & 0xFF
    ir_total = (value >> 8) & 0xFF
    ndev_bypass = (value >> 16) & 0xFF
    assert (ndev, ir_total, ndev_bypass) == (3, 12, 3), (ndev, ir_total, ndev_bypass)

    result = await host.read_mem(J_RESULT, 12)
    assert result[0] == 0
    assert result[1:4] == [3, 12, 3]
    assert result[4] == IDCODE_B, hex(result[4])     # nearest TDO
    assert result[5] == 0, result[5]                 # idcode=None: "no IDCODE"
    assert result[6] == IDCODE_A, hex(result[6])      # nearest TDI
    assert result[7:12] == [0] * 5                    # only 3 real devices
    assert chain.errors == [], chain.errors
    assert chain.states == ["RTI", "RTI", "RTI"]

    # ---- host SCAN_DR, 65 bits (>=64): re-read the nearest-TDI IDCODE
    # directly, straddling the word boundary. J_RESET first, since
    # DISCOVER's own IR-flush step (by design) leaves every TAP in
    # BYPASS; a fresh TLR/RTI restores IDCODE-select on the two
    # IDCODE-capable devices (IEEE 1149.1's mandatory post-reset default).
    await cmd(host, J_RESET)
    await host.write_mem(J_TDI_BASE + 4, [0xFFFFFFFF] * 3)
    status, value = await cmd(host, J_SCAN_DR, arg=65)
    assert status == 0 and value == 0
    tdo = await host.read_mem(J_TDO_BASE + 4, 3)
    assert tdo[0] == IDCODE_B, hex(tdo[0])                     # bits 0..31
    assert tdo[1] & 1 == 0, hex(tdo[1])                        # bit 32: the bypass device's single 0
    idcode_a_seen = ((tdo[1] >> 1) & 0x7FFFFFFF) | ((tdo[2] & 1) << 31)
    assert idcode_a_seen == IDCODE_A, hex(idcode_a_seen)       # bits 33..64

    assert chain.errors == [], chain.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_jtag_scan_length_limit_478(dut):
    """The documented SCAN_IR/SCAN_DR range 1..478 bits (WRITEUP: "scans up to
    478 bits"), from both sides on the 2-TAP chain: n = 478 is accepted for
    both scans and returns bit-exact data, n = 479 and n = 0 are refused with
    BAD_ARG (status 4) without a single TCK edge and without touching the TDO
    buffer. The expected TDO stream is derived from the chain model's own
    registers: the TAPs' captured contents (nearest TDO first), then the TDI
    stream delayed by the chain's total register length; the last IR scan's
    update is checked against the bits the TAPs must hold."""
    import random

    pins, host = await boot(dut)
    chain = _two_tap_chain(pins)
    chain.start()
    await host.load_program(fw("jtag_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    N_MAX = 478
    NW = (N_MAX + 31) // 32                        # 15 words of TDI / TDO buffer
    rng = random.Random(N_MAX)
    tdi_bits = [rng.getrandbits(1) for _ in range(N_MAX)]
    tdi_bits[-2:] = [1, 0]          # the last bit differs from its neighbour: a dropped or repeated last clock shows
    assert 0.3 < sum(tdi_bits) / N_MAX < 0.7        # mixed polarity throughout: a stuck tail cannot match
    tdi_words = [sum(b << i for i, b in enumerate(tdi_bits[32 * w:32 * w + 32])) for w in range(NW)]

    def bits_of(words, n):
        return [(words[i // 32] >> (i % 32)) & 1 for i in range(n)]

    async def scan(op, n):
        await host.write_mem(J_TDI_BASE + 4, tdi_words)
        status, value = await cmd(host, op, arg=n)
        return status, value, await host.read_mem(J_TDO_BASE + 4, NW)

    status, value = (await cmd(host, J_SETUP, arg=5))
    assert (status, value) == (0, 0)                # P = 5: the fastest legal TCK, so 478 bits stay short
    await cmd(host, J_RESET)

    # ---- n = 478 DR: both IDCODEs (nearest TDO first, LSB first), then the TDI stream
    taps = chain.taps
    cap_dr = [b for t in reversed(taps) for b in [(t.idcode >> i) & 1 for i in range(32)]]
    status, value, tdo = await scan(J_SCAN_DR, N_MAX)
    assert (status, value) == (0, 0)
    assert bits_of(tdo, N_MAX) == (cap_dr + tdi_bits)[:N_MAX]

    # ---- n = 478 IR: each TAP's captured 0b01 (nearest TDO first), then the TDI stream
    cap_ir = [b for t in reversed(taps) for b in [(_CAPTURE_IR_PATTERN >> i) & 1 for i in range(t.irlen)]]
    assert len(cap_ir) == 9
    status, value, tdo = await scan(J_SCAN_IR, N_MAX)
    assert (status, value) == (0, 0)
    assert bits_of(tdo, N_MAX) == (cap_ir + tdi_bits)[:N_MAX]
    # the last bits went in too: the update loaded the final 9 TDI bits (4 into the TAP nearest TDI, the 5 before them
    # into the next one)
    assert taps[0].instr == sum(b << i for i, b in enumerate(tdi_bits[N_MAX - 4:]))
    assert taps[1].instr == sum(b << i for i, b in enumerate(tdi_bits[N_MAX - 9:N_MAX - 4]))

    # ---- n = 479 and n = 0: refused, nothing clocked, nothing written
    before_tdo = await host.read_mem(J_TDO_BASE + 4, NW)
    edges = len(chain.rises)
    for op in (J_SCAN_DR, J_SCAN_IR):
        for n in (N_MAX + 1, 0):
            status, value = await cmd(host, op, arg=n)
            assert (status, value) == (4, 0), (op, n, status, value)
    assert len(chain.rises) == edges, "a refused scan clocked TCK"
    assert await host.read_mem(J_TDO_BASE + 4, NW) == before_tdo

    # ---- and the probe still works afterwards: 478 again (the refusal restored the return address)
    status, value, tdo = await scan(J_SCAN_IR, N_MAX)
    assert (status, value) == (0, 0)
    assert bits_of(tdo, N_MAX) == (cap_ir + tdi_bits)[:N_MAX]

    assert chain.errors == [], chain.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=20_000)
    assert await host.haltcode(0) == 0


# =============================================================================
# SWD
# =============================================================================

@cocotb.test(**TIMEOUT)
async def test_fw_swd_connect(dut):
    """swd_probe.s CONNECT: JTAG-to-SWD switch, line reset, DPIDR read --
    ACK OK, correct DPIDR and parity, no turnaround or host-drive
    violations."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, S_SETUP, arg=24)
    assert status == 0
    status, dpidr = await cmd(host, S_CONNECT)
    assert status == 0, f"CONNECT status {status}"
    assert dpidr == 0x2BA01477, hex(dpidr)
    assert dp.errors == [], dp.errors
    assert dp.mode == "SWD"

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_ctrlstat_powerup_and_abort(dut):
    """WRITE_DP(CTRL/STAT) with the debug/system power-up request bits set
    is acknowledged with the matching *ACK bits on read back; WRITE_ABORT
    completes cleanly."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)
    await cmd(host, S_SETUP, arg=24)
    await cmd(host, S_CONNECT)

    CDBGPWRUPREQ, CSYSPWRUPREQ = 1 << 28, 1 << 30
    CDBGPWRUPACK, CSYSPWRUPACK = 1 << 29, 1 << 31
    status, _ = await cmd(host, S_WRITE_DP, arg=4, data=[CDBGPWRUPREQ | CSYSPWRUPREQ])
    assert status == 0
    status, ctrl = await cmd(host, S_READ_DP, arg=4)
    assert status == 0
    assert ctrl & (CDBGPWRUPACK | CSYSPWRUPACK) == (CDBGPWRUPACK | CSYSPWRUPACK), hex(ctrl)

    status, _ = await cmd(host, S_WRITE_ABORT, data=[0x1E])
    assert status == 0
    assert dp.errors == [], dp.errors

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_ap_posted_read_write(dut):
    """WRITE_SELECT + WRITE_AP(TAR) + READ_AP round-trip through the
    MEM-AP stub's posted-read pipeline (SELECT/AP-read/RDBUFF), which
    READ_AP's two internal transactions must hide from the host."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)
    await cmd(host, S_SETUP, arg=24)
    await cmd(host, S_CONNECT)

    status, _ = await cmd(host, S_WRITE_SELECT, data=[0x00000000])   # APSEL=0, bank=0
    assert status == 0
    status, _ = await cmd(host, S_WRITE_AP, arg=0x4, data=[0xDEADBEEF])  # TAR
    assert status == 0
    status, val = await cmd(host, S_READ_AP, arg=0x4)
    assert status == 0 and val == 0xDEADBEEF, hex(val)

    status, _ = await cmd(host, S_WRITE_SELECT, data=[0x000000F0])   # bank 0xF -> IDR stub
    assert status == 0
    status, idr = await cmd(host, S_READ_AP, arg=0xC)
    assert status == 0 and idr == 0x24770011, hex(idr)

    assert dp.errors == [], dp.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_wait_retry_and_timeout(dut):
    """WAIT handling: a few WAITs are retried transparently to a final OK;
    enough WAITs to exhaust the retry budget end in WAIT_TIMEOUT with a
    DAPABORT (checked via the model's log)."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)
    await cmd(host, S_SETUP, arg=24)
    await cmd(host, S_CONNECT)

    dp.wait_count = 3
    status, dpidr = await cmd(host, S_READ_DP, arg=0)
    assert status == 0 and dpidr == 0x2BA01477
    assert dp.wait_count == 0

    log_mark = len(dp.log)                      # only inspect what this scan writes
    dp.wait_count = 8                           # exactly the retry budget: all 8 attempts WAIT
    status, _ = await cmd(host, S_READ_DP, arg=0)
    assert status == 1, f"expected WAIT_TIMEOUT, got {status}"
    assert dp.wait_count == 0

    # The firmware must actually perform the documented ABORT.DAPABORT
    # recovery write (DP write, A=0x0, data bit0 set) after retry exhaustion
    # -- not just report WAIT_TIMEOUT. Confirmed missing coverage: a fault
    # injection that dropped this write from swd_probe.s's xact_wait still
    # passed status==1 alone.
    tail = dp.log[log_mark:]
    abort_writes = [msg for _, msg in tail
                    if msg.startswith("write APnDP=0 A=0x0") and msg.endswith("data=0x1")]
    assert abort_writes, f"expected an ABORT.DAPABORT write after WAIT_TIMEOUT; log tail={tail}"

    assert dp.errors == [], dp.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_fault_handled(dut):
    """FAULT: reported once, and the sticky STICKYERR flag is cleared
    through ABORT as part of handling it (a following CTRL/STAT read shows
    it clear)."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)
    await cmd(host, S_SETUP, arg=24)
    await cmd(host, S_CONNECT)

    dp.fault_once = True
    status, _ = await cmd(host, S_READ_DP, arg=4)
    assert status == 2, f"expected FAULT, got {status}"
    STICKYERR = 1 << 5
    assert dp.ctrl & STICKYERR == 0, "STICKYERR should already be cleared by xact's ABORT"

    status, ctrl = await cmd(host, S_READ_DP, arg=4)
    assert status == 0
    assert ctrl & STICKYERR == 0, hex(ctrl)

    assert dp.errors == [], dp.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_bad_parity_detected(dut):
    """Negative test: bad RDATA parity from the target is detected. One
    corrupted reply is silently recovered via a RESEND retry (ADIv5's own
    prescribed remedy); two consecutive corruptions exhaust that remedy and
    are reported as PARITY_ERR."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)
    await cmd(host, S_SETUP, arg=24)
    await cmd(host, S_CONNECT)

    dp.bad_parity_count = 1
    status, dpidr = await cmd(host, S_READ_DP, arg=0)
    assert status == 0, "a single bad-parity reply should be recovered via RESEND"
    assert dpidr == 0x2BA01477

    dp.bad_parity_count = 2
    status, _ = await cmd(host, S_READ_DP, arg=0)
    assert status == 3, f"expected PARITY_ERR, got {status}"

    assert dp.errors == [], dp.errors
    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_p24_floor(dut):
    """SETUP's validated floor, P=24: a direct P-sweep measurement (not a
    hand-derived number -- see swd_probe.s's module doc) found P=24 is the
    smallest even P with no observed LATE at all (STATUS.late0 never
    fires) on any transaction type; P=22 already trips late0 on writes
    (a timed OUTT/SETPT missed its own deadline, ISA.md 4.5), P=20 trips
    it on reads too, and P=18 silently returns *wrong* register data with
    the firmware's own ACK still reporting OK. The floor is set at P=24
    rather than at the smallest P with merely no observed data corruption,
    so this test demonstrates the floor is fully LATE-free, not just
    correct: SETUP(24) must be accepted, CONNECT/READ_DP must come back
    clean, and late0 must stay clear throughout."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, _ = await cmd(host, S_SETUP, arg=24)
    assert status == 0
    status, dpidr = await cmd(host, S_CONNECT)
    assert status == 0, f"CONNECT status {status} at the P=24 floor"
    assert dpidr == 0x2BA01477, hex(dpidr)
    assert dp.errors == [], dp.errors

    status, dpidr = await cmd(host, S_READ_DP, arg=0)
    assert status == 0 and dpidr == 0x2BA01477, hex(dpidr)
    assert dp.errors == [], dp.errors

    # Unlike the old P=20 floor, P=24 is LATE-free: late0 must still be
    # clear after real transactions, not just after CONNECT.
    late0 = (await host.read_csr(CSR.STATUS) >> 13) & 1
    assert late0 == 0, "expected STATUS.late0 to stay clear at the P=24 floor (see the module doc)"

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_swd_p22_below_floor(dut):
    """One step below the validated floor: SETUP itself now rejects P=22
    with BAD_ARG. P=22 still returns correct data against the peer model
    (unlike P=18's silent corruption), but it already trips STATUS.late0
    on write transactions -- see swd_probe.s's module doc for why the
    floor is set at the smallest LATE-free P (24) rather than the
    smallest P with no observed data corruption. The thread must still be
    alive and usable afterward (SETUP back to a valid P and a full CONNECT
    both still work), proving the rejected SETUP left no bad state
    behind."""
    pins, host = await boot(dut)
    dp = SwDpModel(pins, swclk=SWCLK, swdio=SWDIO, dpidr=0x2BA01477)
    dp.start()
    await host.load_program(fw("swd_probe"))
    await host.run((0,))
    await ClockCycles(dut.clk, 100)

    status, value = await cmd(host, S_SETUP, arg=22)
    assert status == 4, f"expected BAD_ARG for P=22 (below the floor), got status={status}"

    status, _ = await cmd(host, S_SETUP, arg=24)
    assert status == 0
    status, dpidr = await cmd(host, S_CONNECT)
    assert status == 0, f"CONNECT status {status} after a rejected SETUP"
    assert dpidr == 0x2BA01477, hex(dpidr)
    assert dp.errors == [], dp.errors

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=50_000)
    assert await host.haltcode(0) == 0
