"""Static checks of fw/examples/eth10_rx.s -- the 10BASE-T receive firmware with
clock recovery -- on the assembled image alone: no ISS, no RTL, no waveform.

Thread 1's receive loop is timing-tied to the serializer. Its clock-recovery
model assumes that every iteration (a) arms the watcher exactly 4 cycles after
the byte's SIN pops (SIN, ADDI, WAITE: the WAITE is the 3rd slot), (b) writes
SPER in one of two fixed slots, and (c) finishes within 17 thread-1 slots so
that the next SIN is always issued before the next byte completes (the
byte-by-byte pop deadline). These properties are invisible in a functional
test until a frame is lost at some ppm and phase, so they are checked here
directly, from the machine code, on every push.

  1. The file assembles, and thread 0 (words 0x000-0x0FF) and the data map
     (bytes 0x400-0x44F) are byte-identical to the snapshot of the previous
     firmware, data/eth10_rx_v0.s: the host protocol is unchanged.
  2. Every path from one SIN to the next (or to an SSTOP) in thread 1 takes at
     most 17 slots (LW/LB/SW/SB are 2 slots, every other instruction 1;
     ISA.md 1.1), and the per-iteration worst cases are the modelled ones.
  3. In every receive-loop iteration (rx_scan and the 8 body iterations) the
     WAITE is the 3rd instruction counting the SIN, so the watcher is armed
     at P+4.
  4. SPER executes in slot 14/15 of the phase-1 decision iteration (p1_c) and
     slot 12/13 of the phase-2 one (p2_c), and nowhere else in the loop.
  5. The lag-4 CRC scheme: four zero bytes fed from RXF_CRC32_INIT_LAG give
     the standard 0xFFFFFFFF, and the whole receive procedure equals zlib's.
  6. The checker has teeth: a mutant with four NOPs added to p1_b fails (2),
     and mutants that move the WAITE or the SPER fail (3) and (4).
  7. The default link timers shipped in the images (eth10_rx.s P_LTMIN,
     P_LTMAX, P_LCMAX, P_LLOSS; eth10_tx.s P_NLP) lie inside the IEEE 802.3
     clause 14 windows. Every simulation test overrides these words with short
     values, so nothing else reads the shipped defaults.

Run: pytest test/tempo_tb/tests/test_eth10_rx_static.py -q
"""
from __future__ import annotations

import hashlib
import pathlib
import re
import struct
import sys
import zlib

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import isa

from tempo_tb.models.eth10 import frame_with_length

FW_PATH = REPO_ROOT / "fw" / "examples" / "eth10_rx.s"
TX_PATH = REPO_ROOT / "fw" / "examples" / "eth10_tx.s"
V0_PATH = pathlib.Path(__file__).resolve().parent / "data" / "eth10_rx_v0.s"

# `git show HEAD:fw/examples/eth10_rx.s` assembled (1452 bytes) when the clock
# recovery work began; the snapshot is only a valid baseline while it is this.
V0_IMAGE_SHA256 = "ad9e4a908c2e8a05ffaf6398b9925b37b094ac643924cd6fa41cc8261ca6f267"

# IEEE 802.3 clause 14 link-integrity windows, in ms (14.2.1.1 link test pulse
# spacing 16 ms +/- 8 ms; 14.2.1.7 / Figure 14-6 timers and lc_max). These are
# the windows named in the review of 2026-11-11; the standard's text is not in
# the repository and was not re-read for this test.
CYCLES_PER_MS = 50_000                      # 50 MHz core clock
LINK_WINDOWS_MS = {
    "P_LTMIN": (2, 7),                      # link_test_min
    "P_LTMAX": (25, 150),                   # link_test_max
    "P_LLOSS": (50, 150),                   # link_loss_timer
}
LC_MAX_WINDOW = (2, 10)                     # lc_max, a count
NLP_WINDOW_MS = (8, 24)                     # link test pulse spacing, 16 ms +/- 8 ms

MAX_SLOTS = 17          # SPEC 5: 17 of the 20 slots a byte allows (40 cycles)
TWO_SLOT_OPS = {"LW", "SW", "LB", "SB"}

# The receive-loop iterations, in code order: every SIN in thread 1.
LOOP_SINS = ["rx_scan", "p1_a", "p1_b", "p1_c", "p1_d", "p2_a", "p2_b", "p2_c", "p2_d"]

