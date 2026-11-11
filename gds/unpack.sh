#!/usr/bin/env bash
# Unpack the signed-off layout files of gds/ to where the hardening flow leaves
# them (runs/wokwi/final/, gitignored) and check every file against
# gds/SHA256SUMS. Run from anywhere: gds/unpack.sh
set -euo pipefail
cd "$(dirname "$0")/.."
T=tt_um_elementalcollision_tempo
mkdir -p runs/wokwi/final/gds runs/wokwi/final/def runs/wokwi/final/nl
gunzip -c gds/$T.gds.gz > runs/wokwi/final/gds/$T.gds
gunzip -c gds/$T.def.gz > runs/wokwi/final/def/$T.def
gunzip -c gds/$T.v.gz   > runs/wokwi/final/nl/$T.nl.v
if command -v sha256sum >/dev/null; then sha256sum -c gds/SHA256SUMS; else shasum -a 256 -c gds/SHA256SUMS; fi
