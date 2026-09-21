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
| L5b Independent LVS | the sign-off GDS against its own DEF, netlist and LEF, with an extractor independent of LibreLane's Magic/Netgen | RETRACE (`github.com/elementalcollision/retrace`, pinned commit): placements, net partition vs DEF and vs `nl.v`, pin names and pin geometry vs LEF, electrical sanity (one driver per net; every POWER pin on one net and every GROUND pin on another), cell geometry vs the PDK, and a second (KLayout) extractor; six faults planted in a copy of the GDS (via open, mirrored cell, Metal2 bridge, swapped SRAM labels, VDD-VSS short, rail cut off from the grid) must each be reported where they were planted | `.github/workflows/lvs.yaml`, called by `gds.yaml` after the gds job; runnable by hand against an earlier run; on failure it draws the findings on the die (`lvs_where.png`); a manual run with `drill` plants the six faults and draws them |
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
`test/cosim/gen.py` emits programs from a weighted mix of categories with
constraints (valid addresses, terminating loops, `HALT` at the end):
ALU/shift/bit-field ops, memory, immediate and timed pin ops, `RDTIME` /
`WAITT`, the host FIFOs (`PUSH`/`POP` and the non-blocking variants with
`BTO`/`BNTO` branches, blocking only where the pre-loaded H2C words and the
C2H depth guarantee completion), the CRC unit (random width, polynomial,
init, refin, 1..8-bit feeds), the serializers (random configuration in
timeline and master-clock modes, all line codes, transmit and receive
through the uio pad loopback, `SSTAT` after a wait long enough for the bits
to shift, `SSTOP`; and SPI master/slave pairs, one unit generating the
clock on a uio pin and the other running on it in external-clock mode,
exchanging words in both directions through the loopback), signal flags and
`WAITSIG`, `IRQ`, `RDSTAT`, timed input samples (`INT`), undefined
encodings (random words with an undefined opcode or sub-opcode, which must
execute as `NOP` and, for opcodes, set `STATUS.illegal`), r0 as a source
and as a discarded destination, and the watcher
(`WATCH`/`WAITE`/`WAITP` on uo pins, uio pins the program drives, constant
inputs and out-of-range pin indices, with edges made by immediate and timed
writes, one to three toggles so overrun occurs, one-shot waits armed after
the writes, disabled watchers, and `RDTIME`-based timeouts spread around
the event time so both outcomes occur; the only waits without a timeout are
level-low waits on pins that read as constant 0, whose event is certain).
By default the harness also drives the five user inputs ui_in[7:3] with a
per-seed schedule of random toggles (`stimulus.py`: each pin at its own
random intervals of 2..60 cycles), applied on both sides in the cycle whose
TIME the event names, so the watcher, `INT`, `INP` and the receivers see
real external edges through the input synchronizer and not only the chip's
own loopback; the probe `test_stim_probe.py` checks the schedule's timing
rule (a level applied at TIME t is in PINS from t + 2) on both sides.
By default a second program runs on thread 1
(`.org 0x200`, half the length), so the two threads interleave on the
barrel and share POUT, the data words, the FIFOs, the flags and the
serializer units; the shared resources are partitioned so every blocking
operation still completes (flag bits 0..2 and 4..6 per thread with bits 3
and 7 as start handshakes the other thread may wait on, serializer unit 0
for thread 0 and unit 1 for thread 1, and the FIFOs in one of two regimes by
seed parity: non-blocking ops only in both threads, which exercises the
empty and full paths under contention, or a per-thread quota of the
pre-loaded H2C words and of the C2H depth that every FIFO op is charged to,
times the iteration count inside a loop, so both threads use the blocking
`POP`/`PUSH` too and always find their word or slot whatever the
interleaving), and thread 1's registers and halt code are compared too. Output timing is
compared as well: the harness watches all 14 pad pins and the IRQ line
through PinBus, anchors PinBus's cycle counter to the RTL's TIME once per
run, and checks the complete list of pad edges (TIME, pin, level) against
the ISS's pin log, so every immediate, timed and serializer-driven edge of
every program has to land on the same cycle in both models; a random
`IRQ_MASK` is written per seed before the run, so the IRQ line follows the
program's `IRQ` instructions, its pushes (C2H non-empty) and its halts. The harness
(`test/cosim/test_cosim.py`, `common.py`) pre-loads the same words into H2C
on both sides, runs the same pad model as the system tests (PinBus:
loopback and pull-ups), calibrates the ISS start phase against the RTL once
(an `RDTIME` probe program, then `Machine.align_start`), and compares after
`HALT`: r1..r7, POUT, PINCFG, HALTCODE, the 256 data words, the C2H FIFO
contents, FLAGS and STATUS. Triage tools: `test_trace.py` (first diverging
instruction), `test_ser_probe.py` (serializer receive timing and pad
latency sweeps), `test_watch_probe.py` (watcher sweeps: pin kind, condition,
immediate and timed edges, gap before the wait, timeouts around the event
time), `test_stim_probe.py` (watcher events, `INT` and `INP` samples of the
external stimulus), `test_ser_trace.py` (cycle-by-cycle serializer registers
of both models). `coverage.py` reports, for a seed range, the mnemonics the programs
contain and retire on the ISS per thread, the blocked attempts of the
blocking instructions, and the outcomes of the conditional ones (branches
taken or not, waits ending by event or timeout, non-blocking FIFO ops
succeeding or not, watcher conditions, serializer modes and word lengths);
every mnemonic of the ISA is retired within 200 seeds.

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

