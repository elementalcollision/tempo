"""ISS-level proof of fw/examples/dmx512_tx.s, the DMX512-A transmitter (post-freeze addition, 2026-11-10; the RTL is unchanged
since the v0.3-signoff tag).  The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its public surface
(load_words, push, pop, write_word / read_word, mem, write_csr, step_cycle, threads, pin_log, align_start and the documented
slot_phase attribute) -- and every pad edge it makes is judged by the independent receiver of tempo_tb.models.dmx512 (written
from the DMX512-A timing tables cited there, NOT from the firmware).  The rig is in this file.

The constants copied from the firmware header are DUPLICATED here on purpose (D00 ties header, .equ lines and constants
together).  Times are cycles of the 50 MHz clock (1 bit = 200 cycles = 4.00 us).

The grid (the contract the firmware header states): a packet whose BREAK starts on the pad at tb is low until tb + BREAK, high
until s0 = tb + BREAK + MAB, and slot j (j = 0 the start code, 1..N the data) starts at s_j = s0 + j (2200 + MTBS), its bit k
(start 0, data LSB first, two stop bits 1) on the pad from s_j + 200 k; the packet ends at e = s_N + 2200.  The next packet of
the same command (or of a continuous run, or of a command already waiting) starts its BREAK at max(e + MBB, tb + PERIOD') with
PERIOD' = max(PERIOD, 60200): every edge on that grid to the cycle.

  D00 header / code / model API   the .equ lines, the header's numbers, the image defaults
  D01 reference                   SEND 1, three data slots: decoded by the receiver, the grid exact, the token, the first BREAK
                                  376 + s cycles after CTRL.run
  D02 every byte value            one packet of 255 data slots carrying 0..255 (start code 0x00)
  D03 BREAK and MAB               92 / 12 us (the floors), 176 / 16 us (default), 1 ms / 200 us
  D04 BREAK to BREAK floor        1, 2, 21 and 24 data slots: the period is max(natural, 1204 us) exactly
  D05 MTBS                        0, 1, 37 and 2200 cycles between slots
  D06 MBB                         1000 and 100000 cycles of mark before the BREAK
  D07 PERIOD                      100000 cycles; a value below 60200 is raised to it (not counted)
  D08 commands                    SEND n, continuous SEND 0 ended by the next command at a packet boundary, STOP, an unknown
                                  command, C2H full (tokens dropped and counted)
  D09 first BREAK                 t0 + 376 + s for a command queued or within 23 + s cycles of the run, else 353-354 after it
  D10 floors across commands      a SEND right after the token of the last: BREAK to BREAK and MBB still hold
  D11 clamps                      every configuration word outside its range (white box: the config routine)
  D12 slot read point             data slot k is read from SRAM 577 + MTBS to 578 + MTBS cycles before its start bit is on the
                                  pad (a host write at 578 + MTBS lands, at 576 + MTBS does not), the start code 591 cycles
                                  before its start bit (591 lands, 590 does not), in packet 1 and in packet 2 after the floor
  D07 config read point           the next packet's six words read 315 .. 275 cycles before this packet's end, both sides and
                                  both parities
  D08 cut-off                     a command 127 cycles before a continuous run's next BREAK ends the run and takes over that
                                  BREAK, 125 does not, 126 by parity
  D13 TIME wrap                   packets across 2^32; the alias band after a silence of almost 2^32 cycles
  D14 neighbour                   thread 1 running a pin / memory / timed-write loop: edges identical
  D15 random                      seeded random configurations and data against the model
  D16 mutants                     text mutants; every one killed by its designated scenario
S* (marked slow): S1 two full 512-slot packets, continuous  S2 random  S3 slot read point at other slots

Run: pytest test/tempo_tb/tests/test_dmx512_iss.py -q [-s] [--runslow]
"""
from __future__ import annotations

import pathlib
import random
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models import dmx512 as D

# ---------------------------------------------------------------------------
# The firmware's published numbers (header of fw/examples/dmx512_tx.s), duplicated on purpose
# ---------------------------------------------------------------------------

FW = REPO_ROOT / "fw" / "examples" / "dmx512_tx.s"
PIN, IRQ_PIN = 10, 9
BUF = 0xC00
V_NSLOT, V_BREAK, V_MAB, V_MTBS, V_MBB, V_PERIOD = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10, 0xF14
V_N, V_BK, V_MB, V_MT, V_BB, V_PD = 0xF20, 0xF24, 0xF28, 0xF2C, 0xF30, 0xF34
CNT_PKT, CNT_CLAMP, CNT_DROP, CNT_CMD = 0xF40, 0xF44, 0xF48, 0xF4C
BIT = 200
SLOT = 11 * BIT
BRK_MIN, MAB_MIN, PER_MIN, T_MAX = 4600, 600, 60200, 0xFFFFFF
DEF = dict(n=512, brk=8800, mab=800, mtbs=0, mbb=0, period=0)
STOP, BAD = 1 << 24, 5 << 24
TOK_DONE, TOK_CONT, TOK_STOP, TOK_BAD = 0, 1 << 24, 2 << 24, 3 << 24
FIRST_QUEUED = 376                 # first BREAK fall on the pad - t0, command queued before the run (+ s), any configuration
FIRST_HOLD = 23                    # a command up to FIRST_HOLD + s cycles after the run still gives t0 + FIRST_QUEUED + s
FIRST_LATE = (353, 354)            # first BREAK fall - arrival, a command that comes later
TOKEN_AFTER_END = 8                # the SEND n token is in C2H this many cycles after the packet's end on the pad
READ_LEAD = 577                    # data slot k is read READ_LEAD + MTBS (or one more) cycles before its start bit is on the pad
READ0 = 591                        # slot 0 (the start code) is read READ0 cycles before its start bit is on the pad, every packet
CFG_READ = {V_NSLOT: 315, V_BREAK: 307, V_MAB: 299, V_MTBS: 291, V_MBB: 283, V_PERIOD: 275}   # the next packet's words are
                                   # read this many cycles before this packet's end on the pad (one less too when it is odd)
CUT = 127                          # continuous run: a command in H2C this many cycles before the next BREAK on the pad ends it

COMBOS = [(1000, False), (1000, True), (1001, False), (1001, True)]
x4 = pytest.mark.parametrize("time0,flip", COMBOS, ids=["t1000", "t1000-flip", "t1001", "t1001-flip"])

FW_TEXT = FW.read_text()
HEADER = re.split(r"^\.include", FW_TEXT, maxsplit=1, flags=re.M)[0]


@lru_cache(maxsize=None)
def text_words(text: str) -> tuple[int, ...]:
    a = tasm.Assembler()
    a.assemble_lines(tasm._flatten_text(text, "<variant>", REPO_ROOT, REPO_ROOT, ()))
    words = tuple(a.words)
    _SYMS[words] = dict(a.symbols)
    return words


_SYMS: dict[tuple, dict] = {}         # words -> the assembler's labels (byte addresses) of the build that made them


