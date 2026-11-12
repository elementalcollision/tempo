"""ISS-level proof of fw/examples/ws2812.s, the WS2812 / WS2812B / SK6812 LED driver (final firmware, 2026-10-19; the RTL is
unchanged since the v0.3-signoff tag).  The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its
public surface (load_words, push, write_csr / read_csr, step_cycle, threads, pout, h2c, pin_log, and the documented
slot_phase attribute of tools/tempo/tests/test_iss_pins.py) -- and every pad edge it makes is judged by the independent
datasheet receiver tempo_tb.models.ws2812 (written from the third-party datasheet copies S1..S14, NOT from the firmware).
The rig is in this file (the ISS section below); nothing outside this file and the peer model is needed.

The constants copied from the firmware header are DUPLICATED here on purpose: the tests check the header's contract, not
what the assembler reads (W00 ties header, .equ lines and these constants together).  All times are cycles of the 50 MHz
clock (1 cycle = 20 ns) unless a name ends in _ns.  ISS times (Machine.time, pin_log) are unmasked Python ints and run past
2**32 in the wrap tests: they are never masked here.  FAST = the firmware assembled with LATCH 3000 (60 us), for the tests
that do not look at the latch; a FAST frame is NOT latched under V5 / V6 / SK6812 at HALT, so such tests judge `latched`
only under WS2812 (3000 + 14 cycles > 2500).  SHIPPED = the file as it is.  LEGACY = the second build (T1H 39, PER 63).

  W00 header / code / model API   the .equ lines, the header's literal numbers, the 43-word image, the LEGACY edit
  W01 reference frames            1, 2, 3, 5 LEDs and a seeded 8-LED frame, all four claimed parts, both slot phases
  W02 word format                 24 one-hot words; bits 31:24 ignored, white / black / 0xFFFFFFFE are LEDs; the empty
                                  frame (HALT 16080 + s after the run); words after the terminator stay in H2C
  W03 exact waveform              360 / 640 / 920 / 640 / 1280 ns to the nanosecond, 64 cycles from rise to rise, gapless
  W04 datasheet matrix            the seven datasheet profiles: the exact set of violations, >= 20 ns margin on the claimed four
  W05 latch                       IRQ - last fall = 16050 (last bit 0) / 16036 (1); latched under every profile
  W06 first word                  no deadline: arrival 0 .. 20000 cycles after the run, first rise 76 + s / arrival + 67..68
  W07 feed rule                   LED k >= 1 is sent iff its word is in H2C >= 37 cycles before its first rise (k = 1, 2,
                                  LEGACY); one cycle less and it is cut, never mis-timed, never LATE
  W08 cut contract                code 1, r5 = LEDs sent, rest consumed, latched, pad low >= 16032 cycles at HALT
  W09 late terminator             never a cut; HALT 20 cycles after a terminator that comes after the wait
  W10 TIME wrap                   at any alignment, also 0..44 cycles before an LED's deadline
  W11 host silence                a silence of 2**16 .. 2**32 cycles: a cut or a clean end, never a wedge
  W12 alias band                  the band of exactly SPAN = 128 silences that look like no silence: the edges, both sides
  W13 restart                     a bare CTRL.run after any HALT; CTRL.rst0 + run; PC0 = 0 + run
  W14 abort                       CTRL.rst0 in a pulse leaves the pad high; the restart drives it low; the host rule
  W15 neighbour                   thread 1 runs a pin / memory loop beside the driver: edges identical
  W16 H2C overflow                the 5th word of a burst is dropped (STATUS.h2c_ovf); the thread waits for a terminator
  W17 sustained feed              one word per 1536 cycles is the limit: the predicted cut index, exactly
  W18 frame law                   IRQ - first rise = 1536 N + 16004, independent of the pixel values
  W19 LEGACY build                the second build: its profiles, widths and latch
  W20 never LATE                  no timed write is ever pushed late by a timely run; LEAD 15 / 16 are LATE-free, 14 / 8 are not
  k00-k03 mutants                 85 text mutants of the frozen file; the 11 killers pass the firmware and each kills its mutants;
                                  the builds recorded as equivalent survive every killer, the odd LEAD / SPAN ones are killed
S* (marked slow: --runslow, TEMPO_RUN_SLOW=1 or the tempo-slow workflow):
  S01 ramps   S02 random sessions   S03 arrival sweep (e = -120 .. +60)   S04 first-word sweep   S05 stall sweep
  S06 rate grid   S07 30 fps law (1074 / 1075 LEDs)   S08 latch sweep (the strict ">" at 50 / 80 / 280 / 300 us)
  S09 waveform grid (every datasheet bound at its integer cycle)   S10 straddle sweep   S11 alias-band scan
  S12 neighbour workloads   S13 killer x mutant cross matrix

Names used below.  t0 = TIME at the CTRL write (time0 of align_start).  s = 0, or 1 when the rig flips Machine.slot_phase
(the chip's slot phase is whatever the CTRL write landed on: the ISS tests run both).  R0 = pad cycle of the first rise of
a frame, R_k that of LED k (grid R_k = R0 + 1536 k).  a = arrival cycle of a word (the first cycle it is in H2C).
IRQ = the cycle of the rising edge of pad pin 9 (IRQ_MASK 0x200, "any thread halted"): it marks HALT to the cycle.

Run: pytest test/tempo_tb/tests/test_ws2812_iss.py -q [-s to see the numbers] [--runslow] [-k w07]
Time (laptop, one process): the per-push file ~65 s (W00-W20 ~20 s, k01 ~6 s, k02 ~40 s); the slow sweeps ~12 min in total
(S13, the killer x mutant matrix, ~5.5 min of it; S03, S05 and S06 ~1.5 min each).
"""
from __future__ import annotations

import pathlib
import random
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import NamedTuple

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models import ws2812 as W

# ---------------------------------------------------------------------------
# The firmware's published numbers (header of fw/examples/ws2812.s), duplicated on purpose
# ---------------------------------------------------------------------------

FW = REPO_ROOT / "fw" / "examples" / "ws2812.s"
PIN, IRQ_PIN = 10, 9                          # DIN = POUT[10] = uo_out[2]; the IRQ pad
SENT = 0xFFFFFFFF                             # the terminator
T0H, T1H, PER = 18, 32, 64                    # cycles
LATCH, START, LEAD, SPAN = 16000, 64, 32, 128
LED = 24 * PER                                # 1536 cycles per LED
FEED = 37                                     # a word must be in H2C this many cycles before its first rise
FIRST_QUEUED = 76                             # first rise - t0 when the first word was queued before the run (or within FIRST_HOLD)
FIRST_HOLD = 9                                # a first word up to this many cycles after the run is still "queued": rise at t0 + 76 + s
FIRST_LATE = (67, 68)                         # first rise - arrival for a first word that comes later than that
HALT_LOW = {0: 16050, 1: 16036}               # IRQ - last fall by the last bit
EMPTY_HALT = 16080                            # IRQ - t0 of an empty frame (+ s)
PUBLISHED_NS = {"T0H": 360, "T1H": 640, "T0L": 920, "T1L": 640, "TCYC": 1280}
LEGACY_EQUS = {"T1H": 39, "PER": 63}
FAST_EQUS = {"LATCH": 3000}
ALL7 = ("WS2812", "WS2812B", "WS2812B-S7", "WS2812B-2017", "WS2812B-V5", "WS2812B-V6", "SK6812")
CLAIMED_DEFAULT = ("WS2812", "WS2812B-V5", "WS2812B-V6", "SK6812")
CLAIMED_LEGACY = ("WS2812", "WS2812B", "WS2812B-S7", "SK6812")
KINDS_DEFAULT = {"WS2812": [], "WS2812B": ["HIGH_GAP"], "WS2812B-S7": ["HIGH_GAP"], "WS2812B-2017": ["HIGH_GAP"],
                 "WS2812B-V5": [], "WS2812B-V6": [], "SK6812": []}
KINDS_LEGACY = {"WS2812": [], "WS2812B": [], "WS2812B-S7": [], "WS2812B-2017": ["LOW_ABOVE"],
                "WS2812B-V5": ["LOW_BELOW"], "WS2812B-V6": ["LOW_BELOW"], "SK6812": []}
PARAMS = ("T0H", "T0L", "T1H", "T1L", "TCYC")
A, B, C = 0x5A5A5A, 0xA5A5A5, 0x0F0F0F        # A ends in a 0 bit, B in a 1 bit
MARGIN_NS = 20                                # the claim: >= one clock to every printed bound
FRAME_30FPS = 50_000_000 / 30                 # cycles of one 30 fps frame (33.333 ms)

# x4 = both slot phases and both parities of t0
COMBOS = [(1000, False), (1000, True), (1001, False), (1001, True)]
COMBO_IDS = ["t1000", "t1000-flip", "t1001", "t1001-flip"]
x4 = pytest.mark.parametrize("time0,flip", COMBOS, ids=COMBO_IDS)
by_flip = pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])


def s_of(flip: bool) -> int:
    """The start offset of N03: 1 when the slot phase is flipped."""
    return 1 if flip else 0


# ---------------------------------------------------------------------------
# Building the firmware and its variants
# ---------------------------------------------------------------------------

FW_TEXT = FW.read_text()
HEADER = re.split(r"^\.include", FW_TEXT, maxsplit=1, flags=re.M)[0]


@lru_cache(maxsize=None)
def text_words(text: str) -> tuple[int, ...]:
    a = tasm.Assembler()
    a.assemble_lines(tasm._flatten_text(text, "<variant>", REPO_ROOT, REPO_ROOT, ()))
    return tuple(a.words)


def file_words() -> tuple[int, ...]:
    return text_words(FW_TEXT)


def patched(equs: dict | None = None, edits=()) -> tuple[int, ...]:
    """The firmware with `.equ NAME, value` lines replaced (exactly one match each) and/or exact-text edits
    (old, new; exactly one match each) -- build-time variants and mutants."""
    text = FW_TEXT
    for k, v in (equs or {}).items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1, f".equ {k}: {n} matches"
    for old, new in edits:
        assert text.count(old) == 1, f"{old.splitlines()[0]!r}: {text.count(old)} matches"
        text = text.replace(old, new, 1)
    return text_words(text)


SHIPPED = file_words()
FAST = patched(FAST_EQUS)
LEGACY = patched(LEGACY_EQUS)
LEGACY_FAST = patched({**LEGACY_EQUS, **FAST_EQUS})


# ---------------------------------------------------------------------------
# The ISS rig: one Machine running the firmware, a host that pushes words, a run record
# ---------------------------------------------------------------------------

@dataclass
class Run:
    """What one run left behind.  Times are absolute TIME values (ISS ints, never masked); `edges` is pin 10 as
    [(time, level)], `pushes` the TIME of every accepted push (words preloaded before the run count as t0)."""
    t0: int
    m: object = None
    halt: int | None = None            # TIME when thread 0 halted (None = HUNG)
    end: int = 0
    edges: list = field(default_factory=list)
    irq: int | None = None             # first rise of pad pin 9
    other: set = field(default_factory=set)   # pins >= 8 other than 9 and 10 that moved
    late: bool = False
    code: int = 0
    regs: list = field(default_factory=list)
    h2c_left: int = 0
    ovf: bool = False                  # a push was refused (H2C full)
    pout_seen: int = 0                 # every POUT bit that was set at any cycle (OR)
    pushes: list = field(default_factory=list)
    cycles: int = 0                    # step_cycle calls made by play() (TIME also moves with `jumps`)


def watch_pout(m) -> None:
    """Make `m.pout_seen` the OR of POUT over every cycle the Machine runs.  The ISS logs a uio pad only while it is driven, so a
    stray POUT bit of a pin without PINCFG (a bad pad mask in the firmware) leaves no pin_log event: the rig samples POUT itself."""
    m.pout_seen = m.pout
    stepped = m.step_cycle

    def step_cycle() -> None:
        stepped()
        m.pout_seen |= m.pout
    m.step_cycle = step_cycle


def new_machine(words, *, time0: int = 1000, flip: bool = False, thread1=None) -> iss.Machine:
    """A Machine with the firmware loaded and aligned the way the chip's CTRL write aligns it; IRQ_MASK = "any thread
    halted" (pad pin 9).  The run bit of thread 0 is NOT set."""
    assert 0 <= time0 < 2**32
    m = iss.Machine()
    watch_pout(m)
    m.load_words(list(words))
    m.align_start(time0)
    if flip:
        m.slot_phase ^= 1
    m.write_csr(0x0C, 0x200)
    if thread1 is not None:
        m.load_words(list(thread1), 0x200)
        m.threads[1].pc = 0x200
        m.threads[1].run = True
    return m


