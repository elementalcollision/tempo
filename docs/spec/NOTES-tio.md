# tempo_tio implementation notes

> **Record.** Working notes begun on 2026-09-15 while this part was built, last changed on 2026-10-26 and kept as written. They are not a specification: [`ISA.md`](ISA.md), [`ARCH.md`](ARCH.md) and [`HOST.md`](HOST.md) are, and they are right where these notes differ.

Normative sources: `docs/spec/ISA.md` (v0.1.2), `docs/spec/ARCH.md`. This
file records ambiguity resolutions, one deliberate port-list addition, a
toolchain gotcha worth knowing about, and spec observations found while
implementing `src/tempo_tio.v` and its cocotb tests in
`test/unit/tio/`. Do not edit the two spec files themselves.

## Spec revisions during this build

* **v0.1.1** (encoding fix): `SER`/`CRC`/`SYS` opcodes 0x40-0x56 do not fit
  the 6-bit opcode field and were regrouped to `SER`=0x1D, `CRC`=0x1E,
  `SYS`=0x1F with a `u_sub[2:0]` sub-opcode (the `rt` field). Verified
  directly against `ISA.md`/`ARCH.md`/`tempo_defs.vh`/`CHANGELOG.md`
  before proceeding. tempo_tio's own opcodes (0x34-0x3F, `OP_INP`..
  `OP_WAITP`) are unchanged, tempo_tio never referenced any `SER`/`CRC`/
  `SYS` macro, and ARCH.md section 6's port list for tempo_tio does not
  include `u_sub` (tempo_top does not connect it here) -- no RTL change
  was needed.
* **v0.1.2** (OUTPB/OUTTB broadcast): `OUTP`/`OUTT` with `f=1` now select
  a broadcast variant (`OUTPB`/`OUTTB`): the value written is
  `{16{rs[0]}}` (bit 0 of `rs` copied to every masked pin) instead of
  `rs[15:0]` at the mask positions. Implemented as `outp_val = u_f ?
  {16{u_a[0]}} : u_a[15:0]`, used for both the immediate (`imm_val`) and
  timed-push (`toq_push_val`) value paths. Timing, FIFO, LATE and done
  semantics are byte-for-byte identical to `OUTP`/`OUTT`; only the value
  computation changed. Covered by `test_pins.test_outpb_broadcast` and
  `test_outt.test_outtb_broadcast_exactness`.

## Ambiguity resolutions

**S1. `rs`/`rt` field mapping for `OUTT`/`SETPT`/`CLRPT`.** ISA.md names
the timed operand `rt` in the mnemonic (`OUTT rs, rt, mask16`, `SETPT rt,
mask16`) but never states outright which encoded field (`rs` vs `rt`,
i.e. core ports `u_a` vs `u_b`) each argument occupies. Resolved by
taking the mnemonic argument name as authoritative for which encoded
field it lives in (the natural reading, and the only one consistent
across `OUTT`, `SETPT`, `CLRPT`, `WAITT`, `INT`, `WAITE`, `WAITP`, all of
which name their register operands after literal field names): **value
= `rs` = `u_a`, time = `rt` = `u_b`**. `tools/tempo/asm.py` was not available
to cross-check against when this note was written; `tools/tempo/isa.py`
(`af65a33`, 2026-09-15) defines `OUTT` with the same mapping (`rs` the value,
`rt` the time).

**S2. `uio_out_q` port.** Added beyond ARCH.md section 6's literal port
list, per the task brief: `output wire [7:0] uio_out_q = od_q ? 0 :
pin_drive[7:0]`. ARCH.md gives the formula (`uio_out[i] = od[i] ? 0 :
pin_drive[i]`) but the literal `tempo_tio` port list doesn't expose it,
presumably leaving `tempo_top` to compute it from `pcfg_q`/`pin_drive`
itself; exposing it directly here is harmless (same combinational
formula, computed once) and matches the explicit instruction.

**S3. FIFO "full" vs. a same-cycle fire.** When a thread's timed-output
FIFO is at `TOQ_DEPTH` and its head is firing *this same cycle* (freeing
a slot at the upcoming edge), a `OUTT`/`SETPT`/`CLRPT` push attempted
that same cycle is still treated as blocked (`full` is evaluated purely
from the registered, start-of-cycle count). The push succeeds the
following cycle instead. This is the simpler and more conservative of
two plausible readings and avoids a combinational fast-path between
"is the head firing" and "is there room to push".

**S4. LATE "on push".** `late[tid]` is set when an entry is *actually
enqueued* (`toq_push_accept`) with an already-due time, not merely
attempted while the FIFO is full. A blocked attempt (see S3) carries no
side effects at all, lateness included, until it is actually accepted.

**S5. Watcher pin index range.** `pin[4:0]` is 5 bits (0-31) but `PINS`
is only 24 bits. Indices 24-31 are tied to a defined constant 0 (via
zero-extending `pins_q`/`pins_prev` to 32 bits before the dynamic bit
index), rather than left as an out-of-range part-select. Practical effect:
cond=low reads constant-true, cond=high/rising/falling never trigger, for
an out-of-range pin. Software is expected to only use 0-23; this is a
hardening choice for out-of-spec configuration, not a functional path.

