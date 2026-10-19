#!/usr/bin/env python3
"""Mutation check of the unbounded FIFO proof (fifo.sby task `prove`).

For every mutant: copy the RTL (src/ is never modified) and the formal files into a
scratch directory, apply ONE exact text substitution to the copy of tempo_fifo.v, run
`sby -f fifo.sby prove` there and report the verdict.

  * the FOUR tempo_fifo.v entries of test/mutation/campaign.py's CATALOGUE
    (fifo_full_early, fifo_tail_nowrap, fifo_pop_empty, fifo_no_rescue). Three change the
    visible behaviour and must be rejected; fifo_tail_nowrap drops the tail wrap, which is
    equivalent for DEPTH=4 (a 2-bit pointer wraps by itself) and so must still PASS.
  * ORDER mutants written for this check: they keep level/full/empty exactly right and
    only break the order or the identity of the stored words, so that it is the
    scoreboard (two-token ordering) and the invariants that have to catch them.

`FAIL` = the base case (BMC from reset) reaches a violated assertion, `UNKNOWN` = the base
case holds to the job's depth but the induction step no longer closes. Both mean "not proven".

With --bmc the unmodified bounded job (`bmc`: the original level/full/empty and ordering
assertions only, on the RTL as it is, no invariants) is also run on the mutants the proof
rejects, to show which of them the original properties catch by themselves.

Run from the repo root:  python3 formal/fifo/mutants.py [--bmc] [--jobs N] [--only NAME]
(needs sby/yices on PATH: source scripts/env.sh).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import importlib.util
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIFO = ROOT / "formal" / "fifo"

# name: (old text, new text, what it does). All exact substitutions in src/tempo_fifo.v.
ORDER = {
    "ord_head_stuck": (
        "head_r <= (head_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : head_r + 1'b1;",
        "head_r <= head_r;",
        "the head never advances: the first word is popped over and over"),
    "ord_head_wrap_to_1": (
        "head_r <= (head_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : head_r + 1'b1;",
        "head_r <= (head_r == PTR_LAST[PTRW-1:0]) ? {{(PTRW-1){1'b0}}, 1'b1} : head_r + 1'b1;",
        "the head wraps to slot 1 instead of 0: slot 0 is skipped"),
    "ord_write_at_head": (
        "mem[tail_r] <= pdata;",
        "mem[head_r] <= pdata;",
        "a push is written over the oldest word instead of at the tail"),
    "ord_lifo": (
        "assign qdata = mem[head_r];",
        "assign qdata = mem[tail_r - 1'b1];",
        "the newest word is shown at qdata (last in, first out)"),
    "ord_tail_stuck": (
        "tail_r      <= (tail_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : tail_r + 1'b1;",
        "tail_r      <= tail_r;",
        "the tail never advances: every push lands in the same slot"),
}

# expected verdict class for the catalogue entries (everything else must be rejected)
EQUIVALENT = {"fifo_tail_nowrap"}


def load_catalogue():
    spec = importlib.util.spec_from_file_location("campaign", ROOT / "test" / "mutation" / "campaign.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["campaign"] = mod            # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return [m for m in mod.CATALOGUE if m.file == "tempo_fifo.v"]


def stage(d: pathlib.Path, old: str | None, new: str | None) -> str | None:
    """Flat copy of the job and the RTL into d; returns an error text if the pattern is missing."""
    shutil.copy(FIFO / "fifo_props.v", d / "fifo_props.v")
    shutil.copy(ROOT / "src" / "tempo_fifo.v", d / "tempo_fifo.v")
    if old is not None:
        txt = (d / "tempo_fifo.v").read_text()
        if old not in txt:
            return "pattern not found (RTL changed?)"
        (d / "tempo_fifo.v").write_text(txt.replace(old, new, 1))
    (d / "fifo.sby").write_text((FIFO / "fifo.sby").read_text().replace("../../src/", ""))
    return None


def sby(d: pathlib.Path, task: str) -> str:
    r = subprocess.run(["sby", "-f", "fifo.sby", task], cwd=d, capture_output=True, text=True)
    return r.stdout + r.stderr


SRC = (FIFO / "fifo_props.v").read_text().splitlines()


def what(line: str) -> str:
    return SRC[int(line) - 1].strip()[:70] if line.isdigit() and int(line) <= len(SRC) else "?"


def verdict(log: str) -> str:
    m = re.search(r"DONE \((\w+)", log)
    v = m.group(1) if m else "NO RESULT"
    if v == "FAIL":
        a = re.search(r"(?:basecase|engine_0): ##\s+\S+\s+Assert failed in fifo_props: fifo_props\.v:(\d+)", log)
        steps = re.findall(r"(?:basecase|engine_0): ##\s+\S+\s+Checking assertions in step (\d+)", log)
        ln = a.group(1) if a else "?"
        return f"FAIL: base case, step {steps[-1] if steps else '?'}, fifo_props.v:{ln} `{what(ln)}`"
    if v == "UNKNOWN":
        a = re.search(r"induction: ##\s+\S+\s+Assert failed in fifo_props: fifo_props\.v:(\d+)", log)
        ln = a.group(1) if a else "?"
        return f"UNKNOWN: base case holds, induction step fails at fifo_props.v:{ln} `{what(ln)}`"
    return v


def run_one(name, old, new, bmc):
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        err = stage(d, old, new)
        if err:
            return name, err, ""
        v = verdict(sby(d, "prove"))
        extra = ""
        if bmc and not v.startswith("PASS"):
            extra = verdict(sby(d, "bmc"))
        return name, v, extra


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bmc", action="store_true", help="also run the bounded `bmc` job (depth 20) on rejected mutants")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--only", default="")
    a = ap.parse_args()

    work = []   # (name, old, new, why, must_pass)
    for m in load_catalogue():
        work.append((m.name, m.old, m.new, "catalogue: " + m.fault, m.name in EQUIVALENT))
    for name, (old, new, why) in ORDER.items():
        work.append((name, old, new, "order: " + why, False))
    work = [w for w in work if a.only in w[0]]

    # the unmutated design first: the proof must pass
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        stage(d, None, None)
        base = verdict(sby(d, "prove"))
    print(f"{'(unmodified)':20s} {base}")
    bad = 0 if base.startswith("PASS") else 1

    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(run_one, n, o, nw, a.bmc): n for n, o, nw, _, _ in work}
        res = {}
        for fu in cf.as_completed(futs):
            n, v, extra = fu.result()
            res[n] = (v, extra)
    for n, o, nw, why, must_pass in work:
        v, extra = res[n]
        ok = v.startswith("PASS") if must_pass else (v.startswith("FAIL") or v.startswith("UNKNOWN"))
        bad += 0 if ok else 1
        print(f"{n:20s} {v}  [{'as expected' if ok else 'UNEXPECTED'}]  -- {why}"
              + (f"\n{'':20s} bounded `bmc`: {extra}" if extra else ""))
    print("all mutants behave as expected" if not bad else f"{bad} unexpected result(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