def snap(m, t0: int, n0: int = 0, *, pushes=(), ovf: bool = False) -> Run:
    """The record of a Machine (pin_log from entry n0 on) as a Run."""
    log = m.pin_log[n0:]
    r = Run(t0=t0, m=m)
    r.halt = m.time if m.threads[0].halted else None
    r.end = m.time
    r.edges = W.edges_from_pin_log(log, PIN)
    r.irq = next((t for (t, p, v) in log if p == IRQ_PIN and v == 1), None)
    r.other = {p for (t, p, v) in log if p >= 8} - {PIN, IRQ_PIN}
    r.late = m.threads[0].late
    r.code = m.threads[0].haltcode
    r.regs = m.regs(0)
    r.h2c_left = len(m.h2c)
    r.ovf = ovf
    r.pout_seen = m.pout_seen
    r.pushes = list(pushes)
    return r


def step(m, n: int) -> None:
    for _ in range(n):
        m.step_cycle()


def push_all(m, words, label: str) -> None:
    for w in words:
        assert m.push(w), f"{label}: H2C refused {w:#x} (full: {len(m.h2c)} words)"


def run_to_halt(m, limit: int = 400_000, tail: int = 3) -> bool:
    """Step until thread 0 halts (then `tail` more cycles so the IRQ edge is logged); False = HUNG within `limit`."""
    n = 0
    while not m.threads[0].halted and n < limit:
        m.step_cycle()
        n += 1
    if m.threads[0].halted:
        step(m, tail)
        return True
    return False


def play(words, *, preload=(), at=(), csr=(), jumps=(), time0: int = 1000, flip: bool = False, max_cycles: int = 400_000,
         tail: int = 3, thread1=None, feed=None, feed_period: int = 400, feed_gap=None) -> Run:
    """Run the firmware from t0 = time0 until thread 0 halts (or `max_cycles`: then Run.halt is None, never a wait).
      preload   words pushed before the run bit is set (each must be accepted)
      at        [(rel, word)]: pushed when TIME - time0 >= rel, i.e. BEFORE the step_cycle that executes TIME == time0 + rel
                (rel counts `jumps`); a refused push sets Run.ovf
      csr       [(rel, idx, value)]: Machine.write_csr at that time
      jumps     [(rel, J)]: when TIME - time0 >= rel, TIME += J (white box: a host silence of J cycles)
      feed      the polling host: every `feed_period` cycles it pushes the next word of the list if H2C holds fewer than 4;
                with `feed_gap` (an int, or one per pushed word) it pushes whenever H2C has room and that many cycles
                have passed since its previous push
      thread1   a program for thread 1, loaded at word 0x200 and running beside the driver"""
    m = new_machine(words, time0=time0, flip=flip, thread1=thread1)
    pushes: list[int] = []
    ovf = False
    for w in preload:
        assert m.push(w), "preload refused"
        pushes.append(m.time)
    m.threads[0].run = True
    at = sorted(at, key=lambda x: x[0])
    csr = sorted(csr, key=lambda x: x[0])
    jumps = sorted(jumps, key=lambda x: x[0])
    feed = list(feed) if feed else []
    gaps = list(feed_gap) if isinstance(feed_gap, (list, tuple)) else None
    nxt_feed, last_push, nfed = time0, None, 0
    halt = None
    n = 0
    while n < max_cycles:
        rel = m.time - time0
        while jumps and rel >= jumps[0][0]:
            m.time += jumps.pop(0)[1]
            rel = m.time - time0
        if feed:
            if feed_gap is None:
                if m.time >= nxt_feed:
                    nxt_feed = m.time + feed_period
                    if len(m.h2c) < 4:
                        m.push(feed.pop(0))
                        pushes.append(m.time)
            else:
                gap = (gaps[min(nfed, len(gaps) - 1)] if gaps is not None else feed_gap)
                if len(m.h2c) < 4 and (last_push is None or m.time - last_push >= gap):
                    m.push(feed.pop(0))
                    pushes.append(m.time)
                    last_push, nfed = m.time, nfed + 1
        while at and rel >= at[0][0]:
            if m.push(at.pop(0)[1]):
                pushes.append(m.time)
            else:
                ovf = True
        while csr and rel >= csr[0][0]:
            _, idx, val = csr.pop(0)
            m.write_csr(idx, val)
        m.step_cycle()
        n += 1
        if m.threads[0].halted:
            halt = m.time
            step(m, tail)
            break
    r = snap(m, time0, pushes=pushes, ovf=ovf)
    r.halt = halt
    r.cycles = n
    return r


def dec(run: Run, key: str, *, end: int | None = None, **kw):
    """The run's pin-10 edges judged by the datasheet receiver of `key`; the observation ends at the IRQ (HALT) unless told."""
    if end is None:
        end = run.irq if run.irq is not None else run.end
    return W.decode(run.edges, W.VARIANTS[key], end=end, t_start=run.t0, **kw)


def rises(edges, t0: int = 0) -> list[int]:
    return [t - t0 for t, v in edges if v == 1]


def falls(edges, t0: int = 0) -> list[int]:
    return [t - t0 for t, v in edges if v == 0]


def check_run(run: Run, label: str, *, code: int = 0, r5: int | None = None, pixels=None, claimed=CLAIMED_DEFAULT,
              frames: int = 1, fast: bool = False, other=(), h2c_left: int = 0) -> list[str]:
    """The common checks C1..C9 of a run, as a list of problems (empty = fine):
      C1 it halted   C2 the halt code   C3 LATE clear   C4 r5 = LEDs sent   C5 no pin moved but 9 and 10 (and `other`)
      C6 H2C left    C7 the IRQ edge    C8 every `claimed` profile: no violation, `frames` frames, each latched (when
      `fast`: only under WS2812), the pixels   C9 the pad is low at the end, and no POUT bit but pin 10's (and `other`'s) was
      ever set: the firmware touches nothing else, also where a pad has no output enable and shows nothing in the pin log"""
    if run.halt is None:
        return [f"{label}: HUNG (no HALT within {run.cycles or run.end - run.t0} cycles)"]
    p = []
    if run.code != code:
        p.append(f"{label}: HALT code {run.code} != {code}")
    if run.late:
        p.append(f"{label}: LATE set")
    if r5 is not None and run.regs[5] != r5:
        p.append(f"{label}: r5 {run.regs[5]} != {r5}")
    if set(run.other) != set(other):
        p.append(f"{label}: pins moved {sorted(run.other)}, expected {sorted(other)}")
    if run.h2c_left != h2c_left:
        p.append(f"{label}: {run.h2c_left} words left in H2C, expected {h2c_left}")
    if run.irq is None:
        p.append(f"{label}: no IRQ edge")
        return p
    if run.m.pout & 0x400:
        p.append(f"{label}: pad high at the end")
    stray = run.pout_seen & ~(0x400 | sum(1 << q for q in other)) & 0xFFFF
    if stray:
        p.append(f"{label}: POUT bits {stray:#06x} were set during the run (only pin 10 may be)")
    for v in claimed:
        d = dec(run, v)
        if not d.ok:
            p.append(f"{label}: {v} violations {d.kinds()}: {d.violations[:2]}")
        if len(d.frames) != frames:
            p.append(f"{label}: {v} frames {[(len(f.bits), f.latched) for f in d.frames]}, expected {frames}")
        elif not all(f.latched for f in d.frames) and not (fast and v != "WS2812"):
            p.append(f"{label}: {v} not latched at HALT {[(len(f.bits), f.latched) for f in d.frames]}")
        if pixels is not None and d.pixels() != list(pixels):
            p.append(f"{label}: {v} pixels {[hex(x) if x is not None else None for x in d.pixels()]}, expected "
                     f"{[hex(x) for x in pixels]}")
    return p


def assert_clean(problems: list[str], limit: int = 12) -> None:
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems[:limit])


class Ref(NamedTuple):
    """An on-time reference run (every word queued early): the grid the arrival tests compare with."""
    t0: int
    edges: tuple
    irq: int
    halt: int

    @property
    def rises(self) -> list[int]:           # relative to t0
        return rises(self.edges, self.t0)

    @property
    def falls(self) -> list[int]:
        return falls(self.edges, self.t0)


@lru_cache(maxsize=None)
def reference(words: tuple, seq: tuple, time0: int = 1000, flip: bool = False, claimed: tuple = CLAIMED_DEFAULT) -> Ref:
    """`seq` (the LED words and the terminator) fed so that every word is long in H2C: 4 preloaded, the rest 300 cycles apart.
    The reference run is itself checked (clean, the pixels): a firmware that cannot send the words on time has no grid to
    compare with, and the check that needs it reports that."""
    r = play(words, preload=seq[:4], feed=list(seq[4:]), feed_period=300, time0=time0, flip=flip,
             max_cycles=60_000 + 1600 * len(seq))
    bad = check_run(r, f"reference run of {len(seq) - 1} LEDs", r5=len(seq) - 1, pixels=seq[:-1], claimed=claimed, fast=True)
    assert not bad, "; ".join(bad[:3])
    return Ref(r.t0, tuple(r.edges), r.irq, r.halt)


def rel_edges(edges, t0: int) -> list:
    return [(t - t0, v) for t, v in edges]


# ---------------------------------------------------------------------------
# Scenarios.  Each returns the list of problems it finds in the firmware `words`; the tests assert it empty and the killers
# (k_*, below) run the same scenarios on the mutants, so a test and its killer can never drift apart.
# ---------------------------------------------------------------------------

REF_WORDS = [0x804020, 0x0F0F0F, 0x000000, 0xFFFFFF, 0xAB123456, 0x00000001, 0x01FFFFFF]
REF_PIXELS = [0x804020, 0x0F0F0F, 0x000000, 0xFFFFFF, 0x123456, 0x000001, 0xFFFFFF]
ONE_HOT = [1 << k for k in range(23, -1, -1)]
FORMAT_WORDS = [0xAB123456, 0x01FFFFFF, 0xFFFFFFFE, 0x80000000, 0x00FFFFFF, 0x00000000]
FORMAT_PIXELS = [0x123456, 0xFFFFFF, 0xFFFFFE, 0x000000, 0xFFFFFF, 0x000000]
MATRIX_PRE, MATRIX_AT = [0x0F0F0F, 0xF0F0F0, 0x000001], [0xFFFFFE]


def sc_ref(words) -> list[str]:
    """Seven LEDs of varied words through the polling feeder: all four claimed parts, one latched frame."""
    seq = REF_WORDS + [SENT]
    r = play(words, preload=seq[:4], feed=seq[4:], feed_period=300, max_cycles=60_000)
    return check_run(r, "ref", r5=7, pixels=REF_PIXELS)


def sc_widths(words, time0: int, flip: bool) -> list[str]:
    """W03: the waveform to the nanosecond, the grid to the cycle."""
    lab = f"widths(t0={time0},s={s_of(flip)})"
    r = play(words, preload=[0x000000, 0xFFFFFF, 0xA5A5A5], at=[(100, 0x5A5A5A), (100, SENT)], time0=time0, flip=flip,
             max_cycles=60_000, tail=3000)
    p = check_run(r, lab, r5=4, pixels=[0x000000, 0xFFFFFF, 0xA5A5A5, 0x5A5A5A])
    if r.halt is None or r.irq is None or not r.edges:
        return p or [f"{lab}: no edges"]
    for v in ("WS2812B-V6", "SK6812"):
        d = dec(r, v)
        for par, ns in PUBLISHED_NS.items():
            s = d.stats.get(par)
            if s is None or s[0] != ns or s[1] != ns:
                p.append(f"{lab}: {v} {par} (min, max, n) = {s}, published {ns} ns")
    rs = rises(r.edges)
    iv = [b - a for a, b in zip(rs, rs[1:])]
    if len(iv) != 95 or any(x != PER for x in iv):
        p.append(f"{lab}: rise-to-rise {sorted(set(iv))} over {len(iv)} intervals, expected 95 x {PER}")
    if r.edges[0][1] != 1 or r.edges[0][0] - r.t0 != FIRST_QUEUED + s_of(flip):
        p.append(f"{lab}: first edge {r.edges[0][1]} at t0+{r.edges[0][0] - r.t0}, expected a rise at t0+{FIRST_QUEUED + s_of(flip)}")
    if any(t > r.irq for t, _ in r.edges):
        p.append(f"{lab}: pin 10 moved after HALT")
    return p


