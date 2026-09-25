"""fastiss: tools/tempo/iss.py's Machine and the lane harness around it, in C,
for the program supply's workers.

The supply workers (lanes.pipeline.worker) ran every program on
lanes.iss_vec.VecISS, a numpy port of iss.py whose cost per cycle is mostly
fixed; they now take their ISS from make_iss. ``fastiss.c`` is a C port of
the same thing: iss.py's Machine
statement by statement (every unit: core, pins and synchronizer, timed
outputs, watcher, INT, serializers, CRC, host FIFOs, the pad-edge hash), inside
VecISS's per-lane harness state machine (RUN / POST / DONE / TIMEOUT, the
packed stimulus schedule, the post-halt window), with VecISS's coverage
counters and lanes/readout.py's readout vectors. :class:`FastISS` has
VecISS's interface as the worker and the equivalence checks use it, and must
give exactly what VecISS gives: every lane equal to the Machine it mirrors in
every state field after every cycle, and the same packets (readout vector,
status, cycles) and coverage counters.

Building: on first use ``fastiss.c`` is compiled with the system C compiler
(``cc``, or ``$LANES_FASTISS_CC``; flags :data:`CFLAGS`) into a cache file
named by a hash of the source, the compiler's identity, the platform and the
flags (lanes.cbuild, as lanes.fastgen builds: ``lanes/build/`` or
``$XDG_CACHE_HOME/lanes``, atomic rename), loaded with ctypes and checked: its
layout, mnemonic names, opcode table and decode table against lanes.iss_vec
and tools/tempo/isa.py, then a short per-cycle lockstep against iss.py's
Machine (gen.py programs with one and with two threads, random images, a
post window and a TIMEOUT) and a comparison with VecISS (vectors, status,
cycles, coverage) on a few programs. Without a compiler, or when the build,
the load or that self-test fails, fastiss is unavailable: :func:`available`
is False, :func:`reason` says why, it is said once (per process) on stderr,
and the workers use VecISS. ``LANES_FASTISS=0`` disables it.

A port of a reference that keeps changing: :data:`REFERENCE` records a
fingerprint of what fastiss.c mirrors (iss.py and isa.py whole; VecISS's
harness semantics, decode table, coverage keying, readout and snapshot;
lanes/readout.py and lanes/events.py; cosim.common's start and read-out of a
run; cosim.stimulus.iss_run_schedule), and fastiss is unavailable while any of
them differs. To bring it back: update fastiss.c, run ``--lockstep`` and
``--harness`` (they check against the reference as it is, recorded or not),
then record what ``--fingerprint`` prints. The workers do not spot-check
it: every vector it produces meets the netlist's, and a wrong one is
classified "base" (not reproduced) by the scalar re-run; lanes/README.md
says why that suffices, coverage counters included.

API::

    available() -> bool          reason() -> str | None          library_path()
    FastISS(L, post_cycles=2, max_cycles=300_000)   VecISS's surface: load, step,
        run_until_done, state, cycles, cov_retired, cov_blocked, readout_vectors,
        result, snapshot, threads_used, time0, run_cycles, post_count
    make_iss(L, post_cycles=2, max_cycles=300_000, keep_events=False)
        -> a FastISS when fastiss is available (and keep_events is off), else a VecISS
    engine_name(iss) -> "fastiss" | "VecISS"

CLI (large equivalence runs, in parallel processes)::

    python -m lanes.fastiss --lockstep 1-20000 [--threads 1] [--processes 6]
    python -m lanes.fastiss --lockstep 1-20000 --random [--processes 6]
    python -m lanes.fastiss --harness 1-500000 [--threads 1] [--processes 6]
    python -m lanes.fastiss --worker-bench 1-40000     # the real worker, VecISS then fastiss
    python -m lanes.fastiss --fingerprint              # the reference now, against REFERENCE
"""
from __future__ import annotations

import collections
import ctypes
import operator
import os
import random
import sys
import threading
import time
from dataclasses import fields
from pathlib import Path

import numpy as np

from .paths import ROOT  # noqa: F401  (tools.tempo and test/cosim importable)
from . import cbuild
from . import events as E
from . import readout as R
from . import iss_vec as V
from .iss_vec import IDLE, RUN, POST, DONE, TIMEOUT, MNEMONICS, DECODE_TABLE, NMN      # noqa: F401
from tools.tempo import isa                                                          # noqa: E402
from tools.tempo.iss import SerState, ThreadState                                    # noqa: E402

__all__ = ["Unsupported", "available", "reason", "library_path", "FastISS", "make_iss", "engine_name",
           "REFERENCE", "reference_fingerprint", "lockstep", "harness_events", "harness_compare"]

ABI = 1
CFLAGS = ("-O2", "-shared", "-fPIC", "-ffp-contract=off", "-fvisibility=hidden")
SRC = Path(__file__).with_name("fastiss.c")
M32 = 0xFFFFFFFF
MAX_LANES = 1 << 22

# fi_load's schedule formats
SCHED_NONE, SCHED_PACKED, SCHED_ROWS = 0, 1, 2
_ERRORS = {-1: "bad argument", -2: "bad state buffer", -3: "lane out of range", -4: "bad schedule",
           -5: "buffer too small"}

# What fastiss.c mirrors, as it was when the port last matched it (sha256, first 16 hex digits):
# iss.py and isa.py whole; VecISS's harness (load, the lane state machine, the schedule's
# attach and application, which threads execute, the coverage keying, result / readout_vectors,
# the snapshot format) and its decode table and constants; the readout vector's layout; the
# pad-edge hash; cosim.common's start and read-out of a run; the reference schedule semantics.
# When any of them changes, fastiss is unavailable (the workers use VecISS) until fastiss.c is
# brought up to date, python -m lanes.fastiss --lockstep and --harness pass, and the values
# python -m lanes.fastiss --fingerprint prints are recorded here (README).
REFERENCE = {
    "tools/tempo/iss.py": "315b39b19fdb22c9",
    "tools/tempo/isa.py": "959ab22e8ef873ca",
    "lanes/iss_vec.py:harness": "e4a1651be4a6c932",
    "lanes/readout.py": "2a22edffe95561d8",
    "lanes/events.py": "41720790a5a4fe0b",
    "test/cosim/common.py:iss_machine,iss_state,iss_run,iss_pin_events,PAD_PINS,RUN_WORD,RUN_WORD2,DATA_WORD0,"
    "CSR_CTRL,CSR_IRQ_MASK,MAX_CYCLES": "a759269ece01b1ed",
    "test/cosim/stimulus.py:iss_run_schedule": "17835c4ea5b76a23",
}
# lanes/iss_vec.py's parts in "lanes/iss_vec.py:harness" (not the whole file: a rework of VecISS's
# vectorised execution should not switch fastiss off, a change to what it computes should), with
# every module-level name they read (the constants too: tests/test_fastiss.py checks the closure)
_VEC_HARNESS = ("IDLE", "M32", "PAD_PINS", "RUN_WORD", "RUN_WORD2", "DATA_WORD0", "BIG_T", "MNEMONICS", "MN", "NMN",
                "_ILL_GROUP", "_build_decode_table", "DECODE_TABLE", "_DECODE_U8", "_ONE", "_TH_SKIP", "_TH_FIELDS",
                "_SER_PEND", "_SER_FIELDS", "_ext_loaded", "_EXT_LOADED", "VecISS.load", "VecISS._reset_lane",
                "VecISS._attach_schedule", "VecISS.step", "VecISS.run_until_done", "VecISS._step_once",
                "VecISS._apply_schedule", "VecISS._execute", "VecISS._execute_core", "VecISS._irq_line_lane",
                "VecISS._fifo_list", "VecISS.result", "VecISS.readout_vectors", "VecISS.snapshot", "_norm",
                "machine_pin_hash", "machine_snapshot")
_COSIM_RUN = ("iss_machine", "iss_state", "iss_run", "iss_pin_events", "PAD_PINS", "RUN_WORD", "RUN_WORD2",
              "DATA_WORD0", "CSR_CTRL", "CSR_IRQ_MASK", "MAX_CYCLES")
# key -> (module whose file is hashed, the top-level definitions hashed, or None for the whole file)
_REFERENCE_SOURCES = {
    "tools/tempo/iss.py": ("tools.tempo.iss", None),
    "tools/tempo/isa.py": ("tools.tempo.isa", None),
    "lanes/iss_vec.py:harness": ("lanes.iss_vec", _VEC_HARNESS),
    "lanes/readout.py": ("lanes.readout", None),
    "lanes/events.py": ("lanes.events", None),
    "test/cosim/common.py:" + ",".join(_COSIM_RUN): ("cosim.common", _COSIM_RUN),
    "test/cosim/stimulus.py:iss_run_schedule": ("cosim.stimulus", ("iss_run_schedule",)),
}


class Unsupported(Exception):
    """fastiss does not run this configuration (or is unavailable): use VecISS."""


_Unavailable = cbuild.Unavailable

_lib = None
_reason = None
_tried = False
_ignore_reference = False     # the CLI checks: compare with the reference as it is now, recorded or not
_path = None
_lock = threading.Lock()


# --------------------------------------------------------------------------
# build (lanes.cbuild with fastiss's source, prefix, compiler variable, flags, ABI)
# --------------------------------------------------------------------------

def _cache_dirs():
    return cbuild.cache_dirs()


def _compiler():
    return cbuild.compiler("LANES_FASTISS_CC")


_BUILD_TIMEOUT = 600          # seconds for one compile
_STALE_TMP = 3600             # seconds: a builder's temporary file this old was left by a killed build


