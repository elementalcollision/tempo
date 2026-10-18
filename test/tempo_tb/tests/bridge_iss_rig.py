"""ISS rig for the UART <-> I2C bridge tests (test_bridge_iss.py).  A helper module, not collected (like i2c_iss_rig.py).

The firmware runs on tools.tempo.iss.Machine -- unmodified, through its public surface (load_words, step_cycle, mem, threads,
c2h / h2c, _uio_driving / _pin_drive / _ext_drive), the pattern of i2c_iss_rig.py -- with BOTH protocols on the pads at once:

  BridgeBus   PinBus-shaped adapter over one Machine.  SCL / SDA (uio 2 / 3) are the open-drain wired-AND bus of IssI2cBus (the
              peers are the I2cBus views / I2cSlaveModel / I2cScriptedSlave of tempo_tb.models.i2c); pin 10 (uo_out[2]) is the
              chip's UART TX, whose transitions are logged as (cycle, level); pin 19 (ui_in[3]) is the host's UART TX, driven by
              the stock UartDriver and logged too
  BRig        one Machine running the bridge (thread 0 at word 0, thread 1 at the PC1 default 0x200), the bus, background
              coroutines; `host` sends command bytes (its frame windows are recorded); `tx_frames()` decodes the bridge's UART
              output; memory accessors for the mailbox words
  Session     the usual bench: a register-file I2C target (I2cSlaveModel) and UM10204 monitors that judge each command at its rate

Time is in cycles of the 50 MHz clock.
"""
from __future__ import annotations

import pathlib
import random
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from i2c_iss_rig import (ALL, FM, SCL, SDA, SM, FW_DIR, IssI2cBus, Rig, file_words, text_words)   # noqa: E402
from tools.tempo import iss                                                                      # noqa: E402
from tempo_tb.models.bridge import BAUD, JobTiming, UartDecoder                                  # noqa: E402
from tempo_tb.models.i2c import I2cScriptedSlave, I2cSlaveModel                                  # noqa: E402
from tempo_tb.models.uart import UartDriver                                                      # noqa: E402

BRIDGE_FW = FW_DIR / "uart_i2c_bridge.s"
TXP, RXP = 10, 19                                    # the existing UART pins
A = 0x50
# the mailbox words (byte addresses), the memory map of the firmware header
JOBQ, REPQ = 0xC00, 0xD00
JHEAD, JTAIL, RHEAD, RTAIL = 0xE00, 0xE04, 0xE08, 0xE0C
N_DROP, N_FERR, N_ABRT, N_JOBS = 0xE10, 0xE14, 0xE18, 0xE1C
CODE1 = 0x200                                        # thread 1 start (word address)


def bridge_words():
    return file_words(str(BRIDGE_FW))


def mutant_text(edits, path=BRIDGE_FW):
    """The firmware source with each (find, replace) applied; a find text must occur exactly once."""
    text = pathlib.Path(path).read_text()
    for find, rep in edits:
        assert text.count(find) == 1, f"find text matches {text.count(find)}x: {find!r}"
        text = text.replace(find, rep)
    return text


def mutant_words(edits):
    return text_words(mutant_text(edits))


class BridgeBus(IssI2cBus):
    """IssI2cBus plus the two UART pins.  set_input: SCL / SDA take 0 or None (open drain); any other pin takes 0 / 1 (the host's
    UART TX on pin 19).  resolved(10) is the chip's own output; transitions of pin 10 and pin 19 are logged as (cycle, level)."""

    def __init__(self, m, scl=SCL, sda=SDA):
        super().__init__(m, scl, sda)
        self.tx_events: list[tuple[int, int]] = []       # pin 10 (chip -> host), from the moment the firmware first drives it high
        self.rx_events: list[tuple[int, int]] = []       # pin 19 (host -> chip), as the pad shows it
        self._tx_live = False                            # the line is low from reset until the firmware's first instruction
        self._last10 = 1
        self._last19 = 1

    def set_input(self, pin, value):
        if pin in (self.scl, self.sda):
            super().set_input(pin, value)
        else:
            self._drive[pin] = value

    def resolved(self, pin):
        if 10 <= pin <= 15:
            return self.m._pin_drive(pin)
        return super().resolved(pin)

    def _uart_log(self):
        v10 = self.m._pin_drive(TXP)
        if not self._tx_live:
            self._tx_live = v10 == 1
        elif v10 != self._last10:
            self._last10 = v10
            self.tx_events.append((self.cycle, v10))
        v19 = self._lvl(self._applied.get(RXP))
        if v19 != self._last19:
            self._last19 = v19
            self.rx_events.append((self.cycle, v19))

    def tick(self):
        self._uart_log()
        super().tick()