def sc_matrix(words) -> list[str]:
    """W04: the seven datasheet profiles, the exact set of violations of the DEFAULT build; margins of the claimed four."""
    r = play(words, preload=MATRIX_PRE, at=[(100, MATRIX_AT[0]), (100, SENT)], max_cycles=60_000)
    p = check_run(r, "matrix", r5=4, claimed=())
    if r.halt is None or r.irq is None:
        return p
    for v in ALL7:
        d = dec(r, v)
        if d.kinds() != KINDS_DEFAULT[v]:
            p.append(f"matrix: {v} kinds {d.kinds()} != {KINDS_DEFAULT[v]}")
        if not (d.frames and all(f.latched for f in d.frames)):
            p.append(f"matrix: {v} unlatched at HALT")
        if v in CLAIMED_DEFAULT:
            for par in PARAMS:
                mg = d.margin(par)
                if mg is not None and mg < MARGIN_NS:
                    p.append(f"matrix: {v} {par} margin {mg} ns < {MARGIN_NS}")
    return p


def sc_order(words) -> list[str]:
    """W02 (a)+(b) in one FAST frame: the wire order of a word (G R B, MSB first) and the 24-bit format."""
    seq = ONE_HOT + FORMAT_WORDS + [SENT]
    r = play(words, preload=seq[:4], feed=seq[4:], feed_period=300, max_cycles=120_000)
    return check_run(r, "order", r5=30, pixels=[w & 0xFFFFFF for w in ONE_HOT + FORMAT_WORDS], fast=True)


def sc_latch(words, time0: int, flip: bool, last: int) -> list[str]:
    """W05: the pad is low IRQ - last fall = 16050 / 16036 cycles at HALT, which every profile reads as the reset."""
    lab = f"latch(t0={time0},s={s_of(flip)},last bit {last})"
    r = play(words, preload=[last, SENT], time0=time0, flip=flip, max_cycles=60_000, tail=3000)
    p = check_run(r, lab, r5=1, pixels=[last])
    if r.halt is None or r.irq is None or not r.edges:
        return p or [f"{lab}: no edges"]
    low = r.irq - r.edges[-1][0]
    if low != HALT_LOW[last]:
        p.append(f"{lab}: IRQ - last fall = {low}, expected {HALT_LOW[last]}")
    for v in ALL7:
        d = dec(r, v)
        if not d.frames or not d.frames[0].latched:
            p.append(f"{lab}: {v} not latched at HALT")
        elif d.frames[0].reset_low_ns != low * W.CLK_NS:
            p.append(f"{lab}: {v} reset low {d.frames[0].reset_low_ns} ns, expected {low * W.CLK_NS}")
    if any(t > r.irq for t, _ in r.edges):
        p.append(f"{lab}: pin 10 moved after HALT")
    return p


def sc_first(words, d: int, flip: bool, time0: int = 1000) -> list[str]:
    """W06: the first word has no deadline."""
    lab = f"first(d={d},s={s_of(flip)})"
    r = play(words, at=[(d, A), (d, SENT)], time0=time0, flip=flip, max_cycles=d + 30_000)
    p = check_run(r, lab, r5=1, pixels=[A], fast=True)
    if r.halt is None or not r.edges:
        return p or [f"{lab}: no edges"]
    rise0 = r.edges[0][0] - r.t0
    if r.edges[0][0] < r.t0 + d:
        p.append(f"{lab}: pin 10 moved at t0+{r.edges[0][0] - r.t0}, before the word arrived (t0+{d})")
    if d <= FIRST_HOLD:
        if rise0 != FIRST_QUEUED + s_of(flip):
            p.append(f"{lab}: first rise t0+{rise0}, expected t0+{FIRST_QUEUED + s_of(flip)}")
    elif not FIRST_LATE[0] <= rise0 - d <= FIRST_LATE[1]:
        p.append(f"{lab}: first rise {rise0 - d} cycles after the word, expected {FIRST_LATE[0]}..{FIRST_LATE[1]}")
    return p


def sc_lead_k1(words, time0: int, flip: bool, es=(38, 37, 36, 35, 200), claimed=CLAIMED_DEFAULT) -> list[str]:
    """W07: LED 1's word at R1 - e; e >= 37 is on the grid, e <= 36 is cut (never LATE, never mis-timed)."""
    ref = reference(words, (A, B, SENT), time0, flip, claimed)
    R1 = ref.rises[24]
    p = []
    for e in es:
        lab = f"lead k=1 (t0={time0},s={s_of(flip)},R1-{e})"
        r = play(words, preload=[A], at=[(R1 - e, B), (R1 - e, SENT)], time0=time0, flip=flip, max_cycles=60_000)
        if e >= FEED:
            q = check_run(r, lab, r5=2, pixels=[A, B], fast=True, claimed=claimed)
            if not q and r.edges != list(ref.edges):
                q.append(f"{lab}: edges differ from the all-queued run")
        else:
            q = check_run(r, lab, code=1, r5=1, pixels=[A], fast=True, claimed=claimed)
            if not q and r.edges != list(ref.edges[:48]):
                q.append(f"{lab}: the cut run's edges are not the first 48 of the all-queued run")
        p += q
    return p


def sc_lead_k2(words, time0: int = 1000, flip: bool = False) -> list[str]:
    """W07b: the same rule for LED 2 (two words already queued)."""
    ref = reference(words, (A, B, C, SENT), time0, flip)
    R2 = ref.rises[48]
    p = []
    for e in (37, 36):
        lab = f"lead k=2 (t0={time0},s={s_of(flip)},R2-{e})"
        r = play(words, preload=[A, B], at=[(R2 - e, C), (R2 - e, SENT)], time0=time0, flip=flip, max_cycles=60_000)
        if e >= FEED:
            q = check_run(r, lab, r5=3, pixels=[A, B, C], fast=True)
            if not q and r.edges != list(ref.edges):
                q.append(f"{lab}: edges differ from the all-queued run")
        else:
            q = check_run(r, lab, code=1, r5=2, pixels=[A, B], fast=True)
            if not q and r.edges != list(ref.edges[:96]):
                q.append(f"{lab}: the cut run's edges are not the first 96 of the all-queued run")
        p += q
    return p


def cut_contract(r: Run, lab: str, L: int, R1: int) -> list[str]:
    """N06: LED 0 sent, LED 1 and the words up to the terminator (pushed at R1 + L) consumed, HALT 1, latched."""
    p = check_run(r, lab, code=1, r5=1, pixels=[A])
    if r.halt is None or r.irq is None or not r.edges:
        return p or [f"{lab}: no edges"]
    low = r.irq - r.edges[-1][0]
    push = r.t0 + R1 + L
    if low < 16032:
        p.append(f"{lab}: pad low only {low} cycles at HALT (floor 16032)")
    if L <= 15000:
        if low != HALT_LOW[0]:
            p.append(f"{lab}: IRQ - last fall = {low}, expected {HALT_LOW[0]}")
    elif L >= 16000:
        if r.irq - push > 64:
            p.append(f"{lab}: IRQ - arrival = {r.irq - push}, expected <= 64")
    elif low != HALT_LOW[0] and r.irq - push > 64:
        p.append(f"{lab}: IRQ - last fall = {low} and IRQ - arrival = {r.irq - push}")
    return p


def sc_cut(words, L: int, flip: bool = False, time0: int = 1000) -> list[str]:
    """W08: LED 1's word, LED 2's and the terminator all arrive together at R1 + L."""
    ref = reference(words, (A, B, SENT), time0, flip)
    R1 = ref.rises[24]
    lab = f"cut(L={L},s={s_of(flip)})"
    r = play(words, preload=[A], at=[(R1 + L, B), (R1 + L, C), (R1 + L, SENT)], time0=time0, flip=flip, max_cycles=200_000)
    return cut_contract(r, lab, L, R1)


def sc_late_terminator(words, X: int, flip: bool = False, time0: int = 1000) -> list[str]:
    """W09: the terminator X cycles after the last fall: never a cut; HALT is the end of the wait, or 20 cycles after the push."""
    ref = reference(words, (A, B, SENT), time0, flip)
    Lf = ref.falls[-1]
    lab = f"late terminator(X={X})"
    r = play(words, preload=[A, B], at=[(Lf + X, SENT)], time0=time0, flip=flip, max_cycles=Lf + X + 40_000)
    p = check_run(r, lab, r5=2, pixels=[A, B])
    if r.halt is None or r.irq is None or not r.edges:
        return p or [f"{lab}: no edges"]
    low = r.irq - r.edges[-1][0]
    if X <= 5000 and low != HALT_LOW[1]:
        p.append(f"{lab}: IRQ - last fall = {low}, expected {HALT_LOW[1]}")
    if X >= 20000 and r.irq - (r.t0 + Lf + X) != 20:
        p.append(f"{lab}: IRQ - arrival = {r.irq - (r.t0 + Lf + X)}, expected 20")
    return p


@lru_cache(maxsize=None)
def wrap_reference(words: tuple) -> Ref:
    return reference(words, (A, B, C, SENT), 1000, False)


def sc_wrap(words, time0: int, label: str) -> list[str]:
    """W10: the run from `time0` has the edge list and the HALT time of the run from 1000, whatever TIME does."""
    ref = wrap_reference(words)
    r = play(words, preload=[A, B, C, SENT], time0=time0, max_cycles=60_000)
    lab = f"wrap({label}, t0={time0})"
    if r.halt is None or r.irq is None:
        return [f"{lab}: HUNG"]
    p = []
    if rel_edges(r.edges, r.t0) != rel_edges(ref.edges, ref.t0):
        p.append(f"{lab}: the edge list differs from the t0=1000 run")
    if r.irq - r.t0 != ref.irq - ref.t0:
        p.append(f"{lab}: IRQ - t0 = {r.irq - r.t0}, the t0=1000 run {ref.irq - ref.t0}")
    if r.code != 0 or r.late or r.regs[5] != 3:
        p.append(f"{lab}: code {r.code}, LATE {r.late}, r5 {r.regs[5]}")
    return p


def straddle_t0(words, base: int, off: int, k: int = 1) -> int:
    """t0 such that TIME reaches `base` (2**32 or 2**31) `off` cycles after the first deadline of LED k."""
    ref = wrap_reference(words)
    return base + off - (ref.rises[24 * k] - 1)


def sc_straddle(words, base: int, off: int, k: int = 1) -> list[str]:
    return sc_wrap(words, straddle_t0(words, base, off, k), f"base 2^{base.bit_length() - 1}{off:+d} k={k}")


def silence_led(words, J: int, *, time0: int = 1000, jt: int = 1800) -> tuple[Run, int]:
    """LED 0 is out and the CPU blocks in POP for LED 1's word; the host is silent for J cycles (TIME += J), then [B, SENT]."""
    r = play(words, preload=[A], jumps=[(jt, J)], at=[(jt + J + 10, B), (jt + J + 10, SENT)], time0=time0, max_cycles=60_000)
    return r, time0 + jt + J + 10


def jname(J: int) -> str:
    return f"2^32{J - 2**32:+d}" if J > 2**31 + 2**20 else f"2^31{J - 2**31:+d}" if J > 2**30 + 1 else str(J)


def sc_silence(words, J: int, mode: str) -> list[str]:
    """W11 / W12.  mode "quick": a cut, HALT <= 40 cycles after the push (the cursor is still a legal past);
    "cut": a cut, never a wedge (HALT <= 16100 after the push); "accept": the silence is in the alias band, LED 1 is sent."""
    r, push = silence_led(words, J)
    lab = f"silence(J={jname(J)})"
    if mode == "accept":
        p = check_run(r, lab, code=0, r5=2, pixels=[A, B], frames=2)
        if not p and len(rises(r.edges)) != 48:
            p.append(f"{lab}: {len(rises(r.edges))} rises, expected 48")
        return p
    p = check_run(r, lab, code=1, r5=1, pixels=[A])
    if r.irq is not None:
        bound = 40 if mode == "quick" else 16100
        if r.irq - push > bound:
            p.append(f"{lab}: HALT {r.irq - push} cycles after the push, bound {bound}")
    return p


def sc_term_silence(words, J: int) -> list[str]:
    """W11: the terminator after a silence is never a cut and never a wedge."""
    Lf = wrap_reference(words).falls[-1]
    jt = Lf + 40
    r = play(words, preload=[A, B, C], jumps=[(jt, J)], at=[(jt + J + 10, SENT)], max_cycles=60_000)
    lab = f"terminator after silence(J={jname(J)})"
    p = check_run(r, lab, code=0, r5=3, pixels=[A, B, C])
    if r.irq is not None:
        after = r.irq - (r.t0 + jt + J + 10)
        if J == 2**31 - 300:                      # the cursor is still a legal past: the wait is long over, HALT at once
            if after != 20:
                p.append(f"{lab}: HALT {after} cycles after the push, expected 20")
        elif after > 16100:                       # a stale cursor is refreshed: the wait is LATCH from now, never a wedge
            p.append(f"{lab}: HALT {after} cycles after the push, expected <= 16100")
    return p


