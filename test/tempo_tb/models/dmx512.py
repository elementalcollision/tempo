"""DMX512-A (ANSI E1.11, USITT DMX512-A) line peer model: a passive observer that turns the edges seen on one data line into
packets, slots and timing violations.  Written from the secondary sources S1..S5 below and the asynchronous-serial (UART)
convention, NOT from fw/examples/dmx512_tx.s or any TEMPO firmware or ISS code (docs/spec/VERIFICATION.md section 4): nothing here
knows how a TEMPO firmware drives the line, and none of its design choices appear in this file.

The model is an observer, not a bus driver.  It takes an edge list [(cycle, level), ...] of the line (level 1 = mark = idle, 0 =
space), so the same decode() judges a cocotb run, an ISS run and a plain pytest waveform.  Time is in clock cycles (50 MHz in the
TEMPO tests); every limit is kept in seconds and converted with the clock given to decode().

Sources.  The standard itself was not reachable: every value below comes from secondary sources, none checked against the
published ANSI E1.11 text.
  [OL]   Open Lighting wiki, DMX timing table, https://wiki.openlighting.org/index.php/DMX
  [TDW]  The DMX Wiki, DMX timing, https://thedmxwiki.com/dmx_basics/dmx_timing
  [ETC]  ETC DMX Speed FAQ, https://support.etcconnect.com/ETC/FAQ/DMX_Speed
  [MCHP] Microchip AN1076, DMX512 slides
  [SF]   SparkFun, "Introduction to DMX", packet structure
Facts and where each comes from:
  - 250 kbit/s, bit time 4 us; [MCHP] prints the range 3.92 .. 4.02 us (see D1).
  - slot = 1 start bit (space), 8 data bits, 2 stop bits (mark), no parity [SF]; mark is the idle level.  Data least significant
    bit first: [SF] does not state it, the model takes it from the asynchronous-serial convention (D5).
  - packet = BREAK (space), MARK AFTER BREAK (MAB), slot 0 = start code, up to 512 data slots [SF]; 0x00 is the null start code
    of dimmer data, 0x17 text and 0xCC RDM are alternates [SF]; mark time between slots (MTBS) 0 .. < 1 s [OL]; mark before
    break (MBB) 0 .. < 1 s [OL].
  - BREAK: transmitter minimum 92 us [TDW][ETC], typical 176 us [TDW] ([OL] suggests 100-120 us), no maximum [TDW]; receiver
    minimum 88 us [OL][SF].
  - MAB: transmitter minimum 12 us [TDW][ETC][MCHP]; receiver minimum 8 us (DMX512-A; 4 us accepted for backward
    compatibility) [OL]; maximum < 1 s [TDW][MCHP].
  - BREAK to BREAK: transmitter 1204 us .. 1 s [OL][MCHP]; receiver 1196 us .. 1.25 s [OL].

Disputes and open points, none resolved by a source:
  D1  [MCHP] prints the bit time as 3.92 .. 4.02 us.  The range is asymmetric about 4 us (-80 ns, +20 ns).  The model uses
      3.92 .. 4.08 us (BIT_MIN_S, BIT_MAX_S): the printed lower bound is -2 %, the symmetric reading gives +2 % = 4.08 us, and
      4.02 looks like a dropped digit.  The printed upper bound is kept as BIT_MAX_PRINTED_S.  If 4.02 is right, this model
      accepts a transmitter bit time of up to 4.08 us that the slide would reject.
  D2  The transmitter break minimum is 92 us [TDW][ETC] and the receiver minimum 88 us [OL][SF]: two different numbers on
      purpose (a receiver must accept what a transmitter may send, with 4 us of margin).  [OL] suggests 100-120 us as a
      practical break, [TDW] lists 176 us as typical; the model's generator default is 176 us.
  D3  Receiver MAB minimum: 8 us in DMX512-A, 4 us accepted for backward compatibility with the 1990 standard [OL].  The model
      uses 8 us (MAB_RX_MIN_S); a receiver that accepts 4 us is not judged.
  D4  The minimum number of data slots in a packet was not found in any source.  The model enforces none (a packet with the
      start code alone, or with no slot at all, is not a violation).  The 1204 us break-to-break minimum is NOT used to derive one.
  D5  [SF] does not state the data bit order.  Least significant bit first is the asynchronous-serial convention and what
      DMX512 devices use; the model takes it from there.
  D6  A BREAK arriving inside a slot or a packet: not found in a source.  The model's rule: a space of at least the receiver
      break minimum ends the packet in progress (recorded as complete, with PARTIAL) and starts a new one.

Model decisions that no source settles (each pinned by a test):
  M1  The bit-time tolerance is checked per edge, not per slot: an edge at offset d cycles after the start-bit fall must satisfy
      k*bit_min <= d <= k*bit_max for some boundary k = 1..10 (one bit time T in the allowed range, edge k at k*T).  Whether
      all edges of one slot share one T is not checked.
  M2  A slot lasts 11 bit times.  Edge classification uses the earliest end, start + 11*bit_min: a fall at or after it begins
      the next slot (or a break); a level change before it belongs to the slot.  Reported MTBS and MBB use the nominal end,
      start + 11*bit (clamped at 0), so a transmitter at 4 us shows exactly the mark time it was given.
  M3  A low shorter than a quarter of the nominal bit time is a glitch (SPACE) and starts no slot; a longer low outside a
      slot starts one (a low still open at an explicit `end` is not yet known to be a glitch and starts one too).
      A low of at least the receiver break minimum is a break wherever it starts.  A low seen before the first
      break is SPACE.
  M4  MAB is measured from the break's rising edge to the next fall of any kind (a glitch included).  decode(end=None) takes
      the observation to end at the last edge: TRUNCATED, and the trailing-mark checks, apply only when `end` is given.

Rules implemented (R1..R9; test_dmx512_model.py pins each):
  R1  an edge list is reduced to transitions: sorted stably by cycle, the later of two edges at one cycle wins, a level equal to
      the current one is a no-op, an edge after `end` is ignored and an edge AT `end` counts; the line is 1 before the first edge
  R2  a low of at least BREAK_RX_MIN is a break and opens a packet; role "tx" also records BREAK_SHORT for a break from 88 us
      up to (not including) 92 us; MAB runs from the break's rise to the next fall: MAB_SHORT below the role's minimum
      (12 us tx, 8 us rx), MAB_LONG at 1 s or more
  R3  a slot starts at a fall outside a slot; its 11 bits are read at start + (k + 0.5) * nominal bit, k = 0..10; start must be
      0 (FRAMING), data bits 1..8 least significant first, first stop bit must be 1 (FRAMING), second must be 1 (STOP2)
  R4  every level change strictly inside a slot window must lie on the bit grid of M1 (BIT_TIMING)
  R5  MTBS between slots at 1 s or more is MTBS_LONG; MBB (last slot to the next break) at 1 s or more is MBB_LONG; with `end`
      given, the open mark after the last slot is held to the same limit
  R6  break fall to the next break fall below 1204 us (tx) / 1196 us (rx) is B2B_SHORT, above 1 s (tx) / 1.25 s (rx) B2B_LONG
  R7  more than 513 slots in a packet is SLOTS (once per packet, at the 514th); all slots are still decoded
  R8  a break whose fall lies inside the previous slot's window drops that slot and records PARTIAL (D6); an observation that
      ends inside a slot drops it and records TRUNCATED; a low that is a glitch (M3) is SPACE
  R9  violations are recorded in time order, never raised; decode() does not raise on any waveform (only API misuse, a bad role or
      clock, raises ValueError)
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Optional

__all__ = [
    "CLK_HZ", "BIT_S", "BIT_MIN_S", "BIT_MAX_S", "BIT_MAX_PRINTED_S",
    "BREAK_TX_MIN_S", "BREAK_TYP_S", "BREAK_RX_MIN_S", "MAB_TX_MIN_S", "MAB_RX_MIN_S", "MAB_MAX_S",
    "MTBS_MAX_S", "MBB_MAX_S", "B2B_TX_MIN_S", "B2B_TX_MAX_S", "B2B_RX_MIN_S", "B2B_RX_MAX_S",
    "SLOTS_MAX", "NULL_START_CODE", "KINDS",
    "slot_bits", "ideal_edges", "Packet", "Violation", "Result", "decode",
]

CLK_HZ = 50_000_000
BIT_S = 4e-6                    # 250 kbit/s
BIT_MIN_S = 3.92e-6             # [MCHP] lower bound
BIT_MAX_S = 4.08e-6             # D1: symmetric reading of [MCHP]'s 4.02
BIT_MAX_PRINTED_S = 4.02e-6     # [MCHP] as printed
BREAK_TX_MIN_S = 92e-6          # [TDW][ETC]
BREAK_TYP_S = 176e-6            # [TDW]
BREAK_RX_MIN_S = 88e-6          # [OL][SF]
MAB_TX_MIN_S = 12e-6            # [TDW][ETC][MCHP]
MAB_RX_MIN_S = 8e-6             # [OL] (D3)
MAB_MAX_S = 1.0                 # [TDW][MCHP], exclusive
MTBS_MAX_S = 1.0                # [OL], exclusive
MBB_MAX_S = 1.0                 # [OL], exclusive
B2B_TX_MIN_S = 1204e-6          # [OL][MCHP]
B2B_TX_MAX_S = 1.0              # [OL][MCHP], inclusive
B2B_RX_MIN_S = 1196e-6          # [OL]
B2B_RX_MAX_S = 1.25             # [OL], inclusive
SLOTS_MAX = 513                 # start code + 512 data slots [SF]
NULL_START_CODE = 0x00          # [SF]

KINDS = ("BREAK_SHORT", "MAB_SHORT", "MAB_LONG", "FRAMING", "STOP2", "BIT_TIMING", "SLOTS", "MTBS_LONG", "MBB_LONG",
         "B2B_SHORT", "B2B_LONG", "PARTIAL", "TRUNCATED", "SPACE")

_SLOT_BITS = 11                 # start, 8 data, 2 stop
_EPS = 1e-6                     # float slack on cycle comparisons


# ---------------------------------------------------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------------------------------------------------

@dataclass
class Packet:
    """One packet.  Cycles throughout.  slots[0] is the start code slot; slot_starts are the falls of the start bits;
    mtbs[k] = cycles between the end of slot k's second stop bit and slot k+1's start bit (len = len(slots) - 1); mbb = cycles
    from the last slot's end to the next break (None: no next break, no slot, or the packet was cut); b2b = cycles from this
    break's fall to the next one (None: no next break); complete = ended by a following break, not by the end of the
    observation; errors = kinds recorded against this packet."""
    t_break: int
    break_cycles: Optional[int]
    mab_cycles: Optional[int]
    start_code: Optional[int] = None
    slots: list = field(default_factory=list)
    slot_starts: list = field(default_factory=list)
    mtbs: list = field(default_factory=list)
    mbb: Optional[int] = None
    b2b: Optional[int] = None
    complete: bool = False
    errors: list = field(default_factory=list)


@dataclass
class Violation:
    cycle: int
    kind: str
    detail: str


@dataclass
class Result:
    packets: list
    violations: list
    stats: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.violations

    def kinds(self) -> list:
        return sorted({v.kind for v in self.violations})

    def require_clean(self) -> None:
        if not self.violations:
            return
        shown = "; ".join(f"{v.kind}@{v.cycle} ({v.detail})" for v in self.violations[:5])
        more = len(self.violations) - 5
        raise AssertionError(f"{len(self.violations)} DMX512 violation(s), first {min(5, len(self.violations))}: {shown}"
                             + (f"; +{more} more" if more > 0 else ""))


# ---------------------------------------------------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------------------------------------------------

def slot_bits(byte: int) -> list:
    """The 11 line levels of one slot: start 0, d0..d7 least significant bit first, stop 1, stop 1."""
    if not isinstance(byte, int) or not 0 <= byte <= 0xFF:
        raise ValueError(f"slot byte {byte!r} is not in 0..255")
    return [0] + [(byte >> i) & 1 for i in range(8)] + [1, 1]


def _rhu(x: float) -> int:
    """Round half up, after shaving float noise."""
    return math.floor(round(x, 6) + 0.5)


def ideal_edges(packets, *, t0=0, clk_hz=CLK_HZ, break_s=BREAK_TYP_S, mab_s=12e-6, mtbs_s=0.0, mbb_s=0.0,
                bit_s=BIT_S) -> list:
    """Edges [(cycle, level)] of exact-timing packets (model self-tests only).  `packets` is a list of lists of slot bytes, slot 0
    first.  The line is mark before t0; each packet: a break at the current time, the MAB, the slots back to back with mtbs_s
    between them, then mbb_s of mark before the next packet's break.  Every edge time is round_half_up(exact time in cycles);
    only level changes are emitted."""
    def cyc(s):
        return round(s * clk_hz, 6)

    out: list = []
    state = {"t": float(t0), "level": 1}

    def put(level):
        if level != state["level"]:
            out.append((_rhu(state["t"]), level))
            state["level"] = level

    last = len(packets) - 1
    for pi, pkt in enumerate(packets):
        put(0)
        state["t"] += cyc(break_s)
        put(1)
        state["t"] += cyc(mab_s)
        for si, byte in enumerate(pkt):
            if si:
                state["t"] += cyc(mtbs_s)
            for lv in slot_bits(byte):
                put(lv)
                state["t"] += cyc(bit_s)
        if pi != last:
            state["t"] += cyc(mbb_s)
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------------------------------------------------

class _Lim:
    """The role's limits in cycles of the given clock."""

    def __init__(self, clk_hz: float, role: str):
        tx = role == "tx"

        def c(s):
            x = round(s * clk_hz, 6)
            return int(x) if x == int(x) else x

        self.nom = c(BIT_S)
        self.bmin = c(BIT_MIN_S)
        self.bmax = c(BIT_MAX_S)
        self.slot_nom = 11 * self.nom
        self.slot_min = 11 * self.bmin
        self.glitch = self.nom / 4
        self.brk_rx = c(BREAK_RX_MIN_S)
        self.brk_tx = c(BREAK_TX_MIN_S) if tx else self.brk_rx
        self.mab_min = c(MAB_TX_MIN_S) if tx else c(MAB_RX_MIN_S)
        self.mab_max = c(MAB_MAX_S)
        self.mtbs_max = c(MTBS_MAX_S)
        self.mbb_max = c(MBB_MAX_S)
        self.b2b_min = c(B2B_TX_MIN_S) if tx else c(B2B_RX_MIN_S)
        self.b2b_max = c(B2B_TX_MAX_S) if tx else c(B2B_RX_MAX_S)