def patched(equs: dict | None = None, edits=()) -> tuple[int, ...]:
    text = FW_TEXT
    for k, v in (equs or {}).items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1, f".equ {k}: {n} matches"
    for old, new in edits:
        assert text.count(old) == 1, f"{old.splitlines()[0]!r}: {text.count(old)} matches"
        text = text.replace(old, new, 1)
    return text_words(text)


SHIPPED = text_words(FW_TEXT)


@dataclass(frozen=True)
class Cfg:
    n: int = 512
    brk: int = 8800
    mab: int = 800
    mtbs: int = 0
    mbb: int = 0
    period: int = 0

    def mem(self) -> dict:
        return {V_NSLOT: self.n, V_BREAK: self.brk, V_MAB: self.mab, V_MTBS: self.mtbs, V_MBB: self.mbb,
                V_PERIOD: self.period}

    def clamped(self) -> "Cfg":
        return Cfg(min(max(self.n, 1), 512), min(max(self.brk, BRK_MIN), T_MAX), min(max(self.mab, MAB_MIN), T_MAX),
                   min(self.mtbs, T_MAX), min(self.mbb, T_MAX), min(max(self.period, PER_MIN), T_MAX))


def slot_levels(b: int) -> list[int]:
    return [0] + [(b >> k) & 1 for k in range(8)] + [1, 1]


def packet_levels(tb: int, slots, c: Cfg) -> tuple[list[tuple[int, int]], int]:
    """[(cycle, level)] per bit cell of one packet from its BREAK at tb (level changes not yet merged); returns (cells, end)."""
    cells = [(tb, 0), (tb + c.brk, 1)]
    s = tb + c.brk + c.mab
    for j, b in enumerate(slots):
        for k, lv in enumerate(slot_levels(b)):
            cells.append((s + BIT * k, lv))
        s += SLOT + (c.mtbs if j < len(slots) - 1 else 0)
    return cells, s


def grid(packets, tb0: int, c) -> tuple[list[tuple[int, int]], list[int]]:
    """The contract's pad edges of back-to-back packets (one command, or a continuous run): (edges, BREAK starts).  `c` is
    one Cfg, or one per packet (the words are read at the start of every packet: packet i's MBB and PERIOD place its own
    BREAK after packet i - 1)."""
    cs = [x.clamped() for x in (c if isinstance(c, (list, tuple)) else [c] * len(packets))]
    cells, tbs, tb, e = [], [], tb0, None
    for i, slots in enumerate(packets):
        ci = cs[i]
        if i:
            tb = max(e + ci.mbb, tbs[-1] + max(ci.period, PER_MIN))
        tbs.append(tb)
        cc, e = packet_levels(tb, slots, ci)
        cells += cc
    edges, lv = [], 1
    for t, v in cells:
        if v != lv:
            edges.append((t, v))
            lv = v
    return edges, tbs


# ---------------------------------------------------------------------------
# The ISS rig
# ---------------------------------------------------------------------------

@dataclass
class Run:
    t0: int
    m: object = None
    end: int = 0
    edges: list = field(default_factory=list)
    other: set = field(default_factory=set)
    late: bool = False
    tokens: list = field(default_factory=list)        # [(time, word)]
    cnt: dict = field(default_factory=dict)
    pushes: list = field(default_factory=list)

    @property
    def falls(self):
        return [t for t, v in self.edges if v == 0]


def new_machine(words, *, time0=1000, flip=False, cfg: Cfg = Cfg(), buf=(), thread1=None) -> iss.Machine:
    m = iss.Machine()
    m.load_words(list(words))
    for a, v in cfg.mem().items():
        m.write_word(a, v & 0xFFFFFFFF)
    for i, b in enumerate(buf):
        m.mem[BUF + i] = b & 0xFF
    m.align_start(time0)
    if flip:
        m.slot_phase ^= 1
    if thread1 is not None:
        m.load_words(list(thread1), 0x200)
        m.threads[1].pc = 0x200
        m.threads[1].run = True
    return m


def play(fw=SHIPPED, *, cfg: Cfg = Cfg(), buf=(), preload=(), at=(), mem_at=(), byte_at=(), jumps=(), time0=1000,
         flip=False, cycles=None, tokens=None, max_cycles=1_200_000, thread1=None, drain=True, tail=0) -> Run:
    """Run from t0 = time0 with `preload` commands queued before the run.  at = [(rel, word)] pushes; mem_at = [(rel, addr,
    word)] and byte_at = [(rel, addr, byte)] host writes; jumps = [(rel, J)]: TIME += J (white box).  Stops after `cycles`, or
    `tail` cycles after `tokens` tokens arrived, or at max_cycles.  C2H is drained every cycle unless drain is False."""
    m = new_machine(fw, time0=time0, flip=flip, cfg=cfg, buf=buf, thread1=thread1)
    for w in preload:
        assert m.push(w)
    m.threads[0].run = True
    at, mem_at, byte_at, jumps = (sorted(x, key=lambda y: y[0]) for x in (at, mem_at, byte_at, jumps))
    toks, pushes, done_at = [], [], None
    for _ in range(cycles if cycles is not None else max_cycles):
        rel = m.time - time0
        while jumps and rel >= jumps[0][0]:
            m.time += jumps.pop(0)[1]
        while at and rel >= at[0][0]:
            assert m.push(at.pop(0)[1]), "H2C full"
            pushes.append(m.time)
        while mem_at and rel >= mem_at[0][0]:
            _, a, v = mem_at.pop(0)
            m.write_word(a, v)
        while byte_at and rel >= byte_at[0][0]:
            _, a, v = byte_at.pop(0)
            m.mem[a] = v
        m.step_cycle()
        if drain:
            while (w := m.pop()) is not None:
                toks.append((m.time, w))
        if tokens is not None and done_at is None and len(toks) >= tokens:
            done_at = m.time
        if done_at is not None and m.time - done_at >= tail:
            break
    r = Run(t0=time0, m=m, end=m.time, late=bool(m.threads[0].late), tokens=toks, pushes=pushes)
    r.edges = [(t, v) for (t, p, v) in m.pin_log if p == PIN]
    r.other = {p for (t, p, v) in m.pin_log if p >= 8} - {PIN}
    r.cnt = {k: m.read_word(a) for k, a in (("pkt", CNT_PKT), ("clamp", CNT_CLAMP), ("drop", CNT_DROP), ("cmd", CNT_CMD))}
    return r


def assert_clean(problems, limit=12):
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems[:limit])


