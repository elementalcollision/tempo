# tempo_ser / tempo_ser_block implementation notes

> **Record.** Working notes begun on 2026-09-15 while this part was built, last changed on 2026-09-24 and kept as written. They are not a specification: [`ISA.md`](ISA.md), [`ARCH.md`](ARCH.md) and [`HOST.md`](HOST.md) are, and they are right where these notes differ.

Normative sources: `docs/spec/ISA.md` (v0.1.1), `docs/spec/ARCH.md`,
`src/tempo_defs.vh`. This file records the spec-fix already in flight when
this unit was implemented, every ambiguity resolution made while writing
`src/tempo_ser.v` / `src/tempo_ser_block.v`, the hardware bugs found and
fixed during cocotb bring-up (kept here rather than only in commit
history, since they reflect genuine spec/design subtleties future
readers should know about), and a couple of suspected spec issues. Do not
edit the spec files themselves.

## Spec revision picked up during this build

**v0.1.1 (encoding fix, mid-build).** The 6-bit opcode field cannot hold
0x40-0x46: `SCFG`/`SPER`/`SSTART`/`SOUT`/`SIN`/`SSTAT`/`SSTOP` were
regrouped under one group opcode `OP_SER = 6'h1D` with the instruction's
`rt` field (bits `[19:17]`) as a 3-bit sub-opcode, delivered on a new
`u_sub[2:0]` unit-bus input (`SUB_SCFG=0` .. `SUB_SSTOP=6`, `7` undefined).
This landed before `tempo_ser.v` itself was written (only the register
strobes — `cfg_we`/`per_we`/`start_we`/`stop`/`tx_we`/`rx_arm`/`rx_pop` —
cross the `tempo_ser` port boundary, and none of them encode an opcode
number), so **`tempo_ser.v` required no changes**; only
`tempo_ser_block.v`'s decode uses `OP_SER`/`SUB_S*` from the very start.
`u_sub == 3'd7` (undefined) and any `u_op != OP_SER` both fall through to
`u_done` behaving as if the op completed with no side effect (matches
"undefined sub-opcodes execute as NOP").

## Ambiguity resolutions

**S1. `linecode` (NRZI/Manchester/Manchester-inverted) only applies in
pure timeline mode (`clk_src=0`, `clk_gen=0`).** ARCH.md sec 4.7's
transmit paragraph is written as two disjoint clauses: "Transmit
(timeline): ... (NRZ) ... (NRZI) ... (Manchester) ..." vs "Transmit
(clocked / master): SPI semantics per cpol/cpha" — the second clause
never mentions line coding at all. Manchester in particular is a
self-clocking scheme specifically meant to substitute for an explicit
clock signal; it has no natural meaning once a real clock (external or
generated) already exists. Resolved: `effective_manchester` and
`effective_nrzi` are both additionally gated by `pure_timeline`, so a
clocked or master-mode session always behaves as plain NRZ (one level
per bit, no toggle-on-0 and no half-bit phase) regardless of the
configured `linecode` value. Same reasoning extends to Manchester RX's
quarter/three-quarter sampling (ISA.md sec 4.7): it is described purely
in terms of `T_k`, i.e. timeline mode; clocked/master RX always samples
once per bit at the appropriate cpha edge instead.

**S2. `wdata` is shared across `cfg_we`/`per_we`/`start_we`/`tx_we`.**
ARCH.md's `tempo_ser` port list gives one common `wdata` bus for the
register-write strobes but a separate `tx_we`/`tx_nbits` pair with no
data port of its own for the TX word. Because at most one strobe is ever
asserted in a given cycle (`tempo_ser_block` decodes one sub-opcode at a
time per unit), `tx_we` safely reuses `wdata` (fed `u_a`, exactly SOUT's
`rs` operand) instead of adding a dedicated port.

**S3. `tx_nbits`/`rx_nbits` ports carry `nbits-1`, not `nbits`.** ISA.md
describes the operand as "nbits (`imm[4:0]+1`)" (range 1..32), but the
port is 5 bits wide (ARCH.md), which cannot represent 32. Resolved by
having the ports carry the raw `imm[4:0]` value un-incremented
(`tempo_ser_block` passes `u_imm[4:0]` straight through) and treating
every internal `*_nbits_q` register as an nbits-1 quantity throughout
(bit counters run 0..nbits-1 inclusive, status fields are computed as
`nbits_m1 - pos + 1`). The deliverable's own internal register list
("TX holding register `{data[31:0], nbits[4:0], valid}`") independently
uses a 5-bit `nbits` field, confirming this is the intended encoding, not
an omission.

