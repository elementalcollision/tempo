"""Bit-sliced CPU evaluator of a compiled netlist (lanes.netlist.Program), and
the lane machinery around it: one TEMPO program per lane, loaded, booted
over the SPI host port, run under its stimulus schedule, observed at the
pads and read out by net name, as test/cosim/test_cosim.py does for one
program on the RTL.

Every net is a numpy uint64 vector of W words: lane l is bit l % 64 of word
l // 64, so L = 64 W lanes evaluate at once. A cycle is:

    1. inputs: ui_in[2:0] from the lane's boot waveform (lanes.host; idle
       afterwards), ui_in[7:3] from its stimulus schedule, rst_n from the
       waveform, ena = 1;
    2. the `pre` gates (the cone of uio_oe / uio_out, state only), then the
       pad resolution of test/tempo_tb/pins.py PinBus: uio_in = oe ? out : 1
       (the chip wins, else the weak pull-up; the co-simulation never drives
       uio externally);
    3. the remaining gates, level by level;
    4. the pads are sampled: pins 0..7 (resolved uio), 9 (IRQ, uo_out[1]),
       10..15 (uo_out[7:2]); every change of a lane with TIME > 0 is folded
       into that lane's edge hash (lanes.events) at the lane's TIME, which is
       what PinBus records (cycle + time_q - cycle);
    5. the clock edge: the SRAM macro (per-lane 1024 x 32 array; write with
       bit mask, else registered read on A_REN; A_DOUT holds otherwise), then
       every flop Q <- D.

Lane lifecycle (NetlistLanes): IDLE -> BOOT (power-on state: every flop and
the read register 0, the SRAM = program image + zeros; then the boot
waveform: reset, IRQ_MASK, PUSH, CTRL) -> RUN (until every started thread
has halted, read from u_top.u_core.halted_r) -> POST (post_cycles more
cycles, stimulus still applied, as the RTL harness keeps its stimulus
driver and PinBus running until it notices the halt) -> DONE (result() reads
the state by name) or TIMEOUT.
"""
from __future__ import annotations

import operator

import numpy as np

from . import events, host
from .netlist import OP_ID, Program

IDLE, BOOT, RUN, POST, DONE, TIMEOUT = 0, 1, 2, 3, 4, 5
NO_TIME = -(1 << 40)
STATE_NAMES = ("IDLE", "BOOT", "RUN", "POST", "DONE", "TIMEOUT")

PAD_PINS = tuple(range(0, 8)) + (9,) + tuple(range(10, 16))
STIM_PINS = (19, 20, 21, 22, 23)
DATA_WORD0, DATA_WORDS = 0x300, 256
ONES = np.uint64(0xFFFFFFFFFFFFFFFF)
_B = [np.uint64(1) << np.uint64(i) for i in range(64)]


def pack_schedule(schedule, horizon=None):
    """(t, pin, level) events -> uint32 t << 4 | (pin - 19) << 1 | level."""
    a = np.asarray(schedule, dtype=np.int64).reshape(-1, 3)
    if horizon is not None:
        a = a[a[:, 0] < horizon]
    return ((a[:, 0] << 4) | ((a[:, 1] - STIM_PINS[0]) << 1) | a[:, 2]).astype(np.uint32)


# ==========================================================================
# bit-plane <-> per-lane value conversion
# ==========================================================================

def lane_bits(planes):
    """[k, W] uint64 -> [k, 64 W] uint8 (0/1), lane-major within each row."""
    planes = np.ascontiguousarray(planes)
    k, W = planes.shape
    return np.unpackbits(planes.view(np.uint8).reshape(k, W * 8), axis=1, bitorder="little")


