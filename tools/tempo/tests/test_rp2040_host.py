"""Unit tests for tools/tempo/rp2040_host.py, the MicroPython demo-board driver.

Pure Python: a fake `machine` and `time` are injected through sys.modules
before the driver is imported, so the REAL driver code runs against

  * HostPort, a model of tempo_host.v's SPI slave (HOST.md commands: ID,
    WRITE_MEM/READ_MEM, WRITE_CSR/READ_CSR, PUSH/POP, STATUS). It moves MISO
    right after every rising SCK edge (miso_delay_ns=0, the RTL's worst case
    for a slow bit-banged master, which moves it ~3 core clocks later), holds
    it until the next rising edge, and records every timing rule a master
    must meet: MISO read while SCK is high, SCK/CS_n/MOSI guard times.
  * FakeTT, a stand-in for the TT SDK object (DemoBoard.get()) that records
    every call: shuttle enable, clock_project_PWM, reset_project, pin modes.
    Pin direction, output latch and DIP-switch level belong to the GPIO, not
    to the pin object, as on the board. enable() follows one of the SDK's two
    paths (tt-micropython-firmware d485c7a):
      A (no config.ini section: FakeDesign): stop the clock, pulse reset WITH
        THE CLOCK STOPPED, leave the pins alone (demoboard.py:531-541);
      B (the documented section, FakeDesignSection): re-initialise the pins,
        which makes NEW pin objects, assert reset, write the ui_in byte, start
        the clock while reset is held (demoboard.py:546-607, pins.py:200-211).

The RTL itself is exercised by test/system/test_rp2040_host_rtl.py.

TEMPO_RP2040_HOST=<path> runs the same tests against another copy of the
driver (the old one, to show which tests it fails).
"""
import ast
import importlib.util
import os
import sys
import time as real_time
import types
from pathlib import Path

import pytest

DRIVER = Path(os.environ.get("TEMPO_RP2040_HOST") or
              Path(__file__).resolve().parents[1] / "rp2040_host.py")

IN, OUT = 0, 1
GUARD_NS = 60             # 3 core clocks at 50 MHz = half an SCK period at clk/6
CLK_NS = 20
STATUS_HALT = (1, 2)


class VClock:
    now_ns = 0


