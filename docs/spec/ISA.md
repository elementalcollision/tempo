# TEMPO ISA Reference — v0.1.5 (instruction set frozen 2026-09-15; text clarified to 2026-11-11, hardware unchanged; one editorial correction on 2026-12-27)

TEMPO is a 32-bit, load/store, barrel-threaded microcontroller core whose
instruction set treats **time as an operand**. This document is normative for
the assembler (`tools/tempo/asm.py`), the instruction-set simulator
(`tools/tempo/iss.py`) and the RTL (`src/`). Any change requires a bump in
`docs/spec/CHANGELOG.md` and simultaneous updates to all three.

## 1. Programmer's model

### 1.1 Threads
* `NUM_THREADS = 2` hardware threads, ids 0 and 1. Each thread has its own
  program counter and register file. Threads issue strictly alternately, one
  instruction per **slot**; a slot is `NUM_THREADS` clock cycles. Thread T
  issues its memory request in cycles where `cycle mod NUM_THREADS == T`
  and executes in the following cycle (see `ARCH.md` §2).
* Instruction cost is fixed and independent of the other thread:
  * ordinary instruction: 1 slot (2 clocks at NUM_THREADS=2)
  * `LW/LB/SW/SB`: 2 slots
  * blocking instructions: 1 slot per attempt; they re-attempt every slot
    until their condition holds (the thread is *stalled*; the other thread is
    unaffected).
* A thread is *running* when its `run` bit in the host `CTRL` CSR is set. A
  thread stops (`halted`) when it executes `HALT`. The host may halt, step,
  reset and restart threads at any time (see `HOST.md`).

### 1.2 Registers (per thread)
| Name | Width | Notes |
|---|---|---|
| `r0` | 32 | always reads 0; writes ignored |
| `r1`..`r6` | 32 | general purpose |
| `r7` (`lr`) | 32 | general purpose; default link register for `JAL` |
| `PC` | 10 | word address of the next instruction (memory has 1024 words) |
| `TO` | 1 | timeout/status flag, written by blocking ops (see 4.6) |
| `LATE` | 1 | sticky: a timed output was pushed, or an `INT` armed, with a time that `TIME` had already reached in that cycle (1.5); no other operation sets it (cleared by `RDSTAT` with f=1) |

Register file contents are reset to 0 on thread reset.

### 1.3 Memory
* One unified 4 KB SRAM: 1024 x 32-bit words. Instructions are fetched by
  word address `PC`. Data is byte-addressed: byte address `A` maps to word
  `A[11:2]`, byte lane `A[1:0]`, little-endian.
* `LW/SW` require `A[1:0] == 0` (the two low bits are ignored by hardware).
* Addresses are taken modulo 4096.
* Thread 0 starts at word 0 after reset. Thread 1 starts at the word held in
  the host CSR `PC1` (reset value 0x200 = byte address 0x800).
* The host can read and write memory at any time; the arbiter gives host
  accesses free slots (a stalled or halted thread does not fetch) and, if
  none appears within 16 cycles, steals one slot. This is the only way a
  host can perturb thread timing; use the FIFOs for run-time data exchange
  if that matters.

### 1.4 Pin space
A 24-bit vector `PINS[23:0]`:

| Bits | Pins | Direction | Notes |
|---|---|---|---|
| `[7:0]` | `uio[7:0]` | bidir | per-pin `dir` and `od` (open drain) config |
| `[15:8]` | `uo_out[7:0]` | out | bits 8,9 (`uo_out[0]`,`uo_out[1]`) are owned by the host port (MISO, IRQ); writes to them are ignored |
| `[23:16]` | `ui_in[7:0]` | in | bits 16,17,18 are the host SPI (SCK, CS_n, MOSI); readable |

* Output register `POUT[15:0]` drives `uio_out[7:0]` (bits 7:0) and
  `uo_out[7:2]` (bits 15:10). Reset value 0.
* `DIR[7:0]`: 1 = `uio[i]` driven (OE=1), 0 = input. Reset 0.
* `OD[7:0]`: 1 = open-drain: `uio_oe[i] = ~POUT[i]`, `uio_out[i] = 0`. Reset 0.
* Reads (`INP`, `INT`, watcher, serializers) see `PINS` where bits `[7:0]`
  and `[23:16]` are pad inputs passed through a 2-flop synchronizer (2-cycle
  latency), and bits `[15:8]` are `POUT[15:8]` (own driven value, no delay).
  A serializer's level on an output-only pin (8..15) is therefore not in
  `PINS`: the pad carries it, `PINS[15:8]` stays `POUT` (4.7).
  All timestamps in TEMPO are measured in this synchronized domain, so
  they are mutually consistent.
