"""WS2812-family LED data-line peer model: a passive receiver that turns the edges seen on one data pin into bits, pixels,
frames and datasheet-window violations.  Written from the vendors' datasheets (sources S1..S14 below),
NOT from fw/examples/ws2812.s (docs/spec/VERIFICATION.md section 4): nothing here knows how a TEMPO firmware drives the pin,
and none of the firmware's design choices (pulse widths, latch time, margins) appear in this file.  Post-freeze addition (2026-10-19):
the RTL is unchanged since the v0.3-signoff tag.

The model is an observer, not a bus driver: no coroutine, no PinBus driver (unlike lin.py's LinBusModel).  It takes an edge
list [(cycle, level), ...] of the data pin, so the same decode() judges a cocotb run (PinBus.events), an ISS run
(Machine.pin_log) and a plain pytest waveform.  Time is in clock cycles (50 MHz in the TEMPO tests: CLK_NS = 20); every window
and every measurement is in nanoseconds.

Sources.  Fourteen copies of the sheets hosted by third parties; none was checked against a Worldsemi master file.
  S1   WS2812 (5050 integrated IC), Adafruit copy          S2   WS2812, Velleman copy (same timing table as S1)
  S3   WS2812B legacy, LuxaLight copy, cover date 2015     S4   WS2812B legacy, LuxaLight 2020 copy (same table as S3)
  S5   WS2812B legacy, Cambridge teaching copy             S6   WS2812B legacy, Rapid Electronics copy
  S7   WS2812B, Super Lighting copy: a DIFFERENT table     S8   WS2812B "Specifications" Mar-2017, Worldsemi header
  S9   WS2812B-V5, DigiKey copy (2019)                     S10  WS2812B-V5, Eicom copy (same text as S9)
  S11  WS2812B-V5/W, Watterott copy                        S12  WS2812B-2020-V6, TME copy (V1.2_EN)
  S13  WS2812B-V6, Tinytronics copy (V1.4)                 S14  SK6812 (RGB only), LEDYi sheet, not a Worldsemi part
Parts and windows (inclusive bounds in ns; "-" = open; a low strictly longer than RES is the reset; cycle = T?H + T?L):
  key           sources        T0H       T0L        T1H        T1L        cycle       RES
  WS2812        S1 S2          200-500   650-950    550-850    450-750    650-1850    50 us
  WS2812B       S3 S4 S5 S6    250-550   700-1000   650-950    300-600    650-1850    50 us
  WS2812B-S7    S7             200-500   750-1050   750-1050   200-500    1100-1400   50 us
  WS2812B-2017  S8             220-380   750-1600   750-1600   220-420    650-1850    300 us
  WS2812B-V5    S9 S10 S11     220-380   580-1000   580-1000   580-1000   not printed 280 us
  WS2812B-V6    S12 S13        220-380   580-1000   580-1000   580-1000   >= 1250     280 us
  SK6812        S14            200-400   800-<20us  600-1000   200-<20us  >= 1200     80 us
Printed forms: "0.4us +-150ns" is 250-550; "220ns~380ns"; "580ns~1us"; the header "TH+TL=1.25us+-600ns" is 650-1850 (S7: +-150
is 1100-1400); V6 prints "T0H+T0L, T1H+T1L >= 1.25us"; SK6812 prints min/typ/max with only a minimum for T0L, T1L and the code
period, and Note 3 under its table adds "the low time requirement of '0' code and '1' code is less than 20us": a strict bound,
so with the model's inclusive integer-ns bounds it is 19999 ns (a low of 20000 ns is LOW_ABOVE).
Data order on every sheet: GRB, 24 bits per pixel, most significant bit first.

Disputes carried, none resolved here (a Worldsemi master file is needed):
  D1  S3-S6 against S7 print different legacy WS2812B tables: both are modelled (WS2812B and WS2812B-S7).
  D2/D3  S8's table says RES > 300 us while its own timing figure says >= 50 us: the model takes the stricter table value.
  D4  the input-high threshold of V5 differs between S9/S10 and S11, and from V6 and the legacy sheets: electrical levels, rise
      and fall times are NOT modelled.
  D6  V5 prints no data-cycle row, so no cycle bound is checked for it; S12 and S13 carry different revision labels but print
      the same timing.
  D10  S14 (SK6812) prints the heading "TH+TL=1.25us+-600ns" (650-1850) above a table whose code-period row is a minimum only
      (1.20 us, Note 2: "minimum symbol period is 1.2us") and whose Note 3 lets a low last up to 20 us.  The heading's 1850 ns
      cannot hold together with Note 3 (it would cap every low at about 1.5 us), so the model follows the table row and Note 3
      and does NOT apply the heading to SK6812 (the other sheets have the heading as their only cycle statement and are judged by
      it).
  The V5 and V6 sheets also say that a reset low shorter than 280 us does not cause a wrong reset across an interruption.  That is
  the only text about a low inside a frame and it says nothing about the bit being decoded correctly, so the model does NOT use it:
  a low above the printed T?L maximum is LOW_ABOVE for every variant.

Rules implemented (R1..R9; the numbers are the ones in the table above, test_ws2812_model.py pins each rule):
  R1  an edge list is reduced to pulses: a level equal to the current one is a no-op, two edges at the same cycle leave the later
      one, so a zero-width pulse vanishes; an edge after `end` is ignored and an edge AT `end` counts
  R2  a high of T0H -> bit 0, of T1H -> bit 1 (the two windows are disjoint on every sheet); anything else is undecodable
      (HIGH_BELOW under T0H, HIGH_ABOVE over T1H, HIGH_GAP between) and poisons its pixel
  R3  a low strictly longer than RES is the reset: it closes the frame and is judged against nothing; any other low before the next
      rise is judged against the T?L window of its bit (LOW_BELOW / LOW_ABOVE) and, with the high, against the cycle window
      (CYCLE_BELOW / CYCLE_ABOVE); a trailing low of at most RES at the end of the observation is not judged
  R4  a frame is the bits since the last reset; a pixel is 24 bits G7..G0 R7..R0 B7..B0 packed (G << 16) | (R << 8) | B; a latched
      frame that ends mid-pixel records PARTIAL_PIXEL; a frame with no reset by `end` is simply unlatched (Result.unlatched)
  R5  lead_low_ns = the low before a frame's first rise; R6  a pulse still open at `end` records STUCK_HIGH
  R7  per-parameter (min, max, count) statistics of every judged pulse and low; R8  margin() = distance to the nearest finite bound
  R9  violations are recorded, never raised, in time order; decode() does not raise on any waveform
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, NamedTuple, Optional

__all__ = [
    "CLK_NS", "Window", "Variant", "VARIANT_KEYS", "VARIANTS", "KINDS", "PARAMS",
    "Violation", "Bit", "Frame", "Result",
    "decode", "edges_from_events", "edges_from_pin_log", "ideal_edges", "predict_kinds",
]

CLK_NS = 20                     # default clock period in ns (50 MHz)
_LT_20US = 19_999               # "less than 20us" (S14 Note 3) on inclusive integer-ns bounds

Window = tuple                  # (lo_ns | None, hi_ns | None), inclusive; None = open side


class Variant(NamedTuple):
    key: str
    part: str
    sources: tuple[str, ...]
    t0h: Window
    t0l: Window
    t1h: Window
    t1l: Window
    cycle: Optional[Window]     # None = the sheet prints no data-cycle row
    res_ns: int                 # a low STRICTLY longer than this is the reset
    notes: str                  # one line: the dispute or caveat, may be ""


def _variant(key, part, sources, t0h, t0l, t1h, t1l, cycle, res_ns, notes=""):
    return Variant(key, part, tuple(sources), t0h, t0l, t1h, t1l, cycle, res_ns, notes)


VARIANT_KEYS = ("WS2812", "WS2812B", "WS2812B-S7", "WS2812B-2017", "WS2812B-V5", "WS2812B-V6", "SK6812")

VARIANTS: dict[str, Variant] = {v.key: v for v in (
    _variant("WS2812", "WS2812 (5050, integrated IC)", ("S1", "S2"),
             (200, 500), (650, 950), (550, 850), (450, 750), (650, 1850), 50_000,
             "S1 and S2 print the same table; the original part, not the B"),
    _variant("WS2812B", "WS2812B legacy, reset above 50 us", ("S3", "S4", "S5", "S6"),
             (250, 550), (700, 1000), (650, 950), (300, 600), (650, 1850), 50_000,
             "D1: S7 prints a different legacy table (WS2812B-S7); both are modelled"),
    _variant("WS2812B-S7", "WS2812B legacy, the S7 table", ("S7",),
             (200, 500), (750, 1050), (750, 1050), (200, 500), (1100, 1400), 50_000,
             "D1: only S7 prints 0.35/0.9/0.9/0.35 us with a +-150 ns data cycle"),
    _variant("WS2812B-2017", "WS2812B Worldsemi Mar-2017", ("S8",),
             (220, 380), (750, 1600), (750, 1600), (220, 420), (650, 1850), 300_000,
             "D2/D3: table RES above 300 us, own figure >= 50 us; the stricter table value is modelled"),
    _variant("WS2812B-V5", "WS2812B-V5", ("S9", "S10", "S11"),
             (220, 380), (580, 1000), (580, 1000), (580, 1000), None, 280_000,
             "D6: no data-cycle row is printed, none is checked; D4: input threshold differs between copies"),
    _variant("WS2812B-V6", "WS2812B-V6 and 2020-V6", ("S12", "S13"),
             (220, 380), (580, 1000), (580, 1000), (580, 1000), (1250, None), 280_000,
             "S12 and S13 carry different revision labels, the timing is identical"),
    _variant("SK6812", "SK6812 (RGB), LEDYi sheet", ("S14",),
             (200, 400), (800, _LT_20US), (600, 1000), (200, _LT_20US), (1200, None), 80_000,
             "not a Worldsemi part; T0L, T1L: table minimum, Note 3 maximum below 20 us; code period minimum only (D10)"),
)}

KINDS = ("HIGH_BELOW", "HIGH_GAP", "HIGH_ABOVE", "LOW_BELOW", "LOW_ABOVE", "CYCLE_BELOW", "CYCLE_ABOVE",
         "PARTIAL_PIXEL", "STUCK_HIGH")
PARAMS = ("T0H", "T0L", "T1H", "T1L", "TCYC")


# ---------------------------------------------------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------------------------------------------------

class Violation(NamedTuple):
    """kind in KINDS; frame and bit locate it (bit = index inside the frame); cycle = the rise of the pulse for HIGH_* and
    CYCLE_*, the fall that starts the low for LOW_*, the last fall for PARTIAL_PIXEL, the open rise for STUCK_HIGH."""
    kind: str
    frame: int
    bit: int
    cycle: int
    measured_ns: Optional[int]
    bound_ns: Optional[int]
    param: Optional[str]


class Bit(NamedTuple):
    """One pulse: frame and index (inside the frame); rise and fall in cycles; the high, and the low after it up to the next
    rise (or to `end`), in ns; value 0, 1 or None when the high is undecodable."""
    frame: int
    index: int
    rise: int
    fall: int
    high_ns: int
    low_ns: Optional[int]
    value: Optional[int]


@dataclass
class Frame:
    index: int
    bits: list[Bit] = field(repr=False)
    words: list[Optional[int]]              # complete pixels, None = a pixel with an undecodable bit
    partial: int                            # len(bits) % 24
    first_rise: int
    last_fall: int
    latched: bool                           # followed by a reset low
    reset_low_ns: Optional[int]
    lead_low_ns: Optional[int]              # the low before first_rise (None: the line started high, no earlier fall)


@dataclass
class Result:
    variant: Variant
    bits: list[Bit] = field(repr=False)
    frames: list[Frame] = field(repr=False)
    violations: list[Violation]
    unlatched: bool                         # a frame with bits and no reset by `end`
    stats: dict[str, tuple[int, int, int]]  # param -> (min_ns, max_ns, count)

    @property
    def ok(self) -> bool:
        return not self.violations

    def kinds(self) -> list[str]:
        return sorted({v.kind for v in self.violations})

    def pixels(self) -> list[Optional[int]]:
        return [w for f in self.frames for w in f.words]

    def margin(self, param: str) -> Optional[int]:
        """Smallest distance in ns from an observed value of `param` to a finite bound of its window; negative = outside;
        None when nothing was observed or the variant prints no finite bound for it."""
        if param not in PARAMS:
            raise ValueError(f"unknown parameter {param!r}, expected one of {PARAMS}")
        seen = self.stats.get(param)
        win = self._window(param)
        if seen is None or win is None:
            return None
        gaps = []
        if win[0] is not None:
            gaps.append(seen[0] - win[0])
        if win[1] is not None:
            gaps.append(win[1] - seen[1])
        return min(gaps) if gaps else None

    def require_clean(self) -> None:
        if not self.violations:
            return
        shown = "; ".join(f"{v.kind}(frame {v.frame} bit {v.bit} cycle {v.cycle} measured {v.measured_ns} bound {v.bound_ns})"
                          for v in self.violations[:5])
        more = len(self.violations) - 5
        raise AssertionError(f"{self.variant.key}: {len(self.violations)} datasheet violation(s), first {min(5, len(self.violations))}: "
                             f"{shown}" + (f"; +{more} more" if more > 0 else ""))

    def _window(self, param: str) -> Optional[Window]:
        v = self.variant
        return {"T0H": v.t0h, "T0L": v.t0l, "T1H": v.t1h, "T1L": v.t1l, "TCYC": v.cycle}[param]


# ---------------------------------------------------------------------------------------------------------------------
# Window arithmetic
# ---------------------------------------------------------------------------------------------------------------------

def _below(x, lo) -> bool:
    return lo is not None and x < lo


def _above(x, hi) -> bool:
    return hi is not None and x > hi


def _inside(x, win) -> bool:
    return not _below(x, win[0]) and not _above(x, win[1])


def _byte(vals) -> int:
    x = 0
    for v in vals:
        x = (x << 1) | v
    return x


def _pixel_words(bits: list[Bit]) -> list[Optional[int]]:
    """Complete pixels of a frame: bits 24i..24i+23, the first eight G7..G0, then R7..R0, then B7..B0."""
    words: list[Optional[int]] = []
    for base in range(0, len(bits) - len(bits) % 24, 24):
        vals = [b.value for b in bits[base:base + 24]]
        if None in vals:
            words.append(None)
            continue
        g, r, b = _byte(vals[0:8]), _byte(vals[8:16]), _byte(vals[16:24])
        words.append((g << 16) | (r << 8) | b)
    return words


# ---------------------------------------------------------------------------------------------------------------------
# decode
# ---------------------------------------------------------------------------------------------------------------------

def decode(edges: Iterable, variant: Variant, *, end: int, t_start: int = 0, start_level: int = 0,
           clk_ns: int = CLK_NS) -> Result:
    """Judge the edges [(cycle, level), ...] of one data pin against `variant` from `t_start` to `end` (cycles; an edge AT end
    counts).  The line is `start_level` at t_start.  Raises ValueError only for API misuse (unsorted edges, an edge before
    t_start, a level other than 0 or 1); whatever the waveform, violations are recorded and never raised."""
    if start_level not in (0, 1):
        raise ValueError(f"start_level must be 0 or 1, got {start_level!r}")
    if not clk_ns > 0:
        raise ValueError(f"clk_ns must be positive, got {clk_ns!r}")

    # R1: edges -> merged per cycle (the later of two edges at one cycle wins) -> real transitions only
    merged: list[list[int]] = []
    last = t_start
    for cycle, level in edges:
        if level not in (0, 1):
            raise ValueError(f"edge level must be 0 or 1, got {level!r} at cycle {cycle}")
        if cycle < last:
            raise ValueError(f"edge at cycle {cycle} is before cycle {last}: edges must be sorted and not before t_start")
        last = cycle
        if cycle > end:
            continue
        if merged and merged[-1][0] == cycle:
            merged[-1][1] = level
        else:
            merged.append([cycle, level])
    pulses: list[tuple[int, int]] = []
    open_rise = t_start if start_level == 1 else None
    level = start_level
    for cycle, new in merged:
        if new == level:
            continue
        level = new
        if new == 1:
            open_rise = cycle
        else:
            pulses.append((open_rise, cycle))
            open_rise = None

    res_ns = variant.res_ns
    bits: list[Bit] = []
    frames: list[Frame] = []
    violations: list[Violation] = []
    stats: dict[str, tuple[int, int, int]] = {}
    cur: list[Bit] = []
    prev_fall = t_start if start_level == 0 else None
    lead: Optional[int] = None

    def note(param: str, x: int) -> None:
        old = stats.get(param)
        stats[param] = (x, x, 1) if old is None else (min(old[0], x), max(old[1], x), old[2] + 1)

    def close_frame(latched: bool, reset_low: Optional[int]) -> None:
        nonlocal cur
        partial = len(cur) % 24
        frames.append(Frame(len(frames), cur, _pixel_words(cur), partial, cur[0].rise, cur[-1].fall,
                            latched, reset_low, lead))
        if latched and partial:
            violations.append(Violation("PARTIAL_PIXEL", len(frames) - 1, len(cur), cur[-1].fall, None, None, None))
        cur = []

    for i, (rise, fall) in enumerate(pulses):
        if not cur:
            lead = None if prev_fall is None else (rise - prev_fall) * clk_ns
        where = (len(frames), len(cur))
        high_ns = (fall - rise) * clk_ns

        # R2: the high pulse
        if _inside(high_ns, variant.t0h):
            value = 0
        elif _inside(high_ns, variant.t1h):
            value = 1
        else:
            value = None
            if _below(high_ns, variant.t0h[0]):
                violations.append(Violation("HIGH_BELOW", *where, rise, high_ns, variant.t0h[0], "T0H"))
            elif _above(high_ns, variant.t1h[1]):
                violations.append(Violation("HIGH_ABOVE", *where, rise, high_ns, variant.t1h[1], "T1H"))
            else:
                violations.append(Violation("HIGH_GAP", *where, rise, high_ns, None, None))

        # R3: the low after it, up to the next rise (or to `end`)
        nxt = pulses[i + 1][0] if i + 1 < len(pulses) else open_rise
        low_ns = ((end if nxt is None else nxt) - fall) * clk_ns
        bit = Bit(where[0], where[1], rise, fall, high_ns, low_ns, value)
        cur.append(bit)
        bits.append(bit)
        is_reset = low_ns > res_ns
        if value is not None:
            note("T1H" if value == 1 else "T0H", high_ns)
        if not is_reset and nxt is not None and value is not None:
            lwin, lname = (variant.t0l, "T0L") if value == 0 else (variant.t1l, "T1L")
            note(lname, low_ns)
            if _below(low_ns, lwin[0]):
                violations.append(Violation("LOW_BELOW", *where, fall, low_ns, lwin[0], lname))
            elif _above(low_ns, lwin[1]):
                violations.append(Violation("LOW_ABOVE", *where, fall, low_ns, lwin[1], lname))
            note("TCYC", high_ns + low_ns)
            if variant.cycle is not None:
                if _below(high_ns + low_ns, variant.cycle[0]):
                    violations.append(Violation("CYCLE_BELOW", *where, rise, high_ns + low_ns, variant.cycle[0], "TCYC"))
                elif _above(high_ns + low_ns, variant.cycle[1]):
                    violations.append(Violation("CYCLE_ABOVE", *where, rise, high_ns + low_ns, variant.cycle[1], "TCYC"))
        prev_fall = fall
        if is_reset:
            close_frame(True, low_ns)

    # R6: a pulse still open at `end`; R4: a frame with no reset by `end`
    if open_rise is not None:
        violations.append(Violation("STUCK_HIGH", len(frames), len(cur), open_rise, (end - open_rise) * clk_ns, None, None))
    unlatched = bool(cur)
    if unlatched:
        close_frame(False, None)

    violations.sort(key=lambda v: (v.cycle, KINDS.index(v.kind)))
    return Result(variant, bits, frames, violations, unlatched, stats)


# ---------------------------------------------------------------------------------------------------------------------
# Adapters and waveform generator
# ---------------------------------------------------------------------------------------------------------------------

def edges_from_events(events: Iterable, pin: int) -> list[tuple[int, int]]:
    """PinBus.events entries (cycle, pin, level) of one pin -> [(cycle, level)].  The baseline event a PinBus records at its first
    observed cycle is kept: decode() treats a level equal to the current one as a no-op."""
    return [(cycle, level) for (cycle, p, level) in events if p == pin]


def edges_from_pin_log(pin_log: Iterable, pin: int) -> list[tuple[int, int]]:
    """ISS Machine.pin_log entries (TIME, pin, level) of one pin -> [(TIME, level)]."""
    return [(t, level) for (t, p, level) in pin_log if p == pin]


def _cycles(name: str, ns: int, clk_ns: int) -> int:
    if ns % clk_ns:
        raise ValueError(f"{name} = {ns} ns is not a multiple of clk_ns = {clk_ns}")
    return ns // clk_ns


def ideal_edges(words: Iterable[int], *, t0h: int, t0l: int, t1h: int, t1l: int, reset: int, start: int = 0,
                lead: int = 0, clk_ns: int = CLK_NS) -> tuple[list[tuple[int, int]], int]:
    """Edges of one frame with exact durations: `words` are 24-bit GRB ints sent MSB first, durations in ns (ValueError unless
    a multiple of clk_ns).  The first rise is at start + lead/clk_ns.  After the last bit's high the low is exactly `reset`
    ns: end = last_fall + reset/clk_ns (the last bit's own T?L is not emitted, the reset replaces it).  Returns (edges, end);
    with no words the line stays low: ([], start + reset/clk_ns)."""
    if not clk_ns > 0:
        raise ValueError(f"clk_ns must be positive, got {clk_ns!r}")
    c_t0h, c_t0l = _cycles("t0h", t0h, clk_ns), _cycles("t0l", t0l, clk_ns)
    c_t1h, c_t1l = _cycles("t1h", t1h, clk_ns), _cycles("t1l", t1l, clk_ns)
    c_reset, c_lead = _cycles("reset", reset, clk_ns), _cycles("lead", lead, clk_ns)
    edges: list[tuple[int, int]] = []
    t = start + c_lead
    last_fall = start
    for word in words:
        if not 0 <= word <= 0xFFFFFF:
            raise ValueError(f"word {word:#x} is not a 24-bit GRB value")
        for k in range(23, -1, -1):
            one = (word >> k) & 1
            edges.append((t, 1))
            t += c_t1h if one else c_t0h
            edges.append((t, 0))
            last_fall = t
            t += c_t1l if one else c_t0l
    return edges, last_fall + c_reset


# ---------------------------------------------------------------------------------------------------------------------
# predict_kinds: the oracle for the sweeps (window arithmetic only, no decoding)
# ---------------------------------------------------------------------------------------------------------------------

def predict_kinds(variant: Variant, *, t0h: int, t0l: int, t1h: int, t1l: int) -> frozenset[str]:
    """The kinds decode() reports for a long frame holding both codes with exactly these durations (ns) and a reset-length
    trailing low, no partial pixel.  Pure arithmetic on the variant's windows."""
    def within(x, win):
        lo, hi = win
        return (lo is None or lo <= x) and (hi is None or x <= hi)

    found: set[str] = set()
    for high, low in ((t0h, t0l), (t1h, t1l)):
        if not (within(high, variant.t0h) or within(high, variant.t1h)):
            if high < variant.t0h[0]:
                found.add("HIGH_BELOW")
            elif variant.t1h[1] is not None and high > variant.t1h[1]:
                found.add("HIGH_ABOVE")
            else:
                found.add("HIGH_GAP")
            continue
        # the windows are disjoint, so the pulse that fits t0h is a 0 and the other a 1: judge the low of that code
        win = variant.t0l if within(high, variant.t0h) else variant.t1l
        if low < win[0]:
            found.add("LOW_BELOW")
        elif win[1] is not None and low > win[1]:
            found.add("LOW_ABOVE")
        cyc = variant.cycle
        if cyc is not None:
            if high + low < cyc[0]:
                found.add("CYCLE_BELOW")
            elif cyc[1] is not None and high + low > cyc[1]:
                found.add("CYCLE_ABOVE")
    return frozenset(found)