**S4 / S12. `SSTOP` clears cfg's enable bits (`tx_en`/`rx_en`/`clk_gen`)
rather than the whole `cfg` register, and `out_lvl_q`/`clk_lvl_q` are
re-idled at `SSTART` as well as at `SSTOP`.** Two related tensions in
ARCH.md sec 7's pin-override paragraph: "when `tx_en`, include `out_pin`
... with the current level (**idle when not running**)" implies the pin
is claimed (and shown at `idle_lvl`) as soon as `tx_en` is configured,
even before `SSTART`; but the "stop:" bullet separately requires SSTOP to
clear `ovr_mask` outright. Since no opcode ever reads `cfg` back, the two
are reconciled with no observable ambiguity: `SSTOP` clears just the
three enable bits (`tx_en`, `rx_en`, `clk_gen`) of `cfg_q`, which
combinationally drops every `ovr_mask`/`ovr_val` contribution from this
unit ("release its pins to POUT") without needing extra state, while
leaving pin-index/mode fields untouched (a subsequent `SCFG` or a bare
`SSTART` naturally reclaims them). Separately, `ovr_val`'s formula itself
is `running_q ? out_lvl_q : idle_lvl` (`clk_shown` mirrors this with
`cpol`) so that the "idle when not running" pin claim is correct for the
window between `SCFG` and the first-ever `SSTART` — but `out_lvl_q`
itself only gets pulled to `idle_lvl` by an explicit write (at `SSTOP` or
at each real TX event), so a **second** write is needed at `SSTART`
too, otherwise the window between `SSTART` and the very first boundary
event would show a stale leftover value (power-on 0, or whatever was left
over from a previous stop/session) instead of `idle_lvl`/`cpol` — visible
as a spurious glitch whenever that stale value differs from the
configured idle level (caught by `test_h_master_tx_cpha1`, where
`cpol=1` made the discrepancy visible; it was invisible whenever the
stale value coincidentally equaled 0, e.g. `cpol=0` or `idle=0`, which is
why several earlier tests passed before this fix and did not regress
after it).

