"""SpiMasterModel <-> SpiSlaveModel round trip across all four SPI modes,
using FakePinBus (no cocotb)."""

import asyncio

import pytest

from fake_pins import FakePinBus, run_with_clock
from tempo_tb.models.spi import SpiMasterModel, SpiSlaveModel

SCK, MOSI, MISO, CS = 0, 1, 2, 3
PERIOD = 8


def _margin_cycles(n_bytes, period=PERIOD, extra_periods=6):
    return n_bytes * 8 * period + extra_periods * period


async def _round_trip(tx_bytes, rx_bytes, cpol, cpha, msb_first=True, period=PERIOD):
    pins = FakePinBus()
    slave = SpiSlaveModel(
        pins, SCK, MOSI, MISO, CS, cpol=cpol, cpha=cpha, msb_first=msb_first,
        response_bytes=rx_bytes,
    )
    master = SpiMasterModel(
        pins, SCK, MOSI, MISO, CS, cpol=cpol, cpha=cpha, msb_first=msb_first,
        period_cycles=period,
    )
    slave_task = asyncio.create_task(slave.run())
    try:
        rx = await run_with_clock(
            pins, master.transact(tx_bytes), _margin_cycles(len(tx_bytes), period)
        )
    finally:
        slave_task.cancel()
    return rx, slave


@pytest.mark.parametrize("cpol,cpha", [(0, 0), (0, 1), (1, 0), (1, 1)])
@pytest.mark.parametrize("msb_first", [True, False])
def test_spi_round_trip_all_modes(cpol, cpha, msb_first):
    tx = bytes([0x5A, 0xC3, 0x00, 0xFF])
    rx_canned = bytes([0x11, 0x22, 0x33, 0x44])
    rx, slave = asyncio.run(_round_trip(tx, rx_canned, cpol, cpha, msb_first))
    assert slave.received == list(tx)
    assert rx == rx_canned
    assert slave.errors == []


def test_spi_host_mode0_matches_hostmd():
    """Mode 0 (CPOL=0, CPHA=0), MSB first -- the mode HOST.md mandates for
    the real SPI host port (test/tempo_tb/spi_host.py)."""
    tx = bytes([0x08, 0x00, 0x00, 0x00, 0x00])  # looks like an ID transaction
    rx, slave = asyncio.run(_round_trip(tx, bytes([0x00, 0x54, 0x45, 0x4D, 0x50]), 0, 0))
    assert slave.received == list(tx)
    assert rx == bytes([0x00, 0x54, 0x45, 0x4D, 0x50])


def test_spi_slave_releases_miso_when_cs_high():
    async def main():
        pins = FakePinBus()
        slave = SpiSlaveModel(pins, SCK, MOSI, MISO, CS, response_bytes=b"\xAA")
        pins.set_input(CS, 1)
        pins.set_input(SCK, 0)
        task = asyncio.create_task(slave.run())
        try:
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return pins.resolved(MISO)

    # nobody drives MISO (slave released, no external driver): pull-up -> 1
    assert asyncio.run(main()) == 1


def test_spi_slave_flags_cs_deasserted_mid_byte():
    async def main():
        pins = FakePinBus()
        slave = SpiSlaveModel(pins, SCK, MOSI, MISO, CS)
        pins.set_input(CS, 1)
        pins.set_input(SCK, 0)
        pins.set_input(MOSI, 0)
        task = asyncio.create_task(slave.run())
        try:
            pins.set_input(CS, 0)
            await pins.run_cycles(2)
            for _ in range(3):  # only 3 of 8 bits
                pins.set_input(SCK, 1)
                await pins.run_cycles(PERIOD // 2)
                pins.set_input(SCK, 0)
                await pins.run_cycles(PERIOD // 2)
            pins.set_input(CS, 1)
            await pins.run_cycles(4)
        finally:
            task.cancel()
        return slave

    slave = asyncio.run(main())
    assert len(slave.errors) == 1
