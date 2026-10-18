#!/usr/bin/env bash
# syn/synth_cmos5l.sh - Yosys ASIC synthesis for TEMPO on IHP sg13cmos5l.
#
# Reads whatever subset of info.yaml's `source_files` currently exists under
# src/, synthesizes against the real sg13cmos5l liberty (keeping hierarchy so
# per-module area can be reported later), and writes:
#   syn/out/<top>_syn.v        gate-level netlist
#   syn/out/stat.json          machine-readable area/cell stats (see report.py)
#   syn/out/<top>.synth.log    full Yosys log
#   syn/out/<top>.generated.ys the concrete Yosys script that was actually run
#   syn/out/top_module.txt     the top module name used (report.py reads this)
#
# Usage:
#   syn/synth_cmos5l.sh                                   # normal TEMPO build
#   TOP=tempo_core syn/synth_cmos5l.sh                     # synth a sub-block
#   TEMPO_MEM_IHP=1 syn/synth_cmos5l.sh                    # define -DTEMPO_MEM_IHP
#   TOP=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/synth_cmos5l.sh
#
# See syn/README.md for the full list of environment variables.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# ---------------------------------------------------------------- inputs ---
INFO_YAML="${INFO_YAML:-$ROOT_DIR/info.yaml}"
SRC_DIR="${SRC_DIR:-$ROOT_DIR/src}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/out}"

PYTHON="${PYTHON:-$ROOT_DIR/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then PYTHON="python3"; fi

YOSYS="${YOSYS:-/opt/homebrew/bin/yosys}"
if ! command -v "$YOSYS" >/dev/null 2>&1; then YOSYS="yosys"; fi

LIB="${LIB:-${PDK_ROOT:-$HOME/ttsetup/pdk}/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib}"
PDK_HINT_DIR="${PDK_HINT_DIR:-${PDK_ROOT:-$HOME/ttsetup/pdk}/ihp-sg13cmos5l/libs.tech/librelane/sg13cmos5l_stdcell}"
SYNTH_EXCLUDE_CELLS="${SYNTH_EXCLUDE_CELLS:-$PDK_HINT_DIR/synth_exclude.cells}"
LATCH_MAP="${LATCH_MAP:-$PDK_HINT_DIR/latch_map.v}"
MUX2_MAP="${MUX2_MAP:-$PDK_HINT_DIR/mux2_map.v}"
MUX4_MAP="${MUX4_MAP:-$PDK_HINT_DIR/mux4_map.v}"
TRIBUFF_MAP="${TRIBUFF_MAP:-$PDK_HINT_DIR/tribuff_map.v}"
ABC_CONSTR_FILE="${ABC_CONSTR_FILE:-}"

if [ ! -f "$LIB" ]; then
  echo "synth_cmos5l.sh: ERROR: liberty file not found: $LIB" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"

# ------------------------------------------------------ top module name ---
if [ -n "${TOP:-}" ]; then
  TOP_MODULE="$TOP"
else
  TOP_MODULE="$("$PYTHON" "$SCRIPT_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR" --print-top)"
fi
echo "$TOP_MODULE" > "$OUT_DIR/top_module.txt"

# ------------------------------------------------------------ source list ---
SOURCES=()
if [ -n "${SRC_OVERRIDE:-}" ]; then
  # Accept a whitespace-separated list. Each entry is resolved relative to
  # the repo root first (matches the docs, e.g. SRC_OVERRIDE=syn/dummy/dummy_top.v),
  # then relative to the current directory as a fallback (so it also works
  # when invoked as `make dummy` from inside syn/).
  for f in $SRC_OVERRIDE; do
    if [ "${f#/}" != "$f" ]; then
      candidate="$f"
    elif [ -f "$ROOT_DIR/$f" ]; then
      candidate="$ROOT_DIR/$f"
    else
      candidate="$PWD/$f"
    fi
    if [ ! -f "$candidate" ]; then
      echo "synth_cmos5l.sh: WARNING: SRC_OVERRIDE entry not found: $f" >&2
      continue
    fi
    SOURCES+=("$candidate")
  done
else
  while IFS= read -r line; do
    SOURCES+=("$line")
  done < <("$PYTHON" "$SCRIPT_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR")
fi

if [ "${#SOURCES[@]}" -eq 0 ]; then
  cat >&2 <<MSG
