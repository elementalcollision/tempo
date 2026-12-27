# TEMPO Verification Plan — v0.1

Verification is a judged deliverable. Every claim in the PRD maps to an
artifact below. Tools: cocotb 2.0.1 + Icarus 13 (RTL and gate level),
Verilator 5 (lint, and the per-push RTL firmware runs, below), SymbiYosys
(formal), Python reference models.

Simulators and equivalence. Icarus is the reference simulator (4-state,
and the only one the gate-level flow runs on). Per-push CI runs the RTL
firmware suites under Verilator (`make -C test SIM=verilator`, 2-state,
about 6x faster in simulation), loading each test's image straight into the
RTL memory array (`SpiHost(backdoor=True)`) instead of over SPI. Three
properties keep that honest, checked with the boundary recorder in
`test/tb.v` (`make REC=yes`) and `scripts/sim_equiv/compare.py`
(test/README.md), Icarus 13 / Verilator 5.052, on fourteen test modules run on the RTL (below):
- Runs with and without the harness's per-cycle shortcuts (GPI clock, GPI
  log filter, skipped no-op writes, no RTL settle wait; `make SHORTCUTS=no`
  puts all four back) see the same inputs at every clock edge and produce
  byte-identical output logs (`compare.py sampled`, and the .out.log files
  compared byte for byte): 8 of 8 modules recorded on 2026-10-19
  (`test_fw_ws2812` as a whole module, all 10 tests including `time_wrap`).
  At gate level, where only the log filter and the skipped writes apply,
  the recordings are byte-identical outright (`test_fw_eth` on its current
  clock-recovery firmware, all 8 tests, one recording per test; and
  `test_fw_ws2812`, its 9 tests recorded as one module, `time_wrap` being
  skipped there; `compare.py exact`).
