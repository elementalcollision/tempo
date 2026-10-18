"""RTL sign-off of the I2C firmware in fw/examples: the 24C02-style EEPROM target i2c_target.s and the 100 kHz / 400 kHz /
1 MHz controller i2c_master.s, against the independent peer models in tempo_tb/models (I2cMasterModel with its UM10204
Rev 7 Table 11 timing monitor, I2cSlaveModel(timing=...), I2cScriptedSlave, the Eeprom24C02 oracle), with the real host
port (SpiHost) for the config word, READ_MEM of the array, the C2H tokens and status words.

The ISS proof (test/tempo_tb/tests/test_i2c_target_iss.py, test_i2c_master_iss.py) carries the sweeps and the mutant
kill matrices; this module is the gate: the contract numbers of the firmware headers on the real RTL (Icarus; CI runs it
under Verilator with `rtl (i2c)`).  Where the ISS proves a bound over many phases, the RTL checks it at the boundary points.

Every peer sits on an I2cBus view (wired-AND + journal: the monitor is independent of the order cocotb runs the peer tasks
in; PinBus has one drive slot per pin) and exactly one `I2cBus.run()` task runs per bus.  Bench rules: one boot per test and
a chip reset per session (clock, PinBus and host survive), the peers are built BEFORE the firmware runs (an undriven pad
reads as a pull-up 1; a running target must see an idle bus), after any peer wait the test awaits a clock edge before it
writes a DUT signal (the peer returns in the ReadOnly phase), READ_MEM and POP never overlap (one SPI host channel), and
peers drive 0 or release, never a 1 (PinContention).

  test_fw_i2c_target              3 transfer lists at 100 and 400 kHz vs the oracle: bus results, the array read back with
                                  READ_MEM, the C2H tokens; monitor clean; the target's SDA edges 20..30 clocks after SCL falls
  test_fw_i2c_controller          rates 0 / 1 / 2: write, NOSTOP pointer + repeated-START read; status words and data;
                                  I2cSlaveModel(timing) clean; halt 0; the pad minima low / high / period 250 / 253 / 503,
                                  70 / 55 / 125, 28 / 22 / 50
  test_fw_i2c_target_corners      STOP after 0 / 3 / 7 data bits, repeated START in a byte, a foreign slave, ACK polling with
                                  tWR 3000, 8 transactions back to back at the Fm minima
  test_fw_i2c_controller_corners  data-NACK drain, a stretching scripted slave, a mixed-rate repeated-START chain, a custom
                                  timing word, a slow host at 100 and 400 kHz, and rate changes between descriptors (the bus
                                  free time after a STOP, the repeated START after a held bus) judged by the rate-aware monitor
  test_fw_i2c_host_traffic        READ_MEM hammering during target and controller transfers: exact, STATUS.late0 clear

Run: make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_i2c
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
from tempo_tb.models.eeprom24 import Eeprom24C02          # noqa: E402
from tempo_tb.models.i2c import (                         # noqa: E402
    I2cBus, I2cMasterModel, I2cRateAwareMonitor, I2cScriptedSlave, I2cSlaveModel, I2cTiming, I2cTimingMonitor)

CLK_NS = 20
TIMEOUT = dict(timeout_time=50, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")
A = 0x50
SCL, SDA = 2, 3
ARRAY = 0x400                              # the target's 256-byte array (byte address)
ALL = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "period", "glitch")
NOPER = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "glitch")
FM, SM, FMP = I2cTiming.fm(), I2cTiming.sm(), I2cTiming.fmplus()
# the pad minima of the three controller presets (low, high, period) in clocks, measured on the RTL and the ISS
PRESET_MIN = {0: (250, 253, 503), 1: (70, 55, 125), 2: (28, 22, 50)}


def fw_path(name: str) -> pathlib.Path:
    return ROOT / "fw" / "examples" / f"{name}.s"


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(fw_path(name)))


def desc(addr, n=0, read=False, nostop=False, rate=0):
    """i2c_master.s descriptor: [7:0] address byte, [15:8] n, [16] read, [17] NOSTOP, [19:18] rate (3 = custom word follows)."""
    return ((addr << 1 | (1 if read else 0)) | (n << 8) | ((1 if read else 0) << 16) | ((1 if nostop else 0) << 17)
            | (rate << 18))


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
        self.pins.set_input(SCL, None)           # whatever the previous session's peers left on the lines
        self.pins.set_input(SDA, None)

    async def session(self):
        """A chip reset and a fresh I2cBus with its one run() task: returns (bus, task); cancel the task at the end."""
        await self.reset()
        jb = I2cBus(self.pins, SCL, SDA)
        return jb, cocotb.start_soon(jb.run())

    async def start_target(self, words, cfg=A):
        """Load the target, push its config word, start thread 0, 300 cycles of boot (the peers already exist)."""
        await self.host.load_program(words)
        await self.host.push([cfg])
        await self.host.run((0,))
        await ClockCycles(self.dut.clk, 300)

    async def start_controller(self, words):
        await self.host.load_program(words)
        await self.host.run((0,))
        await ClockCycles(self.dut.clk, 200)

    async def pop_n(self, n, limit=3000, gap=200):
        got = []
        for _ in range(limit):
            got += await self.host.pop()
            if len(got) >= n:
                return got
            await ClockCycles(self.dut.clk, gap)
        raise TimeoutError(f"only {[hex(x) for x in got]}")

    async def array(self, n_words=64):
        words = await self.host.read_mem(ARRAY, n_words)
        return b"".join(w.to_bytes(4, "little") for w in words)

    async def late0(self):
        """STATUS.late0 (HOST.md section 2): thread 0's sticky LATE flag."""
        return ((await self.host.read_csr(CSR.STATUS)) >> 13) & 1


