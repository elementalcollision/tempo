# TEMPO Host Interface — v0.1

The host talks to TEMPO over a 4-wire SPI slave port plus an IRQ line.
All multi-byte values are **little-endian** unless stated. SPI mode 0
(CPOL=0, CPHA=0), MSB first, `CS_n` active low, byte granular. The slave
samples MOSI on the rising SCK edge and drives MISO on the falling edge.
SCK must be ≤ core clock / 6.

> **Erratum (2026-10-17), MISO timing as built.** `tempo_host.v` does not
> drive MISO on the falling edge: it changes MISO a few core clocks (about
> 3) *after each rising SCK edge* and holds it until the next rising edge
> (`NOTES-host.md` §1). A master therefore samples MISO **at or before the
> rising SCK edge** (set MOSI, wait, sample MISO, raise SCK, wait, lower
> SCK: `test/tempo_tb/spi_host.py`, `tools/tempo/rp2040_host.py`). Sampling
> after the rising edge (the falling edge included) reads every bit one
> position late, or races the change at SCK = clk/6 (the ID comes back
> `A8 8A 9A A0`, not `TEMP`). The rest of this
> section stands: SCK ≤ core clock / 6, and CS_n high between transactions
> (the RP2040 driver holds it high for half an SCK period, 2 µs by default;
> the RTL's own minimum was not measured).

| TT pin | Signal |
|---|---|
| `ui_in[0]` | SCK |
| `ui_in[1]` | CS_n |
| `ui_in[2]` | MOSI |
| `uo_out[0]` | MISO |
| `uo_out[1]` | IRQ |

## 1. Transactions

A transaction is one CS_n-low interval. Byte 0 is the command. While CS_n
is high MISO drives 0.

| Cmd | Name | Host sends after cmd | Slave returns |
|---|---|---|---|
| 0x00 | `NOP` | – | 0x00... |
| 0x01 | `WRITE_MEM` | `addr_lo, addr_hi` (byte address, bits 1:0 ignored), then words (4 bytes each); address auto-increments by 4 | – |
| 0x02 | `READ_MEM` | `addr_lo, addr_hi`, one dummy byte, then clock out words | word bytes starting after the dummy byte, auto-increment |
| 0x03 | `WRITE_CSR` | `idx`, 4 data bytes | – |
| 0x04 | `READ_CSR` | `idx`, one dummy byte, 4 clocks of bytes | 4 data bytes |
| 0x05 | `PUSH` | words (4 bytes each) → H2C FIFO; a word that finds the FIFO full is dropped and `STATUS.h2c_ovf` set | – |
| 0x06 | `POP` | one dummy byte, then clock out bytes | the byte after the dummy byte = C2H fill level `n` (0..4), then `n` words (4 bytes each); each word is popped when its 4th byte has been shifted out. Sequence on MOSI: `06 00 00 [4 bytes] ...`; MISO: `-- -- n w0[0] w0[1] w0[2] w0[3] w1[0] ...` |
| 0x07 | `STATUS` | clock out 4 bytes | `STATUS` CSR value (no index byte) |
| 0x08 | `ID` | clock out 4 bytes | `0x54 0x45 0x4D 0x50` ("TEMP") |

Memory writes are performed as soon as the 4th byte of a word arrives.
Memory reads: the slave fetches word 0 during the dummy byte and
prefetches word `k+1` while shifting word `k`. Both use the arbiter's
host port (at most 16 + 1 cycles of latency).

## 2. CSR map

| idx | Name | R/W | Bits |
|---|---|---|---|
| 0x00 | `ID` | R | 0x504D4554 ("TEMP" little-endian) |
| 0x01 | `VERSION` | R | `[7:0]` minor, `[15:8]` major, `[31:16]` build id |
| 0x02 | `CTRL` | R/W | `[0]` run0, `[1]` run1 (level; writing 1 also pulses `resume`), `[4]` step0, `[5]` step1 (pulse), `[8]` rst0, `[9]` rst1 (pulse: thread reset, `run` for that thread cleared), `[16]` time_rst (pulse), `[17]` clr_illegal (pulse) |
| 0x03 | `STATUS` | R | `[0]` halted0, `[1]` halted1, `[2]` run0, `[3]` run1, `[6:4]` H2C level, `[10:8]` C2H level, `[11]` h2c_ovf (sticky, cleared by reading STATUS), `[12]` illegal, `[13]` late0, `[14]` late1, `[15]` irq, `[23:16]` host flags, `[31:24]` signals |
| 0x04 | `PC0` | R/W | thread 0 PC (word address, 10 bits); writable only while thread 0 is not running |
| 0x05 | `PC1` | R/W | thread 1 PC; also the reset vector of thread 1 (`pc_init_1`) — write it before `rst1` |
| 0x06 | `HALTCODE` | R | `[7:0]` thread 0, `[15:8]` thread 1 |
| 0x07 | `TIME` | R | current TIME |
| 0x08 | `PINS` | R | `[23:0]` synchronized pin vector |
| 0x09 | `POUT` | R | `[15:0]` output register |
| 0x0A | `PINCFG` | R | `[7:0]` DIR, `[15:8]` OD |
| 0x0B | `FLAGS` | R/W1C | `[7:0]` host flags set by `IRQ` |
| 0x0C | `IRQ_MASK` | R/W | `[7:0]` flag mask, `[8]` C2H non-empty, `[9]` any halted |
| 0x0D | `SIGNALS` | R | `[7:0]` inter-thread signals |
| 0x0E | `SCRATCH` | R/W | 32-bit test register |
| 0x0F | `H2C_FREE` | R | `[2:0]` free entries in H2C |
| 0x10–0x17 | `T0_R0..R7` | R | thread 0 registers (debug; valid when thread 0 is not running; reads 0 if `DEBUG_REGS=0`) |
| 0x18–0x1F | `T1_R0..R7` | R | thread 1 registers |

Unlisted indices read 0 and ignore writes.

## 3. Boot sequence (host)

1. Assert `rst_n` low ≥ 2 clocks, release.
2. `ID` → expect "TEMP".
3. `WRITE_MEM 0x0000` with the program image (word-aligned, LE).
4. Optionally `WRITE_CSR PC1 = start of thread 1 program` then `CTRL.rst1`.
5. `WRITE_CSR CTRL = run bits`.
6. Poll `STATUS` (or wait for IRQ) for `halted*`; read `HALTCODE`.
7. Exchange data with `PUSH`/`POP`.

## 4. Test-harness convention

Firmware signals success with `HALT 0` and failure with `HALT n` (n ≠ 0).
cocotb tests load a program, run, wait for `halted`, and assert
`HALTCODE == 0`, in addition to protocol-level checks.

A program may give a nonzero code a meaning of its own. `ws2812.s` halts with
`HALT 1` for "degraded, data not sent": a host word arrived too late to be
sent on time, so that LED and the ones after it were not sent and the rest of
the frame was consumed; `r5` (`T0_R5`, valid after the halt) is the number of
LEDs sent. Its tests assert `HALTCODE == 1` and `r5` for a late word.
