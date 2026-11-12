"""ISS-level proof of fw/examples/uart_baud.s, the UART whose baud rate and frame format the host chooses with the first H2C
word.  The firmware runs on tools.tempo.iss.Machine -- unmodified, read only through its public surface (load_words,
push/pop, step_cycle, read_word, regs, write_csr, threads, pin_log, _pin_drive/_ext_drive), the pattern of
test_spi_target_iss.py and test_can_iss.py -- against the independent UART peers of tempo_tb.models.uart (UartMonitor with
`resync` and a 1-clock edge tolerance, UartDriver.send_exact), which are written from the UART standard and know nothing of the
firmware.  test/system/test_fw_uart.py repeats the contract numbers on the RTL; this module carries the sweeps.

Every number the firmware header publishes holds at its published value, and each floor or window is also tested from both sides
(holds AT the number, fails a little beyond), so the contract cannot drift unnoticed:
  * the period word p (24.8, bits [28:0]) is exactly SPER's: the transmitter's pad edges lie on the 24.8 grid T_k = t0 + floor(k * p
    / 256) EXACTLY (fractional periods included: 9600 baud = 5208.33 clocks), frames are gapless, and UartMonitor decodes them;
  * the receiver takes frames from a sender at the programmed period, gapless or spaced, at every rate from 300 baud to 1 Mbaud,
    and from a sender off by up to the measured window (RX_WINDOW, 0.1 % steps);
  * the six formats 8N1 8N2 8E1 8O1 8E2 8O2 (parity from the CRC unit used as a 1-bit XOR), the error words, the counters, the
    C2H-full drop count, a restart (also in the middle of a frame, and after a session that left a signal flag or a FIFO word
    behind), TIME wrapping in the middle of a run;
  * the frame after an error or a drop: the receiver's longer way back to its WAITE moves the gapless threshold to 33 / 45 clocks
    per bit (above the 25 / 37 floors) and narrows the fast-sender window at 1 Mbaud; the latency of the C2H word of a good frame
    over eight start phases;
  * the period floors PMIN: gapless frames are exact AT the floor and not one clock below it (a build with the guard removed), and
    the shipped program refuses a period below it (thread 0 halts 1, the pin stays high).  test_fw_uart.py shows the RTL is
    cycle-for-cycle the same on these numbers: its floors and its 0.1 % window edges equal the ISS ones.

Time is in cycles of the 50 MHz clock; P = the bit period in clocks.

  U01 duplex   9 rates 9600 .. 1 Mbaud: the transmitter streams 4 bytes gapless while the receiver takes 4 gapless bytes
  U02 spaced   RX with 0.5 / 1 / 3 idle bits between frames, TX fed slowly, at 3 rates
  U03 loop     TX wired to RX (loopback): the bytes come back
  U04 window   the measured sender-clock window at 115200 / 460800 / 921600 / 1 Mbaud, gapless and with a 1-bit gap, both sides;
               the parity formats; +-2 % in every format
  U05 formats  6 formats x 2 rates: TX decoded by the monitor with the same format, RX by the firmware
  U06 errors   stop bit low, start glitch, break, parity error, second stop bit tolerated, counters, C2H full (drops counted)
  U07 floors   PMIN_N / PMIN_P hold; spaced frames work below them; the guard
  U08 config   the word-0 fields, the period word at the extremes, restarts (also mid-frame), thread 1 waits for thread 0 (in
               any start order, word 0 before or after run), a stale SIG_TX flag is not taken, both FIFOs survive a thread reset
  U09 mutants  35 mutants of the firmware must all be killed by their designated checks
  U10 wrap     TIME wraps (2^32 clocks) in the middle of a run
  U11 recovery the frame after a dropped frame / a parity error is exact from 33 / 45 clocks per bit and not one clock below; after a
               low stop bit and one idle bit it is exact at the floor; the 1 Mbaud window of the frames after an error or a drop
  U12 latency  the C2H word of a good frame is pushed <= 19 clocks (31 with parity) after the stop-bit centre, over eight phases

U* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):
  S1 300 baud (duplex)   S2 the sender-clock window at every rate   S3 random fractional periods (TX grid and RX exact)
  S4 every format at every rate   S5 the floors in 1/8 clock steps at eight start phases   S6 the latency at every rate

Run: pytest test/tempo_tb/tests/test_uart_baud_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import math
import pathlib
import random
import re
import sys
from functools import lru_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models.uart import UartDriver, UartMonitor

FW = REPO_ROOT / "fw" / "examples" / "uart_baud.s"
RX, TX = 19, 10
CFGW, NFERR, NPERR, NDROP = 0xFE0, 0xFE4, 0xFE8, 0xFEC
CLK_HZ = 50_000_000

BAUDS = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1_000_000]
FAST_BAUDS = [115200, 460800, 921600, 1_000_000]

# name -> (word 0 bits [31:29], parity, stop bits of the peers)
FMTS = {"8N1": (0, None, 1), "8N2": (1, None, 2), "8E1": (4, "even", 1), "8O1": (6, "odd", 1),
        "8E2": (5, "even", 2), "8O2": (7, "odd", 2)}

# published: the smallest period (clocks) at which gapless frames are exact; the firmware halts 1 below it
PMIN = {"N": 25, "P": 37}
# published: C2H word appears at most this many clocks after the centre of the stop bit (no parity / parity)
LATENCY = {"N": 19, "P": 31}

DATA_TX = [0x55, 0xA3, 0x00, 0xFF]
DATA_RX = [0xC3, 0x00, 0xFF, 0x5A]
WORST = [0x00, 0x55, 0xAA, 0x7F, 0x01, 0x80, 0xFF, 0x3C, 0x00, 0x40]     # b7 = 0 and edge-rich patterns first


def period_word(baud: int) -> int:
    """The 24.8 word for `baud` at 50 MHz, rounded to nearest (what the firmware header tells the host to compute)."""
    return round(CLK_HZ * 256 / baud)


# ---------------------------------------------------------------------------
# Rig
# ---------------------------------------------------------------------------

class _Tick:
    def __await__(self):
        yield "tick"


class UBus:
    """`resolved/set_input/watch/.cycle/async wait_cycle()` over an iss.Machine: pin 19 is driven by the peer (idle 1),
    pin 10 is the chip's output pad (its drive).  `loop` wires the pad of pin 10 into pin 19 (one tick late)."""

    def __init__(self, m, loop=False):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}
        self.loop = loop

    def set_input(self, pin, value):
        self._drive[pin] = value

    def watch(self, *pins):
        pass

    def _ext(self, pin):
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin):
        if 10 <= pin < 16:
            return self.m._pin_drive(pin)
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self):
        if self.loop:
            self._drive[RX] = self.m._pin_drive(TX)
        for pin in list(self._drive):
            self.m._ext_drive[pin] = self._ext(pin)
        self.m.step_cycle()
        self.cycle += 1


@lru_cache(maxsize=None)
def _file_words(path: str) -> tuple[int, ...]:
    return tuple(tasm.assemble_file(path))


@lru_cache(maxsize=None)
def _text_words(text: str) -> tuple[int, ...]:
    return tuple(tasm.assemble(text, include_base=REPO_ROOT, source_name="<mutant>"))


def fw_words():
    return _file_words(str(FW))


@lru_cache(maxsize=None)
def noguard_words():
    """The shipped firmware with both period guards removed (the 'fails one clock below the floor' side of U07)."""
    text = FW.read_text()
    pat = "pmin:   bltu    r1, r2, badper\n"
    assert text.count(pat) == 1
    text = text.replace(pat, "pmin:   nop\n")
    return _text_words(text)


class Rig:
    """One machine running `words` (thread 0 at 0, thread 1 at 0x200), word 0 = `cfg` pushed before they start.  `txq`
    is fed into H2C whenever it has room (and `tx_gate` allows), C2H is drained into `c2h` as (cycle, word) unless
    drain=False.  `bg` coroutines (the monitor) run beside the main coroutine of `run`."""

    def __init__(self, words, cfg, drain=True, loop=False, txq=(), tx_gate=None, delay0=0, time0=0, late_cfg=None):
        self.m = iss.Machine()
        self.m.load_words(list(words))
        self.bus = UBus(self.m, loop)
        self.m._ext_drive[RX] = 1
        self.time0 = time0
        self.m.align_start(time0)
        if cfg is not None:
            self.m.push(cfg)
        self.late_cfg = late_cfg                   # (cycle, word 0): the host pushes word 0 this many cycles after it ran both threads
        self.delay0 = delay0                       # thread 0 is started this many cycles after thread 1
        self.m.threads[0].run = delay0 == 0
        self.m.threads[1].pc = 0x200
        self.m.threads[1].run = True
        self.drain = drain
        self.txq = list(txq)
        self.tx_gate = tx_gate
        self.c2h: list[tuple[int, int]] = []
        self.bg = []
        self.halt1_at = None
        self.halt0_at = None

    def add(self, *coros):
        self.bg.extend(coros)

    def restart(self, cfg, txq=(), tx_gate=None, cfg_delay=0, delay0=0):
        """The host's baud change without a chip reset: thread resets, PCs back, a new word 0, run both (`cfg_delay` > 0: word 0 is
        pushed that many cycles after the run command instead of before it; `delay0` > 0: thread 0 is started that many cycles after
        thread 1)."""
        m = self.m
        m.write_csr(0x02, 0)                       # HOST.md: stop, PC1 (the reset vector of thread 1) before the reset pulse, push, run
        m.write_csr(0x05, 0x200)
        m.write_csr(0x02, 0x300)
        m.write_csr(0x04, 0)
        if cfg_delay:
            self.late_cfg = (self.bus.cycle + cfg_delay, cfg)
        else:
            self.late_cfg = None
            m.push(cfg)
        m.write_csr(0x02, 0x3)
        if delay0:
            m.threads[0].run = False
            self.delay0 = self.bus.cycle + delay0
        self.txq, self.tx_gate = list(txq), tx_gate
        self.c2h, self.halt0_at, self.halt1_at = [], None, None

    def tick(self):
        m = self.m
        if self.delay0 and self.bus.cycle == self.delay0:
            m.threads[0].run = True
        if self.late_cfg is not None and self.bus.cycle == self.late_cfg[0]:
            m.push(self.late_cfg[1])
        if self.txq and (self.tx_gate is None or self.tx_gate(self)) and m.push(self.txq[0]):
            self.txq.pop(0)
        self.bus.tick()
        if self.drain:
            while (w := m.pop()) is not None:
                self.c2h.append((self.bus.cycle, w))
        if self.halt1_at is None and m.threads[1].halted:
            self.halt1_at = self.bus.cycle
        if self.halt0_at is None and m.threads[0].halted:
            self.halt0_at = self.bus.cycle

    def run(self, main, maxc=30_000_000):
        live = [main] + self.bg
        self.bg = []
        n = 0
        while True:
            if self.bg:                          # a coroutine added while running (add())
                live += self.bg
                self.bg = []
            nxt = []
            for t in live:
                try:
                    t.send(None)
                    nxt.append(t)
                except StopIteration as e:
                    if t is main:
                        return e.value
            live = nxt
            self.tick()
            n += 1
            if n > maxc:
                raise TimeoutError(f"no completion in {maxc} cycles")

    async def wait(self, cycles):
        for _ in range(int(cycles)):
            await self.bus.wait_cycle()

    async def wait_until(self, cond, limit):
        for _ in range(int(limit)):
            if cond():
                return True
            await self.bus.wait_cycle()
        return cond()

    def words_c2h(self):
        return [w for _, w in self.c2h]

    def mem(self, addr):
        return self.m.read_word(addr)


