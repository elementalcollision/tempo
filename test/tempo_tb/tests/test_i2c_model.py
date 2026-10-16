"""I2cSlaveModel vs. a small hand-rolled pure-Python I2C master stub,
using two FakePinBus *views* sharing one bus (proper open-drain wired-AND
between two independent peers) -- no cocotb involved.

The five tests below are the original register-model tests, unchanged.  The X rows after them cover the UM10204 timing
peers added next to I2cSlaveModel (no chip, no firmware; X02/X03 run on the idle ISS Machine of i2c_iss_rig, which is
only the wired-AND pad of the I2cBus):
  X01 I2cTimingMonitor self-test on synthetic waveforms: silent at every limit, one cycle inside fires the rule, the same
      wave passes with that rule switched off; period and glitch rules
  X02 I2cMasterModel vs I2cSlaveModel(timing=...) at Sm / Fm / Fm+ x stretch 0 / 25 x jitter 0 / 3
  X03 I2cScriptedSlave: NACK on byte k, address NACK, read_data cycling, bit / ACK / address-ACK stretching
  X04 Eeprom24C02 against hand-computed vectors (page wrap, read wrap, busy window, tokens)
  X05 I2cSlaveModel default construction unchanged; timing= on a non-view pinbus raises TypeError
  X06 a current-address read before any pointer write returns registers[0], [1] (it used to raise TypeError)
"""

import asyncio

import pytest

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.i2c import I2cProtocolError, I2cSlaveModel
from tempo_tb.models.eeprom24 import Eeprom24C02
from tempo_tb.models.i2c import (
    I2cMasterModel,
    I2cScriptedSlave,
    I2cStretchTimeout,
    I2cTiming,
    I2cTimingError,
    I2cTimingMonitor,
)
from i2c_iss_rig import ALL, SCL as ISS_SCL, SDA as ISS_SDA, Rig

SCL, SDA = 0, 1
ADDRESS = 0x50
HALF_PERIOD = 6
CLOCK_BUDGET = 6000  # generous; the clock task is cancelled once the sequence completes


class I2cMasterStub:
    """Just enough I2C master, written independently of I2cSlaveModel, to
    exercise it: start/repeated-start/stop, byte write with ACK readback,
    byte read with ACK/NACK, and clock-stretch-aware SCL release. Only
    ever a *passive* participant in time (wait_cycle()) -- the test drives
    the shared clock via run_with_clock()."""

    def __init__(self, pins, scl=SCL, sda=SDA, half_period=HALF_PERIOD, stretch_timeout=500):
        self.pins = pins
        self.scl, self.sda = scl, sda
        self.half = half_period
        self.stretch_timeout = stretch_timeout
        pins.set_input(scl, None)
        pins.set_input(sda, None)

    async def _settle(self, n=None):
        for _ in range(n or self.half):
            await self.pins.wait_cycle()

    async def _release_scl_and_wait_high(self):
        self.pins.set_input(self.scl, None)
        for _ in range(self.stretch_timeout):
            await self.pins.wait_cycle()
            if self.pins.resolved(self.scl) == 1:
                return
        raise TimeoutError("SCL clock-stretch timeout")

    async def _clock_pulse(self):
        await self._release_scl_and_wait_high()
        await self._settle()
        self.pins.set_input(self.scl, 0)
        await self._settle()

    async def start_cond(self) -> None:
        self.pins.set_input(self.sda, None)
        self.pins.set_input(self.scl, None)
        await self._settle()
        self.pins.set_input(self.sda, 0)  # falls while SCL high -> START
        await self._settle()
        self.pins.set_input(self.scl, 0)
        await self._settle()

    async def repeated_start(self) -> None:
        self.pins.set_input(self.sda, None)
        await self._release_scl_and_wait_high()
        await self._settle()
        self.pins.set_input(self.sda, 0)
        await self._settle()
        self.pins.set_input(self.scl, 0)
        await self._settle()

    async def stop_cond(self) -> None:
        self.pins.set_input(self.sda, 0)
        await self._settle()
        await self._release_scl_and_wait_high()
        await self._settle()
        self.pins.set_input(self.sda, None)  # rises while SCL high -> STOP
        await self._settle()

    async def _write_bit(self, bit: int) -> None:
        self.pins.set_input(self.sda, 0 if bit == 0 else None)
        await self._settle()
        await self._clock_pulse()

    async def _read_bit(self) -> int:
        self.pins.set_input(self.sda, None)
        await self._settle()
        await self._release_scl_and_wait_high()
        bit = self.pins.resolved(self.sda)
        await self._settle()
        self.pins.set_input(self.scl, 0)
        await self._settle()
        return bit

    async def write_byte(self, byte: int) -> bool:
        """Returns True if ACKed."""
        for i in range(7, -1, -1):
            await self._write_bit((byte >> i) & 1)
        return (await self._read_bit()) == 0

    async def read_byte(self, ack: bool = True) -> int:
        value = 0
        for _ in range(8):
            value = (value << 1) | await self._read_bit()
        await self._write_bit(0 if ack else 1)
        return value


