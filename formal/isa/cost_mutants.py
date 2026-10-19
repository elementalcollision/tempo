#!/usr/bin/env python3
"""Mutation check of the unbounded fixed-cost and thread-isolation proofs
(isa.sby tasks `cost_prove`, `cost_pdr`, `cost`, `iso_prove`, `iso_pdr`, `iso1_pdr`).

For every mutant: copy the RTL (src/ is never modified) and the formal files into
a scratch directory, apply ONE exact text substitution to the copy of
tempo_core.v / tempo_alu.v, run `sby -f isa.sby <task>` there and report the
verdicts. Mutants:

  * the TEN core/ALU entries of test/mutation/campaign.py's CATALOGUE (the same
    ten planted bugs as formal/isa/mutants.py). Each changes what an instruction
    computes, none changes when it executes or lets one thread see the other, so
    neither property is expected to catch any of them: the proofs must still PASS
    (a FAIL would mean the property depends on data it should not);
  * TIMING mutants written for this check: each changes how many slots an
    instruction takes, or lets one thread's timing depend on the other's. The
    cost proofs must reject all five. The isolation proofs must reject exactly
    those in which the OTHER thread's activity changes this thread's behaviour
    (tm_cross_thread_mem_stall, tm_phase_hold_on_store); a cost change that is
    the same in both copies of the two-copy check (a load taking 3 slots) is
    not an isolation violation;
  * LEAK mutants (iso suite): one thread reads something of the other's (a
    register, the TO flag, a lane selector) without any change of timing. The
    cost property cannot see them (every instruction's cost is unchanged); the
    isolation proof of the affected thread (iso_*: thread 0, iso1_*: thread 1)
    must reject them and the other one must still pass.

Verdicts. cost_prove / iso_prove: `FAIL` = the base case (BMC from reset) reaches
a violated assertion (an invariant or the property itself); `UNKNOWN` = the base
case holds but the induction step no longer closes. cost_pdr: `FAIL` = ABC PDR
finds a counterexample (the wrapper is the unmodified `cost` one, so it is the
cost assertion). cost: bounded BMC from reset (depth 26). iso_pdr / iso1_pdr: ABC PDR on the
two-copy wrapper with thread 0 / thread 1 observed, `FAIL` = a counterexample from reset.
The frame at which ABC PDR finds a counterexample or converges varies from run to run and is
not printed; the reproducible evidence is the verdict (and, for cost_prove, the base-case step).

A mutant counts as rejected only on a real `FAIL` or `UNKNOWN`. A substitution that does not
apply to the RTL (staging error), a missing result or an sby error is reported as BAD and makes
the exit status non-zero, whichever verdict was expected.

Run from the repo root (needs sby, yices, boolector, abc on PATH: source scripts/env.sh):
    python3 formal/isa/cost_mutants.py                    # cost suite, k-induction + bounded BMC, ~1 min
    python3 formal/isa/cost_mutants.py --suite iso        # isolation suite, k-induction + PDR, ~2 min
    python3 formal/isa/cost_mutants.py --tasks cost_prove,cost_pdr --jobs 4   # PDR on every mutant: ~100 s each when run alone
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
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
ISA = ROOT / "formal" / "isa"

# name: (file, old text, new text, what it does, which proofs must REJECT it)
# proofs: "cost" = cost_prove / cost_pdr / cost; "iso" = iso_prove / iso_pdr (thread 0 observed);
#         "iso1" = iso1_pdr (thread 1 observed). Every proof not listed must still PASS.
OWN = {
    "tm_load_wb_no_fetch": (
        "tempo_core.v",
        "wire want_fetch_wb = active_cur && wb_pending_cur;   // write-back slot: fetch the next instruction",
        "wire want_fetch_wb = 1'b0;   // write-back slot: fetch the next instruction",
        "timing: a load's write-back slot no longer fetches: loads take 3 slots", {"cost"}),
    "tm_taken_branch_penalty": (
        "tempo_core.v",
        "(!ir_valid_cur || (done_nomem && !is_halt)) &&\n                    !(decode_active && is_mem_op);",
        "(!ir_valid_cur || (done_nomem && !is_halt)) &&\n                    !(decode_active && is_mem_op) && !(decode_active && is_branch_op && branch_cond);",
        "timing: a taken branch does not fetch in its own slot: 2 slots when taken (data-dependent cost)", {"cost"}),
    "tm_sra_two_slots": (
        "tempo_core.v",
        "wire done = decode_active && (is_unit_op ? u_done : (is_mem_op ? mem_grant : 1'b1));",
        "wire done = decode_active && (is_unit_op ? u_done : (is_mem_op ? mem_grant : (op != `OP_SRA || !ir_fresh_r[exe_t])));",
        "timing: SRA is re-attempted once (2 slots)", {"cost"}),
    "tm_cross_thread_mem_stall": (
        "tempo_core.v",
        "wire done = decode_active && (is_unit_op ? u_done : (is_mem_op ? mem_grant : 1'b1));",
        "wire done = decode_active && (is_unit_op ? u_done : (is_mem_op ? (mem_grant && !data_pending_r[~exe_t]) : 1'b1));",
        "timing: a load/store waits a slot while the OTHER thread's load data is returning (isolation broken)",
        {"cost", "iso", "iso1"}),
    "tm_phase_hold_on_store": (
        "tempo_core.v",
        "    else     phase <= ~phase;",
        "    else     phase <= phase ^ ~(mem_req && mem_we);",
        "timing: scheduler: the slot does not alternate in the cycle a store is requested", {"cost", "iso", "iso1"}),
    "leak_operand_b": (
        "tempo_core.v",
        "x_b  <= (rt_n     == 3'b0) ? 32'b0 : rf[{nt, rt_n}];",
        "x_b  <= (rt_n     == 3'b0) ? 32'b0 : rf[{exe_t, rt_n}];",
        "leak: the second operand is read from the OTHER thread's register file", {"iso", "iso1"}),
    "leak_to_flag_0": (
        "tempo_core.v",
        "`OP_BTO:  branch_cond = f_bit ? !to_flag_r[exe_t] : to_flag_r[exe_t];",
        "`OP_BTO:  branch_cond = f_bit ? !to_flag_r[1] : to_flag_r[1];",
        "leak: BTO/BNTO tests thread 1's TO flag (thread 0 is affected)", {"iso"}),
    "leak_to_flag_1": (
        "tempo_core.v",
        "`OP_BTO:  branch_cond = f_bit ? !to_flag_r[exe_t] : to_flag_r[exe_t];",
        "`OP_BTO:  branch_cond = f_bit ? !to_flag_r[0] : to_flag_r[0];",
        "leak: BTO/BNTO tests thread 0's TO flag (thread 1 is affected)", {"iso1"}),
    "leak_lane_select_0": (
        "tempo_core.v",
        "wire [7:0] byte_lane_sel = (mem_lo_r[exe_t]==2'b00) ? wb_word[7:0]   :",
        "wire [7:0] byte_lane_sel = (mem_lo_r[1]==2'b00) ? wb_word[7:0]   :",
        "leak: LB takes lane 0 according to thread 1's saved address bits (thread 0 is affected)", {"iso"}),
    "leak_lane_select_1": (
        "tempo_core.v",
        "wire [7:0] byte_lane_sel = (mem_lo_r[exe_t]==2'b00) ? wb_word[7:0]   :",
        "wire [7:0] byte_lane_sel = (mem_lo_r[0]==2'b00) ? wb_word[7:0]   :",
        "leak: LB takes lane 0 according to thread 0's saved address bits (thread 1 is affected)", {"iso1"}),
}


def load_catalogue():
    spec = importlib.util.spec_from_file_location("campaign", ROOT / "test" / "mutation" / "campaign.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["campaign"] = mod            # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return [m for m in mod.CATALOGUE if m.file in ("tempo_core.v", "tempo_alu.v")]


def stage(d: pathlib.Path, fname: str | None, old: str | None, new: str | None) -> str | None:
    """Flat copy of the job and the RTL into d; returns an error text if the pattern is missing."""
    for f in ("isa_props.v", "cost_props.v", "iso_props.v", "tempo_isa_spec.v"):
        shutil.copy(ISA / f, d / f)
    for f in ("tempo_core.v", "tempo_alu.v", "tempo_defs.vh"):
        shutil.copy(ROOT / "src" / f, d / f)
    if fname:
        txt = (d / fname).read_text()
        if old not in txt:
            return "pattern not found (RTL changed?)"
        (d / fname).write_text(txt.replace(old, new, 1))
    (d / "isa.sby").write_text((ISA / "isa.sby").read_text().replace("../../src/", ""))
    return None


def sby(d: pathlib.Path, task: str) -> str:
    r = subprocess.run(["sby", "-f", "isa.sby", task], cwd=d, capture_output=True, text=True)
    return r.stdout + r.stderr


SRC = {"cost": (ISA / "cost_props.v").read_text().splitlines(), "iso": (ISA / "iso_props.v").read_text().splitlines()}


def what(prefix: str, line: str) -> str:
    """The assertion's source text, as formal/isa/mutants.py prints it."""
    src = SRC[prefix]
    return src[int(line) - 1].strip()[:60] if line.isdigit() and int(line) <= len(src) else "?"