async def drive_levels(bus, pin, levels, bit_cycles, t0=None, idle=1):
    """Drive an arbitrary level sequence, one `bit_cycles` (float) each, boundaries at round(t0 + k * bit_cycles); the
    line is released to `idle` at the end.  Returns the cycle it started in."""
    t0 = bus.cycle if t0 is None else t0
    pos = 0.0
    for lv in levels:
        bus.set_input(pin, lv)
        pos += bit_cycles
        while bus.cycle < t0 + round(pos):
            await bus.wait_cycle()
    bus.set_input(pin, idle)
    return t0


# ---------------------------------------------------------------------------
# The TX grid
# ---------------------------------------------------------------------------

def tx_edges(rig, after=40):
    """Pad edges of pin 10 as (cycles since the run started, level), those at or after cycle `after` (the pad changes are
    TIME stamped: elapsed = TIME - time0 modulo 2^32, so a run across the TIME wrap reads as increasing times)."""
    out = []
    for t, p, v in rig.m.pin_log:
        e = (t - rig.time0) & 0xFFFFFFFF
        if p == TX and e >= after:
            out.append((e, v))
    return out


def grid_fit(ts, raw, kmax=400):
    """(t0, ks) if every time in `ts` is t0 + floor(k * raw / 256) for an integer k (the spec's T_k, ISA.md 4.7), else
    None.  t0 is searched from the first time: it is the sstart anchor plus the pad delay."""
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


# ---------------------------------------------------------------------------
# Scenario: duplex
# ---------------------------------------------------------------------------

def kind(fmt):
    return "P" if FMTS[fmt][1] else "N"


def frame_bits(fmt):
    _, par, stop = FMTS[fmt]
    return 1 + 8 + (1 if par else 0) + stop


class Run:
    pass


def duplex(words, raw, fmt="8N1", tx=DATA_TX, rx=DATA_RX, gap_bits=0.0, scale=1.0, phase=0, end_word=True,
           parity_error=False, drain=True, loop=False, tx_pace=0, tail_bits=3.0, maxc=30_000_000, rx_start=None,
           cfg=None, rig=None, peer_fmt=None, delay0=0, time0=0, cfg_delay=0):
    """The transmitter streams `tx` (then the end word) while the peer sends `rx` to the receiver.  The TX stream is fed
    to H2C as fast as it takes words (tx_pace > 0: one word every tx_pace clocks); the peer starts at cycle
    600 + phase (or `rx_start`) with every bit boundary at round(t0 + k * P * scale) and `gap_bits` bit times of idle
    after every frame."""
    fbits, par, stop = FMTS[fmt]
    P = raw / 256
    r = Run()
    r.raw, r.fmt, r.P = raw, fmt, P
    cfgw = (raw | (fbits << 29)) if cfg is None else cfg
    txq = list(tx) + ([0x100] if end_word else [])
    gate = None
    if tx_pace:
        gate = lambda rg: rg.bus.cycle % tx_pace == 0           # noqa: E731
    if cfg_delay:                                               # word 0 is pushed after the threads run; the bytes come after it
        cfg_at = (0 if rig is None else rig.bus.cycle) + cfg_delay
        gate = lambda rg, g=gate: rg.bus.cycle > cfg_at and (g is None or g(rg))         # noqa: E731
    if rig is None:
        rig = Rig(words, None if cfg_delay else cfgw, drain=drain, loop=loop, txq=txq, tx_gate=gate, delay0=delay0, time0=time0,
                  late_cfg=(cfg_delay, cfgw) if cfg_delay else None)
    else:
        rig.restart(cfgw, txq, gate, cfg_delay, delay0)
    r.rig = rig
    r.t_start = rig.bus.cycle + delay0
    r.tx_pace = tx_pace
    mon = UartMonitor(rig.bus, TX, P, parity=par, stop_bits=stop, tolerance=1.0 / P, resync=True)
    _, ppar, pstop = FMTS[peer_fmt or fmt]
    drv = UartDriver(rig.bus, RX, P, parity=ppar, stop_bits=pstop)
    if tx or end_word:
        rig.add(mon.run())
    r.mon, r.drv = mon, drv
    r.rx_t0 = None
    r.gap_bits = gap_bits

    async def main():
        await rig.wait(600 + phase if rx_start is None else rx_start)
        r.rx_t0 = rig.bus.cycle
        if rx:
            await drv.send_exact(list(rx), scale=scale, gap_cycles=gap_bits * P, parity_error=parity_error)
        await rig.wait(tail_bits * P + 80)
        if end_word:
            await rig.wait_until(lambda: rig.m.threads[1].halted, (len(tx) + 1) * tx_pace + (len(tx) + 2) * (frame_bits(fmt) + 2) * P + 2000)
            await rig.wait(2 * P + 20)

    rig.run(main(), maxc)
    r.fbits = fbits
    return r


def duplex_problems(r, tx=DATA_TX, rx=DATA_RX, end_word=True, rx_flags=None):
    """Everything the contract says about one duplex run, as a list of deviations (empty: it holds)."""
    p = []
    mon, rig = r.mon, r.rig
    if mon.errors:
        p.append(f"monitor errors: {[str(e) for e in mon.errors[:2]]}")
    if mon.received != list(tx):
        p.append(f"TX decoded {[hex(x) for x in mon.received]}, sent {[hex(x) for x in tx]}")
    if len(mon.frames) != len(tx):
        p.append(f"{len(mon.frames)} TX frames, expected {len(tx)}")
    if r.tx_pace == 0 and len(mon.frames) > 1:                  # a host that keeps up: the frames are gapless
        starts = [f["start_cycle"] for f in mon.frames]
        nb = frame_bits(r.fmt)
        for a, b in zip(starts, starts[1:]):
            if abs((b - a) - nb * r.P) >= 1.0:
                p.append(f"TX frames not gapless: starts {a} -> {b}, {nb} bits of {r.P:.3f} clocks = {nb * r.P:.2f}")
                break
    edges = tx_edges(rig, after=r.t_start + 40)
    if tx:
        fit = grid_fit([t for t, _ in edges], r.raw)
        if fit is None:
            p.append(f"TX pad edges are not on the 24.8 grid (period word {r.raw}): {[t for t, _ in edges][:12]}")
    want = list(rx) if rx_flags is None else list(rx_flags)
    got = rig.words_c2h()
    if got != want:
        p.append(f"C2H {[hex(x) for x in got]}, expected {[hex(x) for x in want]}")
    for name, addr in (("framing", NFERR), ("parity", NPERR), ("dropped", NDROP)):
        if rx_flags is None and rig.mem(addr):
            p.append(f"{name} counter {rig.mem(addr)}")
    if rig.mem(CFGW) != (r.raw | (FMTS[r.fmt][0] << 29)) and r.raw < 1 << 29:
        p.append(f"CFGW {rig.mem(CFGW):#x}")
    if end_word:
        if not rig.m.threads[1].halted or rig.m.haltcode(1) != 0:
            p.append("thread 1 did not halt 0 after the end word")
    if end_word and tx and rig.halt1_at is not None and mon.frames:
        # the end word ends the transmitter only once the last frame has left the shift register (its last bit is on the
        # line from the boundary the drain waits for; the stop bit(s) are idle level anyway)
        last = mon.frames[-1]["start_cycle"]
        due = last + (frame_bits(r.fmt) - 1) * r.P - 3
        if rig.halt1_at < due:
            p.append(f"thread 1 halted at {rig.halt1_at}, {due - rig.halt1_at:.0f} clocks before the last frame's last bit")
    if rig.m.threads[0].halted:
        p.append(f"thread 0 halted {rig.m.haltcode(0)}")
    if rig.bus.resolved(TX) != 1:
        p.append("TX not idle high at the end")
    # latency of the C2H words of good frames: from the centre of the stop bit (the first stop bit) to the push
    if rx and r.rx_t0 is not None and rx_flags is None and len(rig.c2h) == len(rx):
        for j, lat in enumerate(rx_latencies(r)):
            if lat > LATENCY[kind(r.fmt)]:
                p.append(f"frame {j}: C2H {lat:.0f} clocks after the stop-bit centre (published <= {LATENCY[kind(r.fmt)]})")
    return p


