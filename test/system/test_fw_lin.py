"""RTL sign-off of fw/examples/lin_node.s, the LIN 2.x responder with automatic baud detection from the sync field
(post-freeze addition, 2026-10-18: the RTL is unchanged since 42399f0),
against the independent LIN peer model of tempo_tb/models/lin.py (written from the LIN Specification Package 2.2A: master
waveform generator, wired-AND bus with a transceiver's TXD/RXD delays, response decoder with the spec's timing checks, the
reference slave `SlaveRef`), with the real host port (SpiHost) for the frame table and buffers, READ_MEM of the counters,
the C2H tokens, the wake-up command and STATUS.

The ISS proof (test/tempo_tb/tests/test_lin_iss.py) carries the sweeps, the random sequences and the mutant kill matrix; this
module is the gate: the contract numbers of the firmware header on the real RTL (Icarus; CI runs it under Verilator with
`rtl (lin)`).  Where the ISS proves a bound over many rates, the RTL checks it at the boundary points.

Bench rules: one boot per test and a chip reset per session (clock, PinBus and host survive); the bus model exists BEFORE the
firmware runs (ui_in[3] is the transceiver's RXD: undriven it reads dominant); the frame table and buffers are preloaded
through the backdoor before thread 0 starts, as the host would write them; a frame is placed `lead` cycles ahead of the
bench clock and the bench runs to its end; the node's TXD is uio[0] (push-pull, recessive 1) and is never driven by the peer.

  test_fw_lin_reference    publish / subscribe, enhanced / classic, 0x3C / 0x3D at 19200 bit/s: responses, tokens, buffers,
                           counters, flags; the response starts exactly floor(11 S / 8) + 5 cycles after the PID, with the
                           master's bit time to 0.02 %; the host rewrites a buffer between two responses; STATUS.late0 clear
  test_fw_lin_autobaud     20000, 10417 and 9600 bit/s from a 19200 nominal: V_P = 32 S, response at the bus rate; steps
                           between rates
  test_fw_lin_errors       bad PID parity, wrong checksum, dominant stop bit, response cut by a new break, header cut in the
                           sync field, bit error under a transmitted bit (and a wake-up request right after it: TXD is
                           released), unknown id; each followed by a good frame
  test_fw_lin_limits       the exact bounds: break K - 1 / K, nominal bit time limit, sync interval rule, rate range, break
                           delimiter 27 / 29 cycles at both slot phases and its upper end 2 x break -/+ 1, a legal 13 T break +
                           14.6 T delimiter header, master bit time after the sync -4.95 % / +5.53 % and beyond
  test_fw_lin_idle_time    IDLE_RST = 300000 build with TIME already past it: after a subscribed, a checksum-error and a
                           published frame the break threshold stays floor(11 S / 8) through 1.2 ms of silence, and is 11 NOMT
                           after IDLE_RST of silence
  test_fw_lin_wake_up      host wake-up command: dominant pulse of exactly the requested cycles, clamped to 250 us .. 5 ms; also
                           right after a published frame
  test_fw_lin_host_traffic READ_MEM hammering during published and subscribed frames: exact, STATUS.late0 clear

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_lin
"""
from __future__ import annotations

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
from tempo_tb.models import lin as L                      # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=600, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- the firmware's pins and memory map (fw/examples/lin_node.s header) ----
TX_PIN, RX_PIN = 0, 19
BUF, FTAB = 0xC00, 0xE00
V_NOMT, V_TBRK, V_S, V_P, V_HALF, V_PID, V_FLAGS = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10, 0xF14, 0xF18
CNT = 0xF80
ST = dict(RXOK=0, TXOK=1, CHK=2, FRAMING=3, SHORT=4, BITERR=5, SYNC=6, PARITY=7, PIDFRM=8, WAKEUP=9, IGN=10, CMD=11, DROP=12)
NOMT = 2604
BIT = L.bit_for_baud(19200)
F10 = 0x10


def ent(n, publish=False, enhanced=False):
    return (n & 15) | (0x10 if publish else 0) | (0x20 if enhanced else 0)


def token(status, fid=0, n=0):
    return (n << 12) | (ST[status] << 8) | fid


