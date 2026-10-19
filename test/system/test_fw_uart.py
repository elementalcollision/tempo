"""RTL sign-off of fw/examples/uart_baud.s, the UART whose baud rate and frame format the host chooses with the first H2C word,
against the independent UART peers of tempo_tb/models/uart.py (UartMonitor with `resync` and a 1-clock edge tolerance,
UartDriver.send_exact), with the real host port (SpiHost) for word 0, the C2H words, the counters (READ_MEM) and the halt codes.

The ISS proof (test/tempo_tb/tests/test_uart_baud_iss.py) carries the sweeps (every rate, 0.1 % windows, 35 mutants); this module is
the gate: the contract numbers of the firmware header on the real RTL (Icarus; CI runs it under Verilator with `rtl (uart)`).
Where the ISS proves a bound over many phases, the RTL checks it at the boundary points; the two agree cycle for cycle (the RTL window
edges at 1 Mbaud, 921600, 460800 and 115200 and the floors 25 / 37 are the ISS numbers).  The peers are exact only if the driver's first
edge is: UartDriver.send_exact waits one cycle before it takes its t0, because on the PinBus a level set from the ReadOnly phase reaches the
pad one cycle earlier than one set from a ClockCycles wait, which made the first frame one clock short -- a fast sender by 0.4 % -- and
moved the single-clock floors and the 0.1 % window edges when it was not handled.  The C2H FIFO takes 4 words: floors and windows send 4 bytes
and nobody pops (a host that pops during the burst drops the later frames, and the test would measure the SPI port, not the receiver).

Bench rules (as test_fw_i2c.py): one boot per test and a chip reset per session (clock, PinBus and host survive); the peers are
built BEFORE the firmware runs (an undriven ui_in pin reads 0 -- a break -- until the driver idles it); after any peer wait the test
awaits a clock edge before it writes a DUT signal; the host port serves one transaction at a time (the C2H pops of a session run in
one background service that is stopped before the next host command).

  test_fw_uart_rates          9600 / 115200 / 921600 / 1 Mbaud: 4 bytes streamed gapless on pin 10 (monitor exact, pad edges on the 24.8
                              grid) while 4 gapless bytes arrive on pin 19 (C2H words exact); end word -> thread 1 halts 0; counters 0
  test_fw_uart_loopback       pin 10 wired to pin 19: the bytes come back (8N1 at 3 rates, 8E1 at 1 Mbaud)
  test_fw_uart_formats        8N2 8E1 8O1 8E2 8O2 at 115200 and 1 Mbaud, TX and RX
  test_fw_uart_errors         stop bit low, wrong parity, break, C2H full: the words, the counters, the frame after
  test_fw_uart_window         the sender-clock windows at their RTL edges (1 Mbaud gapless and with a 1-bit gap, 921600, 115200) and one
                              0.1 % step beyond; +-2 % in the parity formats at 1 Mbaud (the thinnest margin)
  test_fw_uart_floor          the period floors 25 (8N1) and 37 (8E1) hold and fail one clock below; the guard (thread 0 halts 1)
  test_fw_uart_spaced_floor   with idle bits between the frames: 17 clocks (8N1, 0.5 / 1 idle bit), 25 / 19 (8E1) hold, one clock below fails
  test_fw_uart_error_recovery the GAPLESS frame after a dropped frame / a parity error: exact from 33 (8N1) / 45 (8E1, 8O1) clocks per bit,
                              not one clock below, not at the floors
  test_fw_uart_restart        baud and format change by thread reset, no chip reset (PC1 written before the reset pulse); also in the
                              middle of a frame
  test_fw_uart_restart_survivors  the signal flags and both FIFOs survive a thread reset: a flag left by an RX-only session is not taken by
                              thread 1 (8E1 thread 0 alone -> 8N1 -> 8O2 each transmit their own format); a leftover H2C word is taken as word 0
  test_fw_uart_host_traffic   READ_MEM hammering while 1 Mbaud 8N1 / 8E1 frames stream both ways: still exact

TX frames are also checked gapless (start to start = one frame time), not only on the grid: the monitor resyncs on every start bit.

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_uart
"""
from __future__ import annotations

import math
import os
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                       # noqa: E402
from tempo_tb import CSR, PinBus, SpiHost                 # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models.uart import UartDriver, UartMonitor  # noqa: E402

