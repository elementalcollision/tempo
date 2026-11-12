"""ISS-level proof of fw/examples/sent_rx.s, the SAE J2716 SENT receiver (the ECU side; post-freeze addition, 2026-11-12; the RTL
is unchanged since the v0.3-signoff tag).  The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its
public surface (load_words, write_word / read_word, step_cycle, pop, threads, time, align_start, the pad driver _ext_drive and,
for the timing measurement only, the thread's pc and the assembler's symbol table) -- and the pin it listens to, ui_in[3]
(pin 19), is driven cycle by cycle by the independent peer model of tempo_tb.models.sent: its encoder (message_ticks,
stream_edges) builds the waveform, its Drive turns the edges into pin levels, and its decode() judges the same waveform as a
second, independent receiver.  Nothing is taken from sent_tx.s, from tools/tempo or from the firmware's constants.

What a scenario checks.  Each scenario builds a stream (a Stream: flat pulse list, the tick of each message, and the records
the receiver must report, by construction) and returns the problems it finds in the firmware under test:
  records    the C2H words are exactly the expected ones, in order (frame, CRC error, calibration error, nibble-range error,
             pause error), nothing else
  counters   the firmware's counters equal the expected counts AND the counts the peer model's decode() finds in the same
             edges (frames with a good CRC, CRC, CAL_RANGE, NIBBLE_RANGE, PAUSE_RANGE violations)
  quiet      no pin of the chip moved (the receiver drives nothing), LATE and ILLEGAL clear
Constants copied from the firmware header are DUPLICATED here on purpose: the tests check the header's contract, not what the
assembler reads (E00 ties header, .equ lines and these constants together).  A planted fault is "killed" only by a scenario's
problem list (never by an exception: nothing here catches one, so a mutant that makes the harness raise is an error, not a kill).

  E00 header / code / model API   .equ lines, header numbers, image defaults, the new model helpers
  E01 reference                   three back-to-back frames at the nominal tick, both slot phases
  E02 nibble values               every value 0..15 in the status nibble and in every data position, at both ends of the tolerance
  E03 CRC                         recommended and legacy, random data, every wrong CRC nibble reported with both CRCs
  E04 data nibbles                1..6 data nibbles
  E05 clock tolerance             the tick at 80 % and 120 % of nominal is accepted to the cycle, 0.1 % outside is a CAL error;
                                  fractional nominal; the random walk of a sensor clock
  E06 bad calibration pulse       reported after a frame, silent while hunting, a new frame still found
  E07 nibble range                intervals of 5, 10, 11, 28, 40 ticks at every position; a 56-tick pulse in a nibble place
                                  reports and resynchronises
  E08 pause                       present (12, 100, 768 ticks) and absent; 11 and 769 ticks reported; after a CRC error
  E09 rounding                    nibble pulses off by up to +-0.4 tick are rounded to the value
  E10 clamps                      NOM, NDATA out of range clamped and counted
  E11 records                     FIFO full: records dropped and counted, counters exact
  E12 mid-stream start, long gap  starting inside a frame; a gap of 2^24+ cycles (TIME jump) is clipped, not a wrapped number
  E13 TIME wrap                   a stream across 2^32
  E14 neighbour                   thread 1 running a pin / memory loop: records identical
  E15 random                      seeded random streams of good frames and every error class against the model
  E16 timing                      cycles the handler needs per edge (pc measured) against the interval; record latency;
                                  headroom (a build with NOM_MIN lowered), not contract
  E17 planted faults              text mutants of the file; each killed by its designated scenarios

Run: pytest test/tempo_tb/tests/test_sent_rx_iss.py -q [-s to see the numbers]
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
# The firmware's published numbers (header of fw/examples/sent_rx.s), duplicated on purpose
# ---------------------------------------------------------------------------

FW = REPO_ROOT / "fw" / "examples" / "sent_rx.s"
PIN = 19                                     # ui_in[3]
V_NOM, V_NDATA, V_PAUSE, V_MODE = 0xF00, 0xF04, 0xF08, 0xF0C
C_GOOD, C_CRC, C_CAL, C_NIB, C_PAUSE, C_DROP, C_CLAMP, C_SYNC, V_LAST = 0xF40, 0xF44, 0xF48, 0xF4C, 0xF50, 0xF54, 0xF58, 0xF5C, 0xF60
NOM_DEF, NOM_MIN, NOM_MAX = 150 * 256, 150 * 256, 4500 * 256
T_FRAME, T_CRC, T_CAL, T_NIB, T_PAUSE = 0, 1, 2, 3, 4
C2H_DEPTH = 4
DCLIP = 0xFFFFFF
BUSY_MAX = 0                                  # filled in from the header by E00 (the measured worst handler time)
LATENCY = (0, 0)

TIME0 = 1000
START_AT = 3000                               # the first fall of every stream is this many cycles after TIME0 (config done)


@lru_cache(maxsize=None)
def text_words(text: str) -> tuple[int, ...]:
    a = tasm.Assembler()
    a.assemble_lines(tasm._flatten_text(text, "<variant>", REPO_ROOT, REPO_ROOT, ()))
    return tuple(a.words)


FW_TEXT = FW.read_text()
HEADER = re.split(r"^\.include", FW_TEXT, maxsplit=1, flags=re.M)[0]


def patched(equs: dict | None = None, edits=()) -> tuple[int, ...]:
    """The firmware with `.equ NAME, value` lines replaced (exactly one match each) and/or exact-text edits (old, new; exactly
    one match each) -- build-time variants and planted faults."""
    text = FW_TEXT
    for k, v in (equs or {}).items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1, f".equ {k}: {n} matches"
    for old, new in edits:
        assert text.count(old) == 1, f"{old.splitlines()[0]!r}: {text.count(old)} matches"
        text = text.replace(old, new, 1)
    return text_words(text)


SHIPPED = text_words(FW_TEXT)


@lru_cache(maxsize=None)
def main_addr() -> int:
    a = tasm.Assembler()
    a.assemble_lines(tasm._flatten_text(FW_TEXT, "<fw>", REPO_ROOT, REPO_ROOT, ()))
    return a.symbols["main"]


# ---------------------------------------------------------------------------
# Streams: pulses, ticks and the records the receiver must report
# ---------------------------------------------------------------------------

def word(status: int, data) -> int:
    """The FRAME record: [3:0] status, data nibble k (1 first) in [4k+3:4k], type 0 in [31:28]."""
    w = status & 15
    for k, d in enumerate(data, 1):
        w |= (d & 15) << (4 * k)
    return w


@dataclass(frozen=True)
class Cfg:
    nom: int = NOM_DEF                       # nominal tick, 24.8 cycles
    n: int = 6
    pause: int = 0
    mode: int = 0                            # 0 recommended CRC, 1 legacy

    def mem(self) -> dict:
        return {V_NOM: self.nom, V_NDATA: self.n, V_PAUSE: self.pause, V_MODE: self.mode}

    def clamped(self) -> "Cfg":
        return Cfg(min(max(self.nom, NOM_MIN), NOM_MAX), min(max(self.n, 1), 6), 1 if self.pause else 0, self.mode & 1)

    @property
    def method(self) -> str:
        return "legacy" if self.mode & 1 else "recommended"


class Stream:
    """A stream of pulses, each message with its own tick, plus the records a receiver configured with `cfg` must report.
    Expectations are kept as (key, kind, args) with key = the global index of the pulse whose closing fall makes the report;
    the intervals (cycles) are filled in from the edges once they exist."""

    def __init__(self, cfg: Cfg = Cfg(), tick: float | None = None, t0: int = TIME0 + START_AT):
        self.cfg = cfg.clamped()
        self.tick = tick if tick is not None else self.cfg.nom / 256
        self.t0 = t0
        self.items: list[tuple[list[int], float]] = []
        self.pulses: list[int] = []
        self.exp: list[tuple[int, str, tuple]] = []
        self.starts: list[int] = []                  # global index of the first (sync) pulse of every message built
        self.edges_: list | None = None

    # --- builders ---
    def frame(self, status: int, data, *, tick=None, pause=None, crc=None, bad_crc: int | None = None, method=None,
              pause_bad: bool = False):
        """A message with the pulses the standard gives it.  bad_crc: send (computed + bad_crc) mod 16 instead.  pause_bad:
        the pause pulse is out of range and must be reported."""
        c = self.cfg
        method = method or c.method
        data = list(data)
        calc = S.crc4(data, c.method)
        if bad_crc is not None:
            crc = (calc + bad_crc) % 16
        pulses = S.message_ticks(status, data, crc=crc, method=method, pause=pause)
        i0 = len(self.pulses)
        n = len(data)
        crc_idx = i0 + 1 + 1 + n
        got_crc = calc if crc is None else crc
        if got_crc == calc:
            self.exp.append((crc_idx, "frame", (word(status, data),)))
        else:
            self.exp.append((crc_idx, "crc", (status, got_crc, calc, n)))
        if pause_bad:
            self.exp.append((crc_idx + 1, "pause", (pause,)))
        self.starts.append(i0)
        self._add(pulses, tick)
        return i0

    def raw(self, pulses, *, tick=None, exp=()):
        """Pulses as given; exp = [(local pulse index, kind, args)] with kind cal/nib/pause."""
        i0 = len(self.pulses)
        self.starts.append(i0)
        for li, kind, args in exp:
            self.exp.append((i0 + li, kind, args))
        self._add(list(pulses), tick)
        return i0

    def _add(self, pulses, tick):
        self.items.append((pulses, self.tick if tick is None else tick))
        self.pulses += pulses

    # --- results ---
    @property
    def edges(self):
        if self.edges_ is None:
            self.edges_ = S.stream_edges(self.items, t0=self.t0, low_ticks=5)
        return self.edges_

    @property
    def falls(self):
        return [t for t, v in self.edges if v == 0]

    def interval(self, idx: int) -> int:
        f = self.falls
        return f[idx + 1] - f[idx]

    def records(self) -> list[tuple[int, int]]:
        """[(cycle of the closing fall, expected C2H word)] in report order."""
        out = []
        cfg = self.cfg
        for key, kind, args in sorted(self.exp, key=lambda e: e[0]):
            d = min(self.interval(key), DCLIP)
            when = self.falls[key + 1]
            if kind == "frame":
                out.append((when, args[0]))
            elif kind == "crc":
                st, rx, calc, n = args
                out.append((when, T_CRC << 28 | n << 12 | calc << 8 | rx << 4 | st))
            elif kind == "cal":
                out.append((when, T_CAL << 28 | d))
            elif kind == "nib":
                out.append((when, T_NIB << 28 | args[0] << 24 | d))
            elif kind == "pause":
                out.append((when, T_PAUSE << 28 | d))
        return out


# ---------------------------------------------------------------------------
# The ISS rig
# ---------------------------------------------------------------------------

@dataclass
class Run:
    m: object = None
    recs: list = field(default_factory=list)          # [(cycle popped, word)]
    cnt: dict = field(default_factory=dict)
    other: set = field(default_factory=set)
    late: bool = False
    illegal: bool = False
    busy: list = field(default_factory=list)          # handler runs in cycles (only when measured)
    end: int = 0

    @property
    def words(self):
        return [w for _, w in self.recs]


CNT_ADDR = {"good": C_GOOD, "crc": C_CRC, "cal": C_CAL, "nib": C_NIB, "pause": C_PAUSE, "drop": C_DROP, "clamp": C_CLAMP,
            "sync": C_SYNC, "last": V_LAST}


def new_machine(words, cfg: Cfg, *, time0: int = TIME0, flip: bool = False, thread1=None) -> iss.Machine:
    m = iss.Machine()
    m.load_words(list(words))
    for a, v in cfg.mem().items():
        m.write_word(a, v & 0xFFFFFFFF)
    m._ext_drive[PIN] = 1
    m.align_start(time0)
    if flip:
        m.slot_phase ^= 1
    if thread1 is not None:
        m.load_words(list(thread1), 0x200)
        m.threads[1].pc = 0x200
        m.threads[1].run = True
    return m


def play(edges, cfg: Cfg = Cfg(), *, words=SHIPPED, time0: int = TIME0, flip: bool = False, tail: int = 3000, thread1=None,
         jumps=(), drain: bool = True, measure: bool = False, until: int | None = None) -> Run:
    """Drive pin 19 with `edges` (absolute cycles of the machine's TIME) and run until `tail` cycles after the last edge.
    jumps = [(cycle, J)]: TIME += J when TIME reaches cycle (white box).  drain=False leaves the C2H FIFO to fill.  measure
    records the cycles the thread spends away from its WAITE (the handler time of each edge) by its program counter."""
    m = new_machine(words, cfg, time0=time0, flip=flip, thread1=thread1)
    drive = S.Drive(edges)
    end = (until if until is not None else edges[-1][0]) + tail
    jumps = sorted(jumps)
    m.threads[0].run = True
    run = Run(m=m)
    cur = 0
    mainw = main_addr()
    while m.time < end:
        while jumps and m.time >= jumps[0][0]:
            m.time += jumps.pop(0)[1]
            end += 0
        m._ext_drive[PIN] = drive.level(m.time)
        if measure:
            pc = m.threads[0].pc
            if pc == mainw or pc * 4 == mainw:
                if cur:
                    run.busy.append(cur)
                    cur = 0
            else:
                cur += 1
        m.step_cycle()
        if drain and m.c2h:
            while (w := m.pop()) is not None:
                run.recs.append((m.time, w))
    if not drain:
        while (w := m.pop()) is not None:
            run.recs.append((m.time, w))
    run.end = m.time
    run.cnt = {k: m.read_word(a) for k, a in CNT_ADDR.items()}
    run.other = {p for (t, p, v) in m.pin_log if p >= 8}
    run.late = bool(m.threads[0].late)
    run.illegal = bool(m.illegal)
    return run


def model_view(edges, cfg: Cfg) -> dict:
    """What the independent receiver of the peer model finds in the same edges (cfg already clamped)."""
    res = S.decode(edges, n_data=cfg.n, tick_nominal=cfg.nom / 256, pause=bool(cfg.pause), crc_method=cfg.method)
    kinds = [v.kind for v in res.violations]
    return {"good": sum(1 for m in res.messages if m.crc_ok), "crc": kinds.count("CRC"), "cal": kinds.count("CAL_RANGE"),
            "nib": kinds.count("NIBBLE_RANGE"), "pause": kinds.count("PAUSE_RANGE")}


def check(run: Run, st: Stream, label: str, *, model: bool = True, no_drop: bool = True, allow_pins=()) -> list[str]:
    """The common checks: records, counters (against the construction and the peer model), nothing else."""
    p = []
    want = st.records()
    got = run.words
    if got != want_words(want):
        i = next((i for i, (g, w) in enumerate(zip(got, want_words(want))) if g != w), min(len(got), len(want)))
        p.append(f"{label}: record {i}: got {[hex(x) for x in got[i:i + 2]]} want {[hex(x) for x in want_words(want)[i:i + 2]]} "
                 f"({len(got)} records, {len(want)} expected)")
    exp_counts = {"good": 0, "crc": 0, "cal": 0, "nib": 0, "pause": 0}
    for _, kind, _ in st.exp:
        key = {"frame": "good", "crc": "crc", "cal": "cal", "nib": "nib", "pause": "pause"}.get(kind)
        if key:
            exp_counts[key] += 1
    for k, v in exp_counts.items():
        if run.cnt[k] != v:
            p.append(f"{label}: counter {k} = {run.cnt[k]}, expected {v}")
    if model:
        mv = model_view(st.edges, st.cfg)
        for k, v in mv.items():
            if run.cnt[k] != v:
                p.append(f"{label}: counter {k} = {run.cnt[k]}, the peer model's receiver finds {v}")
    if no_drop and run.cnt["drop"]:
        p.append(f"{label}: {run.cnt['drop']} records dropped")
    stray = run.other - set(allow_pins)
    if stray:
        p.append(f"{label}: pins moved {sorted(stray)}")
    if run.late:
        p.append(f"{label}: LATE set")
    if run.illegal:
        p.append(f"{label}: ILLEGAL set")
    return p


def want_words(recs):
    return [w for _, w in recs]


def assert_clean(problems: list[str], limit: int = 12) -> None:
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems[:limit])


def rand_data(rnd, n):
    return [rnd.randrange(16) for _ in range(n)]


# ---------------------------------------------------------------------------
# Scenarios: each returns the problems it finds in the firmware `fw`; the tests assert them empty and the killers run the
# same scenarios on the planted faults.  Most use a tick of 120 cycles (the shortest the default nominal tick accepts) to keep
# the ISS runs short.
# ---------------------------------------------------------------------------

FAST = 120.0


def run_stream(fw, st: Stream, label: str, **kw) -> list[str]:
    return check(play(st.edges, st.cfg, words=fw, **kw), st, label)


def sc_reference(fw, flip=False, time0=TIME0) -> list[str]:
    st = Stream(t0=time0 + START_AT)
    st.frame(0, [1, 2, 3, 4, 7, 0])
    st.frame(0xA, [0xF, 0xE, 0xD, 0xC, 0xB, 0xA])
    st.frame(5, [0, 0, 0, 0, 0, 0])
    r = play(st.edges, st.cfg, words=fw, flip=flip, time0=time0)
    p = check(r, st, "reference")
    if r.cnt["sync"] != 3:
        p.append(f"reference: {r.cnt['sync']} calibration pulses accepted")
    if r.cnt["last"] != 56 * 150:
        p.append(f"reference: last calibration interval {r.cnt['last']} != {56 * 150}")
    return p


def sc_values(fw, scale) -> list[str]:
    st = Stream(tick=150 * scale)
    for v in range(16):
        st.frame(v, [(v + k) % 16 for k in range(6)])
    return run_stream(fw, st, f"values x{scale}")


def sc_crc(fw, mode: int, seed=1, k=3, offs=range(1, 16)) -> list[str]:
    cfg = Cfg(mode=mode)
    st = Stream(cfg, tick=FAST)
    rnd = random.Random(seed)
    for _ in range(k):
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    for off in offs:       # a wrong CRC nibble (computed + off), reported with both values; a good frame after each
        st.frame(rnd.randrange(16), rand_data(rnd, 6), bad_crc=off)
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    return run_stream(fw, st, f"crc mode {mode}")


def sc_ndata(fw, n) -> list[str]:
    st = Stream(Cfg(n=n), tick=FAST)
    rnd = random.Random(100 + n)
    for _ in range(4):
        st.frame(rnd.randrange(16), rand_data(rnd, n))
    st.frame(3, rand_data(rnd, n), bad_crc=5)
    st.frame(4, rand_data(rnd, n))
    return run_stream(fw, st, f"n={n}")


def sc_tolerance(fw, nom_cycles: float, scale: float) -> list[str]:
    """A transmitter whose tick is `scale` times the nominal one, after a frame at the nominal tick."""
    st = Stream(Cfg(nom=int(round(nom_cycles * 256))))
    rnd = random.Random(int(scale * 1000))
    st.frame(1, rand_data(rnd, 6))
    for _ in range(2):
        st.frame(rnd.randrange(16), rand_data(rnd, 6), tick=nom_cycles * scale)
    return run_stream(fw, st, f"tick x{scale} of {nom_cycles}")


def sc_tolerance_out(fw, nom_cycles: float, scale: float) -> list[str]:
    """Beyond the tolerance: a frame after a good one is a CAL error (its pulses are skipped), the next good frame is found."""
    st = Stream(Cfg(nom=int(round(nom_cycles * 256))), tick=nom_cycles * 0.9)
    rnd = random.Random(int(scale * 1000))
    st.frame(2, rand_data(rnd, 6))
    i0 = st.frame(3, rand_data(rnd, 6), tick=nom_cycles * scale)
    st.exp = [e for e in st.exp if e[0] < i0] + [(i0, "cal", ())]
    st.frame(4, rand_data(rnd, 6))
    return run_stream(fw, st, f"tick x{scale} of {nom_cycles} (out)")


def sc_walk(fw, seed=3, k=12) -> list[str]:
    """A sensor clock wandering inside the tolerance, each message's tick within 1/80 of the last (inside the 1/64 the
    standard allows between successive calibration pulses), from 80 % to 120 %."""
    rnd = random.Random(seed)
    st = Stream()
    scale = 0.81
    for i in range(k):
        step = 1.0125 if i < 6 else rnd.choice((0.9875, 1.0125, 1.0))
        scale = min(1.2, max(0.8, scale * step))
        st.frame(rnd.randrange(16), rand_data(rnd, 6), tick=150 * scale)
    return run_stream(fw, st, "walk")


def sc_bad_cal(fw) -> list[str]:
    st = Stream(tick=FAST)
    rnd = random.Random(7)
    st.frame(1, rand_data(rnd, 6))
    for sync in (30, 40, 44, 68, 90, 200):       # nominal 150: accepted 44.8 .. 67.2 ticks of 150 cycles (here at tick 120)
        pl = S.message_ticks(2, rand_data(rnd, 6))
        pl[0] = sync
        st.raw(pl, tick=150, exp=[(0, "cal", ())])
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    return run_stream(fw, st, "bad cal")


def sc_hunt(fw) -> list[str]:
    """Starting inside a message, and after a CRC error, a bad calibration pulse is silent: no CAL record while hunting."""
    st = Stream(tick=FAST)
    rnd = random.Random(8)
    st.raw(S.message_ticks(5, rand_data(rnd, 6))[4:])           # a frame seen from its fifth pulse on
    st.frame(1, rand_data(rnd, 6))
    st.frame(2, rand_data(rnd, 6), bad_crc=3)
    pl = S.message_ticks(3, rand_data(rnd, 6))
    pl[0] = 40
    st.raw(pl, tick=150)
    st.frame(4, rand_data(rnd, 6))
    return run_stream(fw, st, "hunt")


def sc_nibble_range(fw) -> list[str]:
    """An interval outside 12..27 ticks at the status, first, middle and last data and the CRC position: reported with its
    position and length, the message dropped, the next frame found.  Lengths 6, 10, 11, 28, 33, 41 ticks."""
    st = Stream(tick=FAST)
    rnd = random.Random(9)
    st.frame(0, rand_data(rnd, 6))
    for pos in (0, 1, 3, 6, 7):
        for bad in ((6, 11, 28, 41) if pos in (0, 7) else (10, 33)):
            pl = S.message_ticks(rnd.randrange(16), rand_data(rnd, 6))
            pl[1 + pos] = bad
            st.raw(pl, exp=[(1 + pos, "nib", (pos,))])
            st.frame(rnd.randrange(16), rand_data(rnd, 6))
    return run_stream(fw, st, "nibble range")


def sc_resync(fw) -> list[str]:
    """A message cut short by the next one: that calibration pulse falls in a nibble place, is reported as a nibble error and
    taken as the new calibration pulse, so the frame after it is received."""
    st = Stream(tick=FAST)
    rnd = random.Random(10)
    st.frame(1, rand_data(rnd, 6))
    for cut in (1, 3, 5, 7):
        st.raw(S.message_ticks(rnd.randrange(16), rand_data(rnd, 6))[:cut + 1])        # sync + `cut` nibble pulses
        st.exp.append((len(st.pulses), "nib", (cut,)))                                   # the next sync is the bad one
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    return run_stream(fw, st, "resync")


def sc_pause(fw, pauses=(12, 100, 768)) -> list[str]:
    st = Stream(Cfg(pause=1), tick=FAST)
    rnd = random.Random(11)
    for pz in pauses:
        st.frame(rnd.randrange(16), rand_data(rnd, 6), pause=pz)
    return run_stream(fw, st, "pause")


def sc_pause_bad(fw) -> list[str]:
    st = Stream(Cfg(pause=1), tick=FAST)
    rnd = random.Random(12)
    st.frame(1, rand_data(rnd, 6), pause=20)
    for pz in (6, 11, 769, 900):
        st.frame(rnd.randrange(16), rand_data(rnd, 6), pause=pz, pause_bad=True)
        st.frame(rnd.randrange(16), rand_data(rnd, 6), pause=20)
    return run_stream(fw, st, "pause bad")


def sc_pause_crc(fw) -> list[str]:
    """With the pause configured, a frame with a CRC error still has its pause consumed (a pause as long as a calibration
    pulse is not taken for one); after it the receiver hunts (a bad calibration pulse is silent), after a good frame with a
    pause it expects a calibration pulse (a bad one is reported)."""
    st = Stream(Cfg(pause=1), tick=FAST)
    rnd = random.Random(13)
    st.frame(1, rand_data(rnd, 6), pause=56)
    st.frame(2, rand_data(rnd, 6), pause=56, bad_crc=1)
    pl = S.message_ticks(3, rand_data(rnd, 6), pause=30)
    pl[0] = 40
    st.raw(pl, tick=150)                                    # silent
    st.frame(4, rand_data(rnd, 6), pause=30)
    pl = S.message_ticks(5, rand_data(rnd, 6), pause=30)
    pl[0] = 40
    st.raw(pl, tick=150, exp=[(0, "cal", ())])              # reported
    st.frame(6, rand_data(rnd, 6), pause=30)
    return run_stream(fw, st, "pause + crc")


def sc_no_pause(fw) -> list[str]:
    st = Stream(Cfg(pause=0), tick=FAST)
    rnd = random.Random(14)
    for _ in range(6):
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    return run_stream(fw, st, "no pause")


def sc_jitter(fw) -> list[str]:
    """Nibble pulses off by up to +-0.4 tick (edge jitter of +-0.2 tick on each fall), rounded to the right value.  The peer
    model calls an offset beyond 0.25 tick NIBBLE_FRACTION (its own choice), which it records and the firmware does not
    judge, so the model's counters are not compared here."""
    st = Stream(tick=FAST)
    rnd = random.Random(15)
    for _ in range(10):
        data = rand_data(rnd, 6)
        status = rnd.randrange(16)
        pl = S.message_ticks(status, data)
        offs = [0, 0] + [rnd.choice((-0.2, -0.1, 0.1, 0.2)) for _ in range(len(pl) - 2)] + [0]
        lens = [pl[i] + offs[i + 1] - offs[i] for i in range(len(pl))]
        st.raw(lens, exp=[(len(pl) - 1, "frame", (word(status, data),))])
    return check(play(st.edges, st.cfg, words=fw), st, "jitter", model=False)