def _build(extra_cflags=(), dirs=None):
    """The compiled library's path (cached, or compiled now); extra_cflags and dirs
    build a variant (a sanitizer or test build) into dirs."""
    cflags = CFLAGS + tuple(extra_cflags)
    return cbuild.build(lambda: cbuild.build_name(SRC, "fastiss", _compiler, cflags, ABI),
                        _cache_dirs if dirs is None else (lambda: iter(dirs)),
                        lambda d: cbuild.sweep(d, "fastiss", _STALE_TMP),
                        lambda cmd, src: cbuild.run_compiler(cmd, src, _BUILD_TIMEOUT), cflags)


def _reference_file(module):
    import importlib
    return Path(importlib.import_module(module).__file__)


def reference_fingerprint():
    """{source: sha256[:16]} of the reference code as it is now (see REFERENCE)."""
    return cbuild.fingerprint({k: ((lambda m=m: _reference_file(m)), names)
                               for k, (m, names) in _REFERENCE_SOURCES.items()})


def _check_reference():
    fp = reference_fingerprint()
    changed = [k for k in REFERENCE if fp.get(k) != REFERENCE[k]]
    if changed:
        raise _Unavailable("the reference changed since the port (" + ", ".join(changed) + "): bring fastiss.c "
                           "up to date, run python -m lanes.fastiss --lockstep and --harness, then record "
                           "python -m lanes.fastiss --fingerprint in fastiss.REFERENCE")


# --------------------------------------------------------------------------
# the library: bind, check its tables, self-test
# --------------------------------------------------------------------------

def _bind(lib):
    c = ctypes
    i64, i32, vp = c.c_int64, c.c_int32, c.c_void_p
    sig = {
        "fi_abi": (i32, []), "fi_nmn": (i32, []), "fi_vlen": (i32, []),
        "fi_mnemonic": (c.c_char_p, [i32, vp, vp, vp]),
        "fi_decode_table": (None, [vp]),
        "fi_layout_name": (c.c_char_p, [i32]),
        "fi_layout": (i32, [i64, vp, i32]),
        "fi_state_size": (i64, [i64]),
        "fi_init": (i32, [vp, i64, i64, i64, i64]),
        "fi_load": (i32, [vp, i64, i64, vp, i64, vp, i64, i64, i64, i64, i64, i64]),
        "fi_step": (i64, [vp, i64, vp, i64, i64]),
        "fi_readout": (i32, [vp, i64, vp, i64, vp]),
        "fi_flat_names": (i64, [vp, vp, i64]),
        "fi_flat": (i64, [vp, i64, i64, vp, i64]),
    }
    for name, (res, args) in sig.items():
        f = getattr(lib, name)
        f.restype = res
        f.argtypes = args


_LAYOUT_NAMES = ("size", "off_state", "off_cycles", "off_lanes", "lane_size", "hdr.cov_retired", "hdr.cov_blocked",
                 "lane.time", "lane.time0", "lane.threads_used", "lane.run_cycles", "lane.post_count",
                 "lane.sched_ptr", "lane.sched_n", "lane.mem", "lane.th", "lane.ser", "th_size", "ser_size")


def _layout(lib, L):
    out = (ctypes.c_int64 * len(_LAYOUT_NAMES))()
    n = lib.fi_layout(L, out, len(_LAYOUT_NAMES))
    if n != len(_LAYOUT_NAMES):
        raise ValueError(f"fi_layout({L}) failed ({n})")
    return dict(zip(_LAYOUT_NAMES, out))


# the flat state (fastiss.c flatten): every machine_snapshot field, memory aside, as (group, name)
# in one fixed order; groups 0 machine, 1 / 2 thread 0 / 1, 3 / 4 serializer unit 0 / 1
_TH_NAMES = [f.name for f in fields(ThreadState) if f.name not in ("tid", "regs", "toq", "w_cfg")]
_SER_PEND = ("pend_cfg", "pend_period", "pend_start")
_SER_NAMES = [f.name for f in fields(SerState) if f.name not in ("idx",) + _SER_PEND]
_LANE_NAMES = ["time", "slot_phase", "pout", "dir", "od", "ext_drive", "sync0", "sync1", "pins_tick", "pins_prev",
               "prev_drive", "pin_log_len", "pin_hash#lo", "pin_hash#hi", "pin_count", "illegal", "signals",
               "host_flags", "irq_mask", "scratch", "h2c_ovf"]
_TOQ_KEYS = ("t", "val", "mask", "enq")


def flat_names():
    """The flat state's (group, name) entries, as fastiss.c must write them."""
    out = [(0, n) for n in _LANE_NAMES]
    for q in ("c2h", "h2c"):
        out += [(0, f"{q}#{k}") for k in ("n", 0, 1, 2, 3)]
    for g in (1, 2):
        out += [(g, n) for n in _TH_NAMES] + [(g, f"regs#{i}") for i in range(8)] + [(g, "toq#n")]
        out += [(g, f"toq#{j}.{k}") for j in range(2) for k in _TOQ_KEYS]
        out += [(g, f"w_cfg#{k}") for k in ("v", "en", "pin", "cond")]
    for g in (3, 4):
        out += [(g, n) for n in _SER_NAMES] + [(g, f"{p}#{k}") for p in _SER_PEND for k in ("v", "val")]
    return out


_FLAT = flat_names()
_NFLAT = len(_FLAT)


def _lib_flat_names(lib):
    cap = 4096
    grp = (ctypes.c_int32 * cap)()
    names = (ctypes.c_char_p * cap)()
    n = lib.fi_flat_names(grp, names, cap)
    if not 0 < n <= cap:
        raise _Unavailable(f"fi_flat_names: {n}")
    return [(grp[i], names[i].decode()) for i in range(n)]


def _check_tables(lib):
    """The library's ABI, layout and tables against lanes.iss_vec, lanes.readout,
    tools/tempo/isa.py and iss.py's dataclasses."""
    if lib.fi_abi() != ABI:
        raise _Unavailable(f"ABI {lib.fi_abi()} != {ABI}")
    if lib.fi_vlen() != R.VLEN:
        raise _Unavailable(f"layout mismatch: readout vector {lib.fi_vlen()} words, lanes/readout.py's {R.VLEN}")
    names = [lib.fi_layout_name(i) for i in range(len(_LAYOUT_NAMES) + 1)]
    if names[-1] is not None or [n.decode() for n in names[:-1]] != list(_LAYOUT_NAMES):
        raise _Unavailable("layout mismatch: fi_layout's names")
    if lib.fi_nmn() != NMN:
        raise _Unavailable(f"self-test: {lib.fi_nmn()} mnemonics, iss_vec.MNEMONICS has {NMN}")
    op, sub, f = ctypes.c_int32(), ctypes.c_int32(), ctypes.c_int32()
    for i, mn in enumerate(MNEMONICS):
        got = lib.fi_mnemonic(i, ctypes.byref(op), ctypes.byref(sub), ctypes.byref(f))
        if got is None or got.decode() != mn:
            raise _Unavailable(f"self-test: mnemonic {i} is {got!r}, iss_vec.MNEMONICS has {mn!r}")
        if i < len(isa.OPCODE_TABLE):
            d = isa.OPCODE_TABLE[i]
            want = (d.opcode, -1 if d.sub is None else d.sub, -1 if d.f_value is None else d.f_value)
            if (op.value, sub.value, f.value) != want:
                raise _Unavailable(f"self-test: {mn} is (opcode, sub, f) {(op.value, sub.value, f.value)}, "
                                   f"tools/tempo/isa.py's {want}")
    if lib.fi_mnemonic(NMN, None, None, None) is not None:
        raise _Unavailable("self-test: more mnemonics than iss_vec.MNEMONICS")
    dec = np.zeros(1024, np.uint8)
    lib.fi_decode_table(dec.ctypes.data)
    bad = np.flatnonzero(dec.astype(np.int64) != DECODE_TABLE)
    if bad.size:
        k = int(bad[0])
        raise _Unavailable(f"self-test: decode key {k:#05x} gives {MNEMONICS[dec[k]]}, iss_vec.DECODE_TABLE "
                           f"{MNEMONICS[DECODE_TABLE[k]]}")
    got = _lib_flat_names(lib)
    if got != _FLAT:
        i = next((i for i, (a, b) in enumerate(zip(got, _FLAT)) if a != b), min(len(got), len(_FLAT)))
        a = got[i] if i < len(got) else "end"
        b = _FLAT[i] if i < len(_FLAT) else "end"
        raise _Unavailable(f"self-test: the state's fields differ from iss.py's at entry {i}: {a} / {b}")


# the TIME the sweeps start their lanes at: run.calibrate_start gives align_start(0) on the generic
# netlist (tests/test_fastiss.py checks it), so a supply worker loads every lane with TIME 0 and
# slot_phase 0; the equivalence checks default to it (--time0 1 runs the other slot phase)
SWEEP_TIME0 = 0

# the load-time self-test's programs: (seed, len, threads, time0) of gen.py programs, and random images;
# against VecISS, both slot phases
_SELF_LOCKSTEP_GEN = ((7, 30, 2, 1), (183, 30, 1, 1), (12, 16, 2, 3), (8, 24, 1, 0))
_SELF_LOCKSTEP_RANDOM = ((101, 2), (202, 1))
_SELF_VEC = ((21, 30, 2, SWEEP_TIME0), (22, 30, 2, 1), (23, 30, 1, SWEEP_TIME0), (24, 20, 1, 1))


