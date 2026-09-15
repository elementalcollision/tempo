#!/usr/bin/env bash
# syn/fpga/build_ice40.sh - build a TT ICE40UP5K FPGA bitstream for TEMPO.
#
# Mirrors the Tiny Tapeout FPGA action (tt/tt_fpga.py's `harden` command,
# "classic" target): wrap the user project in tt/fpga/tt_fpga_top.v,
# synthesize for iCE40UP5K, place & route against tt/fpga/tt_fpga_top.pcf,
# and pack a bitstream.
#
#   1. sed the module name into a copy of tt/fpga/tt_fpga_top.v (the
#      template instantiates it as `__tt_um_placeholder`, exactly like
#      tt_fpga.py does)
#   2. yosys synth_ice40 -> JSON netlist
#   3. nextpnr-ice40 --up5k --package sg48 --pcf tt_fpga_top.pcf -> .asc
#   4. icepack -> .bin
#
# The design MUST be built with the generic (non-IHP) memory - TEMPO_MEM_IHP
# is never defined here, and the SRAM blackbox stub (detected generically by
# its `(* blackbox *)` attribute, same as syn/lint.sh) is excluded from the
# source list, since it has no FPGA-synthesizable body.
#
# Usage:
#   syn/fpga/build_ice40.sh                        # normal TEMPO build
#   TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/fpga/build_ice40.sh
#
# Tolerates the RTL not existing yet: if none of info.yaml's source_files
# are present under src/ (and SRC_OVERRIDE isn't set), this prints a clear
# message and exits 0 rather than failing.
#
# See syn/fpga/README.md for how to flash the resulting .bin.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ROOT_DIR="$(cd "$SYN_DIR/.." && pwd)"

INFO_YAML="${INFO_YAML:-$ROOT_DIR/info.yaml}"
SRC_DIR="${SRC_DIR:-$ROOT_DIR/src}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/build}"

PYTHON="${PYTHON:-$ROOT_DIR/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then PYTHON="python3"; fi

# nextpnr/icepack only ship in the OSS CAD Suite. The synth_ice40 step's
# JSON feeds nextpnr directly, so use the suite's yosys for it too (paired,
# version-matched build) rather than the Homebrew yosys used for ASIC
# synthesis in syn/synth_cmos5l.sh.
OSS_BIN="${OSS_CAD_SUITE_BIN:-/Users/dave/ttsetup/oss-cad-suite/bin}"
YOSYS="${YOSYS_FPGA:-$OSS_BIN/yosys}"
NEXTPNR="${NEXTPNR:-$OSS_BIN/nextpnr-ice40}"
ICEPACK="${ICEPACK:-$OSS_BIN/icepack}"
command -v "$YOSYS" >/dev/null 2>&1 || YOSYS="yosys"
command -v "$NEXTPNR" >/dev/null 2>&1 || NEXTPNR="nextpnr-ice40"
command -v "$ICEPACK" >/dev/null 2>&1 || ICEPACK="icepack"
for tool in "$YOSYS" "$NEXTPNR" "$ICEPACK"; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "build_ice40.sh: ERROR: required tool not found: $tool" >&2
    echo "  (expected under OSS_CAD_SUITE_BIN=$OSS_BIN or on PATH)" >&2
    exit 1
  fi
done

WRAPPER_SRC="$ROOT_DIR/tt/fpga/tt_fpga_top.v"
PCF="$ROOT_DIR/tt/fpga/tt_fpga_top.pcf"
for f in "$WRAPPER_SRC" "$PCF"; do
  if [ ! -f "$f" ]; then
    echo "build_ice40.sh: ERROR: required TT support file not found: $f" >&2
    exit 1
  fi
done

# ------------------------------------------------------------ top module ---
TOP_MODULE="${TOP_MODULE:-${TOP:-}}"
if [ -z "$TOP_MODULE" ]; then
  TOP_MODULE="$("$PYTHON" "$SYN_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR" --print-top 2>/dev/null || true)"
