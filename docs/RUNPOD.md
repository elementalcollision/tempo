# Flow exploration on RunPod CPU pods

*(2026-09-18. Recipe validated end to end on the first trial pod (cpu5c,
8 vCPU, 16 GB, AMD EPYC 4564P, Iceland, $0.28/h): bootstrap in minutes,
the `base` control flow complete in 2 h 27 min with 0 routing violations,
$0.83 in total. Its final metrics were lost to a fetch bug (below), so the
bit-for-bit comparison with sprint-6h was still owed by the first batch; that
batch's `base` control paid it, 215 of 217 metrics identical, "First batch"
below.)*

## Why

Nothing in the hardening flow uses a GPU (Yosys, OpenROAD, KLayout), but the
flow is embarrassingly parallel across *variants*: a design-space exploration
of the LibreLane knobs (hold and setup margins, placement density, synthesis
strategy, clock target) is a dozen two-hour runs that a many-core pod does in
one afternoon. RunPod's CPU pods (compute-optimised `cpu5c`/`cpu3c`, 2 to 32
vCPU, 2 GB RAM per vCPU, 10 to 15 GB disk per vCPU) are the cheap way to do
that: the console showed 32 vCPU / 64 GB at $1.12/h (the API lists $0.07 per
vCPU-hour as the "secure" price, the upper bound). One flow at 4 OpenROAD
threads takes about 2 h on the M4 mini; 8 in parallel on 32 vCPU makes a
batch of ten variants about $5, x86 speed measured on the trial and the first
batch (2 h 27 min on the trial pod, about 2 h 15 min per flow on cpu5c).

## Recipe (`scripts/runpod_flow.sh`)

1. `scripts/flow_variants.py` writes `src/variant-<name>.json`: the merged
   TT config (`src/config_merged.json`, from `tt_tool.py --create-user-config
   --ihp`) with a few knobs overridden; `base` is the control and must
   reproduce the current signoff's final metrics bit for bit on the new
   machine. That was sprint-6h for the two batches below; since the adoption
   of `v0.3-signoff` (2026-09-21) a regenerated `config_merged.json` carries
   its settings (65 % density, 17 ns) and points at its `src/pdn_cfg.tcl`
   (option C, `docs/PRECHECK.md`), so `base` should reproduce `v0.3-signoff`
   (not yet run on a pod). Regenerate `config_merged.json` and the
   `variant-*.json` files after every change to `src/config.json` or
   `src/pdn_cfg.tcl` (stale ones mix old settings with the current power
   grid); to rerun the sprint-6h control, restore both files from the tag
   first (`git checkout v0.2-signoff -- src/config.json src/pdn_cfg.tcl`;
   nothing else in `src/` changed between that tag and the adoption),
   regenerate `config_merged.json`, run the control, then
   `git checkout HEAD -- src/config.json src/pdn_cfg.tcl` and regenerate
   again, so the old files never get committed.
2. `plan` prints the pod spec and cost; `RUNPOD_YES=1 ... create` makes the
   pod through the REST API (`POST /v1/pods`, `computeType: CPU`,
   `cpuFlavorIds`, `vcpuCount`), from RunPod's `runpod/base` CPU image, which
   runs sshd with the account's SSH key. LibreLane's own Docker image has no
   sshd and RunPod pods cannot run Docker inside, so the tools are installed
   at bootstrap instead.