# Worst-case slots from each SIN to the next SIN, by (from, to), as the set of
# distinct path lengths (SPEC 5; the branches in b/c are the n=3/2/4,5 identify
# step and the fast/hold/slow decision).
EXPECTED_SIN_TO_SIN = {
    ("rx_scan", "rx_scan"): {6},                 # a 0x55 preamble byte
    ("rx_scan", "p1_a"): {12},                   # the SFD
    ("p1_a", "p1_b"): {14},
    ("p1_b", "p1_c"): {14, 16, 17},
    ("p1_c", "p1_d"): {16, 17},
    ("p1_d", "p1_a"): {14},
    ("p1_d", "p2_a"): {15},                      # last phase-1 group, into phase 2
    ("p2_a", "p2_b"): {12},
    ("p2_b", "p2_c"): {12, 14, 15},
    ("p2_c", "p2_d"): {14, 15},
    ("p2_d", "p2_a"): {10},
}
# SPER's slot (1 = the SIN) on the paths that reach it
EXPECTED_SPER_SLOTS = {"p1_c": {14, 15}, "p2_c": {12, 13}}


# ---------------------------------------------------------------------------
# Assembly helpers
# ---------------------------------------------------------------------------

class Image:
    """An assembled image: its words and its symbol table (label -> byte
    address; .equ -> value)."""

    def __init__(self, text: str, name: str) -> None:
        # tasm.assemble()/assemble_file() return only the words; the
        # symbols (thread-1 label addresses) need the Assembler itself.
        # NOTE: this depends on private tools.tempo.asm internals
        # (_flatten_text, Assembler.assemble_lines/.words/.symbols).
        lines = tasm._flatten_text(text, name, REPO_ROOT, REPO_ROOT, ())
        a = tasm.Assembler()
        a.assemble_lines(lines)
        self.words: list[int] = a.words
        self.symbols: dict[str, int] = a.symbols

    def pc(self, label: str) -> int:
        """Word address of `label`."""
        return self.symbols[label] // 4

    @property
    def lo(self) -> int:
        """Thread 1's first word (rx_start) ..."""
        return self.pc("rx_start")

    @property
    def hi(self) -> int:
        """... and one past its last."""
        return len(self.words)


def _thread1_text(source: str) -> tuple[str, str]:
    """(everything before `rx_start:`, rx_start: onwards). Mutants may only
    touch the second part: several idioms (`li r2, 1`, ...) also occur in
    thread 0."""
    m = re.search(r"^rx_start:", source, re.M)
    assert m, "no rx_start: label"
    return source[:m.start()], source[m.start():]


def _mutant(source: str, pattern: str, repl: str, hits: int) -> Image:
    """Assemble `source` with `pattern` -> `repl` applied to the thread-1 text
    only, asserting the expected number of substitutions."""
    head, tail = _thread1_text(source)
    tail, n = re.subn(pattern, repl, tail, flags=re.M)
    assert n == hits, f"{pattern!r}: {n} hits, expected {hits}"
    return Image(head + tail, "<mutant>")


@pytest.fixture(scope="module")
def fw_source() -> str:
    return FW_PATH.read_text()


@pytest.fixture(scope="module")
def fw(fw_source) -> Image:
    return Image(fw_source, str(FW_PATH))


@pytest.fixture(scope="module")
def v0() -> Image:
    return Image(V0_PATH.read_text(), str(V0_PATH))


# ---------------------------------------------------------------------------
# Path analysis (a port of the design judge's SIN->SIN enumerator)
# ---------------------------------------------------------------------------

_COND_BRANCHES = {"BEQ", "BNE", "BLT", "BGE", "BLTU", "BGEU", "DJNZ", "BTO", "BNTO", "BBS", "BBC"}


def _successors(pc: int, d: isa.Decoded) -> list[int]:
    mn = d.mnemonic
    if mn in _COND_BRANCHES:
        target = pc + 1 + d.operands["off"]
        if mn == "BEQ" and d.operands["rs"] == 0 and d.operands["rt"] == 0:
            return [target]                       # `b label` is BEQ r0, r0
        return [pc + 1, target]
    if mn == "J":
        return [d.operands["target"]]
    if mn in ("JAL", "JR", "JALR"):
        raise AssertionError(f"indirect/linking jump {mn} at word {pc:#x}: path analysis cannot follow it")
    if mn == "HALT":
        return []
    return [pc + 1]


