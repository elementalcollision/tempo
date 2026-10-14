"""10BASE-T (IEEE 802.3 clause 14) firmware system tests (VERIFICATION.md
layer L3): fw/examples/eth10_tx.s and fw/examples/eth10_rx.s against the
independent peer model test/tempo_tb/models/eth10.py.

Run: make -C test COCOTB_TEST_MODULES=test_fw_eth
     make -C test COCOTB_TEST_MODULES=test_fw_eth GATES=yes

boot() is copied from test/system/test_firmware.py (not imported -- see
this repo's shared-checkout rules) with TEMPO_GL_NETLIST support.
"""
from __future__ import annotations

import os
import pathlib
import struct
import sys
import zlib

import cocotb
from cocotb.triggers import ClockCycles

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tempo import asm as tasm                        # noqa: E402
from tempo_tb import PinBus, SpiHost                        # noqa: E402
from tempo_tb.clock import start_clock
from tempo_tb.gl_init import force_flops                    # noqa: E402
from tempo_tb.models.eth10 import (                          # noqa: E402
    EVT_FRAME_BAD,
    EVT_FRAME_OK,
    Eth10Monitor,
    LinkIntegrityReference,
    NlpDriver,
    build_reference_frame,
    drive_manchester_frame,
    frame_with_length,
)

CLK_NS = 20
TD_PLUS, TD_MINUS = 10, 11    # uo_out[2], uo_out[3]
RXP = 19                      # ui_in[3]
RXD = 20                      # ui_in[4]: eth10_rx.s thread 1's Manchester frame-RX pin
BIT_CYCLES = 5.0              # 10 Mbit/s at 50 MHz
RXF_BASE = 0x120              # eth10_rx.s: PC1 for thread 1 (frame receive)
TIMEOUT = dict(timeout_time=200, timeout_unit="ms")
GL_NETLIST = os.environ.get("TEMPO_GL_NETLIST")


def fw(name: str) -> list[int]:
    return tasm.assemble_file(str(ROOT / "fw" / "examples" / f"{name}.s"))


