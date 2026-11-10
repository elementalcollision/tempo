# How AI tools were used in TEMPO

> **Provenance of this document.** Every fact below is drawn from the
> repository history (git log and commit messages, `docs/STATUS.md`,
> `docs/spec/VERIFICATION.md`, `docs/MUTATION.md`, `formal/README.md`,
> `docs/RESEARCH.md`, `docs/lane-parallel-cosim-prompt.md`, `docs/COMPETITION.md`,
> `docs/data/dagger-slow-2026-10-26/report.md`, `docs/data/dagger-fpga-2026-11-10/report.md`, and the test files
> cited) as of commit `912f050` (2026-11-10). Dave Graham, the human author,
> reviews the facts before submission, in particular the list of what he
> decided (section 2). The git history records what was committed and by which
> model; it does not record conversations, so where a statement is about who
> decided something it says "per the project history".

<!-- Dave: please confirm the "what Dave decided" list -->

TEMPO was designed, implemented and verified with AI coding agents (Claude
models, run through Claude Code) working under one human author. This page
says which tools and models, what was delegated, what the human decided, how
the agents' work was kept independent and checked, and where it was wrong.
All verification results referred to are simulation results (RTL, generic-gate
and routed gate-level netlists) or formal proofs of the RTL; there are no
silicon results.

## 1. Tools and models

The only AI tool recorded anywhere in the repository is Claude (Anthropic),
used through Claude Code. Every commit carries a `Co-Authored-By` trailer
naming the model(s) of the session that produced it. Counts at `912f050`
(2026-11-10):

| Model (trailer) | Trailer lines | Commits dated (first to last) |
|---|---|---|
| Claude Fable 5.1 | 107 | 2026-09-15 to 2026-09-19 |
| Claude Opus 5 | 106 | 2026-09-18 to 2026-09-22 |
| Claude Opus 5.5 | 62 | 2026-09-23 to 2026-11-10 |
| Claude Sonnet 5 | 7 | 2026-09-27 to 2026-09-29 |
| Claude Sonnet 5.5 | 27 | 2026-09-29 to 2026-11-10 |
| Claude Haiku 5.5 | 9 | 2026-10-14 to 2026-11-10 |

There are 279 commits (2026-09-15 to 2026-11-10; 275 are not merges); every
one has at least one trailer (249 have one, 21 have two, 9 have three, hence
318 lines). **The author and committer of every commit is Dave Graham.**
Reproduce with
`git log 912f050 --format='%(trailers:key=Co-Authored-By,valueonly)' | grep Claude | sort | uniq -c | sort -rn`
(without the revision, later commits add lines; counting `^Co-Authored-By` in
the message bodies instead overcounts by one, because the body of `cb822b3`
has a line that begins with those words).

