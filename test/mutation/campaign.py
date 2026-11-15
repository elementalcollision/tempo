#!/usr/bin/env python3
"""Mutation-testing campaign for the TEMPO RTL (docs/spec/VERIFICATION.md,
docs/RESEARCH.md 2b-2).

Each mutant plants one representative fault in one RTL file (an exact text
substitution from the catalogue below: off-by-one compares, inverted
conditions, swapped operands, dropped guards, stuck flags). For every mutant
the runner copies the repo to a scratch workspace, applies the fault, runs
the selected suites against it and records which suites kill it:

    unit      the module's cocotb unit tests (test/unit/<module>)
    system    the system tests through the SPI host port (test_system)
    firmware  fw/examples vs. the protocol peer models (test_firmware)
    protocols the protocol firmware modules vs. their peer models (USB,
              10BASE-T, JTAG/SWD, PS/2, 1-Wire, CAN, SPI, I2C, UART, the
              bridge, LIN, WS2812), shortest first, stopping at the first
              module that fails
    cosim     ISS-vs-RTL co-simulation (COSIM_SEEDS random programs)
    formal    the SymbiYosys job that covers the module (formal/)

A mutant that no suite kills is checked for equivalence with the original
module (Yosys equiv_simple/equiv_induct on the module alone); an equivalent
mutant is not a gap in the tests but a redundant expression in the RTL.

Run from the repo root (needs the venv, Icarus and, for `formal`, sby):
    python3 test/mutation/campaign.py                  # everything, 4 in parallel
    python3 test/mutation/campaign.py --only tio_ --suites unit,formal
    python3 test/mutation/campaign.py --list
    python3 test/mutation/campaign.py --suites protocols --merge --no-equiv --jobs 10
                                  # one suite added to the existing results
Writes docs/MUTATION.md and test/mutation/results.json.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field

ROOT = pathlib.Path(__file__).resolve().parents[2]
OSS_CAD = pathlib.Path(os.environ.get("OSS_CAD_SUITE_BIN") or pathlib.Path.home() / "ttsetup" / "oss-cad-suite" / "bin")


@dataclass(frozen=True)
class Mutant:
    name: str
    file: str            # under src/
    fault: str           # what a reader would call the bug
    old: str
    new: str
    unit: str | None     # test/unit/<dir> that covers the module (None: no unit tests)
    formal: str | None   # formal job: "<dir>/<job>.sby[:task]"


# ---------------------------------------------------------------------------
# The catalogue: 46 faults across every RTL module.
# ---------------------------------------------------------------------------
CATALOGUE: list[Mutant] = [
    # ---- core / ALU (the ten planted bugs of formal/isa/mutants.py) ----
    Mutant("core_sra_as_srl", "tempo_alu.v", "SRA implemented as SRL",
           "`OP_SRA,  `OP_SRAI:  y = sra_res;", "`OP_SRA,  `OP_SRAI:  y = srl_res;", "core", "isa/isa.sby:bmc"),
    Mutant("core_sltu_signed", "tempo_alu.v", "SLTU/BLTU compare signed",
           "assign ltu = (a < b);", "assign ltu = ($signed(a) < $signed(b));", "core", "isa/isa.sby:bmc"),
    Mutant("core_branch_base", "tempo_core.v", "branch offset relative to PC instead of PC+1",
           "wire [31:0]   branch_target32 = {{(32-AW){1'b0}}, pc_plus1} + off_sext;",
           "wire [31:0]   branch_target32 = {{(32-AW){1'b0}}, pc_r[exe_t]} + off_sext;", "core", "isa/isa.sby:bmc"),
    Mutant("core_djnz_inverted", "tempo_core.v", "DJNZ branches when the counter reaches 0",
           "`OP_DJNZ: branch_cond = (alu_y != 32'b0);", "`OP_DJNZ: branch_cond = (alu_y == 32'b0);", "core", "isa/isa.sby:bmc"),
    Mutant("core_lb_lane_swap", "tempo_core.v", "LB lane 1 returns lane 2",
           "(mem_lo_r[exe_t]==2'b01) ? wb_word[15:8]  :", "(mem_lo_r[exe_t]==2'b01) ? wb_word[23:16]  :", "core", "isa/isa.sby:bmc"),
    Mutant("core_sb_full_mask", "tempo_core.v", "SB writes all four byte lanes",
           "wire [3:0]    mem_be_sel     = is_byte ? (4'b0001 << eff_addr32[1:0]) : 4'hF;",
           "wire [3:0]    mem_be_sel     = 4'hF;", "core", "isa/isa.sby:bmc"),
    Mutant("core_to_on_all", "tempo_core.v", "TO flag written by non-unit ops too",
           "if (is_unit_op && u_flag_we) to_flag_r[gt] <= u_flag;", "if (u_flag_we) to_flag_r[gt] <= u_flag;", "core", "isa/isa.sby:bmc"),
    Mutant("core_link_off", "tempo_core.v", "JAL/JALR link = PC instead of PC+1",
           "wire [31:0]   link_val        = {{(32-AW){1'b0}}, pc_plus1};",
           "wire [31:0]   link_val        = {{(32-AW){1'b0}}, pc_r[exe_t]};", "core", "isa/isa.sby:bmc"),
    Mutant("core_r0_written", "tempo_core.v", "writes to r0 not dropped",
           "wire        rf_we      = (rf_we_load || rf_we_done) && (rf_waddr != 3'b0);",
           "wire        rf_we      = (rf_we_load || rf_we_done);", "core", "isa/isa.sby:bmc"),
    Mutant("core_halt_no_code", "tempo_core.v", "HALT code not captured",
           "haltcode_r[gt] <= imm16[7:0];", "haltcode_r[gt] <= 8'b0;", "core", "isa/isa.sby:bmc"),
    # ---- timed I/O ----
    Mutant("tio_reached_late", "tempo_tio.v", "\"TIME has reached t\" one cycle late (strictly after)",
           "            reached = ~diff[31];", "            reached = ~diff[31] & (diff != 32'd0);", "tio", "tio/outt_exact.sby:bmc"),
    Mutant("tio_fall_as_rise", "tempo_tio.v", "falling-edge watcher condition detects rising edges",
           "                                                  : ( pin_old & ~pin_cur);",
           "                                                  : (~pin_old &  pin_cur);", "tio", "tio/watcher.sby:prove"),
    Mutant("tio_level_low_inv", "tempo_tio.v", "level-low watcher condition inverted",
           "wire cond_hold = (w_cond_q == 2'd0) ? ~pin_cur :", "wire cond_hold = (w_cond_q == 2'd0) ?  pin_cur :", "tio", "tio/watcher.sby:prove"),
    Mutant("tio_overrun_on_level", "tempo_tio.v", "overrun also set for level conditions",
           "else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])", "else if (w_en_q && cond_hold && w_pending_r)", "tio", "tio/watcher.sby:prove"),
    Mutant("tio_int_stale", "tempo_tio.v", "INT samples the previous cycle's pins",
           "                    int_val_q   <= pins_q;", "                    int_val_q   <= pins_prev;", "tio", "tio/watcher.sby:prove"),
    Mutant("tio_fire_empty", "tempo_tio.v", "timed-output head fires even when the queue is empty",
           "wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[0]);",
           "wire toq_fire = reached(time_q, toq_t_q[0]);", "tio", "tio/outt_exact.sby:bmc"),
    Mutant("tio_late_never", "tempo_tio.v", "LATE never set by a late timed write",
           "wire toq_late_set = toq_push_accept && reached(time_q, toq_push_time);",
           "wire toq_late_set = 1'b0;", "tio", None),
    Mutant("tio_sync_short", "tempo_tio.v", "uio input synchronizer one flop short",
           "            uio_sync1 <= uio_sync0;", "            uio_sync1 <= uio_in;", "tio", "tio/watcher.sby:prove"),
    # ---- serializer ----
    Mutant("ser_frac_dropped", "tempo_ser.v", "fractional period carry dropped (434.03 -> 434)",
           "wire [31:0] t_next_new = t_next_q + {8'b0, period_q[31:8]} + {31'b0, frac_carry};",
           "wire [31:0] t_next_new = t_next_q + {8'b0, period_q[31:8]};", "ser", None),
    Mutant("ser_cpha_drive_swap", "tempo_ser.v", "clocked mode drives on the sampling edge",
           "wire drive_ev = clocked_like ? (cpha ? lead_pulse  : trail_pulse) : 1'b0;",
           "wire drive_ev = clocked_like ? (cpha ? trail_pulse : lead_pulse ) : 1'b0;", "ser", None),
    Mutant("ser_nrzi_inverted", "tempo_ser.v", "NRZI toggles on 1 instead of 0",
           "if (tx_will_output && (active_bit == 1'b0)) out_lvl_q <= ~out_lvl_q;",
           "if (tx_will_output && (active_bit == 1'b1)) out_lvl_q <= ~out_lvl_q;", "ser", None),
    Mutant("ser_msb_ignored", "tempo_ser.v", "msb_first ignored for continuing bits",
           "wire [4:0] cont_idx = msb_first ? (tx_nbits_q - tx_pos_q) : tx_pos_q;",
           "wire [4:0] cont_idx = tx_pos_q;", "ser", None),
    Mutant("ser_half_quarter", "tempo_ser.v", "Manchester mid-bit at a quarter period",
           "wire [31:0] half_off  = {9'b0,  period_q[31:9]};   // floor(period/2)",
           "wire [31:0] half_off  = {10'b0, period_q[31:10]};  // floor(period/2)", "ser", None),
    Mutant("ser_lead_polarity", "tempo_ser.v", "slave mode: leading edge detected on the trailing transition",
           "wire lead_ext  = slave_mode && (clkpin_prev_q == cpol)  && (pin_in_clk == ~cpol);",
           "wire lead_ext  = slave_mode && (clkpin_prev_q == ~cpol) && (pin_in_clk == cpol);", "ser", None),
    Mutant("ser_rx_never_done", "tempo_ser.v", "RX word completes one bit late",
           "wire        rx_word_done   = (rx_pos_q == rx_nbits_q);",
           "wire        rx_word_done   = (rx_pos_q == rx_nbits_q + 5'd1);", "ser", None),
    Mutant("serblk_unit1_lost", "tempo_ser_block.v", "SER ops always go to unit 0",
           "wire sel0   = !u_f;", "wire sel0   = 1'b1;", "ser", None),
    # ---- CRC ----
    Mutant("crc_fb_no_input", "tempo_crc.v", "feedback ignores the input bit",
           "      fb = c[31] ^ b;", "      fb = c[31];", "crc", None),
    Mutant("crc_shift_right", "tempo_crc.v", "register shifts right instead of left",
           "      crc_step = {c[30:0], 1'b0} ^ (fb ? p : 32'd0);", "      crc_step = {1'b0, c[31:1]} ^ (fb ? p : 32'd0);", "crc", None),
    Mutant("crc_width_off", "tempo_crc.v", "width alignment off by one",
           "wire [4:0] shift_amt = 5'd31 - width_m1;  // 32 - width", "wire [4:0] shift_amt = 5'd30 - width_m1;  // 32 - width", "crc", None),
    Mutant("crcblk_refin_t0", "tempo_crc_block.v", "refin never set for thread 0",
           "if (is_cfg && !u_tid) refin_q0 <= u_a[8];", "if (is_cfg && !u_tid) refin_q0 <= 1'b0;", "crc", None),
    # ---- FIFO ----
    Mutant("fifo_full_early", "tempo_fifo.v", "full at DEPTH-1 entries",
           "assign full  = (level_r == DEPTH);", "assign full  = (level_r == DEPTH - 1);", "fifo", "fifo/fifo.sby:bmc"),
    Mutant("fifo_tail_nowrap", "tempo_fifo.v", "tail pointer wrap dropped (equivalent for DEPTH=4)",
           "tail_r      <= (tail_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : tail_r + 1'b1;",
           "tail_r      <= tail_r + 1'b1;", "fifo", "fifo/fifo.sby:bmc"),
    Mutant("fifo_pop_empty", "tempo_fifo.v", "pop from an empty FIFO honoured",
           "wire do_pop  = pop  & ~empty;", "wire do_pop  = pop;", "fifo", "fifo/fifo.sby:bmc"),
    Mutant("fifo_no_rescue", "tempo_fifo.v", "push into a full FIFO with a simultaneous pop dropped",
           "wire do_push = push & (~full | pop);", "wire do_push = push & ~full;", "fifo", "fifo/fifo.sby:bmc"),
    # ---- arbiter ----
    Mutant("arb_steal_never", "tempo_arb.v", "host can starve (no steal)",
           "wire         steal = (steal_cnt >= STEAL[CW-1:0]);", "wire         steal = 1'b0;", "core", "arb/arb.sby"),
    Mutant("arb_steal_early", "tempo_arb.v", "host steals after 1 cycle instead of 16",
           "wire         steal = (steal_cnt >= STEAL[CW-1:0]);", "wire         steal = (steal_cnt >= 1);", "core", "arb/arb.sby"),
    Mutant("arb_rvalid_on_write", "tempo_arb.v", "h_rvalid also pulses for host writes",
           "else h_rvalid <= h_grant & !h_we;", "else h_rvalid <= h_grant;", "host", "arb/arb.sby"),
    # ---- system unit ----
    Mutant("sys_popnb_flag_inv", "tempo_sys.v", "POPNB sets TO when the FIFO is not empty",
           "            u_flag    = h2c_empty;", "            u_flag    = !h2c_empty;", "sys", None),
    Mutant("sys_waitsigc_noclear", "tempo_sys.v", "WAITSIGC does not clear the flags it waited on",
           "end else if ((sys_active && u_sub == `SUB_SIGCLR) || waitsigc_fire) begin",
           "end else if (sys_active && u_sub == `SUB_SIGCLR) begin", "sys", None),
    Mutant("sys_irq_no_c2h", "tempo_sys.v", "IRQ ignores the C2H-non-empty mask bit",
           "assign irq = |(flags_q & irq_mask[7:0]) | (irq_mask[8] & !h_c2h_empty) | (irq_mask[9] & |halted);",
           "assign irq = |(flags_q & irq_mask[7:0]) | (irq_mask[9] & |halted);", "sys", None),
    Mutant("sys_h2c_ovf_never", "tempo_sys.v", "H2C overflow never flagged",
           "wire   h2c_ovf_event = h_push && !h2c_room;", "wire   h2c_ovf_event = 1'b0;", "sys", None),
    # ---- host port ----
    Mutant("host_7bit_bytes", "tempo_host.v", "SPI bytes end after 7 bits",
           "wire       byte_done = sck_rise & (bit_cnt == 3'd7);", "wire       byte_done = sck_rise & (bit_cnt == 3'd6);", "host", None),
    Mutant("host_pc1_default", "tempo_host.v", "thread 1 default reset vector 0 instead of 0x200",
           "      pc_init_1   <= 10'h200;", "      pc_init_1   <= 10'h000;", "host", None),
    Mutant("host_ctrl_swap", "tempo_host.v", "CTRL readback swaps the run bits",
           "      `CSR_CTRL:     csr_rd = {30'b0, run[1], run[0]};", "      `CSR_CTRL:     csr_rd = {30'b0, run[0], run[1]};", "host", None),
    # ---- memory, top ----
    Mutant("mem_lane1_src", "tempo_mem.v", "byte lane 1 written from lane 0 of wdata",
           "if (be[1]) mem[addr][15:8]  <= wdata[15:8];", "if (be[1]) mem[addr][15:8]  <= wdata[7:0];", "core", None),
    Mutant("top_rst_unsynced", "tt_um_elementalcollision_tempo.v", "reset synchronizer bypassed",
           "wire rst = rst_sync[1] | ~rst_n;   // assert immediately, release synchronously",
           "wire rst = ~rst_n;   // assert immediately, release synchronously", "top", None),
]

SUITES = ("unit", "system", "firmware", "protocols", "cosim", "formal")

# The protocols suite, roughly shortest first (Icarus wall time), so that a mutant one of the
# short modules kills does not pay for the long ones; the first module that fails decides.
PROTOCOL_MODULES = ("test_fw_ws2812", "test_fw_eth", "test_fw_jtag_swd", "test_fw_ps2", "test_fw_can", "test_fw_usb",
                    "test_fw_onewire", "test_fw_i2c", "test_fw_spi", "test_fw_uart", "test_fw_bridge", "test_fw_lin")
PROTOCOL_TIMEOUT = 5400   # s per module; test_fw_lin takes about 1,800 s under Icarus on a loaded Mac mini
EXCLUDE = ["--exclude", ".git", "--exclude", ".venv", "--exclude", "runs", "--exclude", "tt", "--exclude", "tt_submission",
           "--exclude", "macro", "--exclude", "docs", "--exclude", "sim_build", "--exclude", "*.fst", "--exclude", "*.xml",
           "--exclude", "__pycache__", "--exclude", "syn/out", "--exclude", "build", "--exclude", "test/mutation",
           "--exclude", "formal/*/*_bmc", "--exclude", "formal/*/*_prove", "--exclude", "formal/*/*_cover",
           "--exclude", "formal/isa/isa_*/", "--exclude", "formal/*/*/status.sqlite"]   # dirs only: isa_props.v must be copied


@dataclass
class Result:
    name: str
    results: dict = field(default_factory=dict)   # suite -> "killed" | "survived" | "skipped" | "error"
    detail: dict = field(default_factory=dict)    # suite -> short text
    equivalent: bool | None = None
    seconds: float = 0.0


def env_for(ws: pathlib.Path) -> dict:
    env = dict(os.environ)
    # Homebrew's Icarus (the project's simulator) before the OSS CAD Suite (sby, yosys):
    # the suite ships a newer iverilog whose output the Homebrew vvp refuses to run.
    env["PATH"] = f"{ROOT / '.venv' / 'bin'}:/opt/homebrew/bin:{OSS_CAD}:" + env.get("PATH", "")
    env["PYTHONPATH"] = f"{ws}:{ws / 'test'}"
    env.pop("COCOTB_TESTCASE", None)
    return env


def run(cmd: list[str], cwd: pathlib.Path, env: dict, timeout: int = 1800) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        def txt(x):
            return x.decode(errors="replace") if isinstance(x, bytes) else (x or "")
        return 124, txt(e.stdout) + txt(e.stderr) + "\nTIMEOUT"


COCOTB_SUMMARY = re.compile(r"TESTS=(\d+) PASS=(\d+) FAIL=(\d+)")


def cocotb_verdict(rc: int, out: str) -> tuple[str, str]:
    m = COCOTB_SUMMARY.search(out)
    if m:
        tests, passed, failed = map(int, m.groups())
        return ("killed" if failed else "survived"), f"{failed}/{tests} failed"
    if rc != 0:
        return "killed", "build or run error (rc %d)" % rc
    return "error", "no cocotb summary"


def sby_verdict(rc: int, out: str) -> tuple[str, str]:
    m = re.search(r"DONE \((\w+), rc=(\d+)\)", out)
    if not m:
        if re.search(r"was asserted in frame \d+", out):
            return "killed", "abc counterexample (witness replay failed)"
        return "error", "no sby result"
    status = m.group(1)
    if status == "FAIL":
        where = re.search(r"Assert failed in \w+: ([\w./]+:\d+)", out)
        return "killed", f"assertion {where.group(1) if where else ''}".strip()
    if status == "PASS":
        return "survived", "pass"
    return "error", status


def run_suite(suite: str, m: Mutant, ws: pathlib.Path, env: dict, cosim_seeds: int) -> tuple[str, str]:
    if suite == "unit":
        if m.unit is None:
            return "skipped", "no unit tests for this module"
        rc, out = run(["make", "-C", str(ws / "test" / "unit" / m.unit)], ws, env)
        return cocotb_verdict(rc, out)
    if suite == "system":
        rc, out = run(["make", "-C", str(ws / "test"), "COCOTB_TEST_MODULES=test_system"], ws, env)
        return cocotb_verdict(rc, out)
    if suite == "firmware":
        rc, out = run(["make", "-C", str(ws / "test"), "COCOTB_TEST_MODULES=test_firmware"], ws, env)
        return cocotb_verdict(rc, out)
    if suite == "protocols":
        times = []
        for mod in PROTOCOL_MODULES:
            t1 = time.time()
            rc, out = run(["make", "-C", str(ws / "test"), "NO_DUMP=yes", f"COCOTB_TEST_MODULES={mod}"], ws, env,
                          timeout=PROTOCOL_TIMEOUT)
            times.append(f"{mod[8:]} {time.time() - t1:.0f}s")
            if out.endswith("TIMEOUT"):
                return "killed", f"{mod}: no result within {PROTOCOL_TIMEOUT} s (wall-clock timeout); " + ", ".join(times)
            verdict, detail = cocotb_verdict(rc, out)
            if verdict != "survived":
                return verdict, f"{mod}: {detail}; " + ", ".join(times)
        return "survived", f"all {len(PROTOCOL_MODULES)} modules pass; " + ", ".join(times)
    if suite == "cosim":
        rc, out = run(["make", "-C", str(ws / "test"), "COCOTB_TEST_MODULES=cosim.test_cosim", f"COSIM_SEEDS={cosim_seeds}"], ws, env)
        return cocotb_verdict(rc, out)
    if suite == "formal":
        if m.formal is None:
            return "skipped", "no formal job for this module"
        job, _, task = m.formal.partition(":")
        jobdir, sby = job.split("/")
        if job == "isa/isa.sby":
            # counterexamples, not depth: the SMT engine finds and replays them in seconds,
            # where abc bmc3's witness replay fails on this design (see formal/isa/mutants.py)
            f = ws / "formal" / jobdir / sby
            f.write_text(f.read_text().replace("bmc: abc bmc3", "bmc: smtbmc boolector").replace("bmc: depth 30", "bmc: depth 12"))
        cmd = ["sby", "-f", sby] + ([task] if task else [])
        rc, out = run(cmd, ws / "formal" / jobdir, env, timeout=1200)
        return sby_verdict(rc, out)
    raise ValueError(suite)


def module_of(file: str) -> str:
    return file[:-2]


def equivalence(m: Mutant, ws: pathlib.Path, env: dict) -> bool | None:
    """Yosys equivalence of the mutated module against the original (module alone)."""
    mod = module_of(m.file)
    if mod == "tempo_mem":
        return None          # 1024x32 memory array: equiv_induct does not close in useful time
    # submodules the mutated file instantiates (read unmutated from the same tree)
    DEPS = {
        "tempo_core": ["tempo_alu.v"],
        "tempo_ser_block": ["tempo_ser.v"],
        "tempo_crc_block": ["tempo_crc.v"],
        "tempo_sys": ["tempo_fifo.v"],
        "tempo_top": ["tempo_core.v", "tempo_alu.v", "tempo_arb.v", "tempo_mem.v", "tempo_tio.v", "tempo_ser.v",
                      "tempo_ser_block.v", "tempo_crc.v", "tempo_crc_block.v", "tempo_sys.v", "tempo_host.v", "tempo_fifo.v"],
    }
    DEPS["tt_um_elementalcollision_tempo"] = ["tempo_top.v"] + DEPS["tempo_top"]
    deps = " ".join(str(ROOT / "src" / f) for f in DEPS.get(mod, []))
    gate_deps = " ".join(str(ws / "src" / f) for f in DEPS.get(mod, []))
    script = f"""
