; uart_tx_bitbang.s -- smoke program for tools/tempo (NOT fw/examples).
;
; Bit-bangs a single byte out over pin 10 as 8N1 UART, following the
; timed-output pattern from ISA.md section 5 (v0.1.2: the frame is
; pre-shifted with `slli r4, r4, 11` so bit 10 lands on the pin position,
; since OUTT takes value bits at the same positions as its mask).
;
; Inputs (set by the test harness before running):
;   r1 = byte to transmit
;   r2 = period in cycles/bit (e.g. 434 for ~115200 baud @ 50 MHz)
;
; On completion: HALT 0.

.equ TX_MASK, 0x0400            ; pin 10

        setp    TX_MASK              ; idle high
        ori     r4, r1, 0x100        ; frame = {stop=1, data, start=0}
        slli    r4, r4, 11           ; start bit lands at bit 10 = pin position
        rdtime  r3
        addi    r3, r3, 600          ; idle > 1 bit before the first start bit
        li      r5, 10                ; 10 bits: start + 8 data + stop
loop:   outt    r4, r3, TX_MASK      ; pin 10 <- bit 10 of r4 at TIME == r3
        srli    r4, r4, 1
        add     r3, r3, r2
        djnz    r5, loop
        waitt   r3, 0                ; wait for the stop bit to complete
        halt    0