**S5. `rx_arm` is strobed unconditionally by `tempo_ser_block` on `SIN`'s
first attempt; `tempo_ser` makes it idempotent internally.** ARCH.md
describes the composite behaviour as "on `u_first`, if the receiver is
not armed, arm" — but no "armed" status is exposed on `tempo_ser`'s port
list for the block to test. Resolved by treating this as a description
of the overall effect, achieved by `tempo_ser_block` asserting `rx_arm`
on every SIN's `u_first` unconditionally (`rx_arm_0/1 = u_first && is_sin
&& sel`), while `tempo_ser` itself guards the actual latch with `if
(rx_arm && !rx_armed_q)`, so a later SIN to an already-armed unit is a
correct no-op. No port-list addition needed.

**S6. Bit selection (msb_first/lsb_first) is an indexed mux, not a
physical shift register.** Both `tx_data_q`/`hold_data_q` (TX) and
`rx_shreg_q` (RX) hold the word's bits at fixed positions for its whole
lifetime; a position counter (`tx_pos_q`/`rx_pos_q`) selects which bit to
read/write each event via a computed index (`msb_first ? nbits_m1-pos :
pos`), rather than physically shifting the register every cycle. This
keeps lsb_first and msb_first symmetric (one subtract either way) and
avoids a separate barrel-shift-on-load step; cost is one 32:1 read mux
(TX) / one 32:1 write mux (RX), the same order of area as the "pin
selection is a 24:1 mux" already budgeted for in the task brief. The
registers are still named `*_shreg`/`*_data` per the requested register
list; "shift register" describes the architectural role, not the literal
implementation.

**S7. NRZI's initial level (before any bit has ever been sent) is
`idle_lvl`, not a separately-specified reset state.** Neither document
says what NRZI "holds" relative to before the first real bit. `out_lvl_q`
carries this by construction: it is `idle_lvl` from `SSTART` onward until
the first real TX event, so the very first NRZI decision (toggle-or-hold
on bit 0) is made relative to `idle_lvl` — a reasonable default (an idle
line at a known level) absent a stated alternative.

**S8. Master-mode clock gating includes RX-only sessions.** ARCH.md's
master-mode paragraph phrases the "only while a word is in flight" clock
condition in TX terms ("holding register empties and no word is in
flight"). Taken completely literally, a master session with `tx_en=0,
rx_en=1` would never generate a single clock edge (nothing is ever "in
flight"), making RX-only master mode permanently non-functional.
Resolved: `clk_active = tx_en ? ((tx_active_q && !go_idle) || load_fire)
: (rx_en && rx_armed_q)` (`tempo_ser.v:238`) — `tx_en` selects the gate. A
unit with `tx_en` set runs the clock for a word in flight, through the
clock cycle in which its last bit is sampled (cpha 0: the trailing edge
after that sample; cpha 1: the sampling trailing edge itself), and not for
an armed receiver with no word; one with `tx_en` clear (RX-only) runs it
while `rx_en` is set and the receiver is armed, whatever the transmitter
does, so a word sent with `tx_en` clear goes out with no clock (unless an
`rx_en` receiver is armed). `clk_active` is read only on leading pulses:
`clk_cell_active_q` latches it there (`tempo_ser.v:312`) and gates the
trailing edge that follows. (The OR of the two conditions first written
here, `(tx_en && (tx_active_q || load_fire)) || (rx_en &&
rx_armed_q)`, was the original RTL; 3080f82 made it this mux.
VERIFICATION.md section 8, entries 19 and 21.) Exercised directly by
`test_h_master_rx_cpha0`/`cpha1` (`tx_en=0`).

**S9. Same-unit pin-overlap priority (`out_pin == out_pin+1 == clk_pin`
misconfiguration) is `out_pin` > `out_pin+1` (diff) > `clk_pin`.** Not
addressed by either document (a single unit configured so its own pins
collide is a software error, not a real use case). The generate block's
`hit_out ? ... : hit_out2 ? ... : hit_clk ? ... : 0` priority chain is an
arbitrary but deterministic tie-break, called out here rather than left
implicit.

**S10. No `treset` input on `tempo_ser`/`tempo_ser_block`.** ARCH.md sec 5's
general unit contract says a thread reset must clear "per-thread pending
state" in every unit, and the task's own literal port list for
`tempo_ser_block` (matching what `tempo_top.v` actually instantiates)
does not include `treset` at all. Serializers are indexed by unit (`u_f`),
not by thread — any thread can `SOUT`/`SIN` to either unit, and the
in-flight word/armed-receiver state belongs to the unit, not to whichever
thread last touched it — so there is no "per-thread" state here to clear;
a thread reset does not interrupt an in-flight serializer transfer
(consistent with a real UART/SPI peripheral, where stopping a transfer is
`SSTOP`'s job, not a CPU reset's).

## Hardware bugs found and fixed during cocotb bring-up

These are noted because each reflects a real timing subtlety in a
period-accumulator design, not just a typo; a future modification to the
timeline logic should re-read this list.

**S11. `t_half_q`/`t_q1_q`/`t_q3_q` must be registers latched once per
bit cell, not wires computed live from `t_next_q`, and must be compared
with equality, not `signed(time_q - target) >= 0`.** Two compounding
bugs, both from the same root cause: `t_next_q` advances to the *next*
boundary at the very same edge a `bnd_ev` fires, so a plain combinational
`t_next_q + half_off` is only correct *before* that edge — the moment the
edge passes, it silently starts describing the *next* cell's half-point
instead of the current cell's. Fix 1: `t_half_q`/`t_q1_q`/`t_q3_q` are
latched at `SSTART` (from `wdata`, i.e. `t0`) and again at each `bnd_ev`
(from `t_next_q`'s pre-edge value, computed in the same always-block
statement that also advances `t_next_q` itself), so they always describe
the cell that just started. Fix 2: even with fix 1, comparing them with
the usual `signed(time_q-target)>=0` "reached" test produces a pulse that
stays high for the whole rest of the cell (`period-offset` cycles), not
one cycle, because — unlike `t_next_q`, which re-latches itself forward
every single time it is reached, making its own comparison naturally
self-correcting — these targets are static all cell long. Left as `>=`,
this caused a receiver to sample/commit several times per bit cell
instead of once (RX Manchester decode was consuming a full 8-bit word
after ~35 cycles instead of ~256, with garbage contents) and a master's
generated trailing edge to keep re-asserting `cpol` every cycle after
(harmless there only because it kept re-writing the *same* value each
time). Fixed by comparing with exact equality (`time_q == target`)
instead: since `time_q` advances by exactly 1 every cycle and the targets
are always freshly computed just ahead of an already-reached boundary,
equality is both correct and immune to the staleness case (a stale target
sits strictly *behind* the new `time_q`, never equal to it), with no
extra "already fired" latch needed.

**S8 (continued) / TX position counter off-by-one after `load_fire`.**
The very first bit of a freshly loaded word is emitted through a bypass
mux (`load_bit = hold_data_q[load_idx]`) rather than through the normal
`tx_data_q[tx_pos_q]` path, since the load and the first bit's emission
happen in the same cycle. The position counter must therefore already
point at the *second* bit (`tx_pos_q <= 5'd1`) coming out of that cycle,
not `5'd0` — initializing it to 0 made the second `tx_event` re-read bit
0 a second time and pushed every subsequent bit (and the word's overall
length) out by one boundary. A 1-bit word (`hold_nbits_q == 0`) is a
special case of the same fix: its only bit is already fully sent by the
bypass, so `tx_active_q` must go straight back to `0` instead of staying
"in flight" waiting for a second, nonexistent bit.

