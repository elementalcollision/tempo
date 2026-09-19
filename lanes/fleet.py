"""One sweep over several machines: the seed range is cut into segments of
whole blocks, and each machine runs lanes.sweep on the next segment whenever
it is free (so a slower machine simply takes fewer); the segments' reports are
fetched and merged into one.

    python -m lanes.fleet --start 3000001 --blocks 40 [--block 100000] [--segment 10]
                          [--host local:16] [--host mini:10] [--out lanes/build/fleet/NAME]
                          [-- SWEEP OPTIONS...]

A host is "local" (this machine) or an ssh target ("mini" is the Mac mini of
lanes/remote.sh), with its worker count. A remote host runs the tree that
lanes/remote.sh sync put in ~/lanes/tempo (synced at the start unless
--no-sync) with ~/lanes/venv, into ~/lanes/fleet/<run>/, and its segment
directories are copied back when they finish. Options after "--" go to every
lanes.sweep (e.g. --lanes 16384 --classify-workers 4).

The merged fleet_report.json has the totals, every new / not reproduced /
error / classification-error seed with its segment, the incomplete blocks,
summed coverage and categories, and each segment's host, wall time and rate.
Exit status as lanes.sweep: 2 if any segment failed or reported an error or
an incomplete block, else 1 if any seed has a new cause or does not
reproduce, else 0. SIGTERM or Ctrl-C stops every running segment (each sweep
then writes its report, marked aborted) and merges what there is.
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

MINI = os.environ.get("REMOTE_HOST", "davidgraham@100.127.197.66")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]


class Local:
    """A segment on this machine."""

    def __init__(self, name, workers):
        self.name, self.workers = name, workers

    def start(self, seg, argv, out):
        out.mkdir(parents=True, exist_ok=True)
        log = open(out / "sweep.log", "w")
        self.p = subprocess.Popen([sys.executable, "-m", "lanes.sweep", *argv, "--workers", str(self.workers),
                                   "--out", str(out)], stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        log.close()

    def poll(self):
        return self.p.poll()                   # None while running, else the exit status

    def fetch(self, out):
        pass

    def stop(self):
        if self.p.poll() is None:
            self.p.terminate()                 # the sweep turns SIGTERM into a clean abort
            try:
                self.p.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.p.kill()


class Remote:
    """A segment on an ssh host, in ~/lanes/tempo with ~/lanes/venv."""

    def __init__(self, name, target, workers, run):
        self.name, self.target, self.workers, self.run = name, target, workers, run
        self.misses = 0

    def _ssh(self, cmd, timeout=60):
        return subprocess.run([*SSH, self.target, cmd], capture_output=True, text=True, timeout=timeout)

    def start(self, seg, argv, out):
        self.rdir = f"lanes/fleet/{self.run}/{out.name}"
        cmd = (f"../venv/bin/python -m lanes.sweep {' '.join(shlex.quote(x) for x in argv)} "
               f"--workers {self.workers} --out ~/{self.rdir}")
        r = self._ssh(f"mkdir -p ~/{self.rdir} && cd ~/lanes/tempo && (nohup bash -c "
                      f"{shlex.quote(cmd + f' > ~/{self.rdir}/sweep.log 2>&1; echo $? > ~/{self.rdir}/rc')} "
                      f"< /dev/null > /dev/null 2>&1 &) && echo started")
        if "started" not in r.stdout:
            raise RuntimeError(f"{self.name}: could not start the segment: {r.stderr.strip()}")

    def poll(self):
        try:
            # [l]anes: the pattern must not match the shell that runs this very pgrep
            r = self._ssh(f"cat ~/{self.rdir}/rc 2>/dev/null || (pgrep -f '[l]anes.sweep.*{self.rdir}' "
                          f">/dev/null && echo running || echo gone)", timeout=30)
        except subprocess.TimeoutExpired:
            return None
        out = r.stdout.strip()
        if r.returncode == 255 or not out:     # ssh itself failed: try again later
            return None
        if out == "running":
            self.misses = 0
            return None
        if out == "gone":                      # neither running nor finished (the host rebooted?)
            self.misses += 1
            return -1 if self.misses >= 3 else None
        try:
            return int(out)
        except ValueError:
            return None

    def fetch(self, out):
        subprocess.run(["rsync", "-az", f"{self.target}:{self.rdir}/", f"{out}/"], check=False)

    def stop(self):
        self._ssh(f"pkill -TERM -f '[l]anes.sweep.*{self.rdir}'; sleep 5", timeout=90)


def merge(segments, wall):
    """The fleet report from the segments' sweep_report.json files."""
    total = collections.Counter()
    lists = {k: [] for k in ("new", "not_reproduced", "errors", "classify_errors")}
    incomplete, categories, rows = {}, collections.Counter(), []
    coverage = {}
    for s in segments:
        rep_file = Path(s["out"]) / "sweep_report.json"
        rep = json.loads(rep_file.read_text()) if rep_file.exists() else None
        row = {"host": s["host"], "start": s["start"], "blocks": s["blocks"], "rc": s.get("rc"),
               "out": str(s["out"]), "run_s": s.get("run_s")}
        if rep is None:
            row["missing_report"] = True
            rows.append(row)
            continue
        row.update({k: rep.get(k) for k in ("wall_s", "programs_per_s", "total", "aborted") if k in rep})
        rows.append(row)
        total.update(rep.get("total", {}))
        for k in lists:
            for x in rep.get(k, []):
                lists[k].append({**x, "segment": s["out"].name if hasattr(s["out"], "name") else s["out"]})
        incomplete.update(rep.get("incomplete_blocks", {}))
        categories.update(rep.get("categories", {}))
        for mn, v in rep.get("coverage", {}).items():
            c = coverage.setdefault(mn, collections.Counter())
            c.update(v)
    coverage = {mn: dict(c) for mn, c in coverage.items()}
    seeds = sum(s["blocks"] for s in segments) * (segments[0]["block"] if segments else 0)
    return {"seeds": seeds, "total": dict(total), **lists, "incomplete_blocks": incomplete,
            "wall_s": round(wall, 1), "programs_per_s": round(total["seeds"] / wall, 1) if wall else None,
            "segments": rows, "categories": dict(sorted(categories.items())),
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
    ap.add_argument("--segment", type=int, default=10, help="blocks per segment (one lanes.sweep run)")
    ap.add_argument("--host", action="append", default=None,
                    help="local:WORKERS, mini:WORKERS or user@host:WORKERS (repeatable; default local:16 mini:10)")
    ap.add_argument("--no-sync", action="store_true", help="do not run lanes/remote.sh sync first")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    run = time.strftime("fleet_%Y%m%d_%H%M%S")
    out = Path(a.out or ROOT / "lanes" / "build" / "fleet" / run)
    run = out.name
    out.mkdir(parents=True, exist_ok=True)
    hosts = []
    for spec in a.host or ["local:16", "mini:10"]:
        name, _, w = spec.rpartition(":")
        if not name or not w.isdigit():
            ap.error(f"--host {spec}: expected NAME:WORKERS")
        if name == "local":
            hosts.append(Local("local", int(w)))
        else:
            target = MINI if name == "mini" else name
            if not a.no_sync:
                subprocess.run(["bash", str(ROOT / "lanes" / "remote.sh"), "sync"], check=True,
                               env={**os.environ, "REMOTE_HOST": target})
            hosts.append(Remote(name, target, int(w), run))

    todo = collections.deque()
    for b0 in range(0, a.blocks, a.segment):
        nb = min(a.segment, a.blocks - b0)
        todo.append({"start": a.start + b0 * a.block, "blocks": nb, "block": a.block})
    segments, running = [], {}
    t0 = time.perf_counter()
    print(f"fleet {run}: {a.blocks * a.block} seeds from {a.start} in {len(todo)} segments on "
          + ", ".join(f"{h.name} ({h.workers} workers)" for h in hosts), flush=True)

    def launch(h):
        seg = todo.popleft()
        seg["host"] = h.name
        seg["out"] = out / f"{h.name}_{seg['start']}-{seg['start'] + seg['blocks'] * seg['block'] - 1}"
        sweep_argv = ["--start", str(seg["start"]), "--blocks", str(seg["blocks"]), "--block", str(seg["block"]),
                      *extra]
        seg["t0"] = time.perf_counter()
        try:
            h.start(seg, sweep_argv, seg["out"])
        except Exception as e:                 # the host is unusable: its segment goes to the others
            print(f"  {h.name}: {e}; not using this host", flush=True)
            hosts.remove(h)
            todo.appendleft({k: seg[k] for k in ("start", "blocks", "block")})
            if not hosts:
                raise RuntimeError("no host left to run the sweep") from e
            return
        running[h.name] = (h, seg)
        segments.append(seg)
        print(f"  {h.name}: seeds {seg['start']}.. ({seg['blocks']} blocks) started", flush=True)

    from .run import sigterm_as_exit
    try:
        with sigterm_as_exit():
            while todo or running:
                for h in list(hosts):
                    if h.name not in running and todo:
                        launch(h)
                time.sleep(5)
                for name, (h, seg) in list(running.items()):
                    rc = h.poll()
                    if rc is None:
                        continue
                    seg["rc"], seg["run_s"] = rc, round(time.perf_counter() - seg["t0"], 1)
                    h.fetch(seg["out"])
                    del running[name]
                    rep = seg["out"] / "sweep_report.json"
                    tot = json.loads(rep.read_text()).get("total") if rep.exists() else None
                    print(f"  {h.name}: seeds {seg['start']}.. done, exit {rc}, {seg['run_s']} s; {tot}", flush=True)
    except BaseException as e:
        print(f"fleet aborting ({type(e).__name__}): stopping the running segments", flush=True)
        for h, seg in running.values():
            h.stop()
            h.fetch(seg["out"])
            seg["rc"] = "aborted"
        rep = merge(segments, time.perf_counter() - t0)
        rep["aborted"] = f"{type(e).__name__}: {e}"
        (out / "fleet_report.json").write_text(json.dumps(rep, indent=1, default=str))
        raise
    wall = time.perf_counter() - t0
    rep = merge(segments, wall)
    (out / "fleet_report.json").write_text(json.dumps(rep, indent=1, default=str))
    per_host = collections.defaultdict(float)
    for r in rep["segments"]:
        per_host[r["host"]] += (r.get("total") or {}).get("seeds", 0)
    print(f"fleet: {rep['total'].get('seeds', 0)} of {rep['seeds']} seeds in {wall:.1f} s "
          f"({rep['programs_per_s']} programs/s, classification included; "
          + ", ".join(f"{h} {int(n)}" for h, n in per_host.items()) + f"); {rep['total']}; new {len(rep['new'])}, "
          f"not reproduced {len(rep['not_reproduced'])}, errors {len(rep['errors'])}, classification errors "
          f"{len(rep['classify_errors'])}, incomplete blocks {len(rep['incomplete_blocks'])}", flush=True)
    bad = any(s.get("rc") not in (0, 1) for s in segments) or rep["errors"] or rep["classify_errors"] \
        or rep["incomplete_blocks"] or rep["total"].get("seeds", 0) != rep["seeds"]
    if bad:
        return 2
    return 1 if (rep["new"] or rep["not_reproduced"]) else 0


if __name__ == "__main__":
    sys.exit(main())
