"""The compiled netlist on the Apple GPU: one MLX custom Metal kernel
(mx.fast.metal_kernel) that runs K whole cycles of every lane per launch,
the lane machinery included, so a run stays on the GPU and the host only
refills finished lanes and reads their results.

Layout: 32 lanes per uint32 word (NT = L / 32 words). Every buffer is an MLX
array updated in place by the kernel (its Metal pointers are const_cast) and
read and written by the host through a zero-copy numpy view (unified memory):

    st    uint32 [2][NS][NT]  flop state + the SRAM read register; between launches only half
                              `par` is valid (the kernel double-buffers in its working copy
                              wk and writes back only the final half)
    mem   uint32 [L][1024]    per-lane SRAM
    dout  uint32 [L]          per-lane SRAM read register (the words behind the dout planes)
    ctl   int32  [NF][L]      per-lane control (state, cycle, boot length, TIME, ...)
    hsh   uint64 [L]          per-lane pad-edge hash (lanes.events)
    wave  uint8  [L][WMAX]    per-lane boot waveform (lanes.host)
    sch   uint32 [L][EMAX]    per-lane stimulus events, t << 4 | pin << 1 | level
    prev  uint32 [15][NT]     pad levels of the previous cycle
    wk    uint4  [2][NQ][NT]  the kernel's copy of the flops of st during a launch (Comb's layout)

A threadgroup is PARTS SIMD groups (32 threads each) over the same 32 words
(1,024 lanes): the logic of a cycle is split into PARTS straight-line blocks
(Comb: the flops' next-state cones partitioned between the SIMD groups, the
gates two blocks share evaluated in both), and the lane machinery runs one lane
per thread. A launch copies the current half of st into wk (the flops, each
block's grouped by fours so that a block reads and writes them with uint4
loads and stores) and threadgroup memory (the read register and the previous
pad levels), runs K cycles there and copies the last half back into st.

A cycle does exactly what lanes.sim_cpu.NetlistLanes._cycle does (the two are
compared bit for bit by lanes/tests/test_sim_mlx.py): stimulus and boot
waveform per lane into the input planes (ballots into threadgroup memory);
the gates, one block per SIMD group, each gate a local, each flop's D stored
into the next half with its quad; pad sampling and edge hashing; TIME from the
time_rst pulse; the SRAM (writes, then reads, per lane) and the read register
planes; then the lane state machine on the state after the edge. Two
threadgroup barriers per cycle separate the logic from the machinery.

Why (2026-09-21, M5 Max): the previous kernel, one thread per word evaluating
all ~22,900 gates, was bound by the latency of its ~2,800 scalar state loads
per cycle (aliasing them to a few cache-resident rows made it 4x faster) and
ran only NT threads (16 SIMD groups at 16,384 lanes). Splitting a word's logic
over 16 SIMD groups, balancing gates plus state reads between them, and reading
the state as uint4 quads made a 256-cycle step 10x faster at 16,384 lanes.
"""
from __future__ import annotations

import hashlib
import sys

import numpy as np

from . import host
from .netlist import OPS, Program
from .sim_cpu import (IDLE, BOOT, RUN, POST, DONE, TIMEOUT, NO_TIME, PAD_PINS, STIM_PINS, DATA_WORD0,
                      DATA_WORDS, STATE_NAMES, pack_schedule, batch_plan, clear_lanes)  # noqa: F401

# control fields (ctl rows)
F_STATE, F_CYCLE, F_BOOTLEN, F_T, F_RUNC, F_POSTL, F_THREADS, F_STIM, F_SPTR, F_SN, F_NEV = range(11)
NF = 11
NO_TIME32 = -(1 << 30)
PARTS = 16           # SIMD groups per threadgroup sharing one cycle's logic (Comb)
ALPHA = 2            # partition weight of a state word read, in gates (Comb)


# ==========================================================================
# code generation
# ==========================================================================

def _gates(prog):
    g = {}
    for gr in prog.pre + prog.groups:
        op = OPS[gr.op]
        for i in range(gr.hi - gr.lo):
            ins = [int(gr.a[i])]
            if gr.b is not None:
                ins.append(int(gr.b[i]))
            if gr.s is not None:
                ins.append(int(gr.s[i]))
            g[gr.lo + i] = (op, ins)
    return g


def _expr(op, a):
    if op == "NOT":
        return f"~{a[0]}"
    if op == "AND":
        return f"{a[0]} & {a[1]}"
    if op == "OR":
        return f"{a[0]} | {a[1]}"
    if op == "XOR":
        return f"{a[0]} ^ {a[1]}"
    if op == "NAND":
        return f"~({a[0]} & {a[1]})"
    if op == "NOR":
        return f"~({a[0]} | {a[1]})"
    if op == "XNOR":
        return f"~({a[0]} ^ {a[1]})"
    if op == "ANDNOT":
        return f"{a[0]} & ~{a[1]}"
    if op == "ORNOT":
        return f"{a[0]} | ~{a[1]}"
    if op == "MUX":                 # s ? b : a
        return f"{a[0]} ^ (({a[0]} ^ {a[1]}) & {a[2]})"
    raise ValueError(op)


def _cones(prog, gates, roots, alpha=0):
    """The combinational cone of every root net as a bitset (Python int): bit i
    for the i-th gate in net order, and, with alpha > 0, alpha bits for every
    state word the cone reads (so that a popcount weighs a load as alpha
    gates). A uio_in net counts as the cones of its pad's output enable and
    output (the pad resolution the kernel computes from them)."""
    uio = {int(n): i for i, n in enumerate(prog.inputs["uio_in"])}
    oe, out = prog.outputs["uio_oe"], prog.outputs["uio_out"]
    gi = {n: i for i, n in enumerate(sorted(gates))}
    G, NS = len(gi), prog.dout_hi - prog.q_lo
    rep = sum(1 << (G + c * NS) for c in range(alpha))
    cone = {}
    for r in roots:
        stack = [r]
        while stack:
            x = stack[-1]
            if x in cone:
                stack.pop()
                continue
            if x in uio:
                deps, own = (int(oe[uio[x]]), int(out[uio[x]])), 0
            elif x in gates:
                deps, own = gates[x][1], 1 << gi[x]
            else:
                cone[x] = rep << (x - prog.q_lo) if prog.q_lo <= x < prog.dout_hi else 0
                stack.pop()
                continue
            pend = [d for d in deps if d not in cone]
            if pend:
                stack.extend(pend)
                continue
            c = own
            for d in deps:
                c |= cone[d]
            cone[x] = c
            stack.pop()
    return [cone[r] for r in roots]


