"""The REAL tools/tempo/rp2040_host.py driving the REAL RTL.

The MicroPython driver runs unmodified in a cocotb "bridge" thread
(cocotb.task.bridge). Its `machine.Pin` is a fake whose value() reads and
writes the testbench's pins (ui_in[2:0] = tb.host_sck/host_cs_n/host_mosi,
uo_out[1:0], ui_in[7:3] through PinBus), and its `time.sleep_us/sleep_ms/
ticks_ms` are cocotb resume()d Timers, so every SPI edge lands on the simulated
time line exactly where the driver puts it (delay_us=2 -> 2 us half bits).
Every read of a pin costs CALL_NS of simulated time (a MicroPython call is
never instantaneous), so a driver that samples MISO after raising SCK reads the
bit the chip has already moved on to; writes cost nothing.
The TT SDK object (`tt`) is a stand-in that drives ena, rst_n and the project
clock and models the two paths of the SDK's enable() (tt-micropython-firmware
d485c7a), selected by RtlTT(section=...):
  no config.ini section (Design): stop the clock, pulse reset with the clock
    stopped, leave the pins alone (demoboard.py:531-541);
  the documented section (DesignSection): re-initialise the pins, which makes
    NEW pin objects, assert reset, write the ui_in byte, start the clock while
    reset is held (demoboard.py:546-607, pins.py:200-211).
Pin direction and latch belong to the pad, not to the pin object, as on the board.

No hierarchical access into the DUT: pins only (tb.v ports), as in test_system.

  make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_rp2040_host_rtl

TEMPO_RP2040_HOST=<path> runs the same tests against another copy of the
driver (the old one: it reads every MISO bit one position late).
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import struct
import sys
import tempfile
import time as real_time
import types

import cocotb
from cocotb.clock import Clock
from cocotb.simtime import get_sim_time
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, Timer

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                         # noqa: E402
from tempo_tb import PinBus                                  # noqa: E402
from tempo_tb.clock import start_clock                       # noqa: E402
from tempo_tb.models.uart import UartDriver, UartMonitor     # noqa: E402

DRIVER = pathlib.Path(os.environ.get("TEMPO_RP2040_HOST") or ROOT / "tools" / "tempo" / "rp2040_host.py")
IN, OUT = 0, 1
CLK_NS = 20
BAUD = 434                                    # 115200 at 50 MHz
CALL_NS = 200                                 # a MicroPython pin read takes ~1 us, never zero time
PROJECT = "tt_um_elementalcollision_tempo"
TIMEOUT = dict(timeout_time=900, timeout_unit="ms")


def _bit(sig, i):
    s = str(sig.value)                        # X/Z read as 0, like a pulled-down pad
    return 1 if s[-1 - i] == "1" else 0


@resume
async def _wait_ns(ns):
    await Timer(int(ns), unit="ns")


# ---------------------------------------------------------------------------
class Board:
    """The demo board's wires around the DUT."""

    def __init__(self, dut):
        self.dut = dut
        self.pinbus = PinBus(dut)             # zeros ui_in/uio_in; owns ui_in[7:3]
        self.pinbus.start()
        dut.ena.value = 0
        dut.rst_n.value = 1
        self.clock = None
        self.ext = {}                         # pin 19..23 -> level driven by an external device
        self.latch = {}                       # pin 19..23 -> level the RP drives while it is an output
        self.rp_out = set()                   # pins the RP currently drives
        self.contention = []                  # (cycle, pin): RP and an external device fight
        self.log = []                         # (sim ns, event, ...)
        self.pads = {}                        # SDK pin name -> Pad (direction + latch of the GPIO)

    def pad(self, name):
        if name not in self.pads:
            self.pads[name] = Pad()
        return self.pads[name]

    def now_ns(self):
        return int(get_sim_time("ns"))

    def note(self, *ev):
        self.log.append((self.now_ns(),) + ev)

    # ---- raw GPIO view (no SDK) ----------------------------------------------
    def gpio_write(self, gpio, v):
        sig = {17: self.dut.host_sck, 18: self.dut.host_cs_n, 19: self.dut.host_mosi}.get(gpio)
        if sig is not None:
            sig.value = 1 if v else 0

    def gpio_read(self, gpio):
        if gpio == 33:
            return _bit(self.dut.uo_out, 0)
        if gpio == 34:
            return _bit(self.dut.uo_out, 1)
        return 0

    # ---- user pins ui_in[7:3] (pins 19..23): RP output vs external device -----------
    def user_net(self, pin):
        if pin in self.rp_out:
            lvl = self.latch.get(pin, 0)
            if self.ext.get(pin) is not None and self.ext[pin] != lvl:
                self.contention.append((self.pinbus.cycle, pin))
            return lvl
        e = self.ext.get(pin)
        return 0 if e is None else e          # pull-down

    def user_apply(self, pin):
        self.pinbus.set_input(pin, self.user_net(pin))

    # proxy handed to UartDriver: an external device wired to ui_in[7:3]
    def set_input(self, pin, v):
        self.ext[pin] = v
        self.user_apply(pin)

    def resolved(self, pin):
        return self.pinbus.resolved(pin)

    @property
    def cycle(self):
        return self.pinbus.cycle

    async def wait_cycle(self):
        return await self.pinbus.wait_cycle()

    # ---- project clock ---------------------------------------------------------------
    def make_machine(self):
        board = self

        class Pin:
            IN, OUT, PULL_UP, PULL_DOWN = IN, OUT, 2, 3

            def __init__(self, gpio, mode=-1, pull=-1, value=None):
                self.gpio, self.mode = gpio, mode
                board.note("Pin", gpio, mode, value)
                if value is not None:
                    self.value(value)

            def value(self, v=None):
                if v is None:
                    _wait_ns(CALL_NS)
                    return board.gpio_read(self.gpio)
                if self.mode == OUT:
                    board.gpio_write(self.gpio, v)

        m = types.ModuleType("machine")
        m.Pin = Pin
        return m

    def make_time(self):
        t = types.ModuleType("time")
        t.__dict__.update(real_time.__dict__)
        board = self

        def sleep_ms(n):
            board.note("sleep_ms", n)
            _wait_ns(n * 1000000)

        t.sleep_us = lambda n: _wait_ns(n * 1000)
        t.sleep_ms = sleep_ms
        t.ticks_ms = lambda: int(get_sim_time("us") // 1000)
        t.ticks_add = lambda a, b: a + b
        t.ticks_diff = lambda a, b: a - b
        return t

    def load_driver(self):
        saved = {k: sys.modules.get(k) for k in ("machine", "time")}
        sys.modules["machine"], sys.modules["time"] = self.make_machine(), self.make_time()
        try:
            spec = importlib.util.spec_from_file_location("rp2040_host", DRIVER)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        return mod


class Pad:
    """Direction and output latch of one GPIO, shared by every SDK pin object
    made for it (raw pins share the hardware)."""

    def __init__(self):
        self.oe, self.latch = False, 0


class SdkPin:
    """TT SDK StandardPin stand-in bound to a testbench net. .mode is cached in
    the object, as in the SDK; the pad is the GPIO's."""

    def __init__(self, board, name, sig=None, user=None, mode=IN):
        self.board, self.name, self.sig, self.user = board, name, sig, user
        self.pad = board.pad(name)
        self._mode, self.writes = mode, []
        self.pad.oe = mode == OUT
        if user is not None:                                    # a device on the pin sees it at once
            self._apply()

    @property
    def latch(self):
        return self.pad.latch

    @latch.setter
    def latch(self, v):
        self.pad.latch = v

    def _apply(self):
        b, pad = self.board, self.pad
        if self.user is not None:                               # ui_in[7:3]
            if pad.oe:
                b.rp_out.add(self.user)
                b.latch[self.user] = pad.latch
            else:
                b.rp_out.discard(self.user)
            b.user_apply(self.user)
        elif self.sig is not None:                              # ui_in[2:0]
            getattr(b.dut, self.sig).value = pad.latch if pad.oe else 0

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, m):
        self._mode = m
        self.pad.oe = m == OUT
        self.board.note("mode", self.name, m)
        self._apply()

    def value(self, v=None):
        if v is None:
            if self.name.startswith("uo_out"):
                _wait_ns(CALL_NS)
                return _bit(self.board.dut.uo_out, int(self.name[-1]))
            if self.pad.oe:
                return self.pad.latch
            return self.board.user_net(self.user) if self.user is not None else 0
        self.pad.latch = 1 if v else 0
        self.writes.append(self.pad.latch)
        self.board.note("value", self.name, self.pad.latch)
        if self.pad.oe:
            self._apply()