def sc_fractional_nominal(fw) -> list[str]:
    """A nominal tick that is not a whole number of cycles (3.45 us = 172.5): the window is 138 .. 207 cycles per tick."""
    out = []
    for scale, ok in ((0.8, True), (1.2, True), (0.7975, False), (1.2025, False)):
        st = Stream(Cfg(nom=172 * 256 + 128), tick=172.5 * 0.9)
        rnd = random.Random(int(scale * 10000))
        st.frame(1, rand_data(rnd, 6))
        i0 = st.frame(2, rand_data(rnd, 6), tick=172.5 * scale)
        if not ok:
            st.exp = [e for e in st.exp if e[0] < i0] + [(i0, "cal", ())]
        st.frame(3, rand_data(rnd, 6))
        out += run_stream(fw, st, f"fractional nominal x{scale}")
    return out


def sc_clamp_nom_low(fw) -> list[str]:
    """NOM below the minimum: clamped to 150 cycles per tick, so a stream at 150 is received; one clamp counted."""
    st = Stream(Cfg(nom=5 * 256), tick=NOM_MIN / 256)
    st.cfg = Cfg(NOM_MIN, 6)
    rnd = random.Random(16)
    st.frame(1, rand_data(rnd, 6))
    r = play(st.edges, Cfg(nom=5 * 256), words=fw)
    return check(r, st, "clamp nom low", model=False) + ([] if r.cnt["clamp"] == 1 else [f"clamp nom low: {r.cnt['clamp']} clamps"])


