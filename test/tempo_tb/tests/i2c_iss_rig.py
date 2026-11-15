"""ISS rig shared by the I2C firmware tests (test_i2c_target_iss.py, test_i2c_master_iss.py, test_i2c_model.py).  A helper
module, not collected (like fake_pins.py).

The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its public surface (load_words, push, pop,
step_cycle, mem, threads, halted/haltcode, _uio_driving/_pin_drive/_ext_drive), the pattern of test_spi_target_iss.py --
on an open-drain wired-AND bus: a pad is 0 when the chip drives it low (open drain) OR an external peer pulls it low, 1
otherwise (pull-up).  The peers are the independent models of tempo_tb.models.i2c; every peer on the bus holds a view of
ONE I2cBus (wired-AND + journal, peers see the pad one cycle late), whose `run()` task the rig drives.

  IssI2cBus   PinBus-shaped adapter over one Machine, plus the pad trace (cycle, "SCL"|"SDA", level) and the chip's own
              pull-low transitions
  Rig         one Machine (thread 0 runs `words`, optional thread 1 at `thread1`), its bus, background coroutines and a
              C2H drain; `time0` = TIME of the first issue slot (the TIME-wrap tests start just below 2^31 / 2^32)
  Bus2        chip to chip: machines A and B share SCL and SDA (wired-AND, pull-up); c2c_run() drives two firmwares on it
  custom / run_target / mbench   a target-firmware rig with a controller model / a controller-firmware rig with a slave

Time is in cycles of the 50 MHz clock.
"""
from __future__ import annotations

import bisect
import pathlib
import sys
from functools import lru_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models.i2c import I2cBus, I2cMasterModel, I2cScriptedSlave, I2cSlaveModel, I2cTiming, I2cTimingMonitor

FW_DIR = REPO_ROOT / "fw" / "examples"
MASTER_FW = FW_DIR / "i2c_master.s"
TARGET_FW = FW_DIR / "i2c_target.s"
V1_FW = pathlib.Path(__file__).resolve().parent / "data" / "i2c_master_v1.s"      # the replaced 100 kHz-only controller

A = 0x50
SCL, SDA = 2, 3
FM, SM, FMP = I2cTiming.fm(), I2cTiming.sm(), I2cTiming.fmplus()
ALL = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "period", "glitch")
NOPER = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "glitch")
HANG = (TimeoutError,)     # the rig's own timeout only: a crash (IndexError, KeyError, ...) must fail the test, not count as a hang (R-27, 2026-11-15)


@lru_cache(maxsize=None)
def file_words(path: str) -> tuple[int, ...]:
    return tuple(tasm.assemble_file(str(path)))


@lru_cache(maxsize=None)
def text_words(text: str) -> tuple[int, ...]:
    return tuple(tasm.assemble(text, include_base=REPO_ROOT, source_name="<mutant>"))


# ---------------------------------------------------------------------------------------------------------------------
# The bus and the rig
# ---------------------------------------------------------------------------------------------------------------------

class _Tick:
    def __await__(self):
        yield "tick"


