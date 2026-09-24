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

### Lane-parallel co-simulation (`lanes/`, 2026-09-18)

`lanes/` runs the same comparison at scale, one random program per lane.
The chip's netlist is simulated bit-sliced (64 lanes per `uint64` on the CPU
with numpy, 32 per `uint32` on the Apple GPU in one Metal kernel generated
from the netlist and launched through MLX), next to a vectorised port of the
ISS (`lanes/iss_vec.py`, identical to `iss.py` in every state field every
cycle on 320 lockstep programs and 1,104 more in other configurations). Two
netlists: the generic-gate netlist Yosys makes from the RTL (22,894
primitive gates, 2,764 flops) and the signoff netlist
`test/gate_level_netlist.v` (the sg13cmos5l cells with their liberty
functions: 30,734 primitive gates, 2,832 flops), both with the SRAM macro as
a per-lane array. A lane is loaded and run as `test_cosim.py` runs the DUT:
the SRAM image written directly, reset, then `IRQ_MASK`, `PUSH` and `CTRL`
over the real SPI host port, the seed's stimulus on ui_in[7:3], the PinBus
pad model, the halt read from the core, 64 cycles recorded after the last
`HALT`. It is compared on the same keys, with the pad edges as a per-lane
hash. The start-phase probe gives the RTL harness's calibration
(`align_start(0)`). A mismatch is re-run scalar (the scalar ISS against one
netlist lane keeping its edge list) and classified against the known causes
(`lanes/whatif.py`). All 20 mismatching seeds checked with `test_cosim` on
the RTL under Icarus fail there with the same diff.

* 10,000 seeds (two threads, all categories, stimulus, random `IRQ_MASK`),
  4,096 CPU lanes, on the mini: 9,992 match; the 8 mismatches are 5 × A1 and
  3 × finding 15 (section 8).
* 100,000 seeds on the GPU in one run (98 s on the M5 Max): 99,908 match. The
  92 mismatches are 57 × A1, 23 × finding 15 and 12 × finding 16.
* The same 100,000 seeds on the signoff netlist: for every seed the compared
  state (every field, and the pad-edge hash) equals the generic netlist's,
  and the same 92 mismatches come out with the same diffs.
* The same on the `v0.3-signoff` routed netlist (2026-09-24, the Mac mini;
  the tag run's `tt_submission` netlist of 42399f0, 30,736 gates and 2,832
  flops once compiled), with the `v0.2-signoff` netlist above as the
  control: every program's compared state equals the generic netlist's for
  1,200,000 programs on both (seeds 1-100,000 with two threads and with one,
  and 2,000,001-3,000,000), with the same mismatching seeds and diffs (92,
  116, 1,120); the classified sweep of the million is identical block by
  block to the generic one (791 A1, 259 finding 15, 70 finding 16, none
  new). As everywhere in `lanes/`, this is a zero-delay functional check
  (buffers and delay cells are wires, the SRAM a behavioural array, the cell
  functions from the typical liberty file); timing is STA's. The programs
  are tied to their sources: `lanes/netlist.py` records the SHA-256 of the
  routed netlist (or the RTL) next to the compiled JSON, rebuilds or refuses
  a JSON made from other files, and the reports name the netlist they
  simulated.
* One million further two-thread seeds (300,001-1,300,000) in 19 minutes
  with every mismatch classified (`lanes/sweep.py`): 998,866 match; the 1,134
  mismatches are 756 A1, 282 finding 15 and 96 finding 16, none new.
* 500,000 single-thread seeds (100,001-600,000) in 11 minutes: 499,419
  match; the 581 mismatches are 253 A1, 257 findings 17/18, 58 finding 15
  and 13 finding 16, none new.