def _cost(d: isa.Decoded) -> int:
    return 2 if d.mnemonic in TWO_SLOT_OPS else 1


class SinPath:
    def __init__(self, slots: int, kind: str, end: int | None, pcs: list[int], decoded: dict[int, isa.Decoded]):
        self.slots = slots          # slots from the starting SIN (slot 1) to the last instruction of the path
        self.kind = kind            # "sin" | "sstop" | "exit" | "loop"
        self.end = end              # word address of the SIN reached, for kind == "sin"
        self.pcs = pcs
        self._decoded = decoded

    def slot_of(self, mnemonic: str) -> list[int]:
        """The slot (1-based, from the SIN) in which each `mnemonic` on the
        path starts: an instruction in slot k executes at P + 2(k-1)."""
        out, slot = [], 1
        for pc in self.pcs:
            d = self._decoded[pc]
            if d.mnemonic == mnemonic:
                out.append(slot)
            slot += _cost(d)
        return out


def sin_paths(img: Image) -> dict[int, list[SinPath]]:
    """Every path from each SIN in thread 1 to the next SIN, an SSTOP, a
    branch out of thread 1's text, or a loop that never reaches a SIN."""
    decoded = {pc: isa.decode(img.words[pc]) for pc in range(img.lo, img.hi)}
    sins = [pc for pc, d in decoded.items() if d.mnemonic == "SIN"]
    result: dict[int, list[SinPath]] = {}
    for start in sins:
        paths: list[SinPath] = []
        stack = [(start, 0, [start])]
        while stack:
            pc, slots, pcs = stack.pop()
            slots += _cost(decoded[pc])
            for q in _successors(pc, decoded[pc]):
                if not img.lo <= q < img.hi:
                    paths.append(SinPath(slots, "exit", q, pcs, decoded))
                elif decoded[q].mnemonic == "SSTOP":
                    paths.append(SinPath(slots, "sstop", q, pcs, decoded))
                elif decoded[q].mnemonic == "SIN":
                    paths.append(SinPath(slots, "sin", q, pcs, decoded))
                elif q in pcs:
                    paths.append(SinPath(slots, "loop", q, pcs, decoded))
                else:
                    stack.append((q, slots, pcs + [q]))
        result[start] = paths
    return result


def worst_slots(img: Image) -> int:
    return max(p.slots for paths in sin_paths(img).values() for p in paths)


def waite_violations(img: Image) -> list[str]:
    """Receive-loop iterations whose 3rd slot is not `waite rX, r6` after
    `addi r6, r6, 40` (thread 1's grid advance, 40 cycles per byte)."""
    bad = []
    for sin in sin_paths(img):
        addi, waite = isa.decode(img.words[sin + 1]), isa.decode(img.words[sin + 2])
        if not (addi.mnemonic == "ADDI" and addi.operands == {"rd": 6, "rs": 6, "imm": 40}
                and waite.mnemonic == "WAITE" and waite.operands["rs"] == 6):
            bad.append(f"word {sin:#x}: the SIN is followed by {addi.mnemonic} {addi.operands} then "
                       f"{waite.mnemonic} {waite.operands}, not addi r6, r6, 40 / waite rX, r6")
    return bad


def sper_slots(img: Image) -> dict[str, set[int]]:
    """For each SIN (by label), the slots in which SPER executes over the
    paths that reach the next SIN. Asserts one SPER at most per path and none
    on a path that ends in SSTOP."""
    names = {img.pc(label): label for label in LOOP_SINS}
    out: dict[str, set[int]] = {}
    for sin, paths in sin_paths(img).items():
        for p in paths:
            slots = p.slot_of("SPER")
            assert len(slots) <= 1, f"{names.get(sin, hex(sin))}: SPER twice on one path"
            if p.kind != "sin":
                assert not slots, f"{names.get(sin, hex(sin))}: SPER on a path that ends in {p.kind}"
            out.setdefault(names.get(sin, hex(sin)), set()).update(slots)
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------------------
# 1. assembly, thread 0 and the data map unchanged
# ---------------------------------------------------------------------------

def test_v0_snapshot_is_the_head_firmware(v0):
    """data/eth10_rx_v0.s is the previous firmware, verbatim; every test that
    compares against it (here and in the ISS suite) depends on that."""
    image = struct.pack(f"<{len(v0.words)}I", *v0.words)
    assert len(image) == 1452
    assert hashlib.sha256(image).hexdigest() == V0_IMAGE_SHA256


