"""I2cSlaveModel vs. a small hand-rolled pure-Python I2C master stub,
using two FakePinBus *views* sharing one bus (proper open-drain wired-AND
between two independent peers) -- no cocotb involved.
"""

import asyncio

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.i2c import I2cProtocolError, I2cSlaveModel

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