**S6. LATE set-vs-clear priority.** If a new late-triggering push/arm and
a `late_clr` pulse land on the same cycle (only reachable by deliberately
racing `RDSTATC` against a fresh `OUTT`/`INT`), the new LATE=1 wins over
the same-cycle clear. Chosen so a genuinely new late condition is never
silently swallowed by a coincidentally-simultaneous clear. Not separately
unit-tested (the window is a single cycle and not otherwise reachable
from the tested protocol); implemented via explicit priority in the
sequential block (reset > new-late-set > `late_clr` > hold).

**S7. Overrun independent of consumption.** Watcher `pending` (cleared by
`WATCH`/`WAITP`-arm or by `WAITE`/`WAITP` consuming it) and `overrun`
(cleared only by `WATCH`/`WAITP`-arm, sticky otherwise) are updated by two
independent always-block branches rather than one combined priority
chain. This means a second edge arriving in the exact cycle a
`WAITE`/`WAITP` consumes the first one still correctly sets `overrun`
(tested in `test_watch.test_watch_overrun_on_second_edge_before_consumption`)
instead of being masked by the consumption. `WAITE`/`WAITP` consumption
never clears `overrun` -- only a fresh arm does (ISA 4.6 says `WATCH`
"clears pending and overrun"; it says nothing of the sort for `WAITE`).

**S8. Same-cycle WATCH/WAITP arm vs. a coincident event.** An edge/level
condition that holds in the exact cycle a `WATCH` or `WAITP` (`u_first`)
arms is not captured: the config write (`en`/`pin`/`cond`) takes effect
via the clock edge, so the autonomous condition-check that same cycle
still reads the *old* config. Documented per the task brief; this is also
exactly why `WATCH`'s explicit `pending`/`overrun`-clear on arm takes
priority over the autonomous branch in the same cycle (S7's two
branches), rather than relying solely on the old-config read.

**S9. `PINCFG`/`POUT`/`DIR`/`OD` are shared, not per-thread.** ISA 1.4
describes a single `POUT`, `DIR`, `OD` driving the physical pins for both
threads. Only global `rst` clears them; `treset[tid]` does not (ISA/ARCH
only ever say `treset` clears a thread's FIFO/sample/watcher/late).
Tested in `test_misc.test_treset_does_not_clear_shared_pout_dir_od`.

**S10. Immediate-vs-timed and cross-thread precedence, generalized.**
ISA 4.5 states the NT=2-specific case ("thread 1's bits win") and that an
immediate write loses to a same-cycle timed firing. Implemented as a
single ordered chain per cycle: immediate write, then thread 0's fire (if
any), then thread 1's fire (if any), each applied to the *previous*
stage's result -- so a later stage always wins on overlapping mask bits.
Expressed via a generate-built `pout_stage[0..NT]` array so it
generalizes to "thread `NT-1` wins" for any `NT`, though only `NT=2` is
ever instantiated.

**S11. `u_tid` is a literal 1-bit port.** ARCH.md section 6's port list
declares `u_tid` as a plain 1-bit `wire`, not `[$clog2(NT)-1:0]` (unlike
`tempo_core`'s own `u_tid`, whose doc comment explicitly notes the width
depends on `NT`). Implemented exactly as given; this means the module as
specified only truly supports `NT<=2` without a port-list change of its
own, which matches this project's fixed `NT=2` but is worth flagging as
inherited from the given interface, not introduced here.

**S12. `reached()` takes `time_q` as an explicit argument.** Not an ISA
ambiguity but a toolchain-compatibility finding worth recording: a
Verilog function that reads outer-scope state (here, the free-running
`time_q`) without that state also appearing in its argument list is
legal per the LRM, but Icarus Verilog's dependency tracking for a
continuous assignment that calls such a function did not treat the
assignment as sensitive to that outer-scope signal in this project's
toolchain version -- wires such as the FIFO's `toq_fire` never
re-evaluated as `time_q` advanced. Fixed by adding `time_q` as an
explicit first argument at every call site (`reached(time_q, t)`), which
makes every dependency a literal token in the calling expression and is
sensitivity-safe on any tool. Verilator (lint) and Yosys (synthesis) were
unaffected either way; this was only visible under cocotb+Icarus
simulation, and is exactly the kind of thing `test/unit/tio`'s exactness
tests exist to catch.

## Suspected spec observations (not blocking)

* `toq_level` is a fixed 2 bits/thread in ARCH.md's literal port list
  regardless of the `TOQ_DEPTH` parameter; it can exactly represent fill
  levels 0-3. This matches the specified default (`TOQ_DEPTH=2`, levels
  0-2) exactly, but the port would need widening if `TOQ_DEPTH` were ever
  raised above 3.
* ISA.md's worked example in section 5 was updated for v0.1.2 to
  pre-shift the UART frame into the pin position (`slli r4, r4, 11`)
  because `OUTT`'s value bits must sit at the same positions as the mask;
  this is existing, correct behavior, just calling it out since it reads
  as a substantial diff from the original v0.1 example.