3. `bootstrap` installs nix, then LibreLane from its flake at the pinned
   version, then the cmos5l PDK exactly as the Tiny Tapeout action's
   `install_sg13cmos5l.sh` does (IHP-Open-PDK at the pinned revision,
   `--manual-pdk`). The binary cache matters: it is FOSSi Foundation's
   `nix-cache.fossi-foundation.org` (the one LibreLane's CI pushes to); with
   the old OpenLane cachix address nix started compiling KLayout, Yosys,
   Magic, OpenSTA and netgen from source. With the right cache only the
   librelane Python package is built locally and the bootstrap takes a few
   minutes.
4. `sync` rsyncs this tree, `run` starts one `librelane` per variant in the
   background (4 threads each), `status` shows progress, `fetch` brings back
   `final/` and `reports/` per variant, `delete` stops billing.

## Running a batch

`scripts/runpod_flow.sh batch <pod> <n> v1 v2 ...` starts `scripts/pod_batch.sh`
on the pod: a scheduler that keeps `n` flows running until every variant has
run, so the batch does not depend on the launching session. Per variant it
leaves `runs/<v>/`, `runs/<v>.log` and `runs/<v>.time` (start, end, exit
code), and `runs/BATCH_DONE` at the end; `touch runs/SKIP_<v>` on the pod
hands a pending variant to another pod. With a `/workspace` volume the pod
can stop itself `GRACE_H` hours after the last flow (results survive a stop);
without one (`GRACE_H=never`, the default of `batch`) it runs until deleted,
so fetch first and delete after checking that `final/metrics.json` arrived.

Supply (2026-09-18 evening): RunPod's console API answered `SUPPLY_CONSTRAINT`
for every 32- and 16-vCPU shape in every flavour and datacenter, and a single
8-vCPU pod (cpu3c, EPYC 9754, $0.24/h) was all that could be had, so the
first batch runs two flows at a time on that pod in priority order. The
console's GraphQL mutation `deployCpuPod(input: {instanceId: "cpu3c-8-16",
...})` is the reliable way to create a CPU pod of a given size; the REST
`POST /v1/pods` reports the same shortage as a plain 500.

## First batch (2026-09-18/19): results

Four 8-vCPU pods (one cpu5c, three cpu3c: all that supply allowed), two flows
each, ten variants in about seven hours for roughly $6.50. The x86 `base`
control equals the local arm64 signoff run in 215 of 217 metrics, so the flow
is deterministic across architectures. Winners: placement density 65 % and
an 18 ns clock target, both closing everything with more margin than
sprint-6h; losers: lower hold margins (fragile), higher hold margins (past
the routability cliff), and both alternative synthesis strategies. Table and
conclusions: `docs/spec/AREA.md`, "Flow exploration on RunPod". Prefer cpu5c
pods: about 2 h 15 min per flow against about 5 h on the loaded cpu3c hosts.

## Second batch (2026-09-19): results

All eight flows on one 32-vCPU cpu5c pod in about 3 h 50 min including the
validation, $4.27. Six variants close; `dens65clk17` (65 % density, 17 ns
clock target) is the best: at the real 20 ns clock +3.80 ns setup at the slow
corner and +0.21 ns hold at the fast corner, against +0.95 / +0.16 for
sprint-6h. Its whole validation ran on the pod too: gate-level system and
firmware tests (`scripts/pod_gl_test.sh`: Icarus from nix, Python 3.12 from
uv, because the base image is Ubuntu 20.04), the re-timing at 20 ns
(`scripts/pod_sta.sh`: `--with-initial-state <rcx>/state_out.json --only
OpenROAD.STAPostPNR`), and the Tiny Tapeout precheck
(`scripts/pod_precheck.sh`: KLayout and Magic from nix), which gives the same
table as sprint-6h. Table and conclusions: `docs/spec/AREA.md`.

## Second batch (2026-09-19): plan

Around the first batch's two winners: `dens65clk18`, `dens65clk19`,
`dens65clk17`, `dens55clk18`, `clk17`, and densities 62, 67 and 70 %, all
eight at once on one 32-vCPU cpu5c pod ($1.12/h; `create-gql cpu5c-32-64`
found capacity this time). The variants that close are then put through the
gate-level system and firmware tests on the pod as well
(`scripts/pod_gl_test.sh`: the TT gl_test job, one copy of the tree per
variant), so the validation of a candidate no longer loads a local machine.

## Variants (first batch)

| name | knobs |
|---|---|
| base | sprint-6h as is (control; since 2026-09-21 `v0.3-signoff`, see the recipe) |
| hold35 / hold25 | hold margins 0.35/0.30 and 0.25/0.20 (6h has 0.30/0.25; 6i's 0.40/0.35 did not route) |
| dens55 / dens65 | placement density 55 / 65 % (6h: 60 %) |
| area2 / delay1 | `SYNTH_STRATEGY` AREA 2 / DELAY 1 |
| clk18 | 18 ns clock target for more margin at 20 ns |
| setup40 | setup margins 0.3 / 0.4 |
| dens55hold25 | the two relaxations together |

Compare `final/metrics.json` across variants: routing DRC and antenna counts,
setup and hold slack per corner, utilisation, cell area, hold-buffer count,
runtime. A variant only counts if the gate-level test job passes on its
netlist.

## Open points for the trial

Settled on the trial: the SSH endpoint comes from `runpodctl ssh info`
(the pod JSON carries raw newlines in the injected keys), `runpod/base`
installs the account's keys on a CPU pod, the cache serves the pinned
version, and one 4-thread flow takes 2 h 27 min on the EPYC pod (the M4
mini: about 2 h; the mini VM: about 3 h 45 min). Lesson recorded in the
script: the first `fetch` used rsync filter rules anchored at the transfer
root and copied nothing, and the pod was deleted before checking, so the
`base` metrics went with it; `fetch` now copies explicit per-run paths and
says when no `final/metrics.json` came back, and a pod is only deleted
after that check. Whether the x86 OpenROAD build reproduces the arm64 metrics
bit for bit was open on the trial; the `base` variant of the first batch
settled it: 215 of 217 metrics identical ("First batch" above).
