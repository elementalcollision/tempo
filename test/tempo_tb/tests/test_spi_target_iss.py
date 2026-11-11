"""ISS-level proof of the SPI firmware in fw/examples: the CS-aware target spi_slave.s, the nRF24L01-style register
device spi_regdev.s and the buffered controller spi_master.s.  The firmware runs on tools.tempo.iss.Machine --
unmodified, read only through its public surface (load_words, push/pop, step_cycle, mem, _uio_driving/_pin_drive/
_ext_drive), the pattern of test_eth10_rx_iss.py and test_can_iss.py -- against the independent cycle-quantised master
tempo_tb.models.spi.SpiMasterPeer (edge-sampled MISO with a set-up check, CS timing, aborted frames, foreign clocks) and,
for the register device, the oracle tempo_tb.models.nrf24.Nrf24Regs.  test/system/test_fw_spi.py repeats the contract
numbers on the RTL; this module carries the sweeps.

Every number the firmware headers publish holds at its published value, and each floor the contract rests on is also
tested from both sides (holds AT the measured bound, fails a little BELOW it), so the contract cannot drift
unnoticed.  Two-sided: the SCK ceiling (P02, S3), the target's CS set-up (P04, S1), the CS-high times (S2: the measured
minima 78 / 146 behind the published 100 / 170) and the register device's SCK floor (P19, S6).  One-sided by nature:
the MISO release bounds (target 32 cycles after CS rises; register device 32 in CPHA 0, 48 in CPHA 1) are upper
bounds on a latency, so there is no "a little below" to fail (P08, P20 and S6 assert them; P08 prints the measured
range); S6 does pin the register device's CPHA 1 worst case above 32, which is why its bound is 48.  The enable
latency 14-15 is asserted as a window.  One-sided by coverage: the register device's CS set-up 20 and CS-high
100 / 170 are tested at the published values only (P20).
Time is in cycles of the 50 MHz clock; P = SCK period, s = the MISO set-up the master needs, S = CS fall -> first SCK
edge, G = CS high time.

Target (fw/examples/spi_slave.s; mailbox TXBUF 0x400 / RXBUF 0x440, one C2H token per frame):
  P01 modes: 8 mode/order combos, P=16, frames of 3/5/1 bytes, TXBUF rewritten per frame; the same 4 modes with
      MOSI changing 1 cycle after its drive edge (mosi_delay=1)
  P02 ceiling: (P8, s1) and (P10, s2) exact and violation free; (P8, s2) and (P10, s3) record violations; (P6, s0) wrong
  P03 receive only: P=6 exact; P=4 RXBUF exact and token = 16 | tx_underrun
  P04 tCSS: S=20 with s=2 exact at 4 idle phases; the bound at 12 phases: 16 (s1) / 17 (s2) in CPHA 0, 12 in CPHA 1
  P05 a frame cut mid-byte (k bits): the token reports it, the next frame is exact
  P06 CS pulses shorter than a byte (clock-less, 1 or 7 clocks): exact tokens, next frame exact, MISO never driven
  P07 shared bus: SCK pulses with CS high while a bus-mate drives MISO: no contention, own frame exact
  P08 latency: MISO enabled 14-15 cycles after CS falls, released <= 32 after CS rises
  P09 back to back at the published CS-high times (100 / 170 after a cut byte)
  P10 a frame that starts too early is skipped whole and reported (bit 22)
  P11 a 70-byte frame (ring wrap)   P12 power-up with CS low   P13 C2H full (the host does not drain)
  P14 seeded random sequences at the contract timing   P15 mutants of the firmware must all be killed
  P16 thread 1 runs undisturbed (and undisturbing) beside the target
Register device: P17 script and random frames vs the oracle, P18 writes cut by CS, P19 the SCK floor, P20 contract
timing (with the MISO enable / release latency), P21 mutants.   Controller: P22 exact at every rate and host pace,
P23 mutants.

P* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):
  S1 tCSS sweep   S2 CS-high sweep (holds at 78 / 146, fails at 76 / 144)   S3 ceiling matrix
  S4 random sequences (contract, relaxed, wild)   S5 partial bytes in full
  S6 register-device floor, MISO release latency and random frames
  S7 controller sweep, and the cliff of the firmware it replaced (xfail-strict rows)

Run: pytest test/tempo_tb/tests/test_spi_target_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import pathlib
import random
import sys
from functools import lru_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models.nrf24 import Nrf24Regs
from tempo_tb.models.spi import SpiMasterPeer, SpiSlaveModel

FW_DIR = REPO_ROOT / "fw" / "examples"
TARGET_FW = FW_DIR / "spi_slave.s"
REGDEV_FW = FW_DIR / "spi_regdev.s"
MASTER_FW = FW_DIR / "spi_master.s"

CS, MOSI, MISO, SCK = 0, 1, 2, 3
TXBUF, RXBUF, REGS = 0x400, 0x440, 0x400
GA, GP, SMIN = 100, 170, 20            # published: CS high after whole bytes / after a cut byte; CS fall -> first edge
RELEASE = 32                           # published: MISO released this long after CS rises (target)
# published by spi_regdev.s: the SCK period floor and the MISO release time after CS rises, by CPHA.  In CPHA 1 the
# command byte completes on the last clock edge, so the reply bookkeeping of a command-only frame outlasts 32 cycles
# (measured worst case 43, S6); in CPHA 0 it is 31 from the published period up.
REGDEV_P = {0: 32, 1: 52}
REGDEV_RELEASE = {0: 32, 1: 48}

M4 = [(0, 0), (0, 1), (1, 0), (1, 1)]                                       # (cpol, cpha)
M8 = [(cp, ch, ms) for cp in (0, 1) for ch in (0, 1) for ms in (True, False)]
M4MIX = [(0, 0, True), (1, 1, True), (0, 1, False), (1, 0, False)]          # every mode, both orders


def _id(c) -> str:
    return "-".join(("msb" if x else "lsb") if isinstance(x, bool) else str(x) for x in c)


# ---------------------------------------------------------------------------
# Rigs
# ---------------------------------------------------------------------------

class _Tick:
    def __await__(self):
        yield "tick"


class IssBus:
    """`resolved/set_input/watch/.cycle/async wait_cycle()` over an iss.Machine (the adapter of test_can_iss.py) plus
    what the SPI cases need: every external drive of MISO is checked against the chip's own drive (`contention`, the
    ISS twin of tempo_tb.pins.PinContention), and the chip's MISO enable and the external CS are logged."""

    def __init__(self, m):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}
        self.contention: list[int] = []
        self.drv_log: list[tuple[int, bool]] = []      # (cycle, chip drives MISO) transitions
        self._last_drv = False
        self.cs_log: list[tuple[int, int]] = []        # (cycle, CS pad level) transitions
        self._last_cs = None

    def set_input(self, pin, value):
        self._drive[pin] = value

    def watch(self, *pins):
        pass

    def _ext(self, pin):
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin):
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def apply_ext(self):
        for pin in list(self._drive):
            self.m._ext_drive[pin] = self._ext(pin)

    def tick(self):
        m = self.m
        self.apply_ext()
        d = m._uio_driving(MISO)
        if d != self._last_drv:
            self.drv_log.append((self.cycle, d))
            self._last_drv = d
        cs = self._ext(CS)
        if cs != self._last_cs:
            self.cs_log.append((self.cycle, cs))
            self._last_cs = cs
        v = self._drive.get(MISO)
        if v is not None and d and m._pin_drive(MISO) != v:
            self.contention.append(self.cycle)
        m.step_cycle()
        self.cycle += 1


@lru_cache(maxsize=None)
def _file_words(path: str) -> tuple[int, ...]:
    return tuple(tasm.assemble_file(path))


@lru_cache(maxsize=None)
def _text_words(text: str) -> tuple[int, ...]:
    return tuple(tasm.assemble(text, include_base=REPO_ROOT, source_name="<mutant>"))


def target_words():
    return _file_words(str(TARGET_FW))


def regdev_words():
    return _file_words(str(REGDEV_FW))


def master_words():
    return _file_words(str(MASTER_FW))


def cfgw(cpol, cpha, msb):
    return (cpol & 1) | ((cpha & 1) << 1) | ((1 if msb else 0) << 2)


class TRig:
    """The target firmware on a fresh machine with a SpiMasterPeer on its pins.  The host drains C2H at once and the
    RXBUF image of the moment each token is pushed is kept in `snaps` as (token, image)."""

    def __init__(self, words, cpol=0, cpha=0, msb=True, P=10, setup=1, boot=2500, thread1=None, cs_low=False,
                 drain=True, track=(), **kw):
        self.m = iss.Machine()
        self.m.load_words(list(words))
        self.bus = IssBus(self.m)
        self.cpol, self.cpha, self.msb, self.P = cpol, cpha, msb, P
        kw.setdefault("miso_setup", setup)
        self.peer = SpiMasterPeer(self.bus, SCK, MOSI, MISO, CS, cpol=cpol, cpha=cpha, msb_first=msb,
                                  period_cycles=P, **kw)
        if cs_low:
            self.bus.set_input(CS, 0)                   # a frame in progress when the target boots
        self.bus.apply_ext()
        self.m.align_start(0)
        self.m.push(cfgw(cpol, cpha, msb))
        self.m.threads[0].run = True
        if thread1 is not None:
            self.m.threads[1].pc = thread1
            self.m.threads[1].run = True
        self.drain = drain
        self.tokens: list[int] = []
        self.snaps: list[tuple[int, bytes]] = []
        self._new: list[int] = []
        self.edges = {p: [] for p in track}              # POUT pin -> cycles of its transitions
        self._last: dict[int, int] = {}
        self.tick(boot)

    def tick(self, n=1):
        for _ in range(n):
            self.bus.tick()
            for p in self.edges:
                v = (self.m.pout >> p) & 1
                if p in self._last and v != self._last[p]:
                    self.edges[p].append(self.bus.cycle)
                self._last[p] = v
            if self.drain and self.m.c2h:
                img = bytes(self.m.mem[RXBUF:RXBUF + 64])
                while (w := self.m.pop()) is not None:
                    self.snaps.append((w, img))
                    self._new.append(w)

    def run(self, coro, maxc=2_000_000):
        n = 0
        try:
            coro.send(None)
            while True:
                self.tick()
                n += 1
                if n > maxc:
                    raise TimeoutError
                coro.send(None)
        except StopIteration as e:
            return e.value

    def set_tx(self, data):
        for i, b in enumerate(data):
            self.m.mem[TXBUF + (i & 63)] = b & 0xFF

    def rxbuf(self, n):
        return bytes(self.m.mem[RXBUF + (i & 63)] for i in range(n))

    def frame(self, tx, **kw):
        return self.run(self.peer.frame(bytes(tx), **kw))

    def pop_tokens(self):
        out, self._new = self._new, []
        self.tokens += out
        return out


