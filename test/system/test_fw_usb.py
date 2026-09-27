"""usb_ls_device.s: USB 1.1 low-speed device enumeration, checked against
the independent host peer model in tempo_tb/models/usb.py (VERIFICATION.md
layer L3). D- = uio[0] (pin 0), D+ = uio[1] (pin 1).

Every gap between packets below is expressed in bit times (`g[...]`,
UsbLsHostModel.control_read's own docstring), scheduled from the SE0-to-J
transition that ended the previous packet's EOP -- USB 2.0 7.1.18.1's own
reference point -- not as raw idle cycles after this model's release.
`BASE` is a generous, arbitrary profile for the three "does it still work"
tests below; `test_fw_usb_gap_matrix` sweeps down to the spec's own 2-bit-
time floor.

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

# A generous, arbitrary gap profile (bit times) for the three "does it
# still work" tests below -- none of them means to probe the floor.
# test_fw_usb_gap_matrix sweeps the profile itself down to the spec's own
# 2-bit-time minimum (USB 2.0 7.1.18.1).
BASE = dict(tok_data=7.3, hs=7.5, next_dev=7.3, next_host=7.3, ka=None, ka_pre=7.3, reset=8.0)
# The 2-bit-time floor (every situation at once) and its keep-alive variant.
G2 = dict(tok_data=2.0, hs=2.0, next_dev=2.0, next_host=2.0, reset=2.0, ka=None, ka_pre=2.0)
G2K = dict(G2, ka=2.0)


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


async def boot(dut, *, rate_ppm: float = 0.0, eop_se0_ns: float = 1333.3, start_clock: bool = True):
    if start_clock:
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
    # however long the firmware takes to reach its own first packet-
    # capture watch, which PinBus's own generic pull default reads as
    # low -- indistinguishable, to the level-based idle/reset checks in
    # fw/examples/usb_ls_device.s's rxp_idle, from a real reset already
    # under way, which the firmware would otherwise (harmlessly, but
    # confusingly) act on before the test ever does anything.
    usb = UsbLsHostModel(pins, dminus=DM, dplus=DP, rate_ppm=rate_ppm, eop_se0_ns=eop_se0_ns)
    return pins, host, usb


async def read_counters(host):
    words = await host.read_mem(0x0F80, 4)
    return dict(crc_err=words[0], stuff_err=words[1], resets=words[2], pkt_ok=words[3])


async def read_late(host) -> int:
    return (await host.read_mem(0x0F54, 1))[0]


@cocotb.test(**TIMEOUT)
async def test_fw_usb_enumeration(dut):
    """Full enumeration: bus reset; GET_DESCRIPTOR(device, 64); bus reset;
    SET_ADDRESS(0x3F); GET_DESCRIPTOR(device, 18); GET_DESCRIPTOR(config, 9);
    GET_DESCRIPTOR(config, 25); SET_CONFIGURATION(1). Every device packet is
    checked by the peer model: SYNC, NRZI, the stuffing rule, CRC5/CRC16,
    EOP timing, DATA0/DATA1 toggling and device turnaround (2..6.5 bit
    times, USB 2.0 7.1.18.1)."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    g = BASE
    await usb.bus_reset()
    usb.once = g["reset"]
    data, toggles = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()
    assert data_toggles(toggles)[:3] == ["DATA1", "DATA0", "DATA1"], toggles
    # confirms td_in's NAK-then-retry path (its own note in
    # fw/examples/usb_ls_device.s) is genuinely exercised here, not just
    # tolerated: every real DATA reply is preceded by exactly one NAK.
    assert toggles.count("NAK") == 3, toggles

    await usb.bus_reset(gap_bits=g["next_host"])
    usb.once = g["reset"]
    ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
    assert ok and usb.errors == [], usb.errors

    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()

    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 9, g)
    assert usb.errors == [], usb.errors
    assert data == CONFIG_DESC, data.hex()

    data, toggles = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 25, g)
    assert usb.errors == [], usb.errors
    assert data == CONFIG_ALL, data.hex()
    assert data_toggles(toggles)[:4] == ["DATA1", "DATA0", "DATA1", "DATA0"], toggles

    ok = await usb.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
    assert ok and usb.errors == [], usb.errors

    # address 0 must be dead now that SET_ADDRESS has taken effect
    await usb.token("IN", 0x00, 0, g["next_host"])
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered at address 0 after SET_ADDRESS: {resp}"

    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert counters["resets"] == 2, counters
    assert await read_late(spi) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_usb_negative(dut):
    """Negative tests: a token with a bad CRC5, a DATA0 with a bad CRC16,
    a bit-stuffing violation, and a token to the wrong endpoint are each
    ignored (no response, counted where the spec calls for it), and the
    device is still healthy (a real GET_DESCRIPTOR still works) afterward."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    g = BASE
    await usb.bus_reset()
    usb.once = g["reset"]

    before = await read_counters(spi)

    # 1) bad CRC5 on an IN token to address 0 (default, pre-enumeration; the
    # device is idle/ST_TOKEN right after bus_reset, expecting a token next)
    from tempo_tb.models import usb as usbmod
    bits11 = [0] * 11
    c5 = usbmod.crc5_usb(bits11) ^ 0x01
    body = usbmod._bits_of_byte(usbmod.PID_BYTE["IN"]) + bits11 + [(c5 >> i) & 1 for i in range(5)]
    bad_crc5_bits = usbmod._sync_bits() + usbmod.bit_stuff(body)
    await usb.token("IN", 0, 0, usb.once, bits=bad_crc5_bits)
    usb.once = None
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered a bad-CRC5 token: {resp}"

    # 2) bit-stuffing violation on a token to address 0x3F (forces one stuff bit)
    await usb.tx_stuffing_violation("IN", 0x3F, 0, g["next_host"])
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered a stuffing-violated token: {resp}"

    # 3) bad CRC16 on a SETUP data packet (address 0, still pre-enumeration).
    await usb.token("SETUP", 0x00, 0, g["next_host"], release=False)
    await usb.tx_corrupted_crc16("DATA0", bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x40, 0x00]),
                                  g["tok_data"])
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device ACKed a bad-CRC16 SETUP data packet: {resp}"

    # 4) wrong endpoint: a good SETUP (ACKed), then IN to EP1 (no answer),
    # then IN to EP0 (NAK -- td_in's own NAK-then-retry, not an error here).
    await usb.token("SETUP", 0x00, 0, g["next_host"], release=False)
    await usb.data("DATA0", bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x12, 0x00]), g["tok_data"])
    resp = await usb.expect()
    assert resp["pid"] == "ACK", f"good SETUP not ACKed: {resp}"
    await usb.token("IN", 0x00, 1, g["next_dev"])
    resp = await usb.expect(timeout_bits=40)
    assert resp["pid"] is None, f"device answered a token to EP1: {resp}"
    await usb.token("IN", 0x00, 0, g["next_host"])
    resp = await usb.expect()
    assert resp["pid"] == "NAK", f"EP0 IN after SETUP not NAKed: {resp}"

    after = await read_counters(spi)
    assert after["crc_err"] >= before["crc_err"] + 2, (before, after)  # bad CRC5 + bad CRC16
    assert after["stuff_err"] >= before["stuff_err"] + 1, (before, after)
    assert usb.errors == [], usb.errors  # the model's own framing/turnaround checks stayed clean

    # confirm the device is still healthy: a real GET_DESCRIPTOR still works
    await usb.bus_reset(gap_bits=g["next_dev"])
    usb.once = g["reset"]
    data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert usb.errors == [], usb.errors
    assert data == DEVICE_DESC, data.hex()
    assert await read_late(spi) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_usb_keepalive(dut):
    """A low-speed keep-alive (USB 2.0 7.1.7.6 / 11.8.4.1: an EOP -- SE0 for
    2 bit times, then J) must not be treated as a bus reset, even when
    several arrive close together and a real transaction follows closely
    behind the last one. A reset needs SE0 sustained past 2.5 us (7.1.7.5),
    which a short (but reset-width) SE0 afterward confirms is still
    correctly recognised and counted exactly once."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    g = BASE
    await usb.bus_reset()
    usb.once = g["reset"]
    ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert ok and data == DEVICE_DESC and usb.errors == [], (ok, data.hex(), usb.errors)

    c0 = await read_counters(spi)
    dut._log.info(f"counters before keep-alives: {c0}")
    for _ in range(3):
        await usb.keepalive(g["ka_pre"])
    usb.once = 2.0  # the transaction after the last keep-alive starts at the spec floor
    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    c1 = await read_counters(spi)
    dut._log.info(f"counters after keep-alives: {c1}")
    assert c1["resets"] == c0["resets"], f"keep-alive counted as a bus reset: {c0} -> {c1}"
    assert data == DEVICE_DESC and usb.errors == [], (data.hex(), usb.errors)

    # a short (4 us) SE0 must still be recognised as a reset (> 2.5 us,
    # 7.1.7.5) and counted exactly once -- discriminating keep-alives from
    # resets is level/duration-based, not "whichever came first".
    await usb.bus_reset(200, g["next_dev"])
    c2 = await read_counters(spi)
    usb.once = g["reset"]
    data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert c2["resets"] == c1["resets"] + 1, f"short reset not counted: {c1} -> {c2}"
    assert data == DEVICE_DESC and usb.errors == [], (data.hex(), usb.errors)
    assert await read_late(spi) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_usb_gap_matrix(dut):
    """Acceptance matrix for the host inter-packet gap fix (USB 2.0
    7.1.18.1): a real host or hub may start its next packet as little as 2
    bit times (~67 cycles) after the SE0-to-J that ended the previous
    packet's EOP -- whoever sent it -- and may send its handshake after a
    device DATA packet as little as 2 bit times after the device's own
    EOP. fw/examples/usb_ls_device.s now meets that floor (see its header
    comment and docs/spec/VERIFICATION.md for the measured margins): full
    enumerations at the 2-bit-time floor (every situation at once, `G2`),
    with keep-alives inserted between every transaction at the same floor
    (`G2K`), and at the host bit-rate tolerance's corners (+/-0.25%,
    7.1.11) with the EOP width at its own legal extremes (1.25/1.5 us,
    7.1.13.2) -- all PASS. `CNT_LATE` (fw/examples/usb_ls_device.s) is
    asserted 0 after every case: no packet-capture watcher was ever armed
    too late to make the firmware's own re-arm deadline.

    This replaces the previous test_fw_usb_min_gap, which asserted that a
    67-cycle host gap misframed the SETUP data packet and that only 150+
    cycles worked -- a real artifact of that test's host model measuring
    gaps as idle time *after its own release* (so its "67" was really 109
    cycles/3.27 bit times) rather than from the spec's own SE0-to-J
    reference, and of the pre-fix firmware's validate-then-re-arm ordering
    (fw/examples/usb_ls_device.s's previous header). There is no longer a
    documented host-gap limit inside the USB 2.0-legal range for this
    firmware to fail below, so no replacement negative/limit test is
    included; the remaining fixed floors below 2 bit times (an idle time
    after this device's *own* packets, and between a keep-alive and the
    next token) are not host-configurable gaps and are not the subject of
    this test.
    """
    cases = [
        ("G2 nominal", G2, 0.0, 1333.3),
        ("G2 host -0.25%, 1.25us EOP", G2, -2500.0, 1250.0),
        ("G2 host +0.25%, 1.5us EOP", G2, 2500.0, 1500.0),
        ("G2K nominal (keep-alives at the floor)", G2K, 0.0, 1333.3),
    ]
    for i, (name, g, rate_ppm, eop_se0_ns) in enumerate(cases):
        pins, spi, usb = await boot(dut, rate_ppm=rate_ppm, eop_se0_ns=eop_se0_ns, start_clock=(i == 0))
        await spi.load_program(fw("usb_ls_device"))
        await spi.run((0,))
        await ClockCycles(dut.clk, 200)

        await usb.bus_reset()
        usb.once = g["reset"]
        data, toggles = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert usb.errors == [] and data == DEVICE_DESC, (name, "GD64", data.hex(), usb.errors)

        await usb.bus_reset(gap_bits=g["next_host"])
        usb.once = g["reset"]
        ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok and usb.errors == [], (name, "SET_ADDRESS", usb.errors)

        data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert usb.errors == [] and data == DEVICE_DESC, (name, "GD18", usb.errors)

        data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 9, g)
        assert usb.errors == [] and data == CONFIG_DESC, (name, "GC9", usb.errors)

        data, toggles = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0200, 0x0000, 25, g)
        assert usb.errors == [] and data == CONFIG_ALL, (name, "GC25", usb.errors)

        ok = await usb.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok and usb.errors == [], (name, "SET_CONFIG", usb.errors)

        counters = await read_counters(spi)
        assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, (name, counters)
        assert counters["resets"] == 2, (name, counters)
        late = await read_late(spi)
        assert late == 0, (name, "CNT_LATE", late)
        for ta in usb.turnarounds:
            assert 2.0 <= ta <= 6.5, (name, "turnaround out of range", ta, usb.turnarounds)
        dut._log.info(f"gap_matrix {name}: turnaround {min(usb.turnarounds):.2f}"
                       f"..{max(usb.turnarounds):.2f} bit times, CNT_LATE={late}")
        pins.stop()