def _directed_cases(progs=None):
    """The directed reproducers of VERIFICATION.md section 8, findings 15-22 and 24-26
    (tools/tempo/tests/cosim_findings.py; progs: others of that form) at both slot phases,
    as lockstep cases: the gen.py programs above do not reach 15, 18, 16's transmit side
    (a mid-word bit-order change), 19-22, 24 (a unit used before its first SCFG), 25 (a
    CRCPOLY before a width change, a CRCFEED n outside 1..8) or 26 (f = 1 outside the
    defined pairs and SER, a non-zero rd on a unit op without a destination), a port missing
    any of them diverges on these (26 also on the random images)."""
    from tools.tempo import asm as tasm
    from tools.tempo.tests.cosim_findings import REPRODUCERS
    return [(tasm.assemble(src), [], t0, 1, 0, None) for _, src, _ in (progs or REPRODUCERS) for t0 in (0, 1)]


def _self_test(lib):
    """Per-cycle lockstep against iss.py's Machine (every state field, every cycle; the
    snapshot dicts as lanes.iss_vec compares them every 64 cycles and at the end) on gen.py
    programs, the directed programs of findings 15-22 and 24-26 and random images, a post window of
    2 and 0, a TIMEOUT; then readout vectors, status, cycles and coverage against VecISS."""
    _check_tables(lib)
    cases = [gen_case(s, n, th, t0) for s, n, th, t0 in _SELF_LOCKSTEP_GEN]
    r = lockstep(cases, post_cycles=2, max_cycles=16384, lib=lib, dict_every=64)
    if r["bad"]:
        raise _Unavailable(f"self-test: lockstep against iss.py: {r['diffs'][0]}")
    r = lockstep(_directed_cases(), post_cycles=2, max_cycles=4096, lib=lib, dict_every=64)
    if r["bad"]:
        raise _Unavailable(f"self-test: lockstep against iss.py (findings 15-22, 24-26): {r['diffs'][0]}")
    cases = [random_case(s, th) for s, th in _SELF_LOCKSTEP_RANDOM]
    r = lockstep(cases, post_cycles=0, max_cycles=400, lib=lib, dict_every=64)
    if r["bad"]:
        raise _Unavailable(f"self-test: lockstep against iss.py (random images): {r['diffs'][0]}")
    progs = []
    for s, n, th, t0 in _SELF_VEC:
        w, h2c, _, _, irq, sch = gen_case(s, n, th, t0)
        progs.append((s, w, h2c, irq, sch, th, t0))
    d = _vec_compare(lib, progs)
    if d:
        raise _Unavailable(f"self-test: against VecISS: {d}")


def _vec_compare(lib, progs):
    """progs [(seed, words, h2c, irq, sched, threads, time0)] on FastISS and VecISS side by
    side -> the first difference (str) or None."""
    n = len(progs)
    fast = FastISS(n, 2, 16384, _lib=lib)
    vec = V.VecISS(n, post_cycles=2, max_cycles=16384)
    for k, (_, w, h, irq, sch, th, t0) in enumerate(progs):
        fast.load(k, w, h, t0, th, irq, sch)
        vec.load(k, w, h, t0, th, irq, sch)
    for _ in range(200_000):
        fast.step(7)
        vec.step(7)
        if not np.array_equal(fast.state, vec.state):
            return f"lane states {fast.state.tolist()} / {vec.state.tolist()}"
        if not ((vec.state == RUN) | (vec.state == POST)).any():
            break
    if not np.array_equal(fast.cycles, vec.cycles):
        return f"cycles {fast.cycles.tolist()} / {vec.cycles.tolist()}"
    done = np.flatnonzero(vec.state == DONE)
    th = [progs[k][5] for k in done]
    a, b = fast.readout_vectors(done, th), vec.readout_vectors(done, th)
    if not np.array_equal(a, b):
        k = int(np.flatnonzero((a != b).any(axis=1))[0])
        return f"seed {progs[done[k]][0]}: readout vector fields {R.diff_fields(a[k], b[k])}"
    if not np.array_equal(fast.cov_retired, vec.cov_retired) or not np.array_equal(fast.cov_blocked,
                                                                                    vec.cov_blocked):
        i = next(i for i in range(NMN) if fast.cov_retired[2 * i:2 * i + 2].tolist()
                 != vec.cov_retired[2 * i:2 * i + 2].tolist() or fast.cov_blocked[i] != vec.cov_blocked[i])
        return (f"coverage of {MNEMONICS[i]}: retired {fast.cov_retired[2 * i:2 * i + 2].tolist()} / "
                f"{vec.cov_retired[2 * i:2 * i + 2].tolist()}, blocked {fast.cov_blocked[i]} / {vec.cov_blocked[i]}")
    return None


def _open(path):
    try:
        lib = ctypes.CDLL(str(path))
    except OSError as e:
        raise _Unavailable(f"cannot load {path}: {e}")
    try:
        _bind(lib)
    except AttributeError as e:
        raise _Unavailable(f"{path}: missing symbol: {e}")
    return lib


def load_library(path, self_test=True):
    """A fastiss library at path (another build of fastiss.c: a sanitizer build, a test
    variant), bound, its tables checked and (self_test) self-tested; raises
    cbuild.Unavailable. For FastISS(..., _lib=...)."""
    lib = _open(path)
    if self_test:
        _self_test(lib)
    else:
        _check_tables(lib)
    return lib


def _get():
    global _lib, _reason, _tried, _path
    if _tried:
        return _lib
    with _lock:
        if _tried:
            return _lib
        lib = None
        try:
            if os.environ.get("LANES_FASTISS", "1") == "0":
                raise _Unavailable("disabled by LANES_FASTISS=0", quiet=True)
            if not _ignore_reference:
                _check_reference()
            path = _build()
            lib = _open(path)
            _self_test(lib)
            _path = path
        except _Unavailable as e:
            lib = None
            _reason = str(e)
            if not e.quiet:
                print(f"lanes.fastiss: unavailable, the workers use VecISS: {e}", file=sys.stderr, flush=True)
        except Exception as e:           # anything unexpected: unavailable, never broken
            lib = None
            _reason = f"{type(e).__name__}: {e}"
            print(f"lanes.fastiss: unavailable, the workers use VecISS: {_reason}", file=sys.stderr, flush=True)
        _lib = lib
        _tried = True
    return _lib


def available():
    """True once fastiss.c is built, loaded and has passed its self-test."""
    return _get() is not None


def reason():
    """Why fastiss is unavailable (None when it is available)."""
    _get()
    return _reason


def library_path():
    """The loaded library's path (None when unavailable)."""
    _get()
    return _path


def _reset():
    """Forget the load (tests: to load again under another environment)."""
    global _lib, _reason, _tried, _path
    with _lock:
        _lib, _reason, _tried, _path = None, None, False, None


def _set_ignore_reference(on):
    global _ignore_reference
    if on and not _ignore_reference:
        _ignore_reference = True
        if _tried and _lib is None:
            _reset()


# --------------------------------------------------------------------------
# the engine
# --------------------------------------------------------------------------

def _int_in(v, what, lo, hi):
    try:
        v = operator.index(v)
    except TypeError:
        raise Unsupported(f"{what} {v!r} is not an int")
    if not lo <= v <= hi:
        raise Unsupported(f"{what} {v} outside {lo}..{hi}")
    return v