def sc_clamp_nom_high(fw) -> list[str]:
    """NOM above the maximum: clamped to 4500 cycles per tick (one data nibble to keep the run short)."""
    st = Stream(Cfg(nom=NOM_MAX, n=1), tick=NOM_MAX / 256)
    st.frame(3, [7])
    r = play(st.edges, Cfg(nom=NOM_MAX + 5 * 256, n=1), words=fw, tail=6000)
    return check(r, st, "clamp nom high", model=False) + ([] if r.cnt["clamp"] == 1 else [f"clamp nom high: {r.cnt['clamp']} clamps"])


def sc_clamp_n(fw, n_in) -> list[str]:
    n_eff = min(max(n_in, 1), 6)
    rnd = random.Random(17)
    st = Stream(Cfg(n=n_eff), tick=FAST)
    st.frame(1, rand_data(rnd, n_eff))
    st.frame(2, rand_data(rnd, n_eff))
    r = play(st.edges, Cfg(n=n_in), words=fw)
    return check(r, st, f"clamp n {n_in}", model=False) + ([] if r.cnt["clamp"] == 1 else [f"clamp n {n_in}: {r.cnt['clamp']} clamps"])


def sc_slow(fw) -> list[str]:
    """The slow end: nominal 4500 cycles per tick (90 us), the transmitter at 80 % and 120 % of it (3600 and 5400 cycles)."""
    st = Stream(Cfg(nom=NOM_MAX, n=1), tick=3600.0)
    st.frame(5, [9])
    st.frame(6, [10], tick=5400.0)
    return check(play(st.edges, st.cfg, words=fw, tail=8000), st, "slow end")