@resume
async def _clock_on(tt, hz):
    if tt.clock is not None:
        tt.clock.stop()
    tt.clock = Clock(tt.board.dut.clk, round(1e9 / hz), unit="ns")
    tt.clock.start()
    await Timer(5, unit="ns")                 # keep driver actions off the clock edges


@resume
async def _clock_off(tt):
    if tt.clock is not None:
        tt.clock.stop()
        tt.clock = None


class Design:
    """SDK path A: the project has no config.ini section."""

    def __init__(self, tt, name):
        self.tt, self.name = tt, name

    def enable(self):
        """Power-cycle, project clock stopped, reset pulse WITH NO CLOCK. The
        pins are left alone."""
        tt, b = self.tt, self.tt.board
        b.note("enable", self.name)
        b.dut.ena.value = 1
        tt.shuttle.enabled = None
        tt.clock_project_stop()
        tt.reset_project(True)
        _wait_ns(2000000)
        tt.reset_project(False)
        tt.shuttle.enabled = self


class DesignSection(Design):
    """SDK path B: config.ini has [project] mode = ASIC_RP_CONTROL,
    clock_frequency = 50000000, ui_in = 0b10, start_in_reset = yes."""

    def enable(self):
        tt, b = self.tt, self.tt.board
        b.note("enable", self.name)
        b.dut.ena.value = 1
        tt.shuttle.enabled = None
        tt.reinit_pins()                          # self.mode = desiredMode: NEW pin objects
        tt.reset_project(True)                    # start_in_reset: asserted first,
        for i in range(8):                        # then the ui_in byte,
            getattr(tt.pins, "ui_in%d" % i).value((0b10 >> i) & 1)
        tt.clock_project_PWM(50000000)            # then the clock, with reset still held
        tt.shuttle.enabled = self


