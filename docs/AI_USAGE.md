# How AI tools were used in TEMPO

> **Provenance.** This page was drafted by an AI model from the repository's
> records (git history, `docs/STATUS.md`, `docs/MUTATION.md` and the files
> cited) and is reviewed by Dave Graham before submission. The history records
> what was committed and by which model, not conversations, so statements about
> who decided something say "per the project history".

**Summary.** AI agents (Claude models, run through Claude Code) wrote the
drafts of the specifications, the RTL, the golden model, the firmware, the
tests, the formal proofs and these documents. One human, Dave Graham, set the
architecture and scope and made every sign-off, merge and submission decision.
All results are simulation results or formal proofs; there is no silicon.

Counts are those of `main` at `721cb9d` (2026-11-11), except where a row or paragraph carries a later date; the commit and trailer counts of section 1 are those of 2026-12-27. The later work (2026-11-12 to 2026-11-15) has been merged into `main` since.

## 1. Tools and models

Claude (Anthropic), through Claude Code, is the only AI tool recorded in the
repository. Seven Claude models appear between 2026-09-15 and 2026-12-27:
Fable 5.1, Opus 5, Opus 5.5, Sonnet 5, Sonnet 5.5, Haiku 5.5 and, from
2026-11-11, Fable 5.2. Every commit that is not a merge carries a
`Co-Authored-By` trailer naming the model or models of the session that
produced it; four of the eight merge commits carry none.

| Model (trailer) | Trailer lines | Commits dated (first to last) |
|---|---|---|
| Claude Fable 5.1 | 107 | 2026-09-15 to 2026-09-19 |
| Claude Opus 5 | 106 | 2026-09-18 to 2026-09-22 |
| Claude Opus 5.5 | 65 | 2026-09-23 to 2026-11-20 |
| Claude Sonnet 5 | 7 | 2026-09-27 to 2026-09-29 |
| Claude Sonnet 5.5 | 30 | 2026-09-29 to 2026-11-20 |
| Claude Haiku 5.5 | 9 | 2026-10-14 to 2026-11-10 |
| Claude Fable 5.2 | 128 | 2026-11-11 to 2026-12-27 |

The table is counted at `5240501` (2026-12-27), the commit before the one
that wrote it. There are 414 commits (406 are not merges). 377 have one
trailer, 24 have two, 9 have three and 4 have none (four merge commits of
2026-11-12), hence 452 lines. Dave Graham is the author and committer of
every commit. At `721cb9d` (2026-11-11), the reference of the rest of this
page, there were 293 commits and 333 lines.

A trailer names the model of a session. It says nothing about effort, how much
of a commit is machine-written, or whether anyone reviewed it. Sub-agents were
used, but only the squashed result is in the history (`4b19440`, `03cf3db`).
On 2026-12-27 read-only sub-agents on Claude Opus, Sonnet and Haiku models
audited the documents and one Fable 5.2 session made every edit; the
sub-agents made no commit, so no trailer names them.
Reproduce the table with
`git log 5240501 --format='%(trailers:key=Co-Authored-By,valueonly)' | grep Claude | sed 's/ <.*//' | sort | uniq -c`.

## 2. What was delegated, and what Dave decided

**Delegated to AI agents** (per the project history):

| Area | Fact and pointer |
|---|---|
| Specifications | PRD, ISA, microarchitecture, host protocol and verification plan are the first commits of 2026-09-15 (`7d7515e`, `af65a33`, `189501a`); the ISA precedes any RTL. |
| RTL | Each block was written from its contract with its own cocotb unit tests (2026-09-15; `docs/RESEARCH.md` §2b). |
| Golden model and toolchain | The instruction-set simulator (ISS) `tools/tempo/iss.py`, assembler, disassembler, host library (`dac7fb4`); later a vectorised and a C ISS. |
| Peer models | Python models of UART, SPI, I2C, USB, 10BASE-T, JTAG, SWD, PS/2, 1-Wire, CAN, LIN, WS2812, SENT and DMX512 in `test/tempo_tb/models/`. |
| Firmware | All 28 programs in `fw/examples/`, from `blink.s` to USB, 10BASE-T, CAN, LIN, SENT (transmit and receive) and DMX512; no RTL change for any of them. |
| Tests and proofs | Unit, system and firmware tests; random co-simulation; the SymbiYosys proofs (`f119374`, `4c99188`). |
| Mutation and sweeps | The RTL mutation campaign (`test/mutation/campaign.py`); the lane-parallel gate-level co-simulation in `lanes/` (scoped by `docs/lane-parallel-cosim-prompt.md`) and its million-seed sweeps. |
| CI, scripts, documents | Workflows, hardening and equivalence scripts, `docs/STATUS.md`, `docs/spec/AREA.md`, runbooks, this page. |
| Flow trials and status records | Records of the hosted-flow trials, the dry run and the organiser correspondence: see `docs/STATUS.md`. |

