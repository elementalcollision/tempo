"""ISS-level acceptance sweep for fw/examples/onewire_master.s: the
OneWireBus peer model (tempo_tb/models/onewire.py) drives the firmware
through tools.tempo.iss.Machine -- unmodified; this file only reads its
public `Machine`/`ThreadState` state (`load_words`, `threads[i].run`,
`step_cycle`, `align_start`, `read_word`, `push`/`pop`, the pad/pin
accessors), the same surface test/cosim's own RTL-vs-ISS harness already
relies on -- rather than a cocotb RTL simulation. It carries this
firmware's breadth (device-count sweeps, timing corners, fault
injection) because RTL is only about 11-16k cycles/s (test/system/
test_fw_onewire.py's own 10 RTL tests are representative, one or two
points per case, to keep that file's real-time budget reasonable); every
point below is reproduced, or widened, from a case that file also
exercises.

Run: pytest test/tempo_tb/tests/test_onewire_iss.py
     pytest test/tempo_tb/tests/test_onewire_iss.py -k search -q
"""
from __future__ import annotations

import pathlib
import struct
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss
from tempo_tb.models.onewire import (
    Ds18b20Model,
    OneWireBus,
    RomOnlyModel,
    dallas_crc8,
)

FW_PATH = REPO_ROOT / "fw" / "examples" / "onewire_master.s"
OW_PIN = 4
CNT_RESYNC = 0x0CE0


class _AllZeroRom(RomOnlyModel):
    """A ROM-only device with family code 0x00 (unassigned by Maxim,
    unlike RomOnlyModel's normal 0x01) and an all-zero serial, so its
    full 8-byte ROM -- family, serial and CRC alike -- is bytes(8): a
    valid CRC-8/MAXIM residue (0, like any all-zero span) but never data
    a real device would present."""

    FAMILY_CODE = 0x00


class _AllZeroScratchpadDs18b20(Ds18b20Model):
    """A DS18B20-style device whose READ SCRATCHPAD reply is forced to
    bytes(9) regardless of temperature_c/th/tl/config -- CRC-8/MAXIM
    residue 0 (like any all-zero span), but never a real scratchpad: the
    datasheet hard-wires bytes 5-7 to 0xFF/0x0C/0x10."""

    @property
    def scratchpad(self) -> bytes:
        return bytes(9)


# ---------------------------------------------------------------------
# IssPinBus: a pinbus-shaped adapter over tools.tempo.iss.Machine, driven
# without cocotb/asyncio's own scheduler -- a coroutine is stepped by
# hand with coro.send(None) between simulated cycles, the same pattern
# test_usb_robustness_iss.py uses for the USB device.
# ---------------------------------------------------------------------

class _Tick:
    def __await__(self):
        yield "tick"


class IssPinBus:
    def __init__(self, m: "iss.Machine"):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}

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

    def tick(self) -> None:
        for pin in range(8):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1


class Rig:
    """Boots the firmware on a fresh iss.Machine with a OneWireBus of
    `devices` on pin OW_PIN, and steps both together."""

    def __init__(self, words: list[int], devices: list):
        self.m = iss.Machine()
        self.m.load_words(words)
        self.bus = IssPinBus(self.m)
        for pin in range(8):
            self.m._ext_drive[pin] = self.bus._ext(pin)
        self.m.align_start(0)
        self.m.threads[0].run = True
        self.ow = OneWireBus(self.bus, OW_PIN, devices)
        self._coro = self.ow.run()

    def _tick(self) -> None:
        try:
            self._coro.send(None)
        except StopIteration:
            pass
        self.bus.tick()

    def push(self, *words: int) -> None:
        for w in words:
            self.m.push(w)

    def pop_n(self, n: int, max_cycles: int = 6_000_000) -> list[int]:
        got: list[int] = []
        c = 0
        while len(got) < n and c < max_cycles:
            self._tick()
            c += 1
            v = self.m.pop()
            while v is not None and len(got) < n:
                got.append(v)
                v = self.m.pop()
        if len(got) < n:
            raise TimeoutError(f"only {len(got)}/{n} words after {c} cycles: {[hex(x) for x in got]}")
        return got

    def read_word(self, byte_addr: int) -> int:
        return self.m.read_word(byte_addr)


def _rom_words(dev) -> tuple[int, int]:
    return struct.unpack("<II", dev.rom)


def _rom_bytes(lo: int, hi: int) -> bytes:
    return struct.pack("<II", lo, hi)


@pytest.fixture(scope="module")
def fw_words():
    return tasm.assemble_file(str(FW_PATH))


def _per_push(values, keep):
    """Parametrize `values`: the ones in `keep` run on every push, the rest
    are on-demand sweep points (marked slow, conftest.py). Each keep set is
    chosen so the per-push run still fails against every fixed firmware
    defect reinstated as a mutant (the fix's own regression case)."""
    return [v if v in keep else
            pytest.param(*(v if isinstance(v, tuple) else (v,)), marks=pytest.mark.slow)
            for v in values]