**Manchester's mid-bit phase needs its own latch
(`tx_last_bit_q`/`tx_last_active_q`), not a re-read of `tx_pos_q`.** The
half-event (mid-bit) output was originally computed the same way as the
boundary output, from the live `tx_data_q[cont_idx]`/`tx_active_q` — but
`tx_pos_q` has *already advanced* to the next bit's position by the time
the half-event for the *current* bit arrives (it moves at the boundary,
which precedes the half-event within the same cell). Fixed by latching
the bit value and activity flag actually used at each boundary event and
having the half-event read the latch instead of live state.

**`out_lvl_q` must also update on `load_fire` alone, not only on
`tx_event`.** In a clocked-like mode with `cpha=0`, `load_gate` is
unconditionally 1 (ARCH.md's "drive the first bit as soon as a word is
loaded"), so `load_fire` can be true on a cycle with no edge at all
(`tx_event`, which is edge-gated, false). The TX position/holding state
correctly advances regardless (it is gated on `load_fire` directly), but
the output-level register was only ever written `if (tx_event)`, so bit 0
would update the internal state yet never actually reach `out_lvl_q`
until the *second* edge. Fixed by gating that branch on `tx_event ||
load_fire`; harmless for the two `pure_timeline`-only branches
(`effective_nrzi`/`effective_manchester`) since there `load_gate ==
tx_event` always, so the added condition never changes their behaviour.

**Master-mode generated clock must complete a cycle it already started.**
The clock's leading edge is gated on the live `clk_active` (word in
flight *right now*); with the trailing edge gated the same way, the very
last bit's trailing edge would be suppressed (its leading edge fires
while `tx_active_q` is still 1, but by the trailing edge — half a period
later — the word has already finished and cleared it), leaving the
generated clock parked at `~cpol` forever instead of returning to
`cpol`. Fixed with `clk_cell_active_q`, latched from `clk_active` at each
leading edge and used (instead of the live signal) to gate the matching
trailing edge, so a cycle that started always finishes.

## cocotb test-infrastructure lessons (test/unit/ser/)

Not RTL bugs, but real correctness traps in the test helpers themselves,
worth recording since they cost real debugging time and the pattern will
recur in any future test added here:

**S13. A registered signal's `.value` is not reliably fresh in the
Normal phase immediately after `RisingEdge`, even one edge past its own
commit.** `unit_op()` (`test/unit/tempo_bus.py`) sassigns the *outputs*
`u_done`/`u_rd` at `ReadOnly()` (safe: combinational, settled) but
*returns* right after the following `RisingEdge`, in Normal phase. Reading
a different, registered signal (e.g. `ovr_val`, which depends on
`out_lvl_q`) immediately after an op wrapper returns can observe the
pre-edge value on Icarus, because the NBA-update region for that edge is
not guaranteed fully applied when the Normal-phase VPI callback resumes.
Confirmed by direct experiment (`u_ser1.running_q` read stale as `1`
immediately post-`SSTOP`, correct as `0` one `ReadOnly()` later). Fixed by
routing every such read through `read_bit()`/`read_word()`
(`ser_util.py`), which always do `await ReadOnly()` before reading and
`await wait_cycles(dut, 1)` after (stepping back out of the read-only
phase, since cocotb forbids writing there) before returning. `Monitor`
and `wait_until_time` already followed this discipline from the start.
A same-cycle read of *two* signals that are both combinationally derived
from the same possibly-stale register (e.g. comparing `ovr_val[out_pin]`
against `ovr_val[out_pin+1]` for the `diff` complement check) is exempt:
both sides lag identically, so the relational invariant being checked
stays true regardless.

## Suspected spec problems (informational, not acted on beyond the above)

* ISA.md's SCFG table and ARCH.md's port list give `tx_nbits`/`rx_nbits`
  as plain 5-bit quantities without ever stating the nbits-1 encoding
  outright (see S3) — a reader implementing from ARCH.md's prose alone
  ("nbits (`imm[4:0]+1`)") would reasonably expect a 6-bit port. Worth an
  explicit sentence in a future spec revision.
* The "idle when not running" / "SSTOP clears ovr_mask" pin-override text
  (S4) is written as if these were two independent, always-consistent
  facts; they only reconcile because `cfg` happens to be write-only. A
  future serializer variant that added a config-readback opcode would
  need to pick one of "SSTOP zeroes the enable bits" or "SSTOP leaves cfg
  alone and adds separate 'released' state" explicitly.
* ARCH.md's master-mode clock-gating condition ("only while a word is in
  flight") is stated purely in TX terms and does not mention RX at all
  (S8); an RX-only master configuration is a legitimate reading of the
  SCFG bit layout (nothing forbids `tx_en=0, rx_en=1, clk_gen=1`) but the
  prose gives no guidance for it.
