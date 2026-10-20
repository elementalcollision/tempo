#!/usr/bin/env python3
"""Mutation check of the watcher proofs (watcher.sby).

Plants ONE fault at a time in a COPY of src/tempo_tio.v in a scratch directory (src/ is never touched),
stages a copy of the job next to it (the job's `../../src/` paths then resolve to the mutated copy) and
reports what each proof says about it.  Columns:

  prove            direct assertions (watcher_props.v), unbounded k-induction, exposed design
  model_prove      reference model (watcher_model_props.v + watcher_ref.v), unbounded k-induction, exposed design
  bmc              direct assertions, bounded from reset (depth 40)                      [--bmc]
  model_bmc        reference model on the plain RTL (no `expose`), bounded (30)          [--bmc]
  pdr              direct assertions, unbounded abc pdr on the flattened design          [--pdr]
  model_pdr        reference model on the plain RTL, unbounded abc pdr, flattened        [--pdr]
  prove_isa        `prove` with the NOTES-tio S5 group compiled out (-DNO_S5): the ISA rules alone
  model_prove_isa  `model_prove` with the S5 group compiled out

Verdicts: "killed" = sby FAIL (the base case finds a counterexample from reset, and the failing assertion is
named); "no proof" = the base case passes but the induction step fails (the fault is not reachable from reset
in a bounded run, or only visible at unreachable states); "survived" = the proof still passes.

`pdr` is run only on the mutants `prove` kills (a surviving mutant would cost about ten minutes of abc pdr
each), `model_pdr` on every mutant but the `deep` ones (a counterexample 2^k cycles long is out of reach of
pdr as of bmc).  A failing pdr run ends in a clean sby FAIL with the assertion named because the pdr tasks
flatten the design in `prep`; with the hierarchy kept sby dies replaying the witness (ERROR, rc=16).

Mutants come in groups (the `group` column of the summary):
  required   the verdict is "killed" by every column that is run (the CATALOGUE entries for the watcher, the faults
             written for the two proofs: ISA 4.6 rules, thread isolation, the way to PINS ...)
  model      faults on the POUT / pad path (not the watcher): `prove` / `pdr` do not claim them, the model formulation
             (`P-POUT`, `P-PAD-*`, `P-PINCFG`) kills them
  s5         faults on the way a watcher on pin 24..31 reads PINS (NOTES-tio.md S5, a hardening choice the ISA is silent
             on): killed by the S5 group of the proofs, SURVIVING the ISA-only builds `prove_isa` / `model_prove_isa`
             (the hardening variants must not fail an ISA rule)
  control    change nothing the ISA defines (reset values it leaves open, evt_time while no event is pending): must survive
  equiv      equivalent in every reachable state: must survive (the proof needs a reachability invariant, asserted)
  gap        a known residual gap of the proofs, listed in formal/README.md: survives, and says so
  scope      not the watcher (the LATE flag, the serializers' side of PINS ...): survives
  deep       wrong only after about 2^k cycles of TIME / evt_time: the base case passes, the induction step fails
             ("no proof"), no bounded run sees it
Every mutant carries the verdict expected in each column, and why when it is not "killed" everywhere.

HARNESS ERRORS ARE NOT KILLS.  A substitution that does not apply exactly the expected number of times, a
staging failure, an sby run that ends without a `DONE (PASS|FAIL|UNKNOWN, ...)` line or in ERROR, a FAIL with
no failing assertion in the log, an UNKNOWN that is not (base case passed, induction failed), a timeout, and an
unmutated baseline that does not PASS every column are all reported as HARNESS ERROR and make the exit status 2;
they are never counted as a rejected mutant.  Exit status 1: a verdict differs from the expectation.  0: all
as expected.

Run from the repo root:  python3 formal/tio/watcher_mutants.py [--bmc] [--pdr] [-j N] [--only substr ...] [--report]
(needs sby on PATH or in $OSS_CAD_SUITE_BIN; see formal/README.md for the times)
--report prints the verdicts without comparing them to the expectations (exit status 0 unless HARNESS ERROR).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
TIO = ROOT / "formal" / "tio"
OSS_CAD = pathlib.Path(os.environ.get("OSS_CAD_SUITE_BIN") or pathlib.Path.home() / "ttsetup" / "oss-cad-suite" / "bin")
JOB_FILES = ("watcher.sby", "watcher_props.v", "watcher_int_props.v", "watcher_model_props.v", "watcher_ref.v")
SBY_TIMEOUT = 2400

spec = importlib.util.spec_from_file_location("campaign", ROOT / "test" / "mutation" / "campaign.py")
campaign = importlib.util.module_from_spec(spec)
sys.modules["campaign"] = campaign          # the dataclass decorator looks the module up by name
spec.loader.exec_module(campaign)
CAT = {m.name: m for m in campaign.CATALOGUE if m.file == "tempo_tio.v"}

COLUMNS = ("prove", "model_prove", "bmc", "model_bmc", "pdr", "model_pdr", "prove_isa", "model_prove_isa")
BASE_COLUMNS = ("prove", "model_prove")
BMC_COLUMNS = ("bmc", "model_bmc")
PDR_COLUMNS = ("pdr", "model_pdr")
ISA_COLUMNS = ("prove_isa", "model_prove_isa")
KINDUCTION = ("prove", "model_prove", "prove_isa", "model_prove_isa")   # these can end UNKNOWN: base case passed, induction failed


class HarnessError(Exception):
    pass


I12, I16, I20, I24 = " " * 12, " " * 16, " " * 20, " " * 24

# ---------------------------------------------------------------------------------------------------------
# The mutants.  mut(name, why, [(old, new, count)], **expectation).  Expectation keys: `all` for every column,
# or a column name; the default is "killed".  `note` says why a non-default verdict is right.
# ---------------------------------------------------------------------------------------------------------
MUTANTS: dict[str, dict] = {}


def mut(name: str, why: str, subs, note: str = "", group: str = "required", **exp) -> None:
    assert name not in MUTANTS, name
    MUTANTS[name] = {"why": why, "subs": [(s[0], s[1], s[2] if len(s) > 2 else 1) for s in subs], "note": note, "exp": exp, "group": group}


def catalogue(name: str, note: str = "", **exp) -> None:
    mut(name, "CATALOGUE: " + CAT[name].fault, [(CAT[name].old, CAT[name].new, 1)], note, **exp)


def expect(name: str, col: str):
    """The verdict expected of mutant `name` in column `col`; None = the column is not run for it."""
    m = MUTANTS[name]
    e = m["exp"]
    if col in e:
        return e[col]
    if col in ISA_COLUMNS:
        return expect(name, col[:-4])                # prove_isa / model_prove_isa: the ISA rules alone kill what prove / model_prove kill
    if col == "pdr":
        return None if m["group"] == "deep" or expect(name, "prove") != "killed" else "killed"
    if col == "model_pdr":
        return None if m["group"] == "deep" else expect(name, "model_bmc")
    return e.get("all", "killed")


# ---- the CATALOGUE entries for tempo_tio.v ------------------------------------------------------------
catalogue("tio_fall_as_rise")
catalogue("tio_level_low_inv")
catalogue("tio_overrun_on_level")
catalogue("tio_reached_late")
catalogue("tio_sync_short")
catalogue("tio_fire_empty")
catalogue("tio_int_stale", "the INT half of the last bullet of ISA 4.6: INT_rd / INT_CPL_VAL (watcher_int_props.v)")
catalogue("tio_late_never", "the LATE flag is not the watcher", group="scope", all="survived")

# ---- evt_time -----------------------------------------------------------------------------------------
mut("w_evt_plus1", "evt_time = TIME + 1", [("w_evt_r     <= time_q;", "w_evt_r     <= time_q + 32'd1;")])
mut("w_evt_minus1", "evt_time = TIME - 1", [("w_evt_r     <= time_q;", "w_evt_r     <= time_q - 32'd1;")])
mut("w_evt_stale_rise", "evt_time of a rising edge is TIME - 1 (other conditions exact)",
    [("w_evt_r     <= time_q;", "w_evt_r     <= (w_cond_q == 2'd2) ? time_q - 32'd1 : time_q;")])
mut("w_evt_31bit", "evt_time keeps only 31 bits of TIME",
    [("w_evt_r     <= time_q;", "w_evt_r     <= {1'b0, time_q[30:0]};")],
    "wrong only once TIME has bit 31 set, i.e. after 2^31 cycles: no bounded run from reset sees it, the induction step (arbitrary TIME) does",
    group="deep", all="no proof", bmc="survived", model_bmc="survived")
mut("w_time_sat", "TIME saturates at 0xFFFFFFFF instead of wrapping",
    [("time_q <= time_q + 32'd1;", "time_q <= (time_q == 32'hFFFFFFFF) ? time_q : time_q + 32'd1;")],
    "unreachable in a bounded run; the induction step rejects it (I_time_inc / P-TIME)",
    group="deep", all="no proof", bmc="survived", model_bmc="survived")
mut("w_evt_bit20_dropped", "evt_time loses bit 20 of TIME (a stuck-at-0 bit of the timestamp)",
    [("w_evt_r     <= time_q;", "w_evt_r     <= time_q & ~(32'd1 << 20);")],
    "wrong only once TIME has bit 20 set, i.e. after 2^20 cycles (about 21 ms at 50 MHz): no bounded run reaches it, the induction step (arbitrary TIME) rejects it; "
    "any single stuck or dropped bit k of TIME / evt_time is of this class and shows only after about 2^k cycles",
    group="deep", all="no proof", bmc="survived", model_bmc="survived")

# ---- WATCH / the WAITP arm: install the config, clear pending and overrun, first evaluated next cycle ----
mut("w_watch_keeps_pending", "WATCH does not clear pending",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)\n", I20 + "if (consume)\n")])
mut("w_watch_keeps_overrun", "WATCH does not clear overrun",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_overrun_r <= 1'b0;\n" + I20 + "else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])\n",
      I20 + "if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])\n")])
mut("w_waitp_arm_keeps_pending", "the arming attempt of WAITP does not clear pending (only WATCH does)",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)", I20 + "if (is_watch)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)")])
mut("w_waitp_arm_keeps_overrun", "the arming attempt of WAITP does not clear overrun (only WATCH does)",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_overrun_r <= 1'b0;", I20 + "if (is_watch)\n" + I24 + "w_overrun_r <= 1'b0;")])
mut("w_latch_in_install", "a condition holding in the WATCH / WAITP-arm cycle is latched under the OLD configuration",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)\n",
      I20 + "if (w_cfg_we && !(w_en_q && cond_hold && !w_pending_r))\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)\n")])
mut("w_watch_ignores_enable", "WATCH ignores the enable bit imm[7] (cannot disable)",
    [("wire w_cfg_en = is_watch ? u_imm[7] : 1'b1;", "wire w_cfg_en = 1'b1;")])
mut("w_cond_bits_swapped", "the config write takes cond = {imm[5], imm[6]}",
    [("w_cond_q <= u_imm[6:5];", "w_cond_q <= {u_imm[5], u_imm[6]};")])
mut("w_pin_plus1", "watched pin = imm[4:0] + 1", [("w_pin_q  <= u_imm[4:0];", "w_pin_q  <= u_imm[4:0] + 5'd1;")])
mut("w_watch_not_done", "WATCH does not complete (done = 0)",
    [("`OP_WATCH: begin\n                    u_done = 1'b1;\n", "`OP_WATCH: begin\n                    u_done = 1'b0;\n")])
mut("w_watch_rd_nonzero", "WATCH returns TIME as its read data (a non-zero rd would receive it)",
    [(I16 + "`OP_WATCH: begin\n" + I20 + "u_done = 1'b1;", I16 + "`OP_WATCH: begin\n" + I20 + "u_done = 1'b1;\n" + I20 + "u_rd   = time_q;")])
mut("w_flag_we_watch", "WATCH writes the TO flag",
    [("`OP_WATCH: begin\n                    u_done = 1'b1;\n", "`OP_WATCH: begin\n                    u_done = 1'b1;\n                    u_flag_we = 1'b1;\n")])
mut("j_waitp_arm_enable_imm", "the WAITP arm enables the watcher only if imm[7] is set (WAITP always enables)",
    [("wire w_cfg_en = is_watch ? u_imm[7] : 1'b1;", "wire w_cfg_en = u_imm[7];")])

# ---- the condition: conditions 0..3 on the registered PINS vector, edges compare consecutive cycles ----
mut("w_edge_same_cycle", "edge conditions compare the PINS of this cycle with themselves (never fire)",
    [("wire pin_old = pins_prev_x[w_pin_q];", "wire pin_old = pins_q_x[w_pin_q];")])
mut("w_edge_any", "rising edge fires on any change", [("(w_cond_q == 2'd2) ? (~pin_old &  pin_cur)", "(w_cond_q == 2'd2) ? ( pin_old ^  pin_cur)")])
mut("w_rise_as_level", "rising edge = level high (the previous cycle is ignored)",
    [("(w_cond_q == 2'd2) ? (~pin_old &  pin_cur)", "(w_cond_q == 2'd2) ? ( pin_cur)")])
mut("w_pin_cur_plus1", "the watcher samples pin+1 for the current value (edges look at mixed pins)",
    [("wire pin_cur = pins_q_x[w_pin_q];", "wire pin_cur = pins_q_x[w_pin_q + 5'd1];")])
mut("j_old_pin_plus1", "the previous-cycle value is taken from pin+1 (edges look at mixed pins)",
    [("wire pin_old = pins_prev_x[w_pin_q];", "wire pin_old = pins_prev_x[w_pin_q + 5'd1];")])
mut("w_pin_hi_shift", "watched ui pins (16..23) are read one index low",
    [("wire pin_cur = pins_q_x[w_pin_q];", "wire pin_cur = pins_q_x[(w_pin_q >= 5'd16) ? w_pin_q - 5'd1 : w_pin_q];")])
S5NOTE = "ISA.md is silent on a watcher on pin 24..31; only the NOTES-tio S5 group of the proofs (S5_*, S5-*) pins it, so the ISA-only builds accept this"
S5 = dict(group="s5", prove_isa="survived", model_prove_isa="survived")
mut("w_pin_oob_one", "a watcher pin index 24..31 reads constant 1 instead of 0 (NOTES-tio S5)",
    [("wire [31:0] pins_q_x    = {8'd0, pins_q};", "wire [31:0] pins_q_x    = {8'hFF, pins_q};")], S5NOTE, **S5)
mut("w_pin_alias", "pin indices 24..31 alias pins 0..7 instead of reading constant 0 (NOTES-tio S5)",
    [("wire [31:0] pins_q_x    = {8'd0, pins_q};", "wire [31:0] pins_q_x    = {pins_q[7:0], pins_q};"),
     ("wire [31:0] pins_prev_x = {8'd0, pins_prev};", "wire [31:0] pins_prev_x = {pins_prev[7:0], pins_prev};")], S5NOTE, **S5)
mut("w_pin_oob_never", "HARDENING: a watcher on pin 24..31 never triggers (instead of reading constant 0)",
    [("else if (w_en_q && cond_hold && !w_pending_r) begin", "else if (w_en_q && w_pin_q < 5'd24 && cond_hold && !w_pending_r) begin"),
     ("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && w_pin_q < 5'd24 && cond_hold && w_pending_r && w_cond_q[1])")], S5NOTE, **S5)
mut("w_pin_oob_disables", "HARDENING: configuring a watcher on pin 24..31 leaves it disabled",
    [("w_en_q   <= w_cfg_en;", "w_en_q   <= w_cfg_en && (u_imm[4:0] < 5'd24);")], S5NOTE, **S5)
mut("w_pin_oob_clamp", "HARDENING: a watcher pin index 24..31 is clamped to 23",
    [("w_pin_q  <= u_imm[4:0];", "w_pin_q  <= (u_imm[4:0] > 5'd23) ? 5'd23 : u_imm[4:0];")], S5NOTE, **S5)
mut("w_ignores_en", "pending is set even when the watcher is disabled",
    [("else if (w_en_q && cond_hold && !w_pending_r) begin", "else if (cond_hold && !w_pending_r) begin")])
mut("w_level_no_retrigger", "a level condition does not re-trigger in the cycle after a consuming WAITE",
    [("wire waitp_finish          = is_waitp && !u_first && wait_formula_done;",
      "wire waitp_finish          = is_waitp && !u_first && wait_formula_done;\n            reg w_blk;\n            always @(posedge clk) w_blk <= consume;"),
     ("else if (w_en_q && cond_hold && !w_pending_r) begin", "else if (w_en_q && cond_hold && !w_pending_r && !w_blk) begin")])
mut("j_pending_blocked_by_overrun", "no event is latched while overrun is set",
    [("else if (w_en_q && cond_hold && !w_pending_r) begin", "else if (w_en_q && cond_hold && !w_pending_r && !w_overrun_r) begin")])

# ---- pending / overrun while enabled ------------------------------------------------------------------
mut("w_evt_overwritten", "a later event overwrites the timestamp of the pending one",
    [("else if (w_en_q && cond_hold && !w_pending_r) begin", "else if (w_en_q && cond_hold) begin")])
mut("w_overrun_never", "overrun is never set", [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (1'b0)")])
mut("w_overrun_not_in_consume", "an edge coincident with the consumption is absorbed (no overrun)",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1] && !consume)")])
mut("w_overrun_on_timeout_consume", "an edge coincident with a TIMEOUT completion (pending clear) sets overrun",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && (w_pending_r || consume) && w_cond_q[1])")])
mut("j_level_high_overrun", "overrun is also set by a held level-high condition (level low stays correct)",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && w_pending_r && (w_cond_q[1] || w_cond_q == 2'd1))")])
mut("w_waite_clears_overrun", "a completing WAITE / WAITP clears overrun (only WATCH / the WAITP arm may)",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_overrun_r <= 1'b0;", I20 + "if (w_cfg_we || consume)\n" + I24 + "w_overrun_r <= 1'b0;")])
mut("j_xthread_clears_overrun", "the other thread's WATCH clears this thread's overrun (and nothing else of it)",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_overrun_r <= 1'b0;", I20 + "if (w_cfg_we || (u_req && u_op == `OP_WATCH))\n" + I24 + "w_overrun_r <= 1'b0;")])

# ---- WAITE / WAITP completion: pending cleared, a condition in the completing cycle not latched ---------
mut("w_waite_no_clear", "WAITE / WAITP consume the event without clearing pending",
    [(I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (w_en_q && cond_hold && !w_pending_r) begin\n",
      I20 + "else if (w_en_q && cond_hold && !w_pending_r) begin\n")])
mut("w_latch_in_completion", "a condition holding in the completing cycle is latched (and re-stamped) even when the event it consumes was pending",
    [(I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (w_en_q && cond_hold && !w_pending_r) begin\n",
      I20 + "else if (w_en_q && cond_hold && (!w_pending_r || consume)) begin\n"),
     (I24 + "w_evt_r     <= time_q;\n" + I20 + "end\n", I24 + "w_evt_r     <= time_q;\n" + I20 + "end else if (consume) w_pending_r <= 1'b0;\n")])
mut("w_latch_in_timeout_completion", "a condition holding in a completing (timeout) cycle is latched: latch beats consume",
    [(I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (w_en_q && cond_hold && !w_pending_r) begin\n" + I24 + "w_pending_r <= 1'b1;\n"
      + I24 + "w_evt_r     <= time_q;\n" + I20 + "end",
      I20 + "else if (w_en_q && cond_hold && !w_pending_r) begin\n" + I24 + "w_pending_r <= 1'b1;\n" + I24 + "w_evt_r     <= time_q;\n" + I20
      + "end\n" + I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;")])

# ---- WAITP: arms on its first attempt only, clears en at the end of its completing cycle ---------------
mut("w_waitp_rearm_always", "WAITP re-arms on every attempt, not only the first",
    [("wire w_cfg_we = is_watch || (is_waitp && u_first);", "wire w_cfg_we = is_watch || is_waitp;")])
mut("w_waitp_keeps_en", "WAITP does not clear en when it completes",
    [(I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n" + I16 + "end\n", I16 + "end\n")])
mut("w_waitp_clears_cfg", "WAITP completing also zeroes pin and cond (they must keep their values)",
    [(I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n",
      I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n" + I20 + "w_pin_q <= 5'd0;\n" + I20 + "w_cond_q <= 2'd0;\n")],
    "as w_waitp_clears_pin", model_bmc="survived")
mut("w_waitp_clears_pin", "WAITP completing also zeroes pin (it must keep its value)",
    [(I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;", I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n" + I20 + "w_pin_q <= 5'd0;")],
    "the ISA never lets software read pin or cond of a disabled watcher, so only the internal-state comparison sees it: the plain, port-level model_bmc cannot",
    model_bmc="survived")
mut("w_waitp_fin_event_only", "WAITP clears en only when it completes by event, not by timeout",
    [("wire waitp_finish          = is_waitp && !u_first && wait_formula_done;", "wire waitp_finish          = is_waitp && !u_first && w_pending_r;")])
mut("w_waitp_first_done", "the arming attempt of WAITP completes (done = 1)",
    [(I20 + "if (u_first) begin\n" + I20 + "    u_done = 1'b0;\n", I20 + "if (u_first) begin\n" + I20 + "    u_done = 1'b1;\n")])
mut("w_waitp_first_done_formula", "the arming attempt of WAITP completes when the wait formula does",
    [(I24 + "u_done = 1'b0;\n" + I24 + "u_flag = 1'b0;", I24 + "u_done = waite_done_arr[u_tid];\n" + I24 + "u_flag = 1'b0;")])

# ---- the answer of WAITE / WAITP: done, rd, TO; events before timeouts; rs = r0 never times out --------
mut("w_timeout_over_event", "a timeout takes priority over a pending event in the WAITE / WAITP result",
    [("u_rd      = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;", "u_rd      = (!u_rs_zero && reached(time_q, u_a)) ? time_q : evt_arr[u_tid];"),
     ("u_rd   = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;", "u_rd   = (!u_rs_zero && reached(time_q, u_a)) ? time_q : evt_arr[u_tid];"),
     ("u_flag    = !w_pending_q[u_tid];", "u_flag    = (!u_rs_zero && reached(time_q, u_a)) ? 1'b1 : !w_pending_q[u_tid];"),
     ("u_flag = !w_pending_q[u_tid];", "u_flag = (!u_rs_zero && reached(time_q, u_a)) ? 1'b1 : !w_pending_q[u_tid];")])
mut("j_timeout_rd_evt", "WAITE by timeout returns evt_time instead of TIME",
    [("u_rd      = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;", "u_rd      = evt_arr[u_tid];")])
mut("w_to_inverted", "TO flag inverted (0 on timeout, 1 on event)",
    [("u_flag    = !w_pending_q[u_tid];", "u_flag    = w_pending_q[u_tid];"), ("u_flag = !w_pending_q[u_tid];", "u_flag = w_pending_q[u_tid];")])
mut("w_waite_no_to_write", "WAITE does not write TO",
    [(I20 + "u_flag    = !w_pending_q[u_tid];\n" + I20 + "u_flag_we = 1'b1;", I20 + "u_flag    = !w_pending_q[u_tid];\n" + I20 + "u_flag_we = 1'b0;")])
mut("w_timeout_with_r0", "rs = r0 also times out",
    [("wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));", "wire wait_formula_done     = w_pending_r | reached(time_q, u_a);")])
mut("w_timeout_early", "WAITE times out one cycle early",
    [("wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));",
      "wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q + 32'd1, u_a));")])
mut("w_timeout_late", "WAITE times out one cycle late",
    [("wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));",
      "wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a + 32'd1));")])
mut("w_timeout_unsigned", "the timeout compare is unsigned (TIME >= rs) instead of signed(TIME - rs) >= 0",
    [("wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));", "wire wait_formula_done     = w_pending_r | (!u_rs_zero & (time_q >= u_a));")])
mut("j_timeout_cmp_b", "the timeout compares TIME with the second operand instead of rs",
    [("wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));", "wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_b));")])
mut("w_f_gates_waite", "WAITE with f = 1 does something else (ISA 2: f is ignored outside the f pairs)",
    [("wire is_waite = req_this && (u_op == `OP_WAITE);", "wire is_waite = req_this && (u_op == `OP_WAITE) && !u_f;")])
mut("p_inp_flag_we", "INP writes the TO flag",
    [("`OP_INP: begin\n                    u_done = 1'b1;\n", "`OP_INP: begin\n                    u_done = 1'b1;\n                    u_flag_we = 1'b1;\n")])

# ---- per-thread isolation ------------------------------------------------------------------------------
mut("w_xthread_watch", "the other thread's WATCH also configures this watcher",
    [("wire is_watch = req_this && (u_op == `OP_WATCH);", "wire is_watch = u_req && (u_op == `OP_WATCH);")])
mut("w_xthread_waite", "the other thread's WAITE also consumes this watcher's event",
    [("wire is_waite = req_this && (u_op == `OP_WAITE);", "wire is_waite = u_req && (u_op == `OP_WAITE);")])
mut("w_cross_waitp", "the other thread's WAITP also arms / finishes this watcher",
    [("wire is_waitp = req_this && (u_op == `OP_WAITP);", "wire is_waitp = u_req && (u_op == `OP_WAITP);")])
mut("w_cross_pending_clear", "any thread's WAITE completes against this thread's wait formula and clears it",
    [("wire consume               = waite_or_waitp_active && wait_formula_done;", "wire consume               = (u_req && (u_op == `OP_WAITE)) && wait_formula_done;")])
mut("w_xthread_rd", "WAITE / WAITP read the other thread's evt_time", [("? evt_arr[u_tid] : time_q;", "? evt_arr[~u_tid] : time_q;", 2)])
mut("w_cross_evt", "WAITE returns thread 0's evt_time whichever thread asks",
    [(I20 + "u_rd      = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;", I20 + "u_rd      = w_pending_q[u_tid] ? evt_arr[1'b0] : time_q;")])
mut("w_xthread_done", "thread 1's WAITE / WAITP completion follows thread 0's watcher",
    [("u_done    = waite_done_arr[u_tid];", "u_done    = waite_done_arr[1'b0];"), ("u_done = waite_done_arr[u_tid];", "u_done = waite_done_arr[1'b0];")])
mut("w_cross_flag", "WAITE derives TO from thread 0's pending whichever thread asks",
    [(I20 + "u_flag    = !w_pending_q[u_tid];", I20 + "u_flag    = !w_pending_q[1'b0];")])

# ---- reset / thread reset ------------------------------------------------------------------------------
mut("w_treset_keeps_watcher", "thread reset does not clear pending / overrun / evt_time",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "w_pending_r <= 1'b0;\n", I16 + "if (rst) begin\n" + I20 + "w_pending_r <= 1'b0;\n")])
mut("w_treset_keeps_en", "thread reset does not clear the watcher enable",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "w_en_q   <= 1'b0;\n", I16 + "if (rst) begin\n" + I20 + "w_en_q   <= 1'b0;\n")])
mut("w_treset_keeps_all", "thread reset does not clear the thread's watcher at all",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "w_en_q   <= 1'b0;", I16 + "if (rst) begin\n" + I20 + "w_en_q   <= 1'b0;"),
     (I16 + "if (rst || treset[g]) begin\n" + I20 + "w_pending_r <= 1'b0;", I16 + "if (rst) begin\n" + I20 + "w_pending_r <= 1'b0;")])
mut("w_treset_crosstalk", "thread 1's pending / overrun are reset by thread 0's treset",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "w_pending_r <= 1'b0;\n", I16 + "if (rst || treset[0]) begin\n" + I20 + "w_pending_r <= 1'b0;\n")])
mut("w_treset_wrong_thread", "both watchers are reset by thread 0's thread reset only",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "w_en_q   <= 1'b0;", I16 + "if (rst || treset[0]) begin\n" + I20 + "w_en_q   <= 1'b0;"),
     (I16 + "if (rst || treset[g]) begin\n" + I20 + "w_pending_r <= 1'b0;", I16 + "if (rst || treset[0]) begin\n" + I20 + "w_pending_r <= 1'b0;")])
mut("j_treset_keeps_overrun", "a thread reset (not a global reset) leaves overrun set",
    [(I20 + "w_evt_r     <= 32'd0;\n" + I20 + "w_overrun_r <= 1'b0;", I20 + "w_evt_r     <= 32'd0;\n" + I20 + "w_overrun_r <= w_overrun_r & ~rst;")])

# ---- the PINS vector, TIME, POUT (ISA 1.4, 1.5, 4.4, 4.5): where the watcher's input comes from ---------
mut("p_prev_stale", "the edge-detect register lags one more cycle (edges compare with PINS two cycles ago)",
    [("pins_prev <= pins_q;", "pins_prev <= pins_prev_d;"),
     ("reg [23:0] pins_prev;", "reg [23:0] pins_prev;\n    reg [23:0] pins_prev_d;\n    always @(posedge clk) pins_prev_d <= pins_q;")])
mut("p_uo_late", "a POUT write reaches PINS[15:8] one cycle late (stamp c+2)",
    [("assign pins_q = {ui_sync1, pout_r[15:8], uio_sync1};",
      "reg [7:0] pout_d1;\n    always @(posedge clk) pout_d1 <= pout_r[15:8];\n    assign pins_q = {ui_sync1, pout_d1, uio_sync1};")])
mut("p_ui_sync_short", "ui input synchroniser one flop short", [("ui_sync1  <= ui_sync0;", "ui_sync1  <= ui_in;")])
mut("t_time_rst_ignored", "the host TIME restart pulse is ignored", [("        else if (time_rst)\n            time_q <= 32'd0;\n", "")])
mut("p_outt_immediate", "OUTT also writes POUT immediately",
    [("wire imm_active = u_req && ( (u_op == `OP_OUTP) ||", "wire imm_active = u_req && ( (u_op == `OP_OUTP) || (u_op == `OP_OUTT) ||")])
mut("w_pout_imm_late", "immediate pin writes are dropped",
    [("wire [15:0] pout_after_imm = imm_active ? ((pout_r & ~imm_mask) | (imm_val & imm_mask))\n                                             : pout_r;",
      "wire [15:0] pout_after_imm = pout_r;")])
FIRE = "wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[0]);"
mut("p_fire_late", "a timed entry fires one cycle late (POUT, hence PINS[15:8], one cycle late)",
    [(FIRE, FIRE.replace("reached(time_q,", "reached(time_q - 32'd1,"))],
    "the timed-output path is the model formulation's P-POUT (queue heads exposed); the direct formulation only claims immediate writes with empty queues, and no bounded run of the plain model_bmc has a queued entry fire",
    group="model", prove="survived", bmc="survived", model_bmc="survived")
mut("p_fire_early", "a timed entry fires one cycle early",
    [(FIRE, FIRE.replace("reached(time_q,", "reached(time_q + 32'd1,"))],
    "as p_fire_late", group="model", prove="survived", bmc="survived", model_bmc="survived")
mut("p_fire_no_clear", "a timed write cannot clear bits", [("(pout_stage[g] & ~toq_mask_q[0]) |", "(pout_stage[g]) |")],
    "as p_fire_late", group="model", prove="survived", bmc="survived", model_bmc="survived")
mut("p_fire_val_unmasked", "a timed write also writes the value bits outside its mask", [("(toq_val_q[0]  &  toq_mask_q[0])", "(toq_val_q[0])")],
    "as p_fire_late", group="model", prove="survived", bmc="survived", model_bmc="survived")
mut("p_host_bits", "host-owned POUT[9:8] are writable", [("pout_r[9:8]   <= 2'b00;", "pout_r[9:8]   <= pout_stage[NT][9:8];")])
mut("p_imm_set_clear_swapped", "SETP clears and CLRP sets (immediate)",
    [("(u_op == `OP_SETP) ? 16'hFFFF  : 16'h0000;\n    wire [15:0] imm_mask", "(u_op == `OP_SETP) ? 16'h0000  : 16'hFFFF;\n    wire [15:0] imm_mask")])
mut("p_pad_od_ignored", "open-drain pins still drive their value on uio_out", [("assign uio_out_q  = (~od_q) & pin_drive[7:0];", "assign uio_out_q  = pin_drive[7:0];")],
    "the pad drive is outside the watcher; the model formulation checks it as P-PAD-*, the direct one only through the -DPAD loopback", group="model", prove="survived", bmc="survived")
mut("p_pincfg_swapped", "PINCFG writes DIR and OD swapped", [("dir_q <= u_a[7:0];\n            od_q  <= u_a[15:8];", "dir_q <= u_a[15:8];\n            od_q  <= u_a[7:0];")],
    "PINCFG is not the watcher; the model formulation checks it as P-PINCFG", group="model", prove="survived", bmc="survived")
mut("p_imm_wins_timed", "an immediate pin write beats a timed firing in the same cycle (spec: the timed write wins)",
    [("assign pout_stage[0] = pout_after_imm;", "assign pout_stage[0] = pout_r;"),
     ("pout_r[15:10] <= pout_stage[NT][15:10];",
      "pout_r[15:10] <= (imm_active ? ((pout_stage[NT] & ~imm_mask) | (imm_val & imm_mask)) : pout_stage[NT]) >> 10;"),
     ("pout_r[7:0]   <= pout_stage[NT][7:0];", "pout_r[7:0]   <= (imm_active ? ((pout_stage[NT] & ~imm_mask) | (imm_val & imm_mask)) : pout_stage[NT]);")],
    "as p_fire_late", group="model", prove="survived", bmc="survived", model_bmc="survived")
mut("p_t0_wins", "thread 0's bits win where both threads' heads fire in one cycle (spec: thread 1 wins)",
    [("pout_r[15:10] <= pout_stage[NT][15:10];", "pout_r[15:10] <= pout_t0wins[15:10];"),
     ("pout_r[7:0]   <= pout_stage[NT][7:0];", "pout_r[7:0]   <= pout_t0wins[7:0];"),
     ("    // POUT register update (ISA 4.4/4.5, ARCH 6): bits 9:8 (host-owned,",
      "    wire [15:0] pout_t1f = thr[1].toq_fire ? ((pout_after_imm & ~thr[1].toq_mask_q[0]) | (thr[1].toq_val_q[0] & thr[1].toq_mask_q[0])) : pout_after_imm;\n"
      "    wire [15:0] pout_t0wins = thr[0].toq_fire ? ((pout_t1f & ~thr[0].toq_mask_q[0]) | (thr[0].toq_val_q[0] & thr[0].toq_mask_q[0])) : pout_t1f;\n"
      "    // POUT register update (ISA 4.4/4.5, ARCH 6): bits 9:8 (host-owned,")],
    "as p_fire_late", group="model", prove="survived", bmc="survived", model_bmc="survived")

# ---- INT: the last bullet of ISA 4.6 (watcher_int_props.v) ---------------------------------------------------
INTNOTE = "INT_done / INT_rd / INT_arm_nodone / INT_CPL_*"
mut("j_int_capture_late", "INT captures one cycle after the first cycle in which TIME has reached t (the vector of c+1)",
    [("wire int_capture  = int_armed_q && reached(time_q, int_t_q);", "wire int_capture  = int_armed_q && reached(time_q - 32'd1, int_t_q);")], INTNOTE)
mut("j_int_capture_early", "INT captures one cycle before TIME has reached t",
    [("wire int_capture  = int_armed_q && reached(time_q, int_t_q);", "wire int_capture  = int_armed_q && reached(time_q + 32'd1, int_t_q);")], INTNOTE)
mut("j_int_capture_unsigned", "INT compares TIME >= t unsigned instead of signed(TIME - t) >= 0",
    [("wire int_capture  = int_armed_q && reached(time_q, int_t_q);", "wire int_capture  = int_armed_q && (time_q >= int_t_q);")], INTNOTE)
mut("j_int_capture_in_arm_cycle", "INT also captures in its arming cycle when TIME has already reached t (spec: the earliest capture is arm + 1)",
    [(I20 + "int_armed_q <= 1'b1;\n" + I20 + "int_t_q     <= u_a;\n" + I20 + "int_ready_q <= 1'b0;\n",
      I20 + "int_armed_q <= !reached(time_q, u_a);\n" + I20 + "int_t_q     <= u_a;\n" + I20 + "int_ready_q <= reached(time_q, u_a);\n" + I20 + "int_val_q   <= pins_q;\n")], INTNOTE)
mut("j_int_sees_write", "the INT capture sees the POUT write of its own cycle (PINS[15:8] taken after the write instead of before)",
    [(I20 + "int_val_q   <= pins_q;", I20 + "int_val_q   <= {pins_q[23:16], pout_stage[NT][15:8], pins_q[7:0]};")], INTNOTE)
mut("j_int_consume_keeps_ready", "INT completing does not consume the sample (the next attempt completes again)",
    [(I16 + "end else if (int_consume) begin\n" + I20 + "int_ready_q <= 1'b0;\n" + I16 + "end\n", I16 + "end\n")], INTNOTE)
mut("j_int_arm_keeps_ready", "a new INT arm does not drop an earlier captured sample",
    [(I20 + "int_t_q     <= u_a;\n" + I20 + "int_ready_q <= 1'b0;\n", I20 + "int_t_q     <= u_a;\n")], INTNOTE)
mut("j_int_xthread_done", "thread 1's INT completes with thread 0's sample ready",
    [("u_done = u_first ? 1'b0 : int_ready_arr[u_tid];", "u_done = u_first ? 1'b0 : int_ready_arr[1'b0];")], INTNOTE)
mut("j_int_xthread_rd", "INT returns the other thread's sample",
    [("u_rd   = {8'b0, int_val_arr[u_tid]};", "u_rd   = {8'b0, int_val_arr[~u_tid]};")], INTNOTE)
mut("j_int_rd_extension", "INT returns the 24-bit sample with the upper byte set",
    [("u_rd   = {8'b0, int_val_arr[u_tid]};", "u_rd   = {8'hFF, int_val_arr[u_tid]};")], INTNOTE)
mut("j_int_treset_keeps", "a thread reset does not clear the INT sampler (ARCH 5: armed samples are cleared)",
    [(I16 + "if (rst || treset[g]) begin\n" + I20 + "int_armed_q <= 1'b0;", I16 + "if (rst) begin\n" + I20 + "int_armed_q <= 1'b0;")], INTNOTE)

# ---- one thread only: the symbolic thread G of the direct proof and the two model copies see each one ----
mut("j_t0_only_evt_plus1", "thread 0 only: evt_time = TIME + 1", [("w_evt_r     <= time_q;", "w_evt_r     <= (g == 0) ? time_q + 32'd1 : time_q;")])
mut("j_t1_only_evt_plus1", "thread 1 only: evt_time = TIME + 1", [("w_evt_r     <= time_q;", "w_evt_r     <= (g == 1) ? time_q + 32'd1 : time_q;")])
mut("j_t1_only_waitp_keeps_en", "thread 1 only: WAITP does not clear en when it completes",
    [(I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n", I16 + "end else if (waitp_finish) begin\n" + I20 + "if (g == 0) w_en_q <= 1'b0;\n")])
mut("j_t0_only_waitp_keeps_en", "thread 0 only: WAITP does not clear en when it completes",
    [(I16 + "end else if (waitp_finish) begin\n" + I20 + "w_en_q <= 1'b0;\n", I16 + "end else if (waitp_finish) begin\n" + I20 + "if (g == 1) w_en_q <= 1'b0;\n")])
mut("j_t1_only_overrun_level", "thread 1 only: overrun also set by a level condition",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && w_pending_r && (w_cond_q[1] || g == 1))")])
mut("j_t0_only_overrun_never", "thread 0 only: overrun is never set",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1] && g != 0)")])
mut("j_t1_only_no_consume_clear", "thread 1 only: WAITE / WAITP consume the event without clearing pending",
    [(I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;\n", I20 + "else if (consume && g == 0)\n" + I24 + "w_pending_r <= 1'b0;\n")])
mut("j_t0_only_timeout_over_event", "thread 0 only: a timeout takes priority over a pending event",
    [("u_rd      = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;", "u_rd      = (w_pending_q[u_tid] && !(u_tid == 1'b0 && !u_rs_zero && reached(time_q, u_a))) ? evt_arr[u_tid] : time_q;")])

# ---- equivalent to the RTL in every reachable state --------------------------------------------------------
mut("j_overrun_no_en", "overrun is set by a holding edge even when the watcher is disabled (the 'w_en_q &&' of the overrun condition dropped)",
    [("else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (cond_hold && w_pending_r && w_cond_q[1])")],
    "equivalent in every reachable state: pending implies enabled (asserted: INV_pend_en / INV-PEND-EN), so the dropped term is always true where it matters; "
    "a proof without that reachability invariant would answer 'no proof' (base case passes, induction fails)", group="equiv", all="survived")

# ---- CONTROLS: nothing the ISA defines changes, so the proofs must NOT reject them ---------------------
mut("p_prev_no_reset", "CONTROL: the edge-detect register is not reset",
    [("        if (rst)\n            pins_prev <= 24'd0;\n        else\n            pins_prev <= pins_q;", "        pins_prev <= pins_q;")],
    "equivalent at the ISA level: the ISA gives no reset value for it, and the watcher is disabled in the first cycle after a reset, when it would be read (R_en)",
    group="control", all="survived")
SYNCGAP = ("RESIDUAL GAP, not a control: the ISA gives no reset value for the synchroniser flops, so nothing is asserted about PINS[7:0] and [23:16] in the first two cycles "
           "after a reset (the 2-cycle latency is asserted from the third); a WATCH issued in the first cycle after a reset is evaluated in the second, against the flops' reset value, "
           "so a flop that leaves reset at 1 can latch a phantom level event that no proof sees.  The real core issues its first instruction long after reset")
mut("j_sync_not_reset", "GAP: the four input-synchroniser flops are not reset",
    [("        if (rst) begin\n            uio_sync0 <= 8'd0;", "        if (1'b0) begin\n            uio_sync0 <= 8'd0;")],
    SYNCGAP, group="gap", all="survived")
mut("j_sync_reset_ones", "GAP: the four input-synchroniser flops are reset to all ones",
    [("            uio_sync0 <= 8'd0;\n            uio_sync1 <= 8'd0;\n            ui_sync0  <= 8'd0;\n            ui_sync1  <= 8'd0;\n",
      "            uio_sync0 <= 8'hFF;\n            uio_sync1 <= 8'hFF;\n            ui_sync0  <= 8'hFF;\n            ui_sync1  <= 8'hFF;\n")],
    SYNCGAP, group="gap", all="survived")
mut("j_pin_cond_not_reset", "CONTROL: reset does not clear the watcher's pin and cond (en still cleared)",
    [(I20 + "w_en_q   <= 1'b0;\n" + I20 + "w_pin_q  <= 5'd0;\n" + I20 + "w_cond_q <= 2'd0;\n", I20 + "w_en_q   <= 1'b0;\n")],
    "equivalent at the ISA level: pin and cond of a disabled watcher cannot be read, and the first WATCH / WAITP arm writes both", group="control", all="survived")
mut("j_evt_cleared_by_watch", "CONTROL: WATCH also zeroes evt_time",
    [(I20 + "if (w_cfg_we)\n" + I24 + "w_pending_r <= 1'b0;\n" + I20 + "else if (consume)\n",
      I20 + "if (w_cfg_we) begin\n" + I24 + "w_pending_r <= 1'b0;\n" + I24 + "w_evt_r <= 32'd0;\n" + I20 + "end else if (consume)\n")],
    "equivalent: evt_time is defined only while pending is set, and WATCH clears pending", group="control", all="survived")
mut("j_evt_cleared_on_consume", "CONTROL: a completing WAITE / WAITP also zeroes evt_time",
    [(I20 + "else if (consume)\n" + I24 + "w_pending_r <= 1'b0;\n", I20 + "else if (consume) begin\n" + I24 + "w_pending_r <= 1'b0;\n" + I24 + "w_evt_r <= 32'd0;\n" + I20 + "end\n")],
    "equivalent: evt_time is defined only while pending is set, and the completion clears pending", group="control", all="survived")


# ---------------------------------------------------------------------------------------------------------
def staged(name: str, subs, tmp: pathlib.Path) -> pathlib.Path:
    """A scratch tree <tmp>/<name>/{src, formal/tio}: mutated RTL, original defs, the job and its wrappers."""
    src = (ROOT / "src" / "tempo_tio.v").read_text()
    for old, new, cnt in subs:
        n = src.count(old)
        if n != cnt:
            raise HarnessError(f"{name}: a substitution applies {n} times, expected {cnt} (did src/tempo_tio.v change?): {old[:70]!r}")
        src = src.replace(old, new)
    if subs and src == (ROOT / "src" / "tempo_tio.v").read_text():
        raise HarnessError(f"{name}: the substitutions leave the RTL unchanged")
    tree = tmp / name
    (tree / "src").mkdir(parents=True)
    (tree / "formal" / "tio").mkdir(parents=True)
    (tree / "src" / "tempo_tio.v").write_text(src)
    shutil.copy(ROOT / "src" / "tempo_defs.vh", tree / "src" / "tempo_defs.vh")
    for f in JOB_FILES:
        shutil.copy(TIO / f, tree / "formal" / "tio" / f)
    return tree


def label_of(wrapper: pathlib.Path, line: int) -> str:
    """The assertion's name: `LABEL: assert(` (direct wrapper) or the trailing `// [LABEL]` (model wrapper)."""
    try:
        text = wrapper.read_text().split("\n")[line - 1]
    except (OSError, IndexError):
        return f"{wrapper.name}:{line}"
    m = re.search(r"\b([A-Za-z_]\w*)\s*:\s*assert\s*\(", text) or re.search(r"//\s*\[([A-Za-z0-9_-]+)\]", text)
    return m.group(1) if m else f"{wrapper.name}:{line}"