* Throughput: the Metal evaluator does 63 / 176 / 252 / 227 M lane-cycles/s
  at 4K / 16K / 64K / 128K lanes since the 2026-09-21 rework (6.8 / 17 / 50 /
  82 M before), the numpy one 0.85 M at 4K lanes (the mini's M4 Pro GPU: 101
  M at 16K lanes during a sweep, 10 M before). The first end-to-end harness checked about
  1,000 programs/s (3.7 million an hour); building the programs in Python
  (`make_program`, mostly the assembler) was the limit, not the simulation.
  The streaming supply (`lanes/pipeline.py`) fixes that with long-lived
  workers on large vectorised ISSs and `lanes/fastasm.py`, an assembler
  word-identical to `tools/tempo/asm.py` on 170,000 generated programs and
  1.3 million fuzzed ones, spot-checked against it in every run. With it:
  - M4's 100,000 seeds take 26.6 s on the M5 Max instead of 97.6 s, with
    the same 92 mismatches and diffs.
  - A million seeds (1-1,000,000) take 215 s on the mini: 4,651
    programs/s, or 16.7 million an hour. All 1,095 mismatches are known
    causes (721 A1, 278 finding 15, 96 finding 16).
  - Classification (`lanes/whatif.py`) re-runs mismatching seeds in the
    lanes of one CPU netlist, each read out in the cycle it finishes: the
    1,095 take 18 s instead of 390 s, with the same cause for every seed and
    netlist results identical to one-lane re-runs (every compared field and
    all 183,174 pad edges).
  - `lanes/sweep.py` streams all its blocks through one pipeline and
    classifies in the background: a million seeds (2,000,001-3,000,000) on
    the mini in 236 s including classification (the per-block sweep: 458 s),
    with identical results block by block: 998,880 match, 1,120 mismatches,
    all known causes (791 A1, 259 finding 15, 70 finding 16).
  - Batched lane loading and cheaper per-program work in the workers (each
    proven exact) take that to 196.7 s on the mini, and `lanes/fleet.py`
    runs a sweep across the M5 Max and the mini: 8,000,000 further seeds
    (3,000,001-11,000,000) in two 4M runs, 8,440 and then 10,293 programs/s
    including classification, all 8,716 mismatches known causes (6,141 A1,
    2,001 finding 15, 573 finding 16, 1 finding 15 + A1).
  - The Metal kernel now splits each word's logic over 16 SIMD groups and
    reads the state as uint4 quads (a 256-cycle step at 16,384 lanes 10
    times faster on the M5 Max), and the vectorised ISS costs 26-30% less
    per program (the mini / the M5 Max). Both are exact. The kernel is bit-identical to the numpy
    evaluator (`test_sim_mlx`, on the M5 Max and the mini), and on the mini
    every per-seed readout digest of seeds 5,000,001-6,000,000 equals the old
    kernel's. The ISS equals the previous VecISS in every state array on
    28,100 programs and stays in lockstep with `iss.py`. A million-seed
    sweep on the mini (2,000,001-3,000,000) went from 196.9 to 173.3 s
    (5,771 programs/s), identical block by block. The workers building
    programs now set the pace. The mini's M4 Pro miscompiled the first
    version of the kernel's thread indexing (one gate wrong in one lane):
    `test_sim_mlx` caught it there, and the kernel now uses the form that
    both GPUs compile correctly (`lanes/README.md`, Metal kernel).
  - Program generation in C (`lanes/fastgen.c`, 2026-09-21): a port of
    `test/cosim/gen.py`, of the `random.Random` calls it makes and of
    `tools/tempo/asm.py`'s encoding of its lines. It builds a two-thread
    program in ~15 us instead of ~0.34 ms, with the same image, category
    counts and H2C words as `make_program`. Evidence: 6.3 million seeds on
    the mini and 0.8 million here in 25 configurations with 0 mismatches,
    the random core value for value and state for state, and an
    adversarial review whose findings were all fixed. The workers check
    one program in 256 against `cosim.common.make_program` itself, and
    fastgen switches itself off (the Python path takes over) while
    `gen.py`, `asm.py`, `isa.py` or `make_program` differ from the versions
    it was verified against. A million-seed sweep on the mini went from
    187 to 118 s (8,480 programs/s), identical block by block. The workers
    now wait for the main process.
  - Classification from the lane (2026-09-21, `lanes/sweep.py --classify`):
    a mismatching seed can be classified from the readout vector its lane
    was harvested with instead of a CPU netlist re-run. Nothing compared
    changes after a lane is DONE (the core halted, the host port idle, the
    last queued timed output fired within ~49 cycles of the last HALT, inside
    the 64-cycle window): 0 changes to DONE+300 in 44,865 lanes, and the
    GPU's harvested vector equals the re-run's DONE vector for every seed
    compared. The re-run still decides "base" and "new", seeds whose inputs
    digest differs from the rebuilt seed's or that reached the stimulus
    horizon, and a 1-in-16 sample checked word by word (a disagreement fails
    the sweep). The recorded results are identical in the three modes
    (`cpu`, `vector`, `both`): on 300,000 GPU seeds, 347 mismatches, 0
    disagreements. `vector` is the default since 7,000,000 seeds in `both`
    (5M on the M5 Max, 2M on the mini: 7,549 mismatches, all known causes)
    gave 0 disagreements. Classification CPU per mismatching seed:
    152 ms before, 129 ms re-run (each ISS class run once), ~30 ms from the
    vector at sweep scale.
  - The ISS in C (`lanes/fastiss.c`, 2026-09-22): a port of `iss.py`'s
    `Machine`, statement by statement, inside VecISS's lane harness, which
    the supply workers now run instead of VecISS (0.04 ms of ISS per program
    in a worker instead of ~0.2 ms). Evidence on the M5 Max: every lane
    equal to `iss.py` in every state field after every cycle on 50,000
    gen.py programs (25,000 per thread mode, time0 1), 4,996 more at length
    120 and time0 0 and 24,000 random images (every encoding, both
    serializers in every mode, TIME past 2^31 and 2^32, post windows 0-5,
    TIMEOUTs); the same readout vectors, status, cycles and coverage
    counters as VecISS on 1,250,000 seeds through the workers' loop
    (1,000,000 of the harness default, 150,000 one-thread, 100,000 with a
    horizon of 800, all at time0 1, the slot phase the sweeps do not use);
    ASan and UBSan builds clean on 9,000 lockstep programs and 30,000
    harness seeds; every planted fault caught by the check meant for it. An
    adversarial verification then found no wrong result; what it did find is
    fixed: header and argument checks the C side lacked, a schedule read
    from the caller's array at step time, a load interrupted by Ctrl-C that
    could leave a lane reading past its old schedule, checks that defaulted
    to time0 1 while every sweep starts at time0 0, constants outside the
    fingerprint, `remote.sh` shipping and deleting the hosts' builds. After
    the fixes: 10,000 lockstep programs at time0 0, 4,000 random images and
    100,000 harness seeds at time0 0, 0 differences (the verification's own
    time0-0 runs, 1,700,000 harness seeds on the mini among them, found none
    either). On the mini at the final source (its own build): 12,000
    lockstep programs and 500,000 harness seeds, 0 differences; a
    million-seed sweep there went from 80 to 55.6 s (18,000 programs/s),
    identical block by block, the classification from the lane's vector
    having taken it from 90 to 80 s before. It self-tests in every worker process (against VecISS at both
    slot phases) and switches itself off (the workers use VecISS) while
    `iss.py`, `isa.py`, VecISS's harness semantics, the readout layout or
    cosim's start and read-out of a run differ from the versions it was
    verified against. The workers run no spot check of it: the netlist
    comparison checks every vector, and a wrong one is classified `base`
    (not reproduced) by the scalar re-run (`lanes/README.md`).
