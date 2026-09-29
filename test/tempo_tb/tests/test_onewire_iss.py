"""ISS-level acceptance sweep for fw/examples/onewire_master.s: the
OneWireBus peer model (tempo_tb/models/onewire.py) drives the firmware
through tools.tempo.iss.Machine -- unmodified; this file only uses its
public `Machine`/`ThreadState` state (`load_words`, `threads[i].run`,
`threads[i].pc`, `step_cycle`, `align_start`, `read_word`/`write_word`,
`push`/`pop`, the pad/pin accessors; test_ps2_iss.py uses the same
`write_word`), the surface test/cosim's own RTL-vs-ISS harness already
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
# onewire_master.s data area (byte addresses, the firmware header's memory
# map): the SEARCH twin (ROMTAB / NDEV / TRUNC_DEV), the ALARM SEARCH twin
# (ALARMTAB / NALARM / TRUNC_ALARM), TEMP_ALL's RESULTS and the search's
# candidate buffer.
ROMTAB = 0x0C00
NDEV = 0x0C40
ROM_CUR = 0x0C48    # 8-byte scratch: the candidate ROM the search read last
RESULTS = 0x0C60
NALARM = 0x0CE4
ALARMTAB = 0x0CE8
TRUNC_DEV = 0x0D74
TRUNC_ALARM = 0x0D78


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


def _table_roms(r: "Rig", base: int, n: int) -> list[bytes]:
    """The first n 8-byte ROM entries of the table at byte address `base`,
    read back from the machine's memory."""
    return [_rom_bytes(r.read_word(base + 8 * i), r.read_word(base + 8 * i + 4))
            for i in range(n)]


def _preload_table(r: "Rig", base: int, cnt_addr: int, flag_addr: int,
                   roms: list[bytes], truncated: int) -> None:
    """Write a table's state straight into memory (r.m.write_word), as an
    earlier search that found `len(roms)` devices would have left it: the
    entries, the count word and the truncated flag."""
    for i, rom in enumerate(roms):
        lo, hi = struct.unpack("<II", rom)
        r.m.write_word(base + 8 * i, lo)
        r.m.write_word(base + 8 * i + 4, hi)
    r.m.write_word(cnt_addr, len(roms))
    r.m.write_word(flag_addr, truncated)


def _an187_order(roms: list[bytes]) -> list[bytes]:
    """`roms` in the order an AN187 search discovers (and so stores) them:
    ascending by bit sequence, bit 0 (LSB of byte 0, the first bit on the
    wire) first, 0 before 1 at every discrepancy -- a new branch point
    takes its 0-branch on this pass and its 1-branch on a later one."""
    return sorted(roms, key=lambda rom: [(rom[i >> 3] >> (i & 7)) & 1 for i in range(64)])


def _wait_parked(r, quiet: int = 64, limit: int = 20_000) -> None:
    """Tick until thread 0 has sat on one PC for `quiet` cycles: the
    start-up code (which zeroes NDEV and friends) has finished and the
    firmware is blocked on main_loop's POP, so a host-side preload of the
    data area is no longer overwritten."""
    last, still = None, 0
    for _ in range(limit):
        r._tick()
        pc = r.m.threads[0].pc
        still = still + 1 if pc == last else 0
        last = pc
        if still >= quiet:
            return
    raise AssertionError("firmware never parked on main_loop's POP")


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
# adjacent-ROM, truncation and CRC-drop tests); n=2..8 on demand. The one
# thing only a full table shows -- 8 devices fill ROMTAB exactly and must NOT
# report truncated -- is checked per push, without 8 real passes, by
# test_iss_search_table_exactly_full_is_not_truncated; n=8 is the end-to-end check.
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
    # What is in memory, not just what was pushed: the count, the "more than 8
    # matched" flag and the table itself agree with the reply (n=8 fills ROMTAB
    # exactly: NDEV == 8 with TRUNC_DEV == 0 is the "full but nothing dropped"
    # state), and SEARCH wrote nothing into the ALARM SEARCH count/flag (both
    # are 0 from boot; that SEARCH leaves nonzero ones alone is
    # test_iss_search_discards_stale_results_and_spares_the_other_table).
    assert r.read_word(NDEV) == n
    assert r.read_word(TRUNC_DEV) == 0
    assert [r.read_word(ROMTAB + 4 * i) for i in range(2 * n)] == words
    assert r.read_word(NALARM) == 0
    assert r.read_word(TRUNC_ALARM) == 0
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
    pushed = [_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(8)]
    order = _an187_order([d.rom for d in devs])
    # exactly the first 8 in AN187 order, in that order: the 9th (order[8])
    # is neither stored nor written over one of the first 8
    assert pushed == order[:8], [p.hex() for p in pushed]
    assert _table_roms(r, ROMTAB, 8) == pushed
    for rom in pushed:
        assert dallas_crc8(rom) == 0
    # ALARM SEARCH's twins (never run on this boot) are untouched
    assert (r.read_word(NALARM), r.read_word(TRUNC_ALARM)) == (0, 0)
    assert _table_roms(r, ALARMTAB, 8) == [bytes(8)] * 8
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


