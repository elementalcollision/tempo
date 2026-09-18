# Flow exploration on RunPod CPU pods

*(2026-09-18. Recipe validated end to end on the first trial pod (cpu5c,
8 vCPU, 16 GB, AMD EPYC 4564P, Iceland, $0.28/h): bootstrap in minutes,
the `base` control flow complete in 2 h 27 min with 0 routing violations,
$0.83 in total. Its final metrics were lost to a fetch bug (below), so the
bit-for-bit comparison with sprint-6h is still owed by the first batch.)*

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
batch of ten variants about $5, x86 speed still to be measured.

## Recipe (`scripts/runpod_flow.sh`)

1. `scripts/flow_variants.py` writes `src/variant-<name>.json`: the merged
   TT config (`src/config_merged.json`, from `tt_tool.py --create-user-config
   --ihp`) with a few knobs overridden; `base` is the control and must
   reproduce sprint-6h's final metrics bit for bit on the new machine.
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

## Variants (first batch)

| name | knobs |
|---|---|
| base | sprint-6h as is (control) |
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
after that check. Still open: whether the x86 OpenROAD build reproduces the
arm64 metrics bit for bit (the `base` variant of the first batch).