def seen_min_max(monitor, key):
    return tuple(monitor.seen[key][:2])


# ---------------------------------------------------------------------------
# The target: i2c_target.s
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_i2c_target(dut):
    """Write, pointer, repeated-START read, page wrap, a NACKed foreign address, at 100 and 400 kHz against the 24C02
    oracle: bus results, the array (READ_MEM), the C2H tokens; UM10204 monitor clean; the target's SDA moves 20..30 clocks
    (measured 24) after SCL falls, against 45 (Fm) / 172 (Sm) allowed."""
    words = fw("i2c_target")
    b = Bench(dut)
    scen = [
        [("w", A, [0x10, 0xA1, 0xA2, 0xA3]), ("w", A, [0x10]), ("r", A, 3)],
        [("w", A, [0x06, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]), ("w", A, [0x04]), ("r", A, 8)],
        [("w", 0x51, [1, 2]), ("w", A, [0xFD, 7]), ("r", A, 4)],
    ]
    for khz in (100, 400):
        jb, jt = await b.session()
        mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=khz)
        await b.start_target(words)
        ora = Eeprom24C02(A)
        for ops in scen:
            res = await mm.transfer(ops)
            want = ora.run(ops)
            assert res == want, (khz, ops, res, want)
            await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, 300)
        mem = await b.array()
        toks = await b.host.pop()
        assert mem == bytes(ora.mem), khz
        assert toks == ora.tokens, (khz, [hex(t) for t in toks], [hex(t) for t in ora.tokens])
        assert not mm.errors, [str(e) for e in mm.errors]
        vd = seen_min_max(mm.monitor, "vd")
        assert 20 <= vd[0] and vd[1] <= 30, (khz, vd)
        dut._log.info(f"target @{khz} kHz RTL ok; bus timing seen (min,max cycles): "
                      f"{ {k: tuple(v[:2]) for k, v in mm.monitor.seen.items()} }")
        jt.cancel()


