# TEMPO Verification Plan — v0.1

Verification is a judged deliverable. Every claim in the PRD maps to an
artifact below. Tools: cocotb 2.0.1 + Icarus 13 (RTL and gate level),
Verilator 5 (lint, fast random co-sim later), SymbiYosys (formal), Python
reference models.

## 1. Layers

| Layer | What | How | Location |
|---|---|---|---|
| L0 Lint | every RTL file | `verilator --lint-only -Wall`, yosys `read_verilog` | `make lint` |
| L1 Unit | each module in isolation | cocotb directed + constrained-random | `test/unit/<module>/` |
| L2 Core co-sim | `tempo_core` + generic memory vs. Python ISS | random instruction streams (ALU/branch/memory subset), lock-step compare of PC, regs, memory after each retired instruction; thread-isolation check by running the same program on thread 0 with thread 1 idle vs. busy | `test/cosim/` |
| L3 System | full `tt_um_*` with host SPI model, firmware from `fw/` | protocol peer models: UART (tx/rx w/ baud tolerance), SPI master/slave, I2C slave (with clock stretching), later USB-LS host, 10BASE-T MAC receiver | `test/system/` |
| L4 Formal | properties on contracts | SymbiYosys (smtbmc, k-induction; abc pdr where possible) | `formal/` |
| L5 Gate level | TT `gl_test` flow on the LibreLane netlist | same cocotb system tests with `GATES=yes` | `test/` (TT Makefile); the flops are X-initialised during reset and the cell models get a 50 ps clock-to-Q (test/README.md) |
| L6 Silicon | after tape-out | MicroPython host driver on TT demo board runs the same test vectors | `tools/tempo/host_rp2040.py` |

## 2. Formal properties (priority order)

1. **Timed output exactness** (`tempo_tio`): assume an `OUTT` with time `t`
   is accepted when `signed(TIME - t) < 0`; assert `POUT` bits under mask
   equal `val` in the cycle after `TIME == t` and are unchanged by that
   entry before. Unbounded via k-induction with a free `t` and an
   auxiliary counter.
2. **Thread isolation** (`tempo_core`): two copies of the core with thread
   1 running arbitrary instructions vs. `NOP`s; thread 0's PC/regs
   sequence identical cycle by cycle (memory port granted identically).
   Bounded (k = 40) initially.
3. **FIFO** (`tempo_fifo`): no overflow/underflow, ordering, level
   correctness (unbounded).
4. **Arbiter**: host never waits more than STEAL+1 cycles; core never loses
   a granted request; mutual exclusion (unbounded).
5. **SPI slave**: given a byte-level SPI protocol assumption, the parser
   never issues a memory write with a partial word; `WRITE_MEM` writes
   the exact bytes in order (bounded).
6. **Watcher**: an edge while enabled always results in `pending` with
   `evt_time` equal to the cycle of the edge (unbounded).
7. **ISA checks (riscv-formal style)** (`tempo_core`, `formal/isa/`): a
   trace interface (TFI, `ifdef TEMPO_FORMAL`) reports every retired
   instruction; `tempo_isa_spec.v` restates ISA.md sections 3-4 for the
   core instructions and the unit-bus contract; bounded checks assert the
   trace equals the spec for every retirement, plus PC chaining, register
   consistency, r0, order, HALT/`illegal`; covers make each instruction
   class retire. `equiv.ys` proves the traced core equivalent to the
   production core.
8. **Fixed cost and isolation** (`formal/isa/cost_props.v`): the ISA.md
   1.1 cost table holds cycle-exactly for a thread whatever the other
   thread executes (bounded). Replaces the two-copy formulation of item 2.

## 3. Random co-simulation (L2)

`tools/tempo/iss.py` is the golden model: architecturally exact, and
cycle-exact for TIME-related behaviour under the fixed cost model
(1 slot per instruction, 2 for memory ops, NT=2). The generator
`test/cosim/gen.py` emits programs from a weighted opcode mix with
constraints (valid addresses, terminating loops, `HALT` at the end).
Scoreboard compares after every retired instruction. Seeds are logged;
failures are minimized by re-running with shorter programs.

## 4. Protocol peer models (L3)

Independent implementations in Python, written from the protocol
standards, not from the firmware: `test/models/uart.py` (arbitrary baud,
±3% tolerance checks, framing errors), `spi.py` (all four modes, master
and slave), `i2c.py` (slave device with registers, clock stretching,
NACK injection), later `usb_ls.py`, `eth10.py` (Manchester decode,
preamble/SFD, CRC-32 check). Each model records a timeline that the
tests turn into ASCII waveforms (`test/tempo_tb/ascii_wave.py`) and diff
against golden files (`test/system/expect/*.txt`) — "expect tests" in the
Hardcaml spirit.

## 4b. Mutation testing

`test/mutation/campaign.py` plants one representative fault at a time in the
RTL (a catalogue of 46: off-by-one timestamp compares, inverted watcher and
branch conditions, swapped operands and lanes, dropped guards and flags,
wrong reset values, a bypassed synchronizer) and runs the unit, system,
firmware, co-simulation and formal suites against each, in a scratch copy of
the repo. Mutants no suite kills are checked for equivalence with the
original module by Yosys, so a survivor is either a redundant expression or
a hole in the tests. The kill matrix and the survivors are in
`docs/MUTATION.md`; each survivor that is not equivalent is a test to write.
First campaign (2026-09-16): 44 of 45 non-equivalent mutants killed; unit
tests 93%, formal 100% of the modules they cover, firmware 29%, system 16%,
co-simulation 16%; three unit tests and two arbiter properties were added
to close the gaps it found; the one survivor is reset-release timing.

## 5. Coverage

Functional coverage collected in cocotb (Python) for: opcode executed per
thread, stall reasons, timed-output late events, FIFO full/empty,
serializer modes, CRC widths, host command sequences. Report in CI.

## 6. AI-assisted methodology (to be documented in the write-up)

Spec-first: the ISA/arch documents were written before any RTL; each
agent implemented one block from the contract with its own tests; the
integrator wrote the co-sim harness from the ISS, so the RTL author and
the golden model author are different agents. Formal properties were
derived from the contract sentences in `ARCH.md` §6.

## 7. Co-simulation findings (sprint 0)

* The first random seed matched the ISS exactly (r1..r7, POUT, PINCFG,
  HALTCODE, 256 data words).
* Seed 2 diverged because the generated program branched on a word it had
  never written: RTL simulation memory starts as X, the ISS as 0, and the
  X propagated from the PC into the unit bus and even the host port (reads
  came back as 0). Resolution: the generic simulation memory model starts
  from zero (`tempo_mem.v`, sim only) and the co-sim harness zero-fills the
  data area over SPI before each seed. Real SRAM powers up random, so
  firmware must never rely on unwritten memory; the generator will later be
  extended with "load before store" tracking to make this explicit.
* Of the next 16 seeds, 11 matched; the 5 mismatches were all traced
  (`test/cosim/test_trace.py`, per-instruction state comparison) to
  `RDTIME`: the RTL had spent ~90K cycles loading the program over SPI, and
  even with `CTRL.time_rst` written together with `run`, the thread's first
  instruction lands on an arbitrary clock parity relative to the host write,
  so `TIME` differs by one cycle from the ISS. No ALU, branch, memory or pin
  operation diverged in 500+ traced instructions. The generator now clears a
  register after using it for `WAITT`; making the ISS phase-exact relative
  to a host write is future work.
* Result after the fixes: **24 of 24 seeds match** (`COSIM_SEEDS=24`), ~2000
  instructions, every architectural comparison identical.
