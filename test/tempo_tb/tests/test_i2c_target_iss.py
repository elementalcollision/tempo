"""ISS-level proof of the I2C target fw/examples/i2c_target.s: a 24C02-style 2 Kbit EEPROM (256 x 8 at byte 0x400, 8-byte
page write, word-address pointer, sequential and random read via repeated START, ACK polling with a host-set tWR, one C2H
token per transaction).  The firmware runs on tools.tempo.iss.Machine -- unmodified, through the public surface only, the
pattern of test_spi_target_iss.py (rig: i2c_iss_rig.py) -- against the independent controller model
tempo_tb.models.i2c.I2cMasterModel with its UM10204 Table 11 timing monitor, a foreign I2cSlaveModel on the same bus, and the
transaction-level oracle tempo_tb.models.eeprom24.Eeprom24C02 (bus results, array, pointer and tokens must equal the
oracle's).  test/system/test_fw_i2c.py repeats the contract numbers on the RTL; this module carries the sweeps.

Time is in cycles of the 50 MHz clock.  Fm minima: tLOW 65, tHIGH 30, tSU;STA = tHD;STA = tSU;STO 30, tBUF 65; Sm: 235 / 200 /
235 / 200 / 200 / 235.  The target never drives SCL.  Its SDA moves a constant 25 clocks (500 ns) after the pad SCL fall.

P* run on every push; S* only with --runslow (or TEMPO_RUN_SLOW=1, or the manual `tempo-slow` workflow):
  TP01 scenarios vs the oracle @400 and @100 (write + current read, random read via Sr, page wrap, read wrap 255 -> 0, wrong
       address, NACK midway)   TP02 six seeded random lists @400 with jitter and a random SDA position
  TP03 spec-minimum phases Fm 65/30 and Sm 235/200 x SDA early / mid / late   TP04 STOP after k data / address bits
  TP05 START after 1 / 3 / 7 bits   TP06 a foreign slave on the bus, and the target's state unchanged by it
  TP07 ACK polling, after a long idle, with the long busy path at the Fm minima (after START and after Sr)
  TP08 boot into a running bus; the false-START trap with a NACKing foreign slave
  TP09 timing contract over 4 phases x 2 jitter seeds x 2 rates   TP10 thread 1 beside the target
  TP11 a 3-clock SCL pulse is REPORTED in token bit 10   TP12 8 transactions back to back at the minima
  TP13 TIME wrap (2^31, 2^32)   TP14 master data set-up 1..5 / hold 1..2 clocks at the Fm minimum phases
  TP15 mutants of the firmware (28) must all be killed by their designated checks
  TS01 ceilings from both sides   TS02 200 + 200 random lists   TS03 the DLY sweep   TS04 the full kill matrix

Run: pytest test/tempo_tb/tests/test_i2c_target_iss.py -q [-s to see the numbers] [--runslow]
"""
from __future__ import annotations

import random

import pytest

from i2c_iss_rig import (A, FM, HANG, NOPER, SCL, SDA, SM, TARGET_FW, Rig, custom, file_words, merge_thread1,
                         run_target, summarize, target_sda_stats, text_words)
from tempo_tb.models.eeprom24 import Eeprom24C02
from tempo_tb.models.i2c import I2cMasterModel, I2cScriptedSlave

SPEC_BY_KHZ = {400: FM, 100: SM}


def target_words():
    return file_words(str(TARGET_FW))


# ---------------------------------------------------------------------------------------------------------------------
# Checks.  Each takes assembled firmware words and returns a list of problems (empty: it holds).  The mutant tests run
# the same checks on mutated firmware.
# ---------------------------------------------------------------------------------------------------------------------

def t_compare(words, ops, khz=400, twr=0, mm_kw=None, pre_mem=None, others=(), idle=50, label="", time0=0):
    """One transfer list on the firmware and on the 24C02 oracle: bus results, the array, the tokens, LATE and the monitor."""
    cfg = (A | (twr << 8),)
    try:
        rig, mm, res = run_target(words, ops, khz=khz, cfg=cfg, idle=idle, tail=400, mm_kw=mm_kw, maxc=900_000,
                                  mem={0x400 + i: v for i, v in (pre_mem or {}).items()}, others=others, time0=time0)
    except HANG as e:
        return [f"{label}: hang or crash ({type(e).__name__})"]
    ora = Eeprom24C02(A, twr=twr)
    for a, v in (pre_mem or {}).items():
        ora.mem[a] = v
    starts = [e["cycle"] for e in mm.log if e["event"] in ("start", "repeated_start")]
    stops = [e["cycle"] for e in mm.log if e["event"] == "stop"]
    # the oracle wants a START cycle per operation; an operation the bus never started (after a NACKed address, or a
    # START the firmware broke) gets 0, and `res != want` below reports it if the oracle expected the operation to run
    starts += [0] * (len(ops) - len(starts))
    want = ora.run(ops, cycles=starts + [stops[-1] if stops else 0])
    out = []
    if res != want:
        out.append(f"{label}: bus {res} != {want}")
    if bytes(rig.m.mem[0x400:0x500]) != bytes(ora.mem):
        out.append(f"{label}: array differs")
    if list(rig.tokens) != ora.tokens:
        out.append(f"{label}: tokens {[hex(t) for t in rig.tokens]} != {[hex(t) for t in ora.tokens]}")
    if rig.m.threads[0].late:
        out.append(f"{label}: LATE")
    if mm.errors:
        out.append(f"{label}: monitor {mm.errors[0]}")
    return out


