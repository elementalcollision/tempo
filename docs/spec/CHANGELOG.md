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