class Shuttle:
    def __init__(self, tt, names, design_cls):
        self.enabled = None
        for n in names:
            setattr(self, n, design_cls(tt, n))


class RtlTT:
    def __init__(self, board, projects=(PROJECT,), section=False):
        self.board = board
        self.clock, self.clock_hz = None, 0
        self.pins = types.SimpleNamespace()
        board.pad("ui_in1").latch = 1             # CS_n idles high
        self.reinit_pins()
        self.shuttle = Shuttle(self, projects, DesignSection if section else Design)

    def reinit_pins(self):
        """pins.py begin_inputs_all + begin_asiconboard: NEW pin objects, then
        every ui_in an output (SDK default ASIC_RP_CONTROL; no DIP switch is on)."""
        b, ns = self.board, self.pins
        for i in range(8):
            setattr(ns, "ui_in%d" % i, SdkPin(
                b, "ui_in%d" % i, sig=("host_sck", "host_cs_n", "host_mosi")[i] if i < 3 else None,
                user=19 + i - 3 if i >= 3 else None))
        ns.uo_out0, ns.uo_out1 = SdkPin(b, "uo_out0"), SdkPin(b, "uo_out1")
        for i in range(8):
            getattr(ns, "ui_in%d" % i).mode = OUT

    def clock_project_PWM(self, hz):
        self.board.note("clock", hz)
        self.clock_hz = hz
        _clock_on(self, hz)

    def clock_project_stop(self):
        self.board.note("clock_stop")
        self.clock_hz = 0
        _clock_off(self)

    @property
    def auto_clocking_freq(self):
        return self.clock_hz if self.clock is not None else 0

    def reset_project(self, putInReset):
        self.board.note("reset", putInReset)
        self.board.dut.rst_n.value = 0 if putInReset else 1
        _wait_ns(1000)        # a GPIO write plus the call overhead is microseconds, never zero time


# ---------------------------------------------------------------------------
def fw_bin(tmpdir, name, words=None):
    if words is None:
        words = tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))
    p = pathlib.Path(tmpdir) / f"{name}.bin"
    p.write_bytes(struct.pack(f"<{len(words)}I", *words))
    return str(p)


