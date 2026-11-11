"""ISS-level proof of the I2C controller fw/examples/i2c_master.s: 100 kHz, 400 kHz or 1 MHz (or a custom timing word) per
descriptor, UM10204 Rev 7 Table 11 timing at the pad (asymmetric low / high: 400 kHz = 70 / 55 clocks), repeated START (NOSTOP
flag), clock stretching with a 1 ms timeout, ACK / NACK with the unsent data drained, a LATE status bit, wrap-safe cursor
re-sync.  The firmware runs on tools.tempo.iss.Machine -- unmodified, through the public surface only (rig: i2c_iss_rig.py)
-- against the independent peers of tempo_tb.models.i2c: I2cSlaveModel(timing=...) (register model + UM10204 timing
monitor) and I2cScriptedSlave (NACK injection, stretching).  The descriptor protocol and the rate table are in the header
of the firmware.  test/system/test_fw_i2c.py repeats the contract numbers on the RTL.

Time is in cycles of the 50 MHz clock.  The pad timing of the presets (min low / high / period): Sm 250 / 253 / 503, Fm
70 / 55 / 125 (exactly 400.0 kHz), Fm+ 28 / 22 / 50.  The v1 controller (100 kHz only, STOP-terminated descriptors) is kept
as tests/data/i2c_master_v1.s: its descriptors keep their meaning AND their wire timing in the new firmware (MP12), and its
defects are pinned on the old file (MS03).

P* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):
  MP01 three rates, write 4 + repeated-START read 3: data, 3 STARTs + 2 STOPs, the Sm / Fm / Fm+ monitor (all rules) clean,
       LATE-free, minimum SCL period 503 / 125 / 50       MP02 the v1 descriptor sequence incl. wrong address and halt 0
  MP03 data-NACK and address-NACK drains, the next descriptor runs   MP04 custom timing word; a held bus is released
  MP05 stretching on every bit (300) and ACK clocks (900) at all rates; more than 1 ms -> halt 2, no status word
  MP06 slow host (POP blocks mid-write) keeps the set-up   MP07 C2H stall (PUSH blocks) is clean
  MP08 an impossible custom rate is reported as status bit 9   MP09 queued descriptors keep tBUF
  MP10 chip to chip with the target firmware   MP11 TIME wrap   MP12 wire compatibility with v1
  MP13 mutants of the firmware (22) must all be killed by their designated checks
  MS01 chip-to-chip custom-word sweep   MS02 50 seeded random descriptor streams   MS03 the v1 defects, pinned and fixed
  MS04 the full kill matrix
  XR  rate changes between descriptors, judged by tempo_tb.models.i2c.I2cRateAwareMonitor (every segment by the mode it runs
      in, the stricter of the two modes at a boundary: tBUF after a STOP; tLOW before, tSU;STA and tHD;STA of a repeated START):
  XR00 the monitor on synthetic waveforms   XR01 every ordered pair of Sm / Fm / Fm+ / custom word, 4 kinds (write -> STOP ->
       read, address NACK -> write, held write -> Sr -> read, held read -> Sr -> write): data, LATE, monitor, bus free time,
       low phase, tSU;STA and tHD;STA against the UM10204 minimum and the design value   XR02 slow host between the descriptors
  XR03 the bus free time is exact when the descriptor is queued   XR04 a sequence at one rate puts the identical edges on the pad
       as the frozen firmware of 80204d4 (tests/data/i2c_master_v2.s), except the host-latency gaps (STOP -> START, the low phase
       of a repeated START: longer by at most 8 clocks), and its first START comes as many clocks after the first descriptor
       XR13 the frozen 80204d4 firmware fails both defect checks; 11 mutants of the two fixes and of the power-on value are all
       killed

Run: pytest test/tempo_tb/tests/test_i2c_master_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import functools
import pathlib
import random

import pytest

from i2c_iss_rig import (A, ALL, FM, FMP, MASTER_FW, NOPER, SCL, SDA, SM, TARGET_FW, V1_FW, Rig, c2c_run, desc, feed,
                         file_words, go, idle_cycles, mbench, text_words, wait_tokens)
from tempo_tb.models.eeprom24 import Eeprom24C02
from tempo_tb.models.i2c import I2cRateAwareMonitor, I2cScriptedSlave, I2cSlaveModel, I2cTiming, I2cTimingMonitor

RATES = [(0, SM, "100k"), (1, FM, "400k"), (2, FMP, "1M")]
WANT_PERIOD = {0: 503, 1: 125, 2: 50}


def master_words():
    return file_words(str(MASTER_FW))


def target_words():
    return file_words(str(TARGET_FW))


def v1_words():
    return file_words(str(V1_FW))


# ---------------------------------------------------------------------------------------------------------------------
# Checks.  Each takes assembled controller firmware words and returns a list of problems (empty: it holds).  The mutant
# tests run the same checks on mutated firmware.
# ---------------------------------------------------------------------------------------------------------------------

def M1_rates(words, rates=(0, 1, 2)):
    out = []
    for rate, spec, _ in RATES:
        if rate not in rates:
            continue
        rig, sl, mon, errs = mbench(words, spec)

        async def body():
            await feed(rig, [desc(A, 4, rate=rate), 0x10, 0xAA, 0xBB, 0xCC])
            await wait_tokens(rig, 1)
            await feed(rig, [desc(A, 1, rate=rate, nostop=True), 0x10, desc(A, 3, read=True, rate=rate)])
            await wait_tokens(rig, 1 + 1 + 3 + 1)
            await idle_cycles(rig, 600)
        if not go(rig, body):
            out.append(f"M1 rate {rate}: hang")
            continue
        if rig.tokens != [0, 0, 0xAA, 0xBB, 0xCC, 0] or sl.registers[0x10:0x13] != bytearray([0xAA, 0xBB, 0xCC]):
            out.append(f"M1 rate {rate}: tokens {[hex(t) for t in rig.tokens]}")
        if errs:
            out.append(f"M1 rate {rate}: monitor {errs[0]}")
        if rig.m.threads[0].late:
            out.append(f"M1 rate {rate}: LATE")
        if mon.seen["period"][0] != WANT_PERIOD[rate]:
            out.append(f"M1 rate {rate}: SCL period {mon.seen['period'][0]} != {WANT_PERIOD[rate]}")
        st = [e["event"] for e in sl.log]
        if st.count("start") != 3 or st.count("stop") != 2:
            out.append(f"M1 rate {rate}: conditions {st}")
    return out


def v1_body(rig, pre=0, full=False):
    """The first version's descriptors, exactly: write 3 bytes, write the pointer, read 2 -- after `pre` idle clocks; with
    `full` also a wrong address and halt 0."""
    async def body():
        await idle_cycles(rig, pre)
        await feed(rig, [desc(A, 3), 0x10, 0xAA, 0xBB])
        await wait_tokens(rig, 1)
        await feed(rig, [desc(A, 1), 0x10])
        await wait_tokens(rig, 2)
        await feed(rig, [desc(A, 2, read=True)])
        await wait_tokens(rig, 5)
        if full:
            await feed(rig, [desc(0x51, 1), 0x00])
            await wait_tokens(rig, 6)
            await feed(rig, [0xFFFFFFFF])
            await idle_cycles(rig, 3000)
        else:
            await idle_cycles(rig, 2000)
    return body


def M2_compat(words):
    rig, sl, mon, errs = mbench(words, SM)
    if not go(rig, v1_body(rig, full=True)):
        return ["M2 hang"]
    out = []
    if rig.tokens != [0, 0, 0xAA, 0xBB, 0, 0x100]:
        out.append(f"M2 tokens {[hex(t) for t in rig.tokens]}")
    if errs:
        out.append(f"M2 monitor {errs[0]}")
    if not (rig.m.halted(0) and rig.m.haltcode(0) == 0):
        out.append("M2 no halt 0")
    return out


def M3_nack(words):
    out = []
    rig, sl, mon, errs = mbench(words, FM, "script", dict(acks=[True, False, True, True]))

    async def body():
        await feed(rig, [desc(A, 5, rate=1), 1, 2, 3, 4, 5])
        await wait_tokens(rig, 1)
        await idle_cycles(rig, 3000)
        await feed(rig, [desc(A, 1, rate=1), 0x77])
        await wait_tokens(rig, 2)
        await idle_cycles(rig, 2000)
    if not go(rig, body):
        return ["M3 hang"]
    starts = sum(1 for e in sl.events if e[0] == "start")
    if rig.tokens[:2] != [0x101, 0] or starts != 2:
        out.append(f"M3 data NACK drain: tokens {[hex(t) for t in rig.tokens]} starts {starts}")
    rig, sl, mon, errs = mbench(words, FM)

    async def body2():
        await feed(rig, [desc(0x33, 3, rate=1), 1, 2, 3, desc(A, 1, rate=1), 0x40])
        await wait_tokens(rig, 2)
        await idle_cycles(rig, 500)
    if not go(rig, body2):
        return out + ["M3 hang (address NACK)"]
    if rig.tokens[:2] != [0x100, 0]:
        out.append(f"M3 address NACK drain: {[hex(t) for t in rig.tokens]}")
    return out


def M4_custom_hold(words):
    out = []
    rig, sl, mon, errs = mbench(words, FM, "script", check=("glitch",))

    async def body():
        await feed(rig, [desc(A, 2, rate=3), 20 | (40 << 8), 0x30, 0x31])
        await wait_tokens(rig, 1)
        await idle_cycles(rig, 500)
    if not go(rig, body):
        return ["M4 hang"]
    if rig.tokens != [0] or mon.seen["low"][0] != 40 or mon.seen["high"][0] != 43 or sl.received != [0x30, 0x31]:
        out.append(f"M4 custom word: tokens {rig.tokens} low {mon.seen['low'][0]} high {mon.seen['high'][0]} "
                   f"rx {sl.received}")
    rig, sl, mon, errs = mbench(words, FM)

    async def body2():
        await feed(rig, [desc(A, 1, rate=1, nostop=True), 0x20])
        await wait_tokens(rig, 1)
        await idle_cycles(rig, 200)
        await feed(rig, [0xFFFFFFFF])
        await idle_cycles(rig, 1500)
    if not go(rig, body2):
        return out + ["M4 hang (hold)"]
    if not (rig.m.halted(0) and rig.m.haltcode(0) == 0 and sum(1 for e in sl.log if e["event"] == "stop") == 1):
        out.append("M4 held bus: no STOP before halt")
    return out


def M5_stretch(words, rates=(0, 1, 2), timeout=True):
    """Stretching on every bit (300) and on the ACK clocks (900), then forever (halt 2).  The loops are bounded at a few
    times the longest good run, so a firmware that gives up (a short timeout) is found quickly."""
    out = []
    for rate, spec, name in RATES:
        if rate not in rates:
            continue
        for stretch in ({"bit": 300}, {"ack": 900, "addr_ack": 900}):
            rig, sl, mon, errs = mbench(words, spec, "script", dict(stretch=stretch, read_data=(0xC6, 0x39)), check=NOPER)

            async def body():
                await feed(rig, [desc(A, 3, rate=rate, nostop=True), 0x11, 0x22, 0x33, desc(A, 2, read=True, rate=rate)])
                await wait_tokens(rig, 4, limit=250_000)
                await idle_cycles(rig, 300)
            if not go(rig, body, 600_000):
                out.append(f"M5 stretch {stretch} @{name}: hang")
                continue
            if rig.tokens != [0, 0xC6, 0x39, 0] or sl.received != [0x11, 0x22, 0x33] or errs:
                out.append(f"M5 stretch {stretch} @{name}: tokens {[hex(t) for t in rig.tokens]} rx {sl.received} "
                           f"{errs[:1]}")
    if timeout:
        rig, sl, mon, errs = mbench(words, FM, "script", dict(stretch={"ack": 70000}), check=("glitch",))

        async def body3():
            await feed(rig, [desc(A, 1, rate=1), 0x11])
            for _ in range(200000):
                await rig.bus.wait_cycle()
                if rig.m.halted(0):
                    break
            await idle_cycles(rig, 100)
        go(rig, body3, 600_000)
        if not (rig.m.halted(0) and rig.m.haltcode(0) == 2 and rig.tokens == []):
            out.append(f"M5 stretch beyond 1 ms: halted={rig.m.halted(0)} code={rig.m.haltcode(0)} tokens={rig.tokens}")
    return out


def M6_slowhost(words):
    out = []
    for name, spec, rate, gap in (("Sm", SM, 0, 20000), ("Fm", FM, 1, 6000)):
        rig, sl, mon, errs = mbench(words, spec)

        async def body():
            await feed(rig, [desc(A, 4, rate=rate), 0x10, 0xAA, 0x55, 0xC3], gap=gap)
            await wait_tokens(rig, 1)
            await idle_cycles(rig, 500)
        if not go(rig, body, 8_000_000):
            out.append(f"M6 slow host {name}: hang")
            continue
        if sl.registers[0x10:0x13] != bytearray([0xAA, 0x55, 0xC3]) or errs or rig.m.threads[0].late:
            out.append(f"M6 slow host {name}: {errs[:1]} late={rig.m.threads[0].late}")
    return out


def M7_c2hstall(words):
    """C2H is not drained: PUSH blocks inside a 12-byte read; the clock must stay clean and the data exact."""
    out = []
    for name, spec, rate in (("Sm", SM, 0), ("Fm", FM, 1)):
        rig = Rig(words, boot=100, drain=False)
        sl = I2cSlaveModel(rig.jbus().view("slave"), SCL, SDA, A, registers=bytearray(range(256)), timing=spec,
                           timing_check=ALL)
        rig.add(sl.run())
        got = []

        async def body():
            await feed(rig, [desc(A, 1, rate=rate), 0x10])
            while len(got) < 1:
                w = rig.m.pop()
                if w is not None:
                    got.append(w)
                await rig.bus.wait_cycle()
            await feed(rig, [desc(A, 12, read=True, rate=rate)])
            await idle_cycles(rig, 30000)
            while len(got) < 14:
                w = rig.m.pop()
                if w is not None:
                    got.append(w)
                await idle_cycles(rig, 4000)
        if not go(rig, body, 8_000_000):
            out.append(f"M7 C2H stall {name}: hang")
            continue
        if got[1:13] != list(range(0x10, 0x1C)) or got[13] != 0 or sl.errors:
            out.append(f"M7 C2H stall {name}: {got[1:]} {sl.errors[:1]}")
    return out


def M8_late(words):
    """A rate the thread cannot keep (QD 2, HH 3) must be REPORTED: status bit 9."""
    rig, sl, mon, errs = mbench(words, FM, "script", check=("glitch",))

    async def body():
        await feed(rig, [desc(A, 2, rate=3), 2 | (3 << 8), 0x30, 0x31])
        await wait_tokens(rig, 1)
        await idle_cycles(rig, 500)
    if not go(rig, body):
        return ["M8 hang"]
    if not (rig.tokens and rig.tokens[0] & 0x200):
        return [f"M8 impossible rate not reported: {[hex(t) for t in rig.tokens]}"]
    return []


def M9_back_to_back(words):
    """Descriptors queued behind each other: STOP -> START must keep tBUF (Sm 235, Fm 65) and the set-up / hold times."""
    out = []
    for name, spec, rate in (("Fm", FM, 1), ("Sm", SM, 0)):
        rig, sl, mon, errs = mbench(words, spec, check=NOPER)

        async def body():
            await feed(rig, [desc(A, 2, rate=rate), 0x10, 0x11, desc(A, 2, rate=rate), 0x12, 0x13,
                             desc(A, 1, rate=rate), 0x14, desc(A, 1, rate=rate), 0x15])
            await wait_tokens(rig, 4)
            await idle_cycles(rig, 500)
        if not go(rig, body):
            out.append(f"M9 {name}: hang")
            continue
        if errs:
            out.append(f"M9 {name}: monitor {errs[0]}")
        if "buf" not in mon.seen:
            out.append(f"M9 {name}: no tBUF measured")
        elif mon.seen["buf"][0] < spec.t_buf:
            out.append(f"M9 {name}: tBUF {mon.seen['buf']}")
    return out


def M10_c2c(words, target, rate=1):
    """Chip to chip: this controller firmware (machine A) against the target firmware (machine B) on a shared open-drain bus:
    a page write (wraps inside its page), a pointer write + repeated START + 8-byte read; the array must equal the oracle."""
    d = [desc(A, 7, rate=rate), 0x06, 1, 2, 3, 4, 5, 6, desc(A, 1, rate=rate, nostop=True), 0x04,
         desc(A, 8, read=True, rate=rate)]
    try:
        ma, mb, bus, a_out, b_out = c2c_run(words, target, d, 1 + 1 + 8 + 1, tail=0, maxc=800_000)
    except TimeoutError as e:
        return [f"M10 chip to chip @rate {rate}: hang {e}"]
    ora = Eeprom24C02(A)
    ora.run([("w", A, [0x06, 1, 2, 3, 4, 5, 6])])
    w = ora.run([("w", A, [0x04]), ("r", A, 8)])
    if a_out != [0, 0] + w[1]["data"] + [0] or bytes(mb.mem[0x400:0x500]) != bytes(ora.mem):
        return [f"M10 chip to chip @rate {rate}: {[hex(x) for x in a_out]}"]
    return []


def J2_wrap_master(words):
    """Boot just before TIME = 2^31 (and 2^32), idle 8000 clocks (the cursor goes stale across the boundary), then the v1
    descriptor sequence at 100 kHz.  Data, status, monitor (Sm, all rules) and LATE must be clean."""
    out = []
    for off in (2**31 - 3000, 2**32 - 3000):
        rig, sl, mon, errs = mbench(words, SM, time0=off)
        ok = go(rig, v1_body(rig, pre=8000))
        tag = f"J2 TIME0 {off:#x}"
        if not ok:
            out.append(f"{tag}: hang, tokens {[hex(t) for t in rig.tokens]}")
            continue
        if rig.tokens != [0, 0, 0xAA, 0xBB, 0]:
            out.append(f"{tag}: tokens {[hex(t) for t in rig.tokens]}")
        if errs:
            out.append(f"{tag}: monitor {len(errs)} errors, first {errs[0]}")
        if rig.m.threads[0].late:
            out.append(f"{tag}: LATE")
    return out


def v1_edges(words, descs, ntok):
    """The pad edge list (cycle relative to the START's SDA fall, pad, level) of descriptor words, and the tokens."""
    rig, sl, mon, errs = mbench(words, SM)

    async def body():
        await feed(rig, descs)
        await wait_tokens(rig, ntok)
        await idle_cycles(rig, 1500)
    go(rig, body)
    tr = rig.bus.trace
    t0 = next(c for c, n, v in tr if n == "SDA" and v == 0)
    return [(c - t0, n, v) for c, n, v in tr if c >= t0], list(rig.tokens)


WIRE_CASES = [("write 3", [desc(A, 3), 0x10, 0xAA, 0x5B], 1, 102), ("address NACK", [desc(0x51, 1), 0x00], 1, 30)]


# ---------------------------------------------------------------------------------------------------------------------
# Mutants: the firmware text with one defect, built in-process; each must be killed by its designated checks
# ---------------------------------------------------------------------------------------------------------------------

def _mutate(path, edits):
    """The source with each (find, replace) applied; a find text must occur exactly once."""
    text = path.read_text()
    for find, rep in edits:
        assert text.count(find) == 1, f"find text matches {text.count(find)}x: {find!r}"
        text = text.replace(find, rep)
    return text


# name, [(find, replace), ...], designated killer checks (all of them must fail)
MASTER_MUTANTS = [
    ("read_guard_removed",
     [('        waitt   r4, 0                  ; the previous fall has happened: WAITP below is a LEVEL wait and must not see the old high', '        nop')],
     ("M2", "M7")),
    ("no_resync_after_pop",
     [('        call    resync                 ; ... so the cursor is brought up to date before the byte starts', '        nop')],
     ("M6",)),
    ("no_data_nack_drain", [('nk_drain:\n        bz      r2, status', 'nk_drain:\n        b       status')], ("M3",)),
    ("repeated_start_never", [('        bz      r2, m_fresh', '        b       m_fresh')], ("M1",)),
    ("nostop_ignored", [('        bbs     r1, 17, f_hold', '        nop')], ("M1",)),
    ("halt_without_stop",
     [('        call    i2c_stop               ; a held bus is released with a STOP before halting', '        nop')], ("M4",)),
    ("fm_low_short", [('        .word   35 | (52 << 8)', '        .word   31 | (52 << 8)')], ("M1",)),
    ("fm_high_short", [('        .word   35 | (52 << 8)', '        .word   35 | (25 << 8)')], ("M1",)),
    ("rate_code_ignored", [('        bfe     r2, r1, 18, 2          ; rate', '        li      r2, 0')], ("M1",)),
    ("custom_word_not_popped",
     [('        pop     r2                     ; custom timing word', '        li      r2, 20 | (40 << 8)')], ("M4",)),
    ("tbuf_short",
     [('        add     r3, r3, r5\n        add     r3, r3, r5             ; bus free time before the next START (>= tLOW)',
       '        add     r3, r3, r5             ; bus free time before the next START (>= tLOW)')],
     ("M9",)),
    ("read_ack_inverted", [('        bbc     r1, 16, rb_nack', '        bbs     r1, 16, rb_nack')], ("M1",)),
    ("late_not_reported", [('        slli    r1, r1, 7', '        slli    r1, r1, 0')], ("M8",)),
    ("stretch_timeout_off",
     [('        bto     stretch_err\n        add     r3, r4, r6\n        clrpt   r3, SCL_M              ; queued BEFORE',
       '        add     r3, r4, r6\n        clrpt   r3, SCL_M              ; queued BEFORE')],
     ("M5",)),
    ("tmo_short", [('.equ TMO, 50000                        ; 1 ms clock-stretch timeout', '.equ TMO, 500')], ("M5",)),
    ("hd_sta_short",
     [('i2c_start:\n'
       '        clrpt   r3, SDA_M              ; SDA falls while SCL high\n'
       '        add     r3, r3, r5\n'
       '        add     r3, r3, r5             ; tHD;STA = 2QD',
       'i2c_start:\n        clrpt   r3, SDA_M              ; SDA falls while SCL high\n        add     r3, r3, r5             ; tHD;STA = 2QD')],
     ("M1", "M2")),
    ("su_sto_zero",
     [('        add     r3, r4, r6             ; tSU;STO = HH + 3\n        setpt   r3, SDA_M              ; SDA rises while SCL high = STOP',
       '        mov     r3, r4\n        setpt   r3, SDA_M              ; SDA rises while SCL high = STOP')],
     ("M1", "M2")),
    ("sm_preset_wrong", [('RATES:  .word   125 | (250 << 8)', 'RATES:  .word   100 | (250 << 8)')], ("M2", "M1")),
    ("status_late_bit_dropped",
     [('        andi    r1, r1, 4\n        slli    r1, r1, 7', '        andi    r1, r1, 0\n        slli    r1, r1, 7')], ("M8",)),
    ("held_flag_never_set",
     [('f_hold: li      r1, 1\n        sw      r1, [r0 + HELD]', 'f_hold: li      r1, 0\n        sw      r1, [r0 + HELD]')],
     ("M1",)),
    # the cursor re-sync is a wrap-safe unsigned compare of 0 <= cursor - target < 2^20; a signed compare of absolute
    # times breaks when an idle gap straddles TIME = 2^31 (J2 only)
    ("resync_signed_compare",
     [('rs_cmp: sub     r2, r3, r4\n        srli    r2, r2, 20             ; 0 <= cursor - target < 2^20: still ahead\n        bz      r2, rs_ok',
       'rs_cmp: bge     r3, r4, rs_ok')],
     ("J2",)),
    ("resync_start_skipped",
     [('        call    resync_start           ; (never moves', '        nop                            ; (never moves')], ("J2", "M2")),
]
# Equivalent, so NOT a row: `sda_stays_low_after_read` (drop `setpt r3, SDA_M ; release SDA after the ACK clock`).  The release
# is repeated at the same cursor by the next byte's first bit, so only an SCL-low gap between the ACK clock and the next
# byte could tell the difference, and the controller never leaves one.

KILLERS = {
    "M1": M1_rates,
    "M2": M2_compat,
    "M3": M3_nack,
    "M4": M4_custom_hold,
    "M5": M5_stretch,
    "M6": M6_slowhost,
    "M7": M7_c2hstall,
    "M8": M8_late,
    "M9": M9_back_to_back,
    "J2": J2_wrap_master,
}
MATRIX_ONLY = {"M10": lambda w: M10_c2c(w, target_words())}
MATRIX = {**KILLERS, **MATRIX_ONLY}


def mutant_words(name):
    row = next(m for m in MASTER_MUTANTS if m[0] == name)
    return text_words(_mutate(MASTER_FW, row[1]))


def _problems(check, words):
    """The problems of a check on (mutated) firmware; a check that raises counts as a problem (the mutant broke an invariant)."""
    try:
        return check(words)
    except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
        return [f"check raised {e!r}"]


# ---------------------------------------------------------------------------------------------------------------------
# Per-push rows
# ---------------------------------------------------------------------------------------------------------------------

def test_firmware_image_is_220_instructions_and_3_preset_words():
    """892 bytes: 220 instruction words and the three rate-preset words (the v1 firmware was 143 words, 572 bytes; the controller
    before the rate-change fixes XR was 202 + 3 = 205 words, 820 bytes: data/i2c_master_v2.s)."""
    assert len(master_words()) == 223 and len(v1_words()) == 143 and len(v2_words()) == 205


@pytest.mark.parametrize("rate", [0, 1, 2], ids=["100k", "400k", "1M"])
def test_mp01_three_rates_write_then_repeated_start_read(rate):
    assert M1_rates(master_words(), (rate,)) == []


def test_mp02_the_v1_descriptor_sequence_incl_wrong_address_and_halt_0():
    assert M2_compat(master_words()) == []


def test_mp03_data_nack_and_address_nack_drain_the_unsent_words():
    assert M3_nack(master_words()) == []


def test_mp04_custom_timing_word_and_a_held_bus_released_by_a_stop_before_halt():
    assert M4_custom_hold(master_words()) == []


@pytest.mark.parametrize("rate", [0, 1, 2], ids=["100k", "400k", "1M"])
def test_mp05_clock_stretching_on_every_bit_and_ack_clock(rate):
    assert M5_stretch(master_words(), (rate,), timeout=False) == []


def test_mp05_a_stretch_beyond_1_ms_halts_2_with_no_status_word():
    assert M5_stretch(master_words(), (), timeout=True) == []


def test_mp06_a_slow_host_blocking_pop_keeps_the_data_setup():
    assert M6_slowhost(master_words()) == []


def test_mp07_a_stalled_c2h_push_keeps_the_clock_clean():
    assert M7_c2hstall(master_words()) == []


def test_mp08_an_impossible_custom_rate_is_reported_as_status_bit_9():
    assert M8_late(master_words()) == []


def test_mp09_queued_descriptors_keep_tbuf_at_sm_and_fm():
    assert M9_back_to_back(master_words()) == []


@pytest.mark.parametrize("rate", [1, 0], ids=["400k", "100k"])
def test_mp10_chip_to_chip_with_the_target_firmware(rate):
    assert M10_c2c(master_words(), target_words(), rate) == []


def test_mp11_time_wrap_with_a_stale_cursor():
    assert J2_wrap_master(master_words()) == []


@pytest.mark.parametrize("label,descs,ntok,edges", WIRE_CASES, ids=[c[0] for c in WIRE_CASES])
def test_mp12_v1_descriptors_have_identical_pad_edges(label, descs, ntok, edges):
    """Backward compatibility at the wire, not only in the C2H words: the same v1 descriptor gives the same pad edge list
    (relative to the START's SDA fall) on the replaced firmware and on the new one."""
    e1, t1 = v1_edges(v1_words(), descs, ntok)
    e2, t2 = v1_edges(master_words(), descs, ntok)
    assert len(e1) == edges and len(e2) == edges, (len(e1), len(e2))
    assert e1 == e2 and t1 == t2


# -- MP13: mutants ------------------------------------------------------------------------------------------------------

def test_mp13_every_mutant_builds_and_differs():
    base = master_words()
    seen = set()
    for name, *_ in MASTER_MUTANTS:
        w = mutant_words(name)
        assert w != base and w not in seen, name
        seen.add(w)
    assert len(MASTER_MUTANTS) == 22 and len({m[0] for m in MASTER_MUTANTS}) == 22


def test_mp13_unmutated_passes_every_killer():
    designated = {k for _, _, ks in MASTER_MUTANTS for k in ks}
    assert designated <= set(KILLERS)
    for name in sorted(designated):
        assert KILLERS[name](master_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in MASTER_MUTANTS])