# ---------------------------------------------------------------------
# harness smoke test
# ---------------------------------------------------------------------

def test_iss_harness_reset_presence_smoke(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)))
    r = Rig(fw_words, [dev])
    r.push(0x01)
    (status,) = r.pop_n(1)
    assert status == 0
    pres = r.read_word(0x0C44)
    tpdh, tpdl = pres & 0xFFFF, (pres >> 16) & 0xFFFF
    assert 15 * 50 <= tpdh <= 60 * 50, tpdh
    assert tpdl >= 60 * 50, tpdl
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# reset / presence status codes
# ---------------------------------------------------------------------

def test_iss_reset_no_presence(fw_words):
    r = Rig(fw_words, [])
    r.push(0x01)
    assert r.pop_n(1) == [1]


@pytest.mark.parametrize("duration_us,expect", [(10, 3), (59, 3), (70, 0), (239, 0)])
def test_iss_reset_presence_duration_boundary(fw_words, duration_us, expect):
    """tPDLOW spec window is 60-240 us; below it (10, 59) must read
    out-of-spec (status 3), inside it (70, 239) must read ok (status 0)."""
    dev = Ds18b20Model(bytes(range(1, 7)), presence_duration_cycles=duration_us * 50)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1) == [expect], duration_us


@pytest.mark.parametrize("delay_us,expect", [(5, 3), (14, 3), (20, 0), (58, 0), (90, 3)])
def test_iss_reset_presence_delay_boundary(fw_words, delay_us, expect):
    """tPDHIGH spec window is 15-60 us."""
    dev = Ds18b20Model(bytes(range(1, 7)), presence_delay_cycles=delay_us * 50)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1) == [expect], delay_us


def test_iss_reset_one_absent_device_among_several(fw_words):
    present = Ds18b20Model(bytes(range(1, 7)))
    absent = Ds18b20Model(bytes([9] * 6), present=False)
    r = Rig(fw_words, [present, absent])
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# READ ROM / CRC
# ---------------------------------------------------------------------

def test_iss_read_rom_ok(fw_words):
    dev = RomOnlyModel(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]))
    r = Rig(fw_words, [dev])
    r.push(0x04)
    status, lo, hi = r.pop_n(3)
    assert status == 0
    assert _rom_bytes(lo, hi) == dev.rom
    assert r.ow.errors == []


def test_iss_read_rom_crc_fault_detected(fw_words):
    dev = RomOnlyModel(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]), rom_crc_fault=True)
    r = Rig(fw_words, [dev])
    r.push(0x04)
    status, lo, hi = r.pop_n(3)
    assert status == 1


def test_iss_read_rom_all_zero_rejected(fw_words):
    """An all-zero ROM (family 0x00, unassigned by Maxim, plus an
    all-zero serial) has CRC-8/MAXIM residue 0 like any all-zero span,
    but ow_crc8_check must reject it anyway (never real data)."""
    assert dallas_crc8(bytes(7)) == 0            # the property this firmware guards against
    dev = _AllZeroRom(bytes(6))
    assert dev.rom == bytes(8)
    r = Rig(fw_words, [dev])
    r.push(0x04)
    status, lo, hi = r.pop_n(3)
    assert status == 1, status


# ---------------------------------------------------------------------
# SEARCH ROM / ALARM SEARCH: device-count sweep (the ISS's own speed
# budget for this file's breadth -- RTL only runs 3-4 devices, docs/
# spec/VERIFICATION.md L3).
# ---------------------------------------------------------------------

def _family_set(n: int, base_family: int = 0x28) -> list[Ds18b20Model]:
    return [Ds18b20Model(bytes([i + 1, 0x11, 0x22, 0x33, 0x44, 0x55]), temperature_c=10.0 + i)
            for i in range(n)]


# Per push: n=1 (every SEARCH-path defect is also caught by the per-push
# adjacent-ROM, truncation and CRC-drop tests); n=2..8 on demand.
@pytest.mark.parametrize("n", _per_push([1, 2, 3, 4, 5, 6, 7, 8], {1}))
def test_iss_search_enumerates_every_device(fw_words, n):
    devs = _family_set(n)
    r = Rig(fw_words, devs)
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=30_000_000)
    assert ndev == n
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    words = r.pop_n(2 * n, max_cycles=30_000_000)
    found = {_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(n)}
    assert found == {d.rom for d in devs}
    for rom in found:
        assert dallas_crc8(rom) == 0
    assert r.ow.errors == []