async def boot(dut):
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


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_tx_link_pulses(dut):
    """eth10_tx.s idles sending exact Normal Link Pulses (14.2.1.1): a 5
    cycle (100 ns) positive pulse every P_NLP cycles, before any frame is
    requested."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_tx"))
    P_NLP = 4
    await host.write_mem(P_NLP, [1000])          # shorten 16 ms -> 1000 cycles (20 us) for the test
    monitor = Eth10Monitor(pins, TD_PLUS, TD_MINUS, bit_cycles=BIT_CYCLES, tol_cycles=1.5)
    monitor.start()
    await host.run((0,))
    await ClockCycles(dut.clk, 4500)             # a little over 4 periods
    assert monitor.errors == [], monitor.errors
    assert monitor.frames == []                  # no frame requested: only NLPs
    assert len(monitor.nlps) >= 4, monitor.nlps
    assert monitor.nlp_widths() == [5] * len(monitor.nlps)
    assert all(g == 1000 for g in monitor.nlp_intervals()), monitor.nlp_intervals()
    await host.stop()


P_NLP_VAL = 2000  # test_fw_eth10_tx_frame's own P_NLP, named for the NLP-timing arithmetic below


async def _assert_nlp_resumption(dut, host, monitor, frame_rec, label):
    """NLPs restart exactly one P_NLP after THIS frame's own TP_IDL start
    (14.2.1.1), and the one after that a further P_NLP later -- asserted
    unconditionally, not "if we happened to already see two" (fw-eth10
    review, follow-up 1: the schedule restart itself must be demonstrated,
    not merely not-yet-falsified by an assertion that might never run).

    TP_IDL's start is the rise into its plateau, the second-to-last edge
    Eth10Monitor recorded for this frame (tp_idle_width_cycles' own
    docstring explains why the plateau can't be found from the decoded bit
    count). The predicted first resumed NLP is `tp_idle_start + P_NLP + 2`,
    not a bare `+ P_NLP`: two independent, one-cycle pad-visibility delays
    (ISA.md 4.5's own timing contract: an event that logically takes effect
    in cycle c is visible on the pad from the clock edge that *ends* cycle
    c, i.e. one cycle later) separate the wire's own TP_IDL rise from the
    T_end value send_frame's `rdtime r6` actually captures (send_frame
    detects "done" one cycle after the wire already shows it), and again
    separate S_NLPNEXT (= T_end + P_NLP, queued via a plain `OUTT` in
    `main`) from that NLP's own wire-visible rise. This +2 was confirmed
    directly against the ISS (not guessed): a traced run showed the wire
    rise TP_IDL at cycle 4078, `rdtime r6` read TIME=4079 one instruction
    later, and the resulting NLP (queued for TIME=6079=4079+2000) rose on
    the wire at exactly 6080 -- 4078 + 2000 + 2. Deriving the prediction
    from Eth10Monitor's own already-captured edge log (rather than an extra
    host SPI read of S_NLPNEXT, which takes hundreds of cycles and could
    race the very NLP-scheduling update in memory it would be reading)
    keeps this assertion exact and race-free."""
    tp_idle_start = frame_rec["edges"][-2][0]
    await ClockCycles(dut.clk, 2 * P_NLP_VAL + 300)  # long enough for both resumed NLPs
    after = [p["rise_cycle"] for p in monitor.nlps if p["rise_cycle"] > frame_rec["end_cycle"]]
    assert len(after) >= 2, f"{label}: expected >= 2 NLPs after the frame, got {after}"
    assert after[0] == tp_idle_start + P_NLP_VAL + 2, (label, "first resumed NLP", after[0], tp_idle_start)
    assert after[1] == tp_idle_start + 2 * P_NLP_VAL + 2, (label, "second resumed NLP", after[1], tp_idle_start)


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_tx_frame(dut):
    """eth10_tx.s: on H2C command 1, transmits one Ethernet II/IPv4/UDP
    frame with correct checksums and FCS, followed by TP_IDL, and Normal
    Link Pulses restart one P_NLP after TP_IDL's start; then a corrupted-FCS
    frame (H2C command 3) is rejected by the independent peer model."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_tx"))
    await host.write_mem(4, [P_NLP_VAL])
    monitor = Eth10Monitor(pins, TD_PLUS, TD_MINUS, bit_cycles=BIT_CYCLES, tol_cycles=1.5)
    monitor.start()
    await host.run((0,))
    await ClockCycles(dut.clk, 300)               # a settled NLP baseline first

    await host.push([1])                          # send the clean frame
    await ClockCycles(dut.clk, 4000)               # 72 bytes * 8 * 5 cycles = 2880 + margin
    got = []
    for _ in range(50):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert len(got) == 1, got
    fcs_reported = got[0]
    assert fcs_reported == 0x38EF3C94, hex(fcs_reported)

    assert len(monitor.frames) == 1, monitor.frames
    rec = monitor.frames[0]
    assert monitor.errors == [], monitor.errors
    assert rec["ok"] is True
    assert rec["dst"] == bytes([0xFF] * 6)
    assert rec["src"] == bytes([0x02, 0x54, 0x45, 0x4D, 0x50, 0x4F])
    assert rec["payload"] == b"Hello from TEMPO!\n"
    assert rec["fcs_rx"] == 0x38EF3C94
    assert rec["ip_checksum_ok"] and rec["udp_checksum_ok"]

    # TP_IDL's own plateau (14.3.1.2.1): eth10_tx.s holds TD+/TD- positive
    # for TX_IDL_HOLD=13 cycles past the frame's real last bit (measured by
    # polling SSTAT, not a t0-relative guess -- see eth10_tx.s's header
    # comment) before dropping to 0 V. A regression back to the t0-relative
    # guess collapses this to ~1 cycle while the frame content and FCS stay
    # byte-identical (the checks above alone cannot see it), so assert the
    # plateau width directly off the wire edges, not from the decoded bit
    # count (Eth10Monitor's Manchester decoder stops at the first missing
    # mid-transition, i.e. at the end of real frame content, before TP_IDL
    # even starts -- tp_idle_width_cycles' own docstring). The [16, 20]
    # cycle (320-400 ns) band is not read off a clause-14 timing table --
    # 14.3.1.2.1 sets TP_IDL's role (a single held pulse, not a return to
    # true silence, so a partner's squelch/carrier-sense can tell "frame
    # just ended" from "still receiving") but not a numeric hold duration --
    # instead it brackets what THIS transmitter deterministically produces:
    # TX_IDL_HOLD=13 cycles of *intended* extra hold (eth10_tx.s's own
    # .equ) plus the fixed instruction latency between SSTAT clearing and
    # SSTOP's pin release taking effect (a handful of cycles, not itself
    # part of the 260 ns TX_IDL_HOLD figure) measures out to ~18 cycles
    # (360 ns) in practice, not the 13-cycle (260 ns) TX_IDL_HOLD constant
    # alone -- a distinction this comment used to blur. The floor (16) is
    # comfortably above any interval Manchester can produce *within* a
    # frame (every bit has a mid-transition, so no legitimate gap exceeds
    # one bit period, 5 cycles); the ceiling (20) still fails hard on a
    # collapse back toward the ~1-cycle pre-fix defect.
    tp_idle_width = monitor.tp_idle_width_cycles(rec)
    assert 16 <= tp_idle_width <= 20, tp_idle_width

    # Link pulses resume one P_NLP after TP_IDL's start (14.2.1.1): the gap
    # from the last pulse before the frame to the first pulse after it is
    # (frame-start .. TP_IDL-start) + P_NLP, not a plain P_NLP tick.
    pre_frame_rises = [p["rise_cycle"] for p in monitor.nlps if p["rise_cycle"] < rec["start_cycle"]]
    assert pre_frame_rises, "expected at least one NLP before the frame"

    # follow-up 1 (fw-eth10 review): assert the restart unconditionally,
    # with enough of a wait budgeted (>= 2*P_NLP) that both NLPs it checks
    # have actually happened -- not "if we happened to see a second one".
    await _assert_nlp_resumption(dut, host, monitor, rec, "frame 1 (clean)")

    # negative test: corrupted FCS
    await host.push([3])
    await ClockCycles(dut.clk, 4000)
    got = []
    for _ in range(50):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert len(got) == 1 and got[0] == (0x38EF3C94 ^ 1), got
    assert len(monitor.frames) == 2, monitor.frames
    bad = monitor.frames[1]
    assert bad["ok"] is False
    assert bad["fcs_rx"] == (0x38EF3C94 ^ 1)
    assert bad["fcs_rx"] != bad["fcs_calc"]

    # NLPs resume after this frame too, unconditionally checked the same way.
    await _assert_nlp_resumption(dut, host, monitor, bad, "frame 2 (corrupted FCS)")

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_tx_frame_custom_payload(dut):
    """fw-eth10 review, follow-up 2: a DIFFERENT 18-byte payload, written at
    run time to the host-writable payload words (absolute byte address
    0x050 -- 2 always-recomputed UDP-checksum bytes then the 18 payload
    bytes, see eth10_tx.s's own header), proves the IPv4/UDP checksums and
    the FCS are genuinely computed fresh from whatever is in memory when
    send_frame runs -- not hard-coded constants that only happen to match
    the firmware's built-in default payload. test_fw_eth10_tx_frame alone
    cannot show this: it never changes the payload, so a firmware that
    quietly sent the default's literal checksum/FCS bytes regardless of
    memory content would pass it just as well."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_tx"))
    await host.write_mem(4, [50_000])              # keep NLPs out of the way; not under test here

    payload = b"Different-payload!"                 # 18 bytes, deliberately != the built-in default
    assert len(payload) == 18, len(payload)
    words = list(struct.unpack("<5I", b"\x00\x00" + payload))
    await host.write_mem(0x050, words)

    monitor = Eth10Monitor(pins, TD_PLUS, TD_MINUS, bit_cycles=BIT_CYCLES, tol_cycles=1.5)
    monitor.start()
    await host.run((0,))
    await ClockCycles(dut.clk, 300)

    await host.push([1])
    await ClockCycles(dut.clk, 4000)
    got = []
    for _ in range(50):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert len(got) == 1, got
    fcs_reported = got[0]

    assert len(monitor.frames) == 1, monitor.frames
    rec = monitor.frames[0]
    assert monitor.errors == [], monitor.errors
    assert rec["ok"] is True
    assert rec["payload"] == payload, rec["payload"]
    # The default payload's checksums/FCS (IP 0x9097, UDP 0x6584, FCS
    # 0x38EF3C94 -- all cited in eth10_tx.s's own header) are specific to
    # that payload; the peer model recomputes IP/UDP/FCS independently from
    # the actual bytes that arrived on the wire, so these three checks only
    # pass if send_frame genuinely recomputed them for THIS payload.
    assert rec["ip_checksum_ok"], "IPv4 header checksum wrong for the new payload"
    assert rec["udp_checksum_ok"], "UDP checksum wrong for the new payload"
    assert rec["fcs_rx"] == rec["fcs_calc"], (rec["fcs_rx"], rec["fcs_calc"])
    assert rec["fcs_rx"] == fcs_reported
    assert rec["fcs_rx"] != 0x38EF3C94, (
        "on-wire FCS matches the DEFAULT payload's FCS even though the "
        "payload was changed -- the write to 0x050 did not take effect, or "
        "send_frame is not using it"
    )

    await host.push([0xFFFFFFFF])
    await host.wait_halted(0, timeout_cycles=5_000)
    assert await host.haltcode(0) == 0


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_rx_link_integrity(dut):
    """eth10_rx.s: link comes up after P_LCMAX consecutive Normal Link
    Pulses spaced within [P_LTMIN, P_LTMAX], and drops after P_LLOSS cycles
    of silence -- cross-checked against the independent
    LinkIntegrityReference state machine driven by the same pulse train."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_rx"))
    LTMIN, LTMAX, LCMAX, LLOSS = 200, 800, 4, 5000
    await host.write_mem(4, [LTMIN, LTMAX, LCMAX, LLOSS])
    await host.run((0,))
    await ClockCycles(dut.clk, 50)

    driver = NlpDriver(pins, RXP, width=5, period=400)
    ref = LinkIntegrityReference(link_test_min=LTMIN, link_test_max=LTMAX, lc_max=LCMAX, link_loss=LLOSS)

    async def send_and_track(count, period):
        for _ in range(count):
            t = pins.cycle
            await driver.pulse()
            ref.observe(t, "pulse")
            await ClockCycles(dut.clk, period - 5)

    await send_and_track(LCMAX, 400)
    await ClockCycles(dut.clk, 300)
    ref.expire(pins.cycle)

    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 100)
    assert 0x4C000001 in got, got
    link_word = (await host.read_mem(20, 1))[0]
    assert link_word == 1
    assert ref.up is True

    # silence for link_loss -> link drops
    await ClockCycles(dut.clk, LLOSS + 500)
    ref.expire(pins.cycle)
    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert 0x4C000000 in got, got
    link_word = (await host.read_mem(20, 1))[0]
    assert link_word == 0
    assert ref.up is False


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_rx_link_integrity_restart(dut):
    """eth10_rx.s's "a pulse spaced outside [link_test_min, link_test_max]
    restarts the count" branch (run_first, reached via the two blt
    instructions in main:/got_pulse:), exercised against the real DUT/RTL --
    not just LinkIntegrityReference's own pure-Python self-test
    (test_link_stays_down_if_a_pulse_is_too_close in test_eth10_model.py,
    which never touches the DUT/firmware). Sends one pulse inside the
    window, then one pulse too close (gap < link_test_min), then lc_max-2
    further good pulses -- lc_max-1 total since the restart, one short of
    lc_max -- and checks that the link is *not* up yet. If the mistimed
    pulse had instead been counted as an ordinary good pulse (the restart
    branch dead), the count would already have reached lc_max one pulse
    earlier and the link would already be up at that point.

    No host SPI transaction (read_mem/push/pop) runs between any of these
    pulses: each is spaced from the last by a fixed number of DUT cycles,
    and an SPI transaction's own (unbounded, protocol-dependent) duration
    would stretch whichever gap it fell into by an unpredictable amount --
    e.g. past link_test_max, which would itself trigger a *different*
    restart and silently mask the very bug this test is written to catch.
    The single check after this precisely-timed sequence is the first host
    transaction; a second, deliberately fresh, cleanly-spaced run of
    lc_max good pulses afterward (the timing of which no longer matters)
    confirms the link does come up once a full run actually completes."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_rx"))
    LTMIN, LTMAX, LCMAX, LLOSS = 200, 800, 4, 5000
    await host.write_mem(4, [LTMIN, LTMAX, LCMAX, LLOSS])
    await host.run((0,))
    await ClockCycles(dut.clk, 50)

    WIDTH = 5
    driver = NlpDriver(pins, RXP, width=WIDTH, period=400)

    await driver.pulse()                          # pulse 1: starts a run
    await ClockCycles(dut.clk, 100 - WIDTH)
    await driver.pulse()                          # pulse 2: gap 100 < link_test_min=200 --
                                                    # must restart the run at this pulse
    for _ in range(LCMAX - 2):
        await ClockCycles(dut.clk, 400 - WIDTH)
        await driver.pulse()                      # lc_max - 2 more good pulses (gap 400)

    got = await host.pop()
    assert got == [], f"link came up one pulse early (restart branch not taken): {got}"
    assert (await host.read_mem(20, 1))[0] == 0

    # A fresh, cleanly-spaced run of lc_max good pulses (the host.pop()
    # above cost an unknown number of cycles, so this does not try to
    # continue the old, now-untimed count) brings the link up for real.
    for _ in range(LCMAX):
        await driver.pulse()
        await ClockCycles(dut.clk, 400 - WIDTH)

    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 100)
    assert 0x4C000001 in got, got
    assert (await host.read_mem(20, 1))[0] == 1

    await host.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_rx_frame(dut):
    """Manchester frame RECEIVE (PRD S2's other half, the fw-eth10 review's
    follow-up 5): eth10_rx.s's thread 1 anchors SER1 (S_MANCH, rx_en, 5.0
    cycles/bit) from a WAITE on the preamble's own first edge, reads the
    frame byte by byte through the SFD and the 60-byte Ethernet payload,
    and checks the FCS with the CRC unit. Frames are supplied by the
    independent peer model's own Manchester transmitter
    (drive_manchester_frame onto RXD, ui_in[4]) -- not a loopback of this
    chip's own TD+ -- exactly as eth10_rx.s's thread-1 header explains.
    Sends a clean frame (must be accepted, body and FCS reported correctly)
    then one with a deliberately corrupted FCS (must be rejected)."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_rx"))
    await host.set_pc1(RXF_BASE)
    await host.run((1,))                          # thread 1 only: independent of thread 0
    await ClockCycles(dut.clk, 300)                # let thread 1 reach its first WATCH

    frame = build_reference_frame()
    await drive_manchester_frame(pins, RXD, frame, bit_cycles=BIT_CYCLES)
    await ClockCycles(dut.clk, 2000)               # let the FCS check/report finish

    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert got == [EVT_FRAME_OK], got
    assert (await host.read_mem(0x40C, 1))[0] == 1, "S_RXOK not set for a clean frame"
    fcs_calc, fcs_rx = await host.read_mem(0x404, 2)
    assert fcs_calc == 0x38EF3C94, hex(fcs_calc)
    assert fcs_rx == 0x38EF3C94, hex(fcs_rx)
    body_words = await host.read_mem(0x410, 15)
    body = b"".join(struct.pack("<I", w) for w in body_words)
    assert body == frame[8:68], (body, frame[8:68])

    # negative test: a deliberately corrupted FCS must be rejected, not just
    # silently accepted as though the check were a no-op
    bad = bytearray(frame)
    bad[-1] ^= 0xFF
    bad = bytes(bad)
    await drive_manchester_frame(pins, RXD, bad, bit_cycles=BIT_CYCLES)
    await ClockCycles(dut.clk, 2000)

    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    assert got == [EVT_FRAME_BAD], got
    assert (await host.read_mem(0x40C, 1))[0] == 0, "S_RXOK still set after a corrupted FCS"
    fcs_calc2, fcs_rx2 = await host.read_mem(0x404, 2)
    assert fcs_calc2 == 0x38EF3C94, hex(fcs_calc2)          # computed from the (unchanged) body
    assert fcs_rx2 != fcs_calc2, "the corrupted on-wire FCS should not match the computed one"

    frames_seen = (await host.read_mem(0x400, 1))[0]
    assert frames_seen == 2, frames_seen