CLK_NS = 20
# Without SpiHost's backdoor (gate level, MEM=ihp, make SPI_LOAD=yes) each
# boot loads its image over SPI, about 11.5 ms of simulated time, and
# test_fw_uart_window boots once per window point: its 26 ms become 464.
_SPI_LOADED = any(os.environ.get(v) for v in ("TEMPO_GL_NETLIST", "TEMPO_MEM_IHP", "TEMPO_SPI_LOAD"))
TIMEOUT = dict(timeout_time=400 * (4 if _SPI_LOADED else 1), timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
RX, TX = 19, 10
CFGW, NFERR, NPERR, NDROP = 0xFE0, 0xFE4, 0xFE8, 0xFEC
# word 0 bits [31:29] and the peers' parity / stop bits
FMTS = {"8N1": (0, None, 1), "8N2": (1, None, 2), "8E1": (4, "even", 1), "8O1": (6, "odd", 1),
        "8E2": (5, "even", 2), "8O2": (7, "odd", 2)}
PMIN = {"N": 25, "P": 37}                                 # published: gapless frames are exact from these periods (clocks)
# the sender-clock windows (%) of the firmware header, 0.1 % steps, (baud, idle bits between frames) -> (lo, hi): measured on this RTL,
# identical to the ISS (test_uart_baud_iss.py RX_WINDOW)
WINDOW = {(1_000_000, 0.0): (-4.0, 5.6), (1_000_000, 1.0): (-5.4, 5.6), (921_600, 0.0): (-4.1, 5.4), (115_200, 0.0): (-4.8, 5.5)}
WIN_SETS = ([0x00, 0x55, 0xAA, 0x7F], [0x01, 0x80, 0xFF, 0x3C], [0x00, 0x40, 0x00, 0x7F])      # = WINDOW_SETS of the ISS module
TX_BYTES = [0x55, 0xA3, 0x00, 0xFF]
RX_BYTES = [0xC3, 0x00, 0xFF, 0x5A]
FMT_TX = [0x55, 0xA3, 0x00, 0xFF]
FMT_RX = [0xC3, 0x00, 0xFF, 0x5A]


def fw_path(name: str) -> pathlib.Path:
    return ROOT / "fw" / "examples" / f"{name}.s"


def fw() -> list[int]:
    return tasm.assemble_file(str(fw_path("uart_baud")))


def noguard() -> list[int]:
    """The shipped firmware with the period guard removed: the 'fails one clock below the floor' side of test_fw_uart_floor."""
    text = fw_path("uart_baud").read_text()
    pat = "pmin:   bltu    r1, r2, badper\n"
    assert text.count(pat) == 1
    return tasm.assemble(text.replace(pat, "pmin:   nop\n"), include_base=ROOT, source_name="<noguard>")


def period_word(baud: int) -> int:
    return round(50_000_000 * 256 / baud)


def grid_fit(ts, raw, kmax=400):
    """(t0, ks) if every time of `ts` is t0 + floor(k * raw / 256) for an integer k (ISA.md 4.7), else None."""
    if not ts:
        return None
    for k0 in range(kmax):
        t0 = ts[0] - ((k0 * raw) >> 8)
        ks = []
        for t in ts:
            k = math.ceil((t - t0) * 256 / raw)
            if t0 + ((k * raw) >> 8) != t:
                break
            ks.append(k)
        else:
            return t0, ks
    return None


async def boot(dut):
    """test_firmware.py's boot(): clock, reset, PinBus, SpiHost with the backdoor memory."""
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


class Bench:
    def __init__(self, dut):
        self.dut = dut
        self.pins = self.host = None
        self.mon = self.drv = self.svc = None
        self.c2h: list[int] = []
        self._svc_stop = False

    async def reset(self):
        """Boot on first use, afterwards a chip reset (the clock, PinBus and host keep running)."""
        dut = self.dut
        if self.pins is None:
            self.pins, self.host = await boot(dut)
            return
        await ClockCycles(dut.clk, 1)            # out of the peer's ReadOnly phase before touching the DUT
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 10)

    def peers(self, raw, fmt="8N1", peer_fmt=None, monitor=True):
        _, par, stop = FMTS[fmt]
        _, ppar, pstop = FMTS[peer_fmt or fmt]
        P = raw / 256
        self.drv = UartDriver(self.pins, RX, P, parity=ppar, stop_bits=pstop)       # idles pin 19 high at once
        self.mon = UartMonitor(self.pins, TX, P, parity=par, stop_bits=stop, tolerance=1.0 / P, resync=True)
        self.pins.watch(TX)
        self.pins.clear_events()
        self.c2h = []
        if monitor:
            self.mon.start()

    async def start(self, words, raw, fmt="8N1", peer_fmt=None, monitor=True, cfg=None, threads=(0, 1)):
        """A chip reset, the peers, the program, word 0, the threads, 400 clocks of boot."""
        await self.reset()
        self.peers(raw, fmt, peer_fmt, monitor)
        await self.host.load_program(words)
        await self.host.push([(raw | (FMTS[fmt][0] << 29)) if cfg is None else cfg])
        await self.host.set_pc1(0x200)
        await self.host.run(threads)
        await ClockCycles(self.dut.clk, 400)

    async def restart(self, raw, fmt="8N1"):
        """The host's baud change: stop, thread resets, the peers for the new rate, word 0, run (no chip reset, no reload)."""
        await ClockCycles(self.dut.clk, 1)
        await self.host.write_csr(CSR.CTRL, 0)
        await self.host.write_csr(CSR.PC1, 0x200)                      # the reset vector of thread 1 first (HOST.md section 2) ...
        await self.host.write_csr(CSR.CTRL, (1 << 8) | (1 << 9))       # ... then rst0, rst1
        self.peers(raw, fmt, monitor=False)
        await self.host.push([raw | (FMTS[fmt][0] << 29)])
        await self.host.run((0, 1))
        await ClockCycles(self.dut.clk, 400)
        self.mon.start()                 # only now: the line may still carry the tail of the abandoned frame until thread 0 has run SSTOP

    def serve(self, every=60):
        """Start the background C2H service (pops into self.c2h)."""
        self._svc_stop = False

        async def svc():
            while not self._svc_stop:
                self.c2h += await self.host.pop()
                await ClockCycles(self.dut.clk, every)
        self.svc = cocotb.start_soon(svc())

    async def unserve(self):
        self._svc_stop = True
        if self.svc is not None:
            await self.svc
            self.svc = None
        await ClockCycles(self.dut.clk, 1)

    async def drain(self):
        await ClockCycles(self.dut.clk, 1)
        while True:
            w = await self.host.pop()
            if not w:
                break
            self.c2h += w

    async def counters(self):
        await ClockCycles(self.dut.clk, 1)
        return tuple(await self.host.read_mem(NFERR, 3))

    async def end_tx(self, timeout=400_000):
        """Push the end word, wait for thread 1 to halt, return its halt code."""
        await ClockCycles(self.dut.clk, 1)
        await self.host.push([0x100])
        await self.host.wait_halted(1, timeout_cycles=timeout)
        return await self.host.haltcode(1)

    def stop_peers(self):
        if self.mon is not None:
            self.mon.stop()

    def edges(self, after=0):
        return [(c, v) for c, p, v in self.pins.events if p == TX and c >= after]