Read the counts with care. A trailer names the model(s) of a session, not a
sub-agent, and says nothing about how much of a commit is machine-written or
how much was reviewed; it is a record of tool use, not a measure of effort.
Sub-agents were used (for example, a local branch `usb-robust` is described in
`4b19440` as "Opus 5.5 design and critics, Sonnet 5 implementation and
reviews", and `03cf3db` is "squashed from local branch stretch3-integ"), but
only the squashed result is in the history.

## 2. What was delegated, and what Dave decided

**Delegated to AI agents** (per the project history):

| Area | What the record shows |
|---|---|
| Specification drafting | The PRD, ISA, microarchitecture, host protocol, verification plan and programming guide are the first commits (2026-09-15, `7d7515e`, `af65a33`, `189501a`); the ISA was written before any RTL. |
| Per-block RTL | Core, FIFO, CRC, system, timed-I/O, serializer and host blocks were each implemented from the contract with their own cocotb unit tests (commits of 2026-09-15; `docs/RESEARCH.md` §2b records "eight parallel agents writing spec-first tests"). `docs/spec/CHANGELOG.md` v0.1.1 credits "the sys-block implementer" with finding the opcode-encoding overflow. |
| ISS and toolchain | The cycle-accurate instruction-set simulator `tools/tempo/iss.py`, assembler, disassembler, host library and RP2040 driver (`dac7fb4`, 2026-09-15), later ported to a vectorised ISS and a C ISS for the lane-parallel sweeps. |
| Peer models | UART, SPI, I2C, USB, 10BASE-T, JTAG, SWD, PS/2, 1-Wire, CAN, LIN and WS2812 models in `test/tempo_tb/models/`, written from the standards and datasheets (see section 3); and, on 2026-11-10, SENT (`sent.py`) and DMX512 (`dmx512.py`), written from vendor application notes and secondary sources because the standards were not available (`d667b4e`, `cee4302`). |
| Firmware | All 27 examples in `fw/examples/` (up to `912f050`, 2026-11-10), from `blink.s` to the USB, 10BASE-T, CAN, I2C/SPI target, LIN, UART-to-I2C bridge, SENT and DMX512 firmware. Three were added on 2026-10-18: `uart_baud.s`, a UART whose baud rate the host selects (`f0ccb95`), `uart_i2c_bridge.s` (`3750dba`) and `lin_node.s`, a protocol in none of the plans (`dc90d87`); `ws2812.s` was rewritten on 2026-10-19 (`0670e19`). Two were added on 2026-11-10: `sent_tx.s`, an SAE J2716 SENT transmitter with a host-chosen tick in 24.8 fixed point (`d667b4e`), and `dmx512_tx.s`, a DMX512-A transmitter with every BREAK, MAB and gap set to the cycle (`cee4302`). Both commit messages record no RTL change, and that the peer model of each was written by an agent that did not see the firmware; `21ab454` records an Opus review of the first versions (section 5). |
| Tests and formal | Unit, system and firmware tests; the constrained-random co-simulation generator; the SymbiYosys properties, derived from the contract sentences in `ARCH.md` §6; and, on 2026-10-19 and 2026-10-20, the unbounded proofs of the FIFO, timed-output exactness, fixed instruction cost and thread isolation (`f119374`) and of the watcher (`4c99188`). |
| Mutation and sweeps | The RTL mutation campaign (`test/mutation/campaign.py`, with its `protocols` suite of 2026-10-19, `e21f23f`), the lane-parallel gate-level co-simulation (`lanes/`, scoped by `docs/lane-parallel-cosim-prompt.md`: goal, milestones with acceptance checks, pitfalls, working agreements) and its million-seed sweeps. |
| CI, scripts, docs | GitHub workflows, the hardening and equivalence scripts, `STATUS.md`, `AREA.md`, runbooks. That prompt file, `docs/RESEARCH.md` and `docs/RUNNER.md` were themselves committed with a Claude trailer (`Fable 5.1`), i.e. drafted with AI assistance. |
| Local Dagger harnesses | `scripts/dagger_slow.py` (`346c9f2`, 2026-10-26) runs the `tempo-slow` workflow on a local Dagger engine, with the workflow's own commands, and stops if they drift from the workflow file; its full run at `9697a2f` passed in 58 min 10 s (`docs/data/dagger-slow-2026-10-26/report.md`). `scripts/dagger_fpga.py` (`1715bbe`, `10dd24b`, 2026-11-10) runs the FPGA fit check and a 50 MHz place-and-route sweep (`docs/data/dagger-fpga-2026-11-10/report.md`): TEMPO does not fit the iCE40UP5K (10543 of 5280 logic cells), and ECP5 speed grade 8 with `synth_ecp5 -cmp2softlogic` closes 50 MHz on every seed (25k 50.0 to 58.3 MHz). The FPGA work is synthesis and place-and-route only; no board was used. |
| Flow trials and status records | The two trials of the official `ttihp27a` flow and what they showed (`5fc11f9`, `85640b5`), the organisers' update and FAQ (`17b1afb`), the GDS dry run and `tempo-slow` records of 2026-10-26 (`8a02915`, `1dfd224`), the record that the organiser email was sent (`40b15ed`), the SENT and DMX512 documentation (`ac6a1bd`) and the status of 2026-10-27 (`293d57b`) are commits with Claude trailers (Opus 5.5 on all of them, Sonnet 5.5 on `17b1afb` and `8a02915`); the commit messages cite the run numbers, job times and artifact sizes they record. What the trials showed is a flow-configuration finding, not a TEMPO defect: the first trial failed in placement ([DPL-0036], run 42700519007) because LibreLane 3.1.0.dev4 changed the default `SYNTH_STRATEGY` from `AREA 0` to `DELAY 4` and `src/config.json` does not set it, so the cell area rose from 345,828 to 430,015 um^2 and the placement utilisation from 56.8 % to 69.0 %, above `PL_TARGET_DENSITY_PCT` 65; the second trial, with `AREA 0` on the trial branch only (run 42702325196), placed and routed but failed setup in the `nom_slow_1p08V_125C` corner against the 17 ns implementation target; nothing changed in TEMPO, pinning `AREA 0` would be a change to the frozen `src/config.json`, which the commit leaves to Dave, and `ihp-cmos5l`, the flow of the signoff, passed end to end at `v0.3-signoff` and in the dry run of 2026-10-26 (run 40328753431). |

**Decided by Dave** (per the project history; the repository records these as
outcomes, not as discussions):

| Decision | Where it shows |
|---|---|
| The architecture and its freeze: "time is an operand", two barrel threads, SPI host port; PRD "architecture frozen" and ISA v0.1 frozen 2026-09-15, changes only through `docs/spec/CHANGELOG.md` with assembler, ISS and RTL updated together | `docs/prd/PRD.md`, `docs/spec/ISA.md`, `docs/spec/CHANGELOG.md` |
| Sign-off choices: which hardened result becomes the submission (`v0.2-signoff` from sprint-6h, then `v0.3-signoff` = `42399f0`, 2026-09-21, the dens65clk17 settings), and keeping hold margins 0.30/0.25 after sprint-6i did not route | `docs/STATUS.md`, `docs/spec/AREA.md` |
| Freezing the RTL at sign-off: `git diff 42399f0 HEAD -- src info.yaml macro` is empty, so everything done after 2026-09-21 (all the stretch and October firmware) is firmware, tests and documentation on the unchanged hardware | git |
| Infrastructure: the self-hosted CI runner on the M4 Mac mini because GitHub-hosted runners cannot finish the hardening inside their 6-hour cap; the use of the Mac mini and a RunPod CPU pod for flow variants | `docs/RUNNER.md`, `eb4832e`, `docs/RUNPOD.md` |
| Scope and priorities: UART, SPI, I2C first; then USB low-speed, 10BASE-T, JTAG/SWD, PS/2, 1-Wire, CAN; and, after the organisers' FAQ, controller and target roles for SPI and I2C and 100/400 kHz for I2C | `docs/prd/PRD.md`, `7125c5f`, `80204d4` |
| What to merge: all 279 commits (up to `912f050`, 2026-11-10) are Dave's; some agent branches were squashed into single commits, in one case because "some of its intermediate commit messages contain claims later corrected" | `4b19440`, `03cf3db` |
| Submission steps: the sign-up form, the correspondence with Tiny Tapeout about the precheck, and when the repository goes public (the January order, decided 2026-10-26); that the five questions went to the organisers on 2026-10-26 | `docs/COMPETITION.md`, `docs/tt-precheck-message.md`, `docs/STATUS.md` |
| The two trials of the official `ttihp27a` flow on the branch `trial/ttihp27a`, approved 2026-11-10 (the second with `SYNTH_STRATEGY` `AREA 0` on the trial branch only), and what is left of it; the GDS dry run on `main`, approved 2026-10-26 | `docs/COMPETITION.md`, `docs/STATUS.md`, `17b1afb` |

## 3. How independence was enforced

1. **Separate agents for the RTL and for the golden model.** Per the README,
   each block "was implemented from the contract by a different agent than the
   one that wrote the golden model" (the earlier text of VERIFICATION §6 added
   that the integrator wrote the co-simulation harness from the ISS). The RTL
   and the ISS are two implementations compared on constrained-random programs
   (`docs/spec/VERIFICATION.md` §3). Fourteen ISS-vs-RTL disagreements were
   found in the first extension (§8: the RTL was right each time, one of the
   fourteen was a spec inaccuracy) and twelve more entries (15 to 26) by the
   lane-parallel sweeps and their reviews. Each was resolved by correcting the
   ISS, the generator or the spec text, except entry 23 (a reserved
   configuration), which is recorded and left; the RTL has not changed since
   sign-off.
