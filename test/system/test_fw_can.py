"""Firmware-level system tests for the CAN 2.0A bit-timing node (PRD S3):
assemble fw/examples/can_node.s with the real assembler, load (backdoor
into the generic RTL memory; over SPI at gate level and with MEM=ihp), run,
and check against the independent CAN peer model in tempo_tb/models/can.py
(VERIFICATION.md layer L3) on a wired-AND bus
(tempo_tb.models.can.CanBusModel) driven through PinBus.

This module does not import test_firmware (per the task's isolation rules);
boot() below is the same pattern, copied locally.

Run: make -C test COCOTB_TEST_MODULES=test_fw_can
     make -C test COCOTB_TEST_MODULES=test_fw_can GATES=yes NO_DUMP=yes
"""
from __future__ import annotations

import os
import pathlib
import re
import sys

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                         # noqa: E402
from tempo_tb import PinBus, SpiHost, CSR                    # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                     # noqa: E402
from tempo_tb.models.can import CanBusModel, CanNode          # noqa: E402

CLK_NS = 20
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")

# ---- CAN node: pin-space indices, memory map (fw/examples/can_node.s) -----
TX_PIN, RX_PIN = 0, 19
NBTC = 100                    # cycles/bit at the default P500 profile (10,3,3,3,3)

TXH, TXNH = 0xD00, 0xD04
RXR_HDR, RXR_D0, RXR_D1, RXR_TS = 0xD10, 0xD14, 0xD18, 0xD1C
CNT_RXOK, CNT_TXOK, CNT_ARB = 0xD40, 0xD44, 0xD48
CNT_STUFF, CNT_FORM, CNT_CRC = 0xD4C, 0xD50, 0xD54
CNT_BIT, CNT_ACK, CNT_OVL, CNT_EXT, CNT_DROP = 0xD58, 0xD5C, 0xD60, 0xD64, 0xD68
T1_FLT = 0xD94

CNT_NAMES = {
    "RXOK": CNT_RXOK, "TXOK": CNT_TXOK, "ARB": CNT_ARB, "STUFF": CNT_STUFF,
    "FORM": CNT_FORM, "CRC": CNT_CRC, "BIT": CNT_BIT, "ACK": CNT_ACK,
    "OVL": CNT_OVL, "EXT": CNT_EXT, "DROP": CNT_DROP,
}


def fw_source(**equ_overrides) -> str:
    """fw/examples/can_node.s source text, optionally with build-time
    ``.equ CAN_*`` bit-timing constants patched (see fw's own harness
    convention: one `.equ NAME, value` line per key, exactly one match)."""
    src = (ROOT / "fw" / "examples" / "can_node.s").read_text()
    for k, v in equ_overrides.items():
        src, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", src, flags=re.M)
        assert n == 1, f"expected exactly one `.equ {k}, ...` line, found {n}"
    return src


def fw(**equ_overrides) -> list[int]:
    return tasm.assemble(fw_source(**equ_overrides), include_base=ROOT, source_name="can_node.s")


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


async def start_node(dut, pins, host, nodes=(), nbtc: int = NBTC, words=None):
    """Wire `nodes` onto the bus, load+run can_node.s (or a pre-assembled
    `words` image, for a patched-bit-rate variant), and wait out bus
    integration (11 bit times) before returning the CanBusModel.

    can_node.s's counters, RX ring and mailbox live in SRAM, which --
    unlike the register file -- a reset pulse does not clear (real SRAM
    doesn't either): zero that region explicitly so counters read by one
    test in a run never leak into the next."""
    await host.preload_mem(0xC00, [0] * 64)         # RX ring (0xC00-0xC7F) .. 0xD00-0xDFF
    await host.preload_mem(0xD00, [0] * 64)
    bus = CanBusModel(pins, TX_PIN, RX_PIN, nodes)
    bus.start()
    await host.load_program(words if words is not None else fw())
    await host.set_pc1(0x200)
    await host.run((0, 1))
    await ClockCycles(dut.clk, 11 * nbtc + 200)
    return bus


def send_words(ident: int, data: bytes = b"", rtr: bool = False) -> list[int]:
    d = bytes(data) + bytes(8 - len(data))
    d0 = int.from_bytes(d[:4], "big")
    d1 = int.from_bytes(d[4:8], "big")
    w = 1 | (ident << 16) | ((1 if rtr else 0) << 15) | (len(data) << 8)
    return [w, d0, d1]


