"""RTL sign-off of the UART <-> I2C bridge fw/examples/uart_i2c_bridge.s: thread 0 a UART (115200 8N1, TX pin 10 / RX pin 19, SER0 receives,
SER1 transmits) carrying a binary command protocol, thread 1 an I2C controller (100 / 400 kHz per command, uio2 / uio3 open drain), a
job ring and a reply ring in SRAM between them, the host FIFOs untouched.  The ISS proof (test/tempo_tb/tests/test_bridge_iss.py)
carries the sweeps and the mutant kill matrix; this module is the gate: the contract numbers of the firmware header, on the real RTL
(Icarus; CI runs it under Verilator with `rtl (bridge)`), with BOTH protocols on the pads in every test.

Peers (independent of the firmware): the stock UartDriver is the host on pin 19; the bridge's TX pad is decoded with
tempo_tb.models.bridge.UartDecoder (an exact 8N1 decoder that also measures every bit edge against the ideal 434.03-clock grid); on the
I2C bus the register target I2cSlaveModel (or I2cScriptedSlave for NACK / stretching) behind an I2cBus view, with UM10204 Rev 7 Table
11 monitors that judge each command at its own rate (bridge.JobTiming); the expected replies come from bridge.RegRef.  Bench rules (as
test_fw_i2c.py): one boot per module and a chip reset per session (clock, PinBus and host survive, the SRAM keeps what the previous
session left, so every session also starts on dirty mailboxes), the peers exist BEFORE the firmware runs, a clock edge is awaited
before a DUT signal is written after any peer wait, READ_MEM / STATUS never overlap a peer wait, and the host port is idle while the
traffic runs (so the memory arbiter never steals a thread slot).

  test_fw_bridge_mixed          six commands back to back at 400 and 100 kHz: exact replies and registers, UM10204 at each command's rate,
                                pad minima Sm 250 / 253 / 503 and Fm 70 / 55 / 125, TX edges within 1 clock of the grid, STATUS.late0/1
                                clear, both host FIFOs empty and untouched, the mailbox counters, the two protocols overlapping
  test_fw_bridge_long_duplex    a 60-byte read, then a 60-byte write while that reply goes out (UART RX and TX at line rate with the
                                bus busy), then the 59 bytes read back
  test_fw_bridge_overlap        a pointer write and three 30-byte reads: 99 % of the I2C clock edges inside a TX frame, the later reads
                                paced by the 64-byte reply ring (SCL held low), the numbers of the concurrency windows
  test_fw_bridge_errors         address NACK (reads padded with 0xFF), repeated START chains, rejected commands, the N bounds 60 / 61
  test_fw_bridge_nack_stretch   data NACK, SCL stretched 900 clocks per bit and 45,000 on the address ACK, > 1 ms: status 4, recovery
  test_fw_bridge_resync_depth   a cut command abandoned after 2 ms, a bad stop bit, four commands in flight and the fifth swallowed, the
                                thread-1-first start
  test_fw_bridge_rx_tolerance   a gapless command from a host whose bit is 417 / 452 clocks (the published +-4 % baud), 413 / 458 (the
                                measured edge) and not 412 / 459
  test_fw_bridge_rate_change    a no-STOP command at one rate with a command at the other rate behind it: SCL low >= 250 before the
                                repeated START; the bus free time >= 250 (exactly 250 behind a long write) after a STOP before a
                                100 kHz command; every ordered pair of the two rates at a repeated START (Sm Sm, Sm Fm, Fm Sm, Fm Fm)
                                judged by I2cRateAwareMonitor, tHD;STA = 2 max(QD) and tSU;STA = max(HH) + 3 exactly (250 / 253 next
                                to a 100 kHz command, 70 / 55 at 400 kHz on both sides)
  test_fw_bridge_abort_glitch   the rest of a command cut by a bad stop bit is swallowed (no bus traffic, no reply), a glitch on RX is
                                no byte, and the limit of how soon a command may follow it
  test_fw_bridge_latency        the I2C START follows the last start bit's falling edge by a fixed number of clocks, the echo is the
                                first reply byte: its range over the phase of the host against the TX grid

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_bridge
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
from tempo_tb import PinBus, SpiHost                 # noqa: E402
from tempo_tb.clock import start_clock                    # noqa: E402
from tempo_tb.gl_init import force_flops                  # noqa: E402
from tempo_tb.models.bridge import (                      # noqa: E402
    BAUD, MAXN, ST_DNACK, ST_OK, ST_TIMEOUT, JobTiming, RegRef, UartDecoder, bus_free_times, cmd_read, cmd_write, edges_inside,
    hd_sta_after, i2c_starts, i2c_windows, low_before_start, overlap, reply_length, su_sta_before, uart_windows)
from tempo_tb.models.i2c import I2cBus, I2cRateAwareMonitor, I2cScriptedSlave, I2cSlaveModel, I2cTiming  # noqa: E402
from tempo_tb.models.uart import UartDriver, UartMonitor  # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=150, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
A = 0x50
SCL, SDA = 2, 3
PIN_TX, PIN_RX = 10, 19
N_DROP = 0xE10                                              # N_DROP, N_FERR, N_ABRT, N_JOBS (words)
ALL = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "period", "glitch")
NOPER = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "glitch")
FM, SM = I2cTiming.fm(), I2cTiming.sm()
PRESET_MIN = {"sm": (250, 253, 503), "fm": (70, 55, 125)}
RATE = {False: "sm", True: "fm"}
FRAME = 10 * BAUD


def fw_words() -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / "uart_i2c_bridge.s"))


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


def rates_of(cmds):
    out = []
    for c in cmds:
        kind, n = c[0] & 0xDF, c[2]
        if (kind == 0x57 and n <= MAXN) or (kind == 0x52 and 1 <= n <= MAXN):
            out.append(RATE[bool(c[1] & 0x80)])
    return out


def expect(cmds, ref=None):
    ref = ref or RegRef(bytearray(range(256)), A)
    out = b""
    for c in cmds:
        r = ref.expect(c)
        out += bytes([r.cmd]) + r.data + bytes([r.status])
    return out, ref


class Bench:
    def __init__(self, dut):
        self.dut = dut
        self.pins = self.host = None
        self.rx_windows: list[tuple[int, int]] = []
        self.dec = UartDecoder()
        self._ev0 = 0

    async def reset(self):
        """Boot on first use, afterwards a chip reset (the clock, PinBus and host keep running; the SRAM keeps its contents)."""
        dut = self.dut
        if self.pins is None:
            self.pins, self.host = await boot(dut)
            return
        await ClockCycles(dut.clk, 1)            # out of the peer's ReadOnly phase before touching the DUT
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 10)
        self.pins.set_input(SCL, None)
        self.pins.set_input(SDA, None)

    async def session(self, *, regs=None, kind="regs", slave_kw=None, check=ALL, baud=BAUD, t1_first=False):
        """A chip reset, the peers (UART host idle high, the I2C bus with its target and monitors), then the firmware started."""
        await self.reset()
        self.drv = UartDriver(self.pins, PIN_RX, baud)      # pin 19 idles high before the chip runs
        self.pins.watch(PIN_TX)
        self.pins.clear_events()
        self.rx_windows = []
        self.dec = UartDecoder()
        self.jb = I2cBus(self.pins, SCL, SDA)
        self.jt = cocotb.start_soon(self.jb.run())
        self.timing = JobTiming(self.jb, {"sm": SM, "fm": FM}, check)
        if kind == "regs":
            self.slave = I2cSlaveModel(self.jb.view("target"), SCL, SDA, A,
                                       registers=bytearray(regs if regs is not None else range(256)), **(slave_kw or {}))
        else:
            self.slave = I2cScriptedSlave(self.jb.view("target"), SCL, SDA, A, **(slave_kw or {}))
        if kind == "regs":
            self.slave.start()
        else:
            self._st = cocotb.start_soon(self.slave.run())
        await self.host.load_program(fw_words())
        await self.host.set_pc1(0x200)
        if t1_first:
            await self.host.run((1,))
            await ClockCycles(self.dut.clk, 3000)
        await self.host.run((0, 1))
        await ClockCycles(self.dut.clk, 600)

    def end(self):
        self.jt.cancel()
        if getattr(self, "_st", None) is not None:
            self._st.cancel()
            self._st = None
        elif hasattr(self.slave, "stop"):
            self.slave.stop()

    # -- the UART --------------------------------------------------------------------------------------------------------------
    async def send(self, data, gap=0):
        for b in data:
            s = self.pins.cycle
            await self.drv.send_byte(b)
            self.rx_windows.append((s, self.pins.cycle))
            if gap:
                await ClockCycles(self.dut.clk, gap)

    async def send_levels(self, levels):
        for lv in levels:
            self.pins.set_input(PIN_RX, lv)
            await ClockCycles(self.dut.clk, round(BAUD))
        self.pins.set_input(PIN_RX, 1)

    def tx_events(self):
        ev = [(c, v) for c, p, v in self.pins.events if p == PIN_TX]
        k = next((i for i, (_, v) in enumerate(ev) if v == 1), len(ev))
        return ev[k:]

    def tx_frames(self):
        return self.dec.update(self.tx_events(), self.pins.cycle)

    def tx_bytes(self):
        return bytes(f.value for f in self.tx_frames() if f.ok)

    async def wait_reply(self, n, limit=2_000_000):
        c = 0
        while len(self.tx_bytes()) < n:
            await ClockCycles(self.dut.clk, 300)
            c += 300
            if c > limit:
                raise TimeoutError(f"only {len(self.tx_bytes())} of {n} reply bytes: {self.tx_bytes().hex()}")
        return self.tx_bytes()

    async def exchange(self, cmds, nbytes=None, tail=14_000, gap=0):
        """Send the commands back to back, wait for their replies (and `tail` clocks more, in which nothing else may arrive).
        Returns the reply bytes that came in since the call."""
        n = nbytes if nbytes is not None else sum(reply_length(c) for c in cmds)
        base = len(self.tx_bytes())
        await self.send(b"".join(cmds), gap=gap)
        lim = int((sum(map(len, cmds)) + n) * 4340 * 1.2 + 600_000)
        await self.wait_reply(base + n, lim)
        await ClockCycles(self.dut.clk, tail)
        return self.tx_bytes()[base:]

    # -- the host port (never while a peer is waiting) -------------------------------------------------------------------------
    async def mailbox(self):
        await ClockCycles(self.dut.clk, 1)
        w = await self.host.read_mem(N_DROP, 4)
        return {"drop": w[0], "ferr": w[1], "abrt": w[2], "jobs": w[3]}

    async def status_problems(self, tag):
        """STATUS.late0 / late1 clear, both host FIFOs empty and never written."""
        await ClockCycles(self.dut.clk, 1)
        st = await self.host.status()
        popped = await self.host.pop()
        out = []
        if (st >> 13) & 3:
            out.append(f"{tag}: LATE flags {(st >> 13) & 3:#x}")
        if (st >> 4) & 7 or (st >> 8) & 7 or (st >> 11) & 1 or popped:
            out.append(f"{tag}: host FIFOs used: STATUS {st:#x} popped {popped}")
        return out

    def concurrency(self):
        tr = self.timing.trace()
        tx = uart_windows(self.tx_frames())
        rx = self.rx_windows
        n_tx, tot = edges_inside(tr, tx)
        n_rx, _ = edges_inside(tr, rx)
        n_both, _ = edges_inside(tr, tx, rx)
        return (n_tx / tot, n_rx / tot, n_both / tot) if tot else (0.0, 0.0, 0.0)

    def common_problems(self, tag, rates):
        out = []
        v = self.timing.violations(rates)
        if v:
            out.append(f"{tag}: UM10204 {v[0]}")
        if getattr(self.slave, "errors", None):
            out.append(f"{tag}: target {self.slave.errors[0]}")
        fr = self.tx_frames()
        if any(not f.ok for f in fr):
            out.append(f"{tag}: malformed TX frame")
        worst = max((f.max_dev for f in fr), default=0.0)
        if worst > 1.0:
            out.append(f"{tag}: TX edge {worst:.2f} clocks off the grid")
        return out, worst


def check(dut, problems):
    assert not problems, problems


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------

B1_CMDS = [cmd_write(A, bytes([0x20]) + bytes(range(1, 13)), fast=True), cmd_write(A, [0x20], fast=True),
           cmd_read(A, 40, fast=True),
           cmd_write(A, bytes([0x40, 0xC3, 0x3C, 0xA5, 0x5A, 0xFF]), fast=False), cmd_write(A, [0x40]), cmd_read(A, 20)]


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_mixed(dut):
    """Six commands back to back, 400 and 100 kHz mixed (the host never waits for a reply): exact replies and register file, UM10204
    at each command's rate, the pad minima, the TX grid, LATE clear, FIFOs empty, the counters, and the two protocols overlapping."""
    b = Bench(dut)
    await b.session()
    got = await b.exchange(B1_CMDS)
    exp, ref = expect(B1_CMDS)
    assert got == exp, (got.hex(), exp.hex())
    assert b.slave.registers == ref.regs
    rates = rates_of(B1_CMDS)
    probs, worst = b.common_problems("mixed", rates)
    pm = b.timing.pad_minima(rates)
    assert pm == PRESET_MIN, pm
    cc = b.concurrency()
    assert cc[0] >= 0.6 and cc[1] >= 0.4 and cc[2] >= 0.3, cc
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 0, "abrt": 0, "jobs": 6}, mb
    probs += await b.status_problems("mixed")
    assert not probs, probs
    assert len(i2c_windows(b.timing.trace())) == 6
    dut._log.info(f"mixed burst on the RTL ok: pad minima {pm}, TX edges within {worst:.2f} clocks of the grid, SCL edges inside a "
                  f"TX frame / RX frame / both {cc[0]:.2f} / {cc[1]:.2f} / {cc[2]:.2f}")
    b.end()


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_long_duplex(dut):
    """A 60-byte read, then a 60-byte write while that reply is still going out (both UART directions at line rate, the bus busy),
    then the 59 bytes read back: exact."""
    import random
    rnd = random.Random(5)
    data = bytes(rnd.randrange(256) for _ in range(59))
    cmds = [cmd_write(A, [0x00], fast=True), cmd_read(A, 60, fast=True), cmd_write(A, bytes([0x80]) + data, fast=True),
            cmd_write(A, [0x80], fast=True), cmd_read(A, 59, fast=True)]
    b = Bench(dut)
    await b.session()
    got = await b.exchange(cmds)
    exp, ref = expect(cmds)
    assert got == exp, (got.hex(), exp.hex())
    assert bytes(b.slave.registers[0x80:0x80 + 59]) == data
    probs, worst = b.common_problems("long", rates_of(cmds))
    both = overlap(b.rx_windows, uart_windows(b.tx_frames())) / FRAME
    assert both >= 20, both
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 0, "abrt": 0, "jobs": 5}, mb
    probs += await b.status_problems("long")
    assert not probs, probs
    dut._log.info(f"long duplex transfer on the RTL ok: RX and TX frames overlap for {both:.1f} frames, TX edges within {worst:.2f} clocks")
    b.end()


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_overlap(dut):
    """A pointer write and three 30-byte reads at 400 kHz: the replies stream out as the bytes are read (>= 90 % of the I2C clock
    edges inside a TX frame), the next commands arrive meanwhile, all three at once for >= 4 frames; the 64-byte reply ring paces the
    later reads (SCL held low: the transactions get longer, the minima hold)."""
    cmds = [cmd_write(A, [0x00], fast=True), cmd_read(A, 30, fast=True), cmd_read(A, 30, fast=True), cmd_read(A, 30, fast=True)]
    b = Bench(dut)
    await b.session()
    got = await b.exchange(cmds)
    exp, _ = expect(cmds)
    assert got == exp, (got.hex(), exp.hex())
    probs, worst = b.common_problems("overlap", rates_of(cmds))
    cc = b.concurrency()
    iw = i2c_windows(b.timing.trace())
    t3 = overlap(b.rx_windows, uart_windows(b.tx_frames()), iw) / FRAME
    lens = [e - s for s, e in iw]
    assert cc[0] >= 0.9 and cc[1] >= 0.15 and cc[2] >= 0.15, cc
    assert t3 >= 4, t3
    assert len(lens) == 4 and lens[3] >= 1.4 * lens[1], lens          # measured 54,711 against 35,559 clocks: the ring paces the last read
    assert b.timing.pad_minima(rates_of(cmds)) == {"fm": PRESET_MIN["fm"]}
    probs += await b.status_problems("overlap")
    assert not probs, probs
    dut._log.info(f"overlap on the RTL ok: SCL edges inside TX / RX / both {cc[0]:.2f} / {cc[1]:.2f} / {cc[2]:.2f}, rx&tx&i2c {t3:.1f} frames, "
                  f"transaction lengths {lens}")
    b.end()


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_errors(dut):
    """Address NACK on a write and a read (padded with 0xFF) and a probe, repeated-START chains (no-STOP commands, also across a
    rejected one and mixed rates), the N bounds from both sides (60 accepted, 61 rejected, a 0-byte read rejected), unknown commands."""
    b = Bench(dut)
    await b.session()
    ref = RegRef(bytearray(range(256)), A)
    sets = [
        [cmd_write(0x33, [1, 2, 3]), cmd_read(0x33, 4, fast=True), cmd_write(A, [5, 6]), cmd_write(0x33, [], fast=True), cmd_read(A, 2)],
        [cmd_write(A, [0x30], hold=True), cmd_read(A, 3), cmd_write(A, [0x50, 1, 2], hold=True, fast=True), bytes([0x58, A, 0]),
         cmd_read(A, 2, hold=True, fast=True), cmd_write(A, [0x50]), cmd_read(A, 3, fast=True)],
        [cmd_write(A, bytes([0x00]) + bytes(range(100, 159)), fast=True), cmd_write(A, [0x00], fast=True), cmd_read(A, 60, fast=True),
         bytes([0x57, A, 61]) + bytes(61), bytes([0x52, A, 61]), bytes([0x52, A, 0]), bytes([0x58, A, 0]), bytes([0x00, 0, 0]),
         cmd_write(A, [], fast=True), cmd_write(0x44, []), cmd_write(A, [0x70, 0x71])],
    ]
    allcmds, allgot = [], b""
    for k, cmds in enumerate(sets):
        got = await b.exchange(cmds)
        exp, _ = expect(cmds, ref)
        allgot += exp
        allcmds += cmds
        assert got == exp, (k, got.hex(), exp.hex())
    assert b.slave.registers == ref.regs
    rates = rates_of(allcmds)
    probs, worst = b.common_problems("errors", rates)
    st = i2c_starts(b.timing.trace())
    wins = i2c_windows(b.timing.trace())
    n_bus = len(rates)
    assert len(st) == n_bus and len(wins) == n_bus - 3, (len(st), len(wins), n_bus)     # the 3 repeated STARTs of the hold chains
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 0, "abrt": 0, "jobs": len(allcmds)}, mb
    probs += await b.status_problems("errors")
    assert not probs, probs
    dut._log.info(f"NACK / hold / reject paths on the RTL ok: {len(allcmds)} commands, {len(wins)} bus transactions, {len(st)} STARTs")
    b.end()


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_nack_stretch(dut):
    """A target that NACKs the 2nd byte of every write (status 2, the bus released with a STOP, the next command works); SCL stretched
    900 clocks on every bit and ACK clock at both rates (waited out); 45,000 clocks on the address ACK (< 1 ms, waited out); then 60,000
    clocks on the first clock (> 1 ms): status 4, the missing read bytes 0xFF, both lines released, and once the target lets go the
    next command works."""
    b = Bench(dut)
    # -- data NACK
    cmds = [cmd_write(A, [1, 2, 3, 4], fast=True), cmd_write(A, [9, 8]), cmd_read(A, 2), cmd_write(A, [7], hold=True), cmd_read(A, 1, fast=True)]
    await b.session(kind="script", slave_kw=dict(acks=[True, False, True, True], read_data=(0xC6, 0x39)))
    got = await b.exchange(cmds)
    want = bytes([0x57, ST_DNACK, 0x57, ST_DNACK, 0x52, 0xC6, 0x39, ST_OK, 0x77, ST_OK, 0x52, 0xC6, ST_OK])
    assert got == want, (got.hex(), want.hex())
    assert b.slave.received == [1, 2, 9, 8, 7], b.slave.received
    probs, _ = b.common_problems("dnack", rates_of(cmds))
    ev = [e[0] for e in b.slave.events]
    assert ev.count("stop") == 4 and ev.count("start") == 5, ev
    assert not probs, probs
    b.end()
    # -- stretching
    cmds = [cmd_write(A, [0x11, 0x22, 0x33], fast=True, hold=True), cmd_read(A, 2, fast=True), cmd_write(A, [0x44]), cmd_read(A, 2)]
    await b.session(kind="script", slave_kw=dict(stretch={"bit": 900, "ack": 900, "addr_ack": 900}, read_data=(0xC6, 0x39)), check=NOPER)
    got = await b.exchange(cmds)
    want = bytes([0x77, 0, 0x52, 0xC6, 0x39, 0, 0x57, 0, 0x52, 0xC6, 0x39, 0])
    assert got == want and b.slave.received == [0x11, 0x22, 0x33, 0x44], (got.hex(), b.slave.received)
    probs, _ = b.common_problems("stretch", rates_of(cmds))
    assert not probs, probs
    b.end()
    await b.session(kind="script", slave_kw=dict(stretch={"addr_ack": 45_000}), check=NOPER)
    got = await b.exchange([cmd_write(A, [0x01, 0x02])])
    assert got == bytes([0x57, 0]), got.hex()
    b.end()
    # -- timeout and recovery
    await b.session(kind="script", slave_kw=dict(stretch={"bit": 60_000}, read_data=(0xC6, 0x39)), check=NOPER)
    got = await b.exchange([cmd_read(A, 3, fast=True)])
    assert got == bytes([0x52, 0xFF, 0xFF, 0xFF, ST_TIMEOUT]), got.hex()
    await ClockCycles(dut.clk, 30_000)                                      # the target lets go after 60,000
    b.slave.stretch = {}
    got = await b.exchange([cmd_write(A, [0x21, 0x22]), cmd_read(A, 2)], nbytes=2 + 4)
    assert got == bytes([0x57, 0, 0x52, 0xC6, 0x39, 0]), got.hex()
    probs = await b.status_problems("timeout")
    assert not probs, probs
    dut._log.info("data NACK, stretching (900 / 45,000 clocks) and the 1 ms timeout with recovery on the RTL ok")
    b.end()