* Mutation and fault simulation at scale: see section 4b.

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

At scale (`lanes/mutation.py`, 2026-09-18): the same catalogue against the
lane-parallel co-simulation (section 3). Each mutant is synthesized to its
own generic-gate netlist and runs the same 4,094 random two-thread programs
on the GPU (a program kills it when the compared state differs from the ISS
on a seed where the unmutated netlist matches, or when the lane does not
halt). **33 of the 45 mutants that change the netlist are killed**, against 7
of 46 by the campaign's co-simulation with 6 seeds (`mem_lane1_src` mutates
the generic RAM, which the lanes replace by the SRAM macro); 32 with the
two-thread programs and `ser_lead_polarity` with 4,091 single-thread
programs (serializer slave mode is only generated with one thread). The
number of programs that detect a killed mutant ranges from 17 of 4,094
(`tio_int_stale`) to all of them. The 12 survivors are what this co-simulation
cannot see by construction: host activity during a run (`fifo_pop_empty`,
`fifo_no_rescue`, `sys_h2c_ovf_never`, the three arbiter mutants,
`host_ctrl_swap`: the host only pre-loads and the state is read by name),
writes to r0 (no program reads them back), reset-release timing
(`top_rst_unsynced`), the proven-equivalent `fifo_tail_nowrap`, and two
generator gaps: `core_lb_lane_swap` (a byte load of a word the program wrote
itself is rare: loads read data words at random) and `core_to_on_all` (`BTO`
and `BNTO` always follow the instruction that sets TO).

