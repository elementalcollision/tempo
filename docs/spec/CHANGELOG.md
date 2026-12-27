# Spec changelog

## v0.1 — 2026-09-15
Initial frozen architecture: 2-thread barrel core, 8 GPRs, 1024x32 unified
SRAM, 24-bit pin space, timed output FIFOs, timed sample, watchers, two
serializers, per-thread CRC, SPI host port with CSRs and FIFOs.

## v0.1.1 — 2026-09-15 (encoding fix)
The 6-bit opcode field cannot hold 0x40–0x56 (found by the sys-block
implementer). Serializer, CRC and system operations now use three group
opcodes — 0x1D `SER`, 0x1E `CRC`, 0x1F `SYS` — with the `rt` field as the
sub-opcode (`u_sub[2:0]` on the unit bus). Instruction layout, all other
opcodes, the `f` bit and assembly syntax are unchanged. Unit ops without a
destination encode `rd = 0`; the core writes `u_rd` to `rd` for every unit op.

## v0.1.2 — 2026-09-15
* `OUTP`/`OUTT` with f = 1 (`OUTPB`/`OUTTB`): broadcast bit 0 of `rs` to every
  masked pin. The §5 UART example now pre-shifts the frame to the pin position.
* `POP` host command clarified: command, dummy byte, level byte, then words.

## v0.1.3 — 2026-09-25 (clarifications; hardware unchanged)
Behaviour the RTL always had, found by the lane-parallel co-simulation and
its reviews (VERIFICATION.md section 8, entries 15-26) and now written down;
`tools/tempo/iss.py` and its ports changed to match, the RTL did not.
* §1.4: the `PINS` synchronizers and the edge-detect register run from
  reset; starting threads or restarting `TIME` does not reset them (17).
* §2: `f` = 1 on a mnemonic defined with `f` = 0 only is ignored and the
  op runs (the CRC ops ignore `f` too); a unit op without a destination
  writes the unit's read data to `rd` (0, or the CRC value from before the
  op). Software still encodes both fields as 0 (25, 26).
* §3, §4.8: `CRCPOLY` is aligned at the width in force when it runs (set the
  width first); `CRCFEED` clamps `n` to 1..8 (25).
* §4.7: a `SIN`'s pop takes effect from the next cycle (15); bit k of a
  word is at `msb_first ? nbits-1-k : k`, with the `msb_first` in force at
  that bit, on receive and transmit, and the receive register is cleared
  only by the arming `SIN` (16); in clocked modes the transmit position is
  5 bits, so `tx_bits_left` reads 32, 31, ... after the last drive edge of a
  32-bit word (18); `tx_en` gates the pins and selects a master's clock
  gate, the transmitter runs either way (19, 21); one word register serves
  timeline and clocked modes, with the mode-switch corners stated, and
  `SSTART`/`SSTOP` reset the last transmitted bit (20); the previous clock
  level is recorded every cycle (22); `out_pin` 16-31 is reserved (23); the
  configuration resets to 0: LSB first, NRZ timeline, `tx_en` and `rx_en`
  clear, pins 0 (24).

## v0.1.4 — 2026-10-15 (clarification; hardware unchanged)
* §4.6: `SIN` does not write `TO`; the flag keeps its previous value. The
  text listed `SIN` (0 always) among the `TO` writers, but the RTL never
  did (`tempo_ser_block.v`: `u_flag_we = 0`) and neither does the ISS
  (`iss.py` `h_sin`). No firmware in `fw/examples` relied on the old text.
  Found by the SPI-target design review.

