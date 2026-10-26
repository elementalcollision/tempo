# TEMPO synthesis, area reporting, lint and FPGA scripts

Tooling for the TEMPO ASIC (`tt_um_elementalcollision_tempo`, IHP sg13cmos5l,
Tiny Tapeout 6x4 tiles). Every script here works on whatever subset of
`info.yaml`'s `source_files` currently exists under `src/` - the scripts were
written while the RTL was still being written, and each one prints a clear
message (rather than a confusing crash) when the files it needs aren't
there. All 15 `source_files` exist under `src/` now, and the RTL has been
frozen since `v0.3-signoff` (2026-09-21).

## Layout

| Path | Purpose |
|---|---|
| `synth_cmos5l.sh` / `synth_cmos5l.ys` | Yosys ASIC synthesis against the real sg13cmos5l liberty |
| `report.py` | renders `out/stat.json` into `out/area.md` |
| `lint.sh` | Verilator `--lint-only` over the same file set |
| `fpga/build_ice40.sh` / `fpga/README.md` | ICE40UP5K bitstream for the TT FPGA board |
| `dummy/dummy_top.v` | small, self-contained design used to test all of the above |
| `out/` | generated (netlists, logs, `stat.json`, `area.md`) |
| `out-example/area.md` | a committed sample report, produced by the dummy design |
| `_list_sources.py` | shared helper: "which info.yaml source_files exist right now" |
| `Makefile` | `make syn|area|lint|fpga|dummy|dummy-fpga|clean` (see below: the root Makefile, `e93b220`, has only `lint`/`test`/`unit`/`clean`, so these targets live here) |

## Tool versions / paths this was built against

- Yosys 0.69 at `/opt/homebrew/bin/yosys` (Homebrew) - used for ASIC synthesis.
- OSS CAD Suite at `$HOME/ttsetup/oss-cad-suite/bin`, i.e. `$OSS_CAD_SUITE_BIN`
  (`nextpnr-ice40`, `icepack`, its own bundled `yosys`, `sby`, ...) - used for
  the FPGA flow, since nextpnr only ships there.
- PDK at `$HOME/ttsetup/pdk/ihp-sg13cmos5l`, i.e. `$PDK_ROOT/ihp-sg13cmos5l`: liberty
  `libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib`
  (84 cells), LibreLane synthesis hints under
  `libs.tech/librelane/sg13cmos5l_stdcell/`.
- Verilator 5.052 at `/opt/homebrew/bin/verilator`.
- Python: the checkout's `.venv/bin/python`
  (needs PyYAML; already present in that venv).

All of these are the defaults baked into the scripts (`~/ttsetup` is where
`scripts/env.sh` expects the tools and the PDK as well; set `TTSETUP`, or
`OSS_CAD_SUITE_BIN` and `PDK_ROOT` individually, in the environment or in the
untracked `scripts/local.env`, if yours live elsewhere); every one is
overridable by an environment variable (see each section below) without
editing the scripts.

## synth_cmos5l.sh

```sh
syn/synth_cmos5l.sh                                     # normal TEMPO build
TOP=tempo_core syn/synth_cmos5l.sh                       # synth a sub-block
TEMPO_MEM_IHP=1 syn/synth_cmos5l.sh                      # define -DTEMPO_MEM_IHP
TOP=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/synth_cmos5l.sh
```

Reads every file in `info.yaml`'s `project.source_files` that currently
exists under `src/` (missing ones are skipped with a warning, not an
error), then:

1. `read_verilog -sv -I<src>` (+ `-DTEMPO_MEM_IHP` if requested)
2. `hierarchy -check -top <top>`
3. `synth -top <top>` - **no** `-flatten`, so module boundaries survive for
   the per-module report
4. `techmap -map latch_map.v -map mux2_map.v -map mux4_map.v -map tribuff_map.v`
   - the PDK's LibreLane hints for mapping latches/muxes/tristate buffers to
   specific stdcells instead of leaving it to `abc`. Verified against a toy
   2:1 mux: without this step it gets built from AOI/OAI gates; with it, it
   becomes a single `sg13cmos5l_mux2_1`.
5. `dfflibmap -liberty $LIB` then `abc -liberty $LIB` - both get repeated
   `-dont_use <cell>` flags for every cell listed in the PDK's
   `synth_exclude.cells` (clock-gating and scan-DFF variants LibreLane also
   avoids: `sg13cmos5l_lgcp_1`, `sg13cmos5l_sighold`, `sg13cmos5l_slgcp_1`,
   `sg13cmos5l_sdfbbp_1`, `sg13cmos5l_dfrbp_2`).
6. `opt_clean`, `check`
7. `write_verilog -noattr` and `stat` (human-readable, then JSON via `tee -o`
   since `stat -json` prints to the console rather than taking a filename).

Outputs (in `out/`): `<top>_syn.v`, `stat.json`, `<top>.synth.log`,
`<top>.generated.ys` (the concrete script that was run - `synth_cmos5l.ys`
itself is a template with `@@TOKEN@@` placeholders, not runnable directly),
and `top_module.txt` (so `report.py` knows the top without being told
again).