def restart_machine(words, time0: int = 1000):
    m = new_machine(words, time0=time0)
    m.threads[0].run = True
    return m


def restart_once(m, label: str, pushes, how: str, *, code: int, r5: int, pixels, t0_run: int | None = None) -> list[str]:
    """Push `pushes`, restart thread 0 the way `how` says, run to HALT: (code, r5), the pixels decoded from the write on."""
    push_all(m, pushes, label)
    n0, tw = len(m.pin_log), m.time
    if how == "run":
        m.write_csr(2, 1)
    elif how == "rst0":
        m.write_csr(2, 0x100)
        m.write_csr(2, 1)
    else:                                        # PC0 = 0 while stopped
        m.write_csr(2, 0)
        m.write_csr(4, 0)
        m.write_csr(2, 1)
    if not run_to_halt(m, 60_000):
        return [f"{label}: HUNG after the restart"]
    r = snap(m, tw, n0)
    r.halt = m.time
    p = check_run(r, label, code=code, r5=r5, pixels=pixels, frames=1 if pixels else 0, fast=True)
    rs = rises(r.edges)
    want = (78, 79) if how == "run" else (76, 77)
    if pixels and rs and not want[0] <= rs[0] - tw <= want[1]:
        p.append(f"{label}: first rise {rs[0] - tw} cycles after the write, expected {want}")
    if not pixels and r.edges:
        p.append(f"{label}: an empty frame moved pin 10")
    return p


def sc_restart_chain(words) -> list[str]:
    """W13 (a): one Machine, never reset: a cut, then bare CTRL.run restarts -- (code, r5) = (1,1) (0,1) (0,0) (0,3)."""
    m = restart_machine(words)
    m.push(A)
    step(m, 3000)
    for w in (B, C, SENT):
        m.push(w)
    if not run_to_halt(m, 60_000):
        return ["restart: the first (cut) run HUNG"]
    r1 = snap(m, 1000)
    p = check_run(r1, "restart run 1 (cut)", code=1, r5=1, pixels=[A], fast=True)
    for i, (pushes, r5, pixels) in enumerate([([C, SENT], 1, [C]), ([SENT], 0, []), ([B, A, C, SENT], 3, [B, A, C])], 2):
        p += restart_once(m, f"restart run {i}", pushes, "run", code=0, r5=r5, pixels=pixels)
    return p


def sc_restart_other(words, how: str) -> list[str]:
    """W13 (b), (c): CTRL.rst0 then run, or PC0 = 0 then run, after a clean first frame."""
    m = restart_machine(words)
    for w in (A, SENT):
        m.push(w)
    if not run_to_halt(m, 60_000):
        return ["restart: the first run HUNG"]
    p = check_run(snap(m, 1000), "restart run 1", r5=1, pixels=[A], fast=True)
    return p + restart_once(m, f"restart by {how}", [B, C, SENT], how, code=0, r5=2, pixels=[B, C])


def abort_part1(words):
    """W14, first part: CTRL.rst0 in a pulse leaves POUT[10] high (a thread reset flushes the timed FIFO, not POUT); the
    restart (H2C empty) drives it low at once.  Returns (machine, time of the restart write, problems)."""
    p = []
    m = new_machine(words)
    for w in (0xFFFFFF, SENT):
        m.push(w)
    m.threads[0].run = True
    n = 0
    while not (m.pout & 0x400) and n < 5000:
        m.step_cycle()
        n += 1
    if not (m.pout & 0x400):
        return m, 0, ["abort: the pad never rose"]
    step(m, 10)
    m.write_csr(2, 0x100)                         # CTRL.rst0
    step(m, 50)
    if not (m.pout & 0x400):
        p.append("abort: POUT[10] low 50 cycles after CTRL.rst0 (the hardware fact: a thread reset leaves it high)")
    if m.threads[0].toq:
        p.append("abort: timed FIFO not flushed by CTRL.rst0")
    if m.threads[0].run:
        p.append("abort: run still set after CTRL.rst0")
    m.h2c.clear()
    n0, w = len(m.pin_log), m.time
    m.write_csr(2, 1)
    step(m, 8)
    if m.pout & 0x400:
        p.append("abort: POUT[10] still high 8 cycles after the restart write")
    fl = [t for (t, pn, v) in m.pin_log[n0:] if pn == PIN and v == 0]
    if not fl or not 0 < fl[0] - w <= 8:
        p.append(f"abort: pin-10 fall at {[t - w for t in fl[:1]]} cycles after the restart write, expected <= 8")
    step(m, 40)
    if m.pout & 0x400:
        p.append("abort: POUT[10] high again 48 cycles after the restart write")
    return m, w, p


# ---------------------------------------------------------------------------
# W00 header, code and model API
# ---------------------------------------------------------------------------

def test_w00_model_api():
    """The surface of the peer model this file uses (SPEC section 3): a disagreement is reported here, once."""
    assert tuple(W.VARIANT_KEYS) == ALL7
    assert W.CLK_NS == 20
    for name in ("decode", "predict_kinds", "edges_from_pin_log", "VARIANTS", "KINDS"):
        assert hasattr(W, name), name
    d = W.decode([(10, 1), (28, 0)], W.VARIANTS["WS2812B-V6"], end=100, t_start=0)
    for attr in ("ok", "kinds", "pixels", "margin", "frames", "violations", "stats", "unlatched"):
        assert hasattr(d, attr), attr


def test_w00_header_matches_code():
    # (a) the .equ lines are the rig's constants
    equs = dict(re.findall(r"^\.equ\s+(\w+),\s*([^;\n]*?)\s*(?:;.*)?$", FW_TEXT, re.M))
    want = {"PIN_M": "1<<PIN_UO2", "T0H": T0H, "T1H": T1H, "PER": PER, "LATCH": LATCH, "START": START, "LEAD": LEAD,
            "SPAN": SPAN}
    assert equs == {k: str(v) for k, v in want.items()}, equs
    # (b) the header says the same numbers, once each
    for s in ["T0H = 18 cycles = 360 ns", "low 46 cycles = 920 ns", "T1H = 32 cycles = 640 ns", "low 32 cycles = 640 ns",
              "PER = 64 cycles = 1280 ns", "781.25 kbit/s", "= 1536 cycles = 30.72 us", "LATCH = 16000 cycles (320 us)",
              "16036 / 16050", ">= 16032 cycles (320.6 us)", ">= 37 cycles (740 ns)",
              f"{FIRST_QUEUED}-{FIRST_QUEUED + 1} cycles after CTRL.run when the word was queued before the run or comes",
              f"within {FIRST_HOLD} cycles of it",
              f"{FIRST_LATE[0]}-{FIRST_LATE[1]} cycles after a word that comes {FIRST_HOLD + 1} or more cycles after the run",
              "T0H 360, T0L 900, T1H 780, T1L 480 ns", "both < 20 us (its Note 3)",
              "within 2.5 us of exactly 2^32 cycles (85.9 s)"]:
        assert HEADER.count(s) == 1, (s, HEADER.count(s))
    # the legacy build is described as an edit of two .equ lines (the assembler's own syntax is `.equ NAME, value`)
    flat = re.sub(r"\s*\n;\s*", " ", HEADER)
    legacy = re.search(r"edit the \.equ lines T1H, (\d+) and PER, (\d+) \(T0H stays (\d+)\)", flat)
    assert legacy, "the header does not say how to build the legacy variant"
    assert {"T1H": int(legacy[1]), "PER": int(legacy[2])} == LEGACY_EQUS and int(legacy[3]) == T0H, legacy.groups()
    assert not re.search(r"\.equ\s+\w+\s+\d", HEADER), "an `.equ NAME value` without the comma does not assemble"
    assert (T0H * 20, (PER - T0H) * 20, T1H * 20, (PER - T1H) * 20, PER * 20) == (360, 920, 640, 640, 1280)
    assert LED == 1536 and LED * 20 == 30720                    # 30.72 us
    # (c) the LEGACY edit assembles (and differs), the file assembles the same through the assembler's file path
    assert LEGACY != SHIPPED and LEGACY_FAST != FAST and FAST != SHIPPED
    assert file_words() == tuple(tasm.assemble_file(FW))
    # (d) the image is 43 words, 172 bytes
    assert len(SHIPPED) == 43 and len(LEGACY) == 43 and len(FAST) == 43


# ---------------------------------------------------------------------------
# W01 .. W06
# ---------------------------------------------------------------------------

POOL = [0x804020, 0x0F0F0F, 0x000000, 0xFFFFFF, 0x000001, 0xA5C3E1, 0x800000]


@by_flip
@pytest.mark.parametrize("n", [1, 2, 3, 5, "seeded8"])
def test_w01_reference_frames(n, flip):
    """N LEDs of the pool (and one seeded 8-LED frame): at most three words and the terminator preloaded, the rest by the
    polling feeder."""
    if n == "seeded8":
        rng = random.Random(5)
        words = [rng.randint(0, 0xFFFFFF) for _ in range(8)]
    else:
        words = POOL[:n]
    seq = words + [SENT]
    r = play(SHIPPED, preload=seq[:4] if len(words) <= 3 else words[:3], feed=seq[4:] if len(words) <= 3 else words[3:] + [SENT],
             feed_period=300, flip=flip, max_cycles=80_000)
    assert_clean(check_run(r, f"w01 n={n}", r5=len(words), pixels=words))


def test_w02_word_format():
    # (a) bit i of a word is wire position i (24 one-hot words in one frame); (b) bits 31:24 are ignored, white is
    # 0x00FFFFFF and an LED, 0xFFFFFFFE is an LED, black is an LED
    for name, ws, px in (("one-hot", ONE_HOT, ONE_HOT), ("format", FORMAT_WORDS, FORMAT_PIXELS)):
        seq = ws + [SENT]
        r = play(FAST, preload=seq[:4], feed=seq[4:], feed_period=300, max_cycles=80_000)
        assert_clean(check_run(r, f"w02 {name}", r5=len(ws), pixels=px, fast=True))
    # (c) an empty frame: no edge, only the wait; HALT 16080 + s after the run (SHIPPED, x4)
    for time0, flip in COMBOS:
        r = play(SHIPPED, preload=[SENT], time0=time0, flip=flip, max_cycles=60_000, tail=100)
        lab = f"w02 empty (t0={time0}, s={s_of(flip)})"
        assert_clean(check_run(r, lab, r5=0, pixels=[], frames=0))
        assert r.edges == [], lab
        assert r.halt - r.t0 == EMPTY_HALT + s_of(flip) and r.irq - r.t0 == EMPTY_HALT + s_of(flip), \
            (lab, r.halt - r.t0, r.irq - r.t0)
    # (d) words after the terminator belong to the next frame: they stay in H2C
    r = play(SHIPPED, preload=[A, SENT, B], max_cycles=60_000)
    assert_clean(check_run(r, "w02 words after the terminator", r5=1, pixels=[A], h2c_left=1))
    assert r.m.h2c == [B]


@x4
def test_w03_exact_waveform(time0, flip):
    assert_clean(sc_widths(SHIPPED, time0, flip))


def test_w04_datasheet_matrix_default():
    assert_clean(sc_matrix(SHIPPED))


@x4
@pytest.mark.parametrize("last", [0, 1])
def test_w05_latch_exact(time0, flip, last):
    assert_clean(sc_latch(SHIPPED, time0, flip, last))


W06_D = [0, 1, 7, 9, 10, 11, 12, 24, 100, 5000, 7507, 20000]


@by_flip
@pytest.mark.parametrize("d", W06_D)
def test_w06_first_word_free(d, flip):
    assert_clean(sc_first(FAST, d, flip))


# ---------------------------------------------------------------------------
# W07 .. W09 the feed rule, the cut, the late terminator
# ---------------------------------------------------------------------------

@x4
def test_w07_lead_boundary_k1(time0, flip):
    assert_clean(sc_lead_k1(FAST, time0, flip))


@x4
def test_w07_lead_boundary_k2(time0, flip):
    assert_clean(sc_lead_k2(FAST, time0, flip))


@by_flip
def test_w07_lead_boundary_legacy(flip):
    """The LEGACY build has the same boundary: 37 | 36 cycles (k = 1)."""
    assert_clean(sc_lead_k1(LEGACY_FAST, 1000, flip, es=(38, 37, 36, 35), claimed=CLAIMED_LEGACY))