## 8. Co-simulation findings (generator extension, 2026-09-17)

Extending the generator to the FIFOs, the CRC unit, the serializers, the
signal flags, timed outputs, timed input samples and the watcher, with the
start phase calibrated, found fourteen places where the ISS did not model
the RTL's cycle-level behaviour (one of them a spec inaccuracy). The RTL was right each time (it follows
ISA.md 4.6, 4.7 and NOTES-ser.md, and its serializer modes are validated by
the protocol peer models); the ISS was corrected and ISA.md 4.6 and 4.7 now
state the rules:

1. `SSTOP` kept an unread received word valid, so a later `SIN` returned it
   at once where the RTL waits for a fresh word (a whole word's worth of
   TIME difference in the following `RDTIME`).
2. A `SOUT` word and a `SIN` arm took effect in the cycle of the instruction,
   so a bit boundary in that cycle loaded or sampled one bit early; the RTL
   registers both (visible next cycle).
3. The ISS decoded NRZI on receive; the RTL commits sampled levels. `SSTAT`
   also reported `rx_bits_left` while not armed.
4. The ISS pad model had no output register stage: an output written at
   TIME t reached `PINS` at t+2 instead of the RTL's t+3, which shifted
   loopback receives by a bit at periods below three cycles (found with an
   `INT`-based latency probe on both the timed-output and serializer paths).
5. Master-clock mode was a free-running clock over the timeline shifter; the
   RTL gates the clock on activity, loads immediately when idle, ends a word
   at its last sample and never underruns. Manchester sub-events used a
   "time has passed" test that fired late after a mid-cell arm, and the
   mid-bit level was driven from a stale bit with no word in flight.
6. `SCFG`/`SPER`/`SSTART`/`SSTOP` were applied in the cycle of the
   instruction and Manchester sub-events were recomputed from the current
   period every cycle; the RTL's registers update at the clock edge and the
   sub-event targets are latched per cell, which mattered when a program
   reconfigured a unit that was still armed from an earlier sequence (the
   generator does that whenever a sequence ends without `SSTOP`).
7. (master/slave pairs) The ISS masked a transmit word to its length; the
   RTL keeps the full register and, in clocked modes, a drive event that
   lands after the last bit was driven but before it was sampled re-indexes
   the word past its length and shows a bit of the unused part. Both models
   now show the same bit; the corner is noted in ISA.md 4.7.
8. The RTL samples whenever the receiver is armed; `rx_en` only gates the
   Manchester receive path and the clock of a receive-only master. The ISS
   stopped sampling with `rx_en` clear, which differed for a unit left armed
   by a sequence without `SSTOP` and reconfigured as a transmit-only master.
9. (two threads) `RDSTAT` bit 11 is "other thread active" (`run & ~halted`
   in the RTL); the ISS reported the other thread's `run` bit, which stays
   set after `HALT`. Found by two-thread programs reading `RDSTAT` after
   the other thread had halted; ISA.md 4.10 now says "active".
10. (pad-edge comparison) Immediate pin writes (`SETP`/`CLRP`/`OUTP`/
    `PINCFG`) bypassed the ISS's pad register stage: the pad was latched
    inside the peripheral tick, after the execute phase had already changed
    POUT, so those edges appeared one cycle earlier than the RTL's while
    timed and serializer edges were right. The pad is now latched at the
    start of the cycle, before any instruction executes. Only the edge log
    could see this: end-state comparison and `INP` are blind to it.
11. (pad-edge comparison) A timed output whose target had already passed
    ("late") was applied by the ISS in the cycle of the instruction; the RTL
    writes every timed output into the queue first, so a late entry fires
    in the next cycle and reaches the pad the cycle after. Queue entries now
    carry their enqueue cycle and cannot fire in it.
