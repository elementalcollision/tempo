#!/usr/bin/env python3
"""Write LibreLane config variants for a design-space exploration of the
hardening flow: each variant is src/config_merged.json (the merged TT + user
config that tt_tool.py --create-user-config produces) with a few knobs
overridden, written to src/variant-<name>.json (gitignored: derived from config_merged.json,
whose dir:: paths must keep resolving from src/). The flow is then run once
per variant (locally, on the mini, or on a RunPod CPU pod: scripts/runpod_flow.sh)
and the final metrics compared with scripts/... (see docs/RUNPOD.md).

Usage: python3 scripts/flow_variants.py [--list] [--only name,name]
"""
import argparse
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = ROOT / "src" / "config_merged.json"
OUT = ROOT / "src"          # next to config_merged.json: its dir:: paths (pdn_cfg.tcl, sources) resolve from here

# name -> overrides. The baseline reproduces the current signoff and is the
# control for a new machine: its final metrics must match bit for bit. That
# was sprint-6h for the 2026-09-18/19 batches; since the adoption of
# v0.3-signoff (2026-09-21) a regenerated config_merged.json carries its
# settings (density 65 %, CLOCK_PERIOD 17) and points at its pdn_cfg.tcl, so
# "base" should reproduce v0.3-signoff (not yet run on a pod) and every
# override applies on top of it (docs/RUNPOD.md). Regenerate
# config_merged.json after changing config.json or pdn_cfg.tcl.
VARIANTS = {
    "base":        {},
    "hold35":      {"PL_RESIZER_HOLD_SLACK_MARGIN": 0.35, "GRT_RESIZER_HOLD_SLACK_MARGIN": 0.30},
    "hold25":      {"PL_RESIZER_HOLD_SLACK_MARGIN": 0.25, "GRT_RESIZER_HOLD_SLACK_MARGIN": 0.20},
    "dens55":      {"PL_TARGET_DENSITY_PCT": 55},
    "dens65":      {"PL_TARGET_DENSITY_PCT": 65},
    "area2":       {"SYNTH_STRATEGY": "AREA 2"},
    "delay1":      {"SYNTH_STRATEGY": "DELAY 1"},
    "clk18":       {"CLOCK_PERIOD": 18},
    "setup40":     {"PL_RESIZER_SETUP_SLACK_MARGIN": 0.3, "GRT_RESIZER_SETUP_SLACK_MARGIN": 0.4},
    "dens55hold25": {"PL_TARGET_DENSITY_PCT": 55, "PL_RESIZER_HOLD_SLACK_MARGIN": 0.25, "GRT_RESIZER_HOLD_SLACK_MARGIN": 0.20},
    # second batch (2026-09-19): around the two winners of the first, density 65 % and the 18 ns clock target
    "dens62":      {"PL_TARGET_DENSITY_PCT": 62},
    "dens67":      {"PL_TARGET_DENSITY_PCT": 67},
    "dens70":      {"PL_TARGET_DENSITY_PCT": 70},
    "dens65clk18": {"PL_TARGET_DENSITY_PCT": 65, "CLOCK_PERIOD": 18},
    "dens65clk19": {"PL_TARGET_DENSITY_PCT": 65, "CLOCK_PERIOD": 19},
    "dens55clk18": {"PL_TARGET_DENSITY_PCT": 55, "CLOCK_PERIOD": 18},
    "clk17":       {"CLOCK_PERIOD": 17},
    "dens65clk17": {"PL_TARGET_DENSITY_PCT": 65, "CLOCK_PERIOD": 17},
}
BATCH2 = ["dens65clk18", "dens67", "dens62", "dens70", "dens65clk19", "dens55clk18", "clk17", "dens65clk17"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    if a.list:
        for k, v in VARIANTS.items():
            print(f"{k:14s} {json.dumps(v)}")
        return
    base = json.loads(BASE.read_text())
    OUT.mkdir(parents=True, exist_ok=True)
    names = [x for x in a.only.split(",") if x] or list(VARIANTS)
    for name in names:
        cfg = dict(base)
        cfg.update(VARIANTS[name])
        cfg["OPENROAD_THREADS"] = 4          # one flow = 4 threads (LibreLane 3.1.0.dev3 needs this explicit)
        path = OUT / f"variant-{name}.json"
        path.write_text(json.dumps(cfg, indent=2) + "\n")
        print(path)


if __name__ == "__main__":
    main()