- A backdoor-loaded run goes through the same sequence of output states,
  MISO masked, as an SPI-loaded one (`compare.py sequence`); only the load
  gaps change length, plus, for CAN, gaps around peer frames, whose bit
  timing is anchored to `CanBusModel.start()`, which runs before the load.
  On 2026-10-19 (`make SPI_LOAD=yes` turns the backdoor off) the gaps that
  changed length were 7 of 8,845 (`test_firmware`, 8,846 states), 3 of 5,398
  (`test_fw_eth`, 5,399), 132 of 8,576 (`test_fw_spi`, 8,577), 19 of 2,520
  (`test_fw_i2c`, 2,521), 24 of 31,215 (`test_fw_bridge`, 31,216), 28 of 460
  (`test_fw_lin`, 461), 25 of 6,941 (`test_fw_ws2812`, 6,942, whole module)
  and 308 of 1,145 (`test_fw_uart`, 1,146; it boots once
  per sweep point). SPI loading adds about 11.5 ms of simulated time per boot
  (the 172-byte `ws2812.s` image loads in about 0.2 ms, so
  `test_fw_ws2812.py`'s 30 ms timeout needs no scaling),
  and `test_fw_uart_window` boots once per window point (26 ms become more
  than 400 ms), so `test_fw_uart.py` multiplies its timeout by 4 whenever the
  backdoor is off.
- Verilator and Icarus see the same inputs at every clock edge and produce
  the same output hash (`compare.py sampled`): 8 of 8 modules recorded on
  2026-10-19. `test_fw_ws2812_time_wrap` deposits the TIME register, so it
  runs on Icarus RTL only and Verilator skips it: that comparison is on the
  other nine tests, the Icarus side recorded with those nine selected
  (`COCOTB_TESTCASE`). CI re-checks this on `test_firmware` in every
  tempo-ci run (the `parity` job). Separately it
  runs `test_firmware` under Verilator from a seeded random power-on state
  (pass/fail), and `tempo-slow` runs the full RTL set under Icarus on
  demand (pass/fail, not compared).

The recorded comparison covers the eight modules of 2026-10-02
(`test_system`, `test_firmware`, `test_fw_usb`, `test_fw_eth`,
`test_fw_jtag_swd`, `test_fw_ps2`, `test_fw_onewire`, `test_fw_can`), the
five October modules (`test_fw_spi`, `test_fw_i2c`, `test_fw_uart`,
`test_fw_bridge`, `test_fw_lin`) and `test_fw_ws2812`. On 2026-10-19
`test_firmware`, `test_fw_eth` (now on its clock-recovery firmware), the five
October modules and `test_fw_ws2812` were recorded, every test passing in every
run; `test_rp2040_host_rtl` (a host driver that does not use the backdoor) is
not in it. `test_firmware` is recorded with `COCOTB_RANDOM_SEED=12345`, as the
`parity` job does: its UART RX test draws jitter from cocotb's seeded random,
so unseeded runs differ from each other (the other seven recorded modules are
deterministic; `test_fw_ws2812` draws its random words from
`random.Random(7)` and `random.Random(11)`). `make SHORTCUTS=no` and
`make SPI_LOAD=yes` (test/Makefile)
change only the Python side, so the same build serves both; `SHORTCUTS=no`
restores exactly the four shortcuts of `3d3ec56`, and `test_firmware` recorded
with and without it gives the same result as the evidence of 2026-10-02.

## 1. Layers

| Layer | What | How | Location |
|---|---|---|---|
| L0 Lint | every RTL file | `verilator --lint-only -Wall`, yosys `read_verilog` | `make lint` |
| L1 Unit | each module in isolation | cocotb directed + constrained-random | `test/unit/<module>/` |
| L2 Core co-sim | `tempo_core` + generic memory vs. Python ISS | random instruction streams (ALU/branch/memory subset), lock-step compare of PC, regs, memory after each retired instruction; thread-isolation check by running the same program on thread 0 with thread 1 idle vs. busy | `test/cosim/` |
| L3 System | full `tt_um_*` with host SPI model, firmware from `fw/` | protocol peer models: UART (tx/rx w/ baud tolerance), SPI master/slave, SPI master peer with on-edge sampling, set-up/hold checks and CS timing (`SpiMasterPeer`), nRF24L01 register oracle, I2C slave (register model, opt-in UM10204 timing checks), scripted I2C target (NACK injection, per-bit stretching), I2C controller (`I2cMasterModel`), UM10204 timing monitor, 24C02 oracle (`eeprom24.py`), USB-LS host (`usb.py`), 10BASE-T monitor / NLP driver / Manchester transmitter (with an independent-clock mode) / link-integrity reference (`eth10.py`), JTAG TAP chain (`jtag.py`), ADIv5 SW-DP (`swd.py`), PS/2 keyboard-controller host (`ps2.py`), 1-Wire bus with DS18B20 and ROM-only devices (`onewire.py`), CAN node and bus (`can.py`), UART at exact fractional bit periods (`UartMonitor(resync=True)`, `UartDriver.send_exact`), UART-to-I2C bridge references and per-command UM10204 monitors (`bridge.py`), LIN master, bus and reference slave (`lin.py`), WS2812-family LED data-line receiver (`ws2812.py`), SENT model (`sent.py`) and DMX512 line model (`dmx512.py`), built from vendor notes and secondary sources because J2716 and E1.11 were not available | `test/system/` |
| L3b Third-party decoders | the pad traces of the examples on the ISS, judged by decoders written by others | sigrok-cli 0.7.2 and libsigrokdecode 0.5.3; 41 checks and 6 planted faults, all pass on 2026-11-12; local only, skipped in CI; SENT and 10BASE-T have no decoder (`docs/SIGROK.md`) | `scripts/sigrok_check.py`, `test/tempo_tb/tests/test_sigrok_decoders.py` |
| L4 Formal | properties on contracts | SymbiYosys (smtbmc, k-induction; abc pdr where possible) | `formal/` |
| L5 Gate level | TT `gl_test` flow on the LibreLane netlist | same cocotb system tests with `GATES=yes` | `test/` (TT Makefile); the flops are X-initialised during reset and the cell models get a 50 ps clock-to-Q (test/README.md) |
| L5b Independent LVS | the sign-off GDS against its own DEF, netlist and LEF, with an extractor independent of LibreLane's Magic/Netgen | RETRACE (`github.com/elementalcollision/retrace`, pinned commit): placements, net partition vs DEF and vs `nl.v`, pin names and pin geometry vs LEF, electrical sanity (one driver per net; every POWER pin on one net and every GROUND pin on another), cell geometry vs the PDK, and a second (KLayout) extractor; six faults planted in a copy of the GDS (via open, mirrored cell, Metal2 bridge, swapped SRAM labels, VDD-VSS short, rail cut off from the grid) must each be reported where they were planted | `.github/workflows/lvs.yaml`, called by `gds.yaml` after the gds job; runnable by hand against an earlier run; on failure it draws the findings on the die (`lvs_where.png`); a manual run with `drill` plants the six faults and draws them |
| L6 Silicon | after tape-out | MicroPython host driver on TT demo board runs the same test vectors | `tools/tempo/rp2040_host.py` |

## 2. Formal properties (priority order)

1. **Timed output exactness** (`tempo_tio`, `formal/tio/outt_exact.sby`):
   assume an `OUTT` with time `t` is accepted when `signed(TIME - t) < 0`;
   assert `POUT` bits under mask equal `val` in the cycle after
   `TIME == t` and are unchanged by that entry before, and (added) that bits
   outside the mask never move. Proven unbounded (2026-10-19, task `prove`):
   k-induction with a free `t`, value and mask, 1-inductive, with asserted
   invariants over the contents of the timed-output queue (Yosys `expose`
   makes them visible; `src/` is untouched and `expose_equiv.ys` proves the
   exposed module equivalent, up to `expose` and the port wiring: the
   `memory_map` step is applied on both sides and has no separate
   cross-check for `tempo_tio`), 12/12 covers; the `bmc` task (depth 40) is
   kept. The environment is the original wrapper's: thread 0 only, ops
   `OUTT`/`RDTIME`/`INP`, one pin write, no TIME restart, thread reset or
   serializer override, inputs low, so "for ever" means inside it.
   "Unchanged" is stated through cycle `t`: the literal
   `signed(TIME - t) <= 0` is false 2^31 cycles after `t`, so the `prove`
   build guards it with a ghost "deadline passed" flag (the `bmc` build keeps
   the original text). `tio_reached_late` and `tio_fire_empty` fail the
   proof; the other `tempo_tio` mutants of section 4b are outside this
   property.
2. **Thread isolation** (`tempo_core`, `formal/isa/iso_props.v`): two copies
   of the core with thread 1 running arbitrary instructions vs. `NOP`s;
   thread 0's PC/regs sequence identical cycle by cycle (memory port granted
   identically). Proven unbounded (2026-10-19), not bounded (k = 40) as
   planned, and for both threads: two copies of the production core (no
   `TEMPO_FORMAL`); the other thread is free in each copy (any program, run,
   step, resume, thread reset, so `NOP`s are a special case); the observed
   thread sees the same free grant (stalls included), SRAM words and unit
   answers in both, and its PC, registers, halted/haltcode/`TO`, commit
   pulse and everything it drives to the SRAM and the units in its slot are
   identical every cycle (`iso_pdr`: thread 0, `iso1_pdr`: thread 1, ABC PDR;
   `iso_prove`: thread 0, k-induction with asserted invariants; 7/7 covers
   each). This is core-level isolation: the observed thread is given
   identical SRAM and unit answers, so coupling through the shared SRAM
   contents (thread 1's stores changing what thread 0 reads) and through the
   shared units is outside it. Five planted cross-thread leaks (operand read
   from the other thread, `BTO` on the other thread's `TO`, `LB` lane from
   the other thread's address) fail the proof of the thread they leak into.
3. **FIFO** (`tempo_fifo`, `formal/fifo/fifo.sby`): no overflow/underflow,
   ordering, level correctness. Proven unbounded (2026-10-19): tasks `prove`
   (WIDTH 8) and `prove32` (WIDTH 32, the width `tempo_sys` uses), DEPTH 4,
   k-induction, 1-inductive, with seven asserted invariants relating the
   two-token ordering scoreboard to the storage (tail = head + level, which
   slot holds which token); 18/18 covers at each width; the `bmc` task
   (depth 20) is kept. The proof runs on the flip-flop form of the storage
   array that `memory_map` produces; that step is cross-checked only by a
   bounded miter (depth 26, `fifo_memmap_eq.sby`). `fifo_full_early`,
   `fifo_pop_empty`, `fifo_no_rescue` and five planted ordering faults fail
   the proof; `fifo_tail_nowrap` passes (equivalent for DEPTH 4).
4. **Arbiter**: host never waits more than STEAL+1 cycles; core never loses
   a granted request; mutual exclusion (unbounded).
5. **SPI slave**: given a byte-level SPI protocol assumption, the parser
   never issues a memory write with a partial word; `WRITE_MEM` writes
   the exact bytes in order (bounded). Not written yet.
6. **Watcher** (`formal/tio/watcher.sby`): an edge while enabled always
   results in `pending` with `evt_time` equal to the cycle of the edge. That
   sentence is the symbolic-cycle part (`SC_*`) of a proof of the whole watcher
   contract of ISA.md 4.6, for both threads, with the other thread's unit ops
   free: conditions 0..3 on the registered `PINS` vector; a holding condition
   with `pending` clear sets it and `evt_time = TIME`; with `pending` set an
   edge sets `overrun` and a level never does; `WATCH` and the arming attempt
   of `WAITP` install the configuration and clear `pending` and `overrun`, the
   condition first evaluated the next cycle; a completing `WAITE`/`WAITP`
   (event or timeout) clears `pending` and does not latch a condition holding
   in its cycle, a coincident edge on the consumed event sets `overrun`, a level
   re-triggers the next cycle; events beat timeouts; the `rd` and `TO` results,
   and `rs = r0` never times out; `WAITP` arms on its first attempt only and
   clears `en` when it completes; reset and thread reset; the other thread's
   ops never change this watcher; where `PINS` comes from, and that a `POUT`
   write in cycle c is stamped c+1 on a `uo` pin; and the `INT` sampler's half
   of the last bullet (the capture takes the `PINS` vector of its own cycle, so
   a same-cycle write is not seen).
   Proven unbounded (2026-10-20), in two formulations written from the ISA text
   and not from the RTL: direct assertions over two consecutive cycles
   (`prove`, k-induction, closes at k = 2; `pdr`, ABC PDR) and a reference model
   of the watcher clocked beside the RTL and compared with it every cycle
   (`model_prove`, k-induction; `model_pdr`, ABC PDR on the plain RTL, for the
   properties visible at the ports). The bounded runs (`bmc` depth 40,
   `model_bmc` depth 30, `model_bmcx` depth 24) are kept, and the covers are
   reached (66/66 direct, 69/69 with the pad assumption, 92/92 model).
   Environment: the only assumption is that the first cycle is a reset. Later
   resets, thread resets, `time_rst`, the pads and the whole unit bus are free,
   and nothing is assumed about internal state; `src/` is untouched and
   `watcher_expose_equiv.ys` proves the `expose`d module equal to the plain
   one (up to `expose` and the port wiring, as in item 1). The `pad` task adds
   one assumption, that a `uio` pad the chip drives reads the level it drives;
   it is needed only for the c+3 stamp of a write on a `uio` pin. A watcher on
   pin 24..31, on which the ISA is silent, is a separate group (the RTL's
   choice, NOTES-tio S5: it reads constant 0) that the ISA-only tasks
   `prove_isa` and `model_prove_isa` leave out.
   `watcher_mutants.py` plants 124 faults on scratch copies of the RTL and
   every verdict is as expected: the 100 required faults are killed by `prove`
   and `model_prove`, among them seven of the eight `tempo_tio.v` entries of
   section 4b (all but `tio_late_never`, the LATE flag). The four controls
   (changes to what the ISA leaves open) survive on purpose, the two faults in
   the synchroniser flops' reset values survive as known gaps, and three faults
   that show only after about 2^k cycles are `no proof` in the induction and
   pass every bounded run. Eight more faults, on the `POUT` and pad path, are
   killed by `model_prove` alone (the direct formulation does not claim them),
   five on the way a watcher on pin 24..31 reads `PINS` by the S5 group alone,
   and one variant that is equivalent in every reachable state passes. The
   campaign's formal column (`docs/MUTATION.md`) now runs `tio/watcher.sby`
   `prove` for the five watcher-related `tempo_tio` entries
   (`tio_fall_as_rise`, `tio_level_low_inv`, `tio_overrun_on_level`,
   `tio_int_stale`, `tio_sync_short`; re-run 2026-10-20, all five killed), so
   the formal suite kills 23 of the 23 mutants it covers; `tio_late_never` has
   no formal job. Not covered: the
   serializers' sampling of `PINS` (`tempo_ser`) and the LATE flag of an `INT`;
   liveness (safety only) and any claim that the core writes `rd`/`TO` from the
   unit's answer (item 7 covers that side); push, order, full and LATE of the
   timed-output queues (item 1, thread 0 only); the reset values of the input
   synchroniser flops, which a `WATCH` or `WAITP` arm in the first cycle after a
   reset can see; NT or TOQ_DEPTH other than 2; the netlist. The list is in
   `formal/README.md`.
7. **ISA checks (riscv-formal style)** (`tempo_core`, `formal/isa/`): a
   trace interface (TFI, `ifdef TEMPO_FORMAL`) reports every retired
   instruction; `tempo_isa_spec.v` restates ISA.md sections 3-4 for the
   core instructions and the unit-bus contract; bounded checks assert the
   trace equals the spec for every retirement, plus PC chaining, register
   consistency, r0, order, HALT/`illegal`; covers make each instruction
   class retire. `equiv.ys` proves the traced core equivalent to the
   production core.
8. **Fixed cost** (`formal/isa/cost_props.v`): the ISA.md 1.1 cost table
   holds cycle-exactly for a thread whatever the other thread executes:
   with the port always granted and units never stalling, its next
   instruction runs exactly 1 slot (2 cycles) after the previous one, 2 slots
   after `LW`/`LB`/`SW`/`SB`. Proven unbounded (2026-10-19): `cost_pdr` (ABC
   PDR on the unchanged `cost` wrapper, no hand-written invariant) and
   `cost_prove` (k-induction, 13 asserted per-thread pipeline-stage
   invariants; 30/30 covers); the `cost` task (BMC depth 26) is kept. One
   copy of the core with the other thread unconstrained, so it is separate
   from item 2. Not covered: a thread's first instruction, stalled units
   (`u_done` = 0), a stolen grant (`arb.sby`'s job), `HALT` in the cost
   environment. The five planted timing mutants fail it.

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
the RTL under Icarus fail there with the same diff. The counts by cause below
were made before the ISS took the fixes of findings 15-18 (2026-09-24,
section 8) and before the generator took the fix of A1 (2026-09-25, section
8); since then the seeds section 8 names for 15-18 and for A1 all match, and
A1 (a generator artefact, not a model difference) no longer has a live cause
in `lanes/whatif.py`'s `VARIANTS` -- a mismatch of its old shape is reported
`new`. Sweeps at scale on the fixed ISS (2026-09-24, the Mac mini, the generic
netlist): the benchmark million (2,000,001-3,000,000, two threads) gives
999,209 matches and 791 mismatches, all A1, with every verdict re-run on
the CPU (`--classify both`: 0 disagreements); 3,000,001-7,000,000 gives
3,055 A1 and 500,000 single-thread seeds (100,001-600,000) 253 A1, the A1
counts of the earlier sweeps of the same seeds with nothing else; no new
cause and no seed that mismatches only in the lanes. With the generator's
fix of A1 (2026-09-25) the same three sweeps match on every seed:
1,000,000, 4,000,000 and 500,000 matches, no mismatch.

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
* The same on the RETRACE netlist (2026-09-26, the Mac mini): a netlist of
  the v0.3 GDS itself (the `tt_submission` GDS, SHA-256 7b7680ca...) whose
  connectivity comes only from RETRACE's extraction (L5b's extractor), built
  by `lanes/retrace_netlist.py` after RETRACE's electrical sanity check (one
  driver per net, no undriven load, the supplies separate), with instance
  names from the DEF placement match and net labels from the DEF net on each
  driver pin (labels only; nothing joins or splits a net). Yosys proves it
  equivalent to the `v0.3-signoff` routed netlist at all 3,046 compare points
  (`scripts/layout_check/netlist_equiv.sh`), and it compiles to the same
  lanes program, gate for gate (every net, flop, SRAM connection and
  levelled gate group). At the current source every program's compared
  state is the same on the generic, signoff and retrace netlists and matches
  the ISS, for 1,200,000 programs (the three ranges above, no mismatch on
  any); the classified sweep of the million on retrace matches every seed;
  the 4,096 stuck-at faults give the same result on retrace and signoff,
  field for field (3,131 detected, 76.4%). Planted faults are caught: a
  Metal2 bridge in a copy of the GDS stops the generator (a net with two
  drivers), and a swapped cell input or a moved flop input in a copy of the
  netlist fails the equivalence check and is caught by lanes too (a
  mismatch, or the name recovery refusing the program).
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
standards, not from the firmware, under `test/tempo_tb/models/`:
`uart.py` (arbitrary baud, ±3% tolerance checks, framing errors; two opt-in modes for exact-timing proofs, 2026-10-18: `UartMonitor(resync=True)` times every frame of a gapless stream from its own start edge, and `UartDriver.send_exact` places every bit boundary at `round(t0 + k * T * scale)` with no per-bit drift, so fractional bit periods and a sender whose clock is off by a chosen fraction are exact), `spi.py`
(all four modes, master and slave; `SpiMasterPeer`, an on-edge master peer with set-up/hold and CS-timing checks, and a `mosi_delay` option; `nrf24.py`, the nRF24L01 register oracle), `i2c.py` (slave device with registers and clock stretching, opt-in UM10204 Table 11 timing checks; I2cScriptedSlave with NACK injection; I2cMasterModel; I2cTimingMonitor; I2cBus wired-AND joiner), `eeprom24.py` (24C02 oracle), `bridge.py` (the UART-to-I2C bridge's command builders and reply parser, an exact 8N1 decoder that measures every bit edge against the ideal grid, a register-file reference for the expected replies, pad-trace window and bus-free-time helpers, and UM10204 monitors that judge each command at its own rate), `lin.py` (written from the LIN Specification Package 2.2A: master waveform generator, wired-AND bus with a transceiver's TXD and RXD delays, response decoder with the standard's timing checks, the reference slave `SlaveRef` of Figure 2.14), `ws2812.py` (written from fourteen third-party copies of the WS2812, WS2812B, WS2812B-V5/V6 and SK6812 datasheets, not from the firmware: a passive receiver that turns the edges on one data pin into bits, pixels, frames, datasheet-window violations and margins, with seven profiles (WS2812, WS2812B, the WS2812B table of 0.35/0.9/0.9/0.35 us, the Worldsemi March 2017 table, WS2812B-V5, WS2812B-V6, SK6812), inclusive bounds, and a reset that must be strictly longer than the printed value), `usb.py` (a low-speed USB host:
enumeration, NAK/retry, bus-reset/keep-alive discrimination; every packet
scheduled from the SE0-to-J transition that ended the previous one's own
EOP, USB 2.0 7.1.18.1, at a configurable +/-0.25% bit rate and EOP width.
`UsbLsHostModel` itself drives ideal edges; `ImpairedHost`, a subclass,
adds real-bus impairment knobs, each tied to a specific USB 2.0 tolerance
(its own module docstring has the full list and spec clause per knob):
SOP distortion, consecutive-edge and paired jitter, EOP dribble/width
override, D-/D+ skew, a D- glitch at a chosen offset/width strictly
between packets, a one-shot `sync_glitch` overlaid onto an actual,
currently-transmitting packet's own encoding (e.g. inside its SYNC
field), keep-alive SE0 width, and a dropped/corrupted host or device
handshake, the last two composed into `control_read_r`/
`control_write_nd_r`, control transfers with a host retry policy (USB
2.0 10.2.6) — see `docs/USB_BRINGUP.md` for what each one caught),
`eth10.py` (a 10BASE-T monitor, NLP driver, Manchester frame transmitter with an
independent-clock mode (`manchester_edge_schedule` and `drive_manchester_frame(ppm=...)`:
its own ppm offset, sub-cycle phase, DCD, jitter and TP_IDL plateau, with the
frame builders `build_udp_frame` and `frame_with_length`), and link-integrity
reference), `jtag.py` (an IEEE 1149.1 TAP chain), `swd.py`
(an ADIv5 SW-DP with WAIT/FAULT/parity handling), `ps2.py` (a PS/2
keyboard-controller host: both link directions, the IBM PS/2 Hardware
Interface Technical Reference's own timing windows T1-T5 checked
bit-by-bit, host inhibit/abort handling), `onewire.py` (a wired-AND
1-Wire bus of DS18B20-style and ROM-only devices from the DS18B20
datasheet and Maxim AN187: reset/presence timing including tRSTH,
write/read-slot timing, CRC-8/MAXIM on ROM and scratchpad data,
all-zero-data rejection, SEARCH ROM/ALARM SEARCH device enumeration up
to 8 devices, and a recorded `errors` list of every master-timing
violation seen), `can.py` (a CAN node and bus:
ISO 11898-1 bit timing with hard sync and SJW-limited resynchronisation,
stuffing/destuffing, CRC-15, bitwise arbitration, ACK/error/overload
frames, an injectable oscillator offset per node). Each model records a
timeline that the tests turn into ASCII waveforms
(`test/tempo_tb/ascii_wave.py`) and diff against golden files
(`test/system/expect/*.txt`) — "expect tests" in the Hardcaml spirit.
Negative tests exercise each protocol's own error paths against the RTL
(a bad CRC5/CRC16 or a stuffing violation silently dropped in
`test_fw_usb_negative`; DAPABORT/RESEND and bad-parity recovery in
`test_fw_jtag_swd`'s SWD tests; a corrupted-FCS frame in
`test_fw_eth10_rx_frame`, a 1518-byte corrupted-FCS frame and a 60-byte runt with a valid FCS in `test_fw_eth10_rx_rejects`, and, on the ISS only, over-long and corrupted-SFD frames in `test_eth10_rx_iss.py`; a CRC-faulted or all-zero ROM/scratchpad, an
absent device and an out-of-spec presence pulse in `test_fw_onewire`),
and at gate level (`GATES=yes`, the
`v0.3-signoff` netlist) against `test/gate_level_netlist.v`:
`test_fw_usb` 10/10 (11 tests since 2026-11-12; `test_fw_usb_ep1_nak` passed at gate level on 2026-11-15, and the 10 again on 2026-12-27 on `usb_ls_device.s` as changed in `dbd4adb`) (the original 4 plus the robustness-round and
post-round acceptance tests, `docs/USB_BRINGUP.md`; needs `NO_DUMP=yes`
too, test/Makefile's own note), `test_fw_eth` 8/8 (the two clock-recovery tests skip their 1518-byte frames here by design; their 72-byte -600/+500 ppm cases, the 60-byte reject and the reference frame run; 8/8 again on 2026-10-19 on the current clock-recovery receive firmware), `test_fw_jtag_swd`
13/13 (15 tests since 2026-11-12; the 14th and 15th passed at gate level on 2026-11-15, one test per run, and the 5 JTAG tests of the 13 again on 2026-12-27 on `jtag_probe.s` as changed in `f7a76c0`, `docs/STATUS.md`), `test_fw_ps2` 3/3, `test_fw_onewire` 3 of 10
(`test_fw_onewire_reset_presence`, `test_fw_onewire_search_two_devices`,
`test_fw_onewire_convert_and_readsp` — `COCOTB_TESTCASE`, not a
comma-separated `COCOTB_TEST_FILTER`, since cocotb 2.0.1 treats that as
one regex), `test_fw_can` 9/9 (the PS/2, 1-Wire and CAN gate-level runs
also need `NO_DUMP=yes`). The October firmware was run at gate level on
2026-10-19 on the netlist of the September runs (`test/gate_level_netlist.v`,
sha256 `6db88c1a024d8fbbb4cc...`, identical to
`tt_submission/tt_um_elementalcollision_tempo.v` from the `v0.3-signoff` tag
run), each test as its own job (`COCOTB_TESTCASE`), up to 13 at once:
`test_firmware` 11/11 with the 2026-10 `spi_master.s` and `i2c_master.s` (the
only two of its programs that changed since 2026-09-29), `test_fw_spi` 7/7,
`test_fw_i2c` 5/5, `test_fw_uart` 11/11, `test_fw_bridge` 10/10 and
`test_fw_lin` 7/7; `test_fw_ws2812` was run as one whole module (265 s), not per
test, and passed 9 of 10 (`test_fw_ws2812_time_wrap` deposits the TIME
register, so it runs on Icarus RTL only and is skipped under Verilator and at
gate level). The other firmware images (`usb_ls_device`,
`eth10_tx`, `jtag_probe`, `swd_probe`, `ps2_keyboard`, `onewire_master`,
`can_node`, `blink`, `fifo_echo`, `uart_tx_bitbang`, `uart_tx_ser`, `uart_rx`,
`uart_echo`, `trigger`, `la`) assembled byte-identical on 2026-10-19 and at `03cf3db`
(2026-09-29), so their September gate-level results stood on that date. Two of
them changed on 2026-11-12 (`usb_ls_device`, `jtag_probe`), and their
gate-level tests were run again on 2026-12-27 (above); the others, and the
October images, are byte-identical on 2026-12-27 to the images that were run
(`docs/STATUS.md`, "Gate-level runs on the current USB and JTAG programs
(2026-12-27)").
`test_rp2040_host_rtl` was not run at gate level, and `test_fw_onewire` is
still 3 of 10 (not re-run).

Every model also has a simulator-free self-test in `test/tempo_tb/tests`
(3762 tests total at 721cb9d, 2026-11-11 (3321 up to 9697a2f, 2026-10-20; 3,984 on 2026-11-12, 2,944 per push, 47 of them the sigrok tests, which skip in CI); every push runs 2722 of them (4 of these skip by design: the parity-floor cases of the UART sweep, not re-counted on 2026-11-11), and the 1040 on-demand
sweep cases, 287 of them SPI, 116 I2C, 102 UART, 121 bridge, 67 LIN, 90 WS2812, 88 1-Wire, 84 10BASE-T, 52 SENT and 33 DMX512, marked slow run with `--runslow` or the manual `tempo-slow`
workflow, `test/README.md`; 98 strict expected failures among them, all slow), independent of cocotb or Icarus: USB CRC5/CRC16
catalogue and worked-example checks, NRZI and bit-stuffing round trips, a
regenerate-and-decode check of every precomputed USB packet record
(`tools/tempo/usb_pktgen.py`) against `usb_ls_device.s`'s own literals,
`usb.py`'s own host-side timing model (inter-packet gap scheduled from the
last SE0-to-J at every +/-0.25% rate corner, EOP width, keep-alive gap
chaining, device-turnaround acceptance/rejection at the USB 2.0 7.1.18.1
boundary, receiving a real device response over a shared `FakePinBus`),
and `ImpairedHost`'s own knobs (sop/jk/kj/jit/dp_skew/eop_delay/se0/
glitch/sync_glitch/hs_fault/miss_dev_hs), each checked against a
`FakePinBus` bus trace in isolation; IEEE 1149.1 TAP walks with
setup/hold checks; SW-DP WAIT/FAULT/parity/RESEND behaviour with
DPIDR-first after line reset; and the existing UART/SPI/I2C and 10BASE-T
(Manchester/NLP/FCS) model checks, the independent-clock edge-schedule, driver and frame-builder checks in `test_eth10_model.py`, the WS2812 receiver's pinning to the printed datasheet numbers and its 59 model mutants in `test_ws2812_model.py`, and the static firmware checks of `eth10_rx.s` thread 1 (slot budget, WAITE arm point, SPER slots, CRC-lag initialisation, and the three mutants those checks must catch) in `test_eth10_rx_static.py`.
`test/tempo_tb/tests/test_usb_robustness_iss.py` (370 tests, 385 since 2026-11-12, pure ISS, no
simulator) is the wider robustness-round acceptance sweep the RTL/GL
`test_fw_usb` cases above are representative samples of — see
`docs/USB_BRINGUP.md` for the measured margins it and the RTL tests found.
`test_ps2_iss.py`, `test_onewire_iss.py` and `test_can_iss.py` follow the
same pattern for `ps2_keyboard.s`, `onewire_master.s` and `can_node.s`:
the RTL-facing peer model driven against `tools/tempo/iss.py` through a
small pinbus adapter instead of cocotb, orders of magnitude faster than
RTL simulation (1-Wire alone is otherwise ~11-16k cycles/s,
`test_fw_onewire`'s own module docstring), so each sweeps parameter and
timing corners the RTL suite's real-time budget does not reach — 19
PS/2 cases (parametrised bit-timing corners, host-command and
error-path coverage, pinned host-inhibit-race and T5-timing-violation
negatives, and F5/F6 resetting the recorded scan-code set and
typematic value to their power-on defaults), 133 1-Wire cases
(device-count and family-mix sweeps for SEARCH/ALARM SEARCH up to 8
devices including the CRC-faulted-candidate-sorts-first regression,
the exactly-full table (8 stored, truncated 0, a CRC-bad candidate
reached after it dropped) and exactly which 8 are kept past capacity
(AN187 order), SEARCH and ALARM SEARCH keeping their tables, counts
and truncated flags apart in memory and discarding their own stale
results, all-zero data rejected on the SEARCH and TEMP_ALL paths too,
reset/presence duration and delay boundaries, the tRSTH
release-to-first-slot floor, CRC-faulted and all-zero ROM/scratchpad
rejection, READSP_ONE's post-fix recovery, CONVERT_ALL's wrap-safe
timeout across the `TIME` 0x80000000 boundary, a 0-300 us host-delay
sweep over SKIP_ROM/WRITE_BYTE/READ_BYTE checked byte for byte through
the scratchpad, and a RESET-after-READ_BYTE sweep over 0-60 us host
delays x 15/30/45 us device holds — the regression coverage for all
five firmware fixes `docs/STATUS.md` lists, including `ow_reset`'s own
time cursor and release-watcher fixes), and 10 CAN
cases (500 kbit/s against one or two independent peers at +/-0.8% and
+/-1.1% oscillator offset, inside ISO 11898-1's 1.18% bound for this bit
timing, checking every frame's data content in both directions, each
frame delivered exactly once, plus every DLC 0-8 with
random data across several seeds, checked byte for byte through the RX
mailbox -- the regression test for the h_dlast/h_d0/h_d1
data-realignment fix; plus a 4-case sweep at the two-peer, opposite-sign
+/-1.1% corner with more traffic (nframes=20) and fixed integer data
seeds, pinning that corner's transient peer crc/form_eof errors and
their recovery -- see the CAN limit below). All three stay on
`test_fw_ps2`/`test_fw_onewire`/`test_fw_can` (RTL, and
`GATES=yes NO_DUMP=yes` the `v0.3-signoff` netlist) as the sign-off gate. `test_eth10_rx_iss.py` follows the same pattern for the clock-recovery receiver in thread 1 of `eth10_rx.s`: the independent-clock sender of `eth10.py` is driven against `tools/tempo/iss.py` through its own `IssBus`, with per-push cases P1-P10 (the legacy driver and its bad-FCS twin, 1518-byte frames at +/-200 ppm, 72-byte frames at -600/+500 and 300-byte frames at +400 ppm, 64- and 67-byte frames at +/-200 ppm, the minimum-length end-of-frame exits, edge-starved payloads, length and corrupted-SFD rejects, back-to-back frames with a white-box check that SER1's period is nominal between them, thread 0 running alongside, the TP_IDL plateau, the v0-versus-new comparison, and the mutants, each of which must fail) and on-demand sweeps S1-S5 marked slow (84 cases; 134 in all under `--runslow`, all passing; S1 covers -700..+500 ppm on 64/67/300/1518-byte frames).

Documented protocol-firmware limits, each pinned by its own test rather
than left as an assumption: USB meets USB 2.0 7.1.18.1's inter-packet
timing against an ideal-edge host model: host packets from 2 bit times
(~67 cycles) after the previous SE0-to-J, host handshakes 2 to 7.5 bit
times after the device's EOP, and keep-alives at the same floor. This
holds at host bit rates within +/-0.25 % (the full-speed tolerance of
7.1.11; USB 2.0 hosts and hubs send low speed at 1.49925-1.50075 Mb/s)
and host EOP SE0 widths of 1.25 to 1.5 us (7.1.13.2), with device
turnaround 3.6 to 4.5 bit times (`test_fw_usb_gap_matrix` on RTL and
`GATES=yes`; ISS sweep of every gap from 2.0 to 7.5 bit times). It
replaced `test_fw_usb_min_gap`, whose 150-cycle minimum came from the old
firmware re-arming its capture only after validating a packet, and from
the old host model measuring gaps from its own release.

The robustness round (`docs/USB_BRINGUP.md`) then went past the
ideal-edge model and fixed what it does not cover: a single-sample EOP
that needed more SE0 than USB 2.0's own 670 ns floor requires; a
first-edge capture anchor with no protection at all against a glitch
being mistaken for SYNC; USB 2.0 8.5.3.3 (a lost/corrupted host handshake
anywhere in a control transfer) unimplemented; and no impairment coverage
at all in the host peer model itself to catch any of the above in a
regression run. The fix (a SYNC-hunt front end qualifying every candidate
fall with two timed samples, `RX_K`/`RX_J2`) absorbs an SE0-shaped
glitch at every offset tested with ideal host edges, and a K-shaped one
of up to 17 cycles. A fall is still taken for SYNC edge 6 whenever both
samples read K: a K-shaped disturbance of 18 cycles or more that lasts
51 cycles or is followed within about 50 cycles by the next SYNC, or a
1-cycle SE0-shaped glitch 16-17 cycles before a SYNC whose K-to-J edges
are 20-60 ns late. A single occurrence of either costs the next packet,
recovered by one host retry, not eliminated
(`docs/USB_BRINGUP.md` "What is still not covered",
`test_fw_usb_k_glitch_recovery`) -- but the K-shaped case, repeated at the same fixed phase before every
packet, stops a control transfer completing instead of costing a bounded
number of retries: it takes every SETUP attempt until the host gives up
after three tries (`test_iss_k_glitch_repeating_exhausts_setup_retries`)
or, in a narrower band (width 18-26 cycles, offset ~40-48 cycles after
the previous SE0-to-J), loops the data stage indefinitely
(`test_iss_glitch_repeats_before_every_packet_can_livelock`;
`docs/USB_BRINGUP.md` "What is still not covered"). A second
confirmed post-round finding: every one of those glitch knobs lands
strictly between packets, never
inside a packet's own, currently-transmitting SYNC field — `sync_glitch`
overlays a one-shot in-packet disturbance instead, and a 204-case ISS
sweep across SYNC's own field (`test_fw_usb_sync_glitch_recovery`,
`test_iss_sync_glitch_inside_sync_field_stays_safe`) found every case
either has no effect, is silently dropped and recovered by one host
retry (the same outcome as the between-packet cases), or — at one
narrow offset, inside SYNC bit index 5 — corrupts the token's own
CRC5, which the device correctly rejects and the host retries
(`test_iss_sync_glitch_near_edge6_is_correctly_crc_rejected`); no case
loses a packet without recovering or corrupts a counter incorrectly.
`ImpairedHost` (`test/tempo_tb/models/usb.py`) now drives SOP
distortion, consecutive-edge and paired jitter, EOP dribble, D-/D+ skew,
EOP width overrides, D- glitches (both SE0- and K-shaped, between
packets or, via `sync_glitch`, inside one) and dropped/corrupted
host/device handshakes; `docs/USB_BRINGUP.md` has the full before/after
description and the margins measured for each (RTL, gate level and a
wider ISS-level sweep, `test/tempo_tb/tests/test_usb_robustness_iss.py`);
the jitter, skew and bit-rate margins are measured and now spot-checked
by regression tests at several inner points (docs/USB_BRINGUP.md
"Receive sampling"), not the full measured envelope.
No real host, hub, cable or pad electrics (low-speed edge rates, the
external 1.5 kOhm D- pull-up, single-ended D- reception) have been
tested. JTAG's TCK period floor is 5 cycles
(`test_fw_jtag_p5_floor`/`test_fw_jtag_p4_below_floor`); SWD's `SETUP`
itself rejects an SWCLK period below 24 cycles with `BAD_ARG` — the
smallest even P measured fully `LATE`-free on every transaction type —
after an earlier round found P=22 already tripping `LATE` on writes and
P=18 silently returning wrong data with `ACK` still `OK`
(`test_fw_swd_p24_floor`, `test_fw_swd_p22_below_floor`).
CAN's two-peer, opposite-sign +/-1.1% oscillator-offset corner is inside
ISO 11898-1's oscillator tolerance for P500's bit timing (NBT 10 TQ,
PS1 = PS2 = SJW = 3 TQ: min(PS1, PS2) / (2 (13 NBT - PS2)) = 3/254 =
1.18%), but close enough to the peer model's own limit that over enough
traffic (nframes=20) the +1.1% peer occasionally mis-samples a frame
the -1.1% peer is transmitting and logs `crc`; its error flag starts in
the end of frame, so the transmitting peer logs `form_eof` and TEMPO
counts one hardware FORM error. TEMPO samples that frame correctly (its
CRC counter stays 0) and the peer's automatic retransmission delivers it
exactly once
(`test_iss_can_p500_two_pm1pt1pct_corner_transient_errors_still_recover`,
fixed integer seeds). The two peer models alone, with no TEMPO on the
bus, show the same onset: no errors at +/-1.0%, and on some seeds at
+/-1.1% the same p0 CRC mis-sample (seen as `ack`/`form_ackdelim`,
since no third node ACKs), every frame still delivered exactly once
(`test_can_model.py`'s
`test_p500_two_peers_alone_error_onset_between_1pct_and_1pt1pct`).

**Verification finding.** An early diagnosis of the USB firmware's
"GET_DESCRIPTOR does not complete end to end" symptom attributed it to a
CRC5/serializer interaction between the RTL and the ISS. That diagnosis
was wrong and has been withdrawn: isolated directed repros (a minimal
two-word `tx_send` program driving the wire directly, examined cycle by
cycle) showed the actual cause was a firmware bug with no RTL or ISS
involvement — `SSTOP` clears `tx_en`, `rx_en` and `clk_gen` on every call
(ISA.md 4.7), and `usb_ls_device.s`'s `tx_send` never re-armed `tx_en`
with `SCFG` before the second and later transmits, so those calls handed
the pins to whatever `POUT` last held (see `fw/README.md` and section 10
of `docs/spec/PROGRAMMING.md`). No defect was found in the frozen RTL or
in the ISA it implements; the RTL and ISS are unchanged. This is recorded
here as the finding it is: a firmware/test-harness misdiagnosis, caught
before publication, not a hardware finding.

The SPI target, register device and master (2026-10) are checked twice on
the same firmware files. `test/tempo_tb/tests/test_spi_target_iss.py` runs
`fw/examples/spi_slave.s`, `spi_regdev.s` and `spi_master.s` on the
cycle-accurate ISS (`tools/tempo/iss.py`) against `SpiMasterPeer`
and the nRF24L01 oracle: frames in all four modes and both bit orders, the
SCK ceiling, the tCSS and CS-high minima, MISO enable and release, partial
bytes, a shared bus with a bus-mate, late frames that must be skipped and
reported, a 70-byte frame, the undrained C2H ring, a random contract
sequence, thread-1 coexistence, the register-device floor and the master at
fast rates. Its 23 per-push checks (P01-P23) run in every push; its seven
sweeps (S1-S7, `--runslow`) cover the full tCSS, CS-high, ceiling, random,
partial, register-device and master grids. `test/system/test_fw_spi.py` runs
the same three programs in the RTL under Icarus (seven tests: target modes,
ceiling, CS timing, framing, register device against the nRF24L01 oracle,
master at fast rates, thread-1 coexistence), with `SpiMasterPeer` sampling
on the edge and checking set-up, hold and CS timing. `test_spi_peer_model.py`
self-tests the peer model itself, including the `mosi_delay` cases.

The I2C controller and the 24C02-style target (2026-10) are checked the same
way. `test/tempo_tb/tests/test_i2c_target_iss.py` and
`test_i2c_master_iss.py` run `fw/examples/i2c_target.s` and `i2c_master.s`
on the ISS over a wired-AND bus against `I2cMasterModel`,
`I2cSlaveModel(timing=...)`, `I2cScriptedSlave` and the `Eeprom24C02`
oracle, with a UM10204 Table 11 timing monitor on the wires: Sm, Fm and the
digital-only Fm+ preset, repeated START and mixed-rate chains, clock
stretching, address and data NACK, page-write wrap, sequential and random
reads, ACK polling, the target's SDA delay and its ceilings, and the old
controller's three defects pinned on a frozen copy
(`tests/data/i2c_master_v1.s`), and a rate change between two descriptors judged by
`I2cRateAwareMonitor` (every segment by its own mode, the stricter of the two at
the bus free time and at a repeated START; every ordered pair of Sm, Fm, Fm+ and a
custom word; the previous controller, `tests/data/i2c_master_v2.s`, fails it). 260
checks run per push, including the 28 target and 22 + 11 controller mutants; 116
sweeps run with `--runslow`.
`test/system/test_fw_i2c.py` runs both programs in the RTL under Icarus
(five tests: target, controller, target corners, controller corners, host
traffic), and `test_i2c_model.py` self-tests the models and the monitor.

The UART at a host-selected baud rate (`uart_baud.s`, 2026-10-18) is checked
on the ISS and on the RTL, with the numbers of the file header asserted from
both sides (holds AT the published number, fails a little beyond it).
`test/tempo_tb/tests/test_uart_baud_iss.py` runs it against
`UartMonitor(resync=True)` and `UartDriver.send_exact`: duplex streams at nine
rates from 9600 baud to 1 Mbaud with the transmitter's pad edges on the 24.8
grid exactly (fractional periods included), spaced frames, loopback, the
sender-clock windows in 0.1 % steps at their edges and one step beyond and
+-2 % in every format, the six formats, the error paths (low stop bit, start
glitch, break, wrong parity, C2H full with the drops counted), the period
floors (25 clocks per bit, 37 with parity) and the guard that refuses a period
below them, the word-0 fields, restarts at another rate or format also in the
middle of a frame, a stale signal flag and both FIFOs surviving a thread reset,
a TIME wrap in the middle of a run, the recovery after a dropped frame or a
parity error (exact from 33 and 45 clocks per bit and not one clock below), and
the latency of a good frame's C2H word over eight start phases. Its 35 firmware
mutants (U09) are each killed by a designated check; a first attempt at the
stale-flag mutant that replaced the lines with NOPs survived, because the NOPs
let thread 0's `SIGCLR` win the race, so the mutant deletes the lines instead.
188 cases are collected per push, of which 184 run (four parametrized cases
skip by design: a parity format below the parity floor), and 102 sweeps run
with `--runslow` (300 baud duplex over 4,167,367 cycles, the windows at every
rate, random fractional periods, every format at every rate, the floors in
1/8-clock steps, the latency at every rate). `test/system/test_fw_uart.py` runs
the program in the RTL (eleven tests: rates, loopback, formats, errors,
windows, floors, spaced floors, error recovery, restart, restart survivors,
host traffic); it is the gate for the
contract numbers, and its floors and window edges equal the ISS ones to the
clock. `test_uart_models.py` self-tests the two new modes of the peer.

The UART-to-I2C bridge (`uart_i2c_bridge.s`, 2026-10-18) is the test of the
architecture's two-thread claim: both protocols are on the pads in every test.
`test_bridge_iss.py` runs it on the ISS with the stock `UartDriver` as the host,
`bridge.UartDecoder` on the bridge's TX pad, an `I2cSlaveModel` (or
`I2cScriptedSlave` for NACK and stretching) on the bus and
`bridge.JobTiming` judging every command against UM10204 Table 11 at that
command's own rate; the expected replies come from `bridge.RegRef`, written from
the register model and the command protocol, not from the firmware. The checks
(B0-B17) cover six commands back to back at both rates, a 60-byte read and a
60-byte write while that reply goes out, reply-ring back-pressure, NACK paths,
repeated START chains across a rate change, rejected commands, resynchronisation
after a cut command, a bad stop bit and glitches, four commands in flight and
the fifth swallowed, the host's baud tolerance from both sides, clock stretching
and the 1 ms timeout, dirty SRAM and thread 1 started first, a TIME wrap, the
overlap of the two protocols (the share of I2C clock edges inside a UART frame),
the resource rules on the assembled image (one `PINCFG`), the slack of the paths
between gapless bytes, the command-to-bus and command-to-echo latency, and a
chip-to-chip case in which the I2C target is a second TEMPO running
`i2c_target.s`, judged by the `Eeprom24C02` oracle. The repeated START between
the bridge's two rates is judged a second way (B4d): `JobTiming` judges a START
against the command that opens it, which let a held 100 kHz command followed
by a 400 kHz one through with tSU;STA 55 and tHD;STA 70 clocks against Sm's
235 and 200, so `I2cRateAwareMonitor` (every segment by its own mode, the
stricter of the two at a boundary) judges every ordered pair of the two rates
(the bus idle and held, the next command queued behind a read, behind a write,
a STOP) and the eight chains of three commands, with tHD;STA = 2 max(QD) and
tSU;STA = max(HH) + 3 exact; the previous bridge,
`tests/data/uart_i2c_bridge_v1.s`, fails it in exactly the Sm-to-Fm cases (BX02),
and a sequence at one rate puts the same pad edges on the bus as it does (BX01).
The 52 firmware mutants of the file are killed by designated checks, and a
mutant-against-check matrix (BS04) shows which of the other checks also catch
each. 89 checks run per push and 121 sweeps with `--runslow` (BS01-BS07: every
whole clock per bit, ten seeded random streams, every length, the whole
256-byte EEPROM over the UART, the echo latency at every host phase, the next
command arriving around the end of a held transaction).
`test/system/test_fw_bridge.py` runs it in the RTL (ten tests, listed in the
file; the rate-change one repeats the four ordered pairs at a repeated START
with the rate-aware monitor).