def _make_pair(registers=None, stretch_cycles=0):
    slave_view = FakePinBus(who="slave")
    master_view = FakePinBus(shared=slave_view.bus, who="master")
    slave = I2cSlaveModel(slave_view, SCL, SDA, ADDRESS, registers=registers,
                           stretch_cycles=stretch_cycles)
    master = I2cMasterStub(master_view)
    return master, slave, master_view


def test_i2c_register_write():
    async def sequence(master):
        await master.start_cond()
        acks = [
            await master.write_byte((ADDRESS << 1) | 0),  # write
            await master.write_byte(0x03),                # register index
            await master.write_byte(0xAB),                # data
        ]
        await master.stop_cond()
        return acks

    async def main():
        master, slave, pins = _make_pair(registers=bytearray(16))
        task = asyncio.create_task(slave.run())
        try:
            acks = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return slave, acks

    slave, acks = asyncio.run(main())
    assert acks == [True, True, True]
    assert slave.registers[3] == 0xAB
    assert slave.errors == []
    events = [e["event"] for e in slave.log]
    assert events == ["start", "addr", "reg_idx", "write", "stop"]


def test_i2c_register_read_with_repeated_start():
    async def sequence(master):
        await master.start_cond()
        ok_w = await master.write_byte((ADDRESS << 1) | 0)
        ok_idx = await master.write_byte(0x05)  # start reading at reg 5
        await master.repeated_start()
        ok_r = await master.write_byte((ADDRESS << 1) | 1)  # read
        b0 = await master.read_byte(ack=True)
        b1 = await master.read_byte(ack=False)  # NACK: stop after this byte
        await master.stop_cond()
        return ok_w, ok_idx, ok_r, b0, b1

    async def main():
        regs = bytearray(range(16))
        master, slave, pins = _make_pair(registers=regs)
        task = asyncio.create_task(slave.run())
        try:
            result = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return slave, result

    slave, (ok_w, ok_idx, ok_r, b0, b1) = asyncio.run(main())
    assert (ok_w, ok_idx, ok_r) == (True, True, True)
    assert (b0, b1) == (5, 6)
    assert slave.errors == []


def test_i2c_foreign_address_not_acked():
    async def sequence(master):
        await master.start_cond()
        other_address = (ADDRESS + 1) & 0x7F
        ack = await master.write_byte((other_address << 1) | 0)
        await master.stop_cond()
        return ack

    async def main():
        master, slave, pins = _make_pair(registers=bytearray(4))
        task = asyncio.create_task(slave.run())
        try:
            ack = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return ack, slave

    ack, slave = asyncio.run(main())
    assert ack is False
    assert [e["event"] for e in slave.log] == ["start", "addr", "stop"]


def test_i2c_clock_stretching_completes_correctly():
    async def sequence(master):
        await master.start_cond()
        acks = [
            await master.write_byte((ADDRESS << 1) | 0),
            await master.write_byte(0x00),
            await master.write_byte(0x77),
        ]
        await master.stop_cond()
        return acks

    async def main():
        master, slave, pins = _make_pair(registers=bytearray(4), stretch_cycles=25)
        task = asyncio.create_task(slave.run())
        try:
            start = pins.cycle
            acks = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            elapsed = pins.cycle - start
        finally:
            task.cancel()
        return slave, acks, elapsed

    slave, acks, elapsed = asyncio.run(main())
    assert acks == [True, True, True]
    assert slave.registers[0] == 0x77
    assert slave.errors == []
    # three stretch events (ACK_ADDR_W, ACK_DATA_W x2) of 25 cycles each
    assert elapsed > 3 * 25


