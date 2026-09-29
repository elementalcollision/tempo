"""OneWireBus/Ds18b20Model/RomOnlyModel vs. a small hand-rolled pure-Python
1-Wire master stub, written independently from the DS18B20 datasheet and
Maxim AN126/AN187 (not from `onewire.py`, and not from
`fw/examples/onewire_master.s`), using a `FakePinBus` (no cocotb
involved) -- the same pattern `test_i2c_model.py` uses for `I2cSlaveModel`.
"""

from __future__ import annotations

import asyncio

import pytest
from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.onewire import (
    Ds18b20Model,
    OneWireBus,
    RomOnlyModel,
    dallas_crc8,
)

PIN = 3
US = 50
CLOCK_BUDGET = 4_000_000


class OwMasterStub:
    """Just enough 1-Wire master, independent of OneWireBus, to exercise
    it: reset/presence, bit/byte read and write, the AN187 search
    algorithm, and the DS18B20 CONVERT T / READ SCRATCHPAD function
    commands. Every timing constant can be overridden per instance (kwargs
    below), so a test can inject one master-timing fault at a time while
    everything else stays datasheet-compliant -- see the "master-timing
    violations" section near the end of this file."""

    RESET_LOW = 500 * US
    RESET_HIGH = 500 * US     # tRSTH >= 480 us: release -> first post-reset slot's own fall
    WRITE1_LOW = 6 * US
    WRITE0_LOW = 65 * US
    READ_INIT_LOW = 6 * US
    READ_SAMPLE_AT = 12 * US
    SLOT_PERIOD = 75 * US
    PRESENCE_TIMEOUT = 300 * US

    def __init__(self, pins, *, reset_low=None, reset_high=None, write0_low=None,
                 write1_low=None, read_init_low=None, slot_period=None):
        self.pins = pins
        pins.set_input(PIN, None)
        self.reset_low = self.RESET_LOW if reset_low is None else reset_low
        self.reset_high = self.RESET_HIGH if reset_high is None else reset_high
        self.write0_low = self.WRITE0_LOW if write0_low is None else write0_low
        self.write1_low = self.WRITE1_LOW if write1_low is None else write1_low
        self.read_init_low = self.READ_INIT_LOW if read_init_low is None else read_init_low
        self.slot_period = self.SLOT_PERIOD if slot_period is None else slot_period

    async def _settle(self, n: int) -> None:
        for _ in range(n):
            await self.pins.wait_cycle()

    async def _settle_until(self, target_cycle: int) -> None:
        remaining = target_cycle - self.pins.cycle
        if remaining > 0:
            await self._settle(remaining)

    async def reset(self) -> dict:
        """Returns {'present': bool, 'tpdh': int|None, 'tpdl': int|None}."""
        self.pins.set_input(PIN, 0)
        await self._settle(self.reset_low)
        self.pins.set_input(PIN, None)
        release = self.pins.cycle
        rsth_target = release + self.reset_high
        fall = None
        for _ in range(self.PRESENCE_TIMEOUT):
            await self.pins.wait_cycle()
            if self.pins.resolved(PIN) == 0:
                fall = self.pins.cycle
                break
        if fall is None:
            await self._settle_until(rsth_target)
            return {"present": False, "tpdh": None, "tpdl": None}
        rise = None
        for _ in range(self.PRESENCE_TIMEOUT):
            await self.pins.wait_cycle()
            if self.pins.resolved(PIN) == 1:
                rise = self.pins.cycle
                break
        await self._settle_until(rsth_target)
        return {"present": True, "tpdh": fall - release, "tpdl": (rise - fall) if rise else None}

    async def write_bit(self, bit: int) -> None:
        low = self.write1_low if bit else self.write0_low
        self.pins.set_input(PIN, 0)
        await self._settle(low)
        self.pins.set_input(PIN, None)
        await self._settle(self.slot_period - low)

    async def read_bit(self) -> int:
        self.pins.set_input(PIN, 0)
        await self._settle(self.read_init_low)
        self.pins.set_input(PIN, None)
        await self._settle(self.READ_SAMPLE_AT - self.read_init_low)
        bit = self.pins.resolved(PIN)
        await self._settle(self.slot_period - self.READ_SAMPLE_AT)
        return bit

    async def write_byte(self, byte: int) -> None:
        for i in range(8):
            await self.write_bit((byte >> i) & 1)

    async def read_byte(self) -> int:
        v = 0
        for i in range(8):
            v |= (await self.read_bit()) << i
        return v

    async def read_bytes(self, n: int) -> bytes:
        return bytes([await self.read_byte() for _ in range(n)])

    async def search(self, alarm_only: bool = False, max_devices: int = 8) -> list[bytes]:
        """AN187 algorithm: repeated passes, each resolving one more
        device, using LastDiscrepancy to steer the next pass down the
        other branch of the most recent 0-branch choice."""
        roms: list[bytes] = []
        last_discrepancy = 0
        rom = bytearray(8)
        while len(roms) < max_devices:
            r = await self.reset()
            if not r["present"]:
                break
            await self.write_byte(0xEC if alarm_only else 0xF0)
            id_bit_number = 1
            last_zero = 0
            byte_idx, byte_mask = 0, 1
            for _ in range(64):
                id_bit = await self.read_bit()
                cmp_bit = await self.read_bit()
                if id_bit == 1 and cmp_bit == 1:
                    rom = None
                    break
                if id_bit != cmp_bit:
                    direction = id_bit
                else:
                    if id_bit_number < last_discrepancy:
                        direction = (rom[byte_idx] >> (byte_mask.bit_length() - 1)) & 1
                    else:
                        direction = 1 if id_bit_number == last_discrepancy else 0
                    if direction == 0:
                        last_zero = id_bit_number
                if direction:
                    rom[byte_idx] |= byte_mask
                else:
                    rom[byte_idx] &= ~byte_mask & 0xFF
                await self.write_bit(direction)
                id_bit_number += 1
                byte_mask <<= 1
                if byte_mask == 0x100:
                    byte_idx += 1
                    byte_mask = 1
            if rom is None:
                break
            roms.append(bytes(rom))
            last_discrepancy = last_zero
            rom = bytearray(rom)
            if last_discrepancy == 0:
                break
        return roms

    async def skip_rom(self) -> None:
        await self.write_byte(0xCC)

    async def match_rom(self, rom8: bytes) -> None:
        await self.write_byte(0x55)
        for b in rom8:
            await self.write_byte(b)

    async def read_rom(self) -> bytes:
        await self.write_byte(0x33)
        return await self.read_bytes(8)

    async def convert_t(self, timeout: int = 200_000) -> bool:
        await self.write_byte(0x44)
        for _ in range(timeout // self.SLOT_PERIOD):
            if (await self.read_bit()) == 1:
                return True
        return False

    async def read_scratchpad(self) -> bytes:
        await self.write_byte(0xBE)
        return await self.read_bytes(9)


def _make_bus(devices, master_kwargs=None, **kw):
    view = FakePinBus(who="bus")
    master_view = FakePinBus(shared=view.bus, who="master")
    bus = OneWireBus(view, PIN, devices, **kw)
    master = OwMasterStub(master_view, **(master_kwargs or {}))
    return bus, master, master_view


def _run(devices, coro, budget=CLOCK_BUDGET, master_kwargs=None, **kw):
    async def main():
        bus, master, pins = _make_bus(devices, master_kwargs=master_kwargs, **kw)
        task = asyncio.create_task(bus.run())
        try:
            return await run_with_clock(pins, coro(master), budget), bus
        finally:
            task.cancel()
    return asyncio.run(main())


# ---------------------------------------------------------------------
# CRC8 sanity (against a known-good worked example)
# ---------------------------------------------------------------------

def test_dallas_crc8_known_vector():
    # Family 0x28 + an arbitrary serial; verifying CRC(data+crc)==0, the
    # datasheet's own "CRC Generation" check.
    body = bytes([0x28, 0x11, 0x22, 0x33, 0x44, 0x55, 0x66])
    crc = dallas_crc8(body)
    assert dallas_crc8(body + bytes([crc])) == 0


# ---------------------------------------------------------------------
# reset / presence
# ---------------------------------------------------------------------

def test_reset_presence_single_device():
    dev = Ds18b20Model(bytes(range(1, 7)))
    (r, bus) = _run([dev], lambda m: m.reset())
    assert r["present"]
    assert 15 * US <= r["tpdh"] <= 60 * US, r
    assert r["tpdl"] >= 60 * US, r
    assert bus.errors == []


def test_reset_no_presence_when_bus_empty():
    (r, bus) = _run([], lambda m: m.reset())
    assert not r["present"]


def test_reset_presence_absent_device_excluded():
    present = Ds18b20Model(bytes(range(1, 7)))
    absent = Ds18b20Model(bytes([9, 9, 9, 9, 9, 9]), present=False)
    (r, bus) = _run([present, absent], lambda m: m.reset())
    assert r["present"]


# ---------------------------------------------------------------------
# out-of-spec presence timing ("a slave pulling a slot out of spec")
# ---------------------------------------------------------------------

def test_presence_pulse_out_of_spec_short_is_measured_as_such():
    """A device configured with an illegally short presence pulse (below
    the datasheet's 60 us tPDLOW floor) is measured exactly that short --
    the model does not silently round it up to something legal."""
    dev = Ds18b20Model(bytes(range(1, 7)), presence_duration_cycles=20 * US)
    (r, bus) = _run([dev], lambda m: m.reset())
    assert r["present"]
    assert r["tpdl"] < 60 * US, r


def test_presence_pulse_out_of_spec_late_is_measured_as_such():
    """A device whose presence pulse starts after the datasheet's 60 us
    tPDHIGH ceiling is measured exactly that late."""
    dev = Ds18b20Model(bytes(range(1, 7)), presence_delay_cycles=100 * US)
    (r, bus) = _run([dev], lambda m: m.reset())
    assert r["present"]
    assert r["tpdh"] > 60 * US, r


# ---------------------------------------------------------------------
# READ ROM / CRC
# ---------------------------------------------------------------------

def test_read_rom_matches_device_and_crc_checks():
    dev = RomOnlyModel(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]))

    async def sc(m):
        await m.reset()
        return await m.read_rom()

    rom, bus = _run([dev], sc)
    assert rom == dev.rom
    assert dallas_crc8(rom) == 0
    assert bus.errors == []