class FastISS:
    """VecISS's interface on fastiss.c: L lanes, each a Machine started by load() and
    advanced by step(n) through the harness state machine (IDLE, RUN, POST, DONE,
    TIMEOUT as in lanes.iss_vec). state (int8) and cycles (int64) are writable views
    of the C state, as VecISS's arrays are (the worker writes state[lane] = IDLE);
    cov_retired / cov_blocked the coverage counters (writable, never reset by the
    engine); threads_used, time0, run_cycles, post_count read-only per-lane views.
    Raises Unsupported for what it does not run (keep_events, sizes out of range,
    fastiss unavailable): the caller uses VecISS for the whole run."""

    engine = "fastiss"

    def __init__(self, L, post_cycles=2, max_cycles=300_000, keep_events=False, _lib=None):
        if keep_events:
            raise Unsupported("keep_events (the per-lane pad-edge lists) is VecISS's")
        lib = _lib if _lib is not None else _get()
        if lib is None:
            raise Unsupported(f"fastiss unavailable: {_reason}")
        self._lib = lib
        self.L = _int_in(L, "L", 1, MAX_LANES)
        self.post_cycles = _int_in(post_cycles, "post_cycles", 0, 1 << 31)
        self.max_cycles = _int_in(max_cycles, "max_cycles", 0, 1 << 40)
        self.keep_events = False
        self.events = None
        lay = self._lay = _layout(lib, self.L)
        size = self._size = lay["size"]
        self._buf = np.zeros(size + 64, np.uint8)
        off = (-self._buf.ctypes.data) % 64
        mem = self._state_mem = self._buf[off:off + size]
        self._p = mem.ctypes.data
        rc = lib.fi_init(self._p, size, self.L, self.post_cycles, self.max_cycles)
        if rc != 0:
            raise RuntimeError(f"fastiss: fi_init failed ({_ERRORS.get(rc, rc)})")
        L_, ls, lanes = self.L, lay["lane_size"], lay["off_lanes"]
        self.state = np.ndarray((L_,), np.int8, mem, lay["off_state"])
        self.cycles = np.ndarray((L_,), np.int64, mem, lay["off_cycles"])
        self.cov_retired = np.ndarray((2 * NMN,), np.int64, mem, lay["hdr.cov_retired"])
        self.cov_blocked = np.ndarray((NMN,), np.int64, mem, lay["hdr.cov_blocked"])

        def lane_view(key):
            v = np.ndarray((L_,), np.int64, mem, lanes + lay[key], (ls,))
            v.flags.writeable = False
            return v
        self.threads_used = lane_view("lane.threads_used")
        self.time0 = lane_view("lane.time0")
        self.run_cycles = lane_view("lane.run_cycles")
        self.post_count = lane_view("lane.post_count")
        self.time = lane_view("lane.time")
        self._lanes_off = lanes
        self._lane_size = ls
        self._sched_addr = np.zeros(L_, np.uint64)          # the schedule of each lane: its address ...
        self._sched_keep = [None] * L_                      # ... and the array, kept alive while loaded
        self._flat_buf = np.zeros(_NFLAT, np.int64)

    # ---- loading

    def load(self, lane, words, h2c, time0, threads, irq_mask, schedule=None):
        """Reset lane `lane` to the power-on Machine() state and start it exactly as
        cosim.common.iss_machine does (VecISS.load). schedule: None, packed uint32 events
        (lanes.stim.schedule_packed), another integer array of them, or (t, pin, level)
        triples; it is copied at load, so a lane already loaded does not see later changes to
        the array (VecISS caches a row per array object: to match it, pass a new array for each
        load, as the workers do); events past TIME (time0 & M32) + max_cycles are dropped, as
        VecISS drops them. A load that fails, anywhere, leaves the lane IDLE."""
        lane = operator.index(lane)
        if not -self.L <= lane < self.L:
            raise IndexError(f"lane {lane} out of range for {self.L} lanes")
        lane %= self.L
        # While the lane is reloaded it has no schedule address and is IDLE, so an exception
        # anywhere below (bad arguments, or a KeyboardInterrupt raised as fi_load returns) leaves
        # a lane that fi_step does not step or refuses ("bad schedule"), never one still running
        # its old program or reading events from an array that is freed or shorter than its count.
        self._sched_addr[lane] = 0
        self.state[lane] = IDLE
        if isinstance(words, np.ndarray) and words.dtype == np.uint32 and words.ndim == 1 and \
                words.flags.c_contiguous and words.flags.aligned:
            w = words
        else:
            w = np.ascontiguousarray(np.asarray(words, dtype=np.int64) & M32, dtype=np.uint32)
        assert len(h2c) <= 4, "H2C pre-load exceeds the FIFO depth"
        h = np.array([operator.index(x) & M32 for x in h2c], dtype=np.uint32)
        time0 = operator.index(time0)
        threads = operator.index(threads)
        if not (-(1 << 63) <= time0 < (1 << 63) and -(1 << 63) <= threads < (1 << 63)):
            raise OverflowError("time0 / threads outside int64")
        irq = operator.index(irq_mask) & 0x3FF
        fmt, n, arr = self._schedule(schedule, time0)
        addr = 0 if arr is None else arr.ctypes.data
        old = self._sched_keep[lane]            # alive until the lane no longer points at it
        rc = self._lib.fi_load(self._p, self._size, lane, w.ctypes.data, w.size, h.ctypes.data, h.size, time0,
                               threads, irq, fmt, n)
        if rc != 0:
            raise RuntimeError(f"fastiss: fi_load failed ({_ERRORS.get(rc, rc)})")
        self._sched_keep[lane] = arr
        self._sched_addr[lane] = addr
        del old

    def _schedule(self, schedule, time0):
        """(format, events, array) of a schedule, as fi_load and fi_step take it."""
        if schedule is None:
            return SCHED_NONE, 0, None
        horizon = (time0 & M32) + self.max_cycles
        if isinstance(schedule, np.ndarray):
            if schedule.dtype == np.uint32 and schedule.ndim == 1:
                return SCHED_PACKED, schedule.size, schedule.copy()   # contiguous, aligned; horizon in C
            # any other array: VecISS's conversion (t << 4 | (pin - 19) << 1 | level, as int64)
            e = schedule.astype(np.int64).reshape(-1)
            t = e >> 4
            keep = t <= horizon
            rows = (np.maximum(t[keep], 0) << 8) | ((e[keep] & 15) + (19 << 1))
        else:
            # a negative t is due at the first cycle, as t = 0 is (TIME >= 0)
            rows = np.array([(max(t, 0) << 8) | ((p & 0x1F) << 1) | (1 if v else 0)
                             for (t, p, v) in schedule if t <= horizon], dtype=np.int64)
        rows = np.ascontiguousarray(rows, dtype=np.int64)
        return SCHED_ROWS, rows.size, rows

    # ---- stepping

    def _step(self, n):
        r = self._lib.fi_step(self._p, self._size, self._sched_addr.ctypes.data, self.L, n)
        if r < 0:
            raise RuntimeError(f"fastiss: fi_step failed ({_ERRORS.get(r, r)})")
        return r

    def step(self, n=1):
        """n cycles of every RUN / POST lane (VecISS.step). n is clamped to 2**63 - 1 (fi_step
        takes an int64, and ctypes would wrap a larger one silently): VecISS's step(n) of
        such an n runs every lane to DONE or TIMEOUT, which max_cycles <= 2**40 bounds."""
        n = min(operator.index(n), (1 << 63) - 1)
        if n > 0:
            self._step(n)

    def run_until_done(self):
        while ((self.state == RUN) | (self.state == POST)).any():
            self._step(1 << 16)

    # ---- read-out

    def readout_vectors(self, lanes, threads):
        """[len(lanes), readout.VLEN] uint32: row k is exactly readout.to_vector(
        self.result(lanes[k]), threads[k]) (threads: an int or one per lane; None: not
        checked); ValueError when threads do not match the lanes' loaded thread counts."""
        lanes = np.asarray(lanes, dtype=np.int64).reshape(-1)
        if lanes.size and (lanes.min() < -self.L or lanes.max() >= self.L):
            raise IndexError(f"lanes out of range for {self.L} lanes")
        lanes = np.ascontiguousarray(lanes % self.L)
        n = lanes.size
        two = self.threads_used[lanes] == 2
        if threads is not None and not np.array_equal(np.broadcast_to(np.asarray(threads) == 2, (n,)), two):
            raise ValueError("readout_vectors: threads do not match the lanes' loaded thread counts")
        out = np.zeros((n, R.VLEN), dtype=np.uint32)
        if n:
            rc = self._lib.fi_readout(self._p, self._size, lanes.ctypes.data, n, out.ctypes.data)
            if rc != 0:
                raise RuntimeError(f"fastiss: fi_readout failed ({_ERRORS.get(rc, rc)})")
        return out

    def _lane(self, lane):
        lane = operator.index(lane)
        if not -self.L <= lane < self.L:
            raise IndexError(f"lane {lane} out of range for {self.L} lanes")
        return lane % self.L

    def flat(self, lane):
        """The lane's flat state (flat_names() order) as a list of ints."""
        lane = self._lane(lane)
        n = self._lib.fi_flat(self._p, self._size, lane, self._flat_buf.ctypes.data, _NFLAT)
        if n != _NFLAT:
            raise RuntimeError(f"fastiss: fi_flat failed ({_ERRORS.get(n, n)})")
        return self._flat_buf.tolist()

    def memory(self, lane):
        """The lane's 1024 memory words (a read-only uint32 view)."""
        lane = self._lane(lane)
        v = np.ndarray((1024,), np.uint32, self._state_mem, self._lanes_off + lane * self._lane_size
                       + self._lay["lane.mem"])
        v.flags.writeable = False
        return v

    def snapshot(self, lane):
        """VecISS.snapshot(lane): lanes.iss_vec.machine_snapshot's dict of the lane."""
        return flat_to_snapshot(self.flat(lane), self.memory(lane).tolist())

    def result(self, lane):
        """VecISS.result(lane) (cosim.common.iss_state with the pad edges hashed)."""
        lane = self._lane(lane)
        s = self.snapshot(lane)
        t0, t1 = s["threads"]
        st = {"regs": list(t0["regs"][1:]), "pout": s["pout"], "pincfg": ((s["od"] & 0xFF) << 8) | (s["dir"] & 0xFF),
              "haltcode": t0["haltcode"], "data": list(s["memory"][R.DATA_WORD0:R.DATA_WORD0 + 256])}
        if int(self.threads_used[lane]) == 2:
            st["regs1"] = list(t1["regs"][1:])
            st["haltcode1"] = t1["haltcode"]
        st["pin_hash"] = s["pin_hash"]
        st["pin_count"] = s["pin_count"]
        st["c2h"] = list(s["c2h"])
        v = self.readout_vectors([lane], None)[0]
        st["status"] = int(v[R.O_STATUS])
        st["flags"] = s["host_flags"] & 0xFF
        return st


def flat_to_snapshot(v, memory):
    """A flat state (flat_names() order) and the memory words -> machine_snapshot's dict."""
    g = [{}, {"tid": 0}, {"tid": 1}, {"idx": 0}, {"idx": 1}]
    for (grp, name), x in zip(_FLAT, v):
        g[grp][name] = x
    lane = g[0]
    for th in g[1:3]:
        th["regs"] = tuple(th.pop(f"regs#{i}") for i in range(8))
        n = th.pop("toq#n")
        q = [tuple(th.pop(f"toq#{j}.{k}") for k in _TOQ_KEYS) for j in range(2)]
        th["toq"] = tuple(q[:n])
        valid = th.pop("w_cfg#v")
        cfg = tuple(th.pop(f"w_cfg#{k}") for k in ("en", "pin", "cond"))
        th["w_cfg"] = cfg if valid else None
    for s in g[3:]:
        for p in _SER_PEND:
            valid, val = s.pop(p + "#v"), s.pop(p + "#val")
            s[p] = val if valid else None
    fifo = {}
    for q in ("c2h", "h2c"):
        n = lane.pop(q + "#n")
        fifo[q] = tuple(lane.pop(f"{q}#{i}") for i in range(4))[:n]
    ext, pd = lane.pop("ext_drive"), lane.pop("prev_drive")
    h = lane.pop("pin_hash#lo") | (lane.pop("pin_hash#hi") << 32)
    return {
        "time": lane["time"], "slot_phase": lane["slot_phase"], "memory": tuple(memory),
        "threads": (g[1], g[2]), "ser": (g[3], g[4]),
        "pout": lane["pout"], "dir": lane["dir"], "od": lane["od"],
        "ext_drive": tuple((ext >> i) & 1 for i in range(24)),
        "sync0": lane["sync0"], "sync1": lane["sync1"], "pins_tick": lane["pins_tick"],
        "pins_prev": lane["pins_prev"], "prev_drive": tuple((pd >> i) & 1 for i in range(24)),
        "pin_log_len": lane["pin_log_len"], "pin_hash": h, "pin_count": lane["pin_count"],
        "illegal": lane["illegal"], "c2h": fifo["c2h"], "h2c": fifo["h2c"], "signals": lane["signals"],
        "host_flags": lane["host_flags"], "irq_mask": lane["irq_mask"], "scratch": lane["scratch"],
        "h2c_ovf": lane["h2c_ovf"],
    }