The LIN 2.x responder (`lin_node.s`, 2026-10-18) is a protocol the architecture
was not designed around (it is in none of the design documents), and the peer
model `lin.py` is written from the LIN Specification Package 2.2A.
`test_lin_model.py` first pins the model to the standard's own numbers (the
64-entry protected-identifier table 2.4, the checksum example of 2.8.3, frame
geometry, the 6.4.2 sync-edge spacing, the byte-field decode of a master).
`test_lin_iss.py` then checks the firmware against `SlaveRef` and the timing
rules: reference frames, identifier parity for all 256 PID bytes, checksums,
automatic baud detection (4.8 to 20 kbit/s per push, 1 to 20.8 kbit/s in the
sweep), the break threshold and the delimiter exactly (K - 1 cycles is not a break, K is), the unsynchronised
tolerance, the sync-interval rule at its bound, readback, a new break inside a
response, framing errors, response and inter-byte spaces, the master's bit-time
deviation after the sync field, the sample window, wake up, rate hops, TIME near
2^31 and 2^32, the inter-frame space, host table changes, a random sequence
against the reference slave, and a transceiver's 6 us loop delay. The 53
firmware mutants are all killed and none is called equivalent. 169 checks run
per push and 67 sweeps with `--runslow` (S1-S13).
`test/system/test_fw_lin.py` runs it in the RTL (seven tests: reference,
autobaud, errors, limits, idle time, wake up, host traffic).

The WS2812 LED driver (`ws2812.s`, rewritten and verified 2026-10-19) was a
30-line file that had been assembled and never run against a receiver. It drives
WS2812B-V5, WS2812B-V6, WS2812 and SK6812 (RGB) strips from thread 0 on pin 10,
every pulse edge a timed `SETPT`/`CLRPT`: highs of 360 and 640 ns and lows of
920 and 640 ns on a 1,280 ns bit (781.25 kbit/s, 30.72 us per LED), and the line
stays low for 16,000 cycles (320 us) after the last bit, so that HALT, 16,036
(last bit 1) or 16,050 (last bit 0) cycles after the last fall, means
"latched" for every printed reset (50, 80, 280 and 300 us). The peer model
`ws2812.py` is written from the datasheets, not from the firmware, and judges
every pad edge the firmware makes. `test_ws2812_model.py` (17 tests, 15 per
push) first pins the model to the printed numbers: known-bad waveforms built
from the datasheet figures (112 bound probes) and 59 model mutants (14
required, 45 extra), each killed by its check. `test_ws2812_iss.py` (335 tests,
247 per push and 88 with `--runslow`) then runs the firmware on the ISS:
reference frames, the word format (24-bit GRB words, `0xFFFFFFFF` ends the
frame), the exact widths, the datasheet matrix over the seven profiles, the
latch, the first word (no deadline), the feed boundary (a later word that is in
H2C 37 cycles before its first pulse is sent, 36 is not), the cut contract, a
late terminator, the TIME wrap and a host silence, restart, abort, a neighbour
thread, H2C overflow, a sustained feed, the second build and that `LATE` is
never set by a timely run. The 85 firmware mutants are each killed by a
designated check (11 checks, all passing on the unmutated file); 4 more text
changes are equivalent to the shipped file and survive every check, as the
file asserts.

