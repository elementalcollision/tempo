"""Shared pieces of the ISS-vs-RTL co-simulation, used by test_cosim.py and
test_trace.py: program construction, ISS setup (pad baseline matching the
PinBus model, H2C pre-load, start-phase alignment), the state snapshot and
the comparison.

Start-phase calibration: the RTL's TIME is reset by the host's CTRL write
while its thread-slot counter free-runs from reset, so the TIME value the
first instruction sees, and the parity thread 0's slots fall on, depend on
where that write landed. The harness runs PROBE_SRC on the RTL once, then
searches for the ISS start time (Machine.align_start) that reproduces the
probe's three RDTIME values; every later seed uses that time, which makes
RDTIME, WAITT, timed outputs and serializer timelines directly comparable.
"""
import os
import pathlib
import random
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "test") not in sys.path:
    sys.path.insert(0, str(ROOT / "test"))

from tools.tempo import asm as tasm          # noqa: E402
from tools.tempo.iss import Machine          # noqa: E402
from cosim.gen import Gen, ALL_OPS, FIFO_DEPTH, gen_kwargs   # noqa: E402
from cosim.stimulus import make_schedule, iss_run_schedule, STIM_PINS   # noqa: E402,F401

CSR_CTRL, CSR_STATUS, CSR_HALTCODE, CSR_POUT, CSR_PINCFG, CSR_FLAGS = 0x02, 0x03, 0x06, 0x09, 0x0A, 0x0B
CSR_IRQ_MASK = 0x0C
CSR_T0_R0 = 0x10
DATA_WORD0, DATA_WORDS = 0x300, 256
MAX_CYCLES = 300_000
RUN_WORD = 1 | (1 << 16)          # CTRL: run0 + time_rst, written together
RUN_WORD2 = 1 | 2 | (1 << 16)     # CTRL: run0 + run1 + time_rst
CSR_T1_R0 = 0x18
T1_ORG = 0x200                    # thread 1's reset PC (word address); its program must end below the data area
COMPARE_KEYS = ("regs", "regs1", "pout", "pincfg", "haltcode", "haltcode1", "data", "c2h", "flags", "status", "pin_events")
# Pad pins whose edges are compared: uio 0..7 (resolved level, pull-up when
# released), the IRQ line (9, uo_out[1]) and uo 10..15 (driven level); 8 is
# the host's MISO, driven by the SPI transactions the ISS does not model.
PAD_PINS = tuple(range(0, 8)) + (9,) + tuple(range(10, 16))

PROBE_SRC = (
    "        rdtime r1\n"
    "        waitt r1, 3\n"
    "        rdtime r2\n"
    "        waitt r1, 8\n"
    "        rdtime r3\n"
    "        halt 0\n"
)


def ops_from_env():
    s = os.environ.get("COSIM_OPS", "all")
    return set(ALL_OPS) if s == "all" else {x for x in s.split(",") if x}