* The `PINS` synchronizers and the edge-detect register (the previous
  cycle's `PINS`, 4.6) run continuously from reset; starting threads or
  restarting `TIME` does not reset them, so at a thread's first instruction
  `PINS` already reflects the pads: a pin held high since before the start
  reads 1 and has no rising edge.

### 1.5 Time
* `TIME` is a free-running 32-bit counter, common to both threads. It is 0
  in the first cycle after reset and increments by one every clock.
* All comparisons "`TIME` has reached `t`" mean `signed(TIME - t) >= 0`,
  so schedules may be up to 2^31 cycles in the past or future (±43 s at
  50 MHz). A timed output (`OUTT`, `SETPT`, `CLRPT`) or an `INT` whose time
  `TIME` has already reached in the cycle it executes (the push cycle; the
  arming cycle for `INT`) is *late*: the action happens as soon as possible
  and the thread's `LATE` flag is set. The test is the comparison above, so a
  time equal to `TIME` in that cycle is late and a time one cycle after it is
  not. With `T` the push cycle, a late timed output fires in `T+1` and the
  pad shows it from `T+2`, as it does for a time equal to `T+1`; a late `INT`
  is captured in `T+1`. The one exception is a time exactly 2^31 − 1 cycles
  behind `T`: `LATE` is set, but in `T+1` the time is 2^31 behind, which the
  comparison reads as ahead, so the timed output is not fired in `T+1` and
  stays queued until `TIME` reaches the time again, 2^31 + 1 cycles after `T`,
  and an `INT` is not captured in `T+1` either. Times up to 2^31 − 2 cycles
  behind `T` behave as stated above.
* `LATE` is judged once, in the push or arming cycle. An entry whose time is
  still ahead when it is pushed, and which then waits in the FIFO behind an
  earlier head until its time has passed, fires in the cycle after that head
  without setting `LATE`.
* `WAITT` and `SSTART` never set `LATE`. A `WAITT` whose time `TIME` has
  already reached in its first attempt (a time equal to `TIME` in that cycle
  included) completes in that attempt; otherwise it completes in the
  thread's first slot in which `TIME` has reached the time. An `SSTART` whose
  `t0` `TIME` has already reached starts the timeline at once: the first bit
  boundary is processed in the cycle after the `SSTART`, and boundaries
  `T_k = t0 + floor(k * period)` that are behind `TIME` are processed one per
  cycle, so a `t0` far in the past sends the bits of a word in consecutive
  cycles until the timeline has caught up with `TIME`. Software that needs to
  know a `WAITT` or an `SSTART` was late compares `TIME` itself.

## 2. Encoding

All instructions are 32 bits, little-endian in memory.

```
 31      26 25    23 22    20 19    17 16 15                          0
 ┌─────────┬────────┬────────┬────────┬──┬──────────────────────────────┐
 │   op    │   rd   │   rs   │   rt   │f │            imm16             │
 └─────────┴────────┴────────┴────────┴──┴──────────────────────────────┘
```

* `simm16` = sign-extended `imm16`; `uimm16` = zero-extended.
* Branch offsets are in words relative to `PC+1` (the following
  instruction). `J`/`JAL` targets are absolute word addresses (`uimm16`,
  low 10 bits used).
* Fields not used by an instruction must be encoded as 0 (the assembler
  guarantees this). What the hardware does when they are not:
  * `f` is read only by the f pairs (`BTO`/`BNTO`, `OUTP`/`OUTPB`,
    `OUTT`/`OUTTB`, `SETP`/`SETPT`, `CLRP`/`CLRPT`, `PUSH`/`PUSHNB`,
    `POP`/`POPNB`, `WAITSIG`/`WAITSIGC`, `RDSTAT`/`RDSTATC`) and as the
    serializers' unit select. Every other instruction does with f = 1
    exactly what it does with f = 0, and does not set `STATUS.illegal`.
  * Every unit op (TIO 0x34–0x3F, `SER`, `CRC`, `SYS`) writes its unit's
    read data `u_rd` to `rd` in the slot it completes (writes to r0 are
    dropped), which is why a unit op without a destination register
    carries `rd = 0`. With a non-zero `rd` it writes that register: 0 for
    the TIO, SER and SYS ops, and for `CRCCFG`, `CRCINIT`, `CRCPOLY` and
    `CRCFEED` the thread's CRC value as it stood before the op (as `CRCRD`
    would have read it, at the width in force before the op). A blocking
    op writes it only when it completes, and reads its operands again on
    every attempt until then. Core ops without a destination (`NOP`, the
    branches other than `DJNZ`, `J`, `JR`, `HALT`, `SW`, `SB`) never write
    `rd`.
  * The other unused fields are ignored.
* **Group opcodes.** The serializer, CRC and system operations share three
  opcodes; the `rt` field (which none of them needs as a register index) is
  the sub-opcode, written `op.sub` below. Opcode 0x1D = `SER` (f selects the
  unit), 0x1E = `CRC` (f unused, so ignored), 0x1F = `SYS` (f selects the
  non-blocking/clearing variant of `PUSH`, `POP`, `WAITSIG` and `RDSTAT`;
  `SIGSET`, `SIGCLR` and `IRQ` ignore it). The core exports the `rt` field
  to the units as `u_sub[2:0]`.

Assembly syntax: `MNEMONIC rd, rs, rt` / `MNEMONIC rd, rs, imm`, comments
`;` or `#`, labels `name:`, directives `.org N`, `.word v,...`, `.byte`,
`.equ NAME, value`, `.align`, `.string "..."`. Register aliases `zero`, `lr`.
Immediates accept decimal, `0x..`, `0b..`, `'c'`, label references and simple
`+ - * / << >> & | ^ ~ ()` expressions. `%lo(x)`/`%hi(x)` give the low and
high 16 bits. `li rd, imm32` expands to `LUI`+`ORI` (or a single instruction
when it fits).

