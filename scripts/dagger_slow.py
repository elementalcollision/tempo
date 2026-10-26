#!/usr/bin/env python3
"""Run the tempo-slow workflow (.github/workflows/tempo-slow.yaml) on a local
Dagger engine instead of GitHub's runners.

Mirrors the workflow's two jobs:

  slow-sweeps  python -m pytest test/tempo_tb/tests -q --runslow --shard K/N
               for K in 0..N-1 (the workflow uses N=8; --shards sets N here)
  icarus       make -C test NO_DUMP=yes COCOTB_TEST_MODULES=<module>
               COCOTB_RESULTS_FILE=results_<module>.xml
               for every module in the workflow's matrix

Every job is its own `dagger` CLI process against the local engine, all at
once unless --parallel caps them. They share one cached base container
(ubuntu:24.04, apt python3 + venv + pip + make + build-essential + iverilog,
a venv with test/requirements.txt), so only the first run pays for it; the
test steps get a fresh run id every invocation and always run.

By default the tree under test is `git archive <ref>` (--ref, default HEAD),
i.e. exactly what CI would check out; --source DIR takes a directory as it is
(uncommitted edits included, git-ignored files left out) for experiments.

Standard library only. Usage:

    python3 scripts/dagger_slow.py                       # HEAD, everything, 24 shards
    python3 scripts/dagger_slow.py --shards 8            # the workflow's own sharding
    python3 scripts/dagger_slow.py --select peer:0/64 --select icarus:test_system
    python3 scripts/dagger_slow.py --parallel 18 --out DIR

Writes <out>/report.md (printed at the end), <out>/results.json and one
directory per job under <out>/jobs/ with the test log, the exit status, the
JUnit file (Icarus jobs) and dagger's own progress log. Exit status: 0 all
jobs passed (and, for a full run, the shard totals equal the collection
count), 1 a job failed or the totals differ, 2 setup error, 130 interrupted.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

WORKFLOW = ".github/workflows/tempo-slow.yaml"
BASE_IMAGE = "ubuntu:24.04"
APT_PACKAGES = "python3 python3-venv python3-pip python3-dev build-essential make iverilog"
UBUNTU_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DEFAULT_SHARDS = 24
HEARTBEAT_S = 300

# The commands the workflow runs, as templates; the workflow text is checked
# against them (check_workflow) so a changed workflow cannot silently drift
# away from what this script runs.
PEER_CMD = "python -m pytest test/tempo_tb/tests -q --runslow --shard {k}/{n}"
COLLECT_CMD = "python -m pytest test/tempo_tb/tests --collect-only -q --runslow"
ICARUS_CMD = ("make -C test NO_DUMP=yes COCOTB_TEST_MODULES={m} "
              "COCOTB_RESULTS_FILE=results_{m}.xml")
PIP_CMD = "pip install -r test/requirements.txt"
APT_CMD = "sudo apt-get update && sudo apt-get install -y iverilog"

# Runs inside the container around every test command. "$@" is the command.
# The output is teed (live in dagger's progress log) and kept in /out/log.txt;
# the command's exit status goes to /out/exit, so a failing test never fails
# the exec and nothing is lost; JUnit files are copied out the way the
# workflow's upload step globs them (test/**/results*.xml).
WRAPPER = (
    'mkdir -p /out/xml; date +%s.%N > /out/start; '
    '( "$@"; echo $? > /out/exit ) 2>&1 | tee /out/log.txt; '
    'date +%s.%N > /out/end; '
    'find /src/test -name "results*.xml" -exec cp --parents {} /out/xml/ \\; ; '
    'exit 0'
)

# What `--source DIR` leaves out of a non-git directory (a git directory is
# filtered by its own ignore rules instead).
JUNK_DIRS = (".git", ".claude", ".venv", "__pycache__", "sim_build", ".pytest_cache", "node_modules")

VERSIONS_SCRIPT = (
    'echo "python=$(python --version 2>&1)"; '
    'echo "pytest=$(python -m pytest --version 2>&1)"; '
    'echo "cocotb=$(cocotb-config --version 2>&1)"; '
    'echo "pyyaml=$(python -c "import yaml; print(yaml.__version__)" 2>&1)"; '
    'echo "icarus=$(iverilog -V 2>&1 | head -n 1)"; '
    'echo "make=$(make --version 2>&1 | head -n 1)"; '
    'echo "arch=$(uname -m)"'
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
PYTEST_SUMMARY_RE = re.compile(
    r"^(?:=+ )?((?:\d+ [A-Za-z]+(?:, )?)+) in ([\d.]+)s(?: \(([\d:]+)\))?(?: =+)?$")
PYTEST_NONE_RE = re.compile(r"^(?:=+ )?no tests ran in ([\d.]+)s")
COLLECTED_RE = re.compile(r"(\d+)(?:/(\d+))? tests? collected")


class SetupError(Exception):
    pass


def q(s: str) -> str:
    return shlex.quote(s)


def fmt_dur(s: float | None) -> str:
    if s is None:
        return "n/a"
    if s < 60:
        return f"{s:.1f} s"
    t = int(round(s))
    return f"{t // 3600}:{(t // 60) % 60:02d}:{t % 60:02d}"


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def read_text(path: Path) -> str | None:
    try:
        return ANSI_RE.sub("", path.read_text(errors="replace"))
    except OSError:
        return None


def read_num(path: Path, cast):
    t = read_text(path)
    try:
        return cast(t.strip()) if t else None
    except ValueError:
        return None


# ---------------------------------------------------------------- source tree

def git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise SetupError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout


def repo_root(repo: str | None) -> Path:
    where = Path(repo) if repo else Path(__file__).resolve().parent
    p = subprocess.run(["git", "-C", str(where), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise SetupError(f"{where} is not inside a git work tree (needed for --ref); "
                         "use --repo DIR or --source DIR")
    return Path(p.stdout.strip())


@dataclass
class Source:
    label: str          # what the report prints: "<ref> (<sha>)" or "source <name>"
    path: Path          # the extracted tree handed to the containers
    note: str = ""


def extract_ref(ref: str, repo: str | None, dest: Path) -> Source:
    root = repo_root(repo)
    sha = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    dest.mkdir(parents=True)
    tar_path = dest.parent / "source.tar"
    with open(tar_path, "wb") as fh:
        p = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", sha], stdout=fh,
                           stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise SetupError(f"git archive {sha} failed: {p.stderr.decode(errors='replace').strip()}")
    with tarfile.open(tar_path) as tf:
        try:
            tf.extractall(dest, filter="data")
        except TypeError:  # Python < 3.12 has no extraction filters
            tf.extractall(dest)
    tar_path.unlink()
    note = ""
    if ref == "HEAD" and git(root, "status", "--porcelain", "--untracked-files=no").strip():
        note = ("the work tree has uncommitted changes to tracked files; this run tests the committed "
                "tree (use --source to test the work tree)")
    return Source(f"{ref} ({sha})" if ref != sha else sha, dest, note)


def snapshot_dir(src: Path, dest: Path) -> Source:
    """Copy a directory as it is: git-ignored files left out (or, outside git, the usual junk)."""
    if not src.is_dir():
        raise SetupError(f"--source {src}: not a directory")
    dest.mkdir(parents=True)
    inside = subprocess.run(["git", "-C", str(src), "rev-parse", "--is-inside-work-tree"],
                            capture_output=True, text=True)
    if inside.returncode == 0 and inside.stdout.strip() == "true":
        listing = subprocess.run(
            ["git", "-C", str(src), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True).stdout.decode()
        for rel in filter(None, listing.split("\0")):
            s = src / rel
            if not (s.exists() or s.is_symlink()):
                continue  # deleted in the work tree, still in the index
            d = dest / rel
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d, follow_symlinks=False)
    else:
        shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(*JUNK_DIRS))
    return Source(f"source {src.name} (directory as it is, not a commit)", dest)


# ------------------------------------------------------------------- workflow

def read_workflow(tree: Path) -> str:
    wf = tree / WORKFLOW
    if not wf.is_file():
        raise SetupError(f"{WORKFLOW} not found in the tree under test")
    return wf.read_text()


def parse_modules(text: str) -> list[str]:
    lines = [ln for ln in text.splitlines() if re.match(r"^\s*module:\s*\[", ln)]
    if len(lines) != 1:
        raise SetupError(f"{WORKFLOW}: expected exactly one 'module: [...]' matrix line, found {len(lines)}")
    inner = re.match(r"^\s*module:\s*\[(.*)\]\s*(?:#.*)?$", lines[0])
    if not inner:
        raise SetupError(f"{WORKFLOW}: cannot parse the matrix line: {lines[0].strip()}")
    mods = [m.strip() for m in inner.group(1).split(",") if m.strip()]
    if not mods or not all(re.fullmatch(r"[A-Za-z0-9_]+", m) for m in mods):
        raise SetupError(f"{WORKFLOW}: the matrix line does not hold plain module names: {lines[0].strip()}")
    if len(set(mods)) != len(mods):
        raise SetupError(f"{WORKFLOW}: duplicate modules in the matrix: {mods}")
    return mods


def check_workflow(text: str) -> int:
    """The commands this script runs must still be the workflow's. Returns the workflow's shard count."""
    runs = [ln.split("run:", 1)[1].strip() for ln in text.splitlines() if re.match(r"^\s*run:", ln)]
    runs = [re.sub(r"--shard \$\{\{ matrix\.shard \}\}/\d+", "--shard {k}/{n}", r) for r in runs]
    runs = [r.replace("${{ matrix.module }}", "{m}") for r in runs]
    missing = [w for w in (PEER_CMD, ICARUS_CMD, PIP_CMD, APT_CMD) if w not in runs]
    if missing:
        raise SetupError(f"{WORKFLOW} no longer runs {missing}; update scripts/dagger_slow.py to match it")
    m = re.search(r"--shard \$\{\{ matrix\.shard \}\}/(\d+)", text)
    return int(m.group(1)) if m else 0


# ------------------------------------------------------------------ selection

@dataclass
class Job:
    jid: str                       # "peer:3/24", "icarus:test_system", "collect"
    kind: str                      # peer | icarus | collect
    cmd: str                       # the command run in the container
    k: int | None = None
    n: int | None = None
    module: str | None = None
    # outcome
    status: str = "PENDING"        # PASS | FAIL
    reasons: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    expected: int | None = None    # expected test count (shard size / decorator count)
    run_s: float | None = None     # in-container wall time of the test command
    wall_s: float | None = None    # the dagger process, start to end
    dagger_rc: int | None = None
    exit_code: int | None = None   # the test command's exit status
    timed_out: bool = False
    detail: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def dirname(self) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", self.jid).strip("_")


def parse_select(sels: list[str], modules: list[str], shards: int) -> tuple[list[tuple[int, int]], list[str]]:
    peers: list[tuple[int, int]] = []
    icarus: list[str] = []
    for s in sels:
        kind, _, rest = s.partition(":")
        if kind == "peer":
            if rest in ("", "all"):
                peers += [(k, shards) for k in range(shards)]
                continue
            m = re.fullmatch(r"(\d+)/(\d+)", rest)
            if not m or not 0 <= int(m.group(1)) < int(m.group(2)):
                raise SetupError(f"--select {s}: expected peer:K/N with 0 <= K < N, or peer")
            peers.append((int(m.group(1)), int(m.group(2))))
        elif kind == "icarus":
            if rest in ("", "all"):
                icarus += modules
            elif rest in modules:
                icarus.append(rest)
            else:
                raise SetupError(f"--select {s}: not a module of the workflow matrix: {', '.join(modules)}")
        else:
            raise SetupError(f"--select {s}: expected peer[:K/N] or icarus[:MODULE]")
    return list(dict.fromkeys(peers)), list(dict.fromkeys(icarus))


def full_peer_n(peers: list[tuple[int, int]]) -> int | None:
    """N if the peer jobs are exactly the shards 0..N-1 of one N (then the totals can be checked)."""
    ns = {n for _, n in peers}
    if len(ns) == 1:
        n = ns.pop()
        if {k for k, _ in peers} == set(range(n)) and len(peers) == n:
            return n
    return None


def build_jobs(peers: list[tuple[int, int]], icarus: list[str]) -> list[Job]:
    jobs: list[Job] = []
    if peers:
        jobs.append(Job("collect", "collect", COLLECT_CMD))
    jobs += [Job(f"icarus:{m}", "icarus", ICARUS_CMD.format(m=m), module=m) for m in icarus]
    jobs += [Job(f"peer:{k}/{n}", "peer", PEER_CMD.format(k=k, n=n), k=k, n=n) for k, n in peers]
    return jobs


# ---------------------------------------------------------------- dagger shell

def base_pipeline(image_ref: str, requirements: Path) -> str:
    """The cached base: everything the workflow does before it runs a test."""
    steps = [
        "container",
        f"from {q(image_ref)}",
        "with-env-variable LANG C.UTF-8",
        "with-exec -- apt-get update",
        f"with-exec -- env DEBIAN_FRONTEND=noninteractive apt-get install -y {APT_PACKAGES}",
        f"with-file /tmp/requirements.txt $(host | file {q(str(requirements))})",
        "with-exec -- python3 -m venv /opt/venv",
        "with-env-variable VIRTUAL_ENV /opt/venv",
        f"with-env-variable PATH {q('/opt/venv/bin:' + UBUNTU_PATH)}",
        f"with-exec -- {PIP_CMD.replace('test/requirements.txt', '/tmp/requirements.txt')}",
    ]
    return " | ".join(steps)


def job_script(job: Job, base: str, tree: Path, run_id: str, artifacts: Path) -> str:
    return " | ".join([
        base,
        f"with-directory /src $(host | directory {q(str(tree))})",
        "with-workdir /src",
        f"with-env-variable TEMPO_RUN_ID {q(run_id)}",   # busts the cache of everything after it
        f"with-exec --expect ANY -- sh -c {q(WRAPPER)} tempo-job {job.cmd}",
        "directory /out",
        f"export {q(str(artifacts))}",
    ])


def versions_script(base: str) -> str:
    return " | ".join([base, f"with-exec -- sh -c {q(VERSIONS_SCRIPT)}", "stdout"])


_procs_lock = threading.Lock()
_procs: list[subprocess.Popen] = []


def run_dagger(dagger: str, script: str, cwd: Path, timeout_s: float | None) -> tuple[int, float, bool]:
    """Run one `dagger -c SCRIPT` with cwd as its working directory (not the repo: dagger may drop a
    lock file there). stdout/stderr go to cwd/dagger.out and cwd/dagger.log.
    Returns (exit status, seconds, timed out)."""
    cwd.mkdir(parents=True, exist_ok=True)
    (cwd / "script.dsh").write_text(script + "\n")
    env = dict(os.environ, DAGGER_NO_NAG="1")
    t0 = time.monotonic()
    timed_out = False
    with open(cwd / "dagger.out", "wb") as so, open(cwd / "dagger.log", "wb") as se:
        proc = subprocess.Popen([dagger, "--progress", "plain", "-c", script], cwd=cwd, env=env,
                                stdout=so, stderr=se, stdin=subprocess.DEVNULL)
        with _procs_lock:
            _procs.append(proc)
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.terminate()
            try:
                rc = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
        finally:
            with _procs_lock:
                if proc in _procs:
                    _procs.remove(proc)
    return rc, time.monotonic() - t0, timed_out


def terminate_all() -> None:
    with _procs_lock:
        procs = list(_procs)
    for p in procs:
        try:
            p.terminate()
        except OSError:
            pass


def exec_spans(log: str) -> dict[str, str]:
    """From dagger's plain progress log: {withExec command text: CACHED | DONE | unknown}."""
    cmds: dict[str, str] = {}
    status: dict[str, str] = {}
    for ln in log.splitlines():
        m = re.match(r"^\s*(\d+)\s*:\s*withExec (.*)$", ln)
        if m:
            cmds[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^\s*(\d+)\s*:\s*Container\.withExec (CACHED|DONE)", ln)
        if m and (m.group(1) not in status or m.group(2) == "CACHED"):
            status[m.group(1)] = m.group(2)
    return {c: status.get(s, "unknown") for s, c in cmds.items()}


# ------------------------------------------------------------------- judging

def parse_pytest_summary(log: str) -> dict | None:
    for ln in reversed(log.splitlines()):
        ln = ln.strip()
        m = PYTEST_SUMMARY_RE.match(ln)
        if m:
            counts: dict[str, int] = {}
            for num, word in re.findall(r"(\d+) ([A-Za-z]+)", m.group(1)):
                word = {"errors": "error", "warning": "warnings"}.get(word, word)
                counts[word] = counts.get(word, 0) + int(num)
            return {"counts": counts, "line": ln}
        if PYTEST_NONE_RE.match(ln):
            return {"counts": {}, "line": ln}
    return None


PEER_KEYS = ("passed", "failed", "error", "xfailed", "xpassed", "skipped")


def ran_total(c: dict) -> int:
    return sum(c.get(k, 0) for k in PEER_KEYS)


def shard_size(total: int, k: int, n: int) -> int:
    """--shard K/N deals the collected tests round-robin: test i goes to shard i mod N."""
    return len(range(k, total, n))


def parse_junit(path: Path) -> dict:
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    failed = sum(1 for c in cases if c.find("failure") is not None)
    errors = sum(1 for c in cases if c.find("error") is not None)
    skipped = sum(1 for c in cases if c.find("skipped") is not None)
    attr_f = attr_e = 0
    for s in root.iter("testsuite"):
        attr_f += int(s.get("failures", "0") or 0)
        attr_e += int(s.get("errors", "0") or 0)
    failed, errors = max(failed, attr_f), max(errors, attr_e)
    return {"tests": len(cases), "failed": failed, "error": errors, "skipped": skipped,
            "passed": len(cases) - failed - errors - skipped}


def decorator_count(tree: Path, module: str) -> int | None:
    f = tree / "test" / "system" / f"{module}.py"
    if not f.is_file():
        return None
    return len(re.findall(r"^@cocotb\.test\b", f.read_text(errors="replace"), re.M))


def tail(text: str | None, n: int) -> str:
    return "\n".join((text or "").rstrip().splitlines()[-n:])


def judge(job: Job, jobdir: Path, tree: Path, collect_total: int | None) -> None:
    """Fill in the job's status from what it left behind. Any doubt is a FAIL."""
    art = jobdir / "artifacts"
    log = read_text(art / "log.txt")
    job.exit_code = read_num(art / "exit", int)
    t0, t1 = read_num(art / "start", float), read_num(art / "end", float)
    job.run_s = (t1 - t0) if (t0 is not None and t1 is not None) else None
    fail: list[str] = []
    if job.timed_out:
        fail.append("timed out and was killed")
    if job.dagger_rc != 0:
        err = tail(read_text(jobdir / "dagger.log"), 8).replace("\n", " | ")
        fail.append(f"dagger exited {job.dagger_rc}: {err}")
    if log is None:
        fail.append("no test log was exported")
    if job.exit_code is None:
        fail.append("no exit status was recorded (the test command did not finish)")
    elif job.exit_code != 0:
        fail.append(f"{job.cmd.split()[0]} exited {job.exit_code}")

    # the test step must have run, not been served from dagger's cache
    st = [v for c, v in exec_spans(read_text(jobdir / "dagger.log") or "").items() if "tempo-job" in c]
    if "CACHED" in st:
        fail.append("the test step was served from dagger's cache, not run")
    elif not st:
        job.notes.append("cache status of the test step not found in dagger's log")

    if job.kind == "collect":
        m = COLLECTED_RE.search(log or "")
        if m:
            job.counts = {"collected": int(m.group(2) or m.group(1))}
            job.detail = f"{job.counts['collected']} tests collected"
        else:
            fail.append("no 'N tests collected' line in the collection output")
    elif job.kind == "peer":
        s = parse_pytest_summary(log or "")
        if s is None:
            fail.append("pytest summary line missing")
        else:
            c = s["counts"]
            job.counts = {k: c.get(k, 0) for k in PEER_KEYS}
            job.counts["deselected"] = c.get("deselected", 0)
            job.detail = s["line"]
            if not c:
                fail.append(f"no tests ran: {s['line']}")
            if c.get("failed"):
                fail.append(f"{c['failed']} failed")
            if c.get("error"):
                fail.append(f"{c['error']} errors")
            if collect_total is not None and job.k is not None:
                job.expected = shard_size(collect_total, job.k, job.n)
                if ran_total(c) != job.expected:
                    fail.append(f"ran {ran_total(c)} tests, but shard {job.k}/{job.n} of {collect_total} "
                                f"collected holds {job.expected}")
    else:  # icarus
        xmls = sorted((art / "xml").rglob(f"results_{job.module}.xml")) if (art / "xml").is_dir() else []
        job.expected = decorator_count(tree, job.module)
        if len(xmls) != 1:
            fail.append(f"expected one results_{job.module}.xml, found {len(xmls)}")
        else:
            try:
                j = parse_junit(xmls[0])
            except (ET.ParseError, ValueError) as e:
                fail.append(f"JUnit file unreadable: {e}")
            else:
                job.counts = {k: j[k] for k in ("passed", "failed", "error", "skipped", "tests")}
                job.detail = (f"{j['tests']} tests: {j['passed']} passed, {j['failed']} failed, "
                              f"{j['error']} errors, {j['skipped']} skipped")
                if j["tests"] == 0:
                    fail.append("JUnit file holds no testcases")
                if j["failed"]:
                    fail.append(f"{j['failed']} failed in the JUnit file")
                if j["error"]:
                    fail.append(f"{j['error']} errors in the JUnit file")
                if job.expected is not None and j["tests"] != job.expected:
                    fail.append(f"{j['tests']} testcases in the JUnit file, {job.expected} @cocotb.test "
                                f"decorators in test/system/{job.module}.py")
    job.reasons = fail
    job.status = "FAIL" if fail else "PASS"


# -------------------------------------------------------------------- report

def report(ctx: dict, jobs: list[Job]) -> tuple[str, bool]:
    """Returns (markdown, ok)."""
    ok = all(j.status == "PASS" for j in jobs)
    peers = [j for j in jobs if j.kind == "peer"]
    collect = next((j for j in jobs if j.kind == "collect"), None)
    out: list[str] = []
    w = out.append
    w("# tempo-slow on a local Dagger engine")
    w("")
    w(f"- Tree: {ctx['source']}")
    if ctx.get("source_note"):
        w(f"- Note: {ctx['source_note']}")
    w(f"- Started: {ctx['started']}; finished: {ctx['finished']}")
    w(f"- Jobs: {len(jobs)} (peer-model shards {len(peers)}, Icarus modules "
      f"{sum(j.kind == 'icarus' for j in jobs)}, collection count {1 if collect else 0}); "
      f"parallel: {ctx['parallel']}")
    w(f"- Workflow: {WORKFLOW} (matrix: {ctx['workflow_shards']} shards, {len(ctx['modules'])} modules); "
      f"this run: {ctx['shards_text']}")
    w(f"- Dagger: {ctx['dagger_version']}; image {ctx['image_ref']}")
    v = ctx["versions"]
    w(f"- Versions in the container ({v.get('arch', '?')}): {v.get('python', '?')}; {v.get('pytest', '?')}; "
      f"cocotb {v.get('cocotb', '?')}; PyYAML {v.get('pyyaml', '?')}; {v.get('icarus', '?')}; {v.get('make', '?')}")
    w(f"- Base build: {fmt_dur(ctx['base_s'])} ({ctx['base_cache']})")
    w(f"- Run id (cache bust of the test steps): {ctx['run_id']}")
    w(f"- Wall time: jobs {fmt_dur(ctx['jobs_s'])}; whole script {fmt_dur(ctx['total_s'])}")
    w("")
    w("`run` is the test command inside its container; `wall` is the whole dagger process "
      "(connect, source upload, cache lookups, export). With no `--parallel` cap all jobs share the "
      "engine's CPUs at once, so `run` includes that contention.")
    w("")
    w("## Jobs")
    w("")
    w("| job | result | tests | expected | run | wall |")
    w("|---|---|---|---|---|---|")
    for j in jobs:
        c = j.counts
        if j.kind == "collect":
            tests = j.detail or "-"
        elif j.kind == "peer":
            tests = (", ".join(f"{c[k]} {k}" for k in PEER_KEYS if c.get(k)) or "-") if c else "-"
        else:
            tests = (f"{c['tests']}: " + ", ".join(f"{c[k]} {k}" for k in ("passed", "failed", "error", "skipped")
                                                  if c.get(k))) if c else "-"
        exp = str(j.expected) if j.expected is not None else "-"
        w(f"| {j.jid} | {j.status} | {tests} | {exp} | {fmt_dur(j.run_s)} | {fmt_dur(j.wall_s)} |")
    w("")
    if peers:
        w("## Peer-model shards")
        w("")
        tot = {k: sum(j.counts.get(k, 0) for j in peers) for k in PEER_KEYS}
        ran = sum(tot.values())
        w("| passed | failed | error | xfailed | xpassed | skipped | sum |")
        w("|---|---|---|---|---|---|---|")
        w("| " + " | ".join(str(tot[k]) for k in PEER_KEYS) + f" | {ran} |")
        w("")
        if ctx["full_n"] is not None:
            ct = collect.counts.get("collected") if collect else None
            if ct is None:
                w(f"All {ctx['full_n']} shards ran, but the collection count is unavailable: totals NOT verified.")
                ok = False
            elif ran == ct:
                w(f"All {ctx['full_n']} shards ran: {ran} = {ct} collected (`pytest --collect-only --runslow`).")
            else:
                w(f"TOTALS MISMATCH: all {ctx['full_n']} shards ran and sum to {ran}, but "
                  f"`pytest --collect-only --runslow` collects {ct}.")
                ok = False
        else:
            w("Partial selection: the totals are not compared with the collection count.")
        w("")
    ic = [j for j in jobs if j.kind == "icarus"]
    if ic:
        w("## Icarus modules")
        w("")
        w(f"{sum(j.status == 'PASS' for j in ic)} of {len(ic)} modules pass; "
          f"{sum(j.counts.get('tests', 0) for j in ic)} testcases in the JUnit files "
          f"({sum(j.counts.get('skipped', 0) for j in ic)} skipped).")
        w("")
    failed = [j for j in jobs if j.status != "PASS"]
    if failed:
        w("## Failures")
        w("")
        for j in failed:
            w(f"### {j.jid}")
            w("")
            for r in j.reasons:
                w(f"- {r}")
            w(f"- log: jobs/{j.dirname}/artifacts/log.txt; dagger: jobs/{j.dirname}/dagger.log")
            lg = read_text(Path(ctx["out"]) / "jobs" / j.dirname / "artifacts" / "log.txt")
            if lg:
                w("")
                w("```")
                w(tail(lg, 25))
                w("```")
            w("")
    notes = [(j.jid, n) for j in jobs for n in j.notes]
    if notes:
        w("## Notes")
        w("")
        for jid, n in notes:
            w(f"- {jid}: {n}")
        w("")
    w(f"## Result: {'PASS' if ok else 'FAIL'}")
    return "\n".join(out) + "\n", ok


# ---------------------------------------------------------------------- main

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run the tempo-slow workflow on a local Dagger engine.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="selectors for --select:\n"
               "  peer:K/N         one peer-model shard (K of N, 0-based; N need not equal --shards)\n"
               "  peer             all --shards peer-model shards\n"
               "  icarus:MODULE    one module of the workflow's matrix\n"
               "  icarus           all of them\n"
               "Jobs start in the order: collection count, Icarus modules (workflow order), peer shards.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ref", default="HEAD", help="git ref whose committed tree is tested (default HEAD)")
    g.add_argument("--source", metavar="DIR", help="test this directory as it is instead of a git ref")
    ap.add_argument("--repo", metavar="DIR",
                    help="git repository to take --ref from (default: the one this script is in)")
    ap.add_argument("--shards", type=int, default=DEFAULT_SHARDS,
                    help=f"peer-model shards when --select does not say (default {DEFAULT_SHARDS}; "
                         "the workflow itself uses 8)")
    ap.add_argument("--select", action="append", default=[], metavar="JOB",
                    help="run only these jobs (repeatable), e.g. peer:3/24 or icarus:test_system")
    ap.add_argument("--parallel", type=int, default=0, metavar="N",
                    help="run at most N jobs at once (default: all at once)")
    ap.add_argument("--timeout", type=float, default=0, metavar="MIN",
                    help="kill a job after MIN minutes and mark it FAIL (default: no limit)")
    ap.add_argument("--out", metavar="DIR",
                    help="run directory for logs and the report (default: dagger-slow-<timestamp> in "
                         "the system temp directory); must not exist or be empty")
    ap.add_argument("--dagger", default="dagger", help="the dagger CLI (default: dagger)")
    ap.add_argument("--dry-run", action="store_true", help="print the jobs and their dagger scripts, run nothing")
    a = ap.parse_args(argv)
    if a.shards < 1:
        ap.error("--shards must be at least 1")
    if a.parallel < 0 or a.timeout < 0:
        ap.error("--parallel and --timeout must not be negative")
    return a


