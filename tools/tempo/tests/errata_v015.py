"""The directed programs behind the v0.1.5 clarifications of ISA.md 1.2, 1.4, 1.5 and 4.7
(CHANGELOG.md; external review findings R-13 and R-14): which operations set LATE, the
exact "already reached" rule, a late WAITT and a late SSTART, and what a serializer's
line level looks like in PINS. The follow-up cases of the same day: `imm` (the pad moment of
an immediate write), `far` and `far_ahead` (a time 2^31 - 1 behind T, and 2^31 ahead), `tx_*`
and `rx_*` (a serializer period below 2.0), `pad_*` (pad-to-pad delay of a timed write) and
`two_*` (two edges, one watcher); the last two groups need an input stimulus, STIM. Each case runs on thread 0 alone, with no stimulus and IRQ
mask 0, started as the co-simulation starts the ISS (cosim_boot in
test_iss_errata_v015.py: the harness's pad baseline, the CTRL write, align_start(0), the
start the RTL harness calibrates to). A case stores its results in the data area (word
DATA_BASE + i); the pad edges of the pins it names are listed as (TIME, pin, level).

The expected values are the RTL's, measured under Icarus through the co-simulation harness
(test/system/test_errata_v015.py runs every case on the RTL and compares them) and
reproduced exactly by the ISS (tests/test_iss_errata_v015.py); the two sides agree on all
of them, so these programs are not ISS-vs-RTL findings. EXPECT is filled in from that run.

TIME arithmetic used by the programs: `rdtime r1` reads TIME in its execute cycle c; the
second instruction after it executes in c+4 (one thread's instructions are two cycles
apart), so `rdtime r1; addi r2, r1, K; <op> ..., r2` presents a stamp of c+K to an op that
executes in c+4: K = 3 is one before TIME in that cycle, K = 4 equal to it, K = 5 one
after."""

DATA_BASE = 0x300          # word index of the data area (byte address 0xC00)
DATA_BYTES = DATA_BASE * 4


def _sw(reg, slot):
    return f"        sw {reg}, [r0 + {DATA_BYTES + 4 * slot}]\n"


def _outt_group(kind, ks, first_pin=10):
    """One timed-output op per K, each on its own pin (first_pin + n): the stamp is
    rdtime + K, the op executes 4 cycles after the rdtime."""
    src = "        li r3, 0xffff\n"
    if kind == "clrpt":
        src += "        setp 0xe000\n"
    slot = 0
    for n, k in enumerate(ks):
        mask = 0x400 << n if kind != "clrpt" else 0x2000 << n
        op = {"outt": f"outt r3, r2, {mask:#x}", "setpt": f"setpt r2, {mask:#x}",
              "clrpt": f"clrpt r2, {mask:#x}"}[kind]
        src += (f"        rdstatc r4\n"
                f"        rdtime r1\n"
                f"        addi r2, r1, {k}\n"
                f"        {op}\n"
                f"        rdstat r4\n" + _sw("r1", slot) + _sw("r4", slot + 1) +
                f"        rdtime r5\n"
                f"        waitt r5, 14\n")
        slot += 2
    return src + "        halt 0\n"


def _int_group(ks):
    src = ""
    slot = 0
    for k in ks:
        src += (f"        rdstatc r4\n"
                f"        rdtime r1\n"
                f"        addi r2, r1, {k}\n"
                f"        int r6, r2\n"
                f"        rdstat r4\n"
                f"        rdtime r5\n" + _sw("r1", slot) + _sw("r4", slot + 1) + _sw("r5", slot + 2))
        slot += 3
    return src + "        halt 0\n"


def _waitt_group(ks):
    src = ""
    slot = 0
    for k in ks:
        src += (f"        rdstatc r4\n"
                f"        rdtime r1\n"
                f"        waitt r1, {k}\n"
                f"        rdstat r4\n"
                f"        rdtime r5\n" + _sw("r1", slot) + _sw("r4", slot + 1) + _sw("r5", slot + 2))
        slot += 3
    return src + "        halt 0\n"


