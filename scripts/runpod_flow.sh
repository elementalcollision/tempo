#!/bin/bash
# Run LibreLane flow variants on a RunPod CPU pod (docs/RUNPOD.md).
#
#   scripts/runpod_flow.sh plan [vcpu] [flavor]      # what would be created and the hourly cost
#   RUNPOD_YES=1 scripts/runpod_flow.sh create [vcpu] [flavor]   # create the pod (billable!), prints its id
#   RUNPOD_YES=1 scripts/runpod_flow.sh create-gql <flavor>-<vcpu>-<ram> [name]   # same through the console API (reliable for sizes)
#   scripts/runpod_flow.sh info <pod-id>             # pod state, ssh endpoint
#   scripts/runpod_flow.sh bootstrap <pod-id>        # nix + LibreLane + the cmos5l PDK on the pod (~10-15 min)
#   scripts/runpod_flow.sh sync <pod-id>             # this tree -> /workspace/tempo (excluding runs/)
#   scripts/runpod_flow.sh run <pod-id> v1 v2 ...    # start the variants (src/variant-<v>.json) in parallel
#   scripts/runpod_flow.sh batch <pod-id> <n> v1 ...  # on-pod scheduler: n flows at a time until all have run
#   scripts/runpod_flow.sh status <pod-id>           # what each variant is doing
#   scripts/runpod_flow.sh fetch <pod-id>            # bring back runs/variants-<pod>/<v>/{final,reports}
#   scripts/runpod_flow.sh delete <pod-id>           # stop billing
#
# Pod: RunPod "runpod/base" CPU image (has sshd and the account's SSH key),
# LibreLane installed with nix at bootstrap (binary cache, no build), the PDK
# fetched exactly as the Tiny Tapeout action does (install_sg13cmos5l.sh).
# The API key comes from ~/.runpod/config.toml (runpodctl's). Untested until
# the first trial pod: expect to adjust the JSON field names in `info`.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
API=https://rest.runpod.io/v1
IMAGE=${RUNPOD_IMAGE:-runpod/base:0.6.2-cpu}
LIBRELANE_REV=${LIBRELANE_REV:-3.1.0.dev3}
IHP_PDK_REV=2bbec755dc67ca3db0261c3d6163e15735d66710   # IHP-Open-PDK dev, 2026-09-08 (tt-gds-action@ihp-cmos5l)
key() { python3 -c "import tomllib,os; print(tomllib.load(open(os.path.expanduser('~/.runpod/config.toml'),'rb'))['apikey'])"; }
api() { curl -s -H "Authorization: Bearer $(key)" -H "Content-Type: application/json" "$@"; }
# $/vCPU-hour: the API's "secure" list price per flavor; the console showed 32 vCPU / 64 GB at $1.12/h
# (= $0.035/vCPU-h) on 2026-09-18, so RUNPOD_PRICE_PER_VCPU overrides the table.
price() { if [ -n "${RUNPOD_PRICE_PER_VCPU:-}" ]; then echo "$RUNPOD_PRICE_PER_VCPU"; return; fi; case "$1" in cpu3c) echo 0.06;; cpu3g) echo 0.08;; cpu5c) echo 0.07;; cpu5g) echo 0.092;; *) echo "?";; esac; }
cmd=${1:-}; shift || true
case "$cmd" in
  plan)
    vcpu=${1:-32}; flavor=${2:-cpu5c}
    echo "pod: $flavor, $vcpu vCPU, $((vcpu*2)) GB RAM (compute-optimised: 2 GB/vCPU), 40 GB container disk + ${RUNPOD_VOLUME_GB:-120} GB volume at /workspace, image $IMAGE"
    echo "cost: \$$(price $flavor)/vCPU-h -> \$$(python3 -c "print(round($vcpu*$(price $flavor),2))")/h; a 4-thread flow takes ~2 h on an M4, so $((vcpu/4)) flows in parallel"
    echo "balance: $(runpodctl user -o json 2>/dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("clientBalance"))')"
    ;;
  create)
    vcpu=${1:-32}; flavor=${2:-cpu5c}
    [ "${RUNPOD_YES:-}" = "1" ] || { echo "refusing: set RUNPOD_YES=1 to create a billable pod"; exit 2; }
    api -X POST "$API/pods" -d "{\"name\":\"tempo-flow\",\"computeType\":\"CPU\",\"cpuFlavorIds\":[\"$flavor\"],\"vcpuCount\":$vcpu,\"cloudType\":\"SECURE\",\"imageName\":\"$IMAGE\",\"containerDiskInGb\":40,\"volumeInGb\":${RUNPOD_VOLUME_GB:-120},\"ports\":[\"22/tcp\"],\"env\":{\"PDK_ROOT\":\"/workspace/pdk\"}}" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps(d, indent=1)[:1500])'
    ;;
  create-gql)
    # scripts/runpod_flow.sh create-gql <instanceId> [name]: the console's GraphQL mutation, the reliable way to get
    # a CPU pod of a given size (instanceId = <flavor>-<vcpu>-<ramGB>, e.g. cpu5c-32-64). Prints the pod id or the error code.
    inst=$1; name=${2:-tempo-flow}
    [ "${RUNPOD_YES:-}" = "1" ] || { echo "refusing: set RUNPOD_YES=1 to create a billable pod"; exit 2; }
    q=$(python3 -c "
import json
m = 'mutation { deployCpuPod(input: { name: \"$name\", imageName: \"$IMAGE\", cloudType: SECURE, startSsh: true, containerDiskInGb: ${RUNPOD_DISK_GB:-80}, ports: \"22/tcp\", dockerArgs: \"\", instanceId: \"$inst\", env: [{key: \"PDK_ROOT\", value: \"/workspace/pdk\"}] }) { id machineId costPerHr } }'
print(json.dumps({'query': m}))")
    curl -s -m 40 -H "Content-Type: application/json" -H "Authorization: Bearer $(key)" https://api.runpod.io/graphql -d "$q" | python3 -c '
import sys, json
d = json.loads(sys.stdin.read(), strict=False)
pod = (d.get("data") or {}).get("deployCpuPod")
print(json.dumps(pod) if pod else "ERROR " + str(((d.get("errors") or [{}])[0].get("extensions") or {}).get("code")) + ": " + str((d.get("errors") or [{}])[0].get("message"))[:100])'
    ;;
  info)
    runpodctl pod get "$1" -o json
    ;;
  ssh-endpoint)
    # "user@ip -p port -i key" from runpodctl's ssh info (empty until the pod has its public port)
    runpodctl ssh info "$1" -o json 2>/dev/null | python3 -c '