**Decided by Dave** (the repository records outcomes, not discussions):

| Decision | Where it shows |
|---|---|
| Architecture and its freeze: "time is an operand", two barrel threads, SPI host port; ISA v0.1 frozen 2026-09-15, changes only through the changelog | `docs/prd/PRD.md`, `docs/spec/CHANGELOG.md` |
| Sign-off: `v0.3-signoff` (`42399f0`, 2026-09-21) is the hardened result; hold margins stay 0.30/0.25 | `docs/STATUS.md`, `docs/spec/AREA.md` |
| RTL freeze at sign-off: `git diff v0.3-signoff HEAD -- src info.yaml` is empty | git |
| Scope: UART, SPI, I2C first; then USB low-speed, 10BASE-T, JTAG/SWD, PS/2, 1-Wire, CAN; after the FAQ, controller and target roles | `docs/prd/PRD.md`, `7125c5f` |
| What to merge: every commit is Dave's; some agent branches were squashed because intermediate messages contained later-corrected claims | `4b19440`, `03cf3db` |
| Trials of the official `ttihp27a` flow (approved 2026-11-10) and the GDS dry run (2026-10-26) | `docs/COMPETITION.md`, `17b1afb` |
| 2026-11-11: the submission is the `v0.3-signoff` layout through Tiny Tapeout's custom GDS action, with no new hardening run; the public `gds` workflow runs on GitHub-hosted runners | `gds/`, `docs/STATUS.md` |
| 2026-11-11: the git history is published as it is, with no rewrite; README, write-up and this page were restructured | git |
| Submission steps: sign-up, questions to the organisers, when the repository goes public | `docs/COMPETITION.md` |

## 3. What Dave reviewed

Dave set the architecture, scope and priorities and made every sign-off, merge
and submission decision. He reviewed results throughout: test and proof
outcomes, run logs, layout and timing reports, the agents' summaries and the
agents' reviews of each other's work. His line-by-line reading of the RTL,
firmware and proofs has been limited so far (as of 2026-11-11). He reads the
judge-facing documents and reviews the design before submission; this
paragraph is to be updated then with what that review covered.

The evidence does not rest on anyone's reading. The checks that carry the
weight do not depend on a person's or a model's judgement: formal proofs,
gate-level simulation, the planted-fault results, the foundry DRC and Tiny
Tapeout precheck, and a second LVS. That LVS tool is the owner's own, so it is
independent of the flow's tools and not of the project.

## 4. How independence was enforced

1. **Separate agents for the RTL and the golden model.** Each block was
   implemented from the contract by a different agent than the one that wrote
   the ISS. The two are compared on constrained-random programs
   (`docs/spec/VERIFICATION.md` §3). The comparison found 26 ISS-vs-RTL
   differences (`VERIFICATION.md` §8: 14 in the first extension, 12 more from
   the lane sweeps and their reviews). None of the 26 led to an RTL
   change: 25 were closed by correcting the ISS and, for 16 of them, the ISA
   text as well (`docs/spec/CHANGELOG.md` v0.1.3, v0.1.4), and entry 23, a
   reserved configuration, is recorded and left. After the freeze an RTL fix was not on
   the table, so these entries do not show that the RTL had no defect.
2. **Peer models written from the standards, not from the firmware.** For
   example `usb.py` from USB 2.0, `eth10.py` from IEEE 802.3 clause 14,
   `can.py` from ISO 11898-1, `i2c` monitors from UM10204. `sent.py` and
   `dmx512.py` (2026-11-10) use vendor application notes and secondary
   sources because J2716 and E1.11 were not available (`d667b4e`, `cee4302`).
   Tests are pinned to the standard, not the implementation (`ef8e4d8`).