@pytest.mark.slow   # 18 s; SEARCH itself is family-agnostic and covered per push
def test_iss_search_mixed_families(fw_words):
    devs = [
        Ds18b20Model(bytes([1, 0, 0, 0, 0, 1]), temperature_c=21.0),
        RomOnlyModel(bytes([2, 0, 0, 0, 0, 2])),
        Ds18b20Model(bytes([3, 0, 0, 0, 0, 3]), temperature_c=-3.5),
        RomOnlyModel(bytes([4, 0, 0, 0, 0, 4])),
    ]
    r = Rig(fw_words, devs)
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=30_000_000)
    assert ndev == 4
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    words = r.pop_n(8, max_cycles=30_000_000)
    found = {_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(4)}
    assert found == {d.rom for d in devs}
    assert r.ow.errors == []


def test_iss_search_adjacent_roms_one_bit_apart(fw_words):
    """A pair whose ROMs differ in only the last serial byte -- exercises
    the AN187 last-discrepancy branch on a single, late bit."""
    a = RomOnlyModel(bytes([1, 1, 1, 1, 1, 0]))
    b = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]))
    r = Rig(fw_words, [a, b])
    r.push(0x02)
    (ndev,) = r.pop_n(1)
    assert ndev == 2
    (trunc,) = r.pop_n(1)
    assert trunc == 0, trunc
    words = r.pop_n(4)
    found = {_rom_bytes(words[0], words[1]), _rom_bytes(words[2], words[3])}
    assert found == {a.rom, b.rom}
    assert r.ow.errors == []


def test_iss_search_truncates_past_capacity(fw_words):
    """9 unique devices on the bus: ROMTAB/NDEV hold only the first 8
    (AN187 pass order, deterministic for a fixed device set), the 9th is
    never stored, and the firmware reports truncated=1 instead of either
    silently dropping it or corrupting adjacent state (the finding this
    pins: an unbounded 9th store used to land on NDEV/PRES themselves)."""
    devs = _family_set(9)
    r = Rig(fw_words, devs)
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=60_000_000)
    assert ndev == 8, ndev
    (trunc,) = r.pop_n(1, max_cycles=60_000_000)
    assert trunc == 1, trunc
    words = r.pop_n(2 * 8, max_cycles=60_000_000)
    found = {_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(8)}
    assert len(found) == 8                          # 8 distinct entries, none corrupted/duplicated
    assert found <= {d.rom for d in devs}            # every entry is a real device's ROM
    for rom in found:
        assert dallas_crc8(rom) == 0
    # NDEV in memory agrees with what was pushed, and PRES (the very next
    # word after NDEV, the first byte a 9th unbounded store used to hit)
    # still holds a plausible tPDH/tPDL pair, not stray ROM bytes.
    assert r.read_word(0x0C40) == 8
    pres = r.read_word(0x0C44)
    tpdh, tpdl = pres & 0xFFFF, (pres >> 16) & 0xFFFF
    assert 15 * 50 <= tpdh <= 60 * 50, tpdh
    assert tpdl >= 60 * 50, tpdl
    # the bus (and this thread's state) is still healthy afterward
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_alarm_search_finds_only_alarmed(fw_words):
    devs = _family_set(4)
    devs[2].alarm_active = True
    r = Rig(fw_words, devs)
    r.push(0x03)
    (n,) = r.pop_n(1)
    assert n == 1
    (trunc,) = r.pop_n(1)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2)
    assert _rom_bytes(lo, hi) == devs[2].rom
    assert r.ow.errors == []


@pytest.mark.slow   # 39 s; the shared 8-entry bound is caught per push by the SEARCH twin
def test_iss_alarm_search_truncates_past_capacity(fw_words):
    """9 alarmed devices: ALARMTAB/NALARM hold only the first 8, the 9th
    is never stored, and truncated=1 is reported (the finding this pins:
    a 10th alarmed device's unbounded store would have overflowed
    ALARMTAB into S_LD, the search algorithm's own live cursor state)."""
    devs = _family_set(9)
    for d in devs:
        d.alarm_active = True
    r = Rig(fw_words, devs)
    r.push(0x03)
    (n,) = r.pop_n(1, max_cycles=60_000_000)
    assert n == 8, n
    (trunc,) = r.pop_n(1, max_cycles=60_000_000)
    assert trunc == 1, trunc
    words = r.pop_n(2 * 8, max_cycles=60_000_000)
    found = {_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(8)}
    assert len(found) == 8
    assert found <= {d.rom for d in devs}
    assert r.read_word(0x0CE4) == 8                  # NALARM
    # S_LD (0x0D30), the search cursor a 10th store would have clobbered,
    # is not read back here (private to ow_search) -- a healthy RESET
    # afterward is the external proxy that no live state was corrupted.
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_alarm_search_none_alarmed(fw_words):
    devs = _family_set(3)
    r = Rig(fw_words, devs)
    r.push(0x03)
    assert r.pop_n(2) == [0, 0]   # nalarm, truncated
    assert r.ow.errors == []