def sc_fifo_full(fw) -> list[str]:
    """The host does not read C2H: the first C2H_DEPTH records are kept, the rest dropped and counted, the counters exact."""
    st = Stream(tick=FAST)
    rnd = random.Random(18)
    for _ in range(7):
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    r = play(st.edges, st.cfg, words=fw, drain=False)
    p = check(r, st, "fifo full", no_drop=False)
    want = want_words(st.records())
    p = [x for x in p if not x.startswith("fifo full: record ")]       # the record list is shorter by design: judged below
    if r.words != want[:C2H_DEPTH]:
        p.append(f"fifo full: kept {[hex(w) for w in r.words]} != the first {C2H_DEPTH} {[hex(w) for w in want[:C2H_DEPTH]]}")
    if r.cnt["drop"] != len(want) - C2H_DEPTH:
        p.append(f"fifo full: {r.cnt['drop']} dropped, expected {len(want) - C2H_DEPTH}")
    return p


def sc_gap(fw) -> list[str]:
    """A silence of more than 2^24 cycles (TIME jumped): the interval is clipped in the CAL record, not wrapped into its type
    bits; the frame after it is received."""
    J = 1 << 25
    rnd = random.Random(19)
    st1 = Stream(tick=FAST)
    st1.frame(1, rand_data(rnd, 6))
    last = st1.edges[-1][0]
    st2 = Stream(tick=FAST, t0=last + J + 3000)
    st2.frame(2, rand_data(rnd, 6))
    r = play(st1.edges + st2.edges, st1.cfg, words=fw, jumps=[(last + 2000, J)])
    want = want_words(st1.records()) + [T_CAL << 28 | DCLIP] + want_words(st2.records())
    p = []
    if r.words != want:
        p.append(f"gap: records {[hex(w) for w in r.words]} != {[hex(w) for w in want]}")
    if r.cnt["cal"] != 1 or r.cnt["good"] != 2 or r.late or r.illegal:
        p.append(f"gap: counters {r.cnt}")
    return p


