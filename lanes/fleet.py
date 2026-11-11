"""One sweep over several machines, streamed: each machine runs a single
long lanes.sweep that takes whole blocks as the fleet hands them out, so every
machine's pipeline fills and drains once per run (not once per segment) and a
slower machine simply takes fewer blocks. The machines' reports are fetched
and merged into one.

    python -m lanes.fleet --start 3000001 --blocks 40 [--block 100000] [--ahead 3]
                          [--host local:16] [--host mini:10] [--out lanes/build/fleet.noindex/NAME]
                          [-- SWEEP OPTIONS...]

A host is "local" (this machine; local2, local3 ... for more sweeps here) or an ssh target ("mini" is the Mac mini of
lanes/remote.sh), with its worker count. A remote host runs the tree that
lanes/remote.sh sync put in ~/lanes/tempo (synced at the start unless
--no-sync) with ~/lanes/venv, into ~/lanes/fleet.noindex/<run>/<host>/, copied
back at the end (".noindex": Spotlight does not index the thousands of report
files). Options after "--" go to every lanes.sweep (e.g. --lanes 32768).
LANES_FASTASM, LANES_FASTGEN and LANES_FASTISS in the environment reach every
host's sweep (a local one inherits them; a remote one is given those that are
set), so LANES_FASTISS=0 runs every host's workers on VecISS.

Blocks go to a host as files in its sweep's --assign-dir (lanes.sweep
AssignedBlocks); each host keeps --ahead blocks queued beyond those it has
started (its sweep's progress.json; one near the end, so the hosts finish
close together); when every block is handed out, each host gets "done",
finishes and exits.

The merged fleet_report.json has the totals, every new / not reproduced /
error / classification-error seed with its host, the incomplete blocks, the
hosts' "classify" summaries merged (lanes.sweep --classify: verdicts from the
vectors, CPU re-runs by reason, samples and checks, every disagreement,
digest mismatch, failed vector verdict and failed check), summed coverage
and categories, and each host's blocks, wall time, rate and supply workers
by ISS engine (fastiss or VecISS; summed in "iss_engines"). Exit status as
lanes.sweep: 2 if a host failed or reported an error, an incomplete block, a
vector/CPU disagreement, a digest mismatch, or a vector verdict or check that
failed, else 1 if any seed has a new cause or does not reproduce, else 0. A
host that fails keeps the blocks it had (reported incomplete, or missing);
the others go on with the rest. SIGTERM or Ctrl-C stops every host (each
sweep writes its report, marked aborted) and merges what there is.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .paths import ROOT

# "mini" in --host is the build host named by REMOTE_HOST (user@host; scripts/local.env); there is no default
MINI = os.environ.get("REMOTE_HOST", "")
# the switches a remote sweep is given from this environment (lanes/remote.sh run passes the same)
PASS_ENV = ("LANES_FASTASM", "LANES_FASTGEN", "LANES_FASTISS")


def remote_env():
    """"NAME=value " for each PASS_ENV variable set here, shell-quoted (a command prefix)."""
    return "".join(f"{k}={shlex.quote(os.environ[k])} " for k in PASS_ENV if k in os.environ)
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
       "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/lanes-fleet-%C", "-o", "ControlPersist=120"]


class Host:
    def __init__(self, name, workers):
        self.name, self.workers = name, workers
        self.assigned = []                # block indices handed to this host
        self.recorded = 0                 # blocks its sweep has recorded
        self.started = 0                  # blocks its sweep has started taking seeds from (progress.json)
        self.nfile = 0
        self.done_sent = False
        self.rc = None
        self.failed = False


class Local(Host):
    """A host on this machine."""

    def start(self, argv, out):
        self.out = out
        (out / "assign").mkdir(parents=True, exist_ok=True)
        log = open(out / "sweep.log", "w")
        self.p = subprocess.Popen([sys.executable, "-m", "lanes.sweep", *argv, "--workers", str(self.workers),
                                   "--assign-dir", str(out / "assign"), "--out", str(out)],
                                  stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        log.close()

    def put(self, name, text):
        tmp = self.out / "assign" / f".{name}.tmp"
        tmp.write_text(text)
        os.replace(tmp, self.out / "assign" / name)
        return True

    def status(self):
        """(exit status or None while running, the sweep's progress.json or None)."""
        try:
            prog = json.loads((self.out / "progress.json").read_text())
        except (OSError, ValueError):
            prog = None
        return self.p.poll(), prog

    def fetch(self):
        pass

    def stop(self):
        if self.p.poll() is None:
            self.p.terminate()                 # the sweep turns SIGTERM into a clean abort
            try:
                self.p.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.p.kill()


class Remote(Host):
    """A host over ssh, in ~/lanes/tempo with ~/lanes/venv."""

    def __init__(self, name, target, workers, run):
        super().__init__(name, workers)
        self.target, self.run = target, run
        self.misses = 0

    def _ssh(self, cmd, timeout=60, input=None):
        return subprocess.run([*SSH, self.target, cmd], capture_output=True, text=True, timeout=timeout,
                              input=input)

    def start(self, argv, out):
        self.out = out
        self.rdir = f"lanes/fleet.noindex/{self.run}/{self.name}"
        cmd = (f"{remote_env()}../venv/bin/python -m lanes.sweep {' '.join(shlex.quote(x) for x in argv)} "
               f"--workers {self.workers} --assign-dir ~/{self.rdir}/assign --out ~/{self.rdir}")
        # a run directory is never reused: old assignment files would be taken as this run's
        r = self._ssh(f"test ! -e ~/{self.rdir} && mkdir -p ~/{self.rdir}/assign && cd ~/lanes/tempo && (nohup bash -c "
                      f"{shlex.quote(cmd + f' > ~/{self.rdir}/sweep.log 2>&1; echo $? > ~/{self.rdir}/rc')} "
                      f"< /dev/null > /dev/null 2>&1 &) && echo started")
        if "started" not in r.stdout:
            raise RuntimeError(f"{self.name}: could not start the sweep (does ~/{self.rdir} exist already?): "
                               f"{r.stderr.strip()}")

    def put(self, name, text):
        a = f"~/{self.rdir}/assign"
        for _ in range(5):                     # an ssh hiccup must not lose a block: retry
            try:
                r = self._ssh(f"cat > {a}/.{name}.tmp && mv {a}/.{name}.tmp {a}/{name} && echo ok",
                              timeout=60, input=text)
                if "ok" in r.stdout:
                    return True
            except subprocess.TimeoutExpired:
                pass
            time.sleep(2)
        return False

    def status(self):
        try:
            # [l]anes: the pattern must not match the shell that runs this very pgrep
            r = self._ssh(f"cat ~/{self.rdir}/rc 2>/dev/null || (pgrep -f '[l]anes.sweep.*{self.rdir}' "
                          f">/dev/null && echo running || echo gone); echo @@; "
                          f"cat ~/{self.rdir}/progress.json 2>/dev/null", timeout=30)
        except subprocess.TimeoutExpired:
            return None, None
        if r.returncode == 255 or "@@" not in r.stdout:      # ssh itself failed: try again later
            return None, None
        head, _, rep = r.stdout.partition("@@")
        try:
            done = json.loads(rep)
        except ValueError:
            done = None
        head = head.strip()
        if head == "running":
            self.misses = 0
            return None, done
        if head == "gone":                     # neither running nor finished (the host rebooted?)
            self.misses += 1
            return (-1 if self.misses >= 3 else None), done
        try:
            return int(head), done
        except ValueError:
            return None, done

    def fetch(self):
        subprocess.run(["rsync", "-az", "-e", " ".join(SSH), f"{self.target}:{self.rdir}/", f"{self.out}/"],
                       check=False)

    def stop(self):
        try:
            self._ssh(f"pkill -TERM -f '[l]anes.sweep.*{self.rdir}'; sleep 5", timeout=90)
        except subprocess.TimeoutExpired:
            pass


def merge(segments, wall):
    """The fleet report from the hosts' (or segments') sweep_report.json files."""
    from .sweep import add_summary
    total = collections.Counter()
    classify = {}
    lists = {k: [] for k in ("new", "not_reproduced", "errors", "classify_errors")}
    incomplete, categories, rows = {}, collections.Counter(), []
    engines = collections.Counter()
    coverage = {}
    for s in segments:
        rep_file = Path(s["out"]) / "sweep_report.json"
        try:
            rep = json.loads(rep_file.read_text()) if rep_file.exists() else None
        except ValueError:
            rep = None
        row = {"host": s["host"], "start": s["start"], "blocks": s["blocks"], "rc": s.get("rc"),
               "out": str(s["out"]), "run_s": s.get("run_s")}
        if rep is None:
            row["missing_report"] = True
            rows.append(row)
            continue
        row.update({k: rep.get(k) for k in ("wall_s", "programs_per_s", "total", "aborted") if k in rep})
        row["netlist_digest"] = rep.get("netlist_digest")
        eng = (rep.get("workers_timing") or {}).get("iss_engines")
        if eng is not None:                    # the host's supply workers by ISS engine
            row["iss_engines"] = eng
            engines.update(eng)
        rows.append(row)
        total.update(rep.get("total", {}))
        for k in lists:
            for x in rep.get(k, []):
                lists[k].append({**x, "segment": Path(s["out"]).name})
        incomplete.update(rep.get("incomplete_blocks", {}))
        if rep.get("classify"):
            seg = Path(s["out"]).name
            cl = rep["classify"]
            add_summary(classify, {k: [{**x, "segment": seg} for x in v] if isinstance(v, list) else v
                                   for k, v in cl.items()})
        categories.update(rep.get("categories", {}))
        for mn, v in rep.get("coverage", {}).items():
            c = coverage.setdefault(mn, collections.Counter())
            c.update(v)
    coverage = {mn: dict(c) for mn, c in coverage.items()}
    seeds = sum(s["blocks"] for s in segments) * (segments[0]["block"] if segments else 0)
    # the segments' netlists by source digest: more than one means the hosts did not simulate the same design
    digests = sorted({r["netlist_digest"] for r in rows if "netlist_digest" in r}, key=str)
    return {"seeds": seeds, "total": dict(total), **lists, "incomplete_blocks": incomplete, "classify": classify,
            "netlist_digests": digests,
            "wall_s": round(wall, 1), "programs_per_s": round(total["seeds"] / wall, 1) if wall else None,
            "segments": rows, "iss_engines": dict(engines), "categories": dict(sorted(categories.items())),
            "never_in_programs": [m for m, v in coverage.items() if not v.get("static")],
            "never_retired": [m for m, v in coverage.items() if not (v.get("retired_t0", 0) + v.get("retired_t1", 0))],
            "coverage": coverage}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="python -m lanes.fleet", description=__doc__.split("\n\n")[0])
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--blocks", type=int, required=True)
    ap.add_argument("--block", type=int, default=100_000)
    ap.add_argument("--ahead", type=int, default=2,
                    help="blocks queued at each host beyond those it has started (1 near the end)")
    ap.add_argument("--host", action="append", default=None,
                    help="local:WORKERS, mini:WORKERS or user@host:WORKERS (repeatable; default local:16 mini:10)")
    ap.add_argument("--no-sync", action="store_true", help="do not run lanes/remote.sh sync first")
    ap.add_argument("--poll", type=float, default=3.0, help="seconds between looks at the hosts")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    if a.blocks < 1 or a.block < 1 or a.ahead < 1:
        ap.error("--blocks, --block and --ahead must be positive")
    run = time.strftime("fleet_%Y%m%d_%H%M%S")
    out = Path(a.out or ROOT / "lanes" / "build" / "fleet.noindex" / run)
    run = out.name
    if out.exists() and any(out.iterdir()):
        ap.error(f"{out} is not empty: a run directory is never reused (choose another --out)")
    out.mkdir(parents=True, exist_ok=True)
    specs = a.host or ["local:16", "mini:10"]
    if not a.no_sync and any(not sp.rpartition(":")[0].startswith("local") for sp in specs):
        # lanes/build goes to the remote hosts with the tree, and they have no Yosys: bring the program the
        # sweeps load up to date here first (a stale one would be refused there)
        from .netlist import load_program
        nl = next((extra[i + 1] for i, x in enumerate(extra[:-1]) if x == "--netlist"),
                  next((x.split("=", 1)[1] for x in extra if x.startswith("--netlist=")), "generic"))
        try:
            load_program(nl)
        except Exception as e:
            ap.error(f"cannot build the {nl} program here before syncing: {type(e).__name__}: {e}")
    hosts = []
    for spec in specs:
        name, _, w = spec.rpartition(":")
        if not name or not w.isdigit():
            ap.error(f"--host {spec}: expected NAME:WORKERS")
        if name.startswith("local"):             # local, local2, ...: sweeps on this machine
            hosts.append(Local(name, int(w)))
        else:
            target = MINI if name == "mini" else name
            if not target:
                ap.error("--host mini: set REMOTE_HOST to user@host of the build host (scripts/local.env.example)")
            if not a.no_sync:
                subprocess.run(["bash", str(ROOT / "lanes" / "remote.sh"), "sync"], check=True,
                               env={**os.environ, "REMOTE_HOST": target, "LANES_PROGRAMS": ""})  # built above
            hosts.append(Remote(name, target, int(w), run))
    if len({h.name for h in hosts}) != len(hosts):
        ap.error("host names must be distinct")

    queue = collections.deque(range(a.blocks))
    sweep_argv = ["--start", str(a.start), "--blocks", str(a.blocks), "--block", str(a.block), *extra]
    t0 = time.perf_counter()
    print(f"fleet {run}: {a.blocks * a.block} seeds from {a.start} in {a.blocks} blocks, streamed to "
          + ", ".join(f"{h.name} ({h.workers} workers)" for h in hosts), flush=True)

    def assign(h, n):
        while n > 0 and queue:
            b = queue.popleft()
            h.nfile += 1
            if not h.put(f"assign-{h.nfile:06d}.json", json.dumps({"blocks": [b]})):
                print(f"  {h.name}: cannot hand out block {b}; not using this host any more", flush=True)
                queue.appendleft(b)
                h.failed = True
                return
            h.assigned.append(b)
            n -= 1

    def finish(h, rc):
        h.rc = rc
        h.run_s = round(time.perf_counter() - t0, 1)
        if not h.done_sent:
            h.failed = True
        h.fetch()
        print(f"  {h.name}: {'finished' if not h.failed else 'STOPPED EARLY'}, exit {rc}, {h.run_s} s, "
              f"{len(h.assigned)} blocks", flush=True)

    from .run import sigterm_as_exit
    try:
        with sigterm_as_exit():
            for h in list(hosts):
                try:
                    h.start(sweep_argv, out / h.name)
                except Exception as e:           # the host is unusable: the others take its share
                    print(f"  {h.name}: {e}; not using this host", flush=True)
                    hosts.remove(h)
            if not hosts:
                raise RuntimeError("no host could start its sweep")
            for h in hosts:
                assign(h, a.ahead)
            last = 0.0
            while any(h.rc is None for h in hosts):
                time.sleep(a.poll)
                active = [h for h in hosts if h.rc is None and not h.failed]
                for h in [h for h in hosts if h.rc is None]:
                    rc, prog = h.status()
                    if prog is not None:
                        h.recorded, h.started = prog.get("recorded", h.recorded), prog.get("started", h.started)
                    if rc is not None:
                        finish(h, rc)
                        continue
                    if h.failed or h.done_sent:
                        continue
                    # keep --ahead blocks queued that the sweep has not started (one near the end, so the
                    # hosts finish close together); pacing on blocks recorded starves the workers, since
                    # a block is recorded only after its classifications are back
                    want = a.ahead if len(queue) > len(active) * a.ahead else 1
                    assign(h, want - (len(h.assigned) - h.started))
                if not queue:
                    for h in hosts:
                        if h.rc is None and not h.done_sent and not h.failed:
                            h.done_sent = h.put("done", "")
                if not any(h.rc is None and not h.failed for h in hosts) and queue:
                    raise RuntimeError(f"every host stopped with {len(queue)} blocks not handed out")
                if time.perf_counter() - last > 60:
                    last = time.perf_counter()
                    print(f"  {len(queue)} blocks to hand out; "
                          + ", ".join(f"{h.name} {h.started} started, {h.recorded} recorded of {len(h.assigned)}"
                                      for h in hosts),
                          flush=True)
    except BaseException as e:
        print(f"fleet aborting ({type(e).__name__}): stopping the hosts", flush=True)
        for h in hosts:
            if h.rc is None:
                h.stop()
                h.fetch()
                h.rc = "aborted"
        rep = merge(_rows(hosts, a, out), time.perf_counter() - t0)
        rep["aborted"] = f"{type(e).__name__}: {e}"
        rep["not_handed_out"] = list(queue)
        _write(out / "fleet_report.json", rep)
        raise
    wall = time.perf_counter() - t0
    rep = merge(_rows(hosts, a, out), wall)
    rep["seeds"] = a.blocks * a.block
    if queue:
        rep["not_handed_out"] = list(queue)
    _write(out / "fleet_report.json", rep)
    print(f"fleet: {rep['total'].get('seeds', 0)} of {rep['seeds']} seeds in {wall:.1f} s "
          f"({rep['programs_per_s']} programs/s, classification included; "
          + ", ".join(f"{h.name} {len(h.assigned)} blocks" for h in hosts) + f"); {rep['total']}; new "
          f"{len(rep['new'])}, not reproduced {len(rep['not_reproduced'])}, errors {len(rep['errors'])}, "
          f"classification errors {len(rep['classify_errors'])}, incomplete blocks {len(rep['incomplete_blocks'])}",
          flush=True)
    print("supply workers by ISS: " + ", ".join(f"{r['host']} {r.get('iss_engines', 'unknown')}"
                                                for r in rep["segments"]), flush=True)
    from .sweep import classify_failed
    cl = rep["classify"]
    if cl:
        print(f"classification ({cl.get('mode')}): {cl.get('vector', 0)} verdicts from the lanes' vectors, CPU "
              f"re-runs {cl.get('cpu', {})}, {cl.get('checks', 0)} checked on the CPU, "
              f"{len(cl.get('disagreements', []))} disagreements, {len(cl.get('digest_mismatches', []))} digest "
              f"mismatches, {len(cl.get('vector_errors', []))} vector verdicts and {len(cl.get('check_errors', []))} "
              "checks that failed", flush=True)
    if len(rep["netlist_digests"]) > 1:
        print(f"the hosts simulated different netlists (source digests {rep['netlist_digests']}): "
              "their results cannot be merged", flush=True)
    bad = any(h.failed or h.rc not in (0, 1) for h in hosts) or rep["errors"] or rep["classify_errors"] \
        or rep["incomplete_blocks"] or queue or rep["total"].get("seeds", 0) != rep["seeds"] \
        or classify_failed(cl) or len(rep["netlist_digests"]) > 1
    if bad:
        return 2
    return 1 if (rep["new"] or rep["not_reproduced"]) else 0


def _rows(hosts, a, out):
    return [{"host": h.name, "start": a.start, "blocks": len(h.assigned), "block": a.block, "out": out / h.name,
             "rc": h.rc, "run_s": getattr(h, "run_s", None)} for h in hosts]


def _write(path, obj):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    os.replace(tmp, path)


if __name__ == "__main__":
    sys.exit(main())