## v0.1.5 — 2026-11-11 (clarification; hardware unchanged)
* §1.2, §1.5, §4.5: the text said `LATE` is set when "a timed op was issued
  after its deadline" and that scheduling a time in the past is late. The RTL
  sets it for two things only: a timed output (`OUTT`, `SETPT`, `CLRPT`) pushed,
  and an `INT` armed, with a time that `TIME` has already reached in that cycle
  (`tempo_tio.v`: `toq_late_set`, `int_late_set`, the only terms of `late_r`).
  "Reached" is the 1.5 comparison, so a time equal to `TIME` in the push cycle
  is late and one cycle later is not; both change the pad in the same cycle
  (the push cycle + 2). `LATE` is judged in that cycle alone: an entry that
  becomes overdue while it waits behind the head is not flagged. `WAITT` and
  `SSTART` never set `LATE`: a `WAITT` with a time already reached completes
  in its first attempt, and an `SSTART` whose `t0` is behind `TIME` processes
  its bit boundaries one per cycle until the timeline catches up (a burst;
  `tempo_ser.v`: `bnd_ev` is a `>=` compare and `t_next_q` advances one period
  per boundary). Measured on the RTL and the ISS, which agree on every case
  (`tools/tempo/tests/errata_v015.py`, `test/system/test_errata_v015.py`;
  directed unit tests `test/unit/tio/test_late.py`,
  `test/unit/ser/test_late_start.py`).
* §1.4, §4.7: the text said a serializer's levels reach `PINS` three cycles
  after the event. That holds on pins 0..7 while the pin is driven. On pins
  8..15 `PINS` is `POUT` (`tempo_tio.v`: `pins_q = {ui_sync1, pout_r[15:8],
  uio_sync1}`) while the pad carries the serializer's level
  (`pin_drive = (pout_r & ~ser_ovr_mask) | (ser_ovr_val & ser_ovr_mask)`), so
  `INP`, `INT`, the watcher and a receiver on such a pin do not see it. Measured:
  a transmitter on pin 10 is invisible to a watcher (times out), to `INT` and to
  a receiver on pin 10 (reads 0); on pin 2 the pad changes one cycle after the
  event and the watcher stamps it at event + 3 (`test/unit/tio/test_serpins.py`).
* §1.5, §4.5: one corner of "late". A time exactly 2^31 - 1 cycles behind the
  push cycle `T` sets `LATE` but is not fired in `T+1`: `LATE` is judged in `T`
  with `reached(time_q, t)`, the entry is fired with the same `reached()`
  (`tempo_tio.v`: `toq_late_set`, `toq_fire`), and in `T+1` the time is exactly
  2^31 behind, a negative signed difference. The entry stays queued until
  `TIME` comes round to it, 2^31 + 1 cycles after `T` (an `INT` armed with such a
  time is not captured in `T+1` either; 2^31 - 2 behind and nearer behave as
  before). The text said every late write fires in `T+1`. Measured on the RTL
  with `TIME` forced near the stamp (`test/unit/tio/test_late.py`) and, with the
  same values, on the RTL and the ISS (case `far`).
* §4.4, §4.5, the opcode table and the §5 example: the pad shows a timed write
  from the cycle after it fires, and an immediate write from the cycle after its
  execute cycle (case `imm`, RTL and ISS). "Applied at `TIME == rt`" in the
  table and the example, and "the pad changes at the next clock edge" in 4.4,
  could be read the other way; they now say so.
* §4.5: `INT` costs exactly 2 slots only when its time is at most one cycle after
  the arming cycle; otherwise it completes in the first execute cycle after the
  capture (capture + 1 or + 2). The rule was already in the text; the cost line
  now states it. Pinned by the `int` case.
* §4.6, `PROGRAMMING.md` §9: a watcher holds one pending event, so a second edge
  while one is pending is lost (`overrun`), and an edge between a `WAITP` and its
  re-arm is not seen. Measured on the RTL and the ISS (cases `two_*`): `WATCH` +
  two `WAITE` catch both edges from 3 cycles apart (2 for one slot phase), two
  `WAITP` from 5 (4 for one slot phase). The text said edges are never missed.
