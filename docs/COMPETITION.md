# Competition checklist

Current as of 2026-12-27 for the submission email and form, the counts, the dates of the plan and the `gds` runs, and as of 2026-11-20 for the rest (the record of 2026-11-11 is `docs/STATUS.md`, "External review and remediation (2026-11-11)"; the organisers' partial reply to the email of 2026-11-11 was received by 2026-11-19, a second reply by 2026-11-20).
Sources: the Jane Street announcement
(<https://blog.janestreet.com/protocol-emulator-asic-competition/>, read
2026-09-15, 2026-10-26, 2026-11-10 and the FAQ again 2026-11-11; on 2026-11-10 it carried an
"Update November 9th" note, revised rules and an FAQ,
<https://blog.janestreet.com/protocol-emulator-asic-competition/#faq>), the
organisers' FAQ email of 2026-10-10 and their update email (the 2026-11-09
update, received by 2026-11-10), the organisers' reply to Dave's email of
2026-11-11 (received by 2026-11-19; it answers two of the four questions),
their second reply (received by 2026-11-20; it answers (b)), the
organisers' submission email (received by 2026-12-27) and the submission form
it links (read 2026-12-27; nothing entered).
None of these emails is in this repo; the owner holds them. This page gives
what they say in its own words and does not quote them; the submission email
is summarised under "The submission email and form (2026-12-27)".
Questions go to asic-competition@janestreet.com.

## Dates and format

| Item | Value | Status |
|---|---|---|
| Sign-up form (updates; the final submission link came through it, by email received by 2026-12-27) | <https://docs.google.com/forms/d/e/1FAIpQLSeF7fq756MegxZRQxotBwUJYZx-cL9MrGjxV0z4uD_J0sADxQ/viewform> | done (Dave, by 2026-09-18); not a commitment, just for updates |
| Template and size | `ttihp-verilog-template`: its `main` branch now targets CMOS5L (`f3fb33bc`, 2026-10-27; `main` was at `4b1204ab`, 2026-10-28, checked 2026-11-10) and the organisers say the `cmos5l` branch is no longer needed. TEMPO's repo is laid out from the `cmos5l` branch, `tiles: "6x4"`. The layout was hardened with `tt-gds-action@ihp-cmos5l`; the template's `gds.yaml` uses `@ttihp27a`. The difference is settled (2026-11-11): the official hardening flow does not reproduce the signoff with TEMPO's settings (the trials of 2026-11-09), but the layout of `v0.3-signoff` passed the `ttihp27a` precheck unchanged through the custom GDS action (run 42928291278), and the public `gds` workflow is that custom-GDS workflow on hosted runners, the route the FAQ names for designs past the 6-hour limit ("Questions for the organisers") | done (`info.yaml`); flow decision settled 2026-11-11 |
| Submission deadline | **2027-01-18, 23:59 AoE** (Anywhere on Earth, UTC-12; that is 2027-01-19 11:59 UTC), per the organisers' reply received by 2026-11-19; the announcement (read 2026-11-10) gives no time or timezone. The submission email (received by 2026-12-27) gives the same date, time and timezone. The plan of 2026-11-11 worked to 2027-01-17; Dave's decision of 2026-12-27 is to submit by 2027-01-03 | answered (question (d) below), reply received by 2026-11-19 |
| Submission form | sent by email to those who signed up (received by 2026-12-27): one entry per team; to update an entry the form is submitted again, and only the latest version received by the deadline is judged ("The submission email and form (2026-12-27)" below) | open; read 2026-12-27; not yet submitted |
| Announcement of selected designs | early February 2027 | – |
| Fabrication | March 2027 CMOS5L shuttle, about 4 designs | – |
| Winners receive | the Tiny Tapeout ETR demo board (RP2350 host), per the FAQ | – |
| 8x4 tile option (+30 % area) | confirmed on 2026-11-09 for the March 2027 shuttle: the rules give the maximum area as 8x4 tiles per design and say the tile sizes are final (page read 2026-11-10; the organisers' update email confirms 8x4 and says the same of the tile sizes). TEMPO stays 6x4, a size the template's `info.yaml` still lists (`4b1204ab`). The organisers' reply received by 2026-11-19 says that 6x4 is accepted as it is and that 8x4 is the maximum, not a requirement. | answered (question 4 below); whether 6x4 is accepted, question (a), answered by the reply received by 2026-11-19; TEMPO stays 6x4 |

The design is 6x4 tiles and is frozen: the RTL signed off as tag
`v0.3-signoff` (`42399f0`, 2026-09-21), and `git diff v0.3-signoff HEAD --
src info.yaml macro` shows only the README of `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/`
(+37 lines: checksums, which views are modified, how to reproduce; checked at
`721cb9d`, 2026-11-11; `src/` and `info.yaml` are identical to the tag).
Everything added since (USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire and CAN firmware,
the SPI target and register device, the I2C controller and EEPROM target, the
UART at any baud rate, the UART-to-I2C bridge, the LIN responder, the WS2812
driver rewrite, the SENT and DMX512-A transmitters of 2026-11-10, and the SENT receiver and the USB endpoint 1 NAK of 2026-11-12) is
firmware, tests, CI, the layout copy in `gds/` and docs only; the ISA text
clarification v0.1.5 of 2026-11-11 changes no hardware.

The 8x4 confirmation does not change this. Setting `tiles: "8x4"` in
`info.yaml`, as the rules on the page say ("Set the
tile size in info.yaml to 8x4"; the organisers' update email says the same), would give a new floorplan and need a full
re-signoff, and there is no RTL change waiting to use the extra area
(`docs/STATUS.md`, "Open items" 10). The page does not say in so many words
that a smaller size is accepted; 6x4 was taken as valid because the rules give
8x4 as the maximum area and the template's `info.yaml` (`4b1204ab`) and
`tt-support-tools` still list it. The FAQ's assurance that no change to 8x4
(pin positions, power grid, floorplan) is planned that would mean
re-hardening names 8x4 only. The follow-up question, whether a 6x4 entry is
accepted as it stands, was sent on 2026-11-11 (question (a) below) and is
answered: the reply received by 2026-11-19 says 6x4 is fine as it is and 8x4
is the maximum, not a requirement.

**The page on 2026-12-27.** The "Area" rule now says more than it did when
the paragraph above was written (the page as recorded on 2026-11-11): smaller
designs are allowed, each winner takes up a full 8x4 slot, and the organisers
will favour designs that make the most of the area. TEMPO uses 24 of the 32
tiles. The reason for 6x4 is the owner's to state in the write-up (section 8,
"Tile size").

### The submission email and form (2026-12-27)

The organisers' submission email was received by 2026-12-27 (its own date is
not known). It is short. In this page's words, it says three things:

* one entry per team is sent through the submission form, by 23:59 AoE
  (Anywhere on Earth) on 2027-01-18;
* to update an entry the form is submitted again, and only the latest
  version received by the deadline is judged;
* questions go to the rules and FAQ on the announcement page, or by email to
  asic-competition@janestreet.com.

The email links the submission form and the rules and FAQ. The form's
address went to those who signed up and is not reproduced here. The
announcement page's banner (read 2026-12-27) says the form went out by email.

The form was read on 2026-12-27; nothing has been entered in it. Its header
repeats the deadline, says "No separate Tiny Tapeout submission or tile
purchase is needed", reminds entrants to make the repository public when they
submit, and allows the technical questions to be answered with links to pages
or files in the repository. What it asks, paraphrased:

| Section | Asked |
|---|---|
| Team info | Team name, main contact, contact email, each member's name, status, affiliation and optional website, and the country the demo board would be shipped to |
| Tapeout details | Project name; the URL of the public GitHub repository; the commit SHA or release tag to judge |
| Your chip (answered in the form itself) | Five answers of at most 100 words each: what the chip does and what makes it unique; which protocols are demonstrated (what runs on the chip and what on the host, how to try a new protocol without changing the RTL, an example program or configuration to edit, build and load); the two or three capabilities the entrant is proudest of (for each a test or result at the submitted commit, what was tested, under what conditions, what is still untested); how the design was verified (unusual techniques, instructions for re-running the tests); and, if AI tools were used, how the entrant convinced themselves of the design's correctness and consistency with the specification. Then, with no word limit: where to read about the design (architecture, instruction set or bitstream format, unusual design techniques) |
| Tiny Tapeout | Whether the Tiny Tapeout flow and the hosted `ttihp27a` precheck passed on the exact GDS submitted. "Yes, built on GitHub Actions" asks for a link to the passing run. "Yes, built locally" asks for a link to the passing `custom_gds` precheck run on GitHub, a description of any manual steps, and pointers to the GDS, the matching LEF, the Verilog stub or netlist, scripts, tool and PDK versions and verification results in the repository. "No" asks which step failed or has not run; the form says the submitted GDS must pass the hosted precheck by the deadline to qualify for tapeout |
| Flow, licences and shuttle | Optional: anything changed in the flow that the organisers or Tiny Tapeout should know (its examples: SRAM power fixes, custom timing constraints, pinned tool versions). Required: which open-source licences cover the design and the documentation, with links to the licence files; both must be compatible with Apache 2.0 under Tiny Tapeout's terms (section 4.1). Required: whether the entrant could help with small, non-functional fixes for the March 2027 shuttle (its example: re-running the build with a newer tool version). Optional: timing constraints to know about |
| Featuring your work | Whether Jane Street may feature the project and link to the repository, how to credit the team, optional interest in roles at Jane Street, comments |
| Terms | Agreement to Tiny Tapeout's terms and conditions, and that a selected design must be submitted to the March 2027 shuttle by Tiny Tapeout's deadline, which will not be extended |

What this settles:

* Question (c) is answered: no separate Tiny Tapeout submission is needed
  ("Questions for the organisers").
* The judged version is named by commit SHA or release tag, so the tag has
  to exist before the form is submitted, and the repository has to be public
  by then.
* TEMPO's route, a layout hardened off GitHub's hosted runners and packaged
  by the custom GDS action, is the form's "built locally" case, and that is the option Dave has
  decided to tick (2026-12-27).
* Dave's decision of 2026-12-27: submit by 2027-01-03. A later submission of
  the form replaces the entry until the deadline.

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
| 2 | **Which protocols are demonstrated** | UART (115200, and 300 baud to 1 Mbaud with six frame formats), UART-to-I2C bridge (both protocols at once), SPI (controller; CS-aware target; nRF24L01-style register device), I2C (100/400 kHz controller with repeated START; 24C02-style target), USB 1.1 low-speed device, 10BASE-T transmit and receive, JTAG, SWD, PS/2 keyboard, 1-Wire master, CAN 2.0A node, WS2812 / SK6812 LED driver, LIN 2.x responder, SENT transmitter and receiver and DMX512-A transmitter (LIN, SENT and DMX512 are not in the PRD), plus a protocol-aware trigger and a logic analyser; each against an independent Python peer model in simulation, and 13 example groups also against third-party decoders on 2026-11-12 (`docs/SIGROK.md`) (`fw/README.md`, [`docs/PROTOCOLS.md`](PROTOCOLS.md), `docs/STATUS.md`). No silicon, no real USB host, PS/2 controller, 1-Wire device, LED strip, CAN or LIN transceiver |
| 3 | **Anything unique the architecture enables** | time as an operand: timestamped pin writes and samples, a persistent edge watcher with cycle stamps, anchored serializers, 2-way barrel threading with fixed instruction cost (`README.md`, `docs/spec/ISA.md`, `docs/spec/ARCH.md`; `fw/examples/trigger.s`, `fw/examples/la.s`) |
| 4 | **How it was designed and verified**, including AI tool use | spec first, ISS vs RTL co-simulation, formal proofs, independent protocol peer models, a 46-fault mutation campaign (45 non-equivalent faults, all caught, `docs/MUTATION.md`), gate-level runs of the signed-off netlist (`docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `docs/STATUS.md`); AI use in [`docs/AI_USAGE.md`](AI_USAGE.md) |

## What to submit: a public repo with ...

| Required item | Where | Status |
|---|---|---|
| RTL | `src/` (14 Verilog-2005 modules and the SRAM macro's blackbox model, 15 files), `macro/` (IHP SRAM; its README documents which views are modified) | done, frozen at `v0.3-signoff` (`src/` and `info.yaml` identical; in `macro/` only the README changed) |
| Tests | `test/` (unit, system, firmware, co-simulation, peer models), `formal/`, `test/mutation/`; CI in `.github/workflows/tempo-ci.yaml` (unit, system, firmware, toolchain, peer-model and, since 2026-11-11, a `formal` job; all 16 firmware modules under Verilator) and the on-demand `tempo-slow.yaml` (19 Icarus modules) | done; `tempo-ci` passed on `81a5739` (run 43703334012, 2026-11-15); the run on the judged commit is pending |
| Passing GDS and precheck | the layout of tag `v0.3-signoff` (hardening run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696): RETRACE LVS, gate-level tests, precheck 9/9, viewer all pass; `docs/PRECHECK.md`, `docs/STATUS.md`), kept in `gds/` and put through the custom GDS action and the `ttihp27a` precheck by the `gds` workflow on GitHub-hosted runners | done on a branch: run [42949214523](https://github.com/elementalcollision/tempo/actions/runs/42949214523) (`02c49ed`, 2026-11-11, 32 min): sums OK, packaged, precheck passed, gate-level 6/6, RETRACE LVS 62,262 of 62,262, `viewer` skipped on a branch; the trial run 42928291278 passed the same precheck; the tag run's artifacts are copied to the pre-release `v0.3-signoff` (published 2026-10-18); the workflow has since passed on `main` twice: run 42974372964 (`8fe84fb`, 2026-11-11, `viewer` included) and, as a trial against the action's newer commits, run 52095052752 (`fd12bdc`, 2026-12-27); **the runs on the judged commit are pending: `gds` and `tempo-ci`, artifacts kept in the Release (below)** |
| Architecture docs | `docs/spec/ARCH.md`, `README.md`, `docs/spec/AREA.md` | done |
| ISA docs | `docs/spec/ISA.md`, `docs/spec/CHANGELOG.md`, `docs/spec/HOST.md`, `docs/spec/PROGRAMMING.md` | done |
| Assembler and toolchain with examples | `tools/tempo/` (assembler, disassembler, cycle-accurate simulator, host library), `fw/examples/` and `fw/README.md`; the examples ship as `.s` sources, built with `python -m tools.tempo.asm fw/examples/<name>.s -o build/<name>.bin` | done |
| Verification write-up | `docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `docs/STATUS.md`, [`docs/WRITEUP.md`](WRITEUP.md) | WRITEUP.md restructured on 2026-11-11 by AI agents (the counts of the older version were up to `912f050`); Dave's read pending |
| Description of AI tool use | [`docs/AI_USAGE.md`](AI_USAGE.md) | restructured on 2026-11-11 by AI agents, with a new `docs/PROTOCOLS.md`; Dave's read pending |
| Datasheet | `docs/info.md` (Tiny Tapeout publishes it): clock, power and reset, a two-thread demo, external pins and parts | done (updated 2026-11-11: the SENT and DMX512 transmitters, the 24-bit pin vector with 19 free pins, the freeze sentence and the verification summary) |
| Public repository | github.com/elementalcollision/tempo, public since 2026-12-27 (wiki and projects tabs off); checked logged out the same day ("Open owner items" 5 and 7) | done (Dave, 2026-12-27) |
| Tiny Tapeout portal submission | not needed | closed 2026-12-27: the submission form's header says "No separate Tiny Tapeout submission or tile purchase is needed" (question (c) below) |

## Open owner items

The plan of 2026-11-11, with its dates replaced on 2026-12-27 (Dave's decisions of 2026-11-11; the details and the record of the day are in `docs/STATUS.md`, "External review and remediation (2026-11-11)" and "Open items"). It replaces the sequence of 2026-10-26: that sequence's item 2, a final hardening run by about 2027-01-08, is superseded, because the layout of `v0.3-signoff` passed the shuttle's precheck unchanged through the custom GDS action (run 42928291278) and a re-hardening run would give a different, unsigned layout on a flow that had drifted. The repository has been public since 2026-12-27; the submission is planned by 2027-01-03 (Dave, 2026-12-27). The deadline is 2027-01-18, 23:59 AoE (2027-01-19 11:59 UTC; the organisers' reply received by 2026-11-19, question (d) below); the plan of 2026-11-11 worked to 2027-01-17; since 2026-12-27 it works to 2027-01-03, and a later submission of the form replaces the entry until the deadline.

The order of the last steps, decided by Dave on 2026-12-27 (the numbers are the items below, which keep their numbering of 2026-11-11): the changes are pushed and merged to `main`; the publish-safety check is run and the `tt_submission` release asset replaced (item 5); the repository is made public, with its wiki and projects tabs off (item 7); `gds` and `tempo-ci` are run on `main` at the judged commit (item 3); the tag `submission-2027-01` and the Release follow (item 4); links, badges and the viewer are checked logged out (item 5); the form is submitted (item 8); one documents-only commit then records the submission. Done on 2026-12-27: the push and merge (`main` at `64a8361`), the asset replacement, the publish-safety check and the repository made public (`main` at `1a2a0af`), with a first logged-out check.

1. **GDS artifact expiry, 2026-12-20: closed on 2026-11-11.** The GitHub
   Actions artifacts of the `v0.3-signoff` run (35644092696, 2026-09-21)
   expired on that date (they were made under the old 90-day retention). The
   repository's retention was raised to 400 days, the maximum for a private
   repository, on 2026-10-18; that covers runs made from then on, not this
   run, and a public repository is limited to 90 days. The pre-release
   `v0.3-signoff`, published 2026-10-18, holds the six artifact zips of that
   run and `SHA256SUMS.txt` (583 bytes), so the copies outlive the expiry.
   The zips are `v0.3-signoff_` plus `GDS_logs` (330,681,564 bytes),
   `gatelevel_test_results` (229,858,380), `tt_submission` (21,751,690),
   `gds_render` (19,529,594), `precheck_reports` (6,867) and `lvs_report`
   (3,158). Since 2026-12-27 the `tt_submission` asset is a copy without its
   `docs/` folder, 17,643,691 bytes (item 5); the size given here and the
   match with the run's artifact are those of the original, and the other
   five assets are unchanged. Done on 2026-11-11 (the digests match for all six zips, and the
   corrected notes were applied with Dave's approval). What had been left until then: to compare `SHA256SUMS.txt` with the sha256
   digests GitHub reports for the assets (the six zips already match the
   run's artifacts in size and sha256, checked 2026-10-26), and to make two
   corrections to the release notes (applied on 2026-11-11; the notes say
   so). The worst setup slack in the notes' `gds` row was the figure of the
   17 ns implementation; the slow-corner setup slack re-timed at 20 ns is
   +3.59 ns (`docs/spec/AREA.md`). The pass count in the notes' `precheck`
   row was the RETRACE LVS result, 20 passed and 1 skipped; the precheck is
   9 of 9 (`docs/RUNNER.md`, "Expected job outcomes"). On 2026-12-27 GitHub
   no longer holds that run's logs or artifacts; the Release copies are what
   remains.
2. **Documents.** README.md, `docs/WRITEUP.md`, `docs/AI_USAGE.md` and a new
   `docs/PROTOCOLS.md` are restructured on 2026-11-11, and Dave reads them
   once. What Dave reviewed is for him to confirm: the documents are not to
   say that everything was reviewed until he does (`docs/STATUS.md`,
   decision 9). Every claim must trace to the repo; no silicon result is
   claimed.
3. **Final runs on the judged commit.** All tree changes land on `main`
   first. First check the hardware is still frozen: `git diff v0.3-signoff
   HEAD -- src info.yaml macro` shows only `macro/.../README.md` (that was so
   at `721cb9d`, 2026-11-11, and at `fd12bdc`, 2026-12-27), otherwise the signoff evidence no longer applies.
   Then dispatch `gds` and `tempo-ci` on that commit, so that the judged
   commit, the GDS workflow run and the test run are the same commit. A push
   that touches only paths the filters exclude (documentation, `lanes/`,
   `test/cosim/`, most of `scripts/`, `gds/`, five other workflow files)
   starts no `tempo-ci` run (`.github/workflows/tempo-ci.yaml`, the `paths`
   list of the push trigger), and a commit that already passed on another ref is not
   tested again (the `dedup` job), so the latest green run can belong to an
   older commit; a manual run always tests, and the head SHA of the run is
   checked. The `gds` workflow (hosted runners only: unpack `gds/`, check the
   sums, `custom_gds@ttihp27a`, `precheck@ttihp27a`, gate-level tests, RETRACE
   LVS, viewer) ran 32 min on a branch on 2026-11-11 (run 42949214523, every
   job passed, `viewer` skipped on a branch by design), then on `main` the
   same day (run 42974372964, `8fe84fb`, `viewer` included) and again on
   2026-12-27 (run 52095052752, `fd12bdc`, 33 min, every job passed). The
   last was a trial: Tiny Tapeout's action had six new commits since
   2026-11-11 and its precheck installs a newer PDK revision, and the layout
   passes it unchanged. The layout viewer is at
   <https://elementalcollision.github.io/tempo/> (GitHub Pages in "GitHub
   Actions" mode: only a `viewer` job on `main` or a `v*` tag publishes to
   it; the `github-pages` environment allows those two).
4. **Final GitHub Release.** A Release for the judged commit with that run's
   artifacts and a pointer to `docs/WRITEUP.md`; the layout viewer link
   (check that it resolves) and the precheck log can go in it. The tag is
   `submission-2027-01` (Dave, 2026-12-27). It does not match `v*`, so pushing
   it starts no run: the runs of item 3 are dispatched on the same commit, and
   their head SHA is compared with the tag's. The Release holds the artifacts
   because a public repository keeps Actions artifacts only 90 days; the
   pre-release `v0.3-signoff` already holds the tag run's six artifacts.
5. **Publish-safety check, logged-out check, branch clean-up.** The tracked
   tree must name no home directory, no build-host address or login and no
   secret. Run on 2026-12-27 on all 494 tracked files of `1a2a0af`, the
   commit that went public: none found (the only matches were the
   organisers' public address, two `threading.local` attributes in Python
   and a chance run of bytes in the compressed DEF). The check is run again
   on the judged commit. The history is published as it is (Dave, 2026-11-11,
   confirmed 2026-12-27): it holds no key, token or password, and its one
   author identity becomes public with it. The six assets of the
   `v0.3-signoff` release were scanned on 2026-12-27; the `tt_submission`
   asset was replaced on 2026-12-27 by a copy without its `docs/` folder (59
   files, which the repository has at the tag). Its other 32 entries are
   unchanged entry for entry (same CRC-32, sizes and dates); the release
   notes give the old and the new sha256, and `SHA256SUMS.txt` carries the
   new one. Logged out, check that the README
   links and badges resolve for an outside reader; the README's GDS badge
   follows the latest `gds` run on `main`, so a failed run there turns it
   red. First check, 2026-12-27, without a sign-in: the 33 links of the
   README and the judge-facing documents all answer, both badges read
   "passing", the release page and its assets download, and the layout
   viewer draws the layout (deployed from `fd12bdc`, the latest `gds` run).
   It is repeated after the final runs and the tag. Both trial branches were deleted on 2026-11-11, after the custom-GDS
   workflow ran on `main` (run 42974372964, every job green, viewer included).
6. **Runner (closed).** The self-hosted runner was deregistered on
   2026-11-11 (GitHub lists none) and no workflow on `main` uses a
   self-hosted runner (`docs/RUNNER.md`).
7. **Make the repository public: done 2026-12-27** (Apache-2.0, already
   licensed), after the publish-safety check and before the final runs (the
   order above); the date of 2026-11-11 was about 2027-01-14. The wiki and
   projects tabs are off; issues stay on. Nothing else became visible with
   it: there were no issues, pull requests or commit comments, one release
   (`v0.3-signoff`), three tags and two branches (`main` and
   `submission/wrap-up`, an ancestor of `main`). No self-hosted runner is
   registered, every workflow job runs on a GitHub-hosted runner, and no
   workflow is triggered by a pull request.
8. **Submit** through the Jane Street form (Dave). The form opened by email,
   received by 2026-12-27 ("The submission email and form (2026-12-27)"
   above); Dave's decision of that day is to submit by 2027-01-03, which
   replaces the dates of 2026-11-11 in this list. The form asks for the
   commit SHA or release tag to judge and for the passing precheck run, so
   items 3, 4 and 7 come first. No Tiny Tapeout portal submission is needed
   (question (c) below, answered by the form's header). To update the entry
   the form is submitted again; only the latest version received by the
   deadline is judged. Afterwards one documents-only commit records the
   submission here, with the technical answers as sent and no personal field
   (Dave, 2026-12-27); it comes after the judged tag and is not part of the
   judged tree.

Closed on 2026-11-11 and kept as record: the official-flow decision (the
trials of 2026-11-09, runs 42700519007 and 42702325196, failed in hardening
with `ttihp27a`'s defaults and then at the 17 ns target with `SYNTH_STRATEGY`
`AREA 0`; run 42928291278 passed the precheck on the existing layout;
`docs/STATUS.md`, "Organisers' update and the official flow (2026-11-10)").

## Questions for the organisers

Two emails to asic-competition@janestreet.com, and what the organisers have
said on their page, in their update, in their replies received by
2026-11-19 and 2026-11-20, and in the submission form read on 2026-12-27.
All four questions of 2026-11-11 are now answered.

**The email of 2026-11-11 (four questions; three answered by reply, (c) by the submission form).** Dave
sent these after the external review ("Open owner items" above). The organisers'
reply, received by 2026-11-19, has items 1 to 4, read here in order as (a) to
(d) below (items 1 and 4 match the topics of (a) and (d)): it answers (a) and
(d); for (b) and (c) it says only that the organisers were checking with Tiny
Tapeout and would get back to Dave. That reply says nothing else (not what is
frozen at the deadline, nor anything about the submission form). Their second
reply, received by 2026-11-20 (its own date is not known), answers (b) and
leaves (c) open; it too says nothing about what is frozen at the deadline, the
precheck or the power grid. The submission form, read on 2026-12-27, answers
(c):

* (a) **6x4.** Is a 6x4 entry accepted? The rules say "Set the tile size in
  info.yaml to 8x4" and give 8x4 as the maximum area; TEMPO is 6x4.
  *Answered (reply received by 2026-11-19):* 6x4 is accepted as it is; 8x4 is
  the maximum, not a requirement. The tile-size question is closed; TEMPO
  stays 6x4.
* (b) **Modified SRAM macro views.** Is the SRAM macro with modified GDS and
  LEF views (the Metal4 power straps extended; `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/README.md`
  lists the sha256 of every view and which are modified), under the foundry
  cell name, accepted, or substituted by the organisers' own copy?
  *Answered (reply received by 2026-11-20):* yes. The reply says that this is
  fine, that the shuttle flow uses the GDS as submitted, and that cell names
  are made unique per project, so the foundry name does not clash with
  another project's copy. The macro with its modified views is accepted under
  the foundry cell name, and no copy is substituted. Nothing in the design or
  in `macro/` changes. (The reply received by 2026-11-19 had said only that
  the organisers were checking with Tiny Tapeout.)
* (c) **Portal.** Is a Tiny Tapeout portal submission required in addition to
  the Jane Street form, and by when?
  *Answered (submission form, read 2026-12-27):* the form's header says "No
  separate Tiny Tapeout submission or tile purchase is needed." Before that,
  the reply received by 2026-11-19 said the organisers were checking with
  Tiny Tapeout, and the reply received by 2026-11-20 did not say whether a
  portal submission is required and said only that details on submitting
  would follow closer to the deadline.
* (d) **Deadline.** The time and timezone of the 2027-01-18 deadline.
  *Answered (reply received by 2026-11-19):* 11:59 pm AoE (Anywhere on Earth)
  on 2027-01-18. AoE is UTC-12, so that is 2027-01-19 11:59
  UTC.

**The email of 2026-10-26 (five questions).** Dave sent these five questions
on 2026-10-26; no reply to that email is recorded. The organisers' update of
2026-11-09 and the FAQ added to the announcement page (read 2026-11-10 and
2026-11-11) answer question 4 and part of question 3; the lines marked
"Answer (2026-11-09 update and FAQ)" or "Not answered by the 2026-11-09
update" say what they cover. Questions 1, 2 and 5 are asked again as (c), (b)
and (d) above; question 4 is asked again, as a different question, as (a).
The reply received by 2026-11-19 answers (a) and (d) and leaves (b) and (c)
pending; the reply received by 2026-11-20 answers (b) and leaves (c) open;
the submission form (read 2026-12-27) answers (c). The
lines marked "Answer (reply received by 2026-11-19)", "Answered (reply
received by 2026-11-20)", "Still open (reply received by 2026-11-20)" or
"Pending" below say how they bear on each.

**What the FAQ says that the plan rests on** (page fetched 2026-11-11). "Can I
use my own GDS flow?": "Please stick to the Tiny Tapeout flow ... If your
design is big enough to hit GitHub Actions' 6-hour limit, you can run the
flow locally and submit using Tiny Tapeout's custom GDS action instead. It
still needs to pass precheck." (The ellipsis is in the record of the page,
not a cut made here.) TEMPO's hardening takes about two hours on a 12-core
machine. On GitHub's 2-core hosted runner it was cancelled at the 6-hour
limit (run 35144218577, 2026-09-16), and the projection for the 4-core runner
of a public repository is 5 to 5.5 hours, too close to the limit to rely on
(`docs/spec/AREA.md`), so the
`gds` workflow packages the layout of `v0.3-signoff` with the custom GDS
action and runs the shuttle's precheck on it (run 42949214523 on a branch;
`gds/README.md`). Also from the FAQ: what to submit is "A link to your
public repository with your RTL, tests and a passing GDS/precheck from the
Tiny Tapeout flow", with documentation of the architecture and instruction
set, the assembler or toolchain with example programs, and a write-up of the
verification approach. As read on 2026-11-11 the FAQ did not mention modified foundry views, portal
submission, or a tile size below 8x4; on 2026-12-27 the page's "Area" rule
says that smaller designs are allowed and that designs making the most of the
area are favoured (see "The page on 2026-12-27" above).

1. **Tiny Tapeout portal submission.** Is a submission through the Tiny
   Tapeout portal required in addition to the Jane Street form, and by when?
   (The table above has it as not done.)
   *Not answered by the 2026-11-09 update:* neither the page nor the email
   mentions a portal submission. The FAQ's "What do I submit?" answer names a
   link to a public repository with a passing GDS and precheck from the Tiny
   Tapeout flow, and the page still says a final submission form will be added.
   Asked again as (c) on 2026-11-11.
   *Pending (reply received by 2026-11-19):* the organisers are checking with
   Tiny Tapeout and will get back to Dave.
   *Still open (reply received by 2026-11-20):* no answer on whether it is
   required; the reply says only that details on submitting would follow
   closer to the deadline.
   *Answered (submission form, read 2026-12-27):* not required; the form's
   header says "No separate Tiny Tapeout submission or tile purchase is
   needed."
2. **Patched same-name SRAM macro.** `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/`
   is the IHP macro with its Metal4 power straps extended (`extend_pdn.py`,
   that directory's `README.md`), under the foundry cell name. Does the final
   shuttle flow accept it, or substitute its own copy? The power grid and its
   connection to the macro are described in `docs/PRECHECK.md` and
   `docs/spec/AREA.md`.
   *Not answered by the 2026-11-09 update:* the FAQ allows the IHP SRAM
   macros, more than one, "as long as everything fits in your tiles and passes
   the Tiny Tapeout precheck"; it does not mention modified views or a
   substituted copy. TEMPO's layout passes the `ttihp27a` precheck on the
   custom-GDS route (run 42928291278, 2026-11-11) and passed 9 of 9 on the
   `ihp-cmos5l` flow of the tag run, which says nothing about what the
   shuttle flow does with the macro. Asked again as (b) on 2026-11-11.
   *Pending (reply received by 2026-11-19):* the organisers are checking with
   Tiny Tapeout and will get back to Dave.
   *Answered (reply received by 2026-11-20):* this is fine; the shuttle flow
   uses the GDS as submitted, and cell names are made unique per project.
   The macro is accepted under the foundry name and no copy is substituted
   (asked again as (b)).
3. **The cut-off FAQ bullet** of 2026-10-10: what is
   frozen at the deadline, the tag, the default branch or the form
   submission, and whether later pushes (docs, firmware) count.
   *Answer (2026-11-09 update and FAQ), partial:* not specified. Neither
   source says what is frozen at the deadline. The announcement page (rules
   and FAQ, read 2026-11-10) says that after the deadline the organisers will
   work with winners on small non-functional fixes, such as re-hardening for a
   newer flow; the email as relayed does not mention this. Not asked again.
4. **8x4 tiles.** Is the larger option still planned? Upstream
   `tt-support-tools` added an `ihp-sg13cmos5l` 8x4 size in `d66cf17` on
   2026-09-21. The design fits 6x4 as signed off, so the answer does not block
   anything.
   *Answer (2026-11-09 update and FAQ):* yes. 8x4 is confirmed for the March
   2027 shuttle as the maximum area per design, and Tiny Tapeout says the tile
   sizes are final. The page does not explicitly say that a smaller size is
   accepted; 6x4 is taken as valid because the rules give 8x4 as the maximum
   and the template's `info.yaml` (`4b1204ab`) and `tt-support-tools` still
   list it. The FAQ's assurance against re-hardening names 8x4 only. Moving to
   8x4 would mean a new floorplan and a full re-signoff with no RTL change to
   use the extra area, so TEMPO stays 6x4 unless the organisers' answer to
   (a) says otherwise.
   *Answer (reply received by 2026-11-19), to (a):* a 6x4 entry is accepted as
   it is; 8x4 is the maximum, not a requirement. TEMPO stays 6x4.
5. **Deadline time and timezone.** The announcement page, read 2026-10-26,
   gives only "January 18th, 2027" and says the final submission form will be
   added to that page closer to the deadline. At what time, and in which
   timezone, does the deadline fall? Until this was answered the plan worked to
   2027-01-17 (since 2026-12-27 it works to 2027-01-03).
   *Not answered by the 2026-11-09 update:* the page (read 2026-11-10) and
   the email give "January 18th, 2027" with no time or timezone. Asked again
   as (d) on 2026-11-11.
   *Answer (reply received by 2026-11-19), to (d):* 23:59 AoE on 2027-01-18,
   that is 2027-01-19 11:59 UTC. On 2026-12-27 Dave decided to submit by 2027-01-03,
   which replaces the plan's date of 2027-01-17.

## Limits to state plainly in the write-up

* Simulation only: every protocol result is RTL or gate-level simulation
  against Python peer models; nothing was run on silicon.
* `tools/tempo/rp2040_host.py` has not been run on hardware, and the USB
  bring-up checklist (`docs/USB_BRINGUP.md`) is not done.
* The firmware assumes exactly 50 MHz; its timing constants are fixed cycle
  counts (`fw/lib/tempo.inc`).
* A deselected design loses its SRAM; the program is reloaded after every
  select (`docs/info.md`).
* The layout was hardened with `tt-gds-action@ihp-cmos5l` (LibreLane
  3.1.0.dev3), not with the shuttle's `ttihp27a` flow: that flow with TEMPO's
  settings did not reproduce it (the trials of 2026-11-09), and what the
  `ttihp27a` precheck checked on 2026-11-11 is the existing layout.
* Confirmed by the organisers: that a 6x4 entry is accepted (question (a),
  reply received by 2026-11-19) and that the SRAM macro with modified views,
  under the foundry cell name, is accepted: the shuttle flow uses the GDS as
  submitted (question (b), reply received by 2026-11-20). A Tiny Tapeout portal
  submission is not required: the submission form says no separate Tiny
  Tapeout submission is needed (question (c), read 2026-12-27).
