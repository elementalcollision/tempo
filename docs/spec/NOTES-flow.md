# Flow notes (local environment, macOS arm64)

> **Record.** Working notes on the local flow set-up, begun on 2026-09-15, last changed on 2026-10-26 and kept as written. The current instructions are the README's "Quick start" and [`../RUNNER.md`](../RUNNER.md).

* 2026-09-15: local LibreLane 3.1.0.dev3 (`--dockerized`, image
  `ghcr.io/librelane/librelane:3.1.0.dev3`, arm64) hardened the stock
  cmos5l template (1x1) in 38 s using `tt/tt_tool.py --harden --ihp` with
  `PDK_ROOT=$HOME/ttsetup/pdk` (IHP-Open-PDK `2bbec755`, the revision
  pinned by `tt-gds-action@ihp-cmos5l`). Outputs in `runs/wokwi/final/{gds,lef,nl,...}`.
* `tt-support-tools` (branch `ihp-sg13cmos5l`) needs Homebrew cairo:
  `export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib` (see `scripts/env.sh`).
* `info.yaml` must have non-empty title/author/description or `tt_tool.py` refuses.
* Tile sizes for cmos5l (`tt/tech/ihp-sg13cmos5l/tile_sizes.yaml`): 6x4 = `0 0 1289.28 710.64`.
* SRAM macros: `libs.ref/sg13cmos5l_sram` is a symlink to the sg13g2 SRAM
  directory in the same PDK checkout; `RM_IHPSG13_1P_1024x32_c2_bm_bist` is
  416.64 x 336.46 um. Power pins `VDD!`, `VDDARRAY!`, `VSS!` on Metal4; the
  `src/pdn_cfg.tcl` from the TT SRAM test project connects Metal4 to the
  TopMetal1 stripes.
* The first real-design hardening was to place the macro at (820, 300) (x within
  1289 - 417 - margin; y within 710 - 336). The first LibreLane run used
  [832, 187] (`docs/spec/AREA.md`); the signoff floorplan has it at
  [912.18, 147.0], rotated to orientation `E` (`src/config.json`, AREA.md
  "Floorplan experiments").