@by_flip
@pytest.mark.parametrize("L", [0, 7500, 15000, 16000, 20000])
def test_w08_cut_contract(L, flip):
    assert_clean(sc_cut(SHIPPED, L, flip))


@pytest.mark.parametrize("X", [0, 100, 5000, 40000, 100000])
def test_w09_late_terminator(X):
    assert_clean(sc_late_terminator(SHIPPED, X))


# ---------------------------------------------------------------------------
# W10 .. W12 TIME
# ---------------------------------------------------------------------------

W10_T0 = [2**32 - 2000, 2**32 - 100, 2**31 - 2000, 2**31 - 100]
W10_STRADDLE = [(base, off) for base in (2**32, 2**31) for off in (-20, 0, 20, 40, 60, 100)]


@pytest.mark.parametrize("base,off", [("start", t) for t in W10_T0] + [(b, o) for b, o in W10_STRADDLE],
                         ids=[f"start-{jname(t) if t > 2**31 + 2**20 else f'2^31{t - 2**31:+d}'}" for t in W10_T0]
                         + [f"straddle-2^{b.bit_length() - 1}{o:+d}" for b, o in W10_STRADDLE])
def test_w10_time_wrap(base, off):
    """(a) a run starting near 2**32 / 2**31 is the run from 1000, edge for edge.  (b) TIME wraps (2**32) or crosses 2**31
    `off` cycles after LED 1's first deadline: a wrap 0..44 cycles before the deadline puts the check and the deadline on
    different sides of it."""
    assert_clean(sc_wrap(SHIPPED, off, "start") if base == "start" else sc_straddle(SHIPPED, base, off))


W11_QUICK = [2**16 - 1, 2**30, 2**31 - 300]
W11_CUT = [2**31 - 100, 2**31 - 1, 2**31, 2**31 + 1, 2**31 + 100, 2**31 + 5000, 2**32 - 70000, 2**32 - 363, 2**32 - 234,
           2**32 - 100]
W11_TERM = [2**31 - 300, 2**31 + 100, 2**32 - 100]


W11_CASES = [(J, "quick") for J in W11_QUICK] + [(J, "cut") for J in W11_CUT] + [(J, "terminator") for J in W11_TERM]


@pytest.mark.parametrize("J,mode", W11_CASES, ids=[f"{m}-{jname(J)}" for J, m in W11_CASES])
def test_w11_silence(J, mode):
    """A host silent for J cycles while the CPU waits for LED 1's word: a cut (code 1, r5 1) and a HALT within 40 (cursor
    still a legal past) or 16100 (a stale cursor is refreshed: the wait is LATCH from now) cycles of the word, never a wedge.
    A silence before the terminator ends the frame normally (code 0, r5 3), also without a wedge."""
    assert_clean(sc_term_silence(SHIPPED, J) if mode == "terminator" else sc_silence(SHIPPED, J, mode))


@pytest.mark.parametrize("J,mode", [(2**32 - 363, "cut"), (2**32 - 362, "accept"), (2**32 - 235, "accept"), (2**32 - 234, "cut")],
                         ids=["2^32-363", "2^32-362", "2^32-235", "2^32-234"])
def test_w12_alias_band_edges(J, mode):
    """The silences 2**32 - 362 .. 2**32 - 235 (128 = SPAN consecutive values) look like no silence: LED 1 is sent after an
    85.9 s low (the documented hole of the single time base); one more on either side is a cut."""
    assert_clean(sc_silence(SHIPPED, J, mode))


# ---------------------------------------------------------------------------
# W13 .. W14 restart and abort
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["bare-run-chain", "rst0", "pc0"])
def test_w13_restart_flows(how):
    """(a) one Machine, never reset: a cut, then bare CTRL.run restarts -- the pending frame is sent each time and
    r5 / r7 start from zero (78-79 cycles from the write to the first rise); (b) CTRL.rst0 then run; (c) PC0 = 0 then run
    (76-77 cycles)."""
    assert_clean(sc_restart_chain(FAST) if how == "bare-run-chain" else sc_restart_other(FAST, how))


def test_w14_abort_pad():
    m, w, p = abort_part1(SHIPPED)
    assert_clean(p)
    # the host rule of the header: restart with H2C empty, wait > 300 us, then push -> a clean second frame
    step(m, 16100)
    for x in (A, SENT):
        assert m.push(x)
    assert run_to_halt(m, 60_000), "HUNG after the push"
    r = snap(m, 1000)
    assert r.code == 0 and not r.late and m.pout == 0, hex(m.pout)
    assert r.pout_seen & ~0x400 == 0, hex(r.pout_seen)                      # nothing but pin 10, aborted pulse included
    d = dec(r, "WS2812B-V6")
    assert [(len(f.bits), f.partial, f.latched) for f in d.frames] == [(1, 1, True), (24, 0, True)], \
        [(len(f.bits), f.partial, f.latched) for f in d.frames]
    assert d.kinds() == ["HIGH_ABOVE", "PARTIAL_PIXEL"], d.kinds()
    assert d.frames[1].words == [A]
    assert d.frames[1].lead_low_ns > 300_000, d.frames[1].lead_low_ns
    print(f"W14: restart write at t0+{w - 1000}, lead low before the clean frame {d.frames[1].lead_low_ns} ns")


# ---------------------------------------------------------------------------
# W15 .. W19
# ---------------------------------------------------------------------------

P1_TEXT = """
t1:     li      r1, 0x1234
loop:   sw      r1, [r0 + 0xF00]
        lw      r2, [r0 + 0xF00]
        setp    0x0800
        clrp    0x0800
        rdtime  r3
        addi    r3, r3, 40
        setpt   r3, 0x1000
        addi    r3, r3, 10
        clrpt   r3, 0x1000
        b       loop
"""
P_PINS_TEXT = """
loop:   setp    0x0800
        setp    0x1000
        clrp    0x0800
        clrp    0x1000
        b       loop
"""
P_MEM_TEXT = """
        li      r1, 0x1234
loop:   sw      r1, [r0 + 0xF00]
        lw      r2, [r0 + 0xF00]
        sb      r1, [r0 + 0xF04]
        lb      r3, [r0 + 0xF04]
        sw      r2, [r0 + 0xF08]
        lw      r3, [r0 + 0xF08]
        addi    r1, r1, 1
        b       loop
"""
P_SIG_TEXT = """
loop:   sigset  4
        waitsigc 4
        sigset  8
        waitsigc 8
        b       loop
"""


@lru_cache(maxsize=None)
def thread1_words(text: str) -> tuple[int, ...]:
    return tuple(tasm.assemble(text, include_base=REPO_ROOT, source_name="<thread1>"))


def sc_neighbour(words, program: str, other) -> list[str]:
    """Thread 1 runs `program` beside the driver: pin 10 and the HALT time are the solo run's."""
    pre = [A, B, C, SENT]
    solo = play(words, preload=pre, max_cycles=80_000)
    nb = play(words, preload=pre, thread1=thread1_words(program), max_cycles=80_000)
    p = check_run(nb, "neighbour", r5=3, pixels=[A, B, C], other=other, fast=words is FAST)
    if solo.edges != nb.edges:
        p.append("neighbour: pin-10 edges differ from the solo run")
    if solo.irq != nb.irq:
        p.append(f"neighbour: IRQ at {nb.irq - nb.t0}, the solo run {solo.irq - solo.t0}")
    return p


def test_w15_neighbour_thread():
    assert_clean(sc_neighbour(FAST, P1_TEXT, {11, 12}))


def test_w16_h2c_overflow():
    """H2C holds 4 words; the 5th of a burst is dropped (STATUS.h2c_ovf, sticky until read).  Without the terminator the
    thread sends the 4 LEDs and waits in POP with the pad low; the terminator then ends the frame normally."""
    D, E = 0x123456, 0xFEDCBA
    m = new_machine(SHIPPED)
    ok = [m.push(x) for x in (A, B, C, D, E, SENT)]
    assert ok == [True, True, True, True, False, False], ok
    s1, s2 = m.read_csr(3), m.read_csr(3)
    assert s1 >> 11 & 1 == 1 and s1 >> 4 & 7 == 4, hex(s1)
    assert s2 >> 11 & 1 == 0, hex(s2)
    m.threads[0].run = True
    step(m, 60_000)
    assert not m.threads[0].halted and not (m.pout & 0x400) and not m.h2c
    assert sum(1 for (t, pn, v) in m.pin_log if pn == PIN and v == 1) == 96
    m.push(SENT)
    assert run_to_halt(m, 60_000), "HUNG after the terminator"
    r = snap(m, 1000)
    assert_clean(check_run(r, "w16", r5=4, pixels=[A, B, C, D]))


@lru_cache(maxsize=None)
def sustained_pool() -> tuple[int, ...]:
    rng = random.Random(9)
    return tuple(rng.getrandbits(24) for _ in range(70))


def sustained(H: int, q: int, flip: bool = False, time0: int = 1000):
    """70 words fed by a host that tops H2C up whenever it has room but never more often than every H cycles (q words
    preloaded).  Returns (run, predicted cut index or None): the first j >= 1 whose word arrives later than R_j - 37."""
    seq = list(sustained_pool()) + [SENT]
    r = play(FAST, preload=seq[:q], feed=seq[q:], feed_gap=H, time0=time0, flip=flip, max_cycles=600_000)
    assert r.halt is not None and len(r.pushes) == len(seq), (H, q, len(r.pushes), r.halt)
    R0 = r.edges[0][0]
    jstar = next((j for j in range(1, len(seq) - 1) if r.pushes[j] > R0 + LED * j - FEED), None)
    return r, jstar


def sustained_problems(r: Run, jstar, label: str) -> list[str]:
    pool = list(sustained_pool())
    if jstar is None:
        return check_run(r, label, r5=70, pixels=pool, fast=True)
    return check_run(r, label, code=1, r5=jstar, pixels=pool[:jstar], fast=True)


@pytest.mark.parametrize("H,jstar", [(1536, None), (1700, 42)])
def test_w17_sustained_feed(H, jstar):
    """One word per 1536 cycles is exactly the wire's rate: a host at H = 1536 is clean, one at H = 1700 loses the frame from
    LED 42 on (the prediction is the feed rule of N05, applied to the host's own push times)."""
    r, pred = sustained(H, 4)
    assert pred == jstar, f"predicted cut index {pred}, documented {jstar}"
    assert_clean(sustained_problems(r, pred, f"w17 H={H}"))


@by_flip
@pytest.mark.parametrize("n,last", [(1, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1), (8, 0), (8, 1)])
def test_w18_frame_law(n, last, flip):
    """IRQ - first rise = 1536 N + 16004, whatever the pixels (N = 8 with LATCH 3000: 1536 N + 3004)."""
    words = [0x123450 | last] * n
    seq = words + [SENT]
    build = SHIPPED if n <= 3 else FAST
    r = play(build, preload=seq[:4] if n <= 3 else seq[:3], feed=seq[3:] if n > 3 else None, feed_period=300, flip=flip,
             max_cycles=200_000)
    assert_clean(check_run(r, f"w18 n={n}", r5=n, pixels=words, fast=n > 3))
    lat = LATCH if n <= 3 else FAST_EQUS["LATCH"]
    assert r.irq - r.edges[0][0] == LED * n + lat + 4, (r.irq - r.edges[0][0], LED * n + lat + 4)


