"""Side-by-side trace of one seed: the scalar ISS (tools/tempo/iss.py, with its
instruction trace and pad log) against one lane of the compiled netlist
(lanes.sim_cpu), cycle by cycle over a TIME window, with any named RTL
signal of the netlist (the generic netlist keeps ~390 RTL names: registers,
FIFOs, unit state, e.g. u_top.pout_q, u_top.u_core.pc_r[0], u_top.u_tio.*).

    python -m lanes.trace --seed 1941 [--threads 2] [--len 60] [--from 560] [--to 620]
                          [--signals u_top.pout_q,u_top.u_core.halted_r[0]] [--names PATTERN]

The netlist signal values printed at TIME t are the register values during
the cycle whose TIME is t (what the logic of that cycle sees). --names lists
the netlist names containing PATTERN.
"""
from __future__ import annotations

import argparse
import sys

from .paths import ROOT  # noqa: F401
from . import compare as cmp
from . import sim_cpu
from .jobs import make_job
from .netlist import load_program
from cosim.common import iss_machine, iss_state, MAX_CYCLES   # noqa: E402


def iss_side(job, time0=0, post=2):
    m = iss_machine(job.words, job.h2c, time0, job.threads, job.irq_mask)
    m._trace_enabled = True
    sch = job.schedule
    i = 0
    for _ in range(MAX_CYCLES):
        if all(th.halted or not th.run for th in m.threads):
            break
        while i < len(sch) and sch[i][0] <= m.time:
            m.set_input(sch[i][1], sch[i][2])
            i += 1
        m.step_cycle()
    m.run(post)
    return m


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.trace")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--from", dest="t0", type=int, default=0)
    ap.add_argument("--to", dest="t1", type=int, default=None)
    ap.add_argument("--signals", default="u_top.pout_q")
    ap.add_argument("--netlist", default="generic")
    ap.add_argument("--names", default=None, help="list netlist names containing this and exit")
    ap.add_argument("--src", action="store_true", help="print the program source")
    a = ap.parse_args(argv)
    prog = load_program(a.netlist)
    if a.names is not None:
        for n in sorted(prog.names):
            if a.names in n and (prog.names[n] >= 0).all():
                print(n, len(prog.names[n]))
        return 0
    job = make_job((a.seed, a.len, a.h2c, a.threads, None))
    if a.src:
        print(job.src)
    m = iss_side(job)
    exp = cmp.from_iss_state(iss_state(m))
    sigs = [s for s in a.signals.split(",") if s]
    for s in sigs:
        if s not in prog.names:
            sys.exit(f"no netlist signal {s!r} (try --names)")
    nl = sim_cpu.NetlistLanes(prog, 1, post_cycles=64, keep_events=True)
    nl.load(0, job.words, job.h2c, job.threads, job.irq_mask, job.schedule)
    rows = {}
    while nl.busy():
        t = int(nl.t[0])
        if t >= a.t0 and (a.t1 is None or t <= a.t1):
            rows[t] = [nl._get(s, 0) for s in sigs]
        nl.step()
    got = nl.result(0)
    iss_by_t = {}
    for line in m.trace_lines:
        t = int(line.split()[0][2:])
        iss_by_t.setdefault(t, []).append(line.split(" ", 1)[1])
    iss_pins = {}
    for (t, p, v) in exp["pin_events"]:
        iss_pins.setdefault(t, []).append(f"{p}={v}")
    net_pins = {}
    for (t, p, v) in got["pin_events"]:
        net_pins.setdefault(t, []).append(f"{p}={v}")
    t_end = a.t1 if a.t1 is not None else max(list(rows) + [0])
    print(f"seed {a.seed}: TIME | ISS retired | ISS pads | netlist pads | " + " ".join(sigs))
    for t in range(a.t0, t_end + 1):
        ins = iss_by_t.get(t, [])
        ip, np_ = iss_pins.get(t, []), net_pins.get(t, [])
        vals = rows.get(t)
        mark = " <<" if ip != np_ else ""
        if not ins and not ip and not np_ and (vals is None or (t - 1 in rows and rows[t - 1] == vals)):
            continue
        sv = " ".join(f"{v:#x}" for v in vals) if vals else ""
        print(f"{t:6d} | {'; '.join(ins):60s} | {' '.join(ip):14s} | {' '.join(np_):14s} | {sv}{mark}")
    d = cmp.compare(exp, got)
    print("\ncompare:", "; ".join(d) if d else "match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
