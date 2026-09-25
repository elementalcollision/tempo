"""Vectorised port of tools/tempo/iss.py: L independent TEMPO machines, one
per lane, advanced one clock cycle at a time with numpy.

The scalar ``tools.tempo.iss.Machine`` is the reference in every detail; this
module reproduces its state cycle for cycle (``snapshot(lane)`` equals
``machine_snapshot(m)`` of the equivalent Machine after every cycle, checked
by lanes/iss_lockstep.py).

State layout (plain arrays, one GPU thread per lane in a later Metal port):

* per lane ``[L]``: time (int64, *unmasked* like the Python int), slot_phase,
  pout/dir/od, the external pad drives as one 24-bit word (``ext``), the
  synchronizer (sync0, sync1, pins_tick, pins_prev), the pad-log state
  (prev_drive as a 16-bit word, log length, splitmix hash + count of the
  compared edges), illegal, signals, host_flags, irq_mask, scratch, h2c_ovf,
  the two host FIFOs as 4-entry rings ``[L, 4]`` + head + count, memory
  ``[L, 1024]`` (int64 holding 32-bit words), the harness state machine
  (state, cycles, run_cycles, post_count) and the stimulus schedule (a row
  in a shared ``[R, CAP]`` table of packed events ``t << 8 | pin << 1 |
  level``, a pointer, an end and the next event's time).
* per thread, flat ``[2L]`` with index ``lane * 2 + tid``: every ThreadState
  field (``t_<name>``), registers ``[2L, 8]``, the timed-output queue as
  ``[2L, 2]`` arrays + count, the pending watcher config split into
  valid/en/pin/cond.
* per serializer unit, flat ``[2L]`` with index ``lane * 2 + unit``: every
  SerState field (``s_<name>``); the Optional pending registers are split
  into a valid flag + value.

Dispatch: each cycle the executing thread of every stepped lane is
((time + slot_phase) & 1) ^ 1. Lanes whose executing thread has an
instruction (a fresh fetch or a blocked ``ir`` retry) are decoded through a
1024-entry table indexed by (opcode, rt, f) -> mnemonic id (derived from
isa.OPCODE_TABLE with isa.decode's exact rules: f picks a mnemonic only in
the defined pairs, and the undefined opcodes and group sub-opcodes have ids of
their own), sorted by mnemonic id (a
stable radix sort on uint8 ids), and every mnemonic present gets one handler
call on its contiguous slice of the sorted operand arrays. Register results,
done flags and next PCs are collected in per-slice outputs and committed in
one scatter. Peripherals run only over the lanes / units where they are
active.

Two cycle paths, identical in every state bit (tests/test_iss_vec.py runs
both side by side): with at least full_min_frac of the lanes active,
_cycle_full computes the per-lane work (pads, synchronizer, issue / execute
selection, serializer override, pad log) on whole [L] / [2L] arrays and
writes it back only where a lane is active; below that, _cycle gathers the
active lanes first. Most of a cycle's cost is the fixed cost of its numpy
calls (on the M5 Max ~0.4 ms per cycle once ~1,000 lanes are active, plus
~0.12 us per lane), so a VecISS is cheapest per lane-cycle with thousands of
lanes.
"""
from __future__ import annotations

import struct
from dataclasses import fields
from types import SimpleNamespace

import numpy as np

import lanes.paths  # noqa: F401
from lanes import events as E
from tools.tempo import isa
from tools.tempo.iss import UNIT_OPS_WITHOUT_RD, SerState, ThreadState

__all__ = ["IDLE", "RUN", "POST", "DONE", "TIMEOUT", "VecISS", "machine_snapshot",
           "MNEMONICS", "DECODE_TABLE", "decode_np", "decode_operands"]

IDLE, RUN, POST, DONE, TIMEOUT = 0, 1, 2, 3, 4

M32 = 0xFFFFFFFF
SIGN = 0x80000000
LOG_MASK = 0xFEFF            # pad bits logged by Machine._log_output_changes: 0..7, 9..15
PAD_PINS = tuple(range(0, 8)) + (9,) + tuple(range(10, 16))   # cosim.common.PAD_PINS
CSR_IRQ_MASK = 0x0C
RUN_WORD = 1 | (1 << 16)
RUN_WORD2 = 1 | 2 | (1 << 16)
DATA_WORD0, DATA_WORDS = 0x300, 256
BIG_T = np.int64(1) << np.int64(62)

# ==========================================================================
# Decode table
# ==========================================================================

MNEMONICS = [d.mnemonic for d in isa.OPCODE_TABLE] + ["ILL_OP", "ILL_SER", "ILL_CRC", "ILL_SYS"]
MN = {n: i for i, n in enumerate(MNEMONICS)}
NMN = len(MNEMONICS)
DEFS = list(isa.OPCODE_TABLE) + [None] * 4
_ILL_GROUP = {isa.SER_OP: MN["ILL_SER"], isa.CRC_OP: MN["ILL_CRC"], isa.SYS_OP: MN["ILL_SYS"]}


def _build_decode_table():
    """key = opcode << 4 | rt << 1 | f  ->  mnemonic id, following isa.decode:
    a group opcode selects by sub (= rt), then a def whose f_value is None
    matches any f, otherwise f must equal f_value; no match -> the undefined
    path (ILL_OP for a plain opcode, ILL_<group> for a group opcode)."""
    tab = np.zeros(1024, dtype=np.int64)
    for key in range(1024):
        op, rt, f = key >> 4, (key >> 1) & 7, key & 1
        cands = [d for d in isa.OPCODE_TABLE if d.opcode == op]
        if op in isa.GROUP_OPCODES:
            cands = [d for d in cands if d.sub == rt]
        hit = [d for d in cands if d.f_value is None or d.f_value == f]
        assert len(hit) <= 1
        if hit:
            tab[key] = MN[hit[0].mnemonic]
        else:
            tab[key] = _ILL_GROUP.get(op, MN["ILL_OP"])
    return tab


DECODE_TABLE = _build_decode_table()
assert NMN <= 256
_DECODE_U8 = DECODE_TABLE.astype(np.uint8)       # mnemonic ids as uint8: np.argsort's radix sort


def decode_key(w):
    return ((w >> 22) & 0x3F0) | ((w >> 16) & 0xF)


def decode_np(words):
    """Mnemonic ids of an int64 array of 32-bit words."""
    w = np.asarray(words, dtype=np.int64) & M32
    return DECODE_TABLE[decode_key(w)]


def _sx(v, bits):
    sb = 1 << (bits - 1)
    return ((v & ((1 << bits) - 1)) ^ sb) - sb


def unpack_np(kind, imm):
    """Vectorised isa._UNPACK[kind] -> {slot: array} (slot names generic)."""
    imm = np.asarray(imm, dtype=np.int64)
    if kind == "none":
        return {}
    if kind == "simm16":
        return {0: _sx(imm, 16)}
    if kind == "uimm16":
        return {0: imm}
    if kind == "uimm8":
        return {0: imm & 0xFF}
    if kind == "uimm5":
        return {0: imm & 0x1F}
    if kind == "target":
        return {0: imm & 0x3FF}
    if kind == "bfe":
        return {"pos": imm & 0x1F, "width": ((imm >> 5) & 0x1F) + 1}
    if kind == "bbs":
        return {"bit": imm & 0x1F, "off": _sx((imm >> 5) & 0x7FF, 11)}
    if kind == "watch":
        return {"pin": imm & 0x1F, "cond": (imm >> 5) & 3, "enable": (imm >> 7) & 1}
    if kind == "waitp":
        return {"pin": imm & 0x1F, "cond": (imm >> 5) & 3}
    if kind == "nbits5":
        return {"nbits": (imm & 0x1F) + 1}
    if kind == "n4":
        return {"n": imm & 0xF}
    raise KeyError(kind)


def decode_operands(words):
    """[(mnemonic, illegal, operands)] of each word, computed with the
    vectorised table and unpackers (for comparison with isa.decode)."""
    w = np.asarray(words, dtype=np.int64) & M32
    mn = decode_np(w)
    rd, rs, rt, f, imm = (w >> 23) & 7, (w >> 20) & 7, (w >> 17) & 7, (w >> 16) & 1, w & 0xFFFF
    out = []
    for i in range(len(w)):
        d = DEFS[mn[i]]
        if d is None:
            out.append(("NOP", True, {}))
            continue
        ops = {}
        if "rd" in d.operand_names:
            ops["rd"] = int(rd[i])
        if "rs" in d.operand_names:
            ops["rs"] = int(rs[i])
        if "rt" in d.operand_names:
            ops["rt"] = int(rt[i])
        if "u" in d.operand_names:
            ops["u"] = int(f[i])
        names = tuple(n for n in d.operand_names if n not in ("rd", "rs", "rt", "u"))
        up = unpack_np(d.imm_kind, imm[i:i + 1])
        for k, v in up.items():
            ops[names[0] if k == 0 else k] = int(v[0])
        out.append((d.mnemonic, False, ops))
    return out


# ==========================================================================
# Small vector helpers
# ==========================================================================

def _s32(x):
    return ((x & M32) ^ SIGN) - SIGN


def _nonneg32(x):
    """isa.sign_extend(x, 32) >= 0"""
    return (x & SIGN) == 0


# index of the lowest set bit of a 16-bit value (the logged pad bits)
_LOWBIT16 = np.zeros(1 << 16, dtype=np.int64)
for _b in range(15, -1, -1):
    _LOWBIT16[(np.arange(1 << 16) >> _b) & 1 == 1] = _b
_LOWBIT16.setflags(write=False)
_U30, _U27, _U31 = np.uint64(30), np.uint64(27), np.uint64(31)
_ONE = np.int64(1)
_U01 = np.array([0, 1], dtype=np.int64)

# the watcher condition (ThreadState.w_cond) at index cond << 2 | prev << 1 | level
_WATCH_HOLDS = np.array([(lv == 0) if c == 0 else (lv == 1) if c == 1 else (pv == 0 and lv == 1) if c == 2
                         else (pv == 1 and lv == 0)
                         for c in range(4) for pv in range(2) for lv in range(2)], dtype=np.bool_)

_REV8 = np.array([int(f"{i:08b}"[::-1], 2) for i in range(256)], dtype=np.int64)


def _brev32(a):
    return ((_REV8[a & 0xFF] << 24) | (_REV8[(a >> 8) & 0xFF] << 16)
            | (_REV8[(a >> 16) & 0xFF] << 8) | _REV8[(a >> 24) & 0xFF])


# ==========================================================================
# State field tables
# ==========================================================================

# ThreadState scalar fields kept as flat [2L] arrays (t_<name>); regs, toq and
# w_cfg are handled separately.
_TH_SKIP = {"tid", "regs", "toq", "w_cfg"}
_TH_FIELDS = [(f.name, getattr(ThreadState(0), f.name)) for f in fields(ThreadState) if f.name not in _TH_SKIP]
_TH_EXTRA = [("w_cfg_v", False), ("w_cfg_en", False), ("w_cfg_pin", 0), ("w_cfg_cond", 0), ("toq_n", 0)]

_SER_PEND = ("pend_cfg", "pend_period", "pend_start")
_SER_FIELDS = [(f.name, getattr(SerState(0), f.name)) for f in fields(SerState)
               if f.name != "idx" and f.name not in _SER_PEND]
_SER_EXTRA = [(p + "_v", False) for p in _SER_PEND] + [(p, 0) for p in _SER_PEND]