def where_of(m, wrapper: str, prefix: str) -> str:
    if m and m.group(1):
        return f"{wrapper}.v:{m.group(1)} `{what(prefix, m.group(1))}`"
    return f"{wrapper} {m.group(2) if m else '?'}"


def verdict(log: str, task: str) -> str:
    prefix = "iso" if task.startswith("iso") else "cost"
    wrapper = f"{prefix}_props"
    m = re.search(r"DONE \((\w+)", log)
    v = m.group(1) if m else "NO RESULT"
    # ABC PDR's frame numbers (where it finds the counterexample, where it converges) differ from run
    # to run on the same input; they are not part of the verdict and are not printed.
    if "(abc pdr) returned FAIL" in log:
        return "FAIL: counterexample from reset (abc pdr)"
    if v == "PASS" and "(abc pdr) returned PASS" in log:
        return "PASS (abc pdr)"
    if v == "FAIL":
        a = re.search(rf"Assert failed in {wrapper}: (?:{wrapper}\.v:(\d+)|(\w+))", log)
        steps = re.findall(r"Checking assertions in step (\d+)", log)
        return f"FAIL: base case, step {steps[-1] if steps else '?'}, {where_of(a, wrapper, prefix)}"
    if v == "UNKNOWN":
        a = re.search(rf"induction: ##\s+\S+\s+Assert failed in {wrapper}: (?:{wrapper}\.v:(\d+)|(\w+))", log)
        return f"UNKNOWN: base case holds, induction step fails at {where_of(a, wrapper, prefix)}"
    return v


