#!/usr/bin/env python3
"""Instruction coverage of the co-simulation's random programs (generated as
the harness does by default: two FIFO regimes, external stimulus, a random
IRQ_MASK): for a seed range, which mnemonics the programs contain (static,
assembled words) and retire on the ISS (dynamic, per thread), plus the outcomes that
matter for the blocking and conditional instructions: event or timeout for
WAITE/WAITP, success or TO for PUSHNB/POPNB, blocked attempts of the blocking
ops, taken or not for branches, watcher conditions and enables, WAITE/WAITP
with and without a timeout register, SOUT/SIN lengths.

Usage: python3 test/cosim/coverage.py [--seeds 200] [--seed0 1] [--len 60]
                                      [--ops all] [--threads 1,2] [--h2c 3]
"""
import argparse
import collections
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "test"))

from tools.tempo import isa                                       # noqa: E402
from cosim.common import make_program, iss_machine, ALL_OPS, MAX_CYCLES, irq_mask_for   # noqa: E402
from cosim.stimulus import make_schedule, iss_run_schedule                            # noqa: E402

BRANCHES = {"BEQ", "BNE", "BLT", "BGE", "BLTU", "BGEU", "BBS", "BBC", "BTO", "BNTO", "DJNZ"}
WAITS = {"WAITE", "WAITP", "PUSHNB", "POPNB", "SIN"}


def instrument(m, retired, details, blocked):
    table = m._exec_table
    for name, h in list(table.items()):
        def wrap(h=h, name=name):
            def w(mm, tid, dec, first):
                out = h(mm, tid, dec, first)
                th = mm.threads[tid]
                if not out.done:
                    blocked[name] += 1
                    return out
                retired[(tid, name)] += 1
                ops = dec.operands
                if name in ("WAITE", "WAITP"):
                    details[(name, "timeout" if th.to_flag else "event")] += 1
                    details[(name, "rs=r0" if ops.get("rs", 0) == 0 else "rs=timeout")] += 1
                elif name in ("PUSHNB", "POPNB"):
                    details[(name, "TO" if th.to_flag else "ok")] += 1
                elif name in BRANCHES:
                    details[(name, "taken" if out.pc is not None else "not taken")] += 1
                elif name == "WATCH":
                    details[(name, f"cond={ops['cond']}", "enable" if ops["enable"] else "disable")] += 1
                elif name in ("SOUT", "SIN"):
                    nb = ops["nbits"]
                    details[(name, "nbits=1" if nb == 1 else "nbits=2..8" if nb <= 8 else "nbits=9..31" if nb < 32 else "nbits=32")] += 1
                elif name == "CRCFEED":
                    details[(name, f"n={ops['n']}")] += 1
                elif name == "SCFG":
                    v = th.read(ops["rs"])
                    details[(name, f"linecode={(v >> 22) & 3}", "clk_src" if (v >> 17) & 1 else "clk_gen" if (v >> 18) & 1 else "timeline")] += 1
                return out
            return w
        table[name] = wrap()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=200)
    ap.add_argument("--seed0", type=int, default=1)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--ops", default="all")
    ap.add_argument("--threads", default="1,2")
    ap.add_argument("--h2c", type=int, default=3)
    a = ap.parse_args()
    ops = set(ALL_OPS) if a.ops == "all" else set(a.ops.split(","))
    static = collections.Counter()
    retired = collections.Counter()
    details = collections.Counter()
    blocked = collections.Counter()
    cycles = 0
    for threads in [int(x) for x in a.threads.split(",")]:
        for seed in range(a.seed0, a.seed0 + a.seeds):
            src, words, h2c, uses = make_program(seed, a.len, ops, a.h2c, threads, stim=True)
            for w in words:
                if w:
                    static[isa.decode(w).mnemonic] += 1
            m = iss_machine(words, h2c, 0, threads, irq_mask_for(seed))
            instrument(m, retired, details, blocked)
            iss_run_schedule(m, make_schedule(seed, MAX_CYCLES), MAX_CYCLES)
            assert m.halted(0) and (threads == 1 or m.halted(1)), f"seed {seed} threads {threads} did not halt"
            cycles += m.time
    allm = [d.mnemonic for d in isa.OPCODE_TABLE]
    print(f"{a.seeds} seeds x threads {a.threads}, {a.len} steps, ops {a.ops}: {sum(static.values())} instruction words, "
          f"{sum(retired.values())} retired in {cycles} cycles")
    print(f"{'mnemonic':10s} {'static':>7s} {'retired t0':>11s} {'t1':>7s} {'blocked':>8s}")
    for mn in allm:
        r0, r1 = retired[(0, mn)], retired[(1, mn)]
        flag = "" if (r0 + r1) else "   <-- never retired"
        print(f"{mn:10s} {static[mn]:7d} {r0:11d} {r1:7d} {blocked[mn]:8d}{flag}")
    never = [mn for mn in allm if retired[(0, mn)] + retired[(1, mn)] == 0]
    print(f"\nnever retired: {', '.join(never) if never else 'none'}")
    print("\noutcomes:")
    for key in sorted(details):
        print("  " + " ".join(key) + f": {details[key]}")


if __name__ == "__main__":
    main()
