# Area tracking

Budget: 6x4 tiles = 916,238 um^2 die; SRAM macro 140,183 um^2 (15.3%);
standard-cell placement target 55-60% of the remaining 776,055 um^2, i.e.
~427-466K um^2 of cell area. Numbers below are Yosys + ABC mapped to the
CMOS5L typical liberty (`syn/synth_cmos5l.sh`), before CTS/hold buffers and
fill, so the LibreLane result will be ~10-15% larger.

## 2026-09-15 — first full synthesis (v0.1.1 RTL, `TEMPO_MEM_IHP=1`)

| Module | Cells | Area um^2 | Flops | % of 427K budget |
|---|---:|---:|---:|---:|
| tempo_core (incl. ALU 17.3K) | 6,486 | 94,114 | 672 | 22.1 |
| tempo_ser x2 | 5,072 | 70,509 | 532 | 16.5 |
| tempo_tio | 3,378 | 55,894 | 558 | 13.1 |
| tempo_crc_block (2 engines) | 2,859 | 38,755 | 140 | 9.1 |
| tempo_host | 1,747 | 28,515 | 296 | 6.7 |
| tempo_sys (2 FIFOs 22.4K) | 994 | 24,698 | 291 | 5.8 |
| tempo_arb + glue | ~200 | ~2,500 | 6 | 0.6 |
| **Total logic** | **20,964** | **317,452** | **2,497** | **74.4** |

Die utilisation including the macro: (317K + 140K) / 916K = 50%.
Flops are 59% of the logic area (2,497 x ~49 um^2 = 122K); mux2 cells 22%.

## Reduction plan (target: <= 260K um^2 logic, ~60% of budget)

| # | Change | Est. saving | Cost | Status |
|---|---|---:|---|---|
| 1 | Share one CRC datapath between the two threads (threads execute in different cycles, so a single 8-step network with per-thread state registers muxed by `u_tid` is exact) | ~18K | small RTL change in `tempo_crc_block` | planned |
| 2 | Host debug register read through the core's existing read port A in idle slots instead of a dedicated 32-bit 16:1 mux | ~7K | small core change; host samples one cycle later | planned |
| 3 | Serializer: drop the second (half-period) accumulator in favour of a combinational `t_next + period/2` compare; narrow `period` to 16.8; share the pin-index decoders | ~10-15K | `tempo_ser` | planned |
| 4 | TIO: `TOQ_DEPTH` 2 -> 1 if the depth-2 FIFO proves unnecessary in firmware (saves 128 flops + 2 comparators) | ~9K | parameter | keep 2 unless needed |
| 5 | Core: review the register-file read/write mux structure (4,955 own cells for a 2-stage core is high; suspects: 64-bit funnel shifter built from two 32-bit shifts, DJNZ port mux, per-thread state replicated as 16 small arrays) | ~10-20K | core refactor | after co-sim is green |
| 6 | FIFO depth 4 -> 2 for H2C/C2H | ~11K | parameter | last resort |

Rule: no area change lands without the unit tests, the co-sim and the system
tests staying green.

The statuses are those of 2026-09-15. Since `v0.3-signoff` (2026-09-21) the RTL
is frozen (`git diff v0.3-signoff HEAD -- src info.yaml macro` is empty up to
9697a2f, 2026-10-20), so a change from this table now needs a new signoff.

## 2026-09-15 — first LibreLane run (6x4, SRAM macro at [832,187], PL_TARGET_DENSITY 60)

| Metric (floorplan/global placement) | Value |
|---|---:|
| core area | 902,417 um^2 |
| std-cell instance area (LibreLane synthesis) | 337,433 um^2 |
| macro area | 140,183 um^2 |
| instance utilisation | 52.9% (global placement reports 51.0%) |

SRAM power: TopMetal1 is reserved by TT on cmos5l and the macro occupies
Metal1-4, so the macro's vertical Metal4 straps are extended 19 um past its
top/bottom edges (`macro/*/extend_pdn.py`; that was the first version: since
the sprint-1 run of 2026-09-16 below, and in the signed-off macro, they are
extended 27 um on the lower side) and tied to a Metal2/Metal3 ring
(`src/pdn_cfg.tcl`, from Liamolucko/ttihp0p4-sram-test); PDN generation,
placement and CTS pass with this.

## 2026-09-16 — final sprint-0 RTL (`syn/out/area_final.md`)

| Module | Cells | Area um^2 | Flops | % of 427K budget |
|---|---:|---:|---:|---:|
| tempo_core (incl. ALU) | 6,459 | 93,642 | 672 | 21.9 |
| tempo_ser x2 (+block) | 6,151 | 89,093 | 726 | 20.9 |
| tempo_tio | 3,416 | 56,169 | 558 | 13.2 |
| tempo_crc_block | 2,857 | 38,792 | 140 | 9.1 |
| tempo_host | 1,737 | 28,314 | 295 | 6.6 |
| tempo_sys | 994 | 24,698 | 291 | 5.8 |
| **Total logic** | **21,813** | **333,292** | **2,690** | **78.1** |

The serializer grew by ~19K um^2 (363 flops/unit) with the bug fixes for
Manchester/master-mode timing; it is now the first target of the diet
(quarter-bit timestamp registers, per-unit 32-bit comparators, duplicated
holding/shift registers).

### Timing (first LibreLane run, post-CTS repair, typical corner nom_typ_1p20V_25C)

| Metric | Value |
|---|---:|
| setup worst slack @ 20 ns | +3.91 ns (TNS 0) |
| hold worst slack | +0.29 ns (TNS 0) |
| clock skew (setup/hold) | 0.37 / -0.44 ns |

Slow-corner (1.08 V, 125 C) signoff numbers follow the final STA once routing
completes; the first detailed-routing pass reported 18.6K violations, the
second 15.7K at 40% — convergence to be confirmed. If it does not converge,
the next levers are lower placement density around the macro, a larger
macro halo, and the area diet.

### Sprint-0 signoff (LibreLane run completed 2026-09-16 01:45, 3 h 15 min, tag `v0.1-sprint0`)