# ---------------------------------------------------------------------------
# The controller: i2c_master.s
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_i2c_controller(dut):
    """100 / 400 / 1000 kHz against I2cSlaveModel + the UM10204 monitor: a 3-byte register write, then a NOSTOP pointer
    write + repeated-START read; status words and data exact; halt 0.  The pad minima are the preset numbers (low / high /
    period 250 / 253 / 503, 70 / 55 / 125, 28 / 22 / 50 clocks)."""
    words = fw("i2c_master")
    b = Bench(dut)
    for rate, spec in ((0, SM), (1, FM), (2, FMP)):
        jb, jt = await b.session()
        sl = I2cSlaveModel(jb.view("slave"), SCL, SDA, A, registers=bytearray(range(256)), timing=spec, timing_check=ALL)
        sl.start()
        await b.start_controller(words)
        await b.host.push([desc(A, 3, rate=rate), 0x10, 0xAA, 0xBB])
        st = await b.pop_n(1)
        await b.host.push([desc(A, 1, rate=rate, nostop=True), 0x10])
        st += await b.pop_n(1)
        await b.host.push([desc(A, 2, read=True, rate=rate)])
        st += await b.pop_n(3)
        assert st == [0, 0, 0xAA, 0xBB, 0], (rate, [hex(x) for x in st])
        assert sl.registers[0x10:0x12] == bytearray([0xAA, 0xBB])
        await b.host.push([0xFFFFFFFF])
        await b.host.wait_halted(0, timeout_cycles=60_000)
        assert await b.host.haltcode(0) == 0
        assert not sl.errors, [str(e) for e in sl.errors]
        got = (sl.monitor.seen["low"][0], sl.monitor.seen["high"][0], sl.monitor.seen["period"][0])
        assert got == PRESET_MIN[rate], (rate, got)
        dut._log.info(f"controller rate {rate} RTL ok; bus timing seen (min,max cycles): "
                      f"{ {k: tuple(v[:2]) for k, v in sl.monitor.seen.items()} }")
        sl.stop()
        jt.cancel()


# ---------------------------------------------------------------------------
# Corner cases
# ---------------------------------------------------------------------------

@cocotb.test(**TIMEOUT)
async def test_fw_i2c_target_corners(dut):
    """STOP after 0 / 3 / 7 data bits, a repeated START in the middle of a byte, a foreign slave on the bus, ACK polling
    during a 3000-clock write cycle, and 8 transactions back to back at the Fm minima (tBUF 65, tHD;STA 30)."""
    words = fw("i2c_target")
    b = Bench(dut)
    # -- STOP / START inside bytes, a foreign slave, ACK polling
    jb, jt = await b.session()
    mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=400)
    foreign = I2cSlaveModel(jb.view("foreign"), SCL, SDA, 0x30, registers=bytearray(16))
    foreign.start()
    await b.start_target(words, A | (3000 << 8))
    for k in (0, 3, 7):
        await mm.start()
        assert await mm.write_byte((A << 1) | 0)
        assert await mm.write_byte(0x20)
        await mm.raw_bits([1, 0, 1, 1, 0, 1, 0, 1][:k])
        await mm.stop()
    await mm.start()
    await mm.write_byte((A << 1) | 0)
    await mm.write_byte(0x40)
    await mm.raw_bits([1, 1, 0])
    await mm.start()                                 # restart in the middle of a byte
    assert await mm.write_byte((A << 1) | 1)
    d = [await mm.read_byte(True), await mm.read_byte(False)]
    await mm.stop()
    assert d == [0xFF, 0xFF], d
    res = await mm.transfer([("w", 0x30, [0x05, 0xC3]), ("w", 0x30, [0x05]), ("r", 0x30, 2), ("w", A, [0x14, 0x5A]),
                             ("w", A, [0x14]), ("r", A, 1)])
    assert res[2]["data"] == [0xC3, 0x00], res        # the foreign slave answers its own traffic ...
    assert res[5]["data"] == [0x5A], res              # ... and the target stays out of it
    # ACK polling: the write above started a 3000-clock write cycle
    r = await mm.transfer([("w", A, [0x50])])
    assert r[0]["addr_ack"] is False, r
    await mm.idle(3500)
    r = await mm.transfer([("w", A, [0x50]), ("r", A, 1)])
    assert r[1]["data"] == [0xFF], r
    await ClockCycles(dut.clk, 1)
    toks = await b.host.pop()
    assert toks == [0x20, 0x20, 0x20, 0x242], [hex(t) for t in toks]      # the C2H FIFO holds the first four
    assert not mm.errors and not foreign.errors, ([str(e) for e in mm.errors][:2], [str(e) for e in foreign.errors][:2])
    dut._log.info(f"target corner cases on the RTL ok, tokens {[hex(t) for t in toks]}")
    foreign.stop()
    jt.cancel()
    # -- 8 transfers back to back at the Fm minima
    jb, jt = await b.session()
    mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=400, low=FM.t_low, high=FM.t_high, su_sta=FM.t_su_sta,
                        hd_sta=FM.t_hd_sta, su_sto=FM.t_su_sto, buf=FM.t_buf, check=NOPER)
    await b.start_target(words)
    ora = Eeprom24C02(A)
    for i in range(8):
        ops = [("w", A, [0x70 + i, i, i + 1]), ("w", A, [0x70 + i]), ("r", A, 2)]
        got = await mm.transfer(ops)
        assert got == ora.run(ops), (i, got)
        await ClockCycles(dut.clk, 1)
    assert not mm.errors, [str(e) for e in mm.errors][:2]
    dut._log.info(f"8 transfers at the Fm minima on the RTL ok: { {k: tuple(v[:2]) for k, v in mm.monitor.seen.items()} }")
    jt.cancel()


