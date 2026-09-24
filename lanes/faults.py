"""M6b: parallel fault simulation on the GPU. Stuck-at faults planted one per
lane group (a 32-lane word) in one compiled netlist, every group running the
same random programs; a fault is detected when any of its lanes ends in a
different compared state (readout vector incl. the pad-edge hash) than the
fault-free lanes, or does not halt.

    python -m lanes.faults [--sites 2048] [--rounds 8] [--netlist generic] [--seed 1]

Sites are a random sample of the netlist's gate outputs; each gets a
stuck-at-0 and a stuck-at-1 fault. Round r runs 32 fresh programs in every
group (seeds 32 r + 1 .. 32 r + 32 of the co-simulation generator); the
report gives the cumulative fraction of faults detected after each round.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import numpy as np

from .paths import ROOT
from . import sim_cpu
from .jobs import run_chunk
from .netlist import load_program

OUT = ROOT / "lanes" / "build" / "faults"
LIVE = (sim_cpu.BOOT, sim_cpu.RUN, sim_cpu.POST)


def attribute(prog, sites):
    """Count faults by the modules whose registers their same-cycle fan-out
    reaches (u_top.u_host, u_top.u_core, ...; a fault counts once for each
    module; "outputs only" if it reaches no register, "unnamed" if no reached
    register has an RTL name)."""
    import collections
    users = collections.defaultdict(list)
    for g in prog.pre + prog.groups:
        for i in range(g.hi - g.lo):
            out = g.lo + i
            for arr in (g.a, g.b, g.s):
                if arr is not None:
                    users[int(arr[i])].append(out)
    dflop = collections.defaultdict(list)
    for k, d in enumerate(prog.d):
        dflop[int(d)].append(prog.q_lo + k)
    for port in ("A_ADDR", "A_DIN", "A_BM", "A_WEN", "A_REN", "A_MEN"):
        for n in prog.mem.get(port, []):
            dflop[int(n)].append("sram")
    qname = {}
    for nm, ns in prog.names.items():
        for n in ns:
            if prog.q_lo <= n < prog.q_hi and n not in qname:
                qname[int(n)] = nm
    out = collections.Counter()
    for n in sites:
        seen, stack, mods = {n}, [n], set()
        while stack:
            x = stack.pop()
            for q in dflop.get(x, []):
                if q == "sram":
                    mods.add("u_top.u_mem (SRAM)")
                elif q in qname:
                    parts = qname[q].replace("$flatten\\", "").replace("\\", "").split(".")
                    mods.add(".".join(parts[:2]) if len(parts) > 2 else "u_top (glue)")
                else:
                    mods.add("unnamed")
            for u in users.get(x, []):
                if u not in seen:
                    seen.add(u)
                    stack.append(u)
        named = [m for m in mods if m != "unnamed"]
        for m in named:
            out[m] += 1
        if not named:
            out["unnamed" if mods else "outputs only"] += 1
    return dict(out.most_common())


def main(argv=None):
    from . import sim_mlx
    ap = argparse.ArgumentParser(prog="python -m lanes.faults")
    ap.add_argument("--sites", type=int, default=2048)
    ap.add_argument("--rounds", type=int, default=8)
    ap.add_argument("--netlist", default="generic")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--golden", type=int, default=4, help="fault-free 32-lane groups")
    ap.add_argument("--max-cycles", type=int, default=10_000)
    a = ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    prog = load_program(a.netlist)
    rng = np.random.default_rng(a.seed)
    comb = np.concatenate([np.arange(g.lo, g.hi) for g in prog.pre + prog.groups])
    sites = np.sort(rng.choice(comb, size=min(a.sites, len(comb)), replace=False))
    nfault = 2 * len(sites)
    words = a.golden + nfault
    words += (-words) % 2                       # whole 64-lane words for W
    L = 32 * words
    eng = sim_mlx.MlxLanes(prog, L // 64, post_cycles=64, max_cycles=a.max_cycles, K=256, fault_sites=sites)
    # group g: golden for g < golden, else fault f = g - golden: site f // 2 stuck at f % 2
    for f in range(nfault):
        eng.set_fault(f // 2, a.golden + f, f % 2)
    print(f"{a.netlist}: {len(sites)} sites x 2 stuck-at faults, {a.golden} golden groups, {L} lanes; "
          f"kernel ready in {time.perf_counter() - t0:.0f} s", flush=True)
    detected = np.zeros(nfault, bool)
    hung = np.zeros(nfault, bool)
    first_round = np.full(nfault, -1)
    curve = []
    for r in range(a.rounds):
        seeds = list(range(32 * r + 1, 32 * r + 33))
        pk = run_chunk((seeds, 60, 3, 2, 16384, 1, 0, 32))
        for g in range(words):
            for j, p in enumerate(pk):
                eng.load_arrays(32 * g + j, p.words, p.wave, p.sch, p.threads, p.seed)
        tr = time.perf_counter()
        while np.isin(eng.state, LIVE).any():
            eng.step(256)
        st = eng.state.reshape(words, 32)
        vec = eng.result_vectors(np.arange(L)).reshape(words, 32, -1)
        gold = vec[0]
        if not all(np.array_equal(vec[g], gold) for g in range(a.golden)) or not (st[:a.golden] == sim_cpu.DONE).all():
            raise RuntimeError("golden groups disagree")
        fv = vec[a.golden:a.golden + nfault]
        fst = st[a.golden:a.golden + nfault]
        det = (fst != sim_cpu.DONE).any(axis=1) | (fv != gold[None]).any(axis=(1, 2))
        hung |= (fst == sim_cpu.TIMEOUT).any(axis=1)
        new = det & ~detected
        first_round[new] = r
        detected |= det
        curve.append(round(float(detected.mean()), 4))
        print(f"round {r + 1}: {32 * (r + 1)} programs, {int(detected.sum())}/{nfault} faults detected "
              f"({detected.mean():.1%}), {int(new.sum())} new, round {time.perf_counter() - tr:.0f} s", flush=True)
    und = [(int(sites[f // 2]), int(f % 2)) for f in np.nonzero(~detected)[0]]
    names = {}
    for nm, nets in prog.names.items():
        for b, n in enumerate(nets):
            if n >= 0:
                names.setdefault(int(n), f"{nm}[{b}]")
    summary = {"netlist": a.netlist, "netlist_digest": prog.stats["source_digest"],
               "netlist_sources": prog.stats["sources"], "sites": len(sites), "faults": nfault, "rounds": a.rounds,
               "programs_per_fault": 32 * a.rounds, "detected": int(detected.sum()), "hung": int(hung.sum()),
               "curve": curve, "undetected_named": [(names[s], v) for s, v in und if s in names][:200],
               "undetected": len(und), "wall_s": round(time.perf_counter() - t0, 1)}
    summary["undetected_by_module"] = attribute(prog, [s for s, _ in und])
    summary["detected_by_module"] = attribute(prog, [int(sites[f // 2]) for f in np.nonzero(detected)[0]])
    np.savez_compressed(OUT / f"faults_{a.netlist}.npz", sites=sites, detected=detected, hung=hung,
                        first_round=first_round)
    (OUT / f"faults_{a.netlist}.json").write_text(json.dumps(summary, indent=1))
    print("undetected faults by the registers they reach: "
          + ", ".join(f"{k} {v}" for k, v in summary["undetected_by_module"].items()))
    print(f"\n{summary['detected']}/{nfault} stuck-at faults detected with {32 * a.rounds} programs "
          f"({summary['detected'] / nfault:.1%}; {summary['hung']} by a hang); curve {curve}; {summary['wall_s']} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
