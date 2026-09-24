"""The build machinery the C ports in lanes/ share (lanes.fastgen,
lanes.fastiss): compile one C source with the system C compiler into a cache
file, find it again, and fingerprint the Python reference a port follows.

A library is compiled with ``cc`` (or the port's ``$LANES_<NAME>_CC``) from
its source on stdin into ``<prefix>-<hash>.so``, the hash taken over the
source bytes, the compiler's identity (path and ``--version``), the platform
(OS version included), the flags and the port's ABI number. A build cached
under ``lanes/build/`` or ``$XDG_CACHE_HOME/lanes`` (``~/.cache/lanes``) is
used; otherwise it is compiled into the first of them that is writable, under
a temporary name renamed into place (processes starting together are safe;
temporaries of killed builds are swept after an hour). A compiler that does
not finish in time has its whole process group killed.

Each port keeps its own module-level wrappers (``_compiler``, ``_build_name``,
``_build`` ...) over these functions, so what it builds and how it is tested
stay the port's own; everything here takes its parameters explicitly.
"""
from __future__ import annotations

import ast
import hashlib
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

__all__ = ["Unavailable", "cache_dirs", "compiler", "build_name", "sweep", "run_compiler", "build",
           "top_level_source", "fingerprint"]


class Unavailable(Exception):
    """The library cannot be used (no compiler, a failed build, load or
    self-test, a changed reference, or disabled); quiet: an explicit choice,
    not reported on stderr."""

    def __init__(self, msg, quiet=False):
        super().__init__(msg)
        self.quiet = quiet


def cache_dirs():
    """The cache directories, searched in this order: lanes/build, then
    $XDG_CACHE_HOME/lanes (~/.cache/lanes)."""
    yield Path(__file__).resolve().parent / "build"
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    yield Path(base) / "lanes"


def compiler(env_var):
    """(path, identity bytes) of the C compiler: $env_var or cc on PATH."""
    cc = os.environ.get(env_var) or shutil.which("cc")
    if not cc:
        raise Unavailable("no C compiler (cc not found on PATH)")
    try:
        ver = subprocess.run([cc, "--version"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unavailable(f"C compiler {cc!r} not usable: {e}")
    if ver.returncode != 0:
        raise Unavailable(f"C compiler {cc!r} not usable: --version exited with {ver.returncode}")
    return cc, ver.stdout + ver.stderr


def build_name(src_path, prefix, get_compiler, cflags, abi):
    """(compiler, source bytes, cache file name): the name hashes the source, the
    compiler's identity, the platform, the flags and the ABI."""
    try:
        src = Path(src_path).read_bytes()
    except OSError as e:
        raise Unavailable(f"cannot read {src_path}: {e}")
    cc, ident = get_compiler()
    h = hashlib.sha256()
    for part in (src, cc.encode(), ident, sys.platform.encode(), platform.machine().encode(),
                 platform.platform().encode(), " ".join(cflags).encode(), str(abi).encode()):
        h.update(part)
        h.update(b"\0")
    return cc, src, f"{prefix}-{h.hexdigest()[:24]}{'.dll' if sys.platform == 'win32' else '.so'}"


def sweep(d, prefix, stale):
    """Remove temporary files that builds killed mid-compile left in d (SIGKILL, a
    worker's os._exit, a compiler still writing after its parent went), once they
    are `stale` seconds old."""
    now = time.time()
    try:
        tmps = list(d.glob(f".{prefix}-*.tmp"))
    except OSError:
        return
    for f in tmps:
        try:
            if now - f.stat().st_mtime > stale:
                f.unlink()
        except OSError:
            pass


def run_compiler(cmd, src, timeout):
    """Run cmd with src on stdin -> (returncode, output); on a timeout the compiler's
    whole process group (driver, cc1, ld) is killed, not only the driver."""
    posix = os.name == "posix"
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=posix)
    except OSError as e:
        raise Unavailable(f"build failed: {' '.join(cmd)}: {e}")
    try:
        out, _ = p.communicate(src, timeout=timeout)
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
            raise Unavailable(f"build failed: {' '.join(cmd)}: no result after {timeout} s")
        raise
    return p.returncode, out


def build(get_name, get_dirs, sweep_dir, compile_, cflags):
    """The compiled library's path: a build cached in any of the cache directories
    (get_dirs()), or one compiled now into the first writable one. get_name() ->
    (compiler, source bytes, file name); sweep_dir(d); compile_(cmd, src) ->
    (returncode, output)."""
    cc, src, name = get_name()
    dirs = list(get_dirs())
    for d in dirs:
        if (d / name).is_file():
            sweep_dir(d)
            return d / name
    errors = []
    for d in dirs:
        path = d / name
        try:
            d.mkdir(parents=True, exist_ok=True)
            sweep_dir(d)
            tmp = d / f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            with open(tmp, "xb"):          # writable? (mkdir succeeds on an existing read-only directory)
                pass
        except OSError as e:
            errors.append(f"{d}: {e}")
            continue
        try:
            # the bytes hashed above, from stdin: an edit saved meanwhile is not cached under this name
            cmd = [cc, *cflags, "-x", "c", "-o", str(tmp), "-"]
            rc, out = compile_(cmd, src)
            if rc != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                tail = out.decode(errors="replace").strip().splitlines()[-8:]
                raise Unavailable(f"build failed ({' '.join(cmd)}): " + " | ".join(tail))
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
    raise Unavailable("no writable cache directory for the build: " + "; ".join(errors))


def top_level_source(data, names):
    """The source of the top-level functions / classes / assignments called names
    (bytes; the last definition of a name wins); a dotted name Class.member is a
    method or class-level assignment of a top-level class."""
    text = data.decode()
    tree = ast.parse(text)

    def hit(node, n):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return node.name == n
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            return any(isinstance(x, ast.Name) and x.id == n for t in targets for x in ast.walk(t))
        return False

    parts = []
    for n in names:
        seg = None
        if "." in n:
            cls, member = n.split(".", 1)
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == cls:
                    for sub in node.body:
                        if hit(sub, member):
                            seg = ast.get_source_segment(text, sub)
        else:
            for node in tree.body:
                if hit(node, n):
                    seg = ast.get_source_segment(text, node)
        parts.append(f"{n}: {seg}")
    return "\n".join(parts).encode()


def fingerprint(sources):
    """{key: sha256[:16]} of the reference code as it is now. sources: {key:
    (path getter, names or None)}: the whole file (names None) or the
    top_level_source of the names in it."""
    out = {}
    for key, (get_path, names) in sources.items():
        try:
            data = Path(get_path()).read_bytes()
            if names is not None:
                data = top_level_source(data, names)
            out[key] = hashlib.sha256(data).hexdigest()[:16]
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError, ImportError, TypeError) as e:
            out[key] = f"unreadable ({type(e).__name__})"
    return out