def _run_until_line_low(r: "Rig", max_cycles: int = 100_000) -> None:
    """Step the rig until the master first pulls the 1-Wire line low: its
    first reset pulse, so the search has begun, and its first candidate ROM
    (one full 64-bit pass, ~790k cycles, away) is nowhere near stored yet."""
    for _ in range(max_cycles):
        r._tick()
        if r.bus.resolved(OW_PIN) == 0:
            return
    raise TimeoutError("the master never pulled the line low")


# The 7 entries a table would already hold before its 8th device is found:
# recognisable words that are not valid ROMs (SEARCH never reads a stored entry).
_PRIOR_ROMS = [(0x5EED0000 | i, 0xA5A50000 | i) for i in range(7)]


@pytest.mark.parametrize("kind", [
    "search",
    pytest.param("alarm", marks=pytest.mark.slow),   # same shared ow_search path; the real 8-device
                                                       # ALARM SEARCH twin below is the end-to-end check
])
def test_iss_search_table_exactly_full_is_not_truncated(fw_words, kind):
    """The 8th device fills the table exactly: it must be stored and the
    "more than 8 matched" flag must stay 0 -- truncated=1 means a 9th
    matching device existed and was dropped, and here there is none. The
    bus also holds a device whose ROM CRC is bad, which the search reaches
    only AFTER the table is full: like any CRC-bad candidate it is dropped
    (not stored, not counted), so it is no 9th device either. (The 9-device
    tests cannot see any of this: a firmware that flags truncated as soon
    as the table reaches 8, or as soon as any further candidate turns up
    once it is full, CRC-checked or not, still reports 8 + truncated=1 for
    9 good devices.)

    Reaching count 8 with real devices costs 8 passes (~40 s of ISS time),
    so this makes the count 7 by hand instead. SEARCH zeroes its count and
    flag before its first reset (and `start` zeroes them at boot), so 7
    cannot be preloaded before the command -- but ow_search re-reads the
    count from memory at every store, so once the search is under way
    (first reset pulse on the wire, the zeroing asserted done) writing 7
    there, with 7 recognisable entries already in the table, is exactly the
    state after seven devices were found. The good device is then the 8th
    (the two ROMs first differ at bit 9, serial byte 0 bit 1: 0 in the
    good one, 1 in the CRC-bad one, and AN187 takes a fresh branch point's
    0 side first) and the CRC-bad one arrives on the next pass with the
    table full: two ~790k-cycle passes (~10 s)."""
    if kind == "search":
        cmd, tab, cnt, flag = 0x02, ROMTAB, NDEV, TRUNC_DEV
        other_cnt, other_flag = NALARM, TRUNC_ALARM
    else:
        cmd, tab, cnt, flag = 0x03, ALARMTAB, NALARM, TRUNC_ALARM
        other_cnt, other_flag = NDEV, TRUNC_DEV
    dev = _family_set(1)[0]                                   # serial[0] = 0x01
    bad = Ds18b20Model(bytes([0x03, 0x11, 0x22, 0x33, 0x44, 0x55]), rom_crc_fault=True)
    for d in (dev, bad):
        d.alarm_active = True
    r = Rig(fw_words, [dev, bad])
    _wait_parked(r)                     # booted: `start` has run, main_loop is waiting for a command
    for i, (lo, hi) in enumerate(_PRIOR_ROMS):
        r.m.write_word(tab + 8 * i, lo)
        r.m.write_word(tab + 8 * i + 4, hi)
    r.m.write_word(cnt, 5)              # stale results of an earlier search: SEARCH must discard both
    r.m.write_word(flag, 1)
    r.m.write_word(other_cnt, 3)        # the other search's results: must survive this one untouched
    r.m.write_word(other_flag, 1)
    r.push(cmd)
    _run_until_line_low(r)
    assert (r.read_word(cnt), r.read_word(flag)) == (0, 0)   # zeroed; we are past that point
    r.m.write_word(cnt, 7)
    n, trunc = r.pop_n(2, max_cycles=30_000_000)
    assert (n, trunc) == (8, 0), (n, trunc)
    expect = [w for lo_hi in _PRIOR_ROMS for w in lo_hi] + list(_rom_words(dev))
    assert r.pop_n(16, max_cycles=30_000_000) == expect
    # the last candidate the search read is the CRC-bad one: it really was
    # reached, after the 8th store, so the case above is not vacuous
    assert _rom_bytes(r.read_word(ROM_CUR), r.read_word(ROM_CUR + 4)) == bad.rom
    # memory agrees: count 8, flag clear, the 8th entry is the device's ROM, the
    # 7 before it undisturbed, and the other search's count/flag untouched.
    assert r.read_word(cnt) == 8
    assert r.read_word(flag) == 0
    assert [r.read_word(tab + 4 * i) for i in range(16)] == expect
    assert (r.read_word(other_cnt), r.read_word(other_flag)) == (3, 1)
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


