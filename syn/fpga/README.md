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

## Running the fit check on Dagger

`scripts/dagger_fpga.py` runs the same check as the `fpga` GitHub workflow
(`TinyTapeout/tt-gds-action/fpga/ice40up5k`) on the local Dagger engine, so it
costs no GitHub Actions minutes, and sizes TEMPO for larger FPGAs. The host
needs only the `dagger` CLI, a container runtime for its engine, `git`, `curl`
and Python 3.

```sh
python3 scripts/dagger_fpga.py                        # origin/main: every job
python3 scripts/dagger_fpga.py --select ice40         # just the GitHub-equivalent fit check
python3 scripts/dagger_fpga.py --ref HEAD --out DIR --publish docs/data/dagger-fpga-DATE
```

It takes the committed tree (`git archive` of `--ref`), builds a cached
`python:3.11` container with tt-support-tools (at commit `9d13ff3`, or
`--tools-ref`), its pip requirements and `test/requirements.txt`, and the OSS CAD
Suite for linux-arm64 (`YosysHQ/oss-cad-suite-build` release 2026-11-09, or
`--suite-tag`, checked against the release's sha256), then runs six jobs at once:

| job | what it runs | verdict |
|---|---|---|
| `ice40` | `tt_tool.py --create-user-config`, `tt_fpga.py harden` (`synth_ice40`, `nextpnr-ice40` for the sg48 UP5K, `icepack`) | FIT when harden ends with a bitstream; NO FIT when nextpnr reports more resources than the device has; TIMING FAIL only when nextpnr's last error is the 12 MHz timing check; anything else is an ERROR |
| `ecp5-25k`, `ecp5-45k`, `ecp5-85k` | `synth_ecp5`, `nextpnr-ecp5` (CABGA381, `--freq 50`) | utilisation and Fmax; the smallest part under 85 % of every resource is named |
| `gowin` | `synth_gowin`, `nextpnr-himbaechel` for the GW2A-18 (Tang Primer 20K class) | utilisation and Fmax |
| `xilinx` | `synth_xilinx -family xc7 -flatten` | cell counts only |

The sizing jobs synthesize `info.yaml`'s top and `source_files` with the
generic memory and without the SRAM blackbox stub, exactly as `build_ice40.sh`
does. `report.md` (with the tool versions, the commands and every number next
to the tool line it came from) and the logs land in `--out`; `--publish` copies
the report and small text extracts of the tool reports to a directory under
`docs/data/`. The first run builds the base container (about 6.5 minutes on an
M-series Mac, most of it compiling klayout, which has no aarch64 wheel); later
runs reuse it, and the fit check itself takes about 30 seconds.

This is synthesis and place-and-route only: no FPGA board is used, the memory
is the generic RAM and not the IHP SRAM macro, and the firmware assumes exactly
50 MHz. The tool versions are pinned by default to those of the 2026-11-10 report
(OSS CAD Suite release 2026-11-09, tt-support-tools at `9d13ff3`); pass
`--suite-tag latest` or `--tools-ref main` for current ones, and expect the
frequencies to move. The `fpga` GitHub workflow is the Tiny Tapeout template's
iCE40UP5K build and is expected to fail for TEMPO, which does not fit that part.
The 2026-11-10 run on `293d57b` (`docs/data/dagger-fpga-2026-11-10/`)
found that TEMPO does not fit the iCE40UP5K (10,543 logic cells against 5,280),
fits an ECP5-25K at 40 % of its logic cells, and reaches 38 to 42 MHz in nextpnr
on ECP5 and Gowin GW2A-18 at a 50 MHz target.

### Sweeps: speed grade, synthesis variant, seed (50 MHz)

The same script can run the ECP5 and Gowin jobs over lists of settings. Every
combination is its own job, named `<job>-<settings>` (for example
`ecp5-25k-sp8-cmp2softlogic-seed2`); with none of these options the jobs, their
commands and their ids are the plain ones above.

| option | meaning |
|---|---|
| `--speed 6,7,8` | `nextpnr-ecp5 --speed`; without it nextpnr's own default grade (6) is used |
| `--synth MODE,..` | ECP5 synthesis variants: `default`, `abc9`, `retime`, `noabc9`, `dff`, `nowidelut`, `dff-nowidelut`, `noccu2`, `cmp2softlogic`. Each is `synth_ecp5 <flag> -top ...` with the flag of the same name; `noabc9` re-runs the pre-abc9 flow (`abc -dress -lut 4:7`). In Yosys 0.70 `-abc9` and `-retime` are accepted but change nothing (abc9 is always run), which each such job notes; a yosys that rejects them gives the status UNSUPPORTED |
| `--seed 1,2,3` | `nextpnr --seed` for the ECP5 and Gowin jobs (default 1) |
| `--gowin-speed C8/I7,C9/I8` | Gowin device speed grade (default `C8/I7`); another value is passed on as `GW2A-LV18PG256<grade>` and nextpnr says if the chip database lacks it |
| `--crit` | also write nextpnr's JSON timing report (`--report`) of every ECP5/Gowin job, used for the critical-path summary |
| `--parallel N` | at most N jobs at once (default: all of them) |

The target stays 50 MHz in every job (`nextpnr --freq 50`) and there is no
option to change it. A job PASSes only when nextpnr's post-route report says
every clock meets 50 MHz and routing finished. With any non-default setting the
report is a compact sweep report, and `--publish` writes `sweep.md`, `sweep.csv`
and extracts of the best and worst runs without touching `report.md`; `--rejudge`
needs the same sweep options again.

```sh
python3 scripts/dagger_fpga.py --select ecp5-25k --select ecp5-45k --select ecp5-85k --select gowin \
  --speed 6,7,8 --synth default,noabc9,dff,noccu2,cmp2softlogic,abc9,retime --seed 1,2,3 \
  --gowin-speed C8/I7,C9/I8 --crit --parallel 8 --out DIR --publish DIR2
```

The 2026-11-10 sweep (195 jobs, `docs/data/dagger-fpga-2026-11-10/report.md`,
section "50 MHz sweep") found that only ECP5 speed grade 8 with
`synth_ecp5 -cmp2softlogic` meets 50 MHz on every seed (25K 50.0 to 58.3 MHz,
45K 53.9 to 54.5, 85K 51.7 to 53.8); speed grades 6 and 7 and the Gowin GW2A-18
(C8/I7, C9/I8) never do. Whether a real board carries a speed-grade-8 part is
not established there.