def sc_wrap(fw) -> list[str]:
    time0 = (1 << 32) - 30000
    st = Stream(tick=FAST, t0=time0 + START_AT)
    rnd = random.Random(20)
    for _ in range(3):
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    st.frame(9, rand_data(rnd, 6), bad_crc=2)
    st.frame(8, rand_data(rnd, 6))
    p = check(play(st.edges, st.cfg, words=fw, time0=time0), st, "wrap")
    if not st.edges[0][0] < (1 << 32) < st.edges[-1][0]:
        p.append("wrap: the stream does not cross 2^32")
    return p


NEIGHBOUR = "\n".join([".org 0x200", "li r1, 0x1234", "l: sw r1, [r0 + 0xE00]", "lw r2, [r0 + 0xE00]", "setp 1<<11", "clrp 1<<11",
                       "addi r1, r1, 1", "j l"])


def sc_neighbour(fw) -> list[str]:
    st = Stream(tick=FAST)
    rnd = random.Random(21)
    for _ in range(3):
        st.frame(rnd.randrange(16), rand_data(rnd, 6))
    st.frame(5, rand_data(rnd, 6), bad_crc=4)
    st.frame(6, rand_data(rnd, 6))
    t1 = tasm.assemble(NEIGHBOUR)[0x200:]
    return check(play(st.edges, st.cfg, words=fw, thread1=t1), st, "neighbour", allow_pins=(11,))


