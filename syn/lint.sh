#!/usr/bin/env bash
# syn/lint.sh - Verilator lint for whatever TEMPO RTL currently exists.
#
# Two passes, both against `info.yaml`'s source_files list filtered to files
# that currently exist under src/:
#   1. Each file individually (`-y src` lets Verilator resolve references to
#      sibling modules it wasn't explicitly given, so linting one file in
#      isolation doesn't spuriously fail just because it instantiates
#      another TEMPO module). The SRAM blackbox stub is skipped here - an
#      empty (* blackbox *) module has nothing useful to lint on its own.
#   2. The full set together with --top-module, i.e. a real hierarchical
#      elaboration/lint of the design as a whole.
#
# Exits non-zero if Verilator reports any error OR any warning (Verilator's
# own -Wall already escalates most warnings to a non-zero exit, but we also
# grep the log as a backstop so this is a hard gate regardless of Verilator
# version/warning-taxonomy quirks).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

INFO_YAML="${INFO_YAML:-$ROOT_DIR/info.yaml}"
SRC_DIR="${SRC_DIR:-$ROOT_DIR/src}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/out}"

PYTHON="${PYTHON:-$ROOT_DIR/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then PYTHON="python3"; fi

VERILATOR="${VERILATOR:-/opt/homebrew/bin/verilator}"
if ! command -v "$VERILATOR" >/dev/null 2>&1; then VERILATOR="verilator"; fi

mkdir -p "$OUT_DIR"
LOG="$OUT_DIR/lint.log"
: > "$LOG"

ALL_FILES=()
NONBB_FILES=()
if [ -n "${SRC_OVERRIDE:-}" ]; then
  # Same resolution convention as synth_cmos5l.sh: root-relative first, then
  # cwd-relative. Lets this script be pointed at syn/dummy/dummy_top.v too.
  for f in $SRC_OVERRIDE; do
    if [ "${f#/}" != "$f" ]; then
      candidate="$f"
    elif [ -f "$ROOT_DIR/$f" ]; then
      candidate="$ROOT_DIR/$f"
    else
      candidate="$PWD/$f"
    fi
    if [ ! -f "$candidate" ]; then
      echo "lint.sh: WARNING: SRC_OVERRIDE entry not found: $f" >&2
      continue
    fi
    ALL_FILES+=("$candidate")
    if ! grep -q '(\* *blackbox *\*)' "$candidate" 2>/dev/null; then
      NONBB_FILES+=("$candidate")
    fi
  done
else
  while IFS= read -r line; do ALL_FILES+=("$line"); done \
    < <("$PYTHON" "$SCRIPT_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR")
  while IFS= read -r line; do NONBB_FILES+=("$line"); done \
    < <("$PYTHON" "$SCRIPT_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR" --exclude-blackbox)
fi

if [ "${#ALL_FILES[@]}" -eq 0 ]; then
  cat <<MSG | tee -a "$LOG"
lint.sh: no source files found (checked info.yaml's source_files under
$SRC_DIR). Nothing to lint yet - this is expected while TEMPO RTL is still
being written.
MSG
  exit 0
fi

TOP="${TOP:-$("$PYTHON" "$SCRIPT_DIR/_list_sources.py" --info "$INFO_YAML" --src "$SRC_DIR" --print-top)}"

FAIL=0

{
  echo "== syn/lint.sh: per-file lint (${#NONBB_FILES[@]} file(s), blackbox stubs skipped) =="
} | tee -a "$LOG"
for f in "${NONBB_FILES[@]}"; do
  echo "--- $f ---" | tee -a "$LOG"
  if ! "$VERILATOR" --lint-only -Wall -I"$SRC_DIR" -y "$SRC_DIR" "$f" >>"$LOG" 2>&1; then
    echo "  FAILED (see $LOG)"
    FAIL=1
  fi
done

{
  echo
  echo "== syn/lint.sh: hierarchical lint (${#ALL_FILES[@]} file(s), top=$TOP) =="
} | tee -a "$LOG"
if ! "$VERILATOR" --lint-only -Wall -I"$SRC_DIR" -y "$SRC_DIR" --top-module "$TOP" "${ALL_FILES[@]}" >>"$LOG" 2>&1; then
  echo "  FAILED (see $LOG)"
  FAIL=1
fi

if grep -q '%Warning' "$LOG"; then
  echo "lint.sh: warning(s) found in $LOG"
  FAIL=1
fi

echo
if [ "$FAIL" -ne 0 ]; then
  echo "lint.sh: LINT FAILED - see $LOG"
  exit 1
fi
echo "lint.sh: LINT OK (${#ALL_FILES[@]} file(s), top=$TOP)"
exit 0
