; i2c_master.s — I2C master on SCL = uio[2] (pin 2), SDA = uio[3] (pin 3), open drain.
; 100 kHz (H = 250 cycles half period at 50 MHz). Handles clock stretching by
; timestamping the observed SCL rising edge (WAITP level-high with timeout).
;
; Host protocol (H2C FIFO): descriptor word d: d[7:0] = address byte (addr<<1 | R/W),
; d[15:8] = n data bytes, d[16] = 1 for read. Writes: n data words follow.
; Results (C2H FIFO): reads push each byte; then a status word: 0 = OK,
; 0x100 = address NACK, 0x101 = data NACK. Descriptor 0xFFFFFFFF -> halt 0.
; halt 2 = clock-stretch timeout.
;
; Register use: r1 data/temp, r2 bit counter, r3 = time cursor ("SCL went low at r3"
; between operations), r4 timestamps / NACK flag, r5,r6 temps, r7 link.
; Subroutines clobber r1,r2,r4,r5,r6; main keeps its state in memory.
.include "fw/lib/tempo.inc"
.equ SCL, PIN_UIO2
.equ SDA, PIN_UIO3
.equ SCL_M, 1<<SCL
.equ SDA_M, 1<<SDA
.equ H, I2C_100K_HALF
.equ Q, I2C_100K_HALF/2
.equ TMO, 50000                        ; 1 ms clock-stretch timeout
.equ NREM, 0x0FF0
.equ DESC, 0x0FF4
.equ W_SCL_HIGH, W_EN|(W_HIGH<<5)|SCL

        setp    SCL_M|SDA_M            ; value high BEFORE enabling open drain: no glitch
        li      r1, (SCL_M|SDA_M) << 8 ; open-drain on SCL/SDA (OD bits [15:8])
        pincfg  r1                     ; both lines now released (pulled up)
        rdtime  r3
        addi    r3, r3, 100
main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        sw      r1, [r0 + DESC]
        bfe     r2, r1, 8, 8           ; n
        sw      r2, [r0 + NREM]
        waitt   r3, 0                  ; let the previous STOP + bus-free time complete
        rdtime  r3                     ; then re-sync the cursor (never move it backwards
        addi    r3, r3, 100            ; past queued timed writes: FIFO order would delay them)
        call    i2c_start
        lw      r1, [r0 + DESC]
        andi    r1, r1, 0xFF
        call    i2c_wbyte              ; r4 = 1 on NACK
        bnz     r4, nack_addr
        lw      r1, [r0 + DESC]
        bbs     r1, 16, rd_loop
wr_loop:
        lw      r5, [r0 + NREM]
        bz      r5, finish_ok
        dec     r5
        sw      r5, [r0 + NREM]
        pop     r1
        call    i2c_wbyte
        bnz     r4, nack_data
        b       wr_loop
rd_loop:
        lw      r5, [r0 + NREM]
        bz      r5, finish_ok
        dec     r5
        sw      r5, [r0 + NREM]
        mov     r1, r5                 ; nonzero -> ACK, zero (last byte) -> NACK
        call    i2c_rbyte
        push    r1
        b       rd_loop
finish_ok:
        call    i2c_stop
        push    r0
        b       main
nack_addr:
        call    i2c_stop
        lw      r1, [r0 + DESC]
        bbs     r1, 16, na_done        ; read descriptor: nothing queued to drain
        lw      r5, [r0 + NREM]        ; write descriptor: discard its n data words
na_drain:
        bz      r5, na_done
        pop     r1
        dec     r5
        b       na_drain
na_done:
        li      r1, 0x100
        push    r1
        b       main
nack_data:
        call    i2c_stop
        li      r1, 0x101
        push    r1
        b       main
stretch_err:
        setp    SCL_M|SDA_M
        halt    2
done:   halt    0

; ---- START condition. Precondition: bus idle (both high), r3 in the future.
; Postcondition: SCL driven low at r3.
i2c_start:
        clrpt   r3, SDA_M              ; SDA falls while SCL high
        addi    r3, r3, H
        clrpt   r3, SCL_M              ; SCL low
        ret

; ---- STOP condition. Precondition: SCL low at r3.
i2c_stop:
        addi    r3, r3, Q
        clrpt   r3, SDA_M              ; SDA low while SCL low
        addi    r3, r3, H-Q
        setpt   r3, SCL_M              ; release SCL
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH     ; r4 = time SCL observed high
        bto     stretch_err
        addi    r3, r4, H
        setpt   r3, SDA_M              ; SDA rises while SCL high = STOP
        addi    r3, r3, H              ; bus free time before the next START
        ret

; ---- Write byte r1[7:0] MSB first, then read ACK. Returns r4 = 1 if NACK.
; Precondition/postcondition: SCL low at r3.
i2c_wbyte:
        li      r2, 8
wb_bit: addi    r3, r3, Q
        bbs     r1, 7, wb_one
        clrpt   r3, SDA_M
        b       wb_clk
wb_one: setpt   r3, SDA_M
wb_clk: addi    r3, r3, H-Q
        setpt   r3, SCL_M              ; release SCL at r3
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH     ; wait for the (possibly stretched) high
        bto     stretch_err
        addi    r3, r4, H
        clrpt   r3, SCL_M              ; SCL low H after observed high
        slli    r1, r1, 1
        djnz    r2, wb_bit
        ; ACK bit: release SDA, clock, sample SDA in the middle of the high phase
        addi    r3, r3, Q
        setpt   r3, SDA_M
        addi    r3, r3, H-Q
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        addi    r3, r4, Q
        int     r4, r3                 ; sample all pins at observed_high + Q
        bfe     r4, r4, SDA, 1         ; 1 = NACK
        addi    r3, r3, H-Q
        clrpt   r3, SCL_M
        ret

; ---- Read byte. In: r1 != 0 -> send ACK, r1 == 0 -> NACK. Out: r1 = byte.
; Precondition/postcondition: SCL low at r3.
i2c_rbyte:
        sltu    r2, r0, r1             ; r2 = 1 if ACK requested
        slli    r2, r2, 8              ; flag in bit 8
        ori     r2, r2, 8              ; bit counter in [3:0]
        li      r1, 0
        addi    r3, r3, Q
        setpt   r3, SDA_M              ; release SDA so the slave can drive it
        addi    r3, r3, H-Q
rb_bit: setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        addi    r3, r4, Q
        int     r4, r3
        bfe     r4, r4, SDA, 1
        slli    r1, r1, 1
        or      r1, r1, r4
        addi    r3, r3, H-Q
        clrpt   r3, SCL_M
        addi    r3, r3, H
        dec     r2
        andi    r4, r2, 0xF
        bnz     r4, rb_bit
        ; ACK (drive SDA low) or NACK (leave released) during the 9th clock
        addi    r3, r3, Q-H            ; back to "SCL low at r3" + Q
        bbc     r2, 8, rb_nack
        clrpt   r3, SDA_M
        b       rb_ack_clk
rb_nack:
        setpt   r3, SDA_M
rb_ack_clk:
        addi    r3, r3, H-Q
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        addi    r3, r4, H
        clrpt   r3, SCL_M
        addi    r4, r3, Q
        setpt   r4, SDA_M              ; release SDA after the ACK clock
        ret