def check_tx(b, raw, data, fmt="8N1"):
    m = b.mon
    assert m.errors == [], [str(e) for e in m.errors[:3]]
    assert m.received == list(data), ([hex(x) for x in m.received], [hex(x) for x in data])
    assert len(m.frames) == len(data)
    ts = sorted({c for f in m.frames for c, _ in f["edges"]})        # every pad edge of every frame
    fit = grid_fit(ts, raw)
    assert fit is not None, f"TX pad edges are not on the 24.8 grid of {raw}: {ts[:12]}"
    # gapless: the monitor resyncs on every start bit, so an extra stop bit or a one-bit gap would still decode; every caller
    # pushes all its bytes at once, so the frames follow each other at exactly one frame time (to within the 24.8 floor of the grid)
    nb = 1 + 8 + (1 if FMTS[fmt][1] else 0) + FMTS[fmt][2]
    st = [f["start_cycle"] for f in m.frames]
    for a, c in zip(st, st[1:]):
        assert abs((c - a) - nb * raw / 256) < 1.0, ("TX frames not gapless", fmt, a, c, nb * raw / 256)


# ---------------------------------------------------------------------------
# rates
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_rates(dut):
    """Duplex, gapless, at 9600 / 115200 / 921600 / 1 Mbaud (fractional periods 5208.33 / 434.03 / 54.25 / 50): TX monitor exact
    (1 clock) and the pad edges on the 24.8 grid, RX words exact, end word -> thread 1 halts 0, counters 0."""
    b = Bench(dut)
    words = fw()
    for baud in (9600, 115200, 921600, 1_000_000):
        raw = period_word(baud)
        P = raw / 256
        await b.start(words, raw)
        await b.host.push(TX_BYTES)
        b.serve()
        await ClockCycles(dut.clk, 20)
        await b.drv.send_exact(RX_BYTES)
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(4 * P) + 200)
        await b.unserve()
        await b.drain()
        assert b.c2h == RX_BYTES, (baud, [hex(x) for x in b.c2h])
        assert await b.end_tx() == 0
        await ClockCycles(dut.clk, int(2 * P) + 20)
        check_tx(b, raw, TX_BYTES)
        assert await b.counters() == (0, 0, 0)
        assert (await b.host.read_mem(CFGW, 1))[0] == raw
        b.stop_peers()
        dut._log.info(f"{baud} baud: period {P:.4f}, TX {len(TX_BYTES)} frames on the grid, RX {[hex(x) for x in b.c2h]}")


