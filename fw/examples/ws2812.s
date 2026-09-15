; ws2812.s — WS2812 "NeoPixel" driver on pin 10 using timed pulses.
; 800 kHz: bit period 62/63 cycles (1.25 us), '0' = 20 cycles high, '1' = 40 cycles high.
; H2C words: 24-bit GRB values, MSB first; word 0xFFFFFFFF ends the frame (latch) and halts.
.include "fw/lib/tempo.inc"
.equ PIN_M, 1<<PIN_UO2
.equ T0H, 20
.equ T1H, 40
.equ PER, 62

        clrp    PIN_M
        rdtime  r3
        addi    r3, r3, 64
        li      r6, -1
led:    pop     r1
        beq     r1, r6, latch
        slli    r1, r1, 8              ; bit 23 -> bit 31
        li      r2, 24
bit:    setpt   r3, PIN_M
        bbs     r1, 31, one
        addi    r4, r3, T0H
        b       fall
one:    addi    r4, r3, T1H
fall:   clrpt   r4, PIN_M
        addi    r3, r3, PER
        slli    r1, r1, 1
        djnz    r2, bit
        b       led
latch:  addi    r3, r3, 3000           ; > 50 us low = latch
        waitt   r3, 0
        halt    0
