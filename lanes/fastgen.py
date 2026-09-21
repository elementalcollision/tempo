"""fastgen: test/cosim/gen.py's program generation plus the assembly of its
output, in C, for the program supply's workers.

``lanes.pipeline.make_program`` builds a two-thread program in ~0.5 ms: gen.py
(``cosim.gen.Gen``) writes the text, ``lanes.fastasm`` assembles it.
``fastgen.c`` does the same work in microseconds and must give the *same*
result for every seed and configuration: the same program image (words), the
same thread-0 length, the same category counts (``uses``, ``t1:`` prefix for
thread 1, in first-use order) and the same H2C words, or the same
``AssertionError`` where make_program raises one (thread 0 longer than the
``.org 0x200`` layout allows, image overlapping the data area). Anything else
the C code cannot reproduce exactly (a program too long for the 1024-word
memory, arguments outside what it models, where the reference raises something
else) raises :class:`Unsupported`, and the caller uses the Python path.

The C source is a port, not a model: ``random.Random`` bit for bit (MT19937,
CPython 3.12's seeding, random, getrandbits, _randbelow, randint, choice,
choices with weights, sample), then Gen statement by statement with every draw
in Python's evaluation order, then tools/tempo/asm.py's encoding of exactly the
lines gen.py emits (asm.py's pass-1 sizing of ``li``, labels, the two-thread
layout). ``gen_text`` returns the port's program text, which is gen.py's text
character for character (the strongest check while porting).

Building: on first use ``fastgen.c`` is compiled with the system C compiler
(``cc``, or ``$LANES_FASTGEN_CC``; the flags are :data:`CFLAGS`, the hashed
source goes on stdin) into a cache file named by a hash of the source, the
compiler's identity (path and ``--version``), the platform (OS version
included) and the flags. A build cached under ``lanes/build/`` or
``$XDG_CACHE_HOME/lanes`` (``~/.cache/lanes``) is used; otherwise it is
compiled into the first of them that is writable, under a temporary name
renamed into place, so worker processes starting together are safe
(temporaries of killed builds are swept after an hour). It is loaded with
ctypes and checked against the reference (:func:`reference_program`: gen.py
assembled by tools.tempo.asm) on a few seeds and configurations, and its op
table against tools/tempo/isa.py. Without a compiler, or when the build, the
load or that self-test fails, fastgen is unavailable: :func:`available` is
False, :func:`reason` says why, and it is said once (per process) on stderr;
nothing else changes. ``LANES_FASTGEN=0`` disables it.

The port follows a reference that keeps changing, and a change the self-test
misses would leave fastgen building the old generator's programs. So
:data:`REFERENCE` records a fingerprint of that reference (gen.py, asm.py and
isa.py, make_program's construction in common.py and pipeline.py) as of the
last port, and fastgen is unavailable while the checkout's differs. To bring
it back: update fastgen.c, run ``--check`` (which compares with the reference
as it is, recorded or not), then record what ``--fingerprint`` prints.

API::

    available() -> bool          reason() -> str | None
    make_program(seed, length, ops, h2c_words, threads=1, stim_on=True, array=False)
        -> (None, words, h2c, uses, n0)
    reference_program(seed, length, ops, h2c_words, threads=1, stim_on=True)
        -> (src, words, h2c, uses, n0)
    gen_text(seed, **Gen keyword arguments) -> (text, uses)

``make_program``'s tuple is pipeline.make_program's ``(src, words, h2c,
uses)`` with ``src`` replaced by None (the text is not produced) and the
thread-0 length ``n0`` appended (the whole image's length for one thread).
``words`` is a list of ints, or a new ``numpy.uint32`` array with
``array=True`` (what ``pipeline.Built`` keeps); ``h2c`` a list of ints;
``uses`` a dict in make_program's key order.

CLI (large equivalence runs against the reference, in parallel processes)::

    python -m lanes.fastgen --check 1-200000                      # harness default
    python -m lanes.fastgen --check 1-20000 --threads 1 --no-stim --len 120
    python -m lanes.fastgen --check=-30000..-10001 --ops mem,pins,sig --h2c 0
    python -m lanes.fastgen --bench                               # per-program times
    python -m lanes.fastgen --fingerprint                         # the reference now, against REFERENCE
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import random
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .paths import ROOT  # noqa: F401  (tools.tempo and test/cosim importable)
from cosim.gen import Gen, FIFO_DEPTH, gen_kwargs, ALL_OPS          # noqa: E402
from cosim.common import T1_ORG, DATA_WORD0                          # noqa: E402

__all__ = ["Unsupported", "available", "reason", "make_program", "reference_program", "gen_text",
           "library_path"]

ABI = 1
MAXLIST = 64
H2C_MAX = 4096
MEM_WORDS = 1024
NCAT = 21
CFLAGS = ("-O2", "-shared", "-fPIC", "-ffp-contract=off", "-fvisibility=hidden")
SRC = Path(__file__).with_name("fastgen.c")

# the C status codes
OK, UNSUPPORTED, ERR_N0, ERR_IMAGE, TEXT_OVERFLOW, RAISES = 0, 1, 2, 3, 4, 5

# gen_kwargs names -> the C flag bits (fastgen.c F_*)
FLAG_BITS = {"pins": 1 << 0, "time": 1 << 1, "mem": 1 << 2, "fifo": 1 << 3, "crc": 1 << 4, "ser": 1 << 5,
             "ser_rx": 1 << 6, "ser_slave": 1 << 7, "sig": 1 << 8, "timed": 1 << 9, "watch": 1 << 10,
             "illegal": 1 << 11}
_KW_BITS = {"pins": 1 << 0, "time_ops": 1 << 1, "mem": 1 << 2, "fifo": 1 << 3, "crc": 1 << 4, "ser": 1 << 5,
            "ser_rx": 1 << 6, "ser_slave": 1 << 7, "sig": 1 << 8, "timed": 1 << 9, "watch": 1 << 10,
            "illegal": 1 << 11}


# The reference code the port follows, as it was when fastgen.c last matched it (sha256,
# first 16 hex digits): gen.py, asm.py and isa.py whole, and make_program's construction
# (with the layout constants) in test/cosim/common.py and lanes/pipeline.py. When any of
# them changes, fastgen is unavailable (programs come from gen.py) until fastgen.c is
# brought up to date, python -m lanes.fastgen --check passes, and the values printed by
# python -m lanes.fastgen --fingerprint are recorded here (README).
REFERENCE = {
    "test/cosim/gen.py": "129ad1bd5388fb8b",
    "tools/tempo/asm.py": "8cb5c4afb7b367da",
    "tools/tempo/isa.py": "be2b77abe8a880c4",
    "test/cosim/common.py:make_program,T1_ORG,DATA_WORD0": "a43181b313ea3886",
    "lanes/pipeline.py:make_program": "f88664ca6989eba7",
}
# key -> (file, the top-level definitions hashed, or None for the whole file)
_REFERENCE_SOURCES = {
    "test/cosim/gen.py": (ROOT / "test" / "cosim" / "gen.py", None),
    "tools/tempo/asm.py": (ROOT / "tools" / "tempo" / "asm.py", None),
    "tools/tempo/isa.py": (ROOT / "tools" / "tempo" / "isa.py", None),
    "test/cosim/common.py:make_program,T1_ORG,DATA_WORD0": (ROOT / "test" / "cosim" / "common.py",
                                                            ("make_program", "T1_ORG", "DATA_WORD0")),
    "lanes/pipeline.py:make_program": (Path(__file__).with_name("pipeline.py"), ("make_program",)),
}


class Unsupported(Exception):
    """fastgen does not reproduce this call exactly (or is unavailable): use
    the Python path (gen.py + an assembler)."""


class _Unavailable(Exception):
    def __init__(self, msg, quiet=False):
        super().__init__(msg)
        self.quiet = quiet


class _Result(ctypes.Structure):
    _fields_ = [("status", ctypes.c_int32), ("err_value", ctypes.c_int32), ("nwords", ctypes.c_int32),
                ("n0", ctypes.c_int32), ("nuses", ctypes.c_int32), ("enc_status", ctypes.c_int32),
                ("ntext", ctypes.c_int64), ("words", ctypes.c_uint32 * MEM_WORDS),
                ("h2c", ctypes.c_uint32 * H2C_MAX),
                ("uses", ctypes.c_int32 * (4 * NCAT))]       # int32[2 * NCAT][2]: (cat | thread << 8, count)


class _Opts(ctypes.Structure):
    _fields_ = [("length", ctypes.c_int64), ("h2c_words", ctypes.c_int64), ("quota_pop", ctypes.c_int64),
                ("quota_push", ctypes.c_int64), ("ser_units", ctypes.c_int64 * MAXLIST),
                ("flags", ctypes.c_int32), ("stim", ctypes.c_int32), ("phase_exact", ctypes.c_int32),
                ("blocking_fifo", ctypes.c_int32), ("quota", ctypes.c_int32), ("n_units", ctypes.c_int32),
                ("n_sig", ctypes.c_int32), ("n_wait", ctypes.c_int32), ("handshake_bit", ctypes.c_int32),
                ("sig_bits", ctypes.c_int32 * MAXLIST), ("wait_bits", ctypes.c_int32 * MAXLIST)]


_lib = None
_reason = None
_tried = False
_ignore_reference = False     # --check: compare with the reference as it is now, recorded or not
_path = None
_lock = threading.Lock()
_tls = threading.local()
_NAMES = {}
_FLAGS_CACHE = {}


# --------------------------------------------------------------------------
# build, load, self-test
# --------------------------------------------------------------------------

def _cache_dirs():
    yield Path(__file__).resolve().parent / "build"
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    yield Path(base) / "lanes"


def _compiler():
    cc = os.environ.get("LANES_FASTGEN_CC") or shutil.which("cc")
    if not cc:
        raise _Unavailable("no C compiler (cc not found on PATH)")
    try:
        ver = subprocess.run([cc, "--version"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise _Unavailable(f"C compiler {cc!r} not usable: {e}")
    if ver.returncode != 0:
        raise _Unavailable(f"C compiler {cc!r} not usable: --version exited with {ver.returncode}")
    return cc, ver.stdout + ver.stderr


def _build_name():
    """(compiler, source bytes, cache file name): the name hashes the source, the
    compiler's identity, the platform, the flags and the ABI."""
    try:
        src = SRC.read_bytes()
    except OSError as e:
        raise _Unavailable(f"cannot read {SRC}: {e}")
    cc, ident = _compiler()
    h = hashlib.sha256()
    for part in (src, cc.encode(), ident, sys.platform.encode(), platform.machine().encode(),
                 platform.platform().encode(), " ".join(CFLAGS).encode(), str(ABI).encode()):
        h.update(part)
        h.update(b"\0")
    return cc, src, f"fastgen-{h.hexdigest()[:24]}{'.dll' if sys.platform == 'win32' else '.so'}"


