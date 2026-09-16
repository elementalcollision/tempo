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

## 2026-09-15 — first LibreLane run (6x4, SRAM macro at [832,187], PL_TARGET_DENSITY 60)

| Metric (floorplan/global placement) | Value |
|---|---:|
| core area | 902,417 um^2 |
| std-cell instance area (LibreLane synthesis) | 337,433 um^2 |
| macro area | 140,183 um^2 |
| instance utilisation | 52.9% (global placement reports 51.0%) |

SRAM power: TopMetal1 is reserved by TT on cmos5l and the macro occupies
Metal1-4, so the macro's vertical Metal4 straps are extended 19 um past its
top/bottom edges (`macro/*/extend_pdn.py`) and tied to a Metal2/Metal3 ring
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
