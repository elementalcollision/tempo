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

## Microarchitecture v0.2 — 2026-09-16 (ISA unchanged)
Instruction-register stage in `tempo_core`: a thread's slot cycle executes
from its IR and issues its next fetch or data access; the SRAM output is only
ever latched. Removes the SRAM clock-to-output (4.6 ns at the slow corner)
from the execute path. Instruction costs, the unit bus and all observable
behaviour are unchanged; `commit_dbg` now pulses for stores in their execute
slot and for loads in their write-back slot.
