"""ISS-level proof of fw/examples/sent_tx.s, the SAE J2716 SENT transmitter (post-freeze addition, 2026-11-10; the RTL is
unchanged since the v0.3-signoff tag).  The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its public
surface (load_words, push, write_word / read_word, write_csr, step_cycle, threads, pout, h2c, pin_log, align_start and the
documented slot_phase attribute) -- and every pad edge it makes is judged by the independent receiver of tempo_tb.models.sent
(written from the J2716 application notes cited there, NOT from the firmware).  The rig is in this file.

The constants copied from the firmware header are DUPLICATED here on purpose: the tests check the header's contract, not what
the assembler reads (E00 ties header, .equ lines and these constants together).  Times are cycles of the 50 MHz clock; TQ is a
tick in 24.8 fixed point (cycles x 256), as the firmware takes it.  ISS times (Machine.time, pin_log) are Python ints and run
past 2**32 in the wrap test: they are never masked here.

The 24.8 grid (the contract the firmware header states): within one transmission, with t0 = the pad cycle of the first sync
fall and A = the exact time in 1/256 cycle (A = 0 at t0, A += p * TQ after each pulse of p ticks, with the TQ in force for that
message), every pulse's falling edge is on the pad at t0 + floor(A / 256) and its rising edge at t0 + floor((A + LOW * TQ) /
256).  So every edge is within one cycle of its exact time, with no accumulated error, at any TQ including fractional ones.

  E00 header / code / model API   the .equ lines, the header's literal numbers, the image defaults
  E01 reference                   one-shot, three messages: the receiver decodes them, the grid is exact, lows 5 ticks, the
                                  first sync fall 286 + s cycles after CTRL.run, HALT 4 cycles after the terminating rise
  E02 nibble values               every value 0..15 in the status nibble and in every data position
  E03 CRC methods                 recommended (default), legacy and the host's nibble, on random data, against the model
  E04 data nibbles                1..6 data nibbles per message
  E05 ticks                       2.4, 3, 3.008 (fractional), 3.45 (fractional), 12, 90 and 108 us: grid and decode
  E06 clamps                      tick, low, data nibbles and fixed pause outside their ranges are clamped and counted
  E07 low time                    5..11 ticks, exact on the grid
  E08 fixed pause                 12, 100 and 768 ticks
  E09 constant length             every message F ticks sync to sync; pauses clamped to 12 / 768 and counted
  E10 feed boundary               a word in H2C 47 cycles before the pad's sync fall is sent in that message, 45 is not, 46
                                  is when that fall is an odd number of cycles after the first sync fall
  E11 repeat                      no new word: the last message again, on the same grid, counted
  E12 one-shot end and restart    the terminator, HALT, a bare CTRL.run sends the next transmission
  E13 first word                  no deadline: t0 + 286 + s for a word queued before the run or within 27 + s cycles of it,
                                  the sync fall 259-260 cycles after a word that arrives later, in every configuration
  E14 configuration change        a new tick, low or data count applies from the next message, the grid carried on; each of
                                  the five words is read at its own fixed point (315, 307, 299, 291 and 283 cycles before the
                                  pad's sync fall), both sides
  E15 TIME wrap                   a transmission across 2^32
  E16 neighbour                   thread 1 running a pin / memory / timed-write loop: edges identical
  E17 random                      seeded random streams (tick, low, data count, pause, CRC method, words) against the model
  E18 headroom                    the shortest tick the code itself keeps up with, worst-case words, LOW 5 and 11 (a build
                                  with TICK_MIN lowered); not contract
  E19 mutants                     text mutants of the file; every one killed by its designated scenario
S* (marked slow): S1 tick sweep  S2 random streams  S3 feed boundary at five ticks  S4 constant lengths

Run: pytest test/tempo_tb/tests/test_sent_iss.py -q [-s to see the numbers] [--runslow]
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

from tempo_tb.models import sent as S

# ---------------------------------------------------------------------------
# The firmware's published numbers (header of fw/examples/sent_tx.s), duplicated on purpose
# ---------------------------------------------------------------------------

FW = REPO_ROOT / "fw" / "examples" / "sent_tx.s"
PIN, IRQ_PIN = 10, 9
V_TICK, V_NDATA, V_LOW, V_PAUSE, V_MODE = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10
CNT_MSG, CNT_REP, CNT_CLAMP, CNT_PCLAMP = 0xF40, 0xF44, 0xF48, 0xF4C
TQ_DEF = 150 * 256
TQ_MIN, TQ_MAX = 120 * 256, 5400 * 256
LOW_DEF, LOW_MIN, LOW_MAX = 5, 5, 11
N_DEF, N_MAX = 6, 6
PAUSE_MIN, PAUSE_MAX = 12, 768
REPEAT = 0x10
CRC_REC, CRC_LEG, CRC_HOST = 0, 1, 2
FIRST_QUEUED = 286                 # first sync fall - t0, word queued before the run (+ s)
FIRST_LATE = (259, 260)            # first sync fall - arrival, a word that comes more than FIRST_HOLD + s cycles after the run
FIRST_HOLD = 27                    # a first word up to FIRST_HOLD + s cycles after the run still gives t0 + FIRST_QUEUED + s
FEED = 47                          # a word in H2C this many cycles before the pad's sync fall is sent in that message (46: when
                                   # that fall is an odd number of cycles after the first sync fall; 45: never)
HALT_AFTER_RISE = 4                # IRQ (HALT) - the terminating rise on the pad
HEADROOM = {5: 12, 11: 20}          # LOW -> the shortest tick (cycles) the code keeps up with, worst-case words; not contract
START, CFGLEAD, FEED_EQU = 256, 320, 48   # the .equ values behind FIRST_QUEUED, CFG_READ and FEED
CFG_READ = {V_TICK: 315, V_NDATA: 307, V_LOW: 299, V_PAUSE: 291, V_MODE: 283}   # a host write this many cycles before the
                                   # pad's sync fall applies to that message (one cycle less too when the fall is odd)

COMBOS = [(1000, False), (1000, True), (1001, False), (1001, True)]
x4 = pytest.mark.parametrize("time0,flip", COMBOS, ids=["t1000", "t1000-flip", "t1001", "t1001-flip"])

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
    """The firmware with `.equ NAME, value` lines replaced (exactly one match each) and/or exact-text edits (old, new; exactly
    one match each) -- build-time variants and mutants."""
    text = FW_TEXT
    for k, v in (equs or {}).items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1, f".equ {k}: {n} matches"
    for old, new in edits:
        assert text.count(old) == 1, f"{old.splitlines()[0]!r}: {text.count(old)} matches"
        text = text.replace(old, new, 1)
    return text_words(text)


SHIPPED = file_words()


# ---------------------------------------------------------------------------
# Messages and the expected pulses
# ---------------------------------------------------------------------------

def word(status: int, data, crc: int | None = None) -> int:
    """The H2C word of a message: [3:0] status, data nibble k (1 first) in [4k+3:4k], the host's CRC nibble above the data."""
    w = status & 15
    for k, d in enumerate(data, 1):
        w |= (d & 15) << (4 * k)
    if crc is not None:
        w |= (crc & 15) << (4 * (len(data) + 1))
    return w