The default build meets every printed window of WS2812B-V5, WS2812B-V6, WS2812
and SK6812 with at least 20 ns (one cycle) to every bound, reset included. It
does not meet the legacy WS2812B sheets, the 0.35/0.9/0.9/0.35 table or the
Worldsemi March 2017 table, and no single waveform meets those and V5/V6 with
margin, so legacy parts are a second build (edit `.equ T1H, 39` and
`.equ PER, 63`: highs of 360 and 780 ns, lows of 900 and 480 ns, a 1,260 ns
bit), which meets WS2812, WS2812B, the 0.35/0.9/0.9/0.35 table and SK6812 and
not V5/V6. A word that is not in H2C 37 cycles before its first pulse is not
sent at all: that LED and every one after it are dropped, the rest of the frame
is consumed, HALT is 1 and r5 is the number of LEDs sent, because a mis-timed
pulse would be read as another colour or as a reset. The old file's six defects
are fixed: a waveform outside WS2812 and V5/V6, a 60 us latch that met only the
50 us parts, the first deadline taken before the first POP, a late host word
that was never resynchronised (mangled pulses with HALT 0), a wedge of up to
43 s after a host silence of about 2^31 cycles, and about 1,000 NOPs run first
by a bare `CTRL.run` after HALT. A 30 fps strip fits 1,074 LEDs per frame
(first rise to HALT 33.313 ms).
`test/system/test_fw_ws2812.py` runs it in the RTL (ten tests: reference,
stream, limits, words, restart, host traffic, overflow, neighbour, legacy
build, time wrap; Icarus 10/10, Verilator 9 with one skip) and at gate level (9
with one skip); it asserts the feed boundary to the cycle (sent at 37, cut at
36), the latch figures and the datasheet windows, and the 144 pad edges of its
reference and neighbour tests equal the ISS's. Run through the RTL module alone
on Verilator, the 85 firmware mutants are killed except four (`done_keep_always`,
`SPAN_126`, `SPAN_130`, `SPAN_32000`: TIME-wrap and alias-band cases that the
ISS file covers; `time_wrap` kills `done_keep_always` and `SPAN_32000` under
Icarus). Limits: simulation only, never driven to a real LED; the 3.3 V pad
level against a 5 V part's input-high threshold is a board matter and is not
modelled; SK6812 RGBW (32-bit) is not supported; the datasheets are third-party
copies, none checked against a Worldsemi master file, and they disagree in
places (the model's docstring carries the disputes).

### SENT and DMX512 (2026-11-10), SENT receiver (2026-11-12)

`sent_tx.s` and `dmx512_tx.s` (2026-11-10) are checked against `sent.py` and `dmx512.py`, peer models written by an agent that did not see the firmware, from vendor application notes and secondary sources; the standards (SAE J2716, ANSI E1.11) were not read, and the disagreements between the sources are model decisions. SENT: `test_sent_model.py` (31 tests, 20 planted model faults), `test_sent_iss.py` (143 per push and 52 on demand; 48 planted firmware faults, each killed by its designated scenario), `test_fw_sent` (7 RTL tests). DMX512: `test_dmx512_model.py` (33, 22 planted model faults), `test_dmx512_iss.py` (148 per push, 33 on demand, 51 planted firmware faults), `test_fw_dmx512` (6). Both RTL modules run in the `rtl (sent-dmx512)` job of `tempo-ci`. Neither was run at gate level. The read points of the configuration and of each slot are measured on the ISS only.

The SENT receiver `sent_rx.s` (2026-11-12) runs on one thread and learns the tick from each calibration pulse, so it tests a different property: that the edge watcher's stamps recover time from the wire alone. The model `sent.py` gained stream helpers that generate a message as edge times; `test_sent_stream.py` (9 tests) checks those helpers. `test_sent_rx_iss.py` (117 tests per push) runs scenarios from the model and plants 47 firmware faults, each killed by a scenario's problem list; a loop test runs `sent_tx.s` on thread 0 into `sent_rx.s` on thread 1, on the ISS only. `test_fw_sent_rx` has 4 RTL tests (Icarus and Verilator). The measured handling cost is at most 102 cycles per edge against a shortest interval of 1,440 cycles at the fastest accepted tick. The receiver takes its protocol rules from the model (its header says so), so these tests show agreement with the model, not with the standard. Not implemented: the 1/64 check between calibration pulses, low-time checks, deglitching, the slow serial channel. The 4 RTL tests passed on the gate-level netlist on 2026-11-15, run by hand one test at a time (`docs/STATUS.md`, "Gate-level runs and the I2C rig (2026-11-15)").

## 4b. Mutation testing

`test/mutation/campaign.py` plants one representative fault at a time in the
RTL (a catalogue of 46: off-by-one timestamp compares, inverted watcher and
branch conditions, swapped operands and lanes, dropped guards and flags,
wrong reset values, a bypassed synchronizer) and runs the unit, system,
firmware, protocols (added 2026-10-19, below), co-simulation and formal
suites against each, in a scratch copy of
the repo. Mutants no suite kills are checked for equivalence with the
original module by Yosys, so a survivor is either a redundant expression or
a hole in the tests. The kill matrix and the survivors are in
`docs/MUTATION.md`; each survivor that is not equivalent is a test to write.
First campaign (2026-09-16): 44 of 45 non-equivalent mutants killed; unit
tests 93%, formal 100% of the modules they cover, firmware (`test_firmware`
alone, 11 tests) 29%, system 16%, co-simulation 16%; three unit tests and
two arbiter properties were added to close the gaps it found; the one
survivor is reset-release timing. (Since 2026-11-11 that survivor is killed:
`test/unit/top/test_top_reset.py` fails against `top_rst_unsynced`, so the
campaign stands at 45 of 45 non-equivalent mutants. The statement that only
static timing analysis could see it had never been run and was wrong;
`docs/MUTATION.md`.)

The `protocols` suite (2026-10-19) runs the twelve protocol firmware modules
against their peer models (`test_fw_ws2812`, `test_fw_eth`,
`test_fw_jtag_swd`, `test_fw_ps2`, `test_fw_can`, `test_fw_usb`,
`test_fw_onewire`, `test_fw_i2c`, `test_fw_spi`, `test_fw_uart`,
`test_fw_bridge`, `test_fw_lin`; shortest first under Icarus, the first
module that fails kills the mutant), so the 29% above is that of one 11-test
module, not of the firmware's whole reach. The RTL is the same as in the
2026-09-16 run (only `src/config.json` and `src/pdn_cfg.tcl` changed since),
so the column was added to the same results (`--suites protocols --merge
--no-equiv`; 46 mutants, 10 at a time on the Mac mini; no wall-clock timeout
and no harness error; a survivor runs all twelve modules, 3,536 to 4,230 s).
**33 of the 45 non-equivalent mutants are killed (73%)**, against 29% for
`test_firmware`, and every mutant `test_firmware` kills is killed too (first
module to fail: `test_fw_eth` for 13 mutants, `test_fw_ws2812` 9,
`test_fw_usb` 3, `test_fw_can`, `test_fw_jtag_swd` and `test_fw_spi` 2 each,
`test_fw_i2c` and `test_fw_bridge` 1 each). **17 of them no other simulation
suite kills** (only the unit tests or the formal properties did before): all
four CRC mutants (the 10BASE-T FCS), five serializer mutants (10BASE-T, USB,
the SPI target, JTAG/SWD), `tio_int_stale` (USB), `tio_sync_short` (I2C),
`fifo_full_early` and `sys_h2c_ovf_never` (WS2812), `fifo_no_rescue` (CAN),
`sys_popnb_flag_inv` (10BASE-T), `sys_waitsigc_noclear` (the bridge) and
`core_sra_as_srl` (10BASE-T). The 12 survivors are classes the firmware
cannot see by construction: formal-only (`core_to_on_all`,
`core_r0_written`), flags no protocol program reads (`tio_late_never`,
`tio_overrun_on_level`), host activity during a run (seven mutants:
`fifo_pop_empty`, the three arbiter mutants, `sys_irq_no_c2h`,
`host_pc1_default`, `host_ctrl_swap`) and the reset-synchronizer bypass
`top_rst_unsynced`. The "any suite" rate stayed at 44 of 45 (98%) when this
suite was added, and is 45 of 45 since 2026-11-11, when the unit test of the
reset synchronizer killed `top_rst_unsynced`: the protocol suites add a second,
independent detection, not a new one (they still do not kill that mutant).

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
(`top_rst_unsynced`, which the unit test of 2026-11-11 kills; this
co-simulation still cannot see it), the proven-equivalent `fifo_tail_nowrap`, and two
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

SPI firmware mutants (2026-10) are a separate set from the RTL catalogue
above. `test/tempo_tb/tests/test_spi_target_iss.py` plants them as exact text
replacements in the firmware (21 in `spi_slave.s`, 10 in `spi_regdev.s`, 3 in
`spi_master.s`: 34 in all) and requires each to fail its designated check,
while the unmutated text passes. All 34 are killed. Some are visible in one
configuration only: `cpha_ignored` passes the plain target checks and fails
only with the `mosi_delay=1` peer.

Machine-generated faults (2026-11-12). The catalogue above was chosen by the authors of the tests. `test/mutation/generate.py` draws 96 faults mechanically from the Verilog text (seed 20261112, nine operator classes, 12 faults each in `tempo_host`, `tempo_sys`, `tempo_ser` and `tempo_mem`, 6 each in the other eight modules); the list was committed in `9cbba17` before any fault was run. They are run against the 8 unit suites, the 6 system tests and the fast formal jobs, not the firmware suites. 69 of 96 are killed (71.9 %) in the initial result; 27 survive, 11 of those are proven equivalent by Yosys, and 16 are real gaps in the tests. Of the 85 faults not proven equivalent, 69 are killed (81.2 %). This is lower than the hand-written 45 of 45, which was reached after an initial run of 88 % and after tests were added for the gaps. Half of the 16 gaps are reset values or an end-of-range bit, and `tempo_host` has 7 survivors of 12. Unit tests were then written for 13 of the 16 (207 unit tests, was 190); a re-run killed 82 of 96 (85.4 %), 96.5 % of the 85 not proven equivalent, a figure measured after the tests were written. 3 stay untested because the specification does not define them. A second list of 96 (seed 20261115, committed in `e3f4562` before its run on 2026-11-15, no test added for it) gave 78 killed (81.2 %), 88.6 % of the 88 not proven equivalent. Five unit tests were then written (212 unit tests); a re-run killed 83 (86.5 %), 94.3 % of the 88, again a figure measured after the tests. 5 faults stay untested: four change a value that is always overwritten before it is used or that the specification leaves open, one differs only for the reserved pin numbers 16 to 31. Details and the survivor tables: `docs/MUTATION.md`.

Kill rule for the planted faults in firmware and models (2026-11-12). A fault counts as killed only by a failed check (an `AssertionError`, or a rig's `TimeoutError`), not by any exception. Six faults had been counted as killed by a crash; each got a real check. `HANG` in `i2c_iss_rig.py` still maps several crash types to a hang verdict.

## 5. Coverage

Planned, not implemented: a functional-coverage model collected in cocotb
(Python) for opcode executed per thread, stall reasons, timed-output late
events, FIFO full/empty, serializer modes, CRC widths and host command
sequences, reported in CI. There is no cocotb coverage collector in the
repository and CI publishes no coverage report. What exists instead:

* Mutation testing of the RTL (section 4b, `test/mutation/campaign.py`,
  `docs/MUTATION.md`): it measures how well the unit, system, firmware,
  protocols, co-simulation and formal suites detect planted faults, which is the
  question a coverage model would only approximate.
* Stimulus coverage on the ISS side, `test/cosim/coverage.py` (section 3):
  for a seed range, which mnemonics the random programs contain and retire
  per thread, the blocked attempts of the blocking instructions and the
  outcomes of the conditional ones (branches taken or not, waits ending by
  event or timeout, non-blocking FIFO ops succeeding or not, watcher
  conditions, serializer modes and word lengths). This measures the
  generated programs on the ISS, not the RTL.
* The lane-parallel harness (`lanes/run.py`) keeps the same per-mnemonic
  and per-category counters over every seed of a sweep (`categories`,
  `never_in_programs` in its report).

## 6. AI-assisted methodology

The verification structure was set up spec-first and with separate agents
for the RTL and for the golden model (the instruction-set simulator), so
that the two are independent implementations checked against each other;
the protocol peer models were written from the standards, and mutation
testing (section 4b) and adversarial review checked the tests themselves.
Which AI tools and models were used, what was delegated to them and what the
human author decided, the multi-agent workflow used for the October firmware,
and examples of the defects that AI review found are documented in
[`docs/AI_USAGE.md`](../AI_USAGE.md). Formal properties were derived from the
contract sentences in `ARCH.md` §6.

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

The ISA v0.1.5 clarifications of 2026-11-11 (`docs/spec/CHANGELOG.md`: which operations set `LATE`, late `WAITT` and `SSTART`, what a serializer shows in `PINS` on pins 8..15) found **no new ISS-vs-RTL difference**: the ISS and the RTL agree on every case measured, and no entry was added to this section. Tests: `test/unit/tio/test_late.py`, `test/unit/tio/test_serpins.py`, `test/unit/ser/test_late_start.py`, `tools/tempo/tests/test_iss_errata_v015.py` and `test/system/test_errata_v015.py`. A summary table of the 26 entries (what each changed: the ISS, the ISA text, a documented RTL corner) follows the last entry at the end of this section.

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
   the word past its length and shows bit nbits of the register (LSB
   first) or bit 31 (MSB first); a 32-bit word, whose 5-bit position wraps,
   repeats its own first bits. Both models now show the same bit; the
   corner is noted in ISA.md 4.7.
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
`scripts/remote_cosim.sh` (docs/RUNNER.md), in its VM or natively (needs `REMOTE_HOST`; see docs/RUNNER.md "Settings for the scripts").

### Findings of the lane-parallel sweeps (`lanes/`, 2026-09-18)

The lane-parallel harness (section 3) ran 100,000 two-thread seeds
(`make_program(seed, 60, ALL_OPS, 3, threads=2, stim=True)`, the stimulus
schedule, `irq_mask_for(seed)`) on the generic-gate netlist and on the
signoff netlist: 92 seeds mismatch, the same on both netlists, and every one
checked (20 seeds, all causes) fails `test_cosim` on the RTL under Icarus
with the same diff. Two causes are ISS modelling errors (the RTL is right,
entries 15 and 16) and one is a generator artefact (A1, no model
difference). `lanes/` itself changes neither the ISS, the generator nor
ISA.md; while the entries were open, `lanes/whatif.py` modelled 15, 16 and
A1 so that later sweeps reported only mismatches with a new cause (all 92 of
the 100,000-seed run are explained by them). A second run of 50,000
single-thread seeds (`threads=1`: both serializer units in one thread,
including master/slave pairs through the uio loopback) gave 67 mismatches:
31 A1, 8 × entry 15, and 28 with two more causes, entries 17 and 18, neither
an error in a per-cycle rule of the ISS: 17 is the ISS's start state in the
co-simulation, 18 a counter-width corner of the RTL. `F17Machine` modelled 15
to 18; with it all 67 were explained, and seeds 1-400 with one and two
threads still matched. Eight of the 28 were re-run on the RTL with
`test_cosim` (`COSIM_THREADS=1`) and failed there with the same diffs (on
the ISS before the fixes).

Entries 15-18 are resolved (2026-09-24); A1 is resolved 2026-09-25 (below). `tools/tempo/iss.py`
takes the changes of 15, 16 (receive and, found since, transmit) and 18, and
`Machine.align_start` gives the co-simulation's start state of 17; its ports
take the same changes, `lanes/iss_vec.py` (VecISS, lockstep-identical) and
`lanes/fastiss.c` (`fastiss.REFERENCE` re-recorded, the load-time self-test
running the directed reproducers at both slot phases). ISA.md 1.4 and 4.7
state the rules; the RTL is unchanged. `lanes/whatif.py` keeps two variants,
base and A1; before its subclasses were deleted, the changed `Machine`
(without the transmit change) was compared with `F17Machine` every cycle on
the finding seeds and seeds 1-60, one and two threads, both slot phases: no
difference. The 43 seeds the entries name now match the netlist, on the
scalar re-run and in the lanes. The review of these changes, with directed
and random programs on the generic netlist, found one defect in the change
of 15 (its pop stamp outlived a host `time_rst`, entry 15) and four older
differences in the serializers' transmit and clock paths that no generated
program reaches, entries 19-22; they are resolved the same way
(2026-09-24), with ISA.md 4.7 stating the rules. An adversarial recheck of
19-22 found three more differences next to them, resolved the same way:
`SSTART` and `SSTOP` clear the record of the last bit a Manchester half-bit
repeats (entry 20), and a host `time_rst` keeps the thread slots
alternating and clears the timed-output queue's enqueue stamps too (entry
15); it corrected what 19-22 and ISA.md 4.7 say `tx_en` does in master mode
and how a word ends after a mode switch, and recorded one difference in a
reserved configuration, left as it is (entry 23). An audit of the ISS's
power-on state against the RTL's reset values (2026-09-25) found both
serializers starting MSB first where the RTL's configuration resets to 0,
resolved the same way (entry 24), and one CRC difference that a program can
also meet from power-on, a `CRCPOLY` before a `CRCCFG` that changes the
width, resolved the same way with two more found next to it, a
`CRCFEED` n outside 1..8 and a CRC op with f = 1 (entry 25); the review of
that fix found the same f = 1 corner on the other mnemonics defined with
f = 0 only and a non-zero rd on unit ops without a destination, resolved
the same way (entry 26, 2026-09-25). The directed reproducers
and their controls are in `tools/tempo/tests/cosim_findings.py`, run on the
ISS by `tools/tempo/tests/test_iss_cosim_findings.py`, on the generic
netlist by `lanes/tests/test_whatif.py` and on the RTL under Icarus by
`test/cosim/test_findings_probe.py`: all 55 programs give the recorded RTL
values and the ISS matches the RTL on every key, pad edges included.

A1 (a timed output still queued at HALT) is resolved 2026-09-25 in the
generator rather than the ISS: a subroutine's queued timed output now gets
the drain before `HALT` too (entry A1 below), and `lanes/whatif.py` no
longer forgives the shape, so a mismatch like it is reported `new`.

Sweeps at scale on the fixed ISS (2026-09-24, the Mac mini, the generic
netlist): the benchmark million (2,000,001-3,000,000, two threads) gives
999,209 matches and 791 mismatches, all A1, with every verdict re-run on
the CPU (`--classify both`: 0 disagreements); 3,000,001-7,000,000 gives
3,055 A1 and 500,000 single-thread seeds (100,001-600,000) 253 A1, the A1
counts of the earlier sweeps of the same seeds with nothing else; no new
cause and no seed that mismatches only in the lanes. The same counts at the
sources of entries 24, 25 and 26 (2026-09-25, after the recheck's changes and
24-26's, which leave every generated program as it was), where the ports
also check out on the mini each time (and `fastgen --check` 0 mismatches on
300,000 seeds after each `isa.py` change, 25 and 26): `fastiss --lockstep`
0 divergent on 35,000 `gen.py` programs and 15,000 random images,
`--harness` 0 differ on 1,400,000 seeds, VecISS lockstep 0 divergent on
2,500 seeds. With A1 fixed in the generator (2026-09-25, on the mini) the
same three sweeps match on every seed (1,000,000 with `--classify both`,
4,000,000 and 500,000: no mismatch), `fastgen --check` gives 0 mismatches
on 300,000 seeds, `fastiss --lockstep` 0 divergent on 30,000 programs,
`--harness` 0 differ on 1,300,000 seeds and VecISS lockstep 0 divergent on
2,000 seeds.
`test_cosim` on the RTL under Icarus matches the fixed ISS for the finding
seeds 4656, 7212, 9294, 10285, 11796 (two threads) and 3759, 4128, 4728,
10701, 10793 (one thread), and for the default 24 (again at the sources of
entries 24, 25 and 26, with the directed programs of each: 36, 45, then
55), and with A1 fixed in the generator (2026-09-25) for the default 24, the
55 directed programs and the 15 former A1 seeds of entry A1.

15. (lane-parallel netlist sweep, 23 of the 100,000 seeds; resolved
    2026-09-24) A `SIN` that pops the receive result register in the same
    cycle as a new word completing. The RTL tests "result register free"
    on the registered
    `rx_result_valid_q` (`src/tempo_ser.v:468`), which is still 1 in the pop
    cycle, so the new word takes the overrun branch (`tempo_ser.v:472-473`):
    it is dropped, `overrun` is set and the pop clears `valid` at the clock
    edge. The pop is `rx_pop_0 = is_sin && sel0 && rx_valid_0`
    (`src/tempo_ser_block.v:93`), in the `SIN`'s execute cycle. The ISS
    cleared `rx_valid` inside `h_sin` (execute phase), and the same cycle's
    `_ser_rx_push_bit` then found the register free and kept the word
    without setting `overrun`. From then on the models held different words,
    and every later `SIN` returned a different value (seed 9294: `sin r3, 0,
    22` returns 0x16 on the RTL, 0xf on the ISS). The RTL follows the spec:
    ISA.md 4.7 moves a completed word to the result register "if it is free,
    else dropped and `overrun` set", and its cycle-level rule that
    `SCFG`/`SPER`/`SSTART`/`SSTOP`, a `SOUT` word and a `SIN` arm take effect
    from the cycle after the instruction applies to the pop in the same way;
    it is the serializer counterpart of item 13 (a consumer's clear takes
    effect at the end of its cycle, and a coincident producer event sees the
    old state and sets `overrun`). ISA.md 4.7's list now names the pop ("...
    and an arming or a pop by `SIN` take effect from the cycle after the
    instruction executes"). ISS change (2026-09-24; modelled until then by
    `lanes/whatif.py`'s `F15Machine`): `h_sin` records the cycle of its pop
    (`SerState.rx_pop_time`, `tools/tempo/iss.py:1141`) and
    `_ser_rx_push_bit` treats the result register as full for a word
    completing in that cycle (`iss.py:1185`; timeline, clocked and Manchester
    receive all go through that completion path); VecISS and `fastiss.c` do
    the same. The review of the change found that the stamp, a TIME like the
    `SOUT` and arm stamps `tx_hold_time` and `rx_arm_time`, outlived a host
    `time_rst`: a word completing when the restarted TIME again equalled the
    pop's was dropped as if popped (the old `SOUT` and arm stamps, compared
    with `<`, kept a word or an arm invisible until TIME passed them again).
    A `time_rst` now clears the three stamps, and (from the recheck of
    19-22) the enqueue stamp of each timed-output queue entry, compared with
    `<` in `_fire_timed` the same way: the RTL keeps no such record and fires
    the head once TIME reaches its target (`tempo_tio.v:241`), so an entry
    queued late in the pulse cycle fires when the restarted TIME reaches its
    target, where the ISS held it until TIME passed its old enqueue TIME. The
    recheck also found the ISS's host `time_rst` breaking the thread-slot
    alternation: the RTL's issuing slot toggles every cycle whatever TIME
    (`tempo_core.v:109-112`) and the pulse restarts only `time_q`
    (`tempo_tio.v:103`), while the ISS picks the issuer from TIME and
    `slot_phase`, so after a pulse at an even TIME it issued the same thread
    twice and ran one cycle off the RTL from then on (RDTIME, a pop, a
    load); `write_csr` now carries the alternation over in `slot_phase`
    (`iss.py:1065-1075`). With the host's CTRL write in mid-run, the generic
    netlist (pulse at TIME 99 and 100) and the RTL under Icarus (487 and 488)
    give, after an odd pulse and after an even one: the program of
    `test_time_rst_clears_the_registration_stamps` r2 1 and `SSTAT` 0x10010
    at both, its `RDTIME` 0x1d and 0x1c (the ISS before 0x1d at both), a
    `WAITT 900` probe's `RDTIME` 0x387 and 0x386 (before, 0x387 at both);
    and a `SETPT` to TIME 39 queued in the pulse cycle (99 and 487) shows
    on the pad at the restarted TIME 40 (before, not until TIME passed the
    pulse's, after the program's halt). The ISS matched on every key, pad
    edges included, in a scratch run on the netlist and the RTL; the named
    tests (`test_iss_cosim_findings.py`:
    `test_time_rst_clears_the_registration_stamps` and
    `test_time_rst_keeps_the_thread_slot_alternation` at both pulse
    parities, `test_time_rst_clears_the_timed_output_stamps`) pin the ISS
    to the RTL's values of r2, `SSTAT` and `RDTIME` (and the pin 0 edge).
    VecISS and `fastiss.c` model no host CSR writes, and the
    co-simulation's only one comes before `align_start`, which sets TIME
    and `slot_phase` itself.
    Directed reproducer (one thread; NRZ timeline receiver on pin 3, 1-bit
    words, period 4.5):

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
        sstat r4, 0         ; RTL 0x10012 (overrun), ISS before the fix 0x10011
        halt 1

    With two or four NOPs the models agree. Seeds 4656 (SPI master loopback,
    2-bit words), 7212 (timeline receive, 9-bit words; the dropped word
    reaches the pads through `OUTP`) and 9294 (timeline, 5-bit words) were
    the first three; with the ISS change each matches on every key, and seeds
    1-1000 still match.
16. (lane-parallel netlist sweep, 12 of the 100,000 seeds; the transmit
    side found by directed programs; resolved 2026-09-24) An `SCFG` that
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
    The ISS (`_ser_rx_push_bit`) shifted left for MSB-first, ORed the bit in
    at `rx_count` for LSB-first, masked the word to `nbits` and cleared
    `rx_shift` after every word. While the bit order stays the same for a
    whole word every position 0..nbits-1 is written exactly once and the two
    agree. After a mid-word flip the RTL writes the rest of the word from the
    other end: positions that already hold bits of this word are
    overwritten, positions no bit of this word reaches keep the previous
    word's bits (or 0 after the arm); the ISS moved the bits already
    received. Seed 74307: word 1 is all ones and `scfg 0, 0x3d802a` sets
    `msb_first` at bit 13 of a 28-bit word, so bits 26..14 are never
    rewritten; the next `SIN` returns 0x7ff8000 on the RTL and 0 on the ISS.
    ISA.md 4.7 defined `msb_first` only as "bit order within a word", and its
    cycle-level rules make reconfiguring an armed receiver legal (`SCFG`
    takes effect from the next cycle, an armed receiver keeps sampling until
    `SSTOP`), but it did not say what a bit-order change does to a word in
    flight. The RTL implements the documented design (NOTES-ser.md S6), so
    the ISS was the side to change (declaring a mid-word bit-order change
    undefined, and keeping the generator from producing it, was the
    alternative). ISA.md 4.7 now states the rule, for both directions: the
    k-th bit of a received word is written at index `msb_first ? nbits-1-k :
    k` of a word register, with the `msb_first` in force at that bit; the
    register is cleared by the arming `SIN` only, so after a mid-word change
    of `msb_first` the bits already received stay where they are and
    positions not written in the current word keep their previous value. ISS
    change (2026-09-24; modelled until then by `F16Machine`, which included
    finding 15): `_ser_rx_push_bit` writes each bit at that index
    (`iss.py:1181-1182`), `h_sin`'s arm is the only clear, and the whole
    register is stored as the word; VecISS and `fastiss.c` do the same.
    Directed reproducer (one thread; NRZ timeline receiver on SER1, pin 0
    driven by `POUT`, period 8.0):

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
        sin r3, 1, 8        ; RTL 0x18, ISS before the fix 0xf8
        halt 0

    The five ones land LSB-first at indices 0..4; the RTL then writes the
    three zeros at indices 2, 1, 0 (0x18), the old ISS shifted 0x1f left
    three times (0xf8). Seeds 10285, 11796, 24683, 26203, 42654, 44573, 59147,
    64331, 67269, 74307, 86688 and 87067 mix timeline NRZ and Manchester
    receives, both units, both directions of the flip, 17- to 32-bit words;
    each is a unit left armed by an earlier `SIN` (no `SSTOP`) and then
    reconfigured, usually from a subroutine, the same pattern as item 6. All
    twelve failed `test_cosim` on the RTL under Icarus with the same register
    diff before the ISS change; with it each matches on every key, and seeds
    1-400 and the finding-15 seeds still match.

    The transmit side differs the same way (checked 2026-09-24 with directed
    programs on the RTL under Icarus and on the generic netlist). The RTL does
    not shift the word it sends either: it keeps it in `tx_data_q` and sends
    position `tx_pos_q` as bit `cont_idx = msb_first ? tx_nbits_q - tx_pos_q :
    tx_pos_q` (`tempo_ser.v:201-203`, the live `msb_first`; a word's first bit
    goes out through `load_idx` with the `msb_first` of the load). The ISS's
    clocked path already used that index; its timeline path
    (`_ser_shift_out_bit`) read bit `tx_bits_left-1` of `tx_shift` for
    MSB-first but shifted `tx_shift` right for LSB-first. After a flip at
    position K of an n-bit word B the ISS therefore sent B[n-1..K] where the
    RTL sends B[n-1-K..0] (LSB to MSB first), and B[0..n-1-K] where the RTL
    sends B[K..n-1] (MSB to LSB first; for K <= n/2 bits n-K..n-1 go out twice
    and bits 0..K-1 never). SER0 sending 0x5a3c then B = 0xb2e1 on uio[2],
    SER1 receiving them LSB first through the loopback, the flip inside B gave
    (RTL / ISS): NRZ at bit 5, 0x8741 / 0xe9a1 (LSB to MSB) and 0xb2ed /
    0x5c2d (MSB to LSB); at bit 11, 0x82e1 / 0x6ae1 and 0xb74d / 0x0f4d; NRZI,
    0x286a / 0x0dca and 0x3b0e / 0x614e; Manchester, 0x8741 / 0xe9a1 and
    0xb2ed / 0x5c2d; inverted Manchester, 0x78be / 0x165e; the pad edges
    differ too. A flip during B's last bit, and an SPI master (cpol 0, cpha 0)
    into an external-clock slave, agree. No generated program sends a timeline
    bit after a mid-word bit-order change (seeds 1-30,000, one and two
    threads), so no sweep seed can show it; the directed programs guard it.
    ISS change (2026-09-24): the timeline word stays unshifted, and a
    boundary sends position `pos` as bit `(msb_first ? nbits-1-pos : pos) &
    31`. The change was first made on the timeline path's own fields
    (`tx_shift`, `tx_bits_left` and a new `tx_tl_nbits_idx`); since entry 20
    the timeline path uses the clocked path's word register, `tx_data`,
    `tx_nbits_idx` and `tx_pos` (`_ser_boundary_tx`, `iss.py:1208-1252`), as
    the RTL's `cont_idx` does. VecISS and `fastiss.c` do the same. With it
    the ISS matches the RTL on every key in the reproducers below and their
    control (`test_findings_probe.py`). Directed reproducer (one thread; SER0
    sends two 16-bit NRZ words on uio[2], SER1 receives them LSB first
    through the uio loopback, period 16.0; `cosim_findings.F16_TX_SRC`):

        li r1, 255
        pincfg r1           ; uio[7:0] outputs: SER1 reads uio[2] back
        li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first
        scfg 0, r1
        li r1, 0x10040      ; SER1: rx_en, in_pin 2, NRZ timeline, LSB first
        scfg 1, r1
        li r1, 0x1000       ; SPER 16.0
        sper 0, r1
        sper 1, r1
        li r2, 0x5a3c       ; word A
        sout 0, r2, 16
        li r2, 0xb2e1       ; word B
        li r6, 0x208002     ; SER0's configuration with msb_first
        rdtime r1
        addi r1, r1, 40
        addi r5, r1, 8      ; SER1 samples mid-cell
        sstart 1, r5
        sstart 0, r1
        sout 0, r2, 16      ; B follows A with no gap
        sin r3, 1, 16       ; arm; word A: 0x5a3c on both
        waitt r1, 332       ; inside B's bit 4
        scfg 0, r6          ; msb_first from B's bit 5 on, no SSTOP
        sin r4, 1, 16       ; word B as sent: RTL 0x8741, ISS before the fix 0xe9a1
        waitt r1, 520       ; the line back at idle (B ends at r1 + 512)
        halt 0

    Bits 0-4 of B (1, 0, 0, 0, 0) go out LSB first on both. From bit 5 the
    RTL sends B[10..0] and the old ISS sent B[15..5]: on uio[2], as (TIME,
    level) after (344, 0), the RTL shows (424, 1) (440, 0) (456, 1) (504, 0)
    (568, 1) (584, 0), the old ISS (408, 1) (424, 0) (440, 1) (472, 0)
    (504, 1) (520, 0) (536, 1) (584, 0). Starting MSB first (0x208002,
    flipping to 0x8002; `F16_TX_REV_SRC`) gives A 0x3c5a on both and B 0xb2ed
    on the RTL, 0x5c2d on the old ISS; Manchester (0x808002 and 0xa08002, SPER
    32.0, SER1 started at r1 + 24, `waitt r1, 664`, drain `waitt r1, 1040`;
    `F16_TX_MANCH_SRC`) gives 0x8741 and 0xe9a1. The trailing `WAITT` puts the
    last idle edge inside `test_cosim`'s window (halt + 2).

17. (lane-parallel netlist sweep, 20 of the 50,000 single-thread seeds; not
    an ISS rule error; resolved 2026-09-24) The state of the pad
    synchronizers at the first instruction. In the RTL, `uio_sync0/1`,
    `ui_sync0/1` and `pins_prev` (`src/tempo_tio.v:109-139`) are cleared
    only by `rst`. They clock every cycle through reset release, the host's
    SPI program load and the CTRL write, and neither `run` nor `time_rst`
    touches them (`time_rst` clears only `time_q`, `tempo_tio.v:98-107`). So
    at TIME 0 the netlist already has `pins_q = 0x0200ff`: the uio pull-ups
    read 0xff and `ui[1]` (CS_n) reads 1. The cosim and lanes ISS runs
    (`iss_run`, `iss_run_with`) started the `Machine` as if the program came
    straight out of reset. Its `_sync0`, `_sync1`, `_pins_tick` and
    `_pins_prev` were 0 (`tools/tempo/iss.py:283-286`, still their reset
    values), so PINS read 0 in TIME 0-1 and reached the pads only at TIME 2.
    Only the first instructions can see this, in two ways. An `INP` at TIME 1
    read 0 on the ISS and 0x200ff on the netlist, of which the generator keeps
    PINS [15:0], 0xff (10 seeds). A rising-edge `WATCH` issued by the first
    instruction on a pulled-up uio pin saw prev 0 and level 1 at TIME 2 on the
    ISS, so it latched a phantom edge stamped 2 and `WAITE` returned 2; the
    RTL sees no edge and the wait times out with `TO` set (10 seeds; the later
    register, data and pin-event diffs follow from it). ISA.md 1.4 defined
    PINS [7:0] and [23:16] as the pads through a 2-flop synchronizer, and 4.6
    compares this cycle's registered vector with the previous one. Neither
    said that starting threads or restarting TIME resets them, nor what they
    hold at the first instruction. The spec's model of PINS as a delayed copy
    of the pads implies the RTL's behaviour: a pin held high since long before
    the run reads 1 and has no rising edge. The RTL is right. The fix belongs
    in the harness start state, not in the ISS's per-cycle rules. ISS change
    (2026-09-24; modelled until then by `lanes/whatif.py`'s
    `F17Machine.align_start`): `Machine.align_start` (`iss.py:1669-1690`),
    which `cosim.common.iss_machine` and `lanes/whatif.py` call after the
    CTRL write, loads both synchronizer stages, PINS and `pins_prev` from the
    pad vector as it stands (bits [15:8] are POUT); a `Machine` never aligned
    (the standalone ISS) still starts them at 0. VecISS's `load` and
    `fastiss.c`'s `fi_load` do the same. ISA.md 1.4 now says: "The `PINS`
    synchronizers and the edge-detect register (the previous cycle's `PINS`,
    4.6) run continuously from reset; starting threads or restarting `TIME`
    does not reset them, so at a thread's first instruction `PINS` already
    reflects the pads: a pin held high since before the start reads 1 and has
    no rising edge." On the netlist harness
    `pins_prev` is still 0x0000ff during TIME 0, because CS_n reaches `pins_q`
    only one cycle earlier. No program can see this: the earliest `WATCH`
    takes effect at the end of TIME 1, and by then `pins_prev = pins_q =
    0x0200ff`. Directed reproducers (one thread, no stimulus, IRQ mask 0):

        watch 0, 2          ; TIME 1: rising edge on uio[0] (pulled up, never moves)
        li r3, 40
        waite r2, r3        ; RTL 0x29 (timeout), ISS before the fix 0x2 (phantom edge)
        rdstat r4           ; RTL 0x2 (TO), ISS before the fix 0x0
        halt 0

        inp r1              ; TIME 1: RTL 0xff, ISS before the fix 0x0
        inp r2              ; TIME 3: 0xff on both
        andi r1, r1, 65535  ; PINS [15:0]
        andi r2, r2, 65535
        halt 0

    The `INP` reproducer keeps PINS [15:0], as the generator does
    (`INP_MASK`): bits [18:16] are the host's SPI pins, idle on the lanes
    harness (SCK = clk/2; the netlist reads 0x200ff at TIME 1 and 3) but
    still carrying the end of the CTRL write under `test_cosim`'s SpiHost
    (SCK = clk/8; the RTL reads 0x100ff at TIME 1 and 0xff at TIME 3), where
    the ISS's settled pads (0x200ff) are right only once the host is idle.
    With the settled start state the ISS gives the RTL's values in both.
    Seeds 4728, 10701, 10793, 14003, 20600, 21659, 26608, 30918, 44040 and
    45643 (first `INP`), and 13245, 13309, 14083, 20314, 24784, 26741, 40212,
    44647, 45161 and 47133 (phantom edge). Each matches on every key with the
    change, and seeds 1-400 (one and two threads) still match.
18. (lane-parallel netlist sweep, 8 of the 50,000 single-thread seeds;
    resolved 2026-09-24) The `tx_bits_left` field of `SSTAT` for a 32-bit
    word in a clocked mode (SPI master or external-clock slave), between the
    drive of its last bit and the sample of that bit. The RTL's transmit
    position counter is 5 bits (`reg [4:0] tx_pos_q`, `src/tempo_ser.v:78`).
    `tx_nbits_q` holds nbits-1, and `adv_fire` requires `tx_pos_q <=
    tx_nbits_q` (`tempo_ser.v:229`), which is always true when
    `tx_nbits_q` = 31. The clocked branch advances the counter on every
    drive edge with no bound (`tempo_ser.v:436`, "done is decided by
    sampling"). So the drive edge that sends the 32nd bit wraps `tx_pos_q`
    (the next bit to drive) from 31 to 0, and later drive edges, while the
    last bit is still unsampled, advance it further. `tx_bits_left =
    tx_nbits_q - tx_pos_q + 1` (`tempo_ser.v:499`) then reads 32, 31 and so
    on. The ISS's `tx_pos` was an unbounded integer that stopped at 32, so
    it read 0 (`SSTAT`, `iss.py:1146-1164`). The data line is the same on
    both sides, because the ISS already indexes the word with `cont_idx &
    31` (item 7).
    Words shorter than 32 bits never reach the wrap, and both sides report 0.
    The timeline path stops the counter at `tx_pos_q == tx_nbits_q`
    (`tempo_ser.v:437`) and never overflows. ISA.md 4.7 listed `[15:8]
    tx_bits_left` without a formula, and the corner rule for this window
    (item 7) defined only the data line, so the spec did not decide the case.
    NOTES-ser.md S3 ("bit counters run 0..nbits-1 ..., status fields are
    computed as nbits_m1 - pos + 1") implies a count down to 0. The RTL's 32
    is therefore a 5-bit overflow, against the RTL's own design note, and not
    an intended value. The RTL is signed off, so the precedent of item 14
    applies: ISA.md 4.7 now documents the corner (in clocked modes, from the
    drive of a 32-bit word's last bit until the word ends, at the first drive
    edge after that bit's sample or `SSTOP`, `tx_bits_left` reads 32, or 31,
    30, ... after each further drive edge before the sample; the first
    wording ended the window at the sample, but the word stays active, and
    reads 32, after its last sample, also at the end of every complete 32-bit
    clocked transfer). ISS change
    (2026-09-24; modelled until then by `lanes/whatif.py`'s
    `F17Machine._ser_tick_clocked`): the clocked tick masks `tx_pos` to 5 bits
    (`iss.py:1379`); VecISS and `fastiss.c` do the same. Changing the RTL
    instead would mean widening `tx_pos_q` to 6 bits or stopping `adv_fire`
    one past `tx_nbits_q`, with `cont_idx` kept at 5 bits (the item 7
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
        sstat r3, 0          ; RTL 0x2014 (tx_bits_left 32), ISS before the fix 0x14 (0)
        halt 0

    After 31 edge pairs all 32 bits have been driven and 31 sampled. With 30
    pairs the two agree (0x114). With a 31-bit word and 30 pairs, or a
    16-bit word and 15 pairs, both report 0 (0x14). So in the same state the
    RTL reads 0 for shorter words and 32 only for a 32-bit word. Seeds 3759,
    4128, 18176, 22848, 35203, 37892, 41804 (a second drive edge re-advances
    0 -> 1: `tx_bits_left` 31, `r5` 0x71f14 against 0x70014) and 46982
    (data[32] 0x22800000 against 0x2800000). Each matches on every key with
    the ISS change, and seeds 1-400 (one and two threads) still match.

19. (review of 15-18, directed programs on the generic netlist and the RTL
    under Icarus; resolved 2026-09-24) `tx_en` clear while a unit is
    sending. In the RTL `tx_en` (`cfg_q[15]`) gates the pin override
    (`hit_out`, `hit_out2`, `src/tempo_ser.v:533-534`) and, in master mode,
    selects what runs the generated clock (`clk_active`, `tempo_ser.v:238`:
    with `tx_en` set the clock runs for a word in flight, with it clear only
    while an `rx_en` receiver is armed, from the cycle after the arming
    `SIN`; entry 21). The word lifecycle (`load_tl`, `adv_fire`, `und_fire`,
    `tempo_ser.v:221-231, 410-440`) and the line level (`out_lvl_q`,
    `tempo_ser.v:284-310`) do not read it, so with `tx_en` clear a started
    unit still loads, sends and ends its words unseen, and a master's word
    goes out with no clock (unless an `rx_en` receiver is armed). The ISS
    already modelled the clock rule; the recheck of 19-22 confirmed it on the
    netlist and the RTL (an SPI master sending 0xf0f0 with `tx_en` clear, set
    at t0 + 60: no clock edge before that `SCFG`, `SSTAT` 0x714 at t0 + 60,
    9 bits sent). The ISS ran the timeline boundary and the Manchester
    half-bit only with `tx_en` set, and updated a clocked unit's line level
    only with `tx_en` set: it froze the word, sent the rest of it once
    `tx_en` was set again, and never loaded a waiting word (a second `SOUT`
    blocked forever). ISA.md 4.7 called `tx_en` "enable transmitter"; it now
    says that `tx_en` connects the transmitter to its pins, that the
    transmitter runs either way, and that in master mode `tx_en` also
    selects the clock's gate (a receive-only unit being one with `tx_en`
    clear). ISS change: `_ser_mid_tx` and `_ser_boundary_tx` run at every
    half-bit and boundary, and a clocked unit's line level follows every
    drive, load and idle event, whatever `tx_en` (`iss.py:1288, 1296, 1385`);
    `_ser_override` still gates the pins. VecISS and `fastiss.c` do the same.
    Directed reproducers (`cosim_findings.F19_SRC`, `F19_MANCH_SRC`,
    `F19_HOLD_SRC`, `F19_SLAVE_SRC`): SER0 sends 0xf0f0 (16 bits, NRZ,
    period 8.0) on uio[2], `scfg 0, 0x2` inside bit 4 clears `tx_en`, and
    `SSTAT` inside bit 9 reads 0x614 on the RTL (6 bits left) and 0xb14 on
    the ISS before the fix (11 left); with `tx_en` set again the RTL shows
    bits 10-15 (uio[2] edges (126, 1) (158, 0)), the old ISS sent bits 5-15
    ((110, 1) (142, 0) (174, 1) (206, 0)). Manchester (period 16.0) gives
    0x614 and 0xb14 too. With `tx_en` clear from the start, a second 8-bit
    `SOUT` completes on the RTL (`SSTAT` 0x71c: the first word loaded at the
    first boundary, the second held) and never on the old ISS. An
    external-clock slave with `tx_en` clear drives bit 0 of a word on its
    load (cpha 0): after `tx_en` is set, `INP` reads it on uio[2] (0x4) on
    the RTL and the idle level (0) on the old ISS. No generated program
    clears `tx_en` (every configuration `gen.py` writes sets it).
20. (review of 15-18, directed and random programs on the generic netlist;
    resolved 2026-09-24) An `SCFG` that changes a unit's mode (timeline, SPI
    master, external-clock slave) with a word in flight. The RTL has one
    transmit word register for all modes, `tx_data_q`, `tx_nbits_q`,
    `tx_pos_q`, `tx_active_q` (`tempo_ser.v:76-79`) and `tx_done_q`
    (`tempo_ser.v:218`), and `SSTAT`'s `tx_busy` and `tx_bits_left` read it
    in every mode (`tempo_ser.v:499, 508`). After a switch the word goes on
    from its position under the new mode's rules: a clocked mode sends the
    rest on its drive edges (a master with `tx_en` runs its clock for it)
    and ends the word after as many sample edges as it has bits, counted
    from its load (`tx_samp_q`, `tempo_ser.v:400-402`; timeline boundaries
    do not count), so after the last bit of a word switched from timeline
    each further drive edge drives bit nbits of the register (LSB first) or
    bit 31 (MSB first), and a 32-bit word, whose 5-bit position wraps,
    repeats its own first bits; a timeline unit sends the rest of a clocked
    word at its boundaries (`adv_fire`), and a clocked word whose bits have
    all been driven is not ended by them: until `SSTOP` it sends that bit at
    every boundary, or, once its last bit has also been sampled, the idle
    level (NRZI: it holds the line) (`tempo_ser.v:229, 234, 289-297`; a 32-bit one not yet fully sampled is
    sent again, whole, and then ends); and the holding register loads only
    once the word has ended (`load_tl` waits for `!tx_active_q`,
    `tempo_ser.v:221`). The ISS kept the timeline word in fields of its own
    (`tx_shift`, `tx_bits_left` and, from entry 16, `tx_tl_nbits_idx`)
    apart from the clocked path's, and read `SSTAT` from one or the other
    by mode: a switch abandoned the word in flight, and its timeline path
    loaded a new word while a clocked one was still active.
    The review's random programs with mid-word mode switches and a fixed
    `msb_first` differed from the netlist on 103 of 128 (timeline and
    master) and 105 of 128 (timeline and slave), the same seeds on the ISS
    before entry 16's transmit change. ISS change: the timeline path is a
    port of the RTL's timeline branch on the clocked path's word register
    (`SerState`, `iss.py:237-254`; `_ser_boundary_tx`, `iss.py:1208-1252`:
    a load at a boundary with the shifter idle, the first bit through
    `load_idx`, then position `tx_pos` through `cont_idx`, the word ending
    when `tx_pos` reaches nbits-1), `SSTAT` reads that register in every
    mode (`iss.py:1146-1164`), and a clocked drive edge records the bit sent
    as the RTL's `tx_event` does (`tx_last_bit_q`, `tx_last_active_q`,
    `tempo_ser.v:195, 284-287`), which a Manchester half-bit after a switch
    to timeline mode reads. VecISS and `fastiss.c` do the same. The recheck
    of 19-22 found that record kept across `SSTART` and `SSTOP` in the ISS
    and both ports (older than this change), where the RTL clears
    `tx_last_active_q` on both (`tempo_ser.v:269, 281`): a Manchester
    half-bit before the unit's next transmit event after a restart repeated
    a stale bit where the RTL drives the idle level (a unit restarted in
    mid-word as an SPI master with cpha 0, whose boundary is a sample edge,
    and switched back before the master's half-bit; 4 of 1,536 and 199 of
    9,216 of the recheck's random mode-switch programs on the generic
    netlist, all matching with the clear). `_ser_apply_pending` now clears
    it on both (`iss.py:1429, 1446`), VecISS and `fastiss.c` the same;
    `SSTOP`'s own clear shows on no pin, as a half-bit needs the `SSTART`
    that clears it too. ISA.md 4.7 now states the rules (the half-bit's
    record and its clear among them) and asks for `SSTOP` before a mode
    change. Directed reproducers: `F20_SRC` switches SER0 from NRZ timeline
    to SPI master (clock on uo[5], pin 13) inside bit 4 of 0xf0f0, and
    `SSTAT` 24 cycles later reads 0x814 on the RTL (the word goes on, the
    clock runs from TIME 70) and 0x10 on the ISS before the fix (no word, no
    clock); `F20_REV_SRC` switches an SPI master with a second word queued to
    NRZ timeline: 0x71c on the RTL (the master's word goes on, the queued one
    waits), 0x514 on the old ISS (the queued word loaded at once). A clocked
    word whose bits have all been driven stays busy in timeline mode, as
    ISA.md 4.7 now says (`F20_DRIVEN_SRC`: an 8-bit slave word after 7 edge
    pairs, switched to NRZ timeline; `SSTAT` 200 cycles later reads 0x14 on
    the RTL, 0x30 on the old ISS). `F20_MANCH_SRC`: an SPI master (cpha 0)
    sending 0x5a on uio[2], switched to Manchester timeline between its
    boundary at t0 + 16 and its half-bit at t0 + 24, which repeats bit 1,
    driven at t0 + 8: `INP` then reads uio[2] 0x4 on the RTL, 0 on an ISS
    without the drive-edge record (the idle level, pad edges (56, 2, 0)
    (64, 2, 1) against none), and `SSTAT` 0x514 (the ISS before the fix 0 and
    0x30). `F20_LASTACT_SRC`: SER0 sends 0xff in Manchester timeline, is
    switched to an SPI master (cpha 0) at bit 3's boundary, drives bit 4 at
    TIME 83, is restarted by `SSTART` at TIME 89 (no `SSTOP`), then switched
    back before the master's first half-bit: `INP` reads the idle level on
    the RTL (0, `SSTAT` 0x314) and the stale bit on the ISS before the clear
    (0x4, with a uio[2] pulse (106, 2, 1) (122, 2, 0) the RTL does not
    have); `F20_LASTACT_SSTOP` the same with an `SSTOP` inside bit 2 (TIME
    69), before the switch: 0 against 0x4, `SSTAT` 0x10.
21. (review of 15-18, random master-mode receive programs on the generic
    netlist; resolved 2026-09-24) The clock of a receive-only SPI master in
    the cycle a `SIN` arms it. The RTL gates the clock of a master without
    `tx_en` on the registered arm, `clk_active = tx_en ? ... : (rx_en &&
    rx_armed_q)` (`tempo_ser.v:238`). The ISS read `rx_armed`, which `h_sin`
    sets in the execute phase of the arming cycle, so when that cycle was a
    boundary it drove the clock one bit period early (an extra first pulse);
    its sampling used the registered arm (`_rx_active`) and was right, so
    the extra pulse showed only on the clock pin and in whatever reads that
    pin: with the clock on a uio pin, `INP`, the watcher or an
    external-clock slave on it sees one extra clock pulse, a leading and a
    trailing edge, so a slave samples and drives one extra bit (the recheck
    of 19-22: 56 of 288 loopback programs on the generic netlist, a slave's
    `SSTAT` with overrun set by an extra word).
    In F21 (clock on uo[5]) and the review's programs only the pad edges
    differed. ISS change: `clk_active = rx_en and _rx_active(s)`
    (`iss.py:1356`); VecISS and `fastiss.c` do the same. ISA.md 4.7's rule
    that a `SIN` arm takes effect from the next cycle covered this; the
    master-mode rule now says so too. With that change the review's 78 master
    and timeline receive programs all matched the netlist (14 had differed).
    Directed reproducer (`F21_SRC`; SER1 a receive-only master, clock on
    uo[5], period 4.0, the arm in a boundary cycle): pin 13 edges from TIME
    22 on the RTL and from TIME 18 on the ISS before the fix, with the same
    registers (r2 0xf, r3 0x40010); with one more `NOP` before the `SIN` both
    start at 22.
22. (review of 15-18, a mode-switch probe on the generic netlist; resolved
    2026-09-24) The previous clock level of a unit switched to external-clock
    slave mode by `SCFG`. The RTL registers `clkpin_prev_q <= pins_q[clk_pin]`
    every cycle, in every mode, running or not (`tempo_ser.v:264`). The ISS
    updated `clk_prev` only in the slave tick and at `SSTART`, so a running
    unit whose `clk_pin` level changed after its `SSTART` and that was then
    reconfigured as a slave (no `SSTOP`) saw an edge the RTL does not, and an
    armed receiver sampled a bit. The stale level could also hide an edge
    the RTL sees (an `SCFG` that also changes `clk_pin`, the old pin high and
    the new one low under cpol 1: `SSTAT` 0x30010 on the RTL, 0x40010 on the
    ISS before the fix), and a phantom drive edge moved a transmitter on by
    a bit (a timeline word switched to a slave with cpha 1: 0x514 against
    0x414), both confirmed by the recheck of 19-22 on the generic netlist
    and the RTL under Icarus. ISS change: `_tick_serializers` records
    `clk_prev` for every unit at the end of every cycle, with the `clk_pin`
    in force before that cycle's `SCFG` (`iss.py:1467`), and `SSTART` no
    longer sets it; VecISS and `fastiss.c` do the same. ISA.md 4.7 now
    states the rule. Directed reproducer (`F22_SRC`): SER1, an armed NRZ
    timeline receiver with `clk_pin` 12 (uo[4], POUT bit 12) set but unused,
    sees `setp 0x1000` and then `scfg 1, 0x33000` (the same unit as a slave,
    cpol 0): `SSTAT` reads 0x40010 on the RTL (4 bits left) and 0x30010 on
    the ISS before the fix (the phantom edge sampled a bit).

    None of 19-22 is reached by a generated program: the ISS before and
    after the four changes agrees on every key on `gen.py` seeds 1-2,000 at
    one and at two threads (time0 0) and 1-1,000 at one thread (time0 1),
    and so does the ISS with and without the recheck's `SSTART`/`SSTOP`
    clear on seeds 1-2,000 at one and at two threads.
    Each finding has a control where the two always agreed
    (`F19_TX_EN_KEPT`, `F20_NO_SWITCH`, `F21_1_NOP`, `F22_PIN_LOW`).

23. (recheck of 19-22, a directed program on the generic netlist and the
    RTL under Icarus; not changed: a reserved configuration) `out_pin` 31
    with `diff`. The RTL computes the complement pin in 5 bits,
    `out_pin2 = out_pin + 5'd1` (`tempo_ser.v:525-526`), so `out_pin` 31
    wraps to 0, which passes `out_pin2 <= 15`: a unit with `tx_en` and
    `diff` claims pin 0 and drives it with the complement of its line
    (`hit_out2`, `tempo_ser.v:534`). The ISS claims nothing for `out_pin` 31
    (`_ser_override`, `iss.py:602`: `out_pin < 15`), nor do VecISS and
    `fastiss.c`. Program: `PINCFG` 255, `setp 0x1`, `SCFG` SER0 0x300801F
    (`out_pin` 31, `tx_en`, `diff`, idle 1), four `NOP`s, `INP` & 1: 0 on the
    RTL and the netlist, with a pad edge (12, 0, 0), and 1 on the ISS, with
    no edge (`out_pin` 30 with `diff`, whose `out_pin2` 31 fails the range
    check, gives 1 on the netlist and the ISS). ISA.md 4.7 gives `out_pin`
    as 0..15 and now says that 16-31 are reserved (undefined), so the models
    are left as they are: a known ISS-vs-RTL difference outside the defined
    configurations. `gen.py` and `fastgen.c` write `out_pin` 0..15 only, so
    no co-simulation reaches it (fastiss's random images do, in runs of the
    ISS against its ports only).

24. (power-on audit: every ISS default against the RTL's reset value, by
    source and by a register dump of the RTL under Icarus at TIME 0;
    resolved 2026-09-25) The ISS's power-on state differs from the RTL
    reset in one field, `SerState.msb_first` of both units. The RTL resets
    `cfg_q <= 26'd0` (`src/tempo_ser.v:325`), so `msb_first = cfg_q[21]`
    (`tempo_ser.v:116`) is 0, LSB first. Only `SCFG` writes bit 21 (`SSTOP`
    clears bits 15, 16 and 18, `tempo_ser.v:334-342`), and neither the host
    boot (IRQ_MASK, CTRL) nor a thread reset touches the unit: its only
    reset is `rst`, and the serializer block takes no CSR and no `treset`
    input, only `clk`, `rst`, `time_q`, `pins_q` and the unit bus
    (`src/tempo_top.v:114-115`; NOTES-ser.md S10). The ISS started
    `msb_first` at 1 (`tools/tempo/iss.py:166`; every other configuration
    field at 0), VecISS took that default from `SerState`
    (`lanes/iss_vec.py:235`) and `fastiss.c` set it in `reset_lane`. So a
    unit used before its first `SCFG` ran MSB first on the ISS and LSB
    first on the RTL: the k-th received bit went to index
    `nbits-1-k` instead of `k` (`rx_widx`, `tempo_ser.v:249-251`), and a
    word's first bit out was bit nbits-1 instead of bit 0 (`load_idx`,
    `tempo_ser.v:201-204`). The dump (a scratch cocotb test booting the RTL
    as the co-simulation does, 143 unit registers at TIME 0 beside
    `iss_machine(..., 0)`) showed `cfg_q` 0x0 on the RTL and 0x200000 on the
    ISS for both units. Its other differences are not observable or not
    new: `clk_prev` (1 on the RTL at TIME 0 from the pulled-up uio[0], 0 on
    the ISS; equal from TIME 1, and read only by a running slave), the
    encoding of `tx_hold_nbits` and `rx_nbits` (nbits against the RTL's
    nbits-1; neither is read before `SOUT` or the arming `SIN` writes it),
    and PINS [18:16] under SpiHost (entry 17). ISA.md 4.7 gave no reset
    value for the configuration (4.8 gives CRC's); it now says the
    configuration resets to 0. ISS change (2026-09-25): `SerState.msb_first`
    defaults to 0 (`iss.py:167`), VecISS takes it from `SerState` as before,
    and `fastiss.c`'s `reset_lane` no longer sets it (`fastiss.REFERENCE`
    re-recorded). No generated program reaches it: `gen.py` writes a unit's
    `SCFG` before its `SPER`, `SSTART`, `SOUT` and `SIN` (`gen.py:376, 432,
    438`; `fastgen.c:975, 1036, 1042`). Counted at run time on seeds
    1-2,000 at one and two threads, the only serializer op before a unit's
    first `SCFG` is `SSTOP`, which leaves bit 21 alone, and the ISS with
    either default agrees on every key at halt + 2 and halt + 64 on those
    4,000 programs. Directed reproducers (one thread, no stimulus, IRQ mask
    0; `cosim_findings.F24_SRC`, `F24_TX_SRC`):

        li r1, 255
        pincfg r1           ; uio[7:0] outputs: pin 0 shows POUT bit 0
        clrp 1
        li r1, 0x800        ; SPER 8.0; no SCFG: in_pin 0, NRZ timeline, cfg_q 0
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8        ; arm; word 1 = 0x00
        setp 1              ; the first four bits of word 2 are 1
        rdtime r4
        waitt r4, 28
        clrp 1              ; the last four are 0
        sin r3, 1, 8        ; RTL 0xf (LSB first), ISS before the fix 0xf0 (MSB first)
        sstat r5, 1
        halt 0

        li r1, 255
        pincfg r1           ; uio[7:0] outputs
        li r1, 0x800        ; SPER 8.0; no SCFG
        sper 0, r1
        li r2, 1
        sout 0, r2, 8
        li r3, 0x8002       ; tx_en, out_pin 2, NRZ timeline, LSB first
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 2         ; inside bit 0's cell
        scfg 0, r3
        waitt r1, 6
        inp r4
        andi r4, r4, 4      ; uio[2]: RTL 0x4 (bit 0 of 0x01), ISS before the fix 0 (bit 7)
        sstat r5, 0
        waitt r1, 72        ; the word over (its last boundary is r1 + 56)
        halt 0

    In the first, SER1 has never been configured and receives on pin 0,
    driven by `POUT`: r3 0xf on the RTL, 0xf0 on the ISS before the fix; r2
    0x0, r5 0x80010 and the pad edges (80, 0, 1) (112, 0, 0) the same on
    both. In the second, SER0 sends 0x01 with no `SCFG`, and the `SCFG`
    inside bit 0's cell connects it to uio[2]: r4 0x4 on the RTL (bit 0;
    uio[2] edges (28, 2, 1) (32, 2, 0)), 0 on the ISS before the fix (bit 7;
    no edge); r5 0x614 on both. Controls: an explicit `scfg u, r0` before
    `SPER` gives 0xf and 0x4 on both (`F24_SCFG0`, `F24_TX_SCFG0`), and
    `msb_first` set by `SCFG` 0xf0 on both (`F24_SCFG_MSB`). The RTL under
    Icarus (`test_findings_probe.py`, calibrated to `align_start(0)`) and the
    generic netlist give the recorded values, and the fixed ISS, VecISS and
    `fastiss` match them on every key, pad edges included.