_BUILD_TIMEOUT = 600          # seconds for one compile
_STALE_TMP = 3600             # seconds: a builder's temporary file this old was left by a killed build


def _sweep(d):
    """Remove temporary files that builds killed mid-compile left in d (SIGKILL, a
    worker's os._exit, a compiler still writing after its parent went)."""
    now = time.time()
    try:
        tmps = list(d.glob(".fastgen-*.tmp"))
    except OSError:
        return
    for f in tmps:
        try:
            if now - f.stat().st_mtime > _STALE_TMP:
                f.unlink()
        except OSError:
            pass


def _compile(cmd, src):
    """Run cmd with src on stdin -> (returncode, output); on a timeout the compiler's
    whole process group (driver, cc1, ld) is killed, not only the driver."""
    posix = os.name == "posix"
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=posix)
    except OSError as e:
        raise _Unavailable(f"build failed: {' '.join(cmd)}: {e}")
    try:
        out, _ = p.communicate(src, timeout=_BUILD_TIMEOUT)
    except BaseException as e:             # the timeout, or KeyboardInterrupt
        try:
            if posix:
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
        except OSError:
            pass
        p.wait()
        if isinstance(e, subprocess.TimeoutExpired):
            raise _Unavailable(f"build failed: {' '.join(cmd)}: no result after {_BUILD_TIMEOUT} s")
        raise
    return p.returncode, out