def rx_latencies(r):
    """Clocks from the centre of each received frame's first stop bit to the cycle its C2H word was popped (one per frame)."""
    P = r.P
    nb = frame_bits(r.fmt)
    out = []
    for j, (cyc, _) in enumerate(r.rig.c2h):
        start = r.rx_t0 + round(j * (nb + 0.0 + r_gap(r)) * P)
        out.append(cyc - (start + (nb - FMTS[r.fmt][2] + 0.5) * P))
    return out


def r_gap(r):
    return getattr(r, "gap_bits", 0.0)


# ---------------------------------------------------------------------------
# U01: duplex at 9 rates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("baud", BAUDS)
def test_u01_duplex_exact_at_every_rate(baud):
    raw = period_word(baud)
    r = duplex(fw_words(), raw)
    assert duplex_problems(r) == []
    edges = tx_edges(r.rig)
    t0, ks = grid_fit([t for t, _ in edges], raw)
    print(f"U01 {baud:>7} baud: period {raw / 256:.4f} clocks, {len(edges)} TX edges on the grid (t0 {t0}), "
          f"C2H {[hex(x) for x in r.rig.words_c2h()]}")


# ---------------------------------------------------------------------------
# Receiver only, and the sender-clock window
# ---------------------------------------------------------------------------

def rx_run(words, raw, data, scale=1.0, gap_bits=0.0, phase=0, fmt="8N1", parity_error=False, drain=True, tail_bits=3.0,
           peer_fmt=None):
    return duplex(words, raw, fmt=fmt, tx=[], rx=data, end_word=False, gap_bits=gap_bits, scale=scale, phase=phase,
                  parity_error=parity_error, drain=drain, tail_bits=tail_bits, peer_fmt=peer_fmt)


def rx_exact(words, raw, data, **kw):
    r = rx_run(words, raw, data, **kw)
    return r.rig.words_c2h() == list(data) and not (r.rig.mem(NFERR) or r.rig.mem(NPERR) or r.rig.mem(NDROP))


# the byte sequences of the window measurements: 4 bytes each (the C2H FIFO takes 4 words, so test_fw_uart.py runs the same
# sets without a host that drains), b7 = 0 and edge-rich patterns in every neighbourhood
WINDOW_SETS = ([0x00, 0x55, 0xAA, 0x7F], [0x01, 0x80, 0xFF, 0x3C], [0x00, 0x40, 0x00, 0x7F])


def window_ok(words, raw, x_pct, gap_bits, fmt="8N1", phases=(0, 1, 2, 3), sets=WINDOW_SETS):
    """Does a sender whose bit time is (1 + x_pct/100) * P get through, every set at every start phase?"""
    return all(rx_exact(words, raw, d, scale=1 + x_pct / 100, gap_bits=gap_bits, phase=ph, fmt=fmt)
               for d in sets for ph in phases)


def measure_window(words, raw, gap_bits, fmt="8N1", step=0.1, limit=9.0, **kw):
    """(lo, hi): the most negative / positive sender error in `step` % steps that is still exact (outward from 0 until
    the first failure)."""
    out = []
    for sign in (-1, 1):
        x = 0.0
        while x + step <= limit and window_ok(words, raw, sign * (x + step), gap_bits, fmt, **kw):
            x += step
        out.append(sign * round(x, 3))
    return tuple(out)


# ---------------------------------------------------------------------------
# U02: spaced frames, a slowly fed transmitter
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("baud,gap,pace", [(115200, 0.5, 700), (115200, 1.0, 5000), (115200, 3.0, 17000),
                                           (1_000_000, 1.0, 900), (1_000_000, 0.5, 3000), (9600, 1.0, 60000)])
def test_u02_spaced_frames_and_a_slow_host(baud, gap, pace):
    """RX frames separated by `gap` idle bits; TX words arrive one per `pace` clocks, so frames start on the grid
    with idle line between them (grid fit exact, monitor clean)."""
    raw = period_word(baud)
    r = duplex(fw_words(), raw, gap_bits=gap, tx_pace=pace)
    assert duplex_problems(r) == []


# ---------------------------------------------------------------------------
# U03: loopback
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("baud,fmt", [(115200, "8N1"), (1_000_000, "8N1"), (9600, "8N1"), (1_000_000, "8E1"),
                                      (115200, "8O2")])
def test_u03_loopback(baud, fmt):
    """TX wired to RX: the bytes the host pushes come back on C2H, in order, gapless, with no flags."""
    raw = period_word(baud)
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E, 0x81]
    r = duplex(fw_words(), raw, fmt=fmt, tx=data, rx=[], loop=True)
    assert r.rig.words_c2h() == data
    assert r.mon.received == data and r.mon.errors == []
    assert not (r.rig.mem(NFERR) or r.rig.mem(NPERR) or r.rig.mem(NDROP))


# ---------------------------------------------------------------------------
# U04: the sender-clock window.  RX_WINDOW[(baud, gap_bits)] = (lo, hi) in %: the measured, published limits (0.1 % steps)
# ---------------------------------------------------------------------------

RX_WINDOW = {                       # (baud, idle bits between frames) -> (lo, hi) in %; measured on the ISS, 0.1 % steps
    (1_000_000, 0.0): (-4.0, 5.6), (1_000_000, 1.0): (-5.4, 5.6),
    (921_600, 0.0): (-4.1, 5.4), (921_600, 1.0): (-5.4, 5.5),
    (460_800, 0.0): (-4.6, 5.4), (460_800, 1.0): (-5.5, 5.4),
    (230_400, 0.0): (-4.7, 5.5), (230_400, 1.0): (-5.4, 5.5),
    (115_200, 0.0): (-4.8, 5.5), (115_200, 1.0): (-5.5, 5.5),
    (57_600, 0.0): (-4.9, 5.5), (57_600, 1.0): (-5.5, 5.5),
    (38_400, 0.0): (-4.9, 5.5), (38_400, 1.0): (-5.5, 5.5),
    (19_200, 0.0): (-4.9, 5.5), (19_200, 1.0): (-5.5, 5.5),
    (9_600, 0.0): (-4.9, 5.5), (9_600, 1.0): (-5.5, 5.5),
}
# the parity formats (the 2-stop-bit sender of 8O2 already leaves one idle bit): (fmt, baud, idle bits) -> (lo, hi)
RX_WINDOW_P = {
    ("8E1", 1_000_000, 0.0): (-2.3, 4.9), ("8E1", 1_000_000, 1.0): (-4.9, 4.9),
    ("8E1", 115_200, 0.0): (-4.4, 5.0), ("8E1", 115_200, 1.0): (-4.9, 5.0),
    ("8O2", 1_000_000, 0.0): (-4.8, 5.0), ("8O2", 1_000_000, 1.0): (-4.8, 5.0),
    ("8O2", 115_200, 0.0): (-4.9, 4.9), ("8O2", 115_200, 1.0): (-4.9, 4.9),
}


@pytest.mark.parametrize("baud,gap", [(b, g) for b in FAST_BAUDS for g in (0.0, 1.0)])
def test_u04_sender_clock_window(baud, gap):
    raw = period_word(baud)
    lo, hi = RX_WINDOW[(baud, gap)]
    w = fw_words()
    for edge in (lo, hi):
        assert window_ok(w, raw, edge, gap), f"{baud} baud gap {gap}: not exact at the published {edge:+.1f} %"
    for edge in (lo - 0.1, hi + 0.1):
        assert not window_ok(w, raw, edge, gap), f"{baud} baud gap {gap}: still exact at {edge:+.1f} %"
    print(f"U04 {baud:>7} baud, gap {gap}: sender window {lo:+.1f} % .. {hi:+.1f} %")


@pytest.mark.parametrize("fmt,baud,gap", list(RX_WINDOW_P))
def test_u04_sender_clock_window_parity_formats(fmt, baud, gap):
    raw = period_word(baud)
    lo, hi = RX_WINDOW_P[(fmt, baud, gap)]
    w = fw_words()
    for edge in (lo, hi):
        assert window_ok(w, raw, edge, gap, fmt), f"{fmt} {baud} baud gap {gap}: not exact at the published {edge:+.1f} %"
    for edge in (lo - 0.1, hi + 0.1):
        assert not window_ok(w, raw, edge, gap, fmt), f"{fmt} {baud} baud gap {gap}: still exact at {edge:+.1f} %"
    print(f"U04 {fmt} {baud:>7} baud, gap {gap}: sender window {lo:+.1f} % .. {hi:+.1f} %")


@pytest.mark.parametrize("fmt", list(FMTS))
def test_u04_two_percent_everywhere(fmt):
    """The header's universal guarantee for error-free streams: a sender within +-2 % is received exactly in every format, gapless,
    at the rate where the margin is thinnest (1 Mbaud) and at 115200 (after an error or a drop the window is narrower: U11)."""
    for baud in (1_000_000, 115200):
        raw = period_word(baud)
        for edge in (-2.0, 2.0):
            assert window_ok(fw_words(), raw, edge, 0.0, fmt, phases=(0, 1)), (fmt, baud, edge)


# ---------------------------------------------------------------------------
# U05: frame formats
# ---------------------------------------------------------------------------

FMT_TX = [0x55, 0xA3, 0x00, 0xFF, 0x01, 0x80, 0x7E]
FMT_RX = [0xC3, 0x00, 0xFF, 0x5A, 0x07, 0xE0, 0x81]