@pytest.mark.parametrize("kind", ["search", "alarm"])
def test_iss_search_discards_stale_results_and_spares_the_other_table(fw_words, kind):
    """A search starts from its OWN count and "more than 8 matched" flag
    at 0 -- an earlier search's NDEV/TRUNC_DEV (SEARCH) or NALARM/
    TRUNC_ALARM (ALARM SEARCH) must not survive it, in the reply or in
    memory -- and never touches the other search's count and flag. The
    reply alone cannot show the flag half: ow_push_result_table reads the
    flag through the same V_TRUNCADDR pointer ow_search set, so a search
    wired to the wrong table's flag still pushes the right value. The
    other search tests (apart from the exactly-full one above, whose ALARM
    case is on demand) start from a freshly booted rig, where `start` has
    already zeroed all four words, so this preloads stale values after
    boot, before the command. The bus is empty: ow_search clears its count
    and flag before its first reset, then stops at the missing presence
    pulse (well under 1 s)."""
    if kind == "search":
        cmd, cnt, flag, other_cnt, other_flag = 0x02, NDEV, TRUNC_DEV, NALARM, TRUNC_ALARM
    else:
        cmd, cnt, flag, other_cnt, other_flag = 0x03, NALARM, TRUNC_ALARM, NDEV, TRUNC_DEV
    r = Rig(fw_words, [])
    _wait_parked(r)                     # booted: `start` has run, main_loop is waiting for a command
    for addr, stale in ((cnt, 5), (flag, 1), (other_cnt, 3), (other_flag, 1)):
        r.m.write_word(addr, stale)
    r.push(cmd)
    assert r.pop_n(2) == [0, 0]         # count, truncated: nothing on an empty bus
    assert (r.read_word(cnt), r.read_word(flag)) == (0, 0)
    assert (r.read_word(other_cnt), r.read_word(other_flag)) == (3, 1)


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
    pushed = [_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(8)]
    assert len(set(pushed)) == 8                     # 8 distinct entries, none corrupted/duplicated
    assert set(pushed) <= {d.rom for d in devs}      # every entry is a real alarmed device's ROM
    # exactly the first 8 in AN187 order, in that order: the 9th (order[8])
    # is neither stored nor written over one of the first 8
    assert pushed == _an187_order([d.rom for d in devs])[:8], [p.hex() for p in pushed]
    for rom in pushed:
        assert dallas_crc8(rom) == 0
    # ALARM SEARCH's own bookkeeping, read from memory (the pushed words are
    # built from the same V_CNTADDR/V_TABBASE/V_TRUNCADDR pointers, so they
    # cannot tell a wrong pointer from a right one): NALARM, TRUNC_ALARM and
    # ALARMTAB hold what was pushed, and the SEARCH-side twins (NDEV,
    # TRUNC_DEV, ROMTAB -- never touched on this boot) are still all zero.
    assert r.read_word(NALARM) == 8
    assert r.read_word(TRUNC_ALARM) == 1
    assert _table_roms(r, ALARMTAB, 8) == pushed
    assert r.read_word(NDEV) == 0
    assert r.read_word(TRUNC_DEV) == 0
    assert _table_roms(r, ROMTAB, 8) == [bytes(8)] * 8
    # S_LD (0x0D30), the search cursor a 10th store would have clobbered,
    # is not read back here (private to ow_search) -- a healthy RESET
    # afterward is the external proxy that no live state was corrupted.
    r.push(0x01)
    assert r.pop_n(1) == [0]
    assert r.ow.errors == []


