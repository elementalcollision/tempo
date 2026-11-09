# Competition checklist

Current as of 2026-11-10 (the documentation refresh and the Dagger harness merged into `main` on 2026-10-26, merge commit `d01b437`; counts are those of `9697a2f`, 2026-10-20).
Sources: the Jane Street announcement
(<https://blog.janestreet.com/protocol-emulator-asic-competition/>, read
2026-09-15, 2026-10-26 and again 2026-11-10; on 2026-11-10 it carried an
"Update November 9th" note, revised rules and an FAQ,
<https://blog.janestreet.com/protocol-emulator-asic-competition/#faq>), the
organisers' FAQ email of 2026-10-10 and their update email, signed by Ben and
Anish (the 2026-11-09 update, received by 2026-11-10). Neither email is in this
repo; the owner holds them. Questions go to asic-competition@janestreet.com.

## Dates and format

| Item | Value | Status |
|---|---|---|
| Sign-up form (updates; the final submission link will come through it) | <https://docs.google.com/forms/d/e/1FAIpQLSeF7fq756MegxZRQxotBwUJYZx-cL9MrGjxV0z4uD_J0sADxQ/viewform> | done (Dave, by 2026-09-18); not a commitment, just for updates |
| Template and size | `ttihp-verilog-template`: its `main` branch now targets CMOS5L (`f3fb33bc`, 2026-10-27; `main` was at `4b1204ab`, 2026-10-28, checked 2026-11-10) and the organisers say the `cmos5l` branch is no longer needed. TEMPO's repo is laid out from the `cmos5l` branch, `tiles: "6x4"`, and its CI uses `tt-gds-action@ihp-cmos5l`; the template's `gds.yaml` uses `@ttihp27a` (open owner item 2, "Official flow") | done (`info.yaml`); flow difference open |
| Submission deadline | **2027-01-18**, still the date after the 2026-11-09 update; the announcement (read 2026-11-10) gives no time or timezone (question 5 below), so the plan works to 2027-01-17 | open |
| Submission form | added to the announcement page closer to the deadline | waiting; checked 2026-10-26 and 2026-11-10, not yet on the announcement page, which says it will be added closer to the deadline |
| Announcement of selected designs | early February 2027 | – |
| Fabrication | March 2027 CMOS5L shuttle, about 4 designs | – |
| Winners receive | the Tiny Tapeout ETR demo board (RP2350 host), per the FAQ | – |
| 8x4 tile option (+30 % area) | confirmed on 2026-11-09 for the March 2027 shuttle: the rules give the maximum area as 8x4 tiles per design and say the tile sizes are final (page read 2026-11-10; the organisers' update email confirms 8x4 and says the same of the tile sizes). TEMPO stays 6x4, a size the template's `info.yaml` still lists (`4b1204ab`) though the page does not say a smaller size is accepted, unless Dave decides otherwise | answered (question 4 below); tile-size decision is Dave's |

The design is 6x4 tiles and is frozen: the RTL signed off as tag
`v0.3-signoff` (`42399f0`, 2026-09-21), and `git diff v0.3-signoff HEAD --
src info.yaml macro` is empty (checked 2026-10-26, at `9697a2f`). Everything
added since (USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire and CAN firmware, the SPI
target and register device, the I2C controller and EEPROM target, the UART at
any baud rate, the UART-to-I2C bridge, the LIN responder and the WS2812 driver
rewrite) is firmware, tests and docs only.

The 8x4 confirmation does not change this. Setting `tiles: "8x4"` in
`info.yaml`, as the rules on the page and the organisers' email say ("Set the
tile size in info.yaml to 8x4"), would give a new floorplan and need a full
re-signoff, and there is no RTL change waiting to use the extra area
(`docs/STATUS.md`, "Open items" 6). The page does not say in so many words
that a smaller size is accepted; 6x4 is taken as valid because the rules give
8x4 as the maximum area and the template's `info.yaml` (`4b1204ab`) and
`tt-support-tools` still list it. The FAQ's assurance that no change to 8x4
(pin positions, power grid, floorplan) is planned that would mean
re-hardening names 8x4 only. A short follow-up question to the organisers,
whether a 6x4 entry is accepted as it stands, would settle it.

## Judging criteria (FAQ order) and where each is answered

The FAQ on the announcement page (read 2026-11-10) says there is "no fixed
weighting": flexibility is the main thing, and beyond that the judges look at
the protocols demonstrated, anything unique in the architecture, and how the
design was verified. It also says a design with fewer protocols but a strong
architecture and verification approach can be competitive, and that the
write-up is weighed heavily, for how easy it is to read and how clearly it
explains new techniques or flows. The write-up is [`docs/WRITEUP.md`](WRITEUP.md).

| # | Criterion | Evidence in this repo |
|---|---|---|
| 1 | **Flexibility**: can the chip be reprogrammed for protocols it was not designed for | the hardware only knows pins, time and bits; the RTL has not changed since signoff while USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire, CAN, LIN and more were added as firmware (`docs/info.md`, [`docs/WRITEUP.md`](WRITEUP.md), `docs/spec/PROGRAMMING.md`, `fw/README.md`) |
| 2 | **Which protocols are demonstrated** | UART (115200, and 300 baud to 1 Mbaud with six frame formats), UART-to-I2C bridge (both protocols at once), SPI (controller; CS-aware target; nRF24L01-style register device), I2C (100/400 kHz controller with repeated START; 24C02-style target), USB 1.1 low-speed device, 10BASE-T transmit and receive, JTAG, SWD, PS/2 keyboard, 1-Wire master, CAN 2.0A node, WS2812 / SK6812 LED driver, LIN 2.x responder (a protocol not in the PRD), plus a protocol-aware trigger and a logic analyser; each against an independent Python peer model in simulation (`fw/README.md`, `README.md` test table, `docs/STATUS.md`). No silicon, no real USB host, PS/2 controller, 1-Wire device, LED strip, CAN or LIN transceiver |
| 3 | **Anything unique the architecture enables** | time as an operand: timestamped pin writes and samples, a persistent edge watcher with cycle stamps, anchored serializers, 2-way barrel threading with fixed instruction cost (`README.md`, `docs/spec/ISA.md`, `docs/spec/ARCH.md`; `fw/examples/trigger.s`, `fw/examples/la.s`) |
| 4 | **How it was designed and verified**, including AI tool use | spec first, ISS vs RTL co-simulation, formal proofs, independent protocol peer models, a 46-fault mutation campaign, gate-level runs of the signed-off netlist (`docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `docs/STATUS.md`); AI use in [`docs/AI_USAGE.md`](AI_USAGE.md) |

## What to submit: a public repo with ...

| Required item | Where | Status |
|---|---|---|
| RTL | `src/` (14 Verilog-2005 modules), `macro/` (IHP SRAM) | done, frozen at `v0.3-signoff` |
| Tests | `test/` (unit, system, firmware, co-simulation, peer models), `formal/`, `test/mutation/`; CI in `.github/workflows/tempo-ci.yaml` | done |
| Passing GDS and precheck | tag `v0.3-signoff`, GDS workflow run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696): hardening, RETRACE LVS, gate-level tests, precheck 9/9, viewer all pass (`docs/PRECHECK.md`, `docs/STATUS.md`) | done on the tag, whose artifacts are copied to the pre-release `v0.3-signoff` (published 2026-10-18); dry run on `main` at `9697a2f`, dispatched 2026-10-26 (run [40328753431](https://github.com/elementalcollision/tempo/actions/runs/40328753431)): every job passed, in 4 h 17 min 47 s, and its `viewer` job republished the layout viewer (`docs/STATUS.md`); **final run by about 2027-01-08, artifacts kept in the Release (below)** |
| Architecture docs | `docs/spec/ARCH.md`, `README.md`, `docs/spec/AREA.md` | done |
| ISA docs | `docs/spec/ISA.md`, `docs/spec/CHANGELOG.md`, `docs/spec/HOST.md`, `docs/spec/PROGRAMMING.md` | done |
| Assembler and toolchain with examples | `tools/tempo/` (assembler, disassembler, cycle-accurate simulator, host library), `fw/examples/` and `fw/README.md`; the examples ship as `.s` sources, built with `python -m tools.tempo.asm fw/examples/<name>.s -o build/<name>.bin` | done |
| Verification write-up | `docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `docs/STATUS.md`, [`docs/WRITEUP.md`](WRITEUP.md) | WRITEUP.md refreshed 2026-10-26 (counts up to `9697a2f`, 2026-10-20); Dave's read pending |
| Description of AI tool use | [`docs/AI_USAGE.md`](AI_USAGE.md) | refreshed 2026-10-26 (counts up to `9697a2f`, 2026-10-20); Dave's read pending |
| Datasheet | `docs/info.md` (Tiny Tapeout publishes it): clock, power and reset, a two-thread demo, external pins and parts | done (last committed change `beec2f9`, 2026-10-19; the list of formal checks in its last section refreshed 2026-10-26) |
| Public repository | github.com/elementalcollision/tempo is private; planned for about 2027-01-14 | **TODO (Dave)**, see the order below |
| Tiny Tapeout portal submission | not done | **TODO (Dave)**; question for the organisers below |

## Open owner items

Items 2 to 8 are the sequence Dave decided on 2026-10-26, to be done in this
order; the repository goes public about 2027-01-14. The deadline is
2027-01-18; the announcement gives no time or timezone (question 5 below), so
the plan works to 2027-01-17.

1. **GDS artifact expiry, 2026-12-20: copied, checks left.** The GitHub
   Actions artifacts of the `v0.3-signoff` run (35644092696, 2026-09-21)
   expire on that date (they were made under the old 90-day retention). The
   repository's retention was raised to 400 days, the maximum for a private
   repository, on 2026-10-18. That covers runs made from then on, not this
   run; a public repository is limited to 90 days. The pre-release
   `v0.3-signoff`, published 2026-10-18, holds the six artifact zips of that
   run and `SHA256SUMS.txt` (583 bytes), so the copies outlive the expiry.
   The zips are `v0.3-signoff_` plus `GDS_logs` (330,681,564 bytes),
   `gatelevel_test_results` (229,858,380), `tt_submission` (21,751,690),
   `gds_render` (19,529,594), `precheck_reports` (6,867) and `lvs_report`
   (3,158). Left: compare `SHA256SUMS.txt` with the sha256 digests GitHub
   reports for the assets (the six zips already match the run's artifacts in
   size and sha256, checked 2026-10-26), and make two corrections to the
   release notes, which wait for Dave's approval of the edit. The worst
   setup slack in the notes' `gds` row is the figure of the 17 ns
   implementation; the slow-corner setup slack re-timed at 20 ns is +3.59 ns
   (`docs/spec/AREA.md`). The pass count in the notes' `precheck` row is the
   RETRACE LVS result, 20 passed and 1 skipped; the precheck is 9 of 9
   (`docs/RUNNER.md`, "Expected job outcomes"). Do the comparison and the
   corrections before 2026-12-20, while the run's own artifacts can still be
   compared. The final Release is item 3.
2. **Final GDS run, by about 2027-01-08.** First check the hardware is still
   frozen: `git diff v0.3-signoff HEAD -- src info.yaml macro` must be empty
   (it was on 2026-10-26, at `9697a2f`), otherwise the signoff evidence no
   longer applies. Then dispatch the full `gds` workflow (hardening, LVS,
   gate-level tests, precheck, viewer) on `main`, and push a `v*` tag on the
   judged commit if a tag is wanted (a tag push starts the workflow too). The
   run is to be done by about 2027-01-08, which keeps time for one rerun
   before 2027-01-14. Plan for the workflow, not the job: on the tag run
   (35644092696) the `gds` job took 2 h 20 min 56 s on the self-hosted runner
   (`docs/RUNNER.md`), and the `precheck` job, which starts after it on a
   GitHub-hosted runner, took a further 2 h 9 min 59 s, almost all of it the
   KLayout sg13cmos5l DRC, so the workflow took about 4 h 31 min. A dry run on
   `main` at `9697a2f` was dispatched on 2026-10-26 at 13:13 UTC (run
   [40328753431](https://github.com/elementalcollision/tempo/actions/runs/40328753431)),
   the first `gds` run since the tag run, to show that the runner and the flow
   still work. It passed, every job green: the `gds` job took 2 h 2 min 36 s,
   the `precheck` job, which starts after it, 2 h 15 min 5 s, and the whole
   workflow 4 h 17 min 47 s. Its `tt_submission` artifact is 2,855,192 bytes
   smaller than the tag run's, which is not explained yet, and whether its
   GDS, LEF and netlist equal the tag run's has not been checked
   (`docs/STATUS.md`, "GDS dry run on `main` (2026-10-26)" and "Open items").

   **Official flow (added 2026-11-10; Dave decides).** The template now names
   the flow for the shuttle, and it is not the one TEMPO signed off on.
   Template `main` (`4b1204ab`, 2026-10-28; `f3fb33bc`, 2026-10-27, made it
   target `ihp-sg13cmos5l` and the `ttihp27a` shuttle) uses
   `TinyTapeout/tt-gds-action@ttihp27a` in `gds.yaml`, and `/precheck`,
   `/gl_test` and `/viewer` at the same tag. That tag adds official
   `ihp-sg13cmos5l` support (`68d5dca0`, 2026-10-27) with LibreLane 3.1.0.dev4
   by default for that PDK, and pins the precheck's PDK to IHP-Open-PDK
   `89d42ee6` (`precheck/action.yml`). TEMPO's signoff (`v0.3-signoff`) and
   the dry run of 2026-10-26 used the pre-release ref `ihp-cmos5l` (`3412659`,
   2026-09-14): LibreLane 3.1.0.dev3, tools-ref `ihp-sg13cmos5l` of
   `tt-support-tools`, and the PDK from the merged IHP-Open-PDK tree (revision
   `2bbec755`, per the SRAM macro's `README.md`). The two refs have diverged:
   `ttihp27a` is 6 commits ahead of `ihp-cmos5l` and 3 behind it. Whether
   TEMPO passes the official flow (the FAQ asks for a passing run of "the Tiny
   Tapeout flow") and whether its layout changes is not known yet. Dave
   approved a trial on 2026-11-10: branch `trial/ttihp27a` (`4b0def7`: `main`
   with the four action refs of `gds.yaml` moved to `@ttihp27a` and the
   `viewer` job left out, since the `github-pages` environment deploys only
   from `main` and `v*` tags), GDS run 42700519007, dispatched 2026-11-09
   21:13 UTC. It failed in hardening after about 5 minutes,
   `[DPL-0036] Detailed placement failed` in the post-CTS repair: LibreLane
   3.1.0.dev4 changed the default `SYNTH_STRATEGY` from `AREA 0` to `DELAY 4`,
   which TEMPO's `src/config.json` does not set, and the cell area grew from
   345,828 to 430,015 um^2 (+24 %), above the 65 % placement density the
   layout was signed off with (`docs/STATUS.md`, "Organisers' update and the
   official flow (2026-11-10)"). A second trial with `AREA 0` pinned in
   `src/config.json` on the trial branch only (run 42702325196) routed the
   design but failed LibreLane's final timing check: setup violations in the
   slow corner at the 17 ns implementation target (the real clock is 20 ns;
   the slack figures, in the run's 318 MB `GDS_logs` artifact, were not
   read). The official flow does not reproduce the signoff with TEMPO's
   settings; the `ihp-cmos5l` flow passes end to end. Pinning `AREA 0` is a
   change to `src/config.json`, a frozen path, and moving `main`'s workflow
   to the tag is a CI-file change; both are Dave's decisions. If the layout changes, the
   signoff checks (LVS, RETRACE, antenna, STA, gate-level, IR/EM, precheck)
   are re-run on it before it is adopted; if it does not, the evidence of
   `v0.3-signoff` is unaffected. The FAQ also says small non-functional fixes,
   "like re-hardening for a newer flow", are fine after the deadline, which
   the organisers will work through with winners; the trial is still better
   made before the final run than after.
3. **GitHub Release, after the final run.** Publish a Release for the judged
   commit, on the `v*` tag of item 2 if one was pushed (a new `v*` tag starts
   the `gds` workflow again), with that run's artifacts, the layout viewer
   link (<https://elementalcollision.github.io/tempo/>), the precheck log and
   a pointer to `docs/WRITEUP.md`. The Release has to hold the artifacts
   because a public repository keeps Actions artifacts only 90 days. The
   viewer link returned 404 on 2026-10-26 until the dry run's `viewer` job
   republished the viewer at 15:16 UTC the same day (HTTP 200 at 17:32 UTC):
   until that day GitHub Pages published the files of `main`; on that day the
   site was unpublished and re-created in "GitHub Actions" mode, so only the
   `viewer` job of the `gds` workflow publishes to it now (the `github-pages`
   environment allows `main` and `v*`). The link shows what the last `viewer`
   job deployed, the dry run's now and the final run's once it has run; check
   that it resolves before it goes into the Release.
4. **Dispatch `tempo-ci` on the judged commit.** A push that touches only
   paths the filters exclude (documentation, `lanes/`, `test/cosim/`, most of
   `scripts/`, five other workflow files) starts no run
   (`.github/workflows/tempo-ci.yaml:17-34`), and a commit that already passed
   on another ref is not tested again (the `dedup` job, `:51-54`), so the
   latest green run can belong to an older commit than the one judged. A
   manual run always tests: dispatch it on the final commit and check the head
   SHA of the run.
5. **Runner removal before going public.** The `gds` job runs on the
   self-hosted runner `mini-orb-tt` (`docs/RUNNER.md`), and a self-hosted
   runner executes whatever the triggering workflow contains. Once the final
   run and the Release (items 2 and 3) are done, change `runs-on` in
   `.github/workflows/gds.yaml` and deregister the runner, before the
   repository goes public. A GitHub-hosted runner would then have to run the
   GDS job: `docs/spec/AREA.md` ("CI hardening runtime") projects 5 to 5.5 h
   on a public 4-core runner against the 6 h cap (a projection, not a
   measurement), so the January run has to be made on the self-hosted runner
   first. If the runner stays instead, keep the restrictions in the security
   note of `docs/RUNNER.md` (`v*` tags and manual dispatch only, no
   `pull_request` triggers).
6. **Publish-safety scan, and a logged-out check.** The tracked tree must
   name no home directory, no build-host address or login and no secret. It
   is clean except `lanes/` (frozen during this work) and `test/tb.gtkw`
   (absolute home paths on lines 5 and 8, inherited from the Tiny Tapeout
   template; not frozen): `lanes/fleet.py` and
   `lanes/remote.sh` default to the tailnet address and login of the build
   host, `lanes/netlist.py` to a home-directory PDK path and
   `lanes/retrace_netlist.py` to a home-relative repo path (`docs/STATUS.md`,
   "Repository hygiene"). Replacing those four defaults is an owner step that
   comes before the scan: Dave lifts the `lanes/` freeze, then an agent session
   edits the files (`docs/STATUS.md`, "Open items"). The scripts elsewhere
   read their settings from the untracked `scripts/local.env`. Publishing
   also publishes the whole git history, with its one author identity. Then,
   logged out, check that the README links and badges resolve for an outside
   reader. The README's GDS badge follows the default branch, whose completed
   `gds` runs had all failed or been cancelled before 2026-10-26 (2026-09-16 and
   2026-09-17); the dry run in item 2 is the latest run on `main` and passed, so
   the badge should show a pass (not viewed: the repository is private and the
   badge needs a login; this logged-out check confirms it). It shows the result
   of the latest `gds` run on `main`, so a failed rerun would turn it red.
7. **Make the repository public, about 2027-01-14** (Apache-2.0, already
   licensed), after the steps above and before 2027-01-18.
8. **Submit** through the Jane Street form, which the organisers add to the
   announcement page closer to the deadline (not there on 2026-10-26 or 2026-11-10),
   and through the Tiny Tapeout portal if that turns out to be required
   (question 1).
9. **Finish the judge-facing docs** and have the owner read them:
   `docs/WRITEUP.md` and `docs/AI_USAGE.md` were refreshed on 2026-10-26
   (counts up to `9697a2f`, 2026-10-20). Dave's read is pending: he
   confirms what the `<!-- Dave: -->` comments in `docs/AI_USAGE.md` ask and
   the "This refresh" paragraph of its section 4 (also described from the
   workflow, not from the git history), and removes the comments. Every claim
   must trace to the repo; no silicon result is claimed.

## Questions for the organisers

Dave sent these five questions to asic-competition@janestreet.com on
2026-10-26; no reply to that email is recorded. The organisers' update of
2026-11-09 and the FAQ added to the announcement page (read 2026-11-10) answer
question 4 and part of question 3; the lines marked "Answer (2026-11-09 update
and FAQ)" or "Not answered by the 2026-11-09 update" below say what they
cover. Further answers are recorded in this file when they arrive.

1. **Tiny Tapeout portal submission.** Is a submission through the Tiny
   Tapeout portal required in addition to the Jane Street form, and by when?
   (The table above has it as not done.)
   *Not answered by the 2026-11-09 update:* neither the page nor the email
   mentions a portal submission. The FAQ's "What do I submit?" answer names a
   link to a public repository with a passing GDS and precheck from the Tiny
   Tapeout flow, and the page still says a final submission form will be added.
2. **Patched same-name SRAM macro.** `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/`
   is the IHP macro with its Metal4 power straps extended (`extend_pdn.py`,
   that directory's `README.md`), under the foundry cell name. Does the final
   shuttle flow accept it, or substitute its own copy? The power grid and its
   connection to the macro are described in `docs/PRECHECK.md` and
   `docs/spec/AREA.md`.
   *Not answered by the 2026-11-09 update:* the FAQ allows the IHP SRAM
   macros, more than one, "as long as everything fits in your tiles and passes
   the Tiny Tapeout precheck"; it does not mention modified views or a
   substituted copy. TEMPO's precheck result (9 of 9) was made on the
   `ihp-cmos5l` flow, not on `ttihp27a` (open owner item 2).
3. **The cut-off FAQ bullet** of 2026-10-10 (owner to quote it): what is
   frozen at the deadline, the tag, the default branch or the form
   submission, and whether later pushes (docs, firmware) count.
   *Answer (2026-11-09 update and FAQ), partial:* not specified. Neither
   source says what is frozen at the deadline. The announcement page (rules
   and FAQ, read 2026-11-10) says that after the deadline the organisers will
   work with winners on small non-functional fixes, such as re-hardening for a
   newer flow; the email as relayed does not mention this.
4. **8x4 tiles.** Is the larger option still planned? Upstream
   `tt-support-tools` added an `ihp-sg13cmos5l` 8x4 size in `d66cf17` on
   2026-09-21. The design fits 6x4 as signed off, so the answer does not block
   anything.
   *Answer (2026-11-09 update and FAQ):* yes. 8x4 is confirmed for the March
   2027 shuttle as the maximum area per design, and Tiny Tapeout says the tile
   sizes are final. The page does not explicitly say that a smaller size is
   accepted; 6x4 is taken as valid because the rules give 8x4 as the maximum
   and the template's `info.yaml` (`4b1204ab`) and `tt-support-tools` still
   list it. The FAQ's assurance against re-hardening names 8x4 only. Whether
   to change the size, or to ask the organisers to confirm 6x4, is Dave's
   decision (`docs/STATUS.md`, "Open items" 6).
5. **Deadline time and timezone.** The announcement page, read 2026-10-26,
   gives only "January 18th, 2027" and says the final submission form will be
   added to that page closer to the deadline. At what time, and in which
   timezone, does the deadline fall? Until this is answered the plan works to
   2027-01-17.
   *Not answered by the 2026-11-09 update:* the page (read 2026-11-10) and
   the email give "January 18th, 2027" with no time or timezone.

## Limits to state plainly in the write-up

* Simulation only: every protocol result is RTL or gate-level simulation
  against Python peer models; nothing was run on silicon.
* `tools/tempo/rp2040_host.py` has not been run on hardware, and the USB
  bring-up checklist (`docs/USB_BRINGUP.md`) is not done.
* The firmware assumes exactly 50 MHz; its timing constants are fixed cycle
  counts (`fw/lib/tempo.inc`).
* A deselected design loses its SRAM; the program is reloaded after every
  select (`docs/info.md`).