def test_read_rom_corrupted_crc_is_detected():
    dev = RomOnlyModel(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]), rom_crc_fault=True)

    async def sc(m):
        await m.reset()
        return await m.read_rom()

    rom, bus = _run([dev], sc)
    assert dallas_crc8(rom) != 0


# ---------------------------------------------------------------------
# MATCH ROM / SKIP ROM + CONVERT T + READ SCRATCHPAD
# ---------------------------------------------------------------------

@pytest.mark.slow   # 16 s; the model's MATCH ROM runs per push in test_onewire_iss's composed MATCH_ROM test
def test_match_rom_selects_only_the_addressed_device():
    a = Ds18b20Model(bytes([1, 1, 1, 1, 1, 1]), temperature_c=10.0)
    b = Ds18b20Model(bytes([2, 2, 2, 2, 2, 2]), temperature_c=20.0)

    async def sc(m):
        await m.reset()
        await m.match_rom(b.rom)
        ok = await m.convert_t()
        await m.reset()
        await m.match_rom(b.rom)
        sp = await m.read_scratchpad()
        return ok, sp

    (ok, sp), bus = _run([a, b], sc)
    assert ok
    assert dallas_crc8(sp) == 0
    raw = sp[0] | (sp[1] << 8)
    assert raw == (round(20.0 * 16) & 0xFFFF)
    assert not a.is_busy(bus.cycle_now())   # 'a' was never selected/converted
    assert bus.errors == []