def load_demo(mod):
    """tools/tempo/board/demo.py, importing the driver loaded above as rp2040_host."""
    saved = sys.modules.get("rp2040_host")
    sys.modules["rp2040_host"] = mod
    try:
        spec = importlib.util.spec_from_file_location("tempo_board_demo", ROOT / "tools" / "tempo" / "board" / "demo.py")
        demo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(demo)
    finally:
        if saved is None:
            sys.modules.pop("rp2040_host", None)
        else:
            sys.modules["rp2040_host"] = saved
    return demo


def new_board(dut):
    b = Board(dut)
    return b, b.load_driver()


async def bare_chip_up(dut):
    """For tests of the generic constructor: clock and reset come from the
    test (another board's job), not from the driver."""
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    await Timer(5, unit="ns")


# ---------------------------------------------------------------------------
@cocotb.test(**TIMEOUT)
async def test_generic_ctor_reads_id_csrs_and_memory(dut):
    """The generic constructor on the ETR GPIO numbers, default delay_us=2:
    boot() must read "TEMP" (the old driver reads 0xA8 0x8A 0x9A 0xA0 and
    raises), then CSR, memory and STATUS round trips over the real wire."""
    b, mod = new_board(dut)
    await bare_chip_up(dut)

    def script():
        host = mod.TempoHost(sck=17, cs=18, mosi=19, miso=33, irq=34)
        host.boot()
        ident = host.read_id()
        csr_id = host.get_csr(mod.CSR_ID)
        version = host.get_csr(mod.CSR_VERSION)
        scratch = []
        for v in (0xDEADBEEF, 0x12345678):
            host.set_csr(mod.CSR_SCRATCH, v)
            scratch.append(host.get_csr(mod.CSR_SCRATCH))
        words = [(0x9E3779B9 * (i + 1)) & 0xFFFFFFFF for i in range(12)]
        host.write_mem(0x40, words)
        back = host.read_mem(0x40, 12)
        return ident, csr_id, version, scratch, words, back, host.get_status()

    ident, csr_id, version, scratch, words, back, status = await bridge(script)()
    assert ident == b"TEMP", ident
    assert csr_id == 0x504D4554 and version == 1
    assert scratch == [0xDEADBEEF, 0x12345678]
    assert back == words
    assert status == 0


async def blink_flow(dut, section):
    b, mod = new_board(dut)
    tt = RtlTT(b, section=section)
    b.pinbus.watch(10)
    with tempfile.TemporaryDirectory() as td:
        path = fw_bin(td, "blink")
        old_pins = [getattr(tt.pins, "ui_in%d" % n) for n in range(3)]

        def script():
            host = mod.TempoHost.from_tt(tt, delay_us=1)
            host.boot()
            t0 = b.now_ns()
            tv = host.get_csr(mod.CSR_TIME)                   # counts clocks since the reset release
            t1 = b.now_ns()
            host.load_bin(path)
            host.run(True, False)
            halted = host.wait_halted(0, timeout_ms=10, poll_ms=1)
            return host, halted, host.haltcode(0), (t0, tv, t1)

        host, halted, code, (t0, tv, t1) = await bridge(script)()
    assert halted and code == 0, (halted, code)
    ev = [(c, l) for c, p, l in b.pinbus.events if p == 10]
    assert len(ev) >= 20, ev
    ev = ev[-20:]
    assert all(y[0] - x[0] == 1000 for x, y in zip(ev, ev[1:])), ev
    # the reset really took effect: TIME (reset to 0 by rst) has been counting since the release
    kinds = [e[1] for e in b.log]
    resets = [i for i, e in enumerate(b.log) if e[1] == "reset"]
    rel = b.log[resets[-1]][0]
    assert 0 < tv * CLK_NS and t0 - rel - 100 <= tv * CLK_NS <= t1 - rel, (rel, t0, tv, t1)
    # boot order, from the board's point of view: the driver's own reset ran with the 50 MHz clock
    clocks = [i for i, k in enumerate(kinds) if k == "clock"]
    assert all(b.log[i][2] == 50000000 for i in clocks)
    mine = resets[-2:]
    assert [b.log[i][2] for i in mine] == [True, False]
    assert clocks[-1] < mine[0]
    assert b.log[mine[1]][0] - b.log[mine[0]][0] >= 1000000       # >= 1 ms = 50 000 clocks of reset
    if section:
        # the SDK holds reset first and starts the clock while it is held; the driver
        # works on the pin objects that enable() created, not the ones from from_tt()
        assert len(resets) == 3 and len(clocks) == 2 and clocks[0] > resets[0]
        assert [getattr(tt.pins, "ui_in%d" % n) for n in range(3)] != old_pins
        assert (host.sck, host.cs, host.mosi) == (tt.pins.ui_in0, tt.pins.ui_in1, tt.pins.ui_in2)
    else:
        assert len(resets) == 4 and len(clocks) == 1 and clocks[0] > resets[1]   # the SDK pulse had no clock
    assert b.contention == []