def _sstart_group(scenarios):
    """SER0 sends 0x55 (8 bits, LSB first, NRZ, idle 0) on pin 10 from SSTART t0 = rdtime + K;
    the unit is stopped after each scenario."""
    src = ""
    slot = 0
    for k, per in scenarios:
        src += (f"        li r3, {0x8000 | 10:#x}\n"
                f"        scfg 0, r3\n"
                f"        li r3, {per:#x}\n"
                f"        sper 0, r3\n"
                f"        li r2, 0x55\n"
                f"        sout 0, r2, 8\n"
                f"        rdtime r1\n"
                f"        addi r1, r1, {k}\n"
                f"        sstart 0, r1\n"
                f"        rdstat r4\n"
                f"        sstat r6, 0\n" + _sw("r1", slot) + _sw("r4", slot + 1) + _sw("r6", slot + 2) +
                f"        rdtime r5\n"
                f"        waitt r5, 160\n"
                f"        rdstat r4\n"
                f"        sstat r7, 0\n" + _sw("r4", slot + 3) + _sw("r7", slot + 4) +
                f"        sstop 0\n")
        slot += 5
    return src + "        halt 0\n"


QUEUED_SRC = """
        li r3, 0xffff
        rdtime r1
        addi r2, r1, 60
        addi r6, r1, 20
        setpt r2, 0x400         ; the head: fires at r1 + 60
        setpt r6, 0x800         ; due at r1 + 20, behind the head: queued, not late
        rdstat r4               ; LATE clear, two entries queued
        waitt r2, 20
        rdstat r7               ; both fired, LATE still clear
""" + _sw("r1", 0) + _sw("r6", 1) + _sw("r4", 2) + _sw("r7", 3) + "        halt 0\n"


def _pin_group(pin):
    """What a serializer's level on `pin` looks like to a watcher, to INT and to a receiver
    of the other serializer (in_pin = pin); SER0 sends 0xff on `pin`, or 0x55 for the receiver."""
    bit = 1 << pin
    src = ""
    if pin < 8:
        src += f"        li r1, {bit}\n        pincfg r1\n"       # the pin is an output
    slot = 0
    src += f"        li r3, {0x8000 | pin:#x}\n        scfg 0, r3\n        li r3, 0x800\n        sper 0, r3\n"
    # watcher: rising edge on the pin, with a timeout 100 cycles after t0
    src += (f"        li r2, 0xff\n"
            f"        sout 0, r2, 8\n"
            f"        watch {pin}, 2\n"
            f"        rdtime r1\n"
            f"        addi r1, r1, 40\n"
            f"        sstart 0, r1\n"
            f"        addi r7, r1, 100\n"
            f"        waite r6, r7\n"
            f"        rdstat r4\n" + _sw("r1", slot) + _sw("r6", slot + 1) + _sw("r4", slot + 2) +
            f"        waitt r7, 80\n"
            f"        sstop 0\n")
    slot += 3
    # INT stamped t0 + d, the pin's bit only
    for d in range(0, 6):
        src += (f"        li r3, {0x8000 | pin:#x}\n"
                f"        scfg 0, r3\n"
                f"        li r2, 0xff\n"
                f"        sout 0, r2, 8\n"
                f"        rdtime r1\n"
                f"        addi r1, r1, 40\n"
                f"        sstart 0, r1\n"
                f"        addi r2, r1, {d}\n"
                f"        int r6, r2\n"
                f"        andi r6, r6, {bit:#x}\n" + _sw("r1", slot) + _sw("r6", slot + 1) +
                f"        waitt r2, 80\n"
                f"        sstop 0\n")
        slot += 2
    # SER1 receives on the pin, its timeline d cycles after SER0's (SER0 sends 0x55)
    src += "        li r3, 0x800\n        sper 1, r3\n"
    for d in (2, 3, 4):
        src += (f"        li r3, {0x8000 | pin:#x}\n"
                f"        scfg 0, r3\n"
                f"        li r3, {0x10000 | (pin << 5):#x}\n"
                f"        scfg 1, r3\n"
                f"        li r2, 0x55\n"
                f"        sout 0, r2, 8\n"
                f"        rdtime r1\n"
                f"        addi r1, r1, 40\n"
                f"        sstart 0, r1\n"
                f"        addi r2, r1, {d}\n"
                f"        sstart 1, r2\n"
                f"        sin r6, 1, 8\n" + _sw("r1", slot) + _sw("r6", slot + 1) +
                f"        sstop 0\n"
                f"        sstop 1\n")
        slot += 2
    if pin >= 8:
        # control: a POUT write is in PINS the next cycle
        src += (f"        setp {bit:#x}\n"
                f"        inp r6\n"
                f"        andi r6, r6, {bit:#x}\n" + _sw("r6", slot) +
                f"        clrp {bit:#x}\n")
    return src + "        halt 0\n"