def frame_levels(v, stop=1):
    return [0] + [(v >> i) & 1 for i in range(8)] + [stop]


def burst(k, n=20):
    return [cmd_read(A, n) for _ in range(k)]


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_resync_depth(dut):
    """A command cut short is abandoned after 2 ms of silence and the next one is served; so is one cut by a byte with a bad stop bit;
    a bad stop bit between commands is ignored.  Four reads in flight are all served, the fifth is swallowed (no reply, N_DROP counts
    it); a dropped write swallows its data; the host starts thread 1 3,000 clocks before thread 0 and the bridge still comes up."""
    b = Bench(dut)
    await b.session(t1_first=True)
    await b.send(bytes([0x57, A, 4, 1, 2]))
    await ClockCycles(dut.clk, 112_000)
    await b.send(cmd_write(A, [3, 9]))
    await b.wait_reply(2, 500_000)
    await ClockCycles(dut.clk, 3000)
    await b.send(bytes([0x57, A, 2]))
    await b.send_levels(frame_levels(0x07, stop=0))
    await ClockCycles(dut.clk, 112_000)
    await b.send_levels(frame_levels(0x55, stop=0))
    await ClockCycles(dut.clk, 8000)
    served = [cmd_write(A, [3, 9]), cmd_write(A, [4, 8]), cmd_read(A, 1)]
    await b.send(cmd_write(A, [4, 8]) + cmd_read(A, 1))
    await b.wait_reply(2 + 2 + 3, 500_000)
    await ClockCycles(dut.clk, 14_000)
    want, ref = expect(served)
    assert b.tx_bytes() == want, (b.tx_bytes().hex(), want.hex())
    assert b.slave.registers == ref.regs
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 2, "abrt": 2, "jobs": 3}, mb
    b.end()
    # -- depth
    await b.session()
    cmds = burst(5)
    got = await b.exchange(cmds, nbytes=4 * 22)
    exp, _ = expect(cmds[:4])
    assert got == exp, (len(got), len(exp))
    mb = await b.mailbox()
    assert mb["drop"] == 1 and mb["jobs"] == 4, mb
    b.end()
    await b.session()
    cmds = burst(4) + [cmd_write(A, bytes([9]) + bytes(40))]
    await b.send(b"".join(cmds))
    await b.wait_reply(4 * 22, 1_500_000)
    await ClockCycles(dut.clk, 20_000)
    await b.send(cmd_write(A, [0x10, 0x77]))
    await b.wait_reply(4 * 22 + 2, 500_000)
    await ClockCycles(dut.clk, 14_000)
    assert len(b.tx_bytes()) == 4 * 22 + 2
    mb = await b.mailbox()
    assert mb["drop"] == 1 and mb["jobs"] == 5, mb
    assert b.slave.registers[0x10] == 0x77 and b.slave.registers[9] == 9
    probs = await b.status_problems("depth")
    assert not probs, probs
    dut._log.info("resynchronisation, 4 commands in flight / the 5th swallowed and thread-1-first start on the RTL ok")
    b.end()