Gate-level faults (`lanes/faults.py`): 4,096 stuck-at faults (stuck-at-0 and
-1 on 2,048 random gate outputs) planted one per 32-lane group of one
netlist, every group running the same programs as fault-free groups on the
GPU (131,200 lanes). With 256 programs per fault **74.7% are detected on the
generic netlist and 75.8% on the signoff netlist** (`v0.2-signoff`; 76.4% on
`v0.3-signoff`, 2026-09-24: sites drawn from its own netlist, and the same
within one standard error) (about 900 of them by a
program that no longer halts); the curve is nearly flat after 128 programs
(67% after 32), so the rest is out of reach of this harness rather than of
more programs. By the registers their same-cycle fan-out reaches, the
undetected faults of the generic run sit mostly in the host port (431; its
read paths only show on MISO, which no lane compares), the serializers (306),
the top-level glue registers (150), the timed-I/O unit (127) and the core
(125); a fault is counted once for each module it reaches.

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

### Findings of the lane-parallel sweeps (`lanes/`, 2026-09-18)

The lane-parallel harness (section 3) ran 100,000 two-thread seeds
(`make_program(seed, 60, ALL_OPS, 3, threads=2, stim=True)`, the stimulus
schedule, `irq_mask_for(seed)`) on the generic-gate netlist and on the
signoff netlist: 92 seeds mismatch, the same on both netlists, and every one
checked (20 seeds, all causes) fails `test_cosim` on the RTL under Icarus
with the same diff. Two causes are ISS modelling errors (the RTL is right,
entries 15 and 16) and one is a generator artefact (A1, no model
difference). `lanes/` does not change the ISS, the generator or ISA.md,
which stay the reference of the existing sweeps; the entries give the change
each would need, and `lanes/whatif.py` models 15, 16 and A1 so that later sweeps
report only mismatches with a new cause (all 92 of the 100,000-seed run are
explained by them). A second run of 50,000 single-thread seeds
(`threads=1`: both serializer units in one thread, including master/slave
pairs through the uio loopback) gave 67 mismatches: 31 A1, 8 × entry 15, and
28 with two more causes, entries 17 and 18, neither an error in a per-cycle
rule of the ISS: 17 is the ISS's start state in the co-simulation, 18 a
counter-width corner of the RTL. `F17Machine` models 15 to 18; with it all
67 are explained, and seeds 1-400 with one and two threads still match.
Eight of the 28 were re-run on the RTL with `test_cosim` (`COSIM_THREADS=1`)
and fail there with the same diffs.