25. (the power-on audit of 24, directed programs on the generic netlist and
    the RTL under Icarus; resolved 2026-09-25) A `CRCPOLY` before a
    `CRCCFG` that changes the width, a `CRCFEED` whose n field is outside
    1..8, and a CRC op with f = 1. The RTL latches the polynomial
    left-aligned at the width in force when `CRCPOLY` executes,
    `poly_l <= wdata << shift_amt` (`src/tempo_crc.v:87-88`;
    `shift_amt = 31 - width_m1`, `:32`), and `CRCCFG` writes only
    `width_m1` (`:79-80`), so a later width change leaves `poly_l` where it
    was: a wider CRC finds it in its top bits, a narrower one keeps its low
    bits below the window, where the 32-bit register carries them up into
    it. The ISS kept the polynomial as written (`h_crcpoly`) and aligned it
    to the width of each feed (`_crc_poly_aligned`); VecISS and `fastiss.c`
    (`crc_align` in `crc_feed`) did the same. The two agree whenever the
    width has not changed since the `CRCPOLY`; a CRC whose polynomial is
    written before its first `CRCCFG` is the same difference seen from
    power-on (the reset values are the same on both: width 32, poly 0,
    value 0, refin 0, `tempo_crc.v:75-77`, `tempo_crc_block.v:55-56`).
    Checking the unit's other corners against the RTL during the fix found
    a second difference: `CRCFEED`'s n is `imm[3:0]` clamped, 0 to 1 and
    9..15 to 8 (`src/tempo_crc_block.v:64-66`; the design's choice,
    NOTES-sys.md 4, pinned by the unit test
    `test/unit/crc/test_crc.py::test_feed_n_clamp`), where the ISS fed
    `imm[3:0]` bits, none for 0. The review of the fix found a third: the
    unit never reads f (`u_f` is listed unused, `tempo_crc_block.v:40`;
    `CRCCFG`, `CRCINIT`, `CRCPOLY` and `CRCFEED` are decoded from `u_sub`
    alone, `:45-48`), so with f = 1 every CRC op does what it does with
    f = 0, as ISA.md 2 says of unused fields. isa.py defined the CRC
    members with f = 0 only, so `isa.decode` gave `NOP` with `illegal` for
    f = 1 and the ISS took the word for an undefined sub-opcode (the unit
    untouched, its value written to rd; `iss.py:1516-1535`); VecISS
    (`ILL_CRC`) and `fastiss.c` (`build_decode`) decode by isa.py's table.
    The assembler encodes n 1..8 and f = 0 only, so a hand-encoded word (or
    a random image) reaches the last two. The other corners agree:
    `CRCINIT` is aligned when it executes (`tempo_crc.v:82-83`); the value
    is one 32-bit left-aligned register read at the width in force (`:92`),
    so a `CRCCFG` after `CRCINIT` or after data was fed moves only the read
    window and the bits below it are carried along; refin is the last
    `CRCCFG`'s bit 8, applied per feed (`tempo_crc_block.v:58-59, 83`);
    `CRCRD` and the undefined sub-opcodes return the value
    (`tempo_crc_block.v:121`, item 14). One more differed and was left for
    entry 26 (resolved there): a CRC op other than `CRCRD` with a non-zero
    rd field writes the unit's read data (the value before the op) to rd on
    the RTL, as every unit op does (`tempo_core.v:381-382, 397`; ISA.md 2
    allows it), and left rd alone on the ISS. ISA.md 3 gave
    `CRCPOLY rs` as "right-aligned, width bits" without saying which width,
    and `CRCFEED`'s n as 1..8. ISS change (2026-09-25): `h_crcpoly` stores
    the polynomial left-aligned at the width in force
    (`ThreadState.crc_poly`, now the RTL's `poly_l`;
    `tools/tempo/iss.py:832-838`), `h_crcfeed` XORs it as stored and clamps
    n to 1..8 (`iss.py:844-846`), and isa.py defines the CRC members with
    `f_value` None, either f (`tools/tempo/isa.py:265-269`). VecISS
    (`lanes/iss_vec.py:1196-1212`; its decode table is built from isa.py's,
    `_build_decode_table`, `:90`) and `fastiss.c` (`crc_feed` and
    `CRCPOLY`, `lanes/fastiss.c:873-875, 1110`; `MN_DEFS` f -1 for CRC,
    `:129-130`) do the same, the field keeping its name and its place
    (`fastiss.REFERENCE` re-recorded, the `iss.py` and `isa.py` keys, and
    `fastgen.REFERENCE`'s `isa.py` key: the encodings are unchanged,
    `fastgen --check` 0 mismatches on seeds 1-300 at one and two threads).
    ISA.md 3 and 4.8 now state the rules: `CRCPOLY` is aligned at the width
    in force when it executes (change the width, then write the
    polynomial), and a `CRCFEED` n of 0 feeds one bit, 9..15 feed eight;
    ISA.md 2 says CRC does not use f. Directed reproducers (one thread, no
    stimulus, IRQ mask 0; `cosim_findings.F25_SRC`, `F25_W16_SRC`,
    `F25_W8_SRC`, `F25_CLAMP_SRC`, `F25_F1_SRC`):

        li r1, 7
        crcpoly r1          ; at the power-on width 32: poly_l = 0x7
        li r1, 7
        crccfg r1           ; width 8, refin 0: poly_l stays 0x7, below the window
        crcinit r0          ; value 0
        li r1, 0xff
        crcfeed r1, 8       ; the byte 0xff, MSB first
        crcrd r2            ; RTL 0x0, ISS before the fix 0xf3 (CRC-8 of 0xff, poly 0x07)
        halt 0

    r2 0x0 on the RTL and the netlist (the polynomial never reaches the
    width-8 window) and 0xf3 on the ISS before the fix; nothing else
    differs, pad edges included. After a width change later in a program:
    `CRCCFG` width 8, `CRCPOLY` 0x21, `CRCCFG` width 16, `CRCINIT` 0,
    `CRCFEED` 0x01, 8 gives r2 0x2100 on the RTL (`poly_l` 0x21000000) and
    0x21 before the fix (`F25_W16`); width 16, `CRCPOLY` 0x1021, width 8,
    then the bytes 0xff and 0x5a give 0x1e and 0xf8 on the RTL (`poly_l`
    0x10210000, its 0x21 reaching the window through the register) and 0x83
    and 0xe1 before the fix (CRC-8 with polynomial 0x21; `F25_W8`).
    `F25_CLAMP`, CRC-8 with polynomial 0x07: r1 0xabc fed with n 12
    (`.word 0x7816000c`) gives 0x3d on the RTL (8 bits, 0xbc) and 0xbf
    before the fix (12 bits); r1 0xff with n 0, 0x7 against 0x0 (none):
    one bit, since 0xff's low k bits give a different value for every k in
    1..8 (0x7, 0x9, 0x15, 0x2d, 0x5d, 0xbd, 0x7a, 0xf3); 0xabc with refin 1
    and n 15, 0xb3 (bits 0-7) against 0xd0 (bits 0-14). `F25_F1`, CRC-8
    with polynomial 0x07, init 0x5a and the byte 0xff, every CRC op
    hand-encoded with f = 1 (`crccfg r1` is `.word 0x78110000`): r2 and r3
    (a `CRCRD` with f = 1) 0x72 on the RTL and 0x0 before the fix (none of
    the four ran); each of the four alone with f = 1 gives 0x72 on the
    netlist and, before the fix, 0x58fd (the `CRCCFG` skipped: width 32),
    0x0 (`CRCPOLY`), 0xf3 (`CRCINIT`) and 0x5a (`CRCFEED`). Controls, where
    the two always agreed: `CRCCFG` before `CRCPOLY`, the order `gen.py`
    writes them in, 0xf3 on both (`F25_CFG_FIRST`); n 8, 1 and 8
    assembled, the clamped feeds' values 0x3d, 0x7 and 0xb3 on both
    (`F25_CLAMP_1_8`); a value carried across width changes, `CRCINIT`
    0x12345678 at width 32, `CRCCFG` width 8 with refin 1, `CRCPOLY` 0x31,
    a feed, `CRCCFG` refin 0 at the same width, a feed, then reads at
    widths 16 and 4: 0x1c, 0x48, 0x489e and 0x4 on both (`F25_VALUE`);
    `F25_F1` assembled, f = 0, 0x72 on both (`F25_F0`). The generic netlist
    and the RTL under Icarus (`test_findings_probe.py`) give the recorded
    values, and the fixed ISS, VecISS and `fastiss` match them on every
    key, pad edges included. A random CRC-only program set on the generic
    netlist (1,024 programs: random width, refin, `CRCPOLY` and `CRCINIT`
    order and values, hand-encoded n 0..15, f random on every CRC op, 8,859
    of them with f = 1) matches the fixed ISS on every key; the ISS before
    the f change differs on 122 of the first 128. No generated program
    reaches any of the three: `gen.py` writes `CRCCFG` immediately before
    `CRCPOLY` and n 1..8, in `cat_crc` and `cat_crc_light`, all assembled
    with f = 0 (`gen.py:334-354`; `fastgen.c:915-944`), and its `illegal`
    category writes CRC words only with the undefined sub-opcodes 5-7
    (`gen.py:84`). On seeds 1-2,000 at one and two threads the ISS before
    and after the polynomial and clamp change agrees on every key at halt +
    2 and halt + 64; counted at run time, of those programs' 7,886
    `CRCPOLY`s and 22,814 feeds, no feed uses a polynomial the old model
    aligned differently and none has n outside 1..8.

