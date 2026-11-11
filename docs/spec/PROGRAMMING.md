# Programming TEMPO — patterns for protocol firmware

This is the "how to write a new protocol in an afternoon" guide. It assumes
`ISA.md`. All examples are in `fw/examples/`.

## 1. The time cursor

Keep a register (`r3` by convention) holding the *next scheduled time*. Every
edge you produce is `SETPT/CLRPT/OUTT` at the cursor, and you advance the
cursor by the bit period. The CPU runs ahead of the wire; the timed-output
FIFO (2 entries per thread) absorbs the difference. Rules:

* Re-sync the cursor after any wait whose length you do not control (e.g. a
  blocking `pop`): `rdtime r2; sub r2, r2, r3; blt r2, r0, ok; rdtime r3;
  addi r3, r3, margin`. Otherwise the cursor is stale, the first write fires
  "late" (immediately) while later ones keep their old schedule, and the
  `LATE` flag is set — visible in `RDSTAT` and in the `STATUS` CSR. Never
  move the cursor *backwards* past writes already queued: the timed-output
  FIFO fires in order, so an earlier time behind a later head waits
  (`i2c_master.s`'s `resync` keeps the cursor while 0 <= cursor - (TIME + margin) < 2^20 and replaces it otherwise, so a stale cursor or a TIME wrap can never schedule into the past).
* The canonical case is the blocking `pop`, and the order matters: `pop`
  first, `rdtime` after it. A cursor taken before the `pop` is stale by
  however long the host took (`ws2812.s` takes its first deadline after its
  first `pop`; an earlier version took it before and corrupted LED 0 when the
  host pushed after starting the thread).
* When a late edge is worse than a missing one, test a window instead of
  re-syncing: `rdtime r2; sub r2, r3, r2; addi r2, r2, -LEAD; sltiu r2, r2,
  SPAN` leaves 1 only if 0 <= cursor - TIME - LEAD < SPAN, both sides in one
  compare (a late cursor is negative and one far ahead, after a TIME wrap or
  a silence of about 2^31 cycles, is large; both are huge unsigned numbers).
  The cursor is compared with `TIME` only as a difference, so the 32-bit wrap
  is harmless. `ws2812.s` (LEAD 32, SPAN 128) sends no pulse at all for a
  late word and halts with code 1, because a mis-timed pulse would be read as
  another colour or a reset.
* A cursor kept across a long wait gets a stale check too: `rdtime r2; sub
  r2, r3, r2; slti r2, r2, SPAN` (signed) is 0 only when the cursor appears
  SPAN or more cycles ahead of `TIME`, which is what a cursor left behind by
  a silence of about 2^31 cycles looks like; `rdtime r3` replaces it then,
  otherwise it is kept. `ws2812.s` does this before it adds its 16000-cycle
  latch time.
* Never queue more than two timed writes before something that blocks
  until they fire (`WAITT`, `WAITP`, `INT`), or the third write blocks the
  thread — harmless, but it makes the program's own timing depend on the
  wire.
* Costs: 2 clocks per instruction, 4 per load/store. At 50 MHz a 434-cycle
  UART bit leaves room for ~200 instructions per bit.

## 2. Anchoring on an observed edge

`WATCH pin, cond` + `WAITE rd` gives you the exact cycle of an edge even if
the thread was busy. Anchor everything that follows on that timestamp:

```
        watch   PIN_RX, W_FALL
        waite   r2, r0            ; r2 = cycle of the start bit edge
        addi    r2, r2, HALF_BIT
        sstart  0, r2             ; serializer samples at r2 + k*period
        sin     r3, 0, 10
```

Because the watcher is persistent, *every* matching edge is latched — including
the data-bit edges inside the frame you are receiving. Either re-arm with
`WATCH` after the last data bit (clears `pending`), or use the one-shot
`WAITP` (arm + wait in one instruction) at the top of the per-frame loop, as
`uart_rx.s` does. `WAITP` also takes a timeout (`BTO` afterwards).

## 3. Serializers: when to use them

* Bit rate above ~1 Mbit/s, or gapless streams (SPI, USB, Ethernet): use a
  serializer. It shifts one bit per boundary with a 24.8 fixed-point period
  (fractional baud rates are exact on average) and double-buffers words.
* Master mode (`S_CLKGEN`) generates the clock; clocked mode
  (`S_CLKSRC_EXT`) follows an external clock (slave). `cpol/cpha` follow SPI
  conventions.
* NRZI (`S_NRZI`) and Manchester (`S_MANCH`) are line codes for USB and
  10BASE-T. `S_DIFF` mirrors the complement on the next pin.
* The serializer only owns the *value* of its pins; direction (`PINCFG`)
  is yours.
* SPI target (`fw/examples/spi_slave.s`): arm the receiver once (timeline
  mode, bounded `SIN`) and never `SSTOP` it; freeze it between frames by
  moving its clock pin to a quiet `POUT` pin, and finish a cut byte by
  pulsing that pin. Stop and flush only the transmitter. Latch CS with level
  watchers, and poll, never block, inside a frame.
* SPI master (`fw/examples/spi_master.s`): queue byte k+1 before waiting for
  byte k, and never let the clock wait for the host. An armed master
  receiver samples at every timeline event (ISA.md 4.7).

## 4. Open-drain buses

`PINCFG` with the `OD` bit set makes a `uio` pin drive low for 0 and release
for 1. Reading the pin back (`INP`, `INT`, watcher) sees the real bus level,
so clock stretching and multi-master arbitration are just reads.

## 5. Two threads

Thread 1 starts at `PC1` (host CSR, default word 0x200). Share data through
memory (a ring buffer) or the 8 signal flags (`SIGSET`/`WAITSIG`). Threads
never disturb each other's timing; only the host's memory port can (bounded
to one stolen slot per 16 cycles while it is active). `PINCFG` is not
masked by thread: the thread that uses it owns every uio direction, so the
other thread must never execute it.

## 6. CRC

```
        li      r1, 31 | (1<<8)   ; width 32, reflect input
        crccfg  r1
        li      r1, -1
        crcinit r1
        li      r1, 0x04C11DB7
        crcpoly r1
        ...
        crcfeed r2, 8             ; one byte
        ...
        crcrd   r1
        brev    r1, r1            ; reflect output
        xor     r1, r1, r6        ; r6 = -1: final XOR
```

## 7. Talking to the host

`POP`/`PUSH` block on empty/full; `POPNB`/`PUSHNB` set `TO` instead. `IRQ n`
raises host flags; the host reads `STATUS`, `FLAGS`, pops the C2H FIFO.
Finish with `HALT 0`; the host polls `halted`.

## 8. Debugging

* `HALT code` at any point: the host reads `HALTCODE` and the registers
  through CSRs 0x10–0x1F.
* `RDSTAT` shows `TO`, `LATE`, watcher pending/overrun, FIFO levels.
* Run the same binary on the ISS (`python -m tools.tempo.iss prog.bin
  --trace --pin-log`) to see every instruction and every pad edge.

## 9. Debug-tool patterns: triggers and captures

The same two primitives (a timestamp in, a timed write out) make TEMPO a
protocol-aware trigger or a logic analyser without any new hardware.

* **Placing a pulse relative to an observed event** (`trigger.s`): take the
  event's timestamp from `WAITP`/`WAITE`, decode whatever follows at your
  leisure, and when the decision is made, `SETPT`/`CLRPT` at
  *timestamp + constant + offset*. The pulse position never depends on how
  long the decision took, on the event's phase relative to the thread's
  slot, or on the other thread; only the decision must be reached before
  the scheduled time (a UART byte is decided ~200 cycles before its stop bit
  ends, so offsets from 0 up are on time; `RDSTATC` bit 2 tells the host if
  one was not). Pad to pad, the pulse edge lands a fixed `K + 3` clock
  edges after the input edge, K being what is added to the timestamp (the
  frame constant plus `offset`), counted from the cycle in which the input pad
  changes to the cycle in which the output pad changes: the timestamp is 2
  cycles after the input edge (the input synchroniser) and a timed write shows
  on the pad from the cycle after its time (ISA.md 4.5). `test_fw_trigger`
  measures it in the test bench's pin-model labels, where an input edge is
  labelled one cycle later than the cycle it is applied in, and so reads
  `K + 2`.
* **Capturing both edges of a pin with exact timestamps** (`la.s`): the
  watcher latches one condition at a time, so after an event re-arm it for
  the *opposite level* (`W_LOW` after a rising edge) before doing anything
  else. A level condition fires in the first cycle the level holds, which
  is the edge's own cycle if the edge comes after the arm, and the arm
  cycle if the edge slipped into the blind window (about 12 cycles);
  compare the event time with an `RDTIME` taken right after the arm to tell
  the two apart and flag the record. Either way the record sequence stays in
  order; edge conditions would instead wait for the *next* edge and
  mis-align the stream.
* **Streaming a capture to the host**: a ring per thread in memory with a
  head written by the thread and a tail written by the host (`WRITE_MEM`);
  the thread drops and counts when the ring is full. The host reads while
  the capture runs; its memory port costs the threads at most one slot per
  16 cycles and never touches a timestamp, since the watcher latches an event
  whatever the thread is doing. It latches one at a time: a second edge that
  arrives while the first is still pending is lost and sets `overrun`
  (ISA.md 4.6). Measured on the ISS (2 to 12 cycles apart) and the RTL (2 to 5),
  `WATCH` once and two `WAITE` catch two rising edges 3 or more cycles apart
  (2 for one slot phase), and two `WAITP`, each re-arming the watcher, catch
  them 5 or more cycles apart (4 for one slot phase).

## 10. Stretch-protocol patterns

Seven more protocols (`usb_ls_device.s`, `eth10_tx.s`/`eth10_rx.s`,
`jtag_probe.s`, `swd_probe.s`, `ps2_keyboard.s`, `onewire_master.s`,
`can_node.s`) reuse everything above; these are the new patterns worth
carrying into the next one.

**USB.** A device's responses are fixed at build time (the descriptors do
not depend on anything the host sends), so `tools/tempo/usb_pktgen.py`
NRZI-encodes and bit-stuffs every packet off-chip into a "packet record"
(length, timestamps, stuffed words); the firmware's own TX shrinks to an
O(1) `SOUT` of a precomputed word inside the turnaround budget (USB 2.0
7.1.18.1's 2..6.5 bit times from the host's own EOP). RX has no line-code
decode block, so it is a raw level capture (`SIN` nbits=1) with NRZI decode
and bit-destuffing done in software, one bit at a time, in the same loop
that already has to feed the CRC unit. `SSTOP` clears `tx_en`, `rx_en` and
`clk_gen` (ISA.md 4.7) on *every* call, not just the first, so any routine
that starts a serializer more than once must re-issue `SCFG` before every
`SSTART` — miss this and the second and later calls silently hand the pins
to whatever `POUT` last left them at.

