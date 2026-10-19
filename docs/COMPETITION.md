# Competition checklist

Current as of 2026-10-18 (repo at `c9023c3` plus the 2026-10-18 work of branch `open-items`: the UART at any baud rate, the UART-to-I2C bridge, the LIN responder and the repository clean-up).
Sources: the Jane Street announcement
(<https://blog.janestreet.com/protocol-emulator-asic-competition/>, read
2026-09-15) and the organisers' FAQ email of 2026-10-10 (the email itself is
not in this repo; the owner holds it). Questions go to
asic-competition@janestreet.com.

## Dates and format

| Item | Value | Status |
|---|---|---|
| Sign-up form (updates; the final submission link will come through it) | <https://docs.google.com/forms/d/e/1FAIpQLSeF7fq756MegxZRQxotBwUJYZx-cL9MrGjxV0z4uD_J0sADxQ/viewform> | done (Dave, by 2026-09-18); not a commitment, just for updates |
| Template and size | `ttihp-verilog-template` branch `cmos5l`, `tiles: "6x4"` | done (`info.yaml`) |
| Submission deadline | **2027-01-18** | open |
| Submission form | sent later by the organisers | waiting |
| Announcement of selected designs | early February 2027 | – |
| Fabrication | March 2027 CMOS5L shuttle, about 4 designs | – |
| Winners receive | the Tiny Tapeout ETR demo board (RP2350 host), per the FAQ | – |
| 8x4 tile option (+30 % area) | watched since the original post; nothing relayed from the 2026-10-10 email | ask (below) |

The design is 6x4 tiles and is frozen: the RTL signed off as tag
`v0.3-signoff` (`42399f0`, 2026-09-21), and `git diff v0.3-signoff HEAD --
src info.yaml macro` is empty (checked 2026-10-16). Everything added since
(USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire and CAN firmware, the SPI target and
register device, the I2C controller and EEPROM target, the UART at any baud
rate, the UART-to-I2C bridge, the LIN responder and the WS2812 driver
rewrite) is firmware, tests and docs only.