def test_firmware_assembles_with_thread1_after_the_data_map(fw):
    assert fw.symbols["rx_start"] == 0x480          # RXF_BASE = word 0x120
    assert fw.symbols["S_RXFRAMES"] == 0x400
    assert fw.symbols["S_RXLEN"] == 0x450
    assert fw.symbols["S_RXSLEW"] == 0x454
    assert fw.symbols["S_RXSSTAT"] == 0x458
    assert len(fw.words) > fw.lo


def test_thread0_and_the_host_data_map_are_unchanged_from_v0(fw, v0):
    """Words 0x000-0x0FF (bytes 0x000-0x3FF: thread 0, link integrity) and
    bytes 0x400-0x44F (the host-visible map) are what the previous firmware
    assembled to: the host protocol is unchanged; 0x450.. are new read-only
    debug words."""
    assert fw.words[:0x100] == v0.words[:0x100], "thread 0 changed"
    assert fw.words[0x100:0x114] == v0.words[0x100:0x114], "data map 0x400-0x44F changed"
    for name in ("S_RXFRAMES", "S_RXFCS", "S_RXFCSRX", "S_RXOK", "RXBUF", "RXF_BASE",
                 "RX_ANCHOR_OFFSET", "CFG_RXF", "RXF_CRC32_CFG", "RXF_CRC32_POLY",
                 "EVT_FRAME_OK", "EVT_FRAME_BAD"):
        assert fw.symbols[name] == v0.symbols[name], name


# The design constants of SPEC 3.4, as the firmware's .equ lines define them.
# Name -> value (the K_n are signed: .equ keeps the sign in the symbol table).
SPEC_CONSTANTS = {
    "RX_FF_BIAS": 1064,             # the n=2 threshold: stamp 6.75 cycles after the byte start
    "RX_K2": 84, "RX_K3": 4, "RX_K4": -76, "RX_K5": -156,       # K_n = 244 - 80 n
    "RX_HOLD_SHIFT": 3,             # hold band 2^3 = 8/32 cycle
    "RX_MAX_GROUPS": 366,           # cap at 60 + 4 * 366 = 1524 bytes
    "RX_MIN_LEN": 64,
    "RX_MAX_LEN1": 1519,            # 1518 + 1
    "RX_QUIET": 24,                 # cycles with no rising edge = carrier gone
    "RX_PFX_END": 0x44C,            # RXBUF + 60
    "RX_ANCHOR_OFFSET": 38,
    "RX_SCAN_MAX": 12,
    "SPER_10M_RXF": 0x500,          # nominal 5.0 cycles/bit
    "RXF_CRC32_INIT_LAG": 0x46AF6449,   # four zero bytes fed from here give 0xFFFFFFFF
}


def test_clock_recovery_constants_are_the_reviewed_ones(fw):
    """Pins the SPEC 3.4 constants (assembled symbol table, not the source
    text). The tracker's identification threshold, decision gains, hold band,
    frame-length gate and carrier-loss timeout are one reviewed set: a change
    to any of them must go through the design review (SPEC section 11 stop
    rule) and update SPEC_CONSTANTS with it. It is NOT to be retuned to make
    a test pass: a failure here means the firmware was changed, not that this
    table is out of date."""
    got = {name: fw.symbols.get(name) for name in SPEC_CONSTANTS}
    assert got == SPEC_CONSTANTS


# ---------------------------------------------------------------------------
# 2. slot budget
# ---------------------------------------------------------------------------

def test_every_sin_to_sin_path_is_within_the_slot_budget(fw):
    paths = sin_paths(fw)
    assert len(paths) == len(LOOP_SINS), "thread 1 must hold exactly the 9 receive-loop SINs"
    allp = [p for ps in paths.values() for p in ps]
    # the analysis must have reached SINs and SSTOPs and nothing else
    assert {p.kind for p in allp} == {"sin", "sstop"}, {p.kind for p in allp}
    assert worst_slots(fw) <= MAX_SLOTS


def test_per_iteration_slot_counts_are_the_modelled_ones(fw):
    names = {fw.pc(label): label for label in LOOP_SINS}
    assert set(names) == set(sin_paths(fw)), "SINs in thread 1 differ from the receive-loop labels"
    got: dict[tuple[str, str], set[int]] = {}
    for sin, paths in sin_paths(fw).items():
        for p in paths:
            if p.kind == "sin":
                got.setdefault((names[sin], names[p.end]), set()).add(p.slots)
    assert got == EXPECTED_SIN_TO_SIN