SCEN = [
    ("write+cur read", [("w", A, [0x20, 0x77]), ("r", A, 1)]),
    ("random read Sr", [("w", A, [0x20, 0x11, 0x22, 0x33]), ("w", A, [0x20]), ("r", A, 3)]),
    ("page wrap", [("w", A, [0x06, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])]),
    ("read wrap 255->0", [("w", A, [0xFD]), ("r", A, 6)]),
    ("wrong address", [("w", 0x51, [1, 2]), ("w", A, [0x10, 0x5A])]),
    ("NACK midway", [("w", A, [0x10]), ("r", A, 2), ("r", A, 1)]),
]


def _op(results, i):
    """Result of operation `i`, or {} when the bus did not get that far (or the run gave no result at all).  A missing
    operation then compares unequal to whatever the check expects, so a fault that stops the bus early is rejected by
    the check itself and not by an IndexError (review R-27: a crash is not a kill)."""
    return results[i] if results is not None and 0 <= i < len(results) else {}


def T1_scenarios(words, khz=400):
    out = []
    pre = {0xFD: 1, 0xFE: 2, 0xFF: 3, 0: 4, 1: 5, 2: 6, 0x10: 1, 0x11: 2, 0x12: 3}
    for label, ops in SCEN:
        out += t_compare(words, ops, khz, pre_mem=pre, label=f"T1 {label} @{khz}")
    return out


def T2_random(words, khz=400, seeds=range(6)):
    out = []
    for seed in seeds:
        rnd = random.Random(seed)
        ops = []
        for _ in range(rnd.randint(1, 4)):
            addr = A if rnd.random() < 0.8 else rnd.choice([0x51, 0x4F, 0x30])
            if rnd.random() < 0.55:
                ops.append(("w", addr, [rnd.randrange(256)] + [rnd.randrange(256) for _ in range(rnd.randint(0, 11))]))
            else:
                ops.append(("r", addr, rnd.randint(1, 12)))
        kw = dict(jitter=rnd.randint(0, 4), seed=seed, sda_delay=rnd.randint(2, 38 if khz == 400 else 120))
        out += t_compare(words, ops, khz, mm_kw=kw, idle=40 + seed, label=f"T2 random seed {seed} @{khz}")
    return out


def T3_minima(words):
    """Fm (65/30) and Sm (235/200) minimum phases, the controller's SDA early / just inside tVD / as late as the set-up allows."""
    out = []
    ops = [("w", A, [0x10, 0xA1, 0xA2, 0xA3]), ("w", A, [0x10]), ("r", A, 3)]
    for name, spec, khz in (("Fm", FM, 400), ("Sm", SM, 100)):
        for sd in (1, spec.t_vd - 5, spec.t_low - spec.t_su_dat):
            kw = dict(low=spec.t_low, high=spec.t_high, sda_delay=sd, su_sta=spec.t_su_sta, hd_sta=spec.t_hd_sta,
                      su_sto=spec.t_su_sto, buf=spec.t_buf, check=NOPER)
            out += t_compare(words, ops, khz, mm_kw=kw, label=f"T3 {name} minima sda_delay {sd}")
    return out


def T4_midbyte_stop(words):
    out = []
    for k in range(8):
        async def body(mm, rig, k=k):
            await mm.start()
            a1 = await mm.write_byte((A << 1) | 0)
            a2 = await mm.write_byte(0x20)
            await mm.raw_bits([1, 0, 1, 1, 0, 1, 0, 1][:k])
            await mm.stop()
            r = await mm.transfer([("r", A, 2)])
            return a1, a2, r
        rig, mm, res = custom(words, body)
        if res is None:
            out.append(f"T4 STOP after {k} data bits: hang")
            continue
        a1, a2, r = res
        if not (a1 and a2 and rig.m.mem[0x420] == 0xFF and _op(r, 0).get("data") == [0xFF, 0xFF] and not mm.errors
                and list(rig.tokens) == [0x20, 0x222]):
            out.append(f"T4 STOP after {k} data bits: {a1, a2, r, [hex(t) for t in rig.tokens]}")
    for k in (1, 4, 7):
        async def body(mm, rig, k=k):
            await mm.start()
            await mm.raw_bits([0, 1, 0, 1, 0, 0, 0][:k])
            await mm.stop()
            return await mm.transfer([("w", A, [0x30, 0x66]), ("w", A, [0x30]), ("r", A, 1)])
        rig, mm, res = custom(words, body)
        if res is None or len(res) < 3 or not (res[2]["data"] == [0x66] and len(rig.tokens) == 1 and not mm.errors):
            out.append(f"T4 STOP after {k} address bits: {res}")
    return out


def T5_midbyte_start(words):
    out = []
    for k in (1, 3, 7):
        async def body(mm, rig, k=k):
            await mm.start()
            await mm.write_byte((A << 1) | 0)
            await mm.write_byte(0x40)
            await mm.raw_bits([1, 1, 0, 0, 1, 1, 0][:k])
            await mm.start()
            await mm.write_byte((A << 1) | 1)
            d = [await mm.read_byte(True), await mm.read_byte(False)]
            await mm.stop()
            return d
        rig, mm, res = custom(words, body)
        if res is None or not (res == [0xFF, 0xFF] and rig.m.mem[0x440] == 0xFF and not mm.errors):
            out.append(f"T5 START after {k} data bits: {res}")
    return out