class IssI2cBus:
    """PinBus-shaped (`resolved/set_input/get_output/watch/.cycle/async wait_cycle()`) over one iss.Machine, plus a pad trace.

    set_input(pin, value) with value 0 / None only (open drain).  Like tempo_tb.pins.PinBus: resolved() is the python-side
    state (chip drive AND the latest peer drive), available at once, while the pad itself sees a peer's drive ONE TICK
    after set_input (the RTL bench needs one to two).  The pad trace is (cycle, "SCL"|"SDA", level)."""

    def __init__(self, m, scl=SCL, sda=SDA):
        self.m, self.scl, self.sda = m, scl, sda
        self.cycle = 0
        self._drive: dict[int, int | None] = {}
        self._applied: dict[int, int | None] = {}
        self.trace: list[tuple[int, str, int]] = []
        self._last = {scl: None, sda: None}
        self.drv: list[tuple[int, str, int]] = []            # (cycle, "SCL"|"SDA", chip pulls the pad low?) transitions
        self._lastdrv = {scl: None, sda: None}

    def set_input(self, pin, value):
        if value not in (0, None):
            raise ValueError("open drain: a peer drives 0 or releases")
        self._drive[pin] = value

    def watch(self, *pins):
        pass

    @staticmethod
    def _lvl(v):
        return 0 if v == 0 else 1

    def resolved(self, pin):
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._lvl(self._drive.get(pin))

    def get_output(self, pin):
        """(uio_out, uio_oe) as the chip drives them: open drain, so out = 0 and oe = 1 exactly while it pulls low."""
        return (0, 1) if self.m._uio_driving(pin) else (0, 0)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self):
        m = self.m
        for pin, v in self._applied.items():
            m._ext_drive[pin] = self._lvl(v)
        for pin, name in ((self.scl, "SCL"), (self.sda, "SDA")):
            drv = m._uio_driving(pin)
            v = 0 if drv else self._lvl(self._applied.get(pin))
            if v != self._last[pin]:
                self._last[pin] = v
                self.trace.append((self.cycle, name, v))
            cd = 1 if drv else 0
            if cd != self._lastdrv[pin]:
                self._lastdrv[pin] = cd
                self.drv.append((self.cycle, name, cd))
        m.step_cycle()
        self._applied = dict(self._drive)
        self.cycle += 1


class Rig:
    """One machine (thread 0 runs `words`; optional thread 1 pc), the bus, background coroutines and a C2H drain.
    `cfg` words are pushed to H2C before thread 0 starts; `time0` is the TIME of its first issue slot (even, so the
    thread-slot parity is the one of the RTL); `boot` clocks are run before the peers are built.  A rig runs ONE main
    coroutine (`run`); build every peer and `add` its task before that."""

    def __init__(self, words, cfg=(), thread1=None, boot=300, scl=SCL, sda=SDA, drain=True, time0=0):
        self.m = iss.Machine()
        self.m.load_words(list(words))
        self.bus = IssI2cBus(self.m, scl, sda)
        self.m.align_start(time0)
        for w in cfg:
            self.m.push(w)
        self.m.threads[0].run = True
        if thread1 is not None:
            self.m.threads[1].pc = thread1
            self.m.threads[1].run = True
        self.drain = drain
        self.bg = []
        self.tokens: list[int] = []
        self._jb = None
        self.tick(boot)

    def jbus(self) -> I2cBus:
        """The I2cBus of this rig's pins (created on first use; its run() task is added to the background tasks)."""
        if self._jb is None:
            self._jb = I2cBus(self.bus, self.bus.scl, self.bus.sda)
            self.add(self._jb.run())
        return self._jb

    def add(self, *coros):
        self.bg.extend(coros)

    def tick(self, n=1):
        for _ in range(n):
            self.bus.tick()
            if self.drain:
                while (w := self.m.pop()) is not None:
                    self.tokens.append(w)

    def run(self, main, maxc=3_000_000):
        tasks = [main] + self.bg
        self.bg = []
        n = 0
        res = None
        done_main = False
        live = list(tasks)
        while True:
            nxt = []
            for t in live:
                try:
                    t.send(None)
                    nxt.append(t)
                except StopIteration as e:
                    if t is main:
                        res = e.value
                        done_main = True
            if done_main:
                return res
            live = nxt
            self.tick()
            n += 1
            if n > maxc:
                raise TimeoutError(f"no completion in {maxc} cycles (cycle {self.bus.cycle})")


class Bus2:
    """Chip-to-chip: machines A and B share SCL and SDA (wired-AND, pull-up)."""

    def __init__(self, ma, mb, scl=SCL, sda=SDA, scl_b=None, sda_b=None):
        self.ma, self.mb = ma, mb
        self.pa = (scl, sda)
        self.pb = (scl_b if scl_b is not None else scl, sda_b if sda_b is not None else sda)
        self.cycle = 0
        self.trace: list[tuple[int, str, int]] = []
        self._last = [None, None]

    def _level(self, m, pin):
        return m._pin_drive(pin) if m._uio_driving(pin) else 1

    def pad(self, k):
        return self._level(self.ma, self.pa[k]) & self._level(self.mb, self.pb[k])

    def tick(self):
        for k in (0, 1):
            v = self.pad(k)
            if v != self._last[k]:
                self._last[k] = v
                self.trace.append((self.cycle, "SCL" if k == 0 else "SDA", v))
            # each chip sees the AND of the other chip and the pull-up (its own drive is applied by the ISS itself)
            self.ma._ext_drive[self.pa[k]] = self._level(self.mb, self.pb[k])
            self.mb._ext_drive[self.pb[k]] = self._level(self.ma, self.pa[k])
        self.ma.step_cycle()
        self.mb.step_cycle()
        self.cycle += 1