def tok(n, partial=0, under=0, late=0):
    return (n & 0xFFFF) | (partial << 16) | (under << 21) | (late << 22)


def check_frame(rig, tx, resp, fr, tokens, abort=None, expect_late=0):
    """Exactness of one frame: the MISO bytes, RXBUF and the single token."""
    errs = []
    nfull = len(tx) if abort is None else abort // 8
    part = 0 if abort is None else abort % 8
    if fr.rx != bytes(resp[:nfull]):
        errs.append(f"miso {fr.rx.hex()} != {bytes(resp[:nfull]).hex()}")
    rb = rig.rxbuf(nfull)
    if rb != bytes(tx[:nfull])[-64:] and nfull <= 64:
        errs.append(f"rxbuf {rb.hex()} != {bytes(tx[:nfull]).hex()}")
    want = tok(nfull, part, 0, expect_late)
    if tokens != [want]:
        errs.append(f"tokens {[hex(t) for t in tokens]} != [{want:#x}]")
    return errs


def one_session(words, cpol, cpha, msb, P, frames, setup=1, seed=0, check_viol=True, **kw):
    """frames: dicts with tx | n, resp, abort, cs_setup, cs_hold, cs_high, byte_gap, pre (idle ticks before), settle
    (ticks after, default 400), late.  Returns ([(frame index, [problem])], rig)."""
    rnd = random.Random(seed)
    rig = TRig(words, cpol, cpha, msb, P, setup, **kw)
    errs = []
    for k, f in enumerate(frames):
        tx = f.get("tx") or bytes(rnd.randrange(256) for _ in range(f.get("n", 3)))
        resp = f.get("resp") or bytes(rnd.randrange(256) for _ in range(max(len(tx), 1)))
        rig.set_tx(resp)
        if f.get("pre"):
            rig.tick(f["pre"])
        nv = len(rig.peer.violations)
        fkw = {k2: f[k2] for k2 in ("cs_setup", "cs_hold", "cs_high", "byte_gap") if k2 in f}
        fr = rig.frame(tx, abort_after_bits=f.get("abort"), **fkw)
        rig.tick(f.get("settle", 400))
        toks = rig.pop_tokens()
        e = check_frame(rig, tx, resp, fr, toks, f.get("abort"), f.get("late", 0))
        if check_viol and len(rig.peer.violations) > nv:
            e.append(f"violations {rig.peer.violations[nv:nv + 3]}")
        if e:
            errs.append((k, e))
    return errs, rig


def _flat(errs):
    return [f"frame {k}: {e}" for k, es in errs for e in es]


def _contention(rig):
    return [f"contention at {rig.bus.contention[:3]}"] if rig.bus.contention else []


def drive_while_cs_high(rig, grace=RELEASE):
    """Intervals in which the chip drives MISO although CS has been high for more than `grace` cycles."""
    ev = sorted([(c, 0, v) for c, v in rig.bus.cs_log] + [(c, 1, v) for c, v in rig.bus.drv_log])
    bad = []
    t_prev, cs, d, rise = 0, 1, False, -(10 ** 9)
    for c, kind, v in ev + [(rig.bus.cycle, 2, 0)]:
        if d and cs:
            lo = max(t_prev, rise + grace + 1)
            if lo < c:
                bad.append((lo, c))
        t_prev = c
        if kind == 0:
            if v and not cs:
                rise = c
            cs = v
        elif kind == 1:
            d = bool(v)
    return bad


def enable_release(rig, fr):
    """(cycles from the CS fall to MISO driven, cycles from the CS rise to MISO released) of one frame."""
    on = [c for c, d in rig.bus.drv_log if d and c >= fr.t_cs_fall]
    off = [c for c, d in rig.bus.drv_log if (not d) and c >= fr.t_cs_rise]
    return (on[0] - fr.t_cs_fall if on else None), (off[0] - fr.t_cs_rise if off else None)


# ---------------------------------------------------------------------------
# The controller's rig: spi_master.s against a hardware-like slave
# ---------------------------------------------------------------------------

class FastSlave:
    """Hardware-like SPI slave: samples MOSI on the sampling edge, changes MISO on the drive edge, one step after the
    master's pad edge; responds MSB or LSB first and records the bytes it received.  A CPHA 0 slave loads the next
    response byte at the trailing edge after a frame's last bit; that byte is given back when CS rises, so one
    response queue serves several frames (SpiSlaveModel drops it: a peer artefact, not a firmware defect).  A byte
    popped by a CS fall that clocked nothing (a glitch) stays lost."""

    def __init__(self, bus, resp, cpol, cpha, msb):
        self.b, self.resp, self.cpol, self.cpha, self.msb = bus, list(resp), cpol, cpha, msb
        self.rx, self.bits, self.out, self.idx = [], [], [], 8
        self.cur, self.fresh, self.frame_bytes = None, False, 0
        self.cs_events = 0
        self.errors = []

    def nextbit(self):
        if self.idx >= 8:
            self.cur = self.resp.pop(0) if self.resp else None
            self.fresh = True
            v = 0 if self.cur is None else self.cur
            self.out = [(v >> i) & 1 for i in (range(7, -1, -1) if self.msb else range(8))]
            self.idx = 0
        bit = self.out[self.idx]
        self.idx += 1
        self.b.set_input(MISO, bit)

    async def run(self):
        last_sck, last_cs = self.cpol, 1
        while True:
            await self.b.wait_cycle()
            cs, sck = self.b.resolved(CS), self.b.resolved(SCK)
            if cs:
                if last_cs == 0:
                    if self.bits:
                        self.errors.append(f"cs rise after {len(self.bits)} bits at {self.b.cycle}")
                    if self.fresh and self.frame_bytes and self.cur is not None and self.idx == 1:
                        self.resp.insert(0, self.cur)
                    self.fresh = False
                self.b.set_input(MISO, None)
                self.bits, self.idx = [], 8
                last_sck, last_cs = self.cpol, cs
                continue
            if last_cs:
                self.cs_events += 1
                self.bits, self.idx, self.frame_bytes = [], 8, 0
                if self.cpha == 0:
                    self.nextbit()
            if sck != last_sck:
                leading = sck != self.cpol
                if leading == (self.cpha == 0):
                    self.bits.append(self.b.resolved(MOSI))
                    self.fresh = False
                    if len(self.bits) == 8:
                        v = 0
                        for i, bt in enumerate(self.bits):
                            v = (v << 1 | bt) if self.msb else (v | bt << i)
                        self.rx.append(v)
                        self.frame_bytes += 1
                        self.bits = []
                else:
                    self.nextbit()
            last_sck, last_cs = sck, cs


def run_master_fw(words, cpol, cpha, msb, P, n=6, seed=0, word_gap=0, drain_after=None, peer="fast",
                  pre_slave=False, ncalls=1):
    """spi_master-style firmware against a slave peer.  word_gap: the host pushes one H2C word per word_gap cycles.
    drain_after: the host pops C2H only after this many cycles from the start (None: every cycle).  pre_slave: the
    slave runs from cycle 0, so a start-up CS glitch is seen.  peer: "fast" (FastSlave) or "repo" (SpiSlaveModel).
    Returns (ok, details)."""
    rnd = random.Random(seed)
    m = iss.Machine()
    m.load_words(list(words))
    bus = IssBus(m)
    bus.set_input(CS, 1)
    bus.set_input(SCK, cpol)
    bus.set_input(MOSI, 0)
    bus.apply_ext()
    m.align_start(0)
    m.threads[0].run = True
    txs = [[rnd.randrange(256) for _ in range(n)] for _ in range(ncalls)]
    resps = [[rnd.randrange(256) for _ in range(n)] for _ in range(ncalls)]
    allresp = [b for r in resps for b in r]
    if peer == "repo":
        slave = SpiSlaveModel(bus, sck=SCK, mosi=MOSI, miso=MISO, cs=CS, cpol=cpol, cpha=cpha, msb_first=msb,
                              response_bytes=bytes(allresp))
        get_rx = lambda: slave.received                     # noqa: E731
    else:
        slave = FastSlave(bus, allresp, cpol, cpha, msb)
        get_rx = lambda: slave.rx                           # noqa: E731
    if not pre_slave:
        for _ in range(40):
            bus.tick()
    coro = slave.run()
    feed = []
    for k in range(ncalls):
        feed += [n | (cpol << 8) | (cpha << 9) | ((1 if msb else 0) << 10) | (P << 16)] + txs[k]
    got: list[int] = []
    st = {"next": 0, "t0": bus.cycle}

    def pump():
        while feed and len(m.h2c) < iss.HOST_FIFO_DEPTH and bus.cycle >= st["next"]:
            m.push(feed.pop(0))
            st["next"] = bus.cycle + word_gap
        if drain_after is None or bus.cycle - st["t0"] >= drain_after:
            while (w := m.pop()) is not None:
                got.append(w)
        return len(got) >= n * ncalls

    def tick_all():
        bus.tick()
        try:
            coro.send(None)
        except StopIteration:
            pass

    try:
        coro.send(None)
        for _ in range(200_000):
            tick_all()
            if pump():
                break
        else:
            raise TimeoutError
        for _ in range(400):                                 # let CS rise
            tick_all()
    except TimeoutError:
        pass
    want_tx = [b for t in txs for b in t]
    ok = got == allresp and list(get_rx()) == want_tx and not slave.errors
    return ok, dict(got=got, resp=allresp, rx=list(get_rx()), tx=want_tx, errs=list(slave.errors))


# ---------------------------------------------------------------------------
# Target checks.  Each returns a list of problems (empty: it holds).  The mutant tests run the same checks on
# the mutated firmware and need at least one problem.
# ---------------------------------------------------------------------------

# -- P01 modes
P01_CASES = M8
P01D_CASES = [(0, 0, True), (0, 1, True), (1, 0, False), (1, 1, True)]


def p01(words, cp, ch, ms, mosi_delay=0):
    kw = {"mosi_delay": mosi_delay} if mosi_delay else {}
    frames = [dict(n=n, cs_setup=24, cs_hold=8, cs_high=40) for n in (3, 5, 1)]
    errs, rig = one_session(words, cp, ch, ms, 16, frames, seed=cp * 4 + ch * 2 + int(ms), **kw)
    return _flat(errs) + _contention(rig)


# -- P02 ceiling
def p02_run(words, cp, ch, ms, P, s):
    errs, rig = one_session(words, cp, ch, ms, P, [dict(n=16, cs_setup=40, cs_hold=P, cs_high=400)], setup=s,
                            check_viol=False, seed=P * 8 + s)
    return errs, list(rig.peer.violations), rig


