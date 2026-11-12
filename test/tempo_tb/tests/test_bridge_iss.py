"""ISS-level proof of the UART <-> I2C bridge fw/examples/uart_i2c_bridge.s: two protocols at once, one on each hardware thread.
Thread 0 runs a UART (115200 8N1 on the existing pins, TX 10 / RX 19; SER0 receives, SER1 transmits) carrying the binary command
protocol of the firmware header; thread 1 runs the I2C controller engine of i2c_master.s (100 kHz or 400 kHz per command) on
uio2 / uio3; a job ring and a reply ring in SRAM connect them and the host FIFOs are not touched.  The firmware runs on
tools.tempo.iss.Machine -- unmodified, through the public surface only (rig: bridge_iss_rig.py, i2c_iss_rig.py) -- with
BOTH peers on the pads in every test: the stock UartDriver (the host, pin 19) and the UART TX pad decoded with the independent
tempo_tb.models.bridge.UartDecoder (an exact 8N1 decoder that also measures every bit edge against the ideal grid), and on the I2C bus
the register target tempo_tb.models.i2c.I2cSlaveModel (or I2cScriptedSlave for NACK / stretching) with UM10204 Rev 7 Table 11
monitors that judge each command at its own rate (bridge.JobTiming).  The expected replies come from tempo_tb.models.bridge.RegRef,
written from the register model of the target and the command protocol, not from the firmware.  test/system/test_fw_bridge.py
repeats the contract numbers on the RTL.

Time is in cycles of the 50 MHz clock; a UART frame is 4340.3 clocks.  Published (firmware header) and measured here:
  I2C at the pad, with both UART directions busy:  Sm low / high / period 250 / 253 / 503, Fm 70 / 55 / 125 (exactly 400.0 kHz)
  UART TX: every bit edge within 1 clock of the 434.03-clock grid (measured 0.97), on frames overlapped by I2C traffic and on the rest
  UART RX: gapless frames decode from a host bit time of 413 to 458 clocks (nominal 434.03: -4.8 % .. +5.5 %, i.e. baud +5.1 % ..
           -5.2 %), 412 and 459 fail; the published window is a host baud rate within +-4 % = 417 .. 452 clocks per bit
  command to bus: the I2C START follows the falling edge of a command's last start bit by 4,388 / 4,389 clocks (write) and 4,482 /
           4,483 (read) at any host rate; a command's echo is the first reply byte, -55 .. 378 (write) / 40 .. 473 (read) clocks after
           the last stop bit ends at 115200; the first byte after the start may begin 2 clocks after thread 0 starts
  rate changes: SCL low before a repeated START >= 250 clocks, bus free time after a STOP >= 250 clocks, whatever rate comes next;
           at a repeated START tHD;STA = 2 max(QD) and tSU;STA = max(HH) + 3 of the held and the new rate (250 / 253 with a 100 kHz
           command on either side, Sm's minima 200 / 235; 70 / 55 at 400 kHz on both), judged by I2cRateAwareMonitor
  an aborted command's remaining bytes are swallowed until 2 ms of silence; a glitch costs 4,132 clocks of deafness
  4 commands in flight, the 5th is swallowed and counted; a held-low SCL up to ~1 ms is waited out, longer is status 4

P* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow).  The checks are functions of
the assembled firmware (so the mutant tests run the same ones), named B<n>:
  B0  smoke: write, pointer, read   B1 six commands back to back at 400 / 100 kHz: replies, registers, UM10204 at each command's rate, pad
  minima, TX grid, LATE, FIFOs, concurrency   B2 long duplex transfer (60-byte read, 60-byte write while that reply goes out, read back)
  B2b reply-ring back-pressure   B3 NACK paths (address, data, padding with 0xFF, STOP after a NACK)   B4 no-STOP commands (repeated START)
  B4b the repeated START across a rate change (SCL low >= 250)   B4c the bus free time across a rate change (exactly 250 / >= 250)
  B4d the repeated START (SCL low, tSU;STA, tHD;STA) and the STOP across a rate change judged RATE-AWARE (tempo_tb.models.i2c.
  I2cRateAwareMonitor: every segment by its own mode, the stricter of the two at a boundary): every ordered pair of the two rates,
  four kinds (idle bus held / next command queued behind a read / behind a write / STOP) and the eight chains of three commands;
  tSU;STA and tHD;STA are exact design values
  B5 rejected commands and the N bounds 60 / 61   B6 resynchronisation: a cut command, a bad stop bit and the rest of that command, a bad
  stop bit and glitches between commands, the time a glitch costs   B7 four in flight, the fifth swallowed
  B7w a dropped write swallows its data   B8 UART RX baud tolerance from both sides   B9 stretching and the 1 ms timeout
  B10 dirty SRAM, thread 1 started first   B11 TIME wrap   B12 the two protocols overlap (clock edges inside RX / TX frames)
  B13 resource rules on the assembled image (one PINCFG ...)   B14 slack of the paths between gapless bytes (both sides)
  B15 command-to-bus and command-to-echo latency (three host rates, the phases around the echo jump)
  B16 chip to chip: the target is a second TEMPO running i2c_target.s, judged by the Eeprom24C02 oracle (page wrap, ACK polling, tokens)
  B17 the first byte after the start (a start bit 2 clocks after thread 0 starts is received, one on the first clock is lost)
  BP03 stock UartMonitor agrees   BP10 RX jitter   BP13 labels prefixed
  BP14 the 52 mutants of the firmware must all be killed by their designated checks (a kill matrix: BS04)
  BX01 a sequence at ONE rate puts the pad edges of the frozen bridge (data/uart_i2c_bridge_v1.s, 920ccb2) on the bus   BX02 that
  frozen bridge fails B4d, in exactly the Sm -> Fm cases
  BS01 baud sweep (every whole clock per bit)   BS02 ten seeded random streams   BS03 length sweep 1..60   BS04 every mutant against every check
  BS05 the whole 256-byte EEPROM programmed and read back over the UART   BS06 echo / START latency at every phase of the host (434)
  BS07 the next command arriving around the end of the held one (queued ... idle): the repeated START numbers do not move

Run: pytest test/tempo_tb/tests/test_bridge_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import functools
import pathlib
import random

import pytest

from bridge_iss_rig import (A, BRIDGE_FW, JHEAD, JOBQ, JTAIL, N_ABRT, N_DROP, N_FERR, N_JOBS, RHEAD, RTAIL, RXP, Session,
                            bridge_words, file_words, idle, mutant_words)
from i2c_iss_rig import ALL, FM, HANG, NOPER, SCL, SM, TARGET_FW
from tempo_tb.models.bridge import (BAUD, MAXN, ST_ANACK, ST_DNACK, ST_OK, ST_REJECT, ST_TIMEOUT, RegRef, bus_free_times, cmd_read,
                                    cmd_write, edges_inside, hd_sta_after, i2c_starts, i2c_windows, low_before_start, overlap,
                                    reply_length, scl_lows, su_sta_before, uart_windows)
from tempo_tb.models.eeprom24 import Eeprom24C02
from tempo_tb.models.i2c import I2cRateAwareMonitor
from tools.tempo import isa

FRAME = 10 * BAUD
PRESET_MIN = {"sm": (250, 253, 503), "fm": (70, 55, 125)}
RATE = {False: "sm", True: "fm"}


def words():
    return bridge_words()


# ---------------------------------------------------------------------------------------------------------------------
# Running a command stream
# ---------------------------------------------------------------------------------------------------------------------

class Run:
    """One scenario: the session, the bytes the bridge answered and whether all of them arrived.  `mon` / `errs`: the
    I2cRateAwareMonitor of a run given `specs` (B4d) and the errors it reported."""

    def __init__(self, s, got, complete):
        self.s, self.rig, self.got, self.complete = s, s.rig, bytes(got), complete
        self.mon, self.errs = getattr(s, "xmon", None), getattr(s, "xerrs", [])


def budget(cmds, extra=0):
    """A generous cycle budget for a scenario: every command and reply byte at line rate, the I2C bytes at 100 kHz, slack."""
    rx = sum(len(c) for c in cmds)
    tx = sum(reply_length(c) for c in cmds)
    i2c = sum(3 + (c[2] if c[0] & 0xDF == 0x52 else len(c) - 3) for c in cmds)
    return int((rx + tx) * 4340 + i2c * 9 * 503 + 300_000 + extra)


def run_cmds(w, cmds, *, gap=0, tail=14_000, nbytes=None, extra=0, jitter=0, specs=None, **kw):
    """Send `cmds` back to back (or `gap` clocks between bytes) and wait for the replies.  A firmware that hangs or answers
    short gives complete=False instead of raising.  `specs` = the UM10204 mode of every START in order: an I2cRateAwareMonitor
    judges the run (every segment by its own mode, the stricter of the two at a boundary)."""
    s = Session(words=w, **kw)
    s.xerrs = []
    s.xmon = I2cRateAwareMonitor(s.jb, specs, s.xerrs, ALL) if specs else None
    n = nbytes if nbytes is not None else sum(reply_length(c) for c in cmds)
    lim = budget(cmds, extra)

    async def main():
        await s.rig.host.send(b"".join(cmds), gap=gap, jitter=jitter)
        ok = True
        try:
            await s.rig.wait_reply_bytes(n, limit=lim)
        except TimeoutError:
            ok = False
        await idle(s.rig.bus, tail)
        return ok
    try:
        ok = s.run(main(), maxc=lim + 4_000_000)
    except HANG:
        ok = False
    return Run(s, s.rig.tx_bytes(), ok)


def expect(cmds, regs=None, **kw):
    """(the reply stream the bridge must send, the RegRef after the commands)."""
    ref = RegRef(bytearray(regs if regs is not None else range(256)), A)
    out = b""
    for c in cmds:
        r = ref.expect(c, **kw)
        out += bytes([r.cmd]) + r.data + bytes([r.status])
    return out, ref


def rates_of(cmds):
    """The rate of every command that reaches the bus (a rejected command does not)."""
    out = []
    for c in cmds:
        kind, n = c[0] & 0xDF, c[2]
        if (kind == 0x57 and n <= MAXN) or (kind == 0x52 and 1 <= n <= MAXN):
            out.append(RATE[bool(c[1] & 0x80)])
    return out


def common_problems(r, tag, rates, *, jobs=None, tx_dev=1.0, ferr=0, check_rates=True):
    """The invariants every scenario shares: nothing on the host FIFOs, LATE clear in both threads, no UM10204 violation at any
    command's rate, no target protocol error, every UART TX frame well formed and on the grid within `tx_dev` clocks."""
    out = []
    if not r.rig.fifos_untouched():
        out.append(f"{tag}: the host FIFOs were used")
    if any(r.rig.late()):
        out.append(f"{tag}: LATE {r.rig.late()}")
    c = r.rig.counters()
    if jobs is not None and c["jobs"] != jobs:
        out.append(f"{tag}: jobs {c['jobs']} != {jobs}")
    if c["ferr"] != ferr:
        out.append(f"{tag}: framing errors {c['ferr']}")
    if check_rates:
        v = r.s.violations(rates)
        if v:
            out.append(f"{tag}: UM10204 {v[0]}")
    if getattr(r.s.slave, "errors", None):
        out.append(f"{tag}: target {r.s.slave.errors[0]}")
    fr = r.rig.tx_frames()
    bad = [f for f in fr if not f.ok]
    if bad:
        out.append(f"{tag}: {len(bad)} malformed TX frame(s)")
    worst = max((f.max_dev for f in fr), default=0.0)
    if worst > tx_dev:
        out.append(f"{tag}: TX edge {worst:.2f} clocks off the grid")
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Checks.  Each takes assembled firmware words and returns a list of problems (empty: it holds).  The mutant tests run the
# same checks on mutated firmware.
# ---------------------------------------------------------------------------------------------------------------------

def concurrency(r):
    """The fractions of the I2C clock edges that fall inside a UART TX frame, inside an RX frame, and inside both at once: the
    measure of two protocols running at the same time."""
    tr = r.rig.bus.trace
    tx = uart_windows(r.rig.tx_frames())
    rx = r.rig.host.windows
    n_tx, tot = edges_inside(tr, tx)
    n_rx, _ = edges_inside(tr, rx)
    n_both, _ = edges_inside(tr, tx, rx)
    return (n_tx / tot, n_rx / tot, n_both / tot) if tot else (0.0, 0.0, 0.0)


B0_CMDS = [cmd_write(A, [0x10, 0xAA, 0xBB, 0xCC], fast=True), cmd_write(A, [0x10]), cmd_read(A, 3, fast=True)]