def test_i2c_protocol_violation_simultaneous_change_flagged():
    async def main():
        slave_view = FakePinBus(who="slave")
        bus = slave_view.bus
        slave = I2cSlaveModel(slave_view, SCL, SDA, ADDRESS)
        task = asyncio.create_task(slave.run())
        try:
            # This test is its own (sole) clock driver throughout -- no
            # run_with_clock needed, since nothing else actively ticks.
            await bus.tick()
            # force both signals to change in the same tick -- something no
            # honest peer (start/stop included) ever does.
            bus.set_input(SCL, 0, "glitch")
            bus.set_input(SDA, 0, "glitch")
            await bus.tick()
            bus.set_input(SCL, None, "glitch")
            bus.set_input(SDA, None, "glitch")
            await bus.tick()
            await bus.run_cycles(2)
        finally:
            task.cancel()
        return slave

    slave = asyncio.run(main())
    assert any(isinstance(e, I2cProtocolError) for e in slave.errors)


# ---------------------------------------------------------------------------
# X01: the timing monitor on synthetic waveforms (no bus: I2cTimingMonitor(None, ...).sample())
# ---------------------------------------------------------------------------

FM_SPEC = I2cTiming.fm()


def _wave(low=65, high=30, sda_delay=20, su_sta=30, hd_sta=30, su_sto=30, buf=65, vd=None, su_dat_gap=None):
    """(events, end cycle) of one Fm waveform: START, a 9-bit byte, repeated START, one bit, STOP, idle `buf`, START.  The
    defaults sit exactly on the Fm limits (tLOW 65, tHIGH 30, tSU;STA = tHD;STA = tSU;STO 30, tBUF 65); a keyword moves one
    quantity one cycle inside its limit.  `vd` delays the SDA change of bit 4 to that many cycles after the fall;
    `su_dat_gap` makes the SDA change of bit 2 land that many cycles before the rise."""
    ev = []                                        # (cycle, signal, level)
    c = 100

    def put(cyc, sig, lvl):
        ev.append((cyc, sig, lvl))
    put(c, "sda", 0)                               # START
    c += hd_sta
    put(c, "scl", 0)
    fall = c
    bits = [1, 0, 1, 1, 0, 0, 1, 0, 1]             # the 9th is the ACK slot (modelled as data)
    for k, b in enumerate(bits):
        d = sda_delay if vd is None or k != 4 else vd
        if su_dat_gap is not None and k == 2:
            d = low - su_dat_gap
        put(fall + d, "sda", b)
        put(fall + low, "scl", 1)
        put(fall + low + high, "scl", 0)
        fall = fall + low + high
    put(fall + sda_delay, "sda", 1)                # repeated START
    rise = fall + low
    put(rise, "scl", 1)
    sd = rise + su_sta
    put(sd, "sda", 0)
    fall2 = sd + hd_sta
    put(fall2, "scl", 0)
    put(fall2 + sda_delay, "sda", 0)               # one bit, then STOP
    r2 = fall2 + low
    put(r2, "scl", 1)
    put(r2 + high, "scl", 0)
    f3 = r2 + high
    put(f3 + sda_delay, "sda", 0)
    r3 = f3 + low
    put(r3, "scl", 1)
    stop = r3 + su_sto
    put(stop, "sda", 1)
    start2 = stop + buf
    put(start2, "sda", 0)
    put(start2 + hd_sta, "scl", 0)
    ev.sort()
    return ev, start2 + hd_sta + 20


def _replay(ev, end, check=None):
    errs = []
    mon = I2cTimingMonitor(None, FM_SPEC, errs, check)
    scl = sda = 1
    i = 0
    for cyc in range(0, end + 5):
        while i < len(ev) and ev[i][0] == cyc:
            if ev[i][1] == "scl":
                scl = ev[i][2]
            else:
                sda = ev[i][2]
            i += 1
        mon.sample(cyc, scl, sda)
    return errs, mon


def _rules_of(errs):
    return {str(e).split(": ")[1].split(" =")[0] for e in errs if isinstance(e, I2cTimingError)}


X01_RULES = [
    ("low", dict(low=64)),
    ("high", dict(high=29)),
    ("su_sta", dict(su_sta=29)),
    ("hd_sta", dict(hd_sta=29)),
    ("su_sto", dict(su_sto=29)),
    ("buf", dict(buf=64)),
    ("vd", dict(vd=46)),
    ("su_dat", dict(su_dat_gap=4)),
]


