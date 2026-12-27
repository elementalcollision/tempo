# Source this to get the TEMPO development environment (macOS or Linux).
#   source scripts/env.sh
# Tools and the PDK are expected under $TTSETUP (default $HOME/ttsetup): oss-cad-suite/ and pdk/.
# To change that, or to name the remote build host, export the variables or put them in
# scripts/local.env (untracked; copy scripts/local.env.example). The environment wins.
export TEMPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
if [ -f "$TEMPO_ROOT/scripts/local.env" ]; then . "$TEMPO_ROOT/scripts/local.env"; fi
export TTSETUP="${TTSETUP:-$HOME/ttsetup}"
export OSS_CAD_SUITE_BIN="${OSS_CAD_SUITE_BIN:-$TTSETUP/oss-cad-suite/bin}"
export PDK_ROOT="${PDK_ROOT:-$TTSETUP/pdk}"
export PDK=ihp-sg13cmos5l
export LIBRELANE_TAG=3.1.0.dev3
_tempo_path="$TEMPO_ROOT/.venv/bin"
# Homebrew (Apple silicon) and the OSS CAD Suite go on PATH only where they exist
_tempo_brew="${HOMEBREW_PREFIX:-/opt/homebrew}"
if [ -d "$_tempo_brew/bin" ]; then _tempo_path="$_tempo_path:$_tempo_brew/bin"; fi
if [ -d "$OSS_CAD_SUITE_BIN" ]; then _tempo_path="$_tempo_path:$OSS_CAD_SUITE_BIN"; fi
export PATH="$_tempo_path:$PATH"
# Linux with the OSS CAD Suite on PATH: cocotb has to run on the system's Icarus. The suite's
# vvp brings its own shared libraries and cannot load cocotb's ("undefined symbol:
# XML_SetHashSalt16Bytes", Ubuntu 24.04, 2026-12-27). The suite stays first on PATH for sby,
# yosys and the solvers; cocotb's makefiles take iverilog and vvp from ICARUS_BIN_DIR.
# macOS is not touched (Homebrew's Icarus is ahead of the suite there), nor is a value
# already set.
if [ "$(uname -s)" = "Linux" ] && [ -z "${ICARUS_BIN_DIR:-}" ]; then
  case "$(command -v iverilog 2>/dev/null)" in
    "$OSS_CAD_SUITE_BIN"/*)
      for _tempo_d in /usr/local/bin /usr/bin; do
        if [ -x "$_tempo_d/iverilog" ] && [ -x "$_tempo_d/vvp" ]; then
          export ICARUS_BIN_DIR="$_tempo_d"; break
        fi
      done
      unset _tempo_d ;;
  esac
fi

# cairocffi (used by tt-support-tools renders) needs Homebrew's libcairo on macOS
if [ -d "$_tempo_brew/lib" ]; then export DYLD_FALLBACK_LIBRARY_PATH="$_tempo_brew/lib"; fi
unset _tempo_path _tempo_brew
export PYTHONPATH="$TEMPO_ROOT:$TEMPO_ROOT/test:${PYTHONPATH:-}"