2. **Peer models written from the standards, not from the firmware.**
   `usb.py` from USB 2.0, `eth10.py` from IEEE 802.3-2008 clause 14, `can.py`
   from ISO 11898-1, `onewire.py` from Maxim AN187, `ps2.py` from the IBM PS/2
   Hardware Interface Technical Reference, I2C monitors from UM10204 (README,
   `docs/STATUS.md`, `80204d4`). The exceptions are `sent.py` and `dmx512.py` of
   2026-11-10: the SAE J2716 and ANSI E1.11 standards were not available, so
   the commit messages record vendor application notes that cite J2716 and
   secondary sources on E1.11 (`d667b4e`, `cee4302`). Tests are pinned to the
   standard's floor, not to the implementation: when the USB firmware needed
   100 to 200 cycles between packets, the test that asserted a 150-cycle
   firmware floor was replaced by an acceptance matrix against USB 2.0's
   2-bit-time limit (`ef8e4d8`).
3. **Adversarial reviewers.** Agents tasked with finding faults in finished
   work rather than confirming it; they are named in the commit messages, for
   example three reviewers on the lane harness (`021a91e`), two reviews of 13
   and 10 agents (`f748809`), three on the vectorised ISS that diffed all 85
   instruction handlers (`4f69130`), the "adversarial verification of
   fastiss" (findings 0 to 14, `d1530cc` and the commits around it), an Opus
   review of the first SENT and DMX512 firmware (`21ab454`) and two Opus
   reviews of `scripts/dagger_fpga.py` that re-derived its numbers from the
   raw logs (`1715bbe`, `10dd24b`).