FOREIGN_OPS = [("w", 0x30, [0x05, 0xC3, 0x3C]), ("r", 0x30, 3), ("w", 0x30, [0x05]), ("r", 0x30, 2),
               ("w", A, [0x14, 0x5A]), ("w", A, [0x14]), ("r", A, 1)]


def T6_foreign(words):
    """A real foreign slave at 0x30 ACKs its own traffic: the target ignores every byte and repeated START of it."""
    try:
        rig, mm, r = run_target(words, FOREIGN_OPS, khz=400, others=[(0x30, bytearray(16))], maxc=900_000)
    except HANG:
        return ["T6 foreign: hang"]
    if len(r) != len(FOREIGN_OPS):                      # the bus did not complete every operation: a detected fault
        return [f"T6 foreign traffic @400: {len(r)} of {len(FOREIGN_OPS)} operations completed: {r}"]
    if not (_op(r, 3).get("data") == [0xC3, 0x3C] and _op(r, 6).get("data") == [0x5A] and len(rig.tokens) == 1 and not mm.errors
            and not rig.m.threads[0].late):
        return [f"T6 foreign traffic @400: {r} tokens {[hex(t) for t in rig.tokens]} {mm.errors[:1]}"]
    return []


def T6b_foreign_state(words):
    """T6 plus the target's own state: with a foreign slave ACKing 0x30, the target's array and tokens must equal the 24C02
    oracle fed only the transactions addressed to 0x50 (a target that also selects itself for 0x30 stores its bytes)."""
    try:
        rig, mm, r = run_target(words, FOREIGN_OPS, khz=400, others=[(0x30, bytearray(16))], maxc=900_000)
    except HANG:
        return ["T6b hang"]
    ora = Eeprom24C02(A)
    ora.run([op for op in FOREIGN_OPS if op[1] == A])
    out = []
    if bytes(rig.m.mem[0x400:0x500]) != bytes(ora.mem):
        out.append("T6b array differs from the oracle")
    if list(rig.tokens) != ora.tokens:
        out.append(f"T6b tokens {[hex(t) for t in rig.tokens]} != {[hex(t) for t in ora.tokens]}")
    if len(r) != len(FOREIGN_OPS):                      # fewer results than operations is itself the failed check
        out.append(f"T6b {len(r)} of {len(FOREIGN_OPS)} operations completed: {r}")
    elif r[6].get("data") != [0x5A]:
        out.append(f"T6b read {r[6]}")
    return out


def T7_busy(words, time0=0, idle_first=0, label="T7"):
    """ACK polling: a write starts a tWR = 4000 clock write cycle; the address is NACKed inside it and ACKed after it.
    `idle_first` clocks of idle before the first write (a write cycle measured from TIME 0 instead of from the STOP is
    caught by a long one: T7b)."""
    TW = 4000

    async def body(mm, rig):
        if idle_first:
            await mm.idle(idle_first)
        r1 = await mm.transfer([("w", A, [0x50, 0xAB])])
        await mm.idle(100)
        r2 = await mm.transfer([("w", A, [0x50])])
        await mm.idle(TW + 2000)
        r3 = await mm.transfer([("w", A, [0x50]), ("r", A, 1)])
        return r1, r2, r3
    rig, mm, res = custom(words, body, twr=TW, time0=time0, maxc=1_500_000 if idle_first else 900_000)
    if res is None:
        return [f"{label} hang"]
    r1, r2, r3 = res
    if not (_op(r1, 0).get("acks") == [True, True] and _op(r2, 0).get("addr_ack") is False
            and _op(r3, 1).get("data") == [0xAB] and not mm.errors):
        return [f"{label} ACK polling: {r1} {r2} {r3}"]
    return []


def T7b_busy_late(words):
    return T7_busy(words, idle_first=20000, label="T7b")


def J7_busy_minima(words):
    """ACK polling with the long busy path (pending write cycle) taken at the Fm minimum phases, after a START and after a
    repeated START (a NACKed foreign address, then Sr to the busy device), and recovery after tWR."""
    TW = 6000
    kw = dict(low=FM.t_low, high=FM.t_high, su_sta=FM.t_su_sta, hd_sta=FM.t_hd_sta, su_sto=FM.t_su_sto, buf=FM.t_buf,
              check=NOPER)

    async def body(mm, rig):
        r1 = await mm.transfer([("w", A, [0x50, 0xAB, 0xCD])])
        r2 = await mm.transfer([("w", 0x31, []), ("w", A, [0x50])], on_addr_nack="continue")
        r3 = await mm.transfer([("w", A, [0x50])])
        await mm.idle(TW + 500)
        r4 = await mm.transfer([("w", 0x31, []), ("w", A, [0x50]), ("r", A, 2)], on_addr_nack="continue")
        return r1, r2, r3, r4
    rig, mm, res = custom(words, body, twr=TW, mm_kw=kw, maxc=2_000_000)
    if res is None:
        return ["J7 hang"]
    r1, r2, r3, r4 = res
    out = []
    if r1[0]["acks"] != [True, True, True]:
        out.append(f"J7 write {r1}")
    if _op(r2, 1).get("addr_ack") is not False or _op(r3, 0).get("addr_ack") is not False:
        out.append(f"J7 busy not NACKed: {r2} {r3}")
    if r4[2].get("data") != [0xAB, 0xCD]:
        out.append(f"J7 after tWR: {r4}")
    if mm.errors or rig.m.threads[0].late or any((t >> 10) & 1 for t in rig.tokens):
        out.append(f"J7 errors {mm.errors[:1]} late {rig.m.threads[0].late} tokens {[hex(t) for t in rig.tokens]}")
    return out