def make_iss(L, post_cycles=2, max_cycles=300_000, keep_events=False):
    """The worker's ISS: a FastISS when fastiss is available and runs this
    configuration, else a lanes.iss_vec.VecISS (for the whole run; the engines are
    never mixed)."""
    try:
        return FastISS(L, post_cycles, max_cycles, keep_events)
    except Unsupported:
        return V.VecISS(L, post_cycles=post_cycles, max_cycles=max_cycles, keep_events=keep_events)


def engine_name(iss):
    """"fastiss" or "VecISS"."""
    return getattr(iss, "engine", "VecISS")


# --------------------------------------------------------------------------
# the scalar side of the lockstep: a Machine's flat state, in flat_names() order
# --------------------------------------------------------------------------

_TH_GET = operator.attrgetter(*_TH_NAMES)
_SER_GET = operator.attrgetter(*_SER_NAMES)
_W24 = [1 << i for i in range(24)]
_PAD = frozenset(V.PAD_PINS)


def _word(bits):
    return sum(map(operator.mul, bits, _W24))


def machine_flat(m, hc):
    """The Machine's flat state (flat_names() order). hc: [pin_log entries hashed, hash,
    count], the pad-edge hash kept up incrementally (machine_pin_hash's value)."""
    log = m.pin_log
    n = len(log)
    if n > hc[0]:
        t0 = getattr(m, "time0", 0)
        h, c = hc[1], hc[2]
        for t, p, v in log[hc[0]:n]:
            if p in _PAD and t > t0:
                h = E.fold(h, t, p, v)
                c += 1
        hc[0], hc[1], hc[2] = n, h, c
    h = hc[1]
    v = [m.time, m.slot_phase, m.pout, m.dir, m.od, _word(m._ext_drive), m._sync0, m._sync1, m._pins_tick,
         m._pins_prev, _word(m._prev_drive), n, h & M32, h >> 32, hc[2], m.illegal, m.signals, m.host_flags,
         m.irq_mask, m.scratch, m._h2c_ovf]
    for q in (m.c2h, m.h2c):
        v.append(len(q))
        v.extend(q)
        v.extend((0,) * (4 - len(q)))
    for t in m.threads:
        v.extend(_TH_GET(t))
        v.extend(t.regs)
        v.append(len(t.toq))
        for e in t.toq:
            v.extend(e)
        v.extend((0,) * (4 * (2 - len(t.toq))))
        c = t.w_cfg
        v.extend((0, 0, 0, 0) if c is None else (1,) + tuple(c))
    for s in m.ser:
        v.extend(_SER_GET(s))
        for p in (s.pend_cfg, s.pend_period, s.pend_start):
            v.extend((0, 0) if p is None else (1, p))
    return v


_LITTLE = sys.byteorder == "little"


def _mem_bytes(words):
    """uint32 words as iss.py's little-endian bytes."""
    return words.tobytes() if _LITTLE else words.astype("<u4").tobytes()


# --------------------------------------------------------------------------
# programs: gen.py's, and random images
# --------------------------------------------------------------------------

HORIZON = 16384


def _program(seed, length, threads, h2c_words=3):
    """(words as uint32, h2c) of make_program(seed, length, ALL_OPS, h2c_words, threads, stim=True):
    lanes.fastgen's when it is available (verified identical), else cosim.common's."""
    from cosim.common import ALL_OPS, make_program
    try:
        from . import fastgen
        if fastgen.available():
            _, w, h2c, _, _ = fastgen.make_program(seed, length, ALL_OPS, h2c_words, threads, True, array=True)
            return w, list(h2c)
    except Exception:           # noqa: BLE001  (fastgen declined, or raised make_program's assertion)
        pass
    _, w, h2c, _ = make_program(seed, length, set(ALL_OPS), h2c_words, threads, True)
    return np.asarray(w, dtype=np.uint32), list(h2c)


def gen_case(seed, length=60, threads=2, time0=1, horizon=HORIZON, h2c_words=3):
    """A harness program: (words, h2c, time0, threads, irq_mask, packed schedule), as a
    supply worker builds it."""
    from cosim.common import irq_mask_for, MAX_CYCLES
    from . import stim
    w, h2c = _program(seed, length, threads, h2c_words)
    return w, h2c, time0, threads, irq_mask_for(seed), stim.schedule_packed(seed, MAX_CYCLES, keep=horizon)


_UNIT_OPS = (0x1D, 0x1E, 0x1F) + tuple(range(0x34, 0x40))
_TIME0S = (0, 1, 1, 2, 3, 5, 7, 30, 1 << 16, (1 << 31) - 40, (1 << 31) + 3, (1 << 32) - 60, (1 << 32) + 1,
           -1, -7, (1 << 40) + 5)


def _enc(op, rd=0, rs=0, rt=0, f=0, imm=0):
    return ((op & 0x3F) << 26) | ((rd & 7) << 23) | ((rs & 7) << 20) | ((rt & 7) << 17) | ((f & 1) << 16) | \
        (imm & 0xFFFF)


def _li(r, rd, value):
    """lui + ori of a 32-bit value into rd."""
    return [_enc(0x17, rd, imm=value >> 16), _enc(0x12, rd, rd, imm=value & 0xFFFF)]


def _ser_template(r):
    """A plausible serializer setup: SCFG / SPER / SSTART near the current TIME, then SOUT / SIN."""
    u = r.getrandbits(1)
    pins = lambda: r.choice((r.randrange(16), r.randrange(32)))      # noqa: E731
    cfg = (pins() | (r.randrange(24) << 5) | (pins() << 10) | (r.getrandbits(1) << 15) | (r.getrandbits(1) << 16)
           | (int(r.random() < 0.3) << 17) | (int(r.random() < 0.4) << 18) | (r.getrandbits(1) << 19)
           | (r.getrandbits(1) << 20) | (r.getrandbits(1) << 21) | (r.randrange(4) << 22) | (r.getrandbits(1) << 24)
           | (r.getrandbits(1) << 25))
    period = r.choice((0, 256, 512, 768, 1024 + r.randrange(256), r.randrange(1 << 13), r.getrandbits(32)))
    rd = r.randrange(1, 8)
    out = _li(r, rd, cfg) + [_enc(0x1D, rs=rd, rt=0, f=u)]
    out += _li(r, rd, period) + [_enc(0x1D, rs=rd, rt=1, f=u)]
    out += [_enc(0x3B, rd), _enc(0x10, rd, rd, imm=r.choice((0, 1, 2, 5, -3, 40, 0x7FFF)) & 0xFFFF),
            _enc(0x1D, rs=rd, rt=2, f=u)]
    for _ in range(r.randrange(4)):            # SOUT, SSTAT, now and then SIN (which can wait for good)
        out += [_enc(0x1D, rd=r.randrange(8), rs=r.randrange(8), rt=r.choice((3, 3, 3, 3, 5, 5, 5, 5, 4)), f=u,
                     imm=r.getrandbits(16))]
    return out


def _timed_template(r):
    """Timed outputs of both threads on overlapping pins, near the current TIME."""
    rd, rt = r.randrange(1, 8), r.randrange(1, 8)
    return [_enc(0x3B, rt), _enc(0x10, rt, rt, imm=r.choice((1, 2, 3, 4, -2)) & 0xFFFF),
            _enc(0x10, rd, 0, imm=r.getrandbits(16)),
            _enc(0x37 + r.randrange(3), rs=rd, rt=rt, f=r.getrandbits(1), imm=r.getrandbits(16))]


def _near_time_template(r):
    """A blocking op whose time operand is near the current TIME (WAITT, INT, WAITE's and
    WAITP's timeout), so that it completes, times out or catches an event."""
    rt, rd = r.randrange(1, 8), r.randrange(8)
    d = r.choice((-3, -1, 0, 1, 2, 3, 5, 9, 17, 40, 120))
    pin, cond = r.choice((r.randrange(8), 16 + r.randrange(8), r.randrange(32))), r.randrange(4)
    op = r.choice(("waitt", "int", "waite", "waitp", "watch_waite"))
    out = [_enc(0x3B, rt), _enc(0x10, rt, rt, imm=d & 0xFFFF)]
    if op == "waitt":
        out.append(_enc(0x3C, rs=rt, imm=r.choice((0, 1, 4, -2)) & 0xFFFF))
    elif op == "int":
        out.append(_enc(0x35, rd, rt))
    elif op == "waite":
        out.append(_enc(0x3E, rd, r.choice((rt, rt, 0))))
    elif op == "waitp":
        out.append(_enc(0x3F, rd, rt, imm=pin | (cond << 5)))
    else:
        out += [_enc(0x3D, imm=pin | (cond << 5) | (r.getrandbits(1) << 7)), _enc(0x3E, rd, rt)]
    return out