def check_packets(run: Run, packets, cfg: Cfg, label: str, *, tb0: int | None = None, start: int = 0, role="tx",
                  complete_all=True, cfgs=None) -> list[str]:
    """No LATE, only pin 10 moved, the pad edges from edge index `start` (0 = the first BREAK fall) are exactly the grid of
    `packets` from the first BREAK, and the model's receiver decodes exactly those slots with no violation (a TRUNCATED or an
    incomplete last packet at the end of the observation is allowed)."""
    p = []
    if run.late:
        p.append(f"{label}: LATE set")
    if run.other:
        p.append(f"{label}: pins moved {sorted(run.other)}")
    ed = run.edges
    if not ed or ed[0][1] != 1:
        return p + [f"{label}: the line does not start by going to mark: {ed[:2]}"]
    body = ed[1:]
    if len(body) <= start:
        return p + [f"{label}: no BREAK"]
    t_first = body[start][0]
    if tb0 is not None and t_first != tb0:
        p.append(f"{label}: first BREAK at {t_first}, expected {tb0}")
    want, tbs = grid(packets, t_first, cfgs if cfgs is not None else cfg)
    got = body[start:start + len(want)]
    if got != want:
        bad = next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), min(len(got), len(want)))
        p.append(f"{label}: edge {bad}: {got[bad] if bad < len(got) else None} != grid {want[bad] if bad < len(want) else None}")
    res = D.decode([(t, v) for t, v in ed if t >= t_first], role=role, end=run.end)
    bad_k = [v for v in res.violations if v.kind not in ("TRUNCATED",)]
    # the last packet's MBB / BREAK to BREAK are open at the end of the observation: no violation may come from them
    if bad_k:
        p.append(f"{label}: receiver violations {sorted({v.kind for v in bad_k})}: {bad_k[:2]}")
    got_p = [list(pk.slots) for pk in res.packets]
    if got_p[:len(packets)] != [list(x) for x in packets]:
        p.append(f"{label}: decoded {[x[:4] for x in got_p[:3]]} != sent {[list(x)[:4] for x in packets[:3]]} "
                 f"({len(got_p)} packets)")
    for i, pk in enumerate(res.packets[:len(packets)]):
        ci = (cfgs[i] if cfgs is not None else cfg).clamped()
        if pk.break_cycles != ci.brk or pk.mab_cycles != ci.mab:
            p.append(f"{label}: BREAK / MAB {pk.break_cycles} / {pk.mab_cycles} != {ci.brk} / {ci.mab}")
            break
    return p


def slots_of(buf, n):
    return [buf[k] if k < len(buf) else 0 for k in range(n + 1)]


# ---------------------------------------------------------------------------
# Scenarios (the tests assert them empty; the killers run them on the mutants)
# ---------------------------------------------------------------------------

REF_BUF = [0x00, 0x01, 0x80, 0xA5]


def sc_reference(fw, time0=1000, flip=False) -> list[str]:
    cfg = Cfg(n=3)
    r = play(fw, cfg=cfg, buf=REF_BUF, preload=[1], time0=time0, flip=flip, tokens=1, tail=50)
    s = 1 if flip else 0
    p = check_packets(r, [REF_BUF], cfg, "reference", tb0=time0 + FIRST_QUEUED + s)
    if [w for _, w in r.tokens] != [TOK_DONE | 1]:
        p.append(f"reference: tokens {[hex(w) for _, w in r.tokens]}")
    elif r.edges:
        e = grid([REF_BUF], r.edges[1][0], cfg)[1][0] + 8800 + 800 + 4 * SLOT
        if r.tokens[0][0] - e != TOKEN_AFTER_END:
            p.append(f"reference: token {r.tokens[0][0] - e} cycles after the end, expected {TOKEN_AFTER_END}")
    if r.cnt != {"pkt": 1, "clamp": 0, "drop": 0, "cmd": 1}:
        p.append(f"reference: counters {r.cnt}")
    if r.edges and r.edges[0][0] - time0 > 10:
        p.append(f"reference: line to mark only at {r.edges[0][0] - time0}")
    return p


def sc_values(fw) -> list[str]:
    buf = list(range(256))
    cfg = Cfg(n=255)
    r = play(fw, cfg=cfg, buf=buf, preload=[1], tokens=1, tail=10)
    return check_packets(r, [buf], cfg, "values")


def sc_break_mab(fw, brk, mab) -> list[str]:
    cfg = Cfg(n=2, brk=brk, mab=mab)
    buf = [0, 0x55, 0xAA]
    r = play(fw, cfg=cfg, buf=buf, preload=[2], tokens=1, tail=10)
    p = check_packets(r, [buf, buf], cfg, f"break {brk} mab {mab}")
    if r.cnt["clamp"] != 2 * ((brk < BRK_MIN) + (mab < MAB_MIN)):
        p.append(f"break {brk} mab {mab}: CNT_CLAMP {r.cnt['clamp']}")
    return p


def sc_period(fw, n, period=0, k=3) -> list[str]:
    cfg = Cfg(n=n, period=period)
    buf = [(17 * i) & 0xFF for i in range(n + 1)]
    r = play(fw, cfg=cfg, buf=buf, preload=[k], tokens=1, tail=10)
    p = check_packets(r, [buf] * k, cfg, f"period n={n} {period}")
    c = cfg.clamped()
    want = max(c.brk + c.mab + (n + 1) * SLOT, c.period)
    res = D.decode(r.edges, role="tx", end=r.end)
    b2b = [pk.b2b for pk in res.packets if pk.b2b is not None]
    if b2b != [want] * (k - 1):
        p.append(f"period n={n} {period}: BREAK to BREAK {b2b} != {want}")
    if r.cnt["clamp"]:
        p.append(f"period n={n} {period}: CNT_CLAMP {r.cnt['clamp']}")
    return p


def sc_mtbs(fw, mtbs, mbb=0) -> list[str]:
    """MTBS between slots only: with an MBB long enough to set the next BREAK, a mark after the last slot would show."""
    cfg = Cfg(n=3, mtbs=mtbs, mbb=mbb)
    r = play(fw, cfg=cfg, buf=REF_BUF, preload=[2], tokens=1, tail=10)
    return check_packets(r, [REF_BUF] * 2, cfg, f"mtbs {mtbs} mbb {mbb}")


def sc_mbb(fw, mbb) -> list[str]:
    cfg = Cfg(n=3, mbb=mbb)
    r = play(fw, cfg=cfg, buf=REF_BUF, preload=[3], tokens=1, tail=10)
    return check_packets(r, [REF_BUF] * 3, cfg, f"mbb {mbb}")