def T8_boot(words):
    """The target boots (boot=0) while a foreign transaction and ours are already on the bus."""
    async def body(mm, rig):
        return await mm.transfer([("w", 0x30, [1, 2]), ("w", A, [0x60, 0x99]), ("w", A, [0x60]), ("r", A, 1)])
    rig, mm, r = custom(words, body, boot=0, idle=2, others=[(0x30, None)])
    if _op(r, 3).get("data") != [0x99]:
        return [f"T8 boot into a running bus: {r}"]
    return []


def T8b_boot_nacking_bus(words):
    """A foreign slave NACKs every byte of 0xA5 on a bus that is already running when the target (address 0x25) is started.
    The bits after the first data bit of 0xA5 are 0x25 + R: a target that false-starts on an SDA fall with SCL low reads them
    as its address and ACKs, which pulls SDA low in the next byte and corrupts what the foreign slave receives."""
    out = []
    for delay in range(1140, 1290, 15):
        rig = Rig(words, cfg=(0x25,), boot=0)
        rig.m.threads[0].run = False
        jb = rig.jbus()
        sl = I2cScriptedSlave(jb.view("foreign"), SCL, SDA, 0x30, acks=[False] * 6)
        mm = I2cMasterModel(jb.view("master"), SCL, SDA, rate_khz=400)
        rig.add(sl.run())

        async def starter():
            while rig.bus.cycle < delay:
                await rig.bus.wait_cycle()
            rig.m.threads[0].run = True

        rig.add(starter())

        async def main():
            await mm.idle(2)
            return await mm.transfer([("w", 0x30, [0xA5] * 6)])
        try:
            res = rig.run(main(), maxc=500_000)
        except HANG:
            return ["T8b hang"]
        if _op(res, 0).get("acks") != [False] * 6 or sl.received != [0xA5] * 6 or rig.tokens:
            out.append(f"T8b started at {delay}: received {[hex(b) for b in sl.received]} acks {_op(res, 0).get('acks')} "
                       f"tokens {rig.tokens}")
    return out


def T9_timing(words):
    """Timing contract: every target SDA edge 15..30 clocks after the pad SCL fall (measured 25; Fm allows 45), data set-up
    >= 20 before the next rise, LATE-free, SDA never moves while SCL is high, monitor clean."""
    out = []
    ops = [("w", A, [0x10, 0xA1, 0xA2, 0xA3, 0x5A, 0xC3]), ("w", A, [0x10]), ("r", A, 5)]
    for khz in (100, 400):
        for ph in range(4):
            for seed in range(2):
                try:
                    rig, mm, res = run_target(words, ops, khz=khz, idle=50 + ph, tail=200,
                                              mm_kw=dict(jitter=4, seed=seed * 5 + ph), maxc=900_000)
                except HANG:
                    return ["T9 hang"]
                af, br, bad = target_sda_stats(rig.bus)
                tag = f"T9 {khz}k ph{ph} s{seed}"
                if not af or max(af) > 30 or min(af) < 15:
                    out.append(f"{tag}: target tVD {summarize(af)} (want 15..30 clocks, spec max 45)")
                if br and min(br) < 20:
                    out.append(f"{tag}: target data set-up {min(br)} < 20")
                if rig.m.threads[0].late:
                    out.append(f"{tag}: LATE")
                if bad:
                    out.append(f"{tag}: SDA moved while SCL high {bad[:2]}")
                if mm.errors:
                    out.append(f"{tag}: {mm.errors[0]}")
    return out


T1_THREAD1 = """
.org 0x200
t1:     rdtime  r2
loop1:  addi    r2, r2, 100
        waitt   r2, 0
        setp    0x800
        addi    r2, r2, 100
        waitt   r2, 0
        clrp    0x800
        b       loop1
"""


def T10_thread1(words):
    """Thread 1 runs a 200-clock square wave on uo_out[3] beside the target; both stay exact."""
    out = []
    ops = [("w", A, [0x10, 0xA1, 0xA2]), ("w", A, [0x10]), ("r", A, 2)]
    rig = Rig(merge_thread1(words, T1_THREAD1), cfg=(A,), thread1=0x200)
    mm = I2cMasterModel(rig.jbus().view("master"), SCL, SDA, rate_khz=400)
    edges = []
    last = [None]
    orig = rig.bus.tick

    def tick():
        v = (rig.m.pout >> 11) & 1
        if last[0] is not None and v != last[0]:
            edges.append(rig.bus.cycle)
        last[0] = v
        orig()
    rig.bus.tick = tick

    async def main():
        await mm.idle(60)
        return await mm.transfer(ops)
    try:
        res = rig.run(main(), maxc=900_000)
    except HANG:
        return ["T10 hang"]
    gaps = {b - a for a, b in zip(edges, edges[1:])}
    if _op(res, 2).get("data") != [0xA1, 0xA2]:
        out.append(f"T10 target result {res}")
    if gaps != {100} or len(edges) < 10:
        out.append(f"T10 thread-1 wave gaps {sorted(gaps)} ({len(edges)} edges)")
    if rig.m.threads[0].late:
        out.append("T10 LATE on thread 0")
    return out


