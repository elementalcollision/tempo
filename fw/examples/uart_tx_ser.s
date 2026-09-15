; uart_tx_ser.s — 8N1 UART transmitter on pin 10 using serializer 0 in timeline
; mode (NRZ, LSB first, idle high, fractional period). Bytes from the H2C FIFO;
; a word >= 0x100 terminates. Frames are 10 bits: start(0), 8 data, stop(1).
.include "fw/lib/tempo.inc"
        li      r1, S_TXEN | S_IDLE1 | (PIN_UO2 << S_OUTPIN)
        scfg    0, r1
        li      r1, UART_115200
        sper    0, r1
        rdtime  r2
        addi    r2, r2, 64
        sstart  0, r2                   ; timeline anchored at r2
next:   pop     r1
        srli    r3, r1, 8
        bnz     r3, drain
        ori     r1, r1, 0x100           ; stop bit
        slli    r1, r1, 1               ; start bit
        sout    0, r1, 10               ; blocks while the holding register is full
        b       next
drain:  sstat   r1, 0
        bbs     r1, SS_TXBUSY, drain
        bbs     r1, SS_HOLDFULL, drain
        halt    0