## Judging criteria (FAQ order) and where each is answered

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
| Passing GDS and precheck | tag `v0.3-signoff`, GDS workflow run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696): hardening, RETRACE LVS, gate-level tests, precheck 9/9, viewer all pass (`docs/PRECHECK.md`, `docs/STATUS.md`) | done on the tag; **re-run in January and keep the artifacts (below)** |
| Architecture docs | `docs/spec/ARCH.md`, `README.md`, `docs/spec/AREA.md` | done |
| ISA docs | `docs/spec/ISA.md`, `docs/spec/CHANGELOG.md`, `docs/spec/HOST.md`, `docs/spec/PROGRAMMING.md` | done |
| Assembler and toolchain with examples | `tools/tempo/` (assembler, disassembler, cycle-accurate simulator, host library), `fw/examples/` and `fw/README.md`; the examples ship as `.s` sources, built with `python -m tools.tempo.asm fw/examples/<name>.s -o build/<name>.bin` | done |
| Verification write-up | `docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `docs/STATUS.md`, [`docs/WRITEUP.md`](WRITEUP.md) | WRITEUP.md in progress (2026-10-16) |
| Description of AI tool use | [`docs/AI_USAGE.md`](AI_USAGE.md) | in progress (2026-10-16) |
| Datasheet | `docs/info.md` (Tiny Tapeout publishes it): clock, power and reset, a two-thread demo, external pins and parts | done (refreshed 2026-10-16) |
| Public repository | github.com/elementalcollision/tempo is private | **TODO (Dave)**, see the order below |
| Tiny Tapeout portal submission | not done | **TODO (Dave)**; question for the organisers below |

## Open owner items

1. **GDS artifact expiry, 2026-12-20.** The GitHub Actions artifacts of
   the `v0.3-signoff` run (2026-09-21) expire on that date (they were made
   under the old 90-day retention). The repository's retention was raised to
   400 days, the maximum for a private repository, on 2026-10-18. That covers
   runs made from then on, not this run; a public repository is limited to
   90 days. Before 2026-12-20, download the
   GDS, LEF, netlist, precheck and LVS logs and attach them to a GitHub
   Release (item 3) so they outlive Actions retention.
2. **Final GDS run in January.** Re-run the full `gds` workflow (hardening,
   LVS, gate-level tests, precheck, viewer) on the commit that will be judged,
   at least a few days before 2027-01-18. First check the hardware is still
   frozen: `git diff v0.3-signoff HEAD -- src info.yaml macro` must be empty,
   otherwise the signoff evidence no longer applies. The job takes about
   2 hours on the self-hosted runner (`docs/RUNNER.md`).
3. **GitHub Release.** Tag the submission commit and publish a Release with
   the GDS, the layout viewer link (<https://elementalcollision.github.io/tempo/>),
   the precheck log and a pointer to `docs/WRITEUP.md`.
4. **Runner removal before going public.** The `gds` job runs on the
   self-hosted runner `mini-orb-tt` (`docs/RUNNER.md`), and a self-hosted
   runner executes whatever the triggering workflow contains. The plan is to
   deregister it after the final GDS run and before the repository goes
   public. A GitHub-hosted runner would then have to run the GDS job:
   `docs/STATUS.md` projects 5 to 5.5 h on a public 4-core runner against the
   6 h cap (a projection, not a measurement), so do the January run (item 2)
   on the self-hosted runner first and change `runs-on` in
   `.github/workflows/gds.yaml` when it goes. If the runner stays instead,
   keep the restrictions in the security note of `docs/RUNNER.md` (`v*` tags
   and manual dispatch only, no `pull_request` triggers).
5. **Make the repository public** (Apache-2.0, already licensed) after the
   runner is gone and the Release is published; before 2027-01-18. Check the
   README links and the badges resolve for an outside reader. Run the
   publish-safety check first: the tracked tree must name no home directory,
   no build-host address or login and no secret. It is clean except `lanes/`
   (frozen during this work): `lanes/fleet.py` and `lanes/remote.sh` default to
   the tailnet address and login of the build host, `lanes/netlist.py` to a
   home-directory PDK path and `lanes/retrace_netlist.py` to a home-relative
   repo path (`docs/STATUS.md`, "Repository hygiene"). The scripts elsewhere
   read their settings from the untracked `scripts/local.env`. Publishing also
   publishes the whole git history, with its one author identity.
6. **Submit** through the form the organisers send, and through the Tiny
   Tapeout portal if that turns out to be required.
7. **Finish the judge-facing docs** and have the owner read them:
   `docs/WRITEUP.md`, `docs/AI_USAGE.md`. Every claim must trace to the
   repo; no silicon result is claimed.

## Questions for the organisers

1. **Tiny Tapeout portal submission.** Is a submission through the Tiny
   Tapeout portal required in addition to the Jane Street form, and by when?
   (`README.md` lists it as still to do.)
2. **Patched same-name SRAM macro.** `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/`
   is the IHP macro with its Metal4 power straps extended (`extend_pdn.py`,
   that directory's `README.md`), under the foundry cell name. Does the final
   shuttle flow accept it, or substitute its own copy? The power grid and its
   connection to the macro are described in `docs/PRECHECK.md` and
   `docs/spec/AREA.md`.
3. **The cut-off FAQ bullet** of 2026-10-10 (owner to quote it): what is
   frozen at the deadline, the tag, the default branch or the form
   submission, and whether later pushes (docs, firmware) count.
4. **8x4 tiles.** Is the larger option still planned? The design fits 6x4
   as signed off, so the answer does not block anything.

## Limits to state plainly in the write-up

* Simulation only: every protocol result is RTL or gate-level simulation
  against Python peer models; nothing was run on silicon.
* `tools/tempo/rp2040_host.py` has not been run on hardware, and the USB
  bring-up checklist (`docs/USB_BRINGUP.md`) is not done.
* The firmware assumes exactly 50 MHz; its timing constants are fixed cycle
  counts (`fw/lib/tempo.inc`).
* A deselected design loses its SRAM; the program is reloaded after every
  select (`docs/info.md`).
