; la.s — two-channel timestamped logic analyser (hardware-debugging demo).
;
; Each thread records every edge on one pin with the cycle-exact timestamp of
; the watcher (20 ns at 50 MHz) plus a snapshot of all 24 pins taken right after
; the edge, into its own ring buffer in the SRAM. The host streams the rings
; out over SPI while the capture runs (READ_MEM, then WRITE_MEM of the tail),
; or reads them afterwards; the chip never stops capturing. This is the
; Glasgow-style "capture in the FPGA, decode on the host" split: the program
; is 40 instructions per channel, the decoders are Python on the host side
; (tools/tempo/la.py: ring streaming, UART, SPI, pulse widths).
;
; Record (2 words): [timestamp] [flags(31:24) | pins(23:0)]
;   bit 31 = INEXACT: the edge happened before the watcher was re-armed for it
;            (an edge closer than ~12 cycles to the previous one on the same
;            channel); the timestamp is then the re-arm time, not the edge's
;   bit 30 = level after the edge (1 = rising edge, 0 = falling edge)
;   pins   = PINS[23:0] about 4-6 cycles after the edge (the channel pin itself
;            and, e.g., a data line at a clock edge)
; Records of one channel alternate rising/falling; nothing is ever mis-ordered:
; an edge the thread could not time exactly is still recorded, flagged.
;
; Memory map (byte addresses): ring n = RECS records at RINGn; HEADn (written
; by the thread) and TAILn (written by the host) are record indices; the ring
; is full when (HEAD+1) mod RECS == TAIL and the record is then dropped and
; DROPn incremented. Thread 1 code is at word 0x40: the host sets PC1 = 0x40.
; Change CHn_PIN and reassemble to move a channel (any pin 0..23).
.include "fw/lib/tempo.inc"
.equ CH0_PIN,  PIN_UIO3             ; 3: e.g. SPI SCK, or a UART line
.equ CH1_PIN,  PIN_UIO0             ; 0: e.g. SPI CS_n
.equ RECS,     160                  ; records per ring (8 bytes each)
.equ RING0,    0x0200               ; 0x0200..0x06FF
.equ RING1,    0x0700               ; 0x0700..0x0BFF
.equ HEAD0,    0x0F00
.equ TAIL0,    0x0F04
.equ DROP0,    0x0F08
.equ HEAD1,    0x0F10
.equ TAIL1,    0x0F14
.equ DROP1,    0x0F18

; Per channel: r2 timestamp, r3 pins snapshot, r4 time just after the current
; arm, r5 flags of the armed edge, r6/r7 next arm time / flags, then head /
; next head, r1 temp.

; ---------------- channel 0: thread 0 ----------------
        sw      r0, [r0 + HEAD0]
        sw      r0, [r0 + TAIL0]
        sw      r0, [r0 + DROP0]
        inp     r1
        bbs     r1, CH0_PIN, c0_arm_lo   ; pin high now: the first edge is falling
c0_arm_hi:
        watch   CH0_PIN, W_HIGH          ; pin low: wait for it to go high
        rdtime  r4
        lui     r5, 0x4000               ; flags: rising
        b       c0_wait
c0_arm_lo:
        watch   CH0_PIN, W_LOW           ; pin high: wait for it to go low
        rdtime  r4
        mov     r5, r0                   ; flags: falling
c0_wait:
        waite   r2, r0                   ; r2 = first cycle the level held = the edge
        inp     r3                       ; snapshot right after the edge
        bbs     r5, 30, c0_re_lo         ; re-arm for the opposite edge first
        watch   CH0_PIN, W_HIGH
        rdtime  r6
        lui     r7, 0x4000
        b       c0_rec
c0_re_lo:
        watch   CH0_PIN, W_LOW
        rdtime  r6
        mov     r7, r0
c0_rec:
        sub     r1, r2, r4               ; edge before the arm took effect: level already held
        mov     r4, r6
        bge     r1, r0, c0_exact
        lui     r1, 0x8000
        or      r5, r5, r1               ; INEXACT
c0_exact:
        or      r3, r3, r5               ; word 1 = flags | pins
        mov     r5, r7
        lw      r6, [r0 + HEAD0]
        addi    r7, r6, 1
        addi    r1, r7, -RECS
        bne     r1, r0, c0_nowrap
        mov     r7, r0
c0_nowrap:
        lw      r1, [r0 + TAIL0]
        beq     r7, r1, c0_full
        slli    r1, r6, 3
        sw      r2, [r1 + RING0]
        sw      r3, [r1 + RING0 + 4]
        sw      r7, [r0 + HEAD0]
        b       c0_wait
c0_full:
        lw      r1, [r0 + DROP0]
        addi    r1, r1, 1
        sw      r1, [r0 + DROP0]
        b       c0_wait

; ---------------- channel 1: thread 1 (PC1 = 0x40) ----------------
.org 0x40
        sw      r0, [r0 + HEAD1]
        sw      r0, [r0 + TAIL1]
        sw      r0, [r0 + DROP1]
        inp     r1
        bbs     r1, CH1_PIN, c1_arm_lo
c1_arm_hi:
        watch   CH1_PIN, W_HIGH
        rdtime  r4
        lui     r5, 0x4000
        b       c1_wait
c1_arm_lo:
        watch   CH1_PIN, W_LOW
        rdtime  r4
        mov     r5, r0
c1_wait:
        waite   r2, r0
        inp     r3
        bbs     r5, 30, c1_re_lo
        watch   CH1_PIN, W_HIGH
        rdtime  r6
        lui     r7, 0x4000
        b       c1_rec
c1_re_lo:
        watch   CH1_PIN, W_LOW
        rdtime  r6
        mov     r7, r0
c1_rec:
        sub     r1, r2, r4
        mov     r4, r6
        bge     r1, r0, c1_exact
        lui     r1, 0x8000
        or      r5, r5, r1
c1_exact:
        or      r3, r3, r5
        mov     r5, r7
        lw      r6, [r0 + HEAD1]
        addi    r7, r6, 1
        addi    r1, r7, -RECS
        bne     r1, r0, c1_nowrap
        mov     r7, r0
c1_nowrap:
        lw      r1, [r0 + TAIL1]
        beq     r7, r1, c1_full
        slli    r1, r6, 3
        sw      r2, [r1 + RING1]
        sw      r3, [r1 + RING1 + 4]
        sw      r7, [r0 + HEAD1]
        b       c1_wait
c1_full:
        lw      r1, [r0 + DROP1]
        addi    r1, r1, 1
        sw      r1, [r0 + DROP1]
        b       c1_wait