class C2CBus(BridgeBus):
    """Chip to chip: the bridge (machine m: UART on pins 10 / 19, I2C controller) and a second chip (machine mb, the EEPROM target
    firmware i2c_target.s) share SCL and SDA as an open-drain wired-AND with a pull-up (the Bus2 of i2c_iss_rig).  There are no
    other I2C peers; I2cBus views on this bus are passive monitors."""

    def __init__(self, ma, mb, scl=SCL, sda=SDA):
        super().__init__(ma, scl, sda)
        self.mb = mb

    @staticmethod
    def _level(m, pin):
        return m._pin_drive(pin) if m._uio_driving(pin) else 1

    def resolved(self, pin):
        if pin in (self.scl, self.sda):
            return self._level(self.m, pin) & self._level(self.mb, pin)
        return super().resolved(pin)

    def get_output(self, pin):
        return (0, 1) if (self._level(self.m, pin) & self._level(self.mb, pin)) == 0 else (0, 0)

    def tick(self):
        self._uart_log()
        ma, mb = self.m, self.mb
        for pin, v in self._applied.items():
            ma._ext_drive[pin] = self._lvl(v)
        for pin, name in ((self.scl, "SCL"), (self.sda, "SDA")):
            la, lb = self._level(ma, pin), self._level(mb, pin)
            if (la & lb) != self._last[pin]:
                self._last[pin] = la & lb
                self.trace.append((self.cycle, name, la & lb))
            ma._ext_drive[pin] = lb
            mb._ext_drive[pin] = la
        ma.step_cycle()
        mb.step_cycle()
        self._applied = dict(self._drive)
        self.cycle += 1


class Host:
    """The UART host: command bytes on pin 19 (stock UartDriver), the frame windows kept for the overlap analysis."""

    def __init__(self, bus, baud=BAUD):
        self.bus = bus
        self.drv = UartDriver(bus, RXP, baud)
        self.windows: list[tuple[int, int]] = []
        self.sent = bytearray()

    async def send(self, data, gap=0, jitter=0):
        for b in data:
            s = self.bus.cycle
            await self.drv.send_byte(b, jitter_cycles=jitter)
            self.windows.append((s, self.bus.cycle))
            self.sent.append(b)
            if gap:
                await idle(self.bus, gap)


    async def send_levels(self, levels, bit=None):
        """Raw line levels, one per bit time (a frame with a bad stop bit, a break ...); the line returns to idle (1) after."""
        bit = self.drv.baud_cycles if bit is None else bit
        for lv in levels:
            self.bus.set_input(RXP, lv)
            await idle(self.bus, round(bit))
        self.bus.set_input(RXP, 1)


async def idle(bus, n):
    for _ in range(int(n)):
        await bus.wait_cycle()