@pytest.mark.parametrize("baud", [115200, 1_000_000])
@pytest.mark.parametrize("fmt", list(FMTS))
def test_u05_formats(fmt, baud):
    """TX: the monitor configured for the same format decodes the frames (parity, 1 or 2 stop bits), pad edges on the
    grid; RX: the sender's frames come back as bytes with no flags.  Gapless both ways."""
    raw = period_word(baud)
    r = duplex(fw_words(), raw, fmt=fmt, tx=FMT_TX, rx=FMT_RX)
    assert duplex_problems(r, FMT_TX, FMT_RX) == []


# ---------------------------------------------------------------------------
# U06: errors and counters.  The scenarios take the firmware words (the mutants run them too) and assert.
# ---------------------------------------------------------------------------

def problems_of(fn, *a, **kw):
    """Run a scenario; its first failure (or a crash of a broken mutant) as a one-item list, [] when it holds."""
    try:
        fn(*a, **kw)
    except (AssertionError, TimeoutError) as e:     # a failed assertion, or the rig's own no-completion error; anything else propagates
        return [f"{type(e).__name__}: {str(e).splitlines()[0][:160] if str(e) else ''}"]
    return []


def _frame_rig(words, raw, fmt="8N1", drain=True, txq=()):
    fbits, par, stop = FMTS[fmt]
    rig = Rig(words, raw | (fbits << 29), drain=drain, txq=txq)
    drv = UartDriver(rig.bus, RX, raw / 256, parity=par, stop_bits=stop)
    return rig, drv


def _counters(rig):
    return (rig.mem(NFERR), rig.mem(NPERR), rig.mem(NDROP))


def scn_framing_error(words):
    """A byte whose stop bit is low arrives as 0x100 | byte and is counted; the next frame is exact."""
    raw = period_word(115200)
    P = raw / 256
    for ph in (0, 1):
        rig, drv = _frame_rig(words, raw)
        bad = drv.frame_levels(0x42)
        bad[-1] = 0
        seq = drv.frame_levels(0x41) + bad + [1] + drv.frame_levels(0x43)

        async def main():
            await rig.wait(600 + ph)
            await drive_levels(rig.bus, RX, seq, P)
            await rig.wait(3 * P)
        rig.run(main())
        assert rig.words_c2h() == [0x41, 0x142, 0x43], [hex(x) for x in rig.words_c2h()]
        assert _counters(rig) == (1, 0, 0), _counters(rig)


def scn_glitch_and_break(words):
    """A low pulse of 0.3 bit (start bit sampled high) is reported as 0x1FF and the receiver is deaf for the frame it
    thinks it saw; a break (line low for 12 bits) is one 0x100 word; both are counted and the next frame is exact."""
    raw = period_word(115200)
    P = raw / 256
    rig, drv = _frame_rig(words, raw)

    async def main():
        await rig.wait(600)
        rig.bus.set_input(RX, 0)
        await rig.wait(0.3 * P)
        rig.bus.set_input(RX, 1)
        await rig.wait(11 * P)
        await drive_levels(rig.bus, RX, drv.frame_levels(0x55), P)
        await rig.wait(2 * P)
        await drive_levels(rig.bus, RX, [0] * 12 + [1], P)
        await rig.wait(P)
        await drive_levels(rig.bus, RX, drv.frame_levels(0x77), P)
        await rig.wait(3 * P)
    rig.run(main())
    assert rig.words_c2h() == [0x1FF, 0x55, 0x100, 0x77], [hex(x) for x in rig.words_c2h()]
    assert _counters(rig) == (2, 0, 0), _counters(rig)


def scn_parity_error(words, fmt, baud):
    """A frame with a wrong parity bit arrives as 0x200 | byte and is counted in NPERR; good frames around it are exact; a
    frame with a bad stop bit AND a wrong parity bit is a framing error only (0x100), gapless at 1 Mbaud included."""
    raw = period_word(baud)
    P = raw / 256
    for ph in (0, 1):
        rig, drv = _frame_rig(words, raw, fmt)
        both = drv.frame_levels(0x3C)
        both[1 + 8] ^= 1
        both[len(both) - FMTS[fmt][2]:] = [0] * FMTS[fmt][2]

        async def main():
            await rig.wait(600 + ph)
            await drv.send_exact([0x31, 0x32])
            await drv.send_exact([0x33, 0xE7], parity_error=True)
            await drv.send_exact([0x34])
            await drive_levels(rig.bus, RX, both + [1], P)
            await drv.send_exact([0x35])
            await rig.wait(3 * P)
        rig.run(main())
        assert rig.words_c2h() == [0x31, 0x32, 0x233, 0x2E7, 0x34, 0x13C, 0x35], [hex(x) for x in rig.words_c2h()]
        assert _counters(rig) == (1, 2, 0), _counters(rig)


def scn_second_stop_bit(words):
    """The receiver looks at the first stop bit only: a sender with two stop bits, and a sender with one into the 8N2
    format, are both exact, gapless."""
    raw = period_word(1_000_000)
    for fmt_fw, stop_peer in (("8N1", 2), ("8N2", 1), ("8N2", 2)):
        rig, _ = _frame_rig(words, raw, fmt_fw)
        drv = UartDriver(rig.bus, RX, raw / 256, stop_bits=stop_peer)

        async def main():
            await rig.wait(600)
            await drv.send_exact(DATA_RX + [0x00, 0xFF])
            await rig.wait(1500)
        rig.run(main())
        assert rig.words_c2h() == DATA_RX + [0x00, 0xFF], (fmt_fw, stop_peer, [hex(x) for x in rig.words_c2h()])


def scn_c2h_full(words):
    """The host does not drain: the FIFO takes 4 words, the next 3 frames are dropped and counted (PUSHNB), none is
    misframed; once the host pops, the following frames arrive."""
    for fmt, baud in (("8N1", 115200), ("8E1", 1_000_000)):
        raw = period_word(baud)
        rig, drv = _frame_rig(words, raw, fmt, drain=False)
        data = [0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16]

        async def main():
            await rig.wait(600)
            await drv.send_exact(data)
            await rig.wait(2 * raw / 256)
            rig.first = []
            while (w := rig.m.pop()) is not None:
                rig.first.append(w)
            await drv.send_exact([0x20, 0x21])
            await rig.wait(3 * raw / 256)
            rig.second = []
            while (w := rig.m.pop()) is not None:
                rig.second.append(w)
        rig.run(main())
        assert rig.first == data[:4], [hex(x) for x in rig.first]
        assert rig.second == [0x20, 0x21], [hex(x) for x in rig.second]
        assert _counters(rig) == (0, 0, 3), (fmt, baud, _counters(rig))


@pytest.mark.parametrize("scn", [scn_framing_error, scn_glitch_and_break, scn_second_stop_bit, scn_c2h_full])
def test_u06_error_scenarios(scn):
    scn(fw_words())


@pytest.mark.parametrize("fmt", ["8E1", "8O1", "8E2", "8O2"])
@pytest.mark.parametrize("baud", [115200, 1_000_000])
def test_u06_parity_error(fmt, baud):
    scn_parity_error(fw_words(), fmt, baud)


# ---------------------------------------------------------------------------
# U07: the period floors and the guard
# ---------------------------------------------------------------------------

_rnd = random.Random(20261018)
FLOOR_DATA = WORST + [_rnd.randrange(256) for _ in range(10)]
PEER1 = {"8N1": "8N1", "8N2": "8N1", "8E1": "8E1", "8O1": "8O1", "8E2": "8E1", "8O2": "8O1"}     # the same, one stop bit


def floor_exact(words, p_clocks, fmt, gap_bits=0.0, phases=(0, 1, 2, 3)):
    """Gapless frames from a ONE-stop-bit sender at the 24.8 period `p_clocks`, into the firmware set to `fmt`: every byte
    of FLOOR_DATA exact at every start phase."""
    raw = round(p_clocks * 256)
    return all(rx_exact(words, raw, FLOOR_DATA, gap_bits=gap_bits, phase=ph, fmt=fmt, peer_fmt=PEER1[fmt])
               for ph in phases)


@pytest.mark.parametrize("fmt", ["8N1", "8N2"])
def test_u07_floor_n_holds_and_fails_one_clock_below(fmt):
    assert floor_exact(fw_words(), PMIN["N"], fmt)
    assert not floor_exact(noguard_words(), PMIN["N"] - 1, fmt)


@pytest.mark.parametrize("fmt", ["8E1", "8O1", "8E2", "8O2"])
def test_u07_floor_p_holds_and_fails_one_clock_below(fmt):
    assert floor_exact(fw_words(), PMIN["P"], fmt)
    assert not floor_exact(noguard_words(), PMIN["P"] - 1, fmt)


@pytest.mark.parametrize("fmt,gap,floor", [("8N1", 0.5, 17), ("8N1", 1.0, 17), ("8E1", 0.5, 25), ("8E1", 1.0, 19)])
def test_u07_spaced_frames_work_below_the_gapless_floor(fmt, gap, floor):
    """With idle bits between the frames the receiver keeps working below the gapless floor (the RTL gives the same numbers,
    test_fw_uart_spaced_floor; the program's guard stays at the gapless floor): exact at `floor`, not one clock below."""
    assert floor_exact(noguard_words(), floor, fmt, gap_bits=gap)
    assert not floor_exact(noguard_words(), floor - 1, fmt, gap_bits=gap)