# ---------------------------------------------------------------------------
# 3, 4. watcher arm point and SPER slots
# ---------------------------------------------------------------------------

def test_waite_is_the_third_slot_of_every_receive_iteration(fw):
    assert waite_violations(fw) == []


def test_sper_slots_are_14_15_in_phase1_and_12_13_in_phase2(fw):
    assert sper_slots(fw) == EXPECTED_SPER_SLOTS


# ---------------------------------------------------------------------------
# 5. the lag-4 CRC scheme
# ---------------------------------------------------------------------------

_CRC_MASK = 0xFFFFFFFF


def _crc_feed(crc: int, byte: int, poly: int) -> int:
    """ISA.md 4.8, one byte LSB first (refin = 1): per bit, fb = msb ^ bit,
    crc = (crc << 1) ^ (poly if fb else 0)."""
    for k in range(8):
        fb = ((crc >> 31) & 1) ^ ((byte >> k) & 1)
        crc = ((crc << 1) & _CRC_MASK) ^ (poly if fb else 0)
    return crc


def _brev32(x: int) -> int:
    return int(f"{x:032b}"[::-1], 2)


def test_crc_lag_init_is_four_zero_bytes_before_all_ones(fw):
    poly, init = fw.symbols["RXF_CRC32_POLY"], fw.symbols["RXF_CRC32_INIT_LAG"]
    assert poly == 0x04C11DB7
    crc = init
    for _ in range(4):
        crc = _crc_feed(crc, 0, poly)
    assert crc == 0xFFFFFFFF


@pytest.mark.parametrize("length", [64, 65, 66, 67, 100, 1518])
def test_lagged_crc_procedure_equals_zlib(fw, length):
    """The firmware's procedure in pure Python: hist holds the last four bytes
    (oldest in bits 7:0); each received byte first feeds the oldest into the
    CRC, then enters hist at the top. After the whole frame, hist is the
    on-wire FCS and BREV(CRC) ^ 0xFFFFFFFF is zlib.crc32 of the body."""
    poly, init = fw.symbols["RXF_CRC32_POLY"], fw.symbols["RXF_CRC32_INIT_LAG"]
    frame = frame_with_length(length, seed=length)[8:]            # bytes after the SFD, FCS included
    assert len(frame) == length
    crc, hist = init, 0
    for b in frame:
        crc = _crc_feed(crc, hist & 0xFF, poly)
        hist = (hist >> 8) | (b << 24)
    want = zlib.crc32(frame[:-4]) & _CRC_MASK
    assert hist == want == struct.unpack("<I", frame[-4:])[0]
    assert _brev32(crc) ^ _CRC_MASK == want


# ---------------------------------------------------------------------------
# 6. the checks catch what they are for
# ---------------------------------------------------------------------------

def test_the_slot_budget_check_catches_MUT_SLOW(fw_source, fw):
    """Four NOPs after p1_b_join: push p1_b from 17 to 21 slots, past the
    byte's 20; check 2 must fail it (and only it: the arm point and the SPER
    slots are untouched)."""
    mutant = _mutant(fw_source, r"^p1_b_join:\n", "p1_b_join:\n" + "        nop\n" * 4, hits=1)
    assert worst_slots(fw) <= MAX_SLOTS
    assert worst_slots(mutant) == worst_slots(fw) + 4 > MAX_SLOTS
    assert waite_violations(mutant) == []
    assert sper_slots(mutant) == EXPECTED_SPER_SLOTS


def test_the_arm_point_check_catches_a_delayed_waite(fw_source):
    """A NOP between the SIN and the ADDI of p1_a moves its WAITE to the 4th
    slot (arm point P+6): check 3 must name p1_a."""
    mutant = _mutant(fw_source, r"^(p1_a:[^\n]*\n\s+sin[^\n]*\n)", r"\1        nop\n", hits=1)
    bad = waite_violations(mutant)
    assert len(bad) == 1 and f"{mutant.pc('p1_a'):#x}" in bad[0], bad