def test_skip_rom_single_device_convert_and_read():
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=-10.5)

    async def sc(m):
        await m.reset()
        await m.skip_rom()
        ok = await m.convert_t()
        await m.reset()
        await m.skip_rom()
        return ok, await m.read_scratchpad()

    (ok, sp), bus = _run([dev], sc)
    assert ok
    assert dallas_crc8(sp) == 0
    raw = sp[0] | (sp[1] << 8)
    signed = raw - 0x10000 if raw & 0x8000 else raw
    assert signed / 16.0 == -10.5
    assert bus.errors == []


def test_read_scratchpad_corrupted_crc_is_detected():
    dev = Ds18b20Model(bytes(range(1, 7)), scratchpad_crc_fault=True)

    async def sc(m):
        await m.reset()
        await m.skip_rom()
        return await m.read_scratchpad()

    sp, bus = _run([dev], sc)
    assert dallas_crc8(sp) != 0


def test_all_zero_buffer_passes_a_naive_crc_only_check():
    """The datasheet's own CRC check (residue 0) passes for an all-zero
    buffer too (0 XORed with 0 stays 0) -- this is a property of the
    algorithm itself, independent of any model or firmware, and it is
    why a residue-0 check alone is not enough to call ROM/scratchpad data
    good. `ow_crc8_check` in `fw/examples/onewire_master.s` folds this
    all-zero rejection in explicitly; that firmware-level behavior is
    exercised on the real assembled program in
    test/tempo_tb/tests/test_onewire_iss.py
    (test_iss_read_rom_all_zero_rejected,
    test_iss_readsp_all_zero_rejected), not here -- this module only
    tests the peer model, which has no CRC-checking of its own to pin."""
    assert dallas_crc8(bytes(9)) == 0


