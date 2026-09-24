"""The compared state of many lanes at once, as fixed-length uint32 vectors.

Both simulators reduce a finished lane to one vector with the fields of
cosim.common.COMPARE_KEYS (the pad edges as the lanes.events hash and
count), so thousands of lanes are compared with one numpy expression and a
mismatching lane is turned back into a dict (from_vector) for the report:

    regs[7] regs1[7] pout pincfg haltcode haltcode1 flags status
    c2h_n c2h[4] hash_lo hash_hi count data[256]

A single-thread program has no regs1 / haltcode1 (both sides write 0).
"""
from __future__ import annotations

import numpy as np

N_REGS = 7
O_REGS, O_REGS1 = 0, 7
O_POUT, O_PINCFG, O_HALT, O_HALT1, O_FLAGS, O_STATUS = 14, 15, 16, 17, 18, 19
O_C2HN, O_C2H = 20, 21
O_HLO, O_HHI, O_CNT = 25, 26, 27
O_DATA = 28
VLEN = O_DATA + 256
DATA_WORD0 = 0x300


# the vector's fields: (name, offset, words); they cover it exactly
FIELDS = (("regs", O_REGS, 7), ("regs1", O_REGS1, 7), ("pout", O_POUT, 1), ("pincfg", O_PINCFG, 1),
          ("haltcode", O_HALT, 1), ("haltcode1", O_HALT1, 1), ("flags", O_FLAGS, 1), ("status", O_STATUS, 1),
          ("c2h_n", O_C2HN, 1), ("c2h", O_C2H, 4), ("pin_hash", O_HLO, 2), ("pin_count", O_CNT, 1),
          ("data", O_DATA, 256))
assert [o for _, o, _ in FIELDS] == sorted(o for _, o, _ in FIELDS) and sum(n for _, _, n in FIELDS) == VLEN


def diff_fields(a, b):
    """The FIELDS in which two readout vectors differ, every word compared
    (also the C2H slots beyond c2h_n, which from_vector drops)."""
    a, b = np.asarray(a, np.uint32), np.asarray(b, np.uint32)
    return [name for name, o, n in FIELDS if not np.array_equal(a[o:o + n], b[o:o + n])]


def to_vector(st, threads):
    v = np.zeros(VLEN, np.uint32)
    v[O_REGS:O_REGS + 7] = st["regs"]
    if threads == 2:
        v[O_REGS1:O_REGS1 + 7] = st["regs1"]
        v[O_HALT1] = st["haltcode1"]
    v[O_POUT], v[O_PINCFG], v[O_HALT] = st["pout"], st["pincfg"], st["haltcode"]
    v[O_FLAGS], v[O_STATUS] = st["flags"], st["status"]
    c2h = st["c2h"]
    v[O_C2HN] = len(c2h)
    v[O_C2H:O_C2H + len(c2h)] = c2h
    h = int(st["pin_hash"])
    v[O_HLO], v[O_HHI], v[O_CNT] = h & 0xFFFFFFFF, h >> 32, st["pin_count"]
    v[O_DATA:] = st["data"]
    return v


def from_vector(v, threads):
    v = [int(x) for x in v]
    st = {"regs": v[O_REGS:O_REGS + 7], "pout": v[O_POUT], "pincfg": v[O_PINCFG], "haltcode": v[O_HALT],
          "flags": v[O_FLAGS], "status": v[O_STATUS], "c2h": v[O_C2H:O_C2H + min(v[O_C2HN], 4)],
          "pin_hash": v[O_HLO] | (v[O_HHI] << 32), "pin_count": v[O_CNT], "data": v[O_DATA:]}
    if threads == 2:
        st["regs1"] = v[O_REGS1:O_REGS1 + 7]
        st["haltcode1"] = v[O_HALT1]
    return st


# every RTL name the lanes read (readout vectors, lane control)
READOUT_NAMES = (["u_top.pout_q", "u_top.pcfg_q", "u_top.haltcode", "u_top.flags_q", "u_top.run", "u_top.irq_mask",
                  "u_top.h_h2c_level", "u_top.illegal", "u_top.u_tio.thr[0].late_r", "u_top.u_tio.thr[1].late_r",
                  "u_top.sig_q", "u_top.u_core.halted_r[0]", "u_top.u_core.halted_r[1]", "u_top.h_c2h_level",
                  "u_top.u_sys.u_c2h_fifo.head_r", "u_top.time_q", "u_top.time_rst"]
                 + [f"u_top.u_sys.u_c2h_fifo.mem[{i}]" for i in range(4)]
                 + [f"u_top.u_core.rf[{i}]" for i in list(range(1, 8)) + list(range(9, 16))])