def _ext_loaded():
    """The ext word load() writes (computed once)."""
    ext = 0xFFFFFF
    for i in range(19, 24):
        ext &= ~(1 << i)
    ext &= ~(1 << 16)
    ext |= 1 << 17
    ext &= ~(1 << 18)
    return ext


_EXT_LOADED = _ext_loaded()

# per-lane int64 fields that _reset_lane sets to 0 (load() then sets ext, the synchronizers and pins_prev
# (VERIFICATION.md section 8, finding 17) and the schedule pointers)
_LANE_ZEROED = ("time", "slot_phase", "pout", "dir", "od", "sync0", "sync1", "pins_tick", "pins_prev",
                "prev_drive", "pinlog_len", "pin_count", "signals", "host_flags", "irq_mask", "scratch",
                "c2h_head", "c2h_n", "h2c_head", "h2c_n", "time0", "threads_used", "cycles",
                "run_cycles", "post_count")


def _dtype_of(default):
    return np.bool_ if isinstance(default, bool) else np.int64


# ==========================================================================
# VecISS
# ==========================================================================

class VecISS:
    def __init__(self, L, post_cycles=2, max_cycles=300_000, keep_events=False):
        self.L = L
        self.post_cycles = post_cycles
        self.max_cycles = max_cycles
        self.keep_events = keep_events
        N2 = 2 * L

        # Every [2L] thread field (t_<name>) and serializer field (s_<name>) is a
        # row of one [n, 2L] block per prefix and dtype, and the per-lane fields
        # that load() zeroes are rows of one [n, L] block, so resetting a lane
        # (_reset_lane) is one assignment per block instead of one per field.
        self._field_blocks = []                   # (block, defaults as a column)
        for prefix, flds in (("t_", _TH_FIELDS + _TH_EXTRA), ("s_", _SER_FIELDS + _SER_EXTRA)):
            for dt in (np.bool_, np.int64):
                sel = [(name, dflt) for name, dflt in flds if _dtype_of(dflt) is dt]
                blk = np.zeros((len(sel), N2), dtype=dt)
                for i, (name, _) in enumerate(sel):
                    setattr(self, prefix + name, blk[i])
                self._field_blocks.append((blk, np.array([dflt for _, dflt in sel], dtype=dt)[:, None]))
        # ---- threads
        self.t_regs = np.zeros((N2, 8), dtype=np.int64)
        self.t_toq_t = np.zeros((N2, 2), dtype=np.int64)
        self.t_toq_val = np.zeros((N2, 2), dtype=np.int64)
        self.t_toq_mask = np.zeros((N2, 2), dtype=np.int64)
        self.t_toq_enq = np.zeros((N2, 2), dtype=np.int64)
        # ---- lanes
        self._lane_block = np.zeros((len(_LANE_ZEROED), L), dtype=np.int64)
        for i, name in enumerate(_LANE_ZEROED):
            setattr(self, name, self._lane_block[i])
        for name in ("ext", "sched_row", "sched_ptr", "sched_end", "sched_next_t"):
            setattr(self, name, np.zeros(L, dtype=np.int64))
        self.illegal = np.zeros(L, dtype=np.bool_)
        self.h2c_ovf = np.zeros(L, dtype=np.bool_)
        self.pin_hash = np.zeros(L, dtype=np.uint64)
        self.c2h = np.zeros((L, 4), dtype=np.int64)
        self.h2c = np.zeros((L, 4), dtype=np.int64)
        self.mem = np.zeros((L, 1024), dtype=np.int64)
        self.state = np.zeros(L, dtype=np.int8)
        self.sched_row[:] = -1
        self.sched_next_t[:] = BIG_T
        self.events = [[] for _ in range(L)] if keep_events else None

        # schedule row store (shared, refcounted, deduplicated by list identity)
        self._rows = np.zeros((0, 1), dtype=np.int64)
        self._row_ref = []          # refcount per row
        self._row_key = {}          # id(list) -> row
        self._row_keep = {}         # row -> (list, key) keep-alive
        self._row_len = {}          # row -> number of events
        self._free_rows = []        # rows whose refcount dropped to 0

        self.X = SimpleNamespace()
        self._rxq = None            # received bits of the current serializer tick (_tick_serializers)
        self.cov_retired = np.zeros(2 * NMN, dtype=np.int64)   # [mnemonic * 2 + thread]
        self.cov_blocked = np.zeros(NMN, dtype=np.int64)
        self._handlers = [None] * NMN
        self._register_handlers()
        for i, h in enumerate(self._handlers):
            assert h is not None, f"no handler for {MNEMONICS[i]}"

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _reset_lane(self, lane):
        t0, t1 = 2 * lane, 2 * lane + 1
        for blk, dflt in self._field_blocks:        # every t_ and s_ field of both threads / units: its default
            blk[:, t0:t1 + 1] = dflt
        self.t_pc[t1] = 0x200
        for a in (self.t_regs, self.t_toq_t, self.t_toq_val, self.t_toq_mask, self.t_toq_enq):
            a[t0:t1 + 1] = 0
        self._lane_block[:, lane] = 0                # every _LANE_ZEROED field
        self.ext[lane] = 0xFFFFFF
        self.illegal[lane] = False
        self.h2c_ovf[lane] = False
        self.pin_hash[lane] = 0
        self.c2h[lane] = 0
        self.h2c[lane] = 0
        self.mem[lane] = 0
        self._release_row(lane)
        if self.events is not None:
            self.events[lane] = []

    def _release_row(self, lane):
        r = int(self.sched_row[lane])
        if r >= 0:
            self._row_ref[r] -= 1
            if self._row_ref[r] == 0:
                _, key = self._row_keep.pop(r)
                self._row_key.pop(key, None)
                self._free_rows.append(r)
        self.sched_row[lane] = -1
        self.sched_ptr[lane] = 0
        self.sched_end[lane] = 0
        self.sched_next_t[lane] = BIG_T

    def _attach_schedule(self, lane, schedule, horizon):
        key = (id(schedule), horizon)
        r = self._row_key.get(key)
        if r is None or self._row_keep.get(r, (None,))[0] is not schedule:
            if isinstance(schedule, np.ndarray):
                # packed events (lanes.stim.schedule_packed): t << 4 | (pin - 19) << 1 | level, to
                # t << 8 | pin << 1 | level, whose low byte is the packed low 4 bits + (19 << 1)
                e = schedule.astype(np.int64)
                t = e >> 4
                inside = t <= horizon
                e &= 15
                e += 19 << 1
                t <<= 8
                t |= e
                ev = t if inside.all() else t[inside]
            else:
                ev = [(t << 8) | ((p & 0x1F) << 1) | (1 if v else 0) for (t, p, v) in schedule if t <= horizon]
            n = len(ev)
            if n > self._rows.shape[1]:
                nr = np.zeros((self._rows.shape[0], max(n, 2 * self._rows.shape[1])), dtype=np.int64)
                nr[:, :self._rows.shape[1]] = self._rows
                self._rows = nr
            while self._free_rows and self._row_ref[self._free_rows[-1]] != 0:
                self._free_rows.pop()
            if self._free_rows:
                r = self._free_rows.pop()
            else:
                r = len(self._row_ref)
                self._row_ref.append(0)
                if r >= self._rows.shape[0]:           # grow by doubling (copying only when full)
                    nr = np.zeros((max(4, 2 * self._rows.shape[0]), self._rows.shape[1]), dtype=np.int64)
                    nr[:self._rows.shape[0]] = self._rows
                    self._rows = nr
            self._rows[r, :n] = ev
            self._row_key[key] = r
            self._row_keep[r] = (schedule, key)
            self._row_len[r] = n
        self._row_ref[r] += 1
        n = self._row_len[r]
        self.sched_row[lane] = r
        self.sched_ptr[lane] = 0
        self.sched_end[lane] = n
        self.sched_next_t[lane] = (self._rows[r, 0] >> 8) if n else BIG_T

    def load(self, lane, words, h2c, time0, threads, irq_mask, schedule=None):
        """Reset lane `lane` to the power-on Machine() state and start it
        exactly as cosim.common.iss_machine does (see module docstring)."""
        self._reset_lane(lane)
        self.threads_used[lane] = threads
        w = np.asarray(words, dtype=np.int64) & M32
        if len(w) > 1024:
            self.mem[lane, np.arange(len(w)) & 1023] = w
        elif len(w):
            self.mem[lane, :len(w)] = w
        self.irq_mask[lane] = irq_mask & 0x3FF
        self.ext[lane] = _EXT_LOADED
        assert len(h2c) <= 4, "H2C pre-load exceeds the FIFO depth"
        for i, x in enumerate(h2c):
            self.h2c[lane, i] = x & M32
        self.h2c_n[lane] = len(h2c)
        ctrl = RUN_WORD2 if threads == 2 else RUN_WORD
        for tid in (0, 1):
            if (ctrl >> tid) & 1:
                self.t_run[2 * lane + tid] = True
                self.t_halted[2 * lane + tid] = False
        self.time[lane] = time0 & M32
        self.slot_phase[lane] = time0 & 1
        # Machine.align_start's settled pad synchronizers (finding 17): dir, od, POUT and the serializers are
        # idle here, so [7:0] and [23:16] are the external drives
        settled = _EXT_LOADED & 0xFF00FF
        self.sync0[lane] = settled
        self.sync1[lane] = settled
        self.pins_tick[lane] = settled
        self.pins_prev[lane] = settled
        self.time0[lane] = time0
        if schedule is not None:
            self._attach_schedule(lane, schedule, (time0 & M32) + self.max_cycles)
        self.state[lane] = RUN

    # ------------------------------------------------------------------
    # Stepping
    # ------------------------------------------------------------------

    def step(self, n=1):
        for _ in range(n):
            if not self._step_once():
                return

    def run_until_done(self):
        while self._step_once():
            pass

    # Which cycle path _step_once takes (the results are identical either way,
    # only the cost differs): "auto" steps every lane with whole-array
    # operations (_cycle_full) once at least full_min_frac of the lanes are
    # (0.45: below ~40-50% live the gathered path is 3-7% cheaper, the review measured)
    # active, and gathers the active lanes (_cycle) below that; "full" and
    # "idx" force one path (tests).
    cycle_mode = "auto"
    full_min_frac = 0.45

    def _step_once(self):
        # The lane state machine on whole [L] masks: a RUN lane whose started
        # threads have all halted goes to POST (DONE without a post window), a
        # RUN lane at max_cycles to TIMEOUT; RUN and POST lanes are stepped.
        st = self.state
        run_m = st == RUN
        if run_m.any():
            hs = self.t_halted | ~self.t_run
            allh = hs[0::2]
            allh &= hs[1::2]
            allh &= run_m
            if allh.any():
                st[allh] = POST if self.post_cycles > 0 else DONE
                self.post_count[allh] = 0
                run_m &= ~allh
            to = self.run_cycles >= self.max_cycles
            to &= run_m
            if to.any():
                st[to] = TIMEOUT
                run_m &= ~to
        post_m = st == POST
        act = run_m | post_m
        na = int(np.count_nonzero(act))
        if na == 0:
            return False
        npost = int(np.count_nonzero(post_m))
        if na > npost:                  # some RUN lane
            self._apply_schedule(run_m)
            self.run_cycles += run_m
        mode = self.cycle_mode
        if na == self.L and mode != "idx":
            self._cycle_full(None, None)
            self.cycles += 1
        elif mode == "full" or (mode == "auto" and na >= self.full_min_frac * self.L):
            act2 = np.empty(2 * self.L, dtype=np.bool_)
            act2[0::2] = act
            act2[1::2] = act
            self._cycle_full(act, act2)
            self.cycles += act
        else:
            lanes = np.flatnonzero(act)
            self._cycle(lanes, lanes, False)
            self.cycles[lanes] += 1
        if npost:
            self.post_count += post_m
            d = self.post_count >= self.post_cycles
            d &= post_m
            st[d] = DONE
        return True

    def _apply_schedule(self, run_m):
        """Apply every stimulus event that is due (t <= TIME) to the RUN lanes
        of the mask run_m, in schedule order."""
        c = self.sched_next_t <= self.time
        c &= run_m
        ix = np.flatnonzero(c)
        if ix.size == 0:
            return
        cap = self._rows.shape[1]
        rows = self._rows.reshape(-1)
        while ix.size:
            base = self.sched_row[ix] * cap
            p = self.sched_ptr[ix]
            e = rows[base + p]
            bit = np.left_shift(_ONE, (e >> 1) & 0x1F)
            ext = self.ext[ix]
            self.ext[ix] = np.where((e & 1) != 0, ext | bit, ext & ~bit)
            p = p + 1
            self.sched_ptr[ix] = p
            more = p < self.sched_end[ix]
            nxt = rows[base + np.minimum(p, cap - 1)] >> 8
            nt = np.where(more, nxt, BIG_T)
            self.sched_next_t[ix] = nt
            ix = ix[nt <= self.time[ix]]

    # ------------------------------------------------------------------
    # One cycle (Machine.step_cycle) over the lanes `sel` (slice or index
    # array; `lanes` the matching index array)
    # ------------------------------------------------------------------

    def _irq_line(self, sel, lanes):
        im = self.irq_mask[sel]
        h = self.t_halted
        return (((self.host_flags[sel] & im & 0xFF) != 0)
                | ((((im >> 8) & 1) != 0) & (self.c2h_n[sel] > 0))
                | ((((im >> 9) & 1) != 0) & (h[2 * lanes] | h[2 * lanes + 1])))

    def _cycle(self, sel, lanes, allact):
        T = self.time[sel]
        # ---- pad vector as it stands at the start of the cycle
        pout = self.pout[sel]
        ovm, ovv = self._ser_override_full(lanes)
        drive = (pout & ~ovm) | ovv                # ovv lies within ovm
        od = self.od[sel]
        ext = self.ext[sel]
        driving = ((od & ~drive) | (self.dir[sel] & ~od)) & 0xFF
        irq = self._irq_line(sel, lanes).astype(np.int64)
        pad = ((((drive & driving) | (ext & ~driving)) & 0xFF) | (drive & 0xFC00) | (ext & 0xFF0000)
               | (irq << 9))
        pins_tick = (self.sync1[sel] & 0xFF00FF) | (pout & 0xFF00)
        self.pins_tick[sel] = pins_tick

        # ---- issue / execute
        lt_i = 2 * lanes + ((T + self.slot_phase[sel]) & 1)
        self._issue(lt_i)
        self._execute(lt_i ^ 1)

        # ---- peripherals (Machine._tick_peripherals)
        self._fire_timed(lanes, T)
        self._tick_serializers(lanes, allact)
        self._log(sel, lanes, T, pad)
        self._tick_watch_int(lanes, allact)
        self.pins_prev[sel] = pins_tick
        self.sync1[sel] = self.sync0[sel]
        self.sync0[sel] = pad
        self.time[sel] = T + 1

    # ---- the same cycle over every lane at once (whole-array operations, no
    # gathers). act: the active lanes as a [L] mask and act2 the same per
    # thread / serializer unit ([2L]), both None when every lane is active.
    # Everything an inactive lane would compute is discarded: state is only
    # written where act holds (or through index sets drawn from act2).

    def _ser_override_full(self, lanes=None):
        """Machine._ser_override of every lane (lanes None) or of the lanes of an
        index array: (mask, val), 0 and 0 for a lane whose units claim no pad.
        Per unit, in this order (a later bit wins): its generated clock on
        clk_pin, the complement of its line on out_pin + 1 (differential), its
        line on out_pin; pins >= 16 claim nothing; unit 1 wins over unit 0.
        (Pins are 5-bit fields, line and clock levels are 0 / 1, and the
        out_pin + 1 and out_pin bits never coincide, which the formulas below
        rely on.)"""
        if lanes is None:
            def g(a):
                return a
        else:
            su = ((lanes << 1)[:, None] + _U01).ravel()      # both units of each lane, interleaved

            def g(a):
                return a[su]
        running = g(self.s_running)
        clk = np.where(running, g(self.s_clk_level) != 0, g(self.s_cpol))
        out = np.where(running, g(self.s_tx_line_level) != 0, g(self.s_idle) != 0)
        tx_en = g(self.s_tx_en)
        sh = _ONE << g(self.s_out_pin)
        b1 = np.where(g(self.s_clk_gen), (_ONE << g(self.s_clk_pin)) & 0xFFFF, 0)
        b3 = np.where(tx_en, sh & 0xFFFF, 0)
        b2 = np.where(tx_en & g(self.s_diff), (sh << 1) & 0xFFFF, 0)
        b23 = b2 | b3
        m = b1 | b23
        v = np.where(clk, b1, 0)
        v &= ~b23
        v |= np.where(out, b3, b2)
        m0, m1 = m[0::2], m[1::2]
        mask = m0 | m1
        val = v[0::2] & ~m1
        val |= v[1::2]
        return mask, val

    def _cycle_full(self, act, act2):
        T = self.time
        pout = self.pout
        ovm, ovv = self._ser_override_full()
        drive = (pout & ~ovm) | ovv                # ovv lies within ovm
        od = self.od
        ext = self.ext
        driving = ((od & ~drive) | (self.dir & ~od)) & 0xFF
        im = self.irq_mask
        h = self.t_halted
        irq = (self.host_flags & im & 0xFF) != 0
        irq |= ((im & 0x100) != 0) & (self.c2h_n > 0)
        irq |= ((im & 0x200) != 0) & (h[0::2] | h[1::2])
        pad = ((((drive & driving) | (ext & ~driving)) & 0xFF) | (drive & 0xFC00) | (ext & 0xFF0000)
               | (irq.astype(np.int64) << 9))
        pins_tick = (self.sync1 & 0xFF00FF) | (pout & 0xFF00)
        if act is None:
            self.pins_tick[:] = pins_tick
        else:
            np.copyto(self.pins_tick, pins_tick, where=act)

        # ---- issue / execute: the issuing thread of lane l is (T + slot_phase) & 1
        i0 = ((T + self.slot_phase) & 1) == 0
        iss = np.empty(2 * self.L, dtype=np.bool_)
        iss[0::2] = i0
        iss[1::2] = ~i0
        exe = ~iss
        if act2 is not None:
            iss &= act2
            exe &= act2
        self._issue_mask(iss)
        self._execute_mask(exe)

        # ---- peripherals
        self._fire_timed_full(act2)
        self._tick_serializers(act2, act2 is None)
        self._log_full(act, pad)
        self._tick_watch_int(act2, act2 is None)
        if act is None:
            self.pins_prev[:] = pins_tick
            self.sync1[:] = self.sync0
            self.sync0[:] = pad
            self.time += 1
        else:
            np.copyto(self.pins_prev, pins_tick, where=act)
            np.copyto(self.sync1, self.sync0, where=act)
            np.copyto(self.sync0, pad, where=act)
            self.time += act

    def _issue_mask(self, iss):
        """_issue for the threads of the [2L] mask iss."""
        mp = self.t_mem_pending
        c = self.t_run | self.t_step_arm
        c &= ~mp
        c &= ~self.t_halted
        c &= ~self.t_ir_valid
        c &= iss
        mpi = mp & iss
        if mpi.any():
            self.t_data_pending |= mpi
            mp &= ~mpi
        self.t_fetch_pending |= c

    def _execute_mask(self, exe):
        """_execute for the threads of the [2L] mask exe."""
        dp = self.t_data_pending & exe
        ex = self.t_fetch_pending | self.t_ir_valid
        ex &= exe
        if dp.any():
            self._data_phase(np.flatnonzero(dp))
            ex &= ~dp
        self._execute_core(np.flatnonzero(ex))

    def _fire_timed_full(self, act2):
        has = self.t_toq_n > 0
        if act2 is not None:
            has &= act2
        if not has.any():
            return
        for tid in (0, 1):
            q = np.flatnonzero(has[tid::2])
            if q.size == 0:
                continue
            self._fire_timed_q(2 * q + tid, self.time[q])

    def _log_full(self, act, pad):
        ch = (pad ^ self.prev_drive) & LOG_MASK
        if act is None:
            self.prev_drive[:] = pad & LOG_MASK
        else:
            ch *= act
            np.copyto(self.prev_drive, pad & LOG_MASK, where=act)
        nz = np.flatnonzero(ch)
        if nz.size:
            self._log_changes(nz, ch[nz], self.time[nz], pad[nz])

    def _issue(self, lt):
        mp = self.t_mem_pending[lt]
        if mp.any():
            q = lt[mp]
            self.t_data_pending[q] = True
            self.t_mem_pending[q] = False
        c = ~mp & (self.t_run[lt] | self.t_step_arm[lt]) & ~self.t_halted[lt] & ~self.t_ir_valid[lt]
        self.t_fetch_pending[lt[c]] = True

    def _execute(self, lt):
        dp = self.t_data_pending[lt]
        if dp.any():
            self._data_phase(lt[dp])
            ex = (self.t_fetch_pending[lt] | self.t_ir_valid[lt]) & ~dp
        else:
            ex = self.t_fetch_pending[lt] | self.t_ir_valid[lt]
        self._execute_core(lt[ex])

    def _execute_core(self, le):
        """Fetch / decode / execute for the threads le (ascending, each with an
        instruction: a fresh fetch or a blocked retry)."""
        if le.size == 0:
            return
        first = self.t_fetch_pending[le]
        ln = le >> 1
        pc = self.t_pc[le]
        w = np.where(first, self.mem.reshape(-1)[(ln << 10) | pc], self.t_ir[le])
        self.t_fetch_pending[le] = False
        mn = _DECODE_U8[((w >> 22) & 0x3F0) | ((w >> 16) & 0xF)]
        order = np.argsort(mn, kind="stable")        # a radix sort on uint8 keys
        counts = np.bincount(mn, minlength=NMN)
        mn = mn[order].astype(np.intp)
        le = le[order]
        w = w[order]
        X = self.X
        X.le = le
        X.ln = ln = le >> 1
        X.t = t = le & 1
        X.first = first[order]
        X.pc = pc = pc[order]
        X.w = w
        X.T = self.time[ln]
        X.rd = rd = (w >> 23) & 7
        X.rs = rs = (w >> 20) & 7
        X.rt = rt = (w >> 17) & 7
        X.f = (w >> 16) & 1
        X.imm = imm = w & 0xFFFF
        X.simm = simm = (imm ^ 0x8000) - 0x8000          # _sx(imm, 16)
        regs = self.t_regs.reshape(-1)
        le8 = le << 3
        X.a = regs[le8 | rs]
        X.b = regs[le8 | rt]
        n = le.size
        X.res = np.zeros(n, dtype=np.int64)
        X.wr = np.zeros(n, dtype=np.bool_)
        X.done = np.ones(n, dtype=np.bool_)
        X.npc = npc = (pc + 1) & 0x3FF
        X.tgt = (npc + simm) & 0x3FF                       # pc + 1 + simm16, the relative branch target
        ends = np.cumsum(counts).tolist()
        H = self._handlers
        cl = counts.tolist()
        for i in np.flatnonzero(counts).tolist():
            e = ends[i]
            H[i](slice(e - cl[i], e))
        # ---- commit
        wr = X.wr & (rd != 0)
        if wr.any():
            regs[le8[wr] | rd[wr]] = X.res[wr] & M32
        done = X.done
        nd = ~done
        self.t_ir_valid[le] = nd
        self.t_pc[le] = np.where(done, X.npc, pc)
        self.t_retired[le] += done
        # coverage (coverage.py's retired per thread / blocked attempts); no state:
        # one bincount, retired as mnemonic * 2 + thread, blocked at 2 * NMN + mnemonic
        key = np.where(done, (mn << 1) | t, mn + 2 * NMN)
        cov = np.bincount(key, minlength=3 * NMN)
        self.cov_retired += cov[:2 * NMN]
        if self.t_step_arm.any():               # (a no-op when no thread is armed)
            self.t_step_arm[le] &= nd
        if nd.any():
            self.cov_blocked += cov[2 * NMN:]
            self.t_ir[le[nd]] = w[nd]

    def _data_phase(self, q):
        """Second slot of LW/LB/SW/SB (Machine._execute data_pending path)."""
        self.t_data_pending[q] = False
        ql = q >> 1
        addr = self.t_pend_addr[q]
        wi = (addr >> 2) & 1023
        byte = self.t_pend_is_byte[q]
        sh = 8 * (addr & 3)
        ld = self.t_pend_is_load[q]
        mem = self.mem.reshape(-1)
        mi = (ql << 10) | wi
        if ld.any():
            word = mem[mi[ld]]
            val = np.where(byte[ld], (word >> sh[ld]) & 0xFF, word)
            rd = self.t_pend_rd[q[ld]]
            k = rd != 0
            self.t_regs.reshape(-1)[(q[ld][k] << 3) | rd[k]] = val[k]
        st = ~ld
        if st.any():
            smi, sb, ssh = mi[st], byte[st], sh[st]
            wd = self.t_pend_wdata[q[st]]
            old = mem[smi]
            mem[smi] = np.where(sb, (old & ~(0xFF << ssh)) | ((wd & 0xFF) << ssh), wd & M32)

    # ------------------------------------------------------------------
    # Instruction handlers: h(sl) over the slice sl of the sorted exec arrays
    # ------------------------------------------------------------------

    def _apply_pout(self, ln, mask, val):
        eff = mask & 0xFCFF
        self.pout[ln] = (self.pout[ln] & ~eff & 0xFFFF) | (val & eff)

    def _register_handlers(self):
        X = self.X
        H = {}
        s = self

        def simm(sl):
            return X.simm[sl]

        def put(sl, v):
            X.res[sl] = v
            X.wr[sl] = True

        # ---------------- ALU
        def r3(fn):
            def h(sl):
                put(sl, fn(X.a[sl], X.b[sl]))
            return h

        H["NOP"] = lambda sl: None
        H["ADD"] = r3(lambda a, b: (a + b) & M32)
        H["SUB"] = r3(lambda a, b: (a - b) & M32)
        H["AND"] = r3(lambda a, b: a & b)
        H["OR"] = r3(lambda a, b: a | b)
        H["XOR"] = r3(lambda a, b: a ^ b)
        H["SLL"] = r3(lambda a, b: (a << (b & 31)) & M32)
        H["SRL"] = r3(lambda a, b: a >> (b & 31))
        H["SRA"] = r3(lambda a, b: (_s32(a) >> (b & 31)) & M32)
        H["SLT"] = r3(lambda a, b: _s32(a) < _s32(b))
        H["SLTU"] = r3(lambda a, b: a < b)
        H["ROR"] = r3(lambda a, b: ((a >> (b & 31)) | (a << (32 - (b & 31)))) & M32)
        H["BREV"] = lambda sl: put(sl, _brev32(X.a[sl]))

        def h_sext(sl):
            bit = X.imm[sl] & 31
            val = X.a[sl] & ((np.left_shift(_ONE, bit + 1)) - 1)
            sb = np.left_shift(_ONE, bit)
            put(sl, ((val ^ sb) - sb) & M32)
        H["SEXT"] = h_sext

        def h_bfe(sl):
            imm = X.imm[sl]
            width = ((imm >> 5) & 31) + 1
            put(sl, (X.a[sl] >> (imm & 31)) & (np.left_shift(_ONE, width) - 1))
        H["BFE"] = h_bfe

        def ri(fn, kind):
            def h(sl):
                v = X.simm[sl] if kind == "s" else (X.imm[sl] & 31 if kind == "sh" else X.imm[sl])
                put(sl, fn(X.a[sl], v))
            return h

        H["ADDI"] = ri(lambda a, i: (a + i) & M32, "s")
        H["ANDI"] = ri(lambda a, i: a & i, "u")
        H["ORI"] = ri(lambda a, i: a | i, "u")
        H["XORI"] = ri(lambda a, i: a ^ i, "u")
        H["SLLI"] = ri(lambda a, i: (a << i) & M32, "sh")
        H["SRLI"] = ri(lambda a, i: a >> i, "sh")
        H["SRAI"] = ri(lambda a, i: (_s32(a) >> i) & M32, "sh")
        H["SLTI"] = ri(lambda a, i: _s32(a) < i, "s")
        H["SLTIU"] = ri(lambda a, i: a < (i & M32), "s")
        H["RORI"] = ri(lambda a, i: ((a >> i) | (a << (32 - i))) & M32, "sh")
        H["LUI"] = lambda sl: put(sl, (X.imm[sl] << 16) & M32)

        # ---------------- branches
        def taken(sl, tk, target):
            X.npc[sl] = np.where(tk, target, X.npc[sl])

        def br(cond):
            def h(sl):
                taken(sl, cond(X.a[sl], X.b[sl]), X.tgt[sl])
            return h

        H["BEQ"] = br(lambda a, b: a == b)
        H["BNE"] = br(lambda a, b: a != b)
        H["BLT"] = br(lambda a, b: _s32(a) < _s32(b))
        H["BGE"] = br(lambda a, b: _s32(a) >= _s32(b))
        H["BLTU"] = br(lambda a, b: a < b)
        H["BGEU"] = br(lambda a, b: a >= b)

        def h_j(sl):
            X.npc[sl] = X.imm[sl] & 0x3FF
        H["J"] = h_j

        def h_jal(sl):
            put(sl, (X.pc[sl] + 1) & 0x3FF)
            X.npc[sl] = X.imm[sl] & 0x3FF
        H["JAL"] = h_jal

        def h_jr(sl):
            X.npc[sl] = X.a[sl] & 0x3FF
        H["JR"] = h_jr

        def h_jalr(sl):
            X.npc[sl] = X.a[sl] & 0x3FF
            put(sl, (X.pc[sl] + 1) & 0x3FF)
        H["JALR"] = h_jalr

        def h_djnz(sl):
            v = (s.t_regs.reshape(-1)[(X.le[sl] << 3) | X.rd[sl]] - 1) & M32
            put(sl, v)
            taken(sl, v != 0, X.tgt[sl])
        H["DJNZ"] = h_djnz

        def bto(want):
            def h(sl):
                taken(sl, s.t_to_flag[X.le[sl]] == want, X.tgt[sl])
            return h
        H["BTO"] = bto(1)
        H["BNTO"] = bto(0)

        def bb(want):
            def h(sl):
                imm = X.imm[sl]
                bit = (X.a[sl] >> (imm & 31)) & 1
                taken(sl, bit == want, (X.pc[sl] + 1 + _sx((imm >> 5) & 0x7FF, 11)) & 0x3FF)
            return h
        H["BBS"] = bb(1)
        H["BBC"] = bb(0)

        def h_halt(sl):
            le = X.le[sl]
            s.t_halted[le] = True
            s.t_haltcode[le] = X.imm[sl] & 0xFF
        H["HALT"] = h_halt

        # ---------------- memory (first slot)
        def mem_op(is_load, is_byte):
            def h(sl):
                le = X.le[sl]
                addr = (X.a[sl] + simm(sl)) & 0xFFF
                s.t_mem_pending[le] = True
                s.t_pend_is_load[le] = is_load
                s.t_pend_is_byte[le] = is_byte
                s.t_pend_addr[le] = addr if is_byte else (addr & ~3)
                if is_load:
                    s.t_pend_rd[le] = X.rd[sl]
                else:
                    s.t_pend_wdata[le] = X.b[sl]
            return h
        H["LW"] = mem_op(True, False)
        H["LB"] = mem_op(True, True)
        H["SW"] = mem_op(False, False)
        H["SB"] = mem_op(False, True)

        # ---------------- pins / time / watcher
        H["INP"] = lambda sl: put(sl, s.pins_tick[X.ln[sl]])

        def h_int(sl):
            le = X.le[sl]
            first = X.first[sl]
            done = np.zeros(le.size, dtype=np.bool_)
            if first.any():
                lf = le[first]
                it = X.a[sl][first]
                s.t_int_t[lf] = it
                s.t_int_ready[lf] = False
                s.t_int_armed[lf] = True
                s.t_int_just_armed[lf] = True
                s.t_late[lf] |= _nonneg32(X.T[sl][first] - it)
            nf = ~first
            if nf.any():
                ready = nf & s.t_int_ready[le]
                if ready.any():
                    lr = le[ready]
                    idx = np.flatnonzero(ready) + sl.start
                    X.res[idx] = s.t_int_val[lr]
                    X.wr[idx] = True
                    s.t_int_ready[lr] = False
                    done = ready
            X.done[sl] = done
        H["INT"] = h_int

        def outp(valfn):
            def h(sl):
                s._apply_pout(X.ln[sl], X.imm[sl], valfn(sl))
            return h
        H["OUTP"] = outp(lambda sl: X.a[sl])
        H["OUTPB"] = outp(lambda sl: np.where((X.a[sl] & 1) != 0, 0xFFFF, 0))
        H["SETP"] = outp(lambda sl: 0xFFFF)
        H["CLRP"] = outp(lambda sl: 0)

        def outt(valfn):
            def h(sl):
                le = X.le[sl]
                nq = s.t_toq_n[le]
                ok = nq < 2
                X.done[sl] = ok
                if not ok.all():
                    le, nq = le[ok], nq[ok]
                    if le.size == 0:
                        return
                tq = X.b[sl]
                val = valfn(sl)
                T = X.T[sl]
                mask = X.imm[sl]
                if not ok.all():
                    tq, T, mask = tq[ok], T[ok], mask[ok]
                    if not np.isscalar(val):
                        val = val[ok]
                s.t_late[le] |= _nonneg32(T - tq)
                qi = (le << 1) | nq                        # [le, nq] of the [2L, 2] queues
                s.t_toq_t.reshape(-1)[qi] = tq & M32
                s.t_toq_val.reshape(-1)[qi] = val & 0xFFFF
                s.t_toq_mask.reshape(-1)[qi] = mask & 0xFFFF
                s.t_toq_enq.reshape(-1)[qi] = T
                s.t_toq_n[le] = nq + 1
            return h
        H["OUTT"] = outt(lambda sl: X.a[sl])
        H["OUTTB"] = outt(lambda sl: np.where((X.a[sl] & 1) != 0, 0xFFFF, 0))
        H["SETPT"] = outt(lambda sl: 0xFFFF)
        H["CLRPT"] = outt(lambda sl: 0)

        def h_pincfg(sl):
            ln = X.ln[sl]
            v = X.a[sl]
            s.dir[ln] = v & 0xFF
            s.od[ln] = (v >> 8) & 0xFF
        H["PINCFG"] = h_pincfg
        H["RDTIME"] = lambda sl: put(sl, X.T[sl] & M32)

        def h_waitt(sl):
            target = (X.a[sl] + simm(sl)) & M32
            X.done[sl] = _nonneg32(X.T[sl] - target)
        H["WAITT"] = h_waitt

        def h_watch(sl):
            le = X.le[sl]
            imm = X.imm[sl]
            s.t_w_cfg_v[le] = True
            s.t_w_cfg_en[le] = ((imm >> 7) & 1) != 0
            s.t_w_cfg_pin[le] = imm & 0x1F
            s.t_w_cfg_cond[le] = (imm >> 5) & 3
        H["WATCH"] = h_watch

        def wait_attempt(idx, one_shot):
            # idx: a slice or an array of absolute positions in the sorted exec arrays
            le = X.le[idx]
            pend = s.t_w_pending[le]
            timeout = (X.rs[idx] != 0) & _nonneg32(X.T[idx] - X.a[idx])
            ok = pend | timeout
            X.done[idx] = ok
            if not ok.any():
                return
            k = np.flatnonzero(ok) + idx.start if isinstance(idx, slice) else idx[ok]
            lk = le[ok]
            pk = pend[ok]
            X.res[k] = np.where(pk, s.t_w_evt_time[lk], X.T[k]) & M32
            X.wr[k] = True
            s.t_to_flag[lk] = np.where(pk, 0, 1)
            s.t_w_consume[lk] = True
            s.t_w_disable[lk] = one_shot

        def h_waite(sl):
            wait_attempt(sl, False)
        H["WAITE"] = h_waite

        def h_waitp(sl):
            first = X.first[sl]
            if not first.any():
                wait_attempt(sl, True)
                return
            idx = np.arange(sl.start, sl.stop)
            i1 = idx[first]
            le = X.le[i1]
            imm = X.imm[i1]
            s.t_w_cfg_v[le] = True
            s.t_w_cfg_en[le] = True
            s.t_w_cfg_pin[le] = imm & 0x1F
            s.t_w_cfg_cond[le] = (imm >> 5) & 3
            X.done[i1] = False
            if not first.all():
                wait_attempt(idx[~first], True)
        H["WAITP"] = h_waitp

        # ---------------- serializers
        def su_of(sl):
            return 2 * X.ln[sl] + X.f[sl]

        def spend(name):
            def h(sl):
                su = su_of(sl)
                getattr(s, "s_" + name + "_v")[su] = True
                getattr(s, "s_" + name)[su] = X.a[sl]
            return h
        H["SCFG"] = spend("pend_cfg")
        H["SPER"] = spend("pend_period")
        H["SSTART"] = spend("pend_start")

        def h_sstop(sl):
            s.s_pend_stop[su_of(sl)] = True
        H["SSTOP"] = h_sstop

        def h_sout(sl):
            su = su_of(sl)
            ok = ~s.s_tx_hold_valid[su]
            X.done[sl] = ok
            q = su[ok]
            s.s_tx_hold[q] = X.a[sl][ok]
            s.s_tx_hold_nbits[q] = (X.imm[sl][ok] & 31) + 1
            s.s_tx_hold_valid[q] = True
            s.s_tx_hold_time[q] = X.T[sl][ok]
        H["SOUT"] = h_sout

        def h_sin(sl):
            su = su_of(sl)
            arm = X.first[sl] & ~s.s_rx_armed[su]
            if arm.any():
                q = su[arm]
                s.s_rx_armed[q] = True
                s.s_rx_arm_time[q] = X.T[sl][arm]
                s.s_rx_nbits[q] = (X.imm[sl][arm] & 31) + 1
                s.s_rx_shift[q] = 0
                s.s_rx_count[q] = 0
            valid = s.s_rx_valid[su]
            X.done[sl] = valid
            if valid.any():
                q = su[valid]
                idx = np.flatnonzero(valid) + sl.start
                X.res[idx] = s.s_rx_data[q]
                X.wr[idx] = True
                s.s_rx_valid[q] = False
                s.s_rx_pop_time[q] = X.T[sl][valid]         # finding 15
        H["SIN"] = h_sin

        def h_sstat(sl):
            su = su_of(sl)
            busy = s.s_tx_active[su]                # every mode (finding 20)
            left = np.where(busy, s.s_tx_nbits_idx[su] - s.s_tx_pos[su] + 1, 0)
            rxl = np.where(s.s_rx_armed[su], np.maximum(0, s.s_rx_nbits[su] - s.s_rx_count[su]), 0)
            st = (s.s_rx_valid[su].astype(np.int64)
                  | (s.s_rx_overrun[su].astype(np.int64) << 1)
                  | (busy.astype(np.int64) << 2)
                  | (s.s_tx_hold_valid[su].astype(np.int64) << 3)
                  | (s.s_running[su].astype(np.int64) << 4)
                  | (s.s_tx_underrun[su].astype(np.int64) << 5)
                  | (s.s_manch_viol[su].astype(np.int64) << 6)
                  | ((left & 0xFF) << 8)
                  | ((rxl & 0xFF) << 16))
            put(sl, st)
        H["SSTAT"] = h_sstat

        # ---------------- CRC
        def crc_value(le):
            w = s.t_crc_width[le]
            return (s.t_crc_l[le] >> (32 - w)) & M32

        def h_crccfg(sl):
            le = X.le[sl]
            v = X.a[sl]
            s.t_crc_width[le] = (v & 0x1F) + 1
            s.t_crc_refin[le] = ((v >> 8) & 1) != 0
        H["CRCCFG"] = h_crccfg

        def h_crcinit(sl):
            le = X.le[sl]
            w = s.t_crc_width[le]
            s.t_crc_l[le] = (X.a[sl] & (np.left_shift(_ONE, w) - 1)) << (32 - w)
        H["CRCINIT"] = h_crcinit

        def h_crcpoly(sl):
            # left-aligned at the width in force now, as the RTL's poly_l (finding 25)
            le = X.le[sl]
            s.t_crc_poly[le] = ((X.a[sl] & M32) << (32 - s.t_crc_width[le])) & M32
        H["CRCPOLY"] = h_crcpoly

        def h_crcfeed(sl):
            # n bits of rs, LSB first (refin) or from bit n-1 down, shifted into the
            # left-aligned CRC register: crc = crc << 1 ^ (poly if msb ^ bit)
            n = np.clip(X.imm[sl] & 0xF, 1, 8)         # imm[3:0] clamped 0 -> 1, 9..15 -> 8 (finding 25)
            if n.size == 0:
                return
            o = np.argsort(-n, kind="stable")          # n descending: the lanes still feeding are a prefix
            n = n[o]
            le = X.le[sl][o]
            rsv = X.a[sl][o]
            poly_l = s.t_crc_poly[le]
            refin = s.t_crc_refin[le]
            crc = s.t_crc_l[le]
            # The fed bits d_0 .. d_n-1 XORed into the register's top bits up front
            # (d_k at bit 31 - k): step k then tests msb ^ d_k exactly as feeding
            # d_k at step k does, and d_k leaves the register at that step.
            # d_k is bit k of rs (refin) or bit n-1-k.
            low = rsv & ((_ONE << n) - 1)
            crc ^= np.where(refin, _brev32(low), low << (32 - n))
            live = np.searchsorted(-n, -np.arange(int(n[0])), side="left")    # lanes with n > k
            for m in live.tolist():
                c = crc[:m]
                fb = c >> 31
                c <<= 1
                c &= M32
                c ^= poly_l[:m] & -fb
            s.t_crc_l[le] = crc
        H["CRCFEED"] = h_crcfeed
        H["CRCRD"] = lambda sl: put(sl, crc_value(X.le[sl]))

        # ---------------- host FIFOs, signals, flags
        def push(nb):
            def h(sl):
                ln = X.ln[sl]
                n = s.c2h_n[ln]
                full = n >= 4
                if nb:
                    s.t_to_flag[X.le[sl]] = full.astype(np.int64)
                else:
                    X.done[sl] = ~full
                ok = ~full
                if ok.any():
                    lo = ln[ok]
                    no = n[ok]
                    s.c2h[lo, (s.c2h_head[lo] + no) & 3] = X.a[sl][ok] & M32
                    s.c2h_n[lo] = no + 1
            return h
        H["PUSH"] = push(False)
        H["PUSHNB"] = push(True)

        def pop(nb):
            def h(sl):
                ln = X.ln[sl]
                n = s.h2c_n[ln]
                empty = n == 0
                ok = ~empty
                val = np.zeros(ln.size, dtype=np.int64)
                if ok.any():
                    lo = ln[ok]
                    hd = s.h2c_head[lo]
                    val[ok] = s.h2c[lo, hd]
                    s.h2c_head[lo] = (hd + 1) & 3
                    s.h2c_n[lo] = n[ok] - 1
                if nb:
                    s.t_to_flag[X.le[sl]] = empty.astype(np.int64)
                    put(sl, val)
                else:
                    X.done[sl] = ok
                    X.res[sl] = val
                    X.wr[sl] = ok
            return h
        H["POP"] = pop(False)
        H["POPNB"] = pop(True)

        def h_sigset(sl):
            ln = X.ln[sl]
            s.signals[ln] = (s.signals[ln] | X.imm[sl]) & 0xFF
        H["SIGSET"] = h_sigset

        def h_sigclr(sl):
            ln = X.ln[sl]
            s.signals[ln] = s.signals[ln] & ~X.imm[sl] & 0xFF
        H["SIGCLR"] = h_sigclr

        def waitsig(clear):
            def h(sl):
                ln = X.ln[sl]
                mask = X.imm[sl] & 0xFF
                sig = s.signals[ln]
                hit = (sig & mask) != 0
                X.done[sl] = hit
                if clear:
                    s.signals[ln] = np.where(hit, sig & ~mask & 0xFF, sig)
            return h
        H["WAITSIG"] = waitsig(False)
        H["WAITSIGC"] = waitsig(True)

        def h_irq(sl):
            ln = X.ln[sl]
            s.host_flags[ln] = (s.host_flags[ln] | X.imm[sl]) & 0xFF
        H["IRQ"] = h_irq

        def rdstat(clear):
            def h(sl):
                le = X.le[sl]
                ln = X.ln[sl]
                t = X.t[sl]
                oth = le ^ 1
                val = (t
                       | (s.t_to_flag[le] << 1)
                       | (s.t_late[le].astype(np.int64) << 2)
                       | (s.t_w_pending[le].astype(np.int64) << 3)
                       | (s.t_w_overrun[le].astype(np.int64) << 4)
                       | ((np.minimum(s.c2h_n[ln], 4) & 7) << 5)
                       | ((np.minimum(s.h2c_n[ln], 4) & 7) << 8)
                       | ((s.t_run[oth] & ~s.t_halted[oth]).astype(np.int64) << 11)
                       | ((s.signals[ln] & 0xFF) << 12)
                       | ((np.minimum(s.t_toq_n[le], 2) & 3) << 20))
                put(sl, val & M32)
                if clear:
                    s.t_late[le] = False
            return h
        H["RDSTAT"] = rdstat(False)
        H["RDSTATC"] = rdstat(True)

        # ---------------- undefined encodings (Machine._execute dec.illegal): an opcode sets the
        # sticky illegal; a group's sub-opcode has no effect but its unit's read data in rd (below)
        def h_ill_op(sl):
            s.illegal[X.ln[sl]] = True
        H["ILL_OP"] = h_ill_op
        for name in ("ILL_SER", "ILL_CRC", "ILL_SYS"):
            H[name] = lambda sl: None

        # ---------------- u_rd (Machine._execute no_rd): a unit op without a destination of its
        # own writes its unit's read data to the rd field on the lanes that complete, 0 or the
        # thread's CRC value as it stood before the op (finding 26); the handlers read their
        # operands (X.a, X.b) before the commit writes it
        def with_u_rd(h, crc):
            def w(sl):
                v = crc_value(X.le[sl]) if crc else 0
                h(sl)
                X.res[sl] = v
                X.wr[sl] = X.done[sl]
            return w
        for name in sorted(UNIT_OPS_WITHOUT_RD) + ["ILL_SER", "ILL_CRC", "ILL_SYS"]:
            crc = name == "ILL_CRC" or (name in isa.BY_MNEMONIC and isa.BY_MNEMONIC[name].opcode == isa.CRC_OP)
            H[name] = with_u_rd(H[name], crc)

        for name, h in H.items():
            self._handlers[MN[name]] = h

    # ------------------------------------------------------------------
    # Peripherals
    # ------------------------------------------------------------------

    def _fire_timed(self, lanes, T):
        for tid in (0, 1):
            lt = 2 * lanes + tid
            has = self.t_toq_n[lt] > 0
            if not has.any():
                continue
            self._fire_timed_q(lt[has], T[has])

    def _fire_timed_q(self, q, Tq):
        """Machine._fire_timed for the threads q (all of one thread id, each
        with a queued timed output; Tq their lanes' TIME)."""
        q2 = q << 1                              # [q, 0] of the [2L, 2] queues, flat
        t = self.t_toq_t.reshape(-1)[q2]
        fire = (self.t_toq_enq.reshape(-1)[q2] < Tq) & _nonneg32(Tq - t)
        if not fire.any():
            return
        q = q[fire]
        q2 = q2[fire]
        val = self.t_toq_val.reshape(-1)[q2]
        mask = self.t_toq_mask.reshape(-1)[q2]
        for a in (self.t_toq_t, self.t_toq_val, self.t_toq_mask, self.t_toq_enq):
            a = a.reshape(-1)
            a[q2] = a[q2 + 1]
        self.t_toq_n[q] -= 1
        self._apply_pout(q >> 1, mask, val)

    def _units(self, lanes, allact, flag):
        """The units / threads (flat [2L] indices, ascending) whose flag is set,
        among those of the stepped lanes: every lane (allact), the lanes of a
        [2L] mask, or those of an index array of lanes."""
        if allact:
            return np.flatnonzero(flag)
        if lanes.dtype == np.bool_:
            return np.flatnonzero(flag & lanes)
        su = (2 * lanes[:, None] + np.array([0, 1])).ravel()
        return su[flag[su]]

    def _pin(self, sl_lanes, pin):
        return (self.pins_tick[sl_lanes] >> pin) & 1

    def _tick_serializers(self, lanes, allact):
        if allact or lanes.dtype == np.bool_:
            run = self.s_running if allact else self.s_running & lanes
            clocked = self.s_clk_src | self.s_clk_gen
            tl = np.flatnonzero(run & ~clocked)
            ck = np.flatnonzero(run & clocked)
        else:
            run = self._units(lanes, allact, self.s_running)
            clocked = self.s_clk_src[run] | self.s_clk_gen[run]
            tl = run[~clocked]
            ck = run[clocked]
        if tl.size or ck.size:
            # the received bits of this tick are shifted in together at the end
            # (_rx_push works on disjoint units and nothing in between reads
            # the receive state)
            self._rxq = []
            if tl.size:
                self._ser_timeline(tl)
            if ck.size:
                self._ser_clocked(ck)
            rxq, self._rxq = self._rxq, None
            if len(rxq) == 1:
                self._rx_push(*rxq[0])
            elif rxq:
                self._rx_push(np.concatenate([q for q, _ in rxq]), np.concatenate([b for _, b in rxq]))
        # clkpin_prev_q: every unit of the stepped lanes, every cycle, running or not, with the clk_pin in force
        # before a pending SCFG (finding 22)
        if allact:
            for u in (0, 1):
                self.s_clk_prev[u::2] = (self.pins_tick >> self.s_clk_pin[u::2]) & 1
        elif lanes.dtype == np.bool_:
            np.copyto(self.s_clk_prev, (np.repeat(self.pins_tick, 2) >> self.s_clk_pin) & 1, where=lanes)
        else:
            su = (2 * lanes[:, None] + np.array([0, 1])).ravel()
            self.s_clk_prev[su] = (self.pins_tick[su >> 1] >> self.s_clk_pin[su]) & 1
        pend = self.s_pend_cfg_v | self.s_pend_period_v | self.s_pend_start_v | self.s_pend_stop
        q = self._units(lanes, allact, pend)
        if q.size:
            self._ser_apply_pending(q)

    def _latch_targets(self, su, cell):
        p = self.s_period[su]
        self.s_cur_bit_start[su] = cell
        self.s_t_half[su] = (cell + (p >> 9)) & M32
        self.s_t_q1[su] = (cell + (p >> 10)) & M32
        self.s_t_q3[su] = (cell + ((3 * p) >> 10)) & M32

    def _advance(self, su):
        comb = (self.s_t_next[su] << 8) + self.s_frac[su] + self.s_period[su]
        self.s_t_next[su] = (comb >> 8) & M32
        self.s_frac[su] = comb & 0xFF

    def _rx_push(self, su, bit):
        arm = self.s_rx_armed[su]
        if not arm.all():
            su, bit = su[arm], bit[arm]
        if su.size == 0:
            return
        sh = self.s_rx_shift[su]
        cnt = self.s_rx_count[su]
        nb = self.s_rx_nbits[su]
        # finding 16: bit k of a word is written in place at msb_first ? nbits-1-k : k (the msb_first in force
        # at that bit); rx_shift is cleared only by the arming SIN, and a word is the whole register
        widx = np.where(self.s_msb_first[su], nb - 1 - cnt, cnt) & 31
        sh = ((sh & ~(_ONE << widx)) | ((bit & 1) << widx)) & M32
        cnt = cnt + 1
        full = cnt >= nb
        if full.any():
            f = su[full]
            # finding 15: the result register still reads full in the cycle a SIN pops it
            busy = self.s_rx_valid[f] | (self.s_rx_pop_time[f] == self.time[f >> 1])
            nv = f[~busy]
            self.s_rx_data[nv] = sh[full][~busy]
            self.s_rx_valid[nv] = True
            self.s_rx_overrun[f[busy]] = True
            cnt = np.where(full, 0, cnt)
        self.s_rx_shift[su] = sh
        self.s_rx_count[su] = cnt

    def _ser_timeline(self, su):
        ln = su >> 1
        T = self.time[ln]
        lc = self.s_linecode[su]
        manch = lc >= 2
        rx_on = self.s_rx_armed[su] & (self.s_rx_arm_time[su] < T)
        mrx = manch & self.s_rx_en[su]
        c = mrx & rx_on
        if c.any():
            m = c & (T == self.s_t_q1[su])
            if m.any():
                q = su[m]
                self.s_rx_sample1[q] = self._pin(ln[m], self.s_in_pin[q])
        if manch.any():
            m = manch & (T == self.s_t_half[su])      # not gated by tx_en (finding 19)
            if m.any():
                q = su[m]
                la = self.s_tx_last_active[q]
                cur = self.s_tx_cur_bit[q]
                lvl = self.s_tx_line_level[q]
                lcq = lc[m]
                lvl = np.where(~la, self.s_idle[q], np.where(lcq == 2, cur, np.where(lcq == 3, 1 - cur, lvl)))
                self.s_tx_line_level[q] = lvl
        if c.any():
            m = c & (T == self.s_t_q3[su])
            if m.any():
                q = su[m]
                s2 = self._pin(ln[m], self.s_in_pin[q])
                self.s_rx_sample2[q] = s2
                viol = self.s_rx_sample1[q] == s2
                self.s_manch_viol[q[viol]] = True
                self._rxq.append((q, np.where(lc[m] == 2, s2, 1 - s2)))
        bnd = _nonneg32(T - self.s_t_next[su])
        if bnd.any():
            b = su[bnd]
            self._latch_targets(b, self.s_t_next[b])
            self._boundary_tx(b, T[bnd])
            rxm = (rx_on & ~mrx)[bnd]
            if rxm.any():
                q = b[rxm]
                lvl = self._pin(q >> 1, self.s_in_pin[q])
                self.s_rx_prev_level[q] = lvl
                self._rxq.append((q, lvl))
            self._advance(b)

    def _boundary_tx(self, q, T):
        """Machine._ser_boundary_tx for the units q (a boundary this cycle; T their lanes' TIME): the
        word register of every mode (finding 20), not gated by tx_en (finding 19), position tx_pos
        sent as bit msb_first ? nbits-1-pos : pos (finding 16)."""
        act = self.s_tx_active[q]
        done = self.s_tx_done[q]
        hv = self.s_tx_hold_valid[q] & (self.s_tx_hold_time[q] < T)
        load = ~act & hv
        msb = self.s_msb_first[q]
        pos = self.s_tx_pos[q]
        nidx = self.s_tx_nbits_idx[q]
        hold = self.s_tx_hold[q]
        hnb = self.s_tx_hold_nbits[q]
        bit = np.where(load, hold >> (np.where(msb, hnb - 1, 0) & 31),
                       self.s_tx_data[q] >> (np.where(msb, nidx - pos, pos) & 31)) & 1
        will = load | (act & ~done)
        ur = ~act & ~hv & self.s_tx_started[q]
        if ur.any():
            self.s_tx_underrun[q[ur]] = True
        if load.any():
            ql = q[load]
            n1 = hnb[load] - 1
            one = n1 > 0                            # a 1-bit word is sent by the load alone
            self.s_tx_data[ql] = hold[load]
            self.s_tx_nbits_idx[ql] = n1
            self.s_tx_hold_valid[ql] = False
            self.s_tx_started[ql] = True
            self.s_tx_done[ql] = False
            self.s_tx_samp[ql] = 0
            self.s_tx_active[ql] = one
            self.s_tx_pos[ql] = one.astype(np.int64)
        adv = act & ~done & (pos <= nidx)          # act excludes load
        if adv.any():
            qa = q[adv]
            last = pos[adv] == nidx[adv]
            self.s_tx_active[qa[last]] = False     # its last bit goes out now
            self.s_tx_pos[qa[~last]] += 1
        self.s_tx_cur_bit[q] = bit
        self.s_tx_last_active[q] = will
        lc = self.s_linecode[q]
        lvl = self.s_tx_line_level[q]
        self.s_tx_line_level[q] = np.where(lc == 1, np.where(will & (bit == 0), 1 - lvl, lvl),
                                           np.where(~will, self.s_idle[q], np.where(lc == 2, 1 - bit, bit)))

    def _ser_clocked(self, su):
        ln = su >> 1
        T = self.time[ln]
        master = ~self.s_clk_src[su]
        lead = np.zeros(su.size, dtype=np.bool_)
        trail = np.zeros(su.size, dtype=np.bool_)
        if master.any():
            qm = su[master]
            Tm = T[master]
            trail[master] = Tm == self.s_t_half[qm]
            bnd = _nonneg32(Tm - self.s_t_next[qm])
            lead[master] = bnd
            if bnd.any():
                b = qm[bnd]
                self._latch_targets(b, self.s_t_next[b])
                self._advance(b)
        sl = ~master
        if sl.any():
            qs = su[sl]
            level = self._pin(ln[sl], self.s_clk_pin[qs])
            prev = self.s_clk_prev[qs]
            cp = self.s_cpol[qs].astype(np.int64)
            lead[sl] = (prev == cp) & (level != cp)
            trail[sl] = (prev != cp) & (level == cp)
        hold_vis = self.s_tx_hold_valid[su] & (self.s_tx_hold_time[su] < T)
        active = self.s_tx_active[su]
        # Only units with a clock edge (lead / trail) or a visible hold word
        # while idle change anything below: every update is gated by one of
        # drive_ev / samp_ev (both within lead | trail), load_idle, or lead /
        # trail themselves.
        e = np.flatnonzero(lead | trail | (hold_vis & ~active))
        if e.size == 0:
            return
        if e.size < su.size:
            su, ln, T, master, lead, trail, hold_vis, active = (su[e], ln[e], T[e], master[e], lead[e], trail[e],
                                                                hold_vis[e], active[e])
        cpol_i = self.s_cpol[su].astype(np.int64)
        cpha = self.s_cpha[su]
        drive_ev = np.where(cpha, lead, trail)
        samp_ev = np.where(cpha, trail, lead)
        done = self.s_tx_done[su]
        load_idle = ~active & hold_vis
        ad = active & done & drive_ev
        load_chain = ad & hold_vis
        go_idle = ad & ~hold_vis
        load_fire = load_idle | load_chain
        load_bypass = load_fire & ~(load_idle & cpha)
        pos = self.s_tx_pos[su]
        nidx = self.s_tx_nbits_idx[su]
        adv_fire = drive_ev & active & ~done & ~load_fire & (pos <= nidx)
        msb = self.s_msb_first[su]
        hold = self.s_tx_hold[su]
        hnb = self.s_tx_hold_nbits[su]
        cont_idx = np.where(msb, nidx - pos, pos)
        load_idx = np.where(msb, hnb - 1, 0)
        cont_bit = (self.s_tx_data[su] >> (cont_idx & 31)) & 1
        load_bit = (hold >> (load_idx & 31)) & 1
        active_bit = np.where(load_bypass, load_bit, cont_bit)
        tx_will = load_bypass | (active & ~done & ~go_idle)
        rx_on = self.s_rx_armed[su] & (self.s_rx_arm_time[su] < T)
        # a receive-only master's clock on the registered arm (finding 21)
        clk_active = np.where(self.s_tx_en[su], (active & ~go_idle) | load_fire, self.s_rx_en[su] & rx_on)

        # register updates
        m = active & ~done & samp_ev
        if m.any():
            q = su[m]
            fin = self.s_tx_samp[q] == nidx[m]
            self.s_tx_done[q[fin]] = True
            self.s_tx_samp[q[~fin]] += 1
        if go_idle.any():
            q = su[go_idle]
            self.s_tx_active[q] = False
            self.s_tx_done[q] = False
            self.s_tx_samp[q] = 0
        if load_fire.any():
            q = su[load_fire]
            self.s_tx_data[q] = hold[load_fire]
            self.s_tx_nbits_idx[q] = hnb[load_fire] - 1
            self.s_tx_hold_valid[q] = False
            self.s_tx_started[q] = True
            self.s_tx_done[q] = False
            self.s_tx_samp[q] = 0
            self.s_tx_active[q] = True
            self.s_tx_pos[q] = load_bypass[load_fire].astype(np.int64)
        if adv_fire.any():
            q = su[adv_fire]
            self.s_tx_pos[q] = (self.s_tx_pos[q] + 1) & 31      # 5 bits, as tx_pos_q (finding 18)
        ur = ~master & go_idle
        if ur.any():
            self.s_tx_underrun[su[ur]] = True
        if drive_ev.any():
            q = su[drive_ev]
            self.s_tx_cur_bit[q] = active_bit[drive_ev]
            self.s_tx_last_active[q] = tx_will[drive_ev]
        lv = drive_ev | load_fire | go_idle          # not gated by tx_en (finding 19)
        if lv.any():
            q = su[lv]
            self.s_tx_line_level[q] = np.where(tx_will[lv], active_bit[lv], self.s_idle[q])
        if master.any():
            was = self.s_clk_cell_active[su]
            ml = master & lead
            if ml.any():
                self.s_clk_cell_active[su[ml]] = clk_active[ml]
            a = ml & clk_active
            if a.any():
                self.s_clk_level[su[a]] = 1 - cpol_i[a]
            b = master & ~a & trail & was
            if b.any():
                self.s_clk_level[su[b]] = cpol_i[b]
        rs = rx_on & samp_ev
        if rs.any():
            q = su[rs]
            self._rxq.append((q, self._pin(ln[rs], self.s_in_pin[q])))

    def _ser_apply_pending(self, su):
        cv = self.s_pend_cfg_v[su]
        if cv.any():
            q = su[cv]
            v = self.s_pend_cfg[q]
            self.s_pend_cfg_v[q] = False
            self.s_pend_cfg[q] = 0
            self.s_out_pin[q] = v & 0x1F
            self.s_in_pin[q] = (v >> 5) & 0x1F
            self.s_clk_pin[q] = (v >> 10) & 0x1F
            self.s_tx_en[q] = ((v >> 15) & 1) != 0
            self.s_rx_en[q] = ((v >> 16) & 1) != 0
            self.s_clk_src[q] = ((v >> 17) & 1) != 0
            self.s_clk_gen[q] = ((v >> 18) & 1) != 0
            self.s_cpol[q] = ((v >> 19) & 1) != 0
            self.s_cpha[q] = ((v >> 20) & 1) != 0
            self.s_msb_first[q] = ((v >> 21) & 1) != 0
            self.s_linecode[q] = (v >> 22) & 3
            self.s_diff[q] = ((v >> 24) & 1) != 0
            self.s_idle[q] = (v >> 25) & 1
        pv = self.s_pend_period_v[su]
        if pv.any():
            q = su[pv]
            self.s_period[q] = self.s_pend_period[q]
            self.s_pend_period_v[q] = False
            self.s_pend_period[q] = 0
        sv = self.s_pend_start_v[su]
        if sv.any():
            q = su[sv]
            t0 = self.s_pend_start[q]
            self.s_t0[q] = t0
            self.s_pend_start_v[q] = False
            self.s_pend_start[q] = 0
            self.s_t_next[q] = t0
            self._latch_targets(q, t0)
            self.s_frac[q] = 0
            self.s_running[q] = True
            self.s_tx_line_level[q] = self.s_idle[q]
            self.s_clk_level[q] = self.s_cpol[q].astype(np.int64)
            self.s_tx_last_active[q] = False    # tempo_ser.v:281 (finding 20)
            self.s_clk_cell_active[q] = False
        stp = ~sv & self.s_pend_stop[su]
        if stp.any():
            q = su[stp]
            for name in ("running", "tx_en", "rx_en", "clk_gen", "tx_hold_valid", "tx_started", "tx_underrun",
                         "rx_armed", "rx_valid", "rx_overrun", "manch_viol", "tx_active", "tx_done",
                         "clk_cell_active", "tx_last_active"):    # tx_last_active: tempo_ser.v:269
                getattr(self, "s_" + name)[q] = False
            self.s_tx_samp[q] = 0
            self.s_tx_line_level[q] = self.s_idle[q]
            self.s_clk_level[q] = self.s_cpol[q].astype(np.int64)
        self.s_pend_stop[su] = False

    def _log(self, sel, lanes, T, pad):
        prev = self.prev_drive[sel]
        ch = (pad ^ prev) & LOG_MASK
        self.prev_drive[sel] = pad & LOG_MASK
        nz = np.flatnonzero(ch)
        if nz.size == 0:
            return
        self._log_changes(lanes[nz], ch[nz], T[nz], pad[nz])

    def _log_changes(self, ln, chn, Tn, pd):
        """Machine._log_output_changes for the lanes ln whose logged pad bits
        changed (chn, nonzero; Tn their TIME, pd their pad vectors)."""
        pc = np.bitwise_count(chn).astype(np.int64)
        self.pinlog_len[ln] += pc
        k = Tn > self.time0[ln]
        if not k.any():
            return
        if not k.all():
            ln, chn, Tn, pd, pc = ln[k], chn[k], Tn[k], pd[k], pc[k]
        # The edges of a lane in pin order, each folded into its hash exactly as
        # E.fold_np does: h = mix64(h ^ ((TIME & M32) << 16 | pin << 8 | level)).
        # Lanes in order of decreasing edge count, so that the lanes with an
        # r-th edge are a prefix; the r-th round folds the r-th lowest pin.
        if pc.size > 1:
            o = np.argsort((16 - pc).astype(np.uint8), kind="stable")
            ln, chn, Tn, pd, pc = ln[o], chn[o], Tn[o], pd[o], pc[o]
        x = chn.copy()
        h = self.pin_hash[ln]
        base = (Tn & M32) << 16
        ev_lists = self.events
        for m in np.searchsorted(-pc, -np.arange(int(pc[0])), side="left").tolist():
            xm = x[:m]
            pin = _LOWBIT16[xm]                  # the lowest pin not folded yet
            lvl = (pd[:m] >> pin) & 1
            code = base[:m] | (pin << 8) | lvl
            hm = h[:m]
            hm ^= code.view(np.uint64)
            hm ^= hm >> _U30
            hm *= E._C1
            hm ^= hm >> _U27
            hm *= E._C2
            hm ^= hm >> _U31
            if ev_lists is not None:
                for a, b, c, d in zip(ln[:m].tolist(), Tn[:m].tolist(), pin.tolist(), lvl.tolist()):
                    ev_lists[a].append((b, c, d))
            xm &= xm - 1
        self.pin_hash[ln] = h
        self.pin_count[ln] += pc

    def _tick_watch_int(self, lanes, allact):
        # watcher
        wq = self.t_w_en | self.t_w_cfg_v | self.t_w_consume | self.t_w_disable
        q = self._units(lanes, allact, wq)
        if q.size:
            ln = q >> 1
            wpin = self.t_w_pin[q]
            level = (self.pins_tick[ln] >> wpin) & 1
            prev = (self.pins_prev[ln] >> wpin) & 1
            cond = self.t_w_cond[q]
            # cond 0: level low, 1: level high, 2: rising edge, 3: falling edge
            holds = _WATCH_HOLDS[(cond << 2) | (prev << 1) | level]
            event = self.t_w_en[q] & holds
            was = self.t_w_pending[q]
            cfg = self.t_w_cfg_v[q]
            cons = self.t_w_consume[q]
            # pending' = (was | event) unless a new config or a consume clears it;
            # overrun' = overrun | (event & was & edge) unless a new config clears it
            cc = cfg | cons
            newevt = event & ~was & ~cc
            if newevt.any():
                qn = q[newevt]
                self.t_w_evt_time[qn] = self.time[ln[newevt]]
                self.t_w_pending[qn] = True
            clr = was & cc
            if clr.any():
                self.t_w_pending[q[clr]] = False
            ov = event & was & (cond >= 2)
            if ov.any():
                self.t_w_overrun[q[ov]] = True
            if cfg.any():
                self.t_w_overrun[q[cfg]] = False
                c = q[cfg]
                self.t_w_en[c] = self.t_w_cfg_en[c]
                self.t_w_pin[c] = self.t_w_cfg_pin[c]
                self.t_w_cond[c] = self.t_w_cfg_cond[c]
                self.t_w_cfg_v[c] = False
                self.t_w_cfg_en[c] = False
                self.t_w_cfg_pin[c] = 0
                self.t_w_cfg_cond[c] = 0
            dsb = self.t_w_disable[q]
            if dsb.any():
                dis = dsb & ~cfg
                self.t_w_en[q[dis]] = False
                self.t_w_disable[q[dsb]] = False
            if cons.any():
                self.t_w_consume[q[cons]] = False
        # INT capture
        iq = self.t_int_just_armed | self.t_int_armed
        q = self._units(lanes, allact, iq)
        if q.size:
            ja = self.t_int_just_armed[q]
            self.t_int_just_armed[q[ja]] = False
            r = q[~ja]
            if r.size:
                ln = r >> 1
                c = self.t_int_armed[r] & ~self.t_int_ready[r] & _nonneg32(self.time[ln] - self.t_int_t[r])
                if c.any():
                    rc = r[c]
                    self.t_int_val[rc] = self.pins_tick[ln[c]]
                    self.t_int_ready[rc] = True
                    self.t_int_armed[rc] = False

    # ------------------------------------------------------------------
    # Read-out
    # ------------------------------------------------------------------

    def _irq_line_lane(self, lane, c2h_n=None):
        im = int(self.irq_mask[lane])
        n = int(self.c2h_n[lane]) if c2h_n is None else c2h_n
        return bool((int(self.host_flags[lane]) & im & 0xFF)
                    or (((im >> 8) & 1) and n)
                    or (((im >> 9) & 1) and (self.t_halted[2 * lane] or self.t_halted[2 * lane + 1])))

    def _fifo_list(self, buf, head, n, lane):
        h, k = int(head[lane]), int(n[lane])
        return [int(buf[lane, (h + i) & 3]) for i in range(k)]

    def result(self, lane):
        t0, t1 = 2 * lane, 2 * lane + 1
        regs = self.t_regs
        st = {
            "regs": [int(x) for x in regs[t0, 1:]],
            "pout": int(self.pout[lane]),
            "pincfg": ((int(self.od[lane]) & 0xFF) << 8) | (int(self.dir[lane]) & 0xFF),
            "haltcode": int(self.t_haltcode[t0]),
            "data": [int(x) for x in self.mem[lane, DATA_WORD0:DATA_WORD0 + DATA_WORDS]],
        }
        if int(self.threads_used[lane]) == 2:
            st["regs1"] = [int(x) for x in regs[t1, 1:]]
            st["haltcode1"] = int(self.t_haltcode[t1])
        st["pin_hash"] = int(self.pin_hash[lane])
        st["pin_count"] = int(self.pin_count[lane])
        if self.events is not None:
            st["pin_events"] = list(self.events[lane])
        st["c2h"] = self._fifo_list(self.c2h, self.c2h_head, self.c2h_n, lane)
        h = self.t_halted
        rn = self.t_run
        status = (
            int(h[t0]) | (int(h[t1]) << 1) | (int(rn[t0]) << 2) | (int(rn[t1]) << 3)
            | ((min(int(self.h2c_n[lane]), 4) & 7) << 4)
            | (int(self.illegal[lane]) << 12)
            | (int(self.t_late[t0]) << 13) | (int(self.t_late[t1]) << 14)
            | (int(self._irq_line_lane(lane, 0)) << 15)
            | ((int(self.host_flags[lane]) & 0xFF) << 16)
            | ((int(self.signals[lane]) & 0xFF) << 24))
        st["status"] = status & M32
        st["flags"] = int(self.host_flags[lane]) & 0xFF
        return st

    def readout_vectors(self, lanes, threads):
        """[len(lanes), readout.VLEN] uint32: row k is exactly
        readout.to_vector(self.result(lanes[k]), threads[k]) (threads: an int
        or one per lane), for many finished lanes at once."""
        from lanes import readout as R
        lanes = np.asarray(lanes, dtype=np.int64)
        n = lanes.size
        two = self.threads_used[lanes] == 2          # the lane's own thread count, as result() uses
        if threads is not None and not np.array_equal(np.broadcast_to(np.asarray(threads) == 2, (n,)), two):
            raise ValueError("readout_vectors: threads do not match the lanes' loaded thread counts")
        t0 = lanes << 1
        t1 = t0 + 1
        v = np.zeros((n, R.VLEN), dtype=np.uint32)
        regs = self.t_regs
        v[:, R.O_REGS:R.O_REGS + 7] = regs[t0, 1:]
        v[:, R.O_REGS1:R.O_REGS1 + 7] = np.where(two[:, None], regs[t1, 1:], 0)
        v[:, R.O_HALT1] = np.where(two, self.t_haltcode[t1], 0)
        v[:, R.O_POUT] = self.pout[lanes]
        v[:, R.O_PINCFG] = ((self.od[lanes] & 0xFF) << 8) | (self.dir[lanes] & 0xFF)
        v[:, R.O_HALT] = self.t_haltcode[t0]
        flags = self.host_flags[lanes]
        v[:, R.O_FLAGS] = flags & 0xFF
        h, rn = self.t_halted, self.t_run
        h0, h1 = h[t0], h[t1]
        im = self.irq_mask[lanes]
        irq = ((flags & im & 0xFF) != 0) | (((im >> 9) & 1) != 0) & (h0 | h1)    # the IRQ line with C2H empty
        status = (h0.astype(np.int64) | (h1.astype(np.int64) << 1) | (rn[t0].astype(np.int64) << 2)
                  | (rn[t1].astype(np.int64) << 3)
                  | ((np.minimum(self.h2c_n[lanes], 4) & 7) << 4)
                  | (self.illegal[lanes].astype(np.int64) << 12)
                  | (self.t_late[t0].astype(np.int64) << 13) | (self.t_late[t1].astype(np.int64) << 14)
                  | (irq.astype(np.int64) << 15)
                  | ((flags & 0xFF) << 16)
                  | ((self.signals[lanes] & 0xFF) << 24))
        v[:, R.O_STATUS] = status & M32
        cn = self.c2h_n[lanes]
        v[:, R.O_C2HN] = cn
        head = self.c2h_head[lanes]
        for i in range(4):
            v[:, R.O_C2H + i] = np.where(i < cn, self.c2h[lanes, (head + i) & 3], 0)
        ph = self.pin_hash[lanes]
        v[:, R.O_HLO] = ph & np.uint64(0xFFFFFFFF)
        v[:, R.O_HHI] = ph >> np.uint64(32)
        v[:, R.O_CNT] = self.pin_count[lanes]
        v[:, R.O_DATA:] = self.mem[lanes, DATA_WORD0:DATA_WORD0 + DATA_WORDS]
        return v

    def snapshot(self, lane):
        th = []
        for tid in (0, 1):
            i = 2 * lane + tid
            d = {"tid": tid}
            for name, _ in _TH_FIELDS:
                d[name] = int(getattr(self, "t_" + name)[i])
            d["regs"] = tuple(int(x) for x in self.t_regs[i])
            n = int(self.t_toq_n[i])
            d["toq"] = tuple((int(self.t_toq_t[i, k]), int(self.t_toq_val[i, k]), int(self.t_toq_mask[i, k]),
                              int(self.t_toq_enq[i, k])) for k in range(n))
            d["w_cfg"] = ((int(self.t_w_cfg_en[i]), int(self.t_w_cfg_pin[i]), int(self.t_w_cfg_cond[i]))
                          if self.t_w_cfg_v[i] else None)
            th.append(d)
        ser = []
        for u in (0, 1):
            i = 2 * lane + u
            d = {"idx": u}
            for name, _ in _SER_FIELDS:
                d[name] = int(getattr(self, "s_" + name)[i])
            for p in _SER_PEND:
                d[p] = int(getattr(self, "s_" + p)[i]) if getattr(self, "s_" + p + "_v")[i] else None
            ser.append(d)
        ext = int(self.ext[lane])
        pd = int(self.prev_drive[lane])
        return {
            "time": int(self.time[lane]),
            "slot_phase": int(self.slot_phase[lane]),
            "memory": tuple(self.mem[lane].tolist()),
            "threads": tuple(th),
            "ser": tuple(ser),
            "pout": int(self.pout[lane]), "dir": int(self.dir[lane]), "od": int(self.od[lane]),
            "ext_drive": tuple((ext >> i) & 1 for i in range(24)),
            "sync0": int(self.sync0[lane]), "sync1": int(self.sync1[lane]),
            "pins_tick": int(self.pins_tick[lane]), "pins_prev": int(self.pins_prev[lane]),
            "prev_drive": tuple((pd >> i) & 1 for i in range(24)),
            "pin_log_len": int(self.pinlog_len[lane]),
            "pin_hash": int(self.pin_hash[lane]), "pin_count": int(self.pin_count[lane]),
            "illegal": int(self.illegal[lane]),
            "c2h": tuple(self._fifo_list(self.c2h, self.c2h_head, self.c2h_n, lane)),
            "h2c": tuple(self._fifo_list(self.h2c, self.h2c_head, self.h2c_n, lane)),
            "signals": int(self.signals[lane]), "host_flags": int(self.host_flags[lane]),
            "irq_mask": int(self.irq_mask[lane]), "scratch": int(self.scratch[lane]),
            "h2c_ovf": int(self.h2c_ovf[lane]),
        }


