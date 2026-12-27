# Tiny Tapeout precheck status (ihp-sg13cmos5l)

Current (2026-12-27): the submission layout is `v0.3-signoff`, whose power
grid (option C of the hedge below) passes the Pin check without a waiver. It
passed all 9 checks of the precheck of its own tag run on 2026-09-21, and it
has since passed the shuttle's `ttihp27a` precheck unchanged, through the
custom GDS action, on 2026-11-11 and on 2026-12-27 (the last dated section).
The first sections below show failures; they are the log, in date order, of
how the layout came to pass, and the two sections after the dated ones ("Why
the two failures happen", "Options") describe the state of 2026-09-17, which
the later sections resolve.

`tt/precheck/precheck.py` (tt-support-tools branch `ihp-sg13cmos5l`, commit
da63c99) run on the sprint-0 GDS on 2026-09-16, with KLayout 0.30.9 from the
LibreLane container (the Mac has only the Python module; a wrapper script
`klayout` that runs the container's binary is enough because every path the
precheck passes is under the home directory).

| Check | Result |
|---|---|
| KLayout pin label overlapping drawing | pass |
| KLayout SG13CMOS5L DRC (foundry deck, whole tile incl. the SRAM and the extended straps / Metal2-3 ring) | **pass** |
| KLayout zero area | pass |
| KLayout Checks | pass |
| Pin check | **fail**: 36 LEF errors, all `Port VGND/VDPWR is too far from bottom/top edge of module` |
| Boundary check | pass |
| Layer check | **fail**: `Invalid layers in GDS: {(25, 0), (16, 0)}` |
| Cell name check | pass |
| Analog pin check | pass |

## 2026-09-16 (evening) — precheck on the submission GDS (sprint-6h)

Re-run on `tt_submission/tt_um_elementalcollision_tempo.gds` built from the
sprint-6h run (the signoff candidate: hold and setup closed at every corner,
routing DRC 0, LVS clean; see `docs/spec/AREA.md`). Same tools and commit as
above; the precheck must be started from `tt/precheck/` (its KLayout scripts
are referenced relative to that directory) with an absolute GDS path (it
walks up from the GDS location to find `info.yaml`).

| Check | Result |
|---|---|
| KLayout pin label overlapping drawing | pass |
| KLayout SG13CMOS5L DRC (foundry deck, whole tile) | **pass** |
| KLayout zero area | pass |
| KLayout Checks | pass |
| Pin check | **fail**, unchanged: 36 LEF errors, `Port VDPWR/VGND is too far from bottom/top edge of module: 60.26 > 10 um` |
| Boundary check | pass |
| Layer check | **fail**, unchanged: `Invalid layers in GDS: {(25, 0), (16, 0)}` |
| Cell name check | pass |
| Analog pin check | pass |

Nothing changed relative to the sprint-0 layout: the ~2,700 additional hold
buffers and the rotated floorplan do not affect any check, and the two
failures remain the SRAM-macro rule questions below, still to be settled
with Tiny Tapeout.

## 2026-09-17 — the CI precheck job on the self-hosted-runner build

The `precheck` job of `gds` workflow run
[35195282199](https://github.com/elementalcollision/tempo/actions/runs/35195282199)
ran Tiny Tapeout's own `tt-gds-action/precheck@ihp-cmos5l` on the artifact
that the `gds` job produced on the self-hosted runner (`docs/RUNNER.md`; that
build is identical to the sprint-6h signoff in every final metric). Same
tt-support-tools branch, Python 3.11.16 on a GitHub-hosted 2-core runner.

| Check | Result |
|---|---|
| KLayout pin label overlapping drawing | pass |
| KLayout SG13CMOS5L DRC (foundry deck, whole tile) | **pass** |
| KLayout zero area | pass |
| KLayout Checks | pass |
| Pin check | **fail**, identical to the local run: 36 LEF errors, `Port VDPWR/VGND is too far from top/bottom edge of module` |
| Boundary check | pass |
| Layer check | **fail**, identical: `Invalid layers in GDS: {(25, 0), (16, 0)}` |
| Cell name check | pass |
| Analog pin check | pass |

The result table is the same as the local run's, line for line. The 36 pin
errors are the same 36: for each of VDPWR and VGND, 14 ports at 573.88 um,
2 at 569.86 um and 2 at 60.26 um from the top or bottom edge, i.e. the
power-strap ports that the macro-interrupted stripes leave in the middle
of the tile (the earlier tables above quote only the 60.26 um case). The
foundry DRC took 2 h 4 min on the hosted runner's two threads against
2 min 39 s locally with 18, which is why that job is the long pole of the
workflow now that hardening itself takes 2 h on the mini.

Consequence for the badges: the `gds` workflow stays red on the precheck
job alone; its `gds` and `gl_test` jobs pass.

## 2026-09-21 — the Layer check is fixed upstream

tt-support-tools commit `cfa06ba` on the `ihp-sg13cmos5l` branch
(2026-09-17 18:16 UTC, PR #187, "fix(precheck): allow SRAM and DigiBnd
layers in SG13CMOS5L precheck") adds `SRAM.drawing` (25/0) and
`DigiBnd.drawing` (16/0) to the valid cmos5l layers in
`precheck/tech_data.py`: exactly the two layers of our Layer-check failure,
and the one-line fix proposed below. It landed after the `v0.2-signoff` tag
run (so every table above predates it) and a day before our message to
Tiny Tapeout went out. The CI precheck action checks out that branch, so
the next tag run's precheck should pass the Layer check for any SRAM
layout; the local `tt/` checkout (da63c99, 2026-03-28) and
`scripts/pod_precheck.sh`, which uses it, still report the old failure
until `tt/` is updated. The Pin check (36 errors) is unaffected; the question
to Tiny Tapeout about it is still unanswered, but it no longer blocks the
submission since option C of the next section, adopted in `v0.3-signoff`,
passes it without a waiver.

## 2026-09-21 — passing the Pin check without a waiver (hedge)

As a hedge against a late or negative answer from Tiny Tapeout, three
waiver-free fixes were researched and prototyped, and the two on the current
(rotated) floorplan were hardened in full with the CI's LibreLane image and
the dens65clk17 settings (local runs). Option C was adopted in commit
42399f0 and tagged `v0.3-signoff` (next section).

What the rule and the chip need (tt-support-tools `ihp-sg13cmos5l`,
`precheck/pin_check.py`, unchanged upstream; tt-multiplexer `ihp-sg13cmos5l`):
the power pins of the project LEF are merged per layer into maximal
rectangles, and each must be Metal4, at least 2.1 um wide, and reach within
10 um of both the bottom and the top tile edge. There is no exemption. The
chip's TopMetal1 rails get TopVia1 only where they cross a LEF power pin
shape, so project metal that is not a pin gets no direct connection.

| | A1: partial stripes un-pinned | C: no stripes over the SRAM |
|---|---|---|
| change | a `pdngen` wrapper in `pdn_cfg.tcl` removes the pin boxes of the 17 partial Metal4 shapes per net; the wires stay (18 full-height pins per net) | stripes only west of the SRAM column plus one full-height pair east of it; the SRAM ring fed through the Metal1 rails (19 full-height pins per net) |
| full TT precheck, current upstream tools | **all 9 checks pass** | **all 9 checks pass** |
| routing DRC / Netgen LVS / IHP antenna deck | 0 / match / 0 | 0 / match / 0 |
| RETRACE LVS (0091088) | 20 passed, 1 skipped | 20 passed, 1 skipped |
| netlist vs dens65clk17 | proven equivalent (3,046/3,046) | proven equivalent (3,046/3,046); gate-level 6/6 + 11/11 |
| slack at 20 ns: setup fast/typ/slow | +11.12 / +8.65 / +3.78 | +11.32 / +8.85 / +3.59 |
| hold fast/typ/slow | +0.21 / +0.45 / +0.86 | +0.21 / +0.50 / +0.96 |
| SRAM supply droop, worst-case SRAM power (3.64 mW) | 24.5 mV (bar 25) | **6.9 mV** (dens65clk17: 10.0) |
| worst Metal1 rail, % of the DC limit | 76 % (bar 80) | **19 %** |
| other | half-stripes get no direct TopMetal1 feed | 25 slow-corner max-slew warnings (17 before), 0.2 ns less slow-corner setup |

IR/EM model: static PSM with sources at the chip's TopMetal1 rail crossings
over the LEF power pins, the SRAM at 61.88 pJ per access every cycle; STA does
not include IR drop. **C is the better fix**: every power shape is a real pin,
and its power delivery beats the dens65clk17 layout's; A1 keeps the layout but
sits at the edge of the IR/EM bar. A third option, continuous stripes through
an unrotated SRAM (the method of other cmos5l SRAM projects), was prototyped
to the Pin check only and kept in reserve: it gives up the rotated floorplan
and needs a custom LibreLane plugin and a waived overlap check. Normalised
GDS hashes of the local builds: A1 1506166cef6e0e67, C da2f004d33660ca0; a CI
build of the same configuration is expected to match (the `v0.3-signoff` tag
run did, next section).

## 2026-09-21 — the CI precheck on `v0.3-signoff`

Option C was adopted in commit 42399f0 (`src/pdn_cfg.tcl`, with the
dens65clk17 settings in `src/config.json`) and tagged `v0.3-signoff`; the
signoff numbers are in `docs/spec/AREA.md`, "Adopted: v0.3-signoff". The tag
run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696)
built the local option-C layout exactly: normalised GDS hash
da2f004d33660ca0 on both, the submission's `.v` and `.lef` byte-identical to
the local nl.v and LEF, all 207 shared final metrics equal. The local 9-of-9
result above therefore applies to the submission GDS. Its `precheck` job
(Tiny Tapeout's `tt-gds-action/precheck@ihp-cmos5l` on the `ihp-sg13cmos5l`
branch, which carries the Layer-check fix `cfa06ba`) passed, the whole workflow with
it, for the first time:

| Check | Result |
|---|---|
| KLayout pin label overlapping drawing | pass |
| KLayout SG13CMOS5L DRC | pass (2 h 9 min on the hosted runner) |
| KLayout zero area | pass |
| KLayout Checks | pass |
| Pin check | pass |
| Boundary check | pass |
| Layer check | pass |
| Cell name check | pass |
| Analog pin check | pass |

## 2026-11-11 and 2026-12-27 — the shuttle's precheck (`ttihp27a`) on the same layout

The shuttle for this competition uses `TinyTapeout/tt-gds-action@ttihp27a`, a
later line of the action than the `ihp-cmos5l` branch the layout was built
with, and its precheck installs a newer IHP-Open-PDK. The layout was not built
again. The `gds` workflow unpacks the files in `gds/`, checks their sums,
packages them with `custom_gds@ttihp27a` and runs `precheck@ttihp27a`, the six
system tests on the gate-level netlist and the RETRACE LVS, all on
GitHub-hosted runners (`gds/README.md`, `docs/RUNNER.md`).

| Run | Date | Commit | Result |
|---|---|---|---|
| [42928291278](https://github.com/elementalcollision/tempo/actions/runs/42928291278) | 2026-11-11 | a trial branch | packaging and precheck pass |
| [42949214523](https://github.com/elementalcollision/tempo/actions/runs/42949214523) | 2026-11-11 | `02c49ed`, a branch | sums, packaging, precheck, gate-level 6 of 6 and RETRACE LVS (62,262 of 62,262 placements) pass; `viewer` skipped on a branch by design |
| [42974372964](https://github.com/elementalcollision/tempo/actions/runs/42974372964) | 2026-11-11 | `8fe84fb`, `main` | every job passes, `viewer` included |
| [52095052752](https://github.com/elementalcollision/tempo/actions/runs/52095052752) | 2026-12-27 | `fd12bdc`, `main` | every job passes: `gds` 22 min 50 s, `precheck` 10 min 21 s, `gl_test` 7 min 11 s, `lvs` 3 min 35 s, `viewer` 24 s |

The run of 2026-12-27 was a trial after the action had gained six commits
(it ran at `cb8b422`, 2026-12-23) and its precheck had moved to IHP-Open-PDK
`e73adb40`; the layout was hardened at `2bbec755`. The precheck's log ends
"Precheck passed for tt_submission/tt_um_elementalcollision_tempo.gds". The
run on the submitted commit is not in this table: this page is part of that
commit. It is named in the submission and in the commit's Release.

## Why the two failures happen, and what they mean

1. **Layer check.** GDS 16/0 is `DigiBnd.drawing` and 25/0 is `SRAM.drawing`,
   two foundry marker layers that live inside the IHP SRAM macro's own cells
   (`RM_IHPSG13_1P_BITKIT_*`, `RSC_IHPSG13_*`). They are not manufacturing
   layers. On the sg13g2 branches of tt-support-tools (`ttihp25b`,
   `ttihp0p3`) the valid-layer list explicitly includes `DigiBnd.drawing`,
   `DigiBnd.drawing0` and `SRAM.drawing`; the `ihp-sg13cmos5l` list does
   not (yet). Proposed resolution: a one-line addition to
   `precheck/tech_data.py` upstream (the markers should not be stripped from
   the GDS, the foundry uses them).
2. **Pin check.** Every VDPWR/VGND port rectangle must lie within 10 um of
   both the top and the bottom tile edge, i.e. each Metal4 power stripe must
   span the full tile height. On CMOS5L the tile stripes are on Metal4 and
   the SRAM occupies Metal1-Metal4, so the stripes that cross the macro's
   x-range have to be cut around it; each of the resulting half-stripes
   fails on one end (16 stripes x 2 ends + the ring-connected ones = 36).
   The fabricated sg13g2 SRAM example Jane Street links
   (`tt_um_urish_sram_test`, TTIHP0.2) did not have this problem because
   that shuttle's tile power was above the macro's metals. Both CMOS5L
   SRAM reference projects (`urish/ttihp-sram-test`,
   `Liamolucko/ttihp0p4-sram-test`, from which our PDN approach derives)
   show a failing `gds` workflow on GitHub for this reason alone (the hardening
   and gate-level jobs pass; see the 2026-09-17 section).

## Options (to be settled with Tiny Tapeout before the January deadline)

*(Written before the hedge. Superseded on 2026-09-21: the Layer check is
fixed upstream, and `v0.3-signoff` passes the Pin check with option C of the
hedge, a working variant of "Drop the stripes that would cross the macro"
below. Kept as the record.)*

* **Ask TT** (Discord / asic-competition@janestreet.com) whether the pin
  check will accept macro-interrupted stripes on CMOS5L (each half-stripe
  still reaches one tile edge and is crossed by TT's TopMetal1 rails), and
  to add the SRAM marker layers to the CMOS5L valid-layer list. This is the
  right fix: the rule was written for tiles without hard macros.
* **Continuous stripes through the macro (N orientation only).** With the
  macro unrotated its Metal4 VDD!/VSS! straps are vertical on an 11.24 um
  pair pitch; a tile stripe pair placed exactly on a strap pair of the same
  nets merges with it instead of shorting, so with `FP_PDN_VPITCH` = 44.96
  um (4 strap pairs) and a matching `FP_PDN_VOFFSET` every stripe crossing
  the macro can be continuous. Costs: departs from the template's "do not
  change" PDN settings, and gives up the rotated floorplan that removed the
  routing funnel (global-route overflow 47 vs 1161); a top-of-tile placement
  in N orientation (pins facing the logic below, no strip above the macro)
  is the fallback floorplan to evaluate in that case.
* **Drop the stripes that would cross the macro** (large vertical PDN halo)
  so no half-stripes exist; cells above/below the macro are then fed by the
  Metal1 rails from the neighbouring stripes. Tried as an experiment
  (`PDN_VERTICAL_HALO` 400, rows cleared 150 um above/below the macro):
  pdngen stops with `PDN-0179 Unable to repair all channels`, because the
  short row remnants east of the macro keep rails that no stripe reaches.
  It would need the rows east of the macro removed as well (horizontal halo
  to the tile edge on that side) and an IR-drop check; parked until TT
  answers on the rule.

Everything else the precheck verifies (foundry DRC, boundary, layers other
than the two markers, pin geometry of the 43 I/O ports) passes on the
sprint-0 layout.
