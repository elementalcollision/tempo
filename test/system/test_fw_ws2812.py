"""RTL and gate-level sign-off of fw/examples/ws2812.s, the WS2812B-V5 / V6, WS2812 and SK6812 (RGB) LED driver, thread 0, DIN on
pin 10 (uo_out[2]), against the independent datasheet receiver of tempo_tb/models/ws2812.py (the printed timing windows of seven
datasheet variants; a passive observer: pad edges in, verdict out; written from the datasheets, not from the firmware), with the
real host port (SpiHost) feeding the LED words through H2C, STATUS, HALTCODE and the CSR copy of the firmware's registers.

The ISS proof (test/tempo_tb/tests/test_ws2812_iss.py) carries the sweeps, the TIME-wrap and long-silence cases, the abort/restart
aiming and the 85-mutant kill matrix; this module is the gate: the contract numbers of the firmware header on the real RTL
(Verilator and Icarus), and on the v0.3-signoff netlist (Icarus, TEMPO_GL_NETLIST), with the feed boundary, the abort and (Icarus RTL)
the TIME wrap and a few silences repeated once on the RTL.  RTL numbers equal the ISS numbers exactly where the ISS measures the same
thing; anything measured from a CTRL write or a CS_n edge carries the host port's SPI timing (SpiHost, 8 clocks per SCK period) and is
asserted with the slack stated at the test, or, where it is exact (the feed boundary, the abort aim), from the call-to-CS_n time that
the test measures.

Bench rules: one boot per test and a chip reset per session (clock, PinBus and host survive); the pin log is cleared after the
program is loaded and IRQ_MASK = 0x200 ("any thread halted") is set, so the IRQ pad (pin 9) rising marks HALT to the cycle; the
host watches the DIN pad (pin 10), the IRQ pad, the host port's CS_n (pin 17, to time a PUSH) and the other dedicated outputs
(pins 11..15, to see that nothing else moves, unless a test says so).  Every frame is judged by the model from the pad edges with
`end` = the IRQ cycle: "latched by the time the thread halted".

  test_fw_ws2812_reference    3 words queued before the run: pixels, the five pulse widths (360 / 640 / 920 / 640 ns, bit 1280 ns)
                              exact, every rise-to-rise 64 cycles, the seven datasheet variants' verdicts, first rise 60..90
                              cycles after the CTRL write, IRQ - last fall 16050, HALTCODE, STATUS, r5; the 144 pad edges equal
                              the ISS's
  test_fw_ws2812_stream       CTRL.run first, H2C empty, then a host that polls H2C_FREE and tops the FIFO up: one latched frame
                              of seeded random words, no cut, no H2C overflow
  test_fw_ws2812_limits       the first word has no deadline; the feed boundary to the cycle (the PUSH that leaves the word 37 cycles
                              ahead of its pulse is sent, one cycle later is cut); a late LED is cut: HALT 1, r5 = LEDs sent, latched
  test_fw_ws2812_words        the word format on the wire (24 one-hot words, bits 31:24 ignored, 0xFFFFFFFE / white / black are
                              LEDs); an empty frame is no edge and 16074 cycles
  test_fw_ws2812_restart      a bare CTRL.run starts the next frame (four frames in one session, incl. an empty one), also after a
                              cut frame; CTRL.rst0 in a pulse leaves the pad high and the restart drives it low at once
  test_fw_ws2812_host_traffic short READ_MEM / STATUS / CSR reads in a tight loop through an 8-LED stream: exact, late0 clear,
                              POUT never holds a bit but pin 10's
  test_fw_ws2812_overflow     5 words + terminator into an empty H2C: the 5th is dropped (STATUS.h2c_ovf), the thread sends 4 LEDs
                              and waits with the pad low; a later terminator halts it with code 0
  test_fw_ws2812_neighbour    thread 1 running a pin / memory / timed-write loop does not disturb the frame and is not disturbed
  test_fw_ws2812_legacy_build the second build (.equ T1H, 39 and .equ PER, 63): the legacy WS2812B sheets' verdicts, widths
                              360 / 780 / 900 / 480
  test_fw_ws2812_time_wrap    Icarus RTL only (white box: the TIME counter is deposited): TIME wrapping at five places in a frame
                              leaves the 144 pad edges and HALT unchanged; a host silence of 2^31 - 1500 / 2^31 + 100 / 2^32 - 100 /
                              2^32 - 5000 cycles is a cut (HALT 1, r5 = 1) and never a wedge

The feed boundary is asserted to the cycle on the real host port: a single-word PUSH makes its word visible PUSH_VISIBLE = 4 cycles
before its CS_n rise, so the word of the PUSH whose CS_n rises at x = cs - R0 <= 1503 = LED + 4 - FEED reaches H2C 37 cycles
(FEED) or more before LED 1's first rise and is sent, and x = 1504 is cut: the ISS boundary of test_ws2812_iss (W07), edge for edge.
The delay that puts the CS_n rise on 1503 is found in the test (the host port's call-to-CS_n time is a constant of SpiHost).

Not asserted on RTL (ISS-only): the sweeps (S01..S13), the 85-mutant kill matrix, the legacy boundary and the alias band of exactly
SPAN silences (test_ws2812_iss W12).  The TIME wrap and silence cases need the TIME counter, which Verilator (testbench ports only
are public) and the gate-level netlist (other names) do not give: test_fw_ws2812_time_wrap is skipped there.

Gate level (TEMPO_GL_NETLIST): the program loads over SPI and force_flops runs before reset, as in test_fw_lin; the streams
(stream, words, host_traffic) and the long waits (limits (a), overflow) are shortened, about 2000 cycles/s there.

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_ws2812
"""
from __future__ import annotations