def test_the_sper_slot_check_catches_a_late_sper(fw_source):
    """A NOP before SPER in p1_c_wr moves it from slots 14/15 to 15/16."""
    mutant = _mutant(fw_source, r"^(p1_c_wr:\n\s+addi[^\n]*\n)", r"\1        nop\n", hits=1)
    assert sper_slots(mutant) == {"p1_c": {15, 16}, "p2_c": EXPECTED_SPER_SLOTS["p2_c"]}


def test_mutants_never_touch_thread_0(fw_source):
    """`li r2, 1` also occurs in thread 0 (the link-integrity code); the mutant
    builder must leave it alone, so a hit-count assertion can be trusted."""
    head, tail = _thread1_text(fw_source)
    assert re.search(r"^\s+li\s+r2,\s*1\b", head, re.M), "expected the thread-0 idiom to exist"
    assert len(re.findall(r"^\s+li\s+r2,\s*1\b", tail, re.M)) == 2     # p1_c, p2_c


# ---------------------------------------------------------------------------
# 7. The shipped default link timers
# ---------------------------------------------------------------------------

def _word(img: Image, label: str) -> int:
    return img.words[img.symbols[label] // 4]


def link_timer_violations(rx: Image, tx: Image) -> list[str]:
    """Every default timer word outside its window, as text; [] when all are inside."""
    bad = []
    for label, (lo, hi) in LINK_WINDOWS_MS.items():
        ms = _word(rx, label) / CYCLES_PER_MS
        if not lo <= ms <= hi:
            bad.append(f"{label} = {_word(rx, label)} cycles = {ms:g} ms, window [{lo}, {hi}] ms")
    lc = _word(rx, "P_LCMAX")
    if not LC_MAX_WINDOW[0] <= lc <= LC_MAX_WINDOW[1]:
        bad.append(f"P_LCMAX = {lc}, window {LC_MAX_WINDOW}")
    if not _word(rx, "P_LTMIN") < _word(rx, "P_LTMAX") < _word(rx, "P_LLOSS"):
        bad.append("link_test_min < link_test_max < link_loss does not hold")
    nlp = _word(tx, "P_NLP") / CYCLES_PER_MS
    if not NLP_WINDOW_MS[0] <= nlp <= NLP_WINDOW_MS[1]:
        bad.append(f"P_NLP = {_word(tx, 'P_NLP')} cycles = {nlp:g} ms, window {NLP_WINDOW_MS} ms")
    return bad


@pytest.fixture(scope="module")
def tx() -> Image:
    return Image(TX_PATH.read_text(), str(TX_PATH))


def test_default_link_timers_are_inside_the_standards_windows(fw, tx):
    """The words a shipped image carries when nobody overrides them."""
    assert link_timer_violations(fw, tx) == []


def test_default_link_timers_are_the_documented_values(fw, tx):
    """5 ms, 50 ms, 4 pulses, 100 ms and 16 ms: the numbers the headers print."""
    assert [_word(fw, k) for k in ("P_LTMIN", "P_LTMAX", "P_LCMAX", "P_LLOSS")] == [250_000, 2_500_000, 4, 5_000_000]
    assert _word(tx, "P_NLP") == 800_000


@pytest.mark.parametrize("label,value", [
    ("P_LTMIN", 50_000),            # 1 ms: below link_test_min's 2 ms
    ("P_LTMIN", 400_000),           # 8 ms: above its 7 ms
    ("P_LTMAX", 500_000),           # 10 ms: the old comment's number, below 25 ms
    ("P_LTMAX", 7_500_001),         # one cycle above 150 ms
    ("P_LLOSS", 2_000_000),         # 40 ms
    ("P_LLOSS", 8_000_000),         # 160 ms
    ("P_LCMAX", 1),
    ("P_LCMAX", 11),
])
def test_the_timer_check_has_teeth_on_the_receiver(fw_source, tx, label, value):
    text = re.sub(rf"^({label}:\s+\.word\s+)\d+", rf"\g<1>{value}", fw_source, count=1, flags=re.M)
    assert text != fw_source
    assert link_timer_violations(Image(text, "<mutant>"), tx), (label, value)


@pytest.mark.parametrize("value", [300_000, 1_300_000])         # 6 ms and 26 ms
def test_the_timer_check_has_teeth_on_the_link_pulse_period(fw, value):
    text = re.sub(r"^(P_NLP:\s+\.word\s+)\d+", rf"\g<1>{value}", TX_PATH.read_text(), count=1, flags=re.M)
    assert text != TX_PATH.read_text()
    assert link_timer_violations(fw, Image(text, "<mutant>")), value