@by_flip
def test_w19_legacy_build(flip):
    """The second build (T1H 39, PER 63): 360 / 780 ns highs, 900 / 480 ns lows, 1260 ns bit; meets WS2812, WS2812B, the
    0.35 / 0.9 table and SK6812 with >= 20 ns, and exactly these violations of the others."""
    s = s_of(flip)
    r = play(LEGACY, preload=MATRIX_PRE, at=[(100, MATRIX_AT[0]), (100, SENT)], flip=flip, max_cycles=60_000)
    assert_clean(check_run(r, "w19", r5=4, claimed=()))
    for v in ALL7:
        d = dec(r, v)
        assert d.kinds() == KINDS_LEGACY[v], (v, d.kinds())
        assert d.frames and all(f.latched for f in d.frames), v
        if v in CLAIMED_LEGACY:
            for par in PARAMS:
                mg = d.margin(par)
                assert mg is None or mg >= MARGIN_NS, (v, par, mg)
            for par, ns in {"T0H": 360, "T0L": 900, "T1H": 780, "T1L": 480, "TCYC": 1260}.items():
                st = d.stats[par]
                assert st[0] == st[1] == ns, (v, par, st)
    rs = rises(r.edges)
    assert all(b - a == 63 for a, b in zip(rs, rs[1:])), "rise-to-rise != 63"
    assert rs[0] - r.t0 == FIRST_QUEUED + s
    # IRQ - last fall: 16049 (last bit 0) / 16028 (last bit 1); the frame law 1512 N + 16004
    for words, low in (([0x0F0F0F, 0xF0F0F0, 0x000001, 0xFFFFFE], 16049), ([0x0F0F0F, 0xF0F0F0, 0xFFFFFE, 0x000001], 16028)):
        q = play(LEGACY, preload=words[:3], at=[(100, words[3]), (100, SENT)], flip=flip, max_cycles=60_000)
        assert_clean(check_run(q, "w19 latch", r5=4, pixels=words, claimed=CLAIMED_LEGACY))
        assert q.irq - q.edges[-1][0] == low, (q.irq - q.edges[-1][0], low)
        assert q.irq - q.edges[0][0] == 63 * 24 * 4 + 16004, q.irq - q.edges[0][0]


def never_late_named_runs():
    """LATE (STATUS.late0) is never set by a timely run, nor by a cut: every run of this file asserts it clear; these are
    the boundary runs of W07 and the cut runs of W08, named."""
    for e in (38, 37, 36, 35):
        ref = reference(FAST, (A, B, SENT))
        r = play(FAST, preload=[A], at=[(ref.rises[24] - e, B), (ref.rises[24] - e, SENT)], max_cycles=60_000)
        assert r.halt is not None and not r.late, f"W07 boundary run R1-{e}: LATE {r.late}"
    ref = reference(SHIPPED, (A, B, SENT))
    for L in (0, 7500, 15000, 16000, 20000):
        r = play(SHIPPED, preload=[A], at=[(ref.rises[24] + L, x) for x in (B, C, SENT)], max_cycles=200_000)
        assert r.halt is not None and not r.late, f"W08 cut run L={L}: LATE {r.late}"


@pytest.mark.parametrize("lead,late_free", [("named", True), (15, True), (16, True), (14, False), (8, False)],
                         ids=["boundary-and-cut-runs", "LEAD15", "LEAD16", "LEAD14", "LEAD8"])
def test_w20_never_late(lead, late_free):
    """The limit of the "never LATE" claim: with LEAD 15 or 16 no arrival R1 - e (e in 0..80) sets LATE, with LEAD 14 or 8
    some do (the shipped 32 leaves 16 cycles over what the first SETPT needs)."""
    if lead == "named":
        return never_late_named_runs()
    words = patched({**FAST_EQUS, "LEAD": lead})
    ref = reference(words, (A, B, SENT))
    R1 = ref.rises[24]
    lates = []
    for e in range(0, 81):
        r = play(words, preload=[A], at=[(R1 - e, B), (R1 - e, SENT)], max_cycles=30_000)
        assert r.halt is not None, f"LEAD {lead}, R1-{e}: HUNG"
        if r.late:
            lates.append(e)
            if not late_free:
                break
    if late_free:
        assert not lates, f"LEAD {lead}: LATE set for arrivals R1-e, e in {lates[:8]}"
    else:
        assert lates, f"LEAD {lead}: no arrival in R1-0 .. R1-80 sets LATE (the claim's limit moved)"


# ---------------------------------------------------------------------------
# k00 .. k02: the mutants of the firmware, each killed by a designated check
# ---------------------------------------------------------------------------

def k_ref(build):
    return sc_ref(build(False))


def k_widths(build):
    w = build(False)
    return sc_widths(w, 1000, False) + sc_widths(w, 1001, False)


def k_matrix(build):
    return sc_matrix(build(False))


def k_order(build):
    return sc_order(build(True))


def k_latch(build):
    w = build(False)
    return [x for t0 in (1000, 1001) for last in (0, 1) for x in sc_latch(w, t0, False, last)]


def k_first(build):
    w = build(True)
    return [x for d in (0, 100, 5000, 20000) for flip in (False, True) for x in sc_first(w, d, flip)]


def k_lead(build):
    w = build(True)
    p = [x for t0, flip in COMBOS for x in sc_lead_k1(w, t0, flip, es=(38, 37, 36, 35))]
    return p + sc_lead_k2(w)


def k_cut(build):
    w = build(False)
    return sc_cut(w, 7500) + sc_late_terminator(w, 40000)


def k_time(build):
    w = build(False)
    p = [x for t0 in W10_T0 for x in sc_wrap(w, t0, "start")]
    p += [x for base in (2**32, 2**31) for off in (-20, 0, 20, 40, 60, 80, 100) for x in sc_straddle(w, base, off)]
    p += sc_silence(w, 2**31 - 300, "quick")
    p += [x for J in (2**31 - 100, 2**31 + 100, 2**32 - 70000, 2**32 - 363, 2**32 - 234) for x in sc_silence(w, J, "cut")]
    p += [x for J in (2**32 - 362, 2**32 - 235) for x in sc_silence(w, J, "accept")]
    return p + [x for J in W11_TERM for x in sc_term_silence(w, J)]


def k_restart(build):
    return sc_restart_chain(build(True))


def k_abort(build):
    return abort_part1(build(True))[2]


FAST_KILLERS = frozenset({"order", "first", "lead", "restart", "abort"})
KILLER_FUNCS = {"ref": k_ref, "widths": k_widths, "matrix": k_matrix, "order": k_order, "latch": k_latch, "first": k_first,
                "lead": k_lead, "cut": k_cut, "time": k_time, "restart": k_restart, "abort": k_abort}


def _guard(fn):
    """A killer that raises (a mutant may break the check itself, or hang it) has found one problem."""
    def run(build):
        try:
            return list(fn(build))
        except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
            return [f"{type(e).__name__}: {str(e)[:160]}"]
    return run


KILLERS = {name: _guard(fn) for name, fn in KILLER_FUNCS.items()}

CHK = ("        sub     r2, r3, r2             ; cycles from now to this LED's first deadline\n"
       "        addi    r2, r2, -LEAD          ; ... minus what the first SETPT needs (16 cycles) with 16 to spare\n"
       "        sltiu   r2, r2, SPAN           ; unsigned: 0 <= lead - LEAD < SPAN.  Late (negative) and a cursor from the far\n")
START_LINE = "start:  clrp    PIN_M"
POP_FIRST = ("        pop     r1                     ; the first word: the thread may start before the host has pushed it\n"
             "        rdtime  r3\n")
TERM_LINE = "word:   beq     r1, r6, done           ; terminator before any check: a late terminator is harmless"
CUT_BRANCH = "        beq     r2, r0, cut            ; future/past (a TIME wrap, a 2^31 silence) are both rejected\n"

# (name, .equ replacements, exact-text edits, designated killer)
MUTANTS = [
    # ---- the constants
    ("T0H_19", {"T0H": 19}, [], "widths"),
    ("T0H_17", {"T0H": 17}, [], "widths"),
    ("T0H_21", {"T0H": 21}, [], "matrix"),
    ("T1H_31", {"T1H": 31}, [], "widths"),
    ("T1H_33", {"T1H": 33}, [], "widths"),
    ("T1H_28", {"T1H": 28}, [], "matrix"),
    ("T1H_36", {"T1H": 36}, [], "matrix"),
    ("PER_63", {"PER": 63}, [], "widths"),
    ("PER_65", {"PER": 65}, [], "widths"),
    ("PER_62", {"PER": 62}, [], "matrix"),
    ("PER_70", {"PER": 70}, [], "matrix"),
    ("LATCH_15998", {"LATCH": 15998}, [], "latch"),
    ("LATCH_16002", {"LATCH": 16002}, [], "latch"),
    ("LATCH_15000", {"LATCH": 15000}, [], "latch"),
    ("LATCH_13000", {"LATCH": 13000}, [], "latch"),
    ("LATCH_2400", {"LATCH": 2400}, [], "latch"),
    ("START_16", {"START": 16}, [], "ref"),
    ("START_65", {"START": 65}, [], "first"),
    ("START_100", {"START": 100}, [], "first"),
    ("LEAD_0", {"LEAD": 0}, [], "lead"),
    ("LEAD_8", {"LEAD": 8}, [], "lead"),
    ("LEAD_16", {"LEAD": 16}, [], "lead"),
    ("LEAD_30", {"LEAD": 30}, [], "lead"),
    ("LEAD_34", {"LEAD": 34}, [], "lead"),
    ("LEAD_64", {"LEAD": 64}, [], "lead"),
    ("SPAN_32", {"SPAN": 32}, [], "ref"),
    ("SPAN_126", {"SPAN": 126}, [], "time"),
    ("SPAN_130", {"SPAN": 130}, [], "time"),
    ("SPAN_32000", {"SPAN": 32000}, [], "time"),
    # ---- start and initialisation
    ("clrp_removed", {}, [(START_LINE, "start:  nop")], "abort"),
    ("setp_at_start", {}, [(START_LINE, "start:  setp    PIN_M")], "ref"),
    ("r5_not_cleared", {}, [("        li      r5, 0\n", "")], "restart"),
    ("r7_not_cleared", {}, [("        li      r7, 0\n", "")], "restart"),
    ("sentinel_zero", {}, [("        li      r6, -1\n", "        li      r6, 0\n")], "ref"),
    ("sentinel_m2", {}, [("        li      r6, -1\n", "        li      r6, -2\n")], "ref"),
    ("rdtime_before_pop", {}, [(POP_FIRST, "        rdtime  r3\n        pop     r1\n")], "first"),
    ("start_cursor_zero", {}, [("        rdtime  r3\n        addi    r3, r3, START", "        mov     r3, r0\n        addi    r3, r3, START")], "ref"),
    ("start_no_offset", {}, [("        addi    r3, r3, START          ; first deadline: taken after the word arrived, so it is never late\n", "")], "first"),
    # ---- the LED check
    ("check_branch_inverted", {}, [("        beq     r2, r0, cut", "        bne     r2, r0, cut")], "ref"),
    ("check_removed", {}, [("        beq     r2, r0, cut", "        nop")], "lead"),
    ("check_sub_reversed", {}, [("        sub     r2, r3, r2             ; cycles from now", "        sub     r2, r2, r3             ; cycles from now")], "ref"),
    ("check_lead_not_subtracted", {}, [("        addi    r2, r2, -LEAD", "        nop")], "lead"),
    ("check_signed", {}, [("        sltiu   r2, r2, SPAN", "        slti    r2, r2, SPAN")], "lead"),
    ("check_absolute_unsigned", {}, [(CHK, "        addi    r2, r2, LEAD\n        sltu    r2, r2, r3\n")], "time"),
    ("check_absolute_signed", {}, [(CHK, "        addi    r2, r2, LEAD\n        slt     r2, r2, r3\n")], "time"),
    ("check_reads_no_time", {}, [("word:   beq     r1, r6, done           ; terminator before any check: a late terminator is harmless\n        rdtime  r2\n",
                                  "word:   beq     r1, r6, done           ; terminator before any check: a late terminator is harmless\n        mov     r2, r0\n")], "ref"),
    ("terminator_after_check", {}, [(TERM_LINE, "word:   nop"), (CUT_BRANCH, CUT_BRANCH + "        beq     r1, r6, done\n")], "cut"),
    # ---- the cut path
    ("cut_not_flagged", {}, [("cut:    li      r7, 1", "cut:    li      r7, 0")], "cut"),
    ("cut_drain_removed", {}, [("drain:  pop     r1                     ; consume the rest of the frame\n        bne     r1, r6, drain\n", "")], "cut"),
    ("cut_drain_inverted", {}, [("        bne     r1, r6, drain", "        beq     r1, r6, drain")], "cut"),
    ("cut_drain_one_word", {}, [("        bne     r1, r6, drain", "        nop")], "cut"),
    # ---- the word format
    ("shift_8_to_7", {}, [("slli    r1, r1, 8 ", "slli    r1, r1, 7 ")], "order"),
    ("shift_8_to_9", {}, [("slli    r1, r1, 8 ", "slli    r1, r1, 9 ")], "order"),
    ("shift_8_removed", {}, [("        slli    r1, r1, 8              ; bit 23 -> bit 31\n", "")], "order"),
    ("bits_23", {}, [("        li      r2, 24\n", "        li      r2, 23\n")], "ref"),
    ("bits_25", {}, [("        li      r2, 24\n", "        li      r2, 25\n")], "ref"),
    ("test_bit_30", {}, [("bbs     r1, 31, one", "bbs     r1, 30, one")], "order"),
    ("test_bit_inverted", {}, [("bbs     r1, 31, one", "bbc     r1, 31, one")], "ref"),
    ("next_bit_shift_2", {}, [("        slli    r1, r1, 1\n", "        slli    r1, r1, 2\n")], "order"),
    ("next_bit_removed", {}, [("        slli    r1, r1, 1\n", "")], "order"),
    ("next_bit_right", {}, [("        slli    r1, r1, 1\n", "        srli    r1, r1, 1\n")], "order"),
    # ---- the pulse
    ("zero_uses_t1h", {}, [("        addi    r4, r3, T0H", "        addi    r4, r3, T1H")], "ref"),
    ("one_uses_t0h", {}, [("one:    addi    r4, r3, T1H", "one:    addi    r4, r3, T0H")], "ref"),
    ("zero_falls_into_one", {}, [("        b       fall\n", "")], "ref"),
    ("fall_at_cursor", {}, [("fall:   clrpt   r4, PIN_M", "fall:   clrpt   r3, PIN_M")], "ref"),
    ("fall_is_set", {}, [("fall:   clrpt   r4, PIN_M", "fall:   setpt   r4, PIN_M")], "ref"),
    ("rise_is_clear", {}, [("bit:    setpt   r3, PIN_M", "bit:    clrpt   r3, PIN_M")], "ref"),
    ("cursor_not_advanced", {}, [("        addi    r3, r3, PER\n", "")], "ref"),
    ("pin_uo3", {}, [(".equ PIN_M, 1<<PIN_UO2", ".equ PIN_M, 1<<PIN_UO3")], "ref"),
    ("pin_two", {}, [(".equ PIN_M, 1<<PIN_UO2", ".equ PIN_M, (1<<PIN_UO2)|(1<<PIN_UO3)")], "ref"),
    ("count_removed", {}, [("        addi    r5, r5, 1\n", "")], "ref"),
    ("next_led_reuses_word", {}, [("        b       led\ncut:", "        b       word\ncut:")], "ref"),
    # ---- the end
    ("done_keep_always", {}, [("        bnz     r2, keep", "        b       keep")], "time"),
    ("done_refresh_always", {}, [("        bnz     r2, keep", "        nop")], "cut"),
    ("done_unsigned", {}, [("        slti    r2, r2, SPAN", "        sltiu   r2, r2, SPAN")], "cut"),
    ("done_reads_no_time", {}, [("done:   rdtime  r2\n", "done:   mov     r2, r0\n")], "time"),
    ("latch_add_removed", {}, [("keep:   addi    r3, r3, LATCH          ; low >= LATCH after the last fall: > every printed reset time\n", "keep:   nop\n")], "latch"),
    ("latch_wait_removed", {}, [("        waitt   r3, 0\n", "")], "latch"),
    ("halt_code_ignored", {}, [("        bnz     r7, bad", "        nop")], "cut"),
    ("halt0_is_3", {}, [("        halt    0", "        halt    3")], "ref"),
    ("halt1_is_2", {}, [("bad:    halt    1", "bad:    halt    2")], "cut"),
    ("restart_jump_missing_0", {}, [("        halt    0\n        b       start\n", "        halt    0\n")], "restart"),
    ("restart_jump_missing_1", {}, [("bad:    halt    1\n        b       start", "bad:    halt    1")], "restart"),
    ("restart_skips_init", {}, [("        halt    0\n        b       start\n", "        halt    0\n        b       led\n")], "restart"),
    # ---- added after the review: a pad-mask bit on a pin with no output enable leaves no pin_log event; only POUT shows it
    ("pin_uio0", {}, [(".equ PIN_M, 1<<PIN_UO2", ".equ PIN_M, (1<<PIN_UO2)|(1<<PIN_UIO0)")], "ref"),
]
NAMES = [m[0] for m in MUTANTS]
MUTANT_ROWS = {m[0]: m for m in MUTANTS}
DISTRIBUTION = {"abort": 1, "cut": 9, "first": 4, "latch": 7, "lead": 9, "matrix": 5, "order": 7, "ref": 25, "restart": 5,
                "time": 7, "widths": 6}