def test_x01_waveform_exactly_at_the_fm_limits_is_silent():
    ev, end = _wave()
    errs, mon = _replay(ev, end, check=tuple(r for r in I2cTimingMonitor.ALL if r != "period"))
    assert errs == []
    seen = {k: tuple(v[:2]) for k, v in mon.seen.items()}
    assert seen["low"] == (65, 65) and seen["hd_sta"] == (30, 30) and seen["su_sta"] == (30, 30)
    assert seen["su_sto"] == (30, 30) and seen["buf"] == (65, 65) and seen["high"][0] == 30
    assert seen["vd"] == (20, 20) and seen["su_dat"] == (45, 45)


@pytest.mark.parametrize("rule,kw", X01_RULES, ids=[r for r, _ in X01_RULES])
def test_x01_one_cycle_inside_the_limit_is_flagged(rule, kw):
    ev, end = _wave(**kw)
    errs, _ = _replay(ev, end)
    assert rule in _rules_of(errs), (rule, sorted(_rules_of(errs)))


@pytest.mark.parametrize("rule,kw", X01_RULES, ids=[r for r, _ in X01_RULES])
def test_x01_with_that_rule_off_the_same_wave_passes(rule, kw):
    ev, end = _wave(**kw)
    off = tuple(r for r in I2cTimingMonitor.ALL if r != rule)
    errs, _ = _replay(ev, end, check=off)
    assert rule not in _rules_of(errs), (rule, sorted(_rules_of(errs)))


def test_x01_period_below_the_fm_minimum_is_flagged():
    ev, end = _wave()                              # low 65 + high 30 = 95 < 125 (2.5 us)
    errs, _ = _replay(ev, end)
    assert "period" in _rules_of(errs)


def test_x01_a_400khz_wave_is_period_clean():
    ev, end = _wave(low=70, high=55)
    errs, _ = _replay(ev, end)
    assert "period" not in _rules_of(errs), [str(e) for e in errs][:2]


def test_x01_sda_and_scl_in_the_same_cycle_is_a_glitch():
    errs = []
    mon = I2cTimingMonitor(None, FM_SPEC, errs, None)
    mon.sample(0, 1, 1)
    mon.sample(1, 0, 0)
    assert any(isinstance(e, I2cProtocolError) and "same cycle" in str(e) for e in errs)
    errs2 = []
    mon2 = I2cTimingMonitor(None, FM_SPEC, errs2, tuple(r for r in I2cTimingMonitor.ALL if r != "glitch"))
    mon2.sample(0, 1, 1)
    mon2.sample(1, 0, 0)
    assert errs2 == []


# ---------------------------------------------------------------------------
# X02: I2cMasterModel against I2cSlaveModel(timing=...) -- the two models validate each other
# ---------------------------------------------------------------------------

X02_CASES = [(rate, stretch, jitter) for rate in (100, 400, 1000) for stretch in (0, 25) for jitter in (0, 3)]


def _bus_rig():
    """An idle Machine (thread 0 runs NOPs, nothing driven) is the wired-AND pad of an I2cBus: the models alone on a bus."""
    return Rig([0] * 4, boot=0)


@pytest.mark.parametrize("rate,stretch,jitter", X02_CASES, ids=[f"{r}k-stretch{s}-jitter{j}" for r, s, j in X02_CASES])
def test_x02_master_model_against_slave_model(rate, stretch, jitter):
    spec = I2cTiming.for_khz(rate)
    rig = _bus_rig()
    jb = rig.jbus()
    sl = I2cSlaveModel(jb.view("slave"), ISS_SCL, ISS_SDA, 0x50, registers=bytearray(range(256)), stretch_cycles=stretch,
                       timing=spec, timing_check=ALL)
    mm = I2cMasterModel(jb.view("master"), ISS_SCL, ISS_SDA, rate_khz=rate, jitter=jitter, seed=rate, monitor=False)
    rig.add(sl.run())

    async def main():
        await mm.idle(20)
        res = await mm.transfer([("w", 0x50, [0x30, 0xDE, 0xAD]), ("w", 0x50, [0x30]), ("r", 0x50, 3),
                                 ("w", 0x51, [1])])
        await mm.idle(10)                      # the slave sees the STOP a cycle after the pad does
        return res
    res = rig.run(main(), maxc=2_000_000)
    assert [r.get("acks", r.get("data")) for r in res] == [[True, True, True], [True], [0xDE, 0xAD, 0x32], []]
    assert res[3]["addr_ack"] is False
    assert sl.registers[0x30:0x32] == bytearray([0xDE, 0xAD])
    assert sl.errors == []
    ev = [e["event"] for e in sl.log]
    assert ev.count("start") == 4 and ev.count("stop") == 1 and sl.monitor is not None