# ---------------------------------------------------------------------------
# loopback
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_loopback(dut):
    """Pin 10 wired to pin 19 (a coroutine copies the pad every clock): the bytes the host pushes come back on C2H."""
    b = Bench(dut)
    words = fw()
    data = [0x55, 0xA3, 0x00, 0xFF]
    for baud, fmt in ((115200, "8N1"), (1_000_000, "8N1"), (9600, "8N1"), (1_000_000, "8E1")):
        raw = period_word(baud)
        P = raw / 256
        await b.start(words, raw, fmt)

        async def wire():
            while True:
                b.pins.set_input(RX, b.pins.resolved(TX))
                await b.pins.wait_cycle()
        wt = cocotb.start_soon(wire())
        await b.host.push(data)
        b.serve()
        await ClockCycles(dut.clk, int(len(data) * (11 + 2) * P) + 400)
        await b.unserve()
        await b.drain()
        assert b.c2h == data, (baud, fmt, [hex(x) for x in b.c2h])
        wt.cancel()
        assert await b.end_tx() == 0
        check_tx(b, raw, data, fmt)
        assert await b.counters() == (0, 0, 0)
        b.stop_peers()


# ---------------------------------------------------------------------------
# formats
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_formats(dut):
    """8N2 8E1 8O1 8E2 8O2 at 115200 and 1 Mbaud, TX decoded by a monitor of the same format, RX by the firmware, gapless."""
    b = Bench(dut)
    words = fw()
    for baud in (115200, 1_000_000):
        raw = period_word(baud)
        P = raw / 256
        for fmt in ("8N2", "8E1", "8O1", "8E2", "8O2"):
            await b.start(words, raw, fmt)
            await b.host.push(FMT_TX)
            b.serve()
            await ClockCycles(dut.clk, 20)
            await b.drv.send_exact(FMT_RX)
            await ClockCycles(dut.clk, 1)
            await ClockCycles(dut.clk, int(4 * P) + 200)
            await b.unserve()
            await b.drain()
            assert b.c2h == FMT_RX, (baud, fmt, [hex(x) for x in b.c2h])
            assert await b.end_tx() == 0
            await ClockCycles(dut.clk, int(2 * P) + 20)
            check_tx(b, raw, FMT_TX, fmt)
            assert await b.counters() == (0, 0, 0)
            b.stop_peers()


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------

async def levels(b, seq, P):
    """Drive a level sequence on pin 19, one bit time each (boundaries at round(t0 + k P)), then idle."""
    t0 = b.pins.cycle
    pos = 0.0
    for lv in seq:
        b.pins.set_input(RX, lv)
        pos += P
        while b.pins.cycle < t0 + round(pos):
            await b.pins.wait_cycle()
    b.pins.set_input(RX, 1)


@cocotb.test(**TIMEOUT)
async def test_fw_uart_errors(dut):
    """A low stop bit arrives as 0x100|byte, a wrong parity bit as 0x200|byte, a break as 0x100, with the counters; the frames
    around them are exact (1 Mbaud 8E1 gapless included); a host that does not drain makes the firmware drop and count."""
    b = Bench(dut)
    words = fw()
    raw = period_word(115200)
    P = raw / 256
    # framing error, break
    await b.start(words, raw, monitor=False)
    bad = b.drv.frame_levels(0x42)
    bad[-1] = 0
    b.serve()
    await levels(b, b.drv.frame_levels(0x41) + bad + [1] + b.drv.frame_levels(0x43), P)
    await levels(b, [0] * 12 + [1], P)
    await levels(b, [1] + b.drv.frame_levels(0x77), P)
    await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, int(3 * P))
    await b.unserve()
    await b.drain()
    assert b.c2h == [0x41, 0x142, 0x43, 0x100, 0x77], [hex(x) for x in b.c2h]
    assert await b.counters() == (2, 0, 0)
    # parity error, 1 Mbaud gapless
    for fmt in ("8E1", "8O1"):
        raw = period_word(1_000_000)
        P = raw / 256
        await b.start(words, raw, fmt, monitor=False)
        both = b.drv.frame_levels(0x3C)
        both[9] ^= 1
        both[-1] = 0
        await b.drv.send_exact([0x31, 0x32])
        await b.drv.send_exact([0x33, 0xE7], parity_error=True)
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, 4 * int(P))
        await b.drain()
        await b.drv.send_exact([0x34])
        await levels(b, both + [1], P)
        await b.drv.send_exact([0x35])
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(3 * P))
        await b.drain()
        assert b.c2h == [0x31, 0x32, 0x233, 0x2E7, 0x34, 0x13C, 0x35], (fmt, [hex(x) for x in b.c2h])
        assert await b.counters() == (1, 2, 0)
    # C2H full: nobody drains
    raw = period_word(115200)
    P = raw / 256
    await b.start(words, raw, monitor=False)
    data = [0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16]
    await b.drv.send_exact(data)
    await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, int(2 * P))
    await b.drain()
    assert b.c2h == data[:4], [hex(x) for x in b.c2h]
    assert await b.counters() == (0, 0, 3)
    await b.drv.send_exact([0x20, 0x21])
    await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, int(3 * P))
    b.c2h = []
    await b.drain()
    assert b.c2h == [0x20, 0x21], [hex(x) for x in b.c2h]