read_verilog -I {ROOT / 'src'} {deps} {ROOT / 'src' / m.file}
hierarchy -top {mod}
proc; flatten; memory; opt_clean
rename {mod} gold
design -stash gold
read_verilog -I {ws / 'src'} {gate_deps} {ws / 'src' / m.file}
hierarchy -top {mod}
proc; flatten; memory; opt_clean
rename {mod} gate
design -stash gate
design -copy-from gold -as gold gold
design -copy-from gate -as gate gate
equiv_make gold gate equiv
hierarchy -top equiv
async2sync
equiv_simple -seq 4
equiv_induct -seq 4
equiv_status
"""
    sf = ws / "_equiv.ys"
    sf.write_text(script)
    rc, out = run(["yosys", "-s", str(sf)], ws, env, timeout=600)
    if "Equivalence successfully proven!" in out:
        return True
    if re.search(r"Of those cells \d+ are proven and [1-9]\d* are unproven", out):
        return False
    return None


def run_mutant(m: Mutant, suites: tuple[str, ...], cosim_seeds: int, keep: bool, equiv: bool = True) -> Result:
    t0 = time.time()
    res = Result(m.name)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"mut_{m.name}_"))
    ws = tmp / "ws"
    try:
        subprocess.run(["rsync", "-a"] + EXCLUDE + [str(ROOT) + "/", str(ws) + "/"], check=True)
        target = ws / "src" / m.file
        src = target.read_text()
        if src.count(m.old) != 1:
            for s in suites:
                res.results[s] = "error"
                res.detail[s] = f"pattern occurs {src.count(m.old)} times"
            return res
        target.write_text(src.replace(m.old, m.new))
        env = env_for(ws)
        for s in suites:
            t1 = time.time()
            try:
                verdict, detail = run_suite(s, m, ws, env, cosim_seeds)
            except Exception as e:                      # noqa: BLE001 - keep the campaign alive
                verdict, detail = "error", f"{type(e).__name__}: {e}"
            res.results[s] = verdict
            res.detail[s] = f"{detail} ({time.time() - t1:.0f}s)"
        if equiv:
            try:
                res.equivalent = equivalence(m, ws, env)
            except Exception:                           # noqa: BLE001
                res.equivalent = None
    finally:
        res.seconds = time.time() - t0
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
    return res


def write_report(results: list[Result], suites: tuple[str, ...], cosim_seeds: int, out_md: pathlib.Path, out_json: pathlib.Path,
                 header: str | None = None) -> None:
    by = {m.name: m for m in CATALOGUE}
    out_json.write_text(json.dumps([r.__dict__ for r in results], indent=1))
    sym = {"killed": "killed", "survived": "**survived**", "skipped": "n/a", "error": "error"}
    header = header or (f"Generated by `test/mutation/campaign.py` on {time.strftime('%Y-%m-%d')} "
                        f"(suites: {', '.join(suites)}; cosim with {cosim_seeds} seeds).")
    lines = ["# Mutation testing campaign", "", header, "",
             "Each row plants one fault in the RTL and reports which suites fail against it. "
             "\"n/a\": the suite does not cover that module. \"equivalent\": Yosys (equiv_simple + "
             "equiv_induct on the module alone) proves the mutated module equal to the original, so no "
             "test can tell them apart and the expression is redundant; \"unproven\" means the module "
             "differs or the proof did not close, not that a difference was shown. "
             "The kill rates count the mutants that are not proven equivalent.", "",
             "| mutant | module | fault | " + " | ".join(suites) + " | equivalent | s |",
             "|---|---|---|" + "|".join("---" for _ in suites) + "|---|---|"]
    for r in results:
        m = by[r.name]
        eq = {True: "**equivalent**", False: "unproven", None: "?"}[r.equivalent]
        lines.append(f"| `{r.name}` | {module_of(m.file)} | {m.fault} | "
                     + " | ".join(sym.get(r.results.get(s, "skipped"), "?") for s in suites)
                     + f" | {eq} | {r.seconds:.0f} |")
    lines += ["", "## Kill rates", "", "| suite | applicable | killed | rate |", "|---|---|---|---|"]
    nonequiv = [r for r in results if r.equivalent is not True]
    for s in suites:
        appl = [r for r in nonequiv if r.results.get(s) in ("killed", "survived")]
        killed = [r for r in appl if r.results[s] == "killed"]
        rate = f"{100 * len(killed) / len(appl):.0f}%" if appl else "-"
        lines.append(f"| {s} | {len(appl)} | {len(killed)} | {rate} |")
    any_killed = [r for r in nonequiv if any(v == "killed" for v in r.results.values())]
    lines.append(f"| **any suite** | {len(nonequiv)} | {len(any_killed)} | "
                 f"{100 * len(any_killed) / len(nonequiv):.0f}% |" if nonequiv else "")
    survivors = [r for r in nonequiv if not any(v == "killed" for v in r.results.values())]
    lines += ["", "## Survivors", ""]
    if survivors:
        for r in survivors:
            m = by[r.name]
            shown = [s for s in suites if r.results.get(s) not in (None, "skipped")]
            lines.append(f"* `{r.name}` ({module_of(m.file)}): {m.fault}. Survived "
                         + ", ".join(shown) + ".")
    else:
        lines.append("None: every non-equivalent mutant is killed by at least one suite.")
    equivs = [r for r in results if r.equivalent is True]
    if equivs:
        lines += ["", "## Equivalent mutants", ""]
        for r in equivs:
            m = by[r.name]
            lines.append(f"* `{r.name}` ({module_of(m.file)}): {m.fault}.")
    notes = pathlib.Path(__file__).with_name("notes.md")
    if notes.exists():
        lines += ["", notes.read_text().rstrip()]
    out_md.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Generated faults (test/mutation/generate.py): a second catalogue, drawn mechanically from the
# source text with a fixed seed. The hand-written CATALOGUE and its results.json are not touched;
# these faults are applied by exact character span and the results go to results_generated.json.
#   python3 test/mutation/campaign.py --generated --jobs 9
# Suites per fault: the module's own unit suite ("unit_own"), every other unit suite ("unit_other"),
# the six system tests ("system"), and the fast formal jobs ("formal", the sby and yosys steps of
# formal/run_fast.sh that read the mutated file; formal/*/mutants.py check the proofs against their
# own planted faults, not the RTL, and are not run). Before any fault runs, the unmutated copy runs
# every suite; the campaign stops unless all pass with the expected test counts. A kill needs a
# cocotb summary with FAIL > 0 or an sby task that ended FAIL (or a yosys proof step that errored
# with a proof message); a missing tool, a wrong path, a build error or a timeout is "error",
# never a kill.
# ---------------------------------------------------------------------------
GEN_JSON = ROOT / "test" / "mutation" / "generated.json"
GEN_RESULTS = ROOT / "test" / "mutation" / "results_generated.json"
UNIT_DIRS = ("core", "crc", "fifo", "host", "ser", "sys", "tio", "top")
GEN_TIMEOUT = 1500
# (label, cwd under the workspace, command, source files whose change the step can see)
FORMAL_STEPS = [
    ("arb.sby", "formal/arb", ["sby", "-f", "arb.sby"], ["tempo_arb.v"]),
    ("fifo.sby prove cover prove32 cover32", "formal/fifo", ["sby", "-f", "fifo.sby", "prove", "cover", "prove32", "cover32"],
     ["tempo_fifo.v"]),
    ("fifo/expose_equiv.ys", ".", ["yosys", "-q", "formal/fifo/expose_equiv.ys"], ["tempo_fifo.v"]),
    ("outt_exact.sby prove cover", "formal/tio", ["sby", "-f", "outt_exact.sby", "prove", "cover"], ["tempo_tio.v"]),
    ("tio/expose_equiv.ys", ".", ["yosys", "-q", "formal/tio/expose_equiv.ys"], ["tempo_tio.v"]),
    ("watcher.sby prove cover model_prove model_cover", "formal/tio",
     ["sby", "-f", "watcher.sby", "prove", "cover", "model_prove", "model_cover"], ["tempo_tio.v"]),
    ("tio/watcher_expose_equiv.ys", ".", ["yosys", "-q", "formal/tio/watcher_expose_equiv.ys"], ["tempo_tio.v"]),
    ("isa.sby bmc cover cost_prove cost_prove_cover iso_prove iso_cover", "formal/isa",
     ["sby", "-f", "isa.sby", "bmc", "cover", "cost_prove", "cost_prove_cover", "iso_prove", "iso_cover"],
     ["tempo_core.v", "tempo_alu.v"]),
    ("isa/equiv.ys", ".", ["yosys", "-q", "formal/isa/equiv.ys"], ["tempo_core.v", "tempo_alu.v"]),
    ("isa/expose_equiv.ys", ".", ["yosys", "-q", "formal/isa/expose_equiv.ys"], ["tempo_core.v", "tempo_alu.v"]),
]
FAILED_TEST = re.compile(r"\*\*\s+(\S+)\s+FAIL\b")


def gen_cocotb(cmd: list[str], ws: pathlib.Path, env: dict, expect: int | None) -> dict:
    t0 = time.time()
    rc, out = run(cmd, ws, env, timeout=GEN_TIMEOUT)
    m = COCOTB_SUMMARY.search(out)
    r: dict = {"seconds": round(time.time() - t0)}
    if out.endswith("TIMEOUT"):
        r.update(verdict="error", detail="timeout")
    elif not m:
        r.update(verdict="error", detail=f"no cocotb summary (rc {rc}): " + " | ".join(out.strip().splitlines()[-2:])[:200])
    else:
        tests, passed, failed = map(int, m.groups())
        r["tests"] = tests
        if expect is not None and tests != expect:
            r.update(verdict="error", detail=f"{tests} tests ran, baseline {expect}")
        elif failed:
            r.update(verdict="killed", detail=f"{failed}/{tests} failed", failed_tests=sorted(set(FAILED_TEST.findall(out))))
        else:
            r.update(verdict="survived", detail=f"{tests}/{tests} pass")
    return r


def gen_formal(ws: pathlib.Path, env: dict, file: str | None) -> dict:
    """Run the formal steps that read `file` (all steps when file is None, for the baseline)."""
    steps = [st for st in FORMAL_STEPS if file is None or file in st[3]]
    t0 = time.time()
    if not steps:
        return {"verdict": "n/a", "detail": "no fast formal job reads this file", "seconds": 0}
    killed, errors, passed = [], [], []
    for label, cwd, cmd, _files in steps:
        rc, out = run(cmd, ws / cwd, env, timeout=GEN_TIMEOUT)
        if cmd[0] == "sby":
            done = re.findall(r"DONE \((\w+), rc=(\d+)\)", out)
            fails = re.findall(r"summary: .*|Assert failed in [\w./]+: [\w./:]+", out)
            if any(d[0] == "FAIL" for d in done):
                where = re.search(r"Assert failed in \w+: ([\w./]+:\d+)", out)
                tasks = sorted(set(re.findall(r"\[(\w+)\] DONE \(FAIL", out)))
                killed.append(f"{label}: FAIL" + (f" task {','.join(tasks)}" if tasks else "") + (f" at {where.group(1)}" if where else ""))
            elif out.endswith("TIMEOUT") or rc != 0 or not done or any(d[0] != "PASS" for d in done):
                errors.append(f"{label}: rc {rc}, DONE {done}")
            else:
                passed.append(label)
        else:                                            # yosys -q script that asserts
            if rc == 0 and not out.endswith("TIMEOUT"):
                passed.append(label)
            elif re.search(r"ERROR|assert|unproven|Equivalence", out) and not re.search(r"command not found|No such file|can't open", out):
                killed.append(f"{label}: yosys rc {rc}: " + next((l for l in out.splitlines() if "ERROR" in l or "unproven" in l), "")[:160])
            else:
                errors.append(f"{label}: rc {rc}")
    if killed:
        return {"verdict": "killed", "detail": "; ".join(killed), "steps_run": len(steps), "seconds": round(time.time() - t0)}
    if errors:
        return {"verdict": "error", "detail": "; ".join(errors), "steps_run": len(steps), "seconds": round(time.time() - t0)}
    return {"verdict": "survived", "detail": f"{len(steps)} steps pass", "steps_run": len(steps), "seconds": round(time.time() - t0)}


def gen_suites(ws: pathlib.Path, env: dict, unit_own: str | None, file: str | None, expect: dict | None) -> dict:
    res: dict = {}
    own = unit_own
    for d in UNIT_DIRS:
        res[f"unit:{d}"] = gen_cocotb(["make", "-C", str(ws / "test" / "unit" / d)], ws, env, (expect or {}).get(f"unit:{d}"))
    res["system"] = gen_cocotb(["make", "-C", str(ws / "test"), "COCOTB_TEST_MODULES=test_system"], ws, env, (expect or {}).get("system"))
    res["formal"] = gen_formal(ws, env, file)
    res["_own"] = own
    return res


def gen_workspace(prefix: str) -> tuple[pathlib.Path, pathlib.Path]:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=prefix))
    ws = tmp / "ws"
    subprocess.run(["rsync", "-a"] + EXCLUDE + [str(ROOT) + "/", str(ws) + "/"], check=True)
    return tmp, ws


def gen_baseline() -> dict:
    """Every suite on the unmutated copy. Returns the expected test counts, or exits."""
    tmp, ws = gen_workspace("genbase_")
    try:
        env = env_for(ws)
        for tool in ("iverilog", "yosys", "sby", "python"):
            rc, out = run(["which", tool], ws, env)
            if rc != 0:
                sys.exit(f"baseline: {tool} not found on PATH ({env['PATH'][:200]})")
        res = gen_suites(ws, env, None, None, None)
        bad = {k: v for k, v in res.items() if k != "_own" and v["verdict"] not in ("survived",)}
        if bad:
            sys.exit("baseline: the unmutated copy does not pass: " + json.dumps(bad, indent=1))
        return {"counts": {k: v["tests"] for k, v in res.items() if k != "_own" and "tests" in v},
                "seconds": {k: v["seconds"] for k, v in res.items() if k != "_own"}}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def gen_run_one(f: dict, expect: dict) -> dict:
    t0 = time.time()
    tmp, ws = gen_workspace(f"gen_{f['id']}_")
    out = {"id": f["id"], "module": f["module"], "file": f["file"], "line": f["line"], "operator": f["operator"],
           "old": f["old"], "new": f["new"], "line_old": f["line_old"], "line_new": f["line_new"], "unit": f["unit"]}
    try:
        target = ws / "src" / f["file"]
        text = target.read_text()
        if text[f["start"]:f["end"]] != f["old"]:
            out["results"] = {"harness": {"verdict": "error", "detail": "the recorded span does not match the source"}}
            out["class"] = "error"
            return out
        target.write_text(text[:f["start"]] + f["new"] + text[f["end"]:])
        env = env_for(ws)
        res = gen_suites(ws, env, f["unit"], f["file"], expect)
        out["results"] = {k: v for k, v in res.items() if k != "_own"}
        verdicts = [v["verdict"] for v in out["results"].values()]
        killers = [k for k, v in out["results"].items() if v["verdict"] == "killed"]
        out["killed_by"] = killers
        out["killing_tests"] = {k: out["results"][k].get("failed_tests") or out["results"][k]["detail"] for k in killers}
        out["class"] = "killed" if killers else ("error" if "error" in verdicts else "survived")
    except Exception as e:                                # noqa: BLE001
        out["results"] = {"harness": {"verdict": "error", "detail": f"{type(e).__name__}: {e}"}}
        out["class"] = "error"
    finally:
        out["seconds"] = round(time.time() - t0)
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def gen_equiv(res_path: pathlib.Path) -> None:
    """Yosys equivalence of each survivor (module alone) against the original; recorded in the results."""
    data = json.loads(res_path.read_text())
    gen = {f["id"]: f for f in json.loads(GEN_JSON.read_text())["faults"]}
    for r in data["faults"]:
        if r["class"] != "survived":
            continue
        f = gen[r["id"]]
        tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"geneq_{f['id']}_"))
        ws = tmp / "ws"
        (ws / "src").mkdir(parents=True)
        for p in (ROOT / "src").glob("*.v*"):
            shutil.copy(p, ws / "src" / p.name)
        t = ws / "src" / f["file"]
        t.write_text(t.read_text()[:f["start"]] + f["new"] + t.read_text()[f["end"]:])
        m = Mutant(f["id"], f["file"], f["operator"], f["old"], f["new"], None, None)
        r["equivalent"] = equivalence(m, ws, env_for(ws))
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"{f['id']} {f['module']} line {f['line']}: equivalent={r['equivalent']}", flush=True)
    res_path.write_text(json.dumps(data, indent=1) + "\n")


def gen_witness(res_path: pathlib.Path) -> None:
    """For each survivor Yosys did not prove equivalent: look for an input sequence on the module alone that tells the
    mutated module from the original (bounded miter, 25 cycles from the all-zero state, every input free, reset
    included). tempo_mem is checked at AW=3 (an 8-word array; the mutations are address-width independent), and for it
    the equivalence proof is retried at AW=3 as well. Recorded as r["module_witness"] and, for tempo_mem, r["equivalent"]."""
    data = json.loads(res_path.read_text())
    gen = {f["id"]: f for f in json.loads(GEN_JSON.read_text())["faults"]}
    for r in data["faults"]:
        if r["class"] != "survived" or r.get("equivalent") is True:
            continue
        f = gen[r["id"]]
        mod = f["module"]
        tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"genwit_{f['id']}_"))
        ws = tmp / "ws"
        (ws / "src").mkdir(parents=True)
        for p in (ROOT / "src").glob("*.v*"):
            shutil.copy(p, ws / "src" / p.name)
        t = ws / "src" / f["file"]
        orig = t.read_text()
        t.write_text(orig[:f["start"]] + f["new"] + orig[f["end"]:])
        deps = {"tempo_ser_block": ["tempo_ser.v"], "tempo_crc_block": ["tempo_crc.v"], "tempo_sys": ["tempo_fifo.v"]}.get(mod, [])
        gold_files = " ".join(str(ROOT / "src" / x) for x in deps + [f["file"]])
        gate_files = " ".join(str(ws / "src" / x) for x in deps + [f["file"]])
        chp = "-chparam AW 3" if mod == "tempo_mem" else ""
        prelude = f"""