The SRAM macro (`RM_IHPSG13_1P_1024x32_c2_bm_bist`) is `(* blackbox *)` in
`src/`, so Yosys treats it as an opaque cell automatically - no special
handling needed in the script. One consequence worth knowing:
`write_verilog` does not emit blackbox module bodies, so `<top>_syn.v`
references the macro by instance but not by definition; keep the stub file
alongside it for any downstream re-elaboration or gate-level sim (the
script prints a reminder of this whenever a run's sources include one).

Environment variables: `TOP`, `SRC_OVERRIDE` (space-separated file list,
resolved repo-root-relative then cwd-relative), `SRC_DIR` (default `src/`),
`TEMPO_MEM_IHP`, `EXTRA_DEFINES` (space-separated extra `-D` tokens),
`LIB`, `PDK_HINT_DIR`, `SYNTH_EXCLUDE_CELLS`, `LATCH_MAP`, `MUX2_MAP`,
`MUX4_MAP`, `TRIBUFF_MAP`, `ABC_CONSTR_FILE` (optional, adds `abc -constr`;
left off by default - keeping this simple was a deliberate choice, see the
script's header), `YOSYS`, `PYTHON`, `INFO_YAML`, `OUT_DIR`.

## report.py

```sh
syn/report.py                              # reads out/stat.json, writes out/area.md
syn/report.py --top dummy_top              # override top-module auto-detection
```

Parses `stat -hierarchy -json` output and writes a Markdown report with:

- **Budget**: die (6x4 tiles, 916,238 um^2) minus the SRAM macro
  (140,183 um^2) = 776,055 um^2, of which 55% placement utilisation gives
  ~426,830 um^2 usable for cells. All four numbers, and the tile area
  (202.08 x 154.98 = 31,318 um^2), are `--budget-die-area` /
  `--sram-macro-area` / `--utilization` / `--tile-area` flags if the
  floorplan changes.
- **Design totals**: cell count, area, flip-flop/latch count (see below),
  estimated tile equivalents (`area / 0.55 / 31318`), % of the usable
  budget, and an OK / OVER BUDGET status.
- **Per-module area**, hierarchical: one row per module *type* (not per
  instance) plus an `Inst` column, because Yosys's `stat -hierarchy` reports
  each module definition's stats once regardless of how many places
  instantiate it - all other columns in a row are already multiplied by
  `Inst` so they represent that module's true total contribution. Modules
  using more than `--flag-pct` (default 15%) of the usable budget are
  flagged (the top-level row is exempted from its own flag, since it being
  most of the budget is trivially true and not itself actionable).
- **Top N cell types by count** (default 15), each tagged FF / LATCH /
  COMB / MACRO.

Flip-flop/latch classification comes from parsing the liberty file directly
(a cell counts as a flop if its definition contains a nested `ff (...)`
group, a latch if `latch (...)`) rather than guessing from cell-name
patterns, since `stat.json` only gives a per-module sequential *area*, not
a count broken out by type. A cell type not found in the liberty at all
(the SRAM blackbox) is tagged MACRO; its real area (140,183 um^2, from the
facts this was built against) is footnoted separately rather than folded
into the cell totals, since the budget above already excludes it.

Top-module detection: `--top`, else `out/top_module.txt` (written by
`synth_cmos5l.sh`), else whichever module in `stat.json` is never listed as
another module's submodule (fails clearly if that's ambiguous).

## lint.sh

```sh
syn/lint.sh
```

Two Verilator `--lint-only -Wall` passes over the same existing-file set as
`synth_cmos5l.sh` (skipping the SRAM blackbox stub, detected the same way):
each file individually (`-y src` lets Verilator resolve instances of
sibling TEMPO modules it wasn't explicitly handed, so this doesn't
spuriously fail just because e.g. `tempo_top.v` instantiates `tempo_core`),
then the full set together with `--top-module`. Exits non-zero on any
`%Error` or `%Warning` - Verilator's own `-Wall` already escalates most
warnings to a non-zero exit, and the script also greps the log as a
backstop so this is a hard gate regardless of warning-taxonomy quirks
across Verilator versions. Also accepts `TOP`/`SRC_OVERRIDE` like
`synth_cmos5l.sh`, for testing against `syn/dummy/dummy_top.v`.

One sharp edge found while writing `syn/dummy/dummy_top.v`: a `//` (or
`/* */`) comment whose first word is "verilator" (case-insensitive) is
parsed by Verilator as a pragma comment, and errors out
(`%Error-BADVLTPRAGMA`) if what follows isn't a real directive like
`lint_off <RULE>`. Don't start an ordinary prose comment with that word.

## fpga/build_ice40.sh

See `fpga/README.md`. Builds an ICE40UP5K bitstream through the
`tt_fpga_top` wrapper (mirrors `tt/tt_fpga.py harden`), always with the
generic (non-IHP) memory. Tolerates no RTL existing yet (prints a message,
exits 0). Supports `TOP_MODULE`/`SRC_OVERRIDE` the same way, and has been
run successfully against `syn/dummy/dummy_top.v` (nextpnr reported ~143 MHz
Fmax against the 12 MHz target).

## dummy/dummy_top.v

A small hierarchical, SRAM-free design (two 8-bit counters feeding a bank
of eight 2:1 muxes) with the standard `tt_um_*` port list, so it exercises
both flows above end to end without depending on any TEMPO RTL:

```sh
TOP=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/synth_cmos5l.sh
syn/report.py --top dummy_top
TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/fpga/build_ice40.sh
```

or just `make dummy` / `make dummy-fpga`. `out-example/area.md` is a
committed snapshot of `report.py`'s output from this design, so you can see
the report shape without running anything.

## Makefile

No root `Makefile` existed in this project, so `syn`/`area`/`fpga` (plus a
few extra convenience targets) live in `syn/Makefile` instead:

```sh
make -C syn syn     # or: cd syn && make syn
make -C syn area
make -C syn fpga
make -C syn lint
make -C syn dummy
make -C syn dummy-fpga
make -C syn clean
```

The root Makefile (added in `e93b220`, 2026-09-15) has none of these targets;
they could be appended to it (each just shells out to the script of the same
purpose), except `lint` and `clean`, which it already defines for `src/` and
`test/`.