## 3. Opcode map

| op | Mnemonic | Format | Description |
|---|---|---|---|
| 0x00 | `NOP` | – | no operation |
| 0x01 | `ADD rd, rs, rt` | R | rd = rs + rt |
| 0x02 | `SUB rd, rs, rt` | R | rd = rs − rt |
| 0x03 | `AND rd, rs, rt` | R | rd = rs & rt |
| 0x04 | `OR rd, rs, rt` | R | rd = rs \| rt |
| 0x05 | `XOR rd, rs, rt` | R | rd = rs ^ rt |
| 0x06 | `SLL rd, rs, rt` | R | rd = rs << rt[4:0] |
| 0x07 | `SRL rd, rs, rt` | R | rd = rs >> rt[4:0] (logical) |
| 0x08 | `SRA rd, rs, rt` | R | rd = rs >> rt[4:0] (arithmetic) |
| 0x09 | `SLT rd, rs, rt` | R | rd = (signed rs < signed rt) ? 1 : 0 |
| 0x0A | `SLTU rd, rs, rt` | R | rd = (rs < rt unsigned) ? 1 : 0 |
| 0x0B | `ROR rd, rs, rt` | R | rd = rotate-right(rs, rt[4:0]) |
| 0x0C | `BREV rd, rs` | R | rd = bit-reverse32(rs) |
| 0x0D | `SEXT rd, rs, imm` | I | rd = sign-extend rs from bit imm[4:0] (`SEXT rd, rs, 7` = sign-extend byte) |
| 0x0E | `BFE rd, rs, imm` | I | bit-field extract: rd = (rs >> imm[4:0]) & ((1 << (imm[9:5]+1)) − 1) |
| 0x0F | `MOV rd, rs` | R | alias for `ADD rd, rs, r0` (assembler only; not a distinct opcode) |
| 0x10 | `ADDI rd, rs, simm16` | I | rd = rs + simm16 |
| 0x11 | `ANDI rd, rs, uimm16` | I | rd = rs & uimm16 |
| 0x12 | `ORI rd, rs, uimm16` | I | rd = rs \| uimm16 |
| 0x13 | `XORI rd, rs, uimm16` | I | rd = rs ^ uimm16 |
| 0x14 | `SLLI rd, rs, imm5` | I | rd = rs << imm[4:0] |
| 0x15 | `SRLI rd, rs, imm5` | I | rd = rs >> imm[4:0] logical |
| 0x16 | `SRAI rd, rs, imm5` | I | rd = rs >> imm[4:0] arithmetic |
| 0x17 | `LUI rd, uimm16` | I | rd = uimm16 << 16 |
| 0x18 | `SLTI rd, rs, simm16` | I | rd = (signed rs < simm16) ? 1 : 0 |
| 0x19 | `SLTIU rd, rs, simm16` | I | rd = (rs < sext(simm16) unsigned) ? 1 : 0 |
| 0x1A | `RORI rd, rs, imm5` | I | rd = rotate-right(rs, imm[4:0]) |
| 0x20 | `BEQ rs, rt, off` | B | if rs == rt: PC = PC+1+off |
| 0x21 | `BNE rs, rt, off` | B | if rs != rt |
| 0x22 | `BLT rs, rt, off` | B | if signed rs < rt |
| 0x23 | `BGE rs, rt, off` | B | if signed rs >= rt |
| 0x24 | `BLTU rs, rt, off` | B | if rs < rt unsigned |
| 0x25 | `BGEU rs, rt, off` | B | if rs >= rt unsigned |
| 0x26 | `J target` | J | PC = target (uimm16) |
| 0x27 | `JAL rd, target` | J | rd = PC+1; PC = target. `JAL target` ⇒ rd = r7 |
| 0x28 | `JR rs` | R | PC = rs[9:0] |
| 0x29 | `JALR rd, rs` | R | rd = PC+1; PC = rs[9:0]. `RET` ⇒ `JR r7` |
| 0x2A | `DJNZ rd, off` | B | rd = rd − 1; if rd != 0 (after decrement): PC = PC+1+off |
| 0x2B | `BTO off` / `BNTO off` (f=1) | B | branch if `TO` flag set / clear |
| 0x2C | `BBS rs, bit, off11` | B | branch if rs[bit] == 1; `imm16 = {off11[10:0], bit[4:0]}`, off11 signed |
| 0x2D | `BBC rs, bit, off11` | B | branch if rs[bit] == 0 |
| 0x2E | `HALT imm8` | I | thread stops; `imm[7:0]` visible to host as `HALTCODE` |
| 0x30 | `LW rd, [rs + simm16]` | I | rd = mem32[(rs+simm16) & ~3] (2 slots) |
| 0x31 | `SW rt, [rs + simm16]` | I | mem32[(rs+simm16) & ~3] = rt (2 slots) |
| 0x32 | `LB rd, [rs + simm16]` | I | rd = zero-extended byte (2 slots) |
| 0x33 | `SB rt, [rs + simm16]` | I | byte store of rt[7:0] (2 slots) |
| 0x34 | `INP rd` | R | rd = PINS[23:0] (immediate sample) |
| 0x35 | `INT rd, rs` | R | rd = PINS sampled at TIME == rs (blocking, ≥2 slots) |
| 0x36 | `OUTP rs, mask16` / `OUTPB rs, mask16` (f=1) | P | POUT = (POUT & ~mask) \| (rs[15:0] & mask), immediate; `OUTPB`: value = {16{rs[0]}} (bit 0 broadcast to all masked pins) |
| 0x37 | `OUTT rs, rt, mask16` / `OUTTB rs, rt, mask16` (f=1) | P | same, fires at TIME == rt and the pad shows it from rt + 1 (timed, 4.5; blocks while the thread's 2 timed-output slots are full); `OUTTB`: value = {16{rs[0]}} |
| 0x38 | `SETP mask16` / `SETPT rt, mask16` (f=1) | P | POUT \|= mask, immediate / fires at TIME == rt (pad from rt + 1) |
| 0x39 | `CLRP mask16` / `CLRPT rt, mask16` (f=1) | P | POUT &= ~mask, immediate / fires at TIME == rt (pad from rt + 1) |
| 0x3A | `PINCFG rs` | R | {OD[7:0], DIR[7:0]} = rs[15:0] |
| 0x3B | `RDTIME rd` | R | rd = TIME |
| 0x3C | `WAITT rs, simm16` | I | block until TIME has reached rs + simm16 |
| 0x3D | `WATCH imm` | I | configure watcher: pin = imm[4:0], cond = imm[6:5], enable = imm[7]; clears pending event |
| 0x3E | `WAITE rd, rs` | R | block for watcher event; rd = event timestamp. If rs != r0 and TIME reaches rs first: rd = TIME, TO = 1 |
| 0x3F | `WAITP rd, rs, imm` | I | one-shot: arm watcher (pin imm[4:0], cond imm[6:5]), then as `WAITE`, then disable watcher |
| 0x1D.0 | `SCFG u, rs` | R | serializer u (= f) config = rs |
| 0x1D.1 | `SPER u, rs` | R | serializer period = rs (24.8 fixed point cycles/bit) |
| 0x1D.2 | `SSTART u, rs` | R | anchor timeline at t0 = rs and start (timeline mode) / enable (clocked mode) |
| 0x1D.3 | `SOUT u, rs, nbits` | I | queue nbits (imm[4:0]+1) of rs for transmission (blocks while the holding register is full) |
| 0x1D.4 | `SIN rd, u, nbits` | I | receive: arm RX word length nbits (imm[4:0]+1) on first use; block until a word is available; rd = word |
| 0x1D.5 | `SSTAT rd, u` | R | rd = serializer status (see 4.7) |
| 0x1D.6 | `SSTOP u` | R | stop serializer u, flush buffers, release its pins to POUT |
| 0x1E.0 | `CRCCFG rs` | R | CRC config: width−1 = rs[4:0], refin = rs[8] |
| 0x1E.1 | `CRCINIT rs` | R | CRC value = rs (right-aligned, width bits) |
| 0x1E.2 | `CRCPOLY rs` | R | CRC polynomial = rs (right-aligned, width bits, implicit top bit omitted), aligned at the width in force when it executes: change the width, then write the polynomial (4.8) |
| 0x1E.3 | `CRCFEED rs, n` | I | feed n = imm[3:0] (1..8; 0 feeds 1 bit, 9–15 feed 8) bits of rs; MSB-first from bit n−1 (refin=0) or LSB-first from bit 0 (refin=1) |
| 0x1E.4 | `CRCRD rd` | R | rd = current CRC value (right-aligned) |
| 0x1F.0 | `PUSH rs` / `PUSHNB rs` (f=1) | R | push rs to C2H FIFO; blocking / non-blocking (TO = 1 if full, nothing pushed) |
| 0x1F.1 | `POP rd` / `POPNB rd` (f=1) | R | pop from H2C FIFO into rd; blocking / non-blocking (TO = 1 if empty, rd = 0) |
| 0x1F.2 | `SIGSET mask8` | I | set inter-thread signal flags imm[7:0] |
| 0x1F.3 | `SIGCLR mask8` | I | clear signal flags imm[7:0] |
| 0x1F.4 | `WAITSIG mask8` / `WAITSIGC mask8` (f=1) | I | block until any flag in imm[7:0] is set; f=1 also clears those flags atomically on completion |
| 0x1F.5 | `IRQ mask8` | I | set host flags imm[7:0] (visible in `FLAGS` CSR, may drive the IRQ pin) |
| 0x1F.6 | `RDSTAT rd` / `RDSTATC rd` (f=1) | R | rd = thread status word (4.8); f=1 also clears the sticky LATE bit |

Undefined opcodes (0x0F, 0x1B, 0x1C, 0x2F) execute as `NOP` and set
`STATUS.illegal` for the host. Undefined sub-opcodes of the group opcodes
(0x1D.7, 0x1E.5–7, 0x1F.7) are accepted by their unit and complete in one
slot without setting `STATUS.illegal` (the core only checks the opcode
field) and without any effect on the unit; like every unit op they write
the unit's read data to `rd`: 0 for SER and SYS, the thread's CRC value
(as `CRCRD`) for CRC. Opcode values 0x40 and above do not exist: the field
is 6 bits wide.

## 4. Semantics in detail

### 4.1 Arithmetic and logic
All ALU results are 32-bit, wrap on overflow, no flags. Shift amounts use the
low 5 bits. `SEXT rd, rs, b` copies bit `b` of `rs` into bits `31..b+1`.
`BFE` with `imm[9:5] = 31` and `imm[4:0] = 0` is identity.

### 4.2 Control flow
Branches resolve in the same slot; there is no delay slot and no penalty.
`DJNZ` decrements first, then tests. `JAL rd` with rd = r0 discards the link.
`HALT` stops the thread in this slot; `PC` points at the instruction after
`HALT`, so a host `run` restarts after it.

### 4.3 Memory
Loads and stores cost 2 slots. There is no misalignment trap. Memory is
shared; both threads and the host see a single coherent copy (one port,
sequentially consistent, one access per cycle).

### 4.4 Immediate pin operations
`OUTP`, `SETP`, `CLRP` update `POUT` at the end of the execute cycle `e`, so the
pad shows the new value from `e+1`. `PINCFG` likewise. Bits 8 and 9 of any
mask are ignored (host-owned pins).

### 4.5 Timed pin operations (the contract)
Each thread owns a FIFO of `TOQ_DEPTH = 2` timed-output entries
`{t, val[15:0], mask[15:0]}`. `OUTT`, `SETPT`, `CLRPT` append an entry
(blocking while the FIFO is full). The head entry **fires** in the first
cycle `c` in which `signed(TIME − t) >= 0`; in that cycle
`POUT <= (POUT & ~mask) | (val & mask)` takes effect at the end of cycle `c`,
i.e. the pad shows the new value from the clock edge that ends cycle `c`
(when `TIME` becomes `t+1`). If `TIME` had already reached `t` when the entry
was appended (1.5: `t` equal to `TIME` in the append cycle included), it fires
in the append cycle's successor and sets `LATE` (1.5 gives the one exception).

Entries fire strictly in FIFO order per thread; an entry whose time is
earlier than the head's waits for the head. If both threads' heads fire in
the same cycle, both apply and thread 1's bits win where masks overlap. An
immediate pin write in the same cycle as a timed firing loses to the timed
write.

`INT rd, rs` arms a per-thread sample at `t = rs`. The sample is captured at
the end of the first cycle `c ≥` (arming cycle + 1) in which `TIME` has
reached `t` (`t` already reached in the arming cycle ⇒ late ⇒ `LATE`). The
instruction completes in the next execute cycle after capture; `rd` receives
the 24-bit `PINS` value that was current in cycle `c`. Cost ≥ 2 slots: exactly
2 when `t` is at most one cycle after the arming cycle, otherwise it completes
in `c+1` or `c+2`, whichever is an execute cycle of the thread (the arming
cycle plus an even number).

### 4.6 Watcher (edge/level capture with timestamp)
Each thread has one watcher: `{en, pin[4:0], cond[1:0]}` with state
`{pending, evt_time[31:0], overrun}`. Conditions: 0 = level low,
1 = level high, 2 = rising edge, 3 = falling edge (edges compare `PINS` in
consecutive cycles). While enabled, in each cycle where the condition holds:
if `pending` is clear, set `pending` and `evt_time = TIME`; else (edges
only) set `overrun`.

`WATCH imm` writes the config, clears `pending` and `overrun`, and completes
in one slot. `WAITE rd, rs` completes when `pending` is set (rd = `evt_time`,
`pending` cleared, `TO = 0`) or, if `rs` is not `r0` and `TIME` has reached
`rs` (rd = `TIME`, `TO = 1`). Events take priority over timeouts. `WAITP` is
`WATCH` + `WAITE` + disable, in one instruction; it re-arms on its first
attempt only. Level conditions re-trigger every cycle the level holds
(useful as "wait for pin high with timeout"); edge conditions are not
missed while the watcher is enabled (they are latched, one at a time: an edge
that arrives while one is pending sets `overrun` and is lost), which is why
`WATCH` is separate from `WAITE`.

Cycle-level rules (what the RTL does, and what the ISS models):

* The watcher evaluates its condition on the registered `PINS` vector of
  each cycle (1.4); an edge compares this cycle's vector with the previous
  cycle's. A `POUT` write executed in cycle `c` is in `PINS[15:8]` from
  cycle `c+1`, so a watcher on a `uo` pin stamps it `c+1`; on a `uio` pin
  the pad and the input synchronizer add two more cycles (`c+3`).
* `WATCH`, and the arming attempt of `WAITP`, install the configuration
  and clear `pending` and `overrun` at the end of their cycle; the condition
  is first evaluated in the next cycle, which is the earliest event time.
* A `WAITE` or `WAITP` that completes in cycle `c`, by event or by timeout,
  clears `pending` at the end of `c`, and a condition holding in `c` itself
  is not latched. When the consumed event was still pending in `c`, a
  coincident edge sets `overrun` instead; a level condition simply
  re-triggers in `c+1`.
* `WAITP` clears `en` at the end of its completing cycle; `pin` and `cond`
  keep their values.
* `INT` captures the same registered `PINS` vector (4.5), and the
  serializers sample it too: a `POUT` write and a capture or sample in the
  same cycle do not see each other.

`TO` is written by `WAITE`, `WAITP`, `PUSHNB` and `POPNB`, and is read by
`BTO/BNTO`. No other instruction changes it; in particular `SIN` leaves `TO`
as it was (the serializer unit never writes the flag).

### 4.7 Serializers (SER0, SER1)
Configuration word (`SCFG`):

| Bits | Field | Meaning |
|---|---|---|
| `[4:0]` | `out_pin` | pin-space index of TX data (0..15; 16..31 reserved, undefined) |
| `[9:5]` | `in_pin` | pin-space index of RX data (0..23) |
| `[14:10]` | `clk_pin` | clock pin: output if `clk_gen`, input if `clk_src=1` |
| `[15]` | `tx_en` | connect the transmitter to `out_pin` (SER drives it, overriding `POUT`); the transmitter runs either way; in master mode it also selects what runs the clock (cycle-level rules below) |
| `[16]` | `rx_en` | enable receiver |
| `[17]` | `clk_src` | 0 = internal timeline (period-based), 1 = external clock on `clk_pin` |
| `[18]` | `clk_gen` | drive `clk_pin` with the generated bit clock (SPI master) |
| `[19]` | `cpol` | idle clock level |
| `[20]` | `cpha` | 0: sample on leading edge, drive on trailing; 1: drive on leading, sample on trailing |
| `[21]` | `msb_first` | bit order within a word, applied bit by bit (cycle-level rules below) |
| `[23:22]` | `linecode` | 0 NRZ, 1 NRZI (0 ⇒ transition, 1 ⇒ hold; USB), 2 Manchester (IEEE 802.3: 0 = high→low, 1 = low→high), 3 Manchester inverted |
| `[24]` | `diff` | also drive pin `out_pin+1` with the complement of `out_pin` |
| `[25]` | `idle` | level driven on `out_pin` when the transmitter is idle |
| `[31:26]` | – | reserved, write 0 |

Reset: the configuration word is 0 (LSB first, NRZ, internal timeline,
cpol 0, cpha 0, idle 0; `tx_en`, `rx_en` and `clk_gen` clear, so the unit
claims no pin), the period 0 and the unit stopped. Only `SCFG` writes the
configuration, apart from `SSTOP`, which clears `tx_en`, `rx_en` and
`clk_gen` (below) and leaves the other bits, `msb_first` included; the host
boot, starting threads and a thread reset leave it as it is, so a unit used
before its first `SCFG` runs with this one.

Period (`SPER`): 24.8 fixed-point cycles per bit; must be ≥ 2.0 for TX,
≥ 2.0 for RX (≥ 4.0 for Manchester). Timeline: after `SSTART u, t0`, bit
boundary `k` is at `T_k = t0 + floor(k * period)` (fraction accumulated).
Mid-bit for Manchester is `T_k + floor(period/2)`.
The floor is not enforced, and no value is clamped or flagged: `SPER` is used
as written. A transmitter at 1.0, 1.5 or 1.8984 follows the `T_k` rule, a bit
per boundary and back to back; a period below 1.0 (0.5 measured) gives the
waveform of 1.0, since at most one boundary is processed per cycle; a receiver
whose timeline starts 3 cycles after a pad-pin sender's reads the word at those
periods. Periods below 2.0 stay outside the contract.

Transmit (timeline): at `T_k` the output takes bit `k` (NRZ), toggles if bit
`k` is 0 (NRZI), or takes `~bit` with `bit` at mid-bit (Manchester). When no
word is loaded at a boundary, the output goes to `idle` (NRZ/Manchester) or
holds (NRZI) and `underrun` is set if a word had been sent since start.
Transmit (clocked / master): SPI semantics per `cpol`/`cpha`; with `cpha=0`
the first bit is driven as soon as the word is loaded.

Receive: `SIN` on an idle receiver latches `nbits` and arms it. Samples are
taken at `T_k` (timeline) or at the sampling clock edge (clocked). Words are
assembled back-to-back until `SSTOP`; each completed word is moved to the
result register if it is free, else dropped and `overrun` set. The receiver
commits the sampled line level for NRZ and NRZI alike: NRZI is a
transmit-side line code, and a receiver decodes it in software (XOR of
neighbouring bits). Manchester RX samples at `T_k + period/4` and
`T_k + 3·period/4`; the bit is the second sample (inverted for linecode 3);
`viol` is set if both samples are equal.

Cycle-level rules (what the RTL does, and what the ISS models):

* `SCFG`, `SPER`, `SSTART` and `SSTOP`, a word written by `SOUT`, and an
  arming or a pop by `SIN` take effect from the cycle after the instruction
  executes; a bit boundary or sampling event in that same cycle still sees
  the previous configuration and state. So a word that completes in the
  cycle a `SIN` pops the result register finds it still full: the word is
  dropped and `overrun` set. The mid-bit and quarter-bit events of a cell
  are fixed when the cell starts, so a period change moves only later
  cells.
* Bit order is applied bit by bit, with the `msb_first` in force when the
  bit is sent or committed: the k-th bit of a word (k = 0 first) is bit
  `msb_first ? nbits-1-k : k` of the word register. A received bit is
  written at that index; the receive register is cleared only by the
  arming `SIN`, not when a word completes, and a completed word is the
  whole register, so after a mid-word change of `msb_first` the bits
  already received stay where they are and positions not written in the
  current word keep the previous word's bits (0 after the arm). A word
  being sent is held unshifted from its load to its last bit and each bit
  is read at that index, so after a mid-word change the rest of the word is
  sent from the other end: some bits are sent twice and others not at all.
* The serializer's line and clock levels, like `POUT`, are registers updated
  at the end of the cycle of the event, so the pad changes in the next cycle
  and, through the two-flop input synchronizer, `PINS` (`INP`, `INT`, the
  watcher, a receiver on the same pin) sees it three cycles after the event.
  This holds on pins 0..7 while the pin is driven (`DIR` or `OD` set). On pins
  8..15 `PINS` shows `POUT` (1.4), not the serializer's level: `INP`, `INT`,
  the watcher and a receiver with `in_pin` on such a pin never see it, so a
  serializer cannot be looped back inside the chip on them. To read a
  serializer's output back, transmit on a pin in 0..7, or wire the pad to a
  `ui_in` pin (16..23) and read that pin.
* In master mode `tx_en` selects what runs the generated clock: with
  `tx_en` set it runs only while a word is in flight; with `tx_en` clear (a
  receive-only unit) only while an `rx_en` receiver is armed, from the
  cycle after the arming `SIN`, whatever the transmitter does. So a
  master's word sent with `tx_en` clear goes out with no clock (unless an
  `rx_en` receiver is armed), and with `tx_en` set an armed receiver gets
  no clock between words; the unit itself samples at its timeline events
  (boundaries for cpha 0, half-bits for cpha 1) whether or not the clock
  runs. A word stays in flight until its last bit has been sampled; a
  master never sets `underrun`, a slave sets it when a word ends with no
  successor loaded.