# ---------------------------------------------------------------------------
# the sender-clock window
# ---------------------------------------------------------------------------

async def window_exact(b, words, baud, x_pct, gap, fmt="8N1"):
    """A sender whose bit time is (1 + x_pct/100) P: every set of WIN_SETS exact at four start phases."""
    raw = period_word(baud)
    P = raw / 256
    for data in WIN_SETS:
        for ph in (0, 1, 2, 3):
            await b.start(words, raw, fmt, monitor=False)
            await ClockCycles(b.dut.clk, ph)
            await b.drv.send_exact(data, scale=1 + x_pct / 100, gap_cycles=gap * P)
            await ClockCycles(b.dut.clk, 1)
            await ClockCycles(b.dut.clk, int(3 * P) + 100)
            await b.drain()
            if b.c2h != data:
                return False
    return await b.counters() == (0, 0, 0)


@cocotb.test(**TIMEOUT)
async def test_fw_uart_window(dut):
    """The sender-clock windows (ISS: 0.1 % steps, every rate, test_uart_baud_iss.py U04/S2) at their edges on the RTL: exact at the
    low and the high edge, not exact 0.1 % beyond; 1 Mbaud gapless and with a 1-bit gap, 921600 and 115200 gapless."""
    b = Bench(dut)
    words = fw()
    for (baud, gap), (lo, hi) in WINDOW.items():
        for edge in (lo, hi):
            assert await window_exact(b, words, baud, edge, gap), f"{baud} baud gap {gap}: not exact at the published {edge:+.1f} %"
        for edge in (lo - 0.1, hi + 0.1):
            assert not await window_exact(b, words, baud, edge, gap), f"{baud} baud gap {gap}: still exact at {edge:+.1f} %"
        dut._log.info(f"{baud} baud, gap {gap}: window {lo:+.1f} .. {hi:+.1f} % holds on the RTL, one step beyond fails")
    # the universal guarantee of the header: +-2 % in every format, gapless, at the rate where the margin is thinnest
    for fmt in ("8E1", "8O2"):
        for edge in (-2.0, 2.0):
            assert await window_exact(b, words, 1_000_000, edge, 0.0, fmt), f"{fmt} 1 Mbaud: not exact at {edge:+.1f} %"


# ---------------------------------------------------------------------------
# floors and the guard
# ---------------------------------------------------------------------------

FLOOR_SETS = ([0x00, 0x55, 0xAA, 0x7F], [0x01, 0x80, 0xFF, 0x3C])


async def floor_exact(b, words, p_clocks, fmt, ph=0):
    """Gapless frames from a one-stop-bit sender at the 24.8 period `p_clocks`, into the firmware set to `fmt`: both 4-byte sets
    exact (nobody pops during the burst)."""
    raw = round(p_clocks * 256)
    peer = {"8E1": "8E1", "8O1": "8O1"}.get(fmt, "8N1")
    for data in FLOOR_SETS:
        await b.start(words, raw, fmt, peer_fmt=peer, monitor=False)
        await ClockCycles(b.dut.clk, ph)
        await b.drv.send_exact(data)
        await ClockCycles(b.dut.clk, 1)
        await ClockCycles(b.dut.clk, int(3 * raw / 256) + 100)
        await b.drain()
        if b.c2h != data:
            return False
    return True