class BRig(Rig):
    """The bridge firmware on a fresh machine with a BridgeBus; thread 1 is started at the PC1 default.  `boot` clocks are run
    first (thread 0 initialises the mailboxes and releases thread 1).  Host FIFOs are not drained: the bridge must not use them
    (`fifos_untouched()`)."""

    def __init__(self, words=None, boot=600, time0=0, baud=BAUD, dirty=False, t0_delay=0, target=None, twr=0):
        w = words if words is not None else bridge_words()
        super().__init__(w, thread1=CODE1, boot=0, drain=False, time0=time0)
        self.mb = None
        self.b_tokens: list[int] = []                    # the target chip's C2H tokens (one per STOP addressed to it)
        self._t0_at = t0_delay or None                  # thread 1 may start before thread 0: the host writes the run bits one by one
        if self._t0_at:
            self.m.threads[0].run = False
        if dirty:                                        # SRAM that powers up full of garbage, outside the code
            rnd = random.Random(0xD1127)
            for a in range(len(w) * 4, len(self.m.mem)):
                self.m.mem[a] = rnd.randrange(1, 256)
        if target is not None:
            self.mb = iss.Machine()
            self.mb.load_words(list(target))
            self.mb.align_start(time0)
            self.mb.push(A | (twr << 8))
            self.mb.threads[0].run = True
            self.bus = C2CBus(self.m, self.mb)
        else:
            self.bus = BridgeBus(self.m)
        self.host = Host(self.bus, baud)
        self._dec = UartDecoder()
        self.tick(boot)

    def tick(self, n=1):
        for _ in range(n):
            if self._t0_at is not None and self.bus.cycle >= self._t0_at:
                self.m.threads[0].run = True
                self._t0_at = None
            super().tick(1)
            if self.mb is not None:
                while (t := self.mb.pop()) is not None:
                    self.b_tokens.append(t)

    # -- memory ------------------------------------------------------------------------------------------------------------
    def word(self, addr):
        return self.m.read_word(addr)

    def counters(self):
        return {"drop": self.word(N_DROP), "ferr": self.word(N_FERR), "abrt": self.word(N_ABRT), "jobs": self.word(N_JOBS)}

    def fifos_untouched(self):
        return not self.m.c2h and not self.m.h2c

    def late(self):
        return (self.m.threads[0].late, self.m.threads[1].late)

    # -- the UART output -----------------------------------------------------------------------------------------------------
    def tx_frames(self):
        """The well-formed or malformed frames the bridge has sent so far (the TX pad's transition list, decoded)."""
        return self._dec.update(self.bus.tx_events, self.bus.cycle)

    def tx_bytes(self):
        return bytes(f.value for f in self.tx_frames() if f.ok)

    async def wait_reply_bytes(self, n, limit=3_000_000):
        """Wait until the bridge has sent n well-formed bytes (checked every 300 clocks)."""
        c = 0
        while len(self.tx_bytes()) < n:
            await idle(self.bus, 300)
            c += 300
            if c > limit:
                raise TimeoutError(f"only {len(self.tx_bytes())} of {n} reply bytes: {self.tx_bytes().hex()}")
        return self.tx_bytes()


class Session:
    """The standard bench: a register-file I2C target at `A` (I2cSlaveModel, registers 0..255 = their own index unless given) and
    JobTiming monitors for Sm (100 kHz) and Fm (400 kHz) on the same bus; `rates` lists the rate of every START in order.
    `kind` "script": an I2cScriptedSlave (acks / read_data / stretch) instead."""

    def __init__(self, words=None, regs=None, kind="regs", slave_kw=None, boot=600, check=ALL, time0=0, others=(), dirty=False,
                 t0_delay=0, target=None, twr=0):
        self.rig = BRig(words, boot=0, time0=time0, dirty=dirty, t0_delay=t0_delay, target=target, twr=twr)
        jb = self.rig.jbus()
        self.jb = jb
        self.timing = JobTiming(jb, {"sm": SM, "fm": FM}, check)
        if kind == "eeprom":                              # the target is the second chip (BRig target=)
            self.slave = None
        elif kind == "regs":
            self.slave = I2cSlaveModel(jb.view("target"), SCL, SDA, A, registers=bytearray(regs if regs is not None else range(256)),
                                       **(slave_kw or {}))
        else:
            self.slave = I2cScriptedSlave(jb.view("target"), SCL, SDA, A, **(slave_kw or {}))
        if self.slave is not None:
            self.rig.add(self.slave.run())
        self.others = []
        for addr, rg in others:
            o = I2cSlaveModel(jb.view(f"other{addr:02x}"), SCL, SDA, addr, registers=bytearray(rg))
            self.others.append(o)
            self.rig.add(o.run())
        self.rig.tick(boot + t0_delay)

    @property
    def host(self):
        return self.rig.host

    def violations(self, rates):
        return self.timing.violations(rates)

    def run(self, coro, maxc=4_000_000):
        return self.rig.run(coro, maxc=maxc)