# ---------------------------------------------------------------------------
# Model of the TEMPO host port (HOST.md) at the pins
# ---------------------------------------------------------------------------
class HostPort:
    def __init__(self, clock, log, miso_delay_ns=0, ident=b"TEMP", alive=True, halt_after=2):
        self.clock, self.log = clock, log
        self.miso_delay_ns = miso_delay_ns
        self.ident = ident
        self.alive = alive
        self.halt_after = halt_after
        self.sck, self.cs, self.mosi, self.irq = 0, 1, 0, 0
        self.t_rise = self.t_fall = self.t_mosi = None
        self.t_cs_fall = self.t_cs_rise = None
        self.miso_cur, self.miso_pend = 0, None
        self.mem = [0] * 1024
        self.mem_write_xor = 0          # corrupt every written word (readback test)
        self.h2c, self.c2h = [], []
        self.transactions = []          # rx bytes of each completed transaction
        self.ctrl_writes = []
        self.csr_writes = []
        self.violations = []
        self.reset_state()
        self.rxbuf, self.bit_cnt, self.rx = [], 0, 0
        self.tx = 0

    def reset_state(self):
        self.scratch = self.pc0 = self.pc1 = 0
        self.run = [0, 0]
        self.halted = [0, 0]
        self.haltcode = [0, 0]
        self.polls = [0, 0]
        self.entry = [0, 0]

    def now(self):
        return self.clock.now_ns

    def violate(self, what):
        self.violations.append((self.now(), what))

    # ---- pins ------------------------------------------------------------
    def read(self, name):
        if name == "miso":
            if self.miso_pend is not None and self.now() >= self.miso_pend[0]:
                self.miso_cur, self.miso_pend = self.miso_pend[1], None
            if self.cs == 0 and self.sck == 1:
                self.violate("MISO read while SCK high (must be at or before the rising edge)")
            return self.miso_cur
        if name == "irq":
            return self.irq
        return {"sck": self.sck, "cs": self.cs, "mosi": self.mosi}[name]

    def write(self, name, v):
        v = 1 if v else 0
        if name == "mosi":
            if self.cs == 0 and self.t_rise is not None and self.now() - self.t_rise < GUARD_NS:
                self.violate("MOSI changed less than 3 clocks after SCK rose")
            self.mosi, self.t_mosi = v, self.now()
        elif name == "sck":
            if v and not self.sck:
                self._rise()
            elif not v and self.sck:
                self._fall()
        elif name == "cs":
            if not v and self.cs:
                self._cs_fall()
            elif v and not self.cs:
                self._cs_rise()

    def _set_miso(self, v):
        if self.miso_delay_ns == 0:
            self.miso_cur, self.miso_pend = v, None
        else:
            self.miso_pend = (self.now() + self.miso_delay_ns, v)

    def _cs_fall(self):
        if self.t_cs_rise is not None and self.now() - self.t_cs_rise < GUARD_NS:
            self.violate("CS_n high for less than 3 clocks between transactions")
        self.cs, self.t_cs_fall = 0, self.now()
        self.rxbuf, self.bit_cnt, self.rx, self.tx = [], 0, 0, 0
        self._set_miso(0)
        self.log.append((self.now(), "cs_fall"))

    def _cs_rise(self):
        if self.t_rise is not None and self.t_cs_fall is not None and self.t_rise > self.t_cs_fall \
                and self.now() - self.t_rise < GUARD_NS:
            self.violate("CS_n rose less than 3 clocks after the last SCK rise")
        self.cs, self.t_cs_rise = 1, self.now()
        self.transactions.append(bytes(self.rxbuf))
        self.miso_cur, self.miso_pend = 0, None      # "while CS_n is high MISO drives 0"
        self.log.append((self.now(), "cs_rise"))

    def _fall(self):
        if self.cs == 0 and self.now() - self.t_rise < GUARD_NS:
            self.violate("SCK high for less than 3 clocks")
        self.sck, self.t_fall = 0, self.now()

    def _rise(self):
        if self.cs == 0:
            if self.t_fall is not None and self.t_fall > self.t_cs_fall and self.now() - self.t_fall < GUARD_NS:
                self.violate("SCK low for less than 3 clocks")
            if self.now() - self.t_cs_fall < GUARD_NS:
                self.violate("SCK rose less than 3 clocks after CS_n fell")
            if self.t_mosi is None or self.now() - self.t_mosi < GUARD_NS:
                self.violate("MOSI set less than 3 clocks before SCK rose")
            self.rx = ((self.rx << 1) | self.mosi) & 0xFF
            self.bit_cnt += 1
            if self.bit_cnt == 8:                      # byte done: next byte's MSB now
                self.rxbuf.append(self.rx)
                self.bit_cnt = 0
                self.tx = self._on_byte(self.rxbuf)
                self._set_miso((self.tx >> 7) & 1)
            else:                                      # next bit of the same byte
                self._set_miso((self.tx >> (7 - self.bit_cnt)) & 1)
        self.sck, self.t_rise = 1, self.now()

    # ---- byte level (HOST.md section 1) --------------------------------------
    def _status(self):
        s = 0
        for t in (0, 1):
            if self.run[t]:
                self.polls[t] += 1
                if self.polls[t] >= self.halt_after and not self.halted[t]:
                    self.halted[t] = 1
                    self.haltcode[t] = self.mem[self.entry[t]] & 0xFF
            s |= (self.halted[t] << t) | (self.run[t] << (2 + t))
        return s | (len(self.h2c) << 4) | (len(self.c2h) << 8)

    def _csr_read(self, idx):
        if idx == 0x00:
            return 0x504D4554
        if idx == 0x01:
            return 0x00000001
        if idx == 0x02:
            return self.run[0] | (self.run[1] << 1)
        if idx == 0x03:
            return self._status()
        if idx == 0x04:
            return self.pc0
        if idx == 0x05:
            return self.pc1
        if idx == 0x06:
            return self.haltcode[0] | (self.haltcode[1] << 8)
        if idx == 0x0E:
            return self.scratch
        return 0

    def _csr_write(self, idx, v):
        self.csr_writes.append((idx, v))
        if idx == 0x0E:
            self.scratch = v
        elif idx == 0x04:
            self.pc0 = v & 0x3FF
        elif idx == 0x05:
            self.pc1 = v & 0x3FF
        elif idx == 0x02:
            self.ctrl_writes.append(v)
            for t in (0, 1):
                if v & (0x100 << t):                   # thread reset pulse
                    self.run[t] = self.halted[t] = self.polls[t] = 0
                    self.entry[t] = self.pc1 if t else 0
            for t in (0, 1):
                new = (v >> t) & 1
                if new and not (v & (0x100 << t)):
                    self.halted[t] = self.polls[t] = 0  # writing run=1 pulses resume
                self.run[t] = new if not (v & (0x100 << t)) else 0

    def _on_byte(self, rb):
        """Commit what the byte just received completes; return the next byte to shift out."""
        n, cmd = len(rb), rb[0]
        if not self.alive:
            return 0
        if cmd == 0x01 and n >= 7 and (n - 3) % 4 == 0:                  # WRITE_MEM word done
            addr = (rb[1] | (rb[2] << 8)) >> 2
            j = (n - 3) // 4 - 1
            w = int.from_bytes(bytes(rb[n - 4:n]), "little") ^ self.mem_write_xor
            self.mem[(addr + j) % 1024] = w
        if cmd == 0x03 and n == 6:
            self._csr_write(rb[1], int.from_bytes(bytes(rb[2:6]), "little"))
        if cmd == 0x05 and n >= 5 and (n - 1) % 4 == 0:
            self.h2c.append(int.from_bytes(bytes(rb[n - 4:n]), "little"))
        if cmd == 0x08:
            return self.ident[n - 1] if 1 <= n <= 4 else 0
        if cmd == 0x07:
            if n == 1:
                self._snap = self._status()
            return (self._snap >> (8 * (n - 1))) & 0xFF if 1 <= n <= 4 else 0
        if cmd == 0x04:
            if n == 3:
                self._snap = self._csr_read(rb[1])
            return (self._snap >> (8 * (n - 3))) & 0xFF if 3 <= n <= 6 else 0
        if cmd == 0x02:
            if n >= 4:
                addr = (rb[1] | (rb[2] << 8)) >> 2
                k = n - 4
                return (self.mem[(addr + k // 4) % 1024] >> (8 * (k % 4))) & 0xFF
            return 0
        if cmd == 0x06:
            if n == 2:
                self._pop_words = self.c2h[:4]
                return len(self._pop_words)
            if n >= 3:
                if (n - 3) % 4 == 0 and (n - 3) // 4 >= 1 and (n - 3) // 4 <= len(self._pop_words):
                    self.c2h.pop(0)                                      # popped after its 4th byte
                k = n - 3
                if k // 4 < len(self._pop_words):
                    return (self._pop_words[k // 4] >> (8 * (k % 4))) & 0xFF
            return 0
        return 0


# ---------------------------------------------------------------------------
# Fakes for machine / time / the TT SDK
# ---------------------------------------------------------------------------
class Rig:
    def __init__(self, miso_delay_ns=0, **model_kw):
        self.clock = VClock()
        self.clock.now_ns = 0
        self.log = []
        self.model = HostPort(self.clock, self.log, miso_delay_ns=miso_delay_ns, **model_kw)
        self.gpio_map = {}              # gpio number -> model signal name
        self.pins = {}                  # gpio number -> FakeMachinePin
        self.gpios = {}                 # SDK pin name -> Gpio (the pad behind it)

    def gpio(self, name, sig=None):
        if name not in self.gpios:
            self.gpios[name] = Gpio(name, sig)
        return self.gpios[name]

    def make_time(self):
        t = types.ModuleType("time")
        t.__dict__.update(real_time.__dict__)
        clock, log = self.clock, self.log

        def sleep_us(n):
            clock.now_ns += int(n * 1000)

        def sleep_ms(n):
            log.append((clock.now_ns, "sleep_ms", n))
            clock.now_ns += int(n * 1000000)

        t.sleep_us, t.sleep_ms = sleep_us, sleep_ms
        t.ticks_ms = lambda: clock.now_ns // 1000000
        t.ticks_add = lambda a, b: a + b
        t.ticks_diff = lambda a, b: a - b
        return t

    def make_machine(self):
        rig = self

        class Pin:
            IN, OUT, PULL_UP, PULL_DOWN = IN, OUT, 2, 3

            def __init__(self, gpio, mode=-1, pull=-1, value=None):
                self.gpio, self.mode = gpio, mode
                rig.pins[gpio] = self
                rig.log.append((rig.clock.now_ns, "Pin", gpio, mode, value))
                if value is not None:
                    self.value(value)

            def value(self, v=None):
                sig = rig.gpio_map.get(self.gpio)
                if v is None:
                    return rig.model.read(sig) if sig else 0
                if sig and self.mode == OUT:
                    rig.model.write(sig, v)
                return None

        m = types.ModuleType("machine")
        m.Pin = Pin
        return m


class Gpio:
    """One GPIO pad on the fake board: direction, output latch and the level an
    external device (a DIP switch) drives. Every SDK pin object made for it
    shares this, as raw pins share the hardware."""

    def __init__(self, name, sig):
        self.name, self.sig = name, sig
        self.oe, self.latch, self.ext = False, 0, None

    def level(self):
        if self.oe:
            return self.latch
        return 0 if self.ext is None else self.ext


class SdkPin:
    """TT SDK StandardPin stand-in: .mode setter, .value() forwarded to the pad.

    .mode is cached in the object (as in the SDK), so an object the SDK has
    replaced keeps reporting the mode it had while the pad has moved on."""

    def __init__(self, rig, name, sig=None, mode=IN):
        self.rig, self.name, self.sig = rig, name, sig
        self.gpio = rig.gpio(name, sig)
        self._mode = mode
        self.gpio.oe = mode == OUT              # creating a pin configures the pad
        self.writes = []

    @property
    def latch(self):
        return self.gpio.latch

    @latch.setter
    def latch(self, v):
        self.gpio.latch = v

    @property
    def external(self):
        return self.gpio.ext

    @external.setter
    def external(self, v):
        self.gpio.ext = v

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, m):
        self._mode = m
        self.gpio.oe = m == OUT
        self.rig.log.append((self.rig.clock.now_ns, "mode", self.name, m))
        if m == OUT and self.sig:                       # the latch becomes visible
            self.rig.model.write(self.sig, self.gpio.latch)

    def value(self, v=None):
        if v is None:
            if self.sig in ("miso", "irq"):
                return self.rig.model.read(self.sig)
            return self.gpio.level()
        self.gpio.latch = 1 if v else 0
        self.writes.append(v)
        self.rig.log.append((self.rig.clock.now_ns, "value", self.name, v))
        if self.gpio.oe and self.sig:
            self.rig.model.write(self.sig, v)
        return None


class FakeDesign:
    """SDK path A: the project has no config.ini section."""

    def __init__(self, tt, name, enable_ok=True):
        self.tt, self.name, self.enable_ok = tt, name, enable_ok

    def _power_cycle(self):
        tt, rig = self.tt, self.tt.rig
        rig.log.append((rig.clock.now_ns, "enable", self.name))
        rig.model.alive = False
        rig.model.reset_state()
        tt.shuttle.enabled = None

    def enable(self):
        """What the SDK does with no section: power-cycle, stop the clock and
        pulse reset WITH THE CLOCK STOPPED. It leaves the pins alone."""
        if not self.enable_ok:      # danger level: logs an error, returns False first thing
            return False
        tt, rig = self.tt, self.tt.rig
        self._power_cycle()
        tt.clock_running, tt.clock_hz = False, 0
        tt._rst_t0 = None
        tt.reset_project(True)
        rig.clock.now_ns += 2000000
        tt.reset_project(False)
        tt.shuttle.enabled = self
        return None


class FakeDesignSection(FakeDesign):
    """SDK path B: config.ini has [project] mode = ASIC_RP_CONTROL,
    clock_frequency = 50000000, ui_in = 0b10, start_in_reset = yes."""

    def enable(self):
        if not self.enable_ok:
            return False
        tt, rig = self.tt, self.tt.rig
        self._power_cycle()
        tt.reinit_pins()                        # self.mode = desiredMode: NEW pin objects
        tt._rst_t0 = None
        tt.reset_project(True)                  # start_in_reset: asserted first,
        for i in range(8):                      # ui_in byte (reads-high pins are inputs)
            getattr(tt.pins, "ui_in%d" % i).value((0b10 >> i) & 1)
        tt.clock_project_PWM(50000000)          # then the clock starts, reset still held
        tt.shuttle.enabled = self
        return None


class FakeShuttle:
    def __init__(self, tt, names, design_cls=FakeDesign):
        self.enabled = None
        for n in names:
            setattr(self, n, design_cls(tt, n))


class FakeTT:
    PROJECT = "tt_um_elementalcollision_tempo"

    def __init__(self, rig, projects=(PROJECT,), dip_on=(), section=False):
        self.rig = rig
        for i in dip_on:
            rig.gpio("ui_in%d" % i).ext = 1
        self.pins = types.SimpleNamespace()
        self.reinit_pins()      # SDK default (ASIC_RP_CONTROL): ui_in outputs unless they read high
        self.shuttle = FakeShuttle(self, projects, FakeDesignSection if section else FakeDesign)
        self.clock_running, self.clock_hz = False, 0
        self.freq_override = None
        self._rst_t0 = None
        rig.model.alive = False

    def reinit_pins(self):
        """pins.py begin_inputs_all + begin_asiconboard: NEW pin objects, all
        inputs, then every ui_in an output unless it reads high (contention)."""
        sigs = {"ui_in0": "sck", "ui_in1": "cs", "ui_in2": "mosi",
                "uo_out0": "miso", "uo_out1": "irq"}
        names = ["ui_in%d" % i for i in range(8)] + ["uo_out0", "uo_out1"]
        for n in names:
            setattr(self.pins, n, SdkPin(self.rig, n, sigs.get(n)))
        for i in range(8):
            p = getattr(self.pins, "ui_in%d" % i)
            if not p.value():
                p._mode, p.gpio.oe = OUT, True          # no latch push: the chip is not driven yet

    def clock_project_PWM(self, hz):
        self.rig.log.append((self.rig.clock.now_ns, "clock", hz))
        self.clock_running, self.clock_hz = True, hz

    def clock_project_stop(self):
        self.rig.log.append((self.rig.clock.now_ns, "clock_stop"))
        self.clock_running, self.clock_hz = False, 0
        self._rst_clock_ok = False

    @property
    def auto_clocking_freq(self):
        if self.freq_override is not None:
            return self.freq_override
        return self.clock_hz if self.clock_running else 0

    def reset_project(self, putInReset):
        rig = self.rig
        rig.log.append((rig.clock.now_ns, "reset", putInReset, self.clock_running))
        if putInReset:
            self._rst_t0 = rig.clock.now_ns
            self._rst_clock_ok = self.clock_running and self.clock_hz == 50000000
        else:
            held = None if self._rst_t0 is None else rig.clock.now_ns - self._rst_t0
            # the reset is synchronous: needs the 50 MHz clock for >= 2 edges
            if held is not None and self._rst_clock_ok and self.clock_running and held >= 2 * CLK_NS:
                rig.model.alive = True
                rig.model.reset_state()
            self._rst_t0 = None


# ---------------------------------------------------------------------------
@pytest.fixture
def load(monkeypatch):
    """load(rig) -> the driver module, imported fresh against the rig's fakes."""
    def _load(rig):
        monkeypatch.setitem(sys.modules, "machine", rig.make_machine())
        monkeypatch.setitem(sys.modules, "time", rig.make_time())
        spec = importlib.util.spec_from_file_location("rp2040_host", DRIVER)
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "rp2040_host", mod)
        spec.loader.exec_module(mod)
        return mod
    return _load


GENERIC = dict(sck=2, cs=3, mosi=4, miso=5, irq=6)        # the old example's pin numbers
GENERIC_MAP = {2: "sck", 3: "cs", 4: "mosi", 5: "miso", 6: "irq"}


@pytest.fixture(params=[0, 60], ids=["miso_moves_at_edge", "miso_moves_3clk_after_edge"])
def miso_delay(request):
    return request.param


@pytest.fixture
def generic(load, miso_delay):
    rig = Rig(miso_delay_ns=miso_delay)
    rig.gpio_map.update(GENERIC_MAP)
    mod = load(rig)
    host = mod.TempoHost(**GENERIC)
    return rig, mod, host


# ---- MISO sampling (the fixed bug) --------------------------------------------
def test_read_id(generic):
    rig, mod, host = generic
    assert host.read_id() == b"TEMP"
    assert rig.model.violations == []


def test_boot_generic_checks_id(generic):
    rig, mod, host = generic
    host.boot()


def test_boot_generic_rejects_wrong_id(load):
    rig = Rig(ident=b"\x00\x00\x00\x00")
    rig.gpio_map.update(GENERIC_MAP)
    mod = load(rig)
    host = mod.TempoHost(**GENERIC)
    with pytest.raises(RuntimeError, match="ID mismatch"):
        host.boot()


def test_boot_generic_pulses_reset_pin(generic):
    rig, mod, host = generic
    resets = []
    host.boot(reset_pin=types.SimpleNamespace(value=lambda v: resets.append((rig.clock.now_ns, v))))
    assert [v for _, v in resets] == [0, 1]
    assert resets[1][0] - resets[0][0] >= 5000000          # settle_ms=5 held low


def test_miso_sampled_before_rising_edge_and_timing_rules(generic):
    rig, mod, host = generic
    host.get_csr(mod.CSR_ID)
    host.write_mem(0, [1, 2, 3])
    host.get_status()
    assert rig.model.violations == []


def test_csr_reads(generic):
    rig, mod, host = generic
    assert host.get_csr(mod.CSR_ID) == 0x504D4554
    assert host.get_csr(mod.CSR_VERSION) == 1
    for v in (0, 0xDEADBEEF, 0x12345678, 0xFFFFFFFF):
        host.set_csr(mod.CSR_SCRATCH, v)
        assert host.get_csr(mod.CSR_SCRATCH) == v
    assert host.get_status() == 0


def test_mem_roundtrip(generic):
    rig, mod, host = generic
    words = [(0x9E3779B9 * (i + 1)) & 0xFFFFFFFF for i in range(100)]
    host.write_mem(0, words)
    assert host.read_mem(0, 100) == words
    host.write_mem(0x100, [0xA5A5A5A5])
    assert host.read_mem(0x100, 1) == [0xA5A5A5A5]
    assert host.read_mem(0x0FC, 3) == [words[63], 0xA5A5A5A5, words[65]]
    assert rig.model.mem[0x100 >> 2] == 0xA5A5A5A5


def test_push_and_pop(generic):
    rig, mod, host = generic
    host.push([1, 2, 3])
    assert rig.model.h2c == [1, 2, 3]
    assert host.pop() == []
    rig.model.c2h = [10, 20, 30]
    assert host.pop() == [10, 20, 30]
    assert rig.model.c2h == []
    rig.model.c2h = [1, 2, 3, 4, 5]
    assert host.pop() == [1, 2, 3, 4]               # level is capped at 4 (HOST.md)
    assert rig.model.c2h == [5]


def test_pop_fewer_words_than_level(generic):
    rig, mod, host = generic
    rig.model.c2h = [7, 8, 9]
    assert host.pop(max_words=2) == [7, 8]          # must not index past the bytes clocked
    assert rig.model.c2h == [9]


def test_status_and_halt(generic):
    rig, mod, host = generic
    host.write_mem(0, [5])                          # model: halt code = first word
    host.run(True, False)
    assert rig.model.ctrl_writes[-1] == 0x1
    assert host.wait_halted(0, timeout_ms=100) is True
    assert host.haltcode(0) == 5
    assert host.wait_halted(1, timeout_ms=20) is False      # thread 1 never ran
    host.stop()
    assert rig.model.ctrl_writes[-1] == 0
    host.run(True, True)
    assert rig.model.ctrl_writes[-1] == 0x3


def test_set_pc1_then_rst1_then_run(generic):
    rig, mod, host = generic
    host.write_mem(0, [1])
    host.write_mem(0x800, [9])                      # thread 1 entry: word 0x200
    host.set_pc1(0x200)
    host.run(True, True)
    assert rig.model.csr_writes[-3:] == [(mod.CSR_PC1, 0x200), (mod.CSR_CTRL, 0x200), (mod.CSR_CTRL, 0x3)]
    assert host.wait_halted(1, timeout_ms=100)
    assert host.haltcode(1) == 9 and host.haltcode(0) in (0, 1)


def test_load_bin(generic, tmp_path):
    rig, mod, host = generic
    data = bytes((i * 7 + 3) & 0xFF for i in range(70 * 4 + 2))          # not word aligned
    p = tmp_path / "prog.bin"
    p.write_bytes(data)
    n = host.load_bin(str(p))
    assert n == 71
    padded = data + b"\x00\x00"
    assert rig.model.mem[:71] == [int.from_bytes(padded[4 * i:4 * i + 4], "little") for i in range(71)]
    wr = [t for t in rig.model.transactions if t[0] == 0x01]
    assert [(t[1] | t[2] << 8) for t in wr] == [0, 128, 256]           # 32-word bursts
    assert rig.model.violations == []


def test_load_bin_detects_bad_readback(generic, tmp_path):
    rig, mod, host = generic
    p = tmp_path / "prog.bin"
    p.write_bytes(bytes(range(16)))
    rig.model.mem_write_xor = 0x00010000
    with pytest.raises(RuntimeError, match="readback"):
        host.load_bin(str(p))
    host.load_bin(str(p), verify=False)             # opt out


def test_load_bin_rejects_image_that_does_not_fit(generic, tmp_path):
    rig, mod, host = generic
    p = tmp_path / "big.bin"
    p.write_bytes(bytes(4100))
    with pytest.raises(ValueError):
        host.load_bin(str(p))


def test_delay_us_must_be_positive(load):
    rig = Rig()
    rig.gpio_map.update(GENERIC_MAP)
    mod = load(rig)
    with pytest.raises(ValueError):
        mod.TempoHost(**GENERIC, delay_us=0)
    mod.TempoHost(**GENERIC, delay_us=1).read_id()
    assert rig.model.violations == []


def test_old_generic_constructor_signature(load):
    rig = Rig()
    rig.gpio_map.update(GENERIC_MAP)
    mod = load(rig)
    host = mod.TempoHost(2, 3, 4, 5, 6, 2)          # positional, as before
    assert host.read_id() == b"TEMP"
    assert rig.pins[3].mode == OUT and rig.pins[5].mode == IN


# ---- ETR: raw GPIO constructor ----------------------------------------------------
def test_etr_raw_gpio_numbers(load):
    rig = Rig()
    rig.gpio_map.update({17: "sck", 18: "cs", 19: "mosi", 33: "miso", 34: "irq"})
    mod = load(rig)
    host = mod.TempoHost.etr()
    made = {e[2]: e for e in rig.log if e[1] == "Pin"}
    assert sorted(made) == [17, 18, 19, 33, 34]
    assert [made[g][3] for g in (17, 18, 19, 33, 34)] == [OUT, OUT, OUT, IN, IN]
    assert made[18][4] == 1                         # CS_n idles high
    assert host.read_id() == b"TEMP"
    for bad in (2, 3, 4, 5, 6):                     # mux / management GPIOs on the ETR
        assert bad not in made
    assert (mod.ETR_SCK, mod.ETR_CS, mod.ETR_MOSI, mod.ETR_MISO, mod.ETR_IRQ) == (17, 18, 19, 33, 34)


# ---- ETR: through the TT SDK --------------------------------------------------------
@pytest.fixture
def board(load, miso_delay):
    rig = Rig(miso_delay_ns=miso_delay)
    mod = load(rig)
    tt = FakeTT(rig)
    return rig, mod, tt


@pytest.fixture
def board_section(load, miso_delay):
    """The same board, with the config.ini section from tools/tempo/board/
    config.ini.tempo: enable() takes SDK path B and replaces the pin objects."""
    rig = Rig(miso_delay_ns=miso_delay)
    mod = load(rig)
    tt = FakeTT(rig, section=True)
    return rig, mod, tt


def test_from_tt_claims_host_pins(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    p = tt.pins
    assert (p.ui_in0.mode, p.ui_in1.mode, p.ui_in2.mode) == (OUT, OUT, OUT)
    assert (p.ui_in0.latch, p.ui_in1.latch, p.ui_in2.latch) == (0, 1, 0)    # CS_n idles high
    assert (p.uo_out0.mode, p.uo_out1.mode) == (IN, IN)
    assert host.tt is tt


def test_from_tt_refuses_a_pin_held_high_by_a_dip_switch(load):
    rig = Rig()
    mod = load(rig)
    tt = FakeTT(rig, dip_on=(0,))                   # SW1 position 1 on: ui_in0 is an input reading high
    with pytest.raises(RuntimeError, match="SCK ui_in0 reads high"):
        mod.TempoHost.from_tt(tt)
    assert tt.pins.ui_in0.mode == IN                # not forced to an output


def test_boot_tt_sequence(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    host.boot()
    assert rig.model.alive
    log = rig.log
    kinds = [e[1] for e in log]
    # 1. enable, then (after the SDK's own clockless reset pulse) the driver's own sequence
    en = kinds.index("enable")
    clk = [i for i, e in enumerate(log) if e[1] == "clock"]
    assert len(clk) == 1 and clk[0] > en and log[clk[0]][2] == 50000000
    resets = [i for i, e in enumerate(log) if e[1] == "reset"]
    sdk_pulse, mine = resets[:2], resets[2:]
    assert [log[i][2] for i in mine] == [True, False]
    assert all(log[i][3] is False for i in sdk_pulse)       # the SDK reset ran with no clock
    # 2. clock running before and during our reset
    assert clk[0] < mine[0] and log[mine[0]][3] is True and log[mine[1]][3] is True
    # 3. reset held long enough for the synchronous reset, but bounded
    held = log[mine[1]][0] - log[mine[0]][0]
    assert 2 * CLK_NS <= held <= 100 * 1000000
    # 4. ID read after release; first SPI traffic after release
    cs = [i for i, e in enumerate(log) if e[1] == "cs_fall" and i > mine[1]]
    assert cs and rig.model.transactions[-1][0] == 0x08
    # 5. ui_in[3..7] released after enable, SPI pins driven as outputs
    for n in range(3, 8):
        pin = getattr(tt.pins, "ui_in%d" % n)
        assert pin.mode == IN
        modes = [i for i, e in enumerate(log) if e[1] == "mode" and e[2] == "ui_in%d" % n and e[3] == IN]
        assert modes and modes[-1] > en
        assert pin.writes == []                             # never driven by the driver
    assert [getattr(tt.pins, "ui_in%d" % n).mode for n in (0, 1, 2)] == [OUT, OUT, OUT]
    assert tt.pins.ui_in1.latch == 1
    assert rig.model.violations == []


def test_boot_tt_sequence_with_a_config_section(board_section):
    """Path B: the SDK asserts reset and starts the clock while it is held; the
    driver still resets once more with the clock running, and works on the pin
    objects the SDK created in enable(), not the ones from from_tt()."""
    rig, mod, tt = board_section
    old_pins = [getattr(tt.pins, "ui_in%d" % n) for n in range(3)]
    host = mod.TempoHost.from_tt(tt)
    host.boot()
    assert rig.model.alive
    p = tt.pins
    assert [getattr(p, "ui_in%d" % n) for n in range(3)] != old_pins        # the SDK replaced them
    assert (host.sck, host.cs, host.mosi) == (p.ui_in0, p.ui_in1, p.ui_in2)
    assert (host.miso, host.irq) == (p.uo_out0, p.uo_out1)
    log = rig.log
    resets = [i for i, e in enumerate(log) if e[1] == "reset"]
    clocks = [i for i, e in enumerate(log) if e[1] == "clock"]
    assert [log[i][2] for i in resets] == [True, True, False]       # SDK hold, driver hold, release
    assert log[resets[0]][3] is False and clocks[0] > resets[0]     # SDK: reset first, then the clock
    assert clocks[1] > resets[0] and clocks[1] < resets[1]          # driver: clock running before its reset
    assert log[resets[1]][3] is True and log[resets[2]][3] is True
    assert [e[1] for e in log].count("enable") == 1
    for n in range(3, 8):
        assert getattr(p, "ui_in%d" % n).mode == IN
        assert getattr(p, "ui_in%d" % n).writes == [0]      # the SDK's ui_in byte only, never the driver
    assert [getattr(p, "ui_in%d" % n).mode for n in (0, 1, 2)] == [OUT, OUT, OUT]
    assert p.ui_in1.latch == 1
    assert host.read_id() == b"TEMP"
    assert rig.model.violations == []


def test_boot_tt_with_a_config_section_twice(board_section):
    rig, mod, tt = board_section
    host = mod.TempoHost.from_tt(tt)
    host.boot()
    first = tt.pins.ui_in0
    host.write_mem(0, [5])
    host.run(True, False)
    host.boot()                                         # the SDK replaces the pin objects again
    assert tt.pins.ui_in0 is not first and host.sck is tt.pins.ui_in0
    assert rig.model.run == [0, 0] and host.read_id() == b"TEMP"
    assert rig.model.violations == []


def test_dip_switch_turned_on_after_from_tt_is_reported(board_section):
    """With a section the SDK leaves a ui_in that reads high as an input and
    makes new pin objects: the ones from from_tt() would still say OUTPUT."""
    rig, mod, tt = board_section
    host = mod.TempoHost.from_tt(tt)
    tt.pins.ui_in0.external = 1                         # SW1 position 1 turned on afterwards
    with pytest.raises(RuntimeError, match="SCK ui_in0 reads high"):
        host.boot()
    assert tt.pins.ui_in0.mode == IN
    assert not any(rig.model.transactions)                # no SPI byte was sent


@pytest.mark.parametrize("section", [False, True], ids=["no_section", "section"])
def test_boot_tt_reports_a_project_the_sdk_did_not_enable(load, section):
    """enable() returns False (danger level) without selecting anything."""
    rig = Rig()
    mod = load(rig)
    tt = FakeTT(rig, section=section)
    getattr(tt.shuttle, tt.PROJECT).enable_ok = False
    host = mod.TempoHost.from_tt(tt)
    with pytest.raises(RuntimeError, match="not enabled"):
        host.boot()
    assert [e[1] for e in rig.log].count("clock") == 0      # nothing was started


def test_boot_tt_reports_another_project_being_selected(load):
    rig = Rig()
    mod = load(rig)
    tt = FakeTT(rig)
    tt.shuttle.enabled = types.SimpleNamespace(name="tt_um_something_else")
    getattr(tt.shuttle, tt.PROJECT).enable = lambda: None      # selects nothing, leaves the other
    host = mod.TempoHost.from_tt(tt)
    with pytest.raises(RuntimeError, match="not enabled"):
        host.boot()


def test_boot_tt_is_needed_after_enable(board):
    rig, mod, tt = board
    getattr(tt.shuttle, tt.PROJECT).enable()
    assert not rig.model.alive                              # SDK enable alone leaves the design unreset


def test_boot_tt_after_run_then_reselect(board, tmp_path):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    host.boot()
    host.write_mem(0, [5])
    host.run(True, False)
    host.boot()                                             # deselect/select: power cycle + reset
    assert rig.model.run == [0, 0]
    assert host.read_id() == b"TEMP"


def test_boot_tt_wrong_clock_is_an_error(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    tt.freq_override = 48000000
    with pytest.raises(RuntimeError, match="project clock"):
        host.boot()


def test_boot_tt_unknown_project(board):
    rig, mod, tt = board
    tt.shuttle = FakeShuttle(tt, ())
    host = mod.TempoHost.from_tt(tt)
    with pytest.raises(RuntimeError, match="not in this board"):
        host.boot()


def test_boot_tt_project_none_keeps_selection(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    getattr(tt.shuttle, tt.PROJECT).enable()
    n_enable = [e[1] for e in rig.log].count("enable")
    host.boot_tt(project=None)
    assert [e[1] for e in rig.log].count("enable") == n_enable
    assert rig.model.alive


def test_boot_tt_clock_vs_sck_limit(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt, delay_us=1)
    with pytest.raises(ValueError):
        host.boot_tt(clock_hz=1000000)                      # 1 us half bit = 1 clock: SCK > clk/6


def test_boot_tt_dead_chip(board):
    rig, mod, tt = board
    rig.model.ident = b"\x00\x00\x00\x00"
    host = mod.TempoHost.from_tt(tt)
    with pytest.raises(RuntimeError, match="ID mismatch"):
        host.boot()


def test_release_user_inputs_again_after_a_mode_change(board):
    rig, mod, tt = board
    host = mod.TempoHost.from_tt(tt)
    host.boot()
    for n in range(3, 8):
        getattr(tt.pins, "ui_in%d" % n).mode = OUT          # e.g. the SDK re-inits the pins
    host.release_user_inputs()
    assert all(getattr(tt.pins, "ui_in%d" % n).mode == IN for n in range(3, 8))


# ---- tools/tempo/board/demo.py ----------------------------------------------------
@pytest.fixture
def demo(board):
    rig, mod, tt = board
    spec = importlib.util.spec_from_file_location(
        "demo", Path(__file__).resolve().parents[1] / "board" / "demo.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)             # imports rp2040_host, registered by the load fixture
    return rig, mod, tt, d


def test_demo_one_thread_program(demo, tmp_path, capsys):
    rig, mod, tt, d = demo
    p = tmp_path / "blink.bin"
    p.write_bytes((5).to_bytes(4, "little") * 4)
    host = d.run(str(p), tt=tt)
    out = capsys.readouterr().out
    assert "ID ok" in out and "loaded 4 words" in out and "halted, code 5" in out
    assert rig.model.mem[:4] == [5] * 4
    assert rig.model.ctrl_writes[-1] == 0x1 and rig.model.alive
    assert (mod.CSR_PC1, 0x200) not in rig.model.csr_writes


def test_demo_two_thread_program(demo, tmp_path):
    rig, mod, tt, d = demo
    p = tmp_path / "echo.bin"
    p.write_bytes(bytes(8))
    d.run(str(p), pc1=0x200, tt=tt)
    assert rig.model.csr_writes[-3:] == [(mod.CSR_PC1, 0x200), (mod.CSR_CTRL, 0x200), (mod.CSR_CTRL, 0x3)]
    assert all(getattr(tt.pins, "ui_in%d" % n).mode == IN for n in range(3, 8))


@pytest.fixture
def fake_ttboard(monkeypatch, board):
    """The two SDK modules demo.get_tt() imports, recording the order of calls."""
    rig, mod, tt = board
    calls = []

    class DemoboardDetect:
        CarrierPresent = None

        @classmethod
        def probe(cls):
            calls.append("probe")
            cls.CarrierPresent = True
            return True

    class DemoBoard:
        @classmethod
        def get(cls):
            calls.append("get")
            return tt

    for name, attrs in (("ttboard", {}), ("ttboard.boot", {}),
                        ("ttboard.boot.demoboard_detect", {"DemoboardDetect": DemoboardDetect}),
                        ("ttboard.demoboard", {"DemoBoard": DemoBoard})):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
    return calls, DemoboardDetect, tt


def test_demo_get_tt_probes_the_board_when_main_py_did_not(demo, fake_ttboard):
    """A fresh interpreter (mpremote run after a soft reset) has not run main.py:
    without DemoboardDetect.probe() the SDK has no board, no shuttle index."""
    rig, mod, tt, d = demo
    calls, detect, tt_sdk = fake_ttboard
    assert d.get_tt() is tt_sdk
    assert calls == ["probe", "get"]


def test_demo_get_tt_does_not_probe_twice(demo, fake_ttboard):
    """probe() makes every RP GPIO an input: it must not run on a live board."""
    rig, mod, tt, d = demo
    calls, detect, tt_sdk = fake_ttboard
    detect.CarrierPresent = True                    # main.py ran
    assert d.get_tt() is tt_sdk
    assert calls == ["get"]
    detect.CarrierPresent = False                   # probed, no carrier found: still probed
    d.get_tt()
    assert calls == ["get", "get"]


# ---- the driver and the demo stay inside the MicroPython subset ------------------------
DEMO = Path(__file__).resolve().parents[1] / "board" / "demo.py"


@pytest.mark.parametrize("path, allowed", [
    (DRIVER, ("time", "machine")),
    (DEMO, ("rp2040_host", "ttboard.*")),
], ids=["driver", "demo"])
def test_micropython_friendly(path, allowed):
    def import_ok(name):
        return any(name == a or (a.endswith(".*") and name.startswith(a[:-1])) for a in allowed)

    tree = ast.parse(path.read_text())
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            bad.append("f-string at line %d" % node.lineno)
        if isinstance(node, ast.AnnAssign):
            bad.append("annotation at line %d" % node.lineno)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            if node.returns or any(x.annotation for x in a.args + a.kwonlyargs):
                bad.append("annotation on %s" % node.name)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [x.name for x in node.names] if isinstance(node, ast.Import) else [node.module]
            for n in names:
                if not import_ok(n):
                    bad.append("import %s" % n)
        if isinstance(node, (ast.Match, ast.NamedExpr)):
            bad.append("match/walrus at line %d" % node.lineno)
    assert bad == []
