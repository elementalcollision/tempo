#!/bin/bash
# Run a LibreLane hardening on the second host (M4 Mac mini over Tailscale).
#
#   scripts/remote_harden.sh sync                      # rsync PDK + working tree to the mini
#   scripts/remote_harden.sh run <tag> <config.json>   # launch runs/<tag> there (config with local absolute paths)
#       LIBRELANE_ARGS='--to OpenROAD.GlobalRouting' scripts/remote_harden.sh run smoke runs/sprint5c/config.json
#   scripts/remote_harden.sh status <tag>              # last step + router violation count + exit line
#   scripts/remote_harden.sh fetch <tag>               # pull runs/<tag>/{final,*-stapostpnr,resolved.json} back
#
# The config's absolute paths (this repo, the PDK) are rewritten for the mini.
#
# Settings (environment, or scripts/local.env; see scripts/local.env.example):
#   REMOTE_HOST   user@host of the second host, required (no default)
#   PDK_ROOT      the local PDK (default $HOME/ttsetup/pdk)
#   REMOTE_REPO   this tree on the mini   (default: this tree's path relative to $HOME, under the mini's $HOME)
#   REMOTE_PDK    the PDK on the mini     (default: the local PDK's path relative to $HOME, under the mini's $HOME)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
if [ -f "$HERE/scripts/local.env" ]; then . "$HERE/scripts/local.env"; fi
usage() { echo "usage: $0 sync | run <tag> <config.json> | status <tag> | fetch <tag>"; }
case "${1:-}" in -h|--help|help) usage; exit 0;; "") usage >&2; exit 2;; esac
HOST=${REMOTE_HOST:?set REMOTE_HOST to user@host of the second build host (see scripts/local.env.example)}
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15 $HOST"
LOCAL_REPO=$HERE
LOCAL_PDK=${PDK_ROOT:-$HOME/ttsetup/pdk}
DOCKER='$HOME/.orbstack/bin/docker'
IMAGE=ghcr.io/librelane/librelane:3.1.0.dev3

# A local path as the mini sees it: relative to $HOME here -> relative to the mini's $HOME (one ssh round trip).
remote_paths() {
  REMOTE_HOME=$($SSH 'printf %s "$HOME"')
  : "${REMOTE_HOME:?could not read \$HOME from $HOST}"
  rel() { case $1 in "$HOME"/*) printf %s "${1#"$HOME"/}";; *) basename "$1";; esac; }
  REMOTE_REPO=${REMOTE_REPO:-$REMOTE_HOME/$(rel "$LOCAL_REPO")}
  REMOTE_PDK=${REMOTE_PDK:-$REMOTE_HOME/$(rel "$LOCAL_PDK")}
}

cmd=${1:-}; shift || true
case "$cmd" in
  sync)
    remote_paths
    $SSH "mkdir -p $(dirname "$REMOTE_PDK") $(dirname "$REMOTE_REPO") ~/runs-logs"
    # both ends are openrsync (macOS): keep to plain options
    rsync -a -e "ssh -o BatchMode=yes" "$LOCAL_PDK/" "$HOST:$REMOTE_PDK/"
    rsync -a --exclude 'runs/' --exclude '.venv/' --exclude 'sim_build/' --exclude 'tt_submission/' \
      --exclude '.claude/worktrees/' --exclude '*.fst' --exclude '*.vcd' -e "ssh -o BatchMode=yes" "$LOCAL_REPO/" "$HOST:$REMOTE_REPO/"
    ;;
  run)
    tag=$1; cfg=$2
    remote_paths
    tmp=$(mktemp); sed -e "s#$LOCAL_REPO#$REMOTE_REPO#g" -e "s#$LOCAL_PDK#$REMOTE_PDK#g" "$cfg" > "$tmp"
    $SSH "mkdir -p $REMOTE_REPO/runs/$tag"
    scp -q -o BatchMode=yes "$tmp" "$HOST:$REMOTE_REPO/runs/$tag/config.json"; rm -f "$tmp"
    $SSH "cd $REMOTE_REPO && nohup $DOCKER run --rm --name $tag -v $REMOTE_HOME:$REMOTE_HOME -e PDK_ROOT=$REMOTE_PDK -w $REMOTE_REPO $IMAGE \
      python3 -m librelane --pdk-root $REMOTE_PDK --pdk ihp-sg13cmos5l --manual-pdk --run-tag $tag --force-run-dir runs/$tag ${LIBRELANE_ARGS:-} runs/$tag/config.json \
      > ~/runs-logs/$tag.log 2>&1 < /dev/null & echo \"launched $tag (pid \$!)\""
    ;;
  status)
    tag=$1
    $SSH "grep -E \"Running '\" ~/runs-logs/$tag.log | tail -n 1 | cut -c1-90; grep -E 'Number of violations' ~/runs-logs/$tag.log | tail -n 3 | grep -oE '= [0-9]+' | tr '\n' ' '; echo; grep -E 'ERROR|Flow complete|Errors have' ~/runs-logs/$tag.log | grep -v combinational | tail -n 2; $DOCKER ps --format '{{.Names}} {{.Status}}' | grep -w $tag || echo 'container not running'"
    ;;
  fetch)
    tag=$1
    remote_paths
    mkdir -p "$LOCAL_REPO/runs/$tag"
    for d in final $($SSH "cd $REMOTE_REPO/runs/$tag && ls -d *-openroad-stapostpnr 2>/dev/null"); do
      rsync -a -e "ssh -o BatchMode=yes" "$HOST:$REMOTE_REPO/runs/$tag/$d" "$LOCAL_REPO/runs/$tag/" || true
    done
    scp -q -o BatchMode=yes "$HOST:$REMOTE_REPO/runs/$tag/resolved.json" "$LOCAL_REPO/runs/$tag/" 2>/dev/null || true
    scp -q -o BatchMode=yes "$HOST:~/runs-logs/$tag.log" "$LOCAL_REPO/runs/$tag/remote.log" || true
    ;;
  *) usage >&2; exit 2;;
esac