def ptail(n):
    return 1 + 10 * (n + 1) + 2


def delim_bits_for(brk_bits, cycles):
    """The delim_bits that make the master's wave carry a delimiter of exactly `cycles` (the wave rounds to whole cycles)."""
    for adj in (0, 1, -1, 2, -2):
        w = L.build_frame(0, BIT, 0x20, break_bits=brk_bits, delim_bits=(cycles + adj) / BIT).wave
        if w.falls()[1] - w.rises()[0] == cycles:
            return (cycles + adj) / BIT
    raise AssertionError(cycles)


def fw_words():
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / "lin_node.s"))


def fw_patched(equs):
    import re
    text = (ROOT / "fw" / "examples" / "lin_node.s").read_text()
    for k, v in equs.items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1
    return tasm.assemble(text, include_base=ROOT, source_name="lin_node.s")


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
        self.bus = None
        self._task = None
        self.toks: list[int] = []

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

    async def session(self, words=None, table=None, bufs=None, nomt=None, clear_table=True):
        """A chip reset, a fresh bus model (its one run() task), the firmware loaded with its frame table / buffers /
        nominal bit time and started on thread 0."""
        await self.reset()
        if self._task is not None:
            self._task.cancel()
        self.bus = L.LinBusModel(self.pins, TX_PIN, RX_PIN)
        self._task = cocotb.start_soon(self.bus.run())
        host = self.host
        await host.load_program(words if words is not None else fw_words())
        if clear_table:
            await host.preload_mem(FTAB, [0] * 64)
        for fid, e in (table or {}).items():
            await host.preload_mem(FTAB + 4 * fid, [e])
        for fid, d in (bufs or {}).items():
            d = bytes(d) + bytes(8 - len(d))
            await host.preload_mem(BUF + 8 * fid, [int.from_bytes(d[:4], "little"), int.from_bytes(d[4:], "little")])
        if nomt is not None:
            await host.preload_mem(V_NOMT, [nomt])
        await host.run((0,))
        await ClockCycles(self.dut.clk, 300)
        self.toks = []

    async def run_until(self, cycle):
        n = int(cycle) - self.pins.cycle
        if n > 0:
            await ClockCycles(self.dut.clk, n)

    def place(self, t0, bit, fid, **kw):
        b = L.build_frame(t0, bit, fid, **kw)
        self.bus.add(b.wave)
        return b

    async def frame(self, bit, fid, *, lead=3000, tail_bits=0.0, **kw):
        b = self.place(self.pins.cycle + lead, bit, fid, **kw)
        await self.run_until(b.marks["frame_end"] + tail_bits * bit)
        await ClockCycles(self.dut.clk, 1)
        return b

    async def take(self):
        got = await self.host.pop()
        self.toks += got
        out, self.toks = self.toks, []
        return out

    async def word(self, addr):
        return (await self.host.read_mem(addr, 1))[0]

    async def counters(self):
        w = await self.host.read_mem(CNT, 13)
        return {k: w[i] for k, i in ST.items()}

    async def buf(self, fid, n=8):
        w = await self.host.read_mem(BUF + 8 * fid, 2)
        return (w[0].to_bytes(4, "little") + w[1].to_bytes(4, "little"))[:n]

    async def late0(self):
        return ((await self.host.read_csr(CSR.STATUS)) >> 13) & 1

    def response(self, b, n, bit=BIT):
        return L.response_report(self.bus.bus_wave(), b.marks["pid_end"], bit, n)

    async def check_published_timing(self, b, rep):
        """The published response numbers at their stated value: the start bit falls floor(11 S / 8) + 5 cycles after the PID's
        start bit on the bus, and the node's bit time is the master's to 0.02 %."""
        bw = self.bus.bus_wave()
        pid_edge = bw.first_fall_at_or_after(int(b.marks["pid_start"]) - 2)
        resp_edge = bw.first_fall_at_or_after(int(b.marks["pid_end"]))
        want = ((11 * await self.word(V_S)) >> 3) + 5
        assert resp_edge - pid_edge == want, (resp_edge - pid_edge, want)
        assert rep["dev"] < 0.0002, rep["dev"]

    async def wake(self, width, settle=40000):
        """Push the wake-up command, run until the pulse has ended: (pulses on TXD, pulses on the bus, tokens)."""
        t0 = self.pins.cycle
        await self.host.push([(1 << 24) | width])
        await self.run_until(t0 + 30000 + min(max(width, 12500), 250000) + settle)
        txp = [p for p in L.wake_pulses(self.bus.tx_wave(), 100) if p[0] >= t0]
        busp = [p for p in L.wake_pulses(self.bus.bus_wave(), 100) if p[0] >= t0]
        return txp, busp, await self.take()