| Metric | Value |
|---|---:|
| detailed routing DRC / antenna violations | 0 / 0 |
| std-cell instances / area (with fill excluded) | 31,020 / 424,400 um^2 (incl. 78,190 um^2 of timing-repair buffers) |
| utilisation (std cells / incl. macro) | 55.7% / 62.6% |
| routed wire length | 1.68 m |
| setup slack @ 20 ns: fast / typ / slow | +5.23 / **+0.12** / **-8.80 ns** (slow TNS -5057 ns) |
| hold slack: fast / typ / slow | +0.10 / +0.29 / +0.61 ns |
| max slew / cap / fanout violations (slow) | 192 / 21 / 218 |
| estimated power (typ) | 10.3 mW |

Worst slow-corner path: SRAM `A_DOUT` (clk-to-Q 4.63 ns) -> instruction decode
-> control -> flop, i.e. fetch and execute share one cycle. Fix in progress:
an instruction register stage (execute from IR, issue the next fetch in the
same slot) — removes the SRAM access from the execute path at no cost in
instructions per slot — plus tighter synthesis/resizer constraints for the
weak buffering visible on the slow corner (0.9 ns slews on fanout nets).
Fallback: the design is clean at ~33 MHz across corners; firmware timing
constants are clock-parameterised.

### Sprint-1 run 1 — core v0.2 (IR stage), same flow settings (2026-09-16, ~5.5 h)

| Metric | Value |
|---|---:|
| std-cell instances (pre-fill) | 31,022 (2,734 flops; 6,476 timing-repair buffers) |
| utilisation (std cells / incl. macro) | 55.5% / 62.4% |
| detailed routing | **1 short left after 2 x 64 iterations** (`u_top.m_addr[3]` x a hold-buffer net, Metal4, at the SRAM's bottom-left corner) |
| post-CTS / post-global-route setup slack (typ, flow estimate) | +7.34 / +3.52 ns |
| **signoff** setup slack @ 20 ns: fast / typ / slow | +4.64 / **-3.28** / **-16.91 ns** (slow TNS -6393 ns, 853 paths) |
| hold slack: fast / typ / slow | +0.09 / +0.29 / +0.61 ns |
| max slew / cap / fanout violations (typ) | 76 / 46 / 223 |

The IR stage did what it was meant to do inside the flow's own estimate
(post-CTS +7.3 ns vs +3.9 ns for sprint 0) and the SRAM clk-to-Q is gone from
the execute path. Signoff nevertheless got worse, for two reasons that the
run made measurable:

1. **Pin-channel congestion.** All 716 signal pins of the IHP SRAM sit on its
   bottom edge, and the Metal3 tracks between the macro and its Metal2/3
   power ring (11 um) are the only horizontal resource for the pin fan-in.
   That channel carried ~8.4 mm of Metal3 (about 20 of its ~23 tracks on
   average; sprint 0 was equally full and routed clean by luck). The global
   router (`GRT_ALLOW_CONGESTION`) answered with detours: two-pin nets to the
   SRAM address pins routed at 2.2 mm, the phase (`exe_t`) net at 1.0 mm, and
   the worst path's nets at 0.8-1.6 mm each. Fix: ring bottom offset 11 -> 19
   um and macro straps extended 27 um below the macro (`pdn_cfg.tcl`,
   `macro/.../extend_pdn.py`), placement halo 19 um, verified with a
   PDN-only LibreLane run (ring moves, stripes stay clear, 72 strap vias).
2. **Optimistic in-flow parasitics.** OpenRCX (`IHP_rcx_patterns.rules`)
   extracts 0.17-0.22 fF/um and 1.0-1.5 ohm/um on Metal2-4 for these nets;
   the tech-LEF constants the resizer/CTS use give 0.093 fF/um and 0.52
   ohm/um. Every repair step therefore under-buffered by ~2x, and the SRAM
   `A_DOUT` pins (max cap 0.064 pF) ended up driving up to 0.30 pF. Fix:
   `LAYERS_RC` calibrated to the extraction (`src/config.json`) plus
   post-global-route design repair and timing repair
   (`RUN_POST_GRT_DESIGN_REPAIR`, `RUN_POST_GRT_RESIZER_TIMING`).

Worst signoff path (typ): `phase` flop -> buffer tree (3 ns) -> IR
thread-select mux -> decode -> register-file read -> address adder ->
`m_addr[6]` (2.2 mm) -> SRAM address pin. Core v0.3 (slot operand capture:
instruction word and both operands registered at the edge before the slot)
removes the mux and the register-file read from this path; it is being
verified in parallel with sprint-1 run 2.

#### Where the congestion actually is (guide-based demand map, run 1 vs run 2)

Counting global-route guides per GCell shows the same hotspot in both runs:
the region just south-west of the SRAM's bottom-left corner (x 826-900 um,
y 50-150 um), not the pin channel itself (whose demand even fell slightly
with the 19 um channel). All 43 chip I/O pins are on the top-left edge of
the tile and two thirds of the logic sits west of the macro, so every net
to the macro's south-facing pin edge funnels around that corner. Run 2's
global routing overflow was 1161 (Metal3 1083) vs 411 in run 1. The fix is
the floorplan, not the channel: rotate the macro 90 degrees (LEF allows
R90) so its pin edge faces west, directly at the logic, and put the pin
channel on that side (`-core_offsets {19 11 11 11}`, the same extended
strap views). Evaluated with a run to global routing before committing.

#### Floorplan experiments (runs to global routing, same flow settings as run 2)

| Floorplan | GRT overflow (Metal2 / Metal3 / Metal4 / total) | usage |
|---|---:|---:|
| run 2: macro N at [832,187], pins facing south, 19 um channel | 74 / 1083 / 4 / **1161** | 62.7% |
| macro rotated W (R90) at [912,147]: pins ended up facing the east die edge | 79 / 1484 / 25 / 1588 | 57.1% |
| **macro rotated E (R270) at [912,147]: pins facing west, 19 um channel** | 9 / 38 / 0 / **47** | 53.7% |