fi
if [ -z "$TOP_MODULE" ]; then
  echo "build_ice40.sh: could not determine top module (no info.yaml and no TOP_MODULE/TOP given)." >&2
  exit 1
fi

# ------------------------------------------------------------ source list ---
SOURCES=()
if [ -n "${SRC_OVERRIDE:-}" ]; then
  for f in $SRC_OVERRIDE; do
    if [ "${f#/}" != "$f" ]; then
      candidate="$f"
    elif [ -f "$ROOT_DIR/$f" ]; then
      candidate="$ROOT_DIR/$f"
    else
      candidate="$PWD/$f"
    fi
    if [ ! -f "$candidate" ]; then
      echo "build_ice40.sh: WARNING: SRC_OVERRIDE entry not found: $f" >&2
      continue
    fi
    SOURCES+=("$candidate")
  done
else
  while IFS= read -r line; do
    SOURCES+=("$line")
  done < <("$PYTHON" "$SYN_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR" --exclude-blackbox)
fi

if [ "${#SOURCES[@]}" -eq 0 ]; then
  cat <<MSG
build_ice40.sh: no source files found (checked info.yaml's source_files
under $SRC_DIR, excluding the SRAM blackbox stub). This is expected while
TEMPO RTL is still being written - re-run once at least one src/*.v file
exists, or set TOP_MODULE + SRC_OVERRIDE to try a stand-in design, e.g.:
  TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/fpga/build_ice40.sh
MSG
  exit 0
fi

echo "build_ice40.sh: top=$TOP_MODULE, ${#SOURCES[@]} source file(s):" >&2
printf '  %s\n' "${SOURCES[@]}" >&2

mkdir -p "$OUT_DIR"

# ------------------------------------------------ instantiate the wrapper ---
WRAPPER_OUT="$OUT_DIR/_tt_fpga_top.v"
sed "s/__tt_um_placeholder/${TOP_MODULE}/" "$WRAPPER_SRC" > "$WRAPPER_OUT"

JSON="$OUT_DIR/${TOP_MODULE}.json"
ASC="$OUT_DIR/${TOP_MODULE}.asc"
BIN="$OUT_DIR/${TOP_MODULE}.bin"

# ------------------------------------------------------------- synth_ice40 ---
SYNTH_LOG="$OUT_DIR/01-synth.log"
echo "build_ice40.sh: yosys synth_ice40 (log: $SYNTH_LOG)" >&2
if ! "$YOSYS" -l "$SYNTH_LOG" -p \
  "read_verilog -sv ${WRAPPER_OUT} ${SOURCES[*]}; synth_ice40 -top tt_fpga_top -json ${JSON}"; then
  echo "build_ice40.sh: SYNTHESIS FAILED - see $SYNTH_LOG" >&2
  tail -n 40 "$SYNTH_LOG" >&2
  exit 1
fi

# ------------------------------------------------------------- nextpnr-ice40 ---
PNR_LOG="$OUT_DIR/02-nextpnr.log"
SEED="${TT_FPGA_SEED:-10}"
FREQ="${TT_FPGA_FREQ:-12}"
echo "build_ice40.sh: nextpnr-ice40 --up5k --package sg48 (log: $PNR_LOG)" >&2
if ! "$NEXTPNR" -l "$PNR_LOG" --pcf-allow-unconstrained --seed "$SEED" --freq "$FREQ" \
  --package sg48 --up5k --asc "$ASC" --pcf "$PCF" --json "$JSON"; then
  echo "build_ice40.sh: PLACE & ROUTE FAILED - see $PNR_LOG" >&2
  tail -n 40 "$PNR_LOG" >&2
  exit 1
fi

# ------------------------------------------------------------- icepack ---
echo "build_ice40.sh: icepack" >&2
if ! "$ICEPACK" "$ASC" "$BIN"; then
  echo "build_ice40.sh: BITSTREAM PACKING FAILED" >&2
  exit 1
fi

echo "build_ice40.sh: OK - bitstream: $BIN" >&2
echo "build_ice40.sh: see syn/fpga/README.md to flash it" >&2