def scn_guard(words, fmt, floor):
    """Thread 0 halts 1 and starts nothing below the floor: thread 1 stays blocked, the pin stays high, no word reaches the
    host.  At the floor itself the program starts."""
    fb = FMTS[fmt][0]
    for raw in (0, 1, floor * 256 - 1, (floor - 1) * 256):
        rig = Rig(words, raw | (fb << 29))
        for _ in range(3000):
            rig.tick()
        assert rig.m.threads[0].halted and rig.m.haltcode(0) == 1, f"raw {raw}: thread 0 did not halt 1"
        assert not rig.m.threads[1].halted
        assert rig.bus.resolved(TX) == 1 and not [e for e in tx_edges(rig, after=10) if e[1] == 0], raw
        assert rig.c2h == []
    rig = Rig(words, floor * 256 | (fb << 29))
    for _ in range(3000):
        rig.tick()
    assert not rig.m.threads[0].halted, "refused the floor itself"


@pytest.mark.parametrize("fmt,floor", [("8N1", PMIN["N"]), ("8N2", PMIN["N"]), ("8E1", PMIN["P"]), ("8O2", PMIN["P"])])
def test_u07_guard_refuses_a_period_below_the_floor(fmt, floor):
    scn_guard(fw_words(), fmt, floor)


# ---------------------------------------------------------------------------
# U08: word 0, a restart
# ---------------------------------------------------------------------------

def scn_word0(words, fmt, raw):
    """Bits [28:0] are SPER's value for both serializers, bits [31:29] never reach it; HALF = round(P / 2)."""
    fb = FMTS[fmt][0]
    rig = Rig(words, raw | (fb << 29))
    for _ in range(600):
        rig.tick()
    m = rig.m
    assert not m.threads[0].halted
    assert m.ser[0].period == raw and m.ser[1].period == raw, (m.ser[0].period, m.ser[1].period)
    assert m.regs(0)[6] == (raw + 256) >> 9
    assert m.regs(0)[4] == 1 - ((fb >> 1) & 1)
    assert rig.mem(CFGW) == raw | (fb << 29)


@pytest.mark.parametrize("fmt", list(FMTS))
@pytest.mark.parametrize("raw", [PMIN["N"] * 256, PMIN["P"] * 256, 123_456_789, (1 << 29) - 1, period_word(300)])
def test_u08_word0_fields(fmt, raw):
    if FMTS[fmt][1] and raw < PMIN["P"] * 256:
        pytest.skip("below the parity floor: the guard halts 1 (U07)")
    scn_word0(fw_words(), fmt, raw)


def test_u08_restart_at_another_rate_and_format():
    """The host's baud change: thread resets, a new word 0, run again -- no chip reset.  115200 8N1 then 9600 8E1 then
    1 Mbaud 8O2 then 460800 8N2: each session exact, the counters zeroed, the pin never dips."""
    rig = None
    for baud, fmt in ((115200, "8N1"), (9600, "8E1"), (1_000_000, "8O2"), (460800, "8N2")):
        raw = period_word(baud)
        tx, rx = [0x21, 0xDE, 0x00], [0x42, 0x00, 0xFF]
        r = duplex(fw_words(), raw, fmt=fmt, tx=tx, rx=rx, rig=rig)
        rig = r.rig
        assert duplex_problems(r, tx, rx) == [], (baud, fmt)
        falls = [t for t, v in tx_edges(rig, after=r.t_start) if v == 0]       # no falling edge before the first frame
        assert falls and falls[0] >= r.t_start + 40


def scn_restart_mid_frame(words, mid):
    """A restart in the middle of a frame (the receiver inside its SIN, or the transmitter inside a word) at 9600 baud, to
    115200: the new session starts clean (SSTOP of both units): the first frames are exact, no stray word, no stray edge."""
    raw1, raw2 = period_word(9600), period_word(115200)
    P1, P2 = raw1 / 256, raw2 / 256
    rig = Rig(words, raw1, txq=[0x55, 0xAA, 0x0F] if mid == "tx" else [])
    drv2 = UartDriver(rig.bus, RX, P2)
    box = {}

    async def main():
        await rig.wait(600)
        if mid == "rx":
            rig.bus.set_input(RX, 0)                    # a start bit and a few bits of an abandoned frame
            await rig.wait(3.6 * P1)
            rig.bus.set_input(RX, 1)
            await rig.wait(0.2 * P1)
        else:
            await rig.wait(4.5 * P1)                    # the first TX frame is in its fifth bit
        rig.restart(raw2, txq=[0x21, 0xDE, 0x100])
        box["mon"] = UartMonitor(rig.bus, TX, P2, tolerance=1.0 / P2, resync=True)
        rig.add(box["mon"].run())
        await rig.wait(900)
        await drv2.send_exact([0xC3, 0x00, 0xFF])
        await rig.wait(3 * P2 + 3000)
    rig.run(main())
    mon = box["mon"]
    assert rig.words_c2h() == [0xC3, 0x00, 0xFF], [hex(x) for x in rig.words_c2h()]
    assert mon.received == [0x21, 0xDE] and mon.errors == [], (mon.received, [str(e) for e in mon.errors[:2]])
    assert _counters(rig) == (0, 0, 0)


@pytest.mark.parametrize("mid", ["rx", "tx"])
def test_u08_restart_in_the_middle_of_a_frame(mid):
    scn_restart_mid_frame(fw_words(), mid)


def test_u08_thread_1_waits_for_the_configuration():
    scn_thread0_starts_late(fw_words())


def scn_time_wrap(words, baud, back):
    """TIME wraps (2^32 clocks = 85.9 s) in the middle of the run: `back` clocks before the wrap the machine starts.  The
    transmitter's grid (a timeline anchored once, compared modulo 2^32), the watcher stamps and the receiver's sample times
    all cross it: exact."""
    raw = period_word(baud)
    r = duplex(words, raw, time0=(1 << 32) - back)
    assert duplex_problems(r) == []


@pytest.mark.parametrize("baud,back", [(115200, 1200), (115200, 2600), (1_000_000, 700), (1_000_000, 1500), (9600, 40000)])
def test_u10_time_wrap_in_the_middle_of_the_run(baud, back):
    scn_time_wrap(fw_words(), baud, back)


# ---------------------------------------------------------------------------
# U08 (continued): what survives a thread reset, and the order of word 0 and run
# ---------------------------------------------------------------------------

def scn_stale_signal(words):
    """The signal flags survive a thread reset: a session that runs thread 0 alone leaves SIG_TX set.  Every session after it
    (both threads) must still transmit ITS OWN format -- 8E1 (thread 0 alone) -> 8N1 -> 8O2 -> 8N2 -- not the previous
    session's, with TX and RX exact."""
    raw = period_word(115200)
    # the three host orders: word 0 before the run command / 1500 clocks after it (thread 0 waits in POP) / thread 0 started 400
    # clocks after thread 1
    for cfg_delay, delay0, rx_start in ((0, 0, None), (1500, 0, 2600), (0, 400, 1000)):
        rig = Rig(words, raw | (FMTS["8E1"][0] << 29))
        rig.m.threads[1].run = False                               # an RX-only host
        for _ in range(2000):
            rig.tick()
        assert rig.m.signals & 1, "the RX-only session should have left SIG_TX set"
        for fmt in ("8N1", "8O2", "8N2"):
            r = duplex(words, raw, fmt=fmt, rig=rig, cfg_delay=cfg_delay, delay0=delay0, rx_start=rx_start)
            probs = duplex_problems(r)
            assert probs == [], (cfg_delay, delay0, fmt, probs)


def test_u08_a_stale_signal_is_not_taken():
    scn_stale_signal(fw_words())


def scn_cfg_pushed_late(words):
    """The host runs both threads first and pushes word 0 afterwards (thread 0 waits in POP): thread 1 still waits for it."""
    r = duplex(words, period_word(115200), cfg_delay=1500, rx_start=2600)
    assert duplex_problems(r) == []


def test_u08_word_0_may_come_after_run():
    scn_cfg_pushed_late(fw_words())


def scn_leftover_words(words):
    """H2C and C2H survive a thread reset: a word left in H2C is taken as word 0 by the next session (a byte or 0x100 is below the
    floor: thread 0 halts 1; an end word such as 0x12345 is a 291-clock period), and a word left in C2H is still there.  This is
    why the header's restart procedure ends the transmitter and pops C2H empty first."""
    raw = period_word(115200)
    for leftover in (0x55, 0x100, 0x12345):
        rig = Rig(words, raw, drain=False, txq=[0x100])            # thread 1 ends at once and halts 0: nobody pops H2C any more
        drv = UartDriver(rig.bus, RX, raw / 256)

        async def main():
            await rig.wait(600)
            await drv.send_exact([0x77])
            await rig.wait(3 * raw / 256)
        rig.run(main())
        assert rig.m.threads[1].halted and rig.m.haltcode(1) == 0
        assert rig.m.push(leftover)
        rig.restart(raw)
        for _ in range(3000):
            rig.tick()
        if leftover < 0x10000:
            assert rig.m.threads[0].halted and rig.m.haltcode(0) == 1, (hex(leftover), "should be taken as a period below the floor")
        else:
            assert not rig.m.threads[0].halted and rig.m.ser[0].period == leftover, hex(leftover)
        assert rig.m.pop() == 0x77, "the C2H word of the abandoned session is still there"


def test_u08_both_fifos_survive_a_thread_reset():
    scn_leftover_words(fw_words())


# ---------------------------------------------------------------------------
# U11: the frame after an error or a drop.  The receiver's way back to its WAITE costs more on these paths (header), so the
# GAPLESS frame right after a parity error or a dropped frame is exact only from RECOVERY clocks per bit, above the floors.
# ---------------------------------------------------------------------------