def T11_overrun(words):
    """A pulse the firmware looks at after it ended is REPORTED (token bit 10): one data byte with SCL high of 3 clocks."""
    async def body(mm, rig):
        await mm.start()
        await mm.write_byte((A << 1) | 0)
        await mm.write_byte(0x30)
        mm.high = 3
        mm.sample_off = 1
        await mm.write_byte(0x5A)
        mm.high = 55
        mm.sample_off = 27
        await mm.stop()
    rig, mm, res = custom(words, body, mm_kw=dict(check=("glitch",)), tail=600)
    if not any((t >> 10) & 1 for t in rig.tokens):
        return [f"T11 a too-short SCL pulse was not reported: tokens {[hex(t) for t in rig.tokens]}"]
    return []


def T12_back_to_back(words):
    """8 transfers back to back at the Sm and Fm minima (tBUF 235 / 65, tHD;STA 200 / 30): every START must be seen."""
    out = []
    for khz, spec in ((400, FM), (100, SM)):
        async def body(mm, rig):
            res = []
            for i in range(8):
                res.append(await mm.transfer([("w", A, [0x70 + i, i, i + 1]), ("w", A, [0x70 + i]), ("r", A, 2)]))
            return res
        kw = dict(low=spec.t_low, high=spec.t_high, su_sta=spec.t_su_sta, hd_sta=spec.t_hd_sta, su_sto=spec.t_su_sto,
                  buf=spec.t_buf, check=NOPER)
        rig, mm, res = custom(words, body, khz=khz, mm_kw=kw, maxc=2_000_000)
        ora = Eeprom24C02(A)
        want = [ora.run([("w", A, [0x70 + i, i, i + 1]), ("w", A, [0x70 + i]), ("r", A, 2)]) for i in range(8)]
        if res != want or list(rig.tokens) != ora.tokens or mm.errors:
            out.append(f"T12 back to back @{khz}: {'hang' if res is None else res == want} tokens {len(rig.tokens)} "
                       f"{mm.errors[:1]}")
    return out


# J1: the TIME wrap.  A signed compare of absolute times is wrong once they are more than 2^31 clocks (43 s) apart; the
# target must ACK its address whatever TIME is, and ACK polling must still work across 2^31 and 2^32.
WRAP_STARTS = [2**31 + 1000, 2**32 - 3000, 2**31 - 4000, 2**32 - 4000]


def J1_wrap_target(words):
    out = []
    for off in WRAP_STARTS:
        out += [f"TIME0 {off:#x}: {x}" for x in t_compare(words, SCEN[0][1], 400, label="J1 write+read", time0=off)]
        out += [f"TIME0 {off:#x}: {x}" for x in T7_busy(words, time0=off)]
    return out


# J3: the controller's data change 1..5 clocks before the SCL rise (set-up below the 5-clock Fm minimum) or 1..2 clocks
# after the fall (hold), at the Fm minimum phases: the functional result must stay exact (monitor: glitch only).
J3_SDA_DELAYS = (64, 63, 62, 61, 60, 1, 2)


def J3_tiny_setup_hold(words, sdas=J3_SDA_DELAYS):
    out = []
    ops = [("w", A, [0x10, 0xA1, 0x5E, 0x00, 0xFF]), ("w", A, [0x10]), ("r", A, 4)]
    for sd in sdas:
        kw = dict(low=65, high=30, sda_delay=sd, su_sta=30, hd_sta=30, su_sto=30, buf=65, check=("glitch",))
        for ph in (0, 1):
            out += t_compare(words, ops, 400, mm_kw=kw, idle=50 + ph, label=f"J3 sda_delay {sd} (setup {65 - sd}) ph{ph}")
    return out