* In slave mode a clock edge is a change of `PINS[clk_pin]` from the
  previous cycle. Every unit records that level every cycle, in every mode,
  running or not (from the `clk_pin` in force then), so a unit switched to
  slave mode by `SCFG` sees an edge only if the level changed from the
  cycle before.
* `tx_en` connects the transmitter to its pins and, in master mode,
  selects the clock's gate (above); the transmitter runs either way. With
  `tx_en` clear a started unit still loads its words (a `SOUT` waits for
  the holding register as usual), sends them unseen, keeps its line level
  and, in timeline and slave mode, sets `underrun`, so clearing `tx_en` in
  the middle of a word does not pause the word, and the pin shows the line
  again from the cycle after the `SCFG` that sets it.
* The transmitter has one word register for all modes. An `SCFG` that
  switches between timeline, master and slave with a word in flight does
  not end or restart the word: the new mode sends the rest from the word's
  current position by its own rules, and the holding register loads only
  once the word has ended. A timeline word ends at the boundary of its last
  bit. A clocked word ends at the drive edge after as many sample edges as
  it has bits, counted from its load (timeline boundaries do not count),
  so after the last bit of a word switched from timeline to a clocked mode
  the line carries, at each further drive edge, bit `nbits` of the word
  register (LSB first) or bit 31 (MSB first); a 32-bit word, whose 5-bit
  position wraps, repeats its own first bits. A clocked word whose bits
  have all been driven, switched to timeline, is not ended by the
  boundaries: until `SSTOP` it sends that bit at every boundary, or, once
  its last bit has also been sampled, goes to `idle` (NRZ/Manchester) or
  holds (NRZI) (a 32-bit word not yet fully
  sampled is sent again, whole, and then ends). Stop the unit before
  changing its mode.