# ---------------------------------------------------------------------------
# eth10_rx.s thread 1 with clock recovery: an independently clocked sender,
# frames of 64..1518 bytes, and the frames it must reject (SPEC 9.8).
# ---------------------------------------------------------------------------

RX_MAP = 0x400                 # thread 1's host-readable map: S_RXFRAMES .. S_RXSSTAT
RX_MAP_WORDS = 23              # 0x400 .. 0x458 inclusive
RX_SLEW_PER_BYTE_PPM = 1.28e-3  # S_RXSLEW (1/32 cycle) per byte per ppm of sender clock offset
RX_SLEW_TOL = 64               # 1/32 cycle
RX_OVERRUN = 0x2               # S_RXSSTAT: SER1 SSTAT bit 1, rx_overrun (a byte was dropped)


async def rx_boot(dut):
    """Thread 1 of eth10_rx.s alone (independent of thread 0), idle, with
    RXD low."""
    pins, host = await boot(dut)
    await host.load_program(fw("eth10_rx"))
    await host.set_pc1(RXF_BASE)
    await host.run((1,))
    await ClockCycles(dut.clk, 300)               # let thread 1 reach its first WATCH
    return pins, host


async def rx_events(dut, host) -> list[int]:
    """The C2H events a frame left, then one more pop so that nothing
    further can hide behind them (the FIFO holds 4 and PUSHNB drops
    silently, so every frame is drained)."""
    got = []
    for _ in range(100):
        got += await host.pop()
        if got:
            break
        await ClockCycles(dut.clk, 200)
    got += await host.pop()
    return got