def check_response(rep, want, *, space=(0.99, 1.01), gap=0.01, dev=0.001):
    assert rep["n"] == len(want) and rep["framing_ok"], rep["values"]
    assert bytes(rep["values"]) == want, (bytes(rep["values"]).hex(), want.hex())
    assert space[0] <= rep["response_space"] <= space[1], rep["response_space"]
    assert all(abs(g) < gap for g in rep["gaps"]), rep["gaps"]
    assert rep["dev"] < dev, rep["dev"]
    assert rep["total"] <= rep["total_max"]


def _hex(ws):
    return [hex(w) for w in ws]


# ---------------------------------------------------------------------------
# Reference frames
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_reference(dut):
    """The shipped image's table (0x01 subscribe 2 enhanced, 0x02 publish 4 enhanced, 0x3C subscribe 8 classic, 0x3D publish 8
    classic) at 19200 bit/s: each frame against the reference slave, the response one bit time after the PID with the node's
    bit time within 0.1 % of the master's; the host rewrites a buffer between two responses."""
    b = Bench(dut)
    await b.session(clear_table=False)
    assert b.bus.tx_edges == []                     # TXD recessive from reset through the boot (no PINCFG glitch)
    ref = L.SlaveRef({1: (2, False, True), 2: (4, True, True), 0x3C: (8, False, False), 0x3D: (8, True, False)},
                     {2: bytes([0x11, 0x22, 0x33, 0x44]), 0x3D: bytes(range(0xA0, 0xA8))})
    fr = await b.frame(BIT, 2, tail_bits=ptail(4))
    rep = b.response(fr, 4)
    check_response(rep, ref.tx_response(2))
    await b.check_published_timing(fr, rep)
    assert await b.take() == [token("TXOK", 2, 4)]
    await b.host.write_mem(BUF + 16, [0xEFBEADDE])                    # the host rewrites the buffer through the host port
    ref.buffers[2] = bytes([0xDE, 0xAD, 0xBE, 0xEF])
    fr = await b.frame(BIT, 2, tail_bits=ptail(4))
    check_response(b.response(fr, 4), ref.tx_response(2))
    assert await b.take() == [token("TXOK", 2, 4)]
    fr = await b.frame(BIT, 1, data=bytes([0x5A, 0xC3]), enhanced=True, tail_bits=3)
    assert await b.take() == [token("RXOK", 1, 2)] and await b.buf(1, 2) == bytes([0x5A, 0xC3])
    d = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
    fr = await b.frame(BIT, 0x3C, data=d, enhanced=False, tail_bits=3)
    assert await b.take() == [token("RXOK", 0x3C, 8)] and await b.buf(0x3C) == d
    fr = await b.frame(BIT, 0x3D, tail_bits=ptail(8))
    rep = b.response(fr, 8)
    check_response(rep, ref.tx_response(0x3D))
    await b.check_published_timing(fr, rep)
    assert await b.take() == [token("TXOK", 0x3D, 8)]
    c = await b.counters()
    assert (c["RXOK"], c["TXOK"]) == (2, 3) and sum(c.values()) == 5, c
    assert await b.word(V_FLAGS) == 1
    assert await b.late0() == 0
    dut._log.info(f"reference frames RTL ok: S={await b.word(V_S)} V_P={await b.word(V_P):#x} response space "
                  f"{rep['response_space']:.4f} bit, bit time deviation {rep['dev'] * 100:.4f} %")