4. **Mutation testing, to check the tests themselves.** 46 planted RTL faults;
   44 of the 45 that are not proven equivalent are killed, and the gaps found
   led to three new unit tests and two arbiter properties (`docs/MUTATION.md`,
   VERIFICATION §4b). The same catalogue run against the lane-parallel
   co-simulation kills 33 of 45 on the generic netlist, a measured limit of
   that harness. The `protocols` suite added on 2026-10-19 (`e21f23f`) runs
   the twelve protocol test modules against their peer models under Icarus;
   it also kills 33 of the 45 (73%, a separate measurement), against 13 for
   `test_firmware` alone, which is the campaign's `firmware` column.
   17 of those 33 are killed by no other simulation suite, its 12 survivors are
   in classes the firmware cannot see, and the any-suite figure stays 44 of 45.
   Since the campaign re-ran its formal column with the watcher proof on
   2026-10-20 (`d67f5d4`; the proof is `4c99188`), the formal column covers 23
   mutants and kills all 23 (18 of 18 before). The October firmware has its
   own mutants, planted as text replacements and required to fail their
   designated check while the unmutated text passes: 34 for SPI (21 + 10 + 3),
   28 + 22 in the I2C target and controller ISS tests (`80204d4`), 7 killed
   mutants in the 10BASE-T receive tests (`b63cf39`), 35 for the UART at a
   host-selected baud rate (`f0ccb95`), 42 for the bridge and 10 more after its
   rate fix (`3750dba`, `9b6481b`), 53 for LIN (`dc90d87`), 11 for the I2C
   controller's rate-change fix (`920ccb2`), and an 85-mutant kill matrix for
   the WS2812 driver beside 59 mutants of its peer model, all killed
   (`0670e19`), and, on 2026-11-10, 45 for SENT and 46 for DMX512 in the first
   versions (`d667b4e`, `cee4302`) and 48 and 51 after the review, all killed
   (`21ab454`).