import os
import pathlib
import random
import re
import sys
from functools import lru_cache

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                       # noqa: E402
from tools.tempo import iss                               # noqa: E402
from tempo_tb import CSR, PinBus, SpiHost                 # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models import ws2812 as W                   # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=30, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
GL = bool(GL_NETLIST)
# the TIME counter is deposited by hierarchical name: only Icarus RTL gives access (Verilator publishes the testbench ports only)
ICARUS_RTL = (not GL) and str(getattr(cocotb, "SIM_NAME", "")).lower().startswith("icarus")

# ---- the firmware's pins and numbers (fw/examples/ws2812.s header), duplicated here on purpose ----
PIN, IRQ, CSN = 10, 9, 17            # DIN (uo_out[2]), IRQ pad (uo_out[1]), the host port's CS_n (ui_in[1])
SENT = 0xFFFFFFFF                    # the frame terminator
PER = 64                             # cycles per bit, default build
LED = 24 * PER                       # cycles per LED
HALT_LOW = {0: 16050, 1: 16036}      # IRQ - last fall by the last bit, timely terminator, default build
EMPTY_HALT = (16070, 16100)          # IRQ - CTRL write of an empty frame (measured 16074)
FEED = 37                            # a word must be in H2C this many cycles before the pad rises for its first bit (ISS W07)
PUSH_VISIBLE = 4                     # a single-word PUSH is in H2C this many cycles before its CS_n rise
FEED_EDGE_X = LED + PUSH_VISIBLE - FEED     # 1503: cs - R0 of the last single-word PUSH for LED 1 that is sent on its grid
PUBLISHED_NS = dict(T0H=360, T1H=640, T0L=920, T1L=640, TCYC=1280)
LEGACY_EQUS = dict(T1H=39, PER=63)
LEGACY_NS = dict(T0H=360, T1H=780, T0L=900, T1L=480, TCYC=1260)
LEGACY_HALT_LOW = {0: 16049, 1: 16028}
A, B, C = 0x5A5A5A, 0xA5A5A5, 0x0F0F0F
D, E = 0x445566, 0xDDEEFF
MARGIN_NS = 20                       # the policy: every printed window with >= 1 clock to spare
# The other dedicated outputs, watched in every session so that "only pins 9 and 10 moved" can fail: a stray bit in a pad mask
# shows up there (the uio pins have no output enable without PINCFG, which the firmware never writes).
STRAY = (11, 12, 13, 14, 15)

# status bits (HOST.md section 2)
ST_HALTED0, ST_RUN0 = 1 << 0, 1 << 2
ST_H2C = 0x70
ST_OVF, ST_ILLEGAL, ST_LATE0 = 1 << 11, 1 << 12, 1 << 13

CLAIMED_DEFAULT = ("WS2812", "WS2812B-V5", "WS2812B-V6", "SK6812")
CLAIMED_LEGACY = ("WS2812", "WS2812B", "WS2812B-S7", "SK6812")
KINDS_DEFAULT = {"WS2812": [], "WS2812B": ["HIGH_GAP"], "WS2812B-S7": ["HIGH_GAP"], "WS2812B-2017": ["HIGH_GAP"],
                 "WS2812B-V5": [], "WS2812B-V6": [], "SK6812": []}
KINDS_LEGACY = {"WS2812": [], "WS2812B": [], "WS2812B-S7": [], "WS2812B-2017": ["LOW_ABOVE"],
                "WS2812B-V5": ["LOW_BELOW"], "WS2812B-V6": ["LOW_BELOW"], "SK6812": []}
VARIANT_KEYS = tuple(KINDS_DEFAULT)

# thread 1's program of the neighbour test: a memory round trip, a pad pulse with SETP / CLRP, a timed pulse with SETPT / CLRPT
P1 = """
t1:   li r1, 0x1234
loop: sw r1, [r0 + 0xF00]
      lw r2, [r0 + 0xF00]
      setp 0x0800
      clrp 0x0800
      rdtime r3
      addi r3, r3, 40
      setpt r3, 0x1000
      addi r3, r3, 10
      clrpt r3, 0x1000
      b loop
"""


# ---------------------------------------------------------------------------
# Firmware images
# ---------------------------------------------------------------------------

def fw_words():
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / "ws2812.s"))


def fw_patched(equs):
    text = (ROOT / "fw" / "examples" / "ws2812.s").read_text()
    for k, v in equs.items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1
    return tasm.assemble(text, include_base=ROOT, source_name="ws2812.s")


# ---------------------------------------------------------------------------
# Bench
# ---------------------------------------------------------------------------

async def boot(dut):
    """test_fw_lin.py's boot(): clock, reset, PinBus, SpiHost with the backdoor memory (SPI at gate level)."""
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:                       # gate level: give every flop a value before reset does
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return pins, host


def irq_cycle(pins):
    """The cycle of the first rising edge of the IRQ pad in the log, None if there is none."""
    return next((c for (c, p, lv) in pins.events if p == IRQ and lv == 1), None)


def cs_rises(pins):
    """Cycles at which the host port's CS_n rose: the end of a host transaction (a PUSHed word is visible 4 cycles earlier)."""
    return [c for (c, p, lv) in pins.events if p == CSN and lv == 1]


