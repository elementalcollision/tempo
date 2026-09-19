#!/bin/bash
# Runs ON the RunPod pod: re-time finished flow variants at another clock period
# (post-layout STA only, on the extracted parasitics of the finished run), e.g.
# the real 20 ns clock for variants implemented against a tighter target.
#   usage: pod_sta.sh <period_ns> <variant> [<variant> ...]
# Result: runs/<v>/final_sta<period>/state_out.json (its "metrics" hold the slacks).
set -u
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh 2>/dev/null || true
cd /workspace/tempo || exit 1
per=$1; shift
for v in "$@"; do
  (
    rcx=$(ls -d runs/$v/*-openroad-rcx | tail -1)
    python3 -c "
import json
c = json.load(open('src/variant-$v.json')); c['CLOCK_PERIOD'] = $per
json.dump(c, open('src/variant-${v}_sta$per.json', 'w'), indent=1)"
    mkdir -p runs/${v}_sta$per
    PDK_ROOT=/workspace/pdk librelane --pdk ihp-sg13cmos5l --manual-pdk --pdk-root /workspace/pdk \
        --run-tag ${v}_sta$per --force-run-dir runs/${v}_sta$per --with-initial-state $rcx/state_out.json \
        --only OpenROAD.STAPostPNR src/variant-${v}_sta$per.json > runs/${v}_sta$per.log 2>&1
    mkdir -p runs/$v/final_sta$per && cp $(ls runs/${v}_sta$per/*stapostpnr*/state_out.json | tail -1) runs/$v/final_sta$per/state_out.json
    echo "$v sta$per exit $?"
  ) &
done
wait
