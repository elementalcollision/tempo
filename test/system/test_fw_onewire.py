"""Firmware-level system tests for the 1-Wire bus master (PRD S3): assemble
fw/examples/onewire_master.s with the real assembler, load (backdoor into
the generic RTL memory; over SPI at gate level and with MEM=ihp), run, and
check against the independent peer model in tempo_tb/models/onewire.py
(VERIFICATION.md layer L3).

This module does not import test_firmware (per the task's isolation
rules); boot() below is the same pattern, copied locally.

Kept deliberately small (1-2 devices per test): a standard-speed search
pass alone is ~750k cycles, and RTL cocotb only runs about 11-16k
cycles/s under Icarus (docs/spec/VERIFICATION.md; a few times that under
Verilator, which per-push CI uses); the device-count sweep, timing
corners and fault-injection breadth live in
test/tempo_tb/tests/test_onewire_iss.py instead, which runs the same
firmware against the same model on tools.tempo.iss (about 180k cycles/s).

Run: make -C test COCOTB_TEST_MODULES=test_fw_onewire
     make -C test GATES=yes NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_onewire \
          COCOTB_TESTCASE=test_fw_onewire_reset_presence,test_fw_onewire_search_two_devices,test_fw_onewire_convert_and_readsp
"""
from __future__ import annotations

import os
import pathlib
import struct
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                                   # noqa: E402
from tempo_tb import PinBus, SpiHost                                  # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                              # noqa: E402
from tempo_tb.models.onewire import (                                 # noqa: E402
    Ds18b20Model,
    OneWireBus,
    RomOnlyModel,
    dallas_crc8,
)