def nibbles(w: int, n: int) -> tuple[int, list[int]]:
    return w & 15, [(w >> (4 * k)) & 15 for k in range(1, n + 1)]


@dataclass(frozen=True)
class Cfg:
    tq: int = TQ_DEF
    n: int = N_DEF
    low: int = LOW_DEF
    pause: int = 0                 # 0, a fixed tick count, or 0x8000 | F
    mode: int = REPEAT | CRC_REC

    def mem(self) -> dict:
        return {V_TICK: self.tq, V_NDATA: self.n, V_LOW: self.low, V_PAUSE: self.pause, V_MODE: self.mode}

    @property
    def crc_mode(self) -> int:
        return self.mode & 3

    def clamped(self) -> "Cfg":
        """The configuration the firmware header says is in force for these host words."""
        tq = min(max(self.tq, TQ_MIN), TQ_MAX)
        low = min(max(self.low, LOW_MIN), LOW_MAX)
        n = min(max(self.n, 1), N_MAX)
        p = self.pause & 0xFFFF
        if p and not p & 0x8000:
            p = min(max(p, PAUSE_MIN), PAUSE_MAX)
        return Cfg(tq, n, low, p, self.mode)


def crc_of(w: int, cfg: Cfg) -> int:
    _, data = nibbles(w, cfg.n)
    if cfg.crc_mode == CRC_REC:
        return S.crc4(data, "recommended")
    if cfg.crc_mode == CRC_LEG:
        return S.crc4(data, "legacy")
    return (w >> (4 * (cfg.n + 1))) & 15


def pulses_of(w: int, cfg: Cfg) -> list[int]:
    """The pulse lengths (ticks) of one message of word w under the configuration in force `cfg` (already clamped)."""
    st, data = nibbles(w, cfg.n)
    crc = crc_of(w, cfg)
    p = [56, 12 + st] + [12 + d for d in data] + [12 + crc]
    if cfg.pause:
        if cfg.pause & 0x8000:
            pz = (cfg.pause & 0x7FFF) - sum(p)
            p.append(min(max(pz, PAUSE_MIN), PAUSE_MAX))
        else:
            p.append(cfg.pause)
    return p