def sc_commands(fw) -> list[str]:
    """SEND 2; SEND 0 (continuous) ended after its 3rd packet by SEND 1 (pushed during packet 3); STOP; an unknown command;
    then SEND 0 and STOP: the tokens in order, the packets on one grid per command."""
    p = []
    cfg = Cfg(n=2)
    buf = [0, 1, 2]
    per = PER_MIN
    r = play(fw, cfg=cfg, buf=buf, preload=[2, 0], at=[(FIRST_QUEUED + 4 * per + 1000, 1)], tokens=2, tail=10)
    toks = [w for _, w in r.tokens]
    if toks != [TOK_DONE | 2, TOK_CONT | 3]:
        p.append(f"commands: tokens {[hex(t) for t in toks]}")
    r = play(fw, cfg=cfg, buf=buf, preload=[2, 0], at=[(FIRST_QUEUED + 4 * per + 1000, 1)], tokens=3, tail=10)
    toks = [w for _, w in r.tokens]
    if toks != [TOK_DONE | 2, TOK_CONT | 3, TOK_DONE | 1]:
        p.append(f"commands: tokens {[hex(t) for t in toks]}")
    p += check_packets(r, [buf] * 6, cfg, "commands")
    r = play(fw, cfg=cfg, buf=buf, preload=[STOP, BAD, 0], at=[(FIRST_QUEUED + 2 * per + 1000, STOP)], tokens=4, tail=200_000)
    toks = [w for _, w in r.tokens]
    if toks[:4] != [TOK_STOP, TOK_BAD | 5, TOK_CONT | 3, TOK_STOP] or len(toks) != 4:
        p.append(f"commands: STOP / BAD tokens {[hex(t) for t in toks]}")
    if len(r.falls) and r.edges[-1][1] != 1:
        p.append("commands: the line is not at mark after STOP")
    if r.cnt["cmd"] != 4 or r.cnt["pkt"] != 3:
        p.append(f"commands: counters {r.cnt}")
    p += check_packets(r, [buf] * 3, cfg, "commands stop")
    return p


def sc_drop(fw) -> list[str]:
    """C2H holds 4 words: six SEND 1 commands with nobody popping: four tokens kept, two dropped and counted."""
    cfg = Cfg(n=1)
    r = play(fw, cfg=cfg, buf=[0, 9], preload=[1, 1, 1, 1], at=[(PER_MIN, 1), (2 * PER_MIN, 1)], drain=False,
             cycles=8 * PER_MIN)
    p = []
    if r.cnt["drop"] != 2 or r.cnt["pkt"] != 6 or len(r.m.c2h) != 4:
        p.append(f"drop: counters {r.cnt}, C2H {len(r.m.c2h)}")
    return p


def sc_first(fw, a, flip=False) -> list[str]:
    r = play(fw, cfg=Cfg(n=1), buf=[0, 1], at=[(a, 1)], flip=flip, tokens=1)
    if not r.falls:
        return [f"first a={a}: no BREAK"]
    s = 1 if flip else 0
    if a <= FIRST_HOLD + s:
        d, (lo, hi) = r.falls[0] - r.t0, (FIRST_QUEUED + s, FIRST_QUEUED + s)
    else:
        d, (lo, hi) = r.falls[0] - r.pushes[0], FIRST_LATE
    return [] if lo <= d <= hi else [f"first a={a} flip={flip}: BREAK at {d}, expected {lo}..{hi}"]


def sc_across(fw) -> list[str]:
    """SEND 1, then SEND 1 at its token: the second BREAK 60200 cycles after the first; with MBB 70000 it is 70000 after the
    first packet's end; the grid of each packet exact."""
    p = []
    for mbb in (0, 70_000):
        cfg = Cfg(n=1, mbb=mbb)
        r = play(fw, cfg=cfg, buf=[0, 0x42], preload=[1], tokens=1, tail=0)
        m = r.m
        assert m.push(1)
        toks = list(r.tokens)
        for _ in range(200_000):
            m.step_cycle()
            while (w := m.pop()) is not None:
                toks.append((m.time, w))
            if len(toks) == 2:
                break
        ed = [(t, v) for (t, pn, v) in m.pin_log if pn == PIN]
        res = D.decode(ed, role="tx", end=m.time)
        tbs = [pk.t_break for pk in res.packets]
        e0 = tbs[0] + 8800 + 800 + 2 * SLOT
        want = max(tbs[0] + PER_MIN, e0 + mbb)
        if len(tbs) != 2 or tbs[1] != want:
            p.append(f"across mbb={mbb}: BREAKs {tbs}, expected the second at {want}")
        if [pk.slots for pk in res.packets] != [[0, 0x42]] * 2:
            p.append(f"across mbb={mbb}: slots {[pk.slots for pk in res.packets]}")
        if [v.kind for v in res.violations if v.kind != "TRUNCATED"]:
            p.append(f"across mbb={mbb}: {res.violations[:2]}")
    return p


def call_config(fw, mem: dict) -> dict:
    """White box: the `config` routine alone on a fresh machine (label address from the assembler), the words in force."""
    label = _SYMS[tuple(fw)]["config"] >> 2
    m = iss.Machine()
    m.load_words(list(fw))
    m.write_word(0x3FF * 4, tasm.assemble("halt 0")[0])
    for k, v in mem.items():
        m.write_word(k, v & 0xFFFFFFFF)
    th = m.threads[0]
    th.pc = label
    th.write(7, 0x3FF)
    th.run = True
    assert m.run_until_halted(5000)
    return {"n": m.read_word(V_N), "brk": m.read_word(V_BK), "mab": m.read_word(V_MB), "mtbs": m.read_word(V_MT),
            "mbb": m.read_word(V_BB), "period": m.read_word(V_PD), "clamp": m.read_word(CNT_CLAMP)}


def sc_clamps(fw) -> list[str]:
    p = []
    cases = [
        (dict(n=0), dict(n=1), 1), (dict(n=513), dict(n=512), 1), (dict(n=0xFFFFFFFF), dict(n=512), 1),
        (dict(brk=4599), dict(brk=4600), 1), (dict(brk=T_MAX + 1), dict(brk=T_MAX), 1),
        (dict(mab=599), dict(mab=600), 1), (dict(mab=T_MAX + 1), dict(mab=T_MAX), 1),
        (dict(mtbs=T_MAX + 1), dict(mtbs=T_MAX), 1), (dict(mbb=T_MAX + 1), dict(mbb=T_MAX), 1),
        (dict(period=59_000), dict(period=PER_MIN), 0), (dict(period=T_MAX + 1), dict(period=T_MAX), 1),
        (dict(brk=4600, mab=600, mtbs=T_MAX, mbb=T_MAX, period=T_MAX, n=512), dict(brk=4600, mab=600, mtbs=T_MAX,
                                                                                  mbb=T_MAX, period=T_MAX, n=512), 0),
    ]
    for host, want, nclamp in cases:
        c = Cfg(**{**DEF, **host})
        got = call_config(fw, c.mem())
        exp = {**{k: getattr(c, k) for k in ("n", "brk", "mab", "mtbs", "mbb")}, "period": max(c.period, 0), **want}
        if exp["period"] < PER_MIN:
            exp["period"] = PER_MIN
        exp["clamp"] = nclamp
        if got != exp:
            p.append(f"clamps {host}: {got} != {exp}")
    # and a run with 0 data slots sends one, counted once per packet
    cfg = Cfg(n=0)
    r = play(fw, cfg=cfg, buf=[0, 7], preload=[2], tokens=1, tail=10)
    p += check_packets(r, [[0, 7]] * 2, cfg, "n=0")
    if r.cnt["clamp"] != 2:
        p.append(f"n=0: CNT_CLAMP {r.cnt['clamp']}")
    return p


