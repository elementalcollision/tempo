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