3. **Adversarial reviewers.** Agents tasked with finding faults in finished
   work, named in commit messages: three on the lane harness (`021a91e`), two
   reviews of 13 and 10 agents (`f748809`), three on the vectorised ISS
   (`4f69130`), an Opus review of the SENT and DMX512 firmware (`21ab454`).
4. **Mutation testing, to check the tests.** 46 faults are planted in the RTL;
   the project wrote them by hand. 45 of the 45 that are not equivalent to the
   original are killed by at least one suite (`docs/MUTATION.md`). The first
   run of the campaign killed 88 %; the gaps it showed were closed with new
   tests. The one former survivor, the reset synchronizer bypass, is killed
   since 2026-11-11 (section 7). Firmware has its own planted faults (e.g. 85 for WS2812, `0670e19`). On 2026-11-12 96 faults drawn mechanically from the Verilog text were run as well (`docs/MUTATION.md`): 69 were killed (71.9 %), or 81.2 % of those not proven equivalent, which is lower than the hand-written 45 of 45 and left 16 test gaps. Tests were then written for them; a re-run killed 82 (85.4 %), or 96.5 % of those not proven equivalent. The second figure was measured after the tests were written, as the 45 of 45 was. A second list drawn on 2026-11-15 and run with no test added gave 78 of 96 (81.2 %), or 88.6 % of those not proven equivalent; after five tests written for it, 83 of 96 (86.5 %), or 94.3 % of the 88 not proven equivalent. `docs/WRITEUP.md` section 6 has the four results as a table.
5. **Defects pinned, not forgotten.** Fixed defects are pinned on frozen copies
   of the earlier firmware (`test/tempo_tb/tests/data/i2c_master_v1.s`).
6. **Different representations checked against each other.** The ISS is
   compared with the RTL under Icarus, with the generic-gate netlist and with
   the routed `v0.3-signoff` netlist (1,200,000 programs, `docs/STATUS.md`).
   Each mismatch class was confirmed on the RTL before it was accepted as an
   ISS error.
7. **Proofs for every run length, checked by planted faults.** The FIFO,
   timed-output exactness, fixed instruction cost, thread isolation and the
   watcher were proven unbounded (`f119374`, `4c99188`, `formal/README.md`).
   The watcher proof is written from the ISA text, not the RTL. The proofs are
   themselves tested with faults on scratch copies of the RTL: 124 for the
   watcher, 20 for cost and isolation, every verdict as expected.

8. **Decoders written by others.** On 2026-11-12 the sigrok decoders (written by others, not by the project or a Claude model) judged the simulator's pad traces for 13 example groups, 41 checks (`docs/SIGROK.md`). All pass now. One decoder check found a firmware defect that no earlier test had (section 7). The decoders run locally, not in CI, on traces from the simulator.

**Limit of this independence.** All the agents were Claude models. Separate
sessions, separate inputs and separate instructions reduce the chance of one
misreading being copied from RTL to model, but they do not make the errors
statistically independent the way different tool families would. That is why
the checks that do not rely on a model's judgement matter most: the standards
as the source of the peer models, formal proofs, gate-level simulation and
mutation results. The third-party decoders are the one check in this list whose code none of the project's agents wrote, but they cover only the protocols they have decoders for.

## 5. The October multi-agent workflow

For the October firmware (10BASE-T receive, SPI target, I2C controller and
target) each piece went through a pipeline. The commit messages of `7125c5f`
and `80204d4` state "two independent designs judged and merged by Opus;
implementation reviewed by Opus"; `b63cf39` says "judged by Opus". Later
commits record a stage here and there, not the pipeline, so this page does not
claim it for the UART, bridge, LIN, WS2812, SENT or DMX512 firmware. Stages 1
and 3 are described from the workflow, not from the git history.

| Stage | What happens | Recorded in the repository |
|---|---|---|
| 1. Fact sheet | A fast model extracts cited facts | Not recorded; citations show in results (`80204d4`) |
| 2. Two designs | Two separate designs from the fact sheet | "two independent designs" in three commit messages |
| 3. Judge | A stronger model checks claims against sources and re-runs decisive experiments, then merges | "judged by Opus" (`b63cf39`, `7125c5f`, `80204d4`) |
| 4. Implementation | Firmware, models and tests, with mutants | Trailers and the tests |
| 5. Adversarial review | A reviewer tries to break the result | "implementation reviewed by Opus"; defects in section 7 |

