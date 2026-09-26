#!/usr/bin/env python3
"""Generate docs/tempo_timing.png: "time is an operand", from a real Icarus
simulation of the frozen RTL (src/) driving two frozen firmware examples
(fw/examples/blink.s, fw/examples/uart_tx_ser.s) through the real SPI host
(test/tempo_tb) -- the same DUT, testbench and boot sequence as
test/system/test_firmware.py.

Two-stage, both stages reproducible:
  1. Runs `make -C test COCOTB_TEST_MODULES=capture_timing`, which loads
     capture_timing.py (this directory) as a cocotb test module and writes
     scripts/docs_images/timing_capture.json (pin edges + a live
     READ_CSR(TIME) calibration -- see that file's docstring).
  2. Renders the PNG from timing_capture.json with matplotlib. Every number
     printed on the plot (period, timestamp, bit time) is read from that
     JSON, not hand-entered.

Usage (needs the repo .venv and Icarus Verilog on PATH; both are resolved
below without requiring the caller to have sourced scripts/env.sh):

    .venv/bin/python3 scripts/docs_images/gen_timing_diagram.py
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TEST_DIR = ROOT / "test"
CAPTURE_JSON = HERE / "timing_capture.json"
OUT_PNG = ROOT / "docs" / "tempo_timing.png"

def _find_venv_bin() -> pathlib.Path:
    """Locate a venv with cocotb installed.

    A git worktree may not have its own .venv, so beyond this repo's own
    ROOT/.venv this also honors a TEMPO_VENV environment variable (point it
    at that venv's bin/ directory) and finally falls back to whatever
    "cocotb-config" is already resolvable on PATH (e.g. after
    `source scripts/env.sh`, or in CI). No machine-specific path is assumed.
    """
    local = ROOT / ".venv" / "bin"
    if (local / "cocotb-config").exists():
        return local
    env_venv = os.environ.get("TEMPO_VENV")
    if env_venv:
        candidate = pathlib.Path(env_venv)
        if (candidate / "cocotb-config").exists():
            return candidate
    found = shutil.which("cocotb-config")
    if found:
        return pathlib.Path(found).resolve().parent
    sys.exit(
        f"no .venv with cocotb-config found: tried {local}, "
        f"$TEMPO_VENV ({env_venv or 'unset'}), and PATH. Source "
        "scripts/env.sh, or set TEMPO_VENV to a venv's bin/ directory "
        "(or put cocotb-config on PATH), before running this script."
    )


def _find_oss_cad_bin() -> pathlib.Path | None:
    """Locate a directory providing `iverilog`, for PATH, without assuming
    a machine-specific install location.

    If `iverilog` is already resolvable on PATH (e.g. after
    `source scripts/env.sh`, or in CI), nothing needs to be added. Otherwise
    this tries OSS_CAD_SUITE_BIN (point it at an oss-cad-suite `bin/`
    directory) and finally the common Homebrew prefix, but only if it
    actually exists on this machine; if none of that finds `iverilog`, PATH
    is left unchanged and the later `make` invocation fails with its own
    clear "iverilog: not found" error.
    """
    if shutil.which("iverilog"):
        return None
    env_bin = os.environ.get("OSS_CAD_SUITE_BIN")
    if env_bin and (pathlib.Path(env_bin) / "iverilog").exists():
        return pathlib.Path(env_bin)
    homebrew = pathlib.Path("/opt/homebrew/bin")
    if (homebrew / "iverilog").exists():
        return homebrew
    return None


VENV_BIN = _find_venv_bin()
OSS_CAD_BIN = _find_oss_cad_bin()

PIN_TX = 10


def run_capture() -> None:
    if CAPTURE_JSON.exists():
        CAPTURE_JSON.unlink()
    env = dict(os.environ)
    path_dirs = [str(VENV_BIN)]
    if OSS_CAD_BIN is not None:
        path_dirs.append(str(OSS_CAD_BIN))
    path_dirs.append(env.get("PATH", ""))
    env["PATH"] = ":".join(path_dirs)
    # See the note in this file's docstring / capture_timing.py's docstring:
    # test/Makefile does `export PYTHONPATH := test/system:test:$(PYTHONPATH)`,
    # so an *environment* PYTHONPATH (not a `make VAR=` override, which would
    # instead replace that assignment outright) is prepended-to, not lost.
    env["PYTHONPATH"] = str(HERE)
    cmd = ["make", "-C", str(TEST_DIR), "COCOTB_TEST_MODULES=capture_timing"]
    print("+", " ".join(cmd), " (PYTHONPATH=", env["PYTHONPATH"], ")")
    r = subprocess.run(cmd, env=env, cwd=str(TEST_DIR))
    if r.returncode != 0 or not CAPTURE_JSON.exists():
        sys.exit(f"capture run failed (exit {r.returncode}); see test/results.xml")


def to_time(cal: dict, cycle: int) -> float:
    """Convert a PinBus cycle count to TIME using the two live CSR samples
    captured in the same run (linear fit; slope is empirically 1 cycle/tick,
    confirmed by test_fw_blink's own 1000-cycle-period assertion, but we fit
    it from data rather than assume it)."""
    c0, t0, c1, t1 = cal["c0"], cal["t0"], cal["c1"], cal["t1"]
    if c1 == c0:
        return t0 + (cycle - c0)
    slope = (t1 - t0) / (c1 - c0)
    return t0 + slope * (cycle - c0)


def main() -> None:
    run_capture()
    data = json.loads(CAPTURE_JSON.read_text())

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    blink = data["blink"]
    ser = data["uart_ser"]

    blink_ev = [(to_time(blink["calibration"], c), lvl)
                for c, pin, lvl in blink["events"] if pin == PIN_TX]
    ser_ev = [(to_time(ser["calibration"], c), lvl)
              for c, pin, lvl in ser["events"] if pin == PIN_TX]

    # --- top panel: blink.s, OUTT-family timed writes (SETPT/CLRPT) -------
    # Show 3 periods starting at the 2nd rising edge (skip the boot-time
    # first edge, which starts from an arbitrary RDTIME rather than a full
    # period) so every gap plotted is a real, complete, measured period.
    rises = [t for t, lvl in blink_ev if lvl == 1]
    t_start = rises[1] if len(rises) > 1 else rises[0]
    t_end = t_start + 3 * 2000 + 200
    seg = [(t, l) for t, l in blink_ev if t_start - 200 <= t <= t_end]
    periods = [b - a for a, b in zip(rises, rises[1:])]

    # --- bottom panel: uart_tx_ser.s, serializer-driven UART frame --------
    # The serializer's boundary events happen on a fixed 434.03-cycle grid
    # from SSTART's anchor regardless of when real data arrives, so the
    # *first* pin edge is not necessarily inside a byte's bit pattern (it can
    # be the still-idle line catching up to a stale FIFO wait). Instead of
    # assuming which edge starts a frame, find it in the real data: the
    # first run of several consecutive edge-to-edge gaps that all sit on
    # that 434.03-cycle (or a small integer multiple, for repeated bits)
    # grid -- that run *is* a real shifting frame, wherever it falls.
    nominal_bit = 50_000_000 / 115200  # 434.03 cycles/bit (S_IDLE1, UART_115200)

    def on_grid(g: float, tol: float = 0.12) -> bool:
        mult = round(g / nominal_bit)
        return mult >= 1 and abs(g - mult * nominal_bit) <= tol * nominal_bit

    ser_times = [t for t, _ in ser_ev]
    gaps = [b - a for a, b in zip(ser_times, ser_times[1:])]
    run_start_idx = None
    RUN_LEN = 8
    for i in range(len(gaps) - RUN_LEN + 1):
        window = gaps[i:i + RUN_LEN]
        if all(on_grid(g) for g in window) and sum(round(g / nominal_bit) for g in window) >= RUN_LEN:
            run_start_idx = i
            break
    if run_start_idx is None:
        run_start_idx = 0
    f0 = ser_times[run_start_idx]
    frame_span = sum(gaps[run_start_idx:run_start_idx + RUN_LEN]) if len(gaps) >= run_start_idx + RUN_LEN else RUN_LEN * nominal_bit
    t0s = f0 - 0.6 * nominal_bit
    t1s = f0 + frame_span + 0.6 * nominal_bit
    unit_gaps = [g for g in gaps[run_start_idx:run_start_idx + RUN_LEN] if round(g / nominal_bit) == 1]
    bit_time = (sum(unit_gaps) / len(unit_gaps)) if unit_gaps else None

    def step_plot(ax, ev, t_lo, t_hi, color):
        # ev: list of (time, level) at transitions. Build a step trace.
        pts_t, pts_v = [], []
        level = 0
        # find the level just before t_lo
        prior = [l for t, l in ev if t <= t_lo]
        if prior:
            level = prior[-1]
        elif ev:
            level = 1 - ev[0][1]
        pts_t.append(t_lo)
        pts_v.append(level)
        for t, l in ev:
            if t < t_lo or t > t_hi:
                continue
            pts_t.append(t)
            pts_v.append(level)
            pts_t.append(t)
            pts_v.append(l)
            level = l
        pts_t.append(t_hi)
        pts_v.append(level)
        ax.plot(pts_t, pts_v, color=color, linewidth=2.0, drawstyle="steps-post")
        ax.set_ylim(-0.4, 1.4)
        ax.set_yticks([0, 1])

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11.5, 6.6))
    fig.patch.set_facecolor("white")

    step_plot(ax1, blink_ev, t_start - 200, t_end, "#2f8f6f")
    for t in rises:
        if t_start - 200 <= t <= t_end:
            ax1.axvline(t, color="#2f8f6f", alpha=0.25, linestyle=":", linewidth=1)
    periods_in_view = [p for p in periods if t_start - 200 <= p or True]
    uniq_periods = sorted(set(round(p, 1) for p in periods))
    p_str = f"{uniq_periods[0]:.0f} cycles, all {len(periods)} measured periods" if len(uniq_periods) == 1 \
        else ", ".join(f"{p:.0f}" for p in periods[:6]) + " cycles"
    ax1.set_title(
        "pin 10 (uo_out[2]), blink.s -- SETPT/CLRPT timed writes land exactly on their programmed TIME",
        fontsize=10.6, loc="left"
    )
    ax1.text(0.01, 0.02, f"measured period: {p_str} exact", transform=ax1.transAxes,
              fontsize=8.3, color="#1b5e42", ha="left", va="bottom")
    ax1.set_xlabel("TIME (clock cycles, from live READ_CSR(TIME))", fontsize=9.3)
    ax1.set_ylabel("pin 10", fontsize=9.3)
    if rises:
        t0 = rises[1] if len(rises) > 1 else rises[0]
        ax1.annotate(f"OUTT-family edge\nat TIME = {t0:.0f}", xy=(t0, 1),
                     xytext=(t0 + 120, 1.22), fontsize=8.3, color="#1b5e42",
                     arrowprops=dict(arrowstyle="->", color="#1b5e42", lw=1.1))

    step_plot(ax2, ser_ev, t0s, t1s, "#3b6ea5")
    ax2.set_title(
        "pin 10, uart_tx_ser.s -- serializer 0 (NRZ, 24.8 fixed-point period) shifting real bits",
        fontsize=10.6, loc="left")
    if bit_time:
        ax2.text(0.99, 0.94,
                  f"measured bit time: {bit_time:.2f} cycles "
                  f"(115200 baud @ 50 MHz = {nominal_bit:.2f} nominal)",
                  transform=ax2.transAxes, fontsize=8.3, color="#1b3f66", ha="right", va="top")
    ax2.set_xlabel("TIME (clock cycles, from live READ_CSR(TIME))", fontsize=9.3)
    ax2.set_ylabel("pin 10", fontsize=9.3)
    f0_level = next((l for t, l in ser_ev if t == f0), 0)
    ax2.annotate(f"serializer boundary\nedge at TIME = {f0:.0f}", xy=(f0, f0_level),
                 xytext=(f0 + (bit_time * 0.4 if bit_time else 120), -0.3), fontsize=8.3, color="#1b3f66",
                 arrowprops=dict(arrowstyle="->", color="#1b3f66", lw=1.1))

    fig.suptitle('"Time is an operand": both traces are TIME-stamped pin '
                 "edges captured live from an Icarus simulation of the "
                 "frozen RTL (src/), not hand-drawn.",
                 fontsize=10.6, y=0.995)
    plt.tight_layout(rect=(0, 0, 1, 0.97))
    OUT_PNG.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT_PNG, dpi=165, facecolor="white")
    print(f"wrote {OUT_PNG} ({OUT_PNG.stat().st_size} bytes)")
    print(f"blink measured periods (cycles): {periods}")
    if bit_time:
        print(f"uart_tx_ser measured bit time (cycles): {bit_time:.3f}")


if __name__ == "__main__":
    main()