IMM_SRC = """
        rdtime r1
        setp 0x400              ; executes in r1 + 2
        rdtime r2
        clrp 0x400
        rdtime r3
""" + _sw("r1", 0) + _sw("r2", 1) + _sw("r3", 2) + "        halt 0\n"


def _far_group(deltas):
    """A SETPT whose stamp is r1 + 2^31 + delta, pushed in r1 + 8 (rdtime; lui; add; addi;
    setpt): the stamp is 2^31 + delta - 8 ahead of the push cycle T, i.e. 2^31 - delta + 8 behind
    it modulo 2^32. delta 10 is 2^31 - 2 behind, delta 9 is 2^31 - 1 behind (the held case),
    delta 8 is 2^31 ahead. Each write has its own pin (10 + n); the held entry blocks the queue,
    so it goes last."""
    src = ""
    slot = 0
    for n, delta in enumerate(deltas):
        src += (f"        rdstatc r4\n"
                f"        rdtime r1\n"
                f"        lui r2, 0x8000\n"
                f"        add r2, r2, r1\n"
                f"        addi r2, r2, {delta}\n"
                f"        setpt r2, {0x400 << n:#x}\n"
                f"        rdstat r4\n" + _sw("r1", slot) + _sw("r4", slot + 1) +
                f"        rdtime r5\n"
                f"        waitt r5, 14\n")
        slot += 2
    return src + "        halt 0\n"


def _below_floor_tx(per):
    """SER0 sends 0x55 then 0xaa (NRZ, LSB first, idle 0) on pin 10 at SPER = per from
    SSTART t0 = rdtime + 40; the second word is queued after the SSTART."""
    return (f"        li r3, {0x8000 | 10:#x}\n"
            f"        scfg 0, r3\n"
            f"        li r3, {per:#x}\n"
            f"        sper 0, r3\n"
            f"        li r2, 0x55\n"
            f"        sout 0, r2, 8\n"
            f"        rdtime r1\n"
            f"        addi r1, r1, 40\n"
            f"        sstart 0, r1\n"
            f"        li r2, 0xaa\n"
            f"        sout 0, r2, 8\n"
            f"        rdtime r5\n"
            f"        waitt r5, 80\n"
            f"        sstat r6, 0\n" + _sw("r1", 0) + _sw("r6", 1) +
            f"        sstop 0\n"
            f"        halt 0\n")


def _below_floor_rx(per, d):
    """SER0 sends 0x55 on pin 2 (the pad, so the receiver sees it three cycles after the event),
    SER1 receives 8 bits on it with its timeline d cycles after SER0's, both at SPER = per."""
    return (f"        li r1, 4\n"
            f"        pincfg r1\n"
            f"        li r3, {0x8000 | 2:#x}\n"
            f"        scfg 0, r3\n"
            f"        li r3, {0x10000 | (2 << 5):#x}\n"
            f"        scfg 1, r3\n"
            f"        li r3, {per:#x}\n"
            f"        sper 0, r3\n"
            f"        sper 1, r3\n"
            f"        li r2, 0x55\n"
            f"        sout 0, r2, 8\n"
            f"        rdtime r1\n"
            f"        addi r1, r1, 40\n"
            f"        sstart 0, r1\n"
            f"        addi r2, r1, {d}\n"
            f"        sstart 1, r2\n"
            f"        sin r6, 1, 8\n"
            f"        sstat r7, 1\n" + _sw("r1", 0) + _sw("r6", 1) + _sw("r7", 2) +
            f"        sstop 0\n"
            f"        sstop 1\n"
            f"        halt 0\n")


def _pad_to_pad(k):
    """watch pin 19 for a rising edge, then SETPT pin 10 at stamp + k; stores the stamp and
    RDSTAT. The edge is applied by the schedule (STIM)."""
    return (f"        rdstatc r4\n"
            f"        watch 19, 2\n"
            f"        waite r2, r0\n"
            f"        addi r3, r2, {k}\n"
            f"        setpt r3, 0x400\n"
            f"        rdstat r4\n" + _sw("r2", 0) + _sw("r4", 1) +
            f"        waitt r3, 20\n"
            f"        halt 0\n")