def test_iss_search_drops_crc_faulted_rom(fw_words):
    """SEARCH ROM's own per-candidate CRC check (ow_search's srch_bit_end)
    mixed among good devices, with the corrupted candidate sorting AFTER
    the good one in AN187 traversal order: the good ROM is found and
    stored, the corrupted one is dropped (not stored), and -- since no
    further branch remains unexplored past it -- the pass ends there with
    the same result a clean bus would give. See
    test_iss_search_drops_crc_faulted_rom_bad_sorts_first for the harder
    case (bad candidate found FIRST), which the CRC-abort bug this test
    alone does not catch used to erase every device behind it."""
    good = RomOnlyModel(bytes([2, 2, 2, 2, 2, 2]))
    bad = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]), rom_crc_fault=True)
    r = Rig(fw_words, [good, bad])
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=30_000_000)
    assert ndev == 1, ndev
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2, max_cycles=30_000_000)
    assert _rom_bytes(lo, hi) == good.rom
    # the bus (and this thread's state) is still healthy afterward
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_alarm_search_drops_crc_faulted_rom(fw_words):
    """Same per-candidate CRC check, through ALARM SEARCH (0xEC, r2=1 in
    ow_search) rather than plain SEARCH ROM (0xF0, r2=0) -- the same
    ow_crc8_check call site, reached via the alarm branch."""
    good = RomOnlyModel(bytes([2, 2, 2, 2, 2, 2]), alarm_active=True)
    bad = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]), rom_crc_fault=True, alarm_active=True)
    r = Rig(fw_words, [good, bad])
    r.push(0x03)
    (n,) = r.pop_n(1, max_cycles=30_000_000)
    assert n == 1, n
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2, max_cycles=30_000_000)
    assert _rom_bytes(lo, hi) == good.rom
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_search_drops_crc_faulted_rom_bad_sorts_first(fw_words):
    """The review finding this pins: with the corrupted candidate sorting
    BEFORE the good device in AN187 traversal order (family 0x02, LSB 0,
    is explored on the first pass's forced-0 branch before family 0x01,
    LSB 1), the OLD srch_bit_end (`call ow_crc8_check; bnz r1, srch_done`)
    aborted the entire enumeration on the first CRC-bad candidate it hit
    -- silently erasing the still-undiscovered good device with zero
    diagnostic signal (ndev=0, identical to an empty bus). AN187 itself
    has no CRC step; a corrupted candidate must be dropped and the pass
    resumed from the same last-discrepancy cursor AN187 would use for a
    real device, so every other device on the bus is still found."""
    bad = RomOnlyModel(bytes([2, 2, 2, 2, 2, 2]), rom_crc_fault=True)
    good = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]))
    r = Rig(fw_words, [bad, good])
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=30_000_000)
    assert ndev == 1, ndev
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2, max_cycles=30_000_000)
    assert _rom_bytes(lo, hi) == good.rom, "the good device was dropped along with the bad one"
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_alarm_search_drops_crc_faulted_rom_bad_sorts_first(fw_words):
    """Same ordering-flip as test_iss_search_drops_crc_faulted_rom_bad_sorts_first,
    through ALARM SEARCH."""
    bad = RomOnlyModel(bytes([2, 2, 2, 2, 2, 2]), rom_crc_fault=True, alarm_active=True)
    good = RomOnlyModel(bytes([1, 1, 1, 1, 1, 1]), alarm_active=True)
    r = Rig(fw_words, [bad, good])
    r.push(0x03)
    (n,) = r.pop_n(1, max_cycles=30_000_000)
    assert n == 1, n
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2, max_cycles=30_000_000)
    assert _rom_bytes(lo, hi) == good.rom, "the good device was dropped along with the bad one"
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# READSP_ONE: ow_push_status_sp used to clobber r7 in its nested call to
# ow_crc8_check and never restore it, so its own `ret` re-entered itself
# forever -- every later host command was ignored.
# ---------------------------------------------------------------------

def test_iss_readsp_one_recovers_after_crc_bad_scratchpad(fw_words):
    """A CRC-bad READSP_ONE must still return exactly 4 words and leave
    the firmware able to accept the NEXT command: before the fix,
    ow_push_status_sp's `call ow_crc8_check` clobbered r7 (never saved),
    so its `ret` jumped back into itself and it pushed {1, sp0..3,
    sp4..7, sp8} forever -- a following RESET got a stale word instead
    of status 0, and no further command was ever serviced."""
    bad = Ds18b20Model(bytes([9, 9, 9, 9, 9, 9]), scratchpad_crc_fault=True, convert_cycles=200)
    r = Rig(fw_words, [bad])
    lo, hi = _rom_words(bad)
    r.push(0x07, lo, hi)
    words = r.pop_n(4, max_cycles=2_000_000)
    assert words[0] == 1, words
    r.push(0x01)
    assert r.pop_n(1, max_cycles=2_000_000) == [0]