class Wire:
    """The pad log of one frame (or several) as the strip sees it: the edges of pin 10 from `t_start` on, the IRQ cycle as the end
    of the observation."""

    def __init__(self, pins, t_start=0):
        self.t_start = t_start
        self.edges = W.edges_from_events(pins.events, PIN)
        self.irq = irq_cycle(pins)
        first = next((i for i, (_c, lv) in enumerate(self.edges) if lv == 1), None)
        act = self.edges[first:] if first is not None else []
        self.rises = [c for c, lv in act if lv == 1]
        self.falls = [c for c, lv in act if lv == 0]
        self.rel = [(c - act[0][0], lv) for c, lv in act]          # edges relative to the first rise

    def decode(self, key):
        assert self.irq is not None, "no IRQ edge: the thread did not halt"
        return W.decode(self.edges, W.VARIANTS[key], end=self.irq, t_start=self.t_start)

    def gaps(self):
        return [b - a for a, b in zip(self.rises, self.rises[1:])]

    def last_low(self):
        """IRQ - last fall: how long the line has been low at HALT."""
        return self.irq - self.falls[-1]


class Bench:
    def __init__(self, dut):
        self.dut = dut
        self.pins = self.host = None

    async def reset(self):
        dut = self.dut
        if self.pins is None:
            self.pins, self.host = await boot(dut)
            return
        await ClockCycles(dut.clk, 1)
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 10)

    async def session(self, words=None, preload=(), watch=()):
        """A chip reset, the firmware loaded, IRQ_MASK = any thread halted, the pad log cleared, `preload` pushed into H2C.
        The caller starts thread 0 (host.run)."""
        await self.reset()
        host, pins = self.host, self.pins
        await host.load_program(words if words is not None else fw_words())
        await host.write_csr(CSR.IRQ_MASK, 0x200)
        pins.watch(PIN, IRQ, CSN, *STRAY, *watch)
        await ClockCycles(self.dut.clk, 2)           # the baseline events of newly watched pins
        pins.clear_events()
        self.allowed = {PIN, IRQ, CSN, *watch}
        if preload:
            await host.push(list(preload))

    async def wait_halt(self, limit=300000):
        """Poll the pad log every 50 cycles for the IRQ rise (HALT), then 20 more cycles; the IRQ cycle.  Bounded."""
        for _ in range(limit // 50):
            await ClockCycles(self.dut.clk, 50)
            if irq_cycle(self.pins) is not None:
                break
        else:
            raise AssertionError(f"no IRQ edge (HALT) within {limit} cycles")
        await ClockCycles(self.dut.clk, 20)
        return irq_cycle(self.pins)

    async def stream(self, words, bound=400):
        """The polling host of HOST.md: whenever H2C has room, push as many of the words as fit.  Returns the poll count."""
        left = list(words)
        polls = 0
        while left:
            polls += 1
            assert polls <= bound, f"{len(left)} words still unsent after {bound} polls (the thread does not consume)"
            free = (await self.host.read_csr(CSR.H2C_FREE)) & 7
            if free:
                k = min(free, len(left))
                await self.host.push(left[:k])
                del left[:k]
        return polls

    async def push_cs(self, words):
        """host.push(words); the cycle at which its CS_n rose."""
        n = len(cs_rises(self.pins))
        await self.host.push(words)
        rises = cs_rises(self.pins)
        assert len(rises) == n + 1, rises
        return rises[-1]

    async def code(self):
        return await self.host.haltcode(0)

    async def r5(self):
        """LEDs scheduled (CSR T0_R0 + 5; DEBUG_REGS = 1 in the shipped RTL), valid after the halt."""
        return await self.host.read_csr(CSR.T0_R0 + 5)

    async def quiet(self, st=None, pout_ok=0):
        """The end of every session: STATUS.late0 and illegal clear, only the expected pins ever moved, and POUT holds no bit
        but `pout_ok` (a pad left high, or a stray mask bit stuck set, shows there).  Returns STATUS."""
        if st is None:
            st = await self.host.status()
        assert st & ST_LATE0 == 0, f"STATUS.late0 set: {st:#x}"
        assert st & ST_ILLEGAL == 0, f"STATUS.illegal set: {st:#x}"
        moved = {p for (_c, p, _lv) in self.pins.events}
        assert moved <= self.allowed, sorted(moved - self.allowed)
        pout = await self.host.read_csr(CSR.POUT)
        assert pout & ~pout_ok == 0, f"POUT {pout:#06x} holds bits outside {pout_ok:#06x}"
        return st


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_frames(w, pixels, *, claimed=CLAIMED_DEFAULT, frames=1, label="", latched=True):
    """Under every claimed variant: no violation, `frames` latched frames, exactly these pixels.  `latched=False` leaves the
    latch out (a deposited TIME makes the firmware wait less pad time than it believes)."""
    for v in claimed:
        r = w.decode(v)
        try:
            r.require_clean()
        except AssertionError as e:
            raise AssertionError(f"{label} {v}: {e}") from None
        assert len(r.frames) == frames, (label, v, [(len(f.bits), f.partial, f.latched) for f in r.frames])
        assert not latched or all(f.latched for f in r.frames), (label, v, "frame not latched at HALT")
        assert r.pixels() == pixels, (label, v, [hex(x) if x is not None else None for x in r.pixels()],
                                      [hex(x) for x in pixels])


def check_kinds(w, table, label=""):
    for v in VARIANT_KEYS:
        got = w.decode(v).kinds()
        assert got == table[v], (label, v, got, table[v])


def check_widths(w, key, ns):
    """Every pulse width of the frame at its published value: min == max."""
    r = w.decode(key)
    for p, want in ns.items():
        assert p in r.stats, (key, p, "no data")
        lo, hi, n = r.stats[p]
        assert lo == hi == want, (key, p, r.stats[p], want)
    return r


def check_margins(w, claimed):
    for v in claimed:
        r = w.decode(v)
        for p in W.PARAMS:
            m = r.margin(p)
            assert m is None or m >= MARGIN_NS, (v, p, m)


def check_grid(w, n_leds, per=PER):
    """n_leds * 24 bits, every rise-to-rise one bit period, across the LED boundaries too."""
    assert len(w.rises) == 24 * n_leds, len(w.rises)
    assert len(w.falls) == 24 * n_leds
    bad = [g for g in w.gaps() if g != per]
    assert not bad, (per, sorted(set(bad)))


@lru_cache(maxsize=None)
def _iss_edges(words, pushes):
    """The pin-10 edges of the same firmware on the cycle-exact ISS, relative to the first rise (a solo run, thread 1 idle)."""
    m = iss.Machine()
    m.load_words(list(words))
    m.align_start(1000)
    m.write_csr(0x0C, 0x200)
    for x in pushes:
        assert m.push(x)
    m.threads[0].run = True
    n = 0
    while not m.threads[0].halted and n < 200000:
        m.step_cycle()
        n += 1
    assert m.threads[0].halted, "ISS: the thread did not halt"
    ev = W.edges_from_pin_log(m.pin_log, PIN)
    first = next(i for i, (_t, lv) in enumerate(ev) if lv == 1)
    return tuple((t - ev[first][0], lv) for t, lv in ev[first:])


def iss_edges(words, pushes):
    return list(_iss_edges(tuple(words), tuple(pushes)))


# ---------------------------------------------------------------------------
# Reference frame
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_reference(dut):
    """Three LEDs and the terminator queued before CTRL.run: the frame the strip receives, judged by the datasheet model."""
    b = Bench(dut)
    words = [0x804020, 0x0F0F0F, 0x123456]
    await b.session(preload=words + [SENT])
    await b.host.run((0,))
    t_run = b.pins.cycle
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, words, label="reference")
    r = check_widths(w, "WS2812B-V6", PUBLISHED_NS)
    check_widths(w, "SK6812", PUBLISHED_NS)
    check_grid(w, 3)
    check_kinds(w, KINDS_DEFAULT, "reference")
    check_margins(w, CLAIMED_DEFAULT)
    assert 60 <= w.rises[0] - t_run <= 90, w.rises[0] - t_run
    assert w.last_low() == HALT_LOW[0], w.last_low()                  # the last bit of 0x123456 is a 0
    assert len(w.rel) == 144
    # the RTL pad edges are the ISS's, edge for edge
    assert w.rel == iss_edges(fw_words(), words + [SENT])
    assert await b.code() == 0
    st = await b.host.status()
    assert st & ST_HALTED0 and st & ST_H2C == 0 and st & ST_OVF == 0, hex(st)
    assert await b.r5() == 3
    await b.quiet(st)
    assert {p for (_c, p, _lv) in b.pins.events} == {IRQ, PIN, CSN}
    dut._log.info(f"reference RTL ok: first rise {w.rises[0] - t_run} cycles after the CTRL write, IRQ - last fall {w.last_low()}, "
                  f"margins V6 {[r.margin(p) for p in W.PARAMS]}")