class NetReader:
    """Vectorised readout of the named state nets of a compiled program.
    `bits(nets, lanes)` must return a [len(nets), len(lanes)] uint32 0/1
    array of the current values (constant nets 0/1 included)."""

    def __init__(self, prog):
        n = prog.names
        self.p = prog
        self.regs = [[n.get(f"u_top.u_core.rf[{tid * 8 + r}]") for r in range(1, 8)] for tid in (0, 1)]
        # a register synthesis removed (a mutant that never writes it) reads 0
        g = lambda k: np.asarray(n[k]) if k in n else None  # noqa: E731
        self.f = {k: g(k) for k in ("u_top.pout_q", "u_top.pcfg_q", "u_top.haltcode", "u_top.flags_q",
                                    "u_top.run", "u_top.irq_mask", "u_top.h_h2c_level", "u_top.illegal",
                                    "u_top.u_tio.thr[0].late_r", "u_top.u_tio.thr[1].late_r", "u_top.sig_q",
                                    "u_top.u_core.halted_r[0]", "u_top.u_core.halted_r[1]",
                                    "u_top.h_c2h_level", "u_top.u_sys.u_c2h_fifo.head_r")}
        for i in range(4):
            self.f[f"c2h{i}"] = g(f"u_top.u_sys.u_c2h_fifo.mem[{i}]")

    def vectors(self, bits, mem, lanes, threads):
        """[len(lanes), VLEN] uint32 for these lanes; `mem` is the [L, 1024]
        SRAM array, `threads` the per-lane thread count."""
        lanes = np.asarray(lanes, dtype=np.int64)
        m = len(lanes)
        out = np.zeros((m, VLEN), np.uint32)

        def val(nets):
            if nets is None:
                return np.zeros(m, np.uint32)
            b = bits(np.asarray(nets), lanes).astype(np.uint64)            # [k, m]
            w = (np.uint64(1) << np.arange(b.shape[0], dtype=np.uint64))[:, None]
            return (b * w).sum(axis=0).astype(np.uint32)

        two = np.asarray(threads)[lanes] == 2
        for r in range(7):
            out[:, O_REGS + r] = val(self.regs[0][r])
            out[:, O_REGS1 + r] = np.where(two, val(self.regs[1][r]), 0)
        f = {k: val(v) for k, v in self.f.items()}
        out[:, O_POUT] = f["u_top.pout_q"]
        out[:, O_PINCFG] = f["u_top.pcfg_q"]
        hc = f["u_top.haltcode"]
        out[:, O_HALT] = hc & 0xFF
        out[:, O_HALT1] = np.where(two, (hc >> 8) & 0xFF, 0)
        flags = f["u_top.flags_q"]
        out[:, O_FLAGS] = flags
        h0, h1 = f["u_top.u_core.halted_r[0]"], f["u_top.u_core.halted_r[1]"]
        mask = f["u_top.irq_mask"]
        irq = (((flags & mask & 0xFF) != 0) | ((((mask >> 9) & 1) != 0) & ((h0 | h1) != 0))).astype(np.uint32)
        out[:, O_STATUS] = (h0 | (h1 << 1) | ((f["u_top.run"] & 3) << 2) | ((f["u_top.h_h2c_level"] & 7) << 4)
                            | (f["u_top.illegal"] << 12) | (f["u_top.u_tio.thr[0].late_r"] << 13)
                            | (f["u_top.u_tio.thr[1].late_r"] << 14) | (irq << 15) | (flags << 16)
                            | (f["u_top.sig_q"] << 24))
        lvl = f["u_top.h_c2h_level"]
        head = f["u_top.u_sys.u_c2h_fifo.head_r"]
        out[:, O_C2HN] = lvl
        words = np.stack([f[f"c2h{i}"] for i in range(4)], axis=1)          # [m, 4]
        for i in range(4):
            sel = words[np.arange(m), (head + i) % 4]
            out[:, O_C2H + i] = np.where(i < lvl, sel, 0)
        out[:, O_DATA:] = mem[lanes, DATA_WORD0:DATA_WORD0 + 256]
        return out