26. (review of 25, directed programs on the generic netlist and the RTL
    under Icarus; resolved 2026-09-25) Two encodings the assembler never
    writes: f = 1 on a mnemonic outside the defined f pairs and SER, and a
    non-zero rd field on a unit op without a destination. On the RTL f
    selects only between the pairs: the core reads it for `BTO`/`BNTO` alone
    (`src/tempo_core.v:310`) and passes it to the units as `u_f` (`:338`),
    `tempo_tio.v` reads it for `OUTP`, `OUTT`, `SETP`, `CLRP` and their f = 1
    forms (`:175-183, 229, 455-459`), `tempo_sys.v` for `PUSH`, `POP`,
    `WAITSIG`, `RDSTAT` and theirs (`:167, 199, 215, 226`), the serializer
    block as the unit select (`tempo_ser_block.v:49-50`) and the CRC block
    not at all (25). The other 55 (the 44 core ops `NOP` to `SB`, `INP`,
    `INT`, `PINCFG`, `RDTIME`, `WAITT`, `WATCH`, `WAITE`, `WAITP`, `SIGSET`,
    `SIGCLR`, `IRQ`) run with f = 1 as with f = 0, and none sets
    `STATUS.illegal`, which the core raises from the opcode alone
    (`tempo_core.v:400-415`). isa.py defined them with f = 0 only, so the ISS
    executed one with f = 1 as an undefined opcode (no effect,
    `STATUS.illegal` set) or, for `SIGSET`, `SIGCLR` and `IRQ`, as an
    undefined sub-opcode (no effect, 0 written to rd); VecISS and `fastiss.c`
    decode by isa.py's table. The rd corner: the core writes every unit op's
    read data `u_rd` to rd when the op completes (`rd_we_op` is 1 for every
    unit op, the value `u_rd`, `tempo_core.v:381-383, 397`; the write at
    `done`, `:348, 454-457`). For the 27 unit ops without a destination
    (`OUTP`, `OUTPB`, `OUTT`, `OUTTB`, `SETP`, `SETPT`, `CLRP`, `CLRPT`,
    `PINCFG`, `WAITT`, `WATCH`; `SCFG`, `SPER`, `SSTART`, `SOUT`, `SSTOP`;
    `CRCCFG`, `CRCINIT`, `CRCPOLY`, `CRCFEED`; `PUSH`, `PUSHNB`, `SIGSET`,
    `SIGCLR`, `WAITSIG`, `WAITSIGC`, `IRQ`) the units return 0
    (`tempo_tio.v:430`, `tempo_ser_block.v:124-126`, `tempo_sys.v:208`) or,
    from CRC, the thread's value as it stood before the op, read at the width
    in force before it (`tempo_crc_block.v:121`, `tempo_crc.v:32, 92`); the
    ISS's handlers left rd alone. A blocking one writes nothing on its stalled
    attempts and reads its operands again every slot, so rd = rs or rd = rt
    does not change what it waits for. The two meet in `SIGSET`, `SIGCLR` and
    `IRQ` with f = 1: the undefined sub-opcode path wrote the RTL's rd value
    (0) by chance but skipped the op, so decoding them with either f without
    the rd write would have left rd unwritten. ARCH.md 3 (execute rule 5),
    ISA.md 2 and the formal model (`formal/isa/tempo_isa_spec.v:152,
    162-166`) already gave the RTL's rules. ISS change (2026-09-25): isa.py
    defines the 55 with `f_value` None, either f (`tools/tempo/isa.py`; the
    pairs keep 0 and 1, and `encode` still writes f = 0, so the words of the
    assembler, `fastasm` and `fastgen` are unchanged), and `iss.py`'s
    `_execute` writes the unit's read data to rd for a unit op without a
    destination in the slot it completes (`UNIT_OPS_WITHOUT_RD`: 0, or the CRC
    value taken before the handler runs; the undefined sub-opcodes of item 14
    go the same way). VecISS takes the decode from isa.py's table as before
    and wraps those handlers (`with_u_rd`, a write on the lanes that
    complete); `fastiss.c` has f -1 for the 55 in `MN_DEFS` and writes rd
    after its switch when the op completes (`crc_before`), with
    `fastiss.REFERENCE`'s `iss.py` and `isa.py` keys and `fastgen.REFERENCE`'s
    `isa.py` key re-recorded. ISA.md 2 now says what the hardware does with a
    non-zero f or rd where an instruction does not use it, and keeps the rule
    that software encodes them as 0. Directed reproducers (one thread, no
    stimulus, IRQ mask 0; `cosim_findings.F26_F1_SRC`, `F26_F1_TIO_SRC`,
    `F26_RD_SRC`, `F26_RD_TIMED_SRC`, `F26_F1_RD_SRC`):

        li r2, 5
        li r3, 9
        .word 0x04a70000    ; add r1, r2, r3, f = 1: RTL 0xe, ISS before the fix 0x0
        .word 0x84270001    ; bne r2, r3, +1, f = 1: taken on the RTL
        addi r5, r0, 0x11   ; RTL 0x0 (skipped), ISS before the fix 0x11
        .word 0xc4030c08    ; sw r1, [r0 + 0xc08], f = 1
        .word 0xc3010c08    ; lw r6, [r0 + 0xc08], f = 1: RTL 0xe, ISS before the fix 0x0
        .word 0x7c050005    ; sigset 5, f = 1
        rdstat r4           ; RTL 0x5000 (signals 5), ISS before the fix 0x0
        .word 0xb8010003    ; halt 3, f = 1: the RTL halts, HALTCODE 3
        li r7, 7            ; RTL 0x0 (not reached), ISS before the fix 0x7
        halt 0

        li r1, 0x5a
        crcinit r1          ; width 32: value 0x5a
        li r3, 0x77
        li r1, 7
        .word 0x79900000    ; crccfg r1, rd = r3: RTL 0x5a (the value before), ISS before the fix 0x77
        li r2, 0x77
        li r1, 0xff
        .word 0xe9100000    ; pincfg r1, rd = r2: RTL 0x0, ISS before the fix 0x77
        li r4, 0x77
        .word 0x7e040005    ; sigset 5, rd = r4: RTL 0x0, ISS before the fix 0x77
        li r5, 0x77
        .word 0x76800000    ; scfg 0, r0, rd = r5: RTL 0x0, ISS before the fix 0x77
        li r6, 0x77
        .word 0x7f600000    ; push r6, rd = r6: C2H 0x77 on both, r6 RTL 0x0, ISS before the fix 0x77
        rdtime r7
        .word 0xf3f00014    ; waitt r7, 20, rd = r7: RTL 0x0 when the wait (on the old r7) ends,
                            ; ISS before the fix 0x1d
        halt 0

    In the first the netlist and the RTL end with r1 0xe, r4 0x5000, r5 0x0,
    r6 0xe and r7 0x0, data word 0x302 0xe, HALTCODE 3 and STATUS 0x5000005;
    the ISS before the fix with r1 0x0, r4 0x0, r5 0x11, r6 0x0, r7 0x7, the
    data word 0, HALTCODE 0 and STATUS 0x1005 (illegal set). In the second
    the RTL writes r3 0x5a and r2, r4-r7 0x0; the ISS before the fix leaves
    0x77 and r7 0x1d; C2H holds 0x77 on both. `F26_F1_TIO` runs `PINCFG`,
    `WAITT` 40, `WAITP` and `RDTIME` with f = 1: `WAITT` took 0x2a cycles on the
    RTL and 0x4 on the ISS before the fix, `INP` & 0xff read 0xf against
    0xff (uio[7:4] outputs: four pad edges at TIME 4 against none), the
    `WAITP` event's TIME 0x38 against 0 and STATUS 0x5 against 0x1005.
    `F26_RD_TIMED`: `OUTT`, `SETPT` (the queue full) and `CLRPT` (blocked
    until the first entry fired) with rd r2-r4, 0x0 against 0x77, then
    `OUTTB r6, r1` with rd = rt = r1, blocked on the full queue, r1 0x0
    against 0x27, the `RDTIME` after it 0x2f on both (the retries used the
    old r1). `F26_F1_RD`: `SIGSET` 0x5a, `IRQ` 0x5a and `SIGCLR` 0xf with
    f = 1 and rd r3, r5, r6 holding 0x77: 0x0 in all three on both (0x77 with
    the f decode alone), FLAGS 0x5a against 0 and `RDSTAT` 0x50000 against
    0; then `CRCINIT` with f = 1 and rd = r7, 0x33 (the value before) against
    0x77. Controls, where the two always agreed: `F26_F1` and `F26_F1_TIO`
    assembled, f = 0 (`F26_F0`, `F26_F1_TIO_F0`, the same values on both);
    `F26_RD` assembled, rd = 0 (`F26_RD0`: the markers stay 0x77, r7 0x1d);
    the pairs' f = 1 forms `BNTO`, `OUTPB`, `WAITSIGC`, `SETPT`, `RDSTATC`,
    `POPNB` and `PUSHNB` (`F26_PAIRS`: r2 0x1, r4 0xfc00, r5 0x2006, r6
    0x2002); undefined encodings with f = 1 and rd != 0, opcode 0x2F, CRC.5
    and SYS.7 (`F26_UNDEF`: r3 0x77 with `STATUS.illegal` set, r4 0x5a, r5
    0x0). The generic netlist and the RTL under Icarus
    (`test_findings_probe.py`, calibrated to `align_start(0)`: all 55
    programs of `cosim_findings.py` give the recorded values) and the fixed
    ISS, VecISS and `fastiss` agree on every key, pad edges included; the ISS
    before the fix differs on the five reproducers and on nothing else. The
    review's map (every one of the 55 with f = 0 and f = 1, the pairs, SER,
    CRC and the undefined encodings on the generic netlist, 19 of them on the
    RTL under Icarus) found nothing else. Random programs on the generic
    netlist against the fixed ISS, every key at halt + 64 (and halt + 2 for
    the first set): `gen.py` programs of seeds 1-1,024 at two threads and at
    one with f = 1 set on every non-zero word of the 60 mnemonics that ignore
    f (the 55 and CRC's five; 193,729 and 137,171 words, 59 mnemonics, `NOP`
    being the zero word) match on all 2,048, where the ISS before the fix
    matches none of the first 256 and 64 (the first seeds do not even
    halt); 1,024 unit-op programs with 34,493 destination-less unit ops given
    a random rd (all 27 mnemonics; 1,359 completing after blocking) match on
    all 1,024 (the ISS before the fix on none), and so do the same with rd 0
    and 1,035 programs with f = 1 on 14,690 words of the 11 unit mnemonics
    among the 55. No generated program reaches either corner: `gen.py`
    assembles every word but its `illegal` category's, which has only
    undefined opcodes and sub-opcodes (`gen.py:83-84, 496-512`; `fastgen.c`
    the same), and on seeds 1-2,000 at one and two threads the ISS before and
    after the fix agrees on every key at halt + 2 and halt + 64; counted at
    run time, those programs execute no f = 1 word of the 55 and no
    destination-less unit op with rd != 0 (and 10,487 undefined encodings).
    `fastiss`'s random images reach both.

