# Draft message to Tiny Tapeout — cmos5l precheck and the IHP SRAM macro

> **Record.** A message sent to Tiny Tapeout on 2026-09-18 about two precheck failures. Both are resolved and nothing here is an open request: the submitted layout passes the precheck ([`PRECHECK.md`](PRECHECK.md)).

*(Drafted 2026-09-17; emailed to Tiny Tapeout on 2026-09-18. Point 1 was already fixed upstream on 2026-09-17 by tt-support-tools commit `cfa06ba` (PR #187), which adds both layers to the cmos5l list (`docs/PRECHECK.md`); point 2 was the open one. It stopped blocking the submission on 2026-09-21: option C of `docs/PRECHECK.md`, adopted in `v0.3-signoff`, passes the Pin check without a waiver. No answer is recorded in this repository.)*

**Subject: ihp-sg13cmos5l precheck: two rules vs. the IHP SRAM macro (tt_um_elementalcollision_tempo)**

Hi TT team,

We are hardening a 6x4-tile cmos5l design that uses the IHP 1024x32 SRAM
macro (`RM_IHPSG13_1P_1024x32_c2_bm_bist`) and get two precheck failures on
the `ihp-sg13cmos5l` branch of tt-support-tools that look like rule or list
issues rather than layout problems. Everything else passes: the foundry
KLayout DRC on the whole tile, boundary, zero-area, the pin geometry of all
43 I/O ports, and LVS in the flow.

**1. Layer check: `Invalid layers in GDS: {(25, 0), (16, 0)}`.**
These are the foundry marker layers `SRAM.drawing` (25/0) and
`DigiBnd.drawing` (16/0) inside the macro's own cells
(`RM_IHPSG13_1P_BITKIT_*`, `RSC_IHPSG13_*`), not manufacturing layers. The
sg13g2 branches (`ttihp25b`, `ttihp0p3`) list `DigiBnd.drawing`,
`DigiBnd.drawing0` and `SRAM.drawing` as valid in `precheck/tech_data.py`;
the cmos5l list does not yet. Could they be added? Happy to send the PR.

**2. Pin check: 36 errors, all `Port VDPWR/VGND is too far from top/bottom
edge of module` (573.88, 569.86 and 60.26 um > 10 um).**
On cmos5l the tile's power stripes are on Metal4, which the SRAM also
occupies, so the stripes that cross the macro's x-range have to be cut
around it; each resulting half-stripe reaches only one tile edge, and the
rule wants both (16 stripes x 2 ends, plus the ring-connected ones). Every
half-stripe is still crossed by and connected to the TopMetal1 rails. The
two public cmos5l SRAM projects (`urish/ttihp-sram-test`,
`Liamolucko/ttihp0p4-sram-test`) fail this check the same way.

Question: is a macro-interrupted stripe acceptable on cmos5l when each half
reaches one tile edge and the TopMetal1 rails, or do you require continuous
stripes? If continuous, our fallback is the macro unrotated with the tile
stripe pairs placed exactly on its own Metal4 VDD!/VSS! straps (11.24 um
pair pitch, so `FP_PDN_VPITCH` = 44.96 um and a matching offset) so they
merge instead of short. That departs from the template's "do not change"
PDN settings and costs us the rotated floorplan, so we would rather ask
before doing it.

The precheck reports, the GDS and the analysis are in our repo
(`docs/PRECHECK.md`; private until submission, happy to share them
directly).

Thanks,
Dave (elementalcollision)