# ---------------------------------------------------------------------
# tRSTH: the first ROM-command slot must not start earlier than 480 us
# after the reset's own release, regardless of when presence resolves.
# ---------------------------------------------------------------------

@pytest.mark.parametrize("delay_us,dur_us", _per_push([(15, 60), (60, 240)], {(15, 60)}))
def test_iss_reset_trsth_release_to_first_slot_floor(fw_words, delay_us, dur_us):
    """Before the fix, the first ROM-command slot started only TM_RSTH
    (15 us) after presence resolved -- 90-315 us after the reset's own
    release, well under the DS18B20 AC table's 480 us tRSTH floor. Now
    it is max(release + 480 us, presence-end + 15 us). Measured directly
    on the wire (not just the firmware's own accept/reject status)."""
    dev = Ds18b20Model(bytes(range(1, 7)), presence_delay_cycles=delay_us * 50,
                        presence_duration_cycles=dur_us * 50)
    r = Rig(fw_words, [dev])
    levels: list[int] = []

    def tick() -> None:
        try:
            r._coro.send(None)
        except StopIteration:
            pass
        r.bus.tick()
        levels.append(r.bus.resolved(OW_PIN))

    r.m.push(0x02)                 # SEARCH: sends its F0h command byte right after RESET+presence
    got: list[int] = []
    c = 0
    while len(got) < 1 and c < 4_000_000:
        tick()
        c += 1
        v = r.m.pop()
        while v is not None:
            got.append(v)
            v = r.m.pop()
    edges = []
    prev = 1
    for i, lv in enumerate(levels):
        if lv != prev:
            edges.append(i)
            prev = lv
    # edges: reset-fall, release, presence-fall, presence-rise, first-rom-bit-fall, ...
    release, first_bit_fall = edges[1], edges[4]
    gap = first_bit_fall - release
    assert gap >= 24000, f"tRSTH violated: {gap} cycles ({gap / 50:.1f} us) < 480 us"


# ---------------------------------------------------------------------
# CONVERT T timeout must be wrap-safe across TIME == 0x80000000: the old
# `blt r4, r5, cv_poll` compared raw (unsigned-growing) rdtime values
# with a deadline that can itself cross the sign bit, making the branch
# a SIGNED less-than of a positive TIME against a now-negative deadline
# -- an immediate, spurious timeout on the very next poll.
# ---------------------------------------------------------------------

def test_iss_convert_all_wrap_safe_timeout(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=1.0, convert_cycles=4000)
    m = iss.Machine()
    m.load_words(fw_words)
    bus = IssPinBus(m)
    for pin in range(8):
        m._ext_drive[pin] = bus._ext(pin)
    m.align_start(0x80000000 - 110000)   # deadline (start + TM_CONV) lands just past the sign bit
    m.threads[0].run = True
    ow = OneWireBus(bus, OW_PIN, [dev])
    coro = ow.run()

    def tick() -> None:
        try:
            coro.send(None)
        except StopIteration:
            pass
        bus.tick()

    def pop_n(n: int, max_cycles: int = 800_000) -> list[int]:
        got: list[int] = []
        c = 0
        while len(got) < n and c < max_cycles:
            tick()
            c += 1
            v = m.pop()
            while v is not None and len(got) < n:
                got.append(v)
                v = m.pop()
        if len(got) < n:
            raise TimeoutError(f"only {len(got)}/{n}")
        return got

    m.push(0x05)
    status = pop_n(1)
    assert status == [0], status


# ---------------------------------------------------------------------
# tPDLOW: a floor (TM_PDLMIN) but deliberately no ceiling -- a multidrop
# bus can legitimately overlap several devices' presence pulses past a
# single device's own 240 us window (see the TM_PDLMIN comment in
# fw/examples/onewire_master.s), so a hard ceiling would produce false
# negatives with multiple devices present. This pins that accepted-anyway
# behaviour as intentional rather than only asserting it in prose.
# ---------------------------------------------------------------------

def test_iss_reset_presence_duration_above_240us_still_accepted(fw_words):
    # 260 us: past the 240 us datasheet ceiling this pins as unenforced, but
    # inside TM_PDEND's own generous 300.1 us presence-end timeout window
    # (a different, larger margin -- see that constant's own comment).
    dev = Ds18b20Model(bytes(range(1, 7)), presence_duration_cycles=260 * 50)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1) == [0]


# ---------------------------------------------------------------------
# CONVERT T / READ SCRATCHPAD, per device, and the TEMP_ALL sweep
# ---------------------------------------------------------------------

