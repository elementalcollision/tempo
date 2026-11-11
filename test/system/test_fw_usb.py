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

test_fw_usb_eop_margins/glitch_immunity/k_glitch_recovery/
sync_glitch_recovery/control_recovery/foreign_traffic (below the four
original tests) are the robustness-round acceptance tests
(docs/USB_BRINGUP.md): each uses ImpairedHost (tempo_tb/models/usb.py)
instead of a plain UsbLsHostModel for a single, targeted real-bus
impairment. They are deliberately narrower than the full enumeration
sweep run at ISS level (test/tempo_tb/tests/test_usb_robustness_iss.py,
whose docstring reports the measured margins) so this file's own RTL
runtime stays under about ten minutes end to end.
test_fw_usb_k_glitch_recovery/sync_glitch_recovery are confirmed
post-round findings, not part of the original robustness round
(docs/USB_BRINGUP.md "What is still not covered"); the whole module
passes GATES=yes only with `NO_DUMP=yes` (test/Makefile's own note): a
full-hierarchy FST dump of the gate-level netlist grows without bound
across a run this long, without changing whether any test passes.

Run: make -C test COCOTB_TEST_MODULES=test_fw_usb
     make -C test COCOTB_TEST_MODULES=test_fw_usb GATES=yes NO_DUMP=yes
"""
from __future__ import annotations

import os
import pathlib
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                        # noqa: E402
from tempo_tb import PinBus, SpiHost                        # noqa: E402
from tempo_tb.clock import start_clock as start_gpi_clock
from tempo_tb.gl_init import force_flops                    # noqa: E402
from tempo_tb.models.usb import TA_MAX, TA_MIN, ImpairedHost, UsbLsHostModel  # noqa: E402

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


async def boot(dut, *, rate_ppm: float = 0.0, eop_se0_ns: float = 1333.3, start_clock: bool = True,
                host_cls=UsbLsHostModel, **host_kwargs):
    if start_clock:
        start_gpi_clock(dut, CLK_NS)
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
    #
    # `host_cls` defaults to the plain UsbLsHostModel; the robustness-round
    # acceptance tests below pass `host_cls=ImpairedHost` plus whichever of
    # its impairment knobs (tempo_tb/models/usb.py's module docstring)
    # that test means to exercise.
    usb = host_cls(pins, dminus=DM, dplus=DP, rate_ppm=rate_ppm, eop_se0_ns=eop_se0_ns, **host_kwargs)
    return pins, host, usb


async def read_counters(host):
    words = await host.read_mem(0x0F80, 4)
    diag = await host.read_mem(0x0F98, 2)  # FIRMWARE 6: CNT_EOPERR, CNT_RUNERR
    return dict(crc_err=words[0], stuff_err=words[1], resets=words[2], pkt_ok=words[3],
                eop_err=diag[0], run_err=diag[1])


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

    # 4) wrong endpoint: a good SETUP (ACKed), then IN to EP1 (no answer:
    # the device is not configured yet, so EP1 does not exist; the NAK it
    # gives once configured is test_fw_usb_ep1_nak below), then IN to EP0 (NAK -- td_in's own NAK-then-retry, not an error here).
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
async def test_fw_usb_ep1_nak(dut):
    """Endpoint 1 (review R-26): the configuration descriptor declares
    endpoint 0x81 (interrupt IN), so once SET_CONFIGURATION(1) has been
    accepted an IN token to it must be answered; with nothing to send the
    answer is NAK (USB 2.0 8.4.5, 5.7.1), inside the low-speed turnaround
    window the host model checks ([TA_MIN, TA_MAX] bit times, 7.1.18.1).
    Before configuration, and for any other endpoint, token PID or
    address, the device stays silent. Run at a relaxed gap profile and at
    the 2-bit-time floor; the EP1 NAK must not disturb a control read in
    progress, and a bus reset takes EP1 away again."""
    pins, spi, usb = await boot(dut)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)

    async def silent(pid, addr, ep, g, what):
        await usb.token(pid, addr, ep, g["next_host"])
        resp = await usb.expect(timeout_bits=40)
        assert resp["pid"] is None, f"{what}: device answered {resp}"

    seen = []
    for g in (BASE, G2):
        await usb.bus_reset(gap_bits=g["next_host"])
        usb.once = g["reset"]
        ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        assert ok and usb.errors == [], usb.errors
        await silent("IN", 0x3F, 1, g, "IN EP1 before SET_CONFIGURATION")
        ok = await usb.control_write_no_data(0x3F, 0, 0x00, 0x09, 0x0001, 0x0000, g)
        assert ok and usb.errors == [], usb.errors
        n0 = len(usb.turnarounds)
        for i in range(3):
            await usb.token("IN", 0x3F, 1, g["next_dev"])
            resp = await usb.expect()
            assert resp["pid"] == "NAK", f"IN EP1 poll {i} after SET_CONFIGURATION: {resp}"
        ta = usb.turnarounds[n0:]
        assert len(ta) == 3 and all(TA_MIN <= t <= TA_MAX for t in ta), ta
        seen += ta
        await silent("IN", 0x3F, 2, g, "IN EP2")
        await silent("IN", 0x05, 1, g, "IN EP1 of another address")
        await silent("OUT", 0x3F, 1, g, "OUT EP1")
        await silent("SETUP", 0x3F, 1, g, "SETUP EP1")
        # an EP1 poll between a SETUP and the EP0 IN sequence leaves EP0 alone
        await usb.token("SETUP", 0x3F, 0, g["next_host"], release=False)
        await usb.data("DATA0", bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x12, 0x00]), g["tok_data"])
        assert (await usb.expect())["pid"] == "ACK"
        await usb.token("IN", 0x3F, 1, g["next_dev"])
        assert (await usb.expect())["pid"] == "NAK"
        seen.append(usb.turnarounds[-1])
        payload = None
        for _ in range(4):          # EP0: NAK-then-retry, then DATA1
            await usb.token("IN", 0x3F, 0, g["next_dev"])
            resp = await usb.expect()
            if resp["pid"] == "DATA1":
                payload = resp["payload"]
                break
            assert resp["pid"] == "NAK", resp
        assert payload == DEVICE_DESC[:8], payload
        assert usb.errors == [], usb.errors
    dut._log.info(f"EP1 NAK turnarounds (bit times): min {min(seen):.3f} max {max(seen):.3f}")

    # a bus reset returns to the Default state: EP1 is silent again
    await usb.bus_reset(gap_bits=G2["next_host"])
    usb.once = G2["reset"]
    await silent("IN", 0x00, 1, G2, "IN EP1 after bus reset")
    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert await read_late(spi) == 0
    assert usb.errors == [], usb.errors
    pins.stop()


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
    7.1.11) with host-source EOP width extremes (1.25/1.5 us,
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
        ("G2 host +0.25%, 1.25us EOP", G2, 2500.0, 1250.0),
        ("G2 host -0.25%, 1.5us EOP", G2, -2500.0, 1500.0),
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


@cocotb.test(**TIMEOUT)
async def test_fw_usb_eop_margins(dut):
    """Risk 1 (USB 2.0 7.1.13.2.1, T_LEOPR): a low-speed EOP's SE0 may be
    as short as 670 ns (33.5 cycles, rounded up to 34 here); the device
    must accept every legal EOP, not just a comfortably long one.
    ImpairedHost's `se0` knob overrides every host packet's own EOP width
    to exactly that spec floor, at the two host bit-rate corners where the
    four-sample EOP window (fw/examples/usb_ls_device.s's EOP note) is
    narrowest (USB 2.0 7.1.11, +/-0.25%). The broader EOP-window sweep
    (every rate corner, every accepted start-time offset) is at ISS level
    (test/tempo_tb/tests/test_usb_robustness_iss.py)."""
    cases = [
        ("670 ns EOP, host +0.25%", 2500.0),
        ("670 ns EOP, host -0.25%", -2500.0),
    ]
    for i, (name, rate_ppm) in enumerate(cases):
        pins, spi, usb = await boot(dut, rate_ppm=rate_ppm, start_clock=(i == 0),
                                     host_cls=ImpairedHost, se0=34)
        await spi.load_program(fw("usb_ls_device"))
        await spi.run((0,))
        await ClockCycles(dut.clk, 200)

        g = BASE
        await usb.bus_reset()
        usb.once = g["reset"]
        data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert usb.errors == [] and data == DEVICE_DESC, (name, usb.errors, data.hex())

        counters = await read_counters(spi)
        assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, (name, counters)
        late = await read_late(spi)
        assert late == 0, (name, "CNT_LATE", late)
        dut._log.info(f"eop_margins {name}: turnaround {min(usb.turnarounds):.2f}"
                       f"..{max(usb.turnarounds):.2f} bit times, CNT_LATE={late}")
        pins.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_glitch_immunity(dut):
    """Risk 2: a single short glitch on D- between packets must not lose
    the following packet, and must never force the firmware's 8-bit-time
    idle re-arm wait (fw/examples/usb_ls_device.s's CAPTURE FRONT END and
    ERRORS AND GLITCHES notes). ImpairedHost's `glitch` knob drives a
    brief SE0-like pulse (D- and D+ both low -- at the pins, indistinguish-
    able from a genuine but far-too-short SE0) a fixed offset after every
    packet's own EOP; `G2`, the 2-bit-time host-gap floor, puts the next
    real SYNC as close behind the glitch as USB 2.0 7.1.18.1 allows, the
    tightest combination this risk describes. The last case is K-shaped
    (D- low, D+ simultaneously high -- the same electrical pattern as a
    real SYNC start) starting at offset 1 with width 49, so the line is
    back to J by the SYNC-hunt front end's own RX_J2=50 qualification
    sample: a confirmed post-round finding (docs/USB_BRINGUP.md "What is
    still not covered") showed a K-shaped disturbance of RX_K+1=18 cycles
    or more IS accepted as a false anchor whenever the line still reads K
    at that +50 sample (because it lasts 51 cycles or more, or the next
    SYNC follows within about 50 cycles) -- test_fw_usb_k_glitch_recovery
    below covers that boundary and its (recoverable) cost directly; this
    case stays on the safe side, at the tightest gap this risk
    describes."""
    cases = [
        ("1-cycle glitch at +21", 21, 1, 0),
        ("3-cycle glitch at +45", 45, 3, 0),
        ("49-cycle K glitch at +1 (safe at this offset: back to J by +50)", 1, 49, 1),
    ]
    for i, (name, offset, width, dp) in enumerate(cases):
        pins, spi, usb = await boot(dut, start_clock=(i == 0),
                                     host_cls=ImpairedHost, glitch=(offset, width, 0, dp))
        await spi.load_program(fw("usb_ls_device"))
        await spi.run((0,))
        await ClockCycles(dut.clk, 200)

        g = G2
        await usb.bus_reset()
        usb.once = g["reset"]
        data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert usb.errors == [] and data == DEVICE_DESC, (name, usb.errors, data.hex())

        late = await read_late(spi)
        assert late == 0, (name, "CNT_LATE", late)
        counters = await read_counters(spi)
        assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, (name, counters)
        assert counters["resets"] == 1, (name, "a short glitch must never register as a reset", counters)
        dut._log.info(f"glitch_immunity {name}: CNT_LATE={late}, glitch events={usb.events[:3]}")
        pins.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_k_glitch_recovery(dut):
    """Confirmed post-robustness-round finding (docs/USB_BRINGUP.md "What
    is still not covered"): a K-shaped bus disturbance (D- low, D+
    simultaneously high -- the same electrical pattern as a real SYNC
    start, not an SE0 or a sub-RX_K spurious pulse) held across the
    SYNC-hunt front end's own two qualification samples (RX_K=17,
    RX_J2=50 -- fw/examples/usb_ls_device.s's CAPTURE FRONT END note) is
    accepted as a false anchor exactly like genuine SYNC edge 6, because
    both samples check only the line's level, not that it actually
    toggled through SYNC's own KJKJKJKK pattern to get there. The PID
    decode that follows fails (the bus is actually idle at that point),
    and the device's own error-recovery path does not re-arm the watcher
    until it sees 8 bit times of idle, so the real SETUP that follows can
    be missed entirely -- recoverable by one host retry (USB 2.0 10.2.6,
    `control_read_r`), not a hard failure, and invisible to
    CNT_LATE/CNT_CRCERR/CNT_STUFFERR.

    Offset 205 is chosen so the glitch (width 50 or 51, both < 61) fits
    before the *first* SETUP attempt (BASE's 8-bit-time post-reset gap,
    ~267 cycles) but not before any later packet's own tighter BASE gap
    (~243-250 cycles), so it fires exactly once -- each width is safe or
    unsafe only at this chosen offset (because the line is back to J, or
    still K, by the +50 sample measured from this offset), not
    universally by width alone. This test does not cover a persistent
    source that repeats at the same phase before every packet, which can
    defeat the host's own retry budget entirely rather than costing one
    retry (a related but separate, confirmed effect: docs/USB_BRINGUP.md
    "What is still not covered")."""
    pins, spi, usb = await boot(dut, host_cls=ImpairedHost)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)
    g = BASE

    # control: 50 cycles -- the RX_J2 boundary's own safe side -- must be
    # absorbed with no retry at all, exactly like an SE0-shaped glitch.
    usb.glitch = (205, 50, 0, 1)
    await usb.bus_reset()
    usb.once = g["reset"]
    data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    assert usb.errors == [] and data == DEVICE_DESC, usb.errors
    assert usb.retries == 0, ("a 50-cycle K glitch at this offset must stay safe (line back to J by +50)", usb.retries)
    late = await read_late(spi)
    assert late == 0, ("CNT_LATE", late)

    # 51 cycles -- one cycle past RX_J2 -- must be accepted as a false
    # anchor (the confirmed gap), and recovered by exactly one host
    # retry.
    usb.glitch = (205, 51, 0, 1)
    usb.retries = 0
    await usb.bus_reset()
    usb.once = g["reset"]
    data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    assert usb.errors == [] and data == DEVICE_DESC, usb.errors
    assert usb.retries >= 1, ("expected the false anchor to cost a host retry", usb.retries)

    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert counters["resets"] == 2, ("two bus_reset() calls above", counters)
    dut._log.info(f"k_glitch_recovery: retries={usb.retries}, events={usb.events}")
    pins.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_sync_glitch_recovery(dut):
    """Confirmed post-round finding (docs/USB_BRINGUP.md "What is still
    not covered"): every glitch case above (and `ImpairedHost.glitch`
    itself) lands strictly on the idle bus between packets, never inside
    a packet's own, currently-transmitting SYNC field, even though real
    electrical noise cannot tell the difference. `sync_glitch`
    (tempo_tb/models/usb.py) fixes that; the wide ISS-level sweep is
    `test_iss_sync_glitch_inside_sync_field_stays_safe`/
    `test_iss_sync_glitch_near_edge6_is_correctly_crc_rejected`
    (test_usb_robustness_iss.py). This is the one representative RTL
    point: a 2-cycle K-shaped disturbance at offset 184 into a real
    SETUP token's own SYNC field (inside bit index 5, shortly before
    edge 6) lands past PID decode -- the device correctly rejects the
    resulting bad CRC5 (CNT_CRCERR) rather than silently dropping the
    token, and the host's own retry then succeeds cleanly."""
    pins, spi, usb = await boot(dut, host_cls=ImpairedHost)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)
    g = BASE

    usb.sync_glitch = (184, 2, 0, 1)
    await usb.bus_reset()
    usb.once = g["reset"]
    data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    assert usb.errors == [] and data == DEVICE_DESC, usb.errors
    assert usb.retries >= 1, ("the CRC-rejected token must cost a host retry", usb.retries)

    counters = await read_counters(spi)
    assert counters["crc_err"] == 1 and counters["stuff_err"] == 0, counters
    assert counters["resets"] == 1, counters
    dut._log.info(f"sync_glitch_recovery: retries={usb.retries}, events={usb.events}")
    pins.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_control_recovery(dut):
    """Risk 3 (USB 2.0 8.5.3.3, Table 8-6, 9.4.6): a lost or corrupted
    host/device handshake inside a control transfer must not break the
    transfer -- the scenarios docs/USB_BRINGUP.md lists as previously
    failing, run one after another against the same enumerated device.
    ImpairedHost's hs_fault (a handshake THIS host sends is dropped or
    corrupted) and miss_dev_hs (a handshake this host receives from the
    device is treated as if it had been lost) knobs are set immediately
    before the call whose handshake each one targets, indexed from a
    freshly zeroed n_hs/n_dev_hs so the index does not have to account for
    every earlier sub-scenario's own handshake count -- only this
    firmware's own fixed device-descriptor sequence (SETUP's own ACK, one
    NAK-then-retry per PKT_DEV* packet (3 of them), then the status
    stage; fw/examples/usb_ls_device.s's td_in note)."""
    pins, spi, usb = await boot(dut, host_cls=ImpairedHost)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)
    g = BASE

    # 1) the host's own ACK for the last of the 3 GET_DESCRIPTOR(64) DATA
    # packets never reaches the device -- dropped, then corrupted -- and
    # the device must treat the following status OUT as the transfer's
    # completion either way (8.5.3.3).
    for fault in ("drop", "corrupt"):
        await usb.bus_reset()
        usb.once = g["reset"]
        usb.n_hs = 0
        usb.hs_fault = {2: fault}
        data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        usb.hs_fault = {}
        assert usb.errors == [] and data == DEVICE_DESC, (fault, usb.errors, data.hex())

    # 2) the device's own ACK to the first status OUT is missed by the
    # host, which must retry with an identical status OUT and be ACKed
    # again (Table 8-6).
    await usb.bus_reset()
    usb.once = g["reset"]
    usb.n_dev_hs = 0
    usb.miss_dev_hs = {4}
    data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    usb.miss_dev_hs = set()
    assert usb.errors == [] and data == DEVICE_DESC, usb.errors
    assert usb.retries >= 1, "the missed status-OUT ACK should have forced a host retry"

    # 3) SET_ADDRESS's own status-stage ACK is dropped: the device only
    # applies the pending address once a later token addressed to it
    # arrives (9.4.6, td_notours), so the very next transfer at the new
    # address must still succeed.
    await usb.bus_reset()
    usb.once = g["reset"]
    usb.n_hs = 0
    usb.hs_fault = {0: "drop"}
    ok = await usb.control_write_nd_r(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
    usb.hs_fault = {}
    assert ok and usb.errors == [], usb.errors
    data, _ = await usb.control_read_r(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert usb.errors == [] and data == DEVICE_DESC, ("address never applied", usb.errors, data.hex())

    # 4) the host ends the data stage early (after 0 or 1 of the 3 DATA
    # packets) instead of collecting every packet -- the device must
    # still accept the status OUT, and must still be healthy afterward.
    for n in (0, 1):
        await usb.bus_reset()
        usb.once = g["reset"]
        await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g, status_after=n)
        assert usb.errors == [], (n, usb.errors)

    await usb.bus_reset()
    usb.once = g["reset"]
    data, _ = await usb.control_read_r(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
    assert usb.errors == [] and data == DEVICE_DESC, ("device unhealthy after early status", usb.errors)

    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert await read_late(spi) == 0
    dut._log.info(f"control_recovery: total host retries={usb.retries}, events={usb.events}")
    pins.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_usb_foreign_traffic(dut):
    """Foreign traffic (part of the robustness-round acceptance matrix,
    docs/USB_BRINGUP.md): a hub also relays another low-speed device's own
    downstream packets -- tokens and DATA addressed elsewhere -- to every
    port behind it, including ours, but never that other device's own
    upstream responses (USB 2.0 11.8.4/8.6.5: a hub does not repeat
    upstream traffic downstream). This device must simply ignore every one
    of those packets (a CRC5 match on ADDR+ENDP is required before a token
    is treated as ours) and keep enumerating normally in between them."""
    pins, spi, usb = await boot(dut, host_cls=ImpairedHost)
    await spi.load_program(fw("usb_ls_device"))
    await spi.run((0,))
    await ClockCycles(dut.clk, 200)
    g = BASE
    OTHER_ADDR = 0x05

    async def foreign_transaction():
        """Another LS device's own transaction, as seen at our port: its
        SETUP+DATA (an 8-byte payload, matching this risk's own "including
        8-byte DATA" note), then its OUT+DATA, then an IN -- our port
        never sees that other device's own upstream response, so the
        model simply goes idle for a bit in its place."""
        await usb.token("SETUP", OTHER_ADDR, 0, g["next_host"], release=False)
        await usb.data("DATA0", bytes([0x80, 0x06, 0x00, 0x01, 0x00, 0x00, 0x40, 0x00]), g["tok_data"])
        await usb.idle_bits(25.0)
        await usb.token("OUT", OTHER_ADDR, 1, 2.0, release=False)
        await usb.data("DATA1", bytes([0xFF, 0x7F, 0xFE, 0x00, 0x55, 0xAA, 0x01, 0x80]), g["tok_data"])
        await usb.idle_bits(25.0)
        await usb.token("IN", OTHER_ADDR, 1, 2.0)
        await usb.idle_bits(25.0)      # that device's own DATA is not repeated to our port
        await usb.handshake("ACK", 2.0)  # the host's ACK to it, however, is
        usb.once = 2.0

    await usb.bus_reset()
    usb.once = g["reset"]
    for rep in range(2):
        await foreign_transaction()
        data, _ = await usb.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert usb.errors == [] and data == DEVICE_DESC, (rep, usb.errors, data.hex())

    await foreign_transaction()
    ok = await usb.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
    assert ok and usb.errors == [], usb.errors
    await foreign_transaction()
    data, _ = await usb.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
    assert usb.errors == [] and data == DEVICE_DESC, (usb.errors, data.hex())

    counters = await read_counters(spi)
    assert counters["crc_err"] == 0 and counters["stuff_err"] == 0, counters
    assert await read_late(spi) == 0
    pins.stop()