def sc_random(fw, seed, k=9) -> list[str]:
    """Random streams: every frame, CRC error, bad calibration pulse, nibble range error and pause error the generator makes,
    under a random configuration and a clock that wanders inside the tolerance.  Which errors the receiver is in a state to
    notice is not predicted here: the records are the peer model's decode() of the same edges, with only the position of a
    nibble error (which decode() does not give) taken from the construction."""
    rnd = random.Random(seed)
    nom = rnd.choice((150, 160, 172.5, 200, 259.25))
    cfg = Cfg(int(nom * 256), rnd.randrange(1, 7), rnd.randrange(2), rnd.randrange(2))
    st = Stream(cfg, tick=nom * 0.8)
    scale = 0.8
    for _ in range(k):
        scale = min(1.2, max(0.8, scale * rnd.choice((0.9875, 1.0, 1.0125))))
        tk = nom * scale
        data = rand_data(rnd, cfg.n)
        pz = rnd.randrange(12, 300) if cfg.pause else None
        kind = rnd.choice(["good", "good", "good", "crc", "cal", "nib", "pause"] if pz else ["good", "good", "crc", "cal", "nib"])
        if kind == "good":
            st.frame(rnd.randrange(16), data, pause=pz, tick=tk)
        elif kind == "crc":
            st.frame(rnd.randrange(16), data, pause=pz, bad_crc=rnd.randrange(1, 16), tick=tk)
        elif kind == "cal":
            pl = S.message_ticks(rnd.randrange(16), data, pause=pz)
            while True:                                       # a sync pulse the window must refuse, at this message's tick
                pl[0] = rnd.choice((30, 38, 44, 70, 80, 120))
                if not 0.8 * 56 <= pl[0] * scale <= 1.2 * 56:
                    break
            st.raw(pl, tick=tk)
        elif kind == "nib":
            pl = S.message_ticks(rnd.randrange(16), data, pause=pz)
            pos = rnd.randrange(1, len(pl) - (1 if pz else 0))
            pl[pos] = rnd.choice((6, 9, 11, 28, 33, 41))
            st.raw(pl, tick=tk)
        else:
            st.frame(rnd.randrange(16), data, pause=rnd.choice((6, 11, 769, 900)), tick=tk)
    return check_random(fw, st, f"random {seed}")


