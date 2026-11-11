#!/bin/bash
# Run lanes/ on the Mac mini (docs/RUNNER.md), natively on macOS, in its own
# directory (~/lanes/tempo) and venv (~/lanes/venv: numpy, mlx, pytest). The
# compiled netlists (lanes/build/*.json, *.sources.json, *.prog.pkl) are synced
# with the tree, so the mini needs no Yosys (sync brings the generic program,
# the signoff one when test/gate_level_netlist.v is here, and the retrace one
# when lanes/build/retrace.v is here (lanes.retrace_netlist, run beforehand
# under RETRACE's own Python -- the mini's tree has no RETRACE and cannot
# generate it), up to date first, or those in LANES_PROGRAMS; the mini
# refuses a program whose recorded sources are not its tree's); the
# retrace.v file itself goes with the tree like any other file (not
# excluded below), so once it exists here `load_program('retrace')` needs
# only Yosys and the liberty file, same as signoff; lanes.fastgen's and
# lanes.fastiss's libraries are
# built there by its own cc on first use (lanes/build/fastgen-* and fastiss-*
# are not synced, nor deleted there: their names hash the host's compiler).
#
#   lanes/remote.sh sync                        # this worktree -> ~/lanes/tempo on the mini
#   lanes/remote.sh run NAME ARGS...            # python -m lanes.run ARGS in the background -> ~/lanes/NAME.log
#                                               #   (LANES_FASTASM, LANES_FASTGEN, LANES_FASTISS in the environment
#                                               #   are passed on: LANES_FASTISS=0 runs the mini's workers on VecISS)
#   lanes/remote.sh log NAME                    # the run's log so far
#   lanes/remote.sh fetch NAME                  # ~/lanes/NAME.json and the fail_seed files -> lanes/build/remote/NAME/
set -euo pipefail
HOST=${REMOTE_HOST:?set REMOTE_HOST to user@host of the build host (see scripts/local.env.example)}
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15 $HOST"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
cmd=${1:-}; shift || true
case "$cmd" in
  sync)
    # the compiled programs go with the tree and the mini has no Yosys: bring them up to date here first
    # (LANES_PROGRAMS: which ones, default "generic signoff retrace"; signoff only with test/gate_level_netlist.v
    # here, retrace only with lanes/build/retrace.v here -- not generated here, only compiled: see the header comment)
    PY=${PYTHON:-$HERE/.venv/bin/python}; [ -x "$PY" ] || PY=python3
    for prog in ${LANES_PROGRAMS-generic signoff retrace}; do
      if [ "$prog" = signoff ] && [ ! -f "$HERE/test/gate_level_netlist.v" ]; then continue; fi
      if [ "$prog" = retrace ] && [ ! -f "$HERE/lanes/build/retrace.v" ]; then continue; fi
      (cd "$HERE" && "$PY" -c "from lanes.netlist import load_program; load_program('$prog')") \
        || echo "warning: the $prog program could not be brought up to date here; the mini will refuse it" >&2
    done
    rsync -az --delete --exclude .venv/ --exclude .git --exclude '**/sim_build/' --exclude 'test/tb.fst' \
      --exclude 'lanes/build/run/' --exclude 'lanes/build/remote/' --exclude '__pycache__/' \
      --exclude 'lanes/build/fastgen-*' --exclude 'lanes/build/.fastgen-*' \
      --exclude 'lanes/build/fastiss-*' --exclude 'lanes/build/.fastiss-*' \
      "$HERE/" "$HOST:lanes/tempo/"
    echo synced
    ;;
  run)
    name=$1; shift
    $SSH "cd ~/lanes/tempo && (nohup env ${LANES_FASTASM:+LANES_FASTASM=$LANES_FASTASM} ${LANES_FASTGEN:+LANES_FASTGEN=$LANES_FASTGEN} ${LANES_FASTISS:+LANES_FASTISS=$LANES_FASTISS} ../venv/bin/python -m lanes.run --out ~/lanes/$name --json ~/lanes/$name.json $* > ~/lanes/$name.log 2>&1 < /dev/null &) && echo launched $name"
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