# unit ops that complete in one turn: (opcode, sub or None); SER subs 0-2, 5, 6, CRC 0-4, SYS
# PUSHNB / POPNB / SIGSET / SIGCLR / IRQ / RDSTAT(C), tio INP / OUTP(B) / SETP / CLRP / PINCFG /
# RDTIME / WATCH
_SAFE_UNIT = ([(0x1D, k) for k in (0, 1, 2, 5, 6)] + [(0x1E, k) for k in range(5)]
              + [(0x1F, k) for k in (0, 1, 2, 3, 5, 6)] + [(op, None) for op in (0x34, 0x36, 0x38, 0x39, 0x3A,
                                                                              0x3B, 0x3D)])
_SAFE_F1 = {(0x1F, 0), (0x1F, 1), (0x1F, 6), (0x36, None), (0x1D, 0), (0x1D, 1), (0x1D, 2), (0x1D, 5), (0x1D, 6)}


def random_image(r):
    """1024 random words: raw random words and unit ops with random fields (every
    encoding, the undefined ones too), unit ops that complete, register setup,
    templates (serializer setups, timed outputs, waits near the current TIME), memory
    ops, branches and HALTs; the ops that can block for good (SIN, SOUT, POP, PUSH,
    WAITSIG) are rare, so a program runs for a while."""
    w = []
    while len(w) < 1024:
        k = r.random()
        if k < 0.18:
            w.append(r.getrandbits(32))
        elif k < 0.26:
            w.append((r.getrandbits(26)) | (r.choice(_UNIT_OPS) << 26))
        elif k < 0.42:
            op, sub = r.choice(_SAFE_UNIT)
            f = r.getrandbits(1) if (op, sub) in _SAFE_F1 else 0
            w.append(_enc(op, r.randrange(8), r.randrange(8), r.randrange(8) if sub is None else sub, f,
                          r.getrandbits(16)))
        elif k < 0.54:
            w.append(_enc(r.choice((0x10, 0x12, 0x17)), r.randrange(8), r.randrange(8),
                          imm=r.choice((r.getrandbits(4), r.getrandbits(16), r.getrandbits(8) << 8))))
        elif k < 0.61:
            w.extend(_ser_template(r))
        elif k < 0.65:
            w.extend(_timed_template(r))
        elif k < 0.71:
            w.extend(_near_time_template(r))
        elif k < 0.72:
            op, sub = r.choice(((0x1D, 3), (0x1D, 4), (0x1F, 0), (0x1F, 1), (0x1F, 4)))
            w.append(_enc(op, r.randrange(8), r.randrange(8), sub, r.getrandbits(1), r.getrandbits(16)))
        elif k < 0.79:
            w.append(_enc(r.randrange(0x30, 0x34), r.randrange(8), r.randrange(8), r.randrange(8),
                          imm=r.getrandbits(12)))
        elif k < 0.795:
            w.append(_enc(0x2E, imm=r.getrandbits(8)))
        elif k < 0.91:
            w.append(_enc(r.choice(range(0, 0x1B)), r.randrange(8), r.randrange(8), r.randrange(8),
                          imm=r.getrandbits(16)))
        else:
            w.append(_enc(r.randrange(0x20, 0x2E), r.randrange(8), r.randrange(8), r.randrange(8),
                          r.getrandbits(1), imm=r.choice((r.randrange(-6, 6), r.getrandbits(16))) & 0xFFFF))
    return w[:1024]


def random_schedule(r, start, horizon):
    """(t, pin, level) events on the input pads 0..7 and 16..23 from about TIME start to
    a little past horizon, TIME-sorted (the pins the stimulus drives, and the uio pads'
    external drivers); the first few are due before the first cycle."""
    out = []
    t = max(0, start - r.randrange(0, 20))
    pins = list(range(8)) + list(range(16, 24))
    while t <= horizon + 8:
        out.append((t, r.choice(pins), r.getrandbits(1)))
        t += r.choice((0, 1, 1, 2, 3, 5, 8, 13, 40))
    return out


def random_case(seed, threads=2, max_cycles=3000):
    """A random image with its configuration: (words, h2c, time0, threads, irq_mask,
    schedule): H2C 0..4 words, a random IRQ mask, time0 from a spread of values (TIME
    near 2**31 and 2**32, negative), a packed harness schedule or random pad events."""
    from . import stim
    from cosim.common import MAX_CYCLES
    r = random.Random(0xF1_55 ^ (seed * 0x9E3779B1))
    words = random_image(r)
    h2c = [r.getrandbits(32) for _ in range(r.randint(0, 4))]
    irq = r.getrandbits(10)
    time0 = r.choice(_TIME0S)
    if r.random() < 0.5:
        sched = stim.schedule_packed(seed, MAX_CYCLES, keep=max_cycles + 64)
    else:
        sched = random_schedule(r, time0 & M32, (time0 & M32) + max_cycles)
    return np.asarray(words, dtype=np.uint32), h2c, time0, threads, irq, sched


def random_config(seed):
    """(post_cycles, max_cycles) of a random lockstep task."""
    r = random.Random(0x5EED_F1 ^ seed)
    return r.choice((0, 1, 2, 2, 3, 5)), r.choice((300, 800, 1500, 3000, 3000, 16384))


# --------------------------------------------------------------------------
# lockstep against iss.py's Machine
# --------------------------------------------------------------------------

def _as_list(sched):
    if sched is None:
        return None
    if isinstance(sched, np.ndarray):
        e = sched.astype(np.int64)
        return list(zip((e >> 4).tolist(), (((e & 15) >> 1) + 19).tolist(), (e & 1).tolist()))
    return list(sched)


def harness_events(sched, time0, max_cycles):
    """The (t, pin, level) events the lane harness keeps of a schedule for a lane started
    at time0: those past TIME (time0 & M32) + max_cycles are dropped, as VecISS drops them
    when it attaches the schedule (and fastiss.c skips them). For a TIME-sorted schedule
    (every real one: stim.schedule_packed, make_schedule) the reference driver,
    cosim.stimulus.iss_run_schedule, applies exactly these: it stops at max_cycles before
    any dropped event is due. For an unsorted one it stops applying events at the first
    one not yet due, a dropped one included, while the harness goes on to the later ones."""
    ev = _as_list(sched)
    if ev is None:
        return None
    horizon = (time0 & M32) + max_cycles
    return [e for e in ev if e[0] <= horizon]


def lockstep(cases, post_cycles=2, max_cycles=16384, every=1, lib=None, snapshots="flat", max_diffs=5,
             labels=None, dict_every=0):
    """Every case (words, h2c, time0, threads, irq_mask, schedule) in its own lane of one
    FastISS and on its own cosim.common.iss_machine, stepped together a cycle at a time
    (the Machine driven by iss_lockstep.ScalarLane: iss_run_schedule then run(post), on
    the events the harness keeps of the schedule, harness_events); the snapshot dicts
    are compared at load, then after every cycle (every `every` cycles and at the end) the
    lane state and the whole state: the flat state and memory ("flat"), or VecISS's snapshot dict
    against machine_snapshot ("dict"; with "flat", also every dict_every cycles when
    set). At the end the snapshot dicts, result() against iss_state (hashed) and the
    readout vector against readout.to_vector are compared too.
    -> {"bad", "checks", "lane_cycles", "diffs", "cov_retired", "cov_blocked"}."""
    from cosim.common import iss_machine, iss_state
    from .iss_lockstep import ScalarLane, hashed_state
    n = len(cases)
    labels = labels or list(range(n))
    fast = FastISS(n, post_cycles, max_cycles, _lib=lib)
    lanes, hcs = [], []
    for k, (w, h2c, t0, th, irq, sch) in enumerate(cases):
        fast.load(k, w, h2c, t0, th, irq, sch)
        m = iss_machine([int(x) for x in w], list(h2c), t0, th, irq)
        lanes.append(ScalarLane(m, harness_events(sch, t0, max_cycles), post_cycles, max_cycles))
        hcs.append([0, 0, 0])
    bad, checks, diffs = 0, 0, []

    def diverged(k, what):
        nonlocal bad
        bad += 1
        if len(diffs) < max_diffs:
            diffs.append(f"case {labels[k]}: {what}")

    live = []
    for k, sl in enumerate(lanes):      # the start state: pins_prev and pins_tick as loaded are never read
        a, b = fast.snapshot(k), V.machine_snapshot(sl.m)
        if a != b:
            d = V.diff_snapshots(a, b)
            diverged(k, "at load: " + "; ".join(f"{p}: {x} / {y}" for p, x, y in d[:6]))
        else:
            live.append(k)
    cyc = 0
    while live:
        fast.step(1)
        cyc += 1
        still = []
        for k in live:
            sl = lanes[k]
            sl.tick()
            m = sl.m
            st = int(fast.state[k])
            if st != sl.state:
                diverged(k, f"cycle {cyc}: lane state {st} / {sl.state}")
                continue
            fin = sl.state in (DONE, TIMEOUT)
            if fin or cyc % every == 0:
                checks += 1
                if snapshots == "dict" or (dict_every and cyc % dict_every == 0):
                    same = fast.snapshot(k) == V.machine_snapshot(m)
                else:
                    same = (fast.flat(k) == machine_flat(m, hcs[k])
                            and _mem_bytes(fast.memory(k)) == bytes(m.mem))
                if not same:
                    d = V.diff_snapshots(fast.snapshot(k), V.machine_snapshot(m))
                    diverged(k, f"cycle {cyc} (TIME {m.time}): " + "; ".join(f"{p}: {a} / {b}" for p, a, b in d[:6]))
                    continue
            if not fin:
                still.append(k)
                continue
            a, b = fast.snapshot(k), V.machine_snapshot(m)
            if a != b:
                d = V.diff_snapshots(a, b)
                diverged(k, "final snapshot: " + "; ".join(f"{p}: {x} / {y}" for p, x, y in d[:6]))
                continue
            if sl.state == DONE:
                th = cases[k][3]
                rv = fast.result(k)
                vec = fast.readout_vectors([k], [th])[0]
                rs = hashed_state(iss_state(m))
                if rv != rs:
                    d = V.diff_snapshots(rv, rs)
                    diverged(k, "result: " + "; ".join(f"{p}: {x} / {y}" for p, x, y in d[:6]))
                elif th in (1, 2) and not np.array_equal(vec, R.to_vector(rs, th)):
                    diverged(k, f"readout vector fields {R.diff_fields(vec, R.to_vector(rs, th))}")
        live = still
    return {"bad": bad, "checks": checks, "lane_cycles": int(fast.cycles.sum()), "diffs": diffs,
            "cov_retired": fast.cov_retired.copy(), "cov_blocked": fast.cov_blocked.copy()}


