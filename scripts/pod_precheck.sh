#!/bin/bash
# Runs ON the RunPod pod: the Tiny Tapeout precheck (tt/precheck/precheck.py) on a
# finished variant's GDS. KLayout and Magic come from nix, the Python
# requirements from a uv environment. usage: pod_precheck.sh <variant>
# Result: tt/precheck/reports/results.md and runs/<v>.precheck.log.
set -u
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh 2>/dev/null || true
export PATH="$HOME/.local/bin:$PATH"
cd /workspace/tempo || exit 1
v=$1
command -v klayout >/dev/null && command -v magic >/dev/null || nix profile install nixpkgs#klayout nixpkgs#magic-vlsi
command -v uv >/dev/null || { curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1; }
[ -x /workspace/pcvenv/bin/python ] || { uv venv -q --python 3.12 /workspace/pcvenv && uv pip install -q --python /workspace/pcvenv/bin/python -r tt/precheck/requirements.txt; }
cd tt/precheck   # its KLayout scripts are referenced relative to this directory
PDK_ROOT=/workspace/pdk PDK=ihp-sg13cmos5l QT_QPA_PLATFORM=offscreen /workspace/pcvenv/bin/python precheck.py \
    --gds /workspace/tempo/runs/$v/final/gds/tt_um_elementalcollision_tempo.gds > /workspace/tempo/runs/$v.precheck.log 2>&1
cat reports/results.md