15. (lane-parallel netlist sweep, 23 of the 100,000 seeds) A `SIN` that pops
    the receive result register in the same cycle as a new word
    completing. The RTL tests "result register free" on the registered
    `rx_result_valid_q` (`src/tempo_ser.v:468`), which is still 1 in the pop
    cycle, so the new word takes the overrun branch (`tempo_ser.v:472-473`):
    it is dropped, `overrun` is set and the pop clears `valid` at the clock
    edge. The pop is `rx_pop_0 = is_sin && sel0 && rx_valid_0`
    (`src/tempo_ser_block.v:93`), in the `SIN`'s execute cycle. The ISS
    clears `rx_valid` inside `h_sin` (execute phase), and the same cycle's
    `_ser_rx_push_bit` then finds the register free and keeps the word
    without setting `overrun`. From then on the models hold different words,
    and every later `SIN` returns a different value (seed 9294: `sin r3, 0,
    22` returns 0x16 on the RTL, 0xf on the ISS). The RTL follows the spec:
    ISA.md 4.7 moves a completed word to the result register "if it is free,
    else dropped and `overrun` set", and its cycle-level rule that
    `SCFG`/`SPER`/`SSTART`/`SSTOP`, a `SOUT` word and a `SIN` arm take effect
    from the cycle after the instruction applies to the pop in the same way;
    it is the serializer counterpart of item 13 (a consumer's clear takes
    effect at the end of its cycle, and a coincident producer event sees the
    old state and sets `overrun`). ISA.md's list should name the pop ("... and
    an arming or a pop by `SIN` take effect from the cycle after the
    instruction executes"). ISS change: record the cycle of the last pop and
    treat the register as full for a word completing in that cycle
    (`lanes/whatif.py`, `F15Machine`; timeline, clocked and Manchester
    receive all go through the same completion path). Directed reproducer
    (one thread; NRZ timeline receiver on pin 3, 1-bit words, period 4.5):

        li r3, 0x10060
        scfg 0, r3
        li r3, 0x480        ; SPER 4.5
        sper 0, r3
        rdtime r3
        addi r3, r3, 4
        sstart 0, r3
        sin r1, 0, 1        ; arm, pop word 1
        sin r2, 0, 1        ; pop word 2
        nop
        nop
        nop
        sin r6, 0, 1        ; pops the waiting word in the cycle the next word completes
        sstat r4, 0         ; RTL 0x10012 (overrun), ISS 0x10011
        halt 1

    With two or four NOPs the models agree. Seeds 4656 (SPI master loopback,
    2-bit words), 7212 (timeline receive, 9-bit words; the dropped word
    reaches the pads through `OUTP`) and 9294 (timeline, 5-bit words) were
    the first three; with the ISS change each matches on every key, and seeds
    1-1000 still match.