# ---------------------------------------------------------------------------
# Streaming host
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_stream(dut):
    """The natural host order: CTRL.run first with H2C empty, then a polling host streams seeded random words and the
    terminator.  One latched frame, the words in order, no cut, no dropped word."""
    n = 6 if GL else 12
    rnd = random.Random(7)
    words = [rnd.getrandbits(24) for _ in range(n)]
    b = Bench(dut)
    await b.session()
    await b.host.run((0,))
    polls = await b.stream(words + [SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, words, label="stream")
    check_grid(w, n)
    check_kinds(w, KINDS_DEFAULT, "stream")
    check_widths(w, "WS2812B-V6", PUBLISHED_NS)
    assert await b.code() == 0
    st = await b.host.status()                       # the polling loop reads H2C_FREE, which does not clear h2c_ovf
    assert st & ST_OVF == 0, hex(st)
    assert await b.r5() == n
    await b.quiet(st)
    dut._log.info(f"stream: {n} LEDs, {polls} polls, no cut")


# ---------------------------------------------------------------------------
# Limits: first word, feed boundary, late LED
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_limits(dut):
    """(a) the first word has no deadline; (b) the feed boundary to the cycle (x = 1503 sent, 1504 cut); (c) a late LED is cut,
    not mis-timed."""
    b = Bench(dut)
    # (a) the thread starts, blocks in POP; the word arrives long after: the first rise follows it by about 67 cycles (the CS_n rise
    # is 4 cycles after the word is visible)
    await b.session()
    await b.host.run((0,))
    await ClockCycles(dut.clk, 5000 if GL else 20000)
    cs = await b.push_cs([A])
    await b.host.push([SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    assert 55 <= w.rises[0] - cs <= 75, w.rises[0] - cs
    check_frames(w, [A], label="first word")
    assert await b.code() == 0
    assert w.last_low() == HALT_LOW[0]
    first_gap = w.rises[0] - cs
    await b.quiet()

    # (b) the feed boundary (k = 1): LED 1's word is sent iff it is in H2C >= FEED cycles before its first rise.  A single-word PUSH
    # makes its word visible PUSH_VISIBLE cycles before the CS_n rise, so with x = cs - R0 the word is e = LED + 4 - x cycles ahead:
    # sent iff x <= 1503, cut from 1504 -- the ISS boundary 37 | 36 (W07), to the cycle.  Every probe is judged by that rule from its
    # own measured x; the delay d that puts x on 1503 is looked for (x = d + 259 with SpiHost's call-to-CS_n time, a constant).
    async def feed_probe(d):
        await b.session(preload=[A])
        await b.host.run((0,))
        await ClockCycles(dut.clk, d)
        cs = await b.push_cs([B])
        await b.host.push([SENT])
        await b.wait_halt()
        w = Wire(b.pins)
        x = cs - w.rises[0]
        e = LED + PUSH_VISIBLE - x                                            # cycles the word was in H2C before R1
        if e >= FEED:
            check_frames(w, [A, B], label=f"feed d={d} x={x}")
            check_grid(w, 2)
            assert len(w.rises) == 48 and await b.code() == 0, (d, x)
            assert w.last_low() == HALT_LOW[1]                                # B ends in a 1
        else:
            check_frames(w, [A], label=f"cut d={d} x={x}")
            assert len(w.rises) == 24 and await b.code() == 1, (d, x)
            assert await b.r5() == 1
            assert w.last_low() == HALT_LOW[0]                                # 16050: the wait runs to the cursor + LATCH
        st = await b.host.status()
        assert st & ST_H2C == 0, hex(st)
        await b.quiet(st)
        return x

    d = FEED_EDGE_X - 259
    for _ in range(3):
        x_in = await feed_probe(d)
        if x_in == FEED_EDGE_X:
            break
        d += FEED_EDGE_X - x_in
    assert x_in == FEED_EDGE_X, f"no delay puts the CS_n rise on {FEED_EDGE_X}: d = {d} gives {x_in}"
    x_out = await feed_probe(d + 1)
    assert x_out == FEED_EDGE_X + 1, (d + 1, x_out)
    zones = [(d, x_in, "sent"), (d + 1, x_out, "cut")]

    # (c) a late LED: LED 0 is sent, LED 1's word comes 2500 cycles after the run (R1 is about 1612): cut, the rest consumed
    await b.session(preload=[A])
    await b.host.run((0,))
    await ClockCycles(dut.clk, 2500)
    await b.host.push([B, C, SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, [A], label="late LED")
    check_grid(w, 1)
    assert await b.code() == 1
    assert await b.r5() == 1
    assert w.last_low() == HALT_LOW[0], w.last_low()
    st = await b.host.status()
    assert st & ST_H2C == 0 and st & ST_HALTED0, hex(st)
    await b.quiet(st)
    dut._log.info(f"limits: first word free (first rise {first_gap} after the CS_n rise); feed boundary (delay, cs - R0, outcome) "
                  f"{zones} = the ISS's 37 | 36; late LED cut with code 1, r5 1")


# ---------------------------------------------------------------------------
# Word format
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_words(dut):
    """The word on the wire: bit i of the word is wire position i (one-hot words), bits 31:24 are ignored, only the exact word
    0xFFFFFFFF ends a frame (0xFFFFFFFE, white 0x00FFFFFF and black are LEDs); then an empty frame."""
    fmt = [0xAB123456, 0x01FFFFFF, 0xFFFFFFFE, 0x80000000, 0x00FFFFFF, 0x00000000]
    onehot = [1 << k for k in range(23, 15 if GL else -1, -1)]
    words = onehot + fmt
    want = [x & 0xFFFFFF for x in words]
    assert SENT not in words
    b = Bench(dut)
    await b.session()
    await b.host.run((0,))
    polls = await b.stream(words + [SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, want, label="words")
    check_grid(w, len(words))
    assert await b.code() == 0
    assert await b.r5() == len(words)
    st = await b.host.status()
    assert st & ST_OVF == 0, hex(st)
    await b.quiet(st)
    # an empty frame: the terminator first is no edge at all, only the latch wait
    await b.session(preload=[SENT])
    await b.host.run((0,))
    t_run = b.pins.cycle
    await b.wait_halt()
    w = Wire(b.pins)
    assert w.edges == [], w.edges
    assert EMPTY_HALT[0] <= w.irq - t_run <= EMPTY_HALT[1], w.irq - t_run
    assert await b.code() == 0
    assert await b.r5() == 0
    await b.quiet()
    dut._log.info(f"words: {len(words)} LEDs in {polls} polls; empty frame: HALT {w.irq - t_run} cycles after the CTRL write")


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_restart(dut):
    """HALT leaves the PC on `b start`: pushing the next frame and a bare CTRL.run sends it, whatever the last frame was; a
    CTRL.rst0 in a pulse leaves the pad high (the ISS's W14 fact, on the RTL) and the restart's first instruction drops it."""
    b = Bench(dut)
    # (a) four frames in one session: 1, 2, 0 and 1 LEDs
    await b.session(preload=[A, SENT])
    await b.host.run((0,))
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, [A], label="frame 1")
    assert await b.code() == 0 and await b.r5() == 1
    await b.quiet()
    for leds, r5 in (([B, C], 2), ([], 0), ([C], 1)):
        await b.host.push(leds + [SENT])
        b.pins.clear_events()
        t0 = b.pins.cycle
        await b.host.run((0,))
        t_run = b.pins.cycle
        await b.wait_halt()
        w = Wire(b.pins, t_start=t0)
        check_frames(w, leds, label=f"restart {leds}", frames=1 if leds else 0)
        assert (await b.code(), await b.r5()) == (0, r5), (leds, r5)
        if leds:
            check_grid(w, len(leds))
            assert 60 <= w.rises[0] - t_run <= 90, w.rises[0] - t_run      # not ~2000 cycles of stray NOPs after the write
        else:
            assert w.edges == []
        await b.quiet()
    # (b) after a cut frame: the cut flag is cleared by the restart
    await b.session(preload=[A])
    await b.host.run((0,))
    await ClockCycles(dut.clk, 2500)
    await b.host.push([B, SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, [A], label="cut frame")
    assert (await b.code(), await b.r5()) == (1, 1)
    await b.quiet()
    await b.host.push([C, SENT])
    b.pins.clear_events()
    t0 = b.pins.cycle
    await b.host.run((0,))
    t_run = b.pins.cycle
    await b.wait_halt()
    w = Wire(b.pins, t_start=t0)
    check_frames(w, [C], label="after the cut")
    assert 60 <= w.rises[0] - t_run <= 90, w.rises[0] - t_run
    assert (await b.code(), await b.r5()) == (0, 1)
    await b.quiet()

    # (c) CTRL.rst0 in a pulse: a thread reset flushes the timed FIFO but not POUT, so the pad stays high (NOTES-tio.md S9); the
    # restart (a bare CTRL.run) drives it low with its first instruction, CLRP.  A line of 1s (32 cycles high, 32 low) and a
    # CTRL.rst0 whose CS_n rise is aimed at the middle of a high, from the measured call-to-CS_n time of the CTRL.run write.
    await b.session(preload=[0xFFFFFF, SENT])
    t_call = b.pins.cycle
    await b.host.run((0,))
    txn = cs_rises(b.pins)[-1] - t_call
    for _ in range(2000):
        await ClockCycles(dut.clk, 1)
        if b.pins.resolved(PIN):
            break
    assert b.pins.resolved(PIN), "the pad never rose"
    t_rise = b.pins.cycle
    m = 1
    while t_rise + 64 * m + 16 - txn < b.pins.cycle + 2:
        m += 1
    await ClockCycles(dut.clk, t_rise + 64 * m + 16 - txn - b.pins.cycle)
    await b.host.write_csr(CSR.CTRL, 1 << 8)                                    # CTRL.rst0
    cs_rst = cs_rises(b.pins)[-1]
    assert cs_rst - (t_rise + 64 * m) == 16, cs_rst - (t_rise + 64 * m)         # the aim: 16 cycles into the high
    assert b.pins.resolved(PIN) == 1
    await ClockCycles(dut.clk, 100)
    assert b.pins.resolved(PIN) == 1, "the pad fell after CTRL.rst0: the timed FIFO was not flushed"
    assert [c for (c, p, lv) in b.pins.events if p == PIN and c > cs_rst] == [], "pin 10 moved after CTRL.rst0"
    assert await b.host.read_csr(CSR.POUT) == 0x400                             # POUT still holds the pad bit
    st = await b.host.status()
    assert st & ST_RUN0 == 0 and st & ST_HALTED0 == 0, hex(st)                  # reset: not running, not halted
    await b.host.run((0,))                                                      # the restart; the terminator is still in H2C
    cs_go = cs_rises(b.pins)[-1]
    fall = next((c for (c, p, lv) in b.pins.events if p == PIN and lv == 0 and c > cs_rst), None)
    assert fall is not None and fall - cs_go <= 8, (fall, cs_go)                # CLRP: the pad is low within 8 cycles of the write
    await ClockCycles(dut.clk, 100)
    assert b.pins.resolved(PIN) == 0 and await b.host.read_csr(CSR.POUT) == 0
    if not GL:                                                                  # an empty frame: the wait, then HALT 0 with r5 = 0
        await b.wait_halt()
        assert (await b.code(), await b.r5()) == (0, 0)
        assert [c for (c, p, lv) in b.pins.events if p == PIN and c > fall] == []
    await b.quiet()
    dut._log.info(f"abort: rst0 CS_n rise 16 cycles into a pulse, pad held high with POUT 0x400, the restart's CLRP fell the pad "
                  f"{fall - cs_go:+d} cycles from its CS_n rise")


# ---------------------------------------------------------------------------
# Host traffic
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_host_traffic(dut):
    """Host-port traffic through a whole frame.  A polling host runs short READ_MEM (one word), STATUS and CSR reads (TIME, POUT three
    times, H2C_FREE) back to back through an 8-LED stream (4 at gate level): they steal thread slots (ISA.md 1.3), yet the pulses stay
    exact, no word is dropped, STATUS.late0 stays clear, and POUT holds no bit but pin 10's at any sample (a stray pad-mask bit
    would show there while a pulse is up).  How much slack LEAD = 32 leaves over what the first SETPT needs is a matter of the
    ISS (W20); the RTL's slot steals (one per 16 requesting cycles) are exercised here, not swept."""
    n = 4 if GL else 8
    rnd = random.Random(11)
    words = [rnd.getrandbits(24) for _ in range(n)]
    b = Bench(dut)
    await b.session(preload=words[:3])
    await b.host.run((0,))
    left = words[3:] + [SENT]
    bad = pout_seen = rounds = reads = 0
    while irq_cycle(b.pins) is None:
        rounds += 1
        assert rounds <= 400, f"no IRQ edge (HALT) in 400 rounds of host traffic, {len(left)} words unsent"
        pout_seen |= await b.host.read_csr(CSR.POUT)
        await b.host.read_mem(0, 1)
        pout_seen |= await b.host.read_csr(CSR.POUT)
        bad |= (await b.host.status()) & (ST_LATE0 | ST_ILLEGAL)
        await b.host.read_csr(CSR.TIME)
        pout_seen |= await b.host.read_csr(CSR.POUT)
        free = (await b.host.read_csr(CSR.H2C_FREE)) & 7
        reads += 7
        if free and left:
            k = min(free, len(left))
            await b.host.push(left[:k])
            del left[:k]
        await ClockCycles(dut.clk, 1 + 3 * (rounds % 5))            # a little jitter, so that the samples do not lock to the pad
    await ClockCycles(dut.clk, 20)
    assert not left, f"{len(left)} words never pushed"
    assert bad == 0, hex(bad)
    assert pout_seen & 0x400, "POUT was never sampled with the pad high: the stray-bit check saw nothing"
    assert pout_seen & ~0x400 == 0, f"POUT sampled with bits outside pin 10: {pout_seen:#06x}"
    w = Wire(b.pins)
    check_frames(w, words, label="traffic")
    check_widths(w, "WS2812B-V6", PUBLISHED_NS)
    check_widths(w, "SK6812", PUBLISHED_NS)
    check_grid(w, n)
    check_kinds(w, KINDS_DEFAULT, "traffic")
    assert await b.code() == 0 and await b.r5() == n
    st = await b.host.status()
    assert st & ST_OVF == 0, hex(st)
    await b.quiet(st)
    dut._log.info(f"host traffic: {rounds} rounds ({reads} reads) through {n} LEDs, exact, late0 clear, POUT sampled {pout_seen:#x}")


# ---------------------------------------------------------------------------
# H2C overflow
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_overflow(dut):
    """HOST.md: a PUSH to a full H2C drops the word (only the sticky STATUS.h2c_ovf shows it).  Five words and the terminator in
    one PUSH into an empty FIFO: the first four are kept, the fifth and the terminator are dropped; the thread sends four LEDs and
    waits in POP with the pad low, not halted; a later terminator halts it (code 0, r5 = 4) with the frame latched."""
    words = [0x112233, 0x445566, 0x778899, 0xAABBCC, 0xDDEEFF]
    b = Bench(dut)
    await b.session()
    await b.host.push(words + [SENT])
    st1 = await b.host.status()
    assert (st1 & ST_H2C) >> 4 == 4 and st1 & ST_OVF, hex(st1)
    st2 = await b.host.status()
    assert st2 & ST_OVF == 0, hex(st2)                   # sticky until read
    await b.host.run((0,))
    wait = 24000 if GL else 60000                              # the latch wait of 4 LEDs ends 22214 cycles after the run
    await ClockCycles(dut.clk, wait)
    assert irq_cycle(b.pins) is None, "the thread halted without its terminator"
    st = await b.host.status()
    assert st & ST_HALTED0 == 0 and st & ST_RUN0, hex(st)
    assert b.pins.resolved(PIN) == 0
    cs = await b.push_cs([SENT])
    await b.wait_halt()
    w = Wire(b.pins)
    check_frames(w, words[:4], label="overflow")
    check_grid(w, 4)
    assert await b.code() == 0
    assert await b.r5() == 4
    # the word is visible 4 cycles before the CS_n rise; the latch wait was long over, so HALT follows the arrival by 20 cycles,
    # or 19 when the arrival falls on the other parity of the thread's 2-cycle slot grid (the ISS gives exactly these two)
    assert w.irq - (cs - 4) in (19, 20), w.irq - (cs - 4)
    await b.quiet()
    dut._log.info(f"overflow: 4 of 5 words kept, thread waiting with the pad low for {wait} cycles, then HALT {w.irq - (cs - 4)} "
                  f"cycles after the late terminator arrived")


# ---------------------------------------------------------------------------
# Neighbour thread
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_neighbour(dut):
    """Thread 1 runs a loop of memory accesses, SETP / CLRP and timed pulses on pins 11 and 12 next to the frame: the pin-10
    edge list is the solo ISS's, to the cycle, and LATE stays clear."""
    words = [A, B, C]
    p1 = tasm.assemble(P1, include_base=ROOT, source_name="p1.s")
    b = Bench(dut)
    await b.session(preload=words + [SENT], watch=(11, 12))
    await b.host.preload_mem(0x800, p1)
    await b.host.set_pc1(0x200)
    await b.host.run((0, 1))
    await b.wait_halt()
    w = Wire(b.pins)
    moved = {p for (_c, p, _lv) in b.pins.events} - {CSN}
    assert moved == {PIN, IRQ, 11, 12}, sorted(moved)
    check_frames(w, words, label="neighbour")
    check_kinds(w, KINDS_DEFAULT, "neighbour")
    check_widths(w, "WS2812B-V6", PUBLISHED_NS)
    check_grid(w, 3)
    assert w.rel == iss_edges(fw_words(), words + [SENT])
    assert await b.code() == 0
    await b.quiet(pout_ok=0x1800)                                  # thread 1 owns POUT[12:11]


# ---------------------------------------------------------------------------
# Legacy build
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_ws2812_legacy_build(dut):
    """The documented second build for the legacy WS2812B sheets (.equ T1H, 39 and .equ PER, 63): 360 / 780 ns highs, 900 / 480 ns lows,
    1260 ns bit.  Meets WS2812, WS2812B, the 0.35 / 0.9 table and SK6812, not V5 / V6 and not the 2017 table."""
    words = [0x0F0F0F, 0xF0F0F0, 0x000001]
    b = Bench(dut)
    await b.session(words=fw_patched(LEGACY_EQUS), preload=words + [SENT])
    await b.host.run((0,))
    await b.wait_halt()
    w = Wire(b.pins)
    check_kinds(w, KINDS_LEGACY, "legacy")
    check_widths(w, "WS2812B", LEGACY_NS)
    check_widths(w, "SK6812", LEGACY_NS)
    check_grid(w, 3, per=63)
    assert w.last_low() == LEGACY_HALT_LOW[1], w.last_low()                  # the last bit of 0x000001 is a 1
    check_frames(w, words, claimed=CLAIMED_LEGACY, label="legacy")
    check_margins(w, CLAIMED_LEGACY)
    assert await b.code() == 0
    assert await b.r5() == 3
    await b.quiet()


# ---------------------------------------------------------------------------
# TIME wrap and long silence (Icarus RTL only)
# ---------------------------------------------------------------------------

@cocotb.test(skip=not ICARUS_RTL, **TIMEOUT)
async def test_fw_ws2812_time_wrap(dut):
    """White box, Icarus RTL only (the TIME counter, u_tio.time_q, is deposited; Verilator publishes only the testbench ports and the
    netlist has other names).  (a) TIME wraps 907 .. 1807 cycles after CTRL.run, LED 1's first deadline being at about 1609:
    the 144 pad edges and the HALT time equal the run without a wrap (the ISS's W10).  (b) a host silence of J cycles while the CPU
    waits for LED 1's word, J = 2^31 - 1500 (the cursor is still a legal past), 2^31 + 100, 2^32 - 100 and 2^32 - 5000 (TIME has
    gone back: the cursor lies 4000 cycles ahead and is not waited for): the late LED is cut (HALT 1, r5 = 1, one LED) and HALT
    follows the word within the ISS's bounds, 40 and 16100 cycles, never a wedge (the ISS's W11).  A mutant that compares TIME as
    an absolute number, or keeps a stale cursor, or accepts a window of 32000 cycles fails (a) or (b) on the ISS and here; the exact
    width of the alias band (SPAN = 128, W12) is ISS-only."""
    tq = dut.user_project.u_top.u_tio.time_q
    words = [A, B, C]
    b = Bench(dut)
    await b.session(preload=words + [SENT])
    await b.host.run((0,))
    await b.wait_halt()
    ref = Wire(b.pins)
    check_frames(ref, words, label="no wrap")
    ref_irq = ref.irq - ref.rises[0]
    wraps = []
    for before in (1500, 2100, 2200, 2300, 2400):
        await b.session(preload=words + [SENT])
        tq.value = (2 ** 32 - before) & 0xFFFFFFFF                   # TIME free-runs from here, `before` cycles from the wrap
        await ClockCycles(dut.clk, 3)
        t_a = await b.host.read_csr(CSR.TIME)
        c_a = b.pins.cycle
        assert t_a > 2 ** 31, hex(t_a)
        await b.host.run((0,))
        t_run = b.pins.cycle
        wrap = (c_a + 2 ** 32 - t_a) - t_run                          # cycles after CTRL.run returned at which TIME wraps
        await b.wait_halt()
        w = Wire(b.pins)
        assert 0 < wrap < w.irq - t_run, wrap
        assert w.rel == ref.rel, f"before={before}: the pad edges differ from the run without a wrap"
        assert w.irq - w.rises[0] == ref_irq, (before, w.irq - w.rises[0], ref_irq)
        check_frames(w, words, label=f"wrap {wrap}")
        assert (await b.code(), await b.r5()) == (0, 3)
        assert await b.host.read_csr(CSR.TIME) < 2 ** 31, "TIME did not wrap"
        await b.quiet()
        wraps.append(wrap)
    got = []
    for J, bound in ((2 ** 31 - 1500, 40), (2 ** 31 + 100, 16100), (2 ** 32 - 100, 16100), (2 ** 32 - 5000, 16100)):
        await b.session(preload=[A])
        await b.host.run((0,))
        await ClockCycles(dut.clk, 1800)                              # LED 0 is out, the CPU waits in POP for LED 1's word
        tq.value = (int(tq.value) + J) & 0xFFFFFFFF
        await ClockCycles(dut.clk, 10)
        cs = await b.push_cs([B, SENT])
        await b.wait_halt(limit=40000)
        w = Wire(b.pins)
        # a deposited TIME is not pad time: in the quick case the firmware sees its latch wait over at once, the pad has been low
        # only about 700 cycles, so only that case leaves the frame unlatched at HALT
        check_frames(w, [A], label=f"silence {J:#x}", latched=bound > 40)
        assert len(w.rises) == 24 and (await b.code(), await b.r5()) == (1, 1), (J, len(w.rises))
        after = w.irq - (cs - PUSH_VISIBLE)
        assert after <= bound, f"J = {J:#x}: HALT {after} cycles after the word arrived, bound {bound}"
        await b.quiet()
        got.append((hex(J), after))
    dut._log.info(f"time wrap: TIME wrapped {wraps} cycles after the run, edges and HALT unchanged; silences (J, HALT after the word): {got}")