@pytest.mark.parametrize("temp_c", _per_push([25.0625, -10.5, 0.0, -0.0625, 85.0, -55.0], {-55.0}))
def test_iss_convert_and_readsp_temperature_roundtrip(fw_words, temp_c):
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=temp_c, convert_cycles=300)
    r = Rig(fw_words, [dev])
    lo, hi = _rom_words(dev)
    r.push(0x06, lo, hi)
    assert r.pop_n(1) == [0]
    r.push(0x07, lo, hi)
    words = r.pop_n(4)
    assert words[0] == 0
    raw = words[1] & 0xFFFF
    signed = raw - 0x10000 if raw & 0x8000 else raw
    assert signed / 16.0 == temp_c
    assert r.ow.errors == []


def test_iss_readsp_scratchpad_crc_fault_detected(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), scratchpad_crc_fault=True, convert_cycles=200)
    r = Rig(fw_words, [dev])
    lo, hi = _rom_words(dev)
    r.push(0x07, lo, hi)
    words = r.pop_n(4)
    assert words[0] == 1


def test_iss_readsp_all_zero_rejected(fw_words):
    """An all-zero scratchpad has CRC-8/MAXIM residue 0 like any
    all-zero span, but ow_crc8_check must reject it anyway (real
    DS18B20 scratchpad bytes 5-7 are hard-wired to 0xFF/0x0C/0x10, so an
    all-zero reply is never real data)."""
    assert dallas_crc8(bytes(9)) == 0            # the property this firmware guards against
    dev = _AllZeroScratchpadDs18b20(bytes(range(1, 7)), convert_cycles=200)
    r = Rig(fw_words, [dev])
    lo, hi = _rom_words(dev)
    r.push(0x07, lo, hi)
    words = r.pop_n(4)
    assert words[0] == 1, words


def test_iss_convert_all_busy_poll_timeout(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), convert_cycles=60_000)   # > default TM_CONV = 50000
    r = Rig(fw_words, [dev])
    r.push(0x05)
    assert r.pop_n(1, max_cycles=8_000_000) == [1]


def test_iss_convert_all_completes_in_time(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), convert_cycles=200)
    r = Rig(fw_words, [dev])
    r.push(0x05)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


def test_iss_temp_all_family_28_only(fw_words):
    devs = [
        Ds18b20Model(bytes([1, 0, 0, 0, 0, 1]), temperature_c=18.0, convert_cycles=200),
        RomOnlyModel(bytes([2, 0, 0, 0, 0, 2])),
        Ds18b20Model(bytes([3, 0, 0, 0, 0, 3]), temperature_c=-2.25, convert_cycles=200),
    ]
    r = Rig(fw_words, devs)
    r.push(0x02)                                # SEARCH first, to populate ROMTAB
    (n,) = r.pop_n(1, max_cycles=10_000_000)
    r.pop_n(1, max_cycles=10_000_000)           # truncated flag: unused here
    r.pop_n(2 * n, max_cycles=10_000_000)
    r.push(0x08)                                # TEMP_ALL
    (nres,) = r.pop_n(1, max_cycles=10_000_000)
    assert nres == n
    by_family = {d.rom: d for d in devs}
    for i in range(n):
        rom_lo = r.read_word(0x0C00 + 8 * i)
        rom_hi = r.read_word(0x0C00 + 8 * i + 4)
        rom = _rom_bytes(rom_lo, rom_hi)
        status = r.read_word(0x0C60 + 16 * i)
        dev = by_family[rom]
        if isinstance(dev, RomOnlyModel):
            assert status == 0xFF
        else:
            assert status == 0
            sp0 = r.read_word(0x0C60 + 16 * i + 4)
            raw = sp0 & 0xFFFF
            signed = raw - 0x10000 if raw & 0x8000 else raw
            assert signed / 16.0 == dev.temperature_c
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# composable primitives (RESET / SKIP_ROM / MATCH_ROM / WRITE_BYTE /
# READ_BYTE), the way PROGRAMMING.md documents them being used to build
# any other transaction on top of the primitives above.
# ---------------------------------------------------------------------

def test_iss_composed_skip_rom_convert_and_poll(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=7.0, convert_cycles=300)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1) == [0]
    r.push(0x0B)                     # SKIP_ROM
    r.pop_n(1)
    r.push(0x09, 0x44)               # WRITE_BYTE(CONVERT T)
    r.pop_n(1)
    done = False
    for _ in range(80):
        r.push(0x0A)                 # READ_BYTE
        (b,) = r.pop_n(1)
        if b & 1:
            done = True
            break
    assert done
    assert r.ow.errors == []