5. **Defects pinned rather than forgotten.** The three defects of the first
   I2C controller are pinned on a frozen copy
   (`test/tempo_tb/tests/data/i2c_master_v1.s`), and the rate-change defects
   of the controller and the bridge on frozen copies of the previous firmware
   (`920ccb2`, `9b6481b`); reviewed constants are pinned in
   `test_eth10_rx_static.py`; known-bad existing behaviours stay as strict
   expected failures (98 of them in the run recorded in `80204d4`).
6. **Different representations checked against each other.** The Icarus RTL
   co-simulation compares the ISS with the RTL on a few hundred seeds; the
   lane-parallel sweeps compare the ISS with the generic-gate netlist and the
   routed `v0.3-signoff` netlist (the same compared state on 1,200,000
   programs, `docs/STATUS.md`). Sweep mismatches were each classified, and a
   class was confirmed on the RTL under Icarus before it was accepted as an
   ISS error.
7. **Proofs for every run length, checked by planted faults.** On 2026-10-19
   and 2026-10-20 the FIFO and the timed-output exactness property, the fixed
   instruction cost and the core-level thread isolation (given disjoint memory
   and thread-independent unit answers) were proven unbounded by k-induction
   or ABC PDR (`f119374`), and so was the watcher of ISA 4.6 in two
   formulations, direct assertions per ISA sentence and a reference model
   written from the ISA text and clocked beside the RTL (`4c99188`). Both
   watcher formulations are written from the ISA text, not from the RTL;
   strengthening invariants are asserted, none assumed; registers the ports do
   not show are read through Yosys `expose`, with an equivalence check that it
   changes nothing; `src/` is untouched. Each proof holds within the
   environment its job states (`formal/README.md`). The proofs are themselves
   tested with faults on scratch copies of the RTL: 124 mutants for the
   watcher and 20 for the cost and isolation properties, with every verdict as
   expected.

**Limit of this independence.** All the agents were Claude models. Separate
sessions, separate inputs and separate instructions reduce the chance of one
misreading being copied from RTL to model, but they do not make the errors
statistically independent the way different tool families would. That is why
the checks that do not rely on a model's judgement matter most: the standards
as the source of the peer models, formal proofs, gate-level simulation and
mutation results.

## 4. The multi-agent workflow used in October

For the October firmware (10BASE-T receive clock recovery, the SPI target and
register device, the I2C controller and target) each piece went through the
same pipeline. The commit messages of `7125c5f` and `80204d4` state
"Design: two independent designs judged and merged by Opus; implementation
reviewed by Opus" (`b63cf39` says "judged by Opus", without "merged"); their
trailers are Opus 5.5, Sonnet 5.5 and Haiku 5.5 (the Haiku trailer appears on
these three commits, on three later ones, `680a7b3`, `c9023c3` and `0670e19`,
and on three of 2026-10-26 and 2026-11-10, `cb822b3`, `d667b4e` and
`cee4302`). The commit messages after `80204d4`, up to `9697a2f`, record no design,
judge or review stage, so this page does not claim the pipeline for the UART
baud-rate, bridge, LIN and WS2812 firmware, the rate-change fixes or the
mutation and formal work. The later commit messages record a stage here and
there, not the pipeline: an Opus review of the first SENT and DMX512 firmware
(`21ab454`) and of `scripts/dagger_fpga.py` (`1715bbe`, `10dd24b`), and, for
`cb822b3`, the roles of the three models in the refresh. None records two
independent designs or a judge, so this page does not claim the full pipeline
for the SENT and DMX512 firmware either.

| Stage | What happens | Recorded in the repository |
|---|---|---|
| 1. Fact sheet | A fast model extracts a cited fact sheet (standard sections, timing tables, device behaviour) so that every later stage works from the same sourced numbers | Not recorded stage by stage; the citations show in the results, e.g. UM10204 Table 11 timing at 50 MHz in `80204d4` |
| 2. Two independent designs | Two designs produced separately from the fact sheet | "two independent designs" in all three commit messages |
| 3. Judge | A stronger model compares the designs, checks claims against the primary sources and re-runs the decisive experiments, then chooses or merges | "judged by Opus" (`b63cf39`), "judged and merged by Opus" (`7125c5f`, `80204d4`) |
| 4. Implementation | Implementers write firmware, models and tests, with the mutants of section 3 | trailers; the tests themselves |
| 5. Final adversarial review | A reviewer tries to break the result | "implementation reviewed by Opus"; the defects it found are in section 5 |