@cocotb.test(**TIMEOUT)
async def test_fw_uart_floor(dut):
    """Gapless frames are exact AT the published period floors (25 clocks 8N1, 37 clocks 8E1) and not one clock below (a build
    with the guard removed); the shipped program refuses a period below them: thread 0 halts 1, the pin stays high, no word."""
    b = Bench(dut)
    words, free = fw(), noguard()
    for fmt in ("8N1", "8E1"):
        floor = PMIN["N" if fmt == "8N1" else "P"]
        for ph in (0, 1, 2, 3):
            assert await floor_exact(b, words, floor, fmt, ph), (fmt, floor, ph)
        ok_below = True
        for ph in (0, 1, 2, 3):
            ok_below = ok_below and await floor_exact(b, free, floor - 1, fmt, ph)
        assert not ok_below, f"{fmt}: still exact one clock below the floor"
        # the guard
        raw = floor * 256 - 1
        await b.start(words, raw, fmt, monitor=False)
        await ClockCycles(dut.clk, 600)
        await b.host.wait_halted(0, timeout_cycles=2000)
        assert await b.host.haltcode(0) == 1
        assert b.pins.resolved(TX) == 1 and sum(1 for e in b.edges() if e[1] == 0) <= 1       # only the reset level
        assert await b.host.pop() == []


# gapless frames with idle bits between them work below the gapless floors; the measured spaced floors (clocks) of the header:
# (format, idle bits) -> the smallest period at which a 4-byte burst is exact at every start phase (= the ISS numbers, U07)
SPACED_FLOOR = {("8N1", 0.5): 17, ("8N1", 1.0): 17, ("8E1", 0.5): 25, ("8E1", 1.0): 19}


@cocotb.test(**TIMEOUT)
async def test_fw_uart_spaced_floor(dut):
    """With idle bits between the frames the receiver keeps working below the gapless floors (guard-free build): exact AT the spaced
    floor of the header at four start phases and not one clock below it -- the ISS numbers (test_uart_baud_iss.py U07)."""
    b = Bench(dut)
    free = noguard()
    for (fmt, gap), floor in SPACED_FLOOR.items():
        for p, want in ((floor, True), (floor - 1, False)):
            raw = round(p * 256)
            exact = []
            for ph in (0, 1, 2, 3):
                ok = True
                for data in FLOOR_SETS:
                    await b.start(free, raw, fmt, monitor=False)
                    await ClockCycles(dut.clk, ph)
                    await b.drv.send_exact(data, gap_cycles=gap * p)
                    await ClockCycles(dut.clk, 1)
                    await ClockCycles(dut.clk, int(3 * p) + 100)
                    await b.drain()
                    ok = ok and b.c2h == data
                exact.append(ok)
            assert all(exact) == want, f"{fmt} gap {gap} P={p}: exact at the four phases {exact}, expected {'all' if want else 'not all'}"
            dut._log.info(f"{fmt} gap {gap}: P={p} -> {exact}")


# ---------------------------------------------------------------------------
# the frame after an error or a drop
# ---------------------------------------------------------------------------

DROP_BYTES = [0x10, 0x11, 0x12, 0x13, 0x00, 0x7F, 0x55, 0x01]
RECOVERY = {"drop": {"8N1": 33, "8E1": 45}, "parity": {"8E1": 45, "8O1": 45}}      # the header's numbers (clocks per bit)


async def levels_exact(b, seq, P):
    """`levels` after the one-cycle wait of UartDriver.send_exact: the first edge is then as late as all the others."""
    await b.pins.wait_cycle()
    await levels(b, seq, P)


async def drop_recovers(b, words, p, fmt, ph):
    """Gapless 1-stop-bit frames, nobody drains C2H: the first 4 arrive, the next 4 are dropped (each dropped frame is followed at
    once by the next); then the host drains and the next frames arrive exact.  Counters (0, 0, 4)."""
    raw = round(p * 256)
    await b.start(words, raw, fmt, monitor=False)
    await ClockCycles(b.dut.clk, ph)
    await b.drv.send_exact(DROP_BYTES)
    await ClockCycles(b.dut.clk, 1)
    await ClockCycles(b.dut.clk, int(2 * p))
    await b.drain()
    first = list(b.c2h)
    b.c2h = []
    await ClockCycles(b.dut.clk, int(12 * p))
    await b.drv.send_exact([0x20, 0x21])
    await ClockCycles(b.dut.clk, 1)
    await ClockCycles(b.dut.clk, int(3 * p))
    await b.drain()
    return first == DROP_BYTES[:4] and b.c2h == [0x20, 0x21] and await b.counters() == (0, 0, 4)