A1. (generator artefact, 57 of the 100,000 seeds; not a model difference;
    resolved 2026-09-25) A timed output (`SETPT`, `CLRPT`, `OUTT`) still
    queued at `HALT`, firing after the ISS's window. `test/cosim/gen.py:23`
    said "timed outputs are drained with a final `WAITT` before `HALT`", but
    `gen.py:719` decided whether to emit the drain (`rdtime rt; waitt rt,
    64`) from `self.used_timed` when the main body ended, and the
    subroutines were generated after the `halt` line (`gen.py:724-730`,
    line numbers before the fix). A
    thread whose timed outputs are all in subroutines gets no drain and
    halts with an output queued 20-50 cycles ahead. `iss_run` stops two
    cycles after the last `HALT` (`test/cosim/common.py:166`, `m.run(2)`),
    while the RTL harness (and the netlist lane) keep recording until the
    STATUS poll sees the halt, fire the output at its target TIME and show a
    different final POUT, plus the pad edges one cycle later when a pin
    changes (seeds 1941, 3846, 6432, 7359, 8721 were the first). The
    unchanged ISS run 64 cycles past the halt matches on every key in all
    57. Generator fix (2026-09-25, in the generator rather than a wider ISS
    window, so a mismatch of this shape stays a finding): `Gen.generate()`
    tracks each subroutine's own `used_timed` (saved and restored around its
    `block()` call) and, once every subroutine is generated, whether a
    *called* one queued a timed write that the top-level check could not see
    coming; if so and the top level did not already emit a drain, a
    fixed-register `rdtime r1` / `waitt r1, 64` (not `self.reg()`, so the fix
    draws no extra randomness) is spliced in front of the already-emitted
    `HALT`. Every program that never needed the drain is byte-for-byte
    unchanged (seeds 1-20,000, both thread modes: 1.2% of one-thread and
    3.6% of two-thread programs change, all and only the ones a called
    subroutine queued a timed write in); the 5 seeds above, 5 more
    two-thread A1 seeds (10064, 11353, 15292, 17120, 17194) and 5 one-thread
    ones found by the same scan (1583, 3564, 3773, 7285, 9244) now match at
    the co-simulation's normal post-halt window of 2, on the generic netlist
    (pad-edge hash included) and on the RTL under Icarus (`test_cosim`, the
    mini). The sweeps that gave 791, 3,055 and 253 A1 (section 3) now match
    on every seed. `lanes/fastgen.c` mirrors
    the fix (`fastgen.REFERENCE` re-recorded); `lanes/whatif.py` retires the
    A1 variant from `VARIANTS`, so a mismatch of this shape is now reported
    `new` rather than the known, forgiven cause it used to be.