# ---------------------------------------------------------------------------
# X03: I2cScriptedSlave -- NACK injection, read data, stretching -- against I2cMasterModel
# ---------------------------------------------------------------------------

def _scripted(ops, rate=400, mm_kw=None, **slave_kw):
    rig = _bus_rig()
    jb = rig.jbus()
    sl = I2cScriptedSlave(jb.view("slave"), ISS_SCL, ISS_SDA, 0x50, **slave_kw)
    mm = I2cMasterModel(jb.view("master"), ISS_SCL, ISS_SDA, rate_khz=rate, **(mm_kw or {}))
    rig.add(sl.run())

    async def main():
        await mm.idle(20)
        res = await mm.transfer(ops)
        await mm.idle(10)                      # the slave sees the STOP a cycle after the pad does
        return res
    res = rig.run(main(), maxc=3_000_000)
    return sl, mm, res


@pytest.mark.parametrize("k", [0, 1, 2])
def test_x03_scripted_slave_nacks_byte_k(k):
    acks = [i != k for i in range(3)]
    sl, mm, res = _scripted([("w", 0x50, [1, 2, 3])], acks=acks)
    assert res[0]["addr_ack"] is True and res[0]["acks"] == acks
    assert sl.received == [1, 2, 3]
    assert [e[2] for e in sl.events if e[0] == "wbyte"] == acks
    assert mm.errors == []


def test_x03_scripted_slave_ignores_a_foreign_address():
    sl, mm, res = _scripted([("w", 0x51, [1, 2])])
    assert res == [{"addr_ack": False, "acks": []}]
    assert sl.received == [] and [e[:3] for e in sl.events if e[0] == "addr"] == [("addr", 0x51 << 1, False)]


def test_x03_scripted_slave_cycles_its_read_data():
    sl, mm, res = _scripted([("r", 0x50, 7)], read_data=(0x11, 0x22, 0x33))
    want = [0x11, 0x22, 0x33, 0x11, 0x22, 0x33, 0x11]
    assert res[0]["data"] == want and sl.sent == want
    assert [e[0] for e in sl.events].count("master_nack") == 1
    assert mm.errors == []


def test_x03_scripted_slave_sees_a_repeated_start_and_a_stop():
    sl, mm, res = _scripted([("w", 0x50, [0x10]), ("r", 0x50, 2)])
    assert res[1]["data"] == [0xA5, 0x5A] and sl.received == [0x10]
    names = [e[0] for e in sl.events]
    assert names.count("start") == 2 and names.count("stop") == 1
    assert mm.errors == []


@pytest.mark.parametrize("key,n", [("bit", 300), ("ack", 500), ("addr_ack", 700)])
def test_x03_scripted_slave_stretches_the_clock(key, n):
    """Each stretch key alone, longer than the controller's own 70-cycle low phase: the transfer is still exact, the
    controller waited (`stretched`), and the monitor sees only longer lows."""
    low = I2cTiming.fm().t_low
    sl, mm, res = _scripted([("w", 0x50, [0x10, 0x20]), ("r", 0x50, 2)], stretch={key: n}, mm_kw=dict(check=("glitch",)))
    assert res[0]["acks"] == [True, True] and res[1]["data"] == [0xA5, 0x5A]
    assert n - low - 8 <= mm.stretched <= n, (key, mm.stretched)
    assert mm.errors == []
    assert mm.monitor.seen["low"][1] >= n


def test_x03_a_stretch_beyond_the_controller_timeout_raises():
    assert issubclass(I2cStretchTimeout, I2cProtocolError)
    rig = _bus_rig()
    jb = rig.jbus()
    sl = I2cScriptedSlave(jb.view("slave"), ISS_SCL, ISS_SDA, 0x50, stretch={"addr_ack": 500})
    mm = I2cMasterModel(jb.view("master"), ISS_SCL, ISS_SDA, rate_khz=400, stretch_timeout=100)
    rig.add(sl.run())

    async def main():
        await mm.idle(20)
        return await mm.transfer([("w", 0x50, [1])])
    with pytest.raises(I2cStretchTimeout):
        rig.run(main(), maxc=200_000)