async def parity_recovers(b, words, p, fmt, ph):
    """A gapless burst whose second frame has a wrong parity bit: [0x31, 0x233, 0x00, 0x7F], counters (0, 1, 0)."""
    raw = round(p * 256)
    await b.start(words, raw, fmt, monitor=False)
    await ClockCycles(b.dut.clk, ph)
    seq = []
    for v in (0x31, 0x33, 0x00, 0x7F):
        f = b.drv.frame_levels(v)
        if v == 0x33:
            f[9] ^= 1
        seq += f
    await levels_exact(b, seq, p)
    await ClockCycles(b.dut.clk, 1)
    await ClockCycles(b.dut.clk, int(3 * p))
    await b.drain()
    return b.c2h == [0x31, 0x233, 0x00, 0x7F] and await b.counters() == (0, 1, 0)


@cocotb.test(**TIMEOUT)
async def test_fw_uart_error_recovery(dut):
    """The receiver's way back to its WAITE costs more after a dropped frame or a parity error, so the GAPLESS frame right after
    one is exact only from 33 clocks per bit (8N1) / 45 (8E1, 8O1) -- exact at every start phase there, not exact at one phase
    one clock below, and not exact at the period floors 25 / 37 (ISS and RTL agree; the header publishes these numbers)."""
    b = Bench(dut)
    words = fw()
    for what, fn in (("drop", drop_recovers), ("parity", parity_recovers)):
        for fmt, th in RECOVERY[what].items():
            at = [await fn(b, words, th, fmt, ph) for ph in range(4)]
            below = [await fn(b, words, th - 1, fmt, ph) for ph in range(4)]
            assert all(at), f"{what} {fmt}: not exact at the published {th} clocks: {at}"
            assert not all(below), f"{what} {fmt}: still exact one clock below, at {th - 1}: {below}"
            dut._log.info(f"{what} {fmt}: P={th} -> {at}, P={th - 1} -> {below}")
    for fmt in ("8N1", "8E1"):
        floor = PMIN["N" if fmt == "8N1" else "P"]
        at_floor = [await drop_recovers(b, words, floor, fmt, ph) for ph in range(4)]
        assert not all(at_floor), f"{fmt}: the burst after a drop is exact at the floor {floor}: {at_floor}"


# ---------------------------------------------------------------------------
# restart
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_restart(dut):
    """The host's baud and format change: stop, thread resets, a new word 0, run again -- no chip reset.  115200 8N1 -> 9600 8E1 ->
    1 Mbaud 8O2, each exact; then a restart in the middle of a received frame and in the middle of a transmitted one."""
    b = Bench(dut)
    words = fw()
    first = True
    for baud, fmt in ((115200, "8N1"), (9600, "8E1"), (1_000_000, "8O2")):
        raw = period_word(baud)
        P = raw / 256
        if first:
            await b.start(words, raw, fmt)
            first = False
        else:
            b.stop_peers()
            await b.restart(raw, fmt)
        tx, rx = [0x21, 0xDE, 0x00], [0x42, 0x00, 0xFF]
        await b.host.push(tx)
        b.serve()
        await ClockCycles(dut.clk, 20)
        await b.drv.send_exact(rx)
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(4 * P) + 200)
        await b.unserve()
        await b.drain()
        assert b.c2h == rx, (baud, fmt, [hex(x) for x in b.c2h])
        assert await b.end_tx() == 0
        await ClockCycles(dut.clk, int(2 * P) + 20)
        check_tx(b, raw, tx, fmt)
        assert await b.counters() == (0, 0, 0)
    # mid-frame, 9600 -> 115200
    for mid in ("rx", "tx"):
        raw1, raw2 = period_word(9600), period_word(115200)
        P1, P2 = raw1 / 256, raw2 / 256
        b.stop_peers()
        await b.start(words, raw1, monitor=False)
        if mid == "tx":
            await b.host.push([0x55, 0xAA, 0x0F])
            await ClockCycles(dut.clk, int(4.5 * P1))
        else:
            b.pins.set_input(RX, 0)
            await ClockCycles(dut.clk, int(3.6 * P1))
            b.pins.set_input(RX, 1)
            await ClockCycles(dut.clk, int(0.2 * P1))
        await b.restart(raw2, "8N1")
        await b.host.push([0x21, 0xDE])
        b.serve()
        await ClockCycles(dut.clk, 900)
        await b.drv.send_exact([0xC3, 0x00, 0xFF])
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(6 * P2) + 3000)
        await b.unserve()
        await b.drain()
        assert b.c2h == [0xC3, 0x00, 0xFF], (mid, [hex(x) for x in b.c2h])
        assert b.mon.received == [0x21, 0xDE] and b.mon.errors == [], (mid, b.mon.received, [str(e) for e in b.mon.errors[:2]])
        assert await b.counters() == (0, 0, 0)