def grid(msgs, t0: int, *, terminator: bool) -> list[tuple[int, int]]:
    """The contract's pad edges [(cycle, level)] of a transmission: msgs = [(pulses, Cfg in force)]; terminator = the one-shot
    end's last falling edge (and its rise)."""
    out, a = [], 0
    for pulses, cfg in msgs:
        for p in pulses:
            out += [(t0 + a // 256, 0), (t0 + (a + cfg.low * cfg.tq) // 256, 1)]
            a += p * cfg.tq
    if terminator:
        cfg = msgs[-1][1]
        out += [(t0 + a // 256, 0), (t0 + (a + cfg.low * cfg.tq) // 256, 1)]
    return out


# ---------------------------------------------------------------------------
# The ISS rig
# ---------------------------------------------------------------------------

@dataclass
class Run:
    t0: int
    m: object = None
    halt: int | None = None
    end: int = 0
    edges: list = field(default_factory=list)       # pin 10 [(time, level)]
    irq: int | None = None
    other: set = field(default_factory=set)
    late: bool = False
    pushes: list = field(default_factory=list)
    cnt: dict = field(default_factory=dict)

    @property
    def falls(self) -> list[int]:
        return [t for t, v in self.edges if v == 0]

    @property
    def rises(self) -> list[int]:
        return [t for t, v in self.edges if v == 1]


def new_machine(words, *, time0: int = 1000, flip: bool = False, mem=None, thread1=None) -> iss.Machine:
    m = iss.Machine()
    m.load_words(list(words))
    for a, v in (mem or {}).items():
        m.write_word(a, v & 0xFFFFFFFF)
    m.align_start(time0)
    if flip:
        m.slot_phase ^= 1
    m.write_csr(0x0C, 0x200)                         # IRQ_MASK: any thread halted -> pad 9
    if thread1 is not None:
        m.load_words(list(thread1), 0x200)
        m.threads[1].pc = 0x200
        m.threads[1].run = True
    return m


def snap(m, t0: int, pushes=()) -> Run:
    r = Run(t0=t0, m=m)
    log = m.pin_log
    r.halt = m.time if m.threads[0].halted else None
    r.end = m.time
    r.edges = [(t, v) for (t, p, v) in log if p == PIN]
    r.irq = next((t for (t, p, v) in log if p == IRQ_PIN and v == 1), None)
    r.other = {p for (t, p, v) in log if p >= 8} - {PIN, IRQ_PIN}
    r.late = bool(m.threads[0].late)
    r.pushes = list(pushes)
    r.cnt = {k: m.read_word(a) for k, a in (("msg", CNT_MSG), ("rep", CNT_REP), ("clamp", CNT_CLAMP), ("pclamp", CNT_PCLAMP))}
    return r


def play(words=SHIPPED, *, cfg: Cfg = Cfg(), preload=(), at=(), mem_at=(), time0: int = 1000, flip: bool = False,
         cycles: int | None = None, until_falls: int | None = None, max_cycles: int = 3_000_000, thread1=None,
         jumps=(), feed=()) -> Run:
    """Run the firmware from t0 = time0.  `preload` words are pushed before the run bit; `at` = [(rel, word)] pushed when
    TIME - time0 >= rel (before the step_cycle that executes that TIME); `mem_at` = [(rel, addr, value)] host word writes;
    `jumps` = [(rel, J)]: TIME += J then (white box: TIME far from t0); `feed` = words pushed one at a time whenever H2C holds
    fewer than 4 (a host that keeps the FIFO topped up).  Stops at the HALT (+6 cycles), after `cycles`, when pin 10 has made
    `until_falls` falls, or at max_cycles."""
    m = new_machine(words, time0=time0, flip=flip, mem=cfg.mem(), thread1=thread1)
    pushes = []
    for w in preload:
        assert m.push(w), "preload refused"
        pushes.append(m.time)
    m.threads[0].run = True
    at = sorted(at, key=lambda x: x[0])
    mem_at = sorted(mem_at, key=lambda x: x[0])
    jumps = sorted(jumps, key=lambda x: x[0])
    feed = list(feed)
    nf = 0
    limit = cycles if cycles is not None else max_cycles
    for _ in range(limit):
        rel = m.time - time0
        while jumps and rel >= jumps[0][0]:
            m.time += jumps.pop(0)[1]
        while at and rel >= at[0][0]:
            assert m.push(at.pop(0)[1]), "H2C full"
            pushes.append(m.time)
        while mem_at and rel >= mem_at[0][0]:
            _, a, v = mem_at.pop(0)
            m.write_word(a, v)
        if feed and len(m.h2c) < 4:
            m.push(feed.pop(0))
            pushes.append(m.time)
        n0 = len(m.pin_log)
        m.step_cycle()
        if until_falls is not None and len(m.pin_log) != n0:
            nf += sum(1 for (t, p, v) in m.pin_log[n0:] if p == PIN and v == 0)
            if nf >= until_falls:
                break
        if m.threads[0].halted:
            for _ in range(6):
                m.step_cycle()
            break
    return snap(m, time0, pushes)


def decode(run: Run, cfg: Cfg, *, end: int | None = None, constant_len=None, raw: bool = False):
    c = cfg if raw else cfg.clamped()
    method = {CRC_REC: "recommended", CRC_LEG: "legacy"}.get(c.crc_mode, "recommended")
    return S.decode(run.edges, n_data=c.n, tick_nominal=c.tq / 256, pause=bool(c.pause), crc_method=method,
                    constant_len=constant_len, end=end if end is not None else run.end)


def assert_clean(problems: list[str], limit: int = 12) -> None:
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems[:limit])


def check_stream(run: Run, msgs_words, cfg: Cfg, label: str, *, terminator: bool, t0_fall: int | None = None,
                 crc_ok: bool = True, cfgs=None, raw: bool = False, allow=()) -> list[str]:
    """The common checks of a run: no LATE, only pin 10 (and IRQ) moved, the pad edges are exactly the 24.8 grid of the
    expected messages, and the model's receiver decodes exactly those messages with no violation (CRC failures expected only
    when `crc_ok` is False).  `cfgs` = one Cfg per message (a configuration change), default `cfg` for all."""
    p = []
    if run.late:
        p.append(f"{label}: LATE set")
    if run.other:
        p.append(f"{label}: pins moved {sorted(run.other)}")
    if not run.edges or run.edges[0][1] != 1:
        p.append(f"{label}: the line does not start by going high: {run.edges[:2]}")
        return p
    cs = [c if raw else c.clamped() for c in (cfgs or [cfg] * len(msgs_words))]
    msgs = [(pulses_of(w, c), c) for w, c in zip(msgs_words, cs)]
    falls = run.falls
    if not falls:
        return p + [f"{label}: no falling edge"]
    t0 = falls[0]
    if t0_fall is not None and t0 != t0_fall:
        p.append(f"{label}: first sync fall at {t0}, expected {t0_fall}")
    want = grid(msgs, t0, terminator=terminator)
    got = run.edges[1:1 + len(want)]
    if got != want:
        bad = next(i for i, (g, w) in enumerate(zip(got + [None] * len(want), want)) if g != w)
        p.append(f"{label}: edge {bad} {got[bad] if bad < len(got) else None} != grid {want[bad]} "
                 f"({len(got)} edges, {len(want)} expected)")
    if terminator and len(run.edges) != 1 + len(want):
        p.append(f"{label}: {len(run.edges) - 1 - len(want)} edges after the terminator")
    # the receiver, up to the fall that closes the last expected message (complete messages only)
    total = sum(len(m[0]) for m in msgs)
    end = falls[total] + 1 if len(falls) > total else run.end
    res = decode(run, cs[0], end=end, raw=raw)
    kinds = [v.kind for v in res.violations if v.kind not in ("TRUNCATED", *allow) and (crc_ok or v.kind != "CRC")]
    if kinds:
        p.append(f"{label}: receiver violations {sorted(set(kinds))}: {res.violations[:2]}")
    got_m = [(mm.status, tuple(mm.data)) for mm in res.messages]
    want_m = [(nibbles(w, c.n)[0], tuple(nibbles(w, c.n)[1])) for w, c in zip(msgs_words, cs)]
    if got_m[:len(want_m)] != want_m:
        p.append(f"{label}: decoded {got_m[:4]} != sent {want_m[:4]}")
    if crc_ok and not all(mm.crc_ok for mm in res.messages[:len(want_m)]):
        p.append(f"{label}: CRC rejected by the receiver")
    return p


def run_oneshot(words_fw, msgs, cfg: Cfg, **kw) -> Run:
    """One-shot mode, `msgs` fed by a host that keeps H2C topped up.  The cycle budget, unless given, is twice the length of
    the transmission the header predicts plus 50000 cycles: a firmware that hangs fails fast."""
    c = cfg.clamped()
    ticks = sum(sum(pulses_of(w, c)) for w in msgs) + 30
    kw.setdefault("max_cycles", 2 * ticks * c.tq // 256 + 50_000)
    return play(words_fw, cfg=Cfg(cfg.tq, cfg.n, cfg.low, cfg.pause, cfg.mode & ~REPEAT), preload=msgs[:4], feed=msgs[4:],
                **kw)


# ---------------------------------------------------------------------------
# Scenarios: each returns the problems it finds in the firmware `fw`; the tests assert them empty and the killers run the
# same scenarios on the mutants.
# ---------------------------------------------------------------------------

REF = [word(0, [1, 2, 3, 4, 7, 0]), word(0xA, [0xF, 0xE, 0xD, 0xC, 0xB, 0xA]), word(5, [0, 0, 0, 0, 0, 0])]


def sc_reference(fw, time0=1000, flip=False) -> list[str]:
    cfg = Cfg(mode=CRC_REC)
    r = run_oneshot(fw, REF, cfg, time0=time0, flip=flip)
    s = 1 if flip else 0
    p = check_stream(r, REF, cfg, "reference", terminator=True, t0_fall=time0 + FIRST_QUEUED + s)
    if r.halt is None or r.irq is None:
        return p + ["reference: no HALT"]
    if not r.rises or not r.falls:
        return p + ["reference: no edge on pin 10"]
    if r.irq - r.rises[-1] != HALT_AFTER_RISE:
        p.append(f"reference: IRQ - terminating rise {r.irq - r.rises[-1]} != {HALT_AFTER_RISE}")
    if r.m.threads[0].haltcode != 0:
        p.append("reference: HALT code")
    if r.cnt["msg"] != 3 or r.cnt["rep"] or r.cnt["clamp"]:
        p.append(f"reference: counters {r.cnt}")
    if r.edges[0][0] - time0 > 40:
        p.append(f"reference: line high only at {r.edges[0][0] - time0}")
    lows = {f2 - f1 for f1, f2 in zip(r.falls, r.rises[1:])}
    if lows != {LOW_DEF * 150}:
        p.append(f"reference: lows {sorted(lows)}")
    return p


def sc_values(fw) -> list[str]:
    msgs = [word(v, [(v + k) % 16 for k in range(6)]) for v in range(16)]
    return check_stream(run_oneshot(fw, msgs, Cfg(tq=120 * 256)), msgs, Cfg(tq=120 * 256), "values", terminator=True)


def rand_words(seed: int, k: int, n: int, host_crc: bool = False) -> list[int]:
    rnd = random.Random(seed)
    out = []
    for _ in range(k):
        data = [rnd.randrange(16) for _ in range(n)]
        out.append(word(rnd.randrange(16), data, rnd.randrange(16) if host_crc else None))
    return out


def sc_crc(fw, mode: int, seed: int = 1, k: int = 24) -> list[str]:
    cfg = Cfg(tq=120 * 256, mode=mode)
    msgs = rand_words(seed, k, 6, host_crc=(mode == CRC_HOST))
    r = run_oneshot(fw, msgs, cfg)
    if mode == CRC_HOST:
        p = check_stream(r, msgs, cfg, f"crc{mode}", terminator=True, crc_ok=False)
        # the host's nibble on the wire, whatever it is
        res = decode(r, cfg, end=r.falls[-1] + 1)
        got = [mm.crc for mm in res.messages]
        want = [(w >> 28) & 15 for w in msgs]
        if got != want:
            p.append(f"crc{mode}: CRC nibbles {got[:6]} != the host's {want[:6]}")
        return p
    return check_stream(r, msgs, cfg, f"crc{mode}", terminator=True)


def sc_ndata(fw, n: int) -> list[str]:
    cfg = Cfg(tq=120 * 256, n=n)
    msgs = rand_words(100 + n, 4, n)
    return check_stream(run_oneshot(fw, msgs, cfg), msgs, cfg, f"n{n}", terminator=True)


def sc_tick(fw, tq: int, k: int = 2, n: int = 6) -> list[str]:
    cfg = Cfg(tq=tq, n=n)
    msgs = rand_words(tq, k, n)
    return check_stream(run_oneshot(fw, msgs, cfg), msgs, cfg, f"tq {tq / 256}", terminator=True)


def sc_low(fw, low: int) -> list[str]:
    cfg = Cfg(tq=37_000, low=low)              # 144.53 cycles: a fractional tick
    msgs = rand_words(low, 2, 6)
    r = run_oneshot(fw, msgs, cfg)
    return check_stream(r, msgs, cfg, f"low {low}", terminator=True)


def sc_pause(fw, pause: int) -> list[str]:
    cfg = Cfg(tq=120 * 256, pause=pause)
    msgs = rand_words(pause, 3, 6)
    r = run_oneshot(fw, msgs, cfg)
    p = check_stream(r, msgs, cfg, f"pause {pause:#x}", terminator=True)
    c = cfg.clamped()
    if c.pause & 0x8000:
        res = decode(r, cfg, end=r.falls[-1] + 1, constant_len=c.pause & 0x7FFF)
        F = c.pause & 0x7FFF
        fits = all(PAUSE_MIN <= F - sum(pulses_of(w, c)[:-1]) <= PAUSE_MAX for w in msgs)
        if fits and [v.kind for v in res.violations if v.kind == "LENGTH"]:
            p.append(f"pause {pause:#x}: LENGTH violations {res.violations[:2]}")
    return p


def sc_clamps(fw) -> list[str]:
    """Every host field out of range is clamped (the run is then exactly the clamped configuration's) and counted once per
    field per message."""
    p = []
    for host, nfields in ((Cfg(tq=TQ_MIN - 1), 1), (Cfg(tq=TQ_MAX + 1, n=1), 1), (Cfg(tq=120 * 256, low=4), 1),
                          (Cfg(tq=120 * 256, low=12), 1), (Cfg(tq=120 * 256, n=0), 1), (Cfg(tq=120 * 256, n=7), 1),
                          (Cfg(tq=120 * 256, pause=11), 1), (Cfg(tq=120 * 256, pause=769), 1),
                          (Cfg(tq=1, low=0, n=9, pause=1000), 4)):
        c = host.clamped()
        msgs = rand_words(7, 2, c.n)
        r = run_oneshot(fw, msgs, host)
        p += check_stream(r, msgs, host, f"clamp {host}", terminator=True)
        if r.cnt["clamp"] != nfields * 3:          # read before each of the 2 messages and once more before the end
            p.append(f"clamp {host}: CNT_CLAMP {r.cnt['clamp']} != {nfields * 3}")
    return p


def sc_constlen(fw) -> list[str]:
    """F = 282 ticks fits every message of six data nibbles with a pause of at least 12 (56 + 8 x 27 = 272 <= 270?  no: the
    longest message without its pause is 272, so 284 is the least F that always fits); F = 200 forces 12 (clamped), F = 2000
    forces 768 (clamped), each counted."""
    p = []
    cfg = Cfg(tq=120 * 256, pause=0x8000 | 284)
    msgs = rand_words(3, 3, 6) + [word(15, [15] * 6), word(0, [0] * 6)]
    r = run_oneshot(fw, msgs, cfg)
    p += check_stream(r, msgs, cfg, "const 284", terminator=True)
    res = decode(r, cfg, end=r.falls[-1] + 1, constant_len=284)
    if any(v.kind == "LENGTH" for v in res.violations):
        p.append(f"const 284: LENGTH {res.violations[:2]}")
    syncs = [mm.t_sync for mm in res.messages]
    if [b - a for a, b in zip(syncs, syncs[1:])] != [284 * 120] * (len(syncs) - 1):
        p.append(f"const 284: sync to sync {[b - a for a, b in zip(syncs, syncs[1:])]}")
    if r.cnt["pclamp"]:
        p.append(f"const 284: CNT_PCLAMP {r.cnt['pclamp']}")
    for F in (200, 2000):
        cfg = Cfg(tq=120 * 256, pause=0x8000 | F)
        msgs = rand_words(F, 3, 6) + [word(15, [15] * 6), word(0, [0] * 6)]
        r = run_oneshot(fw, msgs, cfg)
        p += check_stream(r, msgs, cfg, f"const {F}", terminator=True)
        k = sum(1 for w in msgs if not PAUSE_MIN <= F - sum(pulses_of(w, cfg.clamped())[:-1]) <= PAUSE_MAX)
        if r.cnt["pclamp"] != k or not k:
            p.append(f"const {F}: CNT_PCLAMP {r.cnt['pclamp']} != {k}")
    return p


def ref_sync2(fw, flip: bool) -> int:
    """The pad cycle of message 2's sync fall in the repeat run of an all-zero word."""
    r = play(fw, cfg=Cfg(), preload=[0], flip=flip, until_falls=11)
    return r.falls[9]


def sc_feed(fw, flip: bool = False, tq: int = TQ_DEF) -> list[str]:
    """Message 1 = 0, a word pushed e cycles before message 2's sync fall on the pad: e = FEED (47) sends it in message 2,
    FEED - 2 (45) repeats message 1 there (and sends the new word in message 3); at FEED - 1 (46) it is sent exactly when the
    sync fall lies an odd number of cycles after the transmission's first sync fall (the feed-point WAITT then completes one
    cycle late, the thread issuing every other cycle)."""
    p = []
    cfg = Cfg(tq=tq)
    r0 = play(fw, cfg=cfg, preload=[0], flip=flip, until_falls=11)
    if len(r0.falls) < 11:
        return ["feed: no second message"]
    F0, F2 = r0.falls[0], r0.falls[9]
    new = word(15, [15, 15, 15, 15, 15, 0])
    for e, used in ((FEED, True), (FEED - 1, (F2 - F0) % 2 == 1), (FEED - 2, False)):
        r = play(fw, cfg=cfg, preload=[0], at=[(F2 - e - 1000, new)], flip=flip, until_falls=30)
        seq = [0, new] if used else [0, 0, new]
        p += check_stream(r, seq, cfg, f"feed e={e} flip={flip}", terminator=False)
    return p


def sc_repeat(fw) -> list[str]:
    cfg = Cfg(tq=120 * 256)
    w = word(3, [1, 4, 1, 5, 9, 2])
    r = play(fw, cfg=cfg, preload=[w], until_falls=9 * 4 + 1)
    p = check_stream(r, [w] * 4, cfg, "repeat", terminator=False)
    if r.cnt["rep"] != 4:                       # messages 2..4 and the 5th, whose sync fall ends the run
        p.append(f"repeat: CNT_REP {r.cnt['rep']} != 4")
    if r.halt is not None:
        p.append("repeat: halted")
    return p


def sc_end_restart(fw) -> list[str]:
    """One-shot: two messages, HALT; then a word and a bare CTRL.run: a second transmission, its own first fall."""
    cfg = Cfg(tq=120 * 256, mode=CRC_REC)
    msgs = rand_words(5, 2, 6)
    r = run_oneshot(fw, msgs, cfg)
    p = check_stream(r, msgs, cfg, "end", terminator=True)
    if r.halt is None:
        return p + ["end: no HALT"]
    m = r.m
    m.push(msgs[0])
    n0 = len(m.pin_log)
    m.write_csr(0x02, 1)                      # CTRL.run0
    t_run = m.time
    for _ in range(100_000):
        m.step_cycle()
        if m.threads[0].halted:
            break
    ev = [(t, v) for (t, pn, v) in m.pin_log[n0:] if pn == PIN]
    f = [t for t, v in ev if v == 0]
    if not f or not m.threads[0].halted:
        return p + ["restart: nothing sent or no HALT"]
    r2 = Run(t0=t_run, m=m, edges=[(t_run, 1)] + ev, late=bool(m.threads[0].late), end=m.time)
    p += check_stream(r2, msgs[:1], cfg, "restart", terminator=True)
    return p


def sc_first_word(fw, a: int, flip: bool = False, cfg: Cfg = Cfg(mode=CRC_REC)) -> list[str]:
    """The first word has no deadline: queued before the run or within FIRST_HOLD + s cycles of it, the sync fall is at
    t0 + FIRST_QUEUED + s; later, FIRST_LATE cycles after the word arrives; the same in every configuration (the RDTIME that
    sets the cursor comes before the configuration is read)."""
    r = play(fw, cfg=cfg, at=[(a, REF[0])], flip=flip, cycles=40_000)
    if not r.falls:
        return [f"first a={a}: no fall"]
    s = 1 if flip else 0
    if a <= FIRST_HOLD + s:
        d, (lo, hi) = r.falls[0] - r.t0, (FIRST_QUEUED + s, FIRST_QUEUED + s)
    else:
        d, (lo, hi) = r.falls[0] - r.pushes[0], FIRST_LATE
    if not lo <= d <= hi:
        return [f"first a={a} flip={flip}: sync fall {d}, expected {lo}..{hi}"]
    return []


def sc_config_change(fw) -> list[str]:
    """Message 1 at 150 cycles / low 5 / six nibbles; during it the host writes tick 172.5, low 7, three nibbles: message 2
    and 3 use them, the grid carried on from message 1 (the fraction too)."""
    c1 = Cfg(tq=150 * 256, mode=CRC_REC)
    c2 = Cfg(tq=44_160, n=3, low=7, mode=CRC_REC)
    msgs = [word(1, [2, 3, 4, 5, 6, 7]), word(8, [9, 10, 11]), word(12, [13, 14, 15])]
    r = play(fw, cfg=c1, preload=msgs, mem_at=[(2000, V_TICK, c2.tq), (2000, V_LOW, 7), (2000, V_NDATA, 3)])
    p = []
    if r.halt is None:
        return ["config: no HALT"]
    falls = r.falls
    cs = [c1.clamped(), c2.clamped(), c2.clamped()]
    want = grid([(pulses_of(w, c), c) for w, c in zip(msgs, cs)], falls[0], terminator=True)
    if r.edges[1:] != want:
        p.append(f"config: edges differ from the grid ({len(r.edges) - 1} vs {len(want)})")
    if r.late:
        p.append("config: LATE")
    return p


CFG_CHANGE = {V_TICK: ("tq", 160 * 256), V_NDATA: ("n", 3), V_LOW: ("low", 9), V_PAUSE: ("pause", 100),
              V_MODE: ("mode", REPEAT | CRC_LEG)}


def sc_config_read(fw, addr: int, flip: bool = False, tq: int = TQ_DEF) -> list[str]:
    """Repeat mode, the word 0.  The host writes one configuration word e cycles before message 2's sync fall on the pad:
    e = CFG_READ[addr] applies from message 2, CFG_READ[addr] - 2 from message 3, CFG_READ[addr] - 1 from message 2 exactly
    when that fall is an odd number of cycles after the first (the CFGLEAD wait then ends one cycle late)."""
    c1 = Cfg(tq=tq)
    field_, val = CFG_CHANGE[addr]
    c2 = Cfg(**{**c1.__dict__, field_: val})
    r0 = play(fw, cfg=c1, preload=[0], flip=flip, until_falls=11)
    F0, F2 = r0.falls[0], r0.falls[9]
    R = CFG_READ[addr]
    p = []
    for e, applies in ((R, True), (R - 1, (F2 - F0) % 2 == 1), (R - 2, False)):
        cfgs = [c.clamped() for c in ([c1, c2, c2] if applies else [c1, c1, c2])]
        other = [c.clamped() for c in ([c1, c1, c2] if applies else [c1, c2, c2])]
        want = grid([(pulses_of(0, c), c) for c in cfgs], F0, terminator=False)
        if want == grid([(pulses_of(0, c), c) for c in other], F0, terminator=False):
            return [f"config read {addr:#x}: the change is not visible in the grid"]
        r = play(fw, cfg=c1, preload=[0], flip=flip, until_falls=len(want) // 2 + 1, mem_at=[(F2 - e - 1000, addr, val)])
        label = f"config read {addr:#x} e={e} flip={flip} tq={tq / 256}"
        if r.edges[1:1 + len(want)] != want:
            p.append(f"{label}: the edges are not the grid of the change applying from message {2 if applies else 3}")
        if r.late:
            p.append(f"{label}: LATE")
    return p


def sc_wrap(fw) -> list[str]:
    msgs = rand_words(9, 3, 6)
    cfg = Cfg(tq=37_000)
    r = run_oneshot(fw, msgs, cfg, time0=2**32 - 20_000)
    return check_stream(r, msgs, cfg, "wrap", terminator=True)


P1_TEXT = """
t1:   li r1, 0x1234
loop: sw r1, [r0 + 0xE00]
      lw r2, [r0 + 0xE00]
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
    msgs = rand_words(4, 3, 6)
    cfg = Cfg(tq=120 * 256)
    t1 = tasm.assemble(P1_TEXT)
    a = run_oneshot(fw, msgs, cfg)
    b = run_oneshot(fw, msgs, cfg, thread1=t1)
    p = check_stream(a, msgs, cfg, "solo", terminator=True)
    if a.edges != b.edges:
        p.append("neighbour: pin 10 edges differ with thread 1 running")
    if b.late:
        p.append("neighbour: LATE")
    return p


def sc_random(fw, seed: int, k: int = 6) -> list[str]:
    rnd = random.Random(seed)
    tq = rnd.choice([TQ_MIN, TQ_DEF, 37_000, 44_160, rnd.randrange(TQ_MIN, 600 * 256)])
    n = rnd.randrange(1, 7)
    low = rnd.randrange(LOW_MIN, LOW_MAX + 1)
    pause = rnd.choice([0, 0, rnd.randrange(PAUSE_MIN, 200), 0x8000 | rnd.randrange(150, 300)])
    mode = rnd.choice([CRC_REC, CRC_LEG, CRC_HOST])
    cfg = Cfg(tq, n, low, pause, mode)
    msgs = rand_words(seed, k, n, host_crc=(mode == CRC_HOST))
    r = run_oneshot(fw, msgs, cfg)
    return check_stream(r, msgs, cfg, f"random {seed} {cfg}", terminator=True, crc_ok=(mode != CRC_HOST))


# ---------------------------------------------------------------------------
# E00 header, code and model API
# ---------------------------------------------------------------------------

def test_e00_model_api():
    for name in ("decode", "crc4", "message_ticks", "ideal_edges", "SYNC_TICKS", "NIBBLE_BASE", "LOW_MIN_TICKS",
                 "PAUSE_MIN_TICKS", "PAUSE_MAX_TICKS", "CLOCK_TOL", "CAL_SUCC_TOL"):
        assert hasattr(S, name), name
    assert S.SYNC_TICKS == 56 and S.NIBBLE_BASE == 12 and S.LOW_MIN_TICKS == 5
    edges = S.ideal_edges(S.message_ticks(1, [2, 3]), tick=150)
    res = S.decode(edges, n_data=2, tick_nominal=150)
    assert [(m.status, tuple(m.data), m.crc_ok) for m in res.messages] == [(1, (2, 3), True)]


def test_e00_header_matches_code():
    equs = dict(re.findall(r"^\.equ\s+(\w+),\s*([^;\n]*?)\s*(?:;.*)?$", FW_TEXT, re.M))
    want = {"PIN_M": "1<<PIN_UO2", "SYNC_T": "56", "NIB0_T": "12", "CRC_POLY": "0xD", "CRC_SEED": "3",
            "TICK_DEF": "150*256", "TICK_MIN": "120*256", "TICK_MAX": "5400*256", "LOW_MIN": "5", "LOW_MAX": "11",
            "NDATA_MAX": "6", "PAUSE_MIN": "12", "PAUSE_MAX": "768", "START": str(START), "CFGLEAD": str(CFGLEAD),
            "FEED": str(FEED_EQU)}
    for k, v in want.items():
        assert equs.get(k) == v, (k, equs.get(k), v)
    flat = re.sub(r"\s*\n;\s*", " ", HEADER)
    for s in [f"{FIRST_QUEUED} + s cycles after the CTRL write", f"{FIRST_LATE[0]}-{FIRST_LATE[1]} cycles after",
              f"{FEED} cycles before", f"{HALT_AFTER_RISE} cycles after the terminating rise", "t0 + floor(A / 256)",
              "2.4 us .. 108 us", "read " + ", ".join(str(CFG_READ[a]) for a in (V_TICK, V_NDATA, V_LOW, V_PAUSE)) +
              f" and {CFG_READ[V_MODE]} cycles before", f"CFGLEAD = {CFGLEAD} cycles",
              f"{HEADROOM[5]} cycles per tick at LOW 5 and {HEADROOM[11]} at LOW 11"]:
        assert flat.count(s) >= 1, s
    assert file_words() == tuple(tasm.assemble_file(FW))
    m = new_machine(SHIPPED)
    assert [m.read_word(a) for a in (V_TICK, V_NDATA, V_LOW, V_PAUSE, V_MODE)] == [TQ_DEF, N_DEF, LOW_DEF, 0, REPEAT]


def test_e00_crc_unit_seed_is_the_standard_seed_times_x4():
    """The firmware's CRC_SEED 3 and its legacy step (three zero bits) against the model's CRC from the J2716 seed 0101: the
    CRC unit (ISA.md 4.8, direct algorithm) with init 3 over the data nibbles gives the recommended CRC, three more zero bits
    give the legacy one -- checked here on the ISS's CRC unit for every one- and two-nibble message and 500 random ones."""
    rnd = random.Random(5)
    cases = [[a] for a in range(16)] + [[a, b] for a in range(16) for b in range(16)]
    cases += [[rnd.randrange(16) for _ in range(rnd.randrange(1, 7))] for _ in range(500)]
    for data in cases:
        src = ["li r1, 3", "crccfg r1", "li r1, 0xD", "crcpoly r1", "li r1, 3", "crcinit r1"]
        for d in data:
            src += [f"li r1, {d}", "crcfeed r1, 4"]
        src += ["crcrd r2", "crcfeed r0, 3", "crcrd r3", "halt 0"]
        m = iss.Machine()
        m.load_words(tasm.assemble("\n".join(src)))
        m.threads[0].run = True
        assert m.run_until_halted(10_000)
        r = m.regs(0)
        assert (r[2], r[3]) == (S.crc4(data, "recommended"), S.crc4(data, "legacy")), data


# ---------------------------------------------------------------------------
# E01-E18
# ---------------------------------------------------------------------------

@x4
def test_e01_reference(time0, flip):
    assert_clean(sc_reference(SHIPPED, time0, flip))


def test_e02_every_nibble_value():
    assert_clean(sc_values(SHIPPED))


@pytest.mark.parametrize("mode", [CRC_REC, CRC_LEG, CRC_HOST], ids=["recommended", "legacy", "host"])
def test_e03_crc_methods(mode):
    assert_clean(sc_crc(SHIPPED, mode))


@pytest.mark.parametrize("n", range(1, 7))
def test_e04_data_nibbles(n):
    assert_clean(sc_ndata(SHIPPED, n))


E05_TQ = [TQ_MIN, 32_563, TQ_DEF, 38_502, 44_160, 600 * 256, 4500 * 256, TQ_MAX]


@pytest.mark.parametrize("tq", E05_TQ, ids=[f"{t / 256:g}" for t in E05_TQ])
def test_e05_ticks(tq):
    assert_clean(sc_tick(SHIPPED, tq, k=1 if tq > 1000 * 256 else 2, n=2 if tq > 1000 * 256 else 6))


def test_e06_clamps():
    assert_clean(sc_clamps(SHIPPED))


@pytest.mark.parametrize("low", range(LOW_MIN, LOW_MAX + 1))
def test_e07_low_time(low):
    assert_clean(sc_low(SHIPPED, low))


@pytest.mark.parametrize("pause", [12, 100, 768])
def test_e08_fixed_pause(pause):
    assert_clean(sc_pause(SHIPPED, pause))


def test_e09_constant_length():
    assert_clean(sc_constlen(SHIPPED))


@pytest.mark.parametrize("tq", [TQ_DEF, 151 * 256], ids=["150", "151"])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_e10_feed_boundary(flip, tq):
    """At 150 cycles per tick every sync fall is an even number of cycles after the first (46 is late), at 151 message 2's is
    odd (46 is in time); 47 and 45 are the same at both."""
    assert_clean(sc_feed(SHIPPED, flip, tq=tq))


def test_e11_repeat():
    assert_clean(sc_repeat(SHIPPED))


def test_e12_end_and_restart():
    assert_clean(sc_end_restart(SHIPPED))


@pytest.mark.parametrize("a", [0, 5, 27, 28, 29, 30, 50, 1001])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_e13_first_word(a, flip):
    assert_clean(sc_first_word(SHIPPED, a, flip))


def test_e14_configuration_change():
    assert_clean(sc_config_change(SHIPPED))


@pytest.mark.parametrize("addr", [V_TICK, V_NDATA, V_LOW, V_PAUSE, V_MODE], ids=["tick", "ndata", "low", "pause", "mode"])
@pytest.mark.parametrize("tq", [TQ_DEF, 151 * 256], ids=["150", "151"])
def test_e14_configuration_read_point(addr, tq):
    assert_clean(sc_config_read(SHIPPED, addr, tq=tq))


def test_e15_time_wrap():
    assert_clean(sc_wrap(SHIPPED))


def test_e16_neighbour():
    assert_clean(sc_neighbour(SHIPPED))


@pytest.mark.parametrize("seed", range(4))
def test_e17_random(seed):
    assert_clean(sc_random(SHIPPED, seed))


def worst_word() -> int:
    """A message whose last data nibble and CRC are both 0 (the two shortest pulses right before the feed point)."""
    for w in range(1 << 24):
        _, data = nibbles(w, 6)
        if data[-1] == 0 and S.crc4(data, "recommended") == 0:
            return w
    raise AssertionError


@pytest.mark.parametrize("low", [5, 11])
def test_e18_headroom(low):
    """Not contract: with the worst words (the last data nibble and the CRC both 0), no pause, repeat mode and one-shot end,
    the code itself keeps the grid and LATE clear from HEADROOM[low] cycles per tick up to the clamp (a build with TICK_MIN
    lowered; every tick from there to 40 checked), and not at one cycle per tick less."""
    w = worst_word()
    def ok(t):
        fw = patched({"TICK_MIN": f"{t}*256"})
        cfg = Cfg(tq=t * 256, low=low)
        msgs = [w, w, w]
        r = run_oneshot(fw, msgs, cfg)
        return not check_stream(r, msgs, cfg, f"headroom {t}", terminator=True, raw=True, allow=("TICK_RANGE",))
    lo = HEADROOM[low]
    print(f"E18 headroom (low {low}): " + " ".join(f"{t}:{'ok' if ok(t) else 'LATE/off'}" for t in range(lo - 3, lo + 2)))
    assert all(ok(t) for t in range(lo, 41)) and not ok(lo - 1), low


# ---------------------------------------------------------------------------
# E19 mutants
# ---------------------------------------------------------------------------

def _problems(fn):
    def run(words):
        try:
            return fn(words)
        except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
            return [f"{type(e).__name__}: {str(e)[:160]}"]
    return run


KILLERS = {
    "ref": _problems(lambda w: sc_reference(w)),
    "values": _problems(sc_values),
    "crc": _problems(lambda w: sc_crc(w, CRC_REC)),
    "crc_legacy": _problems(lambda w: sc_crc(w, CRC_LEG)),
    "crc_host": _problems(lambda w: sc_crc(w, CRC_HOST)),
    "ndata": _problems(lambda w: sc_ndata(w, 1) + sc_ndata(w, 3)),
    "frac": _problems(lambda w: sc_low(w, 7)),
    "feed": _problems(lambda w: sc_feed(w)),
    "first": _problems(lambda w: sc_first_word(w, 50) + sc_first_word(w, 0) + sc_first_word(w, 50, cfg=Cfg(low=11, pause=0x8000 | 300))),
    "repeat": _problems(sc_repeat),
    "end": _problems(sc_end_restart),
    "clamps": _problems(sc_clamps),
    "pause": _problems(lambda w: sc_pause(w, 100) + sc_pause(w, 768)),
    "constlen": _problems(sc_constlen),
    "config": _problems(sc_config_change),
    "cfgread": _problems(lambda w: sc_config_read(w, V_TICK) + sc_config_read(w, V_MODE)),
}

MUTANTS = [
    ("sync_55", [], ("ref",), {"SYNC_T": 55}),
    ("nibble_base_11", [], ("ref",), {"NIB0_T": 11}),
    ("crc_poly_wrong", [], ("crc",), {"CRC_POLY": "0xB"}),
    ("crc_seed_5", [], ("crc",), {"CRC_SEED": 5}),
    ("crc_three_bits_per_nibble", [("        crcfeed r1, 4", "        crcfeed r1, 3")], ("crc",)),
    ("crc_covers_status",
     [("        li      r1, CRC_SEED\n        crcinit r1", "        li      r1, CRC_SEED\n        crcinit r1\n        andi    r1, r5, 15\n        crcfeed r1, 4")],
     ("crc",)),
    ("legacy_four_zero_bits", [("        crcfeed r0, 3", "        crcfeed r0, 4")], ("crc_legacy",)),
    ("legacy_is_recommended", [("        crcfeed r0, 3", "        nop")], ("crc_legacy",)),
    ("host_crc_from_status", [("crc2:   andi    r1, r4, 15", "crc2:   andi    r1, r5, 15")], ("crc_host",)),
    ("host_crc_mode_ignored", [("        bne     r2, r1, crc2", "        nop")], ("crc_host",)),
    ("rise_ignores_fraction", [("        lw      r2, [r0 + V_LQ]\n        add     r2, r2, r6\n        srli    r2, r2, 8\n        add     r2, r2, r3\n        setpt",
                                "        lw      r2, [r0 + V_LQ]\n        nop\n        srli    r2, r2, 8\n        add     r2, r2, r3\n        setpt")], ("frac",)),
    ("fraction_dropped", [("        andi    r6, r6, 0xFF\n        ret", "        li      r6, 0\n        ret")], ("frac",)),
    ("mul_shift_two", [("pm1:    slli    r2, r2, 1", "pm1:    slli    r2, r2, 2")], ("ref",)),
    ("data_skips_d1", [("        srli    r4, r5, 4                ; r4 = D1", "        srli    r4, r5, 8                ; r4 = D1")],
     ("ref",)),
    ("one_data_nibble_too_many", [("        lw      r1, [r0 + V_N]\n        sw      r1, [r0 + V_K]\ndl:",
                                   "        lw      r1, [r0 + V_N]\n        addi    r1, r1, 1\n        sw      r1, [r0 + V_K]\ndl:")],
     ("ndata",)),
    ("feed_late", [], ("feed",), {"FEED": 40}),
    ("feed_early", [], ("feed",), {"FEED": 60}),
    ("feed_wait_missing", [("        waitt   r2, 0                    ; FEED cycles", "        nop                              ; FEED cycles")],
     ("feed",)),
    ("start_short", [], ("first", "ref"), {"START": 200}),
    ("repeat_inverted", [("        bbc     r2, 4, finish", "        bbs     r2, 4, finish")], ("repeat", "ref")),
    ("repeat_not_counted", [("        lw      r2, [r0 + CNT_REP]       ; repeat the last message\n        addi    r2, r2, 1",
                             "        lw      r2, [r0 + CNT_REP]       ; repeat the last message\n        nop")], ("repeat",)),
    ("no_terminator", [("finish: li      r1, 0\n        call    pulse", "finish: li      r1, 0\n        nop")], ("end", "ref")),
    ("halt_before_the_rise", [("        waitt   r2, 2                    ; the rise is on the pad", "        nop")], ("ref",)),
    ("no_restart", [("        halt    0\n        b       start", "        halt    0\n        halt    2")], ("end",)),
    ("line_not_raised", [("start:  setp    PIN_M", "start:  nop")], ("ref",)),
    ("tick_min_unclamped", [("        bgeu    r1, r2, cf1", "        b       cf1")], ("clamps",)),
    ("tick_max_unclamped", [("        bgeu    r2, r1, cf2", "        b       cf2")], ("clamps",)),
    ("low_min_unclamped", [("        bgeu    r2, r4, cf3", "        b       cf3")], ("clamps",)),
    ("low_max_unclamped", [("        bgeu    r4, r2, cf4", "        b       cf4")], ("clamps",)),
    ("ndata_min_unclamped", [("        bgeu    r1, r2, cf6", "        b       cf6")], ("clamps",)),
    ("ndata_max_unclamped", [("        bgeu    r2, r1, cf7", "        b       cf7")], ("clamps",)),
    ("pause_min_unclamped", [("        bgeu    r1, r2, cf8", "        b       cf8")], ("clamps",)),
    ("pause_max_unclamped", [("        bgeu    r2, r1, cf10", "        b       cf10")], ("clamps",)),
    ("clamp_not_counted", [("cf1:    li      r2, TICK_MAX", "cf1:    li      r2, TICK_MAX\n        sw      r0, [r0 + CNT_CLAMP]")],
     ("clamps",)),
    ("pause_ignored", [("        bz      r2, mend", "        b       mend")], ("pause", "constlen")),
    ("constant_flag_ignored", [("        bbc     r2, 15, pfix", "        b       pfix")], ("constlen",)),
    ("constant_status_not_counted", [("        sub     r1, r1, r2               ; the status nibble", "        nop")], ("constlen",)),
    ("constant_crc_not_counted", [("        lw      r2, [r0 + V_CRC]\n        sub     r1, r1, r2", "        lw      r2, [r0 + V_CRC]\n        nop")],
     ("constlen",)),
    ("constant_min_unclamped", [("        bge     r1, r2, ps2", "        b       ps2")], ("constlen",)),
    ("constant_max_unclamped", [("        bge     r2, r1, pcall", "        b       pcall")], ("constlen",)),
    ("config_read_once", [("        call    config                   ; the configuration in force", "        nop                              ; the configuration in force")],
     ("config",)),
    ("config_read_early", [("        waitt   r2, 0                    ; CFGLEAD cycles", "        nop                              ; CFGLEAD cycles")],
     ("cfgread",)),
    ("config_snapshot_mode_late", [("        lw      r1, [r0 + V_MODE]\n        sw      r1, [r0 + V_MD]\n", ""),
                                   ("cf10:   sw      r1, [r0 + V_PS]\n        ret", "cf10:   sw      r1, [r0 + V_PS]\n        lw      r1, [r0 + V_MODE]\n        sw      r1, [r0 + V_MD]\n        ret")],
     ("cfgread",)),
    ("rdtime_after_config", [("        rdtime  r3\n        call    config\n", "        call    config\n        rdtime  r3\n")], ("first",)),
    ("message_not_counted", [("mend:   lw      r2, [r0 + CNT_MSG]\n        addi    r2, r2, 1", "mend:   lw      r2, [r0 + CNT_MSG]\n        nop")],
     ("ref",)),
    ("wrong_pin", [("PIN_M, 1<<PIN_UO2", "PIN_M, 1<<PIN_UO3")], ("ref",)),
    ("low_time_one_tick_short", [("cf4:    li      r4, 0", "cf4:    li      r4, 0\n        addi    r2, r2, -1")], ("ref",)),
    ("tick_max_wrong", [], ("clamps",), {"TICK_MAX": "5401*256"}),
]
NAMES = [m[0] for m in MUTANTS]


def _equs(row):
    return row[3] if len(row) > 3 else None


def mutant_words(name):
    row = next(m for m in MUTANTS if m[0] == name)
    return patched(_equs(row), row[1])


def test_e19_every_mutant_builds_and_differs():
    seen = set()
    for row in MUTANTS:
        w = mutant_words(row[0])
        assert w != SHIPPED and w not in seen, row[0]
        seen.add(w)
        for k in row[2]:
            assert k in KILLERS, (row[0], k)
    assert len(set(NAMES)) == len(NAMES)


@pytest.mark.parametrize("killer", sorted(KILLERS))
def test_e19_firmware_passes_every_killer(killer):
    assert KILLERS[killer](SHIPPED) == [], killer


@pytest.mark.parametrize("name", NAMES)
def test_e19_mutant_is_killed(name):
    row = next(m for m in MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = KILLERS[killer](words)
        print(f"E19 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------
# Slow sweeps
# ---------------------------------------------------------------------------

S1_TQ = [TQ_MIN, 121 * 256, 130 * 256 + 77, 150 * 256 + 1, 200 * 256 + 128, 300 * 256 + 255, 1000 * 256 + 3,
         2500 * 256 + 100, TQ_MAX - 1]


@pytest.mark.slow
@pytest.mark.parametrize("tq", S1_TQ)
def test_s1_tick_sweep(tq):
    assert_clean(sc_tick(SHIPPED, tq, k=2, n=6 if tq < 1000 * 256 else 2))


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(4, 28))
def test_s2_random(seed):
    assert_clean(sc_random(SHIPPED, seed, k=8))


@pytest.mark.slow
@pytest.mark.parametrize("tq", [TQ_MIN, 37_000, 44_160, 151 * 256, 600 * 256, 2000 * 256])
@pytest.mark.parametrize("flip", [False, True], ids=["s0", "s1"])
def test_s3_feed_boundary_at_other_ticks(tq, flip):
    assert_clean(sc_feed(SHIPPED, flip, tq=tq))


@pytest.mark.slow
@pytest.mark.parametrize("F", [150, 200, 270, 284, 500, 900, 1100])
def test_s4_constant_lengths(F):
    assert_clean(sc_pause(SHIPPED, 0x8000 | F))
