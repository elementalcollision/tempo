#!/usr/bin/env python3
"""Mutation check of the timed-output exactness proof (outt_exact.sby, task `prove`).

Plants one fault at a time in a COPY of src/tempo_tio.v (src/ is never touched), points a copy of the
job at it and reports the verdict of `sby ... prove` (unbounded: k-induction with the invariants of
outt_props.v) next to the one of the bounded `bmc` task.  Two groups:

  * the CATALOGUE entries of test/mutation/campaign.py for tempo_tio.v (exact text substitutions, taken
    from that file), and
  * a few extra faults in the timed-output queue itself.

Each mutant carries the verdict the property is expected to give and why.  "killed" = sby FAIL (the
base case or the induction finds the fault); "no proof" = base case passes but the induction step has
a counterexample (the mutant is invisible from reset in this wrapper, see x_no_clear and x_clear_unmasked); "survived" = the
proof still passes, which is right for faults outside what the property talks about.  The exit status
is non-zero if a verdict differs from the expectation.

Run from the repo root:  python3 formal/tio/mutants.py [--bmc]   (needs sby on PATH; a few seconds
per mutant for `prove`, about 20 s for `bmc`)
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
TIO = ROOT / "formal" / "tio"
OSS_CAD = pathlib.Path(os.environ.get("OSS_CAD_SUITE_BIN") or pathlib.Path.home() / "ttsetup" / "oss-cad-suite" / "bin")

spec = importlib.util.spec_from_file_location("campaign", ROOT / "test" / "mutation" / "campaign.py")
campaign = importlib.util.module_from_spec(spec)
sys.modules["campaign"] = campaign          # the dataclass decorator looks the module up by name
spec.loader.exec_module(campaign)
CAT = {m.name: m for m in campaign.CATALOGUE if m.file == "tempo_tio.v"}

# name -> (expected prove verdict, expected bmc verdict, why)
EXPECT = {
    "tio_reached_late":     ("killed",   "killed",   "every timed write fires one cycle late: POUT is still old at cycle T+1"),
    "tio_fire_empty":       ("killed",   "killed",   "an empty queue 'fires' and corrupts the entry count"),
    "tio_late_never":       ("survived", "survived", "LATE is a separate sticky flag; the property is about POUT"),
    "tio_fall_as_rise":     ("survived", "survived", "watcher condition: outside the property"),
    "tio_level_low_inv":    ("survived", "survived", "watcher condition: outside the property"),
    "tio_overrun_on_level": ("survived", "survived", "watcher overrun flag: outside the property"),
    "tio_int_stale":        ("survived", "survived", "INT sampler: outside the property"),
    "tio_sync_short":       ("survived", "survived", "uio input synchronizer feeds PINS, never POUT: outside the property"),
}

EXTRA = {
    # name: (old, new, expected prove, expected bmc, why)
    "x_push_t_slot1":  ("toq_t_q[toq_tail_idx]    <= toq_push_time;", "toq_t_q[1]    <= toq_push_time;",
                        "killed", "killed", "the deadline lands in slot 1, the head keeps a stale deadline"),
    "x_fire_slot1":    ("wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[0]);",
                        "wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[1]);",
                        "killed", "killed", "the head fires on slot 1's deadline"),
    "x_fire_early":    ("wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[0]);",
                        "wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q + 32'd1, toq_t_q[0]);",
                        "killed", "killed", "the head fires one cycle before TIME == t"),
    "x_mask_from_val": ("wire [15:0] toq_push_mask = u_imm;", "wire [15:0] toq_push_mask = u_imm & 16'hFFFE;",
                        "killed", "killed", "bit 0 of the mask is dropped when the entry is queued"),
    "x_cnt_no_dec":    ("toq_cnt_q <= toq_cnt_q - {{(TCW-1){1'b0}}, toq_fire}\n                                           + {{(TCW-1){1'b0}}, toq_push_accept};",
                        "toq_cnt_q <= toq_cnt_q\n                                           + {{(TCW-1){1'b0}}, toq_push_accept};",
                        "killed", "survived",
                        "the fired entry is never dequeued; it re-fires with the shifted-in (mask 0) slot, so POUT is right but the "
                        "queue invariant (empty after the fire) is violated: caught by the invariants only"),
    "x_no_clear":      ("(pout_stage[g] & ~toq_mask_q[0]) |", "(pout_stage[g]) |",
                        "no proof", "survived",
                        "a timed write cannot clear bits.  The wrapper's single OUTT meets POUT == 0 (reset value, no other write), "
                        "so the fault is invisible from reset; the induction step ranges over unreachable POUT values and finds it"),
    "x_val_unmasked":  ("(toq_val_q[0]  &  toq_mask_q[0])", "(toq_val_q[0])",
                        "killed", "killed",
                        "the fire writes the value bits outside MASK too.  The exactness assertions look through MASK only; the "
                        "assertion on the bits outside MASK (outt_props.v, \"Bits outside MASK\") catches it"),
    "x_clear_unmasked": ("(pout_stage[g] & ~toq_mask_q[0]) |", "16'h0000 |",
                         "no proof", "survived",
                         "the fire clears the bits outside MASK (they are not preserved).  Residual gap: the wrapper's single write meets "
                         "POUT == 0 outside MASK, so from reset there is nothing to clear and bmc cannot see it; only the induction step, "
                         "which ranges over unreachable POUT values, rejects it (like x_no_clear)"),
    "x_full_at_one":   ("wire toq_full   = (toq_cnt_q == TOQ_DEPTH[TCW-1:0]);", "wire toq_full   = (toq_cnt_q == 1);",
                        "survived", "survived", "only matters for a second OUTT, which the wrapper never issues"),
}


def sby(tree: pathlib.Path, task: str) -> tuple[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{OSS_CAD}:" + env.get("PATH", "")
    work = tree / f"run_{task}"
    p = subprocess.run(["sby", "-f", "-d", str(work), "outt_exact.sby", task], cwd=tree / "formal" / "tio", env=env,
                       capture_output=True, text=True, timeout=1800)
    out = p.stdout + p.stderr
    m = re.search(r"DONE \((\w+), rc=(\d+)\)", out)
    status = m.group(1) if m else "ERROR"
    where = re.search(r"Assert failed in \w+: [\w.]+:(\d+)", out)
    inductive = re.search(r"returned (pass|FAIL) for induction", out)
    if status == "PASS":
        return "survived", "pass"
    if status == "FAIL":
        return "killed", f"assertion at outt_props.v:{where.group(1)}" if where else "fail"
    if status == "UNKNOWN" and inductive and inductive.group(1) == "FAIL":
        return "no proof", "base case passes, induction step fails"
    return "error", status


def build(name: str, old: str, new: str, tmp: pathlib.Path) -> pathlib.Path:
    src = (ROOT / "src" / "tempo_tio.v").read_text()
    if src.count(old) != 1:
        raise SystemExit(f"{name}: pattern occurs {src.count(old)} times (RTL changed?)")
    tree = tmp / name
    (tree / "src").mkdir(parents=True)
    (tree / "formal" / "tio").mkdir(parents=True)
    shutil.copy(ROOT / "src" / "tempo_defs.vh", tree / "src" / "tempo_defs.vh")
    (tree / "src" / "tempo_tio.v").write_text(src.replace(old, new))
    for f in ("outt_exact.sby", "outt_props.v"):
        shutil.copy(TIO / f, tree / "formal" / "tio" / f)
    return tree


def main() -> int:
    do_bmc = "--bmc" in sys.argv
    jobs = [(n, CAT[n].old, CAT[n].new, *EXPECT[n]) for n in EXPECT] + [(n, *v) for n, v in EXTRA.items()]
    bad = 0
    print(f"{'mutant':22s} {'prove':10s} {'bmc':10s} detail")
    with tempfile.TemporaryDirectory() as tmp:
        for name, old, new, exp_prove, exp_bmc, why in jobs:
            tree = build(name, old, new, pathlib.Path(tmp))
            vp, dp = sby(tree, "prove")
            if do_bmc:
                vb, db = sby(tree, "bmc")
            else:
                vb, db = "-", ""
            ok = vp == exp_prove and (not do_bmc or vb == exp_bmc)
            bad += 0 if ok else 1
            print(f"{name:22s} {vp:10s} {vb:10s} {dp}{'; ' + db if db else ''}   [{'ok' if ok else 'UNEXPECTED, expected ' + exp_prove + '/' + exp_bmc}] {why}")
    print("all verdicts as expected" if not bad else f"{bad} unexpected verdict(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