def test_mp13_mutant_is_killed(name):
    row = next(m for m in MASTER_MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = _problems(KILLERS[killer], words)
        print(f"MP13 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------------------------------------------------
# Rate changes between descriptors (XR*): a STOP, or a held bus, with the NEXT descriptor at another rate
# ---------------------------------------------------------------------------------------------------------------------
# I2cRateAwareMonitor judges every bus segment against the UM10204 mode it runs in, and what straddles a boundary against the
# STRICTER of the two modes: the bus free time (tBUF) after a STOP, and at a repeated START tLOW (the low phase before it),
# tSU;STA and tHD;STA.  The pairs are every ordered pair of Sm, Fm, Fm+ (the presets) and a custom word (QD 60, HH 70: low
# 120, high 73 clocks, Fm class).  The next descriptor is queued behind the first, so only the firmware's own bookkeeping
# (not a slow host) holds the START back.

XCU = 60 | (70 << 8)
# name, descriptor rate code, custom timing word, the UM10204 mode it runs in, QD, HH
XRATES = [("Sm", 0, None, SM, 125, 250), ("Fm", 1, None, FM, 35, 52), ("Fm+", 2, None, FMP, 14, 19),
          ("cu", 3, XCU, FM, 60, 70)]
XROW = {r[0]: r for r in XRATES}
XPAIRS = [(a[0], b[0]) for a in XRATES for b in XRATES]
XKINDS = ("stop", "nack", "sr_w", "sr_r")
V2_FW = pathlib.Path(__file__).resolve().parent / "data" / "i2c_master_v2.s"      # the controller of 80204d4, before XR


def v2_words():
    return file_words(str(V2_FW))


def _xd(r, n=0, read=False, nostop=False, addr=A):
    """The descriptor word at rate row `r` (plus its custom timing word)."""
    return [desc(addr, n, read=read, nostop=nostop, rate=r[1])] + ([r[2]] if r[2] is not None else [])


def x_job(kind, a, b):
    """(first descriptor's H2C words, second's, all C2H words, C2H words of the first) of a rate change from row a to row b:
         stop   write 2 bytes at a, STOP, read 1 byte at b                    (the bus free time after a STOP)
         nack   address NACK at a (its STOP follows the address), write 1 byte at b          (... after a NACK's STOP)
         sr_w   write 1 byte at a held (NOSTOP), repeated START, read 2 bytes at b       (the Sr after a held write)
         sr_r   read 2 bytes at a held (NOSTOP), repeated START, write 1 byte at b       (the Sr after a held read)"""
    if kind == "stop":
        return _xd(a, 2) + [0x10, 0xAA], _xd(b, 1, read=True), [0, 0xA5, 0], 1
    if kind == "nack":
        return _xd(a, 1, addr=0x33) + [0x00], _xd(b, 1) + [0x40], [0x100, 0], 1
    if kind == "sr_w":
        return _xd(a, 1, nostop=True) + [0x10], _xd(b, 2, read=True), [0, 0xA5, 0x5A, 0], 1
    return _xd(a, 2, read=True, nostop=True), _xd(b, 1) + [0x42], [0xA5, 0x5A, 0, 0], 3


class XRun:
    """What one rate-change run left: tokens, the monitor (rate-aware, errors in `errs`), the target, LATE."""


def xr_run(words, kind, a, b, time0=0, host_gap=0):
    """Run the scenario; `host_gap` clocks of idle bus after the first descriptor's result, before the second one is pushed
    (a slow host); 0: both are queued at once."""
    rig = Rig(words, boot=100, time0=time0)
    errs = []
    sl = I2cScriptedSlave(rig.jbus().view("slave"), SCL, SDA, A)
    mon = I2cRateAwareMonitor(rig.jbus(), [a[3], b[3]], errs, ALL)
    rig.add(sl.run())
    h1, h2, want, n1 = x_job(kind, a, b)

    async def body():
        if host_gap:
            await feed(rig, h1)
            await wait_tokens(rig, n1)
            await idle_cycles(rig, host_gap)
            await feed(rig, h2)
        else:
            await feed(rig, h1 + h2)
        await wait_tokens(rig, len(want))
        await idle_cycles(rig, 700)
    r = XRun()
    r.ok, r.rig, r.errs, r.mon, r.sl, r.want = go(rig, body), rig, errs, mon, sl, want
    r.tokens, r.late = list(rig.tokens), rig.m.threads[0].late
    return r


def xr_check(words, kind, a, b, time0=0, host_gap=0):
    """One rate change on the ISS; problems (empty: it holds).  Data, status and LATE exact; the rate-aware monitor clean; and
    the number that matters measured against the right minimum -- the bus free time (stop, nack) or the low phase, tSU;STA and
    tHD;STA of the repeated START (sr_*) -- against the stricter UM10204 minimum AND against the design value of the header:
    2 max(QD of the two rates) (tSU;STA max(HH) + 3)."""
    tag = f"XR {kind} {a[0]}->{b[0]}"
    r = xr_run(words, kind, a, b, time0, host_gap)
    if not r.ok:
        return [f"{tag}: hang, tokens {[hex(t) for t in r.tokens]}"]
    out = []
    if r.tokens != r.want:
        out.append(f"{tag}: tokens {[hex(t) for t in r.tokens]} != {[hex(t) for t in r.want]}")
    if r.late:
        out.append(f"{tag}: LATE")
    if r.errs:
        out.append(f"{tag}: monitor {len(r.errs)} errors, first {r.errs[0]}")
    want = "Sr" if kind.startswith("sr_") else "P"
    if [x[1] for x in r.mon.bounds] != [want]:
        return out + [f"{tag}: boundaries {r.mon.bounds}"]
    val = r.mon.bounds[0][2]
    qd2 = 2 * max(a[4], b[4])
    if want == "P":
        need = max(a[3].t_buf, b[3].t_buf)
        if val < need or val < qd2:
            out.append(f"{tag}: bus free time {val} clocks (UM10204 {need}, design {qd2})")
    else:
        need = max(a[3].t_low, b[3].t_low)
        su, hd = r.mon.seen["su_sta"][0], r.mon.seen["hd_sta:sr"][0]
        if val < need or val < qd2:
            out.append(f"{tag}: SCL low before the repeated START {val} clocks (UM10204 {need}, design {qd2})")
        if su < max(a[3].t_su_sta, b[3].t_su_sta) or su < max(a[5], b[5]) + 3:
            out.append(f"{tag}: tSU;STA {su} clocks (UM10204 {max(a[3].t_su_sta, b[3].t_su_sta)}, design {max(a[5], b[5]) + 3})")
        if hd < max(a[3].t_hd_sta, b[3].t_hd_sta) or hd < qd2:
            out.append(f"{tag}: tHD;STA {hd} clocks (UM10204 {max(a[3].t_hd_sta, b[3].t_hd_sta)}, design {qd2})")
    return out


def XR_pairs(words, kinds=XKINDS, pairs=XPAIRS, **kw):
    out = []
    for kind in kinds:
        for an, bn in pairs:
            out += xr_check(words, kind, XROW[an], XROW[bn], **kw)
    return out


# The designated killers of the XR mutants: the pairs where the fix matters (a slower next rate after a STOP; a different rate on
# either side of a held bus), every kind that reaches the code.
def XR_stop(words):
    return XR_pairs(words, ("stop", "nack"), [("Fm", "Sm"), ("Fm+", "Sm"), ("cu", "Sm"), ("Fm", "cu"), ("Fm+", "Fm")])


def XR_sr(words):
    return XR_pairs(words, ("sr_w", "sr_r"), [("Sm", "Fm"), ("Sm", "Fm+"), ("Fm", "Sm"), ("Fm", "Fm+"), ("cu", "Fm+")])


XR_KILLERS = {"XR_stop": XR_stop, "XR_sr": XR_sr}


@functools.lru_cache(maxsize=None)
def _first_lead_v2(rate):
    return x_edges(v2_words(), _xd(XRATES[rate], 1) + [0x10], 1)[2]


def XR_first(words):
    """A guard, not a defect killer (the frozen firmware passes it by construction): after power-on nothing has left the bus, so
    the first START comes as many clocks after the first descriptor as the frozen firmware's, at every rate.  A start value of
    the remembered rate (LQD) other than "no rate yet" (-1, all ones as an unsigned QD) makes bus_free wait for a STOP that never
    was: 2 QD of the new rate too long."""
    out = []
    for rate, r in enumerate(XRATES):
        lead = x_edges(words, _xd(r, 1) + [0x10], 1)[2]
        if lead != _first_lead_v2(rate):
            out.append(f"XR first START at rate {r[0]}: {lead} clocks after the descriptor, the frozen firmware's {_first_lead_v2(rate)}")
    return out


XR_GUARDS = {"XR_first": XR_first}
XR_CHECKS = {**XR_KILLERS, **XR_GUARDS}

# name, [(find, replace)], designated killers
XR_MUTANTS = [
    # defect 1: the bus free time of the rate that STOPped only (the firmware of 80204d4)
    ("xr_bus_free_old", [("        call    bus_free               ; a slower rate", "        nop                    ; a slower rate")],
     ("XR_stop",)),
    ("xr_bus_free_delta_once", [("        add     r3, r3, r2\n        add     r3, r3, r2             ; + 2 (QD new - QD old)",
                                 "        add     r3, r3, r2             ; + 2 (QD new - QD old)")], ("XR_stop",)),
    ("xr_bus_free_rate_not_saved", [("        sw      r5, [r0 + LQD]         ; the rate of this STOP, for bus_free",
                                     "        nop                            ; the rate of this STOP, for bus_free")], ("XR_stop",)),
    ("xr_bus_free_compare_inverted", [("        bgeu    r2, r5, bf_ok", "        bgeu    r5, r2, bf_ok")], ("XR_stop",)),
    # defect 2: the repeated START from the new rate only
    ("xr_sr_low_from_new_qd",
     [("rs_hh:  add     r3, r3, r1\n        setpt   r3, SDA_M              ; SDA high while SCL low\n        add     r3, r3, r1\n",
       "rs_hh:  add     r3, r3, r5\n        setpt   r3, SDA_M              ; SDA high while SCL low\n        add     r3, r3, r5\n")],
     ("XR_sr",)),
    ("xr_sr_hd_sta_from_new_qd",
     [("        add     r3, r3, r1\n        add     r3, r3, r1             ; tHD;STA = 2 max(QD)",
       "        add     r3, r3, r5\n        add     r3, r3, r5             ; tHD;STA = 2 max(QD)")], ("XR_sr",)),
    ("xr_sr_su_sta_from_new_hh", [("        add     r3, r4, r2             ; tSU;STA = max(HH) + 3",
                                   "        add     r3, r4, r6             ; tSU;STA = max(HH) + 3")], ("XR_sr",)),
    ("xr_sr_max_is_min", [("        bgeu    r1, r5, rs_qd", "        bgeu    r5, r1, rs_qd")], ("XR_sr",)),
    ("xr_sr_held_qd_not_saved", [("        sw      r5, [r0 + LQD]         ; the rate that holds the bus",
                                  "        sw      r0, [r0 + LQD]         ; the rate that holds the bus")], ("XR_sr",)),
    ("xr_sr_held_hh_not_saved", [("        sw      r6, [r0 + LHH]", "        sw      r0, [r0 + LHH]")], ("XR_sr",)),
    # the power-on value of the remembered rate: "no rate has left the bus" (-1) and not 0, which delays the first START by 2 QD
    ("xr_lqd_starts_at_zero", [("        li      r1, -1\n        sw      r1, [r0 + LQD]", "        li      r1, 0\n        sw      r1, [r0 + LQD]")],
     ("XR_first",)),
]


def xr_mutant_words(name):
    row = next(m for m in XR_MUTANTS if m[0] == name)
    return text_words(_mutate(MASTER_FW, row[1]))


# -- XR tests -------------------------------------------------------------------------------------------------------------

def _synth(mon, edges, end):
    """Feed a synthetic waveform to a monitor: edges = [(cycle, "SCL"|"SDA", level)]; both lines start high."""
    state = {"SCL": 1, "SDA": 1}
    by = {}
    for c, n, v in edges:
        by.setdefault(c, []).append((n, v))
    for c in range(end):
        for n, v in by.get(c, ()):
            state[n] = v
        mon.sample(c, state["SCL"], state["SDA"])


def _segment(t0, hd, low, su_sto=None, *, stop=False):
    """START at t0, SCL falls `hd` later, one clock (low, then rise) and either a STOP `su_sto` after the rise or nothing."""
    e = [(t0, "SDA", 0), (t0 + hd, "SCL", 0), (t0 + hd + low, "SCL", 1)]
    if stop:
        e.append((t0 + hd + low + su_sto, "SDA", 1))
    return e


def test_xr00_the_rate_aware_monitor_takes_the_stricter_rate_at_a_boundary_and_each_rate_elsewhere():
    """The monitor itself, on synthetic waveforms (no firmware): a repeated START between two rates is judged on the low phase
    before it, tSU;STA and tHD;STA by the stricter of the two modes (the low phase by the held one at its rise, by the new one at
    the START); a START after a STOP on tBUF by the stricter mode and on tHD;STA by the new mode only; a clean pair is clean; the
    plain I2cTimingMonitor, one mode for the whole bus, cannot tell the difference."""
    def run(specs, edges, end):
        errs = []
        m = I2cRateAwareMonitor(None, specs, errs, ALL)
        _synth(m, edges, end)
        return m, {(e.param, e.limit) for e in errs if hasattr(e, "param")}

    def sr(held, low, su, hd):
        """A segment at the held rate (hd0, low0, high0 clocks), then the repeated START: `low` clocks of SCL low, `su` clocks of
        SCL high before SDA falls, `hd` clocks of hold."""
        hd0, low0, high0 = held
        fall = 100 + hd0 + low0 + high0
        return ([(100, "SDA", 0), (100 + hd0, "SCL", 0), (100 + hd0 + low0, "SCL", 1), (fall, "SCL", 0),
                 (fall + low - 40, "SDA", 1), (fall + low, "SCL", 1), (fall + low + su, "SDA", 0), (fall + low + su + hd, "SCL", 0)],
                fall + low + su + hd + 50)
    SM_W, FM_W, FMP_W = (250, 250, 253), (70, 70, 55), (28, 28, 22)
    # -- Sm held -> Fm repeated START with Fm's numbers (low 195, tSU;STA 55, tHD;STA 70): legal at Fm, not for the held Sm
    e, end = sr(SM_W, 195, 55, 70)
    m, got = run([SM, FM], e, end)
    assert {("low", SM.t_low), ("su_sta", SM.t_su_sta), ("hd_sta:sr", SM.t_hd_sta)} <= got, got
    assert m.bounds == [(1, "Sr", 195)] and m.seen["su_sta"][0] == 55 and m.seen["hd_sta:sr"][0] == 70
    e, end = sr(SM_W, 250, 253, 250)
    m, got = run([SM, FM], e, end)
    assert got == set(), got
    # -- Fm held -> Sm repeated START with Fm's numbers: the held mode is happy, the NEW mode is not (low judged at the START)
    e, end = sr(FM_W, 100, 253, 250)
    m, got = run([FM, SM], e, end)
    assert got == {("low:sr", SM.t_low)}, got
    e, end = sr(FM_W, 100, 100, 100)
    m, got = run([FM, SM], e, end)
    assert {("low:sr", SM.t_low), ("su_sta", SM.t_su_sta), ("hd_sta:sr", SM.t_hd_sta)} <= got, got
    # -- Fm held -> Fm+ repeated START with the Fm+ preset's tSU;STA 22 and tHD;STA 28: Fm+-legal, below Fm's 30 / 30
    e, end = sr(FM_W, 70, 22, 28)
    m, got = run([FM, FMP], e, end)
    assert got == {("su_sta", FM.t_su_sta), ("hd_sta:sr", FM.t_hd_sta)}, got
    e, end = sr(FM_W, 70, 55, 70)
    m, got = run([FM, FMP], e, end)
    assert got == set(), got

    def stop_start(seg, gap, hd2):
        """A segment (hd, low, su_sto clocks) with a STOP su_sto after the clock's rise, a START `gap` later, SCL falling `hd2`
        after it."""
        hd, low, su_sto = seg
        e = _segment(100, hd, low, su_sto, stop=True)
        t_stop = 100 + hd + low + su_sto
        return e + [(t_stop + gap, "SDA", 0), (t_stop + gap + hd2, "SCL", 0)], t_stop + gap + hd2 + 50
    # -- STOP -> START: Fm then Sm 123 later (Sm's tBUF); Sm then Fm 100 later (the OLD mode is the stricter one); Fm, Fm 70 later
    e, end = stop_start((70, 70, 60), 123, 250)
    m, got = run([FM, SM], e, end)
    assert got == {("buf", SM.t_buf)} and m.bounds == [(1, "P", 123)], (got, m.bounds)
    e, end = stop_start((250, 250, 253), 100, 70)
    m, got = run([SM, FM], e, end)
    assert got == {("buf", SM.t_buf)}, got                  # and tHD;STA 70 after the STOP is judged by Fm only: not an error
    e, end = stop_start((70, 70, 60), 70, 70)
    m, got = run([FM, FM], e, end)
    assert got == set() and m.bounds == [(1, "P", 70)], (got, m.bounds)
    e, end = stop_start((70, 70, 60), 64, 70)
    m, got = run([FM, FM], e, end)
    assert got == {("buf", FM.t_buf)}, got
    # -- one Sm monitor over the Fm-legal repeated START, or one Fm monitor over the Sm one, passes what the rate-aware one flags
    plain = []
    e, end = sr(SM_W, 195, 55, 70)
    _synth(I2cTimingMonitor(None, FM, plain, ALL), e, end)
    assert not [x for x in plain if x.param != "period"], plain


@pytest.mark.parametrize("kind", XKINDS)
@pytest.mark.parametrize("pair", XPAIRS, ids=[f"{a}-{b}" for a, b in XPAIRS])
def test_xr01_every_ordered_pair_of_rates(kind, pair):
    """STOP -> START (stop, nack) and repeated START (sr_w, sr_r) between every ordered pair of Sm / Fm / Fm+ / custom: data,
    status and LATE exact, the rate-aware monitor clean, and the bus free time / low phase / tSU;STA / tHD;STA at the stricter
    of the two UM10204 minima and at the header's design value."""
    probs = xr_check(master_words(), kind, XROW[pair[0]], XROW[pair[1]])
    assert probs == [], probs


@pytest.mark.parametrize("kind,pair", [("stop", ("Fm", "Sm")), ("nack", ("Fm+", "Sm")), ("sr_w", ("Sm", "Fm")),
                                       ("sr_r", ("Sm", "Fm+")), ("sr_w", ("Fm", "Sm"))],
                         ids=lambda v: v if isinstance(v, str) else "-".join(v))
def test_xr02_a_slow_host_between_the_descriptors_changes_nothing_but_the_gap(kind, pair):
    """The second descriptor pushed 20000 clocks after the first one's result: the held bus waits (legal, SCL low), the idle bus
    waits; the rate-aware monitor is clean and the numbers are at least the minima."""
    probs = xr_check(master_words(), kind, XROW[pair[0]], XROW[pair[1]], host_gap=20000)
    assert probs == [], probs


def test_xr03_the_bus_free_time_is_what_the_design_says_for_a_queued_descriptor():
    """The numbers behind the header (STOP -> START with the next descriptor already queued): after Sm any next rate starts
    exactly 250 clocks (the old rate's 2QD; a faster next rate adds nothing, the cursor is what limits it); a custom word into
    itself 120 (2 QD, the code path is shorter than that); into Sm from a faster rate at least 2 max(QD) = 250."""
    def gap(a, b, kind="stop"):
        r = xr_run(master_words(), kind, XROW[a], XROW[b])
        assert r.ok and r.mon.bounds[0][1] == "P", (a, b)
        return r.mon.bounds[0][2]
    assert gap("Sm", "Sm") == gap("Sm", "Fm") == gap("Sm", "Fm+") == gap("Sm", "cu") == 250
    assert gap("cu", "cu") == 120                                   # 2 QD, the code path is shorter than that
    assert gap("Fm", "Sm") >= 250 and gap("Fm+", "Sm") >= 250 and gap("cu", "Sm") >= 250


@pytest.mark.parametrize("rate", [0, 1, 2, 3], ids=["Sm", "Fm", "Fm+", "cu"])
@pytest.mark.parametrize("seq", ["chain", "held", "nack"])
def test_xr04_a_sequence_at_one_rate_has_the_pad_edges_of_the_frozen_firmware(rate, seq):
    """Same rate, same pad: the fixed controller and the frozen one of 80204d4 put the SAME edge list on the pad, edge for edge
    (names, levels, and every interval) for a STOP chain, a held chain (write held, read held, write) and a NACK followed by a
    write -- except the two intervals that are set by the host's latency rather than by the schedule: the gap from a STOP to the
    next START and the low phase of a repeated START, which the extra bookkeeping instructions can only lengthen, by at most 8."""
    r = XRATES[rate]
    if seq == "chain":
        d = _xd(r, 2) + [0x10, 0xAA] + _xd(r, 1, read=True) + _xd(r, 1) + [0x20]
        want = [0, 0xA5, 0, 0]
    elif seq == "held":
        d = _xd(r, 1, nostop=True) + [0x10] + _xd(r, 2, read=True, nostop=True) + _xd(r, 1) + [0x30]
        want = [0, 0xA5, 0x5A, 0, 0]
    else:
        d = _xd(r, 1, addr=0x33) + [0x00] + _xd(r, 1) + [0x40]
        want = [0x100, 0]
    e_old, t_old, lead_old = x_edges(v2_words(), d, len(want))
    e_new, t_new, lead_new = x_edges(master_words(), d, len(want))
    assert t_old == t_new == want, (t_old, t_new)
    assert lead_old == lead_new, f"the first START comes {lead_new} clocks after the first descriptor, the frozen firmware's {lead_old}"
    assert [(n, v) for _, n, v, _ in e_old] == [(n, v) for _, n, v, _ in e_new]
    grew = 0
    for (d0, n, v, gap0), (d1, _, _, gap1) in zip(e_old, e_new):
        if gap0 or gap1:
            assert gap0 == gap1 and 0 <= d1 - d0 <= 8, (n, v, d0, d1)
            grew += d1 != d0
        else:
            assert d0 == d1, (n, v, d0, d1)
    print(f"XR04 rate {r[0]} {seq}: first START {lead_new} clocks after the descriptor (as before), {len(e_new)} edges identical "
          f"apart from {sum(1 for x in e_new if x[3])} gap intervals ({grew} grew)")


def x_edges(words, descs, ntok):
    """([(interval to the previous edge, "SCL"|"SDA", level, in_gap)] of the pad edges from the first START on, the C2H tokens,
    the lead: clocks from the first descriptor's push to the first START).  `in_gap` marks the intervals the host's latency
    sets: STOP -> START, and everything between the last SCL fall of a held transaction and the repeated START's SDA fall minus
    the START itself (the low phase before the Sr and its SDA release).  The lead is the one interval nothing else in the list
    carries (the list starts at the first START): it is where a wrong power-on value of the remembered rate (LQD) shows."""
    rig, sl, mon, errs = mbench(words, SM, "script", check=("glitch",))
    pushed = []

    async def body():
        pushed.append(rig.bus.cycle)
        await feed(rig, descs)
        await wait_tokens(rig, ntok)
        await idle_cycles(rig, 1500)
    assert go(rig, body)
    tr = rig.bus.trace
    t0 = next(c for c, n, v in tr if n == "SDA" and v == 0)
    tr = [(c, n, v) for c, n, v in tr if c >= t0]
    scl = sda = 1
    kinds = []                                           # "start" | "stop" | "" per edge
    for c, n, v in tr:
        k = ""
        if n == "SCL":
            scl = v
        else:
            if scl == 1 and v == 0:
                k = "start"
            elif scl == 1 and v == 1:
                k = "stop"
            sda = v
        kinds.append(k)
    out = []
    for i, (c, n, v) in enumerate(tr):
        gap = False
        if i and kinds[i] == "start" and kinds[i - 1] == "stop":
            gap = True                                   # STOP -> START
        # the low phase of a repeated START: edges between a SCL fall and the SCL rise that precedes an Sr's SDA fall
        if i >= 1 and n == "SCL" and v == 1 and i + 1 < len(tr) and kinds[i + 1] == "start" and kinds[i - 1] != "stop":
            gap = True                                   # SCL rise -> back to the (SDA rise or SCL fall) before it
        if i >= 2 and n == "SDA" and v == 1 and i + 2 < len(tr) and tr[i + 1][1] == "SCL" and tr[i + 1][2] == 1 \
                and kinds[i + 2] == "start" and kinds[i] != "stop":
            gap = True                                   # SCL fall -> the SDA release inside the low phase
        out.append((c - tr[i - 1][0] if i else 0, n, v, gap))
    return out, list(rig.tokens), t0 - pushed[0]


# -- XR13: mutants of the two fixes -------------------------------------------------------------------------------------------

def test_xr13_the_frozen_80204d4_firmware_fails_the_rate_change_checks():
    """The firmware before the fixes (data/i2c_master_v2.s) is killed by BOTH designated checks: a bus free time of 123 clocks for
    Fm -> Sm (Sm tBUF 235) and a repeated-START low phase of 128 / 195 clocks for a held Sm -> Fm (Sm tLOW 235)."""
    for name, killer in XR_KILLERS.items():
        probs = killer(v2_words())
        print(f"XR13 firmware of 80204d4: {name} -> {len(probs)} problems, first: {probs[0] if probs else None}")
        assert probs, name


def test_xr13_every_xr_mutant_builds_and_differs():
    base = master_words()
    seen = set()
    for name, *_ in XR_MUTANTS:
        w = xr_mutant_words(name)
        assert w != base and w not in seen, name
        seen.add(w)
    assert len(XR_MUTANTS) == 11 and len({m[0] for m in XR_MUTANTS}) == 11


def test_xr13_unmutated_passes_every_xr_killer():
    for name, killer in XR_CHECKS.items():
        assert killer(master_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in XR_MUTANTS])
def test_xr13_mutant_is_killed(name):
    row = next(m for m in XR_MUTANTS if m[0] == name)
    words = xr_mutant_words(name)
    for killer in row[2]:
        probs = _problems(XR_CHECKS[killer], words)
        print(f"XR13 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------------------------------------------------
# Slow sweeps (MS01-MS04): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------------------------------------------------

# custom (QD, HH): SCL low 2 QD, high HH + 3.  The target is exact and LATE-free up to 820 kHz; at the 1 MHz preset (14, 19)
# the data is still exact but the target REPORTS the overrun (bit 10) in the token of the transaction that overran (the
# 8-byte read; the page write still fits).
MS01_EXACT = [(125, 250), (35, 52), (30, 45), (24, 34), (20, 30), (16, 26)]


def ms01_trial(qd, hh, b_delay):
    """A page write, a pointer write + repeated-START read of 8 and a status read, controller firmware <-> target firmware at
    a custom (QD, HH).  Returns (verdict, target tokens, oracle tokens, target LATE): the verdict is "exact" when the
    controller's words, the target's array and the controller's LATE all agree with the oracle."""
    tw = qd | (hh << 8)
    d = [desc(A, 7, rate=3), tw, 0x06, 1, 2, 3, 4, 5, 6, desc(A, 1, rate=3, nostop=True), tw, 0x04,
         desc(A, 8, read=True, rate=3), tw]
    try:
        ma, mb, bus, a_out, b_out = c2c_run(master_words(), target_words(), d, 11, b_delay=b_delay)
    except TimeoutError:
        return "hang", [], [], False
    ora = Eeprom24C02(A)
    ora.run([("w", A, [0x06, 1, 2, 3, 4, 5, 6])])
    w = ora.run([("w", A, [0x04]), ("r", A, 8)])
    exact = (a_out == [0, 0] + w[1]["data"] + [0] and bytes(mb.mem[0x400:0x500]) == bytes(ora.mem)
             and not ma.threads[0].late)
    return ("exact" if exact else "WRONG"), b_out, ora.tokens, bool(mb.threads[0].late)


@pytest.mark.slow
@pytest.mark.parametrize("b_delay", [0, 1, 2, 3])
@pytest.mark.parametrize("qd,hh", MS01_EXACT, ids=[f"qd{q}-hh{h}" for q, h in MS01_EXACT])
def test_ms01_chip_to_chip_exact_and_late_free(qd, hh, b_delay):
    verdict, b_out, want_tokens, b_late = ms01_trial(qd, hh, b_delay)
    print(f"MS01 QD {qd} HH {hh}: low {2 * qd} high {hh + 3} period {2 * qd + hh + 3} "
          f"({50000 / (2 * qd + hh + 3):.0f} kHz), target starts +{b_delay}: {verdict}")
    assert verdict == "exact" and not b_late and b_out == want_tokens, (verdict, b_out, want_tokens)


@pytest.mark.slow
@pytest.mark.parametrize("b_delay", [0, 1, 2, 3])
def test_ms01_chip_to_chip_at_1mhz_the_data_is_exact_and_the_target_reports_it(b_delay):
    """The 1 MHz preset timing (QD 14, HH 19) is beyond the target (Fm+ is not supported): the controller side and the array
    are exact, the target's tokens equal the oracle's apart from bit 10, and bit 10 (LATE) is set on the transaction that
    overran -- detected, not silently wrong.  (The page write still fits; the 8-byte read does not, at every start phase.)"""
    verdict, b_out, want_tokens, b_late = ms01_trial(14, 19, b_delay)
    print(f"MS01 QD 14 HH 19, target starts +{b_delay}: {verdict}, tokens {[hex(t) for t in b_out]}")
    assert verdict == "exact", verdict
    assert [t & ~0x400 for t in b_out] == want_tokens and any((t >> 10) & 1 for t in b_out), [hex(t) for t in b_out]


MS02_SEEDS = 50
MS02_CHECK = ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf", "glitch")      # every rate beats Fm+


def ms02_stream(seed):
    """6 random descriptors on a register-model slave: a write of n 1..6 bytes (the first is the register index), or a
    NOSTOP pointer write plus a read of n 1..6; each descriptor at its own random rate 0..2.  Returns (H2C words, the C2H
    words the register model predicts, the registers afterwards)."""
    rnd = random.Random(seed)
    regs = bytearray(range(256))
    words, want = [], []
    for _ in range(6):
        rate = rnd.randrange(3)
        n = rnd.randint(1, 6)
        if rnd.random() < 0.5:
            data = [rnd.randrange(256) for _ in range(n)]
            words += [desc(A, n, rate=rate)] + data
            for i, b in enumerate(data[1:]):
                regs[(data[0] + i) % 256] = b
            want.append(0)
        else:
            ptr = rnd.randrange(256)
            words += [desc(A, 1, nostop=True, rate=rate), ptr, desc(A, n, read=True, rate=rnd.randrange(3))]
            want += [0] + [regs[(ptr + i) % 256] for i in range(n)] + [0]
    return words, want, regs


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(5))
def test_ms02_random_descriptor_streams(chunk):
    for seed in range(chunk * 10, chunk * 10 + 10):
        words, want, regs = ms02_stream(seed)
        rig, sl, mon, errs = mbench(master_words(), I2cTiming.fmplus(), check=MS02_CHECK)

        async def body():
            await feed(rig, words)
            await wait_tokens(rig, len(want), limit=1_500_000)
            await idle_cycles(rig, 600)
        assert go(rig, body, 3_000_000), f"seed {seed}: hang, tokens {[hex(t) for t in rig.tokens]}"
        assert rig.tokens == want, (seed, [hex(t) for t in rig.tokens], [hex(t) for t in want])
        assert sl.registers == regs, seed
        assert errs == [], (seed, [str(e) for e in errs][:2])
        assert not rig.m.threads[0].late, seed


@pytest.mark.slow
def test_ms03_v1_defect_data_nack_leaves_a_phantom_descriptor():
    """V1-F1: the unsent data word of a NACKed write is taken for the next descriptor (0xAA = address 0x55: an address NACK)."""
    out = {}
    for label, words in (("v1", v1_words()), ("new", master_words())):
        rig, sl, mon, errs = mbench(words, SM, "script", dict(acks=[False]))

        async def body():
            await feed(rig, [desc(A, 2), 0x10, 0xAA, 0xFFFFFFFF])
            for _ in range(60000):
                await rig.bus.wait_cycle()
                if rig.m.halted(0):
                    break
            await idle_cycles(rig, 50)
        assert go(rig, body, 400_000), label
        out[label] = (list(rig.tokens), sum(1 for e in sl.events if e[0] == "start"), rig.m.haltcode(0))
    assert out["v1"][0] == [0x101, 0x100] and out["v1"][1] == 2, out["v1"]
    assert out["new"][0] == [0x101] and out["new"][1] == 1 and out["new"][2] == 0, out["new"]


@pytest.mark.slow
def test_ms03_v1_defect_a_blocked_pop_leaves_a_stale_cursor():
    """V1-F2: a POP that blocks 12000 clocks between data bytes leaves the cursor in the past: the next SDA edge lands 6
    clocks before the SCL rise (tSU;DAT 6, Sm needs 13) and LATE is set.  The new firmware re-syncs the cursor."""
    res = {}
    for label, words in (("v1", v1_words()), ("new", master_words())):
        rig, sl, mon, errs = mbench(words, SM)

        async def body():
            await feed(rig, [desc(A, 2), 0x10])
            await idle_cycles(rig, 12000)
            await feed(rig, [0x55])
            await wait_tokens(rig, 1)
            await idle_cycles(rig, 600)
        assert go(rig, body, 400_000), label
        res[label] = (mon.seen["su_dat"][0], [e for e in errs if getattr(e, "param", "") == "su_dat"], rig.tokens,
                      sl.registers[0x10:0x12])
    assert res["v1"][0] == 6 and res["v1"][1], res["v1"]
    assert res["new"][0] >= SM.t_su_dat and not res["new"][1], res["new"]
    assert res["v1"][2] == res["new"][2] == [0] and res["new"][3] == bytearray([0x55, 0x11])


@pytest.mark.slow
def test_ms03_v1_defect_read_bits_have_a_one_clock_scl_runt():
    """V1-F9 (J4): the v1 read path releases SCL while it is still high from the previous bit: 8 short SCL highs (1 clock) and
    24 Sm monitor errors in a 2-byte read, the data still correct.  The new firmware is clean."""
    res = {}
    for label, words in (("v1", v1_words()), ("new", master_words())):
        rig, sl, mon, errs = mbench(words, SM)
        assert go(rig, v1_body(rig)), label
        res[label] = (list(rig.tokens), [e for e in errs if getattr(e, "param", "") == "high"], len(errs), mon.seen["high"])
    assert res["v1"][0] == res["new"][0] == [0, 0, 0xAA, 0xBB, 0]
    assert len(res["v1"][1]) >= 8 and res["v1"][3][0] == 1, res["v1"]
    assert res["new"][1] == [] and res["new"][2] == 0, res["new"]


@pytest.mark.slow
@pytest.mark.parametrize("name", [m[0] for m in MASTER_MUTANTS])
def test_ms04_kill_matrix(name):
    """Every mutant against every check (prints the row): killed by at least its designated checks, and by something."""
    row = next(m for m in MASTER_MUTANTS if m[0] == name)
    words = mutant_words(name)
    killed_by = sorted(k for k, fn in MATRIX.items() if _problems(fn, words))
    print(f"MS04 {name:26s} killed by {killed_by}")
    assert killed_by, f"{name} survives every check"
    assert set(row[2]) <= set(killed_by), (name, row[2], killed_by)