# --------------------------------------------------------------------------
# harness equivalence against VecISS (the worker's loop, both engines)
# --------------------------------------------------------------------------

def drive(iss, progs, threads, time0=SWEEP_TIME0, step=16):
    """pipeline.worker's ISS loop without the program building: progs [(seed, words, h2c,
    irq_mask, packed schedule)] loaded into free lanes, step(step), finished lanes read
    out -> ({seed: (status, cycles, vector bytes or None)}, seconds in step)."""
    L = iss.L
    free = list(range(L))[::-1]
    job = [None] * L
    todo = list(range(len(progs)))[::-1]
    res = {}
    busy = 0
    t_step = 0.0
    while todo or busy:
        while free and todo:
            k = todo.pop()
            s, w, h2c, irq, sch = progs[k]
            lane = free.pop()
            iss.load(lane, w, h2c, time0, threads, irq, sch)
            job[lane] = k
            busy += 1
        t0 = time.perf_counter()
        iss.step(step)
        t_step += time.perf_counter() - t0
        st = iss.state
        fin = [lane for lane in np.flatnonzero((st == DONE) | (st == TIMEOUT)).tolist() if job[lane] is not None]
        done = [lane for lane in fin if st[lane] == DONE]
        vecs = dict(zip(done, iss.readout_vectors(done, [threads] * len(done)))) if done else {}
        for lane in fin:
            k = job[lane]
            v = vecs.get(lane)
            res[progs[k][0]] = ("done" if v is not None else "timeout", int(iss.cycles[lane]),
                                None if v is None else v.tobytes())
            job[lane] = None
            st[lane] = IDLE
            free.append(lane)
            busy -= 1
    return res, t_step


def build_progs(seeds, length=60, h2c_words=3, threads=2, horizon=HORIZON):
    """[(seed, words, h2c, irq_mask, packed schedule)] as the workers build them (programs
    make_program's layout checks reject are left out)."""
    from cosim.common import irq_mask_for, MAX_CYCLES
    from . import stim
    out = []
    for s in seeds:
        try:
            w, h2c = _program(s, length, threads, h2c_words)
        except AssertionError:
            continue
        out.append((s, w, h2c, irq_mask_for(s), stim.schedule_packed(s, MAX_CYCLES, keep=horizon)))
    return out


def harness_compare(seeds, threads=2, length=60, h2c_words=3, horizon=HORIZON, time0=SWEEP_TIME0,
                    fast_lanes=1024, vec_lanes=8192, fast_step=16, vec_step=16, lib=None, max_diffs=5):
    """The worker's loop on VecISS and on FastISS over the same programs: per seed the
    status, cycles and readout vector, and the coverage totals -> {"n", "diff", "diffs",
    "cov_equal", "vec_s", "fast_s", "cycles", "timeouts", "cov_retired", "cov_blocked"}."""
    progs = build_progs(seeds, length, h2c_words, threads, horizon)
    vec = V.VecISS(min(vec_lanes, max(1, len(progs))), post_cycles=2, max_cycles=horizon)
    fast = FastISS(min(fast_lanes, max(1, len(progs))), 2, horizon, _lib=lib)
    a, vec_s = drive(vec, progs, threads, time0, vec_step)
    b, fast_s = drive(fast, progs, threads, time0, fast_step)
    diffs, nd = [], 0
    for s, _, _, _, _ in progs:
        if a[s] != b[s]:
            nd += 1
            if len(diffs) < max_diffs:
                x, y = a[s], b[s]
                what = []
                if x[0] != y[0]:
                    what.append(f"status {x[0]} / {y[0]}")
                if x[1] != y[1]:
                    what.append(f"cycles {x[1]} / {y[1]}")
                if x[2] != y[2]:
                    what.append("vector " + (str(R.diff_fields(np.frombuffer(x[2], np.uint32), np.frombuffer(
                        y[2], np.uint32))) if x[2] and y[2] else "missing"))
                diffs.append(f"seed {s}: VecISS / fastiss: " + ", ".join(what))
    cov_equal = (np.array_equal(vec.cov_retired, fast.cov_retired)
                 and np.array_equal(vec.cov_blocked, fast.cov_blocked))
    return {"n": len(progs), "diff": nd, "diffs": diffs, "cov_equal": cov_equal, "vec_s": vec_s, "fast_s": fast_s,
            "cycles": sum(v[1] for v in b.values()), "timeouts": sum(v[0] == "timeout" for v in b.values()),
            "cov_retired": fast.cov_retired.copy(), "cov_blocked": fast.cov_blocked.copy()}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_seeds(s):
    """"1-100,200,5+3,-7..-5" -> seeds: A-B (non-negative, inclusive), A..B (any signs,
    inclusive), A+N (N seeds from A), or A."""
    from .fastgen import parse_seeds as p
    return p(s)


_LIB_PATH = None      # --lib: the checks load this build instead of the cached one
_LIB_LOADED = {}


def _worker_lib():
    if _LIB_PATH is not None:
        if _LIB_PATH not in _LIB_LOADED:
            _LIB_LOADED[_LIB_PATH] = load_library(_LIB_PATH, self_test=False)
        return _LIB_LOADED[_LIB_PATH]
    _set_ignore_reference(True)
    lib = _get()
    if lib is None:
        raise RuntimeError(f"fastiss unavailable: {reason()}")
    return lib


def _init_worker(lib_path):
    global _LIB_PATH
    _LIB_PATH = lib_path


def _lockstep_task(args):
    kind, seeds, threads, length, time0, horizon, every = args
    lib = _worker_lib()
    if kind == "random":
        post, max_cycles = random_config(seeds[0])
        cases = [random_case(s, threads, max_cycles) for s in seeds]
    else:
        post, max_cycles = 2, horizon
        cases, keep = [], []
        for s in seeds:
            try:
                cases.append(gen_case(s, length, threads, time0, horizon))
                keep.append(s)
            except AssertionError:
                pass
        seeds = keep
    r = lockstep(cases, post, max_cycles, every, lib=lib, labels=seeds)
    return len(cases), r["bad"], r["checks"], r["lane_cycles"], r["diffs"], r["cov_retired"], r["cov_blocked"]


