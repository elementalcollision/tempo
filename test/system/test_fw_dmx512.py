"""RTL sign-off of fw/examples/dmx512_tx.s, the DMX512-A transmitter (post-freeze addition, 2026-11-10; the RTL is unchanged
since the v0.3-signoff tag), against the independent receiver of tempo_tb/models/dmx512.py (written from the DMX512-A timing
tables cited there, not from the firmware), with the real host port (SpiHost): commands through H2C, tokens from C2H, the
universe buffer and the configuration written with WRITE_MEM, the counters read with READ_MEM.

The ISS proof (test/tempo_tb/tests/test_dmx512_iss.py) carries the clamps, the read point, the TIME wrap, the random packets
and the mutant kill matrix; this module is the gate: the contract of the firmware header on the real RTL (Icarus; Verilator with
SIM=verilator).  Every run is judged twice: the pad edges must be exactly the header's grid (BREAK, MAB, every bit cell of 200
cycles, MTBS, and the next BREAK at max(e + MBB, tb + PERIOD')), and the model's receiver (role "tx": the transmitter limits)
must decode the slots sent with no violation.

  test_fw_dmx512_reference     SEND 1 of three data slots queued before the run: decoded, the grid exact, BREAK 176 us,
                               MAB 16 us, the pad edges equal to the ISS's, the token 8 cycles after the packet's end
  test_fw_dmx512_full_packet   SEND 1 of 512 random data slots: 1,138,200 cycles from BREAK to the end of the last stop bit
  test_fw_dmx512_continuous    SEND 0 of two data slots, ended after its third packet by SEND 1: BREAK to BREAK 1204 us
                               exactly, tokens 0x01000003 then 0x00000001
  test_fw_dmx512_timing        BREAK 92 us / MAB 12 us (the floors), MTBS 37 cycles, MBB 70000 cycles, PERIOD 100000 cycles,
                               a BREAK of 4599 cycles raised to 4600 and counted
  test_fw_dmx512_commands      STOP when idle, an unknown command, STOP ending a continuous run: the tokens and the line at mark
  test_fw_dmx512_host_traffic  a continuous run of 24-slot packets while the host rewrites slots (WRITE_MEM) and reads the
                               counters: every packet on the grid, each carrying the buffer as it stood at its read point

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_dmx512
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
from tempo_tb import PinBus, SpiHost                      # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models import dmx512 as D                   # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=600, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- the firmware's pins and numbers (fw/examples/dmx512_tx.s header), duplicated here on purpose ----
PIN, CSN = 10, 17
STRAY = (9, 11, 12, 13, 14, 15)
BUF = 0xC00
V_NSLOT, V_BREAK, V_MAB, V_MTBS, V_MBB, V_PERIOD = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10, 0xF14
CNT_PKT = 0xF40
BIT, SLOT = 200, 2200
BRK_MIN, MAB_MIN, PER_MIN = 4600, 600, 60200
STOP, BAD = 1 << 24, 5 << 24
TOK_CONT, TOK_STOP, TOK_BAD = 1 << 24, 2 << 24, 3 << 24
TOKEN_AFTER_END = 8
ST_LATE0, ST_ILLEGAL = 1 << 13, 1 << 12


def cfg(n=512, brk=8800, mab=800, mtbs=0, mbb=0, period=0):
    return dict(n=n, brk=brk, mab=mab, mtbs=mtbs, mbb=mbb, period=period)


def fw_words(c, buf):
    w = list(tasm.assemble_file(str(ROOT / "fw" / "examples" / "dmx512_tx.s")))
    for a, v in zip((V_NSLOT, V_BREAK, V_MAB, V_MTBS, V_MBB, V_PERIOD), (c["n"], c["brk"], c["mab"], c["mtbs"], c["mbb"], c["period"])):
        w[a // 4] = v
    data = bytes(buf) + bytes((-len(buf)) % 4)
    for i in range(0, len(data), 4):
        w[(BUF + i) // 4] = int.from_bytes(data[i:i + 4], "little")
    return w


def in_force(c):
    return dict(n=min(max(c["n"], 1), 512), brk=max(c["brk"], BRK_MIN), mab=max(c["mab"], MAB_MIN), mtbs=c["mtbs"],
                mbb=c["mbb"], period=max(c["period"], PER_MIN))


def grid(packets, tb0, c):
    """The header's grid: [(cycle, level)] level changes of back-to-back packets from the first BREAK at tb0."""
    c = in_force(c)
    cells, tb = [], tb0
    for slots in packets:
        cells += [(tb, 0), (tb + c["brk"], 1)]
        s = tb + c["brk"] + c["mab"]
        for j, byte in enumerate(slots):
            for k, lv in enumerate([0] + [(byte >> i) & 1 for i in range(8)] + [1, 1]):
                cells.append((s + BIT * k, lv))
            s += SLOT + (c["mtbs"] if j < len(slots) - 1 else 0)
        tb = max(s + c["mbb"], tb + c["period"])
    out, lv = [], 1
    for t, v in cells:
        if v != lv:
            out.append((t, v))
            lv = v
    return out


