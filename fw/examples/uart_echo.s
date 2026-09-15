; uart_echo.s — full-duplex UART echo: thread 0 receives on pin 19 into a ring
; buffer in memory, thread 1 transmits from the ring on pin 10. Both run forever;
; the host stops them. Ring: 64 bytes at RING; head (write index) at HEAD,
; tail at TAIL (word each). Thread 1 starts at .org 0x200 (host sets PC1).
.include "fw/lib/tempo.inc"
.equ RING, 0x0F00
.equ HEAD, 0x0FC0
.equ TAIL, 0x0FC4
.equ HALF_BIT, 217

; ---------------- thread 0: receiver ----------------
        sw      r0, [r0 + HEAD]
        sw      r0, [r0 + TAIL]
        li      r1, S_RXEN | (PIN_UI3 << S_INPIN)
        scfg    0, r1
        li      r1, UART_115200
        sper    0, r1
rx:     waitp   r2, r0, PIN_UI3, W_FALL  ; one-shot arm + wait for the start bit
        addi    r2, r2, HALF_BIT
        sstart  0, r2
        sin     r3, 0, 10
        sstop   0
        bbs     r3, 0, rx                ; bad start bit: drop
        srli    r3, r3, 1
        andi    r3, r3, 0xFF
        lw      r4, [r0 + HEAD]
        li      r5, RING
        add     r5, r5, r4
        sb      r3, [r5]
        addi    r4, r4, 1
        andi    r4, r4, 63
        sw      r4, [r0 + HEAD]
        b       rx

; ---------------- thread 1: transmitter ----------------
.org 0x200
        li      r1, S_TXEN | S_IDLE1 | (PIN_UO2 << S_OUTPIN)
        scfg    1, r1
        li      r1, UART_115200
        sper    1, r1
        rdtime  r2
        addi    r2, r2, 64
        sstart  1, r2
tx:     lw      r4, [r0 + TAIL]
        lw      r5, [r0 + HEAD]
        beq     r4, r5, tx               ; empty: spin (could WAITT to save slots)
        li      r6, RING
        add     r6, r6, r4
        lb      r3, [r6]
        ori     r3, r3, 0x100
        slli    r3, r3, 1
        sout    1, r3, 10
        addi    r4, r4, 1
        andi    r4, r4, 63
        sw      r4, [r0 + TAIL]
        b       tx