def _harness_task(args):
    seeds, threads, length, h2c, horizon, time0, k = args
    lib = _worker_lib()
    # vary the fastiss lane count and step between tasks: the packets must not depend on them
    fast_lanes = (256, 1024, 4096, 1024)[k % 4]
    fast_step = (16, 1, 64, 1000)[(k // 4) % 4]
    r = harness_compare(seeds, threads, length, h2c, horizon, time0, fast_lanes, 8192, fast_step, 16, lib=lib)
    return r


def _run_pool(fn, tasks, processes, lib_path):
    import multiprocessing as mp
    if processes <= 1:
        _init_worker(lib_path)
        yield from map(fn, tasks)
        return
    with mp.get_context("spawn").Pool(processes, initializer=_init_worker, initargs=(lib_path,)) as pool:
        yield from pool.imap_unordered(fn, tasks)


def run_lockstep(seeds, threads=2, random_images=False, length=60, time0=SWEEP_TIME0, horizon=HORIZON, every=1,
                 processes=4, chunk=32, lib_path=None, progress=True, max_diffs=10):
    """--lockstep: (programs, divergent, checks, lane-cycles, diffs, retired and blocked coverage)."""
    seeds = list(seeds)
    kind = "random" if random_images else "gen"
    tasks = [(kind, seeds[i:i + chunk], threads, length, time0, horizon, every) for i in range(0, len(seeds), chunk)]
    tot = [0, 0, 0, 0]
    diffs = []
    cov_r = np.zeros(2 * NMN, np.int64)
    cov_b = np.zeros(NMN, np.int64)
    t0 = time.perf_counter()
    last = t0
    for n, bad, checks, lc, d, cr, cb in _run_pool(_lockstep_task, tasks, processes, lib_path):
        tot[0] += n
        tot[1] += bad
        tot[2] += checks
        tot[3] += lc
        cov_r += cr
        cov_b += cb
        diffs.extend(d[:max(0, max_diffs - len(diffs))])
        if progress and time.perf_counter() - last > 10:
            last = time.perf_counter()
            print(f"  {tot[0]}/{len(seeds)} programs, {tot[3]:,} lane-cycles, {tot[1]} divergent, "
                  f"{last - t0:.0f} s", file=sys.stderr, flush=True)
    return tot, diffs, cov_r, cov_b


def run_harness(seeds, threads=2, length=60, h2c=3, horizon=HORIZON, time0=SWEEP_TIME0, processes=4, chunk=16384,
                lib_path=None, progress=True, max_diffs=10):
    seeds = list(seeds)
    tasks = [(seeds[i:i + chunk], threads, length, h2c, horizon, time0, k)
             for k, i in enumerate(range(0, len(seeds), chunk))]
    tot = collections.Counter()
    diffs = []
    cov_r = np.zeros(2 * NMN, np.int64)
    cov_b = np.zeros(NMN, np.int64)
    t0 = time.perf_counter()
    last = t0
    for r in _run_pool(_harness_task, tasks, processes, lib_path):
        for k in ("n", "diff", "cycles", "timeouts"):
            tot[k] += r[k]
        tot["cov_differs"] += 0 if r["cov_equal"] else 1
        tot["vec_s"] += r["vec_s"]
        tot["fast_s"] += r["fast_s"]
        cov_r += r["cov_retired"]
        cov_b += r["cov_blocked"]
        diffs.extend(r["diffs"][:max(0, max_diffs - len(diffs))])
        if progress and time.perf_counter() - last > 10:
            last = time.perf_counter()
            print(f"  {tot['n']}/{len(seeds)} seeds, {tot['diff']} differ, {tot['cov_differs']} coverage "
                  f"differences, {last - t0:.0f} s", file=sys.stderr, flush=True)
    return tot, diffs, cov_r, cov_b


def _bench_child(env_on, cfg, tconn, oconn):
    os.environ["LANES_FASTISS"] = "1" if env_on else "0"
    # as the CLI's own process: the reference as it is now, recorded or not; set on lanes.fastiss,
    # the module the worker's make_iss uses (under python -m lanes.fastiss this function runs in
    # a copy of the file, __mp_main__, whose globals the worker never reads)
    from . import fastiss, pipeline
    fastiss._set_ignore_reference(True)
    pipeline.worker(cfg, tconn, oconn)


def worker_bench(seeds, lanes=8192, threads=2, horizon=HORIZON, time0=SWEEP_TIME0):
    """The real lanes.pipeline.worker in a child process, with LANES_FASTISS=0 and then
    with fastiss, over the same seeds -> {"VecISS": run, "fastiss": run}, keyed by the
    engine asked for; run = (the engine the worker used, timing dict, per-seed packets
    digest, coverage digest, packets)."""
    import hashlib
    import multiprocessing as mp
    out = {}
    for on in (False, True):
        cfg = {"iss_lanes": lanes, "horizon": horizon, "len": 60, "h2c": 3, "threads": threads, "half": 1,
               "time0": time0, "iss_step": 16}
        ctx = mp.get_context("spawn")
        tp, tc = ctx.Pipe()
        op, oc = ctx.Pipe()
        p = ctx.Process(target=_bench_child, args=(on, cfg, tc, oc))
        p.start()
        tc.close()
        oc.close()

        def feed():
            for i in range(0, len(seeds), 256):
                tp.send(seeds[i:i + 256])
            tp.send(None)
        threading.Thread(target=feed, daemon=True).start()
        per, cov = {}, None
        while True:
            while not op.poll(1.0):
                if not p.is_alive():
                    raise RuntimeError("worker_bench: the worker died")
            batch = op.recv()
            if batch is None:
                break
            for pk in batch:
                if pk.seed == -1:
                    cov = pk.cov
                else:
                    per[pk.seed] = (pk.iss_status, pk.iss_cycles, None if pk.iss is None else pk.iss.tobytes())
        p.join()
        h = hashlib.sha256(repr(sorted(per.items())).encode()).hexdigest()[:16]
        hc = hashlib.sha256(np.asarray(cov["retired"]).tobytes() + np.asarray(cov["blocked"]).tobytes()).hexdigest()
        out["fastiss" if on else "VecISS"] = (cov["timing"].get("iss", "VecISS"), cov["timing"], h, hc[:16], len(per))
    return out


def bench_verdict(r):
    """worker_bench's result -> (ok, the line to print): each run used the engine asked for
    and the two gave the same packets and coverage."""
    wrong = [f"the worker asked for {want} ran {r[want][0]}" for want in ("VecISS", "fastiss") if r[want][0] != want]
    if wrong:
        return False, "; ".join(wrong) + " (fastiss unavailable in the worker?): nothing compared"
    same = r["VecISS"][2:4] == r["fastiss"][2:4]
    return same, "packets and coverage " + ("identical" if same else "DIFFER") + " between the two engines"


def main(argv=None):
    global _LIB_PATH
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lanes.fastiss", description=__doc__.split("\n\n")[0])
    ap.add_argument("--lockstep", metavar="SEEDS", help="per-cycle lockstep against iss.py on SEEDS' programs")
    ap.add_argument("--random", action="store_true", help="--lockstep: random images (SEEDS seed the images)")
    ap.add_argument("--harness", metavar="SEEDS", help="the worker's loop on VecISS and fastiss over SEEDS")
    ap.add_argument("--worker-bench", metavar="SEEDS", help="the real worker with VecISS, then fastiss: timing")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--time0", type=int, default=SWEEP_TIME0,
                    help=f"--lockstep (gen.py programs), --harness, --worker-bench: the lanes' start TIME (default "
                         f"{SWEEP_TIME0}, the sweeps' start phase on the generic netlist; 1 is the other slot phase)")
    ap.add_argument("--horizon", type=int, default=HORIZON)
    ap.add_argument("--lanes", type=int, default=8192, help="--worker-bench: ISS lanes")
    ap.add_argument("--every", type=int, default=1, help="--lockstep: compare every N cycles (and at the end)")
    ap.add_argument("--processes", type=int, default=4)
    ap.add_argument("--chunk", type=int, default=None, help="seeds per task")
    ap.add_argument("--lib", default=None, help="run the checks on this build of fastiss.c (a sanitizer build)")
    ap.add_argument("--info", action="store_true", help="availability and the library's path")
    ap.add_argument("--fingerprint", action="store_true", help="the reference's fingerprint now, against "
                    "fastiss.REFERENCE (record it there once --lockstep and --harness pass)")
    a = ap.parse_args(argv)
    if a.fingerprint:
        fp = reference_fingerprint()
        print("REFERENCE = {")
        for k, v in fp.items():
            note = "" if REFERENCE.get(k) == v else f"  # changed: recorded {REFERENCE.get(k)}"
            print(f"    {k!r}: {v!r},{note}")
        print("}")
        return 0 if fp == REFERENCE else 1
    if a.info or not (a.lockstep or a.harness or a.worker_bench):
        print(f"available: {available()}  library: {library_path()}  reason: {reason()}")
        if not (a.lockstep or a.harness or a.worker_bench):
            return 0 if available() else 1
    _LIB_PATH = a.lib
    if a.lib is None:
        _set_ignore_reference(True)
        if not available():
            print(f"lanes.fastiss: cannot check, fastiss is unavailable: {reason()}", file=sys.stderr)
            return 1
    else:
        load_library(a.lib)             # the self-test on that build, before the big run
    lib_name = Path(a.lib).name if a.lib else Path(library_path()).name
    rc = 0
    if a.lockstep:
        seeds = parse_seeds(a.lockstep)
        t0 = time.perf_counter()
        tot, diffs, cov_r, cov_b = run_lockstep(seeds, a.threads, a.random, a.len, a.time0, a.horizon, a.every,
                                                a.processes, a.chunk or (16 if a.random else 32), a.lib)
        what = "random images" if a.random else f"gen.py programs (len={a.len}, time0={a.time0})"
        never = [m for i, m in enumerate(MNEMONICS) if not (cov_r[2 * i] + cov_r[2 * i + 1])]
        print(f"fastiss lockstep {a.lockstep} ({what}, threads={a.threads}): {tot[0]} programs, {tot[3]:,} "
              f"lane-cycles, {tot[2]:,} state comparisons, {tot[1]} divergent ({time.perf_counter() - t0:.1f} s; "
              f"{lib_name}); never retired: {', '.join(never) or 'none'}")
        for d in diffs:
            print("  " + d)
        rc |= 1 if tot[1] else 0
    if a.harness:
        seeds = parse_seeds(a.harness)
        t0 = time.perf_counter()
        tot, diffs, cov_r, cov_b = run_harness(seeds, a.threads, a.len, a.h2c, a.horizon, a.time0, a.processes,
                                               a.chunk or 16384, a.lib)
        print(f"fastiss harness {a.harness} (threads={a.threads} len={a.len} h2c={a.h2c} horizon={a.horizon} "
              f"time0={a.time0}): {tot['n']} seeds, {tot['diff']} differ (status, cycles, readout vector), "
              f"{tot['cov_differs']} tasks with coverage differences; {tot['cycles']:,} lane-cycles, "
              f"{tot['timeouts']} timeouts; retired {int(cov_r.sum()):,}, blocked {int(cov_b.sum()):,}; step time "
              f"VecISS {tot['vec_s']:.1f} s, fastiss {tot['fast_s']:.1f} s ({time.perf_counter() - t0:.1f} s; "
              f"{lib_name})")
        for d in diffs:
            print("  " + d)
        rc |= 1 if (tot["diff"] or tot["cov_differs"]) else 0
    if a.worker_bench:
        seeds = parse_seeds(a.worker_bench)
        r = worker_bench(seeds, a.lanes, a.threads, a.horizon, a.time0)
        for eng, tm, h, hc, n in r.values():
            print(f"worker ({eng}, {tm['lanes']} lanes, {n} seeds, time0={a.time0}): per program build+load "
                  f"{tm['build_s'] / n * 1e3:.3f} ms, ISS {tm['iss_s'] / n * 1e3:.3f} ms, total "
                  f"{tm['total_s'] / n * 1e3:.3f} ms; packets {h}, coverage {hc}")
        ok, line = bench_verdict(r)
        print(line)
        rc |= 0 if ok else 1
    changed = [k for k, v in reference_fingerprint().items() if REFERENCE.get(k) != v]
    if changed:
        print(f"  the reference differs from fastiss.REFERENCE ({', '.join(changed)}): the workers do not use "
              "fastiss until --fingerprint is recorded there")
    return rc


if __name__ == "__main__":
    sys.exit(main())