### Summary of entries 1-26 (added 2026-11-11)

What each entry changed, read from the entry's own text and from `docs/spec/CHANGELOG.md` (v0.1.3 maps entries 15-26 to the ISA sections). "ISS changed": `tools/tempo/iss.py` (and, from entry 15 on, VecISS and `fastiss.c`) was changed to match the RTL. "ISA text changed": a sentence of `docs/spec/ISA.md` was added or corrected. "RTL corner documented, not fixed": **yes** where the entry itself describes the RTL's behaviour as a corner, or as against the RTL's own design note, and leaves it in the RTL and writes it down; **no** where the entry says the RTL is right or follows the spec or its design note; **not stated** where the entry does not say. No entry changed the RTL: `git diff v0.3-signoff HEAD -- src info.yaml` is empty (checked at `721cb9d`, 2026-11-11).

| Entry | ISS changed | ISA text changed | RTL corner documented, not fixed |
|---|---|---|---|
| 1 | yes | not stated (note 1) | no |
| 2 | yes | not stated (note 1) | no |
| 3 | yes | not stated (note 1) | no |
| 4 | yes | not stated (note 1) | no |
| 5 | yes | not stated (note 1) | no |
| 6 | yes | not stated (note 1) | no |
| 7 | yes | yes: 4.7 (the corner is noted) | yes |
| 8 | yes | not stated (note 1) | no |
| 9 | yes | yes: 4.10 ("active") | no |
| 10 | yes | not stated (note 1) | no |
| 11 | yes | not stated (note 1) | no |
| 12 | yes | not stated (note 1) | no |
| 13 | yes | yes: 4.6 | no |
| 14 | yes | yes: 3 (undefined sub-opcodes complete unflagged) | yes |
| 15 | yes | yes: 4.7 (the pop) | no |
| 16 | yes | yes: 4.7 | no |
| 17 | yes (the co-simulation start state, `align_start`) | yes: 1.4 | no |
| 18 | yes | yes: 4.7 | yes |
| 19 | yes | yes: 4.7 | not stated |
| 20 | yes | yes: 4.7 | not stated |
| 21 | yes | yes: 4.7 | no |
| 22 | yes | yes: 4.7 | not stated |
| 23 | no (left as it is) | yes: 4.7 (`out_pin` 16-31 reserved) | yes |
| 24 | yes | yes: 4.7 (the configuration resets to 0) | not stated |
| 25 | yes | yes: 3 and 4.8 | not stated |
| 26 | yes | yes: 2 | no |

Note 1: the introduction of this section says of entries 1-14 as a group that the ISS was corrected and that ISA.md 4.6 and 4.7 now state the rules; the entries marked "not stated" do not name a sentence of their own. Tally: ISS changed 25 of 26 (all but 23); ISA text changed 16 by the entries' own text, the other 10 only by the group statement; RTL corner documented, not fixed: 4 (7, 14, 18, 23), "no" 17, "not stated" 5. The entry A1 below is a generator artefact, not a model difference, and is not in the table. ISA v0.1.4 (2026-10-15: `SIN` does not write `TO`, found by the SPI-target design review) and v0.1.5 (2026-11-11, above) are not entries of this section.