def _build():
    """The compiled library's path: a build cached in any of the cache directories, or
    one compiled now into the first writable one."""
    cc, src, name = _build_name()
    dirs = list(_cache_dirs())
    for d in dirs:
        if (d / name).is_file():
            _sweep(d)
            return d / name
    errors = []
    for d in dirs:
        path = d / name
        try:
            d.mkdir(parents=True, exist_ok=True)
            _sweep(d)
            tmp = d / f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            with open(tmp, "xb"):          # writable? (mkdir succeeds on an existing read-only directory)
                pass
        except OSError as e:
            errors.append(f"{d}: {e}")
            continue
        try:
            # the bytes hashed above, from stdin: an edit saved meanwhile is not cached under this name
            cmd = [cc, *CFLAGS, "-x", "c", "-o", str(tmp), "-"]
            rc, out = _compile(cmd, src)
            if rc != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                tail = out.decode(errors="replace").strip().splitlines()[-8:]
                raise _Unavailable(f"build failed ({' '.join(cmd)}): " + " | ".join(tail))
            try:
                os.replace(tmp, path)           # atomic: concurrent builders all rename identical files
            except OSError as e:
                errors.append(f"{d}: {e}")
                continue
            return path
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    raise _Unavailable("no writable cache directory for the build: " + "; ".join(errors))


def _bind(lib):
    c = ctypes
    lib.fg_abi.restype = c.c_int32
    lib.fg_abi.argtypes = []
    for f in ("fg_workspace_size", "fg_result_size", "fg_opts_size"):
        getattr(lib, f).restype = c.c_int64
        getattr(lib, f).argtypes = []
    for f in ("fg_maxlist", "fg_h2c_max", "fg_ncat", "fg_nops"):
        getattr(lib, f).restype = c.c_int32
        getattr(lib, f).argtypes = []
    lib.fg_cat_name.restype = c.c_char_p
    lib.fg_cat_name.argtypes = [c.c_int32]
    lib.fg_op_name.restype = c.c_char_p
    lib.fg_op_name.argtypes = [c.c_int32]
    lib.fg_op_base.restype = c.c_uint32
    lib.fg_op_base.argtypes = [c.c_int32]
    lib.fg_op_nslots.restype = c.c_int32
    lib.fg_op_nslots.argtypes = [c.c_int32]
    lib.fg_make_program.restype = c.c_int32
    lib.fg_make_program.argtypes = [c.c_int64, c.c_void_p, c.c_void_p, c.c_int64, c.c_int32, c.c_int64,
                                    c.c_int32, c.c_int32, c.c_void_p, c.c_void_p, c.c_void_p, c.c_int64]
    lib.fg_gen_text.restype = c.c_int32
    lib.fg_gen_text.argtypes = [c.c_void_p, c.c_void_p, c.c_int32, c.c_char_p, c.c_void_p, c.c_void_p,
                                c.c_void_p, c.c_int64]
    lib.fg_seed_states.restype = c.c_int32
    lib.fg_seed_states.argtypes = [c.c_void_p, c.c_void_p, c.c_int32, c.c_void_p]
    lib.fg_rng_script.restype = c.c_int64
    lib.fg_rng_script.argtypes = [c.c_void_p, c.c_int32, c.c_void_p, c.c_int64, c.c_void_p, c.c_int64,
                                  c.c_void_p]
    lib.fg_rng_script_state.restype = c.c_int64
    lib.fg_rng_script_state.argtypes = [c.c_void_p, c.c_void_p, c.c_int64, c.c_void_p, c.c_int64, c.c_void_p]


def _check_layout(lib):
    if lib.fg_abi() != ABI:
        raise _Unavailable(f"ABI {lib.fg_abi()} != {ABI}")
    for what, got, want in (("result", lib.fg_result_size(), ctypes.sizeof(_Result)),
                            ("opts", lib.fg_opts_size(), ctypes.sizeof(_Opts)),
                            ("maxlist", lib.fg_maxlist(), MAXLIST), ("h2c_max", lib.fg_h2c_max(), H2C_MAX),
                            ("ncat", lib.fg_ncat(), NCAT)):
        if got != want:
            raise _Unavailable(f"layout mismatch: {what} {got} != {want}")
    names = {}
    for i in range(NCAT):
        n = lib.fg_cat_name(i).decode()
        names[i] = n
        names[i | 256] = "t1:" + n
    return names


# a few seeds and configurations, compared with the reference when the library loads
_SELF_TEST = (
    (1, 60, ALL_OPS, 3, 2, True),
    (2, 60, ALL_OPS, 3, 2, True),
    (3, 60, ALL_OPS, 3, 1, True),
    (4, 45, ("mem", "pins", "sig", "watch", "fifo"), 2, 1, False),
    (6, 30, ALL_OPS, 0, 2, False),
    (2 ** 40 + 3, 24, ALL_OPS, 4, 2, True),
    (2 ** 64 + 5, 30, ALL_OPS, 2, 2, True),          # outside int64: the seeding keys from _key_words
    (-77, 16, ("crc", "ser", "ser_rx", "ser_slave", "timed", "illegal"), 1, 1, True),
)


def _top_level_source(data, names):
    """The source of the top-level functions / classes / assignments called names."""
    import ast
    text = data.decode()
    tree = ast.parse(text)
    parts = []
    for n in names:
        seg = None
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                hit = node.name == n
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                hit = any(isinstance(x, ast.Name) and x.id == n for t in targets for x in ast.walk(t))
            else:
                hit = False
            if hit:
                seg = ast.get_source_segment(text, node)
        parts.append(f"{n}: {seg}")
    return "\n".join(parts).encode()


def reference_fingerprint():
    """{source: sha256[:16]} of the reference code as it is now (see REFERENCE)."""
    out = {}
    for key, (path, names) in _REFERENCE_SOURCES.items():
        try:
            data = path.read_bytes()
            if names is not None:
                data = _top_level_source(data, names)
            out[key] = hashlib.sha256(data).hexdigest()[:16]
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as e:
            out[key] = f"unreadable ({type(e).__name__})"
    return out


def _check_reference():
    fp = reference_fingerprint()
    changed = [k for k in REFERENCE if fp.get(k) != REFERENCE[k]]
    if changed:
        raise _Unavailable("the reference changed since the port (" + ", ".join(changed) + "): bring fastgen.c "
                           "up to date, run python -m lanes.fastgen --check, then record "
                           "python -m lanes.fastgen --fingerprint in fastgen.REFERENCE")


