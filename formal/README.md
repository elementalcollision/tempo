# Formal verification (SymbiYosys)

Tools: OSS CAD Suite (`$OSS_CAD_SUITE_BIN`, default `~/ttsetup/oss-cad-suite/bin`: `sby`, `yosys-smtbmc`,
`boolector`, `yices`, `z3`, `abc`). Run `source scripts/env.sh` first.

Each directory holds a `*.sby` job and a Verilog wrapper with `assume`/`assert`
statements inside `ifdef FORMAL` (Verilog-2005 + Yosys formal extensions read with
`read_verilog -formal`). Properties are taken from the contract sentences in
`docs/spec/ARCH.md`; see `docs/spec/VERIFICATION.md` section 2.

| Job | Property | Mode |
|---|---|---|
| `fifo/fifo.sby` | no overflow/underflow, ordering (two-token scoreboard), level | prove (k-induction) |
| `arb/arb.sby` | mutual exclusion, core never loses a granted request, host bounded wait ≤ STEAL+1 | prove |
| `tio/outt_exact.sby` | a timed write accepted before its deadline updates exactly the masked bits exactly at the deadline | prove (k-induction with auxiliary registers) |
| `tio/watcher.sby` (planned, not written yet) | an enabled edge is always latched with the exact timestamp | prove |
| `isa/isa.sby` (`bmc`) | **ISA checks, riscv-formal style**: every retired instruction's operands, result, next PC, memory address/mask/data, HALT and `illegal` equal `tempo_isa_spec.v` (the ISA.md semantics, written from the text), plus PC-forward chaining per thread, register-read consistency (shadow of a solver-chosen register/thread), r0 = 0, consecutive retirement order; over the core's TFI trace with free SRAM data, free grants, free unit completions | bmc |
| `isa/isa.sby` (`cover`) | non-vacuity: 21 covers, one per instruction class (taken branch, DJNZ loop, LB lane 3, SB lane 2, HALT halts, unit op with TO write, illegal opcode, thread 1 retiring ...) | cover |
| `isa/isa.sby` (`cost`) | **fixed cost and thread isolation**: with the port always granted and units never stalling, a thread's next instruction executes exactly 1 slot after the previous one (2 slots after LW/LB/SW/SB), whatever the other thread runs | bmc |
| `isa/equiv.ys` | the core compiled with `TEMPO_FORMAL` (the TFI trace the checks observe) is equivalent to the production core on every production output (Yosys `equiv_make`/`equiv_simple`/`equiv_induct`) | equivalence |

Run: `cd formal/fifo && sby -f fifo.sby`.

ISA checks: `cd formal/isa && sby -f isa.sby bmc cover cost` and, from the repo
root, `yosys -q formal/isa/equiv.ys` (no output = proven; it asserts).

### The TFI trace

`src/tempo_core.v` gains, under `ifdef TEMPO_FORMAL`, a retirement channel in
the style of riscv-formal's RVFI: `tfi_valid` one cycle after the edge that
committed an instruction, with `tfi_order`, `tfi_tid`, `tfi_insn`,
`tfi_pc_rdata/wdata`, the operand registers and values read (`tfi_rs_*`,
`tfi_rt_*`; rs is rd for DJNZ), the register written (`tfi_rd_*`, 0 = none),
the memory byte address, read/write lane masks and data, the TO flag before
and after, the unit result and flag-write sampled at completion, and
`tfi_halt`. Loads retire in their write-back slot; what their execute slot saw
is remembered per thread. Production builds never define `TEMPO_FORMAL`; the
`equiv.ys` proof is what lets the properties proven on the traced core be
claimed for the production core.

## Status (2026-09-15)

| Job | Result |
|---|---|
| `arb/arb.sby` | **PASS — unbounded (k-induction, depth 24)**: mutual exclusion, m_* follow the granted master, core loses only to a steal, host wait ≤ STEAL+1, free slot always goes to the host |
| `fifo/fifo.sby` | **PASS — bounded (BMC depth 20, boolector)** for level/full/empty tracking and the two-token ordering property; the k-induction step (depth 12) finds an unreachable start state (a token in storage without its `seen` flag) — needs strengthening invariants relating the scoreboard to the occupied slots. Open. |
| `isa/isa.sby bmc` | **PASS — bounded (BMC depth 30, abc bmc3, 30 s)**: every retired instruction of both threads matches `tempo_isa_spec.v` (operands read, register written, next PC, memory address/lanes/data, HALT/haltcode, `illegal`, TO untouched by non-unit ops), PC chaining, register-read consistency, r0, order; free SRAM words/grants/unit completions. smtbmc/boolector reaches depth 15 in 3 min on the same job |
| `isa/isa.sby cover` | **PASS — 21/21 covers reached** (depth ≤ 11): ADD with live operands, SRA of a negative, ROR, SEXT, BFE, SLTIU, taken BEQ, not-taken BGEU, JALR with link, looping DJNZ, BTO with TO set, taken BBS, LW with data, LB lane 3, SW, SB lane 2, HALT halting, WAITE writing TO, SYS op with rd, illegal opcode, thread 1 at order > 6 |
| `isa/isa.sby cost` | **PASS — bounded (BMC depth 26, boolector, 60 s)**: with the port always granted and units never stalling, every instruction of a thread executes exactly 2 cycles after the previous one (4 after LW/LB/SW/SB) whatever the other thread runs; `cost_cover` reaches thread 0 at order > 8 and a thread-1 load |
| `isa/equiv.ys` | **PASS — equivalence proven (Yosys equiv_simple, 2101 signal groups)**: the traced core equals the production core on every production output |
| `isa/mutants.py` | **10/10 planted bugs caught** within 1 s each (SRA as SRL, branch from PC instead of PC+1, DJNZ inverted, LB lane swap, SB full mask, TO written by any op, link = PC, SLTU signed, r0 written, HALT code dropped), each by the expected assertion |
| `tio/outt_exact.sby` | **PASS — bounded (BMC depth 40, boolector, 19 s)**: for a symbolic deadline T, value and mask, an `OUTT`/`OUTTB` accepted while `TIME < T` leaves the masked POUT bits unchanged through cycle T and sets them exactly from cycle T+1, with arbitrary `RDTIME`/`INP` traffic interleaved. Base case of the k-induction (depth 20) passes; the induction step needs invariants about the timed-output FIFO contents. Open. |

Run notes: sby copies `[files]` into the work directory, so `[script]` must
reference them by basename; `-I.` for the include.
sby's work directories (`fifo/fifo_bmc/`, `arb/arb/`, `tio/outt_exact_bmc/`, `isa/isa_*/`, ...) are
generated next to the `.sby` files and are not tracked (`.gitignore`); they hold absolute paths of the
machine they ran on. The Status table above is the record; re-run the job to regenerate them.