read_verilog -I {ROOT / 'src'} {gold_files}
hierarchy -top {mod} {chp}
proc; flatten; memory; memory_map; opt_clean
rename {mod} gold
design -stash gold
read_verilog -I {ws / 'src'} {gate_files}
hierarchy -top {mod} {chp}
proc; flatten; memory; memory_map; opt_clean
rename {mod} gate
design -stash gate
design -copy-from gold -as gold gold
design -copy-from gate -as gate gate
"""
        env = env_for(ws)
        if mod == "tempo_mem":
            (ws / "eq.ys").write_text(prelude + "equiv_make gold gate equiv\nhierarchy -top equiv\nasync2sync\nequiv_simple -seq 4\nequiv_induct -seq 4\nequiv_status\n")
            _rc, out = run(["yosys", "-s", str(ws / "eq.ys")], ws, env, timeout=900)
            if "Equivalence successfully proven!" in out:
                r["equivalent"] = True
            elif re.search(r"Of those cells \d+ are proven and [1-9]\d* are unproven", out):
                r["equivalent"] = False
            r["equivalent_note"] = "tempo_mem at AW=3"
        (ws / "wit.ys").write_text(prelude + "miter -equiv -flatten -make_assert gold gate miter\nhierarchy -top miter\nasync2sync\n"
                                   "sat -verify -prove-asserts -seq 25 -set-init-zero -show-inputs -timeout 600 miter\n")
        rc, out = run(["yosys", "-s", str(ws / "wit.ys")], ws, env, timeout=900)
        if "SAT proof finished - model found" in out or "FAIL" in out and "-prove-asserts" in out and "Verify" in out:
            r["module_witness"] = "found"
        elif "SAT proof finished - no model found" in out:
            r["module_witness"] = "none within 25 cycles"
        else:
            r["module_witness"] = "inconclusive"
        print(f"{f['id']} {mod} line {f['line']}: equivalent={r.get('equivalent')} witness={r['module_witness']}", flush=True)
        shutil.rmtree(tmp, ignore_errors=True)
        res_path.write_text(json.dumps(data, indent=1) + "\n")


def gen_report(res_path: pathlib.Path) -> None:
    """Print the markdown tables for docs/MUTATION.md from the generated list and its results."""
    gen = json.loads(GEN_JSON.read_text())
    res = json.loads(res_path.read_text())["faults"]
    rows = {}
    for r in res:
        k = rows.setdefault(r["module"], dict(live=0, killed=0, unit=0, system=0, formal=0, only_unit=0, only_system=0,
                                              only_formal=0, surv=0, eq=0, err=0))
        k["live"] += 1
        by = r.get("killed_by", [])
        u, sy, fo = any(b.startswith("unit") for b in by), "system" in by, "formal" in by
        k["unit"] += u
        k["system"] += sy
        k["formal"] += fo
        k["only_unit"] += u and not sy and not fo
        k["only_system"] += sy and not u and not fo
        k["only_formal"] += fo and not u and not sy
        k["killed"] += bool(by)
        k["err"] += r["class"] == "error"
        if r["class"] == "survived":
            k["surv"] += 1
            k["eq"] += r.get("equivalent") is True
    disc = {m: sum(1 for d in gen["discarded"] if d["module"] == m) for m in gen["summary"]}
    print("| module | drawn | discarded (no compile) | live | killed | by unit | by system | by formal | survivors | proven equivalent | unproven survivors |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    tot = dict.fromkeys(["live", "killed", "unit", "system", "formal", "surv", "eq", "err"], 0)
    for m in gen["summary"]:
        k = rows.get(m)
        if not k:
            continue
        print(f"| {m} | {k['live'] + disc[m]} | {disc[m]} | {k['live']} | {k['killed']} | {k['unit']} | {k['system']} | {k['formal']} | "
              f"{k['surv']} | {k['eq']} | {k['surv'] - k['eq']} |")
        for t in tot:
            tot[t] += k[t]
    d = sum(disc.values())
    print(f"| **all** | {tot['live'] + d} | {d} | {tot['live']} | {tot['killed']} | {tot['unit']} | {tot['system']} | {tot['formal']} | "
          f"{tot['surv']} | {tot['eq']} | {tot['surv'] - tot['eq']} |")
    print(f"\nharness errors: {tot['err']}")
    only = {c: sum(r_[f'only_{c}'] for r_ in rows.values()) for c in ("unit", "system", "formal")}
    print("killed by exactly one family:", only)


def gen_main(a) -> int:
    gen = json.loads(GEN_JSON.read_text())
    out = pathlib.Path(a.gen_out)
    if a.gen_equiv:
        gen_equiv(out)
        return 0
    if a.gen_witness:
        gen_witness(out)
        return 0
    if a.gen_report:
        gen_report(out)
        return 0
    faults = [f for f in gen["faults"] if not a.only or a.only in f["id"] or a.only in f["module"]]
    t0 = time.time()
    print(f"baseline: unmutated copy through every suite ...", flush=True)
    base = gen_baseline()
    print(f"baseline passes: {base['counts']} in {sum(base['seconds'].values())}s of suite time", flush=True)
    results = []
    if out.exists():                                    # resume: keep finished faults, re-run harness errors
        results = [r for r in json.loads(out.read_text())["faults"] if r["class"] != "error"]
        done = {r["id"] for r in results}
        faults = [f for f in faults if f["id"] not in done]
        print(f"resuming: {len(done)} faults already recorded in {out.name}, {len(faults)} to run", flush=True)
    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = [ex.submit(gen_run_one, f, base["counts"]) for f in faults]
        for fu in cf.as_completed(futs):
            r = fu.result()
            results.append(r)
            print(f"{r['id']} {r['module']:16s} line {r['line']:4d} {r['operator']:17s} {r['class']:9s} "
                  f"{','.join(r.get('killed_by', []))} ({r['seconds']}s)", flush=True)
            results.sort(key=lambda x: x["id"])
            tmpf = out.with_suffix(".tmp")
            tmpf.write_text(json.dumps({"seed": gen["seed"], "baseline": base, "wall_seconds": round(time.time() - t0),
                                        "faults": results}, indent=1) + "\n")
            tmpf.replace(out)
    print(f"done in {time.time() - t0:.0f}s -> {out}")
    return 0


def main() -> int:
    global GEN_JSON
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--only", help="substring filter on mutant names")
    ap.add_argument("--suites", default=",".join(SUITES))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--cosim-seeds", type=int, default=6)
    ap.add_argument("--keep", action="store_true", help="keep the scratch workspaces")
    ap.add_argument("--out", default=str(ROOT / "docs" / "MUTATION.md"))
    ap.add_argument("--json", default=str(ROOT / "test" / "mutation" / "results.json"))
    ap.add_argument("--report-only", action="store_true", help="rewrite the markdown from the JSON results")
    ap.add_argument("--equiv-only", action="store_true", help="recompute missing equivalence verdicts in the JSON, then the markdown")
    ap.add_argument("--merge", action="store_true",
                    help="update the existing JSON with the suites run now (other suites and the equivalence verdicts kept); "
                         "the report then shows every suite in the JSON")
    ap.add_argument("--no-equiv", action="store_true", help="skip the Yosys equivalence check (with --merge: keep the old verdict)")
    ap.add_argument("--generated", action="store_true",
                    help="run the machine-generated faults of test/mutation/generated.json (generate.py) instead of the catalogue; "
                         "--only filters on fault id or module, --jobs sets the parallelism, results go to --gen-out")
    ap.add_argument("--gen-out", default=str(GEN_RESULTS))
    ap.add_argument("--gen-list", default=str(GEN_JSON),
                    help="with --generated: the fault list to run (default generated.json; a later draw is a separate file)")
    ap.add_argument("--gen-equiv", action="store_true", help="with --generated: Yosys equivalence of each survivor in --gen-out")
    ap.add_argument("--gen-witness", action="store_true", help="with --generated: bounded miter witness for unproven survivors")
    ap.add_argument("--gen-report", action="store_true", help="with --generated: print the markdown tables from --gen-out")
    a = ap.parse_args()
    if a.generated:
        GEN_JSON = pathlib.Path(a.gen_list).resolve()
        return gen_main(a)
    suites = tuple(s for s in a.suites.split(",") if s)
    if a.equiv_only:
        data = json.loads(pathlib.Path(a.json).read_text())
        by = {m.name: m for m in CATALOGUE}
        for d in data:
            if d["equivalent"] is None and d["name"] in by:
                m = by[d["name"]]
                tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"eq_{m.name}_"))
                ws = tmp / "ws"
                (ws / "src").mkdir(parents=True)
                for f in (ROOT / "src").glob("*.v*"):
                    shutil.copy(f, ws / "src" / f.name)
                t = ws / "src" / m.file
                t.write_text(t.read_text().replace(m.old, m.new))
                d["equivalent"] = equivalence(m, ws, env_for(ws))
                shutil.rmtree(tmp, ignore_errors=True)
                print(f"{m.name:22s} equivalent={d['equivalent']}", flush=True)
        pathlib.Path(a.json).write_text(json.dumps(data, indent=1))
        a.report_only = True
    if a.report_only:
        data = json.loads(pathlib.Path(a.json).read_text())
        results = [Result(d["name"], d["results"], d["detail"], d["equivalent"], d["seconds"]) for d in data]
        order = {m.name: i for i, m in enumerate(CATALOGUE)}
        results.sort(key=lambda r: order.get(r.name, 999))
        suites = tuple(s for s in SUITES if any(s in r.results for r in results))
        prev = pathlib.Path(a.out).read_text().splitlines() if pathlib.Path(a.out).exists() else []
        header = next((ln for ln in prev if ln.startswith("Generated by")), None)   # keep the run's own record
        write_report(results, suites, a.cosim_seeds, pathlib.Path(a.out), pathlib.Path(a.json), header)
        print(f"report: {a.out}")
        return 0
    mutants = [m for m in CATALOGUE if not a.only or a.only in m.name]
    if a.list:
        for m in mutants:
            print(f"{m.name:22s} {m.file:34s} {m.fault}")
        return 0
    print(f"{len(mutants)} mutants, suites {suites}, {a.jobs} parallel", flush=True)
    results: list[Result] = []
    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = {ex.submit(run_mutant, m, suites, a.cosim_seeds, a.keep, not a.no_equiv): m for m in mutants}
        for f in cf.as_completed(futs):
            r = f.result()
            results.append(r)
            print(f"{r.name:22s} " + " ".join(f"{s}={r.results.get(s, '-')}" for s in suites)
                  + f" equiv={r.equivalent} ({r.seconds:.0f}s)", flush=True)
    order = {m.name: i for i, m in enumerate(CATALOGUE)}
    if a.merge:
        old = {d["name"]: d for d in json.loads(pathlib.Path(a.json).read_text())}
        had = {s for d in old.values() for s in d["results"]}       # suites the results already had
        for r in results:
            d = old.setdefault(r.name, {"name": r.name, "results": {}, "detail": {}, "equivalent": None, "seconds": 0.0})
            d["results"].update(r.results)
            d["detail"].update(r.detail)
            if not a.no_equiv:
                d["equivalent"] = r.equivalent
            d["seconds"] = d.get("seconds", 0.0) + r.seconds
        results = [Result(d["name"], d["results"], d["detail"], d["equivalent"], d["seconds"]) for d in old.values()]
        n = len(mutants)
        what = ", ".join((f"`{s}` re-run for {n} mutant{'s' * (n != 1)}" + (f" (`--only {a.only}`)" if a.only else ""))
                         if s in had else f"suite `{s}` added" for s in suites)
        suites = tuple(s for s in SUITES if any(s in r.results for r in results))
        # keep the header as it stands (the first run's line and every merge since) and say what this merge did
        prev = pathlib.Path(a.out).read_text().splitlines() if pathlib.Path(a.out).exists() else []
        first = next((ln for ln in prev if ln.startswith("Generated by")), "").rstrip(".")
        header = (f"{first}; {what} on {time.strftime('%Y-%m-%d')} (`--merge`; every other verdict is "
                  f"kept).") if first else None
    else:
        header = None
    results.sort(key=lambda r: order.get(r.name, 999))
    write_report(results, suites, a.cosim_seeds, pathlib.Path(a.out), pathlib.Path(a.json), header)
    print(f"report: {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