**STOP rules.** The workflow forbids retuning constants or loosening
assertions to get green; a step stops and reports instead. The repository
records this in `test_eth10_rx_static.py` ("NOT to be retuned to make a test
pass") and in `docs/lane-parallel-cosim-prompt.md`: "never adjust a model to
make a comparison pass without a finding that says which side was wrong and
why." The design specification the rule refers to is not in the repository.

## 6. The external review of 2026-11-11

A model that had not worked on the project (Claude Fable 5.2) reviewed the
repository from the repository alone, with five read-only sub-reviewers. It
made 39 findings. The one that mattered most: the signed-off layout had never
been put through the shuttle's flow. The same day, the layout passed Tiny
Tapeout's custom GDS action and the `ttihp27a` precheck unchanged (run
42928291278); the public workflow now runs on GitHub-hosted runners; two wrong
sentences in the documents were corrected; three test gaps were closed; and
the ISA text was corrected as v0.1.5, with the ISS and RTL agreeing on every
case measured. The reviewer is also a Claude model, so the limit of
independence above applies to it too.

## 6a. The follow-up of 2026-11-12

Agents worked on the 2026-11-11 findings on branch `review/integ`: the 96 generated faults (R-24), the USB endpoint NAK (R-26), the planted-fault kill rule (R-27), the PS/2 sample point (R-33), the 10BASE-T timers (R-35), the sigrok decoders (R-37) and a SENT receiver (R-39). The same day one cost study ended in "does not fit": on-chip USB transmit encoding (R-38) needs 970 words against a 960-word ceiling, so no code was written. One firmware defect was found, by a third-party decoder and not by the project's tests: `jtag_probe.s` (section 7). The generated faults showed 16 test gaps; later the same day 13 got tests (207 unit tests, was 190) and 3 stay untested because the specification does not define them. None of this changes the RTL: `git diff v0.3-signoff HEAD -- src info.yaml macro` shows only the macro README.

Process note. On 2026-11-12 uncommitted work was lost (a fault-campaign run and the later steps of the SENT receiver; commits survived), and it was redone one agent at a time, with a commit after each step.

## 7. Defects found by tests and by AI review

The first column gives the source. Review-found rows say so; the others came
from tests, models or bring-up.

