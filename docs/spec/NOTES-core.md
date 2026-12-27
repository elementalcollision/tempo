# NOTES-core.md — implementation notes for tempo_core / tempo_alu / tempo_arb / tempo_mem

> **Record.** Working notes begun on 2026-09-15 while this part was built, last changed on 2026-09-16 and kept as written. They are not a specification: [`ISA.md`](ISA.md), [`ARCH.md`](ARCH.md) and [`HOST.md`](HOST.md) are, and they are right where these notes differ.

Non-normative companion to ISA.md / ARCH.md, written by the core implementer.
Documents every ambiguity resolution, the additional ports beyond ARCH.md
§3's port list, and suspected spec problems, per the task brief. ARCH.md
sections 2-5 are normative; where this note and ARCH.md conflict, ARCH.md
wins and this file has a bug.

## 1. Additional tempo_core ports beyond ARCH.md §3

ARCH.md §3's `tempo_core` port list is the baseline; the task brief adds:

* `output wire [NT-1:0] to_q` — current TO flags, one per thread.
* `input wire [NT-1:0] pc_we`, `input wire [AW-1:0] pc_wdata` — host PC
  write. One `pc_wdata` bus shared across threads, gated per-thread by
  `pc_we[T]` (confirmed against tempo_top.v's instantiation, which declares
  a single `[AW-1:0] pc_wdata`). Honoured only when `!run[T]` **and** the
  thread is fully idle between instructions (`!ir_valid`, `!fetch_pending`,
  `!mem_pending`, `!data_pending` — see §3 below).
* `input wire dbg_tid`, `input wire [2:0] dbg_ridx`,
  `output wire [31:0] dbg_rdata` — combinational debug register read, r0
  reads 0. `dbg_tid` is 1 bit (NT==2), matching how `u_tid` is already
  specified as 1 bit for this version.
* `parameter DEBUG_REGS = 1` — when 0, `dbg_rdata` is tied to 0 via
  `generate`, so the read mux is not built (not just masked to 0).
* `output wire [NT-1:0] commit_dbg` — see section 6.
* `input wire illegal_clr` — pulse that clears the sticky `illegal` output.
* `output reg [2:0] u_sub` — added for the v0.1.1 opcode-encoding fix (see
  section 2); not part of the original task brief but required once the
  encoding bug was found and fixed mid-implementation.

All of these appear in `src/tempo_top.v`'s `u_core` instantiation, which
was already written against this exact port list (cross-checked before
writing tempo_core.v).

## 2. Suspected/confirmed spec problem: 6-bit opcode field overflow (v0.1.1)

**This was a real bug, not a false alarm — confirmed independently and
fixed at the spec level mid-implementation.** ISA.md's original opcode
table (v0.1) numbered the SER/CRC/SYS instruction groups 0x40-0x56, but
`op` is bits `[31:26]` of the instruction — 6 bits, max value 0x3F (63).
`0x40` alone already overflows a 6-bit field; `` `OP_RDSTAT 6'h56 `` as a
sized Verilog literal silently truncates to `6'h16` (verified with a
throwaway Icarus test: `6'h56 -> 22`, `6'h44 -> 4`, `6'h40 -> 0`, the last
of which collides with `OP_NOP`). Every opcode >= 0x40 truncates to a value
*below* 0x34, so under a naive `op>=0x34 && op<=0x56` unit-op range check
none of them even reach the unit bus — they silently alias to unrelated
low ALU opcodes (0x56->SRAI, 0x51->ANDI, 0x4C->BREV, 0x45->XOR, 0x44->OR,
0x40->NOP). This is not encodable in a 6-bit field by construction: with
op(6)+rd(3)+rs(3)+rt(3)+f(1)+imm16(16)=32 bits already fully allocated,
there is no spare bit to widen `op`, and there are only ~7 free slots
(0x0F, 0x1B-0x1F, 0x2F) in 0-63 for the 19 opcodes that needed a home.

This was found independently by the sys-block implementer and by me (while
wiring `is_unit_op`) within the same session, and fixed by the coordinator
as **ISA.md v0.1.1**: `SCFG..SSTOP`/`CRCCFG..CRCRD`/`PUSH..RDSTAT` moved
under three group opcodes — `OP_SER=6'h1D`, `OP_CRC=6'h1E`, `OP_SYS=6'h1F`
— with the instruction's `rt` field ([19:17]) reinterpreted as a 3-bit
sub-opcode, exported on a new unit-bus signal `u_sub`. `tempo_defs.vh` was
updated accordingly (the old per-opcode SER/CRC/SYS macros were deleted,
replaced by `` `SUB_* `` sub-opcode constants and `` `IR_SUB(ir) ``).
tempo_core.v was updated to match:

* `is_unit_op = (op >= 6'h34) || (op == `OP_SER) || (op == `OP_CRC) || (op == `OP_SYS)`.
  No upper bound is needed on the `>= 6'h34` arm: `op` is only 6 bits wide,
  so it can never exceed `6'h3F` anyway.
* `u_sub` (new output) is driven `= rt_f` unconditionally, alongside the
  other `u_*` signals, whenever a decode is in flight (valid only when
  `u_req` is also high, same convention as `u_a`/`u_b`/`u_imm`).
* `u_b` is still the *register* value of `rt` (unchanged) even for group
  ops, where `rt`'s *field* also doubles as the sub-opcode via `u_sub` —
  per the coordinator's note this is harmless (units that care about the
  sub-opcode read `u_sub`, not `u_b`).
* rd write-back for unit ops no longer needs (or has, since the source
  macros were deleted) a per-opcode allow-list: ARCH.md §3 execute rule 5
  now says every completing unit op writes `u_rd` to `rd` unconditionally,
  relying on the existing r0-write-drop (non-writer ops encode `rd=r0`).

**Consequence for testing**: SIN/SSTAT/CRCRD/POP/POPNB/RDSTAT/RDSTATC (and
every other SER/CRC/SYS mnemonic) are exercised in test/unit/core only
through `enc.py`'s group-opcode encoding (`OP_SER`/`OP_CRC`/`OP_SYS` +
3-bit sub-opcode in `rt`), matching v0.1.1, not the old individual-opcode
scheme. The core-level tests treat all of these uniformly via `unit_stub`
(which does not distinguish opcodes), so this mainly affects `enc.py` and
is noted here for the record.

## 3. Other ambiguities resolved

* **Issue/execute phase parity vs. ISA.md §1.1.** ISA.md's prose ("Thread 0
  executes in even cycles' execute phase") and ARCH.md §2's worked timing
  diagram (cycle 0, `phase=0`: "T0: issue, T1: exec") disagree on which
  thread executes on the first post-reset cycle. Implemented per ARCH.md's
  diagram literally (`phase` resets to 0, `phase==T` is T's *issue* cycle),
  since ARCH.md sections 2-5 are the implementer's normative reference and
  the diagram is the more explicit source. This has no architectural
  consequence (which thread issues "first" after reset is not otherwise
  observable/specified), so it is flagged as a doc inconsistency for the
  write-up rather than something requiring a decision either way.
* **DJNZ register port.** `DJNZ rd, off` has no `rs`/`rt` operands (both
  encoded 0 as "unused" per ISA.md §2); the register it decrements is
  named by the `rd` field. The register-file read port that normally
  serves `rs` (register-A) is muxed to read `rd` instead specifically for
  `OP_DJNZ`; the write-back path already writes `rd`, so this needs no
  further special-casing (`JAL rd=r0` "discards the link" the same way:
  it isn't special hardware, it falls out of the existing r0-write-drop).
* **ALU/core division of labour.** The ALU's `op` input is the raw 6-bit
  opcode; the core decides, per opcode, what to present on `a`/`b`, and
  the ALU's case statement collapses R-form and I-form pairs (e.g.
  `OP_ADD`/`OP_ADDI`) into the same behaviour. `DJNZ`'s decrement is
  requested as a synthetic `OP_SUB` with `b=32'd1` (the ALU has no native
  `OP_DJNZ` case; this keeps the ALU's opcode list exactly the one given
  in the task brief). Opcodes the ALU doesn't recognize (branches, jumps,
  unit ops, `LW`/`SW`/`LB`/`SB`) fall to a `default: y = a+b` arm; the core
  relies on this default for memory effective-address computation and
  otherwise leaves `y` unused for those opcodes (branch/compare results
  come from the ALU's unconditional `eq`/`lt`/`ltu` outputs instead, which
  are plain functions of `a`/`b` independent of `op`).
