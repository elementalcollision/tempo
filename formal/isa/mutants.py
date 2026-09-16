#!/usr/bin/env python3
"""Mutation check of the ISA formal checks: plant one bug at a time in a copy
of tempo_core.v / tempo_alu.v, run isa.sby's `bmc` task against it (SMT engine,
shallow depth) and report which assertion in isa_props.v catches it. Every
mutant must FAIL; a mutant that passes means the checks have a hole.

Run from the repo root:  python3 formal/isa/mutants.py   (needs sby on PATH)
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
ISA = ROOT / "formal" / "isa"

MUTANTS = {
    # name: (file, original text, mutated text)
    "sra_as_srl":    ("alu",  "`OP_SRA,  `OP_SRAI:  y = sra_res;", "`OP_SRA,  `OP_SRAI:  y = srl_res;"),
    "branch_base":   ("core", "wire [31:0]   branch_target32 = {{(32-AW){1'b0}}, pc_plus1} + off_sext;",
                              "wire [31:0]   branch_target32 = {{(32-AW){1'b0}}, pc_r[exe_t]} + off_sext;"),
    "djnz_inverted": ("core", "`OP_DJNZ: branch_cond = (alu_y != 32'b0);", "`OP_DJNZ: branch_cond = (alu_y == 32'b0);"),
    "lb_lane_swap":  ("core", "(mem_lo_r[exe_t]==2'b01) ? wb_word[15:8]  :", "(mem_lo_r[exe_t]==2'b01) ? wb_word[23:16]  :"),
    "sb_full_mask":  ("core", "wire [3:0]    mem_be_sel     = is_byte ? (4'b0001 << eff_addr32[1:0]) : 4'hF;",
                              "wire [3:0]    mem_be_sel     = 4'hF;"),
    "to_on_all":     ("core", "if (is_unit_op && u_flag_we) to_flag_r[gt] <= u_flag;", "if (u_flag_we) to_flag_r[gt] <= u_flag;"),
    "link_off":      ("core", "wire [31:0]   link_val        = {{(32-AW){1'b0}}, pc_plus1};",
                              "wire [31:0]   link_val        = {{(32-AW){1'b0}}, pc_r[exe_t]};"),
    "sltu_signed":   ("alu",  "assign ltu = (a < b);", "assign ltu = ($signed(a) < $signed(b));"),
    "r0_written":    ("core", "wire        rf_we      = (rf_we_load || rf_we_done) && (rf_waddr != 3'b0);",
                              "wire        rf_we      = (rf_we_load || rf_we_done);"),
    "halt_no_code":  ("core", "haltcode_r[gt] <= imm16[7:0];", "haltcode_r[gt] <= 8'b0;"),
}

SBY = """[options]
mode bmc
depth {depth}

[engines]
smtbmc boolector

[script]
read_verilog -formal -I. -DTEMPO_FORMAL isa_props.v
read_verilog -formal -I. -DTEMPO_FORMAL tempo_isa_spec.v
read_verilog -formal -I. -DTEMPO_FORMAL tempo_core.v
read_verilog -formal -I. -DTEMPO_FORMAL tempo_alu.v
prep -top isa_props

[files]
isa_props.v
tempo_isa_spec.v
tempo_defs.vh
tempo_core.v
tempo_alu.v
"""


def main(depth: int = 12) -> int:
    core = (ROOT / "src" / "tempo_core.v").read_text()
    alu = (ROOT / "src" / "tempo_alu.v").read_text()
    lines = (ISA / "isa_props.v").read_text().splitlines()
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        for name, (which, old, new) in MUTANTS.items():
            src = alu if which == "alu" else core
            if old not in src:
                print(f"{name:14s} SKIP (pattern not found; RTL changed?)")
                bad += 1
                continue
            d = pathlib.Path(tmp) / name
            d.mkdir()
            for f in ("isa_props.v", "tempo_isa_spec.v"):
                shutil.copy(ISA / f, d / f)
            shutil.copy(ROOT / "src" / "tempo_defs.vh", d / "tempo_defs.vh")
            (d / "tempo_alu.v").write_text(alu.replace(old, new) if which == "alu" else alu)
            (d / "tempo_core.v").write_text(core.replace(old, new) if which == "core" else core)
            (d / "m.sby").write_text(SBY.format(depth=depth))
            r = subprocess.run(["sby", "-f", "m.sby"], cwd=d, capture_output=True, text=True)
            log = r.stdout + r.stderr
            m = re.search(r"Assert failed in isa_props: isa_props\.v:(\d+)", log)
            step = re.search(r"Assert failed in isa_props: .* step (\d+)", log)
            if "DONE (FAIL" in log and m:
                ln = int(m.group(1))
                print(f"{name:14s} caught by isa_props.v:{ln}  {lines[ln - 1].strip()[:70]}"
                      + (f"  (step {step.group(1)})" if step else ""))
            else:
                bad += 1
                status = re.search(r"DONE \((\w+)", log)
                print(f"{name:14s} NOT CAUGHT ({status.group(1) if status else 'no result'})")
    print(f"{len(MUTANTS) - bad}/{len(MUTANTS)} mutants caught")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 12))