def run_sby(tree: pathlib.Path, task: str) -> dict:
    env = dict(os.environ)
    env["PATH"] = f"{OSS_CAD}:" + env.get("PATH", "")
    t0 = time.time()
    try:
        p = subprocess.run(["sby", "-f", "-d", str(tree / f"run_{task}"), "watcher.sby", task], cwd=tree / "formal" / "tio", env=env,
                           capture_output=True, text=True, timeout=SBY_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise HarnessError(f"{tree.name}/{task}: sby timed out after {SBY_TIMEOUT} s")
    except OSError as e:
        raise HarnessError(f"{tree.name}/{task}: cannot run sby: {e}")
    out = p.stdout + p.stderr
    m = re.search(r"DONE \((\w+), rc=(\d+)\)", out)
    if not m:
        raise HarnessError(f"{tree.name}/{task}: sby gave no DONE line (rc={p.returncode}): {out.strip().splitlines()[-1:] }")
    status = m.group(1)
    labels: list[str] = []
    # sby's summary names every failing assertion with its source position, whichever way the engine printed it
    # (the instance path in front of the position may hold a space: `watcher_model_props.\th[1].int_chk .INT_rd`)
    for fm in re.finditer(r"failed assertion (?:.+?) at (\S+?):(\d+)\.\d+-", out):
        lab = label_of(tree / "formal" / "tio" / fm.group(1), int(fm.group(2)))
        if lab not in labels:
            labels.append(lab)
    base = re.search(r"returned (pass|FAIL) for basecase", out)
    ind = re.search(r"returned (pass|FAIL) for induction", out)
    if status == "PASS":
        verdict = "survived"
    elif status == "FAIL":
        if not labels:
            raise HarnessError(f"{tree.name}/{task}: FAIL without a failing assertion in the log")
        verdict = "killed"
    elif status == "UNKNOWN" and task in KINDUCTION and base and base.group(1) == "pass" and ind and ind.group(1) == "FAIL":
        verdict = "no proof"
    else:
        raise HarnessError(f"{tree.name}/{task}: unusable sby result {status} (base {base and base.group(1)}, induction {ind and ind.group(1)})")
    return {"verdict": verdict, "labels": labels, "secs": time.time() - t0}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bmc", action="store_true", help="also run the bounded columns bmc and model_bmc")
    ap.add_argument("--pdr", action="store_true", help="also run the abc pdr columns pdr (on the mutants prove kills) and model_pdr")
    ap.add_argument("-j", "--jobs", type=int, default=8)
    ap.add_argument("--only", nargs="*", default=[], help="run only mutants whose name contains one of these")
    ap.add_argument("--report", action="store_true", help="print verdicts, do not compare them with the expectations")
    args = ap.parse_args()
    cols = BASE_COLUMNS + (BMC_COLUMNS if args.bmc else ()) + (PDR_COLUMNS if args.pdr else ()) + ISA_COLUMNS
    names = [n for n in MUTANTS if not args.only or any(o in n for o in args.only)]
    if not names:
        print("HARNESS ERROR: no mutant selected")
        return 2
    cells = [(n, c) for n in names for c in cols if expect(n, c) is not None]
    run_cols = [c for c in cols if any(cc == c for _, cc in cells)]

    harness: list[str] = []
    results: dict[tuple[str, str], dict] = {}
    with tempfile.TemporaryDirectory() as tmpd:
        tmp = pathlib.Path(tmpd)
        trees: dict[str, pathlib.Path] = {}
        try:
            trees["(baseline)"] = staged("baseline", [], tmp)
            for n in names:
                trees[n] = staged(n, MUTANTS[n]["subs"], tmp)
        except HarnessError as e:
            print(f"HARNESS ERROR: {e}")
            return 2

        def job(key: tuple[str, str]):
            try:
                return key, run_sby(trees[key[0]], key[1])
            except HarnessError as e:
                return key, {"error": str(e)}

        # the baseline first: if the unmutated copy does not PASS every column, nothing below means anything
        with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            for key, r in ex.map(job, [("(baseline)", c) for c in run_cols]):
                results[key] = r
        for c in run_cols:
            r = results[("(baseline)", c)]
            if "error" in r:
                harness.append(r["error"])
            elif r["verdict"] != "survived":
                harness.append(f"baseline (unmutated copy) is {r['verdict']} in column {c}, expected to PASS: {r['labels']}")
        if harness:
            print("HARNESS ERROR (baseline):\n  " + "\n  ".join(harness))
            return 2
        # slowest first (pdr), so that the pool is not left waiting for one long job at the end
        order = sorted(cells, key=lambda k: 0 if k[1] in PDR_COLUMNS else 1)
        with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            for key, r in ex.map(job, order):
                results[key] = r

    bad = 0
    tally = {c: {"killed": 0, "no proof": 0, "survived": 0} for c in run_cols}
    by_group: dict[str, dict[str, dict[str, int]]] = {}
    print(f"baseline (unmutated copy, staged the same way): PASS in {', '.join(run_cols)}")
    print(f"{'mutant':30s} {'group':8s} " + " ".join(f"{c:11s}" for c in run_cols) + " failing assertions (first killing column) | why [note]")
    for n in names:
        cell, flag, labs = {}, "", []
        grp = MUTANTS[n]["group"]
        # the ISA-only builds come first, so the assertions named are the ISA rules' wherever they kill
        for c in sorted(run_cols, key=lambda c: 0 if c in ISA_COLUMNS else 1):
            exp = expect(n, c)
            if exp is None:
                cell[c] = "-"
                continue
            r = results[(n, c)]
            if "error" in r:
                harness.append(r["error"])
                cell[c] = "HARNESS ERR"
                continue
            tally[c][r["verdict"]] += 1
            g = by_group.setdefault(grp, {}).setdefault(c, {"killed": 0, "no proof": 0, "survived": 0, "n": 0})
            g[r["verdict"]] += 1
            g["n"] += 1
            cell[c] = r["verdict"] + ("" if args.report or r["verdict"] == exp else "!")
            if not args.report and r["verdict"] != exp:
                bad += 1
                flag += f" <-- {c}: got {r['verdict']}, expected {exp}"
            if r["verdict"] == "killed" and not labs:
                labs = r["labels"]
        row = [cell[c] for c in run_cols]
        lab = ",".join(labs[:5]) + ("..." if len(labs) > 5 else "")
        note = f" [{MUTANTS[n]['note']}]" if MUTANTS[n]["note"] else ""
        print(f"{n:30s} {grp:8s} " + " ".join(f"{x:11s}" for x in row) + f" {lab:48s} | {MUTANTS[n]['why']}{note}{flag}")
    print()
    for c in run_cols:
        t = tally[c]
        print(f"{c:15s} killed {t['killed']:3d}   no proof {t['no proof']:3d}   survived {t['survived']:3d}   of {sum(t.values())} run")
    print()
    for grp in ("required", "model", "s5", "deep", "equiv", "control", "gap", "scope"):
        if grp in by_group:
            parts = []
            for c in run_cols:
                g = by_group[grp].get(c)
                if g:
                    parts.append(f"{c}: {g['killed']} killed / {g['no proof']} no proof / {g['survived']} survived")
            print(f"group {grp:9s} {sum(1 for n in names if MUTANTS[n]['group'] == grp):3d} mutants   " + "; ".join(parts))
    if harness:
        print("\nHARNESS ERROR (these are failures of the harness, not rejected mutants):\n  " + "\n  ".join(harness))
        return 2
    if bad:
        print(f"\n{bad} verdict(s) differ from the expectation (marked !)")
        return 1
    print("\nall verdicts as expected" if not args.report else "\n(report mode: expectations not compared)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