* A Manchester half-bit sends the second half of the bit of the unit's
  last transmit event (a timeline boundary, or a drive edge while the unit
  was in a clocked mode), or `idle` if that event sent no bit. `SSTART`
  and `SSTOP` clear that record, so a half-bit before the next transmit
  event drives `idle`.
* `SSTOP` clears `tx_en`, `rx_en` and `clk_gen` (releasing the pins), the
  holding register, an unread received word and every sticky status flag.
* An armed receiver keeps sampling on its commit events until `SSTOP`, also
  after `rx_en` is cleared by a later `SCFG`; `rx_en` gates the Manchester
  receive path and the clock of a receive-only master.
* In clocked modes the data line after a word's last bit, and before that
  bit has been sampled, is not defined: an extra drive edge there shows bit
  `nbits` of the word register (LSB first) or bit 31 (MSB first), and a
  32-bit word's own first bits again. `tx_bits_left` (the bits not yet
  driven) comes from a 5-bit position counter, which the drive of a 32-bit
  word's last bit wraps: from that drive until the word ends (at the first
  drive edge after its last bit is sampled, or `SSTOP`) it reads 32, or
  31, 30, ... after each further drive edge before the sample; a shorter
  word reads 0 there. Keep the clock's edges within the word, or stop the
  unit, before reconfiguring.