def slot_start(tb, k, c: Cfg) -> int:
    return tb + c.brk + c.mab + k * (SLOT + c.mtbs)


def sc_read_point(fw, k=2, flip=False, mtbs=0, pk=0) -> list[str]:
    """SEND 2 of 4 data slots (packet 2 waits for the 1204 us floor).  A host byte write to data slot k of packet pk (0 or 1)
    lands in it when made READ_LEAD + MTBS + 1 or more cycles before the slot's start bit reaches the pad, and not when made
    READ_LEAD + MTBS - 1 or fewer (the previous value goes out; packet 1 keeps the old value when pk = 1); with an even MTBS
    the boundary is exactly READ_LEAD + MTBS.  Slot 0 (the start code) is read READ0 cycles before its start bit, in every
    packet whatever delayed its BREAK."""
    cfg = Cfg(n=4, mtbs=mtbs)
    buf = [0, 1, 2, 3, 4]
    r0 = play(fw, cfg=cfg, buf=buf, preload=[2], flip=flip, tokens=1)
    res0 = D.decode(r0.edges, role="tx", end=r0.end)
    s = res0.packets[pk].slot_starts[k]
    if k == 0:
        lead, lag = READ0, READ0 - 1
    else:
        lead, lag = (READ_LEAD + mtbs, READ_LEAD + mtbs - 1) if mtbs % 2 == 0 else (READ_LEAD + mtbs + 1, READ_LEAD + mtbs - 1)
    p = []
    for e, lands in ((lead, True), (lag, False)):
        r = play(fw, cfg=cfg, buf=buf, preload=[2], flip=flip, tokens=1, byte_at=[(s - e - 1000, BUF + k, 0xEE)])
        res = D.decode(r.edges, role="tx", end=r.end)
        got = [pkt.slots[k] if len(pkt.slots) > k else None for pkt in res.packets[:2]]
        # a write lands in packet pk or, too late for it, in the next packet; packet 1 keeps the old value when pk = 1
        want = [0xEE, 0xEE] if pk == 0 and lands else [k, 0xEE] if pk == 0 or lands else [k, k]
        if got != want:
            p.append(f"read point packet {pk + 1} slot {k} mtbs {mtbs} e={e} flip={flip}: slots {got}, expected {want}")
    return p


def sc_config_read(fw, addr: int, flip: bool = False, mtbs: int = 0) -> list[str]:
    """SEND 2 of 4 data slots.  The host writes one configuration word e cycles before packet 1's end on the pad: e =
    CFG_READ[addr] applies to packet 2, CFG_READ[addr] - 2 does not, CFG_READ[addr] - 1 does exactly when that end is an odd
    number of cycles after the command's first BREAK (the CFGLEAD wait then ends one cycle late)."""
    c1 = Cfg(n=4, mtbs=mtbs)
    field_, val = {V_NSLOT: ("n", 2), V_BREAK: ("brk", 6000), V_MAB: ("mab", 900), V_MTBS: ("mtbs", mtbs + 3),
                   V_MBB: ("mbb", 70_000), V_PERIOD: ("period", 70_000)}[addr]
    c2 = Cfg(**{**c1.__dict__, field_: val})
    buf = [0, 1, 2, 3, 4]
    r0 = play(fw, cfg=c1, buf=buf, preload=[2], flip=flip, tokens=1)
    res0 = D.decode(r0.edges, role="tx", end=r0.end)
    tb1 = res0.packets[0].t_break
    e1 = res0.packets[0].slot_starts[-1] + SLOT
    R = CFG_READ[addr]
    p = []
    for e, applies in ((R, True), (R - 1, (e1 - tb1) % 2 == 1), (R - 2, False)):
        cfgs = [c1, c2] if applies else [c1, c1]
        pk = [buf[:cfgs[0].clamped().n + 1], buf[:cfgs[1].clamped().n + 1]]
        r = play(fw, cfg=c1, buf=buf, preload=[2], flip=flip, tokens=1, tail=10, mem_at=[(e1 - e - 1000, addr, val)])
        p += check_packets(r, pk, c1, f"config read {addr:#x} e={e} flip={flip} mtbs={mtbs}", cfgs=cfgs)
    return p


def sc_cutoff(fw, flip: bool = False, odd: bool = False) -> list[str]:
    """Continuous run of 4 data slots; SEND 2 pushed e cycles before packet 2's BREAK on the pad: e = CUT ends the run after
    packet 1 (token 0x01000001) and the SEND 2 takes over that very BREAK (its packets on the run's grid), CUT - 2 lets packet
    2 go (0x01000002), CUT - 1 ends the run exactly when that BREAK is an odd number of cycles after the run's first (PERIOD
    60201 makes it odd, the default 60200 even)."""
    cfg = Cfg(n=4, period=60_201 if odd else 0)
    buf = [0, 1, 2, 3, 4]
    rc = play(fw, cfg=cfg, buf=buf, preload=[0], flip=flip, cycles=2 * 61_000 + 2000)
    pk = D.decode(rc.edges, role="tx", end=rc.end).packets
    tb1, tb2 = pk[0].t_break, pk[1].t_break
    if ((tb2 - tb1) % 2 == 1) != odd:
        return [f"cut-off: BREAK to BREAK {tb2 - tb1} is not {'odd' if odd else 'even'}"]
    p = []
    for e, ends in ((CUT, True), (CUT - 1, odd), (CUT - 2, False)):
        r = play(fw, cfg=cfg, buf=buf, preload=[0], at=[(tb2 - e - 1000, 2)], flip=flip, tokens=2, tail=10)
        toks = [w for _, w in r.tokens]
        n = 1 if ends else 2
        if toks != [TOK_CONT | n, TOK_DONE | 2]:
            p.append(f"cut-off e={e} flip={flip} odd={odd}: tokens {[hex(x) for x in toks]}, expected a run of {n}")
        p += check_packets(r, [buf] * (n + 2), cfg, f"cut-off e={e}")
    return p


def sc_config_change(fw) -> list[str]:
    """SEND 3 of 2 data slots; during packet 1 the host writes NSLOT 4, MTBS 13, BREAK 5000, MAB 700, MBB 90000 (word writes):
    packets 2 and 3 use them, packet 2's BREAK placed by the new MBB after packet 1's end (the words are read at the start of
    every packet)."""
    c1 = Cfg(n=2)
    c2 = Cfg(n=4, mtbs=13, brk=5000, mab=700, mbb=90_000)
    buf = [0, 1, 2, 3, 4]
    r = play(fw, cfg=c1, buf=buf, preload=[3], tokens=1, tail=10,
             mem_at=[(FIRST_QUEUED + 3000, V_NSLOT, 4), (FIRST_QUEUED + 3000, V_MTBS, 13), (FIRST_QUEUED + 3000, V_BREAK, 5000),
                     (FIRST_QUEUED + 3000, V_MAB, 700), (FIRST_QUEUED + 3000, V_MBB, 90_000)])
    return check_packets(r, [buf[:3], buf, buf], c1, "config change", cfgs=[c1, c2, c2])