def dagger_version(dagger: str) -> str:
    p = subprocess.run([dagger, "version"], capture_output=True, text=True,
                       env=dict(os.environ, DAGGER_NO_NAG="1"))
    lines = p.stdout.strip().splitlines() if p.returncode == 0 else []
    return lines[0].replace("version:", "").strip() if lines else "unknown"


def run(args: argparse.Namespace) -> int:
    t_script = time.monotonic()
    started = now_utc()
    dagger = shutil.which(args.dagger)
    if not dagger and not args.dry_run:
        raise SetupError(f"the dagger CLI ({args.dagger}) is not on PATH")
    out = Path(args.out).resolve() if args.out else \
        Path(tempfile.gettempdir()).resolve() / time.strftime("dagger-slow-%Y%m%d-%H%M%S")
    if out.exists() and any(out.iterdir()):
        raise SetupError(f"--out {out} exists and is not empty")
    out.mkdir(parents=True, exist_ok=True)

    src = snapshot_dir(Path(args.source).resolve(), out / "source") if args.source \
        else extract_ref(args.ref, args.repo, out / "source")
    say(f"tree: {src.label}")
    if src.note:
        say(f"note: {src.note}")

    wf = read_workflow(src.path)
    modules = parse_modules(wf)
    wf_shards = check_workflow(wf)
    peers, icarus = parse_select(args.select or ["peer", "icarus"], modules, args.shards)
    jobs = build_jobs(peers, icarus)
    full_n = full_peer_n(peers)
    shards_text = "selection " + ", ".join(args.select) if args.select else f"{args.shards} shards"
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
    parallel = args.parallel or len(jobs)
    timeout_s = args.timeout * 60 if args.timeout else None
    req = src.path / "test" / "requirements.txt"
    if not req.is_file():
        raise SetupError("test/requirements.txt not found in the tree under test")

    if args.dry_run:
        base = base_pipeline(BASE_IMAGE + "@DIGEST", req)
        print(f"# base + versions\n{versions_script(base)}\n")
        for j in jobs:
            print(f"# {j.jid}\n{job_script(j, base, src.path, run_id, out / 'jobs' / j.dirname / 'artifacts')}\n")
        return 0

    say(f"{len(jobs)} jobs ({len(peers)} peer shards, {len(icarus)} Icarus modules), parallel {parallel}; out {out}")

    # --- the base container: resolve the image once, build and probe it serially (timed)
    bdir = out / "base"
    rc, _, _ = run_dagger(dagger, f"container | from {BASE_IMAGE} | image-ref", bdir, 300)
    image_ref = (read_text(bdir / "dagger.out") or "").strip()
    if rc != 0 or "@sha256:" not in image_ref:
        raise SetupError(f"could not resolve {BASE_IMAGE} (dagger exit {rc}); see {bdir / 'dagger.log'}")
    base = base_pipeline(image_ref, req)
    say(f"base container: {image_ref}")
    rc, base_s, _ = run_dagger(dagger, versions_script(base), bdir / "build", None)
    vtxt = read_text(bdir / "build" / "dagger.out") or ""
    versions = dict(ln.split("=", 1) for ln in vtxt.splitlines() if "=" in ln)
    if rc != 0 or not versions.get("icarus") or not versions.get("cocotb"):
        raise SetupError(f"the base container did not build (dagger exit {rc}); see {bdir / 'build' / 'dagger.log'}")
    spans = exec_spans(read_text(bdir / "build" / "dagger.log") or "")
    cache = ", ".join(f"{lab} {'cached' if st == 'CACHED' else 'ran' if st == 'DONE' else st}"
                      for key, lab in (("apt-get update", "apt-get update"), ("apt-get install", "apt-get install"),
                                       ("-m venv", "venv"), ("pip install", "pip install"))
                      for cmd, st in spans.items() if key in cmd)
    say(f"base build {fmt_dur(base_s)} ({cache}); {versions['python']}, {versions['pytest']}, "
        f"cocotb {versions['cocotb']}, {versions['icarus']}")

    # --- the jobs, each its own dagger process
    jobs_t0 = time.monotonic()
    lock = threading.Lock()
    running: set[str] = set()
    n_done = 0
    stop = threading.Event()

    def work(job: Job) -> None:
        nonlocal n_done
        if stop.is_set():
            return
        jd = out / "jobs" / job.dirname
        with lock:
            running.add(job.jid)
        say(f"start  {job.jid}")
        try:
            job.dagger_rc, job.wall_s, job.timed_out = run_dagger(
                dagger, job_script(job, base, src.path, run_id, jd / "artifacts"), jd, timeout_s)
        finally:
            with lock:
                running.discard(job.jid)
                n_done += 1
        say(f"done   {job.jid} (dagger exit {job.dagger_rc}, {fmt_dur(job.wall_s)})")

    interrupted = False
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=parallel)
    futures = [ex.submit(work, j) for j in jobs]
    try:
        while True:
            _, pending = concurrent.futures.wait(futures, timeout=HEARTBEAT_S)
            if not pending:
                break
            with lock:
                say(f"... {len(running)} running, {n_done}/{len(jobs)} finished, "
                    f"{fmt_dur(time.monotonic() - jobs_t0)} elapsed")
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
        say("interrupted: stopping the dagger processes")
        for f in futures:
            f.cancel()
        terminate_all()
    ex.shutdown(wait=True)
    jobs_s = time.monotonic() - jobs_t0

    # --- judge: the collection count first, the shards against it
    collect = next((j for j in jobs if j.kind == "collect"), None)
    collect_total = None
    if collect and collect.dagger_rc is not None:
        judge(collect, out / "jobs" / collect.dirname, src.path, None)
        collect_total = collect.counts.get("collected")
    for j in jobs:
        if j.dagger_rc is None:
            j.status, j.reasons = "FAIL", ["did not run (interrupted)"]
        elif j is not collect:
            judge(j, out / "jobs" / j.dirname, src.path, collect_total)

    ctx = {"source": src.label, "source_note": src.note, "started": started, "finished": now_utc(),
           "parallel": args.parallel or "none (all at once)", "workflow_shards": wf_shards,
           "modules": modules, "shards_text": shards_text, "dagger_version": dagger_version(dagger),
           "image_ref": image_ref, "versions": versions, "base_s": base_s,
           "base_cache": cache or "cache state not found in dagger's log", "run_id": run_id,
           "jobs_s": jobs_s, "total_s": time.monotonic() - t_script, "full_n": full_n, "out": str(out)}
    if interrupted:
        ctx["source_note"] = (ctx["source_note"] + "; " if ctx["source_note"] else "") + "RUN INTERRUPTED"
    text, ok = report(ctx, jobs)
    (out / "report.md").write_text(text)
    (out / "results.json").write_text(json.dumps(
        {"ctx": {k: v for k, v in ctx.items() if k != "out"}, "ok": ok, "jobs": [j.__dict__ for j in jobs]},
        indent=1, default=str) + "\n")
    print()
    print(text)
    print(f"report: {out / 'report.md'}")
    if interrupted:
        return 130
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except SetupError as e:
        print(f"dagger_slow: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