16. (lane-parallel netlist sweep, 12 of the 100,000 seeds) An `SCFG` that
    flips `msb_first` while an armed receiver is in the middle of a word.
    The RTL does not shift received bits: `rx_shreg_q` holds each bit at a
    fixed position (NOTES-ser.md S6, "an indexed mux, not a physical shift
    register"). A committed bit replaces the one bit
    `rx_widx = msb_first ? (rx_nbits_q - rx_pos_q) : rx_pos_q`
    (`src/tempo_ser.v:249-251`; `rx_nbits_q` holds nbits-1), with
    `msb_first = cfg_q[21]` read from the live configuration at each commit.
    `rx_shreg_q` is cleared only when `SIN` arms the receiver
    (`tempo_ser.v:459-463`); a completed word resets only `rx_pos_q`, and the
    result register takes the whole merged register (`tempo_ser.v:464-470`).
    The ISS (`_ser_rx_push_bit`) shifts left for MSB-first, ORs the bit in at
    `rx_count` for LSB-first, masks the word to `nbits` and clears
    `rx_shift` after every word. While the bit order stays the same for a
    whole word every position 0..nbits-1 is written exactly once and the two
    agree. After a mid-word flip the RTL writes the rest of the word from the
    other end: positions that already hold bits of this word are
    overwritten, positions no bit of this word reaches keep the previous
    word's bits (or 0 after the arm); the ISS moves the bits already
    received. Seed 74307: word 1 is all ones and `scfg 0, 0x3d802a` sets
    `msb_first` at bit 13 of a 28-bit word, so bits 26..14 are never
    rewritten; the next `SIN` returns 0x7ff8000 on the RTL and 0 on the ISS.
    ISA.md 4.7 defines `msb_first` only as "bit order within a word", and its
    cycle-level rules make reconfiguring an armed receiver legal (`SCFG`
    takes effect from the next cycle, an armed receiver keeps sampling until
    `SSTOP`), but it does not say what a bit-order change does to a word in
    flight. The RTL implements the documented design (NOTES-ser.md S6), so
    the ISS is the side to change; ISA.md 4.7 should state the rule ("the
    k-th bit of a received word is written at index `msb_first ? nbits-1-k :
    k` of a word register, with the `msb_first` in force at that bit; the
    register is cleared by the arming `SIN` only, so after a mid-word change
    of `msb_first` the bits already received stay where they are and
    positions not written in the current word keep their previous value"),
    or declare a mid-word bit-order change undefined and keep the generator
    from producing it. ISS change: write each bit at that index, drop the
    clear at word end and store the whole register as the word
    (`lanes/whatif.py`, `F16Machine`, which includes finding 15). The
    transmit side uses the same live index (`cont_idx`, `tempo_ser.v:201`)
    while the ISS shifts `tx_shift` right for LSB-first, so a mid-word flip
    on transmit may differ the same way; no seed has shown it and it has not
    been checked. Directed reproducer (one thread; NRZ timeline receiver on
    SER1, pin 0 driven by `POUT`, period 8.0):

        li r1, 255
        pincfg r1
        clrp 1
        li r1, 0x10000      ; rx_en, in_pin 0, NRZ timeline, LSB first
        scfg 1, r1
        li r1, 0x800        ; SPER 8.0
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8        ; arm; word 1 = 0x00
        setp 1              ; the first five bits of word 2 are 1
        rdtime r4
        waitt r4, 28
        li r1, 0x210000     ; the same configuration with msb_first, no SSTOP
        scfg 1, r1
        clrp 1              ; the last three bits of word 2 are 0
        sin r3, 1, 8        ; netlist 0x18, ISS 0xf8
        halt 0

    The five ones land LSB-first at indices 0..4; the netlist then writes
    the three zeros at indices 2, 1, 0 (0x18), the ISS shifts 0x1f left three
    times (0xf8). Seeds 10285, 11796, 24683, 26203, 42654, 44573, 59147,
    64331, 67269, 74307, 86688 and 87067 mix timeline NRZ and Manchester
    receives, both units, both directions of the flip, 17- to 32-bit words;
    each is a unit left armed by an earlier `SIN` (no `SSTOP`) and then
    reconfigured, usually from a subroutine, the same pattern as item 6. All
    twelve fail `test_cosim` on the RTL under Icarus with the same register
    diff; with the ISS change each matches on every key, and seeds 1-400 and
    the finding-15 seeds still match.

17. (lane-parallel netlist sweep, 20 of the 50,000 single-thread seeds; not
    an ISS rule error) The state of the pad synchronizers at the first
    instruction. In the RTL, `uio_sync0/1`, `ui_sync0/1` and `pins_prev`
    (`src/tempo_tio.v:109-139`) are cleared only by `rst`. They clock every
    cycle through reset release, the host's SPI program load and the CTRL
    write, and neither `run` nor `time_rst` touches them (`time_rst` clears
    only `time_q`, `tempo_tio.v:98-107`). So at TIME 0 the netlist already has
    `pins_q = 0x0200ff`: the uio pull-ups read 0xff and `ui[1]` (CS_n) reads 1.
    The cosim and lanes ISS runs (`iss_run`, `iss_run_with`) start the
    `Machine` as if the program came straight out of reset. Its `_sync0`,
    `_sync1`, `_pins_tick` and `_pins_prev` are 0 (`tools/tempo/iss.py:268-271`),
    so PINS reads 0 in TIME 0-1 and reaches the pads only at TIME 2. Only the
    first instructions can see this, in two ways. An `INP` at TIME 1 reads 0
    on the ISS and 0x200ff on the RTL (10 seeds). A rising-edge `WATCH` issued
    by the first instruction on a pulled-up uio pin sees prev 0 and level 1 at
    TIME 2 on the ISS, so it latches a phantom edge stamped 2 and `WAITE`
    returns 2; the RTL sees no edge and the wait times out with `TO` set
    (10 seeds; the later register, data and pin-event diffs follow from it).
    ISA.md 1.4 defines PINS [7:0] and [23:16] as the pads through a 2-flop
    synchronizer, and 4.6 compares this cycle's registered vector with the
    previous one. Neither says that starting threads or restarting TIME
    resets them, nor what they hold at the first instruction. The spec's
    model of PINS as a delayed copy of the pads implies the RTL's behaviour:
    a pin held high since long before the run reads 1 and has no rising
    edge. The RTL is right. The fix belongs in the harness start state, not in
    the ISS's per-cycle rules: `iss_machine`/`align_start` should preload
    both synchronizer stages and `pins_prev` with the settled pad vector
    (bits [15:8] are POUT). ISA.md 1.4 should say: "The PINS synchronizers
    and the edge-detect register run continuously from reset; starting
    threads or restarting TIME does not reset them, so at a thread's first
    instruction PINS already reflects the pads." (`lanes/whatif.py`, `F17Machine.align_start`.) On the netlist harness `pins_prev` is still
    0x0000ff during TIME 0, because CS_n reaches `pins_q` only one cycle
    earlier. No program can see this: the earliest `WATCH` takes effect at
    the end of TIME 1, and by then `pins_prev = pins_q = 0x0200ff`. Directed
    reproducers (one thread, no stimulus, IRQ mask 0):

        watch 0, 2          ; TIME 1: rising edge on uio[0] (pulled up, never moves)
        li r3, 40
        waite r2, r3        ; RTL 0x29 (timeout), ISS 0x2 (phantom edge)
        rdstat r4           ; RTL 0x2 (TO), ISS 0x0
        halt 0

        inp r1              ; TIME 1: RTL 0x200ff, ISS 0x0
        inp r2              ; TIME 3: 0x200ff on both
        halt 0

    With the settled start state the ISS gives the RTL's values in both.
    Seeds 4728, 10701, 10793, 14003, 20600, 21659, 26608, 30918, 44040 and
    45643 (first `INP`), and 13245, 13309, 14083, 20314, 24784, 26741, 40212,
    44647, 45161 and 47133 (phantom edge). Each matches on every key with the
    change, and seeds 1-400 (one and two threads) still match.
18. (lane-parallel netlist sweep, 8 of the 50,000 single-thread seeds) The
    `tx_bits_left` field of `SSTAT` for a 32-bit word in a clocked mode (SPI
    master or external-clock slave), between the drive of its last bit and
    the sample of that bit. The RTL's transmit position counter is 5 bits
    (`reg [4:0] tx_pos_q`, `src/tempo_ser.v:78`). `tx_nbits_q` holds nbits-1,
    and `adv_fire` requires `tx_pos_q <= tx_nbits_q` (`tempo_ser.v:229`),
    which is always true when `tx_nbits_q` = 31. The clocked branch advances
    the counter on every drive edge with no bound (`tempo_ser.v:436`, "done is
    decided by sampling"). So the drive edge after the 32nd bit wraps
    `tx_pos_q` from 31 to 0, and later drive edges, while the last bit is
    still unsampled, advance it further. `tx_bits_left = tx_nbits_q -
    tx_pos_q + 1` (`tempo_ser.v:499`) then reads 32, 31 and so on. The ISS's
    `tx_pos` is an unbounded integer (`iss.py:1340-1342`) that stops at 32,
    so it reads 0 (`iss.py:1121-1123`). The data line is the same on both
    sides, because the ISS already indexes the word with `cont_idx & 31`
    (item 7). Words shorter than 32 bits never reach the wrap, and both sides
    report 0. The timeline path stops the counter at `tx_pos_q == tx_nbits_q`
    (`tempo_ser.v:437`) and never overflows. ISA.md 4.7 lists `[15:8]
    tx_bits_left` without a formula. The corner rule for this window (item 7)
    defines only the data line, so the spec does not decide the case.
    NOTES-ser.md S3 ("bit counters run 0..nbits-1 ..., status fields are
    computed as nbits_m1 - pos + 1") implies a count down to 0. The RTL's 32
    is therefore a 5-bit overflow, against the RTL's own design note, and not
    an intended value. The RTL is signed off, so the precedent of item 14
    applies: document the corner in ISA.md 4.7 ("in clocked modes, after the
    last bit of a 32-bit word is driven and before it is sampled, further
    drive edges wrap the position counter, and `tx_bits_left` reads 32, 31,
    ...") and mask the ISS's `tx_pos` to 5 bits in the clocked tick
    (`lanes/whatif.py`, `F17Machine._ser_tick_clocked`). If the RTL is changed
    instead, widen `tx_pos_q` to 6 bits or stop `adv_fire` one past
    `tx_nbits_q`. Either way `cont_idx` must stay 5 bits (the item 7
    re-index). In every seed the unit is an external-clock slave whose master
    sent fewer clock edges than the word needs or used a different cpol/cpha,
    so the last bit is never sampled. The `SSTAT` value then reaches
    registers, data memory, POUT and the pads through arithmetic, stores and
    `OUTP` (seeds 18176 and 46982). Directed reproducer (one thread; SER0 as
    an SPI slave, cpol 0, cpha 0, LSB first, out pin 2, in pin 3, clock on
    uo[4] = POUT bit 12 toggled by software):

        li r1, 176226        ; out_pin 2 | in_pin 3 | clk_pin 12 | tx_en | clk_src
        scfg 0, r1
        sstart 0, r0
        li r2, 0x89ABCDEF
        sout 0, r2, 32
        nop
        nop
        li r4, 31
    L1:
        setp 0x1000          ; leading edge: sample
        clrp 0x1000          ; trailing edge: drive the next bit
        djnz r4, L1
        nop
        nop
        sstat r3, 0          ; RTL 0x2014 (tx_bits_left 32), ISS 0x14 (0)
        halt 0

    After 31 edge pairs all 32 bits have been driven and 31 sampled. With 30
    pairs the two agree (0x114). With a 31-bit word and 30 pairs, or a
    16-bit word and 15 pairs, both report 0 (0x14). So in the same state the
    RTL reads 0 for shorter words and 32 only for a 32-bit word. Seeds 3759,
    4128, 18176, 22848, 35203, 37892, 41804 (a second drive edge re-advances
    0 -> 1: `tx_bits_left` 31, `r5` 0x71f14 against 0x70014) and 46982
    (data[32] 0x22800000 against 0x2800000). Each matches on every key with
    the ISS change, and seeds 1-400 (one and two threads) still match.

A1. (generator artefact, 57 of the 100,000 seeds; not a model difference) A
    timed output (`SETPT`, `CLRPT`, `OUTT`) still queued at `HALT`, firing
    after the ISS's window. `test/cosim/gen.py:23` says "timed outputs are
    drained with a final `WAITT` before `HALT`", but `gen.py:719` decides
    whether to emit the drain (`rdtime rt; waitt rt, 64`) from
    `self.used_timed` when the main body ends, and the subroutines are
    generated after the `halt` line (`gen.py:724-730`). A thread whose timed
    outputs are all in subroutines gets no drain and halts with an output
    queued 20-50 cycles ahead. `iss_run` stops two cycles after the last
    `HALT` (`test/cosim/common.py:166`, `m.run(2)`), while the RTL harness
    (and the netlist lane) keep recording until the STATUS poll sees the
    halt, fire the output at its target TIME and show a different final
    POUT, plus the pad edges one cycle later when a pin changes (seeds 1941,
    3846, 6432, 7359, 8721 were the first). The unchanged ISS run 64 cycles
    past the halt matches on every key in all 57. Fix: set `used_timed` while
    generating the subroutines (or emit the drain unconditionally), or give
    `iss_run` a post-halt window as long as the RTL's.