RXPAT = [0x00, 0x7F, 0x55, 0x2A, 0x01, 0x40]
RX_PUBLISHED = (417, 452)          # a host baud rate within +-4 %: bits of 417 .. 452 clocks (nominal 434.03)
RX_OK = (413, 458)                 # the measured edge on gapless frames (ISS: 413 .. 458)
RX_BAD = (412, 459)


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_rx_tolerance(dut):
    """A gapless 10-byte command from a host whose every bit lasts `bit` clocks: received at 417 / 452 (the published +-4 % baud),
    still at 413 / 458 (the measured edge), lost at 412 / 459."""
    b = Bench(dut)
    cmd = cmd_write(A, bytes([0x40]) + bytes(RXPAT))
    res = {}
    for bit in (BAUD,) + RX_PUBLISHED + RX_OK + RX_BAD:
        await b.session(baud=bit)
        mon = None
        if bit == BAUD:                                     # the stock UART monitor (3 % edge tolerance) on the TX pad as well
            mon = UartMonitor(b.pins, PIN_TX, BAUD)
            mon.start()
        await b.send(cmd)
        await ClockCycles(dut.clk, 60_000)
        res[bit] = bytes(b.slave.registers[0x40:0x40 + len(RXPAT)]) == bytes(RXPAT) and b.tx_bytes() == bytes([0x57, 0])
        if mon is not None:
            mon.stop()
            assert mon.errors == [] and mon.received == [0x57, 0], (mon.errors, mon.received)
        b.end()
    for bit in (BAUD,) + RX_PUBLISHED + RX_OK:
        assert res[bit], (bit, res)
    for bit in RX_BAD:
        assert not res[bit], (bit, res)
    dut._log.info(f"UART RX tolerance on the RTL: received at {[round(s, 2) for s, v in res.items() if v]} clocks per bit, lost at {[s for s, v in res.items() if not v]}")