* **ALU shifter sharing.** One funnel-shift primitive,
  `rshift64(hi, lo, amt) = ({hi,lo} >> amt)[31:0]`, implemented as two
  32-bit shifts OR'd together (`(lo>>amt) | (hi<<(32-amt))`, with an
  explicit `amt==0` case since `hi<<32` is a degenerate shift-by-width) so
  that no computed bits go unread (a straight 64-bit concat-then-slice
  would compute a 64-bit intermediate and only ever read the low half).
  `SRL`/`SRA`/`ROR` call it directly; `SLL` calls it on bit-reversed
  operands (`left(a,n) = brev(right(brev(a),n))`, reusing the `BREV`
  primitive too); `BFE`'s field extract calls it for the `rs >> shamt`
  step; `BFE`'s width mask and `SEXT`'s bit mask both call it a third/
  fourth time to build a "low N bits set" mask by shifting an all-ones
  word (`lowmask(width) = rshift64(0, -1, 32-width)`). This is "one
  funnel shifter" in the design-reuse sense (one function, five call
  sites) rather than a single physical instance forced to serve two
  shifts in the same cycle (e.g. BFE's data shift and its width mask),
  which plain combinational logic cannot literally time-multiplex anyway.
* **Branch/jump target adder.** ARCH.md/the task brief say the ALU is
  "also used to compute rs+simm16 for memory addressing and branch
  compares" — addressing (an add) and compares (`eq`/`lt`/`ltu`, using
  `a`/`b` = `rs`/`rt`), not branch *targets*. `PC+1+offset` is therefore a
  separate, small adder in tempo_core.v, not routed through `tempo_alu`:
  reusing the ALU for both would need two independent `(a,b)` pairs
  (`rs`/`rt` for the compare, `PC+1`/`offset` for the target) live in the
  same cycle, which one combinational ALU instance with one `a`/`b` port
  cannot provide simultaneously.