DROP_DATA = [0x10, 0x11, 0x12, 0x13, 0x00, 0x7F, 0x55, 0x01]
RECOVERY = {"drop": {"N": 33, "P": 45}, "parity": {"P": 45}}       # clocks per bit, published
# the sender-clock window (lo, hi in % of the programmed period) of the frames after a parity error / a drop at 1 Mbaud, gapless
# (0.1 % steps, four phases).  The fast-sender edge is narrower than a clean stream's (8N1 -4.0, 8E1 -2.3 %); the slow side is not
RX_WINDOW_AFTER = {("parity", "8E1"): (-1.0, 5.0), ("parity", "8O1"): (-1.0, 4.9), ("drop", "8E1"): (-0.9, 5.0), ("drop", "8N1"): (-3.4, 5.6)}


def _recovery_rig(words, raw, fmt, drain):
    """The firmware set to `fmt`, a peer with ONE stop bit (the gapless worst case) of the same parity."""
    rig = Rig(words, raw | (FMTS[fmt][0] << 29), drain=drain)
    _, par, stop = FMTS[PEER1[fmt]]
    return rig, UartDriver(rig.bus, RX, raw / 256, parity=par, stop_bits=stop)


def _pop_all(rig):
    out = []
    while (w := rig.m.pop()) is not None:
        out.append(w)
    return out


def drop_recovers(words, p, fmt, ph, scale=1.0):
    """Gapless frames at `p` clocks per bit (a sender `scale` times too slow), nobody drains C2H: the first 4 arrive, the next 4
    are dropped (every dropped frame is followed at once by the next one); the host then drains and the next frames arrive
    exact.  Counters (0, 0, 4)."""
    raw = round(p * 256)
    rig, drv = _recovery_rig(words, raw, fmt, drain=False)
    box = {}

    async def main():
        await rig.wait(600 + ph)
        await drv.send_exact(DROP_DATA, scale=scale)
        await rig.wait(2 * p)
        box["first"] = _pop_all(rig)
        await rig.wait(12 * p)
        await drv.send_exact([0x20, 0x21])
        await rig.wait(3 * p)
        box["second"] = _pop_all(rig)
    rig.run(main())
    return box["first"] == DROP_DATA[:4] and box["second"] == [0x20, 0x21] and _counters(rig) == (0, 0, 4)


def parity_recovers(words, p, fmt, ph, scale=1.0):
    """A gapless burst [0x31, 0x33 with a wrong parity bit, 0x00, 0x7F]: C2H [0x31, 0x233, 0x00, 0x7F], counters (0, 1, 0)."""
    raw = round(p * 256)
    rig, drv = _recovery_rig(words, raw, fmt, drain=True)
    seq = []
    for v in (0x31, 0x33, 0x00, 0x7F):
        f = drv.frame_levels(v)
        if v == 0x33:
            f[9] ^= 1
        seq += f

    async def main():
        await rig.wait(600 + ph)
        await drive_levels(rig.bus, RX, seq, p * scale)
        await rig.wait(3 * p)
    rig.run(main())
    return rig.words_c2h() == [0x31, 0x233, 0x00, 0x7F] and _counters(rig) == (0, 1, 0)


def ferr_recovers(words, p, fmt, ph, scale=1.0):
    """A frame with a low stop bit, ONE idle bit, then gapless frames: [0x31, 0x133, 0x00, 0x7F, 0x55], counters (1, 0, 0).  (Without the
    idle bit there is no edge to start the next frame: the line is low from the stop bit into the next start bit.)"""
    raw = round(p * 256)
    rig, drv = _recovery_rig(words, raw, fmt, drain=True)
    seq = []
    for v in (0x31, 0x33, 0x00, 0x7F, 0x55):
        f = drv.frame_levels(v)
        if v == 0x33:
            f[-1] = 0
            f += [1]
        seq += f

    async def main():
        await rig.wait(600 + ph)
        await drive_levels(rig.bus, RX, seq, p * scale)
        await rig.wait(3 * p)
    rig.run(main())
    return rig.words_c2h() == [0x31, 0x133, 0x00, 0x7F, 0x55] and _counters(rig) == (1, 0, 0)


def recovers(fn, words, p, fmt, scale=1.0, phases=range(4)):
    """True when `fn` holds at every start phase (False: it fails at one phase at least)."""
    return all(fn(words, p, fmt, ph, scale) for ph in phases)


@pytest.mark.parametrize("fmt", list(FMTS))
def test_u11_gapless_frames_after_a_dropped_frame(fmt):
    """Exact at every start phase from RECOVERY['drop'] clocks per bit, NOT exact one clock below (at a phase at least), and
    not exact at the period floor either: between the two the burst after a drop can be misframed."""
    k = kind(fmt)
    th = RECOVERY["drop"][k]
    w = fw_words()
    assert recovers(drop_recovers, w, th, fmt), f"{fmt}: not exact at the published {th} clocks"
    assert not recovers(drop_recovers, w, th - 1, fmt), f"{fmt}: still exact one clock below, at {th - 1}"
    assert not recovers(drop_recovers, w, PMIN[k], fmt), f"{fmt}: exact at the floor {PMIN[k]}, the header says it can misframe"


@pytest.mark.parametrize("fmt", ["8E1", "8O1", "8E2", "8O2"])
def test_u11_gapless_frames_after_a_parity_error(fmt):
    th = RECOVERY["parity"]["P"]
    w = fw_words()
    assert recovers(parity_recovers, w, th, fmt), f"{fmt}: not exact at the published {th} clocks"
    assert not recovers(parity_recovers, w, th - 1, fmt), f"{fmt}: still exact one clock below, at {th - 1}"
    assert not recovers(parity_recovers, w, PMIN["P"], fmt), f"{fmt}: exact at the floor {PMIN['P']}, the header says it can misframe"


@pytest.mark.parametrize("fmt", ["8N1", "8E1", "8O1"])
def test_u11_frames_after_a_low_stop_bit_and_one_idle_bit_are_exact_at_the_floor(fmt):
    assert recovers(ferr_recovers, fw_words(), PMIN[kind(fmt)], fmt)


@pytest.mark.parametrize("what,fmt", list(RX_WINDOW_AFTER))
def test_u11_sender_window_after_an_error_at_1_mbaud(what, fmt):
    """The frames after an error or a drop take a narrower fast-sender window than a clean stream (published, 0.1 % steps, gapless
    at 1 Mbaud): exact at both edges and half way in, not at the next 0.1 % step beyond either."""
    fn = {"parity": parity_recovers, "drop": drop_recovers}[what]
    lo, hi = RX_WINDOW_AFTER[(what, fmt)]
    w = fw_words()
    for x in (0.0, lo / 2, lo, hi / 2, hi):
        assert recovers(fn, w, 50, fmt, scale=1 + x / 100), f"{what} {fmt}: not exact at {x:+.2f} %"
    for x in (lo - 0.1, hi + 0.1):
        assert not recovers(fn, w, 50, fmt, scale=1 + x / 100), f"{what} {fmt}: still exact at {x:+.1f} %"
    print(f"U11 {what} {fmt} 1 Mbaud gapless: window {lo:+.1f} % .. {hi:+.1f} % after the error")


# clocks from SIN's return to the receiver's WAITE again (the re-arm), per path; a slot is 2 clocks: a parity error or a drop
# costs 4 slots (8 clocks) more than a good frame, a low stop bit 5 (8N1/8N2), a start glitch 4 (8N1/8N2); in the parity formats the
# framing errors cost none (their path skips the parity work)
REARM = {"N": {"good": 14, "stop": 24, "glitch": 22, "drop": 22},
         "P": {"good": 26, "stop": 24, "glitch": 22, "parity": 34, "drop": 34}}


def rearm_clocks(words, fmt, what, p=50, ph=0):
    """Clocks from SIN's return to the receiver's WAITE again, for the path `what`, from thread 0's PC (traced every clock): the
    long dwells of the PC are the WAITE (waiting for a start bit) and the SIN."""
    raw = p * 256
    rig, drv = _recovery_rig(words, raw, fmt, drain=(what != "drop"))
    f = drv.frame_levels(0x3C)
    if what == "stop":
        f[-1] = 0
    elif what == "parity":
        f[9] ^= 1
    pcs = []
    tick0 = rig.tick

    def tick():
        pcs.append(rig.m.threads[0].pc)
        tick0()
    rig.tick = tick

    async def main():
        await rig.wait(600 + ph)
        if what == "glitch":
            rig.bus.set_input(RX, 0)
            await rig.wait(0.3 * p)
            rig.bus.set_input(RX, 1)
        else:
            seq = f
            if what == "drop":                                     # C2H holds 4 words: the fifth frame is dropped
                seq = sum((drv.frame_levels(b) for b in (0x10, 0x11, 0x12, 0x13)), []) + f
            await drive_levels(rig.bus, RX, seq + [1, 1], p)
        await rig.wait(14 * p)
    rig.run(main())
    dwells, start = [], 0                                          # (pc, first clock, length) of every stay of the PC >= 30 clocks
    for i in range(1, len(pcs) + 1):
        if i == len(pcs) or pcs[i] != pcs[start]:
            if i - start >= 30:
                dwells.append((pcs[start], start, i - start))
            start = i
    waite_pc = dwells[0][0]
    sin_pc = next(pc for pc, _, _ in dwells if pc != waite_pc)
    leave = max(st + n for pc, st, n in dwells if pc == sin_pc)    # the last SIN returns
    back = next(i for i in range(leave, len(pcs)) if pcs[i] == waite_pc)
    return back - leave


@pytest.mark.parametrize("fmt", list(FMTS))
def test_u11_rearm_cost_of_every_receiver_path(fmt):
    """The header's table: clocks from SIN's return to the WAITE for a good frame, a low stop bit, a start glitch, a parity error and
    a dropped frame (8N1/8N2 and the parity formats), exact on the deterministic ISS, at two start phases."""
    k = kind(fmt)
    got = {what: {rearm_clocks(fw_words(), fmt, what, ph=ph) for ph in (0, 1)} for what in REARM[k]}
    print(f"U11 re-arm clocks {fmt}: " + ", ".join(f"{w} {sorted(v)}" for w, v in got.items()))
    assert got == {what: {n} for what, n in REARM[k].items()}