def B0_smoke(w):
    """The shortest end-to-end run: a 3-byte write at 400 kHz, the pointer, a 3-byte read at 400 kHz; replies, registers,
    UM10204, nothing on the host FIFOs.  Cheap, so the mutants that break everything are killed fast."""
    r = run_cmds(w, B0_CMDS, extra=-180_000, tail=2500)
    exp, ref = expect(B0_CMDS)
    if not r.complete or r.got != exp:
        return [f"B0: replies {r.got.hex()} != {exp.hex()}"]
    out = [] if r.s.slave.registers == ref.regs else ["B0: register file differs"]
    return out + common_problems(r, "B0", rates_of(B0_CMDS), jobs=3)


B1_CMDS = [cmd_write(A, bytes([0x20]) + bytes(range(1, 13)), fast=True), cmd_write(A, [0x20], fast=True),
           cmd_read(A, 40, fast=True),
           cmd_write(A, bytes([0x40, 0xC3, 0x3C, 0xA5, 0x5A, 0xFF]), fast=False), cmd_write(A, [0x40]), cmd_read(A, 20)]


def B1_function(w):
    """Six commands sent back to back, 400 and 100 kHz mixed: exact replies and register file, UM10204 at each command's rate,
    the pad minima, a clean TX grid, nothing on the host FIFOs, LATE clear; and the two protocols really overlap."""
    r = run_cmds(w, B1_CMDS)
    exp, ref = expect(B1_CMDS)
    out = []
    if not r.complete or r.got != exp:
        return [f"B1: replies {r.got.hex()} != {exp.hex()}"]
    if r.s.slave.registers != ref.regs:
        out.append("B1: register file differs")
    rates = rates_of(B1_CMDS)
    out += common_problems(r, "B1", rates, jobs=6)
    pm = r.s.timing.pad_minima(rates)
    if pm != PRESET_MIN:
        out.append(f"B1: pad minima {pm} != {PRESET_MIN}")
    iw = i2c_windows(r.rig.bus.trace)
    if len(iw) != 6:
        out.append(f"B1: {len(iw)} bus transactions")
    cc = concurrency(r)
    if cc[0] < 0.6 or cc[1] < 0.4 or cc[2] < 0.3:
        out.append(f"B1: no concurrency: SCL edges during a TX frame {cc[0]:.2f}, an RX frame {cc[1]:.2f}, both {cc[2]:.2f}")
    return out


B12_CMDS = [cmd_write(A, [0x00], fast=True), cmd_read(A, 30, fast=True), cmd_read(A, 30, fast=True), cmd_read(A, 30, fast=True)]


def B12_overlap(w):
    """The two protocols are active in overlapping windows: a pointer write and three 30-byte reads at 400 kHz sent back to back.
    Measured: 99.8 % of the I2C clock edges are inside a TX frame (the replies stream out as the bytes are read), 26 % inside an RX
    frame (the next commands arrive), 26 % inside both; in time the bus is busy 29.6 frames, the host is sending during 6.5 of
    them and all three are active at once for 6.5.  A bridge that serialised the two threads has none of that."""
    r = run_cmds(w, B12_CMDS)
    exp, _ = expect(B12_CMDS)
    if not r.complete or r.got != exp:
        return [f"B12: replies {r.got.hex()[:40]}.. differ"]
    out = common_problems(r, "B12", rates_of(B12_CMDS), jobs=4)
    cc = concurrency(r)
    if cc[0] < 0.9 or cc[1] < 0.15 or cc[2] < 0.15:
        out.append(f"B12: SCL edges during a TX frame {cc[0]:.2f}, an RX frame {cc[1]:.2f}, both {cc[2]:.2f} (want >= 0.90 / 0.15 / 0.15)")
    iw = i2c_windows(r.rig.bus.trace)
    tx = uart_windows(r.rig.tx_frames())
    rx = r.rig.host.windows
    t3 = overlap(rx, tx, iw) / FRAME
    if t3 < 4:
        out.append(f"B12: rx&tx&i2c {t3:.1f} frames (want >= 4)")
    return out


def B2_long(w):
    """The long transfer: a 60-byte read, then a 60-byte write while that reply is still going out (both UART directions at line
    rate, the I2C bus busy), then the 59 bytes read back; data exact."""
    rnd = random.Random(5)
    data = bytes(rnd.randrange(256) for _ in range(59))
    cmds = [cmd_write(A, [0x00], fast=True), cmd_read(A, 60, fast=True), cmd_write(A, bytes([0x80]) + data, fast=True),
            cmd_write(A, [0x80], fast=True), cmd_read(A, 59, fast=True)]
    r = run_cmds(w, cmds)
    exp, ref = expect(cmds)
    if not r.complete or r.got != exp:
        return [f"B2: replies {len(r.got)} bytes differ"]
    out = []
    if bytes(r.s.slave.registers[0x80:0x80 + 59]) != data:
        out.append("B2: the 59 bytes written are not in the target")
    out += common_problems(r, "B2", rates_of(cmds), jobs=5)
    tx = uart_windows(r.rig.tx_frames())
    if overlap(r.rig.host.windows, tx) < 20 * FRAME:
        out.append("B2: UART RX and TX did not run at the same time")
    return out


def B2b_backpressure(w):
    """Four 30-byte reads at 400 kHz in flight: 136 reply bytes through the 64-byte ring.  The I2C thread must wait for the UART
    with SCL low (the later reads take longer than the first), the data stay exact and the timing minima hold."""
    cmds = [cmd_read(A, 30, fast=True) for _ in range(4)]
    r = run_cmds(w, cmds)
    exp, _ = expect(cmds)
    if not r.complete or r.got != exp:
        return [f"B2b: replies {r.got.hex()[:60]}.. differ"]
    out = common_problems(r, "B2b", rates_of(cmds), jobs=4)
    iw = i2c_windows(r.rig.bus.trace)
    lens = [b - a for a, b in iw]
    if len(lens) != 4 or max(lens) < 2.5 * min(lens):
        out.append(f"B2b: no back-pressure seen, transaction lengths {lens}")
    if r.s.timing.pad_minima(rates_of(cmds)) != {"fm": PRESET_MIN["fm"]}:
        out.append(f"B2b: pad minima {r.s.timing.pad_minima(rates_of(cmds))}")
    return out


def B3_nack(w):
    """Address NACK (nothing at 0x33) on a write and a read (the read is padded to N bytes with 0xFF), a data NACK in a write
    (status 2, the bus released with a STOP), the next command works every time."""
    out = []
    cmds = [cmd_write(0x33, [1, 2, 3]), cmd_read(0x33, 4, fast=True), cmd_write(A, [5, 6]), cmd_write(0x33, [], fast=True),
            cmd_read(A, 2)]
    r = run_cmds(w, cmds)
    exp, ref = expect(cmds)
    if not r.complete or r.got != exp:
        return [f"B3: address NACK replies {r.got.hex()} != {exp.hex()}"]
    out += common_problems(r, "B3a", rates_of(cmds), jobs=5)
    if len(i2c_windows(r.rig.bus.trace)) != 5:
        out.append("B3a: a NACKed transfer was not closed with a STOP")
    # data NACK: the target NACKs the 2nd byte of every write
    cmds = [cmd_write(A, [1, 2, 3, 4], fast=True), cmd_write(A, [9, 8]), cmd_read(A, 2), cmd_write(A, [7], hold=True),
            cmd_read(A, 1, fast=True)]
    r = run_cmds(w, cmds, kind="script", slave_kw=dict(acks=[True, False, True, True], read_data=(0xC6, 0x39)))
    want = bytes([0x57, ST_DNACK, 0x57, ST_DNACK, 0x52, 0xC6, 0x39, ST_OK, 0x77, ST_OK, 0x52, 0xC6, ST_OK])
    if not r.complete or r.got != want:
        return out + [f"B3: data NACK replies {r.got.hex()} != {want.hex()}"]
    if r.s.slave.received != [1, 2, 9, 8, 7]:
        out.append(f"B3: target received {r.s.slave.received}")
    out += common_problems(r, "B3b", rates_of(cmds), jobs=5)
    ev = [e[0] for e in r.s.slave.events]
    if ev.count("stop") != 4 or ev.count("start") != 5:
        out.append(f"B3b: conditions {ev.count('start')} START {ev.count('stop')} STOP")
    return out


def B4_hold(w):
    """No-STOP commands: write pointer + read joined by a repeated START (one STOP in all), a write continued after a hold, the
    held state surviving a rejected command, mixed rates across the repeated START."""
    cmds = [cmd_write(A, [0x30], hold=True), cmd_read(A, 3), cmd_write(A, [0x50, 1, 2], hold=True, fast=True),
            bytes([0x58, A, 0]), cmd_read(A, 2, hold=True, fast=True), cmd_write(A, [0x50]), cmd_read(A, 3, fast=True)]
    r = run_cmds(w, cmds)
    exp, ref = expect(cmds)
    out = []
    if not r.complete or r.got != exp:
        return [f"B4: replies {r.got.hex()} != {exp.hex()}"]
    out += common_problems(r, "B4", rates_of(cmds), jobs=7)
    tr = r.rig.bus.trace
    st, iw = i2c_starts(tr), i2c_windows(tr)
    if len(st) != 7 - 1 or len(iw) != 3:           # six bus commands: START, repeated START x3, ...
        out.append(f"B4: {len(st)} START conditions in {len(iw)} transactions, wanted 6 in 3")
    return out


TLOW_SR = 250       # published: the SCL low phase before a repeated START is 2 max(QD held, QD new) = 250 clocks at least when a
#                     100 kHz command is on either side (UM10204 Table 11: Sm tLOW 4.7 us = 235 clocks)
TBUF_MIN = 250      # published: the bus free time after a STOP, whatever rate comes next (Sm tBUF 4.7 us = 235 clocks)

B4B_PAIRS = {
    "Sm r(30) hold -> Fm W": [cmd_read(A, 30, hold=True), cmd_write(A, [0x20, 1], fast=True)],
    "Sm w(30) hold -> Fm R": [cmd_write(A, bytes([0x10]) + bytes(range(29)), hold=True), cmd_read(A, 2, fast=True)],
    "Fm w(60) hold -> Sm R": [cmd_write(A, bytes([0x10]) + bytes(range(59)), hold=True, fast=True), cmd_read(A, 2)],
    "Fm r(30) hold -> Sm W": [cmd_read(A, 30, hold=True, fast=True), cmd_write(A, [0x20, 1])],
}


def B4b_rate_change_sr(w):
    """A no-STOP command at one rate with the command behind it already queued at the OTHER rate: the SCL low phase before the
    repeated START must meet the slower rate's tLOW (the engine uses 2 max(QD held, QD new)).  Four pairs, both directions, long
    transfers so the next command is certainly waiting; replies exact, UM10204 at each command's rate (the low phase belongs to the
    FIRST command's window), and the low phase >= 250 clocks (measured 375 .. 570 here: the code path adds to it).  B4d judges
    the same repeated STARTs rate-aware, tSU;STA and tHD;STA included."""
    out = []
    for name, cmds in B4B_PAIRS.items():
        r = run_cmds(w, cmds)
        exp, _ = expect(cmds)
        if not r.complete or r.got != exp:
            out.append(f"B4b {name}: replies {r.got.hex()} != {exp.hex()}")
            continue
        out += common_problems(r, f"B4b {name}", rates_of(cmds), jobs=2)
        tr = r.rig.bus.trace
        if len(i2c_starts(tr)) != 2 or len(i2c_windows(tr)) != 1:
            out.append(f"B4b {name}: {len(i2c_starts(tr))} STARTs in {len(i2c_windows(tr))} transactions, wanted 2 in 1")
            continue
        low = low_before_start(tr, 1)
        if low < TLOW_SR:
            out.append(f"B4b {name}: SCL low {low} clocks before the repeated START (want >= {TLOW_SR})")
    return out


B4C_CASES = {
    "Fm w(60) -> Sm probe x2": ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_write(A, []), cmd_write(A, [])], True),
    "Fm w(60) -> Sm w": ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_write(A, [0x20, 1])], True),
    "Fm w(60) -> Sm R": ([cmd_write(A, bytes([0x10]) + bytes(59), fast=True), cmd_read(A, 1)], True),
    "Fm r(40) -> Sm w": ([cmd_read(A, 40, fast=True), cmd_write(A, [0x20, 1])], False),
}


def B4c_rate_change_stop(w):
    """The bus free time after a STOP when the next command (already queued behind a long Fm transfer) is a 100 kHz one: the engine
    leaves TBUF = 250 clocks whatever rate follows (the Sm minimum is 235), measured at the pad.  After a 60-byte Fm write the next
    START comes exactly 250 clocks behind its STOP (the term that sets it), after an Fm read at least 250 (its longer code path, 257)."""
    out = []
    for name, (cmds, exact) in B4C_CASES.items():
        r = run_cmds(w, cmds)
        exp, _ = expect(cmds)
        if not r.complete or r.got != exp:
            out.append(f"B4c {name}: replies {r.got.hex()} != {exp.hex()}")
            continue
        out += common_problems(r, f"B4c {name}", rates_of(cmds), jobs=len(cmds))
        gaps = bus_free_times(r.rig.bus.trace)
        if len(gaps) != len(cmds) - 1:
            out.append(f"B4c {name}: {len(gaps)} STOP -> START gaps, wanted {len(cmds) - 1}")
        elif (exact and any(g != TBUF_MIN for g in gaps)) or any(g < TBUF_MIN for g in gaps):
            out.append(f"B4c {name}: bus free time {gaps} clocks (want {'exactly' if exact else '>='} {TBUF_MIN})")
    return out


