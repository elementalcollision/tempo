"""The compiled netlist on the Apple GPU: one MLX custom Metal kernel
(mx.fast.metal_kernel) that runs K whole cycles of every lane per launch,
the lane machinery included, so a run stays on the GPU and the host only
refills finished lanes and reads their results.

Layout: 32 lanes per uint32 word, one GPU thread per word (NT = L / 32
threads). Every buffer is an MLX array updated in place by the kernel (its
Metal pointers are const_cast) and read and written by the host through a
zero-copy numpy view (unified memory):

    st    uint32 [2][NS][NT]  flop state + the SRAM read register, double buffered:
                              cycle k reads half (par + k) & 1, writes the other
    mem   uint32 [L][1024]    per-lane SRAM
    dout  uint32 [L]          per-lane SRAM read register (the words behind the dout planes)
    ctl   int32  [NF][L]      per-lane control (state, cycle, boot length, TIME, ...)
    hsh   uint64 [L]          per-lane pad-edge hash (lanes.events)
    wave  uint8  [L][WMAX]    per-lane boot waveform (lanes.host)
    sch   uint32 [L][EMAX]    per-lane stimulus events, t << 4 | pin << 1 | level
    prev  uint32 [15][NT]     pad levels of the previous cycle

A cycle does exactly what lanes.sim_cpu.NetlistLanes._cycle does (the two are
compared bit for bit by lanes/tests/test_sim_mlx.py): stimulus and boot
waveform per lane into the input planes; the gates, generated as straight-line
Metal in depth-first order from the flops (each gate a local, each flop D
stored into the next half as soon as it is known); pad sampling and edge
hashing; TIME from the time_rst pulse; the SRAM (writes, then reads, per lane)
and the read register planes; then the lane state machine on the state after
the edge.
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


def gen_comb(prog, fault_sites=()):
    """Straight-line Metal for one cycle's logic: returns (lines, name_of).
    fault_sites: combinational nets whose value is forced per thread (32-lane
    word) through the `flt` input, (v & flt[2k]) | flt[2k+1], right where it
    is computed, so every reader sees the faulty value."""
    gates = _gates(prog)
    fidx = {int(n): k for k, n in enumerate(fault_sites)}
    for n in fidx:
        if n not in gates:
            raise ValueError(f"fault site {n} is not a gate output")
    q_lo, dout_hi = prog.q_lo, prog.dout_hi
    innames = {}
    ui = prog.inputs["ui_in"]
    for i in range(8):
        innames[int(ui[i])] = f"I_ui{i}"
    for i, n in enumerate(prog.inputs["uio_in"]):
        innames[int(n)] = f"I_uio{i}"
    innames[int(prog.inputs["rst_n"][0])] = "I_rstn"
    for p in ("ena",):
        if p in prog.inputs:
            innames[int(prog.inputs[p][0])] = "0xFFFFFFFFu"
    if "clk" in prog.inputs:
        innames[int(prog.inputs["clk"][0])] = "0u"

    lines = []
    done = set()
    loaded = set()

    def name(n):
        if n == 0:
            return "0u"
        if n == 1:
            return "0xFFFFFFFFu"
        if n in innames:
            return innames[n]
        if q_lo <= n < dout_hi:
            if n not in loaded:
                loaded.add(n)
                lines.append(f"uint s{n} = cur[{n - q_lo}u * NT + tid];")
            return f"s{n}"
        return f"v{n}"

    def emit(root):
        stack = [root]
        while stack:
            n = stack[-1]
            if n in done or n not in gates:
                stack.pop()
                continue
            op, ins = gates[n]
            pend = [x for x in ins if x in gates and x not in done]
            if pend:
                stack.extend(pend)
                continue
            lines.append(f"uint v{n} = {_expr(op, [name(x) for x in ins])};")
            if n in fidx:
                k = fidx[n]
                lines.append(f"v{n} = (v{n} & flt[{2 * k}u * NT + tid]) | flt[{2 * k + 1}u * NT + tid];")
            done.add(n)
            stack.pop()

    # the uio pad cone first (state only), then the pad resolution
    oe, out = prog.outputs["uio_oe"], prog.outputs["uio_out"]
    for n in list(oe) + list(out):
        emit(int(n))
    for i in range(8):
        a, b = name(int(oe[i])), name(int(out[i]))
        lines.append(f"uint I_uio{i} = ({a} & {b}) | ~{a};")
    # every flop's next state, stored as soon as it is known
    for k, d in enumerate(prog.d):
        emit(int(d))
        lines.append(f"nxt[{k}u * NT + tid] = {name(int(d))};")
    # outputs the lane machinery reads
    uo = prog.outputs["uo_out"]
    for n in list(uo[1:8]):
        emit(int(n))
    for port in ("A_MEN", "A_WEN", "A_REN", "A_ADDR", "A_DIN", "A_BM"):
        for n in prog.mem[port]:
            emit(int(n))
    return lines, name


_HELPERS = r"""
constant uint IDLE_ = 0, BOOT_ = 1, RUN_ = 2, POST_ = 3, DONE_ = 4, TIMEOUT_ = 5;