@cocotb.test(**TIMEOUT)
async def test_fw_i2c_controller_corners(dut):
    """Data-NACK drain, a stretching scripted slave, a repeated-START chain at three rates, a custom timing word, a slow
    host (one H2C word per 3000 / 9000 clocks mid-write) at 400 and 100 kHz with the UM10204 set-up checked, and rate changes
    between descriptors: the bus free time after a STOP and the SCL low phase, tSU;STA and tHD;STA of a repeated START meet the
    stricter of the two modes (I2cRateAwareMonitor) and the design values 2 max(QD) / max(HH) + 3 of the firmware header."""
    words = fw("i2c_master")
    b = Bench(dut)
    jb, jt = await b.session()
    errs = []
    sl = I2cScriptedSlave(jb.view("slave"), SCL, SDA, A, acks=[True, False, True], stretch={"bit": 40, "ack": 300},
                          read_data=(0xC6, 0x39, 0x3C))
    cocotb.start_soon(sl.run())
    mon = I2cTimingMonitor(jb, FM, errs, ("glitch",))     # three rates in one chain: the per-rate limits are test_fw_i2c_controller's
    await b.start_controller(words)
    # data NACK on byte 1 of 3: 0x101 and the third word is discarded; then a new transaction runs
    await b.host.push([desc(A, 3, rate=1), 0x11, 0x22, 0x33])
    st = await b.pop_n(1)
    assert st == [0x101], [hex(x) for x in st]
    await ClockCycles(dut.clk, 3000)
    sl.acks = None
    await b.host.push([desc(A, 1, rate=1), 0x44])
    st = await b.pop_n(1)
    assert st == [0], [hex(x) for x in st]
    assert sl.received == [0x11, 0x22, 0x44], [hex(x) for x in sl.received]
    # mixed rates, repeated-START chain: write 400k, Sr read 100k, Sr read 1M
    await b.host.push([desc(A, 1, rate=1, nostop=True), 0x20, desc(A, 2, read=True, rate=0, nostop=True),
                       desc(A, 2, read=True, rate=2)])
    st = await b.pop_n(1 + 3 + 3)
    assert st == [0, 0xC6, 0x39, 0, 0x3C, 0xC6, 0], [hex(x) for x in st]
    # custom timing word: QD 20, HH 40
    await b.host.push([desc(A, 1, rate=3), 20 | (40 << 8), 0x55])
    st = await b.pop_n(1)
    assert st == [0]
    assert not errs, [str(e) for e in errs][:3]
    seen = {k: tuple(v[:2]) for k, v in mon.seen.items()}
    dut._log.info(f"controller corner cases on the RTL ok, stretched bus, min low/high {seen.get('low')}/{seen.get('high')}")
    await b.host.push([0xFFFFFFFF])
    await b.host.wait_halted(0, timeout_cycles=80_000)
    assert await b.host.haltcode(0) == 0
    jt.cancel()
    # slow host: one H2C word per `gap` clocks during a write, UM10204 set-up checked
    for rate, spec, gap in ((0, SM, 9000), (1, FM, 3000)):
        jb, jt = await b.session()
        slv = I2cSlaveModel(jb.view("slave"), SCL, SDA, A, registers=bytearray(range(256)), timing=spec, timing_check=ALL)
        slv.start()
        await b.start_controller(words)
        await b.host.push([desc(A, 3, rate=rate)])
        for w in (0x10, 0xAA, 0x55):
            await ClockCycles(dut.clk, gap)
            await b.host.push([w])
        st = await b.pop_n(1)
        assert st == [0] and slv.registers[0x10:0x12] == bytearray([0xAA, 0x55]), (st, slv.registers[0x10:0x12])
        assert not slv.errors, [str(e) for e in slv.errors][:3]
        assert slv.monitor.seen["su_dat"][0] >= spec.t_su_dat
        dut._log.info(f"slow host @rate {rate} ok: su_dat min {slv.monitor.seen['su_dat'][0]} (spec {spec.t_su_dat})")
        slv.stop()
        jt.cancel()
    # rate changes between descriptors: both descriptors queued, the second at another rate (QD, HH of the presets)
    qdhh = {0: (SM, 125, 250), 1: (FM, 35, 52), 2: (FMP, 14, 19)}
    for kind, ra, rb in (("stop", 1, 0), ("stop", 0, 2), ("sr_w", 0, 1), ("sr_r", 0, 2), ("sr_w", 1, 2)):
        jb, jt = await b.session()
        errs = []
        sl = I2cScriptedSlave(jb.view("slave"), SCL, SDA, A, read_data=(0xA5, 0x5A))
        task = cocotb.start_soon(sl.run())
        (sa, qa, ha), (sb, qb, hb) = qdhh[ra], qdhh[rb]
        mon = I2cRateAwareMonitor(jb, [sa, sb], errs, ALL)
        await b.start_controller(words)
        if kind == "stop":          # write 2 at ra, STOP, read 1 at rb
            await b.host.push([desc(A, 2, rate=ra), 0x10, 0xAA, desc(A, 1, read=True, rate=rb)])
            want = [0, 0xA5, 0]
        elif kind == "sr_w":        # write 1 at ra held, repeated START, read 2 at rb
            await b.host.push([desc(A, 1, rate=ra, nostop=True), 0x10, desc(A, 2, read=True, rate=rb)])
            want = [0, 0xA5, 0x5A, 0]
        else:                       # read 2 at ra held, repeated START, write 1 at rb
            await b.host.push([desc(A, 2, read=True, rate=ra, nostop=True), desc(A, 1, rate=rb), 0x42])
            want = [0xA5, 0x5A, 0, 0]
        st = await b.pop_n(len(want))
        await ClockCycles(dut.clk, 700)
        tag = f"{kind} rate {ra} -> {rb}"
        assert st == want, (tag, [hex(x) for x in st])
        assert not errs, (tag, [str(e) for e in errs][:3])
        assert [x[1] for x in mon.bounds] == (["P"] if kind == "stop" else ["Sr"]), (tag, mon.bounds)
        val, q2 = mon.bounds[0][2], 2 * max(qa, qb)
        if kind == "stop":
            assert val >= max(sa.t_buf, sb.t_buf) and val >= q2, (tag, val)
            dut._log.info(f"rate change {tag} on the RTL: bus free time {val} clocks (UM10204 {max(sa.t_buf, sb.t_buf)}, 2 max QD {q2})")
        else:
            su, hd = mon.seen["su_sta"][0], mon.seen["hd_sta:sr"][0]
            assert val >= max(sa.t_low, sb.t_low) and val >= q2, (tag, val)
            assert su >= max(sa.t_su_sta, sb.t_su_sta) and su >= max(ha, hb) + 3, (tag, su)
            assert hd >= max(sa.t_hd_sta, sb.t_hd_sta) and hd >= q2, (tag, hd)
            dut._log.info(f"rate change {tag} on the RTL: SCL low {val}, tSU;STA {su}, tHD;STA {hd} clocks (UM10204 "
                          f"{max(sa.t_low, sb.t_low)} / {max(sa.t_su_sta, sb.t_su_sta)} / {max(sa.t_hd_sta, sb.t_hd_sta)})")
        task.cancel()
        jt.cancel()