def pack_lanes(bits):
    """[k, L] bool/uint8 -> [k, L/64] uint64 bit planes."""
    bits = np.asarray(bits, dtype=np.uint8)
    k, L = bits.shape
    return np.packbits(bits, axis=1, bitorder="little").view(np.uint64).reshape(k, L // 64)


def lane_values(planes):
    """[k, W] uint64 bit planes (bit 0 first, k <= 32) -> [L] uint32 per-lane values."""
    k = planes.shape[0]
    bits = lane_bits(planes)                          # [k, L]
    if k < 32:
        bits = np.vstack([bits, np.zeros((32 - k, bits.shape[1]), np.uint8)])
    by = np.packbits(bits, axis=0, bitorder="little")  # [4, L]
    return np.ascontiguousarray(by.T).view(np.uint32).reshape(-1)


def value_planes(vals, k=32):
    """[L] uint32 -> [k, W] uint64 bit planes."""
    vals = np.ascontiguousarray(vals, dtype=np.uint32)
    bits = np.unpackbits(vals.view(np.uint8).reshape(-1, 4), axis=1, bitorder="little")   # [L, 32]
    return pack_lanes(np.ascontiguousarray(bits[:, :k].T))


# ==========================================================================
# batched loading (load_many)
# ==========================================================================

CLEAR_GAP = 8        # columns: a run of loaded words further apart than this gets its own masked AND

_INT_DTYPES = frozenset(np.dtype(t) for t in (np.bool_, np.int8, np.int16, np.int32, np.int64,
                                                np.uint8, np.uint16, np.uint32, np.uint64))


def clear_lanes(planes, sel, gap=CLEAR_GAP):
    """planes[:, l // 64] &= ~(1 << l % 64) for every lane l with sel[l]: planes is a writable
    [rows, L/64] uint64 view of bit planes (lane l = bit l % 64 of column l // 64), sel an [L] bool.
    The same result as one clear per lane, as one masked AND per run of nearby columns: a single column
    is a strided walk through every row (a cache line per row, the cost of a per-lane clear), a run of
    columns is streamed, and the columns between the loaded ones are ANDed with all ones."""
    m = np.packbits(sel, bitorder="little").view("<u8").astype(np.uint64)     # bit l % 64 of word l // 64
    cols = np.flatnonzero(m)
    if not len(cols):
        return
    keep = ~m
    brk = np.flatnonzero(np.diff(cols) > gap)
    starts = [int(cols[0])] + (cols[brk + 1]).tolist()
    ends = (cols[brk]).tolist() + [int(cols[-1])]
    for a, b in zip(starts, ends):
        v = planes[:, a:b + 1]
        np.bitwise_and(v, keep[a:b + 1], out=v)


_GET = {k: operator.attrgetter(k) for k in ("words", "wave", "sch", "threads", "seed")}
_NDIM, _DTYPE = operator.attrgetter("ndim"), operator.attrgetter("dtype")


def _rows(packets, field, limit):
    """(arrays, lengths) of one packet field if every one is a 1-D integer ndarray (writing it into
    an integer row cannot fail) of at most `limit` entries, else None."""
    xs = list(map(_GET[field], packets))
    if (set(map(type, xs)) != {np.ndarray} or set(map(_NDIM, xs)) != {1}
            or not set(map(_DTYPE, xs)) <= _INT_DTYPES):
        return None
    n = list(map(len, xs))
    if limit is not None and max(n) > limit:
        return None
    return xs, n


def batch_plan(lanes, packets, L, mem_words, thr_dtype, wmax=None, emax=None):
    """What load_many needs to put packets[i] into lanes[i] in one batch: (lanes as an int64 array,
    the [L] bool selection, (arrays, lengths) of the images, waveforms and schedules, threads as an
    array, the tags), or None when the loads must go through load_arrays one by one to have its
    exact effect: a lane outside [0, L) or loaded twice (the order of the loads would matter), a
    waveform or schedule longer than wmax / emax (load_arrays raises, after loading the earlier
    lanes), an image longer than the SRAM, anything but 1-D integer arrays, threads outside
    thr_dtype. Planning writes nothing."""
    try:
        k = len(packets)
        ln = np.asarray(lanes)
        if ln.shape != (k,) or ln.dtype not in _INT_DTYPES or ln.dtype == np.bool_:
            return None
        ln = ln.astype(np.int64)
        if int(ln.min()) < 0 or int(ln.max()) >= L:
            return None
        sel = np.zeros(L, bool)
        sel[ln] = True
        if int(np.count_nonzero(sel)) != k:
            return None
        words, wave, sch = _rows(packets, "words", mem_words), _rows(packets, "wave", wmax), _rows(packets, "sch", emax)
        if words is None or wave is None or sch is None:
            return None
        thr = np.array(list(map(_GET["threads"], packets)))
        info = np.iinfo(thr_dtype)
        if thr.dtype not in _INT_DTYPES or int(thr.min()) < info.min or int(thr.max()) > info.max:
            return None
        return ln, sel, words, wave, sch, thr, list(map(_GET["seed"], packets))
    except (TypeError, ValueError, OverflowError, AttributeError):   # odd input: load_arrays meets it in order
        return None


# ==========================================================================
# the evaluator
# ==========================================================================

class BitSim:
    """Evaluates a Program over L = 64 W lanes. Holds the net vector V, the
    SRAM contents and the SRAM read register; knows nothing about TEMPO."""

    def __init__(self, prog: Program, W: int):
        self.p = prog
        self.W = W
        self.L = 64 * W
        self.V = np.zeros((prog.n_nets, W), dtype=np.uint64)
        self.V[1] = ONES
        self.mem = np.zeros((self.L, 1024), dtype=np.uint32)
        self.pre = [self._prep(g) for g in prog.pre]
        self.main = [self._prep(g) for g in prog.groups]
        self.has_mem = bool(prog.mem)
        if self.has_mem:
            m = prog.mem
            self.m_ctl = np.concatenate([m["A_MEN"], m["A_WEN"], m["A_REN"]])
            self.m_addr, self.m_din, self.m_bm = m["A_ADDR"], m["A_DIN"], m["A_BM"]
        self.d = prog.d
        self.faults = {}         # group index -> (rows, and_masks [k, W], or_masks [k, W])

    def set_faults(self, sites, and_masks, or_masks):
        """Force combinational nets per lane: after the gate computing site
        k runs, V[site] = (V[site] & and_masks[k]) | or_masks[k] ([W] each)."""
        self.faults = {}
        where = {}
        for gi, g in enumerate(self.p.pre + self.p.groups):
            where.update({n: gi for n in range(g.lo, g.hi)})
        for k, n in enumerate(sites):
            gi = where[int(n)]
            rows, a, o = self.faults.get(gi, ([], [], []))
            rows.append(int(n))
            a.append(and_masks[k])
            o.append(or_masks[k])
            self.faults[gi] = (rows, a, o)
        self.faults = {gi: (np.array(r), np.array(a, dtype=np.uint64), np.array(o, dtype=np.uint64))
                       for gi, (r, a, o) in self.faults.items()}

    def _prep(self, g):
        def idx(a):
            if a is None:
                return None
            if len(a) > 1 and np.all(np.diff(a) == 1):
                return slice(int(a[0]), int(a[-1]) + 1)
            return a
        n = g.hi - g.lo
        bufs = [np.empty((n, self.W), np.uint64) for _ in range(3)]
        return (g.op, g.lo, g.hi, idx(g.a), idx(g.b), idx(g.s), bufs)

    def _run(self, groups, base=0):
        V = self.V
        take = np.take
        faults = self.faults
        NOT, AND, OR, XOR, NAND, NOR, XNOR, ANDNOT, ORNOT, MUX = range(10)
        for gi, (op, lo, hi, a, b, s, (ba, bb, bs)) in enumerate(groups, base):
            out = V[lo:hi]
            A = V[a] if isinstance(a, slice) else take(V, a, axis=0, out=ba)
            if op == NOT:
                np.invert(A, out=out)
            else:
                B = V[b] if isinstance(b, slice) else take(V, b, axis=0, out=bb)
                if op == AND:
                    np.bitwise_and(A, B, out=out)
                elif op == OR:
                    np.bitwise_or(A, B, out=out)
                elif op == XOR:
                    np.bitwise_xor(A, B, out=out)
                elif op == NAND:
                    np.bitwise_and(A, B, out=out)
                    np.invert(out, out=out)
                elif op == NOR:
                    np.bitwise_or(A, B, out=out)
                    np.invert(out, out=out)
                elif op == XNOR:
                    np.bitwise_xor(A, B, out=out)
                    np.invert(out, out=out)
                elif op == ANDNOT:
                    np.invert(B, out=bs)
                    np.bitwise_and(A, bs, out=out)
                elif op == ORNOT:
                    np.invert(B, out=bs)
                    np.bitwise_or(A, bs, out=out)
                else:  # MUX: s ? b : a  ==  a ^ ((a ^ b) & s)
                    S = V[s] if isinstance(s, slice) else take(V, s, axis=0, out=bs)
                    t = np.bitwise_xor(A, B)
                    np.bitwise_and(t, S, out=t)
                    np.bitwise_xor(A, t, out=out)
            if faults and gi in faults:
                rows, fa, fo = faults[gi]
                V[rows] = (V[rows] & fa) | fo

    def eval_pre(self):
        self._run(self.pre, 0)

    def eval_main(self):
        self._run(self.main, len(self.pre))

    def clock(self, active=None):
        """The rising edge: SRAM, then every flop. `active` (optional [W]
        uint64 mask) limits the SRAM update to those lanes (the flops of
        inactive lanes still clock; their state is irrelevant)."""
        V = self.V
        p = self.p
        if self.has_mem:
            ctl = lane_bits(V[self.m_ctl])                    # [3, L]: men, wen, ren
            men, wen, ren = ctl[0].astype(bool), ctl[1].astype(bool), ctl[2].astype(bool)
            if active is not None:
                act = lane_bits(active[None, :])[0].astype(bool)
                men &= act
            wl = np.nonzero(men & wen)[0]
            rl = np.nonzero(men & ren)[0]
            if len(wl) or len(rl):
                addr = lane_values(V[self.m_addr]) & 0x3FF
                if len(wl):
                    din = lane_values(V[self.m_din])
                    bm = lane_values(V[self.m_bm])
                    a = addr[wl]
                    old = self.mem[wl, a]
                    new = (old & ~bm[wl]) | (din[wl] & bm[wl])
                    self.mem[wl, a] = new
                if len(rl):
                    rd = self.mem[rl, addr[rl]]
                    wr = men & wen & ren                      # write-through (never used by TEMPO)
                    dout = lane_values(V[p.dout_lo:p.dout_hi])
                    dout[rl] = rd
                    if wr.any():
                        wt = np.nonzero(wr)[0]
                        dout[wt] = self.mem[wt, addr[wt]]
                    newdout = value_planes(dout, p.dout_hi - p.dout_lo)
                else:
                    newdout = None
            else:
                newdout = None
        V[p.q_lo:p.q_hi] = np.take(V, self.d, axis=0)
        if self.has_mem and newdout is not None:
            V[p.dout_lo:p.dout_hi] = newdout

    # ---- per-lane access by net
    def get(self, nets, lane):
        """Integer value of `nets` (bit 0 first) in one lane; -1 entries read 0."""
        w, b = divmod(lane, 64)
        v = 0
        for i, n in enumerate(nets):
            if n >= 0 and (int(self.V[n, w]) >> b) & 1:
                v |= 1 << i
        return v

    def set(self, nets, lane, value):
        w, b = divmod(lane, 64)
        bit = _B[b]
        for i, n in enumerate(nets):
            if n < 0:
                continue
            if (value >> i) & 1:
                self.V[n, w] |= bit
            else:
                self.V[n, w] &= ~bit

    def clear_lane_state(self, lane):
        """Power-on: every flop and the SRAM read register of the lane to 0."""
        w, b = divmod(lane, 64)
        self.V[self.p.q_lo:self.p.dout_hi, w] &= ~_B[b]


# ==========================================================================
# lanes: TEMPO programs on the netlist
# ==========================================================================

class NetlistLanes:
    """L lanes of TEMPO on a compiled netlist (see the module docstring)."""

    LOAD_MANY_MIN = 40       # smaller batches load lane by lane (load_many's fixed cost is ~13 us a call)
    load_fallbacks = 0       # batches of at least LOAD_MANY_MIN that batch_plan sent lane by lane

    def __init__(self, prog: Program, W: int, post_cycles=64, max_cycles=300_000, half=1, sim=None,
                 keep_events=False):
        self.p = prog
        self.sim = sim or BitSim(prog, W)
        self.W, self.L = W, 64 * W
        L = self.L
        self.post_cycles = post_cycles
        self.max_cycles = max_cycles
        self.half = half
        self.keep_events = keep_events
        self.state = np.zeros(L, np.int8)
        self.cycle = np.zeros(L, np.int64)          # cycles since load
        self.boot_len = np.zeros(L, np.int64)
        self.run_cycles = np.zeros(L, np.int64)
        self.post_left = np.zeros(L, np.int64)
        self.threads = np.ones(L, np.int8)
        self.wave = np.zeros((L, 1), np.uint8)
        self.stim = np.zeros(L, np.uint8)           # ui_in[7:3]
        self.sch_t = np.full((L, 1), np.iinfo(np.int64).max, np.int64)
        self.sch_pin = np.zeros((L, 1), np.uint8)
        self.sch_lvl = np.zeros((L, 1), np.uint8)
        self.sch_ptr = np.zeros(L, np.int64)
        self.sch_n = np.zeros(L, np.int64)
        self.h = np.zeros(L, np.uint64)
        self.nev = np.zeros(L, np.int64)
        self.ev_lists = [[] for _ in range(L)] if keep_events else None
        self.tags = [None] * L
        n = prog.names
        self.n_halted = np.array([n["u_top.u_core.halted_r[0]"][0], n["u_top.u_core.halted_r[1]"][0]])
        self.n_time = n["u_top.time_q"]
        ui = prog.inputs["ui_in"]
        self.n_host = ui[:3]
        self.n_stim = ui[3:8]
        self.n_rstn = prog.inputs["rst_n"]
        self.n_ena = prog.inputs.get("ena")
        self.n_uio_in = prog.inputs["uio_in"]
        self.n_oe = prog.outputs["uio_oe"]
        self.n_out = prog.outputs["uio_out"]
        uo = prog.outputs["uo_out"]
        self.n_pads_uo = np.array([uo[1]] + list(uo[2:8]))          # pins 9, 10..15
        self.prev = np.zeros((len(PAD_PINS), W), np.uint64)
        # TIME per lane, tracked from the host's time_rst pulse (the CTRL
        # write): time_q restarts at 0 on the edge that ends a cycle with
        # time_rst high and counts every cycle after; NO_TIME before that
        self.t = np.full(L, NO_TIME, np.int64)
        self.n_time_rst = n["u_top.time_rst"]
        self.check_time = False

    # ------------------------------------------------------------------ loading
    def load(self, lane, words, h2c, threads, irq_mask, schedule=None, tag=None, horizon=None):
        """Put a program in `lane`: power-on state, SRAM = image + zeros, boot
        waveform (reset, IRQ_MASK, PUSH h2c, CTRL), stimulus schedule."""
        wave = host.boot_wave(h2c, irq_mask, threads, self.half)
        self.load_arrays(lane, words, wave, pack_schedule(schedule or [], horizon), threads, tag)

    def load_arrays(self, lane, words, wave, sch, threads, tag=None):
        # load_many must leave exactly the state this does: a field added here goes there too
        """load() with the boot waveform and the packed schedule precomputed
        (lanes.jobs.Packet): sch is uint32 t << 4 | (pin - 19) << 1 | level."""
        s = self.sim
        s.clear_lane_state(lane)
        s.mem[lane] = 0
        s.mem[lane, :len(words)] = words
        if wave.shape[0] > self.wave.shape[1]:
            grow = max(wave.shape[0], 2 * self.wave.shape[1]) - self.wave.shape[1]
            self.wave = np.concatenate([self.wave, np.zeros((self.L, grow), np.uint8)], 1)
        self.wave[lane, :len(wave)] = wave
        self.boot_len[lane] = len(wave)
        self.threads[lane] = threads
        self.cycle[lane] = 0
        self.run_cycles[lane] = 0
        self.stim[lane] = 0
        n = len(sch)
        if n + 1 > self.sch_t.shape[1]:
            grow = max(n + 1, 2 * self.sch_t.shape[1]) - self.sch_t.shape[1]
            self.sch_t = np.concatenate([self.sch_t, np.full((self.L, grow), np.iinfo(np.int64).max, np.int64)], 1)
            self.sch_pin = np.concatenate([self.sch_pin, np.zeros((self.L, grow), np.uint8)], 1)
            self.sch_lvl = np.concatenate([self.sch_lvl, np.zeros((self.L, grow), np.uint8)], 1)
        self.sch_t[lane] = np.iinfo(np.int64).max
        if n:
            sch = np.asarray(sch, dtype=np.uint32)
            self.sch_t[lane, :n] = sch >> 4
            self.sch_pin[lane, :n] = (sch >> 1) & 7
            self.sch_lvl[lane, :n] = sch & 1
        self.sch_ptr[lane] = 0
        self.sch_n[lane] = n
        self.h[lane] = 0
        self.nev[lane] = 0
        if self.keep_events:
            self.ev_lists[lane] = []
        self.tags[lane] = tag
        self.t[lane] = NO_TIME
        self.state[lane] = BOOT

    def load_many(self, lanes, packets):
        """load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed) for each (lane, p) in order,
        batched: the same state afterwards (lanes/tests/test_load_many.py compares every array). Loads
        the batch does not cover (see batch_plan) take the per-lane path."""
        if len(lanes) != len(packets):
            raise ValueError(f"{len(lanes)} lanes for {len(packets)} packets")
        if not len(packets):
            return
        plan = None
        if len(packets) >= self.LOAD_MANY_MIN:
            plan = batch_plan(lanes, packets, self.L, self.sim.mem.shape[1], self.threads.dtype)
            self.load_fallbacks += plan is None
        if plan is None:
            for lane, p in zip(list(lanes), packets):
                self.load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed)
            return
        ln, sel, (words, nw), (waves, nv), (schs, ns), thr, seeds = plan
        s = self.sim
        clear_lanes(s.V[self.p.q_lo:self.p.dout_hi], sel)
        s.mem[ln] = 0
        # the waveform and schedule tables grow as the loads in order grow them (the fill is the same)
        width = w0 = self.wave.shape[1]
        for n in nv:
            if n > width:
                width = max(n, 2 * width)
        if width > w0:
            self.wave = np.concatenate([self.wave, np.zeros((self.L, width - w0), np.uint8)], 1)
        width = e0 = self.sch_t.shape[1]
        for n in ns:
            if n + 1 > width:
                width = max(n + 1, 2 * width)
        if width > e0:
            grow = width - e0
            self.sch_t = np.concatenate([self.sch_t, np.full((self.L, grow), np.iinfo(np.int64).max, np.int64)], 1)
            self.sch_pin = np.concatenate([self.sch_pin, np.zeros((self.L, grow), np.uint8)], 1)
            self.sch_lvl = np.concatenate([self.sch_lvl, np.zeros((self.L, grow), np.uint8)], 1)
        self.boot_len[ln] = nv
        self.threads[ln] = thr
        self.cycle[ln] = 0
        self.run_cycles[ln] = 0
        self.stim[ln] = 0
        self.sch_t[ln] = np.iinfo(np.int64).max
        mem, wave, sch_t, sch_pin, sch_lvl, tags = s.mem, self.wave, self.sch_t, self.sch_pin, self.sch_lvl, self.tags
        for lane, w, a, v, b, sch, n, seed in zip(ln.tolist(), words, nw, waves, nv, schs, ns, seeds):
            mem[lane, :a] = w
            wave[lane, :b] = v
            if n:
                sch = np.asarray(sch, dtype=np.uint32)
                sch_t[lane, :n] = sch >> 4
                sch_pin[lane, :n] = (sch >> 1) & 7
                sch_lvl[lane, :n] = sch & 1
            tags[lane] = seed
        self.sch_ptr[ln] = 0
        self.sch_n[ln] = ns
        self.h[ln] = 0
        self.nev[ln] = 0
        if self.keep_events:
            for lane in ln.tolist():
                self.ev_lists[lane] = []
        self.t[ln] = NO_TIME
        self.state[ln] = BOOT

    # ------------------------------------------------------------------ vectorised readout
    def bits(self, nets, lanes):
        """[len(nets), len(lanes)] 0/1 values of nets (-1 reads 0) in lanes."""
        nets = np.where(np.asarray(nets) < 0, 0, nets)
        lanes = np.asarray(lanes)
        rows = self.sim.V[nets][:, lanes // 64]
        return ((rows >> (lanes % 64).astype(np.uint64)) & np.uint64(1)).astype(np.uint32)

    def result_vectors(self, lanes):
        """lanes.readout vectors of these (finished) lanes."""
        from .readout import NetReader, O_HLO, O_HHI, O_CNT
        if not hasattr(self, "_reader"):
            self._reader = NetReader(self.p)
        v = self._reader.vectors(self.bits, self.sim.mem, lanes, self.threads)
        lanes = np.asarray(lanes)
        v[:, O_HLO] = (self.h[lanes] & np.uint64(0xFFFFFFFF)).astype(np.uint32)
        v[:, O_HHI] = (self.h[lanes] >> np.uint64(32)).astype(np.uint32)
        v[:, O_CNT] = self.nev[lanes]
        return v

    # ------------------------------------------------------------------ one cycle
    def _cycle(self, record=True):
        s, V, L = self.sim, self.sim.V, self.L
        st = self.state
        live = (st == BOOT) | (st == RUN) | (st == POST)
        t = self.t
        # stimulus: events with t <= TIME once TIME has been reset (drive_schedule)
        if record:
            act = live & (t >= 0)
            if act.any():
                lanes = np.nonzero(act)[0]
                while True:
                    ptr = self.sch_ptr[lanes]
                    due = self.sch_t[lanes, ptr] <= t[lanes]
                    if not due.any():
                        break
                    ln = lanes[due]
                    p = self.sch_ptr[ln]
                    pin = self.sch_pin[ln, p]
                    lvl = self.sch_lvl[ln, p]
                    bit = (np.uint8(1) << pin).astype(np.uint8)
                    self.stim[ln] = np.where(lvl != 0, self.stim[ln] | bit, self.stim[ln] & ~bit)
                    self.sch_ptr[ln] += 1
                    lanes = ln
        # host pins / reset from the boot waveform
        boot = st == BOOT
        hostv = np.full(L, host.IDLE, np.uint8)
        if boot.any():
            bl = np.nonzero(boot)[0]
            c = np.minimum(self.cycle[bl], self.wave.shape[1] - 1)
            hostv[bl] = np.where(self.cycle[bl] < self.boot_len[bl], self.wave[bl, c], host.IDLE)
        bits = np.empty((9, L), np.uint8)
        bits[0] = hostv & 1
        bits[1] = (hostv >> 1) & 1
        bits[2] = (hostv >> 2) & 1
        for i in range(5):
            bits[3 + i] = (self.stim >> i) & 1
        bits[8] = (hostv >> 3) & 1
        planes = pack_lanes(bits)
        V[self.n_host] = planes[0:3]
        V[self.n_stim] = planes[3:8]
        V[self.n_rstn] = planes[8:9]
        if self.n_ena is not None:
            V[self.n_ena] = ONES
        # uio pads: the chip's OE wins, else the pull-up
        s.eval_pre()
        oe = V[self.n_oe]
        uio = (oe & V[self.n_out]) | ~oe
        V[self.n_uio_in] = uio
        s.eval_main()
        # pad sampling
        pads = np.empty((len(PAD_PINS), self.W), np.uint64)
        pads[:8] = uio
        pads[8:] = V[self.n_pads_uo]
        ch = pads ^ self.prev
        self.prev = pads
        if record:
            recmask = pack_lanes((live & (t > 0))[None, :])[0]
            ch &= recmask
            if ch.any():
                self._record(ch, pads, t)
        trst = lane_bits(V[self.n_time_rst])[0].astype(bool)
        # the clock edge
        s.clock()
        # bookkeeping
        self.t = np.where(trst, 0, np.where(t >= 0, t + 1, t))
        if self.check_time:
            tq = lane_values(V[self.n_time])
            ok = (self.t < 0) | ~live | (tq == (self.t & 0xFFFFFFFF))
            assert ok.all(), f"TIME tracking diverged in lanes {np.nonzero(~ok)[0][:8]}"
        self.cycle[live] += 1
        self._advance(st, live)

    def _record(self, ch, pads, t):
        cb = lane_bits(ch)
        lv = lane_bits(pads)
        for k, pin in enumerate(PAD_PINS):
            ln = np.nonzero(cb[k])[0]
            if len(ln) == 0:
                continue
            level = lv[k, ln]
            self.h[ln] = events.fold_np(self.h[ln], t[ln], np.full(len(ln), pin), level)
            self.nev[ln] += 1
            if self.keep_events:
                for l, v in zip(ln.tolist(), level.tolist()):
                    self.ev_lists[l].append((int(t[l]), pin, v))

    def _advance(self, st, live):
        s = self.sim
        # a POST cycle just ended
        was_post = st == POST
        self.post_left[was_post] -= 1
        st[was_post & (self.post_left <= 0)] = DONE
        # the boot waveform is consumed: the lane runs
        st[(st == BOOT) & (self.cycle >= self.boot_len)] = RUN
        # halt detection on the state after this edge
        run = st == RUN
        if run.any():
            hb = lane_bits(s.V[self.n_halted])
            allh = (hb[0] == 1) & ((hb[1] == 1) | (self.threads == 1))
            self.run_cycles[run] += 1
            to_post = run & allh
            st[to_post] = POST
            self.post_left[to_post] = self.post_cycles
            if self.post_cycles <= 0:
                st[to_post] = DONE
            st[run & ~allh & (self.run_cycles >= self.max_cycles)] = TIMEOUT

    def step(self, n=1):
        for _ in range(n):
            self._cycle()

    def busy(self):
        st = self.state
        return bool(((st == BOOT) | (st == RUN) | (st == POST)).any())

    def run_until_done(self, max_cycles=None):
        n = 0
        while self.busy():
            self._cycle()
            n += 1
            if max_cycles is not None and n >= max_cycles:
                break
        return n

    # ------------------------------------------------------------------ readout
    def _get(self, name, lane, bit=None):
        nets = self.p.names[name]
        return self.sim.get(nets if bit is None else nets[bit:bit + 1], lane)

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
        """The compared state of a finished lane, as cosim.common.iss_state
        names it, read by net name: r1..r7 per thread, POUT, PINCFG, HALTCODE,
        the data area, the C2H FIFO in order, FLAGS, STATUS as the harness
        reads it after popping C2H (C2H level 0, h2c_ovf cleared by its
        earlier STATUS polls, IRQ without the C2H source), the edge hash."""
        g = lambda nm: self._get(nm, lane)  # noqa: E731
        hc = g("u_top.haltcode")
        st = {
            "regs": self.regs(lane, 0),
            "pout": g("u_top.pout_q"),
            "pincfg": g("u_top.pcfg_q"),
            "haltcode": hc & 0xFF,
            "data": [int(x) for x in self.sim.mem[lane, DATA_WORD0:DATA_WORD0 + DATA_WORDS]],
            "c2h": self.c2h(lane),
            "flags": g("u_top.flags_q"),
        }
        if self.threads[lane] == 2:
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
        st["pin_hash"] = int(self.h[lane])
        st["pin_count"] = int(self.nev[lane])
        if self.keep_events:
            st["pin_events"] = list(self.ev_lists[lane])
        return st

    def time_of(self, lane):
        return self._get("u_top.time_q", lane)