inline ulong mix64(ulong x) {
    x ^= x >> 30; x *= 0xBF58476D1CE4E5B9ul;
    x ^= x >> 27; x *= 0x94D049BB133111EBul;
    x ^= x >> 31;
    return x;
}

// in-place transpose of a 32x32 bit matrix: bit j of a[i] <-> bit i of a[j]
inline void transpose32(thread uint* a) {
    uint m = 0x0000FFFFu;
    for (uint j = 16; j != 0; j >>= 1, m ^= (m << j)) {
        for (uint k = 0; k < 32; k = ((k | j) + 1) & ~j) {
            uint t = ((a[k] >> j) ^ a[k | j]) & m;
            a[k] ^= (t << j);
            a[k | j] ^= t;
        }
    }
}
"""


def gen_source(prog, fault_sites=()):
    comb, name = gen_comb(prog, fault_sites)
    n = prog.names
    q_lo = prog.q_lo
    idx = lambda net: int(net) - q_lo  # noqa: E731
    h0 = idx(n["u_top.u_core.halted_r[0]"][0])
    h1 = idx(n["u_top.u_core.halted_r[1]"][0])
    trst = idx(n["u_top.time_rst"][0])
    ndout = prog.dout_hi - prog.dout_lo
    dout0 = prog.dout_lo - q_lo
    uo = prog.outputs["uo_out"]
    pads = [f"I_uio{i}" for i in range(8)] + [name(int(uo[1]))] + [name(int(x)) for x in uo[2:8]]
    m = prog.mem
    addr = [name(int(x)) for x in m["A_ADDR"]]
    din = [name(int(x)) for x in m["A_DIN"]]
    bm = [name(int(x)) for x in m["A_BM"]]
    body = []
    B = body.append
    B("const uint tid = thread_position_in_grid.x;")
    B("const uint NT = P[4];")
    B("if (tid >= NT) return;")
    B("const uint L = NT * 32u;")
    B("const uint K = P[0], PAR = P[1], WMAX = P[5], EMAX = P[6];")
    B("const int POSTC = int(P[2]), MAXC = int(P[3]);")
    B("const uint NS = P[7];")
    B("device uint* S = const_cast<device uint*>(st);")
    B("device uint* M = const_cast<device uint*>(mem);")
    B("device uint* DO = const_cast<device uint*>(dout);")
    B("device int* C = const_cast<device int*>(ctl);")
    B("device ulong* H = const_cast<device ulong*>(hsh);")
    B("device uint* PV = const_cast<device uint*>(prev);")
    B("const uint base = tid * 32u;")
    B("uint nlive = 0;")
    B("for (uint k = 0; k < K; ++k) {")
    B("  device uint* cur = S + ((PAR + k) & 1u) * NS * NT;")
    B("  device uint* nxt = S + ((PAR + k + 1u) & 1u) * NS * NT;")
    # ---- lane inputs: stimulus, boot waveform
    B("  uint I_ui0 = 0, I_ui1 = 0, I_ui2 = 0, I_ui3 = 0, I_ui4 = 0, I_ui5 = 0, I_ui6 = 0, I_ui7 = 0, I_rstn = 0;")
    B("  uint livem = 0, recm = 0;")
    B("  for (uint j = 0; j < 32u; ++j) {")
    B("    const uint ln = base + j;")
    B("    const int st_ = C[F_STATE * L + ln];")
    B("    const bool live = st_ == int(BOOT_) || st_ == int(RUN_) || st_ == int(POST_);")
    B("    const int t = C[F_T * L + ln];")
    B("    int stim = C[F_STIM * L + ln];")
    B("    if (live && t >= 0) {")
    B("      int sp = C[F_SPTR * L + ln]; const int sn = C[F_SN * L + ln];")
    B("      while (sp < sn) {")
    B("        const uint e = sch[ln * EMAX + uint(sp)];")
    B("        if (int(e >> 4) > t) break;")
    B("        const int bit = 1 << ((e >> 1) & 7u);")
    B("        stim = (e & 1u) ? (stim | bit) : (stim & ~bit);")
    B("        ++sp;")
    B("      }")
    B("      C[F_SPTR * L + ln] = sp; C[F_STIM * L + ln] = stim;")
    B("    }")
    B(f"    uint hv = {host.IDLE}u;")
    B("    if (st_ == int(BOOT_)) {")
    B("      const int c = C[F_CYCLE * L + ln];")
    B("      if (c < C[F_BOOTLEN * L + ln]) hv = wave[ln * WMAX + uint(c)];")
    B("    }")
    B("    I_ui0 |= (hv & 1u) << j; I_ui1 |= ((hv >> 1) & 1u) << j; I_ui2 |= ((hv >> 2) & 1u) << j;")
    B("    I_rstn |= ((hv >> 3) & 1u) << j;")
    B("    const uint sb = uint(stim);")
    B("    I_ui3 |= (sb & 1u) << j; I_ui4 |= ((sb >> 1) & 1u) << j; I_ui5 |= ((sb >> 2) & 1u) << j;")
    B("    I_ui6 |= ((sb >> 3) & 1u) << j; I_ui7 |= ((sb >> 4) & 1u) << j;")
    B("    livem |= uint(live) << j;")
    B("    recm |= uint(live && t > 0) << j;")
    B("  }")
    # ---- the logic
    for line in comb:
        B("  " + line)
    # ---- pads and edges
    B("  uint pad[15] = {" + ", ".join(pads) + "};")
    B("  uint anych = 0; uint chg[15];")
    B("  for (uint i = 0; i < 15u; ++i) { chg[i] = (pad[i] ^ PV[i * NT + tid]) & recm; PV[i * NT + tid] = pad[i]; anych |= chg[i]; }")
    pinlist = ", ".join(str(p) for p in PAD_PINS)
    B("  if (anych) {")
    B(f"    const uint pins[15] = {{{pinlist}}};")
    B("    for (uint i = 0; i < 15u; ++i) {")
    B("      uint c = chg[i];")
    B("      while (c) {")
    B("        const uint j = ctz(c); c &= c - 1u;")
    B("        const uint ln = base + j;")
    B("        const ulong t = ulong(uint(C[F_T * L + ln]));")
    B("        const ulong code = (t << 16) | (ulong(pins[i]) << 8) | ulong((pad[i] >> j) & 1u);")
    B("        H[ln] = mix64(H[ln] ^ code);")
    B("        C[F_NEV * L + ln] += 1;")
    B("      }")
    B("    }")
    B("  }")
    B(f"  const uint trst = cur[{trst}u * NT + tid];")
    # ---- SRAM: writes then reads, per lane; then the read-register planes
    B(f"  const uint men = {name(int(m['A_MEN'][0]))}, wen = {name(int(m['A_WEN'][0]))}, ren = {name(int(m['A_REN'][0]))};")
    B("  const uint act = men & (wen | ren);")
    B("  if (act) {")
    B("    uint ap[10] = {" + ", ".join(addr) + "};")
    B("    for (uint c = act; c; c &= c - 1u) {")
    B("      const uint j = ctz(c);")
    B("      const uint ln = base + j;")
    B("      uint a = 0;")
    B("      for (uint b = 0; b < 10u; ++b) a |= ((ap[b] >> j) & 1u) << b;")
    B("      device uint* mw = M + ln * 1024u + a;")
    B("      if ((wen >> j) & 1u) {")
    B("        uint dv = 0, bv = 0;")
    for b in range(32):
        B(f"        dv |= (({din[b]} >> j) & 1u) << {b}u; bv |= (({bm[b]} >> j) & 1u) << {b}u;")
    B("        *mw = (*mw & ~bv) | (dv & bv);")
    B("      }")
    B("      if ((ren >> j) & 1u) DO[ln] = *mw;")
    B("    }")
    B("  }")
    B("  {")
    B("    uint w[32];")
    B("    for (uint j = 0; j < 32u; ++j) w[j] = DO[base + j];")
    B("    transpose32(w);")
    B(f"    for (uint b = 0; b < {ndout}u; ++b) nxt[({dout0}u + b) * NT + tid] = w[b];")
    B("  }")
    # ---- lane state machine (sim_cpu.NetlistLanes: t update, cycle++, _advance)
    B(f"  const uint hb0 = nxt[{h0}u * NT + tid], hb1 = nxt[{h1}u * NT + tid];")
    B("  for (uint j = 0; j < 32u; ++j) {")
    B("    const uint ln = base + j;")
    B("    int st_ = C[F_STATE * L + ln];")
    B("    const bool live = (livem >> j) & 1u;")
    B("    const int t = C[F_T * L + ln];")
    B("    C[F_T * L + ln] = ((trst >> j) & 1u) ? 0 : (t >= 0 ? t + 1 : t);")
    B("    if (!live) continue;")
    B("    const int cyc = C[F_CYCLE * L + ln] + 1;")
    B("    C[F_CYCLE * L + ln] = cyc;")
    B("    if (st_ == int(POST_)) {")
    B("      const int pl = C[F_POSTL * L + ln] - 1;")
    B("      C[F_POSTL * L + ln] = pl;")
    B("      if (pl <= 0) st_ = int(DONE_);")
    B("    }")
    B("    if (st_ == int(BOOT_) && cyc >= C[F_BOOTLEN * L + ln]) st_ = int(RUN_);")
    B("    if (st_ == int(RUN_)) {")
    B("      const int rc = C[F_RUNC * L + ln] + 1;")
    B("      C[F_RUNC * L + ln] = rc;")
    B("      const bool allh = ((hb0 >> j) & 1u) && (((hb1 >> j) & 1u) || C[F_THREADS * L + ln] == 1);")
    B("      if (allh) { st_ = POSTC <= 0 ? int(DONE_) : int(POST_); C[F_POSTL * L + ln] = POSTC; }")
    B("      else if (rc >= MAXC) st_ = int(TIMEOUT_);")
    B("    }")
    B("    C[F_STATE * L + ln] = st_;")
    B("  }")
    B("}")
    B("uint nl = 0;")
    B("for (uint j = 0; j < 32u; ++j) { const int s = C[F_STATE * L + base + j]; nl += (s == int(BOOT_) || s == int(RUN_) || s == int(POST_)); }")
    B("out[tid] = nl;")
    consts = "\n".join(f"constant uint {nm} = {v};" for nm, v in
                       (("F_STATE", F_STATE), ("F_CYCLE", F_CYCLE), ("F_BOOTLEN", F_BOOTLEN), ("F_T", F_T),
                        ("F_RUNC", F_RUNC), ("F_POSTL", F_POSTL), ("F_THREADS", F_THREADS), ("F_STIM", F_STIM),
                        ("F_SPTR", F_SPTR), ("F_SN", F_SN), ("F_NEV", F_NEV)))
    return _HELPERS + consts + "\n", "\n".join(body)


# ==========================================================================
# the lanes
# ==========================================================================

class MlxLanes:
    """Same interface as lanes.sim_cpu.NetlistLanes, on the GPU."""

    def __init__(self, prog: Program, W: int, post_cycles=64, max_cycles=300_000, half=1, keep_events=False,
                 K=256, wmax=None, emax=None, threadgroup=64, fault_sites=(), horizon=16384):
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
        self.threadgroup = threadgroup
        header, body = gen_source(prog, fault_sites)
        self.source = header + body
        self.fault_sites = np.asarray(fault_sites, dtype=np.int64)
        tag = hashlib.sha1(self.source.encode()).hexdigest()[:12]
        self.kernel = mx.fast.metal_kernel(
            name=f"lanes_{tag}",
            input_names=["st", "mem", "dout", "ctl", "hsh", "wave", "sch", "prev", "P", "flt"],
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
                        self._P, self._flt],
                grid=(self.NT, 1, 1), threadgroup=(min(self.threadgroup, self.NT), 1, 1),
                output_shapes=[(self.NT,)], output_dtypes=[mx.uint32])[0]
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