# -- the repeated START and the STOP across a rate change, judged rate-aware (B4d) ---------------------------------------------
# JobTiming, which every other check here uses, judges a START against the command that OPENS it: a held 100 kHz transaction followed by
# a 400 kHz repeated START passed it with tSU;STA 55 and tHD;STA 70 clocks against Sm's 235 and 200 (the bridge of 920ccb2 and before).
# I2cRateAwareMonitor judges every bus segment against the UM10204 mode it runs in and what straddles a boundary against the STRICTER
# of the two: tBUF after a STOP; tLOW before a repeated START, its tSU;STA and its tHD;STA.  The bridge has two rates, so there are
# four ordered pairs (Sm Sm, Sm Fm, Fm Sm, Fm Fm).  The design values of the firmware header are exact numbers, pinned as such:
#   tHD;STA = 2 max(QD of the two rates)   tSU;STA = max(HH) + 3   SCL low before the repeated START >= 2 max(QD)   bus free time >= 250
# i.e. Sm next to Sm or Fm: 250 / 253 (UM10204 200 / 235), Fm next to Fm: 70 / 55 (30 / 30).

XB_ROWS = {"Sm": (False, SM, 125, 250), "Fm": (True, FM, 35, 52)}     # name: (ADDR bit 7, the UM10204 mode, QD, HH): the rate table
XB_PAIRS = [(a, b) for a in XB_ROWS for b in XB_ROWS]
XB_KINDS = ("sr_w", "sr_r", "sr_wq", "stop")
XB_CHAINS = [(a, b, c) for a in XB_ROWS for b in XB_ROWS for c in XB_ROWS]


XB_LONG = {"Sm": 8, "Fm": 30}      # bytes of a transfer long enough (36,000 / 34,000 clocks) for the next command (13,000 .. 22,000 clocks of
#                                    UART) to be queued behind it


def xb_cmds(kind, a, b):
    """Two commands, the first at rate row `a`, the second at `b`:
         sr_w   write a pointer, no STOP -> repeated START -> read 2         the bridge is idle with the bus held when the next command arrives
         sr_r   read 8 / 30, no STOP -> repeated START -> write 2            the next command is queued behind a long read
         sr_wq  write 8 / 30 bytes, no STOP -> repeated START -> read 2      ... and behind a long write
         stop   write 2, STOP, read 1                                        the bus free time (no repeated START)"""
    fa, fb, n = XB_ROWS[a][0], XB_ROWS[b][0], XB_LONG[a]
    if kind == "sr_w":
        return [cmd_write(A, [0x10], hold=True, fast=fa), cmd_read(A, 2, fast=fb)]
    if kind == "sr_r":
        return [cmd_read(A, n, hold=True, fast=fa), cmd_write(A, [0x20, 1], fast=fb)]
    if kind == "sr_wq":
        return [cmd_write(A, bytes([0x10]) + bytes(range(n - 1)), hold=True, fast=fa), cmd_read(A, 2, fast=fb)]
    return [cmd_write(A, [0x10, 0xAA], fast=fa), cmd_read(A, 1, fast=fb)]


def xb_sr(tag, tr, k, x, y):
    """The k-th START of the pad trace is a repeated START between rate rows x and y: the SCL low phase before it, its tSU;STA and
    its tHD;STA against the stricter UM10204 minimum of the two modes AND the design values (tSU;STA and tHD;STA exactly)."""
    low, su, hd = low_before_start(tr, k), su_sta_before(tr, k), hd_sta_after(tr, k)
    qd2, su_d = 2 * max(x[2], y[2]), max(x[3], y[3]) + 3
    need = (max(x[1].t_low, y[1].t_low), max(x[1].t_su_sta, y[1].t_su_sta), max(x[1].t_hd_sta, y[1].t_hd_sta))
    out = []
    if low < need[0] or low < qd2:
        out.append(f"{tag}: SCL low {low} clocks before the repeated START (UM10204 {need[0]}, design >= {qd2})")
    if su < need[1] or su != su_d:
        out.append(f"{tag}: tSU;STA {su} clocks (UM10204 {need[1]}, design {su_d})")
    if hd < need[2] or hd != qd2:
        out.append(f"{tag}: tHD;STA {hd} clocks (UM10204 {need[2]}, design {qd2})")
    return out


def xb_check(w, kind, a, b):
    """One rate change at a repeated START (or a STOP): exact replies and registers, the usual invariants, the rate-aware monitor
    clean, and the boundary itself measured on the pad against the stricter minimum and the design value."""
    ra, rb = XB_ROWS[a], XB_ROWS[b]
    tag = f"B4d {kind} {a}->{b}"
    cmds = xb_cmds(kind, a, b)
    r = run_cmds(w, cmds, specs=[ra[1], rb[1]])
    exp, ref = expect(cmds)
    if not r.complete or r.got != exp:
        return [f"{tag}: replies {r.got.hex()} != {exp.hex()}"]
    out = common_problems(r, tag, rates_of(cmds), jobs=2)
    if r.s.slave.registers != ref.regs:
        out.append(f"{tag}: register file differs")
    if r.errs:
        out.append(f"{tag}: rate-aware monitor {len(r.errs)} errors, first {r.errs[0]}")
    tr = r.rig.bus.trace
    want = "P" if kind == "stop" else "Sr"
    if [x[1] for x in r.mon.bounds] != [want] or len(i2c_starts(tr)) != 2:
        return out + [f"{tag}: boundaries {r.mon.bounds}, {len(i2c_starts(tr))} STARTs"]
    if kind == "stop":
        gap = r.mon.bounds[0][2]
        if gap < max(ra[1].t_buf, rb[1].t_buf) or gap < TBUF_MIN:
            out.append(f"{tag}: bus free time {gap} clocks (UM10204 {max(ra[1].t_buf, rb[1].t_buf)}, design >= {TBUF_MIN})")
        return out
    low = low_before_start(tr, 1)
    if (kind == "sr_w" and low <= 3000) or (kind != "sr_w" and low > 2000):      # the scenario is what its name says
        out.append(f"{tag}: SCL low {low} clocks: not the scenario ({'bus held and idle' if kind == 'sr_w' else 'next command queued'})")
    return out + xb_sr(tag, tr, 1, ra, rb)


def xb_chain_check(w, a, b, c):
    """Three commands, the first two without STOP: write a pointer at `a`, read 2 at `b`, write 2 at `c`: two repeated STARTs, each
    between the held rate of the command before it and the new one (the held rate is the LAST no-STOP command's)."""
    rows = [XB_ROWS[n] for n in (a, b, c)]
    tag = f"B4d chain {a},{b},{c}"
    cmds = [cmd_write(A, [0x10], hold=True, fast=rows[0][0]), cmd_read(A, 2, hold=True, fast=rows[1][0]),
            cmd_write(A, [0x20, 1], fast=rows[2][0])]
    r = run_cmds(w, cmds, specs=[x[1] for x in rows])
    exp, ref = expect(cmds)
    if not r.complete or r.got != exp:
        return [f"{tag}: replies {r.got.hex()} != {exp.hex()}"]
    out = common_problems(r, tag, rates_of(cmds), jobs=3)
    if r.s.slave.registers != ref.regs:
        out.append(f"{tag}: register file differs")
    if r.errs:
        out.append(f"{tag}: rate-aware monitor {len(r.errs)} errors, first {r.errs[0]}")
    tr = r.rig.bus.trace
    if [x[1] for x in r.mon.bounds] != ["Sr", "Sr"] or len(i2c_starts(tr)) != 3:
        return out + [f"{tag}: boundaries {r.mon.bounds}, {len(i2c_starts(tr))} STARTs"]
    return out + xb_sr(tag + " 1st Sr", tr, 1, rows[0], rows[1]) + xb_sr(tag + " 2nd Sr", tr, 2, rows[1], rows[2])


def B4d_rate_aware_sr(w):
    """Every ordered pair of the bridge's two rates at a repeated START (held write, then read; held 30-byte read and held 30-byte write
    with the next command queued behind them) and at a STOP, and the eight chains of three commands (two repeated STARTs, so the held
    rate must be the latest no-STOP command's): replies and registers exact, I2cRateAwareMonitor clean, tHD;STA = 2 max(QD) and
    tSU;STA = max(HH) + 3 exactly, the SCL low phase before the repeated START >= 2 max(QD), the bus free time >= 250.  The bridge of
    920ccb2 fails the Sm -> Fm ones (tSU;STA 55, tHD;STA 70 against Sm's 235 / 200)."""
    out = []
    for kind in XB_KINDS:
        for a, b in XB_PAIRS:
            out += xb_check(w, kind, a, b)
    for chain in XB_CHAINS:
        out += xb_chain_check(w, *chain)
    return out


def B5_reject(w):
    """The N bounds from both sides: 60 accepted (write and read), 61 rejected; read of 0 rejected, write of 0 an address
    probe; an unknown command; a rejected write's data swallowed so the next command parses; nothing of a rejected command on
    the I2C bus."""
    wr60 = bytes([0x00]) + bytes(range(100, 159))
    cmds = [cmd_write(A, wr60, fast=True), cmd_write(A, [0x00], fast=True), cmd_read(A, 60, fast=True),
            bytes([0x57, A, 61]) + bytes(61), bytes([0x52, A, 61]), bytes([0x52, A, 0]), bytes([0x58, A, 0]), bytes([0x00, 0, 0]),
            cmd_write(A, [], fast=True), cmd_write(0x44, []), cmd_write(A, [0x70, 0x71])]
    r = run_cmds(w, cmds)
    exp, ref = expect(cmds)
    out = []
    if not r.complete or r.got != exp:
        return [f"B5: replies {r.got.hex()} != {exp.hex()}"]
    if r.s.slave.registers != ref.regs:
        out.append("B5: register file differs")
    out += common_problems(r, "B5", rates_of(cmds), jobs=len(cmds))
    if len(i2c_windows(r.rig.bus.trace)) != 6:
        out.append(f"B5: {len(i2c_windows(r.rig.bus.trace))} bus transactions, wanted 6")
    if r.rig.counters()["drop"]:
        out.append("B5: a command was dropped")
    return out


GLITCH_BUSY = 4132       # published: after a glitch's falling edge the next command's start bit may fall this many clocks later (4,128 loses it)


def glitch_trial(w, width, after):
    """A `width` clock low pulse on RX (no start bit) on an idle bridge, then a command whose start bit falls `after` clocks after the
    pulse's falling edge: was it served exactly (and the pulse counted once)?"""
    s = Session(words=w)
    rig = s.rig

    async def main():
        await idle(rig.bus, 2000)
        rig.bus.set_input(RXP, 0)
        await idle(rig.bus, width)
        rig.bus.set_input(RXP, 1)
        await idle(rig.bus, after - width)
        await rig.host.send(cmd_write(A, [0x41, 0x22], fast=True))
        await idle(rig.bus, 14_000)
    try:
        s.run(main(), maxc=1_000_000)
    except HANG:
        return False
    return s.slave.registers[0x41] == 0x22 and rig.tx_bytes() == bytes([0x57, 0]) and rig.counters()["ferr"] == 1