DEF orientation `W` is R90 and maps the macro's bottom edge to the east; `E`
(R270) maps it to the west. With the pin edge facing the logic the funnel
disappears (overflow 47, and the total routing demand drops 15%). Adopted in
`src/config.json` (`location [912.18, 147.0]`, `orientation E`, horizontal
halo 19 um) and `src/pdn_cfg.tcl` (`-core_offsets {19 11 11 11}`); the same
extended-strap macro views apply (their 27 um side is now the west side).
Sprint-2 (core v0.2, control) and sprint-3 (core v0.3) full runs use it.

#### Sprint-1 iteration: mid-flow numbers (typical corner, flow estimates; calibrated RC from run 2 on)

| Run | Core | Floorplan | GRT overflow | post-CTS setup | post-GRT setup (after post-GRT repair) |
|---|---|---|---:|---:|---:|
| run 1 | v0.2 | N, pins south, 11 um channel, LEF RC | 411 | +7.34 | +3.52 (no post-GRT repair); signoff -3.28 |
| run 2 (sprint-1) | v0.2 | N, pins south, 19 um channel | 1161 | +7.41 | +1.25 |
| sprint-2 | v0.2 | E, pins west, halo 19/10 | 47 | +7.42 | +6.97 |
| sprint-3 | v0.3 | E, pins west, halo 19/10 | 1206 | +8.19 | (in flight) |
| halo 80 exp. | v0.3 | E, pins west, halo 19/80 | 82 | +9.06 | (to GRT only) |
| halo 150 exp. | v0.3 | E, pins west, halo 19/150 | 107 | +9.25 | (to GRT only) |

With the v0.3 core the strips north and south of the rotated macro fill with
cells whose nets wrap around the macro's west corners (hotspots at both
corners); cutting the rows there (vertical halo 80 um) removes the problem
at ~1.2% utilisation cost. Sprint-4 = v0.3, E, halo 19/80, full run.

### Sprint-2 signoff — core v0.2 on the rotated floorplan (calibrated RC, post-GRT repair; 2026-09-16)

| Metric | Value |
|---|---:|
| detailed routing DRC / antenna violations | **0 / 0** (three router passes, all clean) |
| setup slack @ 20 ns: fast / typ / slow | +11.50 / +8.17 / **+1.31 ns** (TNS 0 at every corner) |
| hold slack: fast / typ / slow | **-0.20** (16 endpoints, TNS -1.44 ns) / -0.01 (1) / +0.32 ns |
| max slew / cap violations (typ) | 0 / 0 (31 slew at slow) |

Caveat found afterwards: the SRAM liberty mapping in `config.json` used
sky130-style `min_*`/`max_*` corner keys, which never match IHP's
`nom_fast_*`/`nom_slow_*` corner names, so every run up to and including
sprint-4 timed the SRAM with its typical-corner model at all three corners
(fixed in commit 67cacea; sprint-5b and later use the fast/slow SRAM libs).
The slow-corner number above is therefore optimistic on paths that end at
or start from the macro (its slow-corner setup times and 4.6 ns clk-to-Q);
the signoff STA step was re-run on the finished sprint-2 design with the
corrected libraries (run step 75): every number in the table is unchanged,
the worst paths at all corners are flop-to-flop paths in the core, not
macro paths.

Same core as run 1 (-16.9 ns at slow): the floorplan, the realistic wire
RC and the post-route repair account for the whole 18 ns. The only remaining
signoff defect is hold at the fast corner on the clock-skew paths noted
after global routing (a level-6 clock net at 0.4 pF, 0.9 ns skew to its
leaves); the resizer repairs hold at the typical corner only, with a 0.1 ns
margin. Fix for the next run: multi-corner resizer (`RSZ_CORNERS`) and/or a
larger hold margin plus a clock-tree wire-length limit. Sprint-4 (core
v0.3) is routing with the same settings and will show the same hold issue.

### Sprint-4 signoff — core v0.3 on the rotated floorplan, 80 um vertical halo (2026-09-16)

| Metric | Value |
|---|---:|
| detailed routing DRC / antenna violations | **0 / 0** (three router passes, all clean) |
| setup slack @ 20 ns: fast / typ / slow | +10.69 / +7.82 / **+1.69 ns** (TNS 0 at every corner) |
| hold slack: fast / typ / slow | -0.007 (1 endpoint) / +0.11 / +0.31 ns |
| max slew / cap violations (typ) | 1 / 2 |
| worst slow-corner path | flop -> address logic -> SRAM `A_ADDR` (the macro is now the endpoint, not the source) |

Compared with sprint-2 (core v0.2, same floorplan): slow-corner setup +1.69
vs +1.31 ns, hold effectively clean without special measures (the two runs
have different clock trees; sprint-5c adds multi-corner hold repair to make
this robust). Re-checked with the per-corner SRAM libraries (run step 75): slow-corner
setup **+1.73 ns** (worst path flop-to-flop), fast +10.69, typ +7.82, hold
unchanged; routing DRC 0, antenna 0, LVS clean, utilisation 64.2%. The flow's
own verdict was "failed" only because of the 7 ps fast-corner hold
violation on one endpoint.

### Sprint-5c signoff — core v0.3, rotated, halo 80, multi-corner resizer, per-corner SRAM libs (2026-09-16)

| Metric | Value |
|---|---:|
| detailed routing | clean (two passes) |
| setup slack @ 20 ns: fast / typ / slow | +10.56 / +7.67 / **+1.42 ns** (TNS 0) |
| hold slack: fast / typ / slow | **-0.023** (4 endpoints, TNS -0.06) / +0.03 / +0.14 ns |
| max slew / cap violations (typ) | 4 / 5 |

`RSZ_CORNERS` = all three corners, hold margins 0.15 (placement) / 0.10
(post-GRT), `CTS_CLK_MAX_WIRE_LENGTH` 300 um. The multi-corner hold repair
inserted ~3,960 hold buffers after CTS (utilisation 65%) and found 45
endpoints after global routing, yet the routed, extracted design still
shows -23 ps on four fast-corner endpoints: the estimate-to-extraction gap
on clock nets is larger than the 0.10 ns post-GRT margin. Sprint-6h (same
settings, margins 0.30 / 0.25, running on the Mac mini) is the fix under
test; the fallback is 0.40 / 0.35.

### Sprint-6h signoff — core v0.3, rotated, halo 80, multi-corner resizer, hold margins 0.30 / 0.25 (2026-09-16, Mac mini, 4 h 10 min)