def sc_wrap(fw) -> list[str]:
    cfg = Cfg(n=8)
    buf = list(range(9))
    r = play(fw, cfg=cfg, buf=buf, preload=[3], time0=2**32 - 100_000, tokens=1, tail=10)
    return check_packets(r, [buf] * 3, cfg, "wrap")


def sc_alias(fw) -> list[str]:
    """After SEND 1, TIME jumps by J cycles before the next SEND 1 arrives.  J = 10^6 (20 ms) and 2^31: an idle spell with
    both floors behind, the BREAK 197-198 cycles after the command and LATE clear.  J = 2^32 - X (TIME almost back where it was): the previous BREAK + 60200 lies just
    ahead, inside the 2^25-cycle window, and the BREAK waits for it: (tb1 + 60200) mod 2^32 exactly."""
    p = []
    for J, alias in ((1_000_000, False), (2**31, False), (2**32 - 40_000, True)):
        r = play(fw, cfg=Cfg(n=1), buf=[0, 5], preload=[1], tokens=1, tail=1000)     # the thread back in its POP
        m = r.m
        tb1 = r.falls[0] - 1                     # the BREAK's own time (the pad shows it one cycle later)
        m.time += J
        assert m.push(1)
        ta = m.time
        n0 = len(m.pin_log)
        for _ in range(100_000):
            m.step_cycle()
            if any(pn == PIN and v == 0 for (t, pn, v) in m.pin_log[n0:]):
                break
        f = [t for (t, pn, v) in m.pin_log[n0:] if pn == PIN and v == 0]
        if not f:
            p.append(f"alias J={J}: no BREAK")
            continue
        if alias:
            want = tb1 + PER_MIN + 1 + 2**32
            if f[0] != want:
                p.append(f"alias J={J}: BREAK at {f[0] - ta} after the command, expected {want - ta}")
        elif not FIRST_LATE[0] <= f[0] - ta <= FIRST_LATE[1]:
            p.append(f"alias J={J}: BREAK {f[0] - ta} cycles after the command")
        if m.threads[0].late:
            p.append(f"alias J={J}: LATE")
    return p


P1_TEXT = """
t1:   li r1, 0x1234
loop: sw r1, [r0 + 0xE40]
      lw r2, [r0 + 0xE40]
      setp 0x0800
      clrp 0x0800
      rdtime r3
      addi r3, r3, 40
      setpt r3, 0x1000
      addi r3, r3, 10
      clrpt r3, 0x1000
      b loop
"""


def sc_neighbour(fw) -> list[str]:
    cfg = Cfg(n=6, mtbs=13)
    buf = [0, 9, 8, 7, 6, 5, 4]
    a = play(fw, cfg=cfg, buf=buf, preload=[2], tokens=1, tail=10)
    b = play(fw, cfg=cfg, buf=buf, preload=[2], tokens=1, tail=10, thread1=tasm.assemble(P1_TEXT))
    p = check_packets(a, [buf] * 2, cfg, "solo")
    if a.edges != b.edges or b.late:
        p.append("neighbour: pin 10 differs with thread 1 running")
    return p


def sc_random(fw, seed: int) -> list[str]:
    rnd = random.Random(seed)
    n = rnd.choice([1, 2, 5, 24, rnd.randrange(1, 40)])
    cfg = Cfg(n=n, brk=rnd.choice([4600, 8800, rnd.randrange(4600, 20000)]), mab=rnd.choice([600, 800, rnd.randrange(600, 3000)]),
              mtbs=rnd.choice([0, 0, rnd.randrange(0, 500)]), mbb=rnd.choice([0, rnd.randrange(0, 30_000)]),
              period=rnd.choice([0, rnd.randrange(0, 120_000)]))
    buf = [rnd.choice([0, 0x17, 0xCC])] + [rnd.randrange(256) for _ in range(n)]
    k = rnd.randrange(1, 4)
    r = play(fw, cfg=cfg, buf=buf, preload=[k], tokens=1, tail=10)
    return check_packets(r, [buf] * k, cfg, f"random {seed} {cfg}")


# ---------------------------------------------------------------------------
# D00
# ---------------------------------------------------------------------------

def test_d00_model_api():
    for name in ("decode", "slot_bits", "ideal_edges", "BREAK_TX_MIN_S", "MAB_TX_MIN_S", "B2B_TX_MIN_S", "SLOTS_MAX"):
        assert hasattr(D, name), name
    e = D.ideal_edges([[0, 1, 2]], t0=100)
    res = D.decode(e + [(e[-1][0] + 100_000, 0)], role="tx")
    assert res.packets and list(res.packets[0].slots) == [0, 1, 2]


def test_d00_header_matches_code():
    equs = dict(re.findall(r"^\.equ\s+(\w+),\s*([^;\n]*?)\s*(?:;.*)?$", FW_TEXT, re.M))
    want = {"TXM": "1<<PIN_UO2", "BIT": "200", "BRK_MIN": "4600", "MAB_MIN": "600", "PER_MIN": "60200", "T_MAX": "0xFFFFFF",
            "NSLOT_MAX": "512", "BUF": "0xC00"}
    for k, v in want.items():
        assert equs.get(k) == v, (k, equs.get(k), v)
    flat = re.sub(r"\s*\n;\s*", " ", HEADER)
    for s in [f"{FIRST_QUEUED} + s cycles after the CTRL write", f"{FIRST_LATE[0]}-{FIRST_LATE[1]} cycles after",
              f"{TOKEN_AFTER_END} cycles after", f"{READ_LEAD} + MTBS", f"the start code {READ0} cycles",
              "max(e + MBB, tb + PERIOD')", "read " + ", ".join(str(CFG_READ[a]) for a in (V_NSLOT, V_BREAK, V_MAB, V_MTBS,
              V_MBB)) + f" and {CFG_READ[V_PERIOD]} cycles before", f"one in H2C {CUT} cycles before"]:
        assert flat.count(s) >= 1, s
    m = new_machine(SHIPPED)
    assert [m.read_word(a) for a in (V_NSLOT, V_BREAK, V_MAB, V_MTBS, V_MBB, V_PERIOD)] == [512, 8800, 800, 0, 0, 0]
    assert len(SHIPPED) * 4 >= V_PERIOD + 4


# ---------------------------------------------------------------------------
# D01-D15
# ---------------------------------------------------------------------------

@x4
def test_d01_reference(time0, flip):
    assert_clean(sc_reference(SHIPPED, time0, flip))


def test_d02_every_byte_value():
    assert_clean(sc_values(SHIPPED))


@pytest.mark.parametrize("brk,mab", [(4599, 599), (4600, 600), (8800, 800), (50_000, 10_000)])
def test_d03_break_and_mab(brk, mab):
    assert_clean(sc_break_mab(SHIPPED, brk, mab))


@pytest.mark.parametrize("n", [1, 2, 21, 24])
def test_d04_break_to_break_floor(n):
    assert_clean(sc_period(SHIPPED, n))


