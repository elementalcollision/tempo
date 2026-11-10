"""RTL sign-off of fw/examples/sent_tx.s, the SAE J2716 SENT transmitter (post-freeze addition, 2026-11-10; the RTL is unchanged
since the v0.3-signoff tag), against the independent receiver of tempo_tb/models/sent.py (written from the J2716 application
notes cited there, not from the firmware), with the real host port (SpiHost) feeding the message words through H2C, STATUS,
HALTCODE and READ_MEM of the counters.

The ISS proof (test/tempo_tb/tests/test_sent_iss.py) carries the sweeps, the random streams, the clamps and the mutant kill
matrix; this module is the gate: the contract of the firmware header on the real RTL (Icarus; Verilator with SIM=verilator).
Every run is judged twice: the pad edges must be exactly the header's 24.8 grid (every fall at t0 + floor(A / 256), every rise
LOW ticks later, A the exact time in 1/256 cycle), and the model's receiver must decode the messages sent with no violation.

Bench rules: one boot per test and a chip reset per session (clock, PinBus and host survive); the configuration words are
written into the program image before it is loaded (the host may also write them later: they are read once per message);
IRQ_MASK = 0x200 ("any thread halted"), so the IRQ pad (pin 9) rising marks HALT to the cycle; the pins watched are pin 10 (the
SENT line), the IRQ pad, CS_n (pin 17) and the other dedicated outputs 11..15, which must never move.

  test_fw_sent_reference     one-shot, three messages queued before the run: decoded, the grid exact, lows 5 ticks, the 144-odd
                             pad edges equal to the ISS's, HALT 4 cycles after the terminating rise, counters, STATUS
  test_fw_sent_stream        repeat mode, CTRL.run first, a polling host streams 10 random words: every word once, in order, on
                             one grid; when the host stops the last message repeats (CNT_REP)
  test_fw_sent_ticks         2.4 us (the clamp), 3.45 us (fractional) and 108 us (the clamp) per tick
  test_fw_sent_modes         legacy CRC, the host's CRC nibble, a fixed 768-tick pause, a constant 284-tick message, low 11
                             ticks, one data nibble, a clamped tick
  test_fw_sent_feed          the feed boundary to the cycle through the host port, both parities: at 3 us a word in H2C 47
                             cycles before message 3's sync fall (an even number of cycles after the first) is sent in it, 46
                             is not; at 151 cycles per tick with that fall odd, 46 is sent, 45 is not
  test_fw_sent_host_traffic  READ_MEM and STATUS reads in a tight loop through a stream: the grid exact, late0 clear
  test_fw_sent_restart       after a one-shot HALT, a word and a bare CTRL.run send the next transmission

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_sent
"""
from __future__ import annotations

import os
import pathlib
import random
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
from tempo_tb.models import sent as S                     # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=600, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- the firmware's pins and numbers (fw/examples/sent_tx.s header), duplicated here on purpose ----
PIN, IRQ, CSN = 10, 9, 17
STRAY = (11, 12, 13, 14, 15)
V_TICK, V_NDATA, V_LOW, V_PAUSE, V_MODE = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10
CNT_MSG, CNT_REP, CNT_CLAMP, CNT_PCLAMP = 0xF40, 0xF44, 0xF48, 0xF4C
TQ_MIN, TQ_MAX = 120 * 256, 5400 * 256
REPEAT = 0x10
FEED = 47
HALT_AFTER_RISE = 4
PUSH_VISIBLE = 4                     # a single-word PUSH is in H2C this many cycles before its CS_n rise (test_fw_ws2812)
ST_HALTED0, ST_LATE0, ST_ILLEGAL = 1 << 0, 1 << 13, 1 << 12