def proof_of(task: str) -> str:
    return "iso1" if task.startswith("iso1") else "iso" if task.startswith("iso") else "cost"


def meets(task: str, verdict_text: str, rej: set) -> bool:
    """Does one run match what the mutant is expected to do?  A proof that must REJECT the mutant has
    rejected it only when sby returned a real FAIL (a counterexample from reset) or UNKNOWN (the base
    case holds, the induction step no longer closes).  Anything else is not a rejection: a staging
    error (task "-": the substitution did not apply, so nothing was mutated), `NO RESULT`, `ERROR`,
    a timeout.  A proof that must PASS needs a PASS."""
    if task == "-":
        return False
    if proof_of(task) in rej:
        return verdict_text.startswith(("FAIL", "UNKNOWN"))
    return verdict_text.startswith("PASS")


def run_one(name, fname, old, new, tasks):
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        err = stage(d, fname, old, new)
        if err:
            return name, [("-", err)]
        for t in tasks:
            t0 = time.time()
            out.append((t, verdict(sby(d, t), t) + f"  [{time.time() - t0:.0f} s]"))
    return name, out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=("cost", "iso"), default="cost")
    ap.add_argument("--tasks", default=None, help="comma list of isa.sby tasks run on EVERY mutant "
                    "(default: cost_prove; iso_prove,iso_pdr,iso1_pdr for --suite iso)")
    ap.add_argument("--reject-tasks", default=None, help="comma list of tasks run only on the mutants that must be "
                    "rejected by that proof (default: cost,cost_pdr for the cost suite; none for iso)")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    iso = a.suite == "iso"
    tasks = (a.tasks or ("iso_prove,iso_pdr,iso1_pdr" if iso else "cost_prove")).split(",")
    extra = [t for t in (a.reject_tasks if a.reject_tasks is not None else ("" if iso else "cost,cost_pdr")).split(",") if t]

    work = []   # name, file, old, new, why, set of proofs that must reject it
    for m in load_catalogue():
        work.append((m.name, m.file, m.old, m.new, "catalogue: " + m.fault, set()))
    for name, (f, old, new, why, rej) in OWN.items():
        if iso or not name.startswith("leak_"):     # the cost property cannot see a leak, by construction
            work.append((name, f, old, new, why, rej))
    work = [w for w in work if a.only in w[0]]

    def tasks_for(rej):
        return tasks + [t for t in extra if proof_of(t) in rej]

    bad = 0
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(run_one, "(unmodified)", None, None, None, tasks)]
        futs += [ex.submit(run_one, n, f, o, nw, tasks_for(rej)) for n, f, o, nw, why, rej in work]
        res = {}
        for fu in cf.as_completed(futs):
            n, out = fu.result()
            res[n] = out
    for n, why, rej in [("(unmodified)", "", set())] + [(w[0], w[4], w[5]) for w in work]:
        out = res[n]
        ok = bool(out) and all(meets(t, v, rej) for t, v in out)
        bad += 0 if ok else 1
        print(f"{n:28s} {'ok ' if ok else 'BAD'}" + (f" -- {why}" if why else ""))
        for t, v in out:
            print(f"{'':32s}{t:11s} {v}  (expected: {'rejected' if proof_of(t) in rej else 'passes'})")
    ran = {proof_of(t) for out in res.values() for t, _ in out if t != "-"}
    skipped = sorted({(n, p) for n, _, rej in [(w[0], w[4], w[5]) for w in work] for p in rej if p not in ran})
    if skipped:
        print("note: not exercised in this run (no task of that proof was run): "
              + ", ".join(f"{n} by {p}" for n, p in skipped))
    print("all mutants behave as expected" if not bad else f"{bad} unexpected result(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
