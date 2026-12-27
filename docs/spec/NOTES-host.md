# tempo_host implementation notes

> **Record.** Working notes begun on 2026-09-15 while this part was built, last changed on 2026-10-26 and kept as written. They are not a specification: [`ISA.md`](ISA.md), [`ARCH.md`](ARCH.md) and [`HOST.md`](HOST.md) are, and they are right where these notes differ.

Companion to `docs/spec/HOST.md` (normative, not modified). Records every
place the spec left a choice open, plus one place the spec's literal wording
had to be reinterpreted to meet its own stated timing requirement, and why.

## 1. MISO timing: paced off the rising edge, not a separately-detected falling edge

HOST.md/ARCH.md §10 say "sample mosi on the rising edge; update miso on the
falling edge." The literal reading is: synchronize `sck`, detect its falling
edge, and register `miso_o` off that pulse.

This cannot meet the spec's own SCK <= clk/6 requirement. With a true 2-flop
synchronizer (`sck_meta`, `sck_s`) plus a 3rd flop (`sck_p`) to detect edges
(comparing `sck_s` against `sck_p`), the pad-to-detected-edge latency,
measured empirically in the cocotb harness (Icarus), is close to 3 core
clocks. At the fastest allowed rate the half-period is *also* 3 core clocks
(`sck_period_cycles=6`), so a falling-edge-triggered update has no reliable
margin before the master's very next rising-edge sample -- confirmed by a
byte-level trace showing every bit arriving exactly one bit-time late.

Fix implemented: `tx_shift`/`miso_o` are paced off the *rising*-edge pulse
(`sck_rise`, the same signal already used for RX framing and `byte_done`)
instead of a separately-detected falling edge, for every bit **except** the
byte-completing one:

* At each `byte_done` (the rising edge that completes a byte), the
  byte-level FSM loads `tx_shift` with the next byte's value *and* sets
  `miso_o` directly to that byte's MSB, in the same cycle.
* At every other detected rising edge within a byte, `miso_o` advances to
  the next bit of the *same*, unchanging `tx_shift`, indexed by `bit_cnt`
  (`tx_shift[6 - bit_cnt]`) rather than by shifting -- `tx_shift` is loaded
  once per byte and never mutated until the next load.

Both paths still use the fully-synchronized `sck_s` (never the possibly-
metastable `sck_meta`) for every decision -- no CDC safety is traded away.
The margin becomes a full SCK period (6 clocks) instead of half a period,
because the value prepared after detecting rising edge *i* only has to be
ready before rising edge *i+1* is detected, not before the master's very
next action. `mosi` sampling (`rx_shift`) and `cs_n`/command framing are
unaffected. Mode 0, MSB first and byte granularity are unchanged, and the
bit-by-bit cocotb trace after the change showed each MISO bit stable from
about 3 clocks after one rising edge to the next. **The wire protocol is not
unchanged for the master**, though: MISO now changes right after each rising
edge instead of on the falling edge, so a master written to the literal
HOST.md wording (sample after raising SCK, the falling edge included) reads
every bit one position late. The master must sample MISO at or before the
rising edge: set MOSI, wait, sample MISO, raise SCK, wait, lower SCK, which is
what `test/tempo_tb/spi_host.py` does and `tools/tempo/rp2040_host.py` does
since 2026-10-17. Its first version sampled after the rising edge (and
returned `A8 8A 9A A0` for the ID in an RTL probe at its own 2 µs timing;
speed is not the cause, the same ordering at 4 clocks per half period fails
identically); `test/system/test_rp2040_host_rtl.py` now runs the driver
against the RTL. HOST.md carries the erratum.

## 2. POP: FIFO-head read latency