* §4.7: the period floor of 2.0 is not enforced. A transmitter at 1.0, 1.5 and
  1.8984 follows the `T_k` rule, a period of 0.5 gives the waveform of 1.0 (one
  boundary per cycle at most), and an aligned receiver reads the word at those
  periods; the RTL and the ISS agree on every case (cases `tx_*`, `rx_*`;
  `test/unit/ser/test_below_floor.py`). Not an ISS-vs-RTL finding.
* `PROGRAMMING.md` §9 and `test/system/test_firmware.py` (comment only): the
  trigger example's pad-to-pad delay is `K + 3` clock edges for a write
  scheduled `K` cycles after the watcher's timestamp (2 for the synchroniser, 1
  for the pad moment of a timed write), counted from the cycle in which the
  input pad changes to the one in which the output pad changes; the test
  asserts `K + 2` because the test bench's `PinBus` labels an input edge one
  cycle after the cycle it is applied in (case `pad_*`, which applies the edge by
  `TIME` on both sides, gives `K + 3`).
* The title line of `ISA.md` read "v0.1 (frozen 2026-09-15)" while this file
  went on to v0.1.4; it now reads "v0.1.5 (instruction set frozen 2026-09-15;
  text clarified to 2026-11-11, hardware unchanged)".
* `tools/tempo/iss.py` already matched the RTL on all of this and did not
  change; no new ISS-vs-RTL finding (VERIFICATION.md section 8 is unchanged).
  No firmware in `fw/examples` relied on the old text: none tests `LATE` after
  a `WAITT` or an `SSTART`, and none reads a serializer back on pins 8..15 (the
  UART firmware's loopback is a wire from pin 10 to pin 19, `ui_in[3]`). The
  `LATE` checks in `i2c_master.s`, `ps2_keyboard.s` and in the system tests that
  assert `STATUS.late0` clear (CAN, LIN, DMX512, bridge, SWD) stay correct: they
  report timed outputs and `INT`; a clear `LATE` says nothing about a `WAITT` or
  an `SSTART` in those programs. Found by an external review, 2026-11-11
  (R-13, R-14).

### Editorial, 2026-12-27 (no version change)
ISA.md section 6: the rows for `not` and `wait` held drafting notes. They now
state what the assembler does (`not` is `SUB` then `ADDI -1`; `wait imm` is
rejected with a message), checked against `tools/tempo/asm.py`. No meaning,
encoding, tool or hardware changes.

## Microarchitecture v0.2 — 2026-09-16 (ISA unchanged)
Instruction-register stage in `tempo_core`: a thread's slot cycle executes
from its IR and issues its next fetch or data access; the SRAM output is only
ever latched. Removes the SRAM clock-to-output (4.6 ns at the slow corner)
from the execute path. Instruction costs, the unit bus and all observable
behaviour are unchanged; `commit_dbg` now pulses for stores in their execute
slot and for loads in their write-back slot.

## Microarchitecture v0.3 — 2026-09-16 (ISA unchanged)
Slot operand capture in `tempo_core`: signoff STA of the v0.2 layout found
the worst setup path running `phase` -> the thread-select mux on `ir_r[]` ->
decode -> the register-file read mux -> the ALU adder -> `mem_addr` -> the
SRAM address pin (typical corner -3.3 ns at 20 ns, slow corner -16.9 ns).
v0.3 adds three non-per-thread registers, `x_ir`/`x_a`/`x_b`, that capture a
thread's instruction word and both register-file read operands at the clock
edge just before that thread's slot; execute now reads `instr`/`a_val`/
`b_val` from these flops instead of muxing `ir_r[exe_t]` and the register
file by thread ID combinationally within the slot cycle, removing both muxes
from the execute path. Invariant: the captured thread's register file is
never written at that same edge (the sole write port targets the other
thread that cycle, except `rst`/`treset`, which also invalidate the
captured IR so it is never consumed) — see NOTES-core.md "v0.3 slot operand
capture" for the full argument. Instruction costs, the unit bus, `commit_dbg`
and all other observable behaviour are unchanged.