| Metric | Value |
|---|---:|
| detailed routing | clean, 0 DRC, 0 antenna violations |
| LVS (Netgen) | clean |
| setup slack @ 20 ns: fast / typ / slow | +9.86 / +6.71 / **+0.95 ns** (TNS 0) |
| hold slack: fast / typ / slow | **+0.16 / +0.35 / +0.71 ns** (0 violations, TNS 0) |
| max slew / cap violations | slew 16 (slow) / 3 (typ) / 0 (fast): logic pins (fanout199/200, `_34775_`, ...) and, at the slow corner, the SRAM's `A_BM[24..31]` inputs; cap 3 at every corner |
| utilisation | 71.2% (10,658 timing-repair buffers; 2,832 flops) |
| IR drop worst / power | 0.35 mV / 11.7 mW |

**First run to close every signoff timing check at every corner.** Raising
the hold margins from 0.15 / 0.10 to 0.30 / 0.25 (placement / post-GRT)
turned the four -23 ps fast-corner endpoints of sprint-5c into +162 ps of
margin, at the cost of ~2,700 more buffers (utilisation 65% → 71%) and
0.47 ns of slow-corner setup slack (+1.42 → +0.95 ns; still 50 MHz with
margin, and the 0.25 ns clock uncertainty plus 5% derate remain on top).
This was the submission candidate (tag `v0.2-signoff`) until `v0.3-signoff`
replaced it on 2026-09-21 ("Adopted: v0.3-signoff" below): `src/config.json`
carried these margins (it still does), `runs/wokwi` was this run (kept as
`runs/sprint6h`), and the Tiny Tapeout submission and precheck below were
built from it. Sprint-6i (margins 0.40 / 0.35, local)
was the fallback measurement; it did not route (next section). Gate-level simulation of this netlist
passes all 6 system and 11 firmware tests; the Tiny Tapeout precheck on its
submission GDS (`v0.2-signoff`) passes the foundry DRC with the two known SRAM-macro rule
failures unchanged (`docs/PRECHECK.md`).

### Sprint-6i — hold margins 0.40 / 0.35 (2026-09-16, local, stopped at routing iteration 47 of 64)

| Metric | Sprint-6h (0.30 / 0.25) | Sprint-6i (0.40 / 0.35) |
|---|---:|---:|
| hold buffers inserted after CTS | 7,192 | 7,987 (+11%) |
| instances / utilisation at the router input | 35,751 / 71.2% | 36,541 / 72.6% |
| detailed routing | 0 violations, 10 iterations | 32,940 → 1,008 (iteration 24) → 2,000–6,654 thereafter |

**Negative result: the extra 0.10 ns of hold margin does not have a route to
a signoff.** The router never converged: after the first 24 iterations the
violation count settled into an 8-iteration sawtooth (spikes of 3,640 /
3,854 / 4,440 / 6,654 at iterations 17, 25, 33, 41) whose per-round minima
rose (1,944 → 1,008 → 1,752 → 2,010 → 2,665), so the run was stopped by hand
after 5 h at iteration 47 rather than left to hit TritonRoute's 64-iteration
cap (`DRT_OPT_ITERS`), where LibreLane's routing DRC checker would have
failed it. The 795 extra hold buffers are the whole difference: 1.4 points of
utilisation is enough to push this floorplan (SRAM macro plus three routing
layers, Metal2–4) off its routability cliff. Sprint-6h's 71.2% therefore sits
close to that cliff, which is the reason to be careful with any further
buffer-inserting change. The 0.30 / 0.25 margins stay.

### CI hardening runtime and the OpenROAD thread count (2026-09-16)