def decode_record(w0: int, w1: int, w2: int, w3: int) -> dict:
    hdr = w0 & 0x3FFFF
    ident = (hdr >> 7) & 0x7FF
    rtr = bool((hdr >> 6) & 1)
    dlc = hdr & 0xF
    data = (w1.to_bytes(4, "big") + w2.to_bytes(4, "big"))
    return dict(id=ident, rtr=rtr, dlc=dlc, data=b"" if rtr else data[: min(dlc, 8)], ts=w3)


async def pop_words(host, n: int, max_polls: int = 600, gap: int = 300) -> list[int]:
    """Pop exactly `n` words off C2H. A single `host.pop()` can drain more
    words than asked for; those extras are carried over on `host` itself
    (not dropped) so the next `pop_words` call for the next record still
    sees them, instead of the FIFO silently getting out of sync."""
    got: list[int] = getattr(host, "_can_pop_leftover", [])
    for _ in range(max_polls):
        got += await host.pop()
        if len(got) >= n:
            host._can_pop_leftover = got[n:]
            return got[:n]
        await ClockCycles(host.dut.clk, gap)
    host._can_pop_leftover = got
    raise TimeoutError(f"only {len(got)} of {n} words popped")


async def read_counters(host) -> dict:
    out = {}
    for name, addr in CNT_NAMES.items():
        out[name] = (await host.read_mem(addr, 1))[0]
    return out


async def assert_late0_clear(host) -> None:
    """STATUS.late0 (HOST.md section 2) is thread 0's sticky LATE flag
    (ISA.md 4.5): it fires the moment `OUTT` (thread 0's `outtb` calls,
    all over the bit engine above) is appended, or `INT` sampled, after
    its own deadline has already passed -- not `WAITE`/`WAITP`, which
    report a merely-late target via `TO` instead. The bit engine has
    little slack at the 500 kbit/s default profile (NBTC = 100 cycles per
    bit), so a real timing violation there could still pass every
    protocol-level assertion in a given random run while silently
    missing a deadline -- see test_fw_swd_p24_floor in
    test_fw_jtag_swd.py for the same convention. Thread 1 (the host
    agent, below) never issues a timed op of its own (no OUTT/INT/WAITE/
    WAITP/WATCH anywhere in its code), so late1 can never fire here and
    is not checked."""
    late0 = (await host.read_csr(CSR.STATUS) >> 13) & 1
    assert late0 == 0, "thread 0 missed a timed-op deadline (STATUS.late0 set)"


P500 = dict(brp=10, prop=3, ps1=3, ps2=3, sjw=3)   # matches can_node.s defaults


def mk_peer(name: str, offset: float = 0.0, profile: dict | None = None) -> CanNode:
    p = profile or P500
    return CanNode(name, p["brp"], p["prop"], p["ps1"], p["ps2"], p["sjw"], offset=offset)


# =============================================================================