def test_iss_composed_match_rom_then_write_read_byte(fw_words):
    a = Ds18b20Model(bytes([1, 1, 1, 1, 1, 1]), temperature_c=1.0)
    b = Ds18b20Model(bytes([2, 2, 2, 2, 2, 2]), temperature_c=2.0)
    r = Rig(fw_words, [a, b])
    r.push(0x01)
    r.pop_n(1)
    lo, hi = _rom_words(b)
    r.push(0x0C, lo, hi)             # MATCH_ROM(b)
    r.pop_n(1)
    r.push(0x09, 0xBE)               # WRITE_BYTE(READ SCRATCHPAD)
    r.pop_n(1)
    sp = bytearray(9)
    for i in range(9):
        r.push(0x0A)
        (byte,) = r.pop_n(1)
        sp[i] = byte
    assert dallas_crc8(bytes(sp)) == 0
    raw = sp[0] | (sp[1] << 8)
    signed = raw - 0x10000 if raw & 0x8000 else raw
    assert signed / 16.0 == 2.0
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# CNT_RESYNC: quiet on ordinary back-to-back commands (no host delay
# injected -- the diagnostic exists for a slow/blocked host, not normal
# operation).
# ---------------------------------------------------------------------

def test_iss_cnt_resync_quiet_on_back_to_back_commands(fw_words):
    dev = Ds18b20Model(bytes(range(1, 7)), convert_cycles=200)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    r.pop_n(1)
    r.push(0x0B)
    r.pop_n(1)
    r.push(0x09, 0x44)
    r.pop_n(1)
    r.push(0x02)
    (n,) = r.pop_n(1, max_cycles=8_000_000)
    r.pop_n(1, max_cycles=8_000_000)             # truncated flag: unused here
    r.pop_n(2 * n, max_cycles=8_000_000)
    assert r.read_word(CNT_RESYNC) == 0
    assert r.ow.errors == []


# Per push: 120 and 210 us, two of the delays at which ow_wbyte/ow_rbyte's
# old full-slot-late cursor resync corrupted a byte; the rest on demand.
@pytest.mark.parametrize("delay_us", _per_push(list(range(0, 301, 10)), {120, 210}))
def test_iss_composed_primitives_correct_across_host_delay_sweep(fw_words, delay_us):
    """ow_wbyte/ow_rbyte used to resync the time cursor only when it had
    fallen at least a full TM_SLOT (75 us) stale, not whenever it was any
    amount behind TIME as PROGRAMMING.md section 1 requires. A host delay
    of a few tens of us between SKIP_ROM / WRITE_BYTE(0xBE, READ
    SCRATCHPAD) / READ_BYTE fired the next slot's fall late while keeping
    the originally-scheduled release, silently corrupting the resulting
    byte -- with the old threshold this reproduced at roughly half the
    points in a 0-300 us sweep (delivered: 50,60,70,80,120,130,150,
    180-210 us), never at just one boundary. Checks CONTENT (the actual
    scratchpad bytes, byte for byte), not just that a reply of the right
    length arrived."""
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=12.5, convert_cycles=200)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1, max_cycles=400_000) == [0]
    for _ in range(delay_us * 50):
        r._tick()
    r.push(0x0B)                          # SKIP_ROM
    r.pop_n(1, max_cycles=400_000)
    for _ in range(delay_us * 50):
        r._tick()
    r.push(0x09, 0xBE)                    # WRITE_BYTE(READ SCRATCHPAD)
    r.pop_n(1, max_cycles=400_000)
    sp = bytearray(9)
    for i in range(9):
        for _ in range(delay_us * 50):
            r._tick()
        r.push(0x0A)                      # READ_BYTE
        (byte,) = r.pop_n(1, max_cycles=400_000)
        sp[i] = byte
    assert bytes(sp) == dev.scratchpad, (delay_us, bytes(sp).hex())
    assert dallas_crc8(bytes(sp)) == 0


def test_iss_cnt_resync_increments_and_data_still_correct_on_long_idle(fw_words):
    """The review's coverage-gap finding: the one delivered CNT_RESYNC
    test only ever asserted the counter stayed at 0 (back-to-back
    commands), so the resync path itself -- which exists specifically
    for 'the composable primitives ... issued with an arbitrary host
    delay between them' per the firmware's own header comment -- was
    never actually exercised. A long idle gap forces it: CNT_RESYNC must
    increment, and the resulting transaction must still be correct."""
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=-7.75, convert_cycles=200)
    r = Rig(fw_words, [dev])
    r.push(0x01)
    assert r.pop_n(1, max_cycles=400_000) == [0]
    lo, hi = _rom_words(dev)
    for _ in range(200 * 50):             # 200 us idle: forces a resync in ow_wbyte's preamble
        r._tick()
    r.push(0x0C, lo, hi)                  # MATCH_ROM
    r.pop_n(1, max_cycles=400_000)
    for _ in range(200 * 50):
        r._tick()
    r.push(0x09, 0xBE)                    # WRITE_BYTE(READ SCRATCHPAD)
    r.pop_n(1, max_cycles=400_000)
    sp = bytearray(9)
    for i in range(9):
        for _ in range(200 * 50):
            r._tick()
        r.push(0x0A)
        (byte,) = r.pop_n(1, max_cycles=400_000)
        sp[i] = byte
    assert r.read_word(CNT_RESYNC) > 0, "the resync path was never triggered"
    assert bytes(sp) == dev.scratchpad
    assert dallas_crc8(bytes(sp)) == 0