def p02(words, cp, ch, ms):
    probs = []
    for P, s in ((8, 1), (10, 2)):
        errs, viol, rig = p02_run(words, cp, ch, ms, P, s)
        if errs or viol or rig.bus.contention:
            probs.append(f"P={P} s={s} not exact: {_flat(errs)[:2]} violations={viol[:2]}")
    for P, s in ((8, 2), (10, 3)):
        errs, viol, rig = p02_run(words, cp, ch, ms, P, s)
        if not viol:
            probs.append(f"P={P} s={s}: no set-up violation recorded")
    errs, viol, rig = p02_run(words, cp, ch, ms, 6, 0)
    if not any(e.startswith("miso") for _, es in errs for e in es):
        probs.append("P=6 s=0: MISO is exact")
    return probs


# -- P03 receive only
def p03(words, cp, ch, ms, P):
    rig = TRig(words, cp, ch, ms, P, 0)
    tx = bytes(range(0x30, 0x40))
    rig.set_tx(b"\xff" * 16)
    rig.frame(tx, cs_setup=60, cs_hold=P, cs_high=400)
    rig.tick(300)
    t = rig.pop_tokens()
    want = tok(16) if P == 6 else tok(16, under=1)
    probs = []
    if rig.rxbuf(16) != tx:
        probs.append(f"rxbuf {rig.rxbuf(16).hex()}")
    if t != [want]:
        probs.append(f"tokens {[hex(x) for x in t]} != [{want:#x}]")
    return probs


# -- P04 tCSS
def tcss_ok(words, cp, ch, S, ph, s, P=20):
    errs, _ = one_session(words, cp, ch, True, P, [dict(n=2, pre=ph, cs_setup=S, cs_hold=10, cs_high=300)],
                          setup=s, seed=S * 13 + ph)
    return not errs


def tcss_all(words, cp, ch, S, s, phases=range(12)):
    return all(tcss_ok(words, cp, ch, S, ph, s) for ph in phases)


def p04_s20(words, cp, ch):
    bad = [ph for ph in range(4) if not tcss_ok(words, cp, ch, SMIN, ph, 2)]
    return [f"S=20 s=2 fails at idle phases {bad}"] if bad else []


def p04_bounds(words, cp, ch):
    probs = []
    if ch == 0:
        for S, s in ((16, 1), (17, 2)):
            if not tcss_all(words, cp, ch, S, s):
                probs.append(f"CPHA 0: S={S} s={s} not exact at all 12 phases")
        for S, s in ((15, 1), (16, 2)):
            if tcss_all(words, cp, ch, S, s):
                probs.append(f"CPHA 0: S={S} s={s} exact at all 12 phases (the bound moved down)")
    else:
        for s in (1, 2):
            if not tcss_all(words, cp, ch, 12, s):
                probs.append(f"CPHA 1: S=12 s={s} not exact at all 12 phases")
        if tcss_all(words, cp, ch, 11, 1):
            probs.append("CPHA 1: S=11 exact at all 12 phases (the bound moved down)")
    return probs


# -- P05 a frame cut mid-byte
P05_CASES = [(cp, ch, ms, k, full) for cp, ch, ms in M4MIX for k in (1, 4, 7) for full in (0, 2)]


def p05(words, cp, ch, ms, k, full):
    frames = [dict(n=full + 1, abort=8 * full + k, cs_setup=30, cs_hold=8, cs_high=300),
              dict(n=3, cs_setup=30, cs_hold=8, cs_high=300)]
    errs, rig = one_session(words, cp, ch, ms, 16, frames, seed=k + full * 8)
    return _flat(errs) + _contention(rig)


# -- P06 CS pulses shorter than a byte
P06_CASES = [(cp, ch, kind, v) for cp, ch in ((0, 0), (1, 1)) for kind, v in
             (("low", 3), ("low", 6), ("low", 10), ("low", 40), ("clk", 1), ("clk", 7))]


def p06(words, cp, ch, kind, v):
    if kind == "low":          # clock-less: CS low for v cycles
        first = dict(n=1, abort=0, cs_setup=v, cs_hold=0, cs_high=200)
    else:                      # v SCK clocks
        first = dict(n=1, abort=v, cs_setup=20, cs_hold=4, cs_high=200)
    errs, rig = one_session(words, cp, ch, True, 16, [first, dict(n=2, cs_setup=24, cs_hold=4, cs_high=200)])
    probs = _flat(errs) + _contention(rig)
    if drive_while_cs_high(rig):
        probs.append(f"MISO driven with CS high: {drive_while_cs_high(rig)[:2]}")
    return probs


# -- P07 shared bus
P07_CASES = [(cp, ch, n) for cp, ch in M4 for n in (1, 8, 13)]


def p07(words, cp, ch, n):
    rig = TRig(words, cp, ch, True, 16, 1)
    rig.set_tx(b"\xc3\x3c\x99")
    a = rig.frame(b"\x11\x22\x33", cs_setup=24, cs_hold=4, cs_high=100)
    rig.bus.set_input(MISO, n & 1)                  # a bus-mate drives MISO while it is selected
    rig.run(rig.peer.junk_clocks(n))
    rig.bus.set_input(MISO, None)
    rig.tick(10)
    b = rig.frame(b"\x01\x02\x03", cs_setup=24, cs_hold=8, cs_high=300)
    rig.tick(200)
    t = rig.pop_tokens()
    probs = _contention(rig)
    if a.rx != b"\xc3\x3c\x99" or b.rx != b"\xc3\x3c\x99":
        probs.append(f"miso {a.rx.hex()} {b.rx.hex()}")
    if rig.rxbuf(3) != b"\x01\x02\x03" or t != [tok(3), tok(3)]:
        probs.append(f"rxbuf {rig.rxbuf(3).hex()} tokens {[hex(x) for x in t]}")
    if drive_while_cs_high(rig):
        probs.append(f"MISO driven with CS high: {drive_while_cs_high(rig)[:2]}")
    return probs


# -- P08 latency
P08_CASES = [(cp, ch, P, n, hold) for cp, ch in ((0, 0), (0, 1), (1, 1)) for P in (8, 16) for n in (1, 2, 5)
             for hold in range(8)]


def p08_measure(words, cp, ch, P, n, hold):
    rig = TRig(words, cp, ch, True, P, 1)
    rig.set_tx(bytes(range(n)))
    fr = rig.frame(bytes(n), cs_setup=24, cs_hold=hold, cs_high=120)
    return enable_release(rig, fr)


def p08(words, cp, ch, P, n, hold):
    en, rel = p08_measure(words, cp, ch, P, n, hold)
    probs = []
    if en is None or not 14 <= en <= 15:
        probs.append(f"MISO enabled {en} cycles after CS fall")
    if rel is None or rel > RELEASE:
        probs.append(f"MISO released {rel} cycles after CS rise")
    return probs


# -- P09 back to back at the published CS-high times
P09_CASES = [(cp, ch, hold) for cp, ch in M4 for hold in (0, 3, 6)]


def p09(words, cp, ch, hold):
    specs = [(3, None, GA), (2, 11, GP), (2, None, GA), (1, None, 300)]
    rig = TRig(words, cp, ch, True, 10, 1)
    rig.set_tx(b"\xa0\xa1\xa2")
    rx = []
    for i, (n, ab, G) in enumerate(specs):
        rx.append(rig.frame(bytes([0x50 + i] * n), abort_after_bits=ab, cs_setup=SMIN, cs_hold=hold, cs_high=G).rx)
    rig.tick(200)
    t = rig.pop_tokens()
    probs = _contention(rig)
    if t != [tok(3), tok(1, 3), tok(2), tok(1)]:
        probs.append(f"tokens {[hex(x) for x in t]}")
    if rx != [b"\xa0\xa1\xa2", b"\xa0", b"\xa0\xa1", b"\xa0"]:
        probs.append(f"miso {[r.hex() for r in rx]}")
    if rig.peer.violations:
        probs.append(f"violations {rig.peer.violations[:2]}")
    imgs = [img for _, img in rig.snaps]
    if len(imgs) == 4 and not (imgs[0][:3] == b"\x50" * 3 and imgs[1][0] == 0x51 and imgs[2][:2] == b"\x52" * 2
                               and imgs[3][0] == 0x53):
        probs.append("RXBUF at the tokens")
    return probs


# -- P10 a frame that starts too early is skipped and reported
P10_CASES = [(cp, ch, G) for cp, ch in ((0, 0), (1, 1)) for G in (20, 40, 60)]


def p10(words, cp, ch, G):
    rig = TRig(words, cp, ch, True, 16, 1)
    rig.set_tx(b"\x12\x34")
    a = rig.frame(b"\x01\x02", cs_setup=24, cs_hold=4, cs_high=G)
    b = rig.frame(b"\x03\x04", cs_setup=40, cs_hold=4, cs_high=10)              # starts too early: skipped whole
    rig.tick(300)
    t = rig.pop_tokens()
    c = rig.frame(b"\x05\x06", cs_setup=24, cs_hold=4, cs_high=40)
    rig.tick(300)
    t3 = rig.pop_tokens()
    probs = _contention(rig)
    if t != [tok(2), 1 << 22]:
        probs.append(f"tokens {[hex(x) for x in t]} != [0x2, 0x400000]")
    if a.rx != b"\x12\x34":
        probs.append(f"frame before: miso {a.rx.hex()}")
    on = [x for x, d in rig.bus.drv_log if d and b.t_cs_fall <= x < c.t_cs_fall + 10]
    if on:
        probs.append(f"MISO driven during the skipped frame at {on[:2]}")
    if len(rig.snaps) >= 2 and rig.snaps[1][1][:2] != b"\x01\x02":
        probs.append("the skipped frame stored data")
    if c.rx != b"\x12\x34" or t3 != [tok(2)] or rig.rxbuf(2) != b"\x05\x06":
        probs.append(f"frame after: miso {c.rx.hex()} tokens {[hex(x) for x in t3]} rxbuf {rig.rxbuf(2).hex()}")
    return probs


# -- P11 a 70-byte frame
P11_CASES = [(1, 1, True, 12), (0, 0, False, 8)]


def p11(words, cp, ch, ms, P):
    rig = TRig(words, cp, ch, ms, P, 1)
    tx = bytes((i * 7 + 1) & 0xFF for i in range(70))
    resp = bytes((i * 5 + 3) & 0xFF for i in range(64))
    rig.set_tx(resp)
    fr = rig.frame(tx, cs_setup=24, cs_hold=4, cs_high=200)
    rig.tick(100)
    t = rig.pop_tokens()
    probs = _contention(rig)
    if fr.rx != bytes(resp[i & 63] for i in range(70)):
        probs.append("MISO is not TXBUF[i & 63]")
    img = bytearray(64)
    for i in range(70):
        img[i & 63] = tx[i]
    if rig.rxbuf(64) != bytes(img):
        probs.append("RXBUF is not the last 64 bytes")
    if t != [tok(70)]:
        probs.append(f"tokens {[hex(x) for x in t]} != [{tok(70):#x}]")
    rig.set_tx(b"\x5a\xa5")
    fr2 = rig.frame(b"\x0f\xf0", cs_setup=24, cs_hold=4, cs_high=200)
    rig.tick(100)
    t2 = rig.pop_tokens()
    if fr2.rx != b"\x5a\xa5" or rig.rxbuf(2) != b"\x0f\xf0" or t2 != [tok(2)]:
        probs.append(f"next frame: miso {fr2.rx.hex()} rxbuf {rig.rxbuf(2).hex()} tokens {[hex(x) for x in t2]}")
    return probs