@pytest.mark.parametrize("mtbs,mbb", [(0, 0), (1, 0), (37, 0), (2200, 0), (37, 70_000)])
def test_d05_mtbs(mtbs, mbb):
    assert_clean(sc_mtbs(SHIPPED, mtbs, mbb))


@pytest.mark.parametrize("mbb", [1000, 100_000])
def test_d06_mbb(mbb):
    assert_clean(sc_mbb(SHIPPED, mbb))


@pytest.mark.parametrize("period", [100_000, 59_000])
def test_d07_period(period):
    assert_clean(sc_period(SHIPPED, 3, period))


def test_d08_commands():
    assert_clean(sc_commands(SHIPPED))


def test_d08_c2h_full():
    assert_clean(sc_drop(SHIPPED))


@pytest.mark.parametrize("a", [0, 5, 23, 24, 25, 26, 50, 1001])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_d09_first_break(a, flip):
    assert_clean(sc_first(SHIPPED, a, flip))


def test_d10_floors_across_commands():
    assert_clean(sc_across(SHIPPED))


def test_d11_clamps():
    assert_clean(sc_clamps(SHIPPED))


@pytest.mark.parametrize("k,mtbs,pk", [(0, 0, 0), (0, 0, 1), (0, 37, 1), (2, 0, 0), (2, 0, 1), (2, 37, 1)])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_d12_slot_read_point(k, mtbs, pk, flip):
    assert_clean(sc_read_point(SHIPPED, k, flip, mtbs, pk))


@pytest.mark.parametrize("addr", [V_NSLOT, V_BREAK, V_MAB, V_MTBS, V_MBB, V_PERIOD],
                         ids=["nslot", "break", "mab", "mtbs", "mbb", "period"])
@pytest.mark.parametrize("mtbs", [0, 1], ids=["mtbs0", "mtbs1"])
def test_d07_configuration_read_point(addr, mtbs):
    """MTBS 0 and 1 (4 data slots, so four gaps of MTBS): the scenario takes the parity of packet 1's end after its BREAK from
    the run and expects the one-cycle-later read when it is odd."""
    assert_clean(sc_config_read(SHIPPED, addr, mtbs=mtbs))


@pytest.mark.parametrize("odd", [False, True], ids=["even", "odd"])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_d08_continuous_cutoff(odd, flip):
    assert_clean(sc_cutoff(SHIPPED, flip, odd))


def test_d07_configuration_change_between_packets():
    assert_clean(sc_config_change(SHIPPED))


def test_d13_time_wrap():
    assert_clean(sc_wrap(SHIPPED))


def test_d13_alias_band():
    assert_clean(sc_alias(SHIPPED))


def test_d14_neighbour():
    assert_clean(sc_neighbour(SHIPPED))


@pytest.mark.parametrize("seed", range(4))
def test_d15_random(seed):
    assert_clean(sc_random(SHIPPED, seed))


# ---------------------------------------------------------------------------
# D16 mutants
# ---------------------------------------------------------------------------

def _problems(fn):
    def run(words):
        try:
            return fn(words)
        except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
            return [f"{type(e).__name__}: {str(e)[:160]}"]
    return run


KILLERS = {
    "ref": _problems(sc_reference),
    "values": _problems(sc_values),
    "brkmab": _problems(lambda w: sc_break_mab(w, 4599, 599) + sc_break_mab(w, 4600, 600) + sc_break_mab(w, 50_000, 10_000)),
    "period": _problems(lambda w: sc_period(w, 1) + sc_period(w, 24) + sc_period(w, 3, 100_000)),
    "mtbs": _problems(lambda w: sc_mtbs(w, 37) + sc_mtbs(w, 37, 70_000)),
    "mbb": _problems(lambda w: sc_mbb(w, 100_000)),
    "commands": _problems(sc_commands),
    "drop": _problems(sc_drop),
    "first": _problems(lambda w: sc_first(w, 50) + sc_first(w, 0)),
    "across": _problems(sc_across),
    "clamps": _problems(sc_clamps),
    "read": _problems(lambda w: sc_read_point(w, 2) + sc_read_point(w, 0) + sc_read_point(w, 0, pk=1)),
    "cfgread": _problems(lambda w: sc_config_read(w, V_NSLOT) + sc_config_read(w, V_PERIOD)),
    "cutoff": _problems(lambda w: sc_cutoff(w) + sc_cutoff(w, odd=True)),
    "config": _problems(lambda w: sc_config_change(w)),
    "alias": _problems(sc_alias),
}