12. (watcher sequences) The ISS evaluated the watcher, and captured `INT`
    samples and serializer receive samples, on a `PINS` vector that already
    held the POUT writes of the same cycle, and a `WATCH` (or the arm of a
    `WAITP`) was in effect in its own cycle. The RTL's `PINS` is a register
    (bits [15:8] are the POUT register) and so is the watcher configuration:
    an event on a uo pin is stamped one cycle after the write, the earliest
    event after `WATCH` is the next cycle, and a POUT write and a capture or
    sample in the same cycle do not see each other. Found by the watcher
    sequences (uo-pin event times one cycle apart) and confirmed by the
    directed watcher probe (`test_watch_probe.py`: 2,240 combinations of pin
    kind, condition, immediate and timed edges, gap and timeout; the old
    model differed in 1,058 of them, the corrected one in none). The
    peripherals now sample the vector registered at the start of the cycle.
13. (watcher sequences) An event in the cycle a `WAITE`/`WAITP` completes:
    the RTL's completion clears `pending` with priority, so that event is
    not latched; when the consumed event was still pending, a coincident
    edge sets `overrun` instead, and a level condition re-triggers the next
    cycle. The ISS latched it as a new event (a second wait on a constant
    level returned the completion cycle instead of the one after it; a
    second edge in the completion cycle left `pending` set where the RTL
    has `overrun`). The ISS watcher is now a registered-state model updated
    in the RTL's priority order; ISA.md 4.6 states the rules.
14. (undefined encodings) ISA.md 3 said that undefined sub-opcodes of the
    group opcodes (0x1D.7, 0x1E.5–7, 0x1F.7) set `STATUS.illegal` like
    undefined opcodes do, and the ISS did so. The RTL's core only checks the
    opcode field (`is_unit_op` covers a whole group) and each unit completes
    an undefined sub-opcode as a no-op, which is also what the formal ISA
    model (`formal/isa/tempo_isa_spec.v`) expects, so the ISS and ISA.md now
    say the same: undefined opcodes (0x0F, 0x1B, 0x1C, 0x2F) set the flag,
    undefined sub-opcodes complete in one slot unflagged. They are not quite
    silent either: the core writes every unit op's read data to `rd`, and
    the units return 0 (SER, SYS) or the thread's CRC value (CRC) for an
    undefined sub-opcode, so `rd` is cleared or loaded with the CRC (the
    sweep showed a thread-1 register holding the CRC value where the ISS
    had left it alone). Found by the generator's `illegal` category (random
    undefined words). Flagging or neutralising them in the core would be a
    few gates, but a change to the signed-off RTL, so the behaviour is
    documented instead.

The start-phase calibration also settled the earlier `RDTIME` question: the
RTL's first instruction sees TIME 1, the ISS default, and the phase does not
depend on prior host traffic (every SPI transaction is an even number of
cycles), so the generator no longer needs to clear registers after `WAITT`.
Result: **224 seeds match, none mismatching** with all categories enabled:
40 and 24 (programs of 80 steps) on the Mac, 160 on the Mac mini's VM
(25,138 instruction words in that sweep) and 16 with the master/slave
category alone; plus 120 timeline, 192 master-mode and 72 Manchester
receive-probe combinations identical. With two threads (the default since
2026-09-18): **296 of 296 seeds match** (56 on the Mac, 160 in the mini's
VM with 93,350 instruction words, 80 natively on the mini with 80-step
programs). With the pad-edge comparison (also since 2026-09-18): **272 of
272 two-thread seeds match with all 35,434 pad edges identical** (8 and 24
on the Mac, 160 in the mini's VM, 80 natively on the mini with 80-step
programs). The 2026-09-18 extensions, each swept as it landed: watcher and
`INT` (40 two-thread and 16 single-thread seeds on the Mac, 160 in the
mini's VM, 80 natively on the mini with 80-step programs, and the 2,240
watcher-probe combinations), the two FIFO regimes (24 + 24 on the Mac, 80
natively), `J`/`JALR`/`OUTPB`/`OUTTB` (24 + 16), the external stimulus
(24 + 16 and the 180 stimulus-probe combinations), the IRQ line (24 + 16)
and the undefined encodings with r0 operands (24 + 16). The final tree,
with everything enabled: **24 two-thread and 16 single-thread seeds on the
Mac, 160 in the mini's VM (94,064 instruction words, 18,789 pad edges) and
80 natively on the mini with 80-step programs (48,770 words, 10,692 pad
edges), all matching.** Sweeps run on the mini with
`scripts/remote_cosim.sh` (docs/RUNNER.md), in its VM or natively.