def _two_edges(kind):
    """The watcher holds one pending event. `watch` = WATCH once, then two WAITE; `waitp` = two
    WAITP, each re-arming. The second wait has a timeout 300 cycles after the start; stores
    both stamps and RDSTAT (bit 1 TO, bit 4 overrun)."""
    head = "        rdtime r6\n        addi r6, r6, 300\n"
    if kind == "watch":
        body = ("        watch 19, 2\n"
                "        waite r1, r0\n"
                "        waite r2, r6\n")
    else:
        body = (f"        waitp r1, r0, {0x80 | (2 << 5) | 19:#x}\n"
                f"        waitp r2, r6, {0x80 | (2 << 5) | 19:#x}\n")
    return head + body + "        rdstat r4\n" + _sw("r1", 0) + _sw("r2", 1) + _sw("r4", 2) + "        halt 0\n"


# (name, source, pins whose pad edges are listed)
CASES = [
    ("outt", _outt_group("outt", (-100, 0, 3, 4, 5, 6)), (10, 11, 12, 13, 14, 15)),
    ("setpt", _outt_group("setpt", (3, 4, 5)), (10, 11, 12)),
    ("clrpt", _outt_group("clrpt", (3, 4, 5)), (13, 14, 15)),
    ("int", _int_group((-100, 0, 3, 4, 5, 6, 8)), ()),
    ("waitt", _waitt_group((-100, 0, 2, 3, 4, 5, 6, 10)), ()),
    ("sstart", _sstart_group(((40, 0x800), (0, 0x800), (-4, 0x800), (-20, 0x800), (-1000, 0x800),
                              (-20, 0x200), (-1000, 0x200))), (10,)),
    ("queued", QUEUED_SRC, (10, 11)),
    ("pin10", _pin_group(10), (10,)),
    ("pin2", _pin_group(2), (2,)),
    ("imm", IMM_SRC, (10,)),
    ("far", _far_group((11, 10, 9)), (10, 11, 12)),
    ("far_ahead", _far_group((8,)), (10,)),
]

# Cases below the 2.0 serializer period floor (ISA.md 4.7): TX on pin 10, and an RX loopback.
BELOW_FLOOR = ((0x080, "0.5"), (0x100, "1.0"), (0x180, "1.5"), (0x1E6, "1.898"), (0x200, "2.0"))
for _per, _txt in BELOW_FLOOR:
    CASES.append((f"tx_{_per:#x}", _below_floor_tx(_per), (10,)))
for _per in (0x100, 0x180, 0x1E6, 0x200):
    for _d in (2, 3, 4):
        CASES.append((f"rx_{_per:#x}_d{_d}", _below_floor_rx(_per, _d), (2,)))

# Cases that need an external stimulus: name -> [(TIME, pin, level)] applied in the cycle whose
# TIME is t on both sides (test/cosim/stimulus.py). Pin 19 starts low.
STIM = {}
for _c in (60, 61):
    for _k in (7, 20):
        STIM[f"pad_{_c}_k{_k}"] = [(_c, 19, 1)]
        CASES.append((f"pad_{_c}_k{_k}", _pad_to_pad(_k), (10,)))
    for _kind in ("watch", "waitp"):
        for _s in (2, 3, 4, 5):
            STIM[f"two_{_kind}_{_c}_s{_s}"] = [(_c, 19, 1), (_c + 1, 19, 0), (_c + _s, 19, 1),
                                                (_c + _s + 1, 19, 0)]
            CASES.append((f"two_{_kind}_{_c}_s{_s}", _two_edges(_kind), ()))