MUTANTS = [
    ("bit_199", [], ("ref",), {"BIT": 199}),
    ("one_stop_bit", [("        ori     r1, r1, 0x300", "        ori     r1, r1, 0x100")], ("mtbs", "ref")),
    ("ten_bits", [("        li      r2, 11\nbit:", "        li      r2, 10\nbit:")], ("ref",)),
    ("msb_first", [("        slli    r1, r1, 11               ; the start bit", "        brev    r1, r1\n        srli    r1, r1, 24\n        ori     r1, r1, 0x300\n        slli    r1, r1, 11               ; the start bit")],
     ("ref",)),
    ("no_start_bit", [("        slli    r1, r1, 11               ; the start bit", "        slli    r1, r1, 10               ; the start bit")],
     ("ref",)),
    ("break_min_low", [], ("brkmab",), {"BRK_MIN": 4400}),
    ("mab_min_low", [], ("brkmab",), {"MAB_MIN": 400}),
    ("per_min_low", [], ("period",), {"PER_MIN": 59_000}),
    ("break_missing", [("        clrpt   r3, TXM                  ; BREAK", "        nop")], ("ref",)),
    ("mab_missing", [("        lw      r1, [r0 + V_MB]\n        add     r3, r3, r1", "        lw      r1, [r0 + V_MB]\n        nop")], ("ref",)),
    ("break_from_mab", [("        lw      r1, [r0 + V_BK]\n        add     r3, r3, r1", "        lw      r1, [r0 + V_MB]\n        add     r3, r3, r1")],
     ("ref",)),
    ("start_code_skipped", [("        li      r5, 0\nslot:", "        li      r5, 1\nslot:")], ("ref",)),
    ("one_slot_short", [("        blt     r4, r5, pdone", "        bge     r5, r4, pdone")], ("ref",)),
    ("mtbs_ignored", [("        lw      r2, [r0 + V_MT]          ; mark time between slots\n        add     r3, r3, r2",
                       "        lw      r2, [r0 + V_MT]          ; mark time between slots\n        nop")], ("mtbs",)),
    ("mtbs_after_last_slot_too", [("        blt     r4, r5, pdone\n        lw      r2, [r0 + V_MT]          ; mark time between slots\n        add     r3, r3, r2\n        b       slot",
                                   "        lw      r2, [r0 + V_MT]          ; mark time between slots\n        add     r3, r3, r2\n        blt     r4, r5, pdone\n        b       slot")],
     ("mtbs",)),
    ("mbb_ignored", [("        lw      r2, [r0 + V_BB]\n        add     r1, r1, r2", "        lw      r2, [r0 + V_BB]\n        nop")], ("mbb", "across")),
    ("period_ignored", [("        lw      r2, [r0 + V_PD]\n        add     r1, r1, r2", "        lw      r2, [r0 + V_PD]\n        nop")],
     ("period", "across")),
    ("period_floor_from_end", [("fl1:    lw      r1, [r0 + V_TB]", "fl1:    lw      r1, [r0 + V_END]")], ("period",)),
    ("break_time_not_recorded", [("brk1:   sw      r3, [r0 + V_TB]", "brk1:   nop")], ("period", "across")),
    ("floors_skipped_first_packet_only", [("        bz      r1, brk\n        li      r4, WIN", "        b       brk\n        li      r4, WIN")],
     ("period",)),
    ("window_signed", [("        bgeu    r2, r4, fl1", "        bge     r2, r4, fl1")], ("alias",)),
    ("period_window_signed", [("        bgeu    r2, r4, brk", "        bge     r2, r4, brk")], ("alias",)),
    ("window_too_small", [], ("period", "mbb"), {"WIN": "0x10000"}),
    ("count_off_by_one", [("        addi    r1, r1, -1\n        sw      r1, [r0 + V_LEFT]", "        addi    r1, r1, -2\n        sw      r1, [r0 + V_LEFT]")],
     ("commands",)),
    ("continuous_never_ends", [("        bto     brk0", "        b       brk0")], ("commands", "cutoff")),
    ("cutoff_wait_missing", [("        waitt   r2, 0\n        popnb   r6", "        nop\n        popnb   r6")], ("cutoff",)),
    ("config_read_early", [("        sub     r2, r3, r2\n        waitt   r2, 0\n        call    config", "        sub     r2, r3, r2\n        nop\n        call    config")],
     ("cfgread",)),
    ("slot0_read_early", [("        waitt   r2, 0                    ; the start code is read", "        nop                              ; the start code is read")],
     ("read",)),
    ("idle_command_takes_over", [("        li      r6, 0                    ; taken while idle", "        li      r6, 1                    ; taken while idle")],
     ("ref",)),
    ("cut_command_restarts", [("        li      r6, 1                    ; the command takes over this BREAK (r3)", "        li      r6, 0                    ; the command takes over this BREAK (r3)")],
     ("cutoff", "commands")),
    ("continuous_token_missing", [("        or      r1, r1, r2\n        call    report\n        mov     r1, r6", "        or      r1, r1, r2\n        nop\n        mov     r1, r6")],
     ("commands",)),
    ("continuous_new_command_lost", [("        li      r6, 1                    ; the command takes over this BREAK (r3)\n        b       cmd", "        li      r6, 1                    ; the command takes over this BREAK (r3)\n        b       idle")], ("commands",)),
    ("stop_not_acknowledged", [("        li      r1, 2 << 24              ; STOP: nothing to stop\n        call    report",
                                "        li      r1, 2 << 24              ; STOP: nothing to stop\n        nop")], ("commands",)),
    ("bad_command_sends", [("        bne     r2, r3, badcmd", "        nop")], ("commands",)),
    ("drop_not_counted", [("        bnto    rp1", "        b       rp1")], ("drop",)),
    ("token_before_the_end", [("        waitt   r3, 0                    ; the last stop bit is on the wire", "        nop")], ("ref",)),
    ("lead_short", [], ("first",), {"LEAD": 256}),
    ("line_not_marked", [("start:  setp    TXM", "start:  nop")], ("ref",)),
    ("nslot_min_unclamped", [("        bgeu    r1, r2, cg1", "        b       cg1")], ("clamps",)),
    ("nslot_max_unclamped", [("        bgeu    r2, r1, cg2", "        b       cg2")], ("clamps",)),
    ("break_min_unclamped", [("        bgeu    r1, r2, cg3", "        b       cg3")], ("clamps",)),
    ("break_max_unclamped", [("        bgeu    r2, r1, cg4", "        b       cg4")], ("clamps",)),
    ("mab_min_unclamped", [("        bgeu    r1, r2, cg5", "        b       cg5")], ("clamps",)),
    ("mab_max_unclamped", [("        bgeu    r2, r1, cg6", "        b       cg6")], ("clamps",)),
    ("mtbs_unclamped", [("        bgeu    r2, r1, cg7", "        b       cg7")], ("clamps",)),
    ("mbb_unclamped", [("        bgeu    r2, r1, cg8", "        b       cg8")], ("clamps",)),
    ("period_floor_unclamped", [("        bgeu    r1, r2, cg9", "        b       cg9")], ("clamps", "period")),
    ("period_max_unclamped", [("        bgeu    r2, r1, cg10", "        b       cg10")], ("clamps",)),
    ("clamp_not_counted", [("cg1:    li      r2, NSLOT_MAX", "cg1:    li      r2, NSLOT_MAX\n        sw      r0, [r0 + CNT_CLAMP]")],
     ("clamps",)),
    ("config_once_per_command", [("        call    config\nfloors:", "        nop\nfloors:")], ("config",)),
    ("wrong_pin", [("TXM, 1<<PIN_UO2", "TXM, 1<<PIN_UO3")], ("ref",)),
]
NAMES = [m[0] for m in MUTANTS]


def _equs(row):
    return row[3] if len(row) > 3 else None


def mutant_words(name):
    row = next(m for m in MUTANTS if m[0] == name)
    return patched(_equs(row), row[1])


def test_d16_every_mutant_builds_and_differs():
    seen = set()
    for row in MUTANTS:
        w = mutant_words(row[0])
        assert w != SHIPPED and w not in seen, row[0]
        seen.add(w)
        for k in row[2]:
            assert k in KILLERS, (row[0], k)
    assert len(set(NAMES)) == len(NAMES)


@pytest.mark.parametrize("killer", sorted(KILLERS))
def test_d16_firmware_passes_every_killer(killer):
    assert KILLERS[killer](SHIPPED) == [], killer


@pytest.mark.parametrize("name", NAMES)
def test_d16_mutant_is_killed(name):
    row = next(m for m in MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = KILLERS[killer](words)
        print(f"D16 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------
# Slow
# ---------------------------------------------------------------------------

@pytest.mark.slow
def test_s1_full_packets_continuous():
    rnd = random.Random(1)
    buf = [0] + [rnd.randrange(256) for _ in range(512)]
    cfg = Cfg()
    r = play(SHIPPED, cfg=cfg, buf=buf, preload=[0], cycles=2 * 1_138_200 + 20_000)
    assert_clean(check_packets(r, [buf] * 2, cfg, "full"))


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(4, 28))
def test_s2_random(seed):
    assert_clean(sc_random(SHIPPED, seed))


@pytest.mark.slow
@pytest.mark.parametrize("k", [0, 1, 3, 4])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_s3_read_point_other_slots(k, flip):
    assert_clean(sc_read_point(SHIPPED, k, flip))