# ---------------------------------------------------------------------
# SEARCH ROM / ALARM SEARCH
# ---------------------------------------------------------------------

def _make_family(n: int, family: int = 0x28) -> list[Ds18b20Model]:
    devs = []
    for i in range(n):
        serial = bytes([i + 1, 0x10, 0x20, 0x30, 0x40, 0x50])
        d = Ds18b20Model(serial, temperature_c=20.0 + i)
        devs.append(d)
    return devs


@pytest.mark.slow   # 53 s; the model's SEARCH runs per push in test_onewire_iss's SEARCH tests
def test_search_enumerates_every_device_once():
    devs = _make_family(4)

    async def sc(m):
        return await m.search()

    roms, bus = _run(devs, sc, budget=8_000_000)
    assert len(roms) == 4
    assert len(set(roms)) == 4
    assert set(roms) == {d.rom for d in devs}
    for r in roms:
        assert dallas_crc8(r) == 0
    assert bus.errors == []


@pytest.mark.slow   # 26 s; same shape runs per push as test_onewire_iss's adjacent-ROM SEARCH test
def test_search_two_devices_one_bit_apart():
    """A minimal, deliberately adversarial pair whose ROMs differ in only
    the last serial byte -- exercises the AN187 last-discrepancy branch
    on a single, late bit rather than the family-code bits everything
    else in this file's default serials already differ on."""
    a = RomOnlyModel(bytes([1, 1, 1, 1, 1, 0]))
    b = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]))

    async def sc(m):
        return await m.search()

    roms, bus = _run([a, b], sc)
    assert set(roms) == {a.rom, b.rom}
    assert bus.errors == []


def test_alarm_search_finds_only_alarmed_devices():
    devs = _make_family(3)
    devs[1].alarm_active = True

    async def sc(m):
        return await m.search(alarm_only=True)

    roms, bus = _run(devs, sc)
    assert roms == [devs[1].rom]
    assert bus.errors == []


def test_search_excludes_absent_device():
    present = _make_family(2)
    absent = Ds18b20Model(bytes([9, 9, 9, 9, 9, 9]), present=False)

    async def sc(m):
        return await m.search()

    roms, bus = _run(present + [absent], sc)
    assert set(roms) == {d.rom for d in present}
    assert bus.errors == []