# ---------------------------------------------------------------------------
# Auto baud
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_autobaud(dut):
    """20000, 10417 and 9600 bit/s on a node whose nominal rate is 19200 (a fresh session per rate): V_P = 32 S is the bus bit
    time (24.8) to a quarter cycle, the response is at the bus rate, a subscribed frame follows; then rate steps within one
    session: slower, and faster by less than 13 T_new >= 11 T_old (9600, 6000, 7000, 8100 bit/s) are followed at once."""
    b = Bench(dut)
    for baud in (20000, 10417, 9600):
        bit = L.bit_for_baud(baud)
        await b.session(table={F10: ent(2, True, True), F10 + 1: ent(2, False, True)}, bufs={F10: b"\x5A\xC3"})
        fr = await b.frame(bit, F10, tail_bits=ptail(2))
        rep = b.response(fr, 2, bit)
        check_response(rep, b"\x5A\xC3" + bytes([L.frame_checksum(F10, b"\x5A\xC3", True)]))
        await b.check_published_timing(fr, rep)
        assert await b.take() == [token("TXOK", F10, 2)]
        p = await b.word(V_P)
        assert abs(p / 256 - bit) < 0.25, (baud, p / 256, bit)
        assert await b.word(V_S) * 32 == p
        await b.frame(bit, F10 + 1, data=bytes([0xA5, 0x5A]), enhanced=True, tail_bits=3)
        assert await b.take() == [token("RXOK", F10 + 1, 2)] and await b.buf(F10 + 1, 2) == b"\xA5\x5A"
        dut._log.info(f"auto baud {baud}: T={bit:.3f}, V_P/256={p / 256:.4f}, dev {rep['dev'] * 100:.4f} %, "
                      f"space {rep['response_space']:.4f}")
    assert await b.late0() == 0
    # slower, then slightly faster steps are followed at once
    await b.session(table={F10: ent(1, False, True)})
    for baud in (9600, 6000, 7000, 8100):
        bit = L.bit_for_baud(baud)
        await b.frame(bit, F10, data=b"\x01", enhanced=True, tail_bits=3)
        assert await b.take() == [token("RXOK", F10, 1)], baud


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_errors(dut):
    """Every error the frame processor of the standard (Figure 2.14) distinguishes, then a good frame each time."""
    b = Bench(dut)
    table = {1: ent(2, False, True), F10: ent(2, True, True), 0x20: ent(0, True, True)}
    await b.session(table=table, bufs={F10: b"\x31\x32"})
    good = b"\x31\x32" + bytes([L.frame_checksum(F10, b"\x31\x32", True)])

    async def good_frame():
        fr = await b.frame(BIT, F10, tail_bits=ptail(2))
        check_response(b.response(fr, 2), good)
        return await b.take()

    # bad parity: dropped and reported; unknown id and length-0 entry: ignored silently
    fr = await b.frame(BIT, 1, pid_byte=L.pid(1) ^ 0x80, tail_bits=2)
    assert await b.take() == [(ST["PARITY"] << 8) | 1]
    for fid in (0x05, 0x20):
        await b.frame(BIT, fid, tail_bits=2)
        assert await b.take() == []
    assert await good_frame() == [token("TXOK", F10, 2)]
    # wrong checksum, dominant stop bit
    await b.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, chk_xor=1, tail_bits=3)
    assert await b.take() == [token("CHK", 1, 2)] and await b.buf(1, 2) == bytes(2)
    await b.frame(BIT, 1, data=bytes([0x00, 0x42]), enhanced=True, stop_err=(0,), byte_gaps=[1.0, 1.0], tail_bits=3)
    assert await b.take() == [token("FRAMING", 1, 2)]
    assert await good_frame() == [token("TXOK", F10, 2)]
    # a response cut by a new header: reported when the break arrives, the new frame served
    await b.frame(BIT, 1, data=bytes([0x41, 0x42]), enhanced=True, send=1, tail_bits=0)
    assert await b.take() == []
    assert await good_frame() == [token("SHORT", 1, 2), token("TXOK", F10, 2)]
    # a header cut inside its sync field: SYNC one break length after the last edge, bit time kept
    t0 = b.pins.cycle + 3000
    a = L.build_frame(t0, BIT, F10)
    tcut = int(a.marks["sync_start"] + 2.5 * BIT)                      # inside the low part of the second sync edge ...
    b.bus.add(L.Wave([e for e in a.wave.edges if e[0] < tcut] + [(tcut, 1)]))   # ... the line released there
    await b.run_until(a.marks["pid_end"] + 14 * BIT)
    assert await good_frame() == [token("SYNC"), token("TXOK", F10, 2)]
    # a bus-dominant bit under a transmitted recessive one: aborted, BITERR, no further byte
    await b.session(table={F10: ent(2, True, False)}, bufs={F10: b"\xFF\xFF"})
    t0 = b.pins.cycle + 3000
    a = b.place(t0, BIT, F10)
    g0 = a.marks["pid_end"] + BIT + (1 + 3) * BIT + 0.25 * BIT
    b.bus.add(L.force_low(L.Wave(), int(g0), int(g0 + BIT)))
    await b.run_until(a.marks["pid_end"] + ptail(2) * BIT)
    assert await b.take() == [token("BITERR", F10, 2)]
    byte_end = a.marks["pid_end"] + BIT + 10 * BIT
    late = [c for c in b.bus.bus_wave().falls(int(byte_end + 0.6 * BIT)) if c < a.marks["pid_end"] + ptail(2) * BIT]
    assert late == [], late
    txp, busp, toks = await b.wake(20000)                  # TXD was released: the wake-up pulse reaches the bus
    assert len(txp) == 1 and txp[0][1] == 20000 and [p[1] for p in busp] == [20000] and toks == [token("WAKEUP")], (txp, busp, toks)
    fr = await b.frame(BIT, F10, tail_bits=ptail(2))
    check_response(b.response(fr, 2), b"\xFF\xFF" + bytes([L.frame_checksum(F10, b"\xFF\xFF", False)]))
    assert await b.take() == [token("TXOK", F10, 2)]
    c = await b.counters()
    assert (c["BITERR"], c["TXOK"], c["WAKEUP"]) == (1, 1, 1), c
    assert await b.word(V_FLAGS) == 3
    assert await b.late0() == 0