# Considered and NOT rows, recorded, not hidden, and CHECKED (k03):
#   EQUIVALENT  behaves exactly as the shipped firmware: every killer finds nothing.
#     LEAD 31: a lead is always even (RDTIME values share the thread's slot parity; START and PER are even), so an odd LEAD
#       accepts the same leads as the even value above it (32 here).  SPAN 127: x = lead - LEAD is even in every reachable
#       state, so SPAN 127 = SPAN 128.  LATCH 15999: WAITT retries once per slot, so a target one cycle early completes on the
#       same slot as the target itself.  `li r7, 1` -> `li r7, 2`: r7 is only tested for non-zero.
#   BEHAVES_AS  the same reasoning makes the odd value behave as its EVEN NEIGHBOUR, which is itself a mutant, so it is killed:
#     LEAD 33 as LEAD 34 (a row), LEAD 15 as LEAD 16 (a row), LEAD 17 as LEAD 18 (not a row, killed too), SPAN 129 as SPAN 130
#     (a row).  The rows 30 / 34 / 16 / 8 / 0 / 64 and 126 / 130 pin the boundaries; the killer named here must find a problem.
EQUIVALENT = [
    ("LEAD_31", {"LEAD": 31}, []), ("SPAN_127", {"SPAN": 127}, []), ("LATCH_15999", {"LATCH": 15999}, []),
    ("r7_is_2", {}, [("cut:    li      r7, 1", "cut:    li      r7, 2")]),
]
BEHAVES_AS = [   # (name, equs, edits, the even neighbour: its name and .equ values, the killer that kills both)
    ("LEAD_33", {"LEAD": 33}, [], ("LEAD_34", {"LEAD": 34}), "lead"),
    ("LEAD_15", {"LEAD": 15}, [], ("LEAD_16", {"LEAD": 16}), "lead"),
    ("LEAD_17", {"LEAD": 17}, [], ("LEAD_18", {"LEAD": 18}), "lead"),
    ("SPAN_129", {"SPAN": 129}, [], ("SPAN_130", {"SPAN": 130}), "time"),
]
EQUIVALENTS = [(n, e, d) for n, e, d in EQUIVALENT] + [(n, e, d) for n, e, d, _, _ in BEHAVES_AS]


def mutant_build(row):
    """build(fast) -> the word tuple of the mutant; fast merges the FAST latch unless the row sets its own LATCH."""
    _, equs, edits, _ = row

    def build(fast: bool):
        e = dict(equs)
        if fast and "LATCH" not in e:
            e["LATCH"] = FAST_EQUS["LATCH"]
        return patched(e, edits)
    return build


def mutant_words(name: str):
    row = MUTANT_ROWS[name]
    return mutant_build(row)(row[3] in FAST_KILLERS)


def firmware_build(fast: bool):
    return FAST if fast else SHIPPED


def test_k00_every_mutant_builds_and_differs():
    assert len(MUTANTS) == 85 and len(set(NAMES)) == 85
    assert Counter(m[3] for m in MUTANTS) == DISTRIBUTION
    seen = {}
    for row in MUTANTS:
        name, equs, edits, killer = row
        assert killer in KILLERS, (name, killer)
        w = mutant_words(name)
        assert w != SHIPPED and w != FAST, f"{name} assembles to the firmware itself"
        assert w not in seen, f"{name} is the same program as {seen.get(w)}"
        seen[w] = name
    for name, equs, edits in EQUIVALENTS:                       # recorded, not rows: they assemble, differ from the firmware
        w = patched(equs, edits)
        assert w != SHIPPED and not any(r[1] == equs and r[2] == edits for r in MUTANTS), name
    for name, equs, edits, (neighbour, n_equs), killer in BEHAVES_AS:       # the even neighbour is a row (or a killed mutant)
        assert killer in KILLERS, name
        if neighbour in MUTANT_ROWS:
            assert MUTANT_ROWS[neighbour][1] == n_equs and MUTANT_ROWS[neighbour][3] == killer, (name, neighbour)
        else:
            assert neighbour == "LEAD_18", f"{name}: the neighbour {neighbour} is neither a row nor the known non-row"


@pytest.mark.parametrize("killer", sorted(KILLERS))
def test_k01_unmutated_firmware_passes_every_killer(killer):
    probs = KILLERS[killer](firmware_build)
    assert probs == [], probs[:5]