# ==========================================================================
# Scalar side
# ==========================================================================

def _norm(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (list, tuple)):
        return tuple(_norm(x) for x in v)
    return v


def machine_pin_hash(m):
    t0 = getattr(m, "time0", 0)
    return E.hash_events((t, p, v) for (t, p, v) in m.pin_log if p in PAD_PINS and t > t0)


def machine_snapshot(m):
    """The snapshot() dict of a scalar tools.tempo.iss.Machine."""
    th = []
    for t in m.threads:
        d = {f.name: _norm(getattr(t, f.name)) for f in fields(ThreadState)}
        th.append(d)
    ser = [{f.name: _norm(getattr(s, f.name)) for f in fields(SerState)} for s in m.ser]
    h, n = machine_pin_hash(m)
    return {
        "time": m.time,
        "slot_phase": m.slot_phase,
        "memory": struct.unpack("<1024I", bytes(m.mem)),
        "threads": tuple(th),
        "ser": tuple(ser),
        "pout": m.pout, "dir": m.dir, "od": m.od,
        "ext_drive": tuple(m._ext_drive),
        "sync0": m._sync0, "sync1": m._sync1,
        "pins_tick": m._pins_tick, "pins_prev": m._pins_prev,
        "prev_drive": tuple(m._prev_drive),
        "pin_log_len": len(m.pin_log),
        "pin_hash": h, "pin_count": n,
        "illegal": int(m.illegal),
        "c2h": tuple(m.c2h), "h2c": tuple(m.h2c),
        "signals": m.signals, "host_flags": m.host_flags,
        "irq_mask": m.irq_mask, "scratch": m.scratch,
        "h2c_ovf": int(m._h2c_ovf),
    }


def diff_snapshots(a, b, prefix=""):
    """[(path, a_value, b_value)] of the differing leaves of two snapshots."""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out.append((prefix + str(k), a.get(k, "<missing>"), b.get(k, "<missing>")))
            else:
                out.extend(diff_snapshots(a[k], b[k], f"{prefix}{k}."))
        return out
    if isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) and a and isinstance(a[0], dict):
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(diff_snapshots(x, y, f"{prefix}{i}."))
        return out
    if a != b:
        if isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) and len(a) > 8:
            idx = [i for i in range(len(a)) if a[i] != b[i]]
            out.append((prefix.rstrip(".") + f"[{idx[:8]}]", [a[i] for i in idx[:8]], [b[i] for i in idx[:8]]))
        else:
            out.append((prefix.rstrip("."), a, b))
    return out