CLK_NS = 20
TIMEOUT = dict(timeout_time=250, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
OW_PIN = 4
PRES = 0x0C44
ROMTAB = 0x0C00
RESULTS = 0x0C60
CNT_RESYNC = 0x0CE0


class _AllZeroRom(RomOnlyModel):
    """A ROM-only device whose family code is 0x00 (unassigned by Maxim)
    instead of RomOnlyModel's normal 0x01, so that with an all-zero
    serial its full 8-byte ROM -- family, serial and CRC alike -- is
    bytes(8): CRC-8/MAXIM residue 0 (like any all-zero span), but never
    data a real device would present."""

    FAMILY_CODE = 0x00


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def boot(dut):
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:                       # gate level: give every flop a value before reset does
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


def _rom_words(dev) -> list[int]:
    return list(struct.unpack("<II", dev.rom))


def _rom_bytes(lo: int, hi: int) -> bytes:
    return struct.pack("<II", lo, hi)


async def _pop_n(host, n: int, buf: list[int] | None = None, max_polls: int = 2000,
                  gap: int = 400) -> list[int]:
    """Pop exactly n words. The host's POP command drains the whole C2H
    FIFO in one SPI transaction (HOST.md), so a firmware burst that pushes
    more than one logical reply with no host interaction in between (e.g.
    ow_search's count-then-every-ROM) can hand back more words than the
    caller currently wants in a single `host.pop()`. `buf`, when passed,
    is a list this function both reads (any words a previous call already
    fetched but did not need) and appends its own excess to for the next
    call -- callers that pop several related bursts pass the same `buf`
    through every call in the group."""
    got: list[int] = buf if buf is not None else []
    for _ in range(max_polls):
        got += await host.pop()
        if len(got) >= n:
            if buf is not None:
                result, buf[:] = got[:n], got[n:]
                return result
            return got[:n]
        await ClockCycles(host.dut.clk, gap)
    raise TimeoutError(f"only {len(got)} of {n} words popped")


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_reset_presence(dut):
    """RESET against a single present device: status OK, and the measured
    tPDHIGH/tPDLOW both land inside the datasheet window."""
    pins, host = await boot(dut)
    dev = Ds18b20Model(bytes(range(1, 7)))
    bus = OneWireBus(pins, OW_PIN, [dev])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x01])
    (status,) = await _pop_n(host, 1, max_polls=4000)
    assert status == 0, status
    pres = (await host.read_mem(PRES, 1))[0]
    tpdh, tpdl = pres & 0xFFFF, (pres >> 16) & 0xFFFF
    assert 15 * 50 <= tpdh <= 60 * 50, tpdh
    assert tpdl >= 60 * 50, tpdl
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_reset_no_presence(dut):
    """RESET with nothing on the bus: status NO_PRESENCE (1)."""
    pins, host = await boot(dut)
    bus = OneWireBus(pins, OW_PIN, [])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x01])
    (status,) = await _pop_n(host, 1, max_polls=4000)
    assert status == 1, status
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_reset_out_of_spec_presence(dut):
    """A device whose presence pulse is well below the 60 us tPDLOW floor
    is measured, not silently accepted: status OUT_OF_SPEC (3)."""
    pins, host = await boot(dut)
    dev = Ds18b20Model(bytes(range(1, 7)), presence_duration_cycles=20 * 50)
    bus = OneWireBus(pins, OW_PIN, [dev])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x01])
    (status,) = await _pop_n(host, 1, max_polls=4000)
    assert status == 3, status
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_read_rom(dut):
    """READ ROM against a single device: correct ROM, CRC valid; a second
    device with a corrupted ROM CRC is correctly rejected; a third,
    all-zero ROM (CRC-8/MAXIM residue 0, like any all-zero buffer, but
    never real data -- family 0x00 is unassigned) is rejected too."""
    pins, host = await boot(dut)
    dev = RomOnlyModel(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]))
    bus = OneWireBus(pins, OW_PIN, [dev])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x04])
    status, lo, hi = await _pop_n(host, 3, max_polls=4000)
    assert status == 0, status
    assert _rom_bytes(lo, hi) == dev.rom
    bus.stop()
    assert bus.errors == []

    # Same boot (one `dut.clk` driver per test, matching test_firmware.py's
    # own test_fw_i2c_master pattern of a second device on the same running
    # firmware instance rather than a second boot()): swap in a device with
    # a corrupted ROM CRC and issue a fresh READ_ROM.
    bad = RomOnlyModel(bytes([1, 2, 3, 4, 5, 6]), rom_crc_fault=True)
    bus2 = OneWireBus(pins, OW_PIN, [bad])
    bus2.start()
    await host.push([0x04])
    status2, _, _ = await _pop_n(host, 3, max_polls=4000)
    assert status2 == 1, status2
    bus2.stop()
    assert bus2.errors == []

    # Same boot again: an all-zero ROM. dallas_crc8(bytes(7)) == 0, so the
    # residue alone would call this "good"; ow_crc8_check's explicit
    # all-zero check must reject it anyway.
    assert dallas_crc8(bytes(7)) == 0
    zero = _AllZeroRom(bytes(6))
    assert zero.rom == bytes(8)
    bus3 = OneWireBus(pins, OW_PIN, [zero])
    bus3.start()
    await host.push([0x04])
    status3, _, _ = await _pop_n(host, 3, max_polls=4000)
    assert status3 == 1, status3
    bus3.stop()
    assert bus3.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_search_two_devices(dut):
    """SEARCH ROM enumerates both devices on a 2-device bus, each with a
    valid CRC-8."""
    pins, host = await boot(dut)
    a = Ds18b20Model(bytes([1, 0x11, 0x22, 0x33, 0x44, 0x55]), temperature_c=12.0)
    b = RomOnlyModel(bytes([2, 0x11, 0x22, 0x33, 0x44, 0x55]))
    bus = OneWireBus(pins, OW_PIN, [a, b])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x02])
    buf: list[int] = []
    (ndev,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert ndev == 2, ndev
    (trunc,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert trunc == 0, trunc
    words = await _pop_n(host, 4, buf=buf, max_polls=6000, gap=1000)
    found = {_rom_bytes(words[0], words[1]), _rom_bytes(words[2], words[3])}
    assert found == {a.rom, b.rom}
    for rom in found:
        assert dallas_crc8(rom) == 0
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_search_drops_crc_faulted_rom_bad_sorts_first(dut):
    """SEARCH ROM's per-candidate CRC check must drop a corrupted
    candidate and keep enumerating, not abort the whole pass: with the
    corrupted ROM sorting BEFORE the good one in AN187 traversal order
    (family 0x02, LSB 0, before family 0x01, LSB 1), the old
    `call ow_crc8_check; bnz r1, srch_done` silently erased the
    still-undiscovered good device (ndev=0, indistinguishable from an
    empty bus)."""
    pins, host = await boot(dut)
    bad = RomOnlyModel(bytes([2, 2, 2, 2, 2, 2]), rom_crc_fault=True)
    good = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]))
    bus = OneWireBus(pins, OW_PIN, [bad, good])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x02])
    buf: list[int] = []
    (ndev,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert ndev == 1, ndev
    (trunc,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert trunc == 0, trunc
    lo, hi = await _pop_n(host, 2, buf=buf, max_polls=6000, gap=1000)
    assert _rom_bytes(lo, hi) == good.rom, "the good device was dropped along with the bad one"
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_alarm_search(dut):
    """ALARM SEARCH finds only the alarmed device on a 2-device bus."""
    pins, host = await boot(dut)
    a = Ds18b20Model(bytes([1, 1, 1, 1, 1, 1]))
    b = Ds18b20Model(bytes([2, 2, 2, 2, 2, 2]))
    b.alarm_active = True
    bus = OneWireBus(pins, OW_PIN, [a, b])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x03])
    buf: list[int] = []
    (n,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert n == 1, n
    (trunc,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert trunc == 0, trunc
    lo, hi = await _pop_n(host, 2, buf=buf, max_polls=6000, gap=1000)
    assert _rom_bytes(lo, hi) == b.rom
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_convert_and_readsp(dut):
    """CONVERT_ONE + READSP_ONE on a specific device: temperature and
    TH/TL round-trip through the scratchpad with a valid CRC-8; a second
    device with a corrupted scratchpad CRC is correctly rejected."""
    pins, host = await boot(dut)
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=-10.5, convert_cycles=400)
    bus = OneWireBus(pins, OW_PIN, [dev])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    lo, hi = _rom_words(dev)
    await host.push([0x06, lo, hi])
    (status,) = await _pop_n(host, 1, max_polls=4000)
    assert status == 0, status
    await host.push([0x07, lo, hi])
    words = await _pop_n(host, 4, max_polls=4000)
    assert words[0] == 0, words
    raw = words[1] & 0xFFFF
    signed = raw - 0x10000 if raw & 0x8000 else raw
    assert signed / 16.0 == -10.5
    bus.stop()
    assert bus.errors == []

    # Same boot: swap in a device with a corrupted scratchpad CRC (READSP_ONE
    # issues its own RESET + MATCH ROM internally, ISA.md/PROGRAMMING.md
    # protocol above). Checks the actual scratchpad CONTENT, not just the
    # status, and that the firmware still accepts a further command
    # afterward -- the READSP_ONE hang this pins (ow_push_status_sp's
    # nested `call ow_crc8_check` clobbered r7 with no save/restore, so
    # its `ret` re-entered itself forever) would otherwise still pass this
    # test's status check alone, since the stale re-push it looped on
    # happens to start with 1, the same "CRC bad" status expected here.
    bad = Ds18b20Model(bytes([7, 7, 7, 7, 7, 7]), scratchpad_crc_fault=True, convert_cycles=400)
    bus2 = OneWireBus(pins, OW_PIN, [bad])
    bus2.start()
    lo2, hi2 = _rom_words(bad)
    await host.push([0x07, lo2, hi2])
    words2 = await _pop_n(host, 4, max_polls=4000)
    assert words2[0] == 1, words2
    sp = bad.scratchpad                   # 9 bytes: sp0..3, sp4..7, sp8 (upper 3 bytes zero-padded)
    sp_words = [struct.unpack("<I", sp[0:4])[0], struct.unpack("<I", sp[4:8])[0], sp[8]]
    assert words2[1:4] == sp_words, (words2[1:4], sp.hex())

    # The firmware must still accept a further command -- proof it did not
    # hang re-pushing the same stale status forever (bad's own bus is still
    # up, so a healthy RESET here means real presence detection, not a
    # coincidental no-presence 1).
    await host.push([0x01])
    (status3,) = await _pop_n(host, 1, max_polls=4000)
    assert status3 == 0, status3
    bus2.stop()
    assert bus2.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_temp_all(dut):
    """TEMP_ALL on a 2-device bus (one DS18B20, one ROM-only): the
    DS18B20's temperature comes back correctly, the ROM-only device is
    reported skipped (status 0xFF, not family 0x28)."""
    pins, host = await boot(dut)
    a = Ds18b20Model(bytes([1, 0, 0, 0, 0, 1]), temperature_c=18.75, convert_cycles=400)
    b = RomOnlyModel(bytes([2, 0, 0, 0, 0, 2]))
    bus = OneWireBus(pins, OW_PIN, [a, b])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)
    await host.push([0x02])                            # SEARCH first, to populate ROMTAB
    buf: list[int] = []
    (n,) = await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)
    assert n == 2
    await _pop_n(host, 1, buf=buf, max_polls=6000, gap=1000)   # truncated flag: unused here
    await _pop_n(host, 2 * n, buf=buf, max_polls=6000, gap=1000)
    await host.push([0x08])                             # TEMP_ALL
    (nres,) = await _pop_n(host, 1, max_polls=6000, gap=1000)
    assert nres == 2
    by_family = {a.rom: a, b.rom: b}
    for i in range(2):
        rom_lo, rom_hi = await host.read_mem(ROMTAB + 8 * i, 2)
        rom = _rom_bytes(rom_lo, rom_hi)
        status = (await host.read_mem(RESULTS + 16 * i, 1))[0]
        dev = by_family[rom]
        if isinstance(dev, RomOnlyModel):
            assert status == 0xFF, status
        else:
            assert status == 0, status
            sp0 = (await host.read_mem(RESULTS + 16 * i + 4, 1))[0]
            raw = sp0 & 0xFFFF
            signed = raw - 0x10000 if raw & 0x8000 else raw
            assert signed / 16.0 == dev.temperature_c
    bus.stop()
    assert bus.errors == []


