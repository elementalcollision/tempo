#!/bin/bash
# Run ISS-vs-RTL co-simulation sweeps inside the Ubuntu VM on the Mac mini
# (the self-hosted CI runner's VM, docs/RUNNER.md), which has Icarus and a
# cocotb venv; the local tree is rsynced there through the mini's filesystem.
#
#   scripts/remote_cosim.sh sync                  # local tree -> mini -> VM copy (~/cosim in the VM)
#   scripts/remote_cosim.sh run <seed0> <n> [len] [ops] [threads]   # sweep in the VM, background (~/sweep.raw there)
#   scripts/remote_cosim.sh status | log          # VM sweep: mismatches and results so far | filtered log
#   scripts/remote_cosim.sh native <seed0> <n> [len] [ops] [threads] # sweep natively on the mini (Icarus 13 from
#                                                 # Homebrew, venv ~/tempo-venv), background (~/sweep-native.raw)
#   scripts/remote_cosim.sh nstatus | nlog        # the native sweep's status | filtered log
#
# Settings (environment, or scripts/local.env; see scripts/local.env.example):
#   REMOTE_HOST   user@host of the mini, required (no default)
#   REMOTE_REPO   this tree on the mini (default: this tree's path relative to $HOME, under the mini's $HOME)
#   MAC_REPO      the same directory as the VM sees it (default /mnt/mac$REMOTE_REPO, OrbStack's mount of the Mac)
#   ORB_MACHINE, ORB_USER   the OrbStack machine and user of the VM (default tt-runner, runner)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
if [ -f "$HERE/scripts/local.env" ]; then . "$HERE/scripts/local.env"; fi
usage() { echo "usage: $0 sync | run <seed0> <n> [len] [ops] [threads] | status | log | native <seed0> <n> [len] [ops] [threads] | nstatus | nlog"; }
case "${1:-}" in -h|--help|help) usage; exit 0;; "") usage >&2; exit 2;; esac
HOST=${REMOTE_HOST:?set REMOTE_HOST to user@host of the Mac mini (see scripts/local.env.example)}
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15 $HOST"
ORB="\$HOME/.orbstack/bin/orb -m ${ORB_MACHINE:-tt-runner} -u ${ORB_USER:-runner}"   # $HOME: the mini's, expanded there
LOCAL_REPO=$HERE

# This tree on the mini (and as the VM sees it): this tree's path relative to $HOME here, under the mini's $HOME
# (one ssh round trip), unless REMOTE_REPO / MAC_REPO say otherwise.
remote_paths() {
  if [ -z "${REMOTE_REPO:-}" ]; then
    REMOTE_HOME=$($SSH 'printf %s "$HOME"')
    : "${REMOTE_HOME:?could not read \$HOME from $HOST}"
    case $LOCAL_REPO in "$HOME"/*) REMOTE_REPO=$REMOTE_HOME/${LOCAL_REPO#"$HOME"/};; *) REMOTE_REPO=$REMOTE_HOME/$(basename "$LOCAL_REPO");; esac
  fi
  MAC_REPO=${MAC_REPO:-/mnt/mac$REMOTE_REPO}
}

cmd=${1:-}; shift || true
case "$cmd" in
  sync)
    remote_paths
    "$LOCAL_REPO/scripts/remote_harden.sh" sync
    $SSH "$ORB bash -c 'rsync -a --delete --exclude runs/ --exclude .venv/ --exclude \"**/sim_build/\" --exclude tt_submission/ --exclude .git/ $MAC_REPO/ ~/cosim/ && echo synced'"
    ;;
  run)
    seed0=$1; n=$2; len=${3:-60}; ops=${4:-all}; threads=${5:-2}
    # raw simulator output goes to ~/sweep.raw (no buffering stage in between); status/log filter it
    $SSH "$ORB bash -c 'cd ~/cosim && source ~/cosimvenv/bin/activate && rm -f test/cosim/fail_seed*.s && (echo \"BATCH: seeds $seed0-$((seed0+n-1)) len $len ops $ops threads $threads\"; COSIM_OPS=$ops COSIM_SEEDS=$n COSIM_SEED0=$seed0 COSIM_LEN=$len COSIM_THREADS=$threads make -C test COCOTB_TEST_MODULES=cosim.test_cosim 2>&1; echo SWEEP DONE) > ~/sweep.raw 2>&1 < /dev/null & echo launched'"
    ;;
  native)
    seed0=$1; n=$2; len=${3:-60}; ops=${4:-all}; threads=${5:-2}
    remote_paths
    # the mini's login shell is zsh: an unmatched glob aborts the command, hence the subshell + true
    $SSH "export PATH=/opt/homebrew/bin:\$PATH; cd $REMOTE_REPO && source ~/tempo-venv/bin/activate && (rm -f test/cosim/fail_seed*.s 2>/dev/null; true) && (echo \"BATCH: seeds $seed0-$((seed0+n-1)) len $len ops $ops threads $threads\"; COSIM_OPS=$ops COSIM_SEEDS=$n COSIM_SEED0=$seed0 COSIM_LEN=$len COSIM_THREADS=$threads make -C test COCOTB_TEST_MODULES=cosim.test_cosim 2>&1; echo SWEEP DONE) > ~/sweep-native.raw 2>&1 < /dev/null & echo launched"
    ;;
  nstatus)
    $SSH "grep -E 'BATCH|differs|: iss=|mismatched|TESTS=|SWEEP DONE' ~/sweep-native.raw | sed 's/^[0-9.]*ns *[A-Z]* *cocotb[.a-zA-Z_ ]*//' | cut -c1-200; echo \"matches so far: \$(grep -c 'match (' ~/sweep-native.raw)\""
    ;;
  nlog)
    $SSH "grep -E 'BATCH|seed [0-9]+: |category counts|mismatched|TESTS=|SWEEP DONE' ~/sweep-native.raw | sed 's/^[0-9.]*ns *[A-Z]* *cocotb[.a-zA-Z_ ]*//' | cut -c1-220"
    ;;
  status)
    $SSH "$ORB bash -c 'grep -E \"BATCH|differs|: iss=|mismatched|TESTS=|SWEEP DONE\" ~/sweep.raw | sed \"s/^[0-9.]*ns *[A-Z]* *cocotb[.a-zA-Z_ ]*//\" | cut -c1-200; echo \"matches so far: \$(grep -c \"match (\" ~/sweep.raw)\"'"
    ;;
  log)
    $SSH "$ORB bash -c 'grep -E \"BATCH|seed [0-9]+: |category counts|mismatched|TESTS=|SWEEP DONE\" ~/sweep.raw | sed \"s/^[0-9.]*ns *[A-Z]* *cocotb[.a-zA-Z_ ]*//\" | cut -c1-220'"
    ;;
  *) usage >&2; exit 2;;
esac