# ---------------------------------------------------------------------------
# The exact bounds
# ---------------------------------------------------------------------------

async def hdr_only(b, bit, par=None, **kw):
    """A header for the unserved id 0x20 (34 bit times): (IGN added, SYNC added).  par = the parity of the break's first
    cycle (the phase of its edges against the thread's issue slots), None: whatever the bench clock is at."""
    c0 = await b.counters()
    if par is not None:
        kw["lead"] = 3000 + ((par - (b.pins.cycle + 3000)) % 2)
    await b.frame(bit, 0x20, tail_bits=2, **kw)
    c1 = await b.counters()
    return c1["IGN"] - c0["IGN"], c1["SYNC"] - c0["SYNC"]


@cocotb.test(**TIMEOUT)
async def test_fw_lin_limits(dut):
    """The published bounds, each at the bound and one step beyond it (the ISS sweeps them over many rates)."""
    b = Bench(dut)
    # break threshold: K = 11 NOMT on the first frame, floor(11 S / 8) afterwards
    await b.session()
    K0 = 11 * NOMT
    assert await hdr_only(b, BIT, break_bits=(K0 - 1) / BIT) == (0, 0)
    assert await hdr_only(b, BIT, break_bits=K0 / BIT) == (1, 0)
    K = (11 * await b.word(V_S)) >> 3
    assert await b.word(V_TBRK) == K
    assert await hdr_only(b, BIT, break_bits=(K - 1) / BIT) == (0, 0)
    assert await hdr_only(b, BIT, break_bits=K / BIT) == (1, 0)
    # the node's nominal bit time up to 13 T / 11 over the bus bit time (+18.18 %), +-14 % well inside
    w = L.build_frame(0, BIT, 0x20).wave
    nmax = (w.rises()[0] - w.falls()[0]) // 11
    for nomt, ok in ((round(BIT * 0.86), True), (round(BIT * 1.14), True), (nmax, True), (nmax + 1, False)):
        await b.session(nomt=nomt)
        assert await hdr_only(b, BIT) == ((1, 0) if ok else (0, 0)), nomt
    # sync field: an edge moved 325 cycles passes |4 d - S| <= S/16, 326 does not
    await b.session()
    assert await hdr_only(b, BIT, sync_shift=(0, 0, 325, 0, 0)) == (1, 0)
    assert await hdr_only(b, BIT, sync_shift=(0, 0, 326, 0, 0)) == (0, 1)
    assert await hdr_only(b, BIT, sync_shift=(0, 0, -326, 0, 0)) == (0, 1)
    # rate range: S = 8 * 2400 passes, one cycle less is a SYNC error
    await b.session(nomt=2400)
    assert await hdr_only(b, 2400.0) == (1, 0)
    assert await hdr_only(b, 2400.0 - 0.125) == (0, 1)
    # break delimiter, both ends, at both phases of the edge against the issue slots: 29 cycles always lets the sync start bit
    # be latched, 27 never does (28 works on one of the phases); the first sync edge is awaited for up to 2 x break, so the
    # delimiter of 2 x break - 1 cycles is served and 2 x break + 1 is not; a 13 T break + 14.6 T delimiter is a legal header
    await b.session(table={F10: ent(1, False, True)})
    for par in (0, 1):
        for cyc, ok in ((29, True), (27, False)):
            lead = 3000 + ((par - (b.pins.cycle + 3000)) % 2)
            await b.frame(BIT, F10, data=b"\x55", enhanced=True, delim_bits=delim_bits_for(13, cyc), tail_bits=3, lead=lead)
            assert (await b.take() == [token("RXOK", F10, 1)]) == ok, (cyc, par)
    brk = w.rises()[0] - w.falls()[0]
    await b.session()
    for par in (0, 1):
        for off, want in ((-1, (1, 0)), (1, (0, 1))):
            assert await hdr_only(b, BIT, par=par, delim_bits=delim_bits_for(13, 2 * brk + off)) == want, (par, off)
    await b.session(table={F10: ent(1, True, True)}, bufs={F10: b"\x6B"})
    await b.frame(BIT, F10, break_bits=13, delim_bits=14.6, tail_bits=ptail(1))
    assert await b.take() == [token("TXOK", F10, 1)]
    # master bit time after the sync: -4.95 % / +5.53 % decode, -5.05 % / +5.58 % do not (2 % is the standard's FTOL_SYNC)
    await b.session(table={1: ent(2, False, True)})
    for scale, ok in ((0.98, True), (1.02, True), (0.9505, True), (0.9495, False), (1.0553, True), (1.0558, False)):
        await b.frame(BIT, 1, data=bytes([0xA5, 0x3C]), enhanced=True, post_sync_scale=scale, tail_bits=3)
        assert (await b.take() == [token("RXOK", 1, 2)]) == ok, scale
    # every bit sampled inside 0.47 T .. 0.53 T (6.4.3: 7/16 T .. 9/16 T)
    await b.session(table={1: ent(4, False, True)})
    d = bytes([0xA5, 0x5A, 0xFF, 0x00])
    await b.frame(BIT, 1, data=d, enhanced=True, window=(0.47, 0.53), tail_bits=3)
    assert await b.take() == [token("RXOK", 1, 4)] and await b.buf(1, 4) == d
    assert await b.late0() == 0