# -- P12 power-up with CS low
def p12(words):
    rig = TRig(words, 0, 0, True, 16, 1, boot=3000, cs_low=True)
    probs = []
    if rig.m._uio_driving(MISO):
        probs.append("MISO driven at power-up with CS low")
    for _ in range(6):                               # the clocks of a frame already in progress
        rig.bus.set_input(SCK, 1)
        rig.tick(8)
        rig.bus.set_input(SCK, 0)
        rig.tick(8)
    rig.bus.set_input(CS, 1)
    rig.tick(400)
    rise = next(c for c, v in rig.bus.cs_log if v)   # the CS rise that ends the frame already in progress at boot
    early = [c for c, d in rig.bus.drv_log if d and c <= rise]
    if early:                                        # not just at one instant: at no cycle from boot until that rise
        probs.append(f"MISO driven from cycle {early[0]} although the frame in progress at boot has not ended "
                     f"(CS rises at {rise})")
    t0 = rig.pop_tokens()
    if t0:
        probs.append(f"token for a frame the target never saw begin: {[hex(x) for x in t0]}")
    rig.set_tx(b"\x9a\xbc")
    fr = rig.frame(b"\x12\x34", cs_setup=24, cs_hold=4, cs_high=200)
    rig.tick(300)
    t = rig.pop_tokens()
    if fr.rx != b"\x9a\xbc" or rig.rxbuf(2) != b"\x12\x34" or t != [tok(2)]:
        probs.append(f"next frame: miso {fr.rx.hex()} rxbuf {rig.rxbuf(2).hex()} tokens {[hex(x) for x in t]}")
    return probs + _contention(rig)


# -- P13 C2H full: the host never pops
def p13(words, cp, ch):
    rig = TRig(words, cp, ch, True, 10, 1, drain=False)
    probs = []
    txs = []
    for k in range(6):
        tx = bytes((k * 16 + i) & 0xFF for i in range(3))
        resp = bytes((0xA0 + k * 3 + i) & 0xFF for i in range(3))
        rig.set_tx(resp)
        fr = rig.frame(tx, cs_setup=24, cs_hold=4, cs_high=150)
        txs.append(tx)
        if fr.rx != resp:
            probs.append(f"frame {k}: miso {fr.rx.hex()} != {resp.hex()}")
    rig.tick(200)
    toks = []
    while (w := rig.m.pop()) is not None:
        toks.append(w)
    if toks != [tok(3)] * 4:
        probs.append(f"C2H holds {[hex(x) for x in toks]}, not 4 tokens")
    if rig.rxbuf(3) != txs[-1]:
        probs.append(f"RXBUF of frame 6 {rig.rxbuf(3).hex()} != {txs[-1].hex()}")
    # the target is still serving after the host catches up
    rig.drain = True
    rig.set_tx(b"\x77\x88")
    fr = rig.frame(b"\x01\x02", cs_setup=24, cs_hold=4, cs_high=150)
    rig.tick(200)
    t = rig.pop_tokens()
    if fr.rx != b"\x77\x88" or t != [tok(2)]:
        probs.append(f"after draining: miso {fr.rx.hex()} tokens {[hex(x) for x in t]}")
    return probs + _contention(rig)


# -- P14 / S4 seeded random sequences
def random_sequence(words, mode, sq):
    """One seeded sequence of 3-8 frames of random mode, order, P, length, cut and junk clocks.  contract: every
    frame at the published timing must be exact and none late.  relaxed (G >= 36): every frame exact or reported
    late, a late token carrying no data.  wild (G 2..30): no hang, no contention, sane tokens.
    Returns (problems, frames, late)."""
    rnd = random.Random(sq)
    cp, ch, ms = rnd.randrange(2), rnd.randrange(2), rnd.random() < 0.5
    P = rnd.choice([8, 10, 12, 16, 20, 30])
    s = 1 if P == 8 else rnd.choice([0, 1, 2])
    rig = TRig(words, cp, ch, ms, P, s, boot=rnd.randrange(2500, 2520))
    pend = []
    for _ in range(rnd.randrange(3, 9)):
        n = rnd.choice([1, 1, 2, 3, 5, 9, 17, 70])
        tx = bytes(rnd.randrange(256) for _ in range(n))
        resp = bytes(rnd.randrange(256) for _ in range(n))
        rig.set_tx(resp)
        kind = rnd.random()
        abort = None
        if kind < 0.15:
            abort = rnd.randrange(0, 8 * n)                          # partial (or clock-less when 0)
        this_partial = abort is not None and abort % 8 != 0
        if mode == "contract":
            G = (GP if this_partial else GA) + rnd.randrange(0, 4)
            S = SMIN + rnd.randrange(0, 3)
        else:
            G = rnd.choice([36, 40, 50, 60, 80, 100, 130, 200] if mode == "relaxed" else [2, 3, 6, 10, 20, 30])
            S = rnd.choice([20, 24, 30])
        hold = rnd.choice([0, 1, 2, 5, 12])
        if rnd.random() < 0.15:                                      # foreign clocks, a bus-mate on MISO
            rig.tick(32)
            rig.bus.set_input(MISO, rnd.randrange(2))
            rig.run(rig.peer.junk_clocks(rnd.randrange(1, 12)))
            rig.bus.set_input(MISO, None)
            rig.tick(GP if mode == "contract" else rnd.choice([0, 20, 200]))
        rig.tick(rnd.randrange(0, 4))
        nv = len(rig.peer.violations)
        fr = rig.frame(tx, abort_after_bits=abort, cs_setup=S, cs_hold=hold, cs_high=G)
        sent = bytes(rig.m.mem[TXBUF + (i & 63)] for i in range(len(tx)))
        pend.append((tx, sent, fr, abort, len(rig.peer.violations) > nv))
    rig.tick(600)
    toks = rig.pop_tokens()
    probs = []
    if mode == "wild":
        if not all((t >> 22) & 1 or (t & 0xFFFF) <= 70 for t in toks) or len(toks) > len(pend):
            probs.append(f"tokens {[hex(t) for t in toks]}")
        if rig.bus.contention:
            probs.append(f"contention {rig.bus.contention[:3]}")
        return probs, len(pend), 0
    if len(toks) != len(pend):
        return [f"{len(toks)} tokens for {len(pend)} frames (mode {cp}{ch}{int(ms)} P={P})"], len(pend), 0
    nlate = 0
    for idx, ((tx, resp, fr, abort, viol), t) in enumerate(zip(pend, toks)):
        late = (t >> 22) & 1
        nlate += late
        nfull = len(tx) if abort is None else abort // 8
        part = 0 if abort is None else abort % 8
        img = rig.snaps[idx][1] if idx < len(rig.snaps) else bytes(64)
        want = bytearray(img)
        for i in range(nfull):
            want[i & 63] = tx[i]
        exact = (fr.rx == resp[:nfull] and (t & 0xFFFF) == nfull and ((t >> 16) & 7) == part
                 and not ((t >> 21) & 1) and not viol and img == bytes(want) and rig.snaps[idx][0] == t)
        where = f"mode {cp}{ch}{int(ms)} P={P} s={s} n={len(tx)} abort={abort} tok={t:#x}"
        if mode == "contract" and late:
            probs.append(f"late flag at the contract timing ({where})")
            break
        if late and (t & 0x7FFFF):
            probs.append(f"a late token carries data ({where})")
            break
        if not late and not exact:
            probs.append(f"inexact unflagged frame ({where} rx={fr.rx[:8].hex()} want={resp[:nfull][:8].hex()} "
                         f"viol={viol})")
            break
    if rig.bus.contention:
        probs.append(f"contention {rig.bus.contention[:3]}")
    return probs, len(pend), nlate


# -- P16 thread 1 beside the target
T1 = """
.org 0x200
t1:     rdtime  r2
loop1:  addi    r2, r2, 100
        waitt   r2, 0
        setp    0x800
        addi    r2, r2, 100
        waitt   r2, 0
        clrp    0x800
        b       loop1
"""


def p16(fw_path, cp, ch):
    """A 200-cycle square wave on uo_out[3] (pin 11) from thread 1, WAITT-timed, while 8 frames are served: every
    half period stays exactly 100 cycles and every frame is exact."""
    words = _text_words(fw_path.read_text() + T1)
    regdev = fw_path == REGDEV_FW
    rig = TRig(words, cp, ch, True, 64 if regdev else 10, 1, thread1=0x200, track=(11,))
    probs = []
    for k in range(8):
        if regdev:
            fr = rig.frame(b"\x0a\x00\x00\x00", cs_setup=24, cs_hold=4, cs_high=300)
            if fr.rx != b"\x0e\xe7\xe7\xe7":
                probs.append(f"frame {k}: miso {fr.rx.hex()}")
        else:
            tx = bytes((k * 11 + i) & 0xFF for i in range(5))
            resp = bytes((k * 7 + 3 * i) & 0xFF for i in range(5))
            rig.set_tx(resp)
            fr = rig.frame(tx, cs_setup=24, cs_hold=4, cs_high=300)
            rig.tick(50)
            t = rig.pop_tokens()
            if fr.rx != resp or rig.rxbuf(5) != tx or t != [tok(5)]:
                probs.append(f"frame {k}: miso {fr.rx.hex()} tokens {[hex(x) for x in t]}")
    e = rig.edges[11]
    gaps = sorted({b - a for a, b in zip(e, e[1:])})
    if gaps != [100] or len(e) < 40:
        probs.append(f"thread 1 square wave: {len(e)} edges, gaps {gaps}")
    return probs


# ---------------------------------------------------------------------------
# P01-P14, P16: the tests
# ---------------------------------------------------------------------------

def test_firmware_is_the_assembled_file():
    """The images under test assemble from fw/examples and have the sizes the specification records."""
    assert len(target_words()) == 124 and len(master_words()) == 72 and len(regdev_words()) == 320


@pytest.mark.parametrize("c", P01_CASES, ids=_id)
def test_p01_target_modes(c):
    assert not p01(target_words(), *c)


@pytest.mark.parametrize("c", P01D_CASES, ids=_id)
def test_p01_target_modes_mosi_clock_to_out(c):
    """MOSI changes one cycle AFTER its drive edge (a real master's clock-to-out): a target that sampled at the
    wrong edge would now read the neighbouring bit."""
    assert not p01(target_words(), *c, mosi_delay=1)