def _op_table_check(lib):
    """The C op table's base words against tools/tempo/isa.py (as asm.py encodes them)."""
    from tools.tempo import isa
    fixed = {"bz": ("BEQ", 0), "bnz": ("BNE", 0), "call": ("JAL", 7 << 23), "ret": ("JR", 7 << 20)}
    seen = 0
    for i in range(lib.fg_nops()):
        name = lib.fg_op_name(i).decode()
        if name in ("li", ".word", ""):
            continue
        mn, extra = fixed.get(name, (name.upper(), 0))
        d = isa.BY_MNEMONIC.get(mn)
        if d is None:
            raise _Unavailable(f"self-test: op {name!r} is not in tools/tempo/isa.py")
        base = (d.opcode << 26) | ((0 if d.sub is None else d.sub) << 17) | \
            ((0 if d.f_value is None else d.f_value) << 16) | extra
        if lib.fg_op_base(i) != base:
            raise _Unavailable(f"self-test: op {name!r} base {lib.fg_op_base(i):#010x}, isa.py's {base:#010x}")
        seen += 1
    return seen


def _self_test(lib):
    _op_table_check(lib)
    # the generator core against random.Random
    key = (ctypes.c_uint32 * 1)(12345)
    script = (ctypes.c_int64 * 4)(0, 0, 0, 0)
    out = (ctypes.c_int64 * 4)()
    if lib.fg_rng_script(key, 1, script, 4, out, 4, None) != 4:
        raise _Unavailable("self-test: rng script failed")
    r = random.Random(12345)
    if list(out) != [r.getrandbits(32) for _ in range(4)]:
        raise _Unavailable("self-test: MT19937 stream differs from random.Random")
    for args in _SELF_TEST:
        try:
            fast = _make(lib, *args)
        except Unsupported as e:
            raise _Unavailable(f"self-test: make_program{args[:2]} unsupported ({e})")
        ref = reference_program(*args)
        d = diff(fast, ref)
        if d:
            raise _Unavailable(f"self-test: make_program{args} differs from the reference: {d[0]}")


def _get():
    global _lib, _reason, _tried, _path, _NAMES
    if _tried:
        return _lib
    with _lock:
        if _tried:
            return _lib
        lib = None
        try:
            if os.environ.get("LANES_FASTGEN", "1") == "0":
                raise _Unavailable("disabled by LANES_FASTGEN=0", quiet=True)
            if not _ignore_reference:
                _check_reference()
            path = _build()
            try:
                lib = ctypes.CDLL(str(path))
            except OSError as e:
                raise _Unavailable(f"cannot load {path}: {e}")
            try:
                _bind(lib)
            except AttributeError as e:
                raise _Unavailable(f"{path}: missing symbol: {e}")
            _NAMES = _check_layout(lib)
            _self_test(lib)
            _path = path
        except _Unavailable as e:
            lib = None
            _reason = str(e)
            if not e.quiet:
                print(f"lanes.fastgen: unavailable, programs come from gen.py: {e}", file=sys.stderr, flush=True)
        except Exception as e:           # anything unexpected: unavailable, never broken
            lib = None
            _reason = f"{type(e).__name__}: {e}"
            print(f"lanes.fastgen: unavailable, programs come from gen.py: {_reason}", file=sys.stderr, flush=True)
        _lib = lib
        _tried = True
    return _lib


def available():
    """True once fastgen.c is built, loaded and has passed its self-test."""
    return _get() is not None


def reason():
    """Why fastgen is unavailable (None when it is available)."""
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
        _tls.__dict__.clear()


# --------------------------------------------------------------------------
# calls
# --------------------------------------------------------------------------

def _bufs(lib):
    st = _tls.__dict__
    b = st.get("bufs")
    if b is None or b[0] is not lib:
        ws = ctypes.create_string_buffer(lib.fg_workspace_size())
        res = _Result()
        b = (lib, ws, res, ctypes.addressof(ws), ctypes.addressof(res))
        st["bufs"] = b
    return b


_TEXT0 = 1 << 18             # the text buffer a thread keeps (make_program texts take ~2-20 KB)


def _text_buf(size):
    """A text buffer of size bytes: the thread's _TEXT0 one, or a new one for more
    (not kept, or every later call would copy or zero a buffer that large)."""
    if size > _TEXT0:
        return ctypes.create_string_buffer(size)
    st = _tls.__dict__
    t = st.get("text")
    if t is None:
        t = st["text"] = ctypes.create_string_buffer(_TEXT0)
    return t


def _flags(ops):
    f = _FLAGS_CACHE.get(ops) if type(ops) in (tuple, frozenset) else None
    if f is None:
        s = set(ops)
        f = 0
        for k, b in FLAG_BITS.items():
            if k in s:
                f |= b
        if type(ops) in (tuple, frozenset) and len(_FLAGS_CACHE) < 256:
            _FLAGS_CACHE[ops] = f
    return f


