# Implementation notes — tempo_fifo, tempo_crc(_block), tempo_sys

> **Record.** Working notes begun on 2026-09-15 while this part was built, last changed on 2026-09-15 and kept as written. They are not a specification: [`ISA.md`](ISA.md), [`ARCH.md`](ARCH.md) and [`HOST.md`](HOST.md) are, and they are right where these notes differ.

Companion to the frozen `docs/spec/ISA.md` / `docs/spec/ARCH.md` / `docs/spec/HOST.md`
for the FIFO, CRC and system-unit blocks. Nothing in this file overrides those
documents; it records how ambiguities were resolved and one suspected spec
defect that could not be resolved locally.

## 1. Spec problem found and fixed at the project level: opcodes 0x40-0x56
   did not fit the 6-bit op field

**Update: resolved.** This was reported to `main`/`rtl-core`/`toolchain`
while implementing this change, and fixed at the spec level in
`docs/spec/CHANGELOG.md` v0.1.1: SER/CRC/SYS became three group opcodes
(`OP_SER=6'h1D`, `OP_CRC=6'h1E`, `OP_SYS=6'h1F`, all comfortably inside
the 6-bit field) with the instruction's `rt` field carried on the unit bus
as a new 3-bit `u_sub` signal selecting the specific operation within the
group (`` `SUB_CRCCFG ``..`` `SUB_CRCRD `` for CRC, `` `SUB_PUSH ``..
`` `SUB_RDSTAT `` for SYS; see `tempo_defs.vh`). `tempo_crc_block.v` and
`tempo_sys.v` were updated accordingly: every op decode is now
`u_op == OP_CRC/OP_SYS && u_sub == SUB_*`, both blocks gained a `u_sub`
input port, and an unrecognized `u_sub` value (5-7 for CRC, 7 for SYS) is
a harmless no-op (`u_done=1`, no state change), matching the resolution's
"undefined sub-opcode" rule. The original analysis below is kept for
context (and because it's what the fix addresses), followed by how the
fix was verified.

**Severity (as originally found): high, project-wide.** Below is the
analysis as reported to `main`, `rtl-core` and `toolchain` at the time.

`ISA.md` §2's encoding diagram gives the opcode field 6 bits, `ir[31:26]`
(also `` `IR_OP(ir) `` in `tempo_defs.vh`, and every `u_op` port in `ARCH.md`
is declared `[5:0]`). Six bits can only represent `0x00`-`0x3F` (0-63).

`ISA.md` §3's opcode table assigns values above that ceiling:
SER `0x40`-`0x46`, CRC `0x48`-`0x4C`, SYS `0x50`-`0x56` (max `0x56` = 86,
needs 7 bits). Only `tempo_tio`'s range (`0x34`-`0x3F`) actually fits, since
`0x3F` = 63 is the largest 6-bit value.

Confirmed empirically with Icarus Verilog: a `6'h48` literal (as used by
`` `OP_CRCCFG `` etc. in `tempo_defs.vh`) is truncated to `6'h08` per the
Verilog LRM's rule for over-wide sized literals (icarus emits
"Numeric constant truncated to 6 bits" and stores `0x08`). The same holds
for every SER/CRC/SYS opcode macro; the truncated values collide with real,
distinct opcodes already assigned in `0x00`-`0x3F` (e.g. `OP_CRCCFG`
(nominally `0x48`) truncates to `0x08` = `OP_SRA`; `OP_RDSTAT` (`0x56`)
truncates to `0x16` = `OP_SRAI`). Full collision table:

| High opcode | Truncated to | Collides with |
|---|---|---|
| `OP_SCFG` 0x40 | 0x00 | `OP_NOP` |
| `OP_CRCCFG` 0x48 | 0x08 | `OP_SRA` |
| `OP_CRCINIT` 0x49 | 0x09 | `OP_SLT` |
| `OP_CRCPOLY` 0x4A | 0x0A | `OP_SLTU` |
| `OP_CRCFEED` 0x4B | 0x0B | `OP_ROR` |
| `OP_CRCRD` 0x4C | 0x0C | `OP_BREV` |
| `OP_PUSH` 0x50 | 0x10 | `OP_ADDI` |
| `OP_POP` 0x51 | 0x11 | `OP_ANDI` |
| `OP_SIGSET` 0x52 | 0x12 | `OP_ORI` |
| `OP_SIGCLR` 0x53 | 0x13 | `OP_XORI` |
| `OP_WAITSIG` 0x54 | 0x14 | `OP_SLLI` |
| `OP_IRQ` 0x55 | 0x15 | `OP_SRLI` |
| `OP_RDSTAT` 0x56 | 0x16 | `OP_SRAI` |

This is not an RTL-only artifact: any instruction encoder that builds the
32-bit word as `(opcode << 26) | ...` and keeps only the low 32 bits will
produce the identical collision, because the opcode's `0x40` bit lands on
instruction bit 32 -- outside the word. So the collision is an ISA-level
defect, reproducible by hardware and by any correctly-following assembler
alike, not something a single block's RTL can paper over.

I checked whether the high opcodes could be renumbered into unused slots
within `0x00`-`0x3F` instead of widening anything: only ~7 slots are free
(`0x0F`, `0x1B`-`0x1F`, `0x2F`), but 19 individual opcodes needed homes (7
SER + 5 CRC + 7 SYS) -- renumbering each to its own top-level slot doesn't
fit. The fix that actually landed (v0.1.1) sidesteps that count entirely:
it doesn't need 19 free top-level slots, only 3 (`0x1D`/`0x1E`/`0x1F`, all
previously unused), because the 19 operations become sub-opcodes selected
by the instruction's existing `rt` field (already present in every
instruction word, now also exported on the unit bus as `u_sub[2:0]`)
rather than needing distinct top-level opcode values at all. That's a
smaller, more local change than widening the op field would have been --
no encoding-diagram bit-boundary changes, no `IR_OP`/`u_op` width changes
anywhere.

