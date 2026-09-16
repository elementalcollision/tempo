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
  (`i2c_master.s` waits for the STOP to complete before re-syncing).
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

## 4. Open-drain buses

`PINCFG` with the `OD` bit set makes a `uio` pin drive low for 0 and release
for 1. Reading the pin back (`INP`, `INT`, watcher) sees the real bus level,
so clock stretching and multi-master arbitration are just reads.

## 5. Two threads

Thread 1 starts at `PC1` (host CSR, default word 0x200). Share data through
memory (a ring buffer) or the 8 signal flags (`SIGSET`/`WAITSIG`). Threads
never disturb each other's timing; only the host's memory port can (bounded
to one stolen slot per 16 cycles while it is active).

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
  one was not). Pad to pad, the pulse edge lands a fixed 2 cycles after
  *timestamp + offset* (the input synchroniser; the timed write itself takes
  effect at the end of its cycle), measured in `test_fw_trigger`.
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
  16 cycles and never touches a timestamp, since events are latched by the
  watcher regardless of what the thread is doing.