Double buffering: `SOUT` writes a holding register; the shifter loads it
when the previous word ends, giving gapless streams if software keeps up.

Status word (`SSTAT`):

| Bits | Field |
|---|---|
| `[0]` | `rx_valid` (a word is waiting) |
| `[1]` | `rx_overrun` (sticky, cleared by `SSTOP`) |
| `[2]` | `tx_busy` (bits still shifting) |
| `[3]` | `hold_full` |
| `[4]` | `running` (started) |
| `[5]` | `tx_underrun` (sticky) |
| `[6]` | `manch_viol` (sticky) |
| `[15:8]` | `tx_bits_left` |
| `[23:16]` | `rx_bits_left` |

### 4.8 CRC (per thread)
State: `crc` (32, left-aligned internally), `poly`, `width`, `refin`. One
bit step: `fb = crc_msb ^ bit; crc = (crc << 1) ^ (fb ? poly : 0)`.
`CRCFEED rs, n` performs `n` steps in one slot (n = imm[3:0], 0 taken as
1 and 9–15 as 8). `CRCRD` returns the right-aligned `width`-bit value;
apply `BREV`/`SRLI` and XOR-out in software for reflected-output CRCs.
`CRCINIT` and `CRCPOLY` left-align their operand at the width in force
when they execute (`crc`, `poly` = `rs << (32 - width)`, 32 bits).
`CRCCFG` changes only `width` and `refin`: it moves the window `CRCRD`
reads over the 32-bit register (bits below a narrower window stay and
feeds shift them into it) and does not re-align a polynomial written
before it: after a wider `CRCCFG` it sits in the top bits of the new
window (shifted up by the width difference), after a narrower one its low
bits, or all of it, sit below the window, where feeds carry their effect
up into it. Change the width, then write the polynomial. Reset: width 32,
poly 0, value 0, refin 0.