def B6_resync(w):
    """A command cut short is abandoned after 2 ms of silence and the next one is served; so is one cut by a byte with a bad stop
    bit -- together with the rest of that command, which the host does not know was cut (those bytes must not run as new commands:
    nothing of them reaches the bus, no reply) until the line has been quiet for 2 ms; a bad stop bit between commands is ignored;
    so is a glitch on RX between commands (a 20 or 100 clock low pulse is no start bit: N_FERR counts it and the next command is
    served exactly)."""
    out = []
    s = Session(words=w)
    rig = s.rig

    def frame(v, stop=1):
        return [0] + [(v >> i) & 1 for i in range(8)] + [stop]

    async def main():
        await rig.host.send(bytes([0x57, A, 4, 1, 2]))                  # cut short: 2 of 4 data bytes
        await idle(rig.bus, 112_000)                                    # > 2 ms (100,000) after the last byte
        await rig.host.send(cmd_write(A, [3, 9]))
        await rig.wait_reply_bytes(2, limit=500_000)
        await idle(rig.bus, 3000)
        await rig.host.send(bytes([0x57, A, 2]))                        # cut by a frame with a bad stop bit
        await rig.host.send_levels(frame(0x07, stop=0))
        await idle(rig.bus, 112_000)
        await rig.host.send_levels(frame(0x55, stop=0))                 # a bad stop bit between commands: ignored
        await idle(rig.bus, 8000)
        # the host sends W 0x50 N=5 [0x10 0x57 0x50 0x01 0xEE]; the first data byte is hit (bad stop bit) and the rest, as the host
        # sent it, would read as a W 0x50 N=1 [0xEE] command and a 3-byte R: it must be swallowed, not executed
        await rig.host.send(bytes([0x57, A, 5]))
        await rig.host.send_levels(frame(0x10, stop=0) + [1])
        await rig.host.send(bytes([0x57, A, 0x01, 0xEE, 0x52, A, 3]))
        await idle(rig.bus, 112_000)
        for width in (20, 100):                                         # a glitch on RX between commands
            rig.bus.set_input(RXP, 0)
            await idle(rig.bus, width)
            rig.bus.set_input(RXP, 1)
            await idle(rig.bus, 8000)
        await rig.host.send(cmd_write(A, [4, 8]) + cmd_read(A, 1))
        await rig.wait_reply_bytes(2 + 2 + 3, limit=500_000)
        await idle(rig.bus, 14_000)
    try:
        s.run(main(), maxc=3_000_000)
    except (TimeoutError,) + HANG:
        return [f"B6: hang, replies {rig.tx_bytes().hex()}"]
    served = [cmd_write(A, [3, 9]), cmd_write(A, [4, 8]), cmd_read(A, 1)]
    want, ref = expect(served)
    if rig.tx_bytes() != want:
        out.append(f"B6: replies {rig.tx_bytes().hex()} != {want.hex()}")
    if s.slave.registers != ref.regs:
        out.append(f"B6: registers {bytes(s.slave.registers[3:5]).hex()}")
    c = rig.counters()
    if c["abrt"] != 3 or c["ferr"] != 5 or c["jobs"] != 3:
        out.append(f"B6: counters {c} (want abrt 3, ferr 5, jobs 3)")
    if len(i2c_windows(rig.bus.trace)) != 3:
        out.append(f"B6: {len(i2c_windows(rig.bus.trace))} bus transactions, wanted 3 (the rest of a cut command ran on the bus)")
    # how soon a command may follow a glitch: both sides of the published limit
    if not glitch_trial(w, 100, GLITCH_BUSY):
        out.append(f"B6: a command starting {GLITCH_BUSY} clocks after a glitch was not served")
    if glitch_trial(w, 20, GLITCH_BUSY - 4):
        out.append(f"B6: a command starting {GLITCH_BUSY - 4} clocks after a glitch was served (the limit moved)")
    return out


def _burst(k, n=20, fast=False):
    return [cmd_read(A, n, fast=fast) for _ in range(k)]


def B7_depth(w):
    """Four commands in flight are all served and the fifth is swallowed whole: no reply, N_DROP counts it, nothing is published
    for it (a stale slot would run as a phantom command and add reply bytes)."""
    cmds = _burst(5)
    r = run_cmds(w, cmds, nbytes=4 * 22)
    exp, _ = expect(cmds[:4])
    c = r.rig.counters()
    if not r.complete or r.got != exp or c["drop"] != 1 or c["jobs"] != 4:
        return [f"B7: five reads in flight: {len(r.got)} bytes (want {len(exp)}), counters {c}"]
    return []


def B7w_dropped_write(w):
    """A fifth command that is a WRITE: its data bytes are swallowed with it so the stream stays in step, and a command sent after
    the backlog drains is served."""
    cmds = _burst(4) + [cmd_write(A, bytes([9]) + bytes(40))]
    s = Session(words=w)
    rig = s.rig

    async def main():
        await rig.host.send(b"".join(cmds))
        await rig.wait_reply_bytes(4 * 22, limit=1_500_000)
        await idle(rig.bus, 20_000)
        await rig.host.send(cmd_write(A, [0x10, 0x77]))
        await rig.wait_reply_bytes(4 * 22 + 2, limit=500_000)
        await idle(rig.bus, 14_000)
    try:
        s.run(main(), maxc=4_000_000)
    except (TimeoutError,) + HANG:
        return ["B7w: hang after a dropped write"]
    out = []
    c = rig.counters()
    if len(rig.tx_bytes()) != 4 * 22 + 2:
        out.append(f"B7w: {len(rig.tx_bytes())} reply bytes, wanted {4 * 22 + 2}")
    if c["drop"] != 1 or c["jobs"] != 5 or s.slave.registers[0x10] != 0x77 or s.slave.registers[9] != 9:
        out.append(f"B7w: counters {c}, reg[0x10] {s.slave.registers[0x10]:#x}, reg[9] {s.slave.registers[9]:#x}")
    return out


RXPAT = [0x00, 0x7F, 0x55, 0x2A, 0x01, 0x40]


def rx_trial(w, bit, data=RXPAT, gap=0):
    """A command from a host whose every bit lasts `bit` clocks (the stock UartDriver rounds each bit to whole clocks; `gap` idle
    clocks after every byte): did it arrive intact?"""
    s = Session(words=w)
    rig = s.rig
    rig.host.drv.baud_cycles = bit
    cmd = cmd_write(A, bytes([0x40]) + bytes(data))

    async def main():
        await rig.host.send(cmd, gap=gap)
        await idle(rig.bus, 60_000)
    try:
        s.run(main(), maxc=2_000_000)
    except HANG:
        return False
    return bytes(s.slave.registers[0x40:0x40 + len(data)]) == bytes(data) and rig.tx_bytes() == bytes([0x57, 0])


# the receiver's window on gapless frames, in whole clocks per host bit (BS01 sweeps it, with and without a one-bit gap):
# 434.03 is the nominal bit; a host baud rate within +-4 % is a bit of 417 .. 452 clocks
RX_PUBLISHED = (417, 452)
RX_OK = (413, 458)          # -4.8 % .. +5.5 % bit time = baud +5.1 % .. -5.2 %
RX_BAD = (412, 459)
RX_GAP_OK = (410, 458)      # with a one-bit gap after every byte (434 clocks)


def B8_rxtol(w):
    """The receiver's window on gapless frames from both sides, in clocks per host bit: the nominal bit and the published +-4 % baud
    ends (417 / 452) are received, so are the measured edges 413 / 458, and 412 / 459 are lost."""
    out = []
    for bit in (BAUD,) + RX_PUBLISHED + RX_OK:
        if not rx_trial(w, bit):
            out.append(f"B8: host at {bit:.2f} clocks per bit lost")
    for bit in RX_BAD:
        if rx_trial(w, bit):
            out.append(f"B8: host at {bit} clocks per bit received (the limit moved)")
    return out


def B9_stretch(w):
    """The target stretches SCL: 900 clocks on every bit at both rates is waited out and exact; 45,000 clocks (< 1 ms) on the
    address ACK too; 60,000 clocks (> 1 ms) on the first clock gives status 4 with the missing read bytes 0xFF, both lines
    released, and once the target lets go the next command works.  (A target that is left holding SDA low by an abandoned
    byte is not clocked free: the firmware does no bus clear.)"""
    out = []
    cmds = [cmd_write(A, [0x11, 0x22, 0x33], fast=True, hold=True), cmd_read(A, 2, fast=True), cmd_write(A, [0x44]),
            cmd_read(A, 2)]
    r = run_cmds(w, cmds, kind="script", slave_kw=dict(stretch={"bit": 900, "ack": 900, "addr_ack": 900}, read_data=(0xC6, 0x39)),
                 check=NOPER, extra=400_000)
    want = bytes([0x77, 0, 0x52, 0xC6, 0x39, 0, 0x57, 0, 0x52, 0xC6, 0x39, 0])
    if not r.complete or r.got != want or r.s.slave.received != [0x11, 0x22, 0x33, 0x44]:
        return [f"B9: stretch 900: {r.got.hex()} rx {r.s.slave.received}"]
    out += common_problems(r, "B9a", rates_of(cmds), jobs=4)
    # 45,000 on the address ACK: still waited out
    r = run_cmds(w, [cmd_write(A, [0x01, 0x02])], kind="script", slave_kw=dict(stretch={"addr_ack": 45_000}), check=NOPER,
                 extra=200_000)
    if not r.complete or r.got != bytes([0x57, 0]):
        out.append(f"B9: a 45,000-clock stretch gave {r.got.hex()}")
    # 60,000: timeout, then recovery
    s = Session(words=w, kind="script", slave_kw=dict(stretch={"bit": 60_000}, read_data=(0xC6, 0x39)), check=NOPER)
    rig = s.rig

    async def main():
        await rig.host.send(cmd_read(A, 3, fast=True))
        await rig.wait_reply_bytes(5, limit=400_000)
        await idle(rig.bus, 30_000)                                        # the target lets go after 60,000
        s.slave.stretch = {}
        await rig.host.send(cmd_write(A, [0x21, 0x22]) + cmd_read(A, 2))
        await rig.wait_reply_bytes(5 + 2 + 4, limit=500_000)
        await idle(rig.bus, 14_000)
    try:
        s.run(main(), maxc=3_000_000)
    except (TimeoutError,) + HANG:
        return out + [f"B9: hang, replies {rig.tx_bytes().hex()}"]
    want = bytes([0x52, 0xFF, 0xFF, 0xFF, ST_TIMEOUT, 0x57, 0, 0x52, 0xC6, 0x39, 0])
    if rig.tx_bytes() != want:
        out.append(f"B9: timeout replies {rig.tx_bytes().hex()} != {want.hex()}")
    if rig.m.threads[1].late:
        out.append("B9: LATE after the timeout")
    return out


B10_CMDS = [cmd_write(A, [0x10, 0xDE, 0xAD], fast=True), cmd_write(A, [0x10], fast=True), cmd_read(A, 2, fast=True),
            cmd_write(A, [0x20, 0x01]), cmd_write(A, [0x20]), cmd_read(A, 1)]


def _b10(w, tag, cases):
    out = []
    exp, ref = expect(B10_CMDS)
    for name, kw in cases:
        r = run_cmds(w, B10_CMDS, **kw)
        if not r.complete or r.got != exp:
            out.append(f"{tag} {name}: replies {r.got.hex()} != {exp.hex()}")
            continue
        out += common_problems(r, f"{tag} {name}", rates_of(B10_CMDS), jobs=6)
    return out


def B10_dirty(w):
    """The mailboxes are the firmware's own: SRAM that powers up full of garbage (outside the code) still gives a correct run, also
    when the host starts thread 1 3,000 clocks before thread 0 (thread 1 must wait for thread 0's SIG_READY)."""
    return _b10(w, "B10", (("dirty", dict(dirty=True)), ("dirty, thread 1 first", dict(dirty=True, t0_delay=3000))))


def B11_wrap(w):
    """The same commands across TIME = 2^31 and TIME = 2^32 (every deadline and cursor compare is wrap-safe)."""
    return _b10(w, "B11", (("wrap31", dict(time0=2 ** 31 - 30_000)), ("wrap32", dict(time0=2 ** 32 - 30_000))))


# ---------------------------------------------------------------------------------------------------------------------
# The target is a second TEMPO chip running the 24C02 EEPROM firmware (i2c_target.s), judged by the Eeprom24C02 oracle
# ---------------------------------------------------------------------------------------------------------------------

TWR = 40_000                 # the EEPROM's write cycle in clocks (0.8 ms; the real part's 5 ms is 250,000)


def eeprom_expect(cmds, trace, twr):
    """The reply stream the 24C02 oracle predicts for these commands, given the START / STOP cycles the bridge produced on the
    bus (the oracle needs them only for the write-cycle busy window: ACK polling).  A command that reaches the bus is one
    transfer-list op; a no-STOP command joins the next ones with a repeated START."""
    ora = Eeprom24C02(A, twr=twr)
    starts, wins = i2c_starts(trace), i2c_windows(trace)
    out, pend, k, ci = b"", [], 0, 0
    for c in cmds:
        kind, n = c[0] & 0xDF, c[2]
        if not ((kind == 0x57 and n <= MAXN) or (kind == 0x52 and 1 <= n <= MAXN)):
            out += bytes([c[0], ST_REJECT])
            continue
        pend.append((c, starts[k]))
        k += 1
        if c[0] & 0x20:
            continue
        ops = [("w", x[1] & 0x7F, list(x[3:3 + x[2]])) if x[0] & 0xDF == 0x57 else ("r", x[1] & 0x7F, x[2]) for x, _ in pend]
        res = ora.run(ops, [st for _, st in pend] + [wins[ci][1]])
        for (x, _), r in zip(pend, res):
            if x[0] & 0xDF == 0x57:
                out += bytes([x[0], ST_ANACK if not r["addr_ack"] else ST_OK if all(r["acks"]) else ST_DNACK])
            elif r["addr_ack"]:
                out += bytes([x[0]]) + bytes(r["data"]) + bytes([ST_OK])
            else:
                out += bytes([x[0]]) + b"\xff" * x[2] + bytes([ST_ANACK])
        pend, ci = [], ci + 1
    return out, ora