# ---------------------------------------------------------------------------
# Idle time
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_idle_time(dut):
    """Build with IDLE_RST = 300000 (6 ms; the shipped 100 ms is 5 000 000 cycles), TIME already past it when the frames come:
    after a subscribed, a checksum-error and a published frame the break threshold stays K = floor(11 S / 8) of that frame
    through 1.2 ms of silence (the idle clock starts at the end of each frame; the node once took the received checksum
    byte for the time of the last bus activity and fell back to 11 NOMT at the next poll), and is 11 NOMT again after
    IDLE_RST of silence."""
    b = Bench(dut)
    await b.session(words=fw_patched({"IDLE_RST": 300000}), table={1: ent(2, False, True), F10: ent(1, True, True)},
                    bufs={F10: b"\x31"})
    await ClockCycles(dut.clk, 320000)
    bit = L.bit_for_baud(20000)
    for kind in ("rx", "chk", "tx"):
        if kind == "tx":
            await b.frame(bit, F10, tail_bits=ptail(1))
            want = [token("TXOK", F10, 1)]
        else:
            await b.frame(bit, 1, data=b"\x41\x42", enhanced=True, chk_xor=1 if kind == "chk" else 0, tail_bits=3)
            want = [token("CHK" if kind == "chk" else "RXOK", 1, 2)]
        assert await b.take() == want, kind
        K = (11 * await b.word(V_S)) >> 3
        assert K != 11 * NOMT
        await ClockCycles(dut.clk, 60000)
        assert await b.word(V_TBRK) == K, (kind, await b.word(V_TBRK), K)
    await ClockCycles(dut.clk, 330000)
    assert await b.word(V_TBRK) == 11 * NOMT
    assert await b.late0() == 0


