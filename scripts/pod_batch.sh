#!/bin/bash
# Runs ON the RunPod pod (started by scripts/runpod_flow.sh batch): a small
# scheduler that keeps MAXPAR LibreLane flows running until every variant has
# run, so the batch does not depend on the launching session staying alive.
#   usage: pod_batch.sh <maxpar> <variant> [<variant> ...]
# Per variant: runs/<v>/ (LibreLane run dir), runs/<v>.log, runs/<v>.time
# (start and end epoch, exit code). runs/BATCH_DONE when all have finished.
# Cost cap: GRACE_H hours after the last flow ends the pod stops itself
# (only sensible when /workspace is a volume, which survives a stop; with
# GRACE_H=never the pod keeps running until it is deleted).
set -u
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh 2>/dev/null || true
cd /workspace/tempo || exit 1
MAXPAR=$1; shift
GRACE_H=${GRACE_H:-2}
mkdir -p runs
run_one() {
  v=$1
  mkdir -p "runs/$v"                       # --force-run-dir wants an existing directory
  echo "start $(date +%s)" > runs/$v.time
  PDK_ROOT=/workspace/pdk librelane --pdk ihp-sg13cmos5l --manual-pdk --pdk-root /workspace/pdk \
      --run-tag "$v" --force-run-dir "runs/$v" "src/variant-$v.json" > "runs/$v.log" 2>&1
  rc=$?                                    # before any command substitution resets it
  echo "end $(date +%s) exit $rc" >> runs/$v.time
}
for v in "$@"; do
  while [ "$(jobs -rp | wc -l)" -ge "$MAXPAR" ]; do sleep 20; done
  # a variant handed to another pod in the meantime: touch runs/SKIP_<v> on this pod
  if [ -e "runs/SKIP_$v" ]; then echo "$(date +%H:%M:%S) skipping $v (handed over)"; continue; fi
  echo "$(date +%H:%M:%S) starting $v"
  run_one "$v" &
done
wait
date > runs/BATCH_DONE
if [ "$GRACE_H" = "never" ]; then
  echo "$(date +%H:%M:%S) batch done; no self-stop (results are on the container disk: fetch, then delete the pod)"
  exit 0
fi
echo "$(date +%H:%M:%S) batch done; pod stops itself in ${GRACE_H} h unless deleted first"
sleep $((GRACE_H * 3600))
command -v runpodctl >/dev/null && [ -n "${RUNPOD_POD_ID:-}" ] && runpodctl stop pod "$RUNPOD_POD_ID"