# ow_search serves both commands and picks its table in one place
# (srch_settab: {ROMTAB, NDEV, TRUNC_DEV} for SEARCH, {ALARMTAB, NALARM,
# TRUNC_ALARM} for ALARM SEARCH), but the C2H result it pushes is built from
# those very same pointers -- so pointing ALARM SEARCH at SEARCH's words (or
# the reverse) still pushes a correct-looking result, and the only place the
# error shows is memory. The two searches' state must not overlap; this reads
# it back after each command.
_SEARCH_TABLES = {                      # command word, table, count word, flag word
    "search": (0x02, ROMTAB, NDEV, TRUNC_DEV),
    "alarm": (0x03, ALARMTAB, NALARM, TRUNC_ALARM),
}


@pytest.mark.parametrize("which", ["alarm", "search"])
def test_iss_search_and_alarm_search_tables_are_independent(fw_words, which):
    """Run one search command with BOTH tables preloaded with a previous,
    overflowed search's state (8 entries, count 8, truncated flag 1, with
    ROMs that are on neither the bus nor each other's table), on the
    cheapest bus that makes the command find exactly one device (one
    pass, ~5 s). Afterwards, in memory: the command's own table holds
    exactly the one device it found (count 1, truncated flag 0, entry 0 =
    that ROM = the pushed ROM) -- its stale state was replaced, not
    appended to -- and the OTHER command's table is bit-for-bit what was
    preloaded (all 8 entries, count 8, flag 1). Catches a search that
    counts in, stores into or flags via the other command's words
    (mutants: ALARM SEARCH using NDEV/ROMTAB/TRUNC_DEV, SEARCH using
    NALARM/ALARMTAB/TRUNC_ALARM).

    The preload is written with Machine.write_word after the firmware has
    booted (start zeroes NDEV/NALARM/TRUNC_*; _wait_parked waits until
    that has run) and before the command is pushed."""
    other = "search" if which == "alarm" else "alarm"
    cmd, tab, cnt, flag = _SEARCH_TABLES[which]
    _, o_tab, o_cnt, o_flag = _SEARCH_TABLES[other]
    dev = Ds18b20Model(bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66]), alarm_active=True)
    # ALARM SEARCH also gets a quiet (not alarmed) device, which must not be
    # listed and costs no extra pass: after 0xEC it drops out, leaving one
    # candidate. SEARCH would list both devices, so it stays a one-device bus.
    devs = [Ds18b20Model(bytes([0x77, 0x88, 0x99, 0xAA, 0xBB, 0xCC])), dev] if which == "alarm" else [dev]
    stale_own = [Ds18b20Model(bytes([0xC0 + i, 1, 2, 3, 4, 5])).rom for i in range(8)]
    stale_other = [Ds18b20Model(bytes([0xA0 + i, 5, 4, 3, 2, 1])).rom for i in range(8)]
    assert len({dev.rom, *stale_own, *stale_other}) == 17

    r = Rig(fw_words, devs)
    _wait_parked(r)                                # booted: start's zero-init has run
    _preload_table(r, tab, cnt, flag, stale_own, 1)
    _preload_table(r, o_tab, o_cnt, o_flag, stale_other, 1)

    r.push(cmd)
    n, trunc, lo, hi = r.pop_n(4)
    assert (n, trunc) == (1, 0)
    assert _rom_bytes(lo, hi) == dev.rom

    # the other command's state: exactly as preloaded
    assert r.read_word(o_cnt) == 8, f"{which} clobbered the {other} count word"
    assert r.read_word(o_flag) == 1, f"{which} clobbered the {other} truncated flag"
    assert _table_roms(r, o_tab, 8) == stale_other, f"{which} clobbered the {other} table"
    # this command's own state, in memory
    assert r.read_word(cnt) == 1, f"{which} did not count in its own count word"
    assert r.read_word(flag) == 0, f"{which} did not clear its own truncated flag"
    assert _table_roms(r, tab, 1) == [dev.rom], f"{which} did not store into its own table"
    assert r.ow.errors == []


