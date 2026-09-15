; spi_master.s — SPI master using serializer 0 in master mode.
; Pins (Pmod SPI row): CS = uio[0] (pin 0), MOSI = uio[1] (pin 1), MISO = uio[2] (pin 2),
; SCK = uio[3] (pin 3). Host protocol (H2C): descriptor d: d[7:0] = n bytes,
; d[8] = CPOL, d[9] = CPHA, d[10] = MSB first, d[31:16] = SCK period in cycles
; (integer; 0 -> 50 = 1 MHz). Then n data words. Each received byte is pushed to C2H.
; Descriptor 0xFFFFFFFF -> halt 0.
.include "fw/lib/tempo.inc"
.equ CS_M,   1<<PIN_UIO0
.equ MOSI_M, 1<<PIN_UIO1
.equ SCK_M,  1<<PIN_UIO3
.equ NREM, 0x0FF0

        li      r1, CS_M|MOSI_M|SCK_M  ; DIR: outputs for CS, MOSI, SCK (MISO input)
        pincfg  r1
        setp    CS_M                   ; CS idle high
        clrp    SCK_M|MOSI_M
main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        andi    r2, r1, 0xFF
        sw      r2, [r0 + NREM]
        ; build serializer config
        li      r4, S_TXEN | S_RXEN | S_CLKGEN | (PIN_UIO1 << S_OUTPIN) | (PIN_UIO2 << S_INPIN) | (PIN_UIO3 << S_CLKPIN)
        bbc     r1, 8, no_cpol
        ori     r4, r4, %lo(S_CPOL)
        lui     r5, %hi(S_CPOL)
        or      r4, r4, r5
no_cpol:
        bbc     r1, 9, no_cpha
        lui     r5, %hi(S_CPHA)
        or      r4, r4, r5
no_cpha:
        bbc     r1, 10, no_msb
        lui     r5, %hi(S_MSB)
        or      r4, r4, r5
no_msb: scfg    0, r4
        ; idle clock level on the pin before the serializer takes over
        bbc     r1, 8, clk_idle_low
        setp    SCK_M
        b       clk_set
clk_idle_low:
        clrp    SCK_M
clk_set:
        bfe     r5, r1, 16, 16         ; period (cycles)
        bnz     r5, have_per
        li      r5, 50
have_per:
        slli    r5, r5, 8              ; 24.8 fixed point
        sper    0, r5
        rdtime  r6
        addi    r6, r6, 200
        clrpt   r6, CS_M               ; CS low 100 cycles before the first clock
        addi    r6, r6, 100
        sstart  0, r6
xfer:   lw      r2, [r0 + NREM]
        bz      r2, finish
        dec     r2
        sw      r2, [r0 + NREM]
        pop     r1
        sout    0, r1, 8
        sin     r3, 0, 8               ; full duplex: word received for this byte
        push    r3
        b       xfer
finish: sstat   r1, 0
        bbs     r1, SS_TXBUSY, finish
        bbs     r1, SS_HOLDFULL, finish
        sstop   0
        rdtime  r6
        addi    r6, r6, 100
        setpt   r6, CS_M               ; CS high after the last clock
        waitt   r6, 10
        b       main
done:   halt    0