| Source | Defect | Fix |
|---|---|---|
| `def3909` (2026-09-15) | Opcodes 0x40 to 0x56 did not fit the 6-bit field; found by the sys-block implementer. | Sub-opcode field. |
| `VERIFICATION.md` §7; `3080f82` | Co-simulation X from uninitialised memory; an RDTIME phase offset; the serializer word lifecycle. | Zero-filled memory; ISS phase calibrated; word kept until its last bit. |
| `VERIFICATION.md` §8, entries 1 to 26 | ISS modelling errors against the RTL (output stage t+3 not t+2, `SSTOP`, pop stamp after `time_rst`, CRC order and others); entries 19 to 22 were found by reviewing fixes. | ISS and ISA text corrected; reproducers in `tools/tempo/tests/cosim_findings.py`. |
| `021a91e`, `f748809`, `d1530cc` (reviews) | Lane harness: `whatif --json` rebuilt programs with default settings; sweep pipeline: a dropped result and a hanging pipe; C ISS: a decode table a raw write could move. | Fixed with tests; no result changed. |
| `ef8e4d8` | USB firmware re-armed capture 100 to 200 cycles after SE0-to-J; USB 2.0 allows 67. | Receive path re-architected; tests at the spec floor. |
| `03cf3db` (bring-up) | Five 1-Wire defects (a deadline compare across the `TIME` wrap); CAN receive data corrupt at DLC 1/2/3/5/6/7. | Fixed; regression tests at every DLC. |
| `80204d4`, `920ccb2`, `9b6481b` | I2C controller and UART-I2C bridge: a data NACK ran unsent words as a descriptor; mixed-rate chains used the wrong rate for bus-free and START timing (a signed-compare wrap in a test was found in review). | v2 firmware; rate-aware monitors; earlier firmware pinned and failing the new tests. |
| `0670e19` | `ws2812.s` had never run against a behavioural test; six defects against the datasheets (waveform outside the window, 60 us latch, late-word resync, 43 s wedge). | Driver rewritten; datasheet-based peer model; 85-mutant kill matrix. |
| `f119374` | The timed-output exactness property, read literally, is false 2^31 cycles after the deadline; the property was wrong, not the RTL. | Unbounded build states "unchanged through cycle T". |
| `21ab454` (review) | SENT and DMX512 contract statements held only in part (feed boundary depends on parity; configuration read at no fixed point). | Fixed read points, pinned on ISS and RTL; no RTL change. |
| `61f0827` (2026-11-11, review) | `docs/MUTATION.md` called the reset-synchronizer bypass something only static timing could see. That was wrong and had never been run. | Unit test `test/unit/top/test_top_reset.py` kills it; mutation result 45 of 45. |
| `60a993d`, `68cd7a2` (2026-11-11, review) | ISA text unclear on which operations set LATE, WAITT/SSTART, late SSTART and the pin level of serializers. | ISA v0.1.5, hardware unchanged; ISS and RTL agree on every case measured. |
| `f7a76c0` (2026-11-12, third-party decoder) | `jtag_probe.s`: a `SCAN_DR` of 31 or 32, 63 to 65 or 127 to 129 bits after DISCOVER left the TAPs in Capture-IR, not Run-Test/Idle, with status 0 and correct data. The TMS serializer runs 16 bits ahead, so a scan of n bits uses TMS words 0 to W, and `scan_common` cleared only 0 to W-1. No project test checked the TAP state after such a scan: a real gap in our own tests. This is the second firmware defect class found after the freeze by an independent check. | One instruction (the loop bound includes word W); `test_fw_jtag_scan_after_longer_scan_ends_in_idle` failed on the RTL before the fix and passes after it. |
| `test/tempo_tb/tests` (2026-11-12, review R-27) | 12 planted-fault tests counted any exception as a kill; six faults were "killed" by a crash of the test, not by a check (2 in `test_ws2812_model.py`, 4 in `test_i2c_target_iss.py`). | A kill is now a failed check only; each of the six got a real check and is still killed. `HANG` in `i2c_iss_rig.py` still mapped several crash types to a hang verdict; since 2026-11-15 it is `TimeoutError` only, and the three test files that use it pass (`docs/STATUS.md`). |
| `test_ps2_iss.py` (2026-11-12, review R-33) | The PS/2 sample-point fault `P_SAMP` = 150 passed every test, because no receive test checked the `C_LATE` counter. | Strict host mode, `C_LATE` checks and six planted faults. A late sample of the stop bit alone is still not detected. |
| README, 2026-11-11 | A README sentence said every ISS-vs-RTL difference "was a bug in the golden model". Several entries are errors in the ISA text, and after the freeze an RTL fix was not an option. | Corrected in the 2026-11-11 rewrite. |

Wrong claims were also made, and the repository records their correction. An
earlier USB diagnosis blaming a CRC5/serializer/RTL interaction was a firmware
bug (`docs/spec/VERIFICATION.md` §4); the USB branch was squashed because its
messages contained claims later corrected (`4b19440`); a fastiss paragraph was
corrected after review (`7e7c278`).

## 8. Limits and safeguards

* **Simulation and formal proof only.** RTL runs use Icarus and Verilator;
  gate-level runs use the routed `v0.3-signoff` netlist, and `docs/STATUS.md`
  says suite by suite what ran there. Protocols are shown against Python peer
  models, not real hosts or devices. The FPGA figures are synthesis and
  place-and-route only. The proofs are of the RTL, not the netlist, and each
  holds within the environment its job states (`formal/README.md`). No silicon.
* **Humans decided merges.** Agents worked on local branches; what entered the
  history was committed by Dave Graham.
* **Numbers come from logs.** Commit messages quote the runs behind them;
  documents say when a figure is modelled.
* **Planted faults.** The 46 hand-written RTL faults are the project's own list. The 96 machine-generated faults of 2026-11-12 are a second, mechanical list; their initial kill rate (71.9 %) was lower than the hand-written 45 of 45, with 16 real gaps in the tests; after tests for those, 85.4 % (measured after the tests, not on a fresh draw), with 3 faults untested as unspecified. A fresh list of 96 was drawn on 2026-11-15 and run with no test added: 81.2 % killed, 88.6 % of those not proven equivalent; 13 of its faults repeat faults of the first list (`docs/MUTATION.md`, "Second draw").
* **A coverage gap.** The cocotb functional-coverage plan is not implemented
  (`VERIFICATION.md` §5); mutation testing stands in for it.
* **Common-mode risk.** Every agent and the external reviewer are Claude
  models (section 4, "Limit of this independence").