@pytest.mark.parametrize("name", NAMES)
def test_k02_mutant_is_killed(name):
    row = MUTANT_ROWS[name]
    probs = KILLERS[row[3]](mutant_build(row))
    print(f"k02 {name}: {row[3]} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
    assert probs, f"{name} survives its designated killer {row[3]}"


@pytest.mark.parametrize("name", [e[0] for e in EQUIVALENT])
def test_k03_equivalent_survives_every_killer(name):
    """The 'equivalent' label of 6.4 is a claim: no killer may find a problem in these builds (they are the shipped firmware's
    behaviour, so a killer that fires here is either broken or the label is wrong)."""
    row = next(e for e in EQUIVALENT if e[0] == name)
    build = mutant_build((row[0], row[1], row[2], None))
    found = {k: probs[0] for k, f in KILLERS.items() if (probs := f(build))}
    assert not found, f"{name} is not equivalent: {found}"


@pytest.mark.parametrize("name", [e[0] for e in BEHAVES_AS])
def test_k03_even_neighbour_is_killed(name):
    """An odd LEAD / SPAN behaves as its even neighbour: the killer that kills the neighbour kills it too (so the odd value
    needs no row of its own)."""
    _, equs, edits, (neighbour, n_equs), killer = next(e for e in BEHAVES_AS if e[0] == name)
    assert KILLERS[killer](mutant_build((neighbour, n_equs, [], None))), f"the neighbour {neighbour} survives {killer}"
    assert KILLERS[killer](mutant_build((name, equs, edits, None))), f"{name} survives the killer {killer} that kills {neighbour}"


# ---------------------------------------------------------------------------
# Slow sweeps (S01 .. S13): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow.  The cases above run on every push.
# ---------------------------------------------------------------------------

def ramp(channel: str) -> list[int]:
    """256 LEDs: the named channel counts 0..255, the next one counts down, the third is i ^ 0x55 (G = bits 23:16, R = 15:8, B = 7:0)."""
    shift = {"G": 16, "R": 8, "B": 0}
    order = {"G": ("G", "R", "B"), "R": ("R", "B", "G"), "B": ("B", "G", "R")}[channel]
    return [(i << shift[order[0]]) | ((255 - i) << shift[order[1]]) | ((i ^ 0x55) << shift[order[2]]) for i in range(256)]


@pytest.mark.slow
@pytest.mark.parametrize("channel", ["G", "R", "B"])
def test_s01_ramps(channel):
    """A 256-LED frame in which each of the three channels counts 0..255 (FAST latch), through the polling feeder."""
    words = ramp(channel)
    seq = words + [SENT]
    r = play(FAST, preload=seq[:4], feed=seq[4:], feed_period=300, max_cycles=256 * LED + 40_000)
    assert_clean(check_run(r, f"s01 {channel} ramp", r5=256, pixels=words, fast=True))


def random_session(i: int):
    """Session i: (words, time0, flip, preload count, per-word push gaps)."""
    rng = random.Random(100 + i)
    n = rng.randint(1, 40)
    words: list[int] = []
    while len(words) < n:
        c = rng.random()
        if words and c < 0.25:
            words.append(words[-1])                                  # runs of equal words
        elif c < 0.45:
            words.append(rng.choice([0x000000, 0xFFFFFF]))
        else:
            words.append(rng.randint(0, 0xFFFFFF))
    time0 = [1000, 2**32 - 3000, 2**31 - 700, rng.randrange(1000, 2**32 - 100_000)][i % 4]
    return words, time0, rng.random() < 0.5, rng.randint(1, 4), [rng.randint(600, 1536) for _ in range(n + 1)]


@pytest.mark.slow
@pytest.mark.parametrize("i", range(12))
def test_s02_random_sessions(i):
    """A host that queues q words and then pushes one word per random period in 600..1536 cycles (so every word is in H2C
    long before R_j - 37), at four TIME alignments including the wraps: always code 0, the words, one frame, LATE clear."""
    words, time0, flip, q, gaps = random_session(i)
    seq = words + [SENT]
    r = play(SHIPPED, preload=seq[:q], feed=seq[q:], feed_gap=gaps, time0=time0, flip=flip, max_cycles=len(words) * LED + 60_000)
    assert not r.ovf
    assert_clean(check_run(r, f"s02 session {i} (n={len(words)}, q={q}, t0={time0}, s={s_of(flip)})", r5=len(words), pixels=words))


S03_WORDS = [(0x111111 * (i + 1)) & 0xFFFFFF for i in range(8)]


def sc_arrival(k: int, time0: int, flip: bool, e: int) -> list[str]:
    """LED k's word (and the terminator) arrive at R_k - e; the earlier words are on time.  e >= 37: the all-queued run, edge
    for edge; e <= 36: LEDs 0..k-1 as in that run, then the cut (code 1, r5 k).  LATE never."""
    ws = S03_WORDS[:k + 1]
    ref = reference(FAST, tuple(ws + [SENT]), time0, flip)
    R = ref.rises
    early = [(R[24 * j] - 800, ws[j]) for j in range(4, k)]
    r = play(FAST, preload=ws[:min(k, 4)], at=early + [(R[24 * k] - e, ws[k]), (R[24 * k] - e, SENT)], time0=time0, flip=flip,
             max_cycles=40_000 + 1600 * k)
    lab = f"s03 k={k} t0={time0} s={s_of(flip)} R_k-{e}"
    if e >= FEED:
        p = check_run(r, lab, r5=k + 1, claimed=())
        if not p and r.edges != list(ref.edges):
            p.append(f"{lab}: edges differ from the all-queued run")
    else:
        p = check_run(r, lab, code=1, r5=k, claimed=())
        if not p and r.edges != list(ref.edges[:48 * k]):
            p.append(f"{lab}: the cut run's edges are not the first {48 * k} of the all-queued run")
    return p


@pytest.mark.slow
@pytest.mark.parametrize("k", [1, 2, 6])
@pytest.mark.parametrize("time0,flip", COMBOS, ids=COMBO_IDS)
def test_s03_arrival_sweep(k, time0, flip):
    """e = R_k - arrival from -120 to +60 cycles, one by one: the feed rule has exactly one boundary, 37 | 36."""
    probs = [x for e in range(-120, 61) for x in sc_arrival(k, time0, flip, e)]
    assert_clean(probs)


@pytest.mark.slow
@by_flip
def test_s04_first_word_sweep(flip):
    """The first word at d = 0..400 (every value), 1000, 10**4, 10**5 and 3 x 50 us + 7 cycles after the run bit: always a
    clean frame, and the first rise at 76 + s (d <= 9) or d + 67..68 (rule N03)."""
    ds = list(range(401)) + [1000, 10**4, 10**5, 3 * 2500 + 7]
    probs = [x for d in ds for x in sc_first(FAST, d, flip)]
    assert_clean(probs)


S05_L = (list(range(0, 201)) + list(range(250, 1001, 50)) + list(range(1250, 56001, 250))
         + [2500, 14000, 14001, 16000, 50000])
S05_L = sorted(set(S05_L))
S05_SPECIAL = [L for L in S05_L if L <= 200 or L in (2500, 14000, 14001, 16000, 50000)]
S05_CASES = ([(False, "L<=200", [L for L in S05_L if L <= 200]), (False, "200<L<=2500", [L for L in S05_L if 200 < L <= 2500]),
              (False, "2500<L<=16500", [L for L in S05_L if 2500 < L <= 16500]),
              (False, "L>16500", [L for L in S05_L if L > 16500]), (True, "special", S05_SPECIAL)])


@pytest.mark.slow
@pytest.mark.parametrize("flip,name,Ls", S05_CASES, ids=[f"s{int(c[0])}-{c[1]}" for c in S05_CASES])
def test_s05_stall_sweep(flip, name, Ls):
    """LED 1's word (with LED 2's and the terminator) arrives at R1 + L for a long list of stalls L from 0 to 4 x 14000
    cycles: always the cut contract of W08 -- one latched frame of one LED, HALT 1, r5 1, the pad low >= 16032 cycles at HALT."""
    probs = [x for L in Ls for x in sc_cut(SHIPPED, L, flip)]
    assert_clean(probs)


S06_H = list(range(1300, 2401, 50))


@pytest.mark.slow
@pytest.mark.parametrize("q", [1, 2, 3, 4])
def test_s06_rate_grid(q):
    """A host that tops H2C up no more often than every H cycles (H = 1300..2400), q words queued first: the frame is clean
    exactly when the feed rule says so, and a cut is at the predicted index."""
    probs = []
    for H in S06_H:
        r, jstar = sustained(H, q)
        probs += sustained_problems(r, jstar, f"s06 H={H} q={q} (predicted cut at {jstar})")
    assert_clean(probs)


@pytest.mark.slow
@pytest.mark.parametrize("n", [1074, 1075])
def test_s07_30fps_law(n):
    """A 30 fps strip: 1074 LEDs fit in 33.333 ms (first rise to HALT, SHIPPED latch), 1075 do not.  Measured on the FAST
    build (IRQ - R0 = 1536 N + 3004), reported in SHIPPED terms (1536 N + 16004)."""
    rng = random.Random(7)
    words = [rng.getrandbits(24) for _ in range(n)]
    seq = words + [SENT]
    r = play(FAST, preload=seq[:3], feed=seq[3:], feed_period=300, max_cycles=n * LED + 40_000)
    assert_clean(check_run(r, f"s07 N={n}", r5=n, pixels=words, fast=True))
    fast_frame = r.irq - r.edges[0][0]
    assert fast_frame == LED * n + FAST_EQUS["LATCH"] + 4, fast_frame
    shipped_frame = LED * n + LATCH + 4
    print(f"S07 N={n}: IRQ - R0 = {shipped_frame} cycles = {shipped_frame * 20 / 1e6:.3f} ms (30 fps frame {FRAME_30FPS * 20 / 1e6:.3f} ms)")
    assert (shipped_frame <= FRAME_30FPS) == (n == 1074), shipped_frame


S08_VARIANT = {50: "WS2812", 80: "SK6812", 280: "WS2812B-V6", 300: "WS2812B-2017"}


@pytest.mark.slow
@pytest.mark.parametrize("res_us,last", [(r, b) for r in S08_VARIANT for b in (0, 1)])
def test_s08_latch_sweep(res_us, last):
    """The strict ">" of the reset, end to end: the smallest even LATCH L for which IRQ - last fall = L + 64 - T + 4 exceeds
    the printed reset time latches under the matching profile at HALT, and L - 2 (a pad low of exactly the reset time) does not."""
    T = (T0H, T1H)[last]
    res_c = res_us * 1000 // W.CLK_NS
    Lmin = next(L for L in range(100, 20000, 2) if L + PER - T + 4 > res_c)
    for L, want in ((Lmin - 2, False), (Lmin, True)):
        words = patched({"LATCH": L})
        r = play(words, preload=[last, SENT], max_cycles=L + 20_000)
        assert r.halt is not None and r.code == 0 and not r.late
        low = r.irq - r.edges[-1][0]
        assert low == L + PER - T + 4, (L, low)
        d = dec(r, S08_VARIANT[res_us])
        assert d.frames and d.frames[0].latched == want, (res_us, last, L, low, res_c, d.frames[0].latched)
        if want:
            assert low > res_c and d.frames[0].reset_low_ns == low * W.CLK_NS
        else:
            assert low <= res_c and d.unlatched


def waveform_problems(t0h: int, t1h: int, per: int) -> list[str]:
    """One build of the grid of S09: its widths equal its .equ lines, and every profile reports what the window arithmetic predicts."""
    words = patched({**FAST_EQUS, "T0H": t0h, "T1H": t1h, "PER": per})
    pre = [0x0F0F0F, 0xF0F0F0]
    r = play(words, preload=pre + [SENT], max_cycles=20_000)
    lab = f"s09 T0H={t0h} T1H={t1h} PER={per}"
    p = check_run(r, lab, r5=2, pixels=pre, claimed=())
    if r.halt is None or r.irq is None or len(r.edges) != 96:
        return p or [f"{lab}: {len(r.edges)} edges"]
    bits = [(w >> k) & 1 for w in pre for k in range(23, -1, -1)]
    rs, fs = rises(r.edges), falls(r.edges)
    for i, b in enumerate(bits):
        if fs[i] - rs[i] != (t1h if b else t0h):
            p.append(f"{lab}: bit {i} high {fs[i] - rs[i]} cycles, build says {t1h if b else t0h}")
            break
        if i + 1 < len(bits) and rs[i + 1] - rs[i] != per:
            p.append(f"{lab}: bit {i} period {rs[i + 1] - rs[i]} cycles, build says {per}")
            break
    w = W.CLK_NS
    for v in ALL7:
        want = sorted(W.predict_kinds(W.VARIANTS[v], t0h=t0h * w, t0l=(per - t0h) * w, t1h=t1h * w, t1l=(per - t1h) * w))
        got = dec(r, v).kinds()
        if got != want:
            p.append(f"{lab}: {v} kinds {got}, the window arithmetic predicts {want}")
    return p


@pytest.mark.slow
@pytest.mark.parametrize("t0h", list(range(10, 27)))
def test_s09_waveform_grid(t0h):
    """T0H 10..26 x T1H 28..48 at PER 64 (and PER 58..70 at T0H 18 / T1H 32, in the t0h=18 case): for the seven profiles the
    violations the real driver output draws equal the predicted ones -- every datasheet window bites at its integer bound."""
    cases = [(t0h, t1h, PER) for t1h in range(28, 49)]
    if t0h == T0H:
        cases += [(T0H, T1H, per) for per in range(58, 71) if per != PER]
    assert_clean([x for c in cases for x in waveform_problems(*c)])


@pytest.mark.slow
@pytest.mark.parametrize("base,k", [(b, k) for b in (2**32, 2**31) for k in (0, 1, 2)],
                         ids=[f"2^{b.bit_length() - 1}-led{k}" for b in (2**32, 2**31) for k in (0, 1, 2)])
def test_s10_straddle_sweep(base, k):
    """W10 (b), one offset at a time from 130 cycles before to 40 after the first deadline of LED k, for TIME = 2**32 and
    2**31 (FAST latch)."""
    probs = [x for off in range(-130, 41) for x in sc_straddle(FAST, base, off, k)]
    assert_clean(probs)


S11_RANGE = range(2**32 - 420, 2**32 - 119)
S11_BAND = range(2**32 - 362, 2**32 - 234)


@pytest.mark.slow
@pytest.mark.parametrize("chunk", [0, 1, 2])
def test_s11_alias_band_scan(chunk):
    """Every silence J from 2**32 - 420 to 2**32 - 120 in the W12 scenario: LED 1 is sent exactly for the 128 = SPAN values
    2**32 - 362 .. 2**32 - 235 (the documented hole), cut for every other."""
    Js = list(S11_RANGE)[chunk::3]
    accepted = []
    for J in Js:
        r, _ = silence_led(SHIPPED, J)
        assert r.halt is not None, f"J=2^32{J - 2**32:+d}: HUNG"
        if r.code == 0 and r.regs[5] == 2:
            accepted.append(J)
        else:
            assert r.code == 1 and r.regs[5] == 1, (J, r.code, r.regs[5])
    assert accepted == [J for J in Js if J in S11_BAND], accepted[:3]


@pytest.mark.slow
@pytest.mark.parametrize("name,text,other", [("pins", P_PINS_TEXT, {11, 12}), ("memory", P_MEM_TEXT, set()),
                                             ("signals", P_SIG_TEXT, set())], ids=["pins", "memory", "signals"])
def test_s12_neighbour_workloads(name, text, other):
    """Three different programs on thread 1 (pin toggling, a load / store storm, a flag ping): the driver's pin-10 edges and
    HALT time are the solo run's, and thread 1 moves no pin but its own."""
    assert_clean(sc_neighbour(SHIPPED, text, other))


@pytest.mark.slow
@pytest.mark.parametrize("killer", sorted(KILLERS))
def test_s13_cross_matrix(killer):
    """Every killer against every mutant row (the matrix is printed with -s, not asserted); a killer must kill the rows it is
    designated for."""
    t = time.time()
    hits = {}
    for row in MUTANTS:
        hits[row[0]] = len(KILLERS[killer](mutant_build(row)))
    killed = [n for n, c in hits.items() if c]
    print(f"S13 {killer}: kills {len(killed)} of {len(MUTANTS)} mutants in {time.time() - t:.0f} s; "
          f"designated {sum(1 for m in MUTANTS if m[3] == killer)}; also kills: "
          f"{sorted(n for n in killed if MUTANT_ROWS[n][3] != killer)}")
    missed = [m[0] for m in MUTANTS if m[3] == killer and not hits[m[0]]]
    assert not missed, f"{killer} does not kill {missed}"