`h_pop_data` is tempo_sys's combinational FIFO head; pulsing `h_pop` for one
cycle advances the read pointer, but (per tempo_sys, confirmed against its
actual implementation) the new head is only valid starting the cycle *after*
`h_pop` is itself seen asserted -- i.e. **two** cycles after the byte-level
FSM's own decision to pop (`h_pop` itself is a registered pulse, one cycle
after the decision; the new head follows one cycle after that). `pop_wait`
is `h_pop` delayed by exactly one cycle, so `if (pop_wait) dreg <= h_pop_data`
captures on the first cycle the new head is valid. The very first word
(read directly in `ST_POPLV`, before any pop has happened) needs no such
delay -- it is simply the current, un-popped head.

Margin: a full SPI byte time (>=48 core clocks at SCK<=clk/6) separates
consecutive words, vastly more than the 1-2 cycles of FIFO latency, so this
is not timing-critical the way the MISO path above is.

## 3. `rd_underrun`: added output, not a CSR bit

The spec requires "a sticky rd_underrun bit" if a READ_MEM prefetch ever
misses its deadline, but HOST.md's STATUS/CSR maps allocate no bit for it
(STATUS bit 7 is explicitly reserved/0, and no CSR index is free). Rather
than silently repurpose a reserved bit (which would contradict "CSR
semantics exactly per HOST.md"), it is exposed as an extra output port,
`rd_underrun`, documented in `tempo_host.v`'s header. It is sticky until
chip reset (no CSR-driven clear is defined). With STEAL=16 and SCK<=clk/6 it
is exercised by `test_write_read_roundtrip_grant17` and asserted never to
fire; it exists purely for verification/observability. The instantiation in
`tempo_top.v` connects it to `host_rd_underrun`, which nothing reads (it is
gathered into the `_unused` wire) -- that is fine, it is a diagnostic-only
signal with no required consumer.

## 4. Fixed-length CSR transactions: extra clocked bytes are ignored

WRITE_CSR (`idx` + 4 bytes) and READ_CSR (`idx` + dummy + 4 bytes) are the
only lengths HOST.md gives for those commands, unlike WRITE_MEM/READ_MEM/
PUSH which explicitly repeat until CS_n deasserts. Chosen behavior: once the
fixed sequence completes, the command enters an idle state (`ST_DONE`) for
the rest of the transaction -- further MOSI bytes are ignored and MISO
outputs zero. STATUS/ID (also fixed-length, no index byte) behave the same
way. Only READ_MEM auto-increments indefinitely, per its explicit spec text.

## 5. PUSH: `h_push` is unconditional, not gated on `h_push_ok`

`h_push_ok` is accepted as an input (per the port list) but intentionally
not used to gate `h_push`: HOST.md says a word that finds H2C full "is
dropped and STATUS.h2c_ovf set" by "the sys block," i.e. tempo_sys is the
source of truth for the full/overflow decision. The host always asserts
`h_push` with `h_push_data` valid on the word's 4th byte, regardless of
`h_push_ok`; confirmed against tempo_sys's actual implementation, which
drops the write and sets `h2c_ovf` itself when full. `h_push_ok` remains
available on the port for a future host-side use (e.g. coverage) but is not
required for correct operation.

## 6. CTRL: simultaneous run=1 and rst=1 for the same thread in one write

HOST.md lists `run`/`rst`/`resume` as independent bits, but also says "rst
pulse also clears that run bit" (an explicit override). If a single CTRL
write sets both `run[T]=1` and `rst[T]=1` for the same thread T, this
implementation lets `rst` win: `run[T]` is cleared (not set), matching the
literal "rst ... clears that run bit" text, while `resume[T]` still pulses
(since the write did request `run[T]=1`). This combination is not expected
from correctly-written host software (a reset should not be paired with an
immediate run request for the same thread) but the RTL must do something
deterministic; this is it.

## 7. PC0/PC1 writes and thread "not running"

HOST.md: "PC0/PC1 writes pulse pc_we only when that thread's run bit is 0."
This implementation checks host's own registered `run[T]` bit at the moment
of the WRITE_CSR PC0/PC1 command -- not the core's actual idle state.
Per tempo_core (confirmed with its author): `run` is a pure combinational
level input with no internal latch, and `pc_we[T]`'s actual gate inside the
core is `!run[T] && idle[T]` (idle = no in-flight fetch/load/store for that
thread), with no ready/ack -- a `pc_we` pulse that arrives while the thread
is not yet idle (e.g. a load/store issued just before `run` dropped) is
silently dropped. Host software that clears `run[T]`, waits for
`halted[T]=1` (not just for its own CTRL write to complete), and only then
writes PC0/PC1 will never hit this window, matching the boot sequence in
HOST.md section 3. Writing PC0/PC1 immediately after clearing `run` without
waiting for `halted` can silently lose the write; this is a core-side
limitation with no host-visible acknowledgement, not something tempo_host
can detect or retry.

`PC1` writes always update the internal `pc_init_1` register regardless of
`run[1]` (it only takes effect at the next `treset[1]`); `pc_we[1]` itself
is still gated by `run[1]==0` as above.

## 8. STATUS h2c_ovf clear-on-read applies via either access path

"Reading STATUS clears h2c_ovf" is implemented for both the dedicated
`STATUS` command (0x07) and `READ_CSR` of CSR index 0x03 (`CSR_STATUS`) --
both expose the same underlying register, so both pulse `h2c_ovf_clr` when
the STATUS snapshot is latched.

## 9. Address handling

The 2 address bytes (`addr_lo`, `addr_hi`) are assembled the same way 4-byte
words are (see `dreg_shift_in` in `tempo_host.v`): after 2 shifts,
`dreg[31:16] == {addr_hi, addr_lo}`, from which `dreg[27:18]` is the 10-bit
*word* address. This drops the low 2 (byte-within-word) bits for free
(`READ_MEM`/`WRITE_MEM` alignment: low address bits are ignored, tested) and
wraps at 1024 words / 4 KB for free (10-bit unsigned arithmetic overflow),
satisfying the "across a 4 KB wrap" requirement with no special-case code.

## 10. Register sharing

One shared 32-bit register (`dreg`) is reused for every 4-byte (or 2-byte
address) field across all commands -- WRITE_MEM/WRITE_CSR/PUSH incoming
data, READ_MEM/READ_CSR/STATUS/ID/POP outgoing data, and the address/idx
staging -- rather than a dedicated register per command. The one deliberate
exception is `pf_buf` (READ_MEM's prefetch buffer): the spec explicitly
requires word k+1 to be fetched *while* word k is still draining out of
`dreg`/`tx_shift`, which is only possible with two words in flight at once;
`pf_buf` plus a `pf_valid` flag is the minimum extra state that requires.

## 11. Debug registers (CSR 0x10-0x1F)

`dbg_tid`/`dbg_ridx` are driven combinationally from the CSR index
(`idx_r[3]`, `idx_r[2:0]`) at all times; `dbg_rdata` is read back during the
dummy byte of a `READ_CSR`. Confirmed with tempo_core's author:
`dbg_rdata` is purely combinational (zero latency), so this has no timing
risk regardless -- the dummy byte's ~48-clock budget is unused margin here.

## 12. Suspected spec issues (informational, HOST.md left unmodified)

* HOST.md section 1's table does not state the wire byte-order convention
  for multi-byte fields beyond "little-endian"; this was resolved by cross-
  checking the `ID` command's literal example bytes (`0x54 0x45 0x4D 0x50`
  for `TEMPO_ID_WORD = 32'h504D4554`) against `addr_lo`-before-`addr_hi`:
  the first byte sent/received is always the least-significant byte.
* Section 2 does not state what a CTRL *read* returns for the pulse bits
  (`step`/`rst`/`time_rst`/`clr_illegal`). Implemented as reading 0 for all
  of them (only the two `run` level bits persist as readable state).