def _greedy(cones, parts, cap, order):
    U, load, asg = [0] * parts, [0] * parts, [0] * len(cones)
    for i in order:
        c = cones[i]
        best = None
        for p in range(parts):
            nu = U[p] | c
            nl = nu.bit_count()
            key = (0, nl - load[p], load[p]) if nl <= cap else (1, nl, load[p])
            if best is None or key < best[0]:
                best = (key, p, nu, nl)
        _, p, U[p], load[p] = best
        asg[i] = p
    return asg, load


def _refine(cones, parts, asg, cap, sweeps=50):
    """Single-root moves, in sweeps over the roots, each to the part where it
    adds the least work if that is less than the work only it needs in its own
    part, never above `cap` in any part: lowers the total work (duplicated
    gates and state reads) the greedy assignment leaves. Deterministic."""
    width = max(c.bit_length() for c in cones)
    idx = [np.flatnonzero(np.unpackbits(np.frombuffer(c.to_bytes((width + 7) // 8, "little"), np.uint8),
                                        bitorder="little")).astype(np.int32) for c in cones]
    cnt = np.zeros((parts, width), np.int32)          # roots of each part whose cone holds each element
    for i, p in enumerate(asg):
        cnt[p, idx[i]] += 1
    load = (cnt > 0).sum(axis=1)
    big = np.int64(1) << 40
    for _ in range(sweeps):
        moved = 0
        for i, ci in enumerate(idx):
            p = asg[i]
            own = int((cnt[p, ci] == 1).sum())
            if own == 0:
                continue
            add = (cnt[:, ci] == 0).sum(axis=1).astype(np.int64)
            add[p] = big
            add[load + add > cap] = big
            q = int(np.argmin(add))
            if add[q] < own:
                cnt[p, ci] -= 1
                cnt[q, ci] += 1
                load[p] -= own
                load[q] += int(add[q])
                asg[i] = q
                moved += 1
        if not moved:
            break
    return asg, [int(x) for x in load]


def partition(cones, parts, slack=1.1):
    """Assign every root to one of `parts` parts so that the largest union of
    cones in a part (the work that part does) is small, and then the total:
    roots in order of decreasing cone, each to the part it adds the least new
    work to among those that stay within a capacity, the capacity found by
    bisection; then _refine within `slack` times that capacity. Deterministic.
    Returns (part of each root, work per part)."""
    total = 0
    for c in cones:
        total |= c
    total = total.bit_count()
    if parts == 1:
        return [0] * len(cones), [total]
    sizes = [c.bit_count() for c in cones]
    order = sorted(range(len(cones)), key=lambda i: (-sizes[i], i))
    lo, hi = max(max(sizes), -(-total // parts)), total
    best = None
    while lo < hi:
        cap = (lo + hi) // 2
        asg, load = _greedy(cones, parts, cap, order)
        if best is None or max(load) < max(best[1]):
            best = (asg, load)
        if max(load) <= cap:
            hi = cap
        else:
            lo = cap + 1
    asg, load = _greedy(cones, parts, lo, order)
    if best is None or max(load) < max(best[1]):
        best = (asg, load)
    asg, load = best
    return _refine(cones, parts, list(asg), int(max(load) * slack))


# the outputs the lane machinery reads, in the order of the kernel's XO slots
def _mach_roots(prog):
    uo = prog.outputs["uo_out"]
    r = [int(n) for n in prog.inputs["uio_in"]] + [int(n) for n in uo[1:8]]
    for port in ("A_MEN", "A_WEN", "A_REN", "A_ADDR", "A_DIN", "A_BM"):
        r += [int(n) for n in prog.mem[port]]
    return r


N_XI = 9            # XI slots: ui_in[0..7], rst_n
XO_PAD, XO_MEN, XO_WEN, XO_REN, XO_ADDR, XO_DIN, XO_BM, N_XO = 0, 15, 16, 17, 18, 28, 60, 92


def _check_xo(prog):
    """The XO slot layout above assumes these port widths; another netlist must not silently shift them."""
    widths = [len(prog.mem[p]) for p in ("A_MEN", "A_WEN", "A_REN", "A_ADDR", "A_DIN", "A_BM")]
    if (widths != [1, 1, 1, 10, 32, 32] or len(prog.inputs["uio_in"]) != 8
            or len(prog.outputs["uo_out"]) != 8 or len(_mach_roots(prog)) != N_XO):
        raise ValueError(f"netlist ports do not fit the kernel's XO slots (SRAM widths {widths}, "
                         f"{len(prog.inputs['uio_in'])} uio, {len(prog.outputs['uo_out'])} uo)")


class Comb:
    """One cycle's logic as `parts` straight-line Metal blocks, one per SIMD
    group of a threadgroup, and the kernel's working layout of the state.

    blocks[p]: SIMD group p's code. It evaluates the cones of the roots
    partition() gave it (flop D's, and the outputs the lane machinery reads,
    stored to the XO threadgroup slots), each gate a local in depth-first
    order; gates shared by the cones of two blocks are evaluated in both.
    Inputs come from the XI threadgroup slots, the SRAM read register from
    the XD threadgroup slots (it stays there during a launch).

    The flops are held during a launch in the working layout: work row i is
    word i % 4 of the uint4 at quad i // 4 (per 32-lane word: [quad][word][4]
    uint32; nq quads). rows[i] is the flop (state row, index into [q_lo,
    q_hi)) at work row i, or -1 for padding; wpos is the inverse. The flops
    each block stores are laid out together, padded to whole quads, so a
    block stores whole uint4's (`nwq[q * NW]`) and reads a quad with one uint4
    load (`crq[q * NW]`) at its first use. Within a block's flops, rows read by
    the same blocks sit together.

    fault_sites: combinational nets whose value is forced per thread (32-lane
    word) through the `flt` input, (v & flt[2k]) | flt[2k+1], right where it
    is computed (in every block that computes it), so every reader sees the
    faulty value."""

    def __init__(self, prog, fault_sites=(), parts=1, alpha=0):
        gates = _gates(prog)
        fidx = {int(n): k for k, n in enumerate(fault_sites)}
        for n in fidx:
            if n not in gates:
                raise ValueError(f"fault site {n} is not a gate output")
        q_lo, dout_hi = prog.q_lo, prog.dout_hi
        nfl, ns = len(prog.d), dout_hi - q_lo
        innames = {}
        ui = prog.inputs["ui_in"]
        for i in range(8):
            innames[int(ui[i])] = (f"I_ui{i}", i)
        innames[int(prog.inputs["rst_n"][0])] = ("I_rstn", 8)
        const = {0: "0u", 1: "0xFFFFFFFFu"}
        for p in ("ena",):
            if p in prog.inputs:
                const[int(prog.inputs[p][0])] = "0xFFFFFFFFu"
        if "clk" in prog.inputs:
            const[int(prog.inputs["clk"][0])] = "0u"
        uio = {int(n): i for i, n in enumerate(prog.inputs["uio_in"])}
        oe, out = prog.outputs["uio_oe"], prog.outputs["uio_out"]

        def deps(n):
            if n in uio:
                return (int(oe[uio[n]]), int(out[uio[n]]))
            return gates[n][1]

        def is_state(n):
            return q_lo <= n < dout_hi

        # roots: flop k's D, then the machinery's outputs
        _check_xo(prog)
        mach = _mach_roots(prog)
        roots = [int(d) for d in prog.d] + mach
        cones = _cones(prog, gates, roots, alpha)
        asg, self.load = partition(cones, parts)

        # the state rows each block reads
        reads = [0] * parts
        for p in range(parts):
            seen, stack = set(), [r for i, r in enumerate(roots) if asg[i] == p]
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                if x in gates or x in uio:
                    stack.extend(deps(x))
                elif is_state(x):
                    reads[p] |= 1 << (x - q_lo)
        readers = [sum(1 << p for p in range(parts) if (reads[p] >> r) & 1) for r in range(ns)]
        # the working layout of the flops: each block's (by the blocks that read them), padded to quads
        rows = []
        for p in range(parts):
            mine = sorted((k for k in range(nfl) if asg[k] == p), key=lambda r: (readers[r], r))
            rows += mine + [-1] * (-len(mine) % 4)
        self.rows = rows
        self.nq = len(rows) // 4
        wpos = {r: i for i, r in enumerate(rows) if r >= 0}
        self.wpos = wpos

        self.blocks = []
        for p in range(parts):
            lines, used_in, done, loaded = [], set(), set(), set()

            def name(n):
                if n in const:
                    return const[n]
                if n in innames:
                    used_in.add(n)
                    return innames[n][0]
                if n in uio:
                    return f"I_uio{uio[n]}"
                if n >= prog.dout_lo and is_state(n):
                    return f"XD[{n - prog.dout_lo}][j]"
                if is_state(n):
                    q, c = divmod(wpos[n - q_lo], 4)
                    if q not in loaded:
                        loaded.add(q)
                        lines.append(f"const uint4 Q{q} = crq[{q}u * NW];")
                    return f"Q{q}.{'xyzw'[c]}"
                return f"v{n}"

            def emit(root):
                stack = [root]
                while stack:
                    n = stack[-1]
                    if n in done or not (n in gates or n in uio):
                        stack.pop()
                        continue
                    pend = [x for x in deps(n) if (x in gates or x in uio) and x not in done]
                    if pend:
                        stack.extend(pend)
                        continue
                    if n in uio:
                        a, b = name(int(oe[uio[n]])), name(int(out[uio[n]]))
                        lines.append(f"const uint I_uio{uio[n]} = ({a} & {b}) | ~{a};")
                    else:
                        op, ins = gates[n]
                        e = _expr(op, [name(x) for x in ins])
                        if n in fidx:
                            k = fidx[n]
                            lines.append(f"uint v{n} = {e};")
                            lines.append(f"v{n} = (v{n} & flt[{2 * k}u * NW + wr]) | flt[{2 * k + 1}u * NW + wr];")
                        else:
                            lines.append(f"const uint v{n} = {e};")
                    done.add(n)
                    stack.pop()

            # this block's quads of flops, in layout order: each quad's D's, then one uint4 store
            for q in range(self.nq):
                quad = rows[4 * q:4 * q + 4]
                if not any(0 <= r < nfl and asg[r] == p for r in quad):
                    continue
                vals = []
                for r in quad:
                    if r < 0:
                        vals.append("0u")
                    else:
                        emit(roots[r])
                        vals.append(name(roots[r]))
                lines.append(f"nwq[{q}u * NW] = uint4({', '.join(vals)});")
            for s, n in enumerate(mach):
                if asg[nfl + s] == p:
                    emit(n)
                    lines.append(f"XO[{s}][j] = {name(n)};")
            head = [f"const uint {innames[n][0]} = XI[{innames[n][1]}][j];"
                    for n in sorted(used_in, key=lambda n: innames[n][1])]
            self.blocks.append(head + lines)


def gen_comb(prog, fault_sites=(), parts=1, alpha=0):
    """Comb(...): the blocks and the working layout (see Comb)."""
    return Comb(prog, fault_sites, parts, alpha)


_HELPERS = r"""
constant uint IDLE_ = 0, BOOT_ = 1, RUN_ = 2, POST_ = 3, DONE_ = 4, TIMEOUT_ = 5;

inline ulong mix64(ulong x) {
    x ^= x >> 30; x *= 0xBF58476D1CE4E5B9ul;
    x ^= x >> 27; x *= 0x94D049BB133111EBul;
    x ^= x >> 31;
    return x;
}

inline uint ballot(bool p) { return uint(static_cast<simd_vote::vote_t>(simd_ballot(p))); }
"""


def gen_source(prog, fault_sites=(), parts=1, alpha=0):
    """(header, body) of the kernel, and the Comb.

    32 lanes per uint32 word. A threadgroup is `parts` SIMD groups over the
    same 32 words, 1,024 lanes (thread j of every SIMD group: word 32 g + j).
    The launch first copies the current half of `st` ([2][NS][NW], the host's
    layout) into the working layout `wk` ([2][nq][NW] uint4, Comb; the flops)
    and the XD threadgroup slots (the read register), and `prev` into XP, runs
    K cycles there and copies the last half back. Per cycle:

      1. inputs: every thread steps the stimulus and boot waveform of its lanes
         (lane 32 c + j of the threadgroup for its chunks c = sg, sg + parts, ...)
         and the SIMD group ballots the input bits into the XI word slots;
      2. the logic: SIMD group p runs Comb block p (D's to the next half, the
         machinery's outputs to the XO word slots);
      3. per lane again: pads and edge hash, TIME, SRAM, the read-register
         planes (ballots), the lane state machine.

    with a threadgroup barrier before 2 (threadgroup memory: 2 reads the
    flops written before the barrier after the previous 2) and one after it
    (threadgroup and device memory). A lane is handled by the same thread in 1
    and 3, a word's pad levels by the same SIMD group."""
    cb = gen_comb(prog, fault_sites, parts, alpha)
    n = prog.names
    q_lo = prog.q_lo
    rows, wpos, nq = cb.rows, cb.wpos, cb.nq

    def wrow(net_or_row, half):
        """The uint32 of state row r in this thread's word (wg) of a working half."""
        q, c = divmod(wpos[net_or_row], 4)
        return f"{half}[({q}u * NW + wg) * 4u + {c}u]"

    h0 = int(n["u_top.u_core.halted_r[0]"][0]) - q_lo
    h1 = int(n["u_top.u_core.halted_r[1]"][0]) - q_lo
    trst = int(n["u_top.time_rst"][0]) - q_lo
    ndout = prog.dout_hi - prog.dout_lo
    dout0 = prog.dout_lo - q_lo
    if ndout > 32:
        raise ValueError("a read register wider than 32 bits")
    nc = -(-32 // parts)                  # lane chunks (32 lanes) per SIMD group
    tgs = 32 * parts
    body = []
    B = body.append
    # the SIMD group, lane and threadgroup from the thread's position (32-thread SIMD groups, as on every
    # Apple GPU). Metal's attributes give the same values on the M4 Pro and M5 Max (checked), but with
    # simdgroup_index_in_threadgroup the M4 Pro's compiler got one gate of a Comb block wrong: one lane's
    # bit, identical state and inputs, lanes/tests/test_sim_mlx.py failing at cycle 464 (lanes/README.md)
    B("const uint gid = thread_position_in_grid.x;")
    B(f"const uint lid = gid % {tgs}u, sg = lid >> 5u, j = lid & 31u, g = gid / {tgs}u;")
    B("const uint w = g * 32u + j;")                       # this thread's word in the logic
    B("const uint NW = P[4];")                             # words per state row
    B("const bool valid = w < NW;")
    B("const uint wr = valid ? w : NW - 1u;")
    B("const uint L = NW * 32u;")
    B("const uint K = P[0], PAR = P[1], WMAX = P[5], EMAX = P[6];")
    B("const int POSTC = int(P[2]), MAXC = int(P[3]);")
    B("const uint NS = P[7];")
    B(f"constexpr uint NQ = {nq}u;")
    B("device uint* S = const_cast<device uint*>(st);")
    B("device uint* WK = const_cast<device uint*>(wk);")
    B("device uint4* JK = reinterpret_cast<device uint4*>(const_cast<device uint*>(jnk));")
    B("device uint* PV = const_cast<device uint*>(prev);")
    B("device uint* M = const_cast<device uint*>(mem);")
    B("device uint* DO = const_cast<device uint*>(dout);")
    B("device int* C = const_cast<device int*>(ctl);")
    B("device ulong* H = const_cast<device ulong*>(hsh);")
    B("const uint lane0 = g * 1024u;")
    B(f"threadgroup uint XI[{N_XI}][32];")
    B(f"threadgroup uint XO[{N_XO}][32];")
    B(f"bool LV[{nc}], RC[{nc}];")
    B("threadgroup uint XP[15][32];")                      # pad levels of the previous cycle (prev)
    B(f"threadgroup uint XD[{ndout}][32];")                 # the SRAM read register planes
    # ---- the current half into the working layout (SIMD group s: quads s, s + parts, ...)
    B("if (valid) {")
    B("  device const uint* src = S + (PAR & 1u) * NS * NW + w;")
    B("  device uint4* dst = reinterpret_cast<device uint4*>(WK) + (PAR & 1u) * NQ * NW + w;")
    B(f"  for (uint q = sg; q < NQ; q += {parts}u) {{")
    B("    uint4 v;")
    B("    for (uint c = 0; c < 4u; ++c) { const int r = WROW[4u * q + c]; v[c] = r >= 0 ? src[uint(r) * NW] : 0u; }")
    B("    dst[q * NW] = v;")
    B("  }")
    B("}")
    B(f"for (uint ci = 0; ci < {nc}u; ++ci) {{")
    B(f"  const uint c = sg + ci * {parts}u;")
    B("  if (c < 32u && j < 15u && g * 32u + c < NW) XP[j][c] = PV[j * NW + g * 32u + c];")
    B(f"  if (c < 32u && j < {ndout}u && g * 32u + c < NW) "
      f"XD[j][c] = S[(PAR & 1u) * NS * NW + ({dout0}u + j) * NW + g * 32u + c];")
    B("}")
    B("threadgroup_barrier(mem_flags::mem_device | mem_flags::mem_threadgroup);")
    B("for (uint k = 0; k < K; ++k) {")
    B("  device uint* cur = WK + ((PAR + k) & 1u) * NQ * NW * 4u;")
    B("  device uint* nxt = WK + ((PAR + k + 1u) & 1u) * NQ * NW * 4u;")
    # ---- 1. lane inputs: stimulus, boot waveform, per lane; ballots into XI
    B(f"  for (uint ci = 0; ci < {nc}u; ++ci) {{")
    B(f"    const uint c = sg + ci * {parts}u;")
    B("    if (c >= 32u) break;")
    B("    const uint ln = lane0 + c * 32u + j;")
    B("    const bool lok = g * 32u + c < NW;")
    B(f"    bool live = false; int t = 0; uint hv = {host.IDLE}u; uint sb = 0;")
    B("    if (lok) {")
    B("      const int st_ = C[F_STATE * L + ln], sp0 = C[F_SPTR * L + ln], sn = C[F_SN * L + ln];")
    B("      const int cy = C[F_CYCLE * L + ln], bl = C[F_BOOTLEN * L + ln];")
    B("      t = C[F_T * L + ln];")
    B("      int stim = C[F_STIM * L + ln];")
    B("      live = st_ == int(BOOT_) || st_ == int(RUN_) || st_ == int(POST_);")
    B("      if (live && t >= 0) {")
    B("        int sp = sp0;")
    B("        while (sp < sn) {")
    B("          const uint e = sch[ln * EMAX + uint(sp)];")
    B("          if (int(e >> 4) > t) break;")
    B("          const int bit = 1 << ((e >> 1) & 7u);")
    B("          stim = (e & 1u) ? (stim | bit) : (stim & ~bit);")
    B("          ++sp;")
    B("        }")
    B("        if (sp != sp0) { C[F_SPTR * L + ln] = sp; C[F_STIM * L + ln] = stim; }")
    B("      }")
    B("      if (st_ == int(BOOT_) && cy < bl) hv = wave[ln * WMAX + uint(cy)];")
    B("      sb = uint(stim);")
    B("    }")
    B("    LV[ci] = live; RC[ci] = live && t > 0;")
    B("    const uint m0 = ballot(hv & 1u), m1 = ballot((hv >> 1) & 1u), m2 = ballot((hv >> 2) & 1u);")
    B("    const uint m8 = ballot((hv >> 3) & 1u);")
    B("    const uint m3 = ballot(sb & 1u), m4 = ballot((sb >> 1) & 1u), m5 = ballot((sb >> 2) & 1u);")
    B("    const uint m6 = ballot((sb >> 3) & 1u), m7 = ballot((sb >> 4) & 1u);")
    B("    if (j == 0u) {")
    B("      XI[0][c] = m0; XI[1][c] = m1; XI[2][c] = m2; XI[3][c] = m3; XI[4][c] = m4;")
    B("      XI[5][c] = m5; XI[6][c] = m6; XI[7][c] = m7; XI[8][c] = m8;")
    B("    }")
    B("  }")
    # the logic reads the inputs and the read register from threadgroup memory, and the state its
    # quads were stored into before the barrier after the previous cycle's logic
    B("  threadgroup_barrier(mem_flags::mem_threadgroup);")
    # ---- 2. the logic, one block per SIMD group
    B("  {")
    B("  device const uint4* crq = reinterpret_cast<device const uint4*>(cur) + wr;")
    B("  device uint4* nwq = valid ? reinterpret_cast<device uint4*>(nxt) + w : JK + (w - NW);")
    for p, blk in enumerate(cb.blocks):
        B(("  if" if p == 0 else "  } else if") + f" (sg == {p}u) {{")
        for line in blk:
            B("    " + line)
    B("  }")
    B("  }")
    B("  threadgroup_barrier(mem_flags::mem_device | mem_flags::mem_threadgroup);")
    # ---- 3. per lane: pads and edges, TIME, SRAM, read register, state machine
    pinlist = ", ".join(str(p) for p in PAD_PINS)
    B(f"  for (uint ci = 0; ci < {nc}u; ++ci) {{")
    B(f"    const uint c = sg + ci * {parts}u;")
    B("    if (c >= 32u) break;")
    B("    const uint ln = lane0 + c * 32u + j, b = j;")
    B("    const uint wg = g * 32u + c;")
    B("    const bool lok = wg < NW;")
    B("    const uint wgr = lok ? wg : NW - 1u;")
    B("    const bool live = LV[ci];")
    B("    uint pad[15]; uint pv[15];")
    B(f"    for (uint i = 0; i < 15u; ++i) {{ pad[i] = XO[{XO_PAD} + i][c]; pv[i] = XP[i][c]; }}")
    B("    simdgroup_barrier(mem_flags::mem_threadgroup);")
    B("    if (b == 0u) { for (uint i = 0; i < 15u; ++i) XP[i][c] = pad[i]; }")
    B("    uint dv = 0u;")
    B("    if (lok) {")
    B("      const int t = C[F_T * L + ln], st0 = C[F_STATE * L + ln], cyc0 = C[F_CYCLE * L + ln];")
    B("      const int pl0 = C[F_POSTL * L + ln], bl = C[F_BOOTLEN * L + ln], rc0 = C[F_RUNC * L + ln];")
    B("      const int thr = C[F_THREADS * L + ln];")
    B(f"      const uint trst = ({wrow(trst, 'cur')} >> b) & 1u;")
    B(f"      const bool hb0 = ({wrow(h0, 'nxt')} >> b) & 1u, hb1 = ({wrow(h1, 'nxt')} >> b) & 1u;")
    B("      dv = DO[ln];")
    B("      if (RC[ci]) {")
    B(f"        const uint pins[15] = {{{pinlist}}};")
    B("        ulong h = H[ln]; int ne = 0;")
    B("        for (uint i = 0; i < 15u; ++i) {")
    B("          const uint lv = (pad[i] >> b) & 1u;")
    B("          if (lv != ((pv[i] >> b) & 1u)) {")
    B("            const ulong code = (ulong(uint(t)) << 16) | (ulong(pins[i]) << 8) | ulong(lv);")
    B("            h = mix64(h ^ code); ++ne;")
    B("          }")
    B("        }")
    B("        if (ne) { H[ln] = h; C[F_NEV * L + ln] += ne; }")
    B("      }")
    B("      C[F_T * L + ln] = trst ? 0 : (t >= 0 ? t + 1 : t);")
    # SRAM: write then read, this lane
    B(f"      const uint men = (XO[{XO_MEN}][c] >> b) & 1u, wen = (XO[{XO_WEN}][c] >> b) & 1u, "
      f"ren = (XO[{XO_REN}][c] >> b) & 1u;")
    B("      if (men & (wen | ren)) {")
    B("        uint a = 0;")
    B(f"        for (uint i = 0; i < 10u; ++i) a |= ((XO[{XO_ADDR} + i][c] >> b) & 1u) << i;")
    B("        device uint* mw = M + ln * 1024u + a;")
    B("        uint mv = *mw;")
    B("        if (wen) {")
    B("          uint wd = 0, bv = 0;")
    B(f"          for (uint i = 0; i < 32u; ++i) {{ wd |= ((XO[{XO_DIN} + i][c] >> b) & 1u) << i; "
      f"bv |= ((XO[{XO_BM} + i][c] >> b) & 1u) << i; }}")
    B("          mv = (mv & ~bv) | (wd & bv);")
    B("          *mw = mv;")
    B("        }")
    B("        if (ren) { DO[ln] = mv; dv = mv; }")
    B("      }")
    # lane state machine (sim_cpu.NetlistLanes: cycle++, _advance)
    B("      if (live) {")
    B("        int st_ = st0;")
    B("        const int cyc = cyc0 + 1;")
    B("        C[F_CYCLE * L + ln] = cyc;")
    B("        if (st_ == int(POST_)) {")
    B("          const int pl = pl0 - 1;")
    B("          C[F_POSTL * L + ln] = pl;")
    B("          if (pl <= 0) st_ = int(DONE_);")
    B("        }")
    B("        if (st_ == int(BOOT_) && cyc >= bl) st_ = int(RUN_);")
    B("        if (st_ == int(RUN_)) {")
    B("          const int rc = rc0 + 1;")
    B("          C[F_RUNC * L + ln] = rc;")
    B("          const bool allh = hb0 && (hb1 || thr == 1);")
    B("          if (allh) { st_ = POSTC <= 0 ? int(DONE_) : int(POST_); C[F_POSTL * L + ln] = POSTC; }")
    B("          else if (rc >= MAXC) st_ = int(TIMEOUT_);")
    B("        }")
    B("        if (st_ != st0) C[F_STATE * L + ln] = st_;")
    B("      }")
    B("    }")
    # the read-register planes of this chunk's word: plane i = ballot of bit i of DO; thread i stores it
    B("    {")
    B("      uint mine = 0;")
    B(f"      for (uint i = 0; i < {ndout}u; ++i) {{ const uint m = ballot((dv >> i) & 1u); if (i == b) mine = m; }}")
    B(f"      if (b < {ndout}u) XD[b][c] = mine;")
    B("    }")
    B("  }")
    B("}")
    # ---- the last half back into the host's layout
    B("threadgroup_barrier(mem_flags::mem_device | mem_flags::mem_threadgroup);")
    B(f"for (uint ci = 0; ci < {nc}u; ++ci) {{")
    B(f"  const uint c = sg + ci * {parts}u;")
    B("  if (c < 32u && j < 15u && g * 32u + c < NW) PV[j * NW + g * 32u + c] = XP[j][c];")
    B(f"  if (c < 32u && j < {ndout}u && g * 32u + c < NW) "
      f"S[((PAR + K) & 1u) * NS * NW + ({dout0}u + j) * NW + g * 32u + c] = XD[j][c];")
    B("}")
    B("if (valid) {")
    B("  device const uint4* src = reinterpret_cast<device const uint4*>(WK) + ((PAR + K) & 1u) * NQ * NW + w;")
    B("  device uint* dst = S + ((PAR + K) & 1u) * NS * NW + w;")
    B(f"  for (uint q = sg; q < NQ; q += {parts}u) {{")
    B("    const uint4 v = src[q * NW];")
    B("    for (uint c = 0; c < 4u; ++c) { const int r = WROW[4u * q + c]; if (r >= 0) dst[uint(r) * NW] = v[c]; }")
    B("  }")
    B("}")
    B("uint nl = 0;")
    B(f"for (uint ci = 0; ci < {nc}u; ++ci) {{")
    B(f"  const uint c = sg + ci * {parts}u;")
    B("  if (c >= 32u) break;")
    B("  if (g * 32u + c < NW) { const int s = C[F_STATE * L + lane0 + c * 32u + j]; "
      "nl += (s == int(BOOT_) || s == int(RUN_) || s == int(POST_)); }")
    B("}")
    B("out[gid] = nl;")
    consts = "\n".join(f"constant uint {nm} = {v};" for nm, v in
                       (("F_STATE", F_STATE), ("F_CYCLE", F_CYCLE), ("F_BOOTLEN", F_BOOTLEN), ("F_T", F_T),
                        ("F_RUNC", F_RUNC), ("F_POSTL", F_POSTL), ("F_THREADS", F_THREADS), ("F_STIM", F_STIM),
                        ("F_SPTR", F_SPTR), ("F_SN", F_SN), ("F_NEV", F_NEV)))
    tabs = f"constant int WROW[{len(rows)}] = {{{', '.join(str(r) for r in rows)}}};\n"
    return _HELPERS + consts + "\n" + tabs, "\n".join(body), cb


# ==========================================================================
# the lanes
# ==========================================================================

class MlxLanes:
    """Same interface as lanes.sim_cpu.NetlistLanes, on the GPU."""

    def __init__(self, prog: Program, W: int, post_cycles=64, max_cycles=300_000, half=1, keep_events=False,
                 K=256, wmax=None, emax=None, parts=None, alpha=None, fault_sites=(), horizon=16384):
        import mlx.core as mx
        self.mx = mx
        if keep_events:
            raise ValueError("MlxLanes keeps only the edge hash; use sim_cpu for edge lists")
        self.p = prog
        self.W, self.L = W, 64 * W
        L = self.L
        self.NT = NT = L // 32
        self.NS = NS = prog.dout_hi - prog.q_lo
        if not 0 <= post_cycles < 2 ** 31 or not 0 < max_cycles:
            raise ValueError("post_cycles must be in [0, 2**31) and max_cycles positive")
        # the kernel compares with int32; a longer limit than 2**31 - 1 cycles means none
        self.post_cycles, self.max_cycles, self.half = post_cycles, min(max_cycles, 2 ** 31 - 1), half
        self.K = K
        # boot waveform: ~420 cycles at half = 1 with 3 H2C words, scaling with half and the words;
        # stimulus: ~5 events per 31 cycles below the horizon (more only if many gaps are short)
        wmax = wmax or 512 * half + 256
        emax = emax or max(4096, horizon // 3)
        self.wmax, self.emax = wmax, emax
        self.parts = parts = PARTS if parts is None else parts
        if not 1 <= parts <= 32:
            raise ValueError("parts must be in 1..32 (a threadgroup of 32 x parts threads)")
        header, body, self.comb = gen_source(prog, fault_sites, parts, ALPHA if alpha is None else alpha)
        self.NQ = NQ = self.comb.nq
        self.NG = -(-NT // 32)                    # threadgroups of 32 words
        self.source = header + body
        self.fault_sites = np.asarray(fault_sites, dtype=np.int64)
        tag = hashlib.sha1(self.source.encode()).hexdigest()[:12]
        self.kernel = mx.fast.metal_kernel(
            name=f"lanes_{tag}",
            input_names=["st", "mem", "dout", "ctl", "hsh", "wave", "sch", "prev", "P", "flt", "wk", "jnk"],
            output_names=["out"],
            source=body, header=header)

        def arr(shape, dtype):
            a = mx.zeros(shape, dtype=dtype)
            mx.eval(a)
            return a, np.asarray(a)
        self._st, self.st = arr((2 * NS * NT,), mx.uint32)
        self._mem, self.mem = arr((L * 1024,), mx.uint32)
        self._dout, self.dout = arr((L,), mx.uint32)
        self._ctl, self.ctl = arr((NF * L,), mx.int32)
        self._hsh, self.hsh = arr((L,), mx.uint64)
        self._wave, self.wave = arr((L * wmax,), mx.uint8)
        self._sch, self.sch = arr((L * emax,), mx.uint32)
        self._prev, self.prev = arr((15 * NT,), mx.uint32)
        self._P, self.P = arr((8,), mx.uint32)
        nf = max(1, len(fault_sites))
        self._flt, self.flt = arr((2 * nf * NT,), mx.uint32)
        self.fltv = self.flt.reshape(nf, 2, NT)
        # the working layout of the state during a launch (gen_source), and where the padding
        # threads of the last threadgroup (words NT .. 32 NG - 1) store
        self._wk, self.wk = arr((2 * NQ * NT * 4,), mx.uint32)
        self._jnk, self.jnk = arr(((NQ * NT + 32) * 4,), mx.uint32)
        self.fltv[:, 0, :] = 0xFFFFFFFF          # no fault: v & ~0 | 0
        self.stv = self.st.reshape(2, NS, NT)
        self.memv = self.mem.reshape(L, 1024)
        self.ctlv = self.ctl.reshape(NF, L)
        self.wavev = self.wave.reshape(L, wmax)
        self.schv = self.sch.reshape(L, emax)
        self.ctlv[F_T] = NO_TIME32
        self.par = 0
        self.tags = [None] * L

    # ---- the NetlistLanes interface
    @property
    def state(self):
        return self.ctlv[F_STATE]

    @property
    def cycle(self):
        return self.ctlv[F_CYCLE]

    @property
    def t(self):
        return self.ctlv[F_T]

    @property
    def threads(self):
        return self.ctlv[F_THREADS]

    def load(self, lane, words, h2c, threads, irq_mask, schedule=None, tag=None, horizon=None):
        wave = host.boot_wave(h2c, irq_mask, threads, self.half)
        self.load_arrays(lane, words, wave, pack_schedule(schedule if schedule is not None else [], horizon),
                         threads, tag)

    LOAD_MANY_MIN = 40       # smaller batches load lane by lane (load_many's fixed cost is ~13 us a call)
    load_fallbacks = 0       # batches of at least LOAD_MANY_MIN that batch_plan sent lane by lane

    def load_arrays(self, lane, words, wave, sch, threads, tag=None):
        # load_many must leave exactly the state this does: a field added here goes there too
        w, b = divmod(lane, 32)
        bit = np.uint32(1 << b)
        self.stv[:, :, w] &= ~bit
        self.memv[lane] = 0
        self.memv[lane, :len(words)] = words
        self.dout[lane] = 0
        if len(wave) > self.wmax:
            raise ValueError(f"boot waveform of {len(wave)} cycles exceeds wmax={self.wmax}")
        self.wavev[lane, :len(wave)] = wave
        n = len(sch)
        if n > self.emax:
            raise ValueError(f"{n} stimulus events exceed emax={self.emax}")
        self.schv[lane, :n] = sch
        c = self.ctlv
        c[:, lane] = 0
        c[F_STATE, lane] = BOOT
        c[F_BOOTLEN, lane] = len(wave)
        c[F_T, lane] = NO_TIME32
        c[F_THREADS, lane] = threads
        c[F_SN, lane] = n
        self.hsh[lane] = 0
        self.tags[lane] = tag

    def load_many(self, lanes, packets):
        """load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed) for each (lane, p) in order,
        batched: the same buffers afterwards, byte for byte (lanes/tests/test_load_many.py). The per-lane
        clear of the flop state walks a column of st through all 2 NS rows (a cache line each, most of a
        load's cost); here every loaded lane's bit is cleared by one masked AND per run of nearby 64-lane
        words, the control fields are written as one block, and only the image, waveform and schedule
        rows are copied lane by lane. Loads the batch does not cover (sim_cpu.batch_plan: a repeated or
        out-of-range lane, a waveform or schedule too long, ...) take the per-lane path, which raises
        as load_arrays raises, with the same buffers behind."""
        if len(lanes) != len(packets):
            raise ValueError(f"{len(lanes)} lanes for {len(packets)} packets")
        if not len(packets):
            return
        plan = None
        if len(packets) >= self.LOAD_MANY_MIN and sys.byteorder == "little":
            plan = batch_plan(lanes, packets, self.L, self.memv.shape[1], np.int32, self.wmax, self.emax)
            self.load_fallbacks += plan is None
        if plan is None:
            for lane, p in zip(list(lanes), packets):
                self.load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed)
            return
        ln, sel, (words, nw), (waves, nv), (schs, ns), thr, seeds = plan
        # st as [2 NS, NT / 2] uint64: lane l is bit l % 64 of column l // 64 (words 2j, 2j + 1 little-endian)
        clear_lanes(self.st.reshape(2 * self.NS, self.NT).view(np.uint64), sel)
        self.memv[ln] = 0
        self.dout[ln] = 0
        blk = np.zeros((NF, len(ln)), np.int32)
        blk[F_STATE] = BOOT
        blk[F_BOOTLEN] = nv
        blk[F_T] = NO_TIME32
        blk[F_THREADS] = thr
        blk[F_SN] = ns
        self.ctlv[:, ln] = blk
        self.hsh[ln] = 0
        memv, wavev, schv, tags = self.memv, self.wavev, self.schv, self.tags
        for lane, w, a, v, b, s, n, seed in zip(ln.tolist(), words, nw, waves, nv, schs, ns, seeds):
            memv[lane, :a] = w
            wavev[lane, :b] = v
            schv[lane, :n] = s
            tags[lane] = seed

    def set_fault(self, k, word, stuck):
        """Force fault site k to `stuck` (0/1) in the 32 lanes of thread-word
        `word`; stuck=None removes it."""
        self.fltv[k, 0, word] = 0xFFFFFFFF if stuck is None or stuck else 0
        self.fltv[k, 1, word] = 0xFFFFFFFF if stuck == 1 else 0
        if stuck == 1:
            self.fltv[k, 0, word] = 0xFFFFFFFF

    def bits(self, nets, lanes):
        nets = np.asarray(nets)
        lanes = np.asarray(lanes)
        cur = self.stv[self.par]
        rows = np.where(nets >= self.p.q_lo, nets - self.p.q_lo, 0)
        v = ((cur[rows][:, lanes // 32] >> (lanes % 32).astype(np.uint32)) & np.uint32(1)).astype(np.uint32)
        v[nets == 1] = 1
        v[(nets == 0) | (nets < 0)] = 0
        if ((nets > 1) & (nets < self.p.q_lo)).any():
            raise ValueError("readout of a non-state net")
        return v

    def result_vectors(self, lanes):
        from .readout import NetReader, O_HLO, O_HHI, O_CNT
        if not hasattr(self, "_reader"):
            self._reader = NetReader(self.p)
        v = self._reader.vectors(self.bits, self.memv, lanes, self.threads)
        lanes = np.asarray(lanes)
        h = self.hsh[lanes]
        v[:, O_HLO] = (h & np.uint64(0xFFFFFFFF)).astype(np.uint32)
        v[:, O_HHI] = (h >> np.uint64(32)).astype(np.uint32)
        v[:, O_CNT] = self.ctlv[F_NEV, lanes]
        return v

    def step(self, n=1):
        mx = self.mx
        while n > 0:
            k = min(n, self.K)
            self.P[:] = [k, self.par, self.post_cycles, self.max_cycles, self.NT, self.wmax, self.emax, self.NS]
            out = self.kernel(
                inputs=[self._st, self._mem, self._dout, self._ctl, self._hsh, self._wave, self._sch, self._prev,
                        self._P, self._flt, self._wk, self._jnk],
                grid=(self.NG * 32 * self.parts, 1, 1), threadgroup=(32 * self.parts, 1, 1),
                output_shapes=[(self.NG * 32 * self.parts,)], output_dtypes=[mx.uint32])[0]
            mx.eval(out)
            self.par = (self.par + k) & 1
            n -= k
            self.last_live = int(np.asarray(out).sum())

    def busy(self):
        st = self.state
        return bool(((st == BOOT) | (st == RUN) | (st == POST)).any())

    def run_until_done(self, max_cycles=None):
        """Step until no lane is live, or for at most max_cycles cycles (exactly,
        as sim_cpu does); returns the cycles stepped."""
        n = 0
        while self.busy():
            k = self.K if max_cycles is None else min(self.K, max_cycles - n)
            if k <= 0:
                break
            self.step(k)
            n += k
        return n

    # ---- readout
    def get(self, nets, lane):
        w, b = divmod(lane, 32)
        cur = self.stv[self.par]
        v = 0
        for i, net in enumerate(nets):
            net = int(net)
            if net == 1:
                v |= 1 << i
            elif net >= self.p.q_lo:
                if (int(cur[net - self.p.q_lo, w]) >> b) & 1:
                    v |= 1 << i
            elif net > 0:
                raise ValueError(f"net {net} is not state")          # -1 (a lost net) reads 0, as in sim_cpu
        return v

    def _get(self, name, lane):
        return self.get(self.p.names[name], lane)

    def regs(self, lane, tid):
        out = []
        for r in range(1, 8):
            nm = f"u_top.u_core.rf[{tid * 8 + r}]"
            out.append(self._get(nm, lane) if nm in self.p.names else 0)
        return out

    def c2h(self, lane):
        lvl = self._get("u_top.h_c2h_level", lane)
        head = self._get("u_top.u_sys.u_c2h_fifo.head_r", lane)
        return [self._get(f"u_top.u_sys.u_c2h_fifo.mem[{(head + i) % 4}]", lane) for i in range(lvl)]

    def result(self, lane):
        g = lambda nm: self._get(nm, lane)  # noqa: E731
        hc = g("u_top.haltcode")
        st = {
            "regs": self.regs(lane, 0),
            "pout": g("u_top.pout_q"),
            "pincfg": g("u_top.pcfg_q"),
            "haltcode": hc & 0xFF,
            "data": [int(x) for x in self.memv[lane, DATA_WORD0:DATA_WORD0 + DATA_WORDS]],
            "c2h": self.c2h(lane),
            "flags": g("u_top.flags_q"),
        }
        if int(self.threads[lane]) == 2:
            st["regs1"] = self.regs(lane, 1)
            st["haltcode1"] = (hc >> 8) & 0xFF
        h0, h1 = g("u_top.u_core.halted_r[0]"), g("u_top.u_core.halted_r[1]")
        run = g("u_top.run")
        mask = g("u_top.irq_mask")
        flags = st["flags"]
        irq = 1 if ((flags & mask & 0xFF) or ((mask >> 9) & 1 and (h0 or h1))) else 0
        st["status"] = (h0 | (h1 << 1) | ((run & 3) << 2)
                        | ((g("u_top.h_h2c_level") & 7) << 4)
                        | (g("u_top.illegal") << 12)
                        | (g("u_top.u_tio.thr[0].late_r") << 13) | (g("u_top.u_tio.thr[1].late_r") << 14)
                        | (irq << 15) | (flags << 16) | (g("u_top.sig_q") << 24))
        st["pin_hash"] = int(self.hsh[lane])
        st["pin_count"] = int(self.ctlv[F_NEV, lane])
        return st

    def state_planes(self):
        """The current flop/read-register state as [NS, L/64] uint64 planes
        (the layout of sim_cpu.BitSim.V[q_lo:dout_hi]) for bit-exact checks."""
        cur = np.ascontiguousarray(self.stv[self.par])            # [NS, NT] uint32, lane = 32 w + b
        return cur.reshape(self.NS, self.NT // 2, 2).view(np.uint64).reshape(self.NS, self.NT // 2)