**STOP rules.** The workflow's stop rules forbid retuning constants or
loosening assertions to get green; a step stops and reports instead. What the
repository records of them is
`test_eth10_rx_static.py` ("a change to any of them must go through the design
review (SPEC section 11 stop rule) ... it is NOT to be retuned to make a test
pass"; the design specification itself is not in the repository) and the
working agreement in `docs/lane-parallel-cosim-prompt.md`: "never adjust a
model to make a comparison pass without a finding that says which side was
wrong and why."

<!-- Dave: stages 1 and 3 (fact sheet; judge re-running experiments) are described from the workflow, not from the git history; please confirm -->

**This refresh.** The page was brought up to `9697a2f` on 2026-10-26 by a
workflow in which Claude Haiku 5.5 extracted cited facts, Claude Sonnet 5.5
wrote the text, Claude Opus 5.5 reviewed it for traceability to a file, a
commit or a command, and Claude Opus 5.5 orchestrated the run; the message of
`cb822b3` records those roles. In the work from 2026-10-26 to 2026-11-10,
Claude Haiku 5.5 extracted facts where it was used (its trailer is on
`cee4302` and `d667b4e` as well as `cb822b3`); in the nine commits with a
Sonnet 5.5 trailer, Claude Sonnet 5.5 wrote and implemented and Claude Opus
5.5 reviewed and orchestrated; the other nine (six documentation commits,
among them the flow-trial records `5fc11f9` and `85640b5`, and three merges)
carry only an Opus 5.5 trailer (an Opus 5.5 trailer is on every one of the 18
commits of the period and a Sonnet 5.5 trailer on nine: `cb822b3`, `8a02915`,
`346c9f2`, `17b1afb`, `1715bbe`, `10dd24b`, `d667b4e`, `cee4302` and
`21ab454`). The page was brought up to
`912f050` on 2026-11-10 by the same kind of workflow. Like stages 1 and 3,
this is described from the workflow, not from the git history. The commits of
the earlier refresh (`cb822b3`) are in the counts of section 1; the commits of
this refresh are not.

## 5. Defects found by tests and by AI review

All are in the repository history; the first column gives the source. Where
the commit says a review found a defect, the row says so; the others were
found by the tests, models or bring-up the agents ran, or the commit does not
say how.

| Source | Defect | Fix |
|---|---|---|
| `def3909`, CHANGELOG v0.1.1 (2026-09-15) | The 6-bit opcode field could not hold opcodes 0x40 to 0x56; found by the sys-block implementer | Group opcodes SER/CRC/SYS with a sub-opcode field |
| VERIFICATION §7; `3080f82` | Uninitialised-memory X in co-simulation; the RDTIME one-cycle phase offset; the serializer word lifecycle | Zero-filled simulation memory; ISS start phase calibrated; word stays in flight until its last bit is sampled |
| VERIFICATION §8, entries 1 to 14 (2026-09-17) | ISS modelling errors against the RTL: the output register stage (t+3 not t+2), serializer master-clock gating, receive decode, `SSTOP` semantics and others | ISS corrected; ISA.md 4.6 and 4.7 now state the rules |
| VERIFICATION §8, entries 15 to 26 (2026-09-24/25) | Serializer receive and transmit cases, the pop stamp outliving a host `time_rst`, power-on MSB-first, CRC configuration order, `f=1` corners; entries 19 to 22 and the defect in 15's fix were found by reviewing the fixes | ISS and its two ports fixed; reproducers in `tools/tempo/tests/cosim_findings.py` |
| `021a91e` (review) | Lane harness: one of 12 verified findings could have changed a result (`whatif --json` rebuilt programs with default settings) | Fixed with tests; the compiler reviewer also fuzzed 4,000 random netlists against an independent interpreter and found no difference |
| `f748809` (review) | Eleven liveness and reporting defects in the sweep pipeline (a dropped result, a pipe shared by workers that could hang, orphaned workers) | Fixed with tests; no result differences |
| `d1530cc` and the commits around it (adversarial verification) | fastiss (C ISS): a decode table in a header field let a raw write move a thread's PC | Table built once at load; alignment checks |
| `ef8e4d8` | USB firmware validated a packet only after fully processing the previous one, so the capture re-armed 100 to 200 cycles after the host's SE0-to-J, above the 67 cycles USB 2.0 allows | Receive path re-architected; a test matrix at the spec floor |
| `03cf3db` (found during bring-up) | Five 1-Wire firmware defects, including a CONVERT deadline compare across the `TIME` wrap; CAN receive data corrupted at DLC 1/2/3/5/6/7 | Fixed, each pinned by a regression test; RX data checked at every DLC |
| `b63cf39` | 10BASE-T receive anchored once per frame and worked only because the test source shared the DUT clock (modelled tolerance -9/+16 ppm on a 1518-byte frame) | Clock recovery on thread 1; an independently clocked sender in the peer model (modelled range about -780/+605 ppm against the +/-200 ppm needed) |
| `7125c5f` | `spi_master.s` corrupted read data at P <= 44 (CPHA 1) and P <= 22 to 28 (CPHA 0), at any rate when C2H was not drained during a transfer over 4 bytes, and glitched CS low at boot | Whole frame buffered; exact for every even P from 6 to 100 (ISS) |
| `8f9c00d` (review) | ISA.md listed `SIN` among the `TO` writers; the RTL and the ISS never do. Found by the SPI-target design review | Doc corrected to ISA v0.1.4; hardware, ISS and assembler unchanged |
| `80204d4` | I2C controller v1: a data NACK left unsent words that ran as a descriptor; a stale cursor after a blocking `POP` gave 6-clock set-up; 1-clock SCL runts on reads. A signed-compare wrap bug in the draft's ACK-polling test (a 43 s NACK window) was found in review | v2 and fixed target; v1 kept and pinned by tests |
| `c9023c3` (2026-10-17) | The MicroPython host driver for the demo board sampled MISO after raising SCK, so every byte was read one bit late (the ID read back as a8 8a 9a a0 instead of "TEMP"); it also targeted the wrong board and pins and never reset the design with the clock running | Driver fixed; 70 unit tests against a model of the host-port slave (the old driver fails 61) and 8 RTL tests of the real driver against the host port; the commit records that it was not yet run on the board or under a MicroPython interpreter |
| `920ccb2` (2026-10-18) | `i2c_master.s` v2 (`80204d4`) timed two bus intervals from the wrong rate when consecutive descriptors used different rates: the bus free time after a STOP came from the rate that ended (120 to 160 clocks against 235 for Sm tBUF after a 400 kHz or 1 MHz transaction followed by 100 kHz), and a repeated START took its low phase, tSU;STA and tHD;STA from the new rate. The original tests had checked mixed-rate chains against the looser rate only | The controller keeps the rate that last left the bus; a rate-aware monitor over every ordered pair of Sm, Fm, Fm+ and a custom word; the previous firmware (`test/tempo_tb/tests/data/i2c_master_v2.s`) fails the new tests; 11 mutants of the fix killed |
| `9b6481b` (2026-10-18) | `uart_i2c_bridge.s` took tSU;STA and tHD;STA at a repeated START from the new command's rate: a held 100 kHz transaction followed by a 400 kHz repeated START gave 55 and 70 clocks against Sm 235 and 200. `920ccb2` had listed this as not done for the bridge | The larger of the held and the new rate's constants is used for both, as `i2c_master.s` does since `920ccb2`; a rate-aware check over every ordered rate pair; edge identity against the frozen previous bridge (`test/tempo_tb/tests/data/uart_i2c_bridge_v1.s`); 10 new mutants (52 in all) killed |
| `0670e19` (2026-10-19) | `ws2812.s` had been assembled but never run against a behavioural test. Checked against the WS2812 and SK6812 datasheets (third-party hosted copies), the 30-line driver had six defects: a waveform outside the WS2812 and WS2812B-V5/V6 windows (T1L 440 < 450 ns), a 60 us latch that met only the 50 us parts, a first deadline taken before the first `POP`, a late host word never resynchronised, a silence of about 2^31 cycles that wedged it for up to 43 s, and a bare run after `HALT` that executed about 1,000 `NOP`s first | Driver rewritten (110 lines, 43 words); a passive peer model written from the datasheets (seven part profiles, 59 mutants of the model killed); an 85-mutant kill matrix for the firmware; 10 RTL tests (Icarus 10 of 10; gate level on the `v0.3-signoff` netlist 9 passed, 1 skipped) |
| `f119374` (2026-10-19) | The timed-output exactness assertion in `formal/tio/outt_exact.sby`, read literally, is false 2^31 cycles after the deadline, when the signed difference wraps; a bounded run never reaches that point. The statement of the property was wrong, not the RTL | The unbounded build states "unchanged through cycle T" with a ghost flag `pastT`; the bounded build keeps the original text |
| `21ab454` (2026-11-10, found by an Opus review of the first SENT and DMX512 firmware) | Contract statements that held only in part: the SENT feed boundary depends on the parity of the sync fall's cycle; the SENT configuration was copied as soon as the previous message was queued, not at a fixed point before the sync fall; the DMX512 start code was read right after the previous packet was queued, not at a fixed point before its start bit; and the SENT model's LOW_SHORT allowance flagged a correct 127.1992-cycle tick | Each is a fixed read, configuration or cut-off point with a wait before it, measured and pinned from both sides on the ISS (the feed boundary three-sided: 47 sent, 45 not, 46 by parity) and tested on the RTL; the model allowance includes the error of a tick measured from a 56-tick pulse, with a self-test over every 1/256 fraction of two ticks; mutants for every new wait (48 SENT, 51 DMX512) all killed; no RTL change |
| `1715bbe` (2026-11-10, found by an Opus review) | Two bugs in `scripts/dagger_fpga.py`: the published source list, and a TIMING FAIL label that a router failure could get | Both fixed; no number changed |

Wrong claims were also made along the way, and the repository records their
correction. An earlier USB diagnosis blaming a CRC5/serializer/RTL
interaction was a firmware bug (`docs/spec/VERIFICATION.md` section 4; the
stretch-protocols record under "Closed items (record)" in `docs/STATUS.md`); the
intermediate commit messages on the USB branch contained claims later
corrected, which is why that branch was squashed (`4b19440`); a fastiss
paragraph in VERIFICATION was corrected after review (`7e7c278`).

## 6. Limits and safeguards

* **All results are simulation or formal proof.** RTL runs are under Icarus
  (the reference simulator) or Verilator (per-push CI, with equivalence checks
  against Icarus, VERIFICATION top matter); gate-level runs use the routed
  `v0.3-signoff` netlist, and `docs/STATUS.md` says suite by suite what ran
  there (for example `test_fw_onewire` runs 3 of its 10 tests at gate level and
  `test_rp2040_host_rtl` is not run there). Protocols are shown against Python
  peer models, not real USB hosts, keyboards, 1-Wire devices, LED strips, CAN
  transceivers, SENT receivers or DMX512 fixtures. The FPGA figures
  (`docs/data/dagger-fpga-2026-11-10/report.md`) are synthesis and
  place-and-route only; no board was used. The formal proofs, the unbounded
  ones among them, are of the RTL, not of the netlist, and each holds within
  the environment its job states
  (`formal/README.md`). No silicon.
* **Humans decided merges.** Agents worked on local branches and in sessions;
  what entered the history was committed by Dave Graham, sometimes squashed
  to drop unreliable intermediate claims.
* **Numbers must come from logs.** Commit messages quote the runs they come
  from (host, simulator, counts); documents say when a figure is a model
  result ("modelled", "measured on the ISS") and what was not run. The
  working agreement for sweeps is to report results as they are, including
  every mismatch.
* **A coverage gap.** The cocotb functional-coverage plan is not implemented
  (VERIFICATION §5); mutation testing and the ISS-side coverage report stand in
  for it.
* **Common-mode risk** is described in section 3.