@pytest.mark.parametrize("c", M4MIX, ids=_id)
def test_p02_target_ceiling(c):
    probs = p02(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", M8, ids=_id)
def test_p03_target_receive_only_p6(c):
    assert not p03(target_words(), *c, 6)


@pytest.mark.parametrize("c", M8, ids=_id)
def test_p03_target_receive_only_p4_flags_underrun(c):
    """At P=4 the received bytes are still exact; the transmitter cannot keep up and says so (token bit 21)."""
    assert not p03(target_words(), *c, 4)


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p04_target_tcss_20_holds(c):
    assert not p04_s20(target_words(), *c)


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p04_target_tcss_bounds(c):
    probs = p04_bounds(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", P05_CASES, ids=_id)
def test_p05_target_partial_byte(c):
    probs = p05(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", P06_CASES, ids=_id)
def test_p06_target_short_cs(c):
    probs = p06(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", P07_CASES, ids=_id)
def test_p07_target_shared_bus(c):
    probs = p07(target_words(), *c)
    assert not probs, probs


def test_p08_target_latency():
    words = target_words()
    en, rel = [], []
    for c in P08_CASES:
        e, r = p08_measure(words, *c)
        assert e is not None and 14 <= e <= 15, (c, "MISO enabled", e)
        assert r is not None and r <= RELEASE, (c, "MISO released", r)
        en.append(e)
        rel.append(r)
    print(f"P08 MISO enable {min(en)}..{max(en)}, release {min(rel)}..{max(rel)} cycles ({len(en)} shapes)")


@pytest.mark.parametrize("c", P09_CASES, ids=_id)
def test_p09_target_back_to_back(c):
    probs = p09(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", P10_CASES, ids=_id)
def test_p10_target_late_frame_is_skipped_and_reported(c):
    probs = p10(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", P11_CASES, ids=_id)
def test_p11_target_long_frame(c):
    probs = p11(target_words(), *c)
    assert not probs, probs


def test_p12_target_boot_with_cs_low():
    probs = p12(target_words())
    assert not probs, probs


@pytest.mark.parametrize("c", [(0, 0), (1, 1)], ids=_id)
def test_p13_target_c2h_full(c):
    probs = p13(target_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("chunk", range(4))
def test_p14_target_random_contract(chunk):
    words = target_words()
    nf = 0
    for sq in range(chunk * 25, chunk * 25 + 25):
        probs, n, late = random_sequence(words, "contract", sq)
        nf += n
        assert not probs, (sq, probs)
    print(f"P14 chunk {chunk}: 25 sequences, {nf} frames")


@pytest.mark.parametrize("c", [(0, 0), (1, 1)], ids=_id)
def test_p16_target_thread1_free(c):
    probs = p16(TARGET_FW, *c)
    assert not probs, probs


# ---------------------------------------------------------------------------
# The register device: spi_regdev.s against the nRF24L01 oracle
# ---------------------------------------------------------------------------

SCRIPT = [b"\xff", b"\x00\x00", b"\x03\x00", b"\x0a\x00\x00\x00\x00\x00", b"\x20\x0b", b"\x00\x00",
          b"\x30\x11\x22\x33\x44\x55", b"\x10\x00\x00\x00\x00\x00", "RXDR", b"\xff", b"\x27\x40", b"\xff",
          b"\x61\x00\x00", b"\x17\x00"]
FLOOR_FRAMES = [b"\x0a\x00\x00\x00\x00\x00", b"\x20\x7f", b"\x00\x00"]


def tokr(nbytes, cmd, partial=0, late=0):
    return (nbytes & 0xFFFF) | (partial << 16) | (late << 22) | (((cmd & 0xFF) << 24) if nbytes else 0)


def run_script(words, cp, ch, ms, P, frames, ph=0, setup=1, S=24, G=200):
    """Frames (bytes, or (bytes, cut after n bits), or "RXDR": the host raises STATUS.RX_DR) against the device and
    the oracle: MISO bytes, tokens, violations and the register file at the end.  Returns the problems."""
    rig = TRig(words, cp, ch, ms, P, setup)
    ora = Nrf24Regs()
    errs = []
    rig.tick(ph)
    for k, f in enumerate(frames):
        if f == "RXDR":
            rig.m.mem[REGS + 0x38] |= 0x40
            ora.mem[0x38] |= 0x40
            continue
        tx, ab = f if isinstance(f, tuple) else (f, None)
        nv = len(rig.peer.violations)
        fr = rig.frame(tx, abort_after_bits=ab, cs_setup=S, cs_hold=4, cs_high=G)
        rig.tick(150)
        toks = rig.pop_tokens()
        nfull = len(tx) if ab is None else ab // 8
        want = ora.frame(tx[:nfull]) if nfull else b""
        if fr.rx != want[:nfull]:
            errs.append(f"frame {k}: miso {fr.rx.hex()} != {want[:nfull].hex()}")
        wt = tokr(nfull, tx[0] if nfull else 0, 0 if ab is None else ab % 8)
        if toks != [wt]:
            errs.append(f"frame {k}: tokens {[hex(t) for t in toks]} != [{wt:#x}]")
        if len(rig.peer.violations) > nv:
            errs.append(f"frame {k}: violations")
    if bytes(rig.m.mem[REGS:REGS + 256]) != bytes(ora.mem):
        errs.append("register file differs from the oracle")
    if rig.bus.contention:
        errs.append("contention")
    return errs


def random_regdev_frames(seed, count):
    rnd = random.Random(seed)
    frames = []
    for _ in range(count):
        cmd = rnd.choice([rnd.randrange(32), 0x20 | rnd.randrange(32), 0xFF, 0x61, 0x27])
        frames.append(bytes([cmd] + [rnd.randrange(256) for _ in range(rnd.randrange(0, 7))]))
    return frames


def regdev_floor_ok(words, cp, ch, P, s=1, Ss=range(20, 30), phases=range(2)):
    """True when R_REGISTER / W_REGISTER / NOP are exact at SCK period P for every CS set-up in Ss and idle phase."""
    return all(not run_script(words, cp, ch, True, P, FLOOR_FRAMES, ph=ph, S=S, setup=s)
               for ph in phases for S in Ss)


def regdev_floor_failures(words, cp, ch, P, s=1, Ss=range(20, 30), phases=range(2)):
    return sum(bool(run_script(words, cp, ch, True, P, FLOOR_FRAMES, ph=ph, S=S, setup=s))
               for ph in phases for S in Ss)


def regdev_contract(words, cp, ch):
    """P 32 (CPHA 0) / 52 (CPHA 1), S 20, CS high 100 / 170 after a cut byte, cut frames, 6 idle phases: all exact,
    no late token, MISO enabled 14-15 cycles after every CS fall, released within REGDEV_RELEASE[CPHA] (32 / 48)
    cycles after every CS rise and never driven with CS high after that."""
    P = REGDEV_P[ch]
    frames = [b"\x20\x01", (b"\x30\x11\x22", 13), b"\x10\x00\x00", (b"\x00\x00", 3), b"\xff", b"\x00\x00"]
    probs = []
    for ph in range(6):
        rig = TRig(words, cp, ch, True, P, 1)
        ora = Nrf24Regs()
        rig.tick(ph)
        outs, lat = [], []
        for f in frames:
            tx, ab = f if isinstance(f, tuple) else (f, None)
            part = ab is not None and ab % 8
            fr = rig.frame(tx, abort_after_bits=ab, cs_setup=SMIN, cs_hold=2, cs_high=GP if part else GA)
            lat.append(enable_release(rig, fr))
            nfull = len(tx) if ab is None else ab // 8
            outs.append(fr.rx == (ora.frame(tx[:nfull]) if nfull else b"")[:nfull])
        rig.tick(300)
        toks = rig.pop_tokens()
        held = drive_while_cs_high(rig, REGDEV_RELEASE[ch])
        lat_ok = all(e is not None and 14 <= e <= 15 and r is not None and r <= REGDEV_RELEASE[ch] for e, r in lat)
        if not (all(outs) and len(toks) == 6 and not any((t >> 22) & 1 for t in toks)
                and bytes(rig.m.mem[REGS:REGS + 256]) == bytes(ora.mem) and not rig.peer.violations
                and lat_ok and not held):
            probs.append(f"phase {ph}: miso ok {outs}, tokens {[hex(t) for t in toks]}, MISO (enable, release) "
                         f"{lat}, driven with CS high {held[:2]}")
    return probs


REL_FRAMES = [(b"\xff", None), (b"\x00", None), (b"\x20", None),         # command only: NOP, R_REGISTER, W_REGISTER
              (b"\x00\x00", None), (b"\x20\x01", None), (b"\x30\x11\x22", None),   # with 1 or 2 data bytes
              (b"\x00\x00", 3), (b"\x20\x01", 9), (b"\x30\x11\x22", 17)]     # cut mid-byte (command / data)


def regdev_release_sweep(words, cp, ch, Ps, Ss, phases, holds):
    """MISO enable / release latency of the register device over REL_FRAMES at SCK periods Ps, CS set-ups Ss, idle
    phases and CS hold times (CS high GA / GP after the frame).  Returns (worst release, where, min enable, max enable,
    problems); a problem is a frame in which MISO was not driven when CS rose (its release time would mean nothing),
    a missing enable or release, or contention."""
    worst, where, en_lo, en_hi, probs = -1, None, 99, -1, []
    for P in Ps:
        for S in Ss:
            for ph in phases:
                rig = TRig(words, cp, ch, True, P, 1)
                rig.tick(ph)
                for tx, ab in REL_FRAMES:
                    for hold in holds:
                        part = ab is not None and ab % 8
                        fr = rig.frame(tx, abort_after_bits=ab, cs_setup=S, cs_hold=hold, cs_high=GP if part else GA)
                        en, rel = enable_release(rig, fr)
                        at = dict(P=P, S=S, ph=ph, hold=hold, tx=tx.hex(), cut=ab)
                        at_rise = [d for c, d in rig.bus.drv_log if c <= fr.t_cs_rise][-1:]
                        if en is None or rel is None or at_rise != [True]:
                            probs.append((at, en, rel))
                            continue
                        en_lo, en_hi = min(en_lo, en), max(en_hi, en)
                        if rel > worst:
                            worst, where = rel, at
                if rig.bus.contention:
                    probs.append((dict(P=P, S=S, ph=ph), "contention", rig.bus.contention[:2]))
    return worst, where, en_lo, en_hi, probs


@pytest.mark.parametrize("c", M8, ids=_id)
def test_p17_regdev_script(c):
    probs = run_script(regdev_words(), *c, 64, SCRIPT)
    assert not probs, probs


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p17_regdev_random(c):
    probs = run_script(regdev_words(), c[0], c[1], True, 64, random_regdev_frames(c[0] * 2 + c[1], 25))
    assert not probs, probs


@pytest.mark.parametrize("k", [0, 1, 3, 7, 11, 21])
@pytest.mark.parametrize("c", M4, ids=_id)
def test_p18_regdev_cut_write(c, k):
    """A W_REGISTER whose data byte is cut by CS leaves the register unchanged (k bits of 0x25 5A A5 sent)."""
    probs = run_script(regdev_words(), c[0], c[1], True, 64, [(b"\x25\x5a\xa5", k), b"\x05\x00\x00"])
    assert not probs, probs


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p19_regdev_floor(c):
    cp, ch = c
    words = regdev_words()
    P_ok, P_bad = (28, 26) if ch == 0 else (46, 44)
    assert regdev_floor_ok(words, cp, ch, P_ok), f"P={P_ok} is not exact at every CS set-up and phase"
    bad = regdev_floor_failures(words, cp, ch, P_bad)
    print(f"P19 mode {cp}{ch}: P={P_ok} exact, P={P_bad} fails at {bad}/20 (S, phase) points")
    assert bad >= 1, f"P={P_bad} is exact everywhere: the floor moved down"


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p20_regdev_contract(c):
    probs = regdev_contract(regdev_words(), *c)
    assert not probs, probs


@pytest.mark.parametrize("c", [(0, 0), (1, 1)], ids=_id)
def test_p16_regdev_thread1_free(c):
    probs = p16(REGDEV_FW, *c)
    assert not probs, probs


# ---------------------------------------------------------------------------
# The controller: spi_master.s
# ---------------------------------------------------------------------------

MASTER_HOSTS = {
    "instant": dict(n=6),
    "slow256": dict(n=6, word_gap=256),                        # one H2C word per 256 cycles, as the host port delivers
    "undrained": dict(n=12, drain_after=40000),                # C2H not read during a transfer of > 4 bytes
    "repo_slave": dict(n=6, peer="repo"),                      # the repo's SpiSlaveModel, which also flags protocol errors
}
MASTER_PS = (100, 44, 22, 8, 6)


def master_exact(words, cp, ch, P, host, msb=True, **kw):
    k = dict(MASTER_HOSTS[host])
    k.update(kw)
    ok, d = run_master_fw(words, cp, ch, msb, P, seed=P * 7 + cp * 2 + ch, **k)
    return ok, d


@pytest.mark.parametrize("host", list(MASTER_HOSTS))
@pytest.mark.parametrize("c", M4, ids=_id)
def test_p22_master_rates(c, host):
    """Exact at every SCK period down to 6 cycles, however slowly the host feeds H2C and whether or not it drains C2H."""
    words = master_words()
    for P in MASTER_PS:
        ok, d = master_exact(words, *c, P, host)
        assert ok, (P, d)


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p22_master_lsb_first_two_descriptors(c):
    words = master_words()
    for P in (100, 24, 10, 6):
        ok, d = run_master_fw(words, c[0], c[1], False, P, n=5, seed=P, ncalls=2)
        assert ok, (P, d)


@pytest.mark.parametrize("c", M4, ids=_id)
def test_p22_master_no_boot_glitch(c):
    """The slave runs from cycle 0: CS must not pulse low while the pins are configured."""
    ok, d = run_master_fw(master_words(), c[0], c[1], True, 100, n=3, pre_slave=True)
    assert ok, d


# ---------------------------------------------------------------------------
# P15 / P21 / P23: mutants of the firmware, built in-process, must all be killed
# ---------------------------------------------------------------------------

NOP = "        nop"

# name, text to find (exactly once), replacement, designated killer checks (all of them must fail)
TARGET_MUTANTS = [
    ("miso_never_released", "fend:   pincfg  r0                      ; MISO released", "fend:   nop", ("P07", "P08")),
    ("miso_never_driven", "        pincfg  r7                      ; MISO driven", "        pincfg  r0", ("P01",)),
    ("receiver_not_frozen", "        scfg    0, r7                   ; receiver frozen", NOP + " ;", ("P05", "P07")),
    ("no_scrub_after_partial", "        jal     r4, scrub               ; finish the byte", NOP + " ;", ("P05",)),
    ("scrub_one_pulse_long", "        xori    r1, r6, 1               ; leading level",
     "        xori    r1, r6, 1\n        addi    r2, r2, 1", ("P05",)),
    ("tx_not_flushed", "        sstop   1                       ; transmitter flushed", NOP + " ;", ("P01",)),
    ("cs_rise_edge_not_level", ".equ CS_HIGH_W, W_EN | (W_HIGH << 5) | PIN_UIO0",
     ".equ CS_HIGH_W, W_EN | (W_RISE << 5) | PIN_UIO0", ("P06",)),
    ("byte0_read_at_rearm",
     "idle:   waite   r1, r0                  ; CS low (the watcher has been armed since the CS rise)\n"
     "        lb      r2, [r0 + TXBUF]",
     "        lb      r2, [r0 + TXBUF]\nidle:   waite   r1, r0", ("P01",)),
    ("late_frames_not_skipped", "        bbs     r1, TS_PEND, late       ; CS fell again", NOP + " ;", ("P10",)),
    ("no_fall_latch_in_fend", "        watch   CS_LOW_W                ; latch the next CS fall", NOP + " ;", ("P01",)),
    ("late_flag_never_set", "        lui     r3, 0x40\n        pushnb  r3                      ; ... and report it",
     NOP + "\n        pushnb  r3 ;", ("P10",)),
    ("cpha_ignored", "        lui     r2, %hi(S_CPHA)", "        li      r2, 0", ("P01d",)),
    ("cpol_ignored", "        lui     r2, %hi(S_CPOL)", "        li      r2, 0", ("P01",)),
    ("msb_ignored", "        lui     r2, %hi(S_MSB)", "        li      r2, 0", ("P01",)),
    ("partial_count_wrong", "        andi    r2, r2, 7               ; bits of an unfinished byte",
     "        andi    r2, r2, 3", ("P05",)),
    ("rx_ring_unmasked", "take:   sin     r1, 0, 8                ; valid: does not block\n        andi    r2, r5, 63",
     "take:   sin     r1, 0, 8\n        andi    r2, r5, 127", ("P11",)),
    ("tx_ring_unmasked", "        andi    r2, r4, 63              ; holding register free", "        andi    r2, r4, 127 ;",
     ("P11",)),
    ("fall_path_slower", "        sstart  1, r0                   ; -> shifter",
     NOP + "\n" + NOP + "\n        sstart  1, r0", ("P04s20",)),
    ("underrun_not_reported", "        lui     r6, 0x20                ; tx_underrun", NOP + " ;", ("P03p4",)),
    ("last_byte_dropped", "        bbs     r1, SS_RXVALID, f_byte  ; a byte that completed", NOP + " ;", ("P11", "P03")),
    ("no_boot_wait_cs_high", "        waitp   r0, r0, CS_HIGH_P       ; start outside a frame", NOP + " ;", ("P12",)),
]

REGDEV_MUTANTS = [
    ("w_register_stores_nothing", "t_plain:\n        sb      r3, [r4 + REGS]", "t_plain:\n        nop", ("P17",)),
    ("no_status_w1c", "        bne     r4, r1, t_plain", "        b       t_plain", ("P17",)),
    ("first_reply_not_queued",
     "        sout    1, r1, 8                ; data byte 0 out (the holding register is free)", NOP, ("P17",)),
    ("status_read_at_rearm", "idle:   waite   r1, r0                  ; CS low\n        lb      r1, [r0 + REGS + ST_OFF]",
     "        lb      r1, [r0 + REGS + ST_OFF]\nidle:   waite   r1, r0", ("P17",)),
    ("reply_pointer_not_advanced", "        addi    r5, r4, 1", "        addi    r5, r4, 0", ("P17",)),
    ("write_pointer_not_advanced", "t_plain:\n        sb      r3, [r4 + REGS]\n        addi    r4, r4, 1",
     "t_plain:\n        sb      r3, [r4 + REGS]\n        nop", ("P17",)),
    ("reply_ignores_command",
     "        lb      r1, [r4 + REGS]\n"
     "        sout    1, r1, 8                ; data byte 0 out (the holding register is free)",
     "        lb      r1, [r0 + REGS + ST_OFF]\n        sout    1, r1, 8", ("P17",)),
    ("cmd_path_slower", "        sout    1, r1, 8                ; data byte 0 out (the holding register is free)",
     NOP + "\n" + NOP + "\n        sout    1, r1, 8", ("P19",)),
    ("writes_for_every_command", "        li      r4, -1", NOP + " ;", ("P17",)),
    ("token_without_command", "        slli    r6, r6, 24", "        li      r6, 0", ("P17",)),
]

# the pre-fix controller: the three late-queue defects of the original spi_master.s are exactly what the master
# mutants re-create
MASTER_MUTANTS = [
    ("late_loop", [("xfer:   beq     r4, r2, rx             ; all n queued\n"
                    "        lb      r1, [r4 + TXQ]\n"
                    "        sout    0, r1, 8               ; byte k+1 is queued BEFORE byte k is awaited: the clock never parks\n"
                    "        inc     r4\n"
                    "rx:     sin     r3, 0, 8               ; full duplex: word received for this byte",
                    "xfer:   sin     r3, 0, 8"),
                   ("        bne     r5, r2, xfer\nfinish:",
                    "        beq     r5, r2, finish\n        lb      r1, [r4 + TXQ]\n        sout    0, r1, 8\n"
                    "        inc     r4\n        b       xfer\nfinish:")], ("P23_late",)),
    ("cs_glitch", [("        setp    CS_M                   ; CS idle high BEFORE the pin becomes an output (the other order\n"
                    "        li      r1, CS_M|MOSI_M|SCK_M  ; pulses CS low for two cycles at start-up: POUT resets to 0)\n"
                    "        pincfg  r1                     ; DIR: outputs for CS, MOSI, SCK (MISO input)",
                    "        li      r1, CS_M|MOSI_M|SCK_M\n        pincfg  r1\n        setp    CS_M")],
     ("P23_glitch",)),
    ("no_sck_idle_block", [("        bbc     r1, 8, clk_idle_low\n        setp    SCK_M\n        b       clk_set\n"
                            "clk_idle_low:\n        clrp    SCK_M\n", "")], ("P23_noidle",)),
]


def _mutate(path, edits):
    text = path.read_text()
    for old, new in edits:
        assert text.count(old) == 1, f"{path.name}: {old.splitlines()[0]!r} occurs {text.count(old)} times"
        text = text.replace(old, new, 1)
    return text


@lru_cache(maxsize=None)
def target_mutant_words(name):
    row = next(m for m in TARGET_MUTANTS if m[0] == name)
    return _text_words(_mutate(TARGET_FW, [(row[1], row[2])]))


@lru_cache(maxsize=None)
def regdev_mutant_words(name):
    row = next(m for m in REGDEV_MUTANTS if m[0] == name)
    return _text_words(_mutate(REGDEV_FW, [(row[1], row[2])]))


@lru_cache(maxsize=None)
def master_mutant_words(name):
    row = next(m for m in MASTER_MUTANTS if m[0] == name)
    return _text_words(_mutate(MASTER_FW, row[1]))


def _first(check, cases):
    """The problems of the first case of `cases` that has any (a check that raises counts as a problem)."""
    for c in cases:
        try:
            probs = check(c)
        except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
            probs = [f"check raised {e!r}"]
        if probs:
            return [f"{c}: {probs[0]}"]
    return []


KILLERS = {
    "P01": lambda w: _first(lambda c: p01(w, *c), P01_CASES),
    "P01d": lambda w: _first(lambda c: p01(w, *c, mosi_delay=1), P01D_CASES),
    "P03": lambda w: _first(lambda c: p03(w, *c[:3], c[3]), [m + (P,) for P in (6, 4) for m in M8]),
    "P03p4": lambda w: _first(lambda c: p03(w, *c, 4), M8),
    "P04s20": lambda w: _first(lambda c: p04_s20(w, *c), M4),
    "P05": lambda w: _first(lambda c: p05(w, *c), P05_CASES),
    "P06": lambda w: _first(lambda c: p06(w, *c), P06_CASES),
    "P07": lambda w: _first(lambda c: p07(w, *c), P07_CASES),
    "P08": lambda w: _first(lambda c: p08(w, *c), P08_CASES),
    "P10": lambda w: _first(lambda c: p10(w, *c), P10_CASES),
    "P11": lambda w: _first(lambda c: p11(w, *c), P11_CASES),
    "P12": lambda w: p12(w),
}
REGDEV_KILLERS = {
    "P17": lambda w: _first(lambda c: run_script(w, *c, 64, SCRIPT), M8),
    "P19": lambda w: [] if regdev_floor_ok(w, 0, 0, 28) else ["P=28 (CPHA 0) is not exact at every CS set-up"],
}


def test_p15_every_mutant_builds_and_differs():
    base = {"target": target_words(), "regdev": regdev_words(), "master": master_words()}
    seen = set()
    for name, *_ in TARGET_MUTANTS:
        w = target_mutant_words(name)
        assert w != base["target"] and w not in seen, name
        seen.add(w)
    for name, *_ in REGDEV_MUTANTS:
        w = regdev_mutant_words(name)
        assert w != base["regdev"] and w not in seen, name
        seen.add(w)
    for name, *_ in MASTER_MUTANTS:
        w = master_mutant_words(name)
        assert w != base["master"] and w not in seen, name
        seen.add(w)
    assert len(TARGET_MUTANTS) == 21 and len(REGDEV_MUTANTS) == 10 and len(MASTER_MUTANTS) == 3


def test_p15_unmutated_target_passes_every_killer_check():
    for name, check in KILLERS.items():
        assert check(target_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in TARGET_MUTANTS])
def test_p15_target_mutant_is_killed(name):
    row = next(m for m in TARGET_MUTANTS if m[0] == name)
    words = target_mutant_words(name)
    for killer in row[3]:
        probs = KILLERS[killer](words)
        print(f"P15 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


def test_p15_cpha_ignored_is_invisible_without_clock_to_out():
    """Why mosi_delay exists: with MOSI changing together with the leading edge, a target that ignores CPHA reads
    the right bits by accident; only the clock-to-out of a real master exposes it."""
    words = target_mutant_words("cpha_ignored")
    assert KILLERS["P01"](words) == []
    assert KILLERS["P01d"](words) != []


def test_p21_unmutated_regdev_passes_every_killer_check():
    for name, check in REGDEV_KILLERS.items():
        assert check(regdev_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in REGDEV_MUTANTS])
def test_p21_regdev_mutant_is_killed(name):
    row = next(m for m in REGDEV_MUTANTS if m[0] == name)
    words = regdev_mutant_words(name)
    for killer in row[3]:
        probs = REGDEV_KILLERS[killer](words)
        print(f"P21 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


def test_p23_master_mutant_late_loop_fails_where_the_fix_holds():
    """Queueing byte k+1 only after SIN k: fails at P=16 (CPHA 0) and P=24 (CPHA 1); the shipped controller is exact."""
    mut, good = master_mutant_words("late_loop"), master_words()
    for cp, ch, P in ((0, 0, 16), (0, 1, 24)):
        ok, d = master_exact(mut, cp, ch, P, "instant")
        assert not ok, f"late_loop survives CPOL {cp} CPHA {ch} P={P}"
        assert master_exact(good, cp, ch, P, "instant")[0]


def test_p23_master_mutant_cs_glitch_fails_with_the_slave_running_from_boot():
    """PINCFG before SETP pulses CS low for two cycles at start-up: a slave that is already listening sees a frame."""
    mut = master_mutant_words("cs_glitch")
    fails = [(cp, ch) for cp, ch in M4 if not run_master_fw(mut, cp, ch, True, 100, n=3, pre_slave=True)[0]]
    print(f"P23 cs_glitch fails in modes {fails}")
    assert (0, 0) in fails and fails


def test_p23_master_mutant_no_sck_idle_block_fails_mode_2():
    """Without the SETP/CLRP SCK block the pin falls back to POUT[3] = 0 at SSTOP: CPOL 1 / CPHA 0 gets a spurious edge."""
    mut = master_mutant_words("no_sck_idle_block")
    for P in MASTER_PS:
        assert not master_exact(mut, 1, 0, P, "instant")[0], f"survives mode 2 at P={P}"


# ---------------------------------------------------------------------------
# Slow sweeps (S1-S7): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------

S1_MIN = {0: 16, 1: 16, 2: 17}                    # CPHA 0 minimum CS set-up by MISO set-up; CPHA 1 is 12 for all


@pytest.mark.slow
@pytest.mark.parametrize("s", [0, 1, 2])
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s1_tcss_sweep(c, s):
    """CS set-up 8..24 at 12 idle phases: the smallest S exact at every phase is exactly 16 / 16 / 17 (CPHA 0, s = 0 /
    1 / 2) and 12 (CPHA 1), and every S from there up passes."""
    cp, ch = c
    want = S1_MIN[s] if ch == 0 else 12
    words = target_words()
    rows = {S: tcss_all(words, cp, ch, S, s) for S in range(8, 25)}
    got = min(S for S, ok in rows.items() if ok)
    print(f"S1 mode {cp}{ch} s={s}: minimum S = {got}")
    assert got == want, rows
    assert all(ok == (S >= want) for S, ok in rows.items()), rows


S2_MODES = M4MIX


def s2_g(k, below=False):
    """CS-high time of the S2 grid for a frame with k bits of an unfinished byte: the measured minimum at which the next
    frame is still exact and not late (78 after whole bytes, 146 after a cut byte; the published 100 / 170 add margin),
    or, with `below`, two cycles under it (76 / 144)."""
    return (146 if k else 78) - (2 if below else 0)


def s2_bad(words, cp, ch, ms, k, G):
    """The cases of the S2 grid -- 4 SCK periods x 10 poll-loop phases (cs_hold 0..9) -- that are not clean at CS-high
    time G after a frame with k bits of an unfinished byte (0: whole bytes): any problem in either frame, not exactly
    two tokens, or a late flag on the second.  Frame 0 is checked with settle=0, right when G has elapsed, and its
    token is always out by then (0 token errors on frame 0 over the grid at 78 / 146 and at 76 / 144), so none of its
    problems is excused; what fails below the minimum is the next frame, which is skipped and reported late."""
    bad = []
    for P in (8, 10, 16, 30):
        for hold in range(10):
            n = 3
            ab = None if k == 0 else 8 * (n - 1) + k
            frames = [dict(n=n, abort=ab, cs_setup=24, cs_hold=hold, cs_high=G, settle=0),
                      dict(n=2, cs_setup=20, cs_hold=6, cs_high=300)]
            errs, rig = one_session(words, cp, ch, ms, P, frames, seed=G * 31 + hold + k)
            if errs or len(rig.tokens) != 2 or (rig.tokens[1] >> 22) & 1:
                bad.append((P, hold, errs[:1], [hex(t) for t in rig.tokens]))
    return bad


@pytest.mark.slow
@pytest.mark.parametrize("k", range(8))
@pytest.mark.parametrize("c", S2_MODES, ids=_id)
def test_s2_cs_high_sweep(c, k):
    """CS high after a frame with k bits of an unfinished byte (0: whole bytes), 4 SCK periods x 10 poll-loop
    phases (cs_hold 0..9): the next frame is exact and not late at G = 78 (whole bytes) / 146 (cut byte), both below
    the published 100 / 170."""
    bad = s2_bad(target_words(), *c, k, s2_g(k))
    assert not bad, bad[:3]


@pytest.mark.slow
@pytest.mark.parametrize("k", [0, 1])
@pytest.mark.parametrize("c", S2_MODES, ids=_id)
def test_s2_cs_high_minimum_is_tight(c, k):
    """The other side of the sweep above: two cycles under the measured minimum (G = 76 after whole bytes, 144 after a
    cut byte) the same grid has at least one case where the next frame is not clean (measured: 1 of 40 per mode at
    k = 0, 1-2 of 40 at k = 1, each a frame skipped and reported late).  Only k = 0 and 1: k = 2..7 have lower
    minima (all 40 cases are clean at 144), so no 'a little below' exists for them at this grid."""
    G = s2_g(k, below=True)
    bad = s2_bad(target_words(), *c, k, G)
    print(f"S2 mode {_id(c)} k={k}: {len(bad)} of 40 cases not clean at G={G}")
    assert bad, f"G={G} is clean everywhere: the CS-high minimum moved down"


@pytest.mark.slow
@pytest.mark.parametrize("s", [0, 1, 2, 3])
@pytest.mark.parametrize("P", [4, 6, 8, 10, 12, 14])
def test_s3_ceiling_matrix(P, s):
    """16-byte frames over the 8 mode/order combos: exact (violation free) exactly when P/2 - 3 >= max(s, 1)."""
    words = target_words()
    want = P >= 6 and (P // 2 - 3) >= max(s, 1)
    for cp, ch, ms in M8:
        errs, _ = one_session(words, cp, ch, ms, P, [dict(n=16, cs_setup=60, cs_hold=P, cs_high=400)] * 2,
                              setup=s, seed=P + s)
        assert (not errs) == want, (cp, ch, ms, P, s, _flat(errs)[:2])


S4_CONTRACT_CHUNKS, S4_RELAXED_CHUNKS, S4_WILD_CHUNKS = 10, 6, 3


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(S4_CONTRACT_CHUNKS))
def test_s4_random_contract(chunk):
    """1000 sequences at the published timing (CS high 100 / 170 + 0..3, CS set-up 20..22): every frame exact."""
    words = target_words()
    for sq in range(chunk * 100, chunk * 100 + 100):
        probs, _, _ = random_sequence(words, "contract", sq)
        assert not probs, (sq, probs)


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(S4_RELAXED_CHUNKS))
def test_s4_random_relaxed(chunk):
    """600 sequences with CS high down to 36 cycles: every frame exact or reported late, a late token without data."""
    words = target_words()
    late = frames = 0
    for sq in range(chunk * 100, chunk * 100 + 100):
        probs, n, nl = random_sequence(words, "relaxed", sq)
        frames += n
        late += nl
        assert not probs, (sq, probs)
    print(f"S4 relaxed chunk {chunk}: {frames} frames, {late} reported late")


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(S4_WILD_CHUNKS))
def test_s4_random_wild(chunk):
    """300 sequences with CS high 2..30 cycles: no hang, no contention, sane tokens."""
    words = target_words()
    for sq in range(chunk * 100, chunk * 100 + 100):
        probs, _, _ = random_sequence(words, "wild", sq)
        assert not probs, (sq, probs)


@pytest.mark.slow
@pytest.mark.parametrize("c", M8, ids=_id)
def test_s5_partial_bytes_in_full(c):
    """k = 1..7 bits of the last byte after 0 / 1 / 3 whole bytes: token and next frame exact (P=16)."""
    cp, ch, ms = c
    words = target_words()
    bad = []
    for full in (0, 1, 3):
        for k in range(1, 8):
            frames = [dict(n=full + 1, abort=8 * full + k, cs_setup=30, cs_hold=8, cs_high=300),
                      dict(n=3, cs_setup=30, cs_hold=8, cs_high=300)]
            errs, rig = one_session(words, cp, ch, ms, 16, frames, seed=k + full * 8)
            if errs or rig.bus.contention:
                bad.append((full, k, _flat(errs)[:1]))
    assert not bad, bad


S6_MIN = {0: 28, 1: 46}


@pytest.mark.slow
@pytest.mark.parametrize("s", [1, 2])
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s6_regdev_floor(c, s):
    """CS set-up 20..29 x 2 idle parities: the smallest SCK period exact everywhere is exactly 28 (CPHA 0) / 46
    (CPHA 1) for a master that needs 1 or 2 cycles of MISO set-up."""
    cp, ch = c
    words = regdev_words()
    got = next(P for P in range(20, 80, 2) if regdev_floor_ok(words, cp, ch, P, s=s))
    print(f"S6 mode {cp}{ch} s={s}: P_min = {got}")
    assert got == S6_MIN[ch]


@pytest.mark.slow
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s6_regdev_random(c):
    probs = run_script(regdev_words(), c[0], c[1], True, 64, random_regdev_frames(100 + c[0] * 2 + c[1], 120))
    assert not probs, probs


@pytest.mark.slow
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s6_regdev_release_latency(c):
    """MISO enable 14-15 cycles after CS falls and release within REGDEV_RELEASE[CPHA] cycles after CS rises, over
    frames of 1-3 bytes (command only, with data, cut mid-byte), the published SCK period and three steps above it, CS
    set-up 20..24, 4 idle phases and 7 CS hold times: the worst release is <= 32 in CPHA 0 (31 measured) and <= 48 in
    CPHA 1 (43 measured), and in CPHA 1 it is above 32 -- the reason the two bounds differ.  (Full survey, P from the
    floor to 100, CS set-up 20..25 and 26..43, 12 phases, hold 0..9: CPHA 0 reaches 31 from P = 32 up but 33 at the
    28-cycle floor, outside the published period; CPHA 1 43 everywhere.)"""
    cp, ch = c
    P0 = REGDEV_P[ch]
    worst, where, en_lo, en_hi, probs = regdev_release_sweep(
        regdev_words(), cp, ch, (P0, P0 + 2, P0 + 4, 64), range(20, 25), range(4), (0, 1, 2, 3, 4, 6, 9))
    print(f"S6 release mode {cp}{ch}: enable {en_lo}..{en_hi}, worst release {worst} at {where}")
    assert not probs, probs[:3]
    assert 14 <= en_lo and en_hi <= 15, (en_lo, en_hi)
    assert worst <= REGDEV_RELEASE[ch], (worst, where)
    if ch == 1:
        assert worst > RELEASE, f"CPHA 1 worst release {worst} <= {RELEASE}: the 48 bound is no longer needed"


S7_GRID = list(range(6, 101, 2))


@pytest.mark.slow
@pytest.mark.parametrize("host", ["instant", "slow256"])
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s7_master_sweep(c, host):
    """spi_master.s exact at every even SCK period 6..100, MSB first."""
    words = master_words()
    bad = [P for P in S7_GRID if not master_exact(words, *c, P, host)[0]]
    assert not bad, bad


@pytest.mark.slow
@pytest.mark.parametrize("n", [1, 6, 40])
@pytest.mark.parametrize("c", M4, ids=_id)
def test_s7_master_lsb_first(c, n):
    words = master_words()
    bad = [P for P in S7_GRID if not run_master_fw(words, c[0], c[1], False, P, n=n, seed=P + n)[0]]
    assert not bad, bad


# The firmware spi_master.s replaced (git HEAD~: fw/examples/spi_master.s before the fix), verbatim.  It queued byte
# k+1 only after SIN k returned and pushed inside the clocked loop, so when the holding register was empty at a drive
# event the clock parked while the timeline and the armed receiver kept going, and every later byte shifted, silently.
ORIGINAL_SPI_MASTER = r"""; spi_master.s — SPI master using serializer 0 in master mode.
; Pins (Pmod SPI row): CS = uio[0] (pin 0), MOSI = uio[1] (pin 1), MISO = uio[2] (pin 2),
; SCK = uio[3] (pin 3). Host protocol (H2C): descriptor d: d[7:0] = n bytes,
; d[8] = CPOL, d[9] = CPHA, d[10] = MSB first, d[31:16] = SCK period in cycles
; (integer; 0 -> 50 = 1 MHz). Then n data words. Each received byte is pushed to C2H.
; Descriptor 0xFFFFFFFF -> halt 0.
.include "fw/lib/tempo.inc"
.equ CS_M,   1<<PIN_UIO0
.equ MOSI_M, 1<<PIN_UIO1
.equ SCK_M,  1<<PIN_UIO3
.equ NREM, 0x0FF0

        li      r1, CS_M|MOSI_M|SCK_M  ; DIR: outputs for CS, MOSI, SCK (MISO input)
        pincfg  r1
        setp    CS_M                   ; CS idle high
        clrp    SCK_M|MOSI_M
main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        andi    r2, r1, 0xFF
        sw      r2, [r0 + NREM]
        ; build serializer config
        li      r4, S_TXEN | S_RXEN | S_CLKGEN | (PIN_UIO1 << S_OUTPIN) | (PIN_UIO2 << S_INPIN) | (PIN_UIO3 << S_CLKPIN)
        bbc     r1, 8, no_cpol
        ori     r4, r4, %lo(S_CPOL)
        lui     r5, %hi(S_CPOL)
        or      r4, r4, r5
no_cpol:
        bbc     r1, 9, no_cpha
        lui     r5, %hi(S_CPHA)
        or      r4, r4, r5
no_cpha:
        bbc     r1, 10, no_msb
        lui     r5, %hi(S_MSB)
        or      r4, r4, r5
no_msb: scfg    0, r4
        ; idle clock level on the pin before the serializer takes over
        bbc     r1, 8, clk_idle_low
        setp    SCK_M
        b       clk_set
clk_idle_low:
        clrp    SCK_M
clk_set:
        bfe     r5, r1, 16, 16         ; period (cycles)
        bnz     r5, have_per
        li      r5, 50
have_per:
        slli    r5, r5, 8              ; 24.8 fixed point
        sper    0, r5
        rdtime  r6
        addi    r6, r6, 200
        clrpt   r6, CS_M               ; CS low 100 cycles before the first clock
        addi    r6, r6, 100
        sstart  0, r6
xfer:   lw      r2, [r0 + NREM]
        bz      r2, finish
        dec     r2
        sw      r2, [r0 + NREM]
        pop     r1
        sout    0, r1, 8
        sin     r3, 0, 8               ; full duplex: word received for this byte
        push    r3
        b       xfer
finish: sstat   r1, 0
        bbs     r1, SS_TXBUSY, finish
        bbs     r1, SS_HOLDFULL, finish
        sstop   0
        rdtime  r6
        addi    r6, r6, 100
        setpt   r6, CS_M               ; CS high after the last clock
        waitt   r6, 10
        b       main
done:   halt    0
"""


def original_master_words():
    return _text_words(ORIGINAL_SPI_MASTER)


def original_fails(P, cpha, host):
    """Where the replaced firmware corrupts the transfer, measured on every even P from 6 to 100: CPHA 1 at P <= 44,
    CPHA 0 at P <= 22 behind an instant host and P <= 28 behind a host that supplies a word per 256 cycles (the
    first survey, on a coarser grid, saw 26 and 32 and so recorded "<= 26")."""
    if cpha:
        return P <= 44
    return P <= (22 if host == "instant" else 28)


S7C_PS = [6, 8, 10, 12, 16, 20, 22, 24, 26, 28, 30, 32, 44, 46, 48, 64, 100]
_S7C = []
for _host in ("instant", "slow256"):
    for _cp, _ch in M4:
        for _P in S7C_PS:
            _S7C.append(pytest.param(_cp, _ch, _P, _host, id=f"{_cp}{_ch}-P{_P}-{_host}", marks=(
                [pytest.mark.xfail(strict=True, reason="the replaced firmware corrupts this transfer")]
                if original_fails(_P, _ch, _host) else [])))


@pytest.mark.slow
@pytest.mark.parametrize("cp,ch,P,host", _S7C)
def test_s7_original_master_cliff(cp, ch, P, host):
    """The firmware spi_master.s replaced, on the same transfers: exact above the cliff, silently wrong at and below it
    (xfail-strict rows: a row that starts passing, or a good row that starts failing, fails the run)."""
    ok, d = master_exact(original_master_words(), cp, ch, P, host)
    assert ok, d


@pytest.mark.slow
@pytest.mark.parametrize("P", [6, 22, 100])
@pytest.mark.parametrize("c", M4, ids=_id)
@pytest.mark.xfail(strict=True, reason="the replaced firmware pushes inside the clocked loop: any rate fails when C2H "
                                       "is not drained during a transfer of more than 4 bytes")
def test_s7_original_master_undrained_c2h(c, P):
    ok, d = master_exact(original_master_words(), *c, P, "undrained")
    assert ok, d