def make_program(seed, length, ops, h2c_words, threads=1, stim=False):
    """Returns (source, words, h2c_words_list, category_counts). `stim`: the
    program runs under the external pin stimulus (stimulus.py).

    With threads=2 a second program for thread 1 is placed at .org 0x200
    (half the length of thread 0's) and the shared resources are partitioned
    (see Gen): flag bits 0..2 / 4..6 per thread with 3 / 7 as start handshakes
    the other thread may wait on, serializer unit 0 for thread 0 and unit 1
    for thread 1 (so no master/slave pairs, which need both units), and the
    FIFOs either by non-blocking ops only (odd seeds: the empty/full paths
    under contention) or by a per-thread quota of the pre-loaded H2C words and
    of the C2H depth that every FIFO op is charged to (even seeds: blocking
    POP/PUSH in both threads, which always find their word or slot)."""
    ops = set(ops)
    if threads == 1:
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, stim=stim, **gen_kwargs(ops))
        src = g0.generate()
        uses = dict(g0.uses)
    else:
        ops0 = ops - {"ser_slave"}
        if seed % 2 == 0:
            n0 = random.Random(seed ^ 0xF1F0).randint(0, h2c_words)
            fifo0 = dict(fifo_quota=(n0, FIFO_DEPTH // 2))
            fifo1 = dict(fifo_quota=(h2c_words - n0, FIFO_DEPTH - FIFO_DEPTH // 2))
        else:
            fifo0 = fifo1 = dict(blocking_fifo=False)
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, label_prefix="L", ser_units=(0,),
                 sig_bits=(0, 1, 2), handshake_bit=3, wait_bits=(7,), stim=stim, **fifo0, **gen_kwargs(ops0))
        g1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L", ser_units=(1,),
                 sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim, **fifo1, **gen_kwargs(ops0))
        src0 = g0.generate()
        src1 = g1.generate()
        n0 = len(tasm.assemble(src0))
        assert n0 <= T1_ORG, f"thread 0 program too long ({n0} words) for the .org {T1_ORG:#x} layout"
        src = src0 + f"\n.org {T1_ORG:#x}\n" + src1
        uses = dict(g0.uses)
        for k, v in g1.uses.items():
            uses["t1:" + k] = v
    words = tasm.assemble(src)
    assert len(words) <= DATA_WORD0, f"program image ({len(words)} words) overlaps the data area"
    rng = random.Random(seed ^ 0x5EED)
    h2c = [rng.getrandbits(32) for _ in range(h2c_words)]
    return src, words, h2c, uses


def irq_mask_for(seed):
    """The IRQ_MASK the harness writes before a seed's run (HOST.md CSR 0x0C:
    flag bits, C2H non-empty, any halted), so the IRQ line follows the
    program's IRQ instructions, pushes and halts on both sides."""
    return random.Random(seed ^ 0x1234).getrandbits(10)


def iss_machine(words, h2c, time0, threads=1, irq_mask=0):
    """An ISS loaded and started exactly as the RTL harness starts the DUT."""
    m = Machine()
    m.threads_used = threads
    m.load_words(words, 0)
    m.write_csr(CSR_IRQ_MASK, irq_mask)
    # Pad baseline of the RTL harness (PinBus): ui_in[7:3] = 0, uio released
    # (pull-up 1, the Machine default), host SPI pins at their idle levels.
    for i in range(19, 24):
        m.set_input(i, 0)
    m.set_input(16, 0)
    m.set_input(17, 1)
    m.set_input(18, 0)
    for w in h2c:
        assert m.push(w), "H2C pre-load exceeds the FIFO depth"
    m.write_csr(CSR_CTRL, RUN_WORD2 if threads == 2 else RUN_WORD)
    m.align_start(time0)
    m.time0 = time0
    return m


def iss_state(m):
    st = {
        "regs": m.regs(0)[1:],
        "pout": m.pout,
        "pincfg": m.pincfg,
        "haltcode": m.haltcode(0),
        "data": [m.read_word((DATA_WORD0 + i) * 4) for i in range(DATA_WORDS)],
    }
    if getattr(m, "threads_used", 1) == 2:
        st["regs1"] = m.regs(1)[1:]
        st["haltcode1"] = m.haltcode(1)
    st["pin_events"] = iss_pin_events(m)
    c2h = []
    while True:
        w = m.pop()
        if w is None:
            break
        c2h.append(w)
    st["c2h"] = c2h
    m.read_csr(CSR_STATUS)            # the RTL host polls STATUS while waiting for HALT (clears h2c_ovf)
    st["status"] = m.read_csr(CSR_STATUS)
    st["flags"] = m.read_csr(CSR_FLAGS)
    return st


def iss_run(words, h2c, time0, threads=1, schedule=None, irq_mask=0):
    m = iss_machine(words, h2c, time0, threads, irq_mask)
    if schedule is not None:
        iss_run_schedule(m, schedule, MAX_CYCLES)
    else:
        m.run_until_halted(MAX_CYCLES)
    assert m.halted(0), "ISS: thread 0 did not halt"
    assert threads == 1 or m.halted(1), "ISS: thread 1 did not halt"
    m.run(2)      # the pad edges the last HALT causes (the IRQ line's "any halted" source)
    return iss_state(m)


def iss_probe(time0):
    m = iss_machine(tasm.assemble(PROBE_SRC), [], time0)
    m.run_until_halted(20_000)
    assert m.halted(0)
    r = m.regs(0)
    return (r[1], r[2], r[3])


def calibrate(rtl_probe):
    """The ISS start time whose probe run matches the RTL's (r1, r2, r3), or None."""
    for t0 in range(0, 32):
        if iss_probe(t0) == tuple(rtl_probe):
            return t0
    return None


def iss_pin_events(m):
    """(TIME, pin, level) pad edges of the run, in TIME order; the events at
    the first tick only establish the initial levels and are dropped."""
    t0 = getattr(m, "time0", 0)
    return sorted((t, p, v) for (t, p, v) in m.pin_log if p in PAD_PINS and t > t0)


def rtl_pin_events(pins, offset):
    """PinBus (cycle, pin, level) events mapped to TIME with the anchor
    `offset` = time_q - pins.cycle read in the same cycle; pre-run events
    (reset, program load) have TIME <= 0 and are dropped."""
    return sorted((c + offset, p, v) for (c, p, v) in pins.events if p in PAD_PINS and c + offset > 0)


def compare_pin_events(exp, got, limit=6):
    if exp == got:
        return None
    n = min(len(exp), len(got))
    i = next((i for i in range(n) if exp[i] != got[i]), n)
    ctx = lambda ev: " ".join(f"({t},{p},{v})" for t, p, v in ev[max(0, i - 2):i + limit])
    return (f"pin_events differ at #{i} of {len(exp)}/{len(got)} (TIME,pin,level): "
            f"iss=[{ctx(exp)}] rtl=[{ctx(got)}]")


def compare(exp, got):
    diffs = []
    for k in COMPARE_KEYS:
        if k not in exp:
            continue
        if k == "pin_events":
            d = compare_pin_events(exp[k], got[k])
            if d:
                diffs.append(d)
            continue
        if exp[k] != got[k]:
            if isinstance(exp[k], list):
                if len(exp[k]) != len(got[k]):
                    diffs.append(f"{k}: iss has {len(exp[k])} entries, rtl {len(got[k])}: iss={[hex(x) for x in exp[k][:8]]} rtl={[hex(x) for x in got[k][:8]]}")
                else:
                    idx = [i for i, (a, b) in enumerate(zip(exp[k], got[k])) if a != b][:8]
                    diffs.append(f"{k} differs at {idx}: iss={[hex(exp[k][i]) for i in idx]} rtl={[hex(got[k][i]) for i in idx]}")
            else:
                diffs.append(f"{k}: iss={exp[k]:#x} rtl={got[k]:#x}")
    return diffs
