"""usb_ls_device.s: USB 1.1 low-speed device enumeration, checked against
the independent host peer model in tempo_tb/models/usb.py (VERIFICATION.md
layer L3). D- = uio[0] (pin 0), D+ = uio[1] (pin 1).

Run: make -C test COCOTB_TEST_MODULES=test_fw_usb
     make -C test COCOTB_TEST_MODULES=test_fw_usb GATES=yes
"""
from __future__ import annotations

import os
import pathlib
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                        # noqa: E402
from tempo_tb import PinBus, SpiHost                        # noqa: E402
from tempo_tb.gl_init import force_flops                    # noqa: E402
from tempo_tb.models.usb import UsbLsHostModel               # noqa: E402

CLK_NS = 20
DM, DP = 0, 1
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

DEVICE_DESC = bytes([
    0x12, 0x01, 0x10, 0x01, 0x00, 0x00, 0x00, 0x08,
    0xFE, 0xCA, 0xBE, 0xBA, 0x00, 0x01, 0x00, 0x00,
    0x00, 0x01,
])
CONFIG_DESC = bytes([0x09, 0x02, 0x19, 0x00, 0x01, 0x01, 0x00, 0x80, 0x32])
INTERFACE_DESC = bytes([0x09, 0x04, 0x00, 0x00, 0x01, 0xFF, 0x00, 0x00, 0x00])
ENDPOINT_DESC = bytes([0x07, 0x05, 0x81, 0x03, 0x08, 0x00, 0x0A])
CONFIG_ALL = CONFIG_DESC + INTERFACE_DESC + ENDPOINT_DESC


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


def data_toggles(pids_seen: list[str]) -> list[str]:
    """The device answers a transfer's first IN-token attempt with a NAK
    while it resolves the real response off its own critical path
    (fw/examples/usb_ls_device.s, td_in's NAK-then-retry note) and the host
    model retries -- an expected, spec-compliant part of every control_read
    (USB 2.0 8.5.x), not a toggling error. Strip those NAKs before checking
    DATA0/DATA1 toggle order, which is what these assertions actually mean
    to check."""
    return [p for p in pids_seen if p != "NAK"]


async def boot(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_NS, unit="ns").start())
    dut.ena.value = 1
    dut.rst_n.value = 0
    pins = PinBus(dut)
    pins.start()
    host = SpiHost(dut)
    if GL_NETLIST:
        await ClockCycles(dut.clk, 2)
        await force_flops(dut, dut.user_project, dut.clk, pathlib.Path(GL_NETLIST))
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    pins.watch(DM, DP)
    # Construct (and so drive J on) the host model here, before the
    # firmware image is even loaded, let alone run -- USB's own idle
    # state is a pulled-up J, driven by a real host's transceiver the
    # instant it's powered, never floating. Building the model later
    # (after `spi.run`) leaves D-/D+ undriven by *either* side for
    # however long the firmware takes to reach its own first rx_capture
    # call, and PinBus's own generic pull default reads that as low --
    # indistinguishable, to a level-based bus-reset watcher (rx_capture's
    # own note), from a real reset already under way, which the firmware
    # would otherwise (harmlessly, but confusingly) act on before the
    # test ever does anything.
    usb = UsbLsHostModel(pins, dminus=DM, dplus=DP)
    return pins, host, usb


async def read_counters(host):
    words = await host.read_mem(0x0F80, 4)
    return dict(crc_err=words[0], stuff_err=words[1], resets=words[2], pkt_ok=words[3])


