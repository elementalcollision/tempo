; uart_tx_bitbang.s — 8N1 UART transmitter on pin 10 using only timed pin writes
; (ISA.md section 5). Bytes come from the host H2C FIFO; 0x100 or higher ends.
; r6 = period in cycles (integer), r3 = time cursor.
.include "fw/lib/tempo.inc"
.equ TXPIN_MASK, 1<<PIN_UO2
        li      r6, 434                 ; 115200 baud at 50 MHz
        setp    TXPIN_MASK              ; idle high
        rdtime  r3
        addi    r3, r3, 64
next:   pop     r1
        srli    r2, r1, 8
        bnz     r2, done                ; >= 0x100 terminates
        ori     r4, r1, 0x100           ; stop bit above the data
        slli    r4, r4, 1               ; start bit (0) at LSB
        li      r5, 10
bit:    outt    r4, r3, TXPIN_MASK      ; drive bit 0 of r4 at time r3
        srli    r4, r4, 1
        add     r3, r3, r6
        djnz    r5, bit
        b       next
done:   waitt   r3, 0
        halt    0