@cocotb.test(**TIMEOUT)
async def test_fw_i2c_host_traffic(dut):
    """The host reading memory (READ_MEM) all through a transfer steals up to one thread slot per 16 clocks (ISA.md 1.3): the
    target must stay exact with its SDA timing inside the limits; the controller must stay exact and LATE-free."""
    target = fw("i2c_target")
    master = fw("i2c_master")
    b = Bench(dut)
    for khz in (100, 400):
        jb, jt = await b.session()
        mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=khz)
        await b.start_target(target)
        stop = [False]
        reads = [0]

        async def hammer():
            while not stop[0]:
                await b.host.read_mem(ARRAY, 16)
                reads[0] += 1
        task = cocotb.start_soon(hammer())
        ora = Eeprom24C02(A)
        ops = [("w", A, [0x10, 1, 2, 3, 4, 5, 6, 7, 8]), ("w", A, [0x10]), ("r", A, 8)]
        got = await mm.transfer(ops)
        await ClockCycles(dut.clk, 1)
        assert got == ora.run(ops), got
        stop[0] = True
        await task
        late0 = await b.late0()
        vd = seen_min_max(mm.monitor, "vd")
        dut._log.info(f"target @{khz} kHz with {reads[0]} host READ_MEMs during the transfer: exact, STATUS.late0={late0}, "
                      f"tVD seen {vd} (limit {FM.t_vd}), errors {[str(e) for e in mm.errors][:1]}")
        assert not mm.errors, [str(e) for e in mm.errors][:2]
        assert late0 == 0 and 20 <= vd[0] and vd[1] <= 30, (late0, vd)
        jt.cancel()
    for rate, spec in ((1, FM), (2, FMP)):
        jb, jt = await b.session()
        slv = I2cSlaveModel(jb.view("slave"), SCL, SDA, A, registers=bytearray(range(256)), timing=spec, timing_check=ALL)
        slv.start()
        await b.start_controller(master)
        await b.host.push([desc(A, 1, rate=rate, nostop=True), 0x10, desc(A, 2, read=True, rate=rate)])
        for _ in range(30):                           # the SPI port is single-channel: READ_MEM now, POP after the transfer
            await b.host.read_mem(0xFF0, 4)
        await ClockCycles(dut.clk, 6000)
        st = await b.pop_n(1 + 2 + 1)
        late0 = await b.late0()
        dut._log.info(f"controller rate {rate} with host READ_MEMs: status words {[hex(x) for x in st]}, "
                      f"STATUS.late0={late0}, errors {[str(e) for e in slv.errors][:1]}")
        assert st == [0, 0x10, 0x11, 0], [hex(x) for x in st]
        assert not slv.errors, [str(e) for e in slv.errors][:2]
        assert late0 == 0
        slv.stop()
        jt.cancel()
