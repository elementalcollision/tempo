"""Recover RTL names a netlist lost, by simulation.

The signoff netlist keeps most register names (vectors split bit by bit, which
lanes.netlist reassembles), but some flops come out of placement and
resizing under generated names; POUT[15:10] (`u_top.pout_q[10..15]`) is one.
Both netlists come from the same RTL and are cycle-equivalent at the flops,
so a named register bit of the generic netlist has, in the signoff netlist, a
flop whose value is the same in every lane in every cycle. recover() runs both
netlists on the same programs and matches per-flop trace signatures; a name
is added only if exactly one signature class matches, and each recovered bit
is checked once more on fresh programs (verify()).
"""
from __future__ import annotations

import numpy as np

from . import sim_cpu
from .jobs import run_chunk

_K = np.uint64(0x9E3779B97F4A7C15)


def _programs(seeds):
    return run_chunk((list(seeds), 60, 3, 2, 30_000, 1, 0, 64))


def _signatures(prog, packets, nets, cycles):
    """64-bit signature per net of its value in every lane in every cycle."""
    W = max(1, (len(packets) + 63) // 64)
    nl = sim_cpu.NetlistLanes(prog, W, post_cycles=64, max_cycles=30_000)
    for lane, p in enumerate(packets):
        nl.load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed)
    sig = np.zeros(len(nets), np.uint64)
    nets = np.asarray(nets)
    with np.errstate(over="ignore"):
        for _ in range(cycles):
            nl.step()
            rows = nl.sim.V[nets]                                          # [k, W] (state after the edge)
            h = np.zeros(len(nets), np.uint64)
            for w in range(rows.shape[1]):
                h = (h ^ rows[:, w]) * _K
            sig = (sig ^ h) * _K + np.uint64(1)
    return sig


def recover(target, ref, names, seeds=range(1, 129), cycles=3000):
    """{name: nets in `target`} for the bits of `names` missing in `target`,
    matched against their nets in `ref` (a compiled program where they exist)."""
    want = []                       # (name, bit, ref net)
    for nm in names:
        rn = ref.names[nm]
        tn = target.names.get(nm)
        for b, net in enumerate(rn):
            if tn is None or b >= len(tn) or tn[b] < 0:
                want.append((nm, b, int(net)))
    const = [w for w in want if w[2] in (0, 1)]           # constant in the reference: constant here
    want = [w for w in want if w[2] not in (0, 1)]
    if not want and not const:
        return {}
    out = {}
    for nm, b, net in const:
        out.setdefault(nm, {})[b] = net
    pk = _programs(seeds) if want else []
    rsig = _signatures(ref, pk, [w[2] for w in want] + [0, 1], cycles) if want else []
    const_sig = {int(x) for x in rsig[-2:]} if want else set()     # traces of a constant 0 / 1
    rsig = rsig[:-2] if want else []
    tnets = np.arange(target.q_lo, target.q_hi)
    tsig = _signatures(target, pk, tnets, cycles) if want else []
    by = {}
    for i, s in enumerate(tsig):
        by.setdefault(int(s), []).append(int(tnets[i]))
    ambiguous = {}
    for (nm, b, _), s in zip(want, rsig):
        if int(s) in const_sig:
            raise ValueError(f"{nm}[{b}]: constant in every recovery program, so its trace names no flop "
                             "(recover with programs that toggle it)")
        cand = by.get(int(s), [])
        if not cand:
            raise ValueError(f"{nm}[{b}]: no flop of the target netlist has its trace")
        if len(cand) > 1:          # duplicated flops trace alike; any of them carries the value
            ambiguous[f"{nm}[{b}]"] = cand
        out.setdefault(nm, {})[b] = cand[0]
    recover.ambiguous = ambiguous
    res = {}
    for nm, bits in out.items():
        cur = list(target.names.get(nm, []))
        n = len(ref.names[nm])
        cur += [-1] * (n - len(cur))
        for b, net in bits.items():
            cur[b] = net
        res[nm] = np.array(cur, dtype=np.int64)
    return res


def verify(target, ref, names, seeds=range(1001, 1065), cycles=3000):
    """True if every bit of `names` has the same trace in both netlists on fresh programs."""
    pk = _programs(seeds)
    rn = np.concatenate([ref.names[n] for n in names])
    tn = np.concatenate([target.names[n] for n in names])
    ok = (tn >= 0) & (rn >= 0)
    return bool(np.array_equal(_signatures(ref, pk, rn[ok], cycles), _signatures(target, pk, tn[ok], cycles)))