def check_random(fw, st: Stream, label: str) -> list[str]:
    r = play(st.edges, st.cfg, words=fw)
    cfg = st.cfg
    res = S.decode(st.edges, n_data=cfg.n, tick_nominal=cfg.nom / 256, pause=bool(cfg.pause), crc_method=cfg.method)
    falls = st.falls
    seq = []
    for m in res.messages:
        crc_start = falls[falls.index(m.t_sync) + 2 + cfg.n]
        if m.crc_ok:
            seq.append((crc_start, word(m.status, m.data)))
        else:
            seq.append((crc_start, T_CRC << 28 | cfg.n << 12 | S.crc4(m.data, cfg.method) << 8 | m.crc << 4 | m.status))
    for v in res.violations:
        if v.kind not in ("CAL_RANGE", "NIBBLE_RANGE", "PAUSE_RANGE"):
            continue
        i = falls.index(v.cycle)
        d = min(falls[i + 1] - falls[i], DCLIP)
        if v.kind == "CAL_RANGE":
            seq.append((v.cycle, T_CAL << 28 | d))
        elif v.kind == "PAUSE_RANGE":
            seq.append((v.cycle, T_PAUSE << 28 | d))
        else:
            start = max(s for s in st.starts if s <= i)
            seq.append((v.cycle, T_NIB << 28 | (i - start - 1) << 24 | d))
    want = [w for _, w in sorted(seq, key=lambda e: e[0])]
    p = []
    if r.words != want:
        i = next((i for i, (g, w) in enumerate(zip(r.words, want)) if g != w), min(len(r.words), len(want)))
        p.append(f"{label}: record {i}: got {[hex(x) for x in r.words[i:i + 2]]} want {[hex(x) for x in want[i:i + 2]]} "
                 f"({len(r.words)} records, {len(want)} from the peer model)")
    for k, v in model_view(st.edges, cfg).items():
        if r.cnt[k] != v:
            p.append(f"{label}: counter {k} = {r.cnt[k]}, the peer model finds {v}")
    if r.other or r.late or r.illegal or r.cnt["drop"]:
        p.append(f"{label}: pins {sorted(r.other)} late {r.late} illegal {r.illegal} dropped {r.cnt['drop']}")
    return p