B16_CMDS = [cmd_write(A, bytes([0x06]) + bytes(range(1, 11)), fast=True),        # 10 bytes from 6: wraps inside the 8-byte page
            cmd_write(A, [], fast=True), cmd_write(A, [], fast=True), cmd_write(A, [], fast=True), cmd_write(A, [], fast=True),
            cmd_write(A, [0x04], hold=True, fast=True), cmd_read(A, 8, fast=True),                 # random read via a repeated START
            cmd_write(A, bytes([0x10]) + bytes(range(0xA0, 0xA8)))]


def B16_eeprom(w):
    """The bridge against a real 24C02 implementation: a second chip running i2c_target.s with a 0.8 ms write cycle.  Four address
    probes sent right behind a 10-byte page write are NACKed (ACK polling over the UART), a random read via a repeated START and a page
    write at 100 kHz follow; replies, the array and the target's C2H tokens must equal the Eeprom24C02 oracle's, which is given the START /
    STOP cycles of the bus for the write-cycle window."""
    s = Session(words=w, kind="eeprom", target=file_words(str(TARGET_FW)), twr=TWR)
    rig = s.rig
    n = sum(reply_length(c) for c in B16_CMDS)

    async def main():
        await rig.host.send(b"".join(B16_CMDS))
        await rig.wait_reply_bytes(n, limit=2_000_000)
        await idle(rig.bus, 20_000)
    try:
        s.run(main(), maxc=6_000_000)
    except (TimeoutError,) + HANG:
        return [f"B16: hang, replies {rig.tx_bytes().hex()}"]
    out = []
    # the oracle needs one START per command that reaches the bus and one STOP per group of joined commands: a bridge
    # that produced fewer has already failed, and is reported here and not by an index error inside eeprom_expect
    valid = [c for c in B16_CMDS if (c[0] & 0xDF == 0x57 and c[2] <= MAXN) or (c[0] & 0xDF == 0x52 and 1 <= c[2] <= MAXN)]
    groups = sum(1 for c in valid if not c[0] & 0x20)
    n_st, n_win = len(i2c_starts(rig.bus.trace)), len(i2c_windows(rig.bus.trace))
    if n_st < len(valid) or n_win < groups:
        return [f"B16: the bus shows {n_st} START and {n_win} START-to-STOP windows for {len(valid)} commands in {groups} groups; "
                f"replies {rig.tx_bytes().hex()}"]
    exp, ora = eeprom_expect(B16_CMDS, rig.bus.trace, TWR)
    got = rig.tx_bytes()
    if got != exp:
        out.append(f"B16: replies {got.hex()} != oracle {exp.hex()}")
    if bytes(rig.mb.mem[0x400:0x500]) != bytes(ora.mem):
        out.append("B16: the target's array differs from the oracle's")
    if rig.b_tokens != ora.tokens:
        out.append(f"B16: target tokens {[hex(t) for t in rig.b_tokens]} != oracle {[hex(t) for t in ora.tokens]}")
    if rig.mb.threads[0].late:
        out.append("B16: the target firmware reports LATE")
    if got.count(bytes([0x57, ST_ANACK])) != 4:
        out.append(f"B16: {got.count(bytes([0x57, ST_ANACK]))} address NACKs (want 4 probes during the write cycle)")
    out += common_problems(Run(s, got, True), "B16", rates_of(B16_CMDS), jobs=len(B16_CMDS))
    return out


# the paths between two gapless UART bytes: slack in instructions (2 clocks each) before a byte is lost, measured by padding with
# NOPs (the byte period is 434 clocks; the receiver must be armed again, and its next anchor reached, within it)
MARGIN_CMDS = [cmd_write(A, bytes([0x40, 1, 2, 3, 4, 5, 6])), cmd_write(A, [0x40]), cmd_read(A, 6)]
# the data row pads AFTER the SB, which only the store path runs (the header path reaches u_sl too, so padding there measures the
# header path again), on a single long write with silence behind it: the nops after the last SB also lie on the path to the publish
MARGIN_DATA_CMDS = [cmd_write(A, bytes([0x40]) + bytes(range(1, 20)), fast=True)]
# where -> (the line to pad after, instructions that still work, the first number that loses a byte, the commands, clocks to wait)
MARGIN_PATHS = {
    "header": ("u_cdone:\n", 136, 138, MARGIN_CMDS, 130_000),                       # after the N byte: classify, find a slot, write the header
    "data": ("        sb      r1, [r5]\n", 180, 182, MARGIN_DATA_CMDS, 200_000),      # between two data bytes: store the byte, loop
    "publish": ("u_pub:  lw      r2, [r0 + JHEAD]        ; publish: the slot is complete\n", 172, 174, MARGIN_CMDS, 130_000),   # after the last byte
}


def margin_ok(where, k):
    find, _, _, cmds, wait = MARGIN_PATHS[where]
    w = mutant_words([(find, find + "        nop\n" * k)]) if k else words()
    s = Session(words=w)
    rig = s.rig

    async def main():
        await rig.host.send(b"".join(cmds))
        await idle(rig.bus, wait)
    try:
        s.run(main(), maxc=1_000_000)
    except HANG:
        return False
    exp, ref = expect(cmds)
    return rig.tx_bytes() == exp and rig.counters()["ferr"] == 0 and s.slave.registers == ref.regs


def B14_margin(w):
    """How much slower the three paths between gapless bytes could get (instructions, 2 clocks each): after the N byte (classify, find
    a slot, write the header) +136, between two data bytes (the store path, padded after the SB) +180, after the last byte (publish)
    +172, and one step more loses a byte.  w is ignored (the paths are padded in the source)."""
    out = []
    for where, (_, ok, bad, _, _) in MARGIN_PATHS.items():
        if not margin_ok(where, ok):
            out.append(f"B14: {where} path +{ok} instructions lost a byte")
        if margin_ok(where, bad):
            out.append(f"B14: {where} path +{bad} instructions still works (the margin moved)")
    return out


# -- command to bus, and the first byte after the start ----------------------------------------------------------------------

LAT_BITS = (417, BAUD, 452)                  # host bit times: the published +-4 % baud ends and the nominal bit
START_FROM_EDGE = {"write": (4388, 4389), "read": (4482, 4483)}     # last start bit's falling edge -> the I2C START, at ANY host rate
# the same measured from the end of the host's last stop bit: it moves with the host's bit time; <= 160 at exactly 115200
START_AFTER_STOP = {("write", 417): (219, 220), ("write", BAUD): (49, 50), ("write", 452): (-131, -130),
                    ("read", 417): (313, 314), ("read", BAUD): (143, 144), ("read", 452): (-37, -36)}
ECHO_RANGE = {"write": (-55, 378), "read": (40, 473)}               # last stop bit ends -> the echo (first reply byte) starts, at 115200
ECHO_PHASES = {"write": range(11, 23), "read": range(350, 362)}     # the host phases (vs the TX grid) around the jump from the latest echo to the earliest
START_LATENCY = 160          # published: the last command byte's stop bit ends -> the I2C START <= 160 clocks (3.2 us) at 115200


def lat_cmd(kind):
    return cmd_read(A, 4, fast=True) if kind == "read" else cmd_write(A, [1, 2, 3], fast=True)


def lat_run(w, kind, *, bit=BAUD, phase=0):
    """An idle bridge, a command of `kind` from a host whose bit is `bit` clocks, `phase` clocks after the boot (the phase of the host
    against the bridge's free-running TX bit grid): the pad cycles of the falling edge of the last start bit, the end of the last
    stop bit, the I2C START and the first TX edge (the echo of the CMD byte)."""
    s = Session(words=w)
    rig = s.rig
    rig.host.drv.baud_cycles = bit
    end = []

    async def main():
        await idle(rig.bus, phase)
        await rig.host.send(lat_cmd(kind))
        end.append(rig.bus.cycle)
        await idle(rig.bus, 700)
    s.run(main(), maxc=1_000_000)
    sw = rig.host.windows[-1][0]
    edge = next(c for c, lv in rig.bus.rx_events if lv == 0 and c >= sw)        # the host's own edge: always there
    starts = i2c_starts(rig.bus.trace)
    # None = the bridge never produced that event (no I2C START, no reply byte): B15 reports it as a problem
    return dict(edge=edge, end=end[0], start=starts[0] if starts else None,
                echo=next((c for c, lv in rig.bus.tx_events if lv == 0), None))


def B15_latency(w):
    """Command to bus and to first reply byte on an idle bridge.  The I2C START follows the falling edge of the command's last start bit
    by 4,388 / 4,389 clocks (write) and 4,482 / 4,483 (read) whatever the host's bit time (417 / 434 / 452 clocks; the bridge samples
    the byte on its own grid anchored on that edge), which at exactly 115200 is 49 / 50 and 143 / 144 clocks after the stop bit ends
    (<= 160) -- NOT a fixed distance after the stop bit for other host rates.  The echo (first reply byte) waits for the next boundary
    of the free-running 434-clock TX grid: over the phase of the host against that grid it starts 40 .. 473 clocks (read) /
    -55 .. 378 (write) after the stop bit ends at 115200; the phases around the jump from the latest to the earliest are swept here
    (BS06 sweeps all 434)."""
    out = []
    for kind in ("write", "read"):
        for bit in LAT_BITS:
            for ph in (0, 1):
                r = lat_run(w, kind, bit=bit, phase=ph)
                if r["start"] is None:
                    out.append(f"B15 {kind} at {bit:.0f} clocks per bit, phase {ph}: no I2C START at all")
                    continue
                d = r["start"] - r["edge"]
                if d not in START_FROM_EDGE[kind]:
                    out.append(f"B15 {kind} at {bit:.0f} clocks per bit, phase {ph}: START {d} clocks after the last start edge (want {START_FROM_EDGE[kind]})")
                a = r["start"] - r["end"]
                if a not in START_AFTER_STOP[kind, bit] or (bit == BAUD and a > START_LATENCY):
                    out.append(f"B15 {kind} at {bit:.0f} clocks per bit: START {a} clocks after the last stop bit (want {START_AFTER_STOP[kind, bit]}, <= {START_LATENCY} at 115200)")
        runs = [lat_run(w, kind, phase=ph) for ph in ECHO_PHASES[kind]]
        if any(r["echo"] is None for r in runs):
            out.append(f"B15 {kind}: no reply byte (echo) at {sum(r['echo'] is None for r in runs)} of {len(runs)} phases")
            continue
        echo = [r["echo"] - r["end"] for r in runs]
        if (min(echo), max(echo)) != ECHO_RANGE[kind]:
            out.append(f"B15 {kind}: echo {min(echo)} .. {max(echo)} clocks after the stop bit (want {ECHO_RANGE[kind][0]} .. {ECHO_RANGE[kind][1]}): {echo}")
    return out


FIRST_BOOT = (1, 2, 10, 62, 64)       # clocks after thread 0 starts at which the first start bit falls on the pad (1: its second clock)


def B17_first_byte(w):
    """The start-bit watcher is armed as thread 0's first instructions: a first command byte whose start bit falls on the pad 2 clocks
    after thread 0 starts (boot = 1) is received, so is every later one (the first version armed it ~60 clocks in and lost the byte);
    a start bit on the very first clock (boot = 0) is lost -- the other side of the limit."""
    out = []
    for boot in FIRST_BOOT + (0,):
        s = Session(words=w, boot=boot)
        rig = s.rig

        async def main():
            await rig.host.send(cmd_write(A, [0x40, 0x5A], fast=True))
            await idle(rig.bus, 14_000)
        try:
            s.run(main(), maxc=1_000_000)
        except HANG:
            got = False
        else:
            got = s.slave.registers[0x40] == 0x5A and rig.tx_bytes() == bytes([0x57, 0])
        if got != (boot != 0):
            out.append(f"B17: first start bit {boot + 1} clocks after thread 0 starts: {'received' if got else 'lost'}")
    return out


# -- static rules --------------------------------------------------------------------------------------------------------

def decode_range(ws, lo, hi):
    return [(i, isa.decode(ws[i])) for i in range(lo, min(hi, len(ws)))]


SCRATCH0 = set(range(0xE40, 0xE80, 4))                          # U_*: thread 0's scratch words
SCRATCH1 = set(range(0xE80, 0xEC0, 4))                          # I_*: thread 1's
OWNED0 = {JHEAD, RTAIL, N_DROP, N_FERR, N_ABRT}                 # shared mailbox words, one writer each
OWNED1 = {JTAIL, RHEAD, N_JOBS}
SER_OPS = {"SCFG", "SPER", "SSTART", "SOUT", "SIN", "SSTAT", "SSTOP"}