import sys, json
d = json.loads(sys.stdin.read(), strict=False)
ip, port, key = d.get("ip"), d.get("port"), (d.get("ssh_key") or {}).get("path", "~/.runpod/ssh/RunPod-Key-Go")
print(f"root@{ip} -p {port} -i {key}" if ip and port else "no ssh endpoint yet")'
    ;;
  bootstrap)
    ep=$($0 ssh-endpoint "$1"); set -- $ep
    ssh -o StrictHostKeyChecking=accept-new "$1" "$2" "$3" "$4" "$5" bash -s <<EOS
set -e
export PDK_ROOT=/workspace/pdk
if ! command -v nix >/dev/null; then curl -sSf -L https://install.determinate.systems/nix | sh -s -- install linux --no-confirm --init none; fi
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh 2>/dev/null || true
# LibreLane's binary cache (from its CI workflow); without it nix builds KLayout, Yosys, Magic... from source for hours
grep -q fossi-foundation /etc/nix/nix.conf 2>/dev/null || { echo "extra-substituters = https://nix-cache.fossi-foundation.org" >> /etc/nix/nix.conf; echo "extra-trusted-public-keys = nix-cache.fossi-foundation.org:3+K59iFwXqKsL7BNu6Guy0v+uTlwsxYQxjspXzqLYQs=" >> /etc/nix/nix.conf; pkill -HUP nix-daemon || true; }
nix profile install "github:librelane/librelane/$LIBRELANE_REV" --extra-substituters https://nix-cache.fossi-foundation.org --extra-trusted-public-keys "nix-cache.fossi-foundation.org:3+K59iFwXqKsL7BNu6Guy0v+uTlwsxYQxjspXzqLYQs="
mkdir -p \$PDK_ROOT && cd \$PDK_ROOT && git init -q && git fetch -q --depth 1 https://github.com/IHP-GmbH/IHP-Open-PDK.git $IHP_PDK_REV && git checkout -q FETCH_HEAD && echo "IHP-Open-PDK $IHP_PDK_REV" > ihp-sg13cmos5l/SOURCES
librelane --version && echo BOOTSTRAP OK
EOS
    ;;
  sync)
    ep=$($0 ssh-endpoint "$1"); set -- $ep
    rsync -az --delete --exclude runs/ --exclude .venv/ --exclude "**/sim_build/" --exclude tt_submission/ --exclude .git/ -e "ssh $2 $3 $4 $5" "$ROOT/" "$1:/workspace/tempo/"
    ;;
  run)
    pod=$1; shift
    ep=$($0 ssh-endpoint "$pod"); set -- "$ep" "$@"; e=$1; shift; set -- $e "$@"; host=$1; p1=$2; p2=$3; i1=$4; i2=$5; shift 5
    for v in "$@"; do
      ssh "$host" "$p1" "$p2" "$i1" "$i2" ". /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh; cd /workspace/tempo && mkdir -p runs/$v && (nohup env PDK_ROOT=/workspace/pdk librelane --pdk ihp-sg13cmos5l --manual-pdk --pdk-root /workspace/pdk --run-tag $v --force-run-dir runs/$v src/variant-$v.json > runs/$v.log 2>&1 &) && echo started $v"
    done
    ;;
  batch)
    # scripts/runpod_flow.sh batch <pod-id> <maxpar> v1 v2 ...: the on-pod scheduler (scripts/pod_batch.sh)
    pod=$1; maxpar=$2; shift 2
    ep=$($0 ssh-endpoint "$pod"); set -- "$ep" "$@"; e=$1; shift; set -- $e "$@"; host=$1; p1=$2; p2=$3; i1=$4; i2=$5; shift 5
    ssh "$host" "$p1" "$p2" "$i1" "$i2" "cd /workspace/tempo && mkdir -p runs && (nohup env GRACE_H=${GRACE_H:-never} bash scripts/pod_batch.sh $maxpar $* > runs/batch.log 2>&1 &) && sleep 2 && cat runs/batch.log"
    ;;
  status)
    ep=$($0 ssh-endpoint "$1"); set -- $ep
    ssh "$1" "$2" "$3" "$4" "$5" 'cd /workspace/tempo && for l in runs/*.log; do echo "== $l: $(grep -cE "^\[INFO\]|Starting step" $l) lines, last: $(tail -1 $l | cut -c1-120)"; done; ls runs/*/final/metrics.json 2>/dev/null'
    ;;
  fetch)
    pod=$1; ep=$($0 ssh-endpoint "$1"); set -- $ep
    # explicit paths per run: rsync's "final/***" is anchored to the transfer root and misses runs/<v>/final
    mkdir -p "$ROOT/runs/variants-$pod"
    for v in $(ssh "$1" "$2" "$3" "$4" "$5" 'ls -d /workspace/tempo/runs/*/ | xargs -n1 basename'); do
      mkdir -p "$ROOT/runs/variants-$pod/$v"
      for d in final reports; do rsync -az -e "ssh $2 $3 $4 $5" "$1:/workspace/tempo/runs/$v/$d/" "$ROOT/runs/variants-$pod/$v/$d/" 2>/dev/null || true; done
      rsync -az -e "ssh $2 $3 $4 $5" "$1:/workspace/tempo/runs/$v.log" "$ROOT/runs/variants-$pod/$v.log" 2>/dev/null || true
      rsync -az -e "ssh $2 $3 $4 $5" "$1:/workspace/tempo/runs/$v.gl" "$ROOT/runs/variants-$pod/$v.gl" 2>/dev/null || true   # gate-level verdicts (pod_gl_test.sh)
    done
    ls "$ROOT"/runs/variants-$pod/*/final/metrics.json 2>/dev/null || echo "no final/metrics.json fetched: do not delete the pod yet"
    ;;
  delete)
    api -X DELETE "$API/pods/$1" | head -c 300; echo
    ;;
  *) sed -n 2,14p "$0"; exit 2;;
esac