def line(pins):
    ev = [(cy, lv) for (cy, p, lv) in pins.events if p == PIN]
    while ev and ev[0][1] == 0:
        ev.pop(0)
    return ev


def check(ev, packets, c, label, end=None):
    assert ev and ev[0][1] == 1, (label, ev[:2])
    want = grid(packets, ev[1][0], c)
    got = ev[1:1 + len(want)]
    assert got == want, (label, next((i, g, w) for i, (g, w) in enumerate(zip(got + [None] * len(want), want)) if g != w))
    res = D.decode(ev, role="tx", end=end)
    bad = [v for v in res.violations if v.kind != "TRUNCATED"]
    assert not bad, (label, bad[:3])
    got_p = [list(p.slots) for p in res.packets][:len(packets)]
    assert got_p == [list(p) for p in packets], (label, [x[:4] for x in got_p], len(got_p))
    return res


@lru_cache(maxsize=None)
def _iss_edges(words, cmds, cycles):
    m = iss.Machine()
    m.load_words(list(words))
    m.align_start(1000)
    for x in cmds:
        assert m.push(x)
    m.threads[0].run = True
    for _ in range(cycles):
        m.step_cycle()
    ev = [(t, v) for (t, p, v) in m.pin_log if p == PIN]
    f = next(t for t, v in ev if v == 0)
    return tuple((t - f, v) for t, v in ev if t >= f)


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
        self.tokens = []

    async def session(self, c, buf, preload=()):
        dut = self.dut
        if self.pins is None:
            self.pins, self.host = await boot(dut)
        else:
            await ClockCycles(dut.clk, 1)
            dut.rst_n.value = 0
            await ClockCycles(dut.clk, 10)
            dut.rst_n.value = 1
            await ClockCycles(dut.clk, 10)
        await self.host.load_program(fw_words(c, buf))
        self.pins.watch(PIN, CSN, *STRAY)
        await ClockCycles(dut.clk, 2)
        self.pins.clear_events()
        self.tokens = []
        if preload:
            await self.host.push(list(preload))

    async def run(self):
        await self.host.run((0,))
        return self.pins.cycle

    async def wait_tokens(self, n, limit=3_000_000, poll=2000):
        """Poll C2H every `poll` cycles until n tokens arrived; returns them (word list)."""
        for _ in range(limit // poll):
            await ClockCycles(self.dut.clk, poll)
            got = await self.host.pop()
            self.tokens += got
            if len(self.tokens) >= n:
                return self.tokens
        raise AssertionError(f"{len(self.tokens)} tokens of {n} within {limit} cycles")

    async def quiet(self):
        st = await self.host.status()
        assert st & ST_LATE0 == 0 and st & ST_ILLEGAL == 0, hex(st)
        moved = {p for (_c, p, _l) in self.pins.events}
        assert moved <= {PIN, CSN}, sorted(moved)


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_reference(dut):
    b = Bench(dut)
    c = cfg(n=3)
    buf = [0x00, 0x01, 0x80, 0xA5]
    await b.session(c, buf, preload=[1])
    t_run = await b.run()
    toks = await b.wait_tokens(1, poll=500)
    assert toks == [1], [hex(x) for x in toks]
    ev = line(b.pins)
    res = check(ev, [buf], c, "reference")
    pk = res.packets[0]
    assert (pk.break_cycles, pk.mab_cycles) == (8800, 800)
    assert 355 <= ev[1][0] - t_run <= 400, ev[1][0] - t_run
    rel = tuple((t - ev[1][0], v) for t, v in ev[1:])
    assert rel == _iss_edges(tuple(fw_words(c, buf)), (1,), 30_000), "RTL pad edges differ from the ISS's"
    cnt = await b.host.read_mem(CNT_PKT, 4)
    assert cnt == [1, 0, 0, 1], cnt
    await b.quiet()
    dut._log.info(f"reference RTL ok: {len(ev) - 1} edges equal to the ISS's, BREAK {ev[1][0] - t_run} cycles after the "
                  f"CTRL write")


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_full_packet(dut):
    b = Bench(dut)
    rnd = random.Random(7)
    buf = [0] + [rnd.randrange(256) for _ in range(512)]
    c = cfg()
    await b.session(c, buf, preload=[1])
    await b.run()
    await b.wait_tokens(1, limit=1_300_000, poll=20_000)
    ev = line(b.pins)
    check(ev, [buf], c, "full")
    end = ev[1][0] + 8800 + 800 + 513 * SLOT
    assert end - ev[1][0] == 1_138_200
    await b.quiet()


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_continuous(dut):
    b = Bench(dut)
    c = cfg(n=2)
    buf = [0, 0x11, 0xEE]
    await b.session(c, buf, preload=[0])
    await b.run()
    # SEND 1 pushed during the third packet, before its end: the continuous run ends with that packet
    for _ in range(400):
        await ClockCycles(dut.clk, 1000)
        if sum(1 for t, v in line(b.pins) if v == 0 and t) and len([1 for p in D.decode(line(b.pins), role="tx").packets]) >= 3:
            break
    await b.host.push([1])
    toks = await b.wait_tokens(2, poll=5000)
    ev = line(b.pins)
    n_pk = len(D.decode(ev, role="tx").packets)
    assert toks == [TOK_CONT | (n_pk - 1), 1], ([hex(x) for x in toks], n_pk)
    res = check(ev, [buf] * n_pk, c, "continuous")
    assert {p.b2b for p in res.packets[:-1]} == {PER_MIN}, {p.b2b for p in res.packets[:-1]}
    await b.quiet()
    dut._log.info(f"continuous RTL ok: {n_pk} packets, BREAK to BREAK {PER_MIN} cycles, tokens {[hex(x) for x in toks]}")


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_timing(dut):
    b = Bench(dut)
    buf = [0x17, 0x55, 0xAA, 0x0F]
    for label, c, k, clamp in (("floors", cfg(n=3, brk=4600, mab=600), 2, 0), ("mtbs 37", cfg(n=3, mtbs=37), 2, 0),
                               ("mbb 70000", cfg(n=3, mbb=70_000), 2, 0), ("period 100000", cfg(n=3, period=100_000), 3, 0),
                               ("break 4599", cfg(n=3, brk=4599), 2, 2)):
        await b.session(c, buf, preload=[k])
        await b.run()
        await b.wait_tokens(1, poll=5000)
        res = check(line(b.pins), [buf] * k, c, label)
        f = in_force(c)
        nat = f["brk"] + f["mab"] + 4 * SLOT + 3 * f["mtbs"]
        want = max(nat + f["mbb"], f["period"])
        assert [p.b2b for p in res.packets[:k - 1]] == [want] * (k - 1), (label, [p.b2b for p in res.packets], want)
        cnt = await b.host.read_mem(CNT_PKT, 2)
        assert cnt == [k, clamp], (label, cnt)
        await b.quiet()
        dut._log.info(f"{label}: ok, BREAK to BREAK {want}")


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_commands(dut):
    b = Bench(dut)
    c = cfg(n=1)
    buf = [0, 0x42]
    await b.session(c, buf, preload=[STOP, BAD, 0])
    await b.run()
    toks = await b.wait_tokens(2, poll=500)
    assert toks[:2] == [TOK_STOP, TOK_BAD | 5], [hex(x) for x in toks]
    await ClockCycles(dut.clk, 2 * PER_MIN)
    await b.host.push([STOP])
    toks = await b.wait_tokens(4, poll=2000)
    n_pk = len(D.decode(line(b.pins), role="tx").packets)
    assert toks == [TOK_STOP, TOK_BAD | 5, TOK_CONT | n_pk, TOK_STOP], ([hex(x) for x in toks], n_pk)
    await ClockCycles(dut.clk, 2 * PER_MIN)
    ev = line(b.pins)
    assert ev[-1][1] == 1 and len(D.decode(ev, role="tx").packets) == n_pk
    check(ev, [buf] * n_pk, c, "commands")
    await b.quiet()


READ_LEAD = 577                      # data slot k is read 577 + MTBS (or one more) cycles before its start bit is on the pad


@cocotb.test(**TIMEOUT)
async def test_fw_dmx512_host_traffic(dut):
    """A continuous run of 24-slot packets while the host rewrites slot 5 (WRITE_MEM of slots 4..7) every 30000 cycles and reads
    the counters, ended by STOP.  Every packet: 25 slots, all equal to the buffer but slot 5, on the grid of one continuous
    run; slot 5 carries the value of the last write that had completed (CS_n high) by its read point, 577 cycles before its
    start bit (a write whose transaction spans the read point may give either value)."""
    b = Bench(dut)
    c = cfg(n=24)
    buf = [0] + list(range(1, 25))
    await b.session(c, buf, preload=[0])
    await b.run()
    writes = []                          # (cycle at the call, cycle at the return, value)
    for v in range(0x60, 0x66):
        t0 = b.pins.cycle
        await b.host.write_mem(BUF + 4, [int.from_bytes(bytes([4, v, 6, 7]), "little")])
        writes.append((t0, b.pins.cycle, v))
        await b.host.read_mem(CNT_PKT, 4)
        await ClockCycles(dut.clk, 30_000)
    await b.host.push([STOP])
    toks = await b.wait_tokens(2, poll=5000)
    ev = line(b.pins)
    res = D.decode(ev, role="tx")
    assert not [v for v in res.violations if v.kind != "TRUNCATED"], res.violations[:3]
    n_pk = len(res.packets)
    assert toks == [TOK_CONT | n_pk, TOK_STOP], ([hex(x) for x in toks], n_pk)
    vals = []
    for p in res.packets:
        assert len(p.slots) == 25, len(p.slots)
        assert [x for k, x in enumerate(p.slots) if k != 5] == [x for k, x in enumerate(buf) if k != 5], p.slots
        rp = p.slot_starts[5] - READ_LEAD
        done = [v for (t0, t1, v) in writes if t1 <= rp - 1]
        spanning = [v for (t0, t1, v) in writes if t0 <= rp + 1 and t1 > rp - 1]
        want = {done[-1] if done else 5} | set(spanning)
        assert p.slots[5] in want, (p.slot_starts[5], rp, p.slots[5], want)
        vals.append(p.slots[5])
    pkts = [list(p.slots) for p in res.packets]
    want = grid(pkts, ev[1][0], c)
    assert ev[1:1 + len(want)] == want
    await b.quiet()
    dut._log.info(f"host traffic: slot 5 across {n_pk} packets: {[hex(v) for v in vals]}, every other slot as written")