def B13_static(w):
    """The resource rules of ISA.md, on the assembled image: ONE PINCFG, in thread 1, and thread 0 never executes one; the watcher
    (one per thread) and the two serializers where they belong; no host FIFO instruction anywhere; separate scratch memory; every
    shared mailbox word has one writer (thread 0 zeroes thread 1's words only before it releases thread 1); both threads' code
    below the job ring."""
    out = []
    ws = list(w)
    if ws[-2:] != [125 | (250 << 8), 35 | (52 << 8)]:
        out.append("B13: the image does not end with the rate table")
    if len(ws) * 4 > JOBQ:
        out.append(f"B13: the image ({len(ws) * 4:#x} bytes) reaches the job ring at {JOBQ:#x}")
    t0 = decode_range(ws, 0, 0x200)
    t1 = decode_range(ws, 0x200, len(ws) - 2)                      # the last two words are the rate table
    n0, n1 = [d.mnemonic for _, d in t0], [d.mnemonic for _, d in t1]
    if n0.count("PINCFG") != 0 or n1.count("PINCFG") != 1:
        out.append(f"B13: PINCFG count: thread 0 {n0.count('PINCFG')}, thread 1 {n1.count('PINCFG')} (want 0 and 1)")
    if {"PUSH", "POP", "PUSHNB", "POPNB", "IRQ"} & set(n0 + n1):
        out.append("B13: a host FIFO / IRQ instruction")
    if SER_OPS & set(n1):
        out.append("B13: thread 1 uses a serializer")
    units = {(d.mnemonic, d.operands.get("u")) for _, d in t0 if d.mnemonic in SER_OPS}
    if not {u for _, u in units} == {0, 1} or {"SCFG", "SPER", "SSTART", "SIN", "SOUT"} - {m for m, _ in units}:
        out.append(f"B13: thread 0's serializer use {sorted(units)}")
    for _, d in t0:                                                 # one watcher per thread
        if d.mnemonic == "WATCH" and d.operands.get("enable", 0) and (d.operands["pin"], d.operands["cond"]) != (19, 3):
            out.append(f"B13: thread 0 watches {d.operands}")
        if d.mnemonic == "WAITP":
            out.append("B13: thread 0 uses WAITP")
    for _, d in t1:
        if d.mnemonic in ("WATCH", "WAITE"):
            out.append(f"B13: thread 1 uses {d.mnemonic}")
        if d.mnemonic == "WAITP" and (d.operands["pin"], d.operands["cond"]) != (SCL, 1):
            out.append(f"B13: thread 1 WAITP {d.operands}")
    if "WAITP" not in n1 or "WATCH" not in n0 or "WAITE" not in n0:
        out.append("B13: a thread lacks its watcher use")
    if t1[0][1].mnemonic != "WAITSIGC" or "SIGSET" not in n0:
        out.append("B13: thread 1 does not start by waiting for thread 0")

    def accesses(rng):
        rd, wr = set(), set()
        for _, d in rng:
            if d.mnemonic in ("LW", "LB", "SW", "SB") and d.operands["rs"] == 0:
                (rd if d.mnemonic in ("LW", "LB") else wr).add(d.operands["imm"] & 0xFFFF)
        return rd, wr
    rd0, wr0 = accesses(t0)
    rd1, wr1 = accesses(t1)
    if (rd1 | wr1) & SCRATCH0 or (rd0 | wr0) & SCRATCH1:
        out.append("B13: a thread touches the other's scratch")
    if not (wr0 & SCRATCH0) or not (wr1 & SCRATCH1):
        out.append("B13: no scratch use found")
    if (wr0 - SCRATCH0) - OWNED0 - OWNED1:
        out.append(f"B13: thread 0 writes {sorted(hex(a) for a in (wr0 - SCRATCH0) - OWNED0 - OWNED1)}")
    if (wr1 - SCRATCH1) - OWNED1:
        out.append(f"B13: thread 1 writes {sorted(hex(a) for a in (wr1 - SCRATCH1) - OWNED1)}")
    ready = next(i for i, d in t0 if d.mnemonic == "SIGSET")     # the first SIGSET is SIG_READY: after it thread 0 leaves thread 1's words alone
    for i, d in t0:
        if d.mnemonic == "SW" and d.operands["rs"] == 0 and (d.operands["imm"] & 0xFFFF) in OWNED1 and i > ready:
            out.append(f"B13: thread 0 writes thread 1's mailbox word {d.operands['imm']:#x} after releasing it")
    return out


# -- source rules ---------------------------------------------------------------------------------------------------------

def src_labels():
    import re
    out = []
    for ln in BRIDGE_FW.read_text().splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):", ln)
        if m:
            out.append(m.group(1))
    return out


def test_bp13_labels_are_prefixed():
    labs = src_labels()
    assert labs and all(l.startswith(("u_", "i_")) for l in labs), [l for l in labs if not l.startswith(("u_", "i_"))]
    code0 = [l for l in labs if l.startswith("u_")]
    code1 = [l for l in labs if l.startswith("i_")]
    assert len(code0) > 10 and len(code1) > 20


# ---------------------------------------------------------------------------------------------------------------------
# The tests on the real firmware
# ---------------------------------------------------------------------------------------------------------------------

CHECKS = {"B0": B0_smoke, "B1": B1_function, "B12": B12_overlap, "B2": B2_long, "B2b": B2b_backpressure, "B3": B3_nack, "B4": B4_hold,
          "B4b": B4b_rate_change_sr, "B4c": B4c_rate_change_stop, "B4d": B4d_rate_aware_sr, "B5": B5_reject, "B6": B6_resync, "B7": B7_depth, "B7w": B7w_dropped_write,
          "B8": B8_rxtol, "B9": B9_stretch, "B10": B10_dirty, "B11": B11_wrap, "B13": B13_static, "B14": B14_margin, "B15": B15_latency,
          "B16": B16_eeprom, "B17": B17_first_byte}


@pytest.mark.parametrize("name", list(CHECKS))
def test_bridge_check_holds(name):
    probs = CHECKS[name](words())
    assert probs == [], probs


# ---------------------------------------------------------------------------------------------------------------------
# The stock peers and the host's jitter (single tests)
# ---------------------------------------------------------------------------------------------------------------------

def test_bp03_stock_uart_monitor_agrees():
    """The project's stock UartMonitor (3 % edge tolerance, sampling at bit centres) on the bridge's TX pad while the I2C bus is busy: the
    same bytes as the exact decoder and no timing error.  (Short run: the stock monitor times a gapless frame from the previous one's
    computed end, so it drifts by up to a clock per frame; the exact decoder carries the long streams.)"""
    from tempo_tb.models.uart import UartMonitor
    s = Session(words=words())
    rig = s.rig
    mon = UartMonitor(rig.bus, 10, BAUD)
    rig.add(mon.run())
    cmds = [cmd_write(A, [0x10, 0xAA, 0xBB, 0xCC], fast=True), cmd_write(A, [0x10]), cmd_read(A, 3, fast=True)]

    async def main():
        await rig.host.send(b"".join(cmds))
        await rig.wait_reply_bytes(9, limit=800_000)
        await idle(rig.bus, 14_000)
    s.run(main(), maxc=3_000_000)
    exp, _ = expect(cmds)
    assert rig.tx_bytes() == exp
    assert mon.errors == [] and mon.received == list(exp), (mon.errors[:2], mon.received)


def test_bp10_rx_jitter():
    """A gapless command whose every bit is placed +-30 clocks (seeded, uniform) off its slot arrives intact."""
    for seed in range(3):
        random.seed(seed)
        s = Session(words=words())
        rig = s.rig
        cmd = cmd_write(A, bytes([0x40]) + bytes(RXPAT))

        async def main():
            await rig.host.send(cmd, jitter=30)
            await idle(rig.bus, 60_000)
        s.run(main(), maxc=1_000_000)
        assert bytes(s.slave.registers[0x40:0x40 + len(RXPAT)]) == bytes(RXPAT) and rig.tx_bytes() == bytes([0x57, 0]), seed


# ---------------------------------------------------------------------------------------------------------------------
# The bridge of 920ccb2, frozen (data/uart_i2c_bridge_v1.s: byte for byte the firmware before the tSU;STA / tHD;STA fix)
# ---------------------------------------------------------------------------------------------------------------------

V1_FW = pathlib.Path(__file__).resolve().parent / "data" / "uart_i2c_bridge_v1.s"


@functools.lru_cache(maxsize=None)
def v1_words():
    return file_words(str(V1_FW))


# the same-rate sequences whose pad edges must not move: a held transaction and a repeated START at ONE rate, the bus idle or the next
# command queued, and a chain of two repeated STARTs
BX_SAME = {
    "Sm idle": [cmd_write(A, [0x10], hold=True), cmd_read(A, 2)],
    "Fm idle": [cmd_write(A, [0x10], hold=True, fast=True), cmd_read(A, 2, fast=True)],
    "Sm queued read": [cmd_read(A, 30, hold=True), cmd_write(A, [0x20, 1])],
    "Fm queued read": [cmd_read(A, 30, hold=True, fast=True), cmd_write(A, [0x20, 1], fast=True)],
    "Sm queued write": [cmd_write(A, bytes([0x10]) + bytes(range(29)), hold=True), cmd_read(A, 2)],
    "Fm queued write": [cmd_write(A, bytes([0x10]) + bytes(range(29)), hold=True, fast=True), cmd_read(A, 2, fast=True)],
    "Sm chain": [cmd_write(A, [0x10], hold=True), cmd_read(A, 2, hold=True), cmd_write(A, [0x20, 1])],
    "Fm chain": [cmd_write(A, [0x10], hold=True, fast=True), cmd_read(A, 2, hold=True, fast=True), cmd_write(A, [0x20, 1], fast=True)],
}


@pytest.mark.parametrize("name", list(BX_SAME))
def test_bx01_a_sequence_at_one_rate_has_the_pad_edges_of_the_frozen_bridge(name):
    """At ONE rate the fix is the max of equal values: the SCL / SDA pad edges of the bridge are the frozen bridge's edge for edge (same
    conditions, same levels, same cycles), except that when the next command is queued the extra store in i_hold (the held HH) can
    lengthen the SCL low phase before the repeated START by 4 clocks (the low phase is the code path after the last bit, the cursor
    being re-synced to the clock), and everything behind that edge moves with it."""
    cmds = BX_SAME[name]
    old = run_cmds(v1_words(), cmds)
    new = run_cmds(words(), cmds)
    assert old.complete and new.complete and old.got == new.got
    eo, en = list(old.rig.bus.trace), list(new.rig.bus.trace)
    assert [e[1:] for e in eo] == [e[1:] for e in en], "the pad edges differ in kind"
    d = [b[0] - a[0] for a, b in zip(eo, en)]
    steps = [(i, x) for i, x in enumerate(d) if i == 0 or x != d[i - 1]]
    print(f"BX01 {name}: {len(eo)} pad edges, shift steps (edge, clocks) {steps}")
    assert set(d) <= {0, 4} and d == sorted(d), steps


def test_bx02_the_frozen_bridge_fails_the_rate_aware_check():
    """The bridge of 920ccb2 fails B4d, and exactly where the defect is: every repeated START from a held 100 kHz command into a
    400 kHz one (tSU;STA 55 and tHD;STA 70 against Sm's 235 / 200, design 253 / 250), alone or in a chain; the other three ordered
    pairs and every STOP pass on it, and the fixed bridge passes all of it."""
    probs = B4d_rate_aware_sr(v1_words())
    bad = sorted({p.split(": ")[0].replace(" 1st Sr", "").replace(" 2nd Sr", "") for p in probs})
    print(f"BX02 frozen bridge: {len(probs)} problems in {len(bad)} cases; first: {probs[0]}")
    for p in probs:
        if "tSU;STA" in p or "tHD;STA" in p:
            print(f"BX02   {p}")
    assert bad == ["B4d chain Fm,Sm,Fm", "B4d chain Sm,Fm,Fm", "B4d chain Sm,Fm,Sm", "B4d chain Sm,Sm,Fm",
                   "B4d sr_r Sm->Fm", "B4d sr_w Sm->Fm", "B4d sr_wq Sm->Fm"], bad
    assert B4d_rate_aware_sr(words()) == []


# ---------------------------------------------------------------------------------------------------------------------
# Mutants: the firmware text with one defect, built in-process; each must be killed by its designated checks
# ---------------------------------------------------------------------------------------------------------------------

