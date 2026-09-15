# Formal verification (SymbiYosys)

Tools: OSS CAD Suite (`/Users/dave/ttsetup/oss-cad-suite/bin`: `sby`, `yosys-smtbmc`,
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
| `tio/watcher.sby` | an enabled edge is always latched with the exact timestamp | prove |

Run: `cd formal/fifo && sby -f fifo.sby`.

## Status (2026-09-15)

| Job | Result |
|---|---|
| `arb/arb.sby` | **PASS — unbounded (k-induction, depth 24)**: mutual exclusion, m_* follow the granted master, core loses only to a steal, host wait ≤ STEAL+1, free slot always goes to the host |
| `fifo/fifo.sby` | **PASS — bounded (BMC depth 20, boolector)** for level/full/empty tracking and the two-token ordering property; the k-induction step (depth 12) finds an unreachable start state (a token in storage without its `seen` flag) — needs strengthening invariants relating the scoreboard to the occupied slots. Open. |
| `tio/outt_exact.sby` | **PASS — bounded (BMC depth 40, boolector, 19 s)**: for a symbolic deadline T, value and mask, an `OUTT`/`OUTTB` accepted while `TIME < T` leaves the masked POUT bits unchanged through cycle T and sets them exactly from cycle T+1, with arbitrary `RDTIME`/`INP` traffic interleaved. Base case of the k-induction (depth 20) passes; the induction step needs invariants about the timed-output FIFO contents. Open. |

Run notes: sby copies `[files]` into the work directory, so `[script]` must
reference them by basename; `-I.` for the include.