# ---------------------------------------------------------------------------
# Rate changes, aborted commands, glitches, latency
# ---------------------------------------------------------------------------

TLOW_SR = 250             # published: SCL low before a repeated START, a 100 kHz command on either side (Sm tLOW 235)
TBUF_MIN = 250            # published: bus free time after a STOP, whatever rate follows (Sm tBUF 235)
GLITCH_BUSY = 4132        # published: a command's start bit may fall this many clocks after a glitch's falling edge (4,128 loses it)

# (commands, rate of the first, rate of the second): the four ordered pairs of the two rates at a repeated START.  Sm -> Fm is the
# direction the first version got wrong (tSU;STA 55, tHD;STA 70 against Sm's 235 / 200); the same-rate rows pin what must not move.
SR_PAIRS = [
    ([cmd_read(A, 30, hold=True), cmd_write(A, [0x20, 1], fast=True)], "Sm", "Fm"),
    ([cmd_write(A, bytes([0x10]) + bytes(range(29)), hold=True), cmd_read(A, 2, fast=True)], "Sm", "Fm"),
    ([cmd_write(A, bytes([0x10]) + bytes(range(59)), hold=True, fast=True), cmd_read(A, 2)], "Fm", "Sm"),
    ([cmd_read(A, 30, hold=True, fast=True), cmd_write(A, [0x20, 1])], "Fm", "Sm"),
    ([cmd_write(A, [0x10], hold=True), cmd_read(A, 2)], "Sm", "Sm"),
    ([cmd_write(A, [0x10], hold=True, fast=True), cmd_read(A, 2, fast=True)], "Fm", "Fm"),
]
XB = {"Sm": (SM, 125, 250), "Fm": (FM, 35, 52)}        # name: (UM10204 mode, QD, HH): the firmware's rate table