def _transitions(edges, end) -> list:
    """R1: [(cycle, level)] with the line 1 before the first edge, only real changes."""
    pts = []
    for e in edges:
        try:
            cyc, lv = e
            cyc = cyc if isinstance(cyc, int) else float(cyc)
            if cyc != cyc:
                continue
            pts.append((cyc, 1 if lv else 0))
        except (TypeError, ValueError):
            continue
    pts.sort(key=lambda p: p[0])
    merged: list = []
    for cyc, lv in pts:
        if end is not None and cyc > end:
            continue
        if merged and merged[-1][0] == cyc:
            merged[-1] = (cyc, lv)
        else:
            merged.append((cyc, lv))
    out: list = []
    level = 1
    for cyc, lv in merged:
        if lv != level:
            out.append((cyc, lv))
            level = lv
    return out


def decode(edges, *, clk_hz=CLK_HZ, role="tx", end=None) -> Result:
    """Judge the edges [(cycle, level), ...] of one DMX512 line (level 1 = mark before the first edge).  role "tx" holds the line
    to the transmitter limits, role "rx" to what a receiver must accept.  `end` (cycle, an edge AT end counts) closes the
    observation; None = the last edge.  Violations are recorded and never raised; ValueError only for API misuse."""
    if role not in ("tx", "rx"):
        raise ValueError(f"role must be 'tx' or 'rx', got {role!r}")
    if not clk_hz > 0:
        raise ValueError(f"clk_hz must be positive, got {clk_hz!r}")
    lim = _Lim(clk_hz, role)
    tr = _transitions(edges, end)
    times = [t for t, _ in tr]
    levels = [lv for _, lv in tr]
    lows = []
    for i, (t, lv) in enumerate(tr):
        if lv == 0:
            lows.append((t, tr[i + 1][0] if i + 1 < len(tr) else None))
    stop = end if end is not None else (times[-1] if times else 0)
    n = len(lows)

    packets: list = []
    viol: list = []
    seq = [0]
    breaks: list = []
    mabs: list = []
    mtbss: list = []
    devs: list = []
    cur: Optional[Packet] = None
    cut_flag = False

    def add(kind, cycle, detail, pkt):
        viol.append((cycle, seq[0], Violation(cycle, kind, detail)))
        seq[0] += 1
        if pkt is not None:
            pkt.errors.append(kind)

    def length(j):
        f, r = lows[j]
        return (r if r is not None else stop) - f

    def level_at(t):
        i = bisect_right(times, t) - 1
        return levels[i] if i >= 0 else 1

    def us(cycles):
        return f"{cycles / clk_hz * 1e6:.3f} us"

    def start_break(j):
        nonlocal cur, cut_flag
        f, r = lows[j]
        brk = length(j)
        prev = cur
        if prev is not None:
            prev.complete = True
            b2b = f - prev.t_break
            prev.b2b = b2b
            if prev.slots and not cut_flag:
                mbb = max(0, f - (prev.slot_starts[-1] + lim.slot_nom))
                prev.mbb = mbb
                if mbb >= lim.mbb_max:
                    add("MBB_LONG", f, f"mark before break {us(mbb)}", prev)
            if b2b < lim.b2b_min:
                add("B2B_SHORT", f, f"break to break {us(b2b)}", prev)
            elif b2b > lim.b2b_max:
                add("B2B_LONG", f, f"break to break {us(b2b)}", prev)
        cut_flag = False
        pkt = Packet(t_break=f, break_cycles=brk, mab_cycles=None)
        packets.append(pkt)
        cur = pkt
        breaks.append(brk)
        if brk < lim.brk_tx:
            add("BREAK_SHORT", f, f"break {us(brk)}", pkt)
        if r is not None:
            if j + 1 < n:
                mab = lows[j + 1][0] - r
            elif end is not None:
                mab = end - r
            else:
                mab = None
            if mab is not None:
                pkt.mab_cycles = mab
                mabs.append(mab)
                if j + 1 < n and mab < lim.mab_min:
                    add("MAB_SHORT", r, f"mark after break {us(mab)}", pkt)
                if mab >= lim.mab_max:
                    add("MAB_LONG", r, f"mark after break {us(mab)}", pkt)
        return j + 1

    j = 0
    while j < n:
        f, r = lows[j]
        low_len = length(j)
        if low_len >= lim.brk_rx:
            j = start_break(j)
            continue
        if cur is None:
            add("SPACE", f, f"space of {us(low_len)} before the first break", None)
            j += 1
            continue
        if low_len < lim.glitch and not (r is None and end is not None):
            add("SPACE", f, f"glitch of {us(low_len)}", cur)
            j += 1
            continue
        # a slot starts at f
        win_end = f + lim.slot_min
        k = j + 1
        cut = None
        while k < n and lows[k][0] < win_end:
            if length(k) >= lim.brk_rx:
                cut = k
                break
            k += 1
        if cut is not None:
            add("PARTIAL", lows[cut][0], f"break inside the slot that started at {f}", cur)
            cut_flag = True
            j = cut
            continue
        if end is not None and end < win_end:
            add("TRUNCATED", f, f"observation ends {us(win_end - end)} before the slot's earliest end", cur)
            break
        # R3: read the 11 bits
        b = [level_at(f + (i + 0.5) * lim.nom) for i in range(_SLOT_BITS)]
        value = 0
        for i in range(8):
            value |= b[1 + i] << i
        if b[0] != 0:
            add("FRAMING", f, f"start bit reads {b[0]} at its sample point", cur)
        if b[9] != 1:
            add("FRAMING", f, f"first stop bit reads {b[9]} at its sample point", cur)
        if b[10] != 1:
            add("STOP2", f, f"second stop bit reads {b[10]} at its sample point", cur)
        # R4: edges inside the slot window against the bit grid
        for t, _lv in tr[bisect_right(times, f):bisect_left(times, win_end)]:
            d = t - f
            kk = min(10, max(1, round(d / lim.nom)))
            devs.append(abs(d - kk * lim.nom))
            if not any(i * lim.bmin - _EPS <= d <= i * lim.bmax + _EPS for i in range(1, 11)):
                add("BIT_TIMING", t, f"edge {d:.2f} cycles after the start bit, nearest boundary {kk} at "
                    f"{kk * lim.nom:.2f} (allowed {kk * lim.bmin:.2f} .. {kk * lim.bmax:.2f})", cur)
        if cur.slots:
            mtbs = max(0, f - (cur.slot_starts[-1] + lim.slot_nom))
            cur.mtbs.append(mtbs)
            mtbss.append(mtbs)
            if mtbs >= lim.mtbs_max:
                add("MTBS_LONG", f, f"mark time between slots {us(mtbs)}", cur)
        else:
            cur.start_code = value
        cur.slots.append(value)
        cur.slot_starts.append(f)
        if len(cur.slots) == SLOTS_MAX + 1:
            add("SLOTS", f, f"more than {SLOTS_MAX} slots in one packet", cur)
        j = k

    # the open mark after the last slot
    if end is not None and cur is not None and cur.slots and not cur.complete and not cut_flag:
        tail = end - (cur.slot_starts[-1] + lim.slot_nom)
        if tail >= lim.mbb_max and level_at(end) == 1:
            add("MBB_LONG", end, f"open mark after the last slot {us(tail)}", cur)

    viol.sort(key=lambda v: (v[0], v[1]))
    stats: dict = {}
    for name, vals in (("break", breaks), ("mab", mabs), ("mtbs", mtbss)):
        if vals:
            stats[name + "_min"] = min(vals)
            stats[name + "_max"] = max(vals)
    if devs:
        stats["edge_dev_max"] = max(devs)
    return Result(packets, [v for _, _, v in viol], stats)