@cocotb.test(**TIMEOUT)
async def test_fw_onewire_composed_primitives(dut):
    """The composable primitives (RESET, SKIP_ROM/MATCH_ROM, WRITE_BYTE,
    READ_BYTE) reproduce CONVERT T + READ SCRATCHPAD when composed by the
    host one raw command at a time, exactly the way PROGRAMMING.md
    documents them being used to build any other transaction."""
    pins, host = await boot(dut)
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=3.5, convert_cycles=400)
    bus = OneWireBus(pins, OW_PIN, [dev])
    bus.start()
    await host.load_program(fw("onewire_master"))
    await host.run((0,))
    await ClockCycles(dut.clk, 50)

    await host.push([0x01])                             # RESET
    (status,) = await _pop_n(host, 1, max_polls=4000)
    assert status == 0

    await host.push([0x0B])                             # SKIP_ROM
    await _pop_n(host, 1, max_polls=4000)

    await host.push([0x09, 0x44])                        # WRITE_BYTE(CONVERT T)
    await _pop_n(host, 1, max_polls=4000)

    done = False
    for _ in range(200):
        await host.push([0x0A])                          # READ_BYTE
        (b,) = await _pop_n(host, 1, max_polls=4000)
        if b & 1:
            done = True
            break
    assert done

    await host.push([0x01])                              # fresh RESET before selecting again
    await _pop_n(host, 1, max_polls=4000)
    lo, hi = _rom_words(dev)
    await host.push([0x0C, lo, hi])                       # MATCH_ROM
    await _pop_n(host, 1, max_polls=4000)
    await host.push([0x09, 0xBE])                         # WRITE_BYTE(READ SCRATCHPAD)
    await _pop_n(host, 1, max_polls=4000)
    sp = bytearray(9)
    for i in range(9):
        await host.push([0x0A])
        (byte,) = await _pop_n(host, 1, max_polls=4000)
        sp[i] = byte
    assert dallas_crc8(bytes(sp)) == 0, sp.hex()
    raw = sp[0] | (sp[1] << 8)
    signed = raw - 0x10000 if raw & 0x8000 else raw
    assert signed / 16.0 == 3.5
    bus.stop()
    assert bus.errors == []