The CI `gds` workflow run on tag `v0.2-signoff` was cancelled by hand after
77 min, with LibreLane 45 min into `OpenROAD.RepairDesignPostGRT` (the step
takes 33 min on the Mac mini). Up to that point the run was on track: the
same four Verilator lint warnings as every local run (the SRAM stub in
`src/` duplicates the blackbox LibreLane derives from the macro's lib, and
`tempo_mem.v`'s unused generic-RAM signals), lint and synthesis checks
clear, the same step sequence, global routing 22 min against 11.5 min on
the mini. Projected from those ratios, the full flow (3 h 44 min on the
mini) needs ~7 h on a GitHub-hosted runner, past the 6-hour job cap, so the
run would have timed out rather than failed on the design.

The reason both hosts are slow is a LibreLane 3.1.0.dev3 defect: with
`OPENROAD_THREADS` unset, `steps/openroad.py` builds the command as
`str(config["OPENROAD_THREADS"]) or <cpu count>`; `str(None)` is the truthy
string `"None"`, so every OpenROAD step runs `openroad -threads None`,
which the tool rejects (`[WARNING ORD-0032] Invalid thread number
specification: None.`) and runs single-threaded. Every run in this file so
far, local and CI, has therefore used one core for global and detailed
routing. Setting `OPENROAD_THREADS` explicitly is the fix. Upstream this is
[librelane/librelane#1039](https://github.com/librelane/librelane/issues/1039)
(reported 2026-09-15 by another user, same root cause and one-line fix);
the maintainers' fix is PR #1036, still open on `dev` as of 2026-09-17, so
the explicit setting stays until a release carries it and the TT action's
pinned `librelane-version` moves past 3.1.0.dev3.

**Sprint-6j (the sprint-6h configuration plus `OPENROAD_THREADS = 4`, Mac
mini) reproduced sprint-6h bit for bit**: identical per-iteration routing
violation counts in all three routing passes, identical wire length
(2,017,172 um), cell counts, per-corner setup and hold slacks to the last
digit, and power; of the 217 final metrics the only one that differs is
the count of the `ORD-0032` invalid-thread warning, gone in 6j. TritonRoute
is deterministic across thread counts. Detailed routing took 30.5 min
instead of 100 (3.3x); global routing and the two resizer steps are serial
and unchanged (11 / 30 / 40 min); the whole flow took 2 h 26 min against
3 h 44 min, still with Magic DRC on.

Where a sprint-6h run spends its 3 h 44 min on the mini (steps over two
minutes): global routing 11.5 min, post-GRT design repair 33 min (139
buffers for 93 slew and 84 cap violations, then 982 incremental
global-route iterations), post-GRT timing repair 45 min (583 endpoints
within the 0.3 ns setup margin), detailed routing 100 min, Magic DRC 29 min.
Magic DRC reports 177,215 errors that the flow already ignores
(`ERROR_ON_MAGIC_DRC` false: Magic's cmos5l deck is not a usable DRC; the
foundry DRC is KLayout in the Tiny Tapeout precheck), so it is switched off
(`RUN_MAGIC_DRC = false`), which costs nothing in coverage.

GitHub gives private repositories 2-core runners and public ones 4-core.
Sprint-6k (two threads, this Mac) routed the identical trajectory in
47.8 min and finished in 2 h 36 min with, again, 216 of 217 final metrics
identical: the router scales 2.1x at two threads and 3.3x at four. At the
observed 1.9x per-core slowdown the projected CI time is ~3.6 h on a 4-core
runner and ~4.3 h on a 2-core runner. If a run still does not fit, the
fallback is a self-hosted Linux runner with Docker (the TT action runs
LibreLane `--dockerized`), e.g. a VM on the mini.

**The CI re-run with the fix (run 35144218577, 2026-09-16/17) timed out at
the 6-hour cap.** Measured on the private repository's 2-core runner: global
routing 26 min, post-GRT design repair 83 min, post-GRT timing repair
109 min, and detailed routing still in its first pass (iteration 8 of 11)
after 131 min when the cap hit. The runner's cores are ~2.4x slower than the
M4 (not the 1.9x estimated from global routing alone) and its two vCPUs
share a core, so the whole flow needs ~7 h there; the two serial repair
steps alone take 3.2 h. Projection for the public repository's 4-core
runner: 5 to 5.5 h, too close to the cap to rely on. The options are (a) a
self-hosted runner on the mini, ~2 h per run with no cap and the TT action
unchanged (it runs LibreLane in Docker); (b) trimming the serial steps
(`GRT_RESIZER_SETUP_SLACK_MARGIN`, `GRT_OVERFLOW_ITERS`, or skipping the
post-GRT design repair) for a public 4-core runner, each needing a
re-validation run; (c) splitting the harden into two jobs with artifacts,
which means leaving the TT action.

**Option (a) was in place from 2026-09-17 to 2026-11-11** (`docs/RUNNER.md`: Ubuntu/arm64
VM with Docker on the mini, runner `mini-orb-tt`). The first CI run on it
took 2 h 8 min for the gds job (the flow itself ~1 h 35 min, the rest the TT
action's packaging and preview render) and produced output identical to
sprint-6h in all 215 shared final metrics; the CI gate-level test job
passes on that build. GitHub-hosted runners kept the precheck, gate-level
test and viewer jobs. The runner was deregistered on 2026-11-11: since then
nothing is hardened in CI, and the committed layout of `v0.3-signoff` goes
through Tiny Tapeout's custom GDS action and precheck on hosted runners
(`gds/README.md`).



## Flow exploration on RunPod (2026-09-18/19)

Ten variants of the sprint-6h configuration, one knob (or two) changed each,
run on RunPod CPU pods (`docs/RUNPOD.md`, `scripts/flow_variants.py`); every
flow at 4 OpenROAD threads. Slack in ns; `6h` is the local signoff run.

| run | knob | DRC | util | hold buf | setup slow | setup typ | hold fast | hold typ | result |
|---|---|---|---|---|---|---|---|---|---|
| 6h (local, arm64) | – | 0 | 71.2 % | 6 | +0.95 | +6.71 | +0.16 | +0.35 | signoff |
| base (x86 pod) | none | 0 | 71.2 % | 6 | +0.95 | +6.71 | +0.16 | +0.35 | **identical to 6h in 215 of 217 metrics** |
| dens55 | density 55 % | 0 | 70.9 % | 2 | +1.25 | +6.71 | +0.23 | +0.51 | closes, more margin |
| dens65 | density 65 % | 0 | 70.8 % | 3 | +1.32 | +8.00 | +0.30 | +0.57 | closes, best hold margins |
| clk18 | 18 ns clock target | 0 | 71.4 % | 4 | +0.28 @18 (≈ +2.3 @20) | +5.96 @18 | +0.16 | +0.39 | closes at 55 MHz, best setup margin |
| setup40 | setup margins 0.3/0.4 | 0 | 71.2 % | 7 | +1.16 | +6.72 | +0.14 | +0.30 | closes, trades hold for setup |
| hold25 | hold margins 0.25/0.20 | 0 | 70.2 % | 1 | +1.11 | +6.57 | +0.18 | +0.35 | closes |
| dens55hold25 | both | 0 | 69.8 % | 2 | +1.31 | +7.99 | **−0.11** | +0.04 | **hold fails at the fast corner** |
| hold35 | hold margins 0.35/0.30 | (1–2) | 72.0 % | – | – | – | – | – | routing pass 1 ended at the 64-iteration cap with 1 violation, pass 2 (after antenna repair) stuck at 2; stopped |
| area2 | `SYNTH_STRATEGY` AREA 2 | 8 | – | – | – | – | – | – | 8 routing DRC errors, setup not repairable |
| delay1 | `SYNTH_STRATEGY` DELAY 1 | – | 72.9 % | – | – | – | – | – | post-GRT repair not converged after 4 h 35 min (1,785 routing passes); stopped |

What it settles:

* **The flow is deterministic across CPU architectures**, not only across
  machines and thread counts: the x86 `base` run equals the arm64 signoff run
  in every timing, area and count metric (the two differing metrics are the
  Magic DRC count, a deck that is now off, and the OpenROAD thread warning).
  Variant differences are therefore effects of the knobs.
* **Hold margins stay at 0.30/0.25.** Lower margins close in one placement
  (hold25) and fail in another (dens55hold25, −0.11 ns at the fast corner), so
  they are luck; higher margins (hold35) push utilisation to 72.0 % where the
  router no longer converges cleanly (one violation left at the iteration
  cap, then antenna repair and a second pass stuck at two), and 0.40/0.35
  (sprint-6i, 72.6 %) never routed. The routability cliff is between 71.4 % and 72.0 %.
* **The synthesis strategy stays at the default**: AREA 2 does not route
  clean and DELAY 1 inflates the design past the cliff.
* **There is margin to be had for free**: density 65 % (+1.32 ns setup slow,
  +0.30 ns hold fast) and an 18 ns clock target (≈ +2.3 ns setup slow at
  20 ns, hold unchanged) both close everything with more slack than the
  signoff run; density 55 % also helps, so the response to density is not
  monotonic and single-knob differences of about 0.3 ns should be read as
  placement sensitivity, not as a trend.

### Second batch (2026-09-19): around the two winners

Eight variants at once on one 32-vCPU cpu5c pod. Setup slack is given at the
variant's own clock target and, for the three 65 % clock variants, re-timed at the real
20 ns clock (post-layout STA on the same extracted layout,
`scripts/pod_sta.sh`).

| run | knobs | DRC | util | setup slow @ target | setup slow @ 20 ns | hold fast | hold typ | result |
|---|---|---|---|---|---|---|---|---|
| 6h (signoff) | 60 %, 20 ns | 0 | 71.2 % | +0.95 | +0.95 | +0.16 | +0.35 | reference |
| **dens65clk17** | 65 %, 17 ns | 0 | 71.0 % | +0.80 | **+3.80** | +0.21 | +0.45 | closes at 58.8 MHz; validated, see below |
| dens65clk18 | 65 %, 18 ns | 0 | 70.9 % | +0.57 | +2.57 | +0.21 | +0.47 | closes; gate-level tests pass |
| dens65clk19 | 65 %, 19 ns | 0 | 70.9 % | +1.09 | +2.09 | +0.23 | +0.52 | closes; gate-level tests pass |
| dens55clk18 | 55 %, 18 ns | 0 | 71.0 % | +0.83 | ≈ +2.8 (not re-timed) | +0.12 | +0.31 | closes, hold thinner than 6h; gate-level tests pass |
| dens62 | 62 % | 0 | 70.9 % | +0.81 | +0.81 | +0.21 | +0.45 | closes; gate-level tests pass |
| dens67 | 67 % | 0 | 70.9 % | +0.39 | +0.39 | +0.25 | +0.52 | closes, thin setup; gate-level tests pass |
| dens70 | 70 % | – | 71.0 % | – | – | – | – | local congestion: repair not converged after 3 h 16 min; stopped |
| clk17 | 60 %, 17 ns | (4) | – | – | – | – | – | detailed routing at 4 violations by iteration 43; stopped, superseded by dens65clk17 |

**dens65clk17 is a validated candidate to replace sprint-6h**, with every
step of the validation run on the pod: all 72 flow steps clean (routing DRC 0,
antenna 0, LVS 0); at the real 20 ns clock setup +11.11 / +8.65 / +3.80 ns
and hold +0.21 / +0.45 / +0.86 ns at fast / typ / slow, TNS 0 (four times the
signoff run's slow-corner setup margin and about 30 % more fast-corner hold);
its netlist passes the gate-level system tests (6 of 6) and firmware tests
(11 of 11) (`scripts/pod_gl_test.sh`); and the Tiny Tapeout precheck of its
GDS (`scripts/pod_precheck.sh`) gives the same table as sprint-6h: foundry
DRC and all geometry checks pass, the same two SRAM-macro checks fail
(36 LEF pin errors, layers (25,0) and (16,0)). The density axis alone stays
jagged (62 %: +0.81, 65 %: +1.32, 67 %: +0.39 ns), so the clock target is
the knob that buys margin reliably: over-constraining the implementation to
17 ns makes the repair steps work harder on exactly the paths that limit
20 ns operation. Adopting it means `PL_TARGET_DENSITY_PCT: 65` and
`CLOCK_PERIOD: 17` in `src/config.json` (info.yaml's 50 MHz unchanged), a CI
tag run for the bit-identical rebuild, and a new submission; that decision was
open until `v0.3-signoff` (2026-09-21, below), which adopted these settings
together with a new power grid.
Runtime and cost: about 2 h 15 min per flow on a cpu5c pod and about 5 h on
the older cpu3c pods (both with two flows per 8 vCPU); the trial and the
first batch together cost $7.22, the second batch (flows, gate-level tests,
re-timing and precheck, 3 h 50 min of one 32-vCPU pod) $4.27. The final metrics of every completed variant are
kept in `docs/data/flow-variants-2026-09-19/`.

### Further checks on dens65clk17 (2026-09-21)

Independent checks before the adoption decision, each by a separate checker
with the material findings re-derived by a second one; the reusable ones are
in `scripts/layout_check/`.

* **Numbers audited.** Every figure in this section was recomputed from the
  raw run files. The four slips found (dens65 +1.32, not +1.33; dens55clk18
  typ hold +0.31, and its 20 ns value is an extrapolation, not a re-timing)
  are corrected above; none concerns dens65clk17. The 20 ns re-timing really
  ran at 20 ns: register-to-register slack rises by exactly 3.000 ns at every
  corner, the I/O-limited fast and typ corners by 2.4 ns (I/O delay is 20 % of
  the period: 3.4 → 4.0 ns, the same 4.0 ns as sprint-6h's signoff STA), and
  power scales by 17/20. The SDC stored in `dens65clk17_sta20/final/sdc`
  still reads 17 ns because STAPostPNR does not write one; the step evaluated
  LibreLane's base.sdc at 20 ns.
* **Independent LVS (RETRACE, the CI's L5b)**, run locally with the CI's
  pinned tools; sprint-6h as the control reproduces the CI result exactly.
  The candidate: 62,186 of 62,186 placements matched, 35,447 net groups agree
  with the DEF and with nl.v, 0 of 581 pin rectangles misplaced, 0 undriven
  or multiply driven nets, 55 of 55 cells identical to the PDK, the KLayout
  extractor agrees net for net. The CI lvs job would still have failed on
  it: RETRACE's `test/test_tempo.py` asserted `len(d2) == 52`, sprint-6h's
  number of standard-cell masters, and the candidate uses 56 (it adds
  `a21o_2`, `and2_2`, `and3_2`, `and4_2`, `mux2_2` and drops `or3_2`).
  Fixed in RETRACE 0091088 (the expected master set now comes from the DEF),
  pinned in `lvs.yaml`: the suite passes on both layouts (20 passed,
  1 skipped, as in CI).
* **Netlist equivalence.** Yosys proves the candidate's routed netlist
  equivalent to sprint-6h's at all 3,046 compare points (2,832 flops matched
  by instance name, 190 SRAM input bits through a registering stand-in,
  24 output bits; `scripts/layout_check/netlist_equiv.sh`, under 2 min),
  and in both netlists all 2,833 clock sinks reach `clk` through buffers only
  (`clkpol.py`). Everything verified at gate level on sprint-6h therefore
  carries over, independently of the gate-level simulations, which are
  zero-delay functional runs (timing evidence is STA only, as for sprint-6h).
* **Antenna, foundry deck.** The IHP antenna deck, which the Tiny Tapeout
  precheck does not run, finds 0 violations in 23 rule categories on both
  layouts (`run_drc.py --antenna_only` from the PDK's
  `libs.tech/klayout/tech/drc`, in the LibreLane image, about 2 min each).
  Worth having, since the candidate carries 109 antenna diodes against 164.
* **What got worse.** Per-corner STA at 20 ns, re-run locally on both
  layouts: nothing that matters at 50 MHz. Every setup category is better at
  every corner (slow corner: reg→reg 0.95 → 3.91, input→reg 1.28 → 4.29,
  reg→SRAM 1.75 → 4.06, SRAM→reg 3.11 → 3.80 ns, now the critical path,
  `A_DOUT[31]` → `u_a[29]`), and the worst hold is better at every corner.
  The regressions: one max-cap violation instead of three, but larger
  (`net109`, a `buf_1` driving a 2.5 mm decode net, 0.449 pF against 0.300;
  paths through it have ≥ 3.9 ns setup slack); a new slow-corner slew
  violation on the SRAM's `A_REN` (0.630 ns against the liberty's 0.595 ns
  table limit, so its checks are slightly extrapolated, as for the `A_BM`
  pins in both layouts; `A_REN` setup 5.76 ns, hold 0.46 ns); more endpoints
  near, not below, the worst hold (fast corner, below 0.30 ns: 6 → 12); and
  60 of the 76 SRAM input pins have less hold margin (the lowest is still
  0.40 ns). Routed wirelength is 12 % shorter, vias 4 % fewer, power at
  20 ns 0.9 % lower.
* **`CLOCK_PERIOD: 17` on Tiny Tapeout's side.** Nothing in tt-support-tools
  or tt-gds-action (precheck, stats, datasheet, gl_test, shuttle assembly)
  reads `CLOCK_PERIOD` or compares it with `clock_hz`; TT supplies no SDC for
  IHP, so LibreLane's base.sdc applies (period from `CLOCK_PERIOD`, I/O delays
  20 % of it); chip-level STA uses TT's own constraints with stand-ins for
  the user projects; TT's own tinyQV projects constrain below their
  info.yaml clock. The visible consequence: the CI summary,
  `tt_submission/stats/metrics.csv` and `resolved.json` of an adopted build
  show the 17 ns figures (slow-corner setup +0.80 ns, 13.7 mW), not the 20 ns
  ones. A clean 17 ns signoff implies a clean 20 ns one, since every 20 ns
  check is looser or equal.
* **Precheck.** The candidate's table equals sprint-6h's with the tools at
  da63c99; upstream has since fixed the Layer check (`docs/PRECHECK.md`), so
  a tag run's precheck will differ from both in that row.
* **Comparing builds.** A raw GDS hash differs between identical builds (the
  write time is in every BGNLIB/BGNSTR record);
  `scripts/layout_check/gdsnorm.py` zeroes those stamps. All sprint-6h
  copies (arm64 local, CI, x86 pods) give one normalised hash,
  41f5ae42e64d83bd; the candidate's pod build is 3df5c51f2bf289f6 (nl.v sha1
  c82493ca). A CI build of the candidate that matches these carries all the
  evidence above; one that does not needs the 20 ns re-timing, RETRACE and
  the equivalence check rerun on the CI artefact (about 15 min locally).
* **Rebuilt with the CI's toolchain.** The same configuration run on the
  Mac mini with the LibreLane image the CI runner uses (arm64, Docker,
  `scripts/remote_harden.sh`; 1 h 54 min) reproduces the pod's x86 nix build
  exactly: normalised GDS hash 3df5c51f2bf289f6 on both, `nl.v`, `pnl.v`,
  DEF, SDC and LEF byte-identical, the SPEF identical apart from its date
  line, and all 212 final metrics equal
  (`docs/data/flow-variants-2026-09-19/dens65clk17-arm64-mini.metrics.json`).
  So a CI tag run of these settings is expected to produce this very
  layout, and the checks above apply to it; the comparison after the tag run
  remains the confirmation.
* **Robustness of the settings.** A 17 ns target has routed in one of two
  tries (clk17 at 60 % did not), 18 ns in three of three. If Tiny Tapeout's
  answer on the Pin check forces a re-harden (a floorplan or PDN change,
  `docs/PRECHECK.md`), only the settings carry over, not this layout, and
  18 ns is the safer fallback.

Adoption, in order (the RETRACE fix is done, 2026-09-21):
keep a rollback copy of sprint-6h (`tt_submission/`, `runs/wokwi` and
`test/gate_level_netlist.v` are gitignored and get overwritten; the
`v0.2-signoff` CI artefacts expire on 2026-12-16); set
`PL_TARGET_DENSITY_PCT: 65` and `CLOCK_PERIOD: 17` (with a note that 17 ns
is an implementation over-constraint) in `src/config.json` and check that the
regenerated `config_merged.json` is identical to
`src/variant-dens65clk17.json`; commit and tag (the tag run also republishes the public
viewer); compare the CI build with the pod's as above; refresh the local
submission copies from the tag run and update the docs; submit through the
Tiny Tapeout portal.

## Adopted: v0.3-signoff (2026-09-21)

Commit 42399f0 on main, tagged `v0.3-signoff`, is the current signoff and
submission. It takes the dens65clk17 settings together with option C of
`docs/PRECHECK.md` for the power grid. The adoption steps above were
followed (the regenerated `config_merged.json` equals the tested option-C
configuration apart from the PDN script's file name), with the local option-C
hardening, not the pod's dens65clk17 build, as the reference for the CI
build:

* `src/config.json`: `PL_TARGET_DENSITY_PCT: 65` and `CLOCK_PERIOD: 17`,
  with a note that 17 ns is an implementation over-constraint (info.yaml's
  50 MHz is unchanged); the hold margins stay at 0.30 / 0.25.
* `src/pdn_cfg.tcl`: Metal4 stripes only west of the SRAM column plus one
  full-height pair east of it, the SRAM ring fed through the Metal1 rails,
  so every VPWR/VGND pin spans the full tile height and the Pin check passes
  without a waiver.

**CI tag run** [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696):
the `gds` job passed on the mini's self-hosted runner (19:19:30 → 21:40:26
UTC, 2 h 21 min); the `lvs` job (RETRACE 0091088) passed: 62,262 of 62,262
placements matched, 35,478 net groups agree with the DEF and with nl.v,
55 masters with 0 pin mismatches, 0 of 572 pin rectangles misplaced, 0
undriven or multiply driven nets, supplies ok, 54 of 54 cells identical to
the PDK, pytest 20 passed, 1 skipped; `gl_test` passed (system 6/6); the
`viewer` job passed and deployed the layout viewer for v0.3 (GitHub Pages was
then in branch mode, and the next push to `main`, `87223d3`, replaced it with
the branch's files at 2026-09-21 23:54 UTC (pages-build-deployment run
35669595786); on 2026-10-26 the site returned 404 until the viewer job of the
dry run on `main`, run 40328753431, republished it at 15:16 UTC that day);
`precheck`
passed all 9 checks (the foundry DRC took 2 h 9 min on the hosted runner): the
first fully green GDS workflow.

**The CI build is the local option-C hardening, exactly.** The hedge's
option C (`docs/PRECHECK.md`, 2026-09-21), hardened locally with the CI's
LibreLane image, and the tag run's build have the same normalised GDS hash,
da2f004d33660ca0 (`scripts/layout_check/gdsnorm.py`); the submission's
`.v` and `.lef` are byte-identical to the local nl.v and LEF; all 207 shared
final metrics are numerically equal. All local signoff evidence therefore
applies to the submission layout (`tt_submission/`).

| Metric | Sprint-6h (`v0.2-signoff`) | dens65clk17 (pod) | **`v0.3-signoff`** |
|---|---:|---:|---:|
| routing DRC / antenna / Netgen LVS | 0 / 0 / clean | 0 / 0 / clean | **0 / 0 / match** |
| setup slack at the flow's target: fast / typ / slow | +9.86 / +6.71 / +0.95 (20 ns) | +8.71 / +6.25 / +0.80 (17 ns) | +8.92 / +6.45 / **+0.59** (17 ns) |
| setup slack re-timed at 20 ns: fast / typ / slow | +9.86 / +6.71 / +0.95 | +11.11 / +8.65 / +3.80 | +11.32 / +8.85 / **+3.59** (TNS 0) |
| hold slack: fast / typ / slow | +0.16 / +0.35 / +0.71 | +0.21 / +0.45 / +0.86 | **+0.21 / +0.50 / +0.96** (TNS 0) |
| instances / utilisation | 62,151 / 71.2 % | 62,186 / 71.0 % | 62,262 / 71.0 % |
| slow-corner max-slew warnings | 16 | 17 | 25 |
| SRAM supply droop at worst-case SRAM power (3.64 mW) | – | 10.0 mV | **6.9 mV** |
| TT precheck | 7 of 9 (tools da63c99; Layer and Pin fail) | the same | 9 of 9 (current upstream tools, local); CI: **9 of 9** |

Further evidence on the identical layout, all local: the IHP antenna deck
finds 0 violations; Yosys proves the routed netlist equivalent to
dens65clk17's at all 3,046 compare points, and dens65clk17's was proven
equivalent to sprint-6h's, so it implements the sprint-6h layout's logic; the
gate-level system tests pass 6 of 6 and the firmware tests 11 of 11 on this
netlist (CI runs the system tests only); the worst Metal1 rail carries 19 %
of its DC limit at worst-case SRAM power; the full Tiny Tapeout precheck with
current upstream tools passes all 9 checks on this GDS. The 17 ns target
routed clean again on both re-hardened power grids (A1 and C), so the
settings held up through a PDN change. Worse than dens65clk17: slow-corner
setup at 20 ns 3.80 → 3.59 ns and slow-corner max-slew warnings 17 → 25.
The metrics of the submission
(`tt_submission/stats/metrics.csv`, the CI summary) show the 17 ns figures,
as expected (slow-corner setup +0.59 ns, power 13.6 mW).

Rollback: `v0.2-signoff` stays as a tag (sprint-6h), and a copy of its
submission (`tt_submission/`, the gate-level netlist and `config_merged.json`)
is kept locally in `runs/v0.2-signoff-rollback/`. The local `tt_submission/`
(commit 42399f0, workflow run 35644092696), `runs/wokwi` (the tag run's
`GDS_logs`) and `test/gate_level_netlist.v` now hold the v0.3 build.
Remaining (2026-10-26): the final GDS run on `main` (by about 2027-01-08) and
the final Release with its artifacts, then the submission through the Jane
Street form and, if the organisers require it as well, the Tiny Tapeout portal
(a question for them in "Questions for the organisers" of `docs/COMPETITION.md`;
sent 2026-10-26 and again on 2026-11-11 as (c); not answered: their reply
received by 2026-11-19 said they were checking with Tiny Tapeout, and the one
received by 2026-11-20 says only "We'll send details on submitting closer to
the deadline."). Superseded: no further hardening run was made (2026-11-11:
the layout of `v0.3-signoff` passed the shuttle's precheck unchanged through
the custom GDS action), and the submission form, read on 2026-12-27, says no
separate Tiny Tapeout submission is needed. What remains is in
`docs/STATUS.md`, "Open items".
