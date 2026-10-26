# TEMPO synthesis area report

> Sample output only: this run is `syn/dummy/dummy_top.v` (see
> `syn/README.md`), not the real TEMPO design, generated to prove
> `syn/synth_cmos5l.sh` + `syn/report.py` work end to end. Regenerate with
> `make -C syn dummy`, or drop `--top`/env overrides to report the real design.

Generated 2026-09-15 22:27:35 by `syn/report.py` from `syn/out/stat.json`.

Top module: **dummy_top**

## Budget (IHP sg13cmos5l, Tiny Tapeout 6x4 tiles)

| Quantity | um^2 |
|---|---:|
| Die (6x4 tiles) | 916,238 |
| minus SRAM macro (RM_IHPSG13_1P_1024x32_c2_bm_bist) | -140,183 |
| = Die budget for cells + PDN/IO | 776,055 |
| Usable cell area @ 55% placement utilisation | 426,830 |
| Tile area (202.08 x 154.98 um) | 31,318 |

## Design totals

| Metric | Value |
|---|---:|
| Total cell instances (incl. 0 macro/blackbox) | 57 |
| Total stdcell area | 1,311.8 um^2 |
| Flip-flops | 16 |
| Latches | 0 |
| Estimated tile equivalents (area / 0.55 / 31,318) | 0.08 of 24 |
| % of usable cell budget (426,830 um^2) | 0.31% |
| **Status** | **OK** |

## Per-module area (hierarchical)

Each module is listed once per module *type*; `Inst` is how many times it is instantiated under its immediate parent. All other columns are that module's **total** contribution (its own per-instance stats x `Inst`), so a module instantiated twice already counts twice below.

| Module | Inst | Cells | Own cells | Area um^2 | Own area um^2 | Flops | Latches | Tile equiv | % of budget | |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| dummy_top (top) | 1 | 57 | 1 | 1,311.8 | 9.1 | 16 | 0 | 0.076 | 0.31% |  |
| &nbsp;&nbsp;└─ dummy_counter(WIDTH=8) | 2 | 48 | 48 | 1,157.6 | 1,157.6 | 16 | 0 | 0.067 | 0.27% |  |
| &nbsp;&nbsp;└─ dummy_mux2 | 8 | 8 | 8 | 145.2 | 145.2 | 0 | 0 | 0.008 | 0.03% |  |

## Top 15 cell types by count

| Rank | Cell type | Kind | Count | Area um^2 | % of total area |
|---:|---|---|---:|---:|---:|
| 1 | sg13cmos5l_dfrbpq_1 | FF | 16 | 783.8 | 59.75% |
| 2 | sg13cmos5l_mux2_1 | COMB | 8 | 145.2 | 11.07% |
| 3 | sg13cmos5l_xnor2_1 | COMB | 6 | 87.1 | 6.64% |
| 4 | sg13cmos5l_xor2_1 | COMB | 6 | 87.1 | 6.64% |
| 5 | sg13cmos5l_and2_1 | COMB | 5 | 45.4 | 3.46% |
| 6 | sg13cmos5l_a21o_1 | COMB | 4 | 50.8 | 3.87% |
| 7 | sg13cmos5l_nand3_1 | COMB | 4 | 36.3 | 2.77% |
| 8 | sg13cmos5l_and4_1 | COMB | 2 | 29.0 | 2.21% |
| 9 | sg13cmos5l_inv_1 | COMB | 2 | 10.9 | 0.83% |
| 10 | sg13cmos5l_nand4_1 | COMB | 2 | 21.8 | 1.66% |
| 11 | sg13cmos5l_nor2_1 | COMB | 2 | 14.5 | 1.11% |

*Kind: FF = flip-flop, LATCH = level-sensitive latch, COMB = combinational stdcell, MACRO = blackbox/hard macro (not in the stdcell liberty), UNKNOWN = liberty file unavailable, could not classify.*