# ---------------------------------------------------------------------------
# X04: the 24C02 oracle against hand-computed vectors
# ---------------------------------------------------------------------------

def test_x04_a_fresh_device_is_erased_and_the_pointer_is_zero():
    e = Eeprom24C02(0x50)
    assert e.mem == bytearray([0xFF] * 256) and e.ptr == 0 and e.tokens == []
    assert e.run([("r", 0x50, 3)]) == [{"addr_ack": True, "data": [0xFF, 0xFF, 0xFF]}]
    assert e.ptr == 3 and e.tokens == [0x203]                      # pointer 3, bit 9 = read


def test_x04_a_page_write_wraps_inside_the_8_byte_page():
    """Pointer 6, bytes 1..10: they land at 6, 7, 0, 1, 2, 3, 4, 5 and then 6, 7 again (9 and 10 overwrite 1 and 2)."""
    e = Eeprom24C02(0x50)
    r = e.run([("w", 0x50, [0x06] + list(range(1, 11)))])
    assert r == [{"addr_ack": True, "acks": [True] * 11}]
    assert list(e.mem[0:8]) == [3, 4, 5, 6, 7, 8, 9, 10]
    assert all(b == 0xFF for b in e.mem[8:])
    assert e.ptr == 0 and e.tokens == [0x100]                      # pointer after = 0 (page wrapped), bit 8 = wrote


def test_x04_the_page_boundary_is_per_page_not_per_array():
    e = Eeprom24C02(0x50)
    e.run([("w", 0x50, [0x0E, 0xAA, 0xBB, 0xCC])])                 # 0x0E, 0x0F, then back to 0x08
    assert (e.mem[0x0E], e.mem[0x0F], e.mem[0x08]) == (0xAA, 0xBB, 0xCC) and e.mem[0x10] == 0xFF


def test_x04_a_sequential_read_wraps_255_to_0():
    e = Eeprom24C02(0x50)
    for a, v in {0xFD: 1, 0xFE: 2, 0xFF: 3, 0: 4, 1: 5, 2: 6}.items():
        e.mem[a] = v
    r = e.run([("w", 0x50, [0xFD]), ("r", 0x50, 6)])               # random read: pointer write, repeated START, read
    assert r[1]["data"] == [1, 2, 3, 4, 5, 6]
    assert e.ptr == 3 and e.tokens == [0x203]                       # ONE token: the repeated START does not end it


def test_x04_the_pointer_survives_a_stop_and_every_byte_sent_advances_it():
    e = Eeprom24C02(0x50)
    for i in range(8):
        e.mem[0x20 + i] = 0x80 + i
    e.run([("w", 0x50, [0x20])])
    assert e.tokens == [0x20]                                      # an address-pointer-only write: no flags
    assert e.run([("r", 0x50, 2)])[0]["data"] == [0x80, 0x81]       # current address read starts at the kept pointer
    assert e.run([("r", 0x50, 1)])[0]["data"] == [0x82]
    assert e.tokens == [0x20, 0x222, 0x223]


def test_x04_foreign_addresses_are_not_acked_and_leave_no_token():
    e = Eeprom24C02(0x50)
    r = e.run([("w", 0x51, [1, 2]), ("w", 0x50, [0x10, 0x5A])])
    assert r == [{"addr_ack": False, "acks": []}]                  # the NACKed address ends the list (default on_addr_nack)
    assert e.tokens == [] and e.mem[0x10] == 0xFF
    r = e.run([("w", 0x51, [1, 2]), ("w", 0x50, [0x10, 0x5A])], on_addr_nack="continue")
    assert r[0]["addr_ack"] is False and r[1]["acks"] == [True, True] and e.mem[0x10] == 0x5A
    assert e.tokens == [0x111]


def test_x04_ack_polling_busy_window():
    e = Eeprom24C02(0x50, twr=1000)
    e.run([("w", 0x50, [0x10, 0x42])], cycles=[100, 200])           # write cycle from the STOP at 200 to 1200
    assert e.tokens == [0x111] and e.busy_until == 1200
    assert e.run([("w", 0x50, [0x10])], cycles=[500, 600]) == [{"addr_ack": False, "acks": []}]
    assert e.run([("w", 0x50, [0x10])], cycles=[1199, 1300]) == [{"addr_ack": False, "acks": []}]
    r = e.run([("w", 0x50, [0x10]), ("r", 0x50, 1)], cycles=[1200, 1210, 1300])
    assert r[0]["addr_ack"] is True and r[1]["data"] == [0x42]
    assert e.tokens == [0x111, 0x211]                               # no token for the NACKed attempts; read, pointer 0x11
    # a read-only transaction does not start a write cycle
    assert e.busy_until == 1200