def c2c_run(master_words, target_words, descs, n_a, *, b_delay=0, cfg=A, maxc=600_000, tail=600, time0=0):
    """Chip to chip: the controller firmware on machine A (H2C fed with `descs`), the target firmware on machine B (config
    word `cfg`, thread 0 started `b_delay` cycles after A's).  Runs until A has pushed `n_a` C2H words, then `tail` more
    cycles.  Returns (ma, mb, bus, a_out, b_out); raises TimeoutError (with A's words) after `maxc` cycles."""
    ma, mb = iss.Machine(), iss.Machine()
    ma.load_words(list(master_words))
    mb.load_words(list(target_words))
    ma.align_start(time0)
    mb.align_start(time0)
    mb.push(cfg)
    ma.threads[0].run = True
    bus = Bus2(ma, mb)
    q = list(descs)
    a_out, b_out = [], []
    c = 0
    while True:
        if c == b_delay:
            mb.threads[0].run = True
        if q and len(ma.h2c) < iss.HOST_FIFO_DEPTH:
            ma.push(q.pop(0))
        for m_, o in ((ma, a_out), (mb, b_out)):
            w = m_.pop()
            while w is not None:
                o.append(w)
                w = m_.pop()
        if len(a_out) >= n_a:
            tail -= 1
            if tail <= 0:
                break
        bus.tick()
        c += 1
        if c > maxc:
            raise TimeoutError(f"A words {[hex(x) for x in a_out]}")
    return ma, mb, bus, a_out, b_out


# ---------------------------------------------------------------------------------------------------------------------
# Target-firmware rigs: the controller model drives the bus
# ---------------------------------------------------------------------------------------------------------------------

def run_target(words, ops, *, khz=100, cfg=(A,), idle=50, tail=600, mm_kw=None, mem=None, maxc=3_000_000, pre=None,
               others=(), **kw):
    """One transfer list against the target firmware.  `others` = [(address, registers)] foreign I2cSlaveModel slaves on
    the same bus; `mem` = {byte address: value} preset in the machine; `kw` goes to Rig (time0, boot, thread1, ...).
    Returns (rig, master, result)."""
    rig = Rig(words, cfg=cfg, **kw)
    if mem:
        for a, v in mem.items():
            rig.m.mem[a] = v
    jb = rig.jbus()
    mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=khz, **(mm_kw or {}))
    for addr, regs in others:
        sl = I2cSlaveModel(jb.view("other"), SCL, SDA, addr, registers=regs)
        rig.add(sl.run())

    async def main():
        await mm.idle(idle)
        if pre:
            await pre(mm)
        return await mm.transfer(ops)

    res = rig.run(main(), maxc=maxc)
    rig.tick(tail)
    return rig, mm, res


def custom(words, body, khz=400, twr=0, mm_kw=None, boot=300, idle=50, tail=400, others=(), maxc=900_000, time0=0):
    """A target-firmware rig whose test body is `await body(mm, rig)` (the controller model and the rig).  A firmware that
    hangs or crashes gives result None.  Returns (rig, master, result)."""
    rig = Rig(words, cfg=(A | (twr << 8),), boot=boot, time0=time0)
    jb = rig.jbus()
    mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=khz, **(mm_kw or {}))
    for addr, regs in others:
        sl = I2cSlaveModel(jb.view("other"), SCL, SDA, addr, registers=regs)
        rig.add(sl.run())

    async def main():
        await mm.idle(idle)
        return await body(mm, rig)
    try:
        res = rig.run(main(), maxc=maxc)
    except HANG:
        res = None
    rig.tick(tail)
    return rig, mm, res