@cocotb.test(**TIMEOUT)
async def test_fw_usb_enumeration(dut):
    """Full enumeration: bus reset; GET_DESCRIPTOR(device, 64); bus reset;
    SET_ADDRESS(0x3F); GET_DESCRIPTOR(device, 18); GET_DESCRIPTOR(config, 9);
    GET_DESCRIPTOR(config, 25); SET_CONFIGURATION(1). Every device packet is
    checked by the peer model: SYNC, NRZI, the stuffing rule, CRC5/CRC16,
    EOP timing, DATA0/DATA1 toggling and turnaround (2..6.5 bit times)."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    await usb.bus_reset()
    data, toggles = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()
    assert data_toggles(toggles)[:3] == ["DATA1", "DATA0", "DATA1"], toggles
    # confirms td_in's NAK-then-retry path (its own note in
    # fw/examples/usb_ls_device.s) is genuinely exercised here, not just
    # tolerated: every real DATA reply is preceded by exactly one NAK.
    assert toggles.count("NAK") == 3, toggles

    await usb.bus_reset()
    ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000)
    assert ok and usb.errors == [], usb.errors

    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()

    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 9)
    assert usb.errors == [], usb.errors
    assert data == CONFIG_DESC, data.hex()

    data, toggles = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 25)
    assert usb.errors == [], usb.errors
    assert data == CONFIG_ALL, data.hex()
    assert data_toggles(toggles)[:4] == ["DATA1", "DATA0", "DATA1", "DATA0"], toggles

    ok = await usb.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000)
    assert ok and usb.errors == [], usb.errors

    # address 0 must be dead now that SET_ADDRESS has taken effect
    await usb.token("IN", 0x00, 0)
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered at address 0 after SET_ADDRESS: {resp}"

    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert counters["resets"] == 2, counters


@cocotb.test(**TIMEOUT)
async def test_fw_usb_negative(dut):
    """Negative tests: a token with a bad CRC5, a DATA0 with a bad CRC16,
    and a bit-stuffing violation are each ignored (no response, counted),
    and a wrong endpoint gets no answer either."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    await usb.bus_reset()

    before = await read_counters(spi)

    # 1) bad CRC5 on an IN token to address 0 (default, pre-enumeration; the
    # device is idle/ST_TOKEN right after bus_reset, expecting a token next)
    from tempo_tb.models import usb as usbmod
    bits11 = [0] * 11
    c5 = usbmod.crc5_usb(bits11) ^ 0x01
    body = usbmod._bits_of_byte(usbmod.PID_BYTE["IN"]) + bits11 + [(c5 >> i) & 1 for i in range(5)]
    await usb._drive_bits(usbmod._sync_bits() + usbmod.bit_stuff(body))
    usb._release()
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered a bad-CRC5 token: {resp}"

    # 2) bit-stuffing violation on a token to address 0x3F (forces one stuff bit)
    await usb.tx_stuffing_violation("IN", 0x3F, 0)
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered a stuffing-violated token: {resp}"

    # 3) bad CRC16 on a SETUP data packet (address 0, still pre-enumeration).
    # The 200-cycle gap (not 60) matters here: see UsbLsHostModel.control_read's
    # `gap` note -- the device needs that long to validate the token and
    # re-arm its receiver before this data packet's SYNC field starts.
    await usb.token("SETUP", 0x00, 0)
    await usb.idle(200)
    await usb.tx_corrupted_crc16("DATA0", bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x40, 0x00]))
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device ACKed a bad-CRC16 SETUP data packet: {resp}"

    after = await read_counters(spi)
    assert after["crc_err"] >= before["crc_err"] + 2, (before, after)  # bad CRC5 + bad CRC16
    assert after["stuff_err"] >= before["stuff_err"] + 1, (before, after)
    assert usb.errors == [], usb.errors  # the model's own framing/turnaround checks stayed clean

    # confirm the device is still healthy: a real GET_DESCRIPTOR still works
    await usb.bus_reset()
    data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 18)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_min_gap(dut):
    """Documented limit: the minimum gap the host must leave between a
    token and the data packet that follows it, for usb_ls_device.s to
    frame the second packet correctly (UsbLsHostModel.control_read's own
    `gap` docstring). USB 2.0's own floor for this kind of inter-packet
    gap is 2 bit times (~67 cycles at this bit rate); this firmware needs
    more, because rx_capture must finish validating/re-arming for the
    next packet first -- below ~150 cycles the device is still mid-
    dispatch when the next SYNC field starts, and its watcher catches a
    later edge inside that field instead of its start, misframing the
    packet. At the 2-bit-time floor, the SETUP data packet is misframed
    (no ACK); at the documented 150-cycle minimum, it is not."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    setup = bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x40, 0x00])

    # 2-bit-time (67-cycle) gap: below this firmware's real minimum. The
    # leading idle(200) after bus_reset() (matching control_read's own
    # leading idle) isolates the token-to-data gap as the only variable
    # under test -- without it, the SETUP token itself can still be
    # settling from the reset, misframing for an unrelated reason.
    await usb.bus_reset()
    await usb.idle(200)
    await usb.token("SETUP", 0x00, 0)
    await usb.idle(67)
    await usb.data("DATA0", setup)
    resp = await usb.expect(timeout_bits=60)
    assert resp["pid"] != "ACK", (
        "expected the 2-bit-time (67-cycle) gap to be below this firmware's "
        f"real minimum and misframe the SETUP data packet; got {resp} "
        "instead -- if this now passes, the documented minimum gap in "
        "UsbLsHostModel.control_read's own docstring is stale and should "
        "be tightened (and this bound lowered to match)."
    )
    usb.errors.clear()

    # The documented working minimum (150 cycles) must still ACK cleanly.
    # Confirmed the boundary is exactly there (not just "150 happens to
    # work"): 140 misframes the same way as the 67-cycle floor above, 150
    # cleanly ACKs, on this same RTL.
    await usb.bus_reset()
    await usb.idle(200)
    await usb.token("SETUP", 0x00, 0)
    await usb.idle(140)
    await usb.data("DATA0", setup)
    resp = await usb.expect(timeout_bits=60)
    assert resp["pid"] != "ACK", (
        f"expected 140 cycles (just below the documented 150-cycle "
        f"minimum) to still misframe the packet; got {resp} instead -- "
        "if this now passes, the documented minimum is stale and should "
        "be tightened."
    )
    usb.errors.clear()

    await usb.bus_reset()
    await usb.idle(200)
    await usb.token("SETUP", 0x00, 0)
    await usb.idle(150)
    await usb.data("DATA0", setup)
    resp = await usb.expect(timeout_bits=60)
    assert resp["pid"] == "ACK", f"the documented 150-cycle minimum gap should ACK: {resp}"
    assert usb.errors == [], usb.errors


@cocotb.test(**TIMEOUT)
async def test_fw_usb_keepalive(dut):
    """A low-speed keep-alive (USB 2.0 7.1.7.6 / 11.8.4.1: an EOP -- SE0 for
    2 bit times, ~67 cycles, then J) must not be treated as a bus reset. A
    reset needs SE0 sustained past 2.5 us (~125 cycles, USB 2.0 7.1.7.5).
    Enumerates, then drives one keep-alive after SET_ADDRESS and confirms
    the device keeps its address (the resets counter does not move, and a
    GET_DESCRIPTOR to the new address still ACKs)."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)
    await usb.bus_reset()
    ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000)
    assert ok and usb.errors == [], usb.errors
    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18)
    assert data == DEVICE_DESC and usb.errors == [], (data.hex(), usb.errors)
    c0 = await read_counters(spi)
    dut._log.info(f"counters before keep-alive: {c0}")
    # LS keep-alive (USB 2.0 7.1.7.6 / 11.8.4.1): an EOP = SE0 for 2 bit
    # times (~67 cycles) then J. It is NOT a reset (reset needs SE0 >= 2.5 us
    # = 125 cycles to be recognised, 7.1.7.5).
    await usb.bus_reset(cycles=67, gap=200)
    c1 = await read_counters(spi)
    dut._log.info(f"counters after keep-alive: {c1}")
    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18)
    dut._log.info(f"after keep-alive: data={data.hex() if data else data} errors={usb.errors}")
    assert c1["resets"] == c0["resets"], f"keep-alive counted as a bus reset: {c0} -> {c1}"
    assert data == DEVICE_DESC and usb.errors == [], (data, usb.errors)