@pytest.mark.slow   # ~40 s (8 real ALARM SEARCH passes); test_iss_search_table_exactly_full_is_not_truncated
                    # is its cheap per-push twin
def test_iss_alarm_search_exactly_capacity_not_truncated(fw_words):
    """Exactly 8 alarmed devices (on a bus of 10, so 2 devices that must
    not answer): ALARMTAB is full but nothing was dropped, so NALARM = 8,
    TRUNC_ALARM = 0, and the table holds exactly the alarmed ROMs. Twin of
    test_iss_search_enumerates_every_device[8]."""
    devs = _family_set(10)
    alarmed = [d for i, d in enumerate(devs) if i not in (3, 7)]
    for d in alarmed:
        d.alarm_active = True
    r = Rig(fw_words, devs)
    r.push(0x03)
    (n,) = r.pop_n(1, max_cycles=60_000_000)
    assert n == 8, n
    (trunc,) = r.pop_n(1, max_cycles=60_000_000)
    assert trunc == 0, trunc
    words = r.pop_n(2 * 8, max_cycles=60_000_000)
    found = {_rom_bytes(words[2 * i], words[2 * i + 1]) for i in range(8)}
    assert found == {d.rom for d in alarmed}         # all 8 alarmed, and none of the 2 quiet ones
    assert r.read_word(NALARM) == 8
    assert r.read_word(TRUNC_ALARM) == 0
    assert [r.read_word(ALARMTAB + 4 * i) for i in range(16)] == words
    assert (r.read_word(NDEV), r.read_word(TRUNC_DEV)) == (0, 0)   # nothing nonzero written there (0 from
                                                                   # boot; the stale-results test covers the rest)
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


def test_iss_search_drops_all_zero_rom(fw_words):
    """SEARCH ROM must drop an all-zero ROM candidate, just as READ ROM
    does (test_iss_read_rom_all_zero_rejected). _AllZeroRom (family 0x00
    plus an all-zero serial and CRC) has CRC-8/MAXIM residue 0 like any
    all-zero span, so a bare residue test would take it for a good device;
    ow_crc8_check rejects it explicitly, and ow_search's per-candidate
    check (srch_bit_end) must inherit that rejection. AN187 takes the
    forced-0 branch at every new branch point, so the all-zero device is
    always the FIRST candidate the search finds (pass 1): it must be
    dropped without ending the enumeration, and the real device behind it
    (found on pass 2) must still be found. The real device's ROM, 01 5E
    00 00 00 00 00 00, is as close to all-zero as a valid ROM gets: six of
    its eight bytes, its CRC byte among them, are 0x00, so a rejection
    keyed on the CRC byte (or on any other subset of bytes) rather than
    on every byte being zero drops it too. Checked on the pushed reply AND
    in NDEV/ROMTAB: only the real device's ROM, no all-zero entry."""
    zero = _AllZeroRom(bytes(6))
    real = RomOnlyModel(bytes([0x5E, 0, 0, 0, 0, 0]))
    assert zero.rom == bytes(8)
    assert dallas_crc8(zero.rom) == 0             # the residue a bare CRC test would accept
    assert real.rom == bytes([0x01, 0x5E, 0, 0, 0, 0, 0, 0]) and dallas_crc8(real.rom) == 0
    r = Rig(fw_words, [zero, real])
    r.push(0x02)
    (ndev,) = r.pop_n(1, max_cycles=30_000_000)
    assert ndev == 1, f"ndev={ndev}, want 1 (2: all-zero ROM counted; 0: real ROM dropped)"
    (trunc,) = r.pop_n(1, max_cycles=30_000_000)
    assert trunc == 0, trunc
    lo, hi = r.pop_n(2, max_cycles=30_000_000)
    assert _rom_bytes(lo, hi) == real.rom, _rom_bytes(lo, hi).hex()
    # NDEV/ROMTAB in memory agree with the reply: exactly the real ROM.
    assert r.read_word(NDEV) == 1
    stored = [_rom_bytes(r.read_word(ROMTAB + 8 * i), r.read_word(ROMTAB + 8 * i + 4))
              for i in range(r.read_word(NDEV))]
    assert stored == [real.rom], [s.hex() for s in stored]
    assert r.read_word(TRUNC_DEV) == 0
    # the bus (and this thread's state) is still healthy afterward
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