# ---------------------------------------------------------------------------
# Wake up
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_wake_up(dut):
    """The host command 0x01 << 24 | width: TXD dominant for exactly `width` cycles (two timed writes), clamped to 12500 ..
    250000 cycles (250 us .. 5 ms, 2.6.2); the WAKEUP token; frames are served afterwards."""
    b = Bench(dut)
    await b.session(table={F10: ent(1, True, True)}, bufs={F10: b"\x31"})
    for req, exact in ((12500, 12500), (100000, 100000), (100, 12500), (250001, 250000)):
        t0 = b.pins.cycle
        await b.host.push([(1 << 24) | req])
        await b.run_until(t0 + 30000 + exact + 40000)
        pulses = [p for p in L.wake_pulses(b.bus.tx_wave(), 100) if p[0] >= t0]
        assert len(pulses) == 1 and pulses[0][1] == exact, (req, pulses)
        assert await b.take() == [token("WAKEUP")]
    fr = await b.frame(BIT, F10, tail_bits=ptail(1))
    check_response(b.response(fr, 1), b"\x31" + bytes([L.frame_checksum(F10, b"\x31", True)]))
    assert await b.take() == [token("TXOK", F10, 1)]
    txp, busp, toks = await b.wake(20000)                  # right after a published frame TXD is released: the pulse is on the bus
    assert len(txp) == 1 and txp[0][1] == 20000 and [p[1] for p in busp] == [20000] and toks == [token("WAKEUP")], (txp, busp, toks)
    await b.host.push([0x7F000001])
    await ClockCycles(dut.clk, 40000)
    assert await b.take() == [] and (await b.counters())["CMD"] == 1
    assert await b.late0() == 0


# ---------------------------------------------------------------------------
# Host traffic
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_lin_host_traffic(dut):
    """READ_MEM all through a published and a subscribed frame steals up to one thread slot per 16 clocks (ISA.md 1.3): the
    responses and the received data stay exact and STATUS.late0 stays clear."""
    b = Bench(dut)
    await b.session(table={F10: ent(3, True, True), F10 + 1: ent(3, False, True)}, bufs={F10: b"\x31\x32\x33"})
    bit = L.bit_for_baud(20000)
    stop = [False]
    reads = [0]

    async def hammer():
        while not stop[0]:
            await b.host.read_mem(0xF60, 8)
            reads[0] += 1
    task = cocotb.start_soon(hammer())
    t0 = b.pins.cycle + 3000
    a = b.place(t0, bit, F10)
    await b.run_until(a.marks["pid_end"] + ptail(3) * bit)
    c = b.place(b.pins.cycle + 3000, bit, F10 + 1, data=bytes([0xA5, 0x5A, 0x3C]), enhanced=True)
    await b.run_until(c.marks["frame_end"] + 3 * bit)
    stop[0] = True
    await task
    await ClockCycles(dut.clk, 1)
    check_response(L.response_report(b.bus.bus_wave(), a.marks["pid_end"], bit, 3),
                   b"\x31\x32\x33" + bytes([L.frame_checksum(F10, b"\x31\x32\x33", True)]))
    assert await b.take() == [token("TXOK", F10, 3), token("RXOK", F10 + 1, 3)]
    assert await b.buf(F10 + 1, 3) == bytes([0xA5, 0x5A, 0x3C])
    late0 = await b.late0()
    dut._log.info(f"{reads[0]} host READ_MEMs during the frames: exact, STATUS.late0={late0}")
    assert late0 == 0