@cocotb.test(**TIMEOUT)
async def test_tt_boot_load_run_blink(dut):
    """from_tt + boot() out of the SDK's clockless-reset state (no config.ini
    section), load blink.s over SPI, run, wait for HALT 0, and see the program's
    exact 1000-clock edges on uo_out[2]."""
    await blink_flow(dut, section=False)


@cocotb.test(**TIMEOUT)
async def test_tt_boot_load_run_blink_with_a_config_section(dut):
    """The same with tools/tempo/board/config.ini.tempo applied: the SDK replaces
    the pin objects, holds reset and starts the clock while it is held."""
    await blink_flow(dut, section=True)


@cocotb.test(**TIMEOUT)
async def test_tt_fifo_echo_push_pop(dut):
    """PUSH / POP over the real wire against fifo_echo.s (+1 per word)."""
    b, mod = new_board(dut)
    tt = RtlTT(b)
    with tempfile.TemporaryDirectory() as td:
        path = fw_bin(td, "fifo_echo")

        def script():
            host = mod.TempoHost.from_tt(tt, delay_us=1)
            host.boot()
            host.load_bin(path)
            host.run(True, False)
            host.push([1, 2, 3, 0xFFFFFFFF])
            got = []
            for _ in range(20):
                got += host.pop()
                if len(got) >= 3:
                    break
                mod.time.sleep_us(200)
            halted = host.wait_halted(0, timeout_ms=10, poll_ms=1)
            return got, halted, host.haltcode(0)

        got, halted, code = await bridge(script)()
    assert got == [2, 3, 4], got
    assert halted and code == 0


TWO_THREADS = """
        li      r1, 0x5A5A
        sw      r1, [r0 + 0x400]        ; thread 0 marker
        halt    3
.org 0x20
        li      r1, 0xA5A5
        sw      r1, [r0 + 0x404]        ; thread 1 marker
        halt    7
"""


@cocotb.test(**TIMEOUT)
async def test_tt_set_pc1_runs_thread_1(dut):
    """set_pc1 (PC1 + rst1) then run(True, True): both threads run and halt
    with their own codes, and the host reads back what each wrote."""
    b, mod = new_board(dut)
    tt = RtlTT(b)
    with tempfile.TemporaryDirectory() as td:
        path = fw_bin(td, "two_threads", tasm.assemble(TWO_THREADS))

        def script():
            host = mod.TempoHost.from_tt(tt, delay_us=1)
            host.boot()
            host.load_bin(path)
            host.set_pc1(0x20)
            host.run(True, True)
            h0 = host.wait_halted(0, timeout_ms=10, poll_ms=1)
            h1 = host.wait_halted(1, timeout_ms=10, poll_ms=1)
            return h0, h1, host.haltcode(0), host.haltcode(1), host.read_mem(0x400, 2)

        h0, h1, c0, c1, mem = await bridge(script)()
    assert (h0, h1) == (True, True)
    assert (c0, c1) == (3, 7)
    assert mem == [0x5A5A, 0xA5A5]


@cocotb.test(**TIMEOUT)
async def test_tt_boot_again_after_a_run(dut):
    """Deselect/select: a second boot() power-cycles (enable), resets with the
    clock running, and the chip is idle and usable again after reloading."""
    b, mod = new_board(dut)
    tt = RtlTT(b)
    with tempfile.TemporaryDirectory() as td:
        blink, echo = fw_bin(td, "blink"), fw_bin(td, "fifo_echo")

        def script():
            host = mod.TempoHost.from_tt(tt, delay_us=1)
            host.boot()
            host.load_bin(blink)
            host.run(True, False)
            mod.time.sleep_ms(1)                              # blink is mid-run
            host.boot()                                       # again
            idle = host.get_status() & 0xC                    # run0/run1 bits
            host.load_bin(echo)
            host.run(True, False)
            host.push([41, 0xFFFFFFFF])
            got = []
            for _ in range(20):
                got += host.pop()
                if got:
                    break
                mod.time.sleep_us(200)
            return idle, got, host.wait_halted(0, timeout_ms=10, poll_ms=1)

        idle, got, halted = await bridge(script)()
    assert idle == 0, idle
    assert got == [42] and halted
    assert [e[1] for e in b.log].count("enable") == 2