* **PC wraparound / address masking.** Both the branch-target adder and
  the load/store effective address are computed at full width (32 bits, or
  `AW+1` for the branch adder's operands) and then truncated by a plain
  bit-select (`[AW-1:0]` / `[AW+1:2]`) rather than with explicit modulo
  arithmetic. Truncating a two's-complement sum this way is exact modulo
  arithmetic (verified with a worked example in the design notes kept
  during implementation), and matches ISA.md's "addresses are taken
  modulo 4096" / the 1024-word PC space directly.
* **`illegal` clear priority.** ARCH.md's port-list comment says `illegal`
  is "sticky until treset of any thread (host reads/clears)", while the
  task brief adds an explicit `illegal_clr` pulse input. Implemented both:
  `illegal` clears on `illegal_clr` **or** any `treset[T]`, but a same-
  cycle fresh illegal-opcode detection always wins over either clear
  (checked first in an if/else-if priority chain), so a genuinely illegal
  cycle is never silently lost to a same-cycle clear race.
* **`pc_we` "idle" condition.** "Honoured only when that thread is not
  running and not mid-instruction" is implemented as `!run[T]` **and**
  `!ir_valid[T] && !fetch_pending[T] && !mem_pending[T] && !data_pending[T]`
  — i.e. fully idle between instructions, not merely stopped, since issue
  rule 1 (finish any in-flight load/store) is unconditional on `run` and
  can still be completing work for a cycle or two after `run` drops.
* **`resume` vs. a same-cycle `HALT` commit.** If the host pulses
  `resume[T]` in the exact cycle `T`'s `HALT` instruction is completing,
  the `HALT`-side `halted<=1` is written after (and therefore wins over)
  the `resume`-side `halted<=0` in program order within that thread's
  per-thread `always` block. Documented as a defined but pathological
  tie-break; not expected to matter in practice (a host normally halts a
  thread, waits for `halted`, *then* reprograms/resumes it).
* **`step` pulse vs. same-cycle step completion.** A new `step[T]` pulse
  arriving the same cycle the previously-armed instruction completes
  re-arms `step_arm` for the next instruction rather than dropping it
  (`step_arm <= 1` unconditionally on the pulse; the completion-side clear
  is itself guarded with `&& !step[T]`, so the two writes are mutually
  exclusive by construction, not just by program order).
* **`commit_dbg` semantics** (task addition; ARCH.md does not define this
  signal — it is requested directly by the task brief for the testbench).
  Defined as a combinational, one-cycle pulse in the execute cycle whose
  clock edge finalizes an instruction's architectural effect: for
  `LW`/`SW`/`LB`/`SB` that is the *second* execute phase (the
  `data_pending` cycle that performs the register writeback or the
  store's completion bookkeeping), not the first (address-compute) phase,
  since only the second phase can never be re-attempted. For a blocking
  unit op, it pulses only on the final (`u_done=1`) attempt, never on a
  stalled re-issue. This is the definition test/unit/core is written
  against.
* **Undefined opcodes inside a group's sub-opcode space.** Per ISA.md
  v0.1.1, `0x1D.7`/`0x1E.5-7`/`0x1F.7` are undefined sub-opcodes. The core
  does not special-case these: any `OP_SER`/`OP_CRC`/`OP_SYS` instruction
  is routed to the unit bus uniformly (per ARCH.md §5, each unit decodes
  the sub-opcodes it owns), so an undefined sub-opcode's `illegal`-ness is
  the owning unit's responsibility (default `u_done=1'b1` with no writes
  in `tempo_top`'s response mux if truly unrouted), not tempo_core's.
  tempo_core's own `illegal` detection is purely opcode-level (`op`, not
  `op`+`u_sub`).

## 4. Register-file / memory-array reset exceptions

Two deliberate, documented departures from the blanket "all registers get
a synchronous reset" coding-standard rule:

* `tempo_mem.v`'s `mem[]` array (both "generic"/"dff") is **never** reset.
  BRAM inference requires this (a per-word synchronous reset of `2**AW`
  words is not something any real BRAM or SRAM macro supports, and
  Yosys/most FPGA flows will not infer a block RAM from an array that has
  one), and it matches the `IMPL="ihp"` macro, which genuinely has no bulk
  reset. Only the registered read-data output resets. Simulation content
  comes entirely from the testbench's hierarchical pokes before releasing
  reset (`dut.u_mem.mem[i].value = ...`; `mem` is declared outside any
  `generate` block specifically so this path is stable across `IMPL`).
* `tempo_core.v`'s register file (`rf[]`, `NT*8` entries) **is** reset,
  both on global `rst` (all entries) and per-thread on `treset[T]` (that
  thread's 8 entries) — it is a small flop array, not inferred memory, and
  ISA.md §1.2 requires "register file contents are reset to 0 on thread
  reset", so this one keeps the standard synchronous-reset rule.

## 5. NT==2-specific code (candidates for generalization to other NT)

* The `phase` toggle and `iss_t`/`exe_t` definitions (tempo_core.v, "§2
  phase" section) directly implement the two-thread alternation; an NT>2
  version would replace this with a mod-NT counter and a different
  issue/execute relationship (issue and execute are no longer simply
  "the other thread" for NT>2). NT==1 could set `iss_t=exe_t=0` always and
  skip `phase` entirely.
* Register-file indexing (`{exe_t, regnum}` etc.) assumes a 1-bit thread
  id; NT>2 would need `$clog2(NT)`-bit ids throughout.
* `halted`/`haltcode`/`pc_dbg`/`to_q` output packing and `commit_dbg` are
  written as direct 2-way concatenations/comparisons, not a generate loop.
* Per-thread *state* (the big block of `reg ... [0:NT-1]` arrays and the
  generated per-thread sequential `always` blocks) already generalizes
  over `NT` via `generate for`; only the scheduling (which thread issues/
  executes this cycle) is NT==2-specific.

## 6. `tempo_mem` hierarchical path for test preloading

`tempo_mem`'s `mem` array is declared unconditionally at module scope (not
inside the `IMPL` `generate` block), so its path is exactly
`<mem-instance>.mem[i]` regardless of `IMPL` — e.g. `dut.u_mem.mem[i]` in
test/unit/core's harness, matching the task brief's example literally.

## 7. v0.3 slot operand capture

Signoff STA of the v0.2 layout found the worst setup path running through
`phase` -> the 32-bit thread-select mux on `ir_r[exe_t]` -> decode -> the
register-file read mux `rf[{exe_t, ra_sel}]` -> the ALU adder -> `mem_addr`
-> the SRAM address pin (typical corner -3.3 ns at 20 ns, slow corner
-16.9 ns). v0.3 removes both muxes from the execute path by adding three
non-per-thread registers, `x_ir`/`x_a`/`x_b` (declared and driven in their
own always block right after the per-thread state / register-file
declarations, next to the `phase`/`exe_t`/`nt` definitions in
tempo_core.v), that capture a thread's instruction word and both
register-file read operands at the clock edge just before that thread's
slot. §3 execute now reads `instr = x_ir`, `a_val = x_a`, `b_val = x_b` --
already flops -- instead of muxing `ir_r[exe_t]` and
`rf[{exe_t, ra_sel}]`/`rf[{exe_t, rt_f}]` combinationally within the slot
cycle itself. Nothing else about the ISA, instruction costs, the unit bus,
or `commit_dbg` changes; `decode_active` still gates on `ir_valid_r[exe_t]`.

**Correctness argument.** Let `nt = ~phase` be the thread whose slot comes
next (after the upcoming clock edge, `exe_t` will equal today's `nt`). At
every clock edge, `x_a`/`x_b` capture `rf[{nt, ra_sel_n}]`/`rf[{nt, rt_n}]`
and `x_ir` captures `ir_next = fetch_pending_r[nt] ? mem_rdata : ir_r[nt]`
(`ra_sel_n` applies the same DJNZ rule as the old `ra_sel`: rd instead of
rs). This is safe -- no forwarding is introduced or required -- because:

1. **Thread `nt`'s register file is never written at this same edge.** The
   sole RF write port writes `rf[{exe_t, ...}]`, and `exe_t == phase != nt`
   this cycle (NT==2). The only exceptions are `rst` and `treset[nt]`
   (which clear all of `rf`, respectively `nt`'s 8 registers); both also
   clear `ir_valid_r[nt]` at that same edge, so `decode_active` is false
   the next time `nt` reaches its slot and the captured (now stale)
   `x_a`/`x_b` are never consumed regardless of what they hold.
2. **`nt`'s most recent RF write is already visible.** That write -- `nt`'s
   own previous instruction's write-back, or a load's write-back slot --
   committed at an earlier edge (at the latest, the edge ending `nt`'s
   *previous* slot), so it is already reflected in `rf[]` by the time this
   edge's combinational read of `rf[{nt, ...}]` is evaluated.
3. **`nt`'s IR is stable and correct going into the capture.** Either (a)
   `ir_r[nt]` already holds a stalled/waiting instruction (`ir_valid_r[nt]`
   was set at an earlier edge and hasn't been cleared), unchanged since no
   write of `nt`'s registers can occur between then and `nt`'s next slot
   (per point 1); or (b) `fetch_pending_r[nt]` is set and the fetch's
   result is arriving on this exact edge, in which case `mem_rdata` *is*
   that instruction, because the arbiter grants at most one memory access
   per cycle and `ir_next`'s mux picks `mem_rdata` under exactly the same
   condition (`fetch_pending_r[nt]`) that `g_thread_state`'s per-thread
   block uses to latch `ir_r[nt] <= mem_rdata` -- so `x_ir` always ends up
   equal to what `ir_r[nt]` becomes. A host `pc_we[nt]` that discards a
   prefetched IR clears `ir_valid_r[nt]` (and `fetch_pending_r[nt]`) at the
   same edge, so a stale `x_ir` captured around a discarded prefetch is
   likewise never decoded.
4. **Holds for both memory models.** `tempo_mem`'s `IMPL="generic"` and
   `IMPL="ihp"` (the IHP SRAM macro) both present read data registered, one
   cycle after the granted access -- `mem_rdata` is always a same-cycle
   registered value from the requester's point of view, never a
   combinational pass-through, so point 3(b) holds regardless of which
   memory model is in use.

Like `phase`/`exe_t` (§5 above), `nt` and the slot-operand-capture block are
NT==2-specific; an NT>2 variant would need `nt` to mean "the thread whose
slot is `k` cycles from now" for whatever pipeline depth that version's
capture stage needs, generalizing the single-cycle-ahead capture used here.

## TFI trace (formal builds only)

`ifdef TEMPO_FORMAL` adds the `tfi_*` retirement channel used by
`formal/isa/` (see `formal/README.md`). It is observation only (registers and
outputs, no feedback), reports an instruction one cycle after its commit edge
(loads: their write-back slot, with the execute-slot operands and address kept
per thread until then), and is proven equivalent to the production core by
`formal/isa/equiv.ys`. `commit_dbg` remains the simulation-side commit strobe
used by the co-simulation trace.