# name, [(find, replace), ...], designated killer checks (all of them must fail)
MUTANTS = [
    # -- the two threads serialised.  The first is functionally right and dies on B12's concurrency thresholds; the other two also break
    #    the data path (the reply ring cannot drain / bytes are lost), so B12's reply check kills them first (KILL_MSG pins the reasons)
    ("i2c_bytes_wait_for_uart_idle",
     [("i_resync:\n        rdtime  r4\n        addi    r4, r4, BMARGIN",
       "i_resync:\n        sstat   r4, 1\n        bbs     r4, SS_TXBUSY, i_resync\n        bbs     r4, SS_HOLDFULL, i_resync\n"
       "        sstat   r4, 0\n        bfe     r4, r4, 16, 8\n        bnz     r4, i_resync\n"
       "        rdtime  r4\n        addi    r4, r4, BMARGIN")], ("B12",)),
    ("replies_wait_for_bus_idle",
     [("u_gp:   lw      r2, [r0 + RTAIL]\n        lw      r3, [r0 + RHEAD]\n        beq     r2, r3, u_gr            ; nothing to send",
       "u_gp:   lw      r2, [r0 + JTAIL]\n        lw      r3, [r0 + JHEAD]\n        bne     r2, r3, u_gr\n"
       "        lw      r2, [r0 + RTAIL]\n        lw      r3, [r0 + RHEAD]\n        beq     r2, r3, u_gr            ; nothing to send")],
     ("B12",)),
    ("uart_waits_for_job_done",
     [("        sigset  SIG_JOB\n        b       u_main", "        sigset  SIG_JOB\n        waitsigc 0x04\n        b       u_main"),
      ("        sw      r1, [r0 + N_JOBS]\n        b       i_main", "        sw      r1, [r0 + N_JOBS]\n        sigset  0x04\n        b       i_main")],
     ("B12",)),
    # -- PINCFG clobbered: the UART thread sets "its" pin directions after every command
    ("uart_thread_issues_pincfg",
     [("        sigset  SIG_JOB\n        b       u_main", "        sigset  SIG_JOB\n        li      r1, 0\n        pincfg  r1\n        b       u_main")],
     ("B0", "B13")),
    # -- ring indices wrong
    ("job_slot_mask_thread1", [("i_job:  andi    r1, r1, NSLOTS-1", "i_job:  andi    r1, r1, 1")], ("B1",)),
    ("job_slot_mask_thread0", [("        andi    r2, r2, NSLOTS-1\n        slli    r2, r2, 6\n        addi    r2, r2, JOBQ",
                                "        andi    r2, r2, 1\n        slli    r2, r2, 6\n        addi    r2, r2, JOBQ")], ("B1",)),
    ("reply_mask_thread1", [("        andi    r4, r2, REPQ_MASK\n        addi    r4, r4, REPQ\n        sb", "        andi    r4, r2, 127\n        addi    r4, r4, REPQ\n        sb")],
     ("B1",)),
    ("reply_mask_thread0", [("        andi    r3, r2, REPQ_MASK", "        andi    r3, r2, 127")], ("B1",)),
    ("reply_ring_full_unchecked", [("        bz      r4, i_post", "        nop")], ("B2b",)),
    ("job_published_at_header",
     [("        sw      r3, [r2]                ; header word (not yet published)",
       "        sw      r3, [r2]\n        lw      r4, [r0 + JHEAD]\n        addi    r4, r4, 1\n        sw      r4, [r0 + JHEAD]\n        sigset  SIG_JOB"),
      ("u_pub:  lw      r2, [r0 + JHEAD]        ; publish: the slot is complete\n        addi    r2, r2, 1\n        sw      r2, [r0 + JHEAD]\n        sigset  SIG_JOB\n        b       u_main",
       "u_pub:  b       u_main")], ("B0",)),
    ("slot_never_freed", [("        sw      r1, [r0 + JTAIL]        ; slot free", "        nop")], ("B1",)),
    ("wakeup_never_signalled", [("        sigset  SIG_JOB\n        b       u_main", "        b       u_main")], ("B0",)),
    ("thread1_starts_before_mailboxes", [("        waitsigc SIG_READY              ; thread 0 has initialised the mailboxes", "        nop")], ("B10",)),
    # -- flow control
    ("in_flight_limit_missing", [("        bz      r3, u_drop", "        nop")], ("B7",)),
    ("dropped_command_published", [("u_ske:  bz      r5, u_main              ; r5 = 0: a dropped command, nothing to publish", "u_ske:  nop")], ("B7",)),
    ("dropped_write_data_kept",
     [("        add     r2, r2, r3\n        sw      r2, [r0 + U_SKIP]\n        sw      r0, [r0 + U_STORE]", "        mov     r2, r3\n        sw      r2, [r0 + U_SKIP]\n        sw      r0, [r0 + U_STORE]")],
     ("B7w",)),
    ("n_limit_61", [(".equ MAXN, 60", ".equ MAXN, 61")], ("B5",)),
    ("idle_timeout_never", [(".equ U_IDLE_TMO, 100000", ".equ U_IDLE_TMO, 1000000000")], ("B6",)),
    ("stop_bit_unchecked", [("        bbc     r1, 9, u_gbad           ; stop bit must be 1", "        nop")], ("B6",)),
    ("start_bit_unchecked", [("        bbs     r1, 0, u_gbad           ; start bit must be 0", "        nop")], ("B6",)),
    ("abort_resumes_at_once",
     [("u_flush:\n        srli    r2, r1, 8               ; r1 = what cut the command, then each byte swallowed\n        xori    r2, r2, 1\n"
       "        bz      r2, u_main              ; 0x100: the line has been quiet for 2 ms, the next byte is a CMD\n"
       "        call    u_getbt                 ; a bad byte cut it: the rest of the command is still coming, swallow it until 2 ms of silence\n"
       "        b       u_flush\n", "        b       u_main\n")], ("B6",)),
    ("data_byte_error_ignored",
     [("        call    u_getbt\n        srli    r2, r1, 8\n        bnz     r2, u_abort\n        sb      r1, [r5]", "        call    u_getbt\n        sb      r1, [r5]")],
     ("B6",)),
    # -- the UART
    ("rx_sample_point_early", [(".equ HALF_BIT, 217", ".equ HALF_BIT, 150")], ("B8",)),
    ("start_watcher_armed_late",
     [("        watch   UART_RXP, W_FALL        ; the start-bit watcher: armed first (a start bit 2 clocks later is latched), then re-armed after every byte, never in between\n", ""),
      ("        sstart  1, r2\n        sigset  SIG_READY", "        sstart  1, r2\n        watch   UART_RXP, W_FALL\n        sigset  SIG_READY")], ("B17",)),
    ("job_start_late", [("i_job:  andi    r1, r1, NSLOTS-1", "i_job:  " + "nop\n        " * 20 + "andi    r1, r1, NSLOTS-1")], ("B15",)),
    ("tx_hold_unchecked", [("        bbs     r4, SS_HOLDFULL, u_gr   ; both SER1 words busy: next time round", "        nop")], ("B1",)),
    ("header_path_too_slow", [("u_cdone:\n", "u_cdone:\n" + "        nop\n" * 150)], ("B0",)),
    ("rate_flag_ignored", [("        bfe     r2, r1, 15, 1           ; 1 = 400 kHz", "        li      r2, 0")], ("B1",)),
    ("deadline_not_wrap_safe",
     [("        rdtime  r4\n        sub     r4, r4, r6\n        bge     r4, r0, u_gt            ; deadline reached",
       "        rdtime  r4\n        bgeu    r4, r6, u_gt")], ("B11",)),
    # -- the I2C engine
    ("read_pad_missing", [("        bbc     r1, 25, i_st_post       ; write: no data bytes", "        b       i_st_post")], ("B3",)),
    ("stop_missing_after_address_nack",
     [("i_nack_addr:\n        call    i_stop\n", "i_nack_addr:\n")], ("B3",)),
    ("no_stop_ignored", [("        bbs     r1, 26, i_hold          ; no-STOP command: leave the bus held", "        nop")], ("B4",)),
    ("held_flag_never_set", [("i_hold: sw      r5, [r0 + I_HELD]", "i_hold: sw      r0, [r0 + I_HELD]")], ("B4",)),
    ("rstart_uses_new_qd_only",
     [("        bgeu    r1, r5, i_rs_qd\n        mov     r1, r5                  ; r1 = max(held QD, this command's QD)\n",
       "        mov     r1, r5\n")], ("B4b", "B4d")),
    # the repeated START across a rate change: tSU;STA = max(HH) + 3, tHD;STA = 2 max(QD), the held rate remembered (B4d)
    ("rstart_hd_sta_from_new_qd",
     [("        add     r3, r3, r1\n        add     r3, r3, r1              ; tHD;STA = 2 max(QD)\n",
       "        add     r3, r3, r5\n        add     r3, r3, r5              ; tHD;STA = 2 max(QD)\n")], ("B4d",)),
    ("rstart_hd_sta_one_qd", [("        add     r3, r3, r1\n        add     r3, r3, r1              ; tHD;STA = 2 max(QD)\n",
                               "        add     r3, r3, r1              ; tHD;STA = 2 max(QD)\n")], ("B4d",)),
    ("rstart_su_sta_from_new_hh", [("        add     r3, r4, r2              ; tSU;STA = max(HH) + 3\n",
                                    "        add     r3, r4, r6              ; tSU;STA = max(HH) + 3\n")], ("B4d",)),
    ("rstart_su_sta_one_clock_long", [("        add     r3, r4, r2              ; tSU;STA = max(HH) + 3\n",
                                       "        add     r3, r4, r2              ; tSU;STA = max(HH) + 3\n        addi    r3, r3, 1\n")], ("B4d",)),
    ("rstart_hh_max_is_min", [("        bgeu    r2, r6, i_rs_hh\n", "        bgeu    r6, r2, i_rs_hh\n")], ("B4d",)),
    ("rstart_qd_max_is_min", [("        bgeu    r1, r5, i_rs_qd\n", "        bgeu    r5, r1, i_rs_qd\n")], ("B4d",)),
    ("hold_hh_not_saved", [("        sw      r6, [r0 + I_HELDHH]     ; and its HH: the repeated START must meet it too\n",
                            "        sw      r0, [r0 + I_HELDHH]\n")], ("B4d",)),
    ("hold_saves_qd_as_hh", [("        sw      r6, [r0 + I_HELDHH]     ; and its HH: the repeated START must meet it too\n",
                              "        sw      r5, [r0 + I_HELDHH]\n")], ("B4d",)),
    ("rstart_reads_held_qd_as_hh", [("        lw      r2, [r0 + I_HELDHH]     ; HH of the rate the bus was held at\n",
                                     "        lw      r2, [r0 + I_HELD]\n")], ("B4d",)),
    ("second_hold_keeps_first_rate",
     [("i_hold: sw      r5, [r0 + I_HELD]       ; nonzero = held: the QD of the rate that holds it\n"
       "        sw      r6, [r0 + I_HELDHH]     ; and its HH: the repeated START must meet it too\n",
       "i_hold: lw      r2, [r0 + I_HELD]\n        bnz     r2, i_ok                ; already held: keep the first rate\n"
       "        sw      r5, [r0 + I_HELD]\n        sw      r6, [r0 + I_HELDHH]\n")], ("B4d",)),
    ("bus_free_time_short", [(".equ TBUF, 250", ".equ TBUF, 70"), (".equ MARGIN, 100", ".equ MARGIN, 60")], ("B4c",)),
    ("bus_free_time_240", [(".equ TBUF, 250", ".equ TBUF, 240")], ("B4c",)),         # still over the Sm minimum of 235, under the published 250
    ("fm_low_short", [("        .word   35 | (52 << 8)", "        .word   31 | (52 << 8)")], ("B1",)),
    ("sm_preset_wrong", [("        .word   125 | (250 << 8)", "        .word   100 | (250 << 8)")], ("B1",)),
    ("read_ack_inverted", [("        bbc     r1, 16, i_rb_nack", "        bbs     r1, 16, i_rb_nack")], ("B0",)),
    ("timeout_short", [(".equ TMO, 50000", ".equ TMO, 500")], ("B9",)),
    ("timeout_never", [(".equ TMO, 50000", ".equ TMO, 5000000")], ("B9",)),
    ("no_resync_after_post",
     [("        call    i_resync                ; (the previous post may have blocked with SCL low)", "        nop")], ("B2b",)),
]
assert len({m[0] for m in MUTANTS}) == len(MUTANTS)

# text the FIRST problem of a mutant's (first) designated check must contain, where the reason matters
KILL_MSG = {"i2c_bytes_wait_for_uart_idle": "SCL edges during a TX frame",     # only this one reaches the concurrency thresholds
            "replies_wait_for_bus_idle": "replies", "uart_waits_for_job_done": "replies"}

KILLERS = dict(CHECKS)


def mutant_row(name):
    return next(m for m in MUTANTS if m[0] == name)


def mutated(name):
    return mutant_words(mutant_row(name)[1])