def sr_problems(tag, tr, a, b):
    """The repeated START (the second START of the trace) between rates `a` and `b`: the SCL low phase, tSU;STA and tHD;STA against the
    stricter UM10204 minimum of the two modes and the design values (tSU;STA = max(HH) + 3 and tHD;STA = 2 max(QD) exactly)."""
    (sa, qa, ha), (sb, qb, hb) = XB[a], XB[b]
    low, su, hd = low_before_start(tr, 1), su_sta_before(tr, 1), hd_sta_after(tr, 1)
    qd2, su_d = 2 * max(qa, qb), max(ha, hb) + 3
    out = []
    if low < max(sa.t_low, sb.t_low, qd2):
        out.append(f"{tag}: SCL low {low} clocks before the repeated START (UM10204 {max(sa.t_low, sb.t_low)}, design >= {qd2})")
    if su < max(sa.t_su_sta, sb.t_su_sta) or su != su_d:
        out.append(f"{tag}: tSU;STA {su} clocks (UM10204 {max(sa.t_su_sta, sb.t_su_sta)}, design {su_d})")
    if hd < max(sa.t_hd_sta, sb.t_hd_sta) or hd != qd2:
        out.append(f"{tag}: tHD;STA {hd} clocks (UM10204 {max(sa.t_hd_sta, sb.t_hd_sta)}, design {qd2})")
    return out