### 4.9 Host FIFOs, signals, flags
* `C2H` (core→host) and `H2C` (host→core) FIFOs: 4 entries x 32 bits each,
  shared by both threads. Blocking `PUSH`/`POP` stall while full/empty.
* 8 inter-thread signal flags (`SIGSET/SIGCLR/WAITSIG`). `WAITSIGC` clears
  exactly the flags it waited on, atomically with completion.
* 8 host flags set by `IRQ`, cleared by the host (write-1-to-clear); the
  IRQ pad is the OR of (host flags & IRQ_MASK[7:0]) | (C2H non-empty &
  IRQ_MASK[8]) | (any halted & IRQ_MASK[9]).

### 4.10 Thread status word (`RDSTAT`)
| Bits | Field |
|---|---|
| `[0]` | thread id |
| `[1]` | `TO` |
| `[2]` | `LATE` (sticky) |
| `[3]` | watcher `pending` |
| `[4]` | watcher `overrun` |
| `[7:5]` | C2H fill level (0..4) |
| `[10:8]` | H2C fill level (0..4) |
| `[11]` | other thread active (its `run` bit set and it has not halted) |
| `[19:12]` | signal flags |
| `[21:20]` | timed-output FIFO fill level (0..2) |
| `[31:22]` | 0 |