async def rx_state(host) -> dict:
    w = await host.read_mem(RX_MAP, RX_MAP_WORDS)
    slew = w[21]
    return dict(
        frames=w[0], fcs=w[1], fcsrx=w[2], ok=w[3],
        rxbuf=b"".join(struct.pack("<I", x) for x in w[4:19]),   # 0x410-0x44B: the first 60 bytes after the SFD
        rxlen=w[20], slew=slew - (1 << 32) if slew & 0x80000000 else slew, sstat=w[22],
    )


async def rx_send(dut, pins, host, label, frame, **kw):
    """One frame onto RXD (`kw`: the sender's options; none = the legacy
    driver), wait for the end-of-frame report, drain the events, read the
    map. Returns (frames_before, events, state)."""
    before = (await host.read_mem(RX_MAP, 1))[0]
    await drive_manchester_frame(pins, RXD, frame, bit_cycles=BIT_CYCLES, **kw)
    await ClockCycles(dut.clk, 2000)               # let the FCS check/report finish
    events = await rx_events(dut, host)
    st = await rx_state(host)
    dut._log.info("%s: events=%s state=%s", label, [hex(e) for e in events],
                  {k: v for k, v in st.items() if k != "rxbuf"})
    return before, events, st


def rx_expect_ok(label, frame, L, ppm, before, events, st):
    """The standard OK assertions of the ISS suite (test_eth10_rx_iss.py,
    SPEC 9.3) for a frame of L bytes after the SFD, FCS included."""
    body = frame[8:-4]
    assert len(body) == L - 4, label
    crc = zlib.crc32(body)
    where = f"{label}: events={[hex(e) for e in events]} state={ {k: v for k, v in st.items() if k != 'rxbuf'} }"
    assert events == [EVT_FRAME_OK], where
    assert st["ok"] == 1, where
    assert st["rxlen"] == L, where
    assert st["fcs"] == crc and st["fcsrx"] == crc, where
    assert st["rxbuf"] == body[:60], (label, st["rxbuf"], body[:60])
    want = RX_SLEW_PER_BYTE_PPM * L * ppm
    assert abs(st["slew"] - want) <= RX_SLEW_TOL, f"S_RXSLEW vs {want:+.1f}: {where}"
    assert st["sstat"] & RX_OVERRUN == 0, f"rx_overrun (a byte was dropped): {where}"
    assert st["frames"] == before + 1, where


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_rx_independent_clock(dut):
    """eth10_rx.s's thread 1 receives frames from a sender whose clock is NOT
    the chip's (drive_manchester_frame(..., ppm=, phase=): a true 2.5/2.5
    Manchester split at a bit period of 5 cycles x (1 + ppm/1e6), its first
    edge at a given sub-cycle phase), tracking it by SPER trimming and ending
    each frame on loss of carrier. The 72-byte reference frame at -600 ppm
    and +500 ppm -- cases the previous firmware (anchored once) loses -- then
    1518 bytes at +200 ppm and -200 ppm: each [OK] with the exact length, FCS,
    body, the slew the tracker applied (about 1.28e-3 * L * ppm) and
    rx_overrun clear. The 1518-byte frames are skipped at gate level."""
    pins, host = await rx_boot(dut)
    ref = build_reference_frame()
    cases = [("72 B -600 ppm", ref, 64, -600, 0.5), ("72 B +500 ppm", ref, 64, +500, 0.25)]
    if not GL_NETLIST:
        long = frame_with_length(1518)
        cases += [("1518 B +200 ppm", long, 1518, +200, 0.3), ("1518 B -200 ppm", long, 1518, -200, 0.8)]
    for label, frame, L, ppm, phase in cases:
        before, events, st = await rx_send(dut, pins, host, label, frame, ppm=ppm, phase=phase)
        rx_expect_ok(label, frame, L, ppm, before, events, st)
    await host.stop()