**Fix applied in this file set**: `tempo_crc_block.v` and `tempo_sys.v`
each gained a `u_sub` input port; every op decode became
`u_op == OP_CRC/OP_SYS && u_sub == SUB_*` (see `tempo_defs.vh` for the
`SUB_*` macros); an unrecognized `u_sub` (5-7 for CRC, 7 for SYS) is a
harmless `u_done=1` no-op. Verified: `test/unit/crc/test_crc.py`'s
`test_outside_crc_group_no_done` and `test_undefined_subop_is_harmless_nop`,
and the equivalent pair in `test/unit/sys/test_sys.py`, exercise both the
group-opcode gating and the undefined-sub-opcode behavior directly; every
other CRC/SYS test drives real instructions through the new `OP_CRC`/
`OP_SYS` + `u_sub` encoding exclusively (no test relies on the old,
now-removed `OP_CRCCFG`.."OP_RDSTAT` macros).

## 2. tempo_fifo

* Push and pop into a full FIFO: accepted (net level unchanged) only when
  `pop` is asserted the same cycle; push alone on a full FIFO is dropped.
  Pop from an empty FIFO is unconditionally dropped, even with a
  simultaneous push -- the newly-pushed word isn't visible at `qdata`
  (registered storage, combinational read of the *current* head) until the
  following cycle, so there is nothing for that cycle's pop to remove. This
  asymmetry is explicit in the FIFO's own brief ("push into a full FIFO
  with a simultaneous pop is allowed" vs. unconditional "pop on empty ...
  ignored") and is exactly what section 3 below relies on.
* `DEPTH` need not be a power of two: pointers wrap via explicit
  `== PTR_LAST` compares rather than relying on unsigned overflow.
* `PTRW` is floored at 1 bit so `DEPTH == 1` still elaborates (not
  exercised by this project's instantiations, which are all `DEPTH=4`, but
  free to get right).

## 3. tempo_sys: "room" for a push = FIFO's actual accept condition

The brief states two related but separately-worded rules:

1. For the core's blocking `PUSH`: "`u_done = !c2h_full`, push `u_a` on
   done", and separately, as an explicit priority rule: "when the host pops
   and a thread pushes in the same cycle: both happen."
2. For the host's push: "Host push on a full FIFO: rejected
   (`h_push_ok=0`) and `h_h2c_ovf` set", stated without an equivalent
   simultaneous-pop carve-out.

Read literally and independently, these two rules would make `h_push_ok`
disagree with what the FIFO instance actually does: `u_h2c_fifo` is pushed
with raw `h_push` and popped with `pop_now` (the core's `POP`/`POPNB`
completing against H2C this cycle); per §2, tempo_fifo unconditionally
accepts that push when `full & pop_now` (net level unchanged) -- the same
mechanism the explicit C2H priority rule calls out. If `h_push_ok` and
`h_h2c_ovf` were computed from the plain `!h_h2c_full` check only, they
would report "rejected / dropped" on a push the FIFO actually stored,
which would be an outright bug (a false overflow indication), not just a
style choice.

**Resolution**: both FIFO directions use the same "room" formula, matching
tempo_fifo's real accept condition:
* `c2h_room = !c2h_full | h_pop` (thread push into C2H, rescued by a
  same-cycle host pop) -- drives `push_now`, blocking `PUSH`'s `u_done`,
  and `PUSHNB`'s `TO` flag.
* `h2c_room = !h_h2c_full | pop_now` (host push into H2C, rescued by a
  same-cycle core pop) -- drives `h_push_ok` and `h_h2c_ovf`.

`POP`/`POPNB` (reading H2C) deliberately do **not** get a symmetric
"rescued by a simultaneous host push" term: per §2, a pop against an empty
FIFO is unconditionally ignored by tempo_fifo itself, so there is nothing
to rescue -- `pop_now = pop_attempt & !h2c_empty`, using this cycle's
(pre-update) empty status only, matches both the FIFO's own contract and
the brief's formulas for `POP`/`POPNB` as given.

## 4. Other small choices

* **`u_first`, `u_b`, `u_rs_zero` (sys) / `u_first`, `u_f`, `u_b` (crc
  block)**: kept as ports (uniform unit-bus contract, matching
  `tempo_top.v`'s instantiation) but genuinely unused by every op these
  blocks own -- none of PUSH/POP/SIGSET/SIGCLR/WAITSIG/IRQ/RDSTAT or
  CRCCFG/CRCINIT/CRCPOLY/CRCFEED/CRCRD re-attempt with first-cycle-only
  side effects, need `rt`, or need "rs==r0" detection. Verified against
  ISA §4.6's TO-writing op list (`WAITE`, `WAITP`, `PUSHNB`, `POPNB`,
  `SIN`) that blocking `PUSH`/`POP`, `SIGSET`/`SIGCLR`, `WAITSIG`/
  `WAITSIGC`, `IRQ` and `RDSTAT`/`RDSTATC` do **not** write `TO`
  (`u_flag_we=0`); only `PUSHNB`/`POPNB` do.
* **No `treset` input on either block**: per `ARCH.md` §5, a thread reset
  must clear "armed samples, watcher, timed-output FIFO" (all owned by
  `tempo_tio`) and explicitly leaves CRC state alone ("CRC unaffected").
  `tempo_sys`'s state (the shared C2H/H2C FIFOs, `sig_q`, `flags_q`) is not
  per-thread pending state either -- it is intentionally shared across both
  threads. This matches the exact port list given for both blocks (neither
  lists `treset`).
* **RDSTAT field `[21:20]` (timed-output FIFO level)**: read as the
  *requesting* thread's own `toq_level` slice (`toq_level[2*u_tid +: 2]`),
  matching every other per-thread field in the status word except bit 11,
  which ISA §4.10 explicitly calls out as the *other* thread's status.
* **CRCFEED bit ordering / clamping** implemented exactly per the brief:
  `n = u_imm[3:0]`, clamped `0->1`, `>8->8`; `refin=0` feeds MSB-first from
  bit `n-1`; `refin=1` feeds LSB-first from bit 0; `tempo_crc` always
  consumes `feed_bits[0]` first, so `tempo_crc_block` is the only place
  that knows about `refin`.
* **`tempo_crc`'s reset** (`width=32, refin=0, poly=0, value=0`, per ISA
  §4.8): `refin` itself is not stored in `tempo_crc` at all -- it only
  affects `feed_bits` ordering, entirely `tempo_crc_block`'s job (see
  `ARCH.md` §8's port list for `tempo_crc`, which has no `refin` port), so
  `tempo_crc_block` resets its per-thread `refin_q` registers to 0
  instead.
