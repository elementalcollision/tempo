# Source this to get the TEMPO development environment on this Mac.
#   source scripts/env.sh
export TEMPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
export PATH="$TEMPO_ROOT/.venv/bin:/opt/homebrew/bin:/Users/dave/ttsetup/oss-cad-suite/bin:$PATH"
export PDK_ROOT=/Users/dave/ttsetup/pdk
export PDK=ihp-sg13cmos5l
export LIBRELANE_TAG=3.1.0.dev3
# cairocffi (used by tt-support-tools renders) needs Homebrew's libcairo on macOS
export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib
export PYTHONPATH="$TEMPO_ROOT:$TEMPO_ROOT/test:${PYTHONPATH:-}"