def test_search_dir_subphase_never_driven_by_devices():
    """Every SEARCH ROM / ALARM SEARCH 'triple' (id_bit, cmp_bit, dir) has
    exactly one slot the master itself writes: dir. OneWireBus._drive_
    send_bit_if_any() must stay silent on that slot regardless of what any
    active device's ROM bit says -- only 'id' and 'cmp' are ever computed
    from device state. Pins a finding where the SEARCH branch did not
    exclude 'dir', so the model itself could spuriously assert 0 on the
    wire during the one slot per triple that belongs solely to the
    master (harmless today only because DEFAULT_SEND0_HOLD's 15 us stays
    under BIT_THRESHOLD_CYCLES' 30 us -- an incidental numeric margin,
    not a designed safeguard)."""
    view = FakePinBus(who="bus")
    a = Ds18b20Model(bytes(range(1, 7)))          # family 0x28 = 0b0010_1000: rom_bit(0) == 0
    b = RomOnlyModel(bytes([9, 9, 9, 9, 9, 9]))   # family 0x01 = 0b0000_0001: rom_bit(0) == 1
    assert a.rom_bit(0) == 0
    assert b.rom_bit(0) == 1
    bus = OneWireBus(view, PIN, [a, b])
    a.search_active = True
    b.search_active = True
    bus.phase = "SEARCH"
    bus._search_bit_index = 0

    bus._search_sub = "id"
    assert bus._drive_send_bit_if_any() is True     # a's 0 pulls id_bit low: correct, device-driven

    bus._search_sub = "cmp"
    assert bus._drive_send_bit_if_any() is True      # b's 1, complemented, pulls cmp_bit low: correct

    bus._search_sub = "dir"
    assert bus._drive_send_bit_if_any() is False     # the master's own write slot: the bus stays silent


# ---------------------------------------------------------------------
# master-timing violations (coordinator_todo item 6): OneWireBus now
# records a fault in the MASTER's own driven timing against `errors`,
# tagged with its datasheet clause, independent of any device on the
# bus. Every positive test above already asserts `bus.errors == []`;
# these inject one violation at a time via OwMasterStub's per-instance
# timing overrides and confirm it is caught.
# ---------------------------------------------------------------------

def test_master_reset_low_below_trstl_floor_is_flagged():
    """tRSTL: a reset pulse held low under the 480 us floor is flagged
    even with nothing on the bus to report presence."""
    (r, bus) = _run([], lambda m: m.reset(), master_kwargs={"reset_low": 400 * US})
    assert not r["present"]
    assert any("tRSTL" in str(e) for e in bus.errors), bus.errors


def test_master_reset_high_below_trsth_floor_is_flagged():
    """tRSTH: resuming with the first post-reset slot less than 480 us
    after the reset's own release is flagged, independent of whether a
    device answered with presence."""
    async def sc(m):
        r = await m.reset()
        await m.write_byte(0xCC)
        return r

    (r, bus) = _run([], sc, master_kwargs={"reset_high": 100 * US})
    assert any("tRSTH" in str(e) for e in bus.errors), bus.errors


def test_master_write0_outside_ceiling_is_flagged():
    """tLOW0: a write-0 slot held low well past the 120 us ceiling is
    flagged (byte 0x00 -> every bit uses write0_low). slot_period is
    widened alongside it -- the datasheet ceiling this violates (120 us)
    already exceeds the default 75 us slot period, and a low-then-
    immediately-low-again transition with no yielded high cycle in
    between would never actually surface as an observed 'release' at all
    (an artifact of this pure-Python two-coroutine model, not something
    the check itself needs to special-case)."""
    async def sc(m):
        await m.reset()
        await m.write_byte(0x00)

    (_, bus) = _run([], sc, master_kwargs={"write0_low": 150 * US, "slot_period": 250 * US})
    assert any("tLOW0" in str(e) for e in bus.errors), bus.errors


def test_master_write1_outside_ceiling_is_flagged():
    """tLOW1: a write-1/read-init slot held low past the 15 us ceiling is
    flagged (byte 0xFF -> every bit uses write1_low)."""
    async def sc(m):
        await m.reset()
        await m.write_byte(0xFF)

    (_, bus) = _run([], sc, master_kwargs={"write1_low": 20 * US})
    assert any("tLOW1" in str(e) for e in bus.errors), bus.errors


def test_master_fall_to_fall_below_recovery_floor_is_flagged():
    """tSLOT + tREC: consecutive slots spaced under the 61 us floor are
    flagged, independent of either slot's own low-time being in spec."""
    async def sc(m):
        await m.reset()
        await m.write_byte(0xFF)

    (_, bus) = _run([], sc, master_kwargs={"slot_period": 50 * US})
    assert any("tSLOT" in str(e) for e in bus.errors), bus.errors
