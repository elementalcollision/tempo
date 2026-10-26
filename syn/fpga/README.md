# TEMPO on the Tiny Tapeout FPGA board

`build_ice40.sh` mirrors the Tiny Tapeout FPGA GitHub Action (`tt/tt_fpga.py
harden --breakout-target classic`): it wraps the user project in
`tt/fpga/tt_fpga_top.v` (the same wrapper `tt_fpga.py` uses), synthesizes it
for the iCE40UP5K, places & routes against `tt/fpga/tt_fpga_top.pcf` (the
"TT ASIC SIMULATOR v1.0" board pinout), and packs a bitstream.

## Build

```sh
syn/fpga/build_ice40.sh
```

Output lands in `syn/fpga/build/`:

| File | What |
|---|---|
| `_tt_fpga_top.v` | wrapper with the module name substituted in |
| `<top>.json` | yosys `synth_ice40` netlist |
| `<top>.asc` | nextpnr-ice40 place & route result |
| `<top>.bin` | **the bitstream** (icepack output) |
| `01-synth.log`, `02-nextpnr.log` | full tool logs |

The design is always built with the **generic** memory implementation - this
script never defines `TEMPO_MEM_IHP`, and the SRAM blackbox stub is excluded
from the source list (same `(* blackbox *)` detection as `syn/lint.sh`),
since it has no body an FPGA can implement. `tempo_mem.v` is expected to
have its own inferred/behavioral RAM for the `!TEMPO_MEM_IHP` case.

If none of `info.yaml`'s `source_files` exist under `src/`, the script prints
a message and exits 0 (all 15 exist, and the RTL has been frozen since
`v0.3-signoff`; this repository records no iCE40 build of TEMPO).

### Try it on the dummy design first

To sanity-check the flow without the TEMPO RTL (these scripts were written
alongside it), point it at `syn/dummy/dummy_top.v`, which uses the standard
`tt_um_*` port list and so drops straight into the wrapper:

```sh
TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/fpga/build_ice40.sh
```

This has been run as part of building these scripts; on an M-series Mac with
the OSS CAD Suite it synthesizes, places & routes (nextpnr reported ~143 MHz
Fmax against a 12 MHz target - comfortable margin), and packs a bitstream in
a few seconds.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `TOP_MODULE` (or `TOP`) | `project.top_module` from `info.yaml` | module to wrap and build |
| `SRC_OVERRIDE` | *(unset)* | space-separated file list instead of info.yaml's `source_files` |
| `SRC_DIR` | `src/` | where info.yaml's `source_files` are resolved from |
| `INFO_YAML` | `info.yaml` | project metadata file |
| `OUT_DIR` | `syn/fpga/build/` | where build products go |
| `OSS_CAD_SUITE_BIN` | `$HOME/ttsetup/oss-cad-suite/bin` | where `yosys`/`nextpnr-ice40`/`icepack` are found |
| `YOSYS_FPGA`, `NEXTPNR`, `ICEPACK` | resolved from `OSS_CAD_SUITE_BIN`, falling back to `PATH` | override individual tool paths |
| `TT_FPGA_SEED` | `10` | nextpnr placer seed (matches `tt_fpga.py`'s default) |
| `TT_FPGA_FREQ` | `12` | nextpnr target frequency in MHz (matches `tt_fpga.py`'s default) |

## Flashing

The TT FPGA board is programmed through the `tt.shuttle` REPL/DB tooling in
`tt/tt_fpga.py`, not a plain `iceprog`. That tool looks for the bitstream at
`build/<name>.bin` relative to the **project root** (not `syn/fpga/build/`),
so copy it over first:

```sh
mkdir -p build
cp syn/fpga/build/<top>.bin build/<top>.bin
python tt/tt_fpga.py configure --upload --port <COMPORT> --name <top>
```

Add `--set-default` to make this the project that runs on power-up, and
`--clockrate <Hz>` to set the auto-clocking rate - see
`python tt/tt_fpga.py configure --help`. `<COMPORT>` is the board's serial
port (e.g. `/dev/tty.usbserial-*` on macOS); omit `--port` to use
`tt_db_config.py`'s default.

### Generic iCE40UP5K boards

If you just want to try the bitstream on a plain iCE40UP5K dev board (e.g.
an iCEBreaker) instead of the real TT FPGA board, the pin mapping in
`tt_fpga_top.pcf` is specific to the TT board's wiring, but the bitstream
itself can be flashed with the OSS CAD Suite's generic programmer:

```sh
"$OSS_CAD_SUITE_BIN"/iceprog syn/fpga/build/<top>.bin    # after `source scripts/env.sh`; or plain `iceprog` if the suite is on PATH
```

only if your board is wired to match `tt/fpga/tt_fpga_top.pcf` (or you
regenerate the bitstream against your own `.pcf`).