# ---------------------------------------------------------------------------
# what survives a thread reset
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_restart_survivors(dut):
    """The signal flags and both FIFOs survive a thread reset (only a chip reset clears them).  (1) A session that runs thread 0
    alone (an RX-only host) leaves SIG_TX set; the next sessions, both threads, must still transmit THEIR OWN format: 8E1
    (thread 0 alone) -> 8N1 -> 8O2.  A program that trusted the stale flag sent the previous session's format.  (2) A word left in
    H2C is taken as word 0 by the next session (a byte is below the period floor: thread 0 halts 1), and a word left in C2H is still
    there afterwards -- which is why the header's restart procedure ends the transmitter and pops C2H empty first."""
    b = Bench(dut)
    words = fw()
    raw = period_word(115200)
    P = raw / 256
    # session 1: 8E1, thread 0 alone, RX works
    await b.start(words, raw, "8E1", monitor=False, threads=(0,))
    b.serve()
    await ClockCycles(dut.clk, 20)
    await b.drv.send_exact([0x21, 0xDE])
    await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, int(4 * P) + 200)
    await b.unserve()
    await b.drain()
    assert b.c2h == [0x21, 0xDE], [hex(x) for x in b.c2h]
    sig = await b.host.read_csr(0x0D)
    assert sig & 1, f"SIGNALS {sig:#x}: the RX-only session should have left SIG_TX set (the premise of this test)"
    # sessions 2 and 3: both threads, each its own format on TX and RX
    for fmt in ("8N1", "8O2"):
        b.stop_peers()
        await b.restart(raw, fmt)
        tx, rx = [0x55, 0x00, 0xFF], [0x42, 0x00, 0xFF]
        await b.host.push(tx)
        b.serve()
        await ClockCycles(dut.clk, 20)
        await b.drv.send_exact(rx)
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(4 * P) + 200)
        await b.unserve()
        await b.drain()
        assert b.c2h == rx, (fmt, [hex(x) for x in b.c2h])
        assert await b.end_tx() == 0
        await ClockCycles(dut.clk, int(2 * P) + 20)
        check_tx(b, raw, tx, fmt)
        assert await b.counters() == (0, 0, 0)
    # (2) leftovers: a byte in H2C, a received word in C2H, then a restart WITHOUT the clean-up
    b.stop_peers()
    await ClockCycles(dut.clk, 1)
    await b.host.push([0x55])                                       # thread 1 has halted: nobody pops it
    await b.drv.send_exact([0x77])
    await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, int(3 * P))
    await b.restart(raw, "8N1")                                     # pushes the new word 0 behind the leftover byte
    await b.host.wait_halted(0, timeout_cycles=4000)
    assert await b.host.haltcode(0) == 1, "the leftover byte should have been taken as word 0 (below the floor: halt 1)"
    await b.drain()
    assert b.c2h == [0x77], [hex(x) for x in b.c2h]                 # the C2H word of the abandoned session is still there
    b.stop_peers()


# ---------------------------------------------------------------------------
# host traffic
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_uart_host_traffic(dut):
    """The host reads the statistics block (READ_MEM) and the C2H FIFO in a loop while 1 Mbaud frames stream both ways, 8N1 and
    8E1 (the tight one: 13 clocks of margin to the floor): every word and edge exact."""
    b = Bench(dut)
    words = fw()
    for fmt in ("8N1", "8E1"):
        raw = period_word(1_000_000)
        P = raw / 256
        await b.start(words, raw, fmt)
        await b.host.push(TX_BYTES)
        stop = False

        async def hammer():
            while not stop:
                await b.host.read_mem(CFGW, 4)
                b.c2h += await b.host.pop()
        ht = cocotb.start_soon(hammer())
        await ClockCycles(dut.clk, 20)
        await b.drv.send_exact(RX_BYTES)
        await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, int(4 * P) + 200)
        stop = True
        await ht
        await ClockCycles(dut.clk, 1)
        await b.drain()
        assert b.c2h == RX_BYTES, (fmt, [hex(x) for x in b.c2h])
        assert await b.end_tx() == 0
        await ClockCycles(dut.clk, int(2 * P) + 20)
        check_tx(b, raw, TX_BYTES, fmt)
        assert await b.counters() == (0, 0, 0)
        b.stop_peers()