# ---------------------------------------------------------------------------
# U12: the latency of the C2H word of a good frame, over eight start phases
# ---------------------------------------------------------------------------

def latency_range(words, baud, fmt, data=DATA_RX, phases=range(8)):
    """(min, max) clocks from the centre of the stop bit to the C2H word, over `phases` start phases of gapless frames."""
    raw = period_word(baud)
    lat = []
    for ph in phases:
        r = rx_run(words, raw, data, fmt=fmt, phase=ph)
        assert r.rig.words_c2h() == list(data), (baud, fmt, ph, [hex(x) for x in r.rig.words_c2h()])
        lat += rx_latencies(r)
    return min(lat), max(lat)


def latency_problems(words, cases=((1_000_000, "8N1"), (1_000_000, "8E1"))):
    out = []
    for baud, fmt in cases:
        lo, hi = latency_range(words, baud, fmt)
        k = kind(fmt)
        if hi > LATENCY[k]:
            out.append(f"{baud} {fmt}: C2H {hi:.2f} clocks after the stop-bit centre (published <= {LATENCY[k]})")
        if hi < LATENCY[k] - 2.5:
            out.append(f"{baud} {fmt}: the slowest phase is only {hi:.2f}: the published bound {LATENCY[k]} is looser than measured by > 2.5")
    return out


@pytest.mark.parametrize("baud", [1_000_000, 115200])
@pytest.mark.parametrize("fmt", ["8N1", "8E1", "8O2"])
def test_u12_latency_of_a_good_frame_over_eight_phases(fmt, baud):
    """Published: <= 19 clocks (31 with parity) after the centre of the stop bit.  Both sides: the slowest of eight start phases is
    within 2.5 clocks of the bound, so the bound cannot drift loose."""
    lo, hi = latency_range(fw_words(), baud, fmt)
    k = kind(fmt)
    print(f"U12 {baud:>7} {fmt}: C2H {lo:.2f} .. {hi:.2f} clocks after the stop-bit centre (published <= {LATENCY[k]})")
    assert hi <= LATENCY[k], f"{hi:.2f} > published {LATENCY[k]}"
    assert hi >= LATENCY[k] - 2.5, f"{hi:.2f}: the published bound {LATENCY[k]} is looser than measured by more than 2.5 clocks"


# ---------------------------------------------------------------------------
# U09: mutants of the firmware, built in-process, must all be killed by their designated checks
# ---------------------------------------------------------------------------

NOP = "        nop"
# the two halves of thread 1's wait before WAITSIGC (the lines, whatever their comments say)
T1_WAIT_THREAD0 = re.compile(r"^t1wait: rdstat  r1[^\n]*\n        bbc     r1, 11, t1wait[^\n]*\n", re.M)
T1_WAIT_SIGCLR = re.compile(r"^        rdtime  r1\n        waitt   r1, 64[^\n]*\n", re.M)


def _killer_duplex(w):
    out = []
    for baud in (1_000_000, 9600):
        r = duplex(w, period_word(baud))
        out += duplex_problems(r)
        if out:
            break
    return out


def scn_thread0_starts_late(words):
    """Thread 0 starts 400 clocks after thread 1: the transmitter still waits for the configuration."""
    r = duplex(words, period_word(115200), delay0=400, rx_start=1000)
    assert duplex_problems(r) == []


def _killer_rx(w):
    for baud in (1_000_000, 115200):
        for ph in (0, 1):
            for gap in (0.0, 2.0):
                if not rx_exact(w, period_word(baud), WORST, phase=ph, gap_bits=gap):
                    return [f"RX not exact at {baud} baud, gap {gap}"]
    return []


def _killer_tx_grid(w):
    for baud in (1_000_000, 9600):
        r = duplex(w, period_word(baud), rx=[])
        if (p := duplex_problems(r, rx=[])):
            return p
    return []


def _killer_window(w):
    raw = period_word(1_000_000)
    lo, hi = RX_WINDOW[(1_000_000, 0.0)]
    probs = []
    for edge in (lo, hi):
        if not window_ok(w, raw, edge, 0.0):
            probs.append(f"not exact at the published {edge:+.1f} %")
    for edge in (lo - 0.1, hi + 0.1):
        if window_ok(w, raw, edge, 0.0):
            probs.append(f"still exact at {edge:+.1f} %")
    return probs


def _killer_fmt(fmt, baud=115200):
    def k(w):
        r = duplex(w, period_word(baud), fmt=fmt, tx=FMT_TX, rx=FMT_RX)
        return duplex_problems(r, FMT_TX, FMT_RX)
    return k


KILLERS = {
    "DUPLEX": _killer_duplex,
    "LATE0": lambda w: problems_of(scn_thread0_starts_late, w),
    "RX": _killer_rx,
    "TXGRID": _killer_tx_grid,
    "WINDOW": _killer_window,
    "FERR": lambda w: problems_of(scn_framing_error, w),
    "GLITCH": lambda w: problems_of(scn_glitch_and_break, w),
    "DROP": lambda w: problems_of(scn_c2h_full, w),
    "PERR": lambda w: problems_of(scn_parity_error, w, "8E1", 115200) or problems_of(scn_parity_error, w, "8O1", 115200),
    "GUARD_N": lambda w: problems_of(scn_guard, w, "8N1", PMIN["N"]),
    "GUARD_P": lambda w: problems_of(scn_guard, w, "8E1", PMIN["P"]),
    "WORD0": lambda w: problems_of(scn_word0, w, "8O2", 123_456_789),
    "F8N2": _killer_fmt("8N2"),
    "F8E1": _killer_fmt("8E1"),
    "F8O1": _killer_fmt("8O1"),
    "RESTART_RX": lambda w: problems_of(scn_restart_mid_frame, w, "rx"),
    "RESTART_TX": lambda w: problems_of(scn_restart_mid_frame, w, "tx"),
    "STALE": lambda w: problems_of(scn_stale_signal, w),
    "LATECFG": lambda w: problems_of(scn_cfg_pushed_late, w),
    "DROP_REC": lambda w: [] if recovers(drop_recovers, w, RECOVERY["drop"]["N"], "8N1")
                          else [f"8N1: the burst after a drop is not exact at the published {RECOVERY['drop']['N']} clocks"],
    "PERR_REC": lambda w: [] if recovers(parity_recovers, w, RECOVERY["parity"]["P"], "8E1")
                          else [f"8E1: the burst after a parity error is not exact at the published {RECOVERY['parity']['P']} clocks"],
    "LATENCY": latency_problems,
}