def test_x04_data_is_stored_as_it_arrives_and_a_read_before_select_is_erased():
    e = Eeprom24C02(0x50)
    assert e.read() == 0xFF and e.write(1) is False                # not selected: no ACK, no data
    assert e.start(0x50, 0) is True and e.write(0x05) and e.write(0x77)
    assert e.mem[0x05] == 0x77                                      # visible before the STOP (deviation from a real 24C02)
    e.stop()
    assert e.tokens == [0x106]


# ---------------------------------------------------------------------------
# X05 / X06: I2cSlaveModel -- default behaviour unchanged, opt-in timing, the first-read fix
# ---------------------------------------------------------------------------

def test_x05_default_construction_has_no_monitor_and_keeps_positional_arguments():
    pins = FakePinBus(who="slave")
    slave = I2cSlaveModel(pins, SCL, SDA, ADDRESS, bytearray(4), 25)
    assert slave.monitor is None and slave.errors == [] and slave.stretch_cycles == 25
    assert slave.registers == bytearray(4) and slave.address == ADDRESS


def test_x05_timing_is_keyword_only_and_needs_an_i2c_bus_view():
    pins = FakePinBus(who="slave")
    with pytest.raises(TypeError, match="timing= needs an I2cBus view"):
        I2cSlaveModel(pins, SCL, SDA, ADDRESS, timing=I2cTiming.sm())
    with pytest.raises(TypeError):
        I2cSlaveModel(pins, SCL, SDA, ADDRESS, bytearray(4), 0, I2cTiming.sm())       # not positional


def test_x05_timing_attaches_a_monitor_to_the_bus_view_with_the_default_rules():
    rig = _bus_rig()
    jb = rig.jbus()
    slave = I2cSlaveModel(jb.view("slave"), ISS_SCL, ISS_SDA, 0x50, timing=I2cTiming.fm())
    assert slave.monitor is not None and slave.monitor in jb.monitors and slave.monitor.errors is slave.errors
    assert slave.monitor.check == set(ALL) - {"vd"}          # not "vd": the SDA edges it would time are the model's own
    own = I2cSlaveModel(jb.view("slave2"), ISS_SCL, ISS_SDA, 0x51, timing=I2cTiming.fm(), timing_check=("low",))
    assert own.monitor.check == {"low"}
    for coro in rig.bg:                                      # the bus task was never started
        coro.close()


def test_x06_a_current_address_read_before_any_pointer_write_starts_at_register_0():
    """Used to raise TypeError (reg_idx None + 1) when the master ACKed the first byte."""
    async def sequence(master):
        await master.start_cond()
        ok_a = await master.write_byte((ADDRESS << 1) | 1)
        b0 = await master.read_byte(ack=True)
        b1 = await master.read_byte(ack=False)
        await master.stop_cond()
        return ok_a, b0, b1

    async def main():
        master, slave, pins = _make_pair(registers=bytearray([0xA0, 0xA1, 0xA2, 0xA3]))
        task = asyncio.create_task(slave.run())
        try:
            res = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return slave, res

    slave, res = asyncio.run(main())
    assert res == (True, 0xA0, 0xA1)
    assert slave.errors == []


def test_x06_a_write_addressed_repeated_start_read_before_the_index_byte_starts_at_register_0():
    async def sequence(master):
        await master.start_cond()
        ok_w = await master.write_byte((ADDRESS << 1) | 0)
        await master.repeated_start()
        ok_r = await master.write_byte((ADDRESS << 1) | 1)
        b0 = await master.read_byte(ack=True)
        b1 = await master.read_byte(ack=False)
        await master.stop_cond()
        return ok_w, ok_r, b0, b1

    async def main():
        master, slave, pins = _make_pair(registers=bytearray([0xB0, 0xB1, 0xB2, 0xB3]))
        task = asyncio.create_task(slave.run())
        try:
            res = await run_with_clock(pins, sequence(master), CLOCK_BUDGET)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return slave, res

    slave, res = asyncio.run(main())
    assert res == (True, True, 0xB0, 0xB1)
    assert slave.errors == []