EXPECT = {
    'outt': {
        "data": [5, 4, 39, 4, 73, 4, 107, 4, 141, 0, 175, 1048576],
        "events": [[11, 10, 1], [45, 11, 1], [79, 12, 1], [113, 13, 1], [147, 14, 1], [182, 15, 1]],
    },
    'setpt': {
        "data": [5, 4, 39, 4, 73],
        "events": [[11, 10, 1], [45, 11, 1], [79, 12, 1]],
    },
    'clrpt': {
        "data": [7, 4, 41, 4, 75],
        "events": [[4, 13, 1], [4, 14, 1], [4, 15, 1], [13, 13, 0], [47, 14, 0], [81, 15, 0]],
    },
    'int': {
        "data": [3, 4, 13, 29, 4, 39, 55, 4, 65, 81, 4, 91, 107, 0, 117, 133, 0, 145, 161, 0, 175],
        "events": [],
    },
    'waitt': {
        "data": [3, 0, 9, 25, 0, 31, 47, 0, 53, 69, 0, 77, 93, 0, 101, 117, 0, 127, 143, 0, 153, 169, 0,
                 183],
        "events": [],
    },
    'sstart': {
        "data": [53, 0, 24, 0, 48, 223, 0, 1812, 0, 48, 429, 0, 1556, 0, 48, 623, 0, 1300, 0, 48,
                 4294967149, 0, 1300, 0, 48, 1043, 0, 1300, 0, 48, 273, 0, 1300, 0, 48],
        "events": [[54, 10, 1], [62, 10, 0], [70, 10, 1], [78, 10, 0], [86, 10, 1], [94, 10, 0],
                   [102, 10, 1], [110, 10, 0], [229, 10, 1], [232, 10, 0], [240, 10, 1], [248, 10, 0],
                   [256, 10, 1], [264, 10, 0], [272, 10, 1], [280, 10, 0], [439, 10, 1], [440, 10, 0],
                   [446, 10, 1], [454, 10, 0], [462, 10, 1], [470, 10, 0], [478, 10, 1], [486, 10, 0],
                   [649, 10, 1], [650, 10, 0], [651, 10, 1], [652, 10, 0], [656, 10, 1], [664, 10, 0],
                   [672, 10, 1], [680, 10, 0], [859, 10, 1], [860, 10, 0], [861, 10, 1], [862, 10, 0],
                   [863, 10, 1], [864, 10, 0], [865, 10, 1], [866, 10, 0], [1069, 10, 1], [1070, 10, 0],
                   [1071, 10, 1], [1072, 10, 0], [1073, 10, 1], [1074, 10, 0], [1075, 10, 1],
                   [1076, 10, 0], [1279, 10, 1], [1280, 10, 0], [1281, 10, 1], [1282, 10, 0],
                   [1283, 10, 1], [1284, 10, 0], [1285, 10, 1], [1286, 10, 0]],
    },
    'queued': {
        "data": [3, 23, 2097152],
        "events": [[64, 10, 1], [65, 11, 1]],
    },
    'pin10': {
        "data": [55, 155, 2, 287, 0, 419, 0, 553, 0, 687, 0, 823, 0, 959, 0, 1107, 0, 1235, 0, 1363, 0,
                 1024],
        "events": [[56, 10, 1], [120, 10, 0], [288, 10, 1], [352, 10, 0], [420, 10, 1], [484, 10, 0],
                   [554, 10, 1], [618, 10, 0], [688, 10, 1], [752, 10, 0], [824, 10, 1], [888, 10, 0],
                   [960, 10, 1], [1024, 10, 0], [1108, 10, 1], [1116, 10, 0], [1124, 10, 1],
                   [1132, 10, 0], [1140, 10, 1], [1148, 10, 0], [1156, 10, 1], [1164, 10, 0],
                   [1236, 10, 1], [1244, 10, 0], [1252, 10, 1], [1260, 10, 0], [1268, 10, 1],
                   [1276, 10, 0], [1284, 10, 1], [1292, 10, 0], [1364, 10, 1], [1372, 10, 0],
                   [1380, 10, 1], [1388, 10, 0], [1396, 10, 1], [1404, 10, 0], [1412, 10, 1],
                   [1420, 10, 0], [1440, 10, 1], [1450, 10, 0]],
    },
    'pin2': {
        "data": [59, 62, 0, 291, 0, 423, 0, 557, 0, 691, 4, 827, 4, 963, 4, 1111, 170, 1239, 85, 1367,
                 85],
        "events": [[4, 2, 0], [60, 2, 1], [124, 2, 0], [292, 2, 1], [356, 2, 0], [424, 2, 1], [488, 2, 0],
                   [558, 2, 1], [622, 2, 0], [692, 2, 1], [756, 2, 0], [828, 2, 1], [892, 2, 0],
                   [964, 2, 1], [1028, 2, 0], [1112, 2, 1], [1120, 2, 0], [1128, 2, 1], [1136, 2, 0],
                   [1144, 2, 1], [1152, 2, 0], [1160, 2, 1], [1168, 2, 0], [1240, 2, 1], [1248, 2, 0],
                   [1256, 2, 1], [1264, 2, 0], [1272, 2, 1], [1280, 2, 0], [1288, 2, 1], [1296, 2, 0],
                   [1368, 2, 1], [1376, 2, 0], [1384, 2, 1], [1392, 2, 0], [1400, 2, 1], [1408, 2, 0],
                   [1416, 2, 1], [1424, 2, 0]],
    },
    'outt': {
        "data": [5, 4, 39, 4, 73, 4, 107, 4, 141, 0, 175, 1048576],
        "events": [[11, 10, 1], [45, 11, 1], [79, 12, 1], [113, 13, 1], [147, 14, 1], [182, 15, 1]],
    },
    'setpt': {
        "data": [5, 4, 39, 4, 73],
        "events": [[11, 10, 1], [45, 11, 1], [79, 12, 1]],
    },
    'clrpt': {
        "data": [7, 4, 41, 4, 75],
        "events": [[4, 13, 1], [4, 14, 1], [4, 15, 1], [13, 13, 0], [47, 14, 0], [81, 15, 0]],
    },
    'int': {
        "data": [3, 4, 13, 29, 4, 39, 55, 4, 65, 81, 4, 91, 107, 0, 117, 133, 0, 145, 161, 0, 175],
        "events": [],
    },
    'waitt': {
        "data": [3, 0, 9, 25, 0, 31, 47, 0, 53, 69, 0, 77, 93, 0, 101, 117, 0, 127, 143, 0, 153, 169, 0, 183],
        "events": [],
    },
    'sstart': {
        "data": [53, 0, 24, 0, 48, 223, 0, 1812, 0, 48, 429, 0, 1556, 0, 48, 623, 0, 1300, 0, 48, 4294967149, 0,
                 1300, 0, 48, 1043, 0, 1300, 0, 48, 273, 0, 1300, 0, 48],
        "events": [[54, 10, 1], [62, 10, 0], [70, 10, 1], [78, 10, 0], [86, 10, 1], [94, 10, 0], [102, 10, 1], [110,
                   10, 0], [229, 10, 1], [232, 10, 0], [240, 10, 1], [248, 10, 0], [256, 10, 1],
                   [264, 10, 0], [272, 10, 1], [280, 10, 0], [439, 10, 1], [440, 10, 0], [446, 10,
                   1], [454, 10, 0], [462, 10, 1], [470, 10, 0], [478, 10, 1], [486, 10, 0], [649,
                   10, 1], [650, 10, 0], [651, 10, 1], [652, 10, 0], [656, 10, 1], [664, 10, 0],
                   [672, 10, 1], [680, 10, 0], [859, 10, 1], [860, 10, 0], [861, 10, 1], [862, 10,
                   0], [863, 10, 1], [864, 10, 0], [865, 10, 1], [866, 10, 0], [1069, 10, 1], [1070,
                   10, 0], [1071, 10, 1], [1072, 10, 0], [1073, 10, 1], [1074, 10, 0], [1075, 10,
                   1], [1076, 10, 0], [1279, 10, 1], [1280, 10, 0], [1281, 10, 1], [1282, 10, 0],
                   [1283, 10, 1], [1284, 10, 0], [1285, 10, 1], [1286, 10, 0]],
    },
    'queued': {
        "data": [3, 23, 2097152],
        "events": [[64, 10, 1], [65, 11, 1]],
    },
    'pin10': {
        "data": [55, 155, 2, 287, 0, 419, 0, 553, 0, 687, 0, 823, 0, 959, 0, 1107, 0, 1235, 0, 1363, 0, 1024],
        "events": [[56, 10, 1], [120, 10, 0], [288, 10, 1], [352, 10, 0], [420, 10, 1], [484, 10, 0], [554, 10, 1],
                   [618, 10, 0], [688, 10, 1], [752, 10, 0], [824, 10, 1], [888, 10, 0], [960, 10,
                   1], [1024, 10, 0], [1108, 10, 1], [1116, 10, 0], [1124, 10, 1], [1132, 10, 0],
                   [1140, 10, 1], [1148, 10, 0], [1156, 10, 1], [1164, 10, 0], [1236, 10, 1], [1244,
                   10, 0], [1252, 10, 1], [1260, 10, 0], [1268, 10, 1], [1276, 10, 0], [1284, 10,
                   1], [1292, 10, 0], [1364, 10, 1], [1372, 10, 0], [1380, 10, 1], [1388, 10, 0],
                   [1396, 10, 1], [1404, 10, 0], [1412, 10, 1], [1420, 10, 0], [1440, 10, 1], [1450,
                   10, 0]],
    },
    'pin2': {
        "data": [59, 62, 0, 291, 0, 423, 0, 557, 0, 691, 4, 827, 4, 963, 4, 1111, 170, 1239, 85, 1367, 85],
        "events": [[4, 2, 0], [60, 2, 1], [124, 2, 0], [292, 2, 1], [356, 2, 0], [424, 2, 1], [488, 2, 0], [558, 2,
                   1], [622, 2, 0], [692, 2, 1], [756, 2, 0], [828, 2, 1], [892, 2, 0], [964, 2, 1],
                   [1028, 2, 0], [1112, 2, 1], [1120, 2, 0], [1128, 2, 1], [1136, 2, 0], [1144, 2,
                   1], [1152, 2, 0], [1160, 2, 1], [1168, 2, 0], [1240, 2, 1], [1248, 2, 0], [1256,
                   2, 1], [1264, 2, 0], [1272, 2, 1], [1280, 2, 0], [1288, 2, 1], [1296, 2, 0],
                   [1368, 2, 1], [1376, 2, 0], [1384, 2, 1], [1392, 2, 0], [1400, 2, 1], [1408, 2,
                   0], [1416, 2, 1], [1424, 2, 0]],
    },
    'imm': {
        "data": [1, 5, 9],
        "events": [[4, 10, 1], [8, 10, 0]],
    },
    'far': {
        "data": [3, 4, 41, 4, 79, 1048580],
        "events": [[13, 10, 1], [51, 11, 1]],
    },
    'far_ahead': {
        "data": [3, 1048576],
        "events": [],
    },
    'tx_0x80': {
        "data": [53, 48],
        "events": [[54, 10, 1], [55, 10, 0], [56, 10, 1], [57, 10, 0], [58, 10, 1], [59, 10, 0], [60, 10, 1], [61, 10,
                   0], [63, 10, 1], [64, 10, 0], [65, 10, 1], [66, 10, 0], [67, 10, 1], [68, 10, 0],
                   [69, 10, 1], [70, 10, 0]],
    },
    'tx_0x100': {
        "data": [53, 48],
        "events": [[54, 10, 1], [55, 10, 0], [56, 10, 1], [57, 10, 0], [58, 10, 1], [59, 10, 0], [60, 10, 1], [61, 10,
                   0], [63, 10, 1], [64, 10, 0], [65, 10, 1], [66, 10, 0], [67, 10, 1], [68, 10, 0],
                   [69, 10, 1], [70, 10, 0]],
    },
    'tx_0x180': {
        "data": [53, 48],
        "events": [[54, 10, 1], [55, 10, 0], [57, 10, 1], [58, 10, 0], [60, 10, 1], [61, 10, 0], [63, 10, 1], [64, 10,
                   0], [67, 10, 1], [69, 10, 0], [70, 10, 1], [72, 10, 0], [73, 10, 1], [75, 10, 0],
                   [76, 10, 1], [78, 10, 0]],
    },
    'tx_0x1e6': {
        "data": [53, 48],
        "events": [[54, 10, 1], [55, 10, 0], [57, 10, 1], [59, 10, 0], [61, 10, 1], [63, 10, 0], [65, 10, 1], [67, 10,
                   0], [71, 10, 1], [72, 10, 0], [74, 10, 1], [76, 10, 0], [78, 10, 1], [80, 10, 0],
                   [82, 10, 1], [84, 10, 0]],
    },
    'tx_0x200': {
        "data": [53, 48],
        "events": [[54, 10, 1], [56, 10, 0], [58, 10, 1], [60, 10, 0], [62, 10, 1], [64, 10, 0], [66, 10, 1], [68, 10,
                   0], [72, 10, 1], [74, 10, 0], [76, 10, 1], [78, 10, 0], [80, 10, 1], [82, 10, 0],
                   [84, 10, 1], [86, 10, 0]],
    },
    'rx_0x100_d2': {
        "data": [65, 170, 393232],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [68, 2, 1], [69, 2, 0], [70, 2, 1], [71, 2, 0], [72, 2, 1], [73,
                   2, 0]],
    },
    'rx_0x100_d3': {
        "data": [65, 85, 327696],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [68, 2, 1], [69, 2, 0], [70, 2, 1], [71, 2, 0], [72, 2, 1], [73,
                   2, 0]],
    },
    'rx_0x100_d4': {
        "data": [65, 42, 393232],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [68, 2, 1], [69, 2, 0], [70, 2, 1], [71, 2, 0], [72, 2, 1], [73,
                   2, 0]],
    },
    'rx_0x180_d2': {
        "data": [65, 170, 393232],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [70, 2, 0], [72, 2, 1], [73, 2, 0], [75, 2, 1], [76,
                   2, 0]],
    },
    'rx_0x180_d3': {
        "data": [65, 85, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [70, 2, 0], [72, 2, 1], [73, 2, 0], [75, 2, 1], [76,
                   2, 0]],
    },
    'rx_0x180_d4': {
        "data": [65, 0, 393232],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [70, 2, 0], [72, 2, 1], [73, 2, 0], [75, 2, 1], [76,
                   2, 0]],
    },
    'rx_0x1e6_d2': {
        "data": [65, 170, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [71, 2, 0], [73, 2, 1], [75, 2, 0], [77, 2, 1], [79,
                   2, 0]],
    },
    'rx_0x1e6_d3': {
        "data": [65, 85, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [71, 2, 0], [73, 2, 1], [75, 2, 0], [77, 2, 1], [79,
                   2, 0]],
    },
    'rx_0x1e6_d4': {
        "data": [65, 84, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [67, 2, 0], [69, 2, 1], [71, 2, 0], [73, 2, 1], [75, 2, 0], [77, 2, 1], [79,
                   2, 0]],
    },
    'rx_0x200_d2': {
        "data": [65, 170, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [68, 2, 0], [70, 2, 1], [72, 2, 0], [74, 2, 1], [76, 2, 0], [78, 2, 1], [80,
                   2, 0]],
    },
    'rx_0x200_d3': {
        "data": [65, 85, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [68, 2, 0], [70, 2, 1], [72, 2, 0], [74, 2, 1], [76, 2, 0], [78, 2, 1], [80,
                   2, 0]],
    },
    'rx_0x200_d4': {
        "data": [65, 85, 458768],
        "events": [[4, 2, 0], [66, 2, 1], [68, 2, 0], [70, 2, 1], [72, 2, 0], [74, 2, 1], [76, 2, 0], [78, 2, 1], [80,
                   2, 0]],
    },
    'pad_60_k7': {
        "data": [62, 1048576],
        "events": [[70, 10, 1]],
    },
    'pad_60_k20': {
        "data": [62, 1048576],
        "events": [[83, 10, 1]],
    },
    'two_watch_60_s2': {
        "data": [62, 64],
        "events": [],
    },
    'two_watch_60_s3': {
        "data": [62, 65],
        "events": [],
    },
    'two_watch_60_s4': {
        "data": [62, 66],
        "events": [],
    },
    'two_watch_60_s5': {
        "data": [62, 67],
        "events": [],
    },
    'two_waitp_60_s2': {
        "data": [62, 301, 2],
        "events": [],
    },
    'two_waitp_60_s3': {
        "data": [62, 301, 2],
        "events": [],
    },
    'two_waitp_60_s4': {
        "data": [62, 66],
        "events": [],
    },
    'two_waitp_60_s5': {
        "data": [62, 67],
        "events": [],
    },
    'pad_61_k7': {
        "data": [63],
        "events": [[71, 10, 1]],
    },
    'pad_61_k20': {
        "data": [63, 1048576],
        "events": [[84, 10, 1]],
    },
    'two_watch_61_s2': {
        "data": [63, 301, 18],
        "events": [],
    },
    'two_watch_61_s3': {
        "data": [63, 66],
        "events": [],
    },
    'two_watch_61_s4': {
        "data": [63, 67],
        "events": [],
    },
    'two_watch_61_s5': {
        "data": [63, 68],
        "events": [],
    },
    'two_waitp_61_s2': {
        "data": [63, 301, 2],
        "events": [],
    },
    'two_waitp_61_s3': {
        "data": [63, 301, 2],
        "events": [],
    },
    'two_waitp_61_s4': {
        "data": [63, 301, 2],
        "events": [],
    },
    'two_waitp_61_s5': {
        "data": [63, 68],
        "events": [],
    },
}