def target_sda_stats(bus):
    """For every chip SDA drive transition: (cycles after the preceding pad SCL fall, cycles before the next pad SCL rise).
    Transitions that happen while SCL is high (never legal outside START/STOP) are returned separately."""
    falls = [c for c, n, v in bus.trace if n == "SCL" and v == 0]
    rises = [c for c, n, v in bus.trace if n == "SCL" and v == 1]
    after_fall, before_rise, bad = [], [], []
    for c, n, d in bus.drv:
        if n != "SDA" or c < 5:
            continue
        scl_lvl = None
        for cc, nn, vv in reversed(bus.trace):
            if nn == "SCL" and cc <= c:
                scl_lvl = vv
                break
        if scl_lvl == 1:
            bad.append((c, d))
            continue
        i = bisect.bisect_right(falls, c) - 1
        j = bisect.bisect_right(rises, c)
        if i >= 0:
            after_fall.append(c - falls[i])
        if j < len(rises):
            before_rise.append(rises[j] - c)
    return after_fall, before_rise, bad


def summarize(xs):
    return (min(xs), max(xs), len(xs)) if xs else None


def merge_thread1(words, thread1_text, org=0x200):
    """Thread 0's image plus a thread-1 program assembled from `thread1_text` (it starts with `.org <org>`, a word address)."""
    t1 = text_words(thread1_text)
    image = list(words) + [0] * max(0, len(t1) - len(words))
    for i in range(org, len(t1)):
        image[i] = t1[i]
    return image


# ---------------------------------------------------------------------------------------------------------------------
# Controller-firmware rigs: the firmware is the controller, a slave model is on the bus
# ---------------------------------------------------------------------------------------------------------------------

def mbench(words, spec, kind="model", slave_kw=None, boot=100, check=ALL, time0=0):
    """The controller firmware with a slave on the bus.  kind "model": I2cSlaveModel (registers 0..255) whose
    timing monitor checks `spec` with the rules `check`; kind "script": an I2cScriptedSlave (slave_kw: acks, read_data,
    stretch) plus a separate I2cTimingMonitor.  Returns (rig, slave, monitor, errors)."""
    rig = Rig(words, boot=boot, time0=time0)
    errs = []
    if kind == "model":
        sl = I2cSlaveModel(rig.jbus().view("slave"), SCL, SDA, A, registers=bytearray(range(256)), timing=spec,
                           timing_check=check, **(slave_kw or {}))
        rig.add(sl.run())
        mon, errs = sl.monitor, sl.errors
    else:
        sl = I2cScriptedSlave(rig.jbus().view("slave"), SCL, SDA, A, **(slave_kw or {}))
        mon = I2cTimingMonitor(rig.jbus(), spec, errs, check)
        rig.add(sl.run())
    return rig, sl, mon, errs


def go(rig, body, maxc=3_000_000):
    """Run `body()` on the rig; False if the firmware hangs or crashes."""
    try:
        rig.run(body(), maxc=maxc)
        return True
    except HANG:
        return False


async def feed(rig, words, gap=0):
    """Push words into H2C as the host would (waits while the 4-entry FIFO is full); `gap` clocks between words."""
    for w in words:
        while len(rig.m.h2c) >= iss.HOST_FIFO_DEPTH:
            await rig.bus.wait_cycle()
        rig.m.push(w)
        for _ in range(gap):
            await rig.bus.wait_cycle()


async def idle_cycles(rig, n):
    for _ in range(n):
        await rig.bus.wait_cycle()


async def wait_tokens(rig, n, limit=2_000_000):
    c = 0
    while len(rig.tokens) < n:
        await rig.bus.wait_cycle()
        c += 1
        if c > limit:
            raise TimeoutError(f"only {len(rig.tokens)} of {n} C2H words")
    return list(rig.tokens)


def desc(addr, n=0, read=False, nostop=False, rate=0):
    """i2c_master.s descriptor: [7:0] address byte, [15:8] n, [16] read, [17] NOSTOP, [19:18] rate (3 = custom word follows)."""
    return ((addr << 1 | (1 if read else 0)) | (n << 8) | ((1 if read else 0) << 16) | ((1 if nostop else 0) << 17)
            | (rate << 18))