def _problems(check, w):
    """The problems of a check on (mutated) firmware; a check that raises counts as a problem (the mutant broke an invariant)."""
    try:
        return check(w)
    except (AssertionError, TimeoutError) as e:     # the check's assertion, or the rig's own no-completion error; anything else propagates
        return [f"check raised {e!r}"]


def test_bp14_every_mutant_builds_and_differs():
    base = words()
    seen = set()
    for name, edits, _ in MUTANTS:
        w = mutated(name)
        assert w != base and w not in seen, name
        seen.add(w)


def test_bp14_designated_killers_exist():
    designated = {k for _, _, ks in MUTANTS for k in ks}
    assert designated <= set(KILLERS)


@pytest.mark.parametrize("name", [m[0] for m in MUTANTS])
def test_bp14_mutant_is_killed(name):
    row = mutant_row(name)
    w = mutated(name)
    for killer in row[2]:
        probs = _problems(KILLERS[killer], w)
        print(f"BP14 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"
        if name in KILL_MSG:
            assert KILL_MSG[name] in probs[0], f"{name} died of {probs[0][:100]!r}, not of {KILL_MSG[name]!r}"


# ---------------------------------------------------------------------------------------------------------------------
# Slow sweeps (BS01-BS04): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.parametrize("lo", range(400, 472, 6), ids=lambda v: f"{v}-{v + 5}")
@pytest.mark.parametrize("gap", [0, 434], ids=["gapless", "one-bit-gap"])
def test_bs01_baud_sweep(gap, lo):
    """The receiver's window for every whole number of clocks per host bit from 400 to 471 (nominal 434.03), in chunks of six: one
    contiguous window, gapless frames 413 .. 458 clocks (the next start bit follows the stop bit at once, which limits the fast side),
    frames with a one-bit gap after every byte 410 .. 458."""
    win = RX_OK if gap == 0 else RX_GAP_OK
    res = {n: rx_trial(words(), n, gap=gap) for n in range(lo, lo + 6)}
    print(f"BS01 gap {gap}: received {[n for n, v in res.items() if v]}")
    assert res == {n: win[0] <= n <= win[1] for n in res}, (win, res)


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["write", "read"])
@pytest.mark.parametrize("lo", range(0, 434, 62), ids=lambda v: f"phase{v}")
def test_bs06_every_phase(kind, lo):
    """The phases of the host's command against the bridge's free-running TX grid, 62 of the 434 per case: the I2C START 49 / 50
    (write) or 143 / 144 (read) clocks after the last stop bit at 115200 and the echo inside its published range."""
    for ph in range(lo, min(lo + 62, 434)):
        r = lat_run(words(), kind, phase=ph)
        a, e = r["start"] - r["end"], r["echo"] - r["end"]
        assert a in START_AFTER_STOP[kind, BAUD] and ECHO_RANGE[kind][0] <= e <= ECHO_RANGE[kind][1], (kind, ph, a, e)


def random_groups(seed):
    """Groups of 1-3 commands (sent back to back, then the host waits for the replies) with random rates, targets, lengths,
    no-STOP pairs, NACKed addresses and rejected commands."""
    rnd = random.Random(seed)
    groups = []
    for _ in range(rnd.randint(5, 8)):
        g = []
        for _ in range(rnd.randint(1, 3)):
            addr = A if rnd.random() < 0.8 else 0x33
            fast = rnd.random() < 0.5
            kind = rnd.choice("wwwrrrhpx")
            if kind == "w":
                g.append(cmd_write(addr, bytes(rnd.randrange(256) for _ in range(rnd.randint(1, 12))), fast=fast))
            elif kind == "r":
                g.append(cmd_read(addr, rnd.choice([1, 2, 3, 8, 16, 30]), fast=fast))
            elif kind == "h":
                g.append(cmd_write(addr, bytes([rnd.randrange(256)]), fast=fast, hold=True))
                g.append(cmd_read(addr, rnd.randint(1, 6), fast=rnd.random() < 0.5))
            elif kind == "p":
                g.append(cmd_write(addr, [], fast=fast))
            else:
                g.append(rnd.choice([bytes([0x58, addr, 0]), bytes([0x52, addr, 0]), bytes([0x52, addr, 61]), bytes([0x4A, 1, 0])]))
        groups.append(g[:4])
    return groups


def run_groups(w, groups, seed, jitter=0):
    s = Session(words=w)
    rig = s.rig
    rnd = random.Random(seed * 7 + 1)
    random.seed(seed)                                  # UartDriver's jitter draws from the global generator
    allc = [c for g in groups for c in g]

    async def main():
        for g in groups:
            base = len(rig.tx_bytes())
            await rig.host.send(b"".join(g), jitter=jitter)
            await rig.wait_reply_bytes(base + sum(reply_length(c) for c in g), limit=1_500_000)
            await idle(rig.bus, rnd.choice([0, 500, 6000, 20000]))
        await idle(rig.bus, 14_000)
    s.run(main(), maxc=40_000_000)
    return s, allc


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(10))
def test_bs02_random_streams(seed):
    """Seeded random command streams (host jitter on half of them): replies and registers exact against RegRef, UM10204 at every
    command's rate, TX grid, LATE clear, FIFOs untouched, every job counted, nothing dropped."""
    groups = random_groups(seed)
    s, cmds = run_groups(words(), groups, seed, jitter=12 if seed % 2 else 0)
    exp, ref = expect(cmds)
    r = Run(s, s.rig.tx_bytes(), True)
    assert r.got == exp, (r.got.hex(), exp.hex())
    assert s.slave.registers == ref.regs
    probs = common_problems(r, f"BS02/{seed}", rates_of(cmds), jobs=len(cmds))
    assert probs == [], probs


@pytest.mark.slow
@pytest.mark.parametrize("n", [1, 2, 3, 4, 7, 8, 9, 15, 16, 17, 31, 32, 33, 48, 59, 60])
def test_bs03_length_sweep(n):
    """Writes of n bytes (pointer included) and reads of n bytes at both rates: exact, the pad minima as published."""
    rnd = random.Random(n)
    data = bytes(rnd.randrange(256) for _ in range(n))
    fast = bool(n & 1)                                  # the first trio at one rate, the second at the other
    cmds = [cmd_write(A, bytes([0x90]) + data[1:], fast=fast), cmd_write(A, [0x90], fast=fast), cmd_read(A, n, fast=fast),
            cmd_write(A, bytes([0x10]) + data[1:], fast=not fast), cmd_write(A, [0x10], fast=not fast), cmd_read(A, n, fast=not fast)]
    r = run_cmds(words(), cmds)
    exp, ref = expect(cmds)
    assert r.complete and r.got == exp
    assert r.s.slave.registers == ref.regs
    probs = common_problems(r, f"BS03/{n}", rates_of(cmds), jobs=6)
    pm = r.s.timing.pad_minima(rates_of(cmds))
    assert probs == [] and pm == PRESET_MIN, (probs, pm)


def bs07_run(w, a, b, d):
    """A held 8 / 30-byte read at rate row `a`, then (`d` clocks after the host's last byte of it) a 2-byte write at `b`: the second command
    reaches the bridge while the first is still on the bus (d small), around the moment it ends, or long after (the bus held, idle)."""
    ra, rb = XB_ROWS[a], XB_ROWS[b]
    cmds = [cmd_read(A, XB_LONG[a], hold=True, fast=ra[0]), cmd_write(A, [0x20, 1], fast=rb[0])]
    s = Session(words=w)
    rig = s.rig
    errs = []
    I2cRateAwareMonitor(s.jb, [ra[1], rb[1]], errs, ALL)
    end1 = []

    async def main():
        await rig.host.send(cmds[0])
        end1.append(rig.bus.cycle)
        await idle(rig.bus, d)
        await rig.host.send(cmds[1])
        await rig.wait_reply_bytes(sum(reply_length(c) for c in cmds), limit=1_000_000)
        await idle(rig.bus, 14_000)
    s.run(main(), maxc=6_000_000)
    return s, cmds, errs, end1[0]


@pytest.mark.slow
@pytest.mark.parametrize("pair", XB_PAIRS, ids=lambda p: f"{p[0]}-{p[1]}")
def test_bs07_the_next_command_arriving_around_the_end_of_the_held_one(pair):
    """When the next command reaches the bridge decides the SCL low phase before the repeated START (its minimum while the command is queued
    behind the held transaction, growing clock for clock once the bus sits idle and held) but not tSU;STA and tHD;STA.  The second
    command's arrival is swept (every 35 clocks) from before the end of the first to about 500 clocks after it, the end found by a calibration
    run (the second command long after).  At every arrival tSU;STA = max(HH) + 3 and tHD;STA = 2 max(QD) exactly, the low phase is
    >= the stricter minimum, the replies are exact and the rate-aware monitor is clean."""
    a, b = pair
    ra, rb = XB_ROWS[a], XB_ROWS[b]
    w = words()
    s, cmds, errs, end1 = bs07_run(w, a, b, 45_000)
    tr = s.rig.bus.trace
    done = [f for f, r in scl_lows(tr) if r < i2c_starts(tr)[1]][-1]                   # the last SCL fall of the held command
    knee = done - end1 - len(cmds[1]) * 10 * BAUD                                      # the second command's last stop bit at that moment
    lows = []
    for delta in range(-100, 521, 35):
        s, cmds, errs, _ = bs07_run(w, a, b, int(knee + delta))
        tag = f"BS07 {a}->{b} delta {delta}"
        exp, ref = expect(cmds)
        r = Run(s, s.rig.tx_bytes(), True)
        assert r.got == exp, (tag, r.got.hex(), exp.hex())
        assert common_problems(r, tag, rates_of(cmds), jobs=2) == [] and errs == [], (tag, errs[:1])
        tr = s.rig.bus.trace
        assert len(i2c_starts(tr)) == 2, tag
        assert xb_sr(tag, tr, 1, ra, rb) == [], xb_sr(tag, tr, 1, ra, rb)
        lows.append(low_before_start(tr, 1))
    print(f"BS07 {a}->{b}: SCL low before the repeated START over the sweep {lows}")
    assert min(lows) < 700 and max(lows) >= min(lows) + 100, lows       # the sweep did cross from queued to idle


@pytest.mark.slow
@pytest.mark.parametrize("name", [m[0] for m in MUTANTS])
def test_bs04_kill_matrix(name):
    """Every mutant against every check (prints the row): killed by at least its designated checks."""
    row = mutant_row(name)
    w = mutated(name)
    killed = []
    for k, chk in KILLERS.items():
        if k != "B14" and _problems(chk, w):             # (B14 pads the real source with NOPs: it ignores the firmware it is given)
            killed.append(k)
    print(f"BS04 {name}: killed by {killed}")
    assert set(row[2]) <= set(killed), (name, killed)


@pytest.mark.slow
def test_bs05_whole_eeprom():
    """The whole 256-byte EEPROM programmed over the UART, page by page (eight bytes each, the first page's last byte wrapping
    inside its page) with an address probe behind every page write, then read back in five reads via repeated STARTs, at both rates;
    replies, array and tokens equal the Eeprom24C02 oracle (given the bus cycles for the write-cycle window); the pad minima hold."""
    twr = 20_000
    rnd = random.Random(2)
    cmds = []
    for page in range(32):
        cmds.append(cmd_write(A, bytes([page * 8]) + bytes(rnd.randrange(256) for _ in range(8)), fast=bool(page & 1)))
        cmds.append(cmd_write(A, [], fast=bool(page & 1)))
    for k in range(5):
        cmds.append(cmd_write(A, [k * 52], hold=True, fast=bool(k & 1)))
        cmds.append(cmd_read(A, 52 if k < 4 else 48, fast=bool(k & 1)))
    s = Session(words=words(), kind="eeprom", target=file_words(str(TARGET_FW)), twr=twr)
    rig = s.rig

    async def main():
        for i in range(0, len(cmds), 4):                  # at most four commands in flight
            grp = cmds[i:i + 4]
            base = len(rig.tx_bytes())
            await rig.host.send(b"".join(grp))
            await rig.wait_reply_bytes(base + sum(reply_length(c) for c in grp), limit=1_500_000)
        await idle(rig.bus, 20_000)
    s.run(main(), maxc=60_000_000)
    exp, ora = eeprom_expect(cmds, rig.bus.trace, twr)
    got = rig.tx_bytes()
    assert got == exp, (got.hex(), exp.hex())
    assert bytes(rig.mb.mem[0x400:0x500]) == bytes(ora.mem)
    assert rig.b_tokens == ora.tokens
    r = Run(s, got, True)
    assert common_problems(r, "BS05", rates_of(cmds), jobs=len(cmds)) == []
    assert s.timing.pad_minima(rates_of(cmds)) == PRESET_MIN
    print(f"BS05: {len(cmds)} commands, {got.count(bytes([0x57, ST_ANACK]))} address NACKs while a write cycle ran")