synth_cmos5l.sh: no source files found (checked info.yaml's source_files
under $SRC_DIR). This is expected while TEMPO RTL is still being written -
re-run once at least one src/*.v file exists, or set SRC_OVERRIDE to point
at specific files (see syn/dummy/dummy_top.v for a worked example).
MSG
  exit 1
fi

echo "synth_cmos5l.sh: top=$TOP_MODULE, ${#SOURCES[@]} source file(s):" >&2
printf '  %s\n' "${SOURCES[@]}" >&2

# --------------------------------------------------------------- defines ---
DEFINES="-I$SRC_DIR"
if [ -n "${TEMPO_MEM_IHP:-}" ] && [ "${TEMPO_MEM_IHP}" != "0" ]; then
  DEFINES="$DEFINES -DTEMPO_MEM_IHP"
fi
for d in ${EXTRA_DEFINES:-}; do
  DEFINES="$DEFINES -D$d"
done
READ_VERILOG_FLAGS="-sv $DEFINES"

# --------------------------------------------------- dont_use cell lists ---
DONT_USE=""
if [ -f "$SYNTH_EXCLUDE_CELLS" ]; then
  while IFS= read -r cell; do
    cell="${cell%%#*}"                # strip trailing comments
    cell="$(echo "$cell" | tr -d '[:space:]')"
    [ -z "$cell" ] && continue
    DONT_USE="$DONT_USE -dont_use $cell"
  done < "$SYNTH_EXCLUDE_CELLS"
else
  echo "synth_cmos5l.sh: WARNING: synth_exclude.cells not found at $SYNTH_EXCLUDE_CELLS, no -dont_use applied" >&2
fi

ABC_CONSTR=""
if [ -n "$ABC_CONSTR_FILE" ]; then
  if [ -f "$ABC_CONSTR_FILE" ]; then
    ABC_CONSTR="-constr $ABC_CONSTR_FILE"
  else
    echo "synth_cmos5l.sh: WARNING: ABC_CONSTR_FILE=$ABC_CONSTR_FILE not found, ignoring" >&2
  fi
fi

# ------------------------------------------------------ techmap hint files ---
TECHMAP_MAPS=""
for m in "$LATCH_MAP" "$MUX2_MAP" "$MUX4_MAP" "$TRIBUFF_MAP"; do
  if [ -f "$m" ]; then
    TECHMAP_MAPS="$TECHMAP_MAPS -map $m"
  else
    echo "synth_cmos5l.sh: WARNING: PDK techmap hint file not found, skipping: $m" >&2
  fi
done
if [ -n "$TECHMAP_MAPS" ]; then
  TECHMAP_LINES="techmap$TECHMAP_MAPS"
else
  TECHMAP_LINES="# (no LibreLane techmap hint files found under $PDK_HINT_DIR - skipped)"
fi

# ------------------------------------------------------------- outputs ---
OUT_NETLIST="$OUT_DIR/${TOP_MODULE}_syn.v"
OUT_STAT_JSON="$OUT_DIR/stat.json"
GEN_YS="$OUT_DIR/${TOP_MODULE}.generated.ys"
LOG="$OUT_DIR/${TOP_MODULE}.synth.log"

# ---------------------------------------------------- render the template ---
"$PYTHON" - "$SCRIPT_DIR/synth_cmos5l.ys" "$GEN_YS" <<PYEOF
import sys
tmpl_path, out_path = sys.argv[1], sys.argv[2]
tokens = {
    "@@READ_VERILOG_FLAGS@@": """$READ_VERILOG_FLAGS""",
    "@@SOURCE_FILES@@": """${SOURCES[*]}""",
    "@@TOP@@": """$TOP_MODULE""",
    "@@TECHMAP_LINES@@": """$TECHMAP_LINES""",
    "@@LIB@@": """$LIB""",
    "@@DONT_USE_FF@@": """$DONT_USE""",
    "@@DONT_USE_ABC@@": """$DONT_USE""",
    "@@ABC_CONSTR@@": """$ABC_CONSTR""",
    "@@OUT_NETLIST@@": """$OUT_NETLIST""",
    "@@OUT_STAT_JSON@@": """$OUT_STAT_JSON""",
}
text = open(tmpl_path).read()
for k, v in tokens.items():
    text = text.replace(k, v)
open(out_path, "w").write(text)
PYEOF

rm -f "$OUT_STAT_JSON"   # avoid a stale file masking a run that fails before `tee` runs

echo "synth_cmos5l.sh: running $YOSYS -s $GEN_YS (log: $LOG)" >&2
if ! "$YOSYS" -s "$GEN_YS" > "$LOG" 2>&1; then
  echo "synth_cmos5l.sh: SYNTHESIS FAILED for top=$TOP_MODULE - see $LOG" >&2
  echo "--- tail of $LOG ---" >&2
  tail -n 60 "$LOG" >&2
  exit 1
fi

if [ ! -s "$OUT_STAT_JSON" ]; then
  echo "synth_cmos5l.sh: yosys exited 0 but $OUT_STAT_JSON is missing/empty - see $LOG" >&2
  exit 1
fi

echo "synth_cmos5l.sh: OK - netlist: $OUT_NETLIST" >&2
echo "synth_cmos5l.sh: OK - stats:   $OUT_STAT_JSON" >&2
echo "synth_cmos5l.sh: next: syn/report.py (or 'make area') to render syn/out/area.md" >&2
if grep -q '(\* *blackbox *\*)' "${SOURCES[@]}" 2>/dev/null; then
  echo "synth_cmos5l.sh: NOTE: this run's sources include a blackbox stub." >&2
  echo "  write_verilog does not emit blackbox module bodies, so $OUT_NETLIST" >&2
  echo "  only contains an instance reference to it; keep the stub file(s)" >&2
  echo "  (e.g. src/RM_IHPSG13_1P_1024x32_c2_bm_bist.v) alongside this netlist" >&2
  echo "  for any downstream re-elaboration/GL-sim." >&2
fi