# Per push: "preload" (ROMTAB/NDEV written straight into data memory, see
# below); the real-SEARCH variant costs ~9 s more and is on demand -- the
# SEARCH -> TEMP_ALL hand-off itself is already covered per push by
# test_iss_temp_all_family_28_only.
@pytest.mark.parametrize("populate", _per_push(["preload", "search"], {"preload"}))
def test_iss_temp_all_all_zero_scratchpad_rejected(fw_words, populate):
    """TEMP_ALL must report status 1 (CRC bad) for a family-0x28 device
    whose READ SCRATCHPAD reply is all zeros -- CRC-8/MAXIM residue 0 like
    any all-zero span, never real data (test_iss_readsp_all_zero_rejected
    pins the same rule through READSP_ONE) -- while the normal DS18B20
    beside it still reads status 0 with its exact scratchpad and
    temperature. That normal device reads 0.0 C with TL=10, so its real
    scratchpad, 00 00 4B 0A 7F FF 0C 10 00, starts with two 0x00
    temperature bytes and ends with a 0x00 CRC byte: a rejection keyed on
    the temperature bytes or the CRC byte rather than on every byte being
    zero marks it bad too. The all-zero device is FIRST in ROMTAB (preloaded
    there; SEARCH's AN187 order puts it there too, and the test checks
    that): an implementation that gave up on the first bad device would
    then lose the good one behind it too.

    "preload" (per push): after the firmware has booted, ROMTAB/NDEV are
    written directly with Machine.write_word (the documented ROMTAB layout:
    8 bytes per device, ROM bytes 0-3 then 4-7 as little-endian words),
    instead of paying ~9 s for a real SEARCH; "search" (on demand)
    populates them with a real SEARCH ROM. Either way RESULTS' status words
    are poisoned first, so a slot TEMP_ALL never wrote cannot pass as
    status 0/1 by accident."""
    zero = _AllZeroScratchpadDs18b20(bytes([2, 0, 0, 0, 0, 2]), temperature_c=85.0, convert_cycles=200)
    good = Ds18b20Model(bytes([1, 0, 0, 0, 0, 1]), temperature_c=0.0, tl=10, convert_cycles=200)
    assert zero.scratchpad == bytes(9) and dallas_crc8(zero.scratchpad) == 0
    assert good.scratchpad == bytes.fromhex("00004b0a7fff0c1000")   # valid: residue 0, CRC byte 0x00
    r = Rig(fw_words, [zero, good])
    if populate == "search":
        r.push(0x02)
        (n,) = r.pop_n(1, max_cycles=30_000_000)
        assert n == 2, n
        r.pop_n(1 + 2 * n, max_cycles=30_000_000)     # truncated flag + the ROM words
    else:
        _wait_parked(r)
        r.m.write_word(NDEV, 2)
        for i, dev in enumerate((zero, good)):
            lo, hi = _rom_words(dev)
            r.m.write_word(ROMTAB + 8 * i, lo)
            r.m.write_word(ROMTAB + 8 * i + 4, hi)
    # all-zero device first, in both modes (see the docstring)
    assert _rom_bytes(r.read_word(ROMTAB), r.read_word(ROMTAB + 4)) == zero.rom
    for i in range(2):
        r.m.write_word(RESULTS + 16 * i, 0xDEADBEEF)  # status words: poison
    r.push(0x08)                                       # TEMP_ALL
    (nres,) = r.pop_n(1, max_cycles=10_000_000)
    assert nres == 2, nres
    by_rom = {zero.rom: zero, good.rom: good}
    seen = set()
    for i in range(2):
        rom = _rom_bytes(r.read_word(ROMTAB + 8 * i), r.read_word(ROMTAB + 8 * i + 4))
        dev = by_rom[rom]
        seen.add(rom)
        status = r.read_word(RESULTS + 16 * i)
        if dev is zero:
            assert status == 1, f"all-zero scratchpad: status {status:#x}, want 1 (CRC bad)"
        else:
            assert status == 0, f"normal DS18B20: status {status:#x}, want 0"
            sp = [r.read_word(RESULTS + 16 * i + 4 * k) for k in (1, 2, 3)]
            got = _rom_bytes(sp[0], sp[1]) + bytes([sp[2] & 0xFF])
            assert got == good.scratchpad, got.hex()
            raw = sp[0] & 0xFFFF
            signed = raw - 0x10000 if raw & 0x8000 else raw
            assert signed / 16.0 == good.temperature_c
    assert seen == {zero.rom, good.rom}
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