def ceiling(words, low, high):
    """The SCL phase ceiling: (verdict, rules).  Everything else is nominal; the controller's SDA early / mid / as late as the
    Fm set-up allows, two slot phases.  verdict "clean" = exact, LATE-free, no data-rule violation; "flagged" = exact but
    the monitor (rules) or a LATE token objects; "wrong" = the data is not exact; "hang"."""
    ops = [("w", A, [0x10, 0xA1, 0xA2, 0xA3, 0x5A, 0xC3]), ("w", A, [0x10]), ("r", A, 5)]
    want = [0xA1, 0xA2, 0xA3, 0x5A, 0xC3]
    chk = ("su_dat", "hd_dat", "vd", "su_sta", "hd_sta", "su_sto", "glitch")      # data rules; the phase lengths are the variable
    rules = set()
    for sd in (1, low // 2, max(1, low - FM.t_su_dat)):
        for ph in (0, 1):
            try:
                rig, mm, r = run_target(words, ops, khz=400, idle=50 + ph, tail=300, maxc=500_000,
                                        mm_kw=dict(low=low, high=high, sda_delay=sd, check=chk, su_sta=30, hd_sta=30,
                                                   su_sto=30, buf=65))
            except HANG:
                return "hang", rules
            ok = len(r) > 2 and r[2].get("data") == want and all(x["addr_ack"] for x in r)     # too few transactions: wrong
            if not ok:
                return "wrong", rules
            if rig.m.threads[0].late or any((t >> 10) & 1 for t in rig.tokens):
                rules.add("late")
            for e in mm.errors:
                rules.add(str(e).split(": ")[1].split(" =")[0])
    return ("flagged" if rules else "clean"), rules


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
TARGET_MUTANTS = [
    ("ack_missing", [('        clrpt   r4, SDA_M              ; ACK (first: it is the time-critical part)', '        nop')],
     ("T1@400",)),
    ("ack_never_released",
     [('        setpt   r4, SDA_M              ; release\n        bz      r3, wr_data', '        nop\n        bz      r3, wr_data')],
     ("T1@400",)),
    ("addr_bit0_ignored", [('        xori    r4, r2, 0x80\n', '        xori    r4, r2, 0x80\n        andi    r4, r4, 0x7E\n')],
     ("T1@400",)),
    ("rw_inverted", [('        bbs     r6, 0, st_rd', '        bbc     r6, 0, st_rd')], ("T1@400",)),
    ("page_wrap_removed",
     [('        andi    r1, r1, 7\n', '        andi    r1, r1, 0xFF\n'), ('        andi    r5, r5, 0xF8\n', '        andi    r5, r5, 0\n')],
     ("T1@400",)),
    ("read_ptr_not_advanced",
     [('tx_rel: addi    r5, r5, 1              ; the pointer advances after every byte sent', 'tx_rel: addi    r5, r5, 0')],
     ("T1@400",)),
    ("read_ptr_unmasked",
     [('        andi    r5, r5, 0xFF\n        lb      r2, [r5 + EE]          ; prefetch the next byte', '        lb      r2, [r5 + EE]')],
     ("T1@400",)),
    ("stop_ignored_in_pulse", [('        b       ev_stop\n', '        b       p_pol0\n')], ("T4", "T1@400")),
    ("start_ignored_in_pulse", [('        b       ev_start\np_fall:', '        b       p_pol1\np_fall:')], ("T5", "T1@400")),
    ("ev_start_not_rearmed",
     [('ev_start:\n        watch   W_RISE_SCL\n        b       st_addr', 'ev_start:\n        nop\n        b       st_addr')],
     ("T1@400",)),
    ("late_not_flagged", [('        ori     r1, r1, 4', '        ori     r1, r1, 0')], ("T11",)),
    ("dly_too_long", [('.equ DLY,        22', '.equ DLY,        60')], ("T9", "T3")),
    ("dly_too_short", [('.equ DLY,        22', '.equ DLY,        6')], ("T9",)),
    ("nack_not_honoured", [('        bnz     r6, st_foreign         ; NACK: the transfer is over', '        nop')],
     ("T1@400",)),
    ("write_cycle_ignored", [('        sltu    r3, r1, r4             ; 1 = still inside tWR', '        li      r3, 0')],
     ("T7",)),
    ("read_flag_lost", [('        ori     r1, r1, 2\n', '        ori     r1, r1, 0\n')], ("T1@400",)),
    ("foreign_selected",
     [('        outtb   r3, r4, SDA_M          ; ACK = drive low when r3 = 0 (r4 = fall + DLY)\n        bnz     r3, st_foreign',
       '        outtb   r3, r4, SDA_M          ; ACK = drive low when r3 = 0 (r4 = fall + DLY)\n        nop')],
     ("T6b", "T1@400")),
    ("word_address_as_data", [('        bz      r3, wr_data', '        b       wr_data')], ("T1@400",)),
    ("start_without_scl_check",
     [('        bnz     r1, st_start           ; ... with SCL high is a START', '        b       st_start')], ("T8b",)),
    ("start_latch_moved_late",
     [('        watch   W_FALL_SDA             ; latch the next START first (tBUF >= 1.3 us gives time for the rest)', '        nop'),
      ('        sw      r0, [r0 + M_FL]\n        b       idle', '        sw      r0, [r0 + M_FL]\n        watch   W_FALL_SDA\n        b       idle')],
     ("T4", "T7")),
    ("pointer_reset_per_address", [('sa_go:  li      r2, 1', 'sa_go:  li      r2, 1\n        li      r5, 0')], ("T1@400",)),
    ("fall_not_latched", [('        watch   W_FALL_SCL             ; latch the fall', '        nop')], ("T1@400",)),
    ("sentinel_missing",
     [('        slli    r2, r2, 1\n'
       '        ori     r2, r2, 1\n'
       '        bfe     r3, r2, 8, 1\n'
       '        call    pulse                  ; the 9th clock: our address ACK',
       '        slli    r2, r2, 1\n        bfe     r3, r2, 8, 1\n        call    pulse                  ; the 9th clock: our address ACK')],
     ("T1@400",)),
    ("sample_before_rise_wait",
     [('pulse:  waite   r0, r0                 ; SCL rise (latched)\n        inp     r1', 'pulse:  inp     r1\n        waite   r0, r0')],
     ("T1@400",)),
    ("poll_reads_stale_sda",
     [('p_pol1: inp     r4                     ; SDA was 1: SDA 1 -> 0 = (repeated) START\n        bbc     r4, SCL, p_fall\n        bbs     r4, SDA, p_pol1',
       'p_pol1: inp     r4\n        bbc     r4, SCL, p_fall\n        b       p_pol1')],
     ("T5", "T1@400")),
    # the unsigned elapsed time since the STOP: a signed compare of absolute times breaks across TIME = 2^31 (J1 only)
    ("busy_until_signed",
     [('        li      r3, 0                  ; r3 = 1: a write cycle is running (ACK polling: do not acknowledge)\n'
       '        lw      r1, [r0 + M_WPEND]\n'
       '        bz      r1, sa_go\n'
       '        rdtime  r4\n'
       '        lw      r1, [r0 + M_WST]\n'
       '        sub     r1, r4, r1             ; clocks since the write cycle started: unsigned, so no 2^31 (43 s) TIME wrap matters\n'
       '        lw      r4, [r0 + M_TWR]\n'
       '        sltu    r3, r1, r4             ; 1 = still inside tWR\n'
       '        sw      r3, [r0 + M_WPEND]     ; cleared once it is over, so a later wrap of the elapsed time cannot revive it\n',
       '        lw      r1, [r0 + M_WST]\n        rdtime  r4\n        sub     r1, r1, r4\n        slt     r3, r0, r1\n'),
      ('        sw      r2, [r0 + M_WPEND]     ; (tWR = 0: nothing pending, the START path stays short)\n        rdtime  r6\n        sw      r6, [r0 + M_WST]\n',
       '        rdtime  r6\n        add     r2, r2, r6\n        sw      r2, [r0 + M_WST]\n')],
     ("J1",)),
    ("write_start_not_stored", [('        rdtime  r6\n        sw      r6, [r0 + M_WST]\n', '        rdtime  r6\n        nop\n')],
     ("T7b",)),
    ("busy_flag_not_set",
     [('        sw      r2, [r0 + M_WPEND]     ; (tWR = 0: nothing pending, the START path stays short)', '        nop')],
     ("T7",)),
]

# The designated killers (every one is also in the full matrix) and the checks that only the matrix uses.
KILLERS = {
    "T1@400": lambda w: T1_scenarios(w, 400),
    "T3": T3_minima,
    "T4": T4_midbyte_stop,
    "T5": T5_midbyte_start,
    "T6b": T6b_foreign_state,
    "T7": T7_busy,
    "T7b": T7b_busy_late,
    "T8b": T8b_boot_nacking_bus,
    "T9": T9_timing,
    "T11": T11_overrun,
    "J1": J1_wrap_target,
}
MATRIX_ONLY = {
    "T1@100": lambda w: T1_scenarios(w, 100),
    "T2": T2_random,
    "T6": T6_foreign,
    "T8": T8_boot,
    "T10": T10_thread1,
    "T12": T12_back_to_back,
    "J7": J7_busy_minima,
}
MATRIX = {**KILLERS, **MATRIX_ONLY}


def mutant_words(name):
    row = next(m for m in TARGET_MUTANTS if m[0] == name)
    return text_words(_mutate(TARGET_FW, row[1]))


def _problems(check, words):
    """The problems of a check on (mutated) firmware; a check that raises counts as a problem (the mutant broke an invariant)."""
    try:
        return check(words)
    except (AssertionError, TimeoutError) as e:     # a failed assertion or the rig's own timeout; anything else propagates
        return [f"check raised {e!r}"]


# ---------------------------------------------------------------------------------------------------------------------
# Per-push rows
# ---------------------------------------------------------------------------------------------------------------------

def test_firmware_image_is_150_instructions_and_the_64_word_array():
    """1280 bytes: 150 instruction words, zero padding to word 0x100, then the erased 256 x 8 array (word 0x100..0x13F)."""
    w = target_words()
    assert len(w) == 0x140
    assert w[149] != 0 and not any(w[150:0x100])
    assert all(x == 0xFFFFFFFF for x in w[0x100:])


@pytest.mark.parametrize("khz", [400, 100])
def test_tp01_scenarios_vs_the_oracle(khz):
    assert T1_scenarios(target_words(), khz) == []


def test_tp02_random_lists_400():
    assert T2_random(target_words(), 400, range(6)) == []


def test_tp03_spec_minimum_phases_fm_and_sm():
    assert T3_minima(target_words()) == []


def test_tp04_stop_in_the_middle_of_a_byte():
    assert T4_midbyte_stop(target_words()) == []


def test_tp05_start_in_the_middle_of_a_byte():
    assert T5_midbyte_start(target_words()) == []


def test_tp06_foreign_slave_traffic_is_ignored():
    assert T6_foreign(target_words()) == []


def test_tp06_foreign_slave_leaves_the_array_and_tokens_to_the_oracle():
    assert T6b_foreign_state(target_words()) == []


def test_tp07_ack_polling():
    assert T7_busy(target_words()) == []


def test_tp07_ack_polling_after_a_long_idle():
    assert T7b_busy_late(target_words()) == []


def test_tp07_busy_path_at_the_fm_minima_after_start_and_after_sr():
    assert J7_busy_minima(target_words()) == []


def test_tp08_boot_into_a_running_bus():
    assert T8_boot(target_words()) == []


def test_tp08_false_start_trap_with_a_nacking_foreign_slave():
    assert T8b_boot_nacking_bus(target_words()) == []


def test_tp09_timing_contract_over_phases_and_jitter():
    assert T9_timing(target_words()) == []


def test_tp10_thread1_square_wave_beside_the_target():
    assert T10_thread1(target_words()) == []


def test_tp11_a_three_clock_pulse_is_reported_in_token_bit_10():
    assert T11_overrun(target_words()) == []


def test_tp12_eight_transactions_back_to_back_at_the_minima():
    assert T12_back_to_back(target_words()) == []


@pytest.mark.parametrize("time0", WRAP_STARTS, ids=[f"{t:#x}" for t in WRAP_STARTS])
def test_tp13_time_wrap(time0):
    """Boot with TIME just below 2^31 / 2^32 (or just above 2^31): write + read exact, ACK polling exact."""
    words = target_words()
    assert t_compare(words, SCEN[0][1], 400, label="J1 write+read", time0=time0) == []
    assert T7_busy(words, time0=time0) == []


@pytest.mark.parametrize("sd", J3_SDA_DELAYS, ids=[f"su{65 - s}" if s > 10 else f"hd{s}" for s in J3_SDA_DELAYS])
def test_tp14_controller_setup_and_hold_below_the_minimum(sd):
    """The controller's data change 1..5 clocks before the rise (Fm needs 5) or 1..2 clocks after the fall: still exact."""
    assert J3_tiny_setup_hold(target_words(), (sd,)) == []


# -- TP15: mutants ------------------------------------------------------------------------------------------------------

def test_tp15_every_mutant_builds_and_differs():
    base = target_words()
    seen = set()
    for name, *_ in TARGET_MUTANTS:
        w = mutant_words(name)
        assert w != base and w not in seen, name
        seen.add(w)
    assert len(TARGET_MUTANTS) == 28 and len({m[0] for m in TARGET_MUTANTS}) == 28


def test_tp15_unmutated_passes_every_killer():
    designated = {k for _, _, ks in TARGET_MUTANTS for k in ks}
    assert designated <= set(KILLERS)
    for name in sorted(designated):
        assert KILLERS[name](target_words()) == [], name


@pytest.mark.parametrize("name", [m[0] for m in TARGET_MUTANTS])
def test_tp15_mutant_is_killed(name):
    row = next(m for m in TARGET_MUTANTS if m[0] == name)
    words = mutant_words(name)
    for killer in row[2]:
        probs = _problems(KILLERS[killer], words)
        print(f"TP15 {name}: {killer} -> {'KILLED: ' + probs[0] if probs else 'SURVIVED'}")
        assert probs, f"{name} survives {killer}"


# ---------------------------------------------------------------------------------------------------------------------
# Slow sweeps (TS01-TS04): --runslow / TEMPO_RUN_SLOW=1 / the tempo-slow workflow
# ---------------------------------------------------------------------------------------------------------------------

# the SCL phase ceilings of the clean region (the monitor's data rules on, SDA early / mid / late, two slot phases)
CEILING_ROWS = [
    ((30, 55), "clean"), ((70, 7), "clean"), ((30, 30), "clean"),
    ((28, 55), "flagged"), ((28, 28), "flagged"),
    ((70, 6), "wrong"),
]


@pytest.mark.slow
@pytest.mark.parametrize("lh,verdict", CEILING_ROWS, ids=[f"low{l}-high{h}-{v}" for (l, h), v in CEILING_ROWS])
def test_ts01_ceilings_from_both_sides(lh, verdict):
    """Holds AT the ceiling and fails a little BELOW it: SCL low 30 / high 7 / symmetric 30-30 (833 kHz) are clean; low 28
    (also 28/28) is exact but the controller's data set-up to the target's own ACK / read data drops under the 5-clock Fm
    minimum (flagged su_dat only); high 6 reads wrong data."""
    got, rules = ceiling(target_words(), *lh)
    print(f"TS01 low {lh[0]} high {lh[1]}: {got} {sorted(rules)}")
    assert got == verdict
    if verdict == "flagged":
        assert rules == {"su_dat"}, rules


TS02_CHUNKS = 8


@pytest.mark.slow
@pytest.mark.parametrize("chunk", range(TS02_CHUNKS))
@pytest.mark.parametrize("khz", [400, 100])
def test_ts02_random_lists(khz, chunk):
    """200 seeded random transaction lists per rate against the oracle (jitter, random SDA position)."""
    n = 200 // TS02_CHUNKS
    assert T2_random(target_words(), khz, range(chunk * n, (chunk + 1) * n)) == []


@pytest.mark.slow
@pytest.mark.parametrize("dly", [16, 18, 19, 20, 21, 22, 23, 24])
def test_ts03_dly_sweep(dly):
    """DLY (SDA drive time after the observed fall) 20..24 is LATE-free in all 36 runs (2 rates x 6 slot phases x 3 jitter
    seeds) and the pad delay is exactly DLY + 3; 19 and below runs late in at least one."""
    text = TARGET_FW.read_text()
    assert text.count(".equ DLY,        22") == 1
    words = text_words(text.replace(".equ DLY,        22", f".equ DLY,        {dly}"))
    ops = [("w", A, [0x10, 0xA1, 0xA2, 0xA3, 0x5A, 0xC3]), ("w", A, [0x10]), ("r", A, 5)]
    want = [0xA1, 0xA2, 0xA3, 0x5A, 0xC3]
    runs = late = wrong = 0
    tv = []
    for khz in (100, 400):
        for ph in range(6):
            for seed in range(3):
                rig, mm, res = run_target(words, ops, khz=khz, idle=50 + ph, tail=200,
                                          mm_kw=dict(jitter=5, seed=seed * 7 + ph, monitor=False), maxc=400_000)
                runs += 1
                ok = len(res) > 2 and res[2].get("data") == want
                wrong += (not ok)
                late += bool(rig.m.threads[0].late)
                af, _, _ = target_sda_stats(rig.bus)
                tv += af
    print(f"TS03 DLY={dly}: runs={runs} wrong={wrong} late={late} tVD target = {min(tv)}..{max(tv)} cycles")
    assert runs == 36 and wrong == 0
    if dly >= 20:
        assert late == 0 and min(tv) == max(tv) == dly + 3
    else:
        assert late >= 1


@pytest.mark.slow
@pytest.mark.parametrize("name", [m[0] for m in TARGET_MUTANTS])
def test_ts04_kill_matrix(name):
    """Every mutant against every check (prints the row): killed by at least its designated checks, and by something."""
    row = next(m for m in TARGET_MUTANTS if m[0] == name)
    words = mutant_words(name)
    killed_by = sorted(k for k, fn in MATRIX.items() if _problems(fn, words))
    print(f"TS04 {name:28s} killed by {killed_by}")
    assert killed_by, f"{name} survives every check"
    assert set(row[2]) <= set(killed_by), (name, row[2], killed_by)