STOP_CASES = [      # (commands, the bus free time must be exactly TBUF_MIN)
    ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_write(A, []), cmd_write(A, [])], True),
    ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_write(A, [0x20, 1])], True),
    ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_read(A, 1)], True),
    ([cmd_read(A, 40, fast=True), cmd_write(A, [0x20, 1])], False),
]


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_rate_change(dut):
    """A no-STOP command at one rate with the command behind it (already queued) at the other rate: the SCL low phase before the repeated
    START is >= 250 clocks (the engine uses 2 max(QD held, QD new); the first version used the new rate's QD only and gave 195 before a
    400 kHz command behind a 100 kHz one, under the Sm tLOW of 235); and after a STOP the next START of a queued 100 kHz command comes
    >= 250 clocks later (exactly 250 behind a 60-byte 400 kHz write), judged by UM10204 at each command's rate.  Every ordered pair of the
    two rates at a repeated START is also judged by I2cRateAwareMonitor (each segment by its own mode, the stricter at the boundary) and
    its tHD;STA = 2 max(QD) and tSU;STA = max(HH) + 3 are exact: a held 100 kHz command followed by a 400 kHz repeated START took them
    from the new rate (55 / 70 clocks against Sm's 235 / 200) until the fix."""
    b = Bench(dut)
    await b.session()
    ref = RegRef(bytearray(range(256)), A)
    allc, lows, gaps, srs = [], [], [], []
    for cmds, ra, rb in SR_PAIRS:
        t0 = b.pins.cycle
        errs = []
        mon = I2cRateAwareMonitor(b.jb, [XB[ra][0], XB[rb][0]], errs, ALL)      # every segment by its own mode, the stricter at the Sr
        got = await b.exchange(cmds)
        b.jb.monitors.remove(mon)
        exp, _ = expect(cmds, ref)
        assert got == exp, (got.hex(), exp.hex())
        tr = [e for e in b.timing.trace() if e[0] >= t0]
        assert len(i2c_starts(tr)) == 2 and len(i2c_windows(tr)) == 1
        assert errs == [] and [x[1] for x in mon.bounds] == ["Sr"], (ra, rb, errs[:1], mon.bounds)
        probs = sr_problems(f"Sr {ra}->{rb}", tr, ra, rb)
        assert not probs, probs
        lows.append(low_before_start(tr, 1))
        srs.append((ra + "->" + rb, su_sta_before(tr, 1), hd_sta_after(tr, 1)))
        allc += cmds
    for cmds, exact in STOP_CASES:
        t0 = b.pins.cycle
        got = await b.exchange(cmds)
        exp, _ = expect(cmds, ref)
        assert got == exp, (got.hex(), exp.hex())
        g = bus_free_times([e for e in b.timing.trace() if e[0] >= t0])
        assert len(g) == len(cmds) - 1, g
        assert all(x == TBUF_MIN for x in g) if exact else all(x >= TBUF_MIN for x in g), (g, exact)
        gaps += g
        allc += cmds
    # TLOW_SR holds for every row here because the Fm->Fm row is held and idle (its low phase is thousands of clocks); a queued Fm->Fm
    # row would be bound by 2 max(QD) = 70, which sr_problems already checks per pair.
    assert all(x >= TLOW_SR for x in lows), lows
    probs, worst = b.common_problems("rate", rates_of(allc))
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 0, "abrt": 0, "jobs": len(allc)}, mb
    probs += await b.status_problems("rate")
    assert not probs, probs
    dut._log.info(f"rate changes on the RTL ok: SCL low before the repeated START {lows}, (rate pair, tSU;STA, tHD;STA) of each {srs}, "
                  f"bus free time after a STOP {gaps}")
    b.end()


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_abort_glitch(dut):
    """A write of 5 bytes whose first data byte has a bad stop bit: the host (unaware) sends the rest -- another write and a read --
    which must be swallowed with it (no reply, nothing on the I2C bus) until 2 ms of silence, and the next command is served; a 20 and
    a 100 clock low pulse on RX between commands are no bytes (N_FERR counts each, the commands behind them are exact); a command
    whose start bit falls 4,132 clocks after a glitch's falling edge is served, one at 4,128 is not."""
    b = Bench(dut)
    await b.session()
    await b.send(bytes([0x57, A, 5]))
    await b.send_levels(frame_levels(0x10, stop=0) + [1])
    await b.send(bytes([0x57, A, 0x01, 0xEE, 0x52, A, 3]))
    await ClockCycles(dut.clk, 112_000)
    assert b.tx_bytes() == b"", b.tx_bytes().hex()
    assert not i2c_windows(b.timing.trace()), "the rest of a cut command reached the bus"
    cmds = [cmd_write(A, [0x30, 0x99]), cmd_read(A, 1)]
    got = await b.exchange(cmds)
    exp, ref = expect(cmds)
    assert got == exp, (got.hex(), exp.hex())
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 1, "abrt": 1, "jobs": 2}, mb
    assert b.slave.registers[0x30] == 0x99 and b.slave.registers[0xEE] == 0xEE
    b.end()
    # -- glitches between commands
    await b.session()
    served = []
    for width in (20, 100):
        b.pins.set_input(PIN_RX, 0)
        await ClockCycles(dut.clk, width)
        b.pins.set_input(PIN_RX, 1)
        await ClockCycles(dut.clk, 8000)
        c = [cmd_write(A, [0x40 + width // 20, width])]
        got = await b.exchange(c)
        assert got == bytes([0x57, 0]), (width, got.hex())
        served += c
    mb = await b.mailbox()
    assert mb == {"drop": 0, "ferr": 2, "abrt": 0, "jobs": 2}, mb
    probs, _ = b.common_problems("glitch", rates_of(served))
    assert not probs, probs
    b.end()
    # -- how soon a command may follow a glitch
    res = {}
    for after in (GLITCH_BUSY, GLITCH_BUSY - 4):
        await b.session()
        await ClockCycles(dut.clk, 2000)
        b.pins.set_input(PIN_RX, 0)
        await ClockCycles(dut.clk, 20)
        b.pins.set_input(PIN_RX, 1)
        await ClockCycles(dut.clk, after - 20)
        await b.send(cmd_write(A, [0x41, 0x22], fast=True))
        await ClockCycles(dut.clk, 14_000)
        res[after] = b.slave.registers[0x41] == 0x22 and b.tx_bytes() == bytes([0x57, 0])
        b.end()
    assert res[GLITCH_BUSY] and not res[GLITCH_BUSY - 4], res
    dut._log.info(f"cut-command tail swallowed, glitches ignored, glitch recovery limit on the RTL ok: {res}")


LAT_N = 10
START_FROM_EDGE = {"write": (4388, 4389), "read": (4482, 4483)}     # last start bit's falling edge (the cycle the host sets the line) -> the I2C START
ECHO_RANGE = {"write": (-55, 378), "read": (40, 473)}


@cocotb.test(**TIMEOUT)
async def test_fw_bridge_latency(dut):
    """Ten commands (writes and reads, 400 kHz) on an idle bridge, each after a different idle time so that the host's phase against the
    bridge's free-running TX bit grid varies: the I2C START follows the falling edge of the command's last start bit by 4,388 / 4,389
    clocks (write) and 4,482 / 4,483 (read), the same numbers as on the ISS, and the echo (first reply byte) starts within its published
    range after the last stop bit (write -55 .. 378, read 40 .. 473 clocks at 115200)."""
    b = Bench(dut)
    await b.session()
    rows = []
    for k in range(LAT_N):
        kind = "read" if k & 1 else "write"
        cmd = cmd_read(A, 4, fast=True) if kind == "read" else cmd_write(A, [1, 2, 3], fast=True)
        await ClockCycles(dut.clk, 20_000 + 43 * k)
        nfr, nst = len(b.tx_frames()), len(i2c_starts(b.timing.trace()))
        await b.send(cmd)
        end = b.pins.cycle
        edge0 = b.rx_windows[-1][0]
        await b.wait_reply(len(b.tx_bytes()) + reply_length(cmd), 800_000)
        st = i2c_starts(b.timing.trace())[nst]
        echo = b.tx_frames()[nfr].start
        rows.append((kind, st - edge0, st - end, echo - end))
    dut._log.info(f"START - last-start-bit cycle / START - last stop bit / echo - last stop bit per command: {rows}")
    for kind in ("write", "read"):
        d = {r[1] for r in rows if r[0] == kind}
        assert d <= set(START_FROM_EDGE[kind]), (kind, d)
        for r in rows:
            if r[0] == kind:
                assert ECHO_RANGE[kind][0] <= r[3] <= ECHO_RANGE[kind][1], r
    probs, _ = b.common_problems("latency", ["fm"] * LAT_N)
    probs += await b.status_problems("latency")
    assert not probs, probs
    b.end()