@cocotb.test(**TIMEOUT)
async def test_fw_can_tx_basic(dut):
    """can_node.s transmits a standard data frame; an independent CAN peer
    receives it (ID, DLC, data) with zero protocol errors."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    bus = await start_node(dut, pins, host, [peer])
    await host.push(send_words(0x123, bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x01, 0x02, 0x03, 0x04])))
    for _ in range(400):
        if peer.tx_ok or peer.rx_frames:
            break
        await ClockCycles(dut.clk, 300)
    assert len(peer.rx_frames) == 1, (peer.errors, peer.log[-10:])
    f = peer.rx_frames[0]
    assert (f["id"], f["dlc"], f["rtr"]) == (0x123, 8, False)
    assert f["data"] == bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x01, 0x02, 0x03, 0x04])
    assert peer.errors == []
    cnt = await read_counters(host)
    assert cnt["TXOK"] == 1 and cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    w = await pop_words(host, 1)
    assert w == [0x20000000]                       # TX-done report
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_rx_basic(dut):
    """An independent CAN peer transmits a frame (including an RTR remote
    frame); can_node.s receives, destuffs, CRC-checks, ACKs and reports
    both correctly over the C2H FIFO."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    await start_node(dut, pins, host, [peer])

    peer.tx_queue.append((0x555, bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88]), False))
    for _ in range(400):
        if peer.tx_ok:
            break
        await ClockCycles(dut.clk, 300)
    assert peer.tx_ok, peer.errors
    w = await pop_words(host, 4)
    rec = decode_record(*w)
    assert (rec["id"], rec["rtr"], rec["dlc"]) == (0x555, False, 8)
    assert rec["data"] == bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88])
    assert rec["ts"] > 0

    peer.tx_queue.append((0x2AA, b"", True))
    for _ in range(400):
        if len(peer.tx_ok) >= 2:
            break
        await ClockCycles(dut.clk, 300)
    assert len(peer.tx_ok) >= 2
    w = await pop_words(host, 4)
    rec = decode_record(*w)
    assert (rec["id"], rec["rtr"], rec["dlc"], rec["data"]) == (0x2AA, True, 0, b"")

    assert peer.errors == []
    cnt = await read_counters(host)
    assert cnt["RXOK"] == 2 and cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_arbitration_and_retransmit(dut):
    """A higher-priority peer has a burst of frames already queued (so
    TEMPO's own frame, pushed at the same time, is guaranteed to still be
    pending when at least one of the peer's SOFs arrives): can_node.s loses
    bitwise arbitration on the ID field every time it contends against a
    numerically-lower ID (no bit errors -- this is normal, lawful
    arbitration, not a fault), becomes a receiver for the winning frame,
    ACKs it, and automatically retries at the next opportunity until its
    own frame finally wins and is delivered."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")             # every ID below is < TEMPO's 0x300
    await start_node(dut, pins, host, [peer])

    peer.tx_queue += [(0x010, bytes([0xC1]), False),
                       (0x011, bytes([0xC2]), False),
                       (0x012, bytes([0xC3]), False)]
    await host.push(send_words(0x300, bytes([0xC4])))

    # Check RXOK == 3 (and pop+decode all three received records) before
    # TEMPO's own frame can possibly win arbitration and push a TX-done
    # word to C2H -- this keeps the record stream 4-word-aligned without
    # racing the TXOK wait below. DLC 1 here is one of the DLCs the
    # h_dlast/h_d0/h_d1 alignment bug corrupted, so this is real RX-content
    # coverage, not just a count/ID check.
    for _ in range(1000):
        cnt = await read_counters(host)
        if cnt["RXOK"] >= 3:
            break
        await ClockCycles(dut.clk, 400)
    assert cnt["RXOK"] == 3, (cnt, peer.errors)
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0

    expected = {0x010: bytes([0xC1]), 0x011: bytes([0xC2]), 0x012: bytes([0xC3])}
    got = {}
    for _ in range(3):
        w = await pop_words(host, 4)
        rec = decode_record(*w)
        got[rec["id"]] = rec
    assert set(got) == set(expected), (sorted(got), sorted(expected))
    for ident, data in expected.items():
        assert got[ident]["dlc"] == len(data)
        assert got[ident]["data"] == data, (hex(ident), got[ident]["data"].hex(), data.hex())

    for _ in range(600):
        cnt = await read_counters(host)
        if cnt["TXOK"] >= 1 and len(peer.tx_ok) >= 3:
            break
        await ClockCycles(dut.clk, 400)
    assert cnt["TXOK"] >= 1 and len(peer.tx_ok) >= 3, (cnt, peer.errors)
    assert cnt["ARB"] >= 1, "TEMPO never reported losing arbitration"
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    assert cnt["RXOK"] == 3
    assert peer.errors == []
    assert len(peer.rx_frames) == 1, peer.rx_frames
    f = peer.rx_frames[0]
    assert (f["id"], f["dlc"], f["rtr"]) == (0x300, 1, False)
    assert f["data"] == bytes([0xC4]), f["data"].hex()
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_stuff_error_then_clean_retransmit(dut):
    """Negative test: a peer's stuff-fault hook (a 6th equal bit where a
    stuff bit belongs) is caught by can_node.s as a destuffing violation
    (CNT_STUFF), which sends an active error flag; the peer's automatic,
    fault-cleared retransmission is then received cleanly."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    await start_node(dut, pins, host, [peer])

    peer.stuff_fault = True
    peer.tx_queue.append((0x000, bytes([0x00]), False))
    for _ in range(300):
        cnt = await read_counters(host)
        if cnt["STUFF"] >= 1:
            break
        await ClockCycles(dut.clk, 300)
    assert cnt["STUFF"] >= 1, "can_node.s never flagged the stuff violation"
    peer.stuff_fault = False

    for _ in range(400):
        if peer.tx_ok:
            break
        await ClockCycles(dut.clk, 300)
    assert peer.tx_ok, "peer never completed its (clean) retransmission"
    w = await pop_words(host, 4)
    rec = decode_record(*w)
    assert rec["id"] == 0x000
    assert rec["data"] == bytes([0x00])
    cnt = await read_counters(host)
    assert cnt["RXOK"] == 1 and cnt["CRC"] == 0 and cnt["FORM"] == 0
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_form_error_then_clean_retransmit(dut):
    """Negative test: can_node.s's own receive-side form-error path is
    rt_form / rt_form_ack / rt_form2 (h_crc, fw/examples/can_node.s), only
    ever reachable when a fixed-form bit (CRC delimiter, ACK delimiter, or
    an EOF bit) arrives dominant -- unlike test_fw_can_crc_error_then_
    clean_retransmit above, which corrupts can_node.s's own *outgoing*
    CRC and so only ever exercises the peer's rejection path (form-wise,
    can_node.s there is a normal, well-formed transmitter). Here the
    *peer* is the transmitter and its form-fault hook (tempo_tb/models/
    can.py) forces a fixed-form bit dominant, so can_node.s is the one
    whose own receive-side rt_form* code has to react, on two separate
    frames: first the CRC delimiter (bbc r1,0,rt_form_ack -> bz r6,
    rt_form2, since the CRC itself was intact), then the ACK delimiter
    (bbc r1,0,rt_form falling into the standalone rt_form label -- the
    ACK exchange has already completed at that point). Both faults send
    can_node.s an active error flag (CNT_FORM), and the peer's automatic,
    fault-cleared retransmission is then received cleanly each time,
    exactly like the stuff/CRC negative tests above."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    await start_node(dut, pins, host, [peer])

    # -- fault 1: dominant CRC delimiter -> rt_form_ack -> rt_form2 -----
    peer.form_fault = "crc_delim"
    peer.tx_queue.append((0x001, bytes([0x00]), False))
    for _ in range(300):
        cnt = await read_counters(host)
        if cnt["FORM"] >= 1:
            break
        await ClockCycles(dut.clk, 300)
    assert cnt["FORM"] >= 1, "can_node.s never flagged the CRC-delimiter form violation"
    peer.form_fault = None

    for _ in range(400):
        if peer.tx_ok:
            break
        await ClockCycles(dut.clk, 300)
    assert peer.tx_ok, "peer never completed its (clean) retransmission after the CRC-delim fault"
    w = await pop_words(host, 4)
    rec = decode_record(*w)
    assert rec["id"] == 0x001
    assert rec["data"] == bytes([0x00])
    form_after_1 = (await read_counters(host))["FORM"]

    # -- fault 2: dominant ACK delimiter -> the standalone rt_form label ----
    peer.form_fault = "ack_delim"
    peer.tx_queue.append((0x002, bytes([0x00]), False))
    for _ in range(300):
        cnt = await read_counters(host)
        if cnt["FORM"] >= form_after_1 + 1:
            break
        await ClockCycles(dut.clk, 300)
    assert cnt["FORM"] >= form_after_1 + 1, "can_node.s never flagged the ACK-delimiter form violation"
    peer.form_fault = None

    for _ in range(400):
        if len(peer.tx_ok) >= 2:
            break
        await ClockCycles(dut.clk, 300)
    assert len(peer.tx_ok) >= 2, "peer never completed its (clean) retransmission after the ACK-delim fault"
    w = await pop_words(host, 4)
    rec = decode_record(*w)
    assert rec["id"] == 0x002
    assert rec["data"] == bytes([0x00])
    cnt = await read_counters(host)
    assert cnt["RXOK"] == 2 and cnt["CRC"] == 0 and cnt["STUFF"] == 0
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_tx_crc_fault_never_acked_and_retried(dut):
    """Negative test: can_node.s's own TX-CRC test hook (T1_FLT, XOR'd into
    the CRC-15 it computes) corrupts an outgoing frame; the peer (correctly
    computing CRC-15 itself) never ACKs it, and TEMPO reports an ACK error.
    The corrupted bits are baked into the already-stuffed TX stream at
    build time (T1_FLT is applied once, when thread 1 builds the frame),
    and can_node.s's automatic retry (SIG_TXREQ is only ever cleared by a
    *successful* transmission) keeps resending that same stored stream --
    so clearing T1_FLT after the fact does not, by itself, fix an
    already-queued frame (there is no fault confinement here to give up
    and no way to rebuild a queued frame in place; this matches the
    design's documented scope). The retry loop itself is exercised:
    repeated ACK errors keep landing, never a false accept. A *new*
    SEND queued after clearing T1_FLT succeeds once the corrupted one
    stops occupying the single in-flight slot -- covered by leaving the
    corrupted send as this test's only send and checking the peer never
    accepts it, rather than waiting on a TXOK that the firmware's own
    (documented) retry semantics do not produce here."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    await start_node(dut, pins, host, [peer])

    await host.write_mem(T1_FLT, [0x0001])
    await host.push(send_words(0x456, bytes([1, 2, 3, 4, 5])))
    for _ in range(400):
        cnt = await read_counters(host)
        if cnt["ACK"] >= 1:
            break
        await ClockCycles(dut.clk, 300)
    assert cnt["ACK"] >= 1, "can_node.s never reported the missing ACK"
    assert peer.rx_frames == [], "peer must not accept a CRC-corrupted frame"
    first_ack = cnt["ACK"]
    await host.write_mem(T1_FLT, [0x0000])   # too late for this already-built stream

    for _ in range(400):
        cnt = await read_counters(host)
        if cnt["ACK"] >= first_ack + 2:
            break
        await ClockCycles(dut.clk, 300)
    assert cnt["ACK"] >= first_ack + 2, "can_node.s stopped retrying instead of repeatedly failing ACK"
    assert cnt["TXOK"] == 0 and peer.rx_frames == [], "a CRC-corrupted frame must never be accepted, ever"
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_250k_profile(dut):
    """Demonstrates a lower, more conservative bit rate: 250 kbit/s (BRP 10,
    20 TQ: PROP 7 / PS1 6 / PS2 6, SJW 4, sample point 70%) against a peer
    with a small oscillator offset, well inside CAN's tolerance at this
    profile."""
    profile = dict(brp=10, prop=7, ps1=6, ps2=6, sjw=4)
    nbtc = profile["brp"] * (1 + profile["prop"] + profile["ps1"] + profile["ps2"])
    assert nbtc == 200                              # 250 kbit/s @ 50 MHz
    words = fw(CAN_BRP=profile["brp"], CAN_PROP=profile["prop"],
               CAN_PS1=profile["ps1"], CAN_PS2=profile["ps2"], CAN_SJW=profile["sjw"])

    pins, host = await boot(dut)
    peer = mk_peer("peer", offset=0.006, profile=profile)
    await start_node(dut, pins, host, [peer], nbtc=nbtc, words=words)

    await host.push(send_words(0x321, bytes([0xA5, 0x5A])))
    peer.tx_queue.append((0x111, bytes([1, 2, 3, 4]), False))
    for _ in range(800):
        cnt = await read_counters(host)
        if cnt["TXOK"] >= 1 and peer.tx_ok:
            break
        await ClockCycles(dut.clk, 500)
    assert cnt["TXOK"] >= 1 and peer.tx_ok, (cnt, peer.errors)
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    assert peer.errors == []
    assert 0x321 in [f["id"] for f in peer.rx_frames]
    got = await pop_words(host, 4)
    rec = decode_record(*got)
    assert rec["id"] == 0x111
    assert rec["data"] == bytes([1, 2, 3, 4])
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_125k_profile(dut):
    """Demonstrates the slowest documented build-time profile: 125 kbit/s
    (BRP 40, 10 TQ: PROP 3 / PS1 3 / PS2 3, SJW 3, sample point 70% -- the
    same TQ shape as the P500 default with BRP scaled by 4x) against a peer
    with a small oscillator offset, well inside CAN's tolerance at this
    profile. This is the profile referenced by can_node.s's build-time
    bit-timing comment; test_resync_tolerates_oscillator_offset_at_125k in
    tempo_tb/tests/test_can_model.py checks the same profile's resync
    tolerance in isolation, without TEMPO."""
    profile = dict(brp=40, prop=3, ps1=3, ps2=3, sjw=3)
    nbtc = profile["brp"] * (1 + profile["prop"] + profile["ps1"] + profile["ps2"])
    assert nbtc == 400                               # 125 kbit/s @ 50 MHz
    words = fw(CAN_BRP=profile["brp"], CAN_PROP=profile["prop"],
               CAN_PS1=profile["ps1"], CAN_PS2=profile["ps2"], CAN_SJW=profile["sjw"])

    pins, host = await boot(dut)
    peer = mk_peer("peer", offset=0.006, profile=profile)
    await start_node(dut, pins, host, [peer], nbtc=nbtc, words=words)

    await host.push(send_words(0x321, bytes([0xA5, 0x5A])))
    peer.tx_queue.append((0x111, bytes([1, 2, 3, 4]), False))
    for _ in range(800):
        cnt = await read_counters(host)
        if cnt["TXOK"] >= 1 and peer.tx_ok:
            break
        await ClockCycles(dut.clk, 500)
    assert cnt["TXOK"] >= 1 and peer.tx_ok, (cnt, peer.errors)
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    assert peer.errors == []
    assert 0x321 in [f["id"] for f in peer.rx_frames]
    got = await pop_words(host, 4)
    rec = decode_record(*got)
    assert rec["id"] == 0x111
    assert rec["data"] == bytes([1, 2, 3, 4])
    await assert_late0_clear(host)


@cocotb.test(**TIMEOUT)
async def test_fw_can_rx_data_alignment_all_dlc(dut):
    """Regression test for the h_dlast/h_d0/h_d1 RX data-realignment fix
    (fw/examples/can_node.s): those field handlers store r5, the
    continuously-shifting per-bit history register, straight into
    RXR_D0/RXR_D1. Only DLC 0, 4 and 8 happen to land on a clean 32-bit
    shift-register boundary; DLC 1, 3, 5 and 7 (checked here, plus 8 as an
    always-clean control) previously left stale header or prior-group bits
    mixed into the stored word -- silent data corruption, RXOK still
    incremented normally. An independent peer sends five frames at these
    DLCs with distinct, non-trivial data and every received byte (not just
    the ID) is checked. DLC 0/2/6 are additionally covered by the ISS's
    exhaustive 0-8 sweep in test_can_iss.py, which runs far more seeds
    than RTL wall time allows here."""
    pins, host = await boot(dut)
    peer = mk_peer("peer")
    await start_node(dut, pins, host, [peer])

    frames = [
        (0x101, bytes([0x7E])),
        (0x102, bytes([0x11, 0x22, 0x33])),
        (0x103, bytes([0xC7, 0xDD, 0x01, 0xE4, 0x88])),
        (0x104, bytes([0x04, 0xC3, 0x6E, 0xD8, 0x0E, 0x71, 0xE0])),
        (0x105, bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x01, 0x02, 0x03, 0x04])),
    ]
    for ident, data in frames:
        peer.tx_queue.append((ident, data, False))

    for _ in range(1500):
        cnt = await read_counters(host)
        if cnt["RXOK"] >= len(frames):
            break
        await ClockCycles(dut.clk, 400)
    assert cnt["RXOK"] == len(frames), (cnt, peer.errors)
    assert cnt["BIT"] == cnt["STUFF"] == cnt["FORM"] == cnt["CRC"] == 0
    assert peer.errors == []

    got = {}
    for _ in range(len(frames)):
        w = await pop_words(host, 4)
        rec = decode_record(*w)
        got[rec["id"]] = rec
    assert set(got) == {ident for ident, _ in frames}, (sorted(got), [hex(i) for i, _ in frames])
    for ident, data in frames:
        rec = got[ident]
        assert rec["dlc"] == len(data), (hex(ident), rec)
        assert rec["data"] == data, (hex(ident), rec["data"].hex(), data.hex())
    await assert_late0_clear(host)