A real host may start its next packet as little as 2 bit times after the
previous one's EOP (USB 2.0 7.1.18.1) — too soon to validate a captured
packet (CRC, address, state update) before the next one's SYNC arrives, so
the packet-capture watcher must be re-armed *before* validation, not after.
`usb_ls_device.s` arms a latched falling edge (`WATCH D-, W_FALL` — "never
lost while enabled", ISA.md 4.6) as the very first thing on every capture
exit path (right after the EOP judgement below, right after a transmitted
response's own EOP, and on every keep-alive/reset/error path), so the
next SYNC's J-to-K timestamp is exact even while the rest of the packet
is still being dispatched. A level watch (`WAITP ..., W_LOW`/
`W_HIGH`) fires at once if the level already holds and re-triggers every
cycle it continues to hold (ISA.md 4.6); this firmware uses it to tell a
real bus reset (SE0 > 2.5 us) apart from a low-speed keep-alive (a
2-bit-time SE0 then J, USB 2.0 7.1.7.5/7.1.7.6).

Because *which* fall of D- is the real SYNC start cannot be assumed (a
stray glitch or the tail of a keep-alive's own SE0 can also latch the
watcher), every candidate fall is qualified by two timed `PINS` samples
before any `SIN` is armed — a "SYNC hunt" rather than a fixed-offset
guess: 17 cycles later tells a spurious glitch or an SE0 from a real
J-to-K; 50 cycles later tells SYNC's own internal transitions (try the
next fall instead) from its closing K-K, meaning this fall was SYNC's
edge 6 — anchoring there rather than on the first edge follows USB 2.0
7.1.14.1's own note that the first SYNC bit must not be used to
synchronise a receiver. A thread that comes back late from dispatching
the previous packet simply tests whichever fall it reaches next and
anchors on that SYNC edge instead, rather than losing the packet. The EOP
itself is judged from four unconditional `PINS` samples spread across the
packet's computed expected-SE0 window, not one — accepting every SE0 of
at least 670 ns (the USB 2.0 7.1.13.2.1 floor) while still rejecting a
transition SE0 of at most 210 ns (7.1.4.1). See `docs/USB_BRINGUP.md` for
the full write-up (why a single-sample EOP and a first-edge anchor were
not enough) and the margins actually measured for each of these.

**10BASE-T.** Manchester at 5.0 cycles/bit (`SPER_10M`, exact, no 24.8
fractional remainder) still has no exact half-bit on a 50 MHz grid: the
hardware's mid-bit sample is `floor(period/2)` = 2 cycles from the bit
boundary, so every bit's two halves split 2 then 3 cycles (ISA.md 4.7), a
fixed, deterministic quantisation to budget against the standard's own
transmit-jitter allowance, not noise to filter out. Normal Link Pulses are
two timed `POUT` writes (`OUTT`) queued just before they are due, so they
fire exactly on schedule regardless of what else the thread is doing.
Frame receive (`eth10_rx.s` thread 1) is anchored by `WATCH`+`WAITE` on the
preamble's own first edge, then tracks the sender's clock, so a frame from
an independently clocked transmitter is meant to be received for its whole
length (64 to 1518 bytes), not only while the two clocks stay in step. Each byte's
`WAITE` sits two instructions after its `SIN` (the third slot of the
iteration), so it both re-arms the watcher and takes the first rising edge
at or after 4 to 5 cycles into the byte. The byte's own bits b0..b2 say which edge that
was (a mid-bit edge of a 1, or a boundary between two 0s). Once per four
bytes a bang-bang decision writes `SPER` 0x4FF, 0x500 or 0x501, one LSB of
which is about 781 ppm. A period change moves only later cells (ISA.md 4.7),
unlike a mid-stream `SSTART`. The integer grid moves only when the 24.8
fraction wraps, so the firmware regulates its own real-valued phase model
rather than the integer boundaries. The same poll ends the frame at loss of
carrier, and the CRC lags four bytes so the FCS never enters it. The
pure-Python model of this loop gives about -780/+605 ppm of tracking range,
against the ±200 ppm the design targets. It is a demo, not a PHY: the
analogue front end is not modelled, and the receiver is not checked against
the IEEE jitter and DCD limits (it meets the sender model's DCD and jitter
options only at a few points, in the on-demand ISS sweep S3).

**JTAG.** SER0 runs in master mode as the TCK/TDI/TDO engine; SER1 runs a
second, phase-locked timeline as the TMS stream, started a fixed number of
bit periods ahead of SER0 so that by the time both are running, SER1's
current bit is always far enough ahead of SER0's that one un-pipelined
per-word loop can feed both without either catching up to the other. The
shared bit period's floor comes from the slower path's own margin: TDO is
an external pad, so per ISA.md 1.4/4.7 it crosses a fixed 2-cycle input
synchronizer before SER0 samples it, and that latency has to fit inside
the half-bit window or every captured bit is one shift-register position
stale.

**SWD.** Bit-banging with timed `OUTT`/`SETPT`/`CLRPT` for the clock and
data, `INT` for sampling, and `PINCFG` turnarounds means every bit still
costs real instructions to queue (`andi`/`srli`/`add`/`add`/`djnz`, ISA.md
1.1), on top of the bit period itself — a timed bit-bang loop has its own
software instruction budget, separate from the wire's. Below some period
the loop can no longer keep its queued entries ahead of `TIME`, and the
hardware's `LATE` condition (`RDSTAT`) fires even while the data itself is
still landing correctly; `LATE` and "returns wrong data" are two different
thresholds, and the gap between them shrinks as the loop's own per-bit cost
grows relative to the period — measure both directly rather than trusting
whichever one happens to still "work".

**PS/2.** The device (not the host) drives the clock in both directions
(IBM PS/2 Hardware Interface Technical Reference, "Signals": open
collector, pulled up externally), so `ps2_keyboard.s` is a device
emulation, not a master: every bit period is a plain timed `OUTTB`/
`SETPT`/`CLRPT` sequence, same as SWD's bit-bang, but the thing being
timed is the firmware's own clock, not a sampling window on someone
else's. Host contention (an 8042-style inhibit, held-low CLK) is only
ever visible while the device has released CLK, so the firmware checks
for it with plain `INT` at two fixed points per bit — `CHK_PRE` cycles
before each fall it is about to drive, `CHK_REL` cycles after each
release — rather than a `WATCH`, which would trigger on the device's own
edges as readily as the host's. That check necessarily happens some
cycles before the fall it guards, not at the fall itself, so a host
inhibit landing in that gap is not always distinguishable from one a few
cycles earlier that *is* still a genuine abort (`ps2_keyboard.s`'s own
"Known limitation" header comment measures the window). Receive-direction
framing (`rx_byte`/`rb_bit`) needs no `WATCH` either, unlike `eth10_rx.s`'s
Manchester anchor: a request-to-send (CLK high, DATA low) only ever
follows the device's own idle-loop poll, which IBM allows to run as
infrequently as every 10 ms, so the plain `inp` the loop already does on
every pass is confirmation enough — there is no cycle-exact edge to
anchor on the way there is for a frame preamble.

**1-Wire.** Every slot is two queued edges (`CLRPT` at the slot start,
`SETPT` at the release, same 2-entry timed-output FIFO as every other
protocol's `OUTT`-style writes), so pulse widths are exact regardless of
software timing; a read slot samples with `INT` 13 us in (`TM_SAMP`,
within the datasheet's 15 us read window). Reset and presence are timed
with the watcher (`WAITE` stamps the release, the presence fall and its
end), so the presence pulse is measured to the cycle, and the first
ROM-command slot's floor (`ow_reset`'s `rst_cursor` tail) is the later
of tRSTH after the release or presence-end plus settle -- a fixed floor
from the datasheet, not derived from how long the presence pulse itself
measured. `ow_reset` applies section 1's own rules to itself: it keeps
its incoming `r3` cursor whenever a previous slot or its own tRSTH tail
is still ahead of `TIME` (resyncing to `TIME` + 2 us only when the
cursor is stale, or so far ahead that `TIME` must have wrapped during a
long host idle), rather than resyncing unconditionally on every call --
resyncing unconditionally moves the cursor backwards past writes
already queued whenever `ow_reset` is entered a second time with no
host round trip (SEARCH's own per-pass loop, TEMP_ALL's per-device
loop, CONVERT_ONE immediately followed by READSP_ONE), shortening the
reset pulse and the following tRSTH gap below the datasheet floor. It
also arms its `W_OW_RISE` release watcher only after `waitt`ing for its
own low pulse to reach PINS (uio: +3 cycles, ISA.md 4.6): watching
before that lets a device still releasing the previous read slot's `0`
bit be read as the reset's own release, and the reset's own fall be
read as the presence fall. A byte-level routine the host can call at any time
(`ow_wbyte`/`ow_rbyte`) re-syncs the time cursor whenever it is less
than 1 us ahead of `TIME`, not only when it is a full slot behind: a
cursor resync threshold measured in slot widths looks safe but is not,
since a cursor that is merely a few cycles stale still fires the
current slot's fall late while keeping its scheduled release, silently
shrinking a write-0 into a write-1. A routine reached with `call`
(`JAL r7`, ISA.md) that itself issues a nested `call` -- even to a
"leaf" that makes no further calls of its own, such as
`ow_push_status_sp` calling `ow_crc8_check` -- still overwrites r7 the
way any nested call does, so it has to save and restore r7 (to a free
slot of scratch memory, since a helper reached by `call` has nowhere
else to put it) around that call. Whether the callee itself is a leaf
says nothing about whether the call clobbers the caller's own link
register. CRC-8/MAXIM runs on the CRC unit (`CRCCFG 7|(1<<8)`,
`CRCPOLY 0x31`); an all-zero ROM or scratchpad also leaves a zero
residue, so `ow_crc8_check` rejects it explicitly rather than trusting
the arithmetic alone.

**CAN.** Every other stretch protocol drives one exclusive line pair;
`can_node.s`'s bus is a wired-AND of every node's TX pin — TEMPO's own
transmitted bit and the bus level it reads back on RX can differ any time
another node is also transmitting, and telling the two apart (arbitration:
a dominant bit lost to a recessive one is not an error; the reverse is) is
the whole point of the bit engine, not a fault case bolted on afterward.
ISO 11898-1's resynchronisation (hard sync on SOF, then per-bit relative to
the last sampled edge, both limited to the configured SJW) has to run every
bit even when nothing is wrong, since two independent oscillators drift
apart on their own; the watcher's edge timestamp (ISA.md 4.6) gives the bit
engine the one piece of information hard sync and resync both need — when
the edge actually happened, not just that it happened — without a
dedicated capture unit. Bit stuffing/destuffing and the CRC-15 (via the
per-thread CRC unit, `docs/spec/ISA.md`'s CRC ops) both run inline in the
same per-bit loop that also drives TX and samples RX, the same discipline
`usb_ls_device.s`'s software NRZI decode uses on its own per-bit loop.

**A bit rate that is data (UART at any baud, LIN).** `uart_baud.s` takes its
period from the first H2C word, `round(50e6 * 256 / baud)`, and writes it to
`SPER` as it is: the 24.8 format needs no divider and keeps 9600 baud's
5208.33 clocks exact on average. The receiver is the `uart_rx.s` pattern
tightened until the loop is the limit: `WATCH` (persistent falling edge) +
`WAITE` for the start bit, `SSTART` at `stamp + period/2`, one `SIN` for the
whole frame, `WATCH` again as the first thing after `SIN` returns (the stop bit
is still on the line, and a start bit that follows it at once is latched while
the frame is decoded), and a `PUSHNB` so the decode never blocks. The slots
from one `SIN` to the next set the gapless floor (11 slots, 25 clocks per bit).
The parity bit is the CRC unit used as a 1-bit XOR (width 1, polynomial 1).
A restart without a chip reset must `SSTOP` both serializers and zero the
counters itself, and must remember that the FIFOs and the signal flags survive
a thread reset. `lin_node.s` goes one step further and measures the rate
instead of being told it: the sync byte 0x55 has five falling edges eight bit
times apart, so `S = t5 - t1` is eight bit times in clocks and `32 * S` is
exactly one bit time in the 24.8 format. That goes into `SPER` of both
serializers with no divider and no rounding, so the response leaves at the
master's bit time to 0.02 %; half a bit (`S >> 4`) anchors the sample points
and the break threshold of the next header is `floor(11 S / 8)`, eleven bit
times of the rate just measured. The node's own transmission is read back by
the second serializer (the byte receiver) from the RXD pin, which sees the bus,
and compared byte by byte, which is how LIN's bit-error rule is met without a
dedicated unit.

**Two protocols on two threads (`uart_i2c_bridge.s`).** Thread 0 is a UART,
thread 1 an I2C controller, and a job ring and a reply ring in SRAM connect
them. The rules that made it work: `PINCFG` is global, so the whole image
contains exactly one, in the thread that owns the open-drain pins; each shared
mailbox word has one writer, and the head and tail counters free-run so a full
ring and an empty one cannot be confused; thread 0 initialises the mailboxes
and releases thread 1 with a signal flag; each thread keeps its own scratch
memory; and the faster side is paced by the ring, not by a delay (when the
reply ring is full the I2C thread holds SCL low, which the bus allows). Because
every instruction has a fixed cost and the threads alternate slots, neither
protocol's edges move when the other is busy: the I2C pad minima and the UART
bit grid are the same with both directions of the UART at line rate as with
the bus idle.