def _key_words(x):
    """abs(x) as 32-bit words, least significant first (at least one): random.seed's
    key, on a host of either byte order (struct's '<', not array's machine values)."""
    x = abs(x)
    n = max(1, (x.bit_length() + 31) // 32)
    return struct.unpack(f"<{n}I", x.to_bytes(4 * n, "little"))


def _key_array(words):
    a = (ctypes.c_uint32 * max(1, len(words)))()
    for i, w in enumerate(words):
        a[i] = w
    return a


def _run(lib, seed, length, ops, h2c_words, threads, stim_on, want_text=False):
    """One fg_make_program call -> (status, result struct, text or None)."""
    if not isinstance(seed, int) or not isinstance(length, int) or not isinstance(h2c_words, int):
        raise Unsupported("seed, length and h2c_words must be ints")
    if not (0 <= h2c_words <= H2C_MAX):
        raise Unsupported(f"h2c_words {h2c_words} outside 0..{H2C_MAX}")
    if not (-(1 << 62) < length < (1 << 62)):
        raise Unsupported("length out of range")
    _, ws, res, ws_p, res_p = _bufs(lib)
    flags = _flags(ops)
    th = 1 if threads == 1 else 2
    stim = 1 if stim_on else 0
    keys = keylens = None
    if -(1 << 63) <= seed < (1 << 63):
        s = int(seed)
    else:
        parts = [_key_words(seed ^ x) for x in (0, 0x7E1, 0xF1F0, 0x5EED)]
        keys = _key_array([w for p in parts for w in p])
        keylens = (ctypes.c_int32 * 4)(*[len(p) for p in parts])
        s = int(seed) & 1
    size = _TEXT0
    while True:
        text = _text_buf(size) if want_text else None
        rc = lib.fg_make_program(s, keys, keylens, length, flags, h2c_words, th, stim, ws_p, res_p,
                                 text, size if want_text else 0)
        if rc != TEXT_OVERFLOW:
            break
        size *= 4
        if size > (1 << 28):
            raise Unsupported("program text too long")
    src = ctypes.string_at(text, res.ntext).decode() if want_text and rc in (OK, ERR_N0, ERR_IMAGE) else None
    return rc, res, src


def _raise_for(rc, res):
    if rc == ERR_N0:
        raise AssertionError(f"thread 0 program too long ({res.err_value} words) for the .org {T1_ORG:#x} layout")
    if rc == ERR_IMAGE:
        raise AssertionError(f"program image ({res.err_value} words) overlaps the data area")
    raise Unsupported(f"fastgen status {rc}")


def _uses(res):
    u = res.uses[:2 * res.nuses]
    names = _NAMES
    return {names[u[i]]: u[i + 1] for i in range(0, len(u), 2)}


def _make(lib, seed, length, ops, h2c_words, threads=1, stim_on=True, array=False, want_text=False):
    rc, res, src = _run(lib, seed, length, ops, h2c_words, threads, stim_on, want_text)
    if rc != OK:
        _raise_for(rc, res)
    n = res.nwords
    if array:
        import numpy as np
        words = np.frombuffer(res.words, dtype=np.uint32, count=n).copy()
    else:
        words = res.words[:n]
    return src, words, res.h2c[:h2c_words], _uses(res), res.n0


def make_program(seed, length, ops, h2c_words, threads=1, stim_on=True, array=False):
    """lanes.pipeline.make_program(seed, length, ops, h2c_words, threads,
    stim_on) as (None, words, h2c, uses, n0): see the module docstring.
    Raises make_program's AssertionError where it would, and Unsupported
    where this port does not reproduce it (or fastgen is unavailable)."""
    lib = _lib if _tried else _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    return _make(lib, seed, length, ops, h2c_words, threads, stim_on, array)


def program_text(seed, length, ops, h2c_words, threads=1, stim_on=True):
    """make_program's full result with the source text the port generated:
    (src, words, h2c, uses, n0); src is pipeline.make_program's src."""
    lib = _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    return _make(lib, seed, length, ops, h2c_words, threads, stim_on, want_text=True)


def reference_program(seed, length, ops, h2c_words, threads=1, stim_on=True):
    """The reference fastgen must equal: pipeline.make_program's construction
    with gen.py (cosim.gen.Gen) and tools.tempo.asm only, as (src, words, h2c,
    uses, n0); n0 = len(asm.assemble(src0)) for two threads (common.make_program's
    check), len(words) for one."""
    from tools.tempo import asm as tasm
    ops = set(ops)
    if threads == 1:
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, stim=stim_on, **gen_kwargs(ops))
        src = g0.generate()
        uses = dict(g0.uses)
        words = tasm.assemble(src)
        n0 = len(words)
    else:
        ops0 = ops - {"ser_slave"}
        if seed % 2 == 0:
            q = random.Random(seed ^ 0xF1F0).randint(0, h2c_words)
            fifo0 = dict(fifo_quota=(q, FIFO_DEPTH // 2))
            fifo1 = dict(fifo_quota=(h2c_words - q, FIFO_DEPTH - FIFO_DEPTH // 2))
        else:
            fifo0 = fifo1 = dict(blocking_fifo=False)
        g0 = Gen(seed, length, h2c_words=h2c_words, phase_exact=True, label_prefix="L", ser_units=(0,),
                 sig_bits=(0, 1, 2), handshake_bit=3, wait_bits=(7,), stim=stim_on, **fifo0, **gen_kwargs(ops0))
        g1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L",
                 ser_units=(1,), sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim_on, **fifo1,
                 **gen_kwargs(ops0))
        src0 = g0.generate()
        src1 = g1.generate()
        src = src0 + f"\n.org {T1_ORG:#x}\n" + src1
        words = tasm.assemble(src)
        n0 = len(tasm.assemble(src0))
        assert n0 <= T1_ORG, f"thread 0 program too long ({n0} words) for the .org {T1_ORG:#x} layout"
        uses = dict(g0.uses)
        for k, v in g1.uses.items():
            uses["t1:" + k] = v
    assert len(words) <= DATA_WORD0, f"program image ({len(words)} words) overlaps the data area"
    rng = random.Random(seed ^ 0x5EED)
    h2c = [rng.getrandbits(32) for _ in range(h2c_words)]
    return src, words, h2c, uses, n0


def diff(fast, ref, text=False):
    """The differences between two (src, words, h2c, uses, n0) results, as
    readable strings ([] when equal). src is compared only with text=True."""
    out = []
    _, w, h, u, n0 = fast
    rsrc, rw, rh, ru, rn0 = ref
    w = w.tolist() if hasattr(w, "tolist") else list(w)
    rw = list(rw)
    if w != rw:
        i = next((k for k, (a, b) in enumerate(zip(w, rw)) if a != b), min(len(w), len(rw)))
        a = f"{w[i]:#010x}" if i < len(w) else "end"
        b = f"{rw[i]:#010x}" if i < len(rw) else "end"
        out.append(f"words: lengths {len(w)} / {len(rw)}, first difference at word {i}: {a} / {b}")
    if n0 != rn0:
        out.append(f"n0: {n0} / {rn0}")
    if list(u.items()) != list(ru.items()):
        out.append(f"uses: {u} / {ru}")
    if list(h) != list(rh):
        out.append(f"h2c: {list(h)} / {list(rh)}")
    if text and fast[0] != rsrc:
        out.append("src: " + text_diff(fast[0], rsrc))
    return out


def text_diff(a, b):
    if a is None or b is None:
        return f"{'none' if a is None else 'text'} / {'none' if b is None else 'text'}"
    la, lb = a.split("\n"), b.split("\n")
    i = next((k for k, (x, y) in enumerate(zip(la, lb)) if x != y), min(len(la), len(lb)))
    x = la[i] if i < len(la) else "<end>"
    y = lb[i] if i < len(lb) else "<end>"
    return f"first difference at line {i + 1}: {x!r} / {y!r}"


# --------------------------------------------------------------------------
# one Gen with any options (tests), and the RNG core
# --------------------------------------------------------------------------

_GEN_DEFAULTS = dict(length=60, pins=False, time_ops=False, mem=True, fifo=False, crc=False, ser=False, ser_rx=False,
                     ser_slave=False, sig=False, timed=False, watch=False, illegal=False, h2c_words=0,
                     phase_exact=False, label_prefix="L", ser_units=(0, 1), blocking_fifo=True,
                     sig_bits=(0, 1, 2, 3, 4, 5, 6, 7), handshake_bit=None, wait_bits=(), fifo_quota=None,
                     stim=False)


def _int(v, what, lo=-(1 << 62), hi=(1 << 62)):
    if not isinstance(v, int) or not (lo < v < hi):
        raise Unsupported(f"{what} {v!r}")
    return int(v)


def gen_text(seed, words=False, **kw):
    """cosim.gen.Gen(seed, **kw): (Gen.generate(), Gen.uses) from the port,
    for any constructor arguments; with words=True also the words
    tools.tempo.asm assembles that text to, or None where the reference
    raises or this encoder cannot tell; among those, every program with
    labels whose label_prefix is not an asm name ([A-Za-z_.$][A-Za-z0-9_.$]*:
    '', '0x', 'L-' or 'X:nop;' make text asm.py rejects or reads as other
    statements)."""
    lib = _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    bad = set(kw) - set(_GEN_DEFAULTS)
    if bad:
        raise TypeError(f"unexpected Gen arguments {sorted(bad)}")
    a = {**_GEN_DEFAULTS, **kw}
    if not isinstance(seed, int):
        raise Unsupported("seed must be an int")
    o = _Opts()
    o.length = _int(a["length"], "length")
    o.h2c_words = _int(a["h2c_words"], "h2c_words")
    f = 0
    for k, b in _KW_BITS.items():
        if a[k]:
            f |= b
    o.flags = f
    o.stim = 1 if a["stim"] else 0
    o.phase_exact = 1 if a["phase_exact"] else 0
    o.blocking_fifo = 1 if a["blocking_fifo"] else 0
    fq = a["fifo_quota"]
    if fq is not None:
        o.quota = 1
        try:
            pop, push = fq if fq else (0, 0)
        except (TypeError, ValueError):
            raise Unsupported(f"fifo_quota {fq!r}")
        o.quota_pop, o.quota_push = _int(pop, "fifo_quota"), _int(push, "fifo_quota")
    units = tuple(a["ser_units"])
    if len(units) > MAXLIST or any(type(u) is not int for u in units):
        raise Unsupported(f"ser_units {units!r}")
    o.n_units = len(units)
    for i, u in enumerate(units):
        o.ser_units[i] = _int(u, "ser_units")
    for name, n_attr, arr in (("sig_bits", "n_sig", o.sig_bits), ("wait_bits", "n_wait", o.wait_bits)):
        bits = tuple(a[name])
        if len(bits) > MAXLIST:
            raise Unsupported(f"{name} {bits!r}")
        setattr(o, n_attr, len(bits))
        for i, b in enumerate(bits):
            arr[i] = _int(b, name, -1, 63)
    hb = a["handshake_bit"]
    o.handshake_bit = -1 if hb is None else _int(hb, "handshake_bit", -1, 63)
    prefix = a["label_prefix"]
    if not isinstance(prefix, str) or "\0" in prefix:
        raise Unsupported(f"label_prefix {prefix!r}")
    prefix_b = prefix.encode("utf-8", "surrogatepass")      # f-strings take any str (a lone surrogate too)
    kw_ = _key_array(_key_words(seed))
    _, ws, res, ws_p, res_p = _bufs(lib)
    size = _TEXT0
    while True:
        text = _text_buf(size)
        rc = lib.fg_gen_text(ctypes.byref(o), kw_, len(kw_), prefix_b, ws_p, res_p, text, size)
        if rc != TEXT_OVERFLOW:
            break
        size *= 4
        if size > (1 << 28):
            raise Unsupported("program text too long")
    if rc != OK:
        raise Unsupported(f"fastgen status {rc}")
    src = ctypes.string_at(text, res.ntext).decode("utf-8", "surrogatepass")
    uses = _uses(res)
    if words:
        w = res.words[:res.nwords] if res.enc_status == OK else None
        return src, uses, w
    return src, uses


def rng_script(seed, script, state=None):
    """Run a script of random.Random calls on the C core (fastgen.c
    fg_rng_script documents the op codes) -> (values, state) where values is
    None when a call raises; state is getstate()[1] afterwards. The generator
    is random.Random(seed), or, given state (getstate()[1]: 624 words and the
    index), one set to it (seed is then not used)."""
    lib = _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    sc = (ctypes.c_int64 * max(1, len(script)))(*script)
    cap = 1 << 16
    out = (ctypes.c_int64 * cap)()
    st = (ctypes.c_uint32 * 625)()
    if state is None:
        key = _key_array(_key_words(seed))
        n = lib.fg_rng_script(key, len(key), sc, len(script), out, cap, st)
    else:
        if len(state) != 625:
            raise ValueError("state: 625 words (getstate()[1])")
        n = lib.fg_rng_script_state((ctypes.c_uint32 * 625)(*state), sc, len(script), out, cap, st)
    if n == -2:
        raise ValueError("malformed script, output overflow, or a call beyond the port's ranges")
    vals = None if n < 0 else out[:n]
    return vals, tuple(st)


def seed_states(seeds):
    """[random.Random(s).getstate()[1] for s in seeds] from the C seeding
    (the keys are seeded together, as make_program seeds its generators)."""
    lib = _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    keys = [_key_words(s) for s in seeds]
    flat = _key_array([w for k in keys for w in k])
    lens = (ctypes.c_int32 * max(1, len(keys)))(*[len(k) for k in keys])
    states = (ctypes.c_uint32 * (625 * max(1, len(keys))))()
    if lib.fg_seed_states(flat, lens, len(keys), states) != len(keys):
        raise ValueError("fg_seed_states failed")
    return [tuple(states[625 * t:625 * (t + 1)]) for t in range(len(keys))]


def op_table():
    """[(name, base word, slots)] of the C op table (the test compares it with isa)."""
    lib = _get()
    if lib is None:
        raise Unsupported(f"fastgen unavailable: {_reason}")
    return [(lib.fg_op_name(i).decode(), lib.fg_op_base(i), lib.fg_op_nslots(i)) for i in range(lib.fg_nops())]


# --------------------------------------------------------------------------
# CLI: big equivalence runs, timing
# --------------------------------------------------------------------------

def parse_seeds(s):
    """"1-100,200,5+3,-7..-5,4294967296+10" -> seeds: A-B (non-negative,
    inclusive), A..B (any signs, inclusive), A+N (N seeds from A), or A."""
    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if ".." in part:
            a, b = part.split("..")
            out.extend(range(int(a), int(b) + 1))
        elif "+" in part[1:]:
            k = part.index("+", 1)
            a, n = int(part[:k]), int(part[k + 1:])
            out.extend(range(a, a + n))
        elif "-" in part[1:]:
            k = part.index("-", 1)
            out.extend(range(int(part[:k]), int(part[k + 1:]) + 1))
        else:
            out.append(int(part))
    return out


def parse_ops(s):
    if s == "all":
        return tuple(ALL_OPS)
    if s in ("", "none"):
        return ()
    return tuple(x for x in s.split(",") if x)


def check_one(seed, length, ops, h2c, threads, stim_on):
    """Compare fastgen with the reference on one seed:
    ("ok" | "error" | "unsupported" | "mismatch", details)."""
    lib = _get()
    try:
        fast = _make(lib, seed, length, ops, h2c, threads, stim_on, want_text=True)
        ferr = None
    except Unsupported as e:
        return "unsupported", str(e)
    except AssertionError as e:
        fast, ferr = None, e
        # the text is produced even when the layout check fails: compare it too
        rc, res, fsrc = _run(lib, seed, length, ops, h2c, threads, stim_on, want_text=True)
    try:
        ref = reference_program(seed, length, ops, h2c, threads, stim_on)
        rerr = None
    except Exception as e:           # noqa: BLE001 (any reference failure is compared)
        ref, rerr = None, e
    if ferr is not None or rerr is not None:
        if ferr is not None and rerr is not None and repr(ferr) == repr(rerr):
            # the same AssertionError: the generated text must still agree
            rsrc = _ref_src(seed, length, ops, h2c, threads, stim_on)
            if fsrc != rsrc:
                return "mismatch", f"seed {seed}: both raise {ferr!r}, but src: {text_diff(fsrc, rsrc)}"
            return "error", repr(ferr)
        fa = repr(ferr) if ferr is not None else "ok"
        ra = repr(rerr) if rerr is not None else "ok"
        return "mismatch", f"seed {seed}: fastgen {fa} / reference {ra}"
    d = diff(fast, ref, text=True)
    if d:
        return "mismatch", f"seed {seed}: " + "; ".join(d)
    return "ok", ""


def _ref_src(seed, length, ops, h2c, threads, stim_on):
    """gen.py's text for make_program's configuration (no assembly)."""
    ops = set(ops)
    if threads == 1:
        return Gen(seed, length, h2c_words=h2c, phase_exact=True, stim=stim_on, **gen_kwargs(ops)).generate()
    ops0 = ops - {"ser_slave"}
    if seed % 2 == 0:
        q = random.Random(seed ^ 0xF1F0).randint(0, h2c)
        fifo0 = dict(fifo_quota=(q, FIFO_DEPTH // 2))
        fifo1 = dict(fifo_quota=(h2c - q, FIFO_DEPTH - FIFO_DEPTH // 2))
    else:
        fifo0 = fifo1 = dict(blocking_fifo=False)
    src0 = Gen(seed, length, h2c_words=h2c, phase_exact=True, label_prefix="L", ser_units=(0,), sig_bits=(0, 1, 2),
               handshake_bit=3, wait_bits=(7,), stim=stim_on, **fifo0, **gen_kwargs(ops0)).generate()
    src1 = Gen(seed ^ 0x7E1, max(8, length // 2), h2c_words=0, phase_exact=True, label_prefix="T1L", ser_units=(1,),
               sig_bits=(4, 5, 6), handshake_bit=7, wait_bits=(3,), stim=stim_on, **fifo1,
               **gen_kwargs(ops0)).generate()
    return src0 + f"\n.org {T1_ORG:#x}\n" + src1


def _check_chunk(args):
    seeds, length, ops, h2c, threads, stim_on, max_diffs = args
    counts = {"ok": 0, "error": 0, "unsupported": 0, "mismatch": 0}
    diffs = []
    for s in seeds:
        kind, det = check_one(s, length, ops, h2c, threads, stim_on)
        counts[kind] += 1
        if kind in ("mismatch", "unsupported") and len(diffs) < max_diffs:
            diffs.append(f"{kind}: {det}" if kind == "unsupported" else det)
    return counts, diffs


def _init_worker(ignore_reference=False):
    _set_ignore_reference(ignore_reference)
    if not available():
        raise RuntimeError(f"fastgen unavailable: {reason()}")


def _set_ignore_reference(on):
    global _ignore_reference
    if on and not _ignore_reference:
        _ignore_reference = True
        if _tried and _lib is None:
            _reset()


def run_check(seeds, length=60, ops=ALL_OPS, h2c=3, threads=2, stim_on=True, processes=4, chunk=1000,
              max_diffs=5, progress=True, ignore_reference=False):
    """Compare fastgen with reference_program (and the generated text with
    gen.py's) on every seed, in parallel processes: (counts, first diffs).
    ignore_reference: load fastgen even when the reference differs from
    REFERENCE (checking a port brought up to date before recording it)."""
    import multiprocessing as mp
    _set_ignore_reference(ignore_reference)
    if not available():
        raise RuntimeError(f"fastgen unavailable: {reason()}")
    seeds = list(seeds)
    tasks = [(seeds[i:i + chunk], length, tuple(ops), h2c, threads, stim_on, max_diffs)
             for i in range(0, len(seeds), chunk)]
    total = {"ok": 0, "error": 0, "unsupported": 0, "mismatch": 0}
    diffs = []
    t0 = time.perf_counter()
    done = 0
    if processes <= 1:
        results = map(_check_chunk, tasks)
        pool = None
    else:
        pool = mp.get_context("spawn").Pool(processes, initializer=_init_worker, initargs=(ignore_reference,))
        results = pool.imap_unordered(_check_chunk, tasks)
    try:
        for counts, d in results:
            for k, v in counts.items():
                total[k] += v
            diffs.extend(d[:max(0, max_diffs - len(diffs))])
            done += sum(counts.values())
            if progress:
                print(f"  {done}/{len(seeds)} seeds, {time.perf_counter() - t0:.0f} s: {total}", file=sys.stderr,
                      flush=True)
    finally:
        if pool is not None:
            pool.close()
            pool.join()
    return total, diffs


def bench(n=2000, length=60, h2c=3, threads=2, stim_on=True, start=1, reps=5):
    """Per-program microseconds, the median over reps interleaved repetitions
    (each on its own block of n seeds, the methods in rotating order): fastgen
    (list words, numpy words, the bare C call), the old fast path
    (pipeline.make_program: gen.py + fastasm), gen.py alone, and the reference
    (gen.py + tools.tempo.asm; blocks of max(100, n // 10) seeds)."""
    import statistics
    from . import pipeline
    lib = _get()
    methods = {}
    if lib is not None:
        ws, res_p = _bufs(lib)[3:]
        flags = _flags(ALL_OPS)
        stim = 1 if stim_on else 0
        methods["fastgen, C call only"] = lambda s: lib.fg_make_program(s, None, None, length, flags, h2c, threads,
                                                                        stim, ws, res_p, None, 0)
        methods["fastgen.make_program (numpy words)"] = lambda s: _make(lib, s, length, ALL_OPS, h2c, threads,
                                                                        stim_on, True)
        methods["fastgen.make_program (list words)"] = lambda s: _make(lib, s, length, ALL_OPS, h2c, threads,
                                                                       stim_on)
    methods["pipeline.make_program (gen.py + fastasm)"] = lambda s: pipeline.make_program(s, length, ALL_OPS, h2c,
                                                                                          threads, stim_on)
    methods["gen.py alone"] = lambda s: _ref_src(s, length, ALL_OPS, h2c, threads, stim_on)
    methods["reference (gen.py + tools.tempo.asm)"] = lambda s: reference_program(s, length, ALL_OPS, h2c, threads,
                                                                                  stim_on)

    def t(fn, seeds):
        t0 = time.perf_counter()
        for s in seeds:
            try:
                fn(s)
            except AssertionError:
                pass
        return (time.perf_counter() - t0) / len(seeds) * 1e6

    names = list(methods)
    for name in names:                         # warm up (fastasm's line cache, the library)
        t(methods[name], range(start, start + 50))
    times = {name: [] for name in names}
    s0 = start + 50
    for rep in range(reps):
        order = names[rep % len(names):] + names[:rep % len(names)]
        for name in order:
            m = n if not name.startswith("reference") else max(100, n // 10)
            times[name].append(t(methods[name], range(s0, s0 + m)))
        s0 += n
    return {name: statistics.median(v) for name, v in times.items()}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lanes.fastgen", description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", metavar="SEEDS", help="compare with the reference on SEEDS (1-100, -5..5, 2**32: "
                    "4294967296+100, comma separated)")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--h2c", type=int, default=3)
    ap.add_argument("--ops", default="all", help="'all', 'none' or a comma list of " + ",".join(ALL_OPS))
    ap.add_argument("--no-stim", action="store_true")
    ap.add_argument("--processes", type=int, default=4, help="parallel processes (default 4)")
    ap.add_argument("--chunk", type=int, default=1000)
    ap.add_argument("--max-diffs", type=int, default=5)
    ap.add_argument("--allow-unsupported", action="store_true", help="--check: exit 0 although fastgen declined "
                    "seeds (by default a declined seed, which was not compared, fails the check)")
    ap.add_argument("--bench", action="store_true", help="per-program times of the C path and the Python paths")
    ap.add_argument("--n", type=int, default=2000, help="--bench: seeds per block")
    ap.add_argument("--reps", type=int, default=5, help="--bench: interleaved blocks per method")
    ap.add_argument("--info", action="store_true", help="availability and the library's path")
    ap.add_argument("--fingerprint", action="store_true", help="the reference's fingerprint now, against "
                    "fastgen.REFERENCE (record it there once --check passes on a port brought up to date)")
    a = ap.parse_args(argv)
    if a.fingerprint:
        fp = reference_fingerprint()
        print("REFERENCE = {")
        for k, v in fp.items():
            note = "" if REFERENCE.get(k) == v else f"  # changed: recorded {REFERENCE.get(k)}"
            print(f"    {k!r}: {v!r},{note}")
        print("}")
        return 0 if fp == REFERENCE else 1
    if a.info or not (a.check or a.bench):
        print(f"available: {available()}  library: {library_path()}  reason: {reason()}")
        if not (a.check or a.bench):
            return 0 if available() else 1
    if a.bench:
        print(f"per-program time, median of {a.reps} interleaved blocks of {a.n} seeds (threads={a.threads} "
              f"len={a.len} h2c={a.h2c}):")
        for k, v in bench(a.n, a.len, a.h2c, a.threads, not a.no_stim, reps=a.reps).items():
            print(f"  {k:45s} {v:9.1f} us")
    if a.check:
        _set_ignore_reference(True)
        if not available():
            print(f"lanes.fastgen: cannot check, fastgen is unavailable: {reason()}", file=sys.stderr)
            return 1
        seeds = parse_seeds(a.check)
        ops = parse_ops(a.ops)
        t0 = time.perf_counter()
        total, diffs = run_check(seeds, a.len, ops, a.h2c, a.threads, not a.no_stim, a.processes, a.chunk,
                                 a.max_diffs, ignore_reference=True)
        cfg = (f"threads={a.threads} len={a.len} h2c={a.h2c} stim={'off' if a.no_stim else 'on'} "
               f"ops={','.join(ops) if ops != tuple(ALL_OPS) else 'all'}")
        print(f"fastgen check {a.check} ({len(seeds)} seeds; {cfg}): ok {total['ok']}, both raise "
              f"{total['error']}, unsupported {total['unsupported']}, mismatches {total['mismatch']} "
              f"({time.perf_counter() - t0:.1f} s; {Path(library_path()).name})")
        for d in diffs:
            print("  " + d)
        changed = [k for k, v in reference_fingerprint().items() if REFERENCE.get(k) != v]
        if changed:
            print(f"  the reference differs from fastgen.REFERENCE ({', '.join(changed)}): the harness does not use "
                  "fastgen until --fingerprint is recorded there")
        if total["unsupported"] and not a.allow_unsupported:
            print(f"  {total['unsupported']} seeds were not compared (fastgen declined them; the harness would use "
                  "gen.py): --allow-unsupported accepts that")
            return 1
        return 1 if total["mismatch"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