## 5. Timing of a program (worked example: UART TX, 8N1)

```
; r1 = byte, r2 = period (cycles per bit), r3 = time cursor, TX on pin 10
        setp    0x0400               ; line idle high
        ori     r4, r1, 0x100        ; frame = {stop=1, data, start=0}
        slli    r4, r4, 11           ; start bit (0) lands at bit 10 = the pin position
        rdtime  r3
        addi    r3, r3, 600          ; idle high for > 1 bit before the first start bit
        li      r5, 10               ; 10 bits
loop:   outt    r4, r3, 0x0400       ; pin 10 <- bit 10 of r4: fires at TIME == r3, pad from r3 + 1
        srli    r4, r4, 1
        add     r3, r3, r2           ; next edge time
        djnz    r5, loop
        waitt   r3, 0                ; wait for the stop bit to complete
```
`OUTT`/`OUTP` take the value bits at the *same positions* as the mask, so a
shift register must be aligned to the pin (`slli r4, r4, 11` above); the
broadcast forms `OUTPB`/`OUTTB` (f = 1) instead copy bit 0 of `rs` to every
masked pin, so the same loop works unshifted and can drive several pins with
one bit.
Each `OUTT` fires in the exact cycle in `r3` (the pad shows it from the next cycle, 4.5); the loop's 4 instructions
(8 clocks) are far shorter than any bit period, so the timed-output FIFO
never fills. The same byte with the serializer is one `SOUT`.

## 6. Assembler pseudo-instructions
| Pseudo | Expansion |
|---|---|
| `li rd, imm32` | `LUI`+`ORI` or `ADDI rd, r0, imm` / `ORI rd, r0, imm` |
| `mov rd, rs` | `ADD rd, rs, r0` |
| `not rd, rs` | `SUB rd, r0, rs` then `ADDI rd, rd, -1` |
| `neg rd, rs` | `SUB rd, r0, rs` |
| `inc/dec rd` | `ADDI rd, rd, ±1` |
| `b label` | `BEQ r0, r0, label` |
| `bz rs, label` / `bnz rs, label` | `BEQ/BNE rs, r0, label` |
| `call label` | `JAL r7, label` |
| `ret` | `JR r7` |
| `wait imm` | not a pseudo-instruction: `WAITT` needs a register, so the assembler rejects it with a message; write `rdtime rX` then `waitt rX, imm` |
| `halt` | `HALT 0` |
