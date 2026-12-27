# The signed-off layout

These are the layout files of `v0.3-signoff` (`42399f0`, 2026-09-21), exactly as
the hardening job of GDS workflow run
[35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696)
produced them; the GDS, the netlist and the DEF are gzip-compressed
(`gzip -9n`), the LEF is not. They are here so that the `gds`
workflow can package and check the layout on GitHub-hosted runners without
hardening it again: hardening TEMPO takes about two hours on a 12-core machine;
on GitHub's 2-core hosted runner it was cancelled at the six-hour limit (run
35144218577, 2026-09-16; `docs/spec/AREA.md`, `docs/RUNNER.md`). The competition FAQ names this route for such designs:
run the flow locally and submit through Tiny Tapeout's custom GDS action.

| File | What it is | Unpacked size |
|---|---|---|
| `tt_um_elementalcollision_tempo.gds.gz` | the layout (`runs/wokwi/final/gds/`) | 31,176,280 bytes |
| `tt_um_elementalcollision_tempo.lef` | the abstract (`tt_submission/`) | 15,675 bytes |
| `tt_um_elementalcollision_tempo.v.gz` | the final gate-level netlist (`runs/wokwi/final/nl/*.nl.v`; byte-identical to the `.v` of `tt_submission/`) | 4,710,362 bytes |
| `tt_um_elementalcollision_tempo.def.gz` | the routed DEF (`runs/wokwi/final/def/`), which the second LVS (RETRACE, the owner's own extractor) reads | 35,129,455 bytes |
| `SHA256SUMS` | sha256 of each file after unpacking | |
| `unpack.sh` | unpacks to `runs/wokwi/final/` and checks the sums | |

Where they come from: the GDS, LEF and netlist are in
`v0.3-signoff_tt_submission.zip` and the GDS, DEF and netlist in
`v0.3-signoff_GDS_logs.zip`, both attached to the
[`v0.3-signoff`](https://github.com/elementalcollision/tempo/releases/tag/v0.3-signoff)
pre-release with their own `SHA256SUMS.txt`. The GDS is byte-identical in the
two zips (checked 2026-11-11).

They were built from `src/`, `macro/` and `info.yaml` at `42399f0`, and
`git diff v0.3-signoff HEAD -- src info.yaml` is empty; in `macro/` only the
README has changed since. To harden again, see the README Quick start
(`./tt/tt_tool.py --harden --ihp`) and `docs/RUNNER.md`.

What the `gds` workflow does with them (`.github/workflows/gds.yaml`): unpack
and check the sums; package with `tt-gds-action/custom_gds@ttihp27a`; run the
shuttle's precheck (`precheck@ttihp27a`); run the system tests on the netlist
(gate level); run the second LVS (RETRACE, the owner's own extractor; `lvs.yaml`) on the GDS, DEF and
netlist; publish the layout viewer.
