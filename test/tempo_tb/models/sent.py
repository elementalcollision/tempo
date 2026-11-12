"""SAE J2716 SENT (Single Edge Nibble Transmission) peer model: a passive receiver that turns the edges seen on one data pin into
messages (status, data nibbles, CRC, optional pause) and protocol-window violations, plus the encoder side (CRC-4, pulse lengths,
ideal edges) the self-tests need.  Written from the application notes and abstracts listed below (sources A, F, T, S, W, P, ST)
and from general CRC theory, NOT from any TEMPO firmware (docs/spec/VERIFICATION.md section 4): nothing here knows how a TEMPO
firmware drives the pin, and none of its design choices (tick length, low time, pause policy) appear in this file.

The model is an observer, not a bus driver.  It takes an edge list [(cycle, level), ...] of the data pin, so the same decode()
judges a cocotb run, an ISS run and a plain pytest waveform.  Time is in clock cycles (50 MHz in the TEMPO tests); `tick` is the
SENT unit time, a float number of cycles (the transmitter's clock need not divide the cycle).

Sources.  Only the abstract of S and a search snippet of ST were available; no source gives a worked CRC example.
  A   Allegro AN296244 rev 1 (2022), "Using SENT Output Protocol with A17700"
      https://www.allegromicro.com/-/media/files/application-notes/an296244-using-sent-output-protocol-with-a17700.pdf
  F   Freescale/NXP AN4432 rev 0 (2012), cites SAE J2716 FEB2008      https://www.nxp.com/docs/en/application-note/AN4432.pdf
  T   TI SPRAB22 (July 2010), cites J2716 Feb 2008                    https://www.ti.com/lit/pdf/sprab22
  S   SAE 2011-01-1034 abstract (the J2716 2010 update)               https://saemobilus.sae.org/content/2011-01-1034
  W   Wikipedia "SENT (protocol)"       P   PEAK-System blog "The SENT protocol (SAE J2716) explained"
  ST  STMicroelectronics AN6024, search snippet only
Facts used (the quoted words are the sources' own):
  pulse     the line idles high; every pulse starts with a falling edge and stays low for five or more ticks (F: "remains low for
            five or more unit times"; A: "typically 5 ticks"), the rest of the pulse is high; no source states a minimum high time;
            a pulse is measured from falling edge to falling edge (A, F)
  message   calibration/synchronisation pulse of 56 ticks (A, F, T), a status and communication nibble, 1..6 data nibbles (A, F:
            "up to six"; the receiver is configured with the count), a CRC nibble, an optional pause pulse, in that order (A, F);
            a nibble pulse is 12 + value ticks, value 0..15, so 12..27 ticks (A, F); a consecutive message starts immediately after
            the previous one ends (F)
  tick      3..90 us nominal (W, P: J2716 2010); 3..10 us in F (2008); transmitter clock tolerance +-20 % (F, T) and +-25 % in T
            section 2.1; a receiver measures tick = calibration pulse / 56 (A) and rescales the nibbles with it
  cal       a receiver detects a change greater than 1/64 (1.5625 %) between two successive calibration pulses (T)
  status    bits 2 and 3 carry the slow serial channel, bit 2 data and bit 3 sync (A); bits 0..1 are application specific; the slow
            channel is NOT decoded here
  CRC-4     generator x^4+x^3+x^2+1 (A, F), seed 0101 (A, F), over the data nibbles only (A: "only covers the contents of the data
            nibbles"; F: "all nibbles except for the status"); "legacy" (2008) is the seed followed by the data nibbles,
            "recommended" (2010) adds one all-zero nibble after the data (S: "recommended processing of a zero nibble in addition to
            the data"); the nibble-wise formulation register <- (register * x^4 mod G) XOR nibble is the conventional SENT one
  pause     optional, at least 12 ticks (A); at most 768 ticks only from ST (a snippet): a sourced but WEAK bound; A also describes
            a constant-total-frame-length option, the pause being lengthened or shortened so every message has the same tick count

Disputes carried, none resolved here:
  D1  the tick range: 3..90 us (W, P, J2716 2010) against 3..10 us (F, 2008).  The model takes the wider range (TICK_MIN_S, TICK_MAX_S).
  D2  the transmitter clock tolerance: +-20 % (F, T) against +-25 % (T section 2.1).  The model takes 20 % (CLOCK_TOL), a decode() argument.
  D3  what the CRC covers: A and F say the data nibbles only, T says vaguely "header and data".  The model follows A and F.
  D4  PAUSE_MAX_TICKS = 768 rests on a search snippet of ST; PAUSE_MIN_TICKS = 12 on A.
  D5  the 1/64 limit between successive calibration pulses is printed by T only.
  D6  the CRC method (legacy or recommended) is a property of the transmitter and is not announced on the wire; the caller picks it.

Model-made choices (NOT in any standard; named constants so the tests can pin them):
  FRACTION_TOL = 0.25 tick: a pulse whose length is further than this from a whole number of ticks is NIBBLE_FRACTION.  Rounding
      alone limits the distance to 0.5 tick, which could never be flagged.
  LOW_QUANT_CYCLES = 1: edges are whole clock cycles, so a low of exactly 5 ticks can be measured one cycle short, and the tick
      itself is measured from a 56-tick pulse whose length is also whole cycles (up to 1/56 cycle per tick off, LOW_MIN_TICKS / 56
      cycles over the low); LOW_SHORT is recorded only when the low is more than 1 + 5/56 cycles under 5 measured ticks.
      (Added 2026-11-10 after review: with the one-cycle allowance alone, a correct waveform at a fractional tick of 127.1992
      cycles was flagged at 4.992 ticks.)
  A pause pulse is also checked for NIBBLE_FRACTION; the CRC kind is recorded only when every nibble is inside 0..15.

Rules implemented (R1..R10; test_sent_model.py pins each):
  R1   an edge list is stably sorted by cycle; an edge after `end` is ignored and an edge AT `end` counts; of several edges at one
       cycle the last wins; a level equal to the current one is a no-op; the line is high before the first edge; a non-zero level
       is 1.  Only the falling edges and, for each, the rising edge before the next fall are used
  R2   hunting: the receiver looks for a falling-edge interval whose length / 56 is within tick_nominal * (1 +- tol) (inclusive); an
       interval that is not is skipped silently, except that a pulse expected to be a calibration pulse (right after a message that
       ended with no violation) records CAL_RANGE
  R3   the calibration pulse gives tick = interval / 56; TICK_RANGE if tick is outside [TICK_MIN_S (1 - tol), TICK_MAX_S (1 + tol)]
       converted to cycles at CLK_HZ; CAL_SUCC if the previous message ended exactly where this one starts and the two calibration
       pulses differ by more than 1/64 of the previous one
  R4   then 1 status + n_data data + 1 CRC nibble pulses (+ one pause pulse if pause=True), the last one closed by its own falling
       edge, which is also where the next message starts; a nibble is round-half-up(interval / tick) - 12; NIBBLE_RANGE outside
       0..15 and the message is dropped (hunting resumes at the fall after its calibration pulse); NIBBLE_FRACTION as above
  R5   every pulse's low (rise - fall) is at least 5 ticks (LOW_SHORT, see LOW_QUANT_CYCLES)
  R6   crc_ok compares the received nibble with crc4(data, crc_method); CRC when they differ
  R7   pause is round-half-up(interval / tick); PAUSE_RANGE outside 12..768
  R8   constant_len (ticks): LENGTH if sync fall to closing fall differs by more than 0.5 tick, checked on every message
  R9   a candidate message whose closing fall is missing (cut by `end` or by the end of the edges) is TRUNCATED and not returned;
       if the edges also end with the line low, that fall is NO_RISE.  Equal-level repeats are no-ops (R1), so a pulse with no rise
       before the next fall cannot occur in a reduced edge list: a line still low at the end of the edges is the one observable form,
       and it is reported only inside a truncated message (a capture that ends in the low part of the next sync pulse is not a fault)
  R10  violations are recorded in time order (stable by cycle), never raised; decode() raises ValueError only for API misuse
       (arguments), never for a waveform; after a message with a violation the receiver hunts silently for the next calibration pulse

Receive-direction input (added 2026-11-12, for tests of a receiver): stream_edges() builds
the edges of a stream whose tick differs from message to message and Drive turns an edge list into the pin level at any cycle.
They only generate waveforms; the judgement of what a receiver should have reported stays with decode().
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Optional

__all__ = [
    "CLK_HZ", "SYNC_TICKS", "NIBBLE_BASE", "NIBBLE_MAX_VALUE", "DATA_NIBBLES_MAX", "LOW_MIN_TICKS", "PAUSE_MIN_TICKS",
    "PAUSE_MAX_TICKS", "TICK_MIN_S", "TICK_MAX_S", "CLOCK_TOL", "CAL_SUCC_TOL", "POLY", "SEED", "FRACTION_TOL",
    "LOW_QUANT_CYCLES", "METHODS", "KINDS",
    "crc4", "message_ticks", "ideal_edges", "stream_edges", "Drive", "Message", "Violation", "Result", "decode", "stats",
]

CLK_HZ = 50_000_000
SYNC_TICKS = 56                 # A, F, T
NIBBLE_BASE = 12                # A, F: a nibble pulse is 12 + value ticks
NIBBLE_MAX_VALUE = 15
DATA_NIBBLES_MAX = 6            # A, F
LOW_MIN_TICKS = 5               # F: five or more unit times
PAUSE_MIN_TICKS = 12            # A
PAUSE_MAX_TICKS = 768           # ST snippet only (D4)
TICK_MIN_S = 3e-6               # W, P (D1)
TICK_MAX_S = 90e-6
CLOCK_TOL = 0.20                # F, T (D2)
CAL_SUCC_TOL = 1 / 64           # T (D5)
POLY = 0b11101                  # x^4 + x^3 + x^2 + 1, A and F
SEED = 0b0101                   # A and F
FRACTION_TOL = 0.25             # the model's, not the standard's
LOW_QUANT_CYCLES = 1.0          # the model's, not the standard's
METHODS = ("recommended", "legacy")
KINDS = ("CAL_RANGE", "NIBBLE_RANGE", "NIBBLE_FRACTION", "CRC", "LOW_SHORT", "NO_RISE", "CAL_SUCC", "PAUSE_RANGE", "LENGTH",
         "TICK_RANGE", "TRUNCATED")

_EPS = 1e-9                     # slack for float comparisons that sit exactly on a bound


# ---------------------------------------------------------------------------------------------------------------------
# CRC-4
# ---------------------------------------------------------------------------------------------------------------------

def _mul_x4(reg: int) -> int:
    """reg * x^4 mod G over GF(2), by four shift-and-reduce steps; reg is a 4-bit remainder."""
    for _ in range(4):
        reg <<= 1
        if reg & 0x10:
            reg ^= POLY
    return reg


_TABLE = tuple(_mul_x4(r) for r in range(16))      # derived from POLY, not typed in


def _check_nibble(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= NIBBLE_MAX_VALUE:
        raise ValueError(f"{what} must be an integer 0..{NIBBLE_MAX_VALUE}, got {value!r}")
    return value


def crc4(nibbles: Iterable[int], method: str = "recommended") -> int:
    """CRC-4 of the data nibbles (status excluded): register <- (register * x^4 mod G) XOR nibble from the seed; "recommended"
    then does one more step with a zero nibble, "legacy" stops after the data."""
    if method not in METHODS:
        raise ValueError(f"unknown CRC method {method!r}, expected one of {METHODS}")
    reg = SEED
    for n in nibbles:
        reg = _TABLE[reg] ^ _check_nibble(n, "CRC input nibble")
    if method == "recommended":
        reg = _TABLE[reg]
    return reg


# ---------------------------------------------------------------------------------------------------------------------
# Encoder side
# ---------------------------------------------------------------------------------------------------------------------

def message_ticks(status: int, data, *, crc: Optional[int] = None, method: str = "recommended",
                  pause: Optional[int] = None) -> list[int]:
    """Pulse lengths in ticks of one message: [56, 12+status, 12+d1, ..., 12+dn, 12+crc, (pause)].  crc None = computed with
    `method`; a given crc is used as is (to build bad messages).  ValueError unless status and every data nibble are 0..15 and
    there are 1..6 data nibbles; pause must be an int >= 1 when given (any such value, so a bad pause can be built)."""
    data = list(data)
    if not 1 <= len(data) <= DATA_NIBBLES_MAX:
        raise ValueError(f"a message carries 1..{DATA_NIBBLES_MAX} data nibbles, got {len(data)}")
    _check_nibble(status, "status")
    for d in data:
        _check_nibble(d, "data nibble")
    check = crc4(data, method) if crc is None else _check_nibble(crc, "crc")
    out = [SYNC_TICKS, NIBBLE_BASE + status] + [NIBBLE_BASE + d for d in data] + [NIBBLE_BASE + check]
    if pause is not None:
        if isinstance(pause, bool) or not isinstance(pause, int) or pause < 1:
            raise ValueError(f"pause must be an int >= 1 tick, got {pause!r}")
        out.append(pause)
    return out


def _round_half_up(x: float) -> int:
    return math.floor(x + 0.5)


def ideal_edges(pulses, *, tick: float, t0: int = 0, low_ticks: float = LOW_MIN_TICKS,
                final_fall: bool = True) -> list[tuple[int, int]]:
    """Edges [(cycle, level)] of the flat pulse list `pulses` (tick counts, several messages concatenated).  Fall k is at
    round_half_up(t0 + tick * sum(pulses before k)), its rise at round_half_up(t0 + tick * (sum before k + low_ticks)).
    final_fall=True adds the fall that ends the last pulse and its rise.  Time-ordered, starts with a fall.  ValueError when
    tick <= 0 or a pulse is not longer than low_ticks (the rise would not precede the next fall)."""
    pulses = list(pulses)
    if not tick > 0:
        raise ValueError(f"tick must be positive, got {tick!r}")
    for p in pulses:
        if not p > low_ticks:
            raise ValueError(f"pulse of {p} ticks is not longer than its low of {low_ticks} ticks")
    edges: list[tuple[int, int]] = []
    before = 0
    for p in pulses:
        edges.append((_round_half_up(t0 + tick * before), 0))
        edges.append((_round_half_up(t0 + tick * (before + low_ticks)), 1))
        before += p
    if final_fall and pulses:
        edges.append((_round_half_up(t0 + tick * before), 0))
        edges.append((_round_half_up(t0 + tick * (before + low_ticks)), 1))
    return edges


def stream_edges(items, *, t0: float = 0, low_ticks: float = LOW_MIN_TICKS, final_fall: bool = True) -> list[tuple[int, int]]:
    """Edges [(cycle, level)] of a stream sent by a transmitter whose clock may differ from message to message (a sensor
    whose tick is anywhere in its tolerance, the receive direction's test input).  items = [(pulses, tick), ...]: each entry
    is the flat pulse list (ticks) of one or more messages and the tick in force (cycles per tick, a float) for it; a message
    starts at the exact time the previous one ended (no gap), and a pulse's fall and rise are round_half_up of their exact
    times as in ideal_edges, so with one tick throughout the result is ideal_edges' (self-test).  ValueError on no items, a
    bad tick, or a pulse not longer than its low."""
    items = [(list(p), t) for p, t in items]
    if not items:
        raise ValueError("stream_edges needs at least one (pulses, tick) item")
    edges: list[tuple[int, int]] = []
    now = float(t0)
    for pulses, tick in items:
        if not tick > 0:
            raise ValueError(f"tick must be positive, got {tick!r}")
        part = ideal_edges(pulses, tick=tick, t0=now, low_ticks=low_ticks, final_fall=False)
        edges.extend(part)
        now += tick * sum(pulses)
    if final_fall and edges:
        edges.append((_round_half_up(now), 0))
        edges.append((_round_half_up(now + items[-1][1] * low_ticks), 1))
    return edges


class Drive:
    """The level of the data pin at every clock cycle, from an edge list [(cycle, level), ...] (the same reading as decode():
    an edge at cycle c is the level from cycle c on; the line is high before the first edge; of several edges at one cycle
    the last wins).  level(c) for any integer c, in O(log n)."""

    def __init__(self, edges):
        last = {}
        for cycle, level in sorted(((c, 1 if lv else 0) for c, lv in edges), key=lambda e: e[0]):
            last[cycle] = level                      # of several edges at one cycle the last wins
        self._t = list(last)
        self._v = list(last.values())

    def level(self, cycle) -> int:
        lo, hi = 0, len(self._t)                     # the last edge at or before `cycle`
        while lo < hi:
            mid = (lo + hi) // 2
            if self._t[mid] <= cycle:
                lo = mid + 1
            else:
                hi = mid
        return 1 if lo == 0 else self._v[lo - 1]


# ---------------------------------------------------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------------------------------------------------

@dataclass
class Violation:
    """kind in KINDS; cycle = the fall that starts the pulse concerned (the sync fall for message-level kinds)."""
    cycle: float
    kind: str
    detail: str = ""


@dataclass
class Message:
    t_sync: float                   # cycle of the sync fall
    tick: float                     # cycles per tick, from this message's calibration pulse
    status: int
    data: tuple
    crc: int                        # the received CRC nibble
    crc_ok: bool                    # by the configured method
    pause: Optional[int]            # ticks, measured and rounded
    length_ticks: Optional[float]   # sync fall to the next sync fall, in ticks; None when no message starts at the closing fall
    low_ticks: tuple                # measured low part of every pulse (sync, status, data, crc, pause), in ticks
    max_dev: float                  # largest |measured ticks - nearest integer| over the nibble and pause pulses
    errors: list                    # kinds of the violations found in this message
    t_close: float = 0              # cycle of the closing fall (where the next message starts)
    span_ticks: float = 0.0         # sync fall to closing fall, in ticks (always known)
    nibble_ticks: tuple = ()        # measured length in ticks of the status, data and CRC pulses
    cal_cycles: float = 0           # the calibration pulse in cycles


@dataclass
class Result:
    messages: list = field(default_factory=list)
    violations: list = field(default_factory=list)

    def kinds(self) -> list[str]:
        return sorted({v.kind for v in self.violations})

    def require_clean(self) -> None:
        if not self.violations:
            return
        shown = "; ".join(f"{v.kind}(cycle {v.cycle}: {v.detail})" for v in self.violations[:5])
        more = len(self.violations) - 5
        raise AssertionError(f"SENT: {len(self.violations)} violation(s), first {min(5, len(self.violations))}: {shown}"
                             + (f"; +{more} more" if more > 0 else ""))


def stats(result: Result) -> dict[str, tuple[float, float]]:
    """(min, max) per pulse kind over the decoded messages: "tick" (cycles), "nibble" (ticks, status/data/CRC pulses), "pause"
    (ticks), "low" (ticks, every pulse).  A kind with no observation is absent."""
    seen: dict[str, list[float]] = {"tick": [], "nibble": [], "pause": [], "low": []}
    for m in result.messages:
        seen["tick"].append(m.tick)
        seen["nibble"].extend(m.nibble_ticks)
        if m.pause is not None:
            seen["pause"].append(m.pause)
        seen["low"].extend(m.low_ticks)
    return {k: (min(v), max(v)) for k, v in seen.items() if v}


# ---------------------------------------------------------------------------------------------------------------------
# decode
# ---------------------------------------------------------------------------------------------------------------------

def _reduce(edges, end):
    """R1: (falls, rises, tail_low).  rises[k] is the rise after falls[k] (None only for the last fall when the line stays low)."""
    items = []
    for e in edges:
        try:
            cycle, level = e
            if cycle != cycle or cycle in (math.inf, -math.inf):
                continue
            items.append((cycle, 1 if level else 0))
        except (TypeError, ValueError):
            continue
    items.sort(key=lambda e: e[0])
    merged: list[list] = []
    for cycle, level in items:
        if end is not None and cycle > end:
            break
        if merged and merged[-1][0] == cycle:
            merged[-1][1] = level
        else:
            merged.append([cycle, level])
    line = 1
    seq = []
    for cycle, level in merged:
        if level != line:
            line = level
            seq.append((cycle, level))
    falls: list = []
    rises: list = []
    for k, (cycle, level) in enumerate(seq):
        if level == 0:
            falls.append(cycle)
            rises.append(seq[k + 1][0] if k + 1 < len(seq) else None)
    return falls, rises, bool(seq) and seq[-1][1] == 0


def decode(edges, *, n_data: int, tick_nominal: float, pause: bool = False, crc_method: str = "recommended",
           constant_len: Optional[float] = None, end: Optional[float] = None, tol: float = CLOCK_TOL) -> Result:
    """Judge the edges [(cycle, level), ...] of one SENT data pin.  n_data data nibbles per message (1..6), tick_nominal in
    cycles per tick, pause=True when every message ends with a pause pulse, constant_len = the required total ticks of a message.
    Raises ValueError only for bad arguments; whatever the waveform, violations are recorded and never raised."""
    if isinstance(n_data, bool) or not isinstance(n_data, int) or not 1 <= n_data <= DATA_NIBBLES_MAX:
        raise ValueError(f"n_data must be 1..{DATA_NIBBLES_MAX}, got {n_data!r}")
    if not tick_nominal > 0:
        raise ValueError(f"tick_nominal must be positive, got {tick_nominal!r}")
    if crc_method not in METHODS:
        raise ValueError(f"unknown CRC method {crc_method!r}, expected one of {METHODS}")
    if not 0 <= tol < 1:
        raise ValueError(f"tol must be in [0, 1), got {tol!r}")

    falls, rises, tail_low = _reduce(edges, end)
    m = len(falls)
    cal_lo = tick_nominal * (1 - tol) * SYNC_TICKS * (1 - _EPS)
    cal_hi = tick_nominal * (1 + tol) * SYNC_TICKS * (1 + _EPS)
    tick_lo = TICK_MIN_S * (1 - tol) * CLK_HZ * (1 - _EPS)
    tick_hi = TICK_MAX_S * (1 + tol) * CLK_HZ * (1 + _EPS)
    n_pulses = n_data + 2 + (1 if pause else 0)

    messages: list[Message] = []
    viol: list[Violation] = []
    i = 0
    expect = False                  # the pulse at i is expected to be a calibration pulse
    prev_close: Optional[int] = None
    prev_cal = 0.0
    while i < m - 1:
        d_cal = falls[i + 1] - falls[i]
        if not cal_lo <= d_cal <= cal_hi:
            if expect:
                viol.append(Violation(falls[i], "CAL_RANGE",
                                      f"calibration pulse {d_cal / SYNC_TICKS:.3f} cycles/tick, nominal {tick_nominal} +-{tol:.0%}"))
            expect = False
            i += 1
            continue
        last = i + 1 + n_pulses     # index of the closing fall
        if last >= m:
            viol.append(Violation(falls[i], "TRUNCATED", f"message from cycle {falls[i]} has no closing fall"))
            if tail_low:
                viol.append(Violation(falls[-1], "NO_RISE", "the line is still low where the edges end"))
            break

        tick = d_cal / SYNC_TICKS
        errs: list[Violation] = []

        def flag(kind: str, cycle, detail: str) -> None:
            errs.append(Violation(cycle, kind, detail))

        if tick < tick_lo or tick > tick_hi:
            flag("TICK_RANGE", falls[i], f"tick {tick:.2f} cycles outside [{tick_lo:.1f}, {tick_hi:.1f}]")
        if prev_close == i and abs(d_cal - prev_cal) > CAL_SUCC_TOL * prev_cal * (1 + _EPS):
            flag("CAL_SUCC", falls[i], f"calibration pulse {d_cal} after {prev_cal}")

        lows = []
        for j in range(i, last):
            low = rises[j] - falls[j]
            lows.append(low / tick)
            if low < LOW_MIN_TICKS * tick - LOW_QUANT_CYCLES - LOW_MIN_TICKS / SYNC_TICKS - _EPS:
                flag("LOW_SHORT", falls[j], f"low {low / tick:.3f} ticks")

        vals, ticks_meas, devs = [], [], []
        ranged = False
        for j in range(i + 1, i + 1 + n_data + 2):
            t = (falls[j + 1] - falls[j]) / tick
            r = _round_half_up(t)
            vals.append(r - NIBBLE_BASE)
            ticks_meas.append(t)
            devs.append(abs(t - r))
            if not 0 <= r - NIBBLE_BASE <= NIBBLE_MAX_VALUE:
                ranged = True
                flag("NIBBLE_RANGE", falls[j], f"{t:.3f} ticks is value {r - NIBBLE_BASE}")
            if abs(t - r) > FRACTION_TOL + _EPS:
                flag("NIBBLE_FRACTION", falls[j], f"{t:.3f} ticks")

        pause_ticks: Optional[int] = None
        if pause:
            j = i + n_data + 3
            t = (falls[j + 1] - falls[j]) / tick
            pause_ticks = _round_half_up(t)
            devs.append(abs(t - pause_ticks))
            if not PAUSE_MIN_TICKS <= pause_ticks <= PAUSE_MAX_TICKS:
                flag("PAUSE_RANGE", falls[j], f"pause {pause_ticks} ticks")
            if abs(t - pause_ticks) > FRACTION_TOL + _EPS:
                flag("NIBBLE_FRACTION", falls[j], f"pause {t:.3f} ticks")

        span = (falls[last] - falls[i]) / tick
        if constant_len is not None and abs(span - constant_len) > 0.5 + _EPS:
            flag("LENGTH", falls[i], f"{span:.3f} ticks, required {constant_len}")

        status, data, crc = vals[0], tuple(vals[1:-1]), vals[-1]
        crc_ok = False
        if not ranged:
            crc_ok = crc4(data, crc_method) == crc
            if not crc_ok:
                flag("CRC", falls[i + 1 + n_data + 1], f"received {crc:#x}, computed {crc4(data, crc_method):#x}")

        viol.extend(errs)
        if ranged:                  # the pulse train is not a message: look again from the fall after this calibration pulse
            expect = False
            prev_close = None
            i += 1
            continue
        messages.append(Message(falls[i], tick, status, data, crc, crc_ok, pause_ticks, None, tuple(lows), max(devs),
                                [v.kind for v in errs], falls[last], span, tuple(ticks_meas[0:]), d_cal))
        prev_close, prev_cal = last, d_cal
        expect = not errs
        i = last

    for a, b in zip(messages, messages[1:]):
        if b.t_sync == a.t_close:
            a.length_ticks = a.span_ticks
    viol.sort(key=lambda v: v.cycle)
    return Result(messages, viol)