# name, edits [(text to find (exactly once), replacement)], designated killer checks (each must fail)
MUTANTS = [
    ("half_is_a_whole_bit", [("        srli    r6, r6, 9               ; HALF = round(period / 2) clocks",
                              "        srli    r6, r6, 8")], ("RX",)),
    ("half_is_a_quarter_bit", [("        srli    r6, r6, 9               ; HALF = round(period / 2) clocks",
                                "        srli    r6, r6, 10")], ("WINDOW",)),
    ("rx_period_ignored", [("        sper    0, r1\n", "        li      r2, 111111\n        sper    0, r2\n")], ("RX",)),
    ("tx_period_ignored", [("        sper    1, r1\n", "        li      r2, 111111\n        sper    1, r2\n")], ("TXGRID",)),
    ("tx_fraction_dropped", [("        sper    1, r1\n",
                              "        srli    r2, r1, 8\n        slli    r2, r2, 8\n        sper    1, r2\n")], ("TXGRID",)),
    ("watch_not_rearmed", [("        watch   RXPIN, W_FALL           ; re-arm at once: drops the data-bit edges, latches the "
                            "next start bit\n", NOP + "\n")], ("RX",)),
    ("receiver_not_stopped", [("        sstop   0\n        bbs     r3, 0, rxferr", "        bbs     r3, 0, rxferr")], ("RX",)),
    ("nine_samples", [("        sin     r3, 0, 10", "        sin     r3, 0, 9")], ("RX",)),
    ("stop_bit_not_checked", [("        bbc     r3, 9, rxferr           ; stop bit sampled 0\n", NOP + "\n")], ("FERR",)),
    ("start_bit_not_checked", [("        bbs     r3, 0, rxferr           ; start bit sampled 1\n", NOP + "\n")], ("GLITCH",)),
    ("framing_flag_missing", [("rxferr: bfe     r3, r3, 1, 8\n        ori     r3, r3, 0x100\n",
                               "rxferr: bfe     r3, r3, 1, 8\n")], ("FERR",)),
    ("framing_not_counted", [("        sw      r1, [r0 + NFERR]\n        b       rxput", "        b       rxput")], ("FERR",)),
    ("drop_not_counted", [("        sw      r7, [r0 + NDROP]\n        b       rx\n", "        b       rx\n")], ("DROP",)),
    ("tx_stop_bit_missing", [("txnp:   or      r1, r1, r3              ; stop bit(s)", "txnp:   nop")], ("DUPLEX",)),
    ("tx_second_stop_wrong", [("        slli    r3, r2, 1\n", "        slli    r3, r2, 0\n")], ("F8N2",)),
    ("tx_odd_parity_not_inverted", [("        xor     r2, r2, r4              ; odd parity: inverted", NOP)], ("F8O1",)),
    ("tx_parity_bit_misplaced", [("        slli    r2, r2, 8\n        or      r1, r1, r2", "        slli    r2, r2, 9\n"
                                  "        or      r1, r1, r2")], ("F8E1",)),
    ("rx_parity_not_checked", [("        beq     r2, r4, rppush          ; even: 1, odd: 0", "        b       rppush")], ("PERR",)),
    ("crc_not_configured", [("        crccfg  r0                      ; the CRC unit as a 1-bit running XOR: width 1, "
                             "polynomial 1\n        li      r2, 1\n        crcpoly r2\n", "")], ("PERR",)),
    ("rx_even_odd_swapped", [("        xori    r4, r4, 1               ; r4 = 1 for even parity, 0 for odd: what the XOR "
                              "of a valid frame's bits is", NOP)], ("F8E1", "F8O1")),
    ("guard_removed", [("pmin:   bltu    r1, r2, badper", "pmin:   nop")], ("GUARD_N", "GUARD_P")),
    ("guard_n_one_clock_low", [(".equ PMIN_N,  25 * 256", ".equ PMIN_N,  24 * 256")], ("GUARD_N",)),
    ("guard_p_one_clock_low", [(".equ PMIN_P,  37 * 256", ".equ PMIN_P,  36 * 256")], ("GUARD_P",)),
    ("drain_missing", [("drain:  sstat   r1, 1\n        bbs     r1, SS_TXBUSY, drain\n        bbs     r1, SS_HOLDFULL, drain\n",
                        "drain:\n")], ("DUPLEX",)),
    ("format_bits_reach_sper", [("        slli    r1, r1, 3\n        srli    r1, r1, 3               ; r1 = period (24.8)\n",
                                 "")], ("WORD0",)),
    ("tx_starts_unsynchronised", [("        waitsigc SIG_TX                 ; thread 0 has set up both serializers and stored "
                                   "word 0\n", "")], ("LATECFG",)),
    ("restart_leaves_receiver_armed", [("        sstop   0                       ; a restart (thread reset, new word 0) finds both "
                                        "units idle ...\n", "")], ("RESTART_RX",)),
    ("restart_leaves_transmitter_running", [("        sstop   1\n        sigclr  SIG_TX\n", "        sigclr  SIG_TX\n")],
     ("RESTART_TX",)),
    # thread 1 trusts a SIG_TX flag left by a session that ran thread 0 alone (the signals survive a thread reset); the lines are
    # deleted, not replaced by NOPs: thread 1 must reach its WAITSIGC before thread 0's SIGCLR, as the pre-fix program did
    ("t1_trusts_a_stale_signal", [(T1_WAIT_THREAD0, ""), (T1_WAIT_SIGCLR, "")], ("STALE",)),
    ("t1_does_not_wait_for_the_sigclr", [(T1_WAIT_SIGCLR, "")], ("STALE",)),
    ("t1_does_not_wait_for_thread_0_to_run", [(T1_WAIT_THREAD0, "")], ("STALE",)),
    # the error paths cost one slot more: the frame after a drop / a parity error needs a longer bit
    ("drop_path_one_slot_slower", [("        addi    r7, r7, 1               ; C2H full: the frame is dropped and counted\n",
                                    NOP + "\n        addi    r7, r7, 1\n")], ("DROP_REC",)),
    ("parity_error_path_one_slot_slower", [("        ori     r3, r3, 0x200           ; parity error\n",
                                            NOP + "\n        ori     r3, r3, 0x200\n")], ("PERR_REC",)),
    # the C2H word of a good frame one slot (2 clocks) later
    ("push_one_slot_late", [("rxput:  pushnb  r3\n", "rxput:  nop\n        pushnb  r3\n")], ("LATENCY",)),
    ("push_one_slot_late_p", [("rppush: pushnb  r3\n", "rppush: nop\n        pushnb  r3\n")], ("LATENCY",)),
]


def _mutate(text, edits):
    for old, new in edits:
        if isinstance(old, re.Pattern):
            assert len(old.findall(text)) == 1, f"{old.pattern!r} matches {len(old.findall(text))} times"
            text = old.sub(new, text, count=1)
            continue
        assert text.count(old) == 1, f"{old.splitlines()[0]!r} occurs {text.count(old)} times"
        text = text.replace(old, new, 1)
    return text


@lru_cache(maxsize=None)
def mutant_words(name):
    row = next(m for m in MUTANTS if m[0] == name)
    return _text_words(_mutate(FW.read_text(), row[1]))


def test_u09_every_mutant_builds_and_differs():
    base = fw_words()
    seen = set()
    for name, *_ in MUTANTS:
        w = mutant_words(name)
        assert w != base and w not in seen, name
        seen.add(w)
    assert len(MUTANTS) == 35


def test_u09_unmutated_firmware_passes_every_killer():
    for name, check in KILLERS.items():
        assert check(fw_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in MUTANTS])
def test_u09_mutant_is_killed(name):
    row = next(m for m in MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = KILLERS[killer](words)
        print(f"U09 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------
# S*: the on-demand sweeps
# ---------------------------------------------------------------------------

@pytest.mark.slow
def test_s1_300_baud_duplex():
    """300 baud (166,666.67 clocks per bit, word 0 = 42,666,667): 8N1 duplex, gapless, TX on the grid."""
    raw = period_word(300)
    r = duplex(fw_words(), raw, tx=[0x55, 0xA3], rx=[0xC3, 0x00], maxc=60_000_000)
    assert duplex_problems(r, [0x55, 0xA3], [0xC3, 0x00]) == []
    print(f"S1 300 baud: period {raw / 256:.2f} clocks, {r.rig.bus.cycle} cycles, C2H {[hex(x) for x in r.rig.words_c2h()]}")


@pytest.mark.slow
@pytest.mark.parametrize("baud", BAUDS)
@pytest.mark.parametrize("gap", [0.0, 1.0])
def test_s2_sender_clock_window_every_rate(baud, gap):
    """The window of every rate in the table, from both sides and as a SINGLE interval: exact at the published low and high
    edge and at every 1 % step between them and 0, not exact at each of the three 0.1 % steps beyond an edge, nor at +-7 %."""
    raw = period_word(baud)
    lo, hi = RX_WINDOW[(baud, gap)]
    w = fw_words()
    kw = dict(phases=(0, 1)) if baud < 100_000 else {}
    inside = [0.0] + [float(k) for k in range(1, int(abs(lo)) + 1)] if baud >= 100_000 else [0.0]
    for edge in (lo, hi):
        assert window_ok(w, raw, edge, gap, **kw), f"{baud} baud gap {gap}: not exact at the published {edge:+.1f} %"
        sgn = -1 if edge < 0 else 1
        for x in inside:
            assert window_ok(w, raw, sgn * x, gap, **kw), f"{baud} baud gap {gap}: not exact at {sgn * x:+.1f} %"
        for k in range(1, 4 if baud >= 100_000 else 2):
            out = edge + sgn * 0.1 * k
            assert not window_ok(w, raw, out, gap, **kw), f"{baud} baud gap {gap}: still exact at {out:+.1f} %"
        assert not window_ok(w, raw, sgn * 7.0, gap, **kw), f"{baud} baud gap {gap}: exact at {sgn * 7.0:+.1f} %"
    print(f"S2 {baud:>7} baud, gap {gap}: window {lo:+.1f} % .. {hi:+.1f} %")


@pytest.mark.slow
def test_s3_random_periods():
    """Fractional periods all over the range: the TX grid exact and gapless RX exact, 8N1."""
    rnd = random.Random(7)
    for i in range(40):
        raw = rnd.randrange(PMIN["N"] * 256, 3000 * 256) if i % 2 else rnd.randrange(PMIN["N"] * 256, 200 * 256)
        tx = [rnd.randrange(256) for _ in range(4)]
        rx = [rnd.randrange(256) for _ in range(4)]
        r = duplex(fw_words(), raw, tx=tx, rx=rx, phase=rnd.randrange(4))
        assert duplex_problems(r, tx, rx) == [], (i, raw)


@pytest.mark.slow
@pytest.mark.parametrize("baud", BAUDS)
@pytest.mark.parametrize("fmt", list(FMTS))
def test_s4_formats_at_every_rate(fmt, baud):
    raw = period_word(baud)
    r = duplex(fw_words(), raw, fmt=fmt, tx=FMT_TX, rx=FMT_RX)
    assert duplex_problems(r, FMT_TX, FMT_RX) == []


@pytest.mark.slow
def test_s5_floor_at_fractional_periods_and_every_phase():
    """The floors in 1/8 clock steps and eight start phases: exact from the published floor up, and where the true fractional
    floor is (printed)."""
    for fmt in ("8N1", "8E1"):
        floor = PMIN[kind(fmt)]
        for k in range(0, 33):
            p = floor + k / 8
            assert floor_exact(fw_words(), p, fmt, phases=range(8)), (fmt, p)
        lowest = floor
        while lowest - 1 / 8 > floor - 3 and floor_exact(noguard_words(), lowest - 1 / 8, fmt, phases=range(8)):
            lowest -= 1 / 8
        print(f"S5 {fmt}: published floor {floor}, exact down to {lowest:.3f} clocks (guard-free build)")


@pytest.mark.slow
@pytest.mark.parametrize("baud", BAUDS)
@pytest.mark.parametrize("fmt", ["8N1", "8E1", "8O2"])
def test_s6_latency_at_every_rate(fmt, baud):
    """The latency bound of the C2H word of a good frame at every rate, over eight start phases, from both sides."""
    data = DATA_RX if baud >= 100_000 else [0xC3, 0x00]
    lo, hi = latency_range(fw_words(), baud, fmt, data)
    k = kind(fmt)
    print(f"S6 {baud:>7} {fmt}: C2H {lo:.2f} .. {hi:.2f} clocks after the stop-bit centre (published <= {LATENCY[k]})")
    assert hi <= LATENCY[k], f"{hi:.2f} > published {LATENCY[k]}"
    assert hi >= LATENCY[k] - 2.5, f"{hi:.2f}: the published bound {LATENCY[k]} is looser than measured by more than 2.5 clocks"