def fw_words(cfg=None):
    w = list(tasm.assemble_file(str(ROOT / "fw" / "examples" / "sent_tx.s")))
    for a, v in (cfg or {}).items():
        w[a // 4] = v & 0xFFFFFFFF
    return w


def cfg_words(tq=150 * 256, n=6, low=5, pause=0, mode=REPEAT):
    return {V_TICK: tq, V_NDATA: n, V_LOW: low, V_PAUSE: pause, V_MODE: mode}


def word(status, data, crc=None):
    w = status & 15
    for k, d in enumerate(data, 1):
        w |= (d & 15) << (4 * k)
    if crc is not None:
        w |= (crc & 15) << (4 * (len(data) + 1))
    return w


def pulses_of(w, c):
    """Pulse lengths (ticks) of one message under the configuration in force `c` (dict of cfg_words, already in range)."""
    n = c[V_NDATA]
    st, data = w & 15, [(w >> (4 * k)) & 15 for k in range(1, n + 1)]
    mode = c[V_MODE] & 3
    crc = S.crc4(data, "recommended") if mode == 0 else S.crc4(data, "legacy") if mode == 1 else (w >> (4 * (n + 1))) & 15
    p = [56, 12 + st] + [12 + d for d in data] + [12 + crc]
    pz = c[V_PAUSE]
    if pz & 0x8000:
        p.append(min(max((pz & 0x7FFF) - sum(p), 12), 768))
    elif pz:
        p.append(pz)
    return p


def grid(msgs, t0, c, terminator):
    out, a, tq, low = [], 0, c[V_TICK], c[V_LOW]
    for w in msgs:
        for p in pulses_of(w, c):
            out += [(t0 + a // 256, 0), (t0 + (a + low * tq) // 256, 1)]
            a += p * tq
    if terminator:
        out += [(t0 + a // 256, 0), (t0 + (a + low * tq) // 256, 1)]
    return out


def line(pins):
    """Pin 10's events from its first rise on (the baseline event of a newly watched pin and the reset level dropped)."""
    ev = [(c, lv) for (c, p, lv) in pins.events if p == PIN]
    while ev and ev[0][1] == 0:
        ev.pop(0)
    return ev


def irq_cycle(pins):
    return next((c for (c, p, lv) in pins.events if p == IRQ and lv == 1), None)


def check(ev, msgs, c, *, terminator, label):
    """The grid and the receiver; returns the decoded messages."""
    assert ev and ev[0][1] == 1, (label, ev[:2])
    falls = [t for t, v in ev if v == 0]
    want = grid(msgs, falls[0], c, terminator)
    got = ev[1:1 + len(want)]
    assert got == want, (label, next((i, g, w) for i, (g, w) in enumerate(zip(got + [None] * len(want), want)) if g != w))
    if terminator:
        assert len(ev) == 1 + len(want), (label, "edges after the terminator", ev[1 + len(want):][:4])
    total = sum(len(pulses_of(w, c)) for w in msgs)
    end = falls[total] + 1 if len(falls) > total else ev[-1][0] + 1
    mode = c[V_MODE] & 3
    res = S.decode(ev, n_data=c[V_NDATA], tick_nominal=c[V_TICK] / 256, pause=bool(c[V_PAUSE]),
                   crc_method="legacy" if mode == 1 else "recommended", end=end)
    bad = [v for v in res.violations if v.kind != "TRUNCATED" and not (mode >= 2 and v.kind == "CRC")]
    assert not bad, (label, bad[:3])
    got_m = [(m.status, tuple(m.data)) for m in res.messages][:len(msgs)]
    n = c[V_NDATA]
    want_m = [(w & 15, tuple((w >> (4 * k)) & 15 for k in range(1, n + 1))) for w in msgs]
    assert got_m == want_m, (label, got_m[:3], want_m[:3])
    if mode < 2:
        assert all(m.crc_ok for m in res.messages[:len(msgs)]), label
    return res


@lru_cache(maxsize=None)
def _iss_edges(words, pushes, until_halt=True, cycles=0):
    m = iss.Machine()
    m.load_words(list(words))
    m.align_start(1000)
    m.write_csr(0x0C, 0x200)
    for x in pushes:
        assert m.push(x)
    m.threads[0].run = True
    n = 0
    while (not m.threads[0].halted if until_halt else n < cycles) and n < 3_000_000:
        m.step_cycle()
        n += 1
    ev = [(t, v) for (t, p, v) in m.pin_log if p == PIN]
    f = next(t for t, v in ev if v == 0)
    return tuple((t - f, v) for t, v in ev if t >= f)


# ---------------------------------------------------------------------------
# Bench
# ---------------------------------------------------------------------------

async def boot(dut):
    start_clock(dut, CLK_NS)
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut, backdoor=True)
    if GL_NETLIST:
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

    async def session(self, cfg, preload=()):
        await self.reset()
        await self.host.load_program(fw_words(cfg))
        await self.host.write_csr(CSR.IRQ_MASK, 0x200)
        self.pins.watch(PIN, IRQ, CSN, *STRAY)
        await ClockCycles(self.dut.clk, 2)
        self.pins.clear_events()
        if preload:
            await self.host.push(list(preload))

    async def run(self):
        await self.host.run((0,))
        return self.pins.cycle

    async def wait_falls(self, n, limit=3_000_000):
        for _ in range(limit // 200):
            await ClockCycles(self.dut.clk, 200)
            if sum(1 for t, v in line(self.pins) if v == 0) >= n:
                return
        raise AssertionError(f"fewer than {n} falls within {limit} cycles")

    async def wait_halt(self, limit=3_000_000):
        for _ in range(limit // 200):
            await ClockCycles(self.dut.clk, 200)
            if irq_cycle(self.pins) is not None:
                await ClockCycles(self.dut.clk, 20)
                return irq_cycle(self.pins)
        raise AssertionError("no HALT")

    async def counters(self):
        return await self.host.read_mem(CNT_MSG, 4)

    async def quiet(self):
        st = await self.host.status()
        assert st & ST_LATE0 == 0 and st & ST_ILLEGAL == 0, hex(st)
        moved = {p for (_c, p, _l) in self.pins.events}
        assert moved <= {PIN, IRQ, CSN}, sorted(moved)
        return st


def rand_words(seed, k, n):
    rnd = random.Random(seed)
    return [word(rnd.randrange(16), [rnd.randrange(16) for _ in range(n)]) for _ in range(k)]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_sent_reference(dut):
    b = Bench(dut)
    msgs = [word(0, [1, 2, 3, 4, 7, 0]), word(0xA, [0xF, 0xE, 0xD, 0xC, 0xB, 0xA]), word(5, [0] * 6)]
    c = cfg_words(mode=0)
    await b.session(c, preload=msgs)
    t_run = await b.run()
    irq = await b.wait_halt()
    ev = line(b.pins)
    check(ev, msgs, c, terminator=True, label="reference")
    falls = [t for t, v in ev if v == 0]
    rises = [t for t, v in ev if v == 1]
    assert {r - f for f, r in zip(falls, rises[1:])} == {750}
    assert irq - rises[-1] == HALT_AFTER_RISE, irq - rises[-1]
    assert 265 <= falls[0] - t_run <= 300, falls[0] - t_run
    rel = tuple((t - falls[0], v) for t, v in ev if t >= falls[0])
    assert rel == _iss_edges(tuple(fw_words(c)), tuple(msgs)), "RTL pad edges differ from the ISS's"
    assert await b.host.haltcode(0) == 0
    assert await b.counters() == [3, 0, 0, 0]
    st = await b.quiet()
    assert st & ST_HALTED0
    dut._log.info(f"reference RTL ok: {len(ev) - 1} edges equal to the ISS's, first sync fall {falls[0] - t_run} cycles after "
                  f"the CTRL write, IRQ - terminating rise {irq - rises[-1]}")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_stream(dut):
    b = Bench(dut)
    c = cfg_words(tq=120 * 256)
    msgs = rand_words(1, 10, 6)
    await b.session(c)
    await b.run()
    left = list(msgs)
    polls = 0
    while left:
        polls += 1
        assert polls < 2000
        free = (await b.host.read_csr(CSR.H2C_FREE)) & 7
        if free:
            k = min(free, len(left))
            await b.host.push(left[:k])
            del left[:k]
        else:
            await ClockCycles(dut.clk, 500)
    total = sum(len(pulses_of(w, c)) for w in msgs)
    await b.wait_falls(total + 2 * 9 + 1)
    ev = line(b.pins)
    check(ev, msgs + [msgs[-1]] * 2, c, terminator=False, label="stream")
    cnt = await b.counters()
    assert cnt[1] >= 2 and cnt[2] == 0, cnt
    await b.quiet()
    dut._log.info(f"stream RTL ok: {len(msgs)} words once each in order, then repeats; counters {cnt}")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_ticks(dut):
    b = Bench(dut)
    for tq, n, k in ((TQ_MIN, 6, 3), (44_160, 6, 2), (TQ_MAX, 1, 1)):
        c = cfg_words(tq=tq, n=n, mode=0)
        msgs = rand_words(tq, k, n)
        await b.session(c, preload=msgs)
        await b.run()
        await b.wait_halt(limit=4_000_000)
        check(line(b.pins), msgs, c, terminator=True, label=f"tick {tq / 256}")
        await b.quiet()
        dut._log.info(f"tick {tq / 256} cycles: ok")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_modes(dut):
    b = Bench(dut)
    cases = [
        ("legacy CRC", cfg_words(tq=TQ_MIN, mode=1), rand_words(11, 3, 6), 0),
        ("host CRC", cfg_words(tq=TQ_MIN, mode=2), [word(1, [2] * 6, 9), word(3, [4] * 6, 0), word(5, [6] * 6, 15)], 0),
        ("pause 768", cfg_words(tq=TQ_MIN, pause=768, mode=0), rand_words(12, 2, 6), 0),
        ("constant 284", cfg_words(tq=TQ_MIN, pause=0x8000 | 284, mode=0), rand_words(13, 3, 6) + [word(15, [15] * 6)], 0),
        ("low 11", cfg_words(tq=TQ_MIN, low=11, mode=0), rand_words(14, 2, 6), 0),
        ("one nibble", cfg_words(tq=TQ_MIN, n=1, mode=0), rand_words(15, 3, 1), 0),
    ]
    for label, c, msgs, _ in cases:
        await b.session(c, preload=msgs[:4])
        await b.run()
        if msgs[4:]:
            await b.host.push(msgs[4:])
        await b.wait_halt()
        res = check(line(b.pins), msgs, c, terminator=True, label=label)
        if label == "host CRC":
            assert [m.crc for m in res.messages][:3] == [9, 0, 15]
        if label == "constant 284":
            syncs = [m.t_sync for m in res.messages]
            assert [y - x for x, y in zip(syncs, syncs[1:])] == [284 * 120] * (len(syncs) - 1)
        await b.quiet()
        dut._log.info(f"{label}: ok")
    # a tick below the clamp runs at the clamp and is counted (twice: two configuration reads for one message)
    c = cfg_words(tq=TQ_MIN - 1, mode=0)
    msgs = rand_words(16, 1, 6)
    await b.session(c, preload=msgs)
    await b.run()
    await b.wait_halt()
    check(line(b.pins), msgs, {**c, V_TICK: TQ_MIN}, terminator=True, label="clamped tick")
    assert (await b.counters())[2] == 2
    await b.quiet()


@cocotb.test(**TIMEOUT)
async def test_fw_sent_feed(dut):
    """Repeat mode, message 1 = 0.  A first PUSH of m2, made at once, measures the call-to-CS_n time of a single-word PUSH (and
    becomes message 2); a second single-word PUSH is then called so that its word becomes visible (CS_n rise - 4) exactly e
    cycles before message 3's sync fall on the pad.  At 150 cycles per tick with m2 = 0 that fall is an even number of cycles
    after the first: e = 47 sends the word in message 3, e = 46 repeats message 2 there.  At 151 cycles with m2 = 1 (158 ticks
    against 157) it is odd: e = 46 sends it, e = 45 does not."""
    b = Bench(dut)
    new = word(15, [15, 15, 15, 15, 15, 0])
    for tq, m2, e, used in ((150, 0, FEED, True), (150, 0, FEED - 1, False), (151, 1, FEED - 1, True), (151, 1, FEED - 2, False)):
        c = cfg_words(tq=tq * 256)
        await b.session(c, preload=[0])
        await b.run()
        await b.wait_falls(1)
        f0 = [t for t, v in line(b.pins) if v == 0][0]
        f3 = f0 + (sum(pulses_of(0, c)) + sum(pulses_of(m2, c))) * tq
        assert (f3 - f0) % 2 == (1 if tq == 151 else 0)
        t_call = b.pins.cycle
        await b.host.push([m2])
        d_push = [cy for (cy, p, lv) in b.pins.events if p == CSN and lv == 1][-1] - t_call
        wait = (f3 - e) + PUSH_VISIBLE - d_push - b.pins.cycle
        assert wait > 0, (wait, d_push)
        await ClockCycles(dut.clk, wait)
        await b.host.push([new])
        cs = [cy for (cy, p, lv) in b.pins.events if p == CSN and lv == 1][-1]
        assert cs - PUSH_VISIBLE == f3 - e, (cs - PUSH_VISIBLE, f3 - e)
        await b.wait_falls(9 * 4 + 1)
        seq = [0, m2, new] if used else [0, m2, m2, new]
        check(line(b.pins), seq, c, terminator=False, label=f"feed tick {tq} e={e}")
        await b.quiet()
        dut._log.info(f"feed tick {tq}, sync fall {f3 - f0} cycles after the first: the word visible {e} cycles before it is "
                      f"{'sent in it' if used else 'sent one message later'} (PUSH call-to-CS_n {d_push} cycles)")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_host_traffic(dut):
    b = Bench(dut)
    c = cfg_words(tq=TQ_MIN)
    msgs = rand_words(21, 4, 6)
    await b.session(c, preload=msgs)
    await b.run()
    total = sum(len(pulses_of(w, c)) for w in msgs)
    reads = 0
    while sum(1 for t, v in line(b.pins) if v == 0) < total + 1:
        await b.host.read_mem(0xF00, 8)
        await b.host.status()
        reads += 1
    check(line(b.pins), msgs, c, terminator=False, label="host traffic")
    await b.quiet()
    dut._log.info(f"host traffic: {reads} READ_MEM + STATUS pairs during {len(msgs)} messages, grid exact")


@cocotb.test(**TIMEOUT)
async def test_fw_sent_restart(dut):
    b = Bench(dut)
    c = cfg_words(tq=TQ_MIN, mode=0)
    msgs = rand_words(31, 2, 6)
    await b.session(c, preload=msgs)
    await b.run()
    await b.wait_halt()
    check(line(b.pins), msgs, c, terminator=True, label="first")
    b.pins.clear_events()
    await b.host.push([msgs[0]])
    await b.run()
    for _ in range(2000):
        await ClockCycles(dut.clk, 200)
        if irq_cycle(b.pins) is not None:
            break
    ev = [(cy, lv) for (cy, p, lv) in b.pins.events if p == PIN]
    ev = [(ev[0][0] - 1, 1)] + ev if ev and ev[0][1] == 0 else ev
    check(ev, msgs[:1], c, terminator=True, label="restart")
    await b.quiet()