# ---------------------------------------------------------------------
# ow_reset release-watcher race: `watch W_OW_RISE` used to be armed
# before the reset's own fall reached PINS. If the slot immediately
# before the RESET was a READ_BYTE whose last bit is 0 (the device
# holds the line low for `hold` us past that slot's fall, past the
# reset's own fall too for a short enough host delay), the device's own
# release of that '0' was read as the reset's release, and the reset's
# own fall was read as the presence fall -- RESET returned status 2
# (stuck_low) and the following ROM command read back the wrong ROM.
# Fixed with `waitt r3, 8` between arming the reset's low pulse and
# watching for its release, so the watch is armed only once the fall
# is confirmed in PINS (uio: +3 cycles, ISA.md 4.6). Sweeps every host
# delay 0-60 us (the range a real host reading 9 scratchpad bytes then
# issuing RESET could plausibly land in) against every device hold
# 15/30/45 us (DEFAULT_SEND0_HOLD and the wider datasheet-plausible
# range either side of it).
# ---------------------------------------------------------------------

# Per push: delay 0 / hold 15 us, which fails against both ow_reset
# defects (cursor resync, early release watcher); the rest on demand.
@pytest.mark.parametrize("delay_us,hold_us", _per_push(
    [(d, h) for h in (15, 30, 45) for d in range(0, 61, 5)], {(0, 15)}))
def test_iss_reset_after_read_byte_last_bit_zero(fw_words, hold_us, delay_us):
    dev = Ds18b20Model(bytes(range(1, 7)), temperature_c=3.5)
    assert dev.scratchpad[8] & 0x80 == 0   # the last bit READ_BYTE sends for this byte is 0
    r = Rig(fw_words, [dev])
    r.ow.send0_hold = hold_us * 50
    r.push(0x01)
    assert r.pop_n(1) == [0]
    lo, hi = _rom_words(dev)
    r.push(0x0C, lo, hi)                   # MATCH_ROM
    r.pop_n(1)
    r.push(0x09, 0xBE)                     # WRITE_BYTE(READ SCRATCHPAD)
    r.pop_n(1)
    sp = bytearray()
    for _ in range(9):
        r.push(0x0A)                       # READ_BYTE
        sp.append(r.pop_n(1)[0])
    assert bytes(sp) == dev.scratchpad, sp.hex()
    for _ in range(delay_us * 50):
        r._tick()
    r.push(0x01)                           # RESET, d us after the last READ_BYTE's fall
    assert r.pop_n(1) == [0]
    r.push(0x04)                           # READ_ROM: proof the reset actually re-selected the bus
    status, lo2, hi2 = r.pop_n(3)
    assert status == 0 and _rom_bytes(lo2, hi2) == dev.rom
    assert r.ow.errors == []


# ---------------------------------------------------------------------
# master-timing checks: `bus.errors` (tRSTL/tRSTH/tLOW0/tLOW1/recovery
# -- see tempo_tb/models/onewire.py) is asserted empty on every positive
# test in this file, including SEARCH/ALARM SEARCH with 2+ devices,
# TEMP_ALL's per-device loop and CONVERT_ONE immediately followed by
# READSP_ONE, all of which issue `ow_reset` a second time with no host
# round trip in between. Those shapes hold the datasheet floors because
# of two `ow_reset` rules (docs/spec/PROGRAMMING.md section 10): it keeps
# its time cursor whenever a previous slot or tRSTH tail is still ahead
# of `TIME`, resyncing only when the cursor is stale or `TIME` has
# wrapped during a long host idle, so a back-to-back reset never moves
# the cursor backwards past writes already queued (PROGRAMMING.md
# section 1); and it arms its release watcher only after `waitt`ing for
# its own fall to reach PINS, so a device still releasing the previous
# read slot's `0` bit is not taken for the reset's release (the race
# `test_iss_reset_after_read_byte_last_bit_zero` above pins). Breaking
# the first rule starts a reset inside the previous slot's recovery or
# cuts the reset-low pulse or tRSTH gap short (tSLOT+tREC 61 us, tRSTL/
# tRSTH 480 us), and the SEARCH/ALARM SEARCH, CONVERT/READSP, TEMP_ALL
# and RESET-after-READ_BYTE tests above fail; breaking the second
# misreads presence and selects the wrong ROM, which
# `test_iss_reset_after_read_byte_last_bit_zero` catches.