@cocotb.test(**TIMEOUT)
async def test_tt_user_input_pin_is_released_for_an_external_uart(dut):
    """uart_rx.s receives on pin 19 = ui_in[3]. The SDK drives ui_in[3] (low) as
    an output; boot() must release it so the external UART can drive the line.
    The second half is the control: with the release skipped, the RP and the
    external device fight over the pin and nothing is received."""
    b, mod = new_board(dut)
    tt = RtlTT(b)
    data = [0x55, 0x12, 0x04]
    with tempfile.TemporaryDirectory() as td:
        path = fw_bin(td, "uart_rx")

        def start(release):
            host = mod.TempoHost.from_tt(tt, delay_us=1)
            if not release:
                host.release_user_inputs = lambda: None
            host.boot()
            host.load_bin(path)
            host.run(True, False)
            return host

        host = await bridge(start)(True)
        assert [getattr(tt.pins, "ui_in%d" % n).mode for n in range(3, 8)] == [IN] * 5
        uart = UartDriver(b, 19, BAUD)         # the external adapter is wired to pin 19 (idle high)
        await ClockCycles(dut.clk, 300)
        await uart.send(data, gap_cycles=50)
        await ClockCycles(dut.clk, 20 * BAUD)

        def collect():
            got = []
            for _ in range(5):
                got += host.pop()
            return got, host.wait_halted(0, timeout_ms=5, poll_ms=1)

        got, halted = await bridge(collect)()
        assert got == data, got
        assert halted
        assert b.contention == []

        # control: same flow, ui_in[3] left as an output (the SDK default). Another
        # session: the board comes up with the SDK's default pins, all ui_in outputs.
        tt.reinit_pins()
        host = await bridge(start)(False)
        assert getattr(tt.pins, "ui_in3").mode == OUT
        await ClockCycles(dut.clk, 300)
        await uart.send(data, gap_cycles=50)
        await ClockCycles(dut.clk, 20 * BAUD)
        got, halted = await bridge(collect)()
        assert got != data and not halted, got
        assert b.contention, "no contention was seen with the pin left as an output"


@cocotb.test(**TIMEOUT)
async def test_demo_script_uart_echo(dut):
    """tools/tempo/board/demo.py end to end with uart_echo.bin (2.1 KB, thread 1
    at word 0x200): boot, load with readback, PC1 + rst1, run both threads,
    then an external 115200 8N1 adapter on pin 19 / pin 10 sees its bytes come
    back. (delay_us=1 here only to halve the simulation time; the board default is 2.)"""
    b, mod = new_board(dut)
    tt = RtlTT(b)
    demo = load_demo(mod)
    data = [0x48, 0x69, 0x21, 0x0A]
    with tempfile.TemporaryDirectory() as td:
        path = fw_bin(td, "uart_echo")
        host = await bridge(lambda: demo.run(path, pc1=0x200, tt=tt, delay_us=1))()
    assert [getattr(tt.pins, "ui_in%d" % n).mode for n in range(3, 8)] == [IN] * 5
    uart = UartDriver(b, 19, BAUD)
    mon = UartMonitor(b, 10, 50_000_000 / 115200)
    mon.start()
    await ClockCycles(dut.clk, 300)
    await uart.send(data, gap_cycles=50)
    await ClockCycles(dut.clk, 6 * 10 * BAUD)
    assert mon.errors == [], mon.errors
    assert mon.received == data, mon.received
    assert b.contention == []

    def finish():
        running = host.get_status() & 0xC             # run0, run1
        host.stop()
        return running, host.get_status() & 0xC
    running, stopped = await bridge(finish)()
    assert running == 0xC and stopped == 0
