#!/bin/bash
# Run lanes/ on the Mac mini (docs/RUNNER.md), natively on macOS, in its own
# directory (~/lanes/tempo) and venv (~/lanes/venv: numpy, mlx, pytest). The
# compiled netlists (lanes/build/*.json, *.prog.pkl) are synced with the tree,
# so the mini needs no Yosys; lanes.fastgen's library is built there by its own
# cc on first use (lanes/build/fastgen-* is not synced).
#
#   lanes/remote.sh sync                        # this worktree -> ~/lanes/tempo on the mini
#   lanes/remote.sh run NAME ARGS...            # python -m lanes.run ARGS in the background -> ~/lanes/NAME.log
#                                               #   (LANES_FASTASM=0 / LANES_FASTGEN=0 in the environment are passed on)
#   lanes/remote.sh log NAME                    # the run's log so far
#   lanes/remote.sh fetch NAME                  # ~/lanes/NAME.json and the fail_seed files -> lanes/build/remote/NAME/
set -euo pipefail
HOST=${REMOTE_HOST:-davidgraham@100.127.197.66}
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15 $HOST"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
cmd=${1:-}; shift || true
case "$cmd" in
  sync)
    rsync -az --delete --exclude .venv/ --exclude .git --exclude '**/sim_build/' --exclude 'test/tb.fst' \
      --exclude 'lanes/build/run/' --exclude 'lanes/build/remote/' --exclude '__pycache__/' \
      --exclude 'lanes/build/fastgen-*' --exclude 'lanes/build/.fastgen-*' \
      "$HERE/" "$HOST:lanes/tempo/"
    echo synced
    ;;
  run)
    name=$1; shift
    $SSH "cd ~/lanes/tempo && (nohup env ${LANES_FASTASM:+LANES_FASTASM=$LANES_FASTASM} ${LANES_FASTGEN:+LANES_FASTGEN=$LANES_FASTGEN} ../venv/bin/python -m lanes.run --out ~/lanes/$name --json ~/lanes/$name.json $* > ~/lanes/$name.log 2>&1 < /dev/null &) && echo launched $name"
    ;;
  log)
    $SSH "tail -${2:-40} ~/lanes/$1.log"
    ;;
  fetch)
    mkdir -p "$HERE/lanes/build/remote/$1"
    rsync -az "$HOST:lanes/$1.json" "$HOST:lanes/$1.log" "$HERE/lanes/build/remote/$1/" || true
    rsync -az "$HOST:lanes/$1/" "$HERE/lanes/build/remote/$1/" 2>/dev/null || true
    ls "$HERE/lanes/build/remote/$1"
    ;;
  *) echo "usage: $0 sync | run NAME ARGS... | log NAME [n] | fetch NAME"; exit 2;;
esac