@cocotb.test(**TIMEOUT)
async def test_fw_eth10_rx_rejects(dut):
    """What eth10_rx.s's thread 1 must NOT accept, then proof it still
    receives. A 1518-byte frame at +200 ppm with its last FCS byte flipped
    is received in full (S_RXLEN == 1518, S_RXFCS == the CRC of the body)
    and rejected on the FCS: [BAD], S_RXOK == 0, S_RXFCSRX != S_RXFCS. A
    60-byte frame with a *valid* FCS is rejected by the length gate alone:
    [BAD], S_RXLEN == 60, S_RXFCS == S_RXFCSRX. Then the legacy-driver
    reference frame is [OK]. The 1518-byte case is skipped at gate level."""
    pins, host = await rx_boot(dut)
    done = 0

    if not GL_NETLIST:
        good = frame_with_length(1518)
        bad = bytearray(good)
        bad[-1] ^= 0xFF
        bad = bytes(bad)
        before, events, st = await rx_send(dut, pins, host, "1518 B bad FCS", bad, ppm=+200, phase=0.3)
        body = bad[8:-4]
        assert events == [EVT_FRAME_BAD], events
        assert st["ok"] == 0, st["ok"]
        assert st["rxlen"] == 1518, st["rxlen"]
        assert st["fcs"] == zlib.crc32(body), hex(st["fcs"])
        assert st["fcsrx"] == struct.unpack("<I", bad[-4:])[0] != st["fcs"], hex(st["fcsrx"])
        assert st["sstat"] & RX_OVERRUN == 0, hex(st["sstat"])
        assert st["frames"] == before + 1, st["frames"]
        done = st["frames"]

    short = frame_with_length(60)                      # runt, valid FCS
    before, events, st = await rx_send(dut, pins, host, "60 B valid FCS", short, ppm=+150, phase=0.4)
    body = short[8:-4]
    assert events == [EVT_FRAME_BAD], events
    assert st["ok"] == 0, st["ok"]
    assert st["rxlen"] == 60, st["rxlen"]
    assert st["fcs"] == st["fcsrx"] == zlib.crc32(body), (hex(st["fcs"]), hex(st["fcsrx"]))
    assert st["sstat"] & RX_OVERRUN == 0, hex(st["sstat"])
    assert st["frames"] == before + 1 == done + 1, st["frames"]

    ref = build_reference_frame()
    before, events, st = await rx_send(dut, pins, host, "72 B legacy driver", ref)
    rx_expect_ok("72 B legacy driver", ref, 64, 0, before, events, st)
    assert st["fcs"] == 0x38EF3C94, hex(st["fcs"])
    await host.stop()
