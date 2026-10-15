; spi_master.s — SPI master using serializer 0 in master mode.
; Pins (Pmod SPI row): CS = uio[0] (pin 0), MOSI = uio[1] (pin 1), MISO = uio[2] (pin 2),
; SCK = uio[3] (pin 3). Host protocol (H2C): descriptor d: d[7:0] = n bytes,
; d[8] = CPOL, d[9] = CPHA, d[10] = MSB first, d[31:16] = SCK period in cycles
; (integer; 0 -> 50 = 1 MHz). Then n data words. Each received byte is pushed to C2H.
; Descriptor 0xFFFFFFFF -> halt 0.
; All n TX words are popped into TXQ BEFORE CS falls, and the n received bytes are pushed to C2H AFTER CS
; rises: the clock never waits for the host, so a transfer is exact at any SCK period down to 6 cycles
; (8.3 MHz; the limit is then the slave's clock-to-out plus the 2-cycle input synchronizer), however slowly
; the host feeds H2C or drains C2H.  (In master mode the serializer keeps its timeline running while the clock
; is parked between words and an armed receiver samples at every timeline event, so a byte queued late
; silently shifts every later byte: ISA.md 4.7.  Byte k+1 is therefore queued before byte k is awaited.)
.include "fw/lib/tempo.inc"
.equ CS_M,   1<<PIN_UIO0
.equ MOSI_M, 1<<PIN_UIO1
.equ SCK_M,  1<<PIN_UIO3
.equ NREM, 0x0FF0
.equ TXQ,  0x0D00                    ; n TX bytes (n <= 255)
.equ RXQ,  0x0E00                    ; n RX bytes

        setp    CS_M                   ; CS idle high BEFORE the pin becomes an output (the other order
        li      r1, CS_M|MOSI_M|SCK_M  ; pulses CS low for two cycles at start-up: POUT resets to 0)
        pincfg  r1                     ; DIR: outputs for CS, MOSI, SCK (MISO input)
        clrp    SCK_M|MOSI_M
main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        andi    r2, r1, 0xFF
        sw      r2, [r0 + NREM]
        li      r4, 0
        bz      r2, build              ; n = 0: nothing to buffer
fillq:  pop     r5                     ; the whole TX frame, before the transfer starts
        sb      r5, [r4 + TXQ]
        inc     r4
        bne     r4, r2, fillq
build:  ; build serializer config
        li      r4, S_TXEN | S_RXEN | S_CLKGEN | (PIN_UIO1 << S_OUTPIN) | (PIN_UIO2 << S_INPIN) | (PIN_UIO3 << S_CLKPIN)
        bbc     r1, 8, no_cpol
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
no_msb: scfg    0, r4                  ; the serializer drives SCK from here on (idle = CPOL)
        ; POUT[3] = CPOL: the level SCK falls back to when SSTOP releases the pin.  Not a no-op: with
        ; CPOL = 1 and POUT[3] = 0, SSTOP would pull SCK low while CS is still low (a spurious clock edge).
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
        lw      r2, [r0 + NREM]
        bz      r2, finish
        lb      r1, [r0 + TXQ]
        sout    0, r1, 8               ; byte 0
        li      r4, 1                  ; next byte to queue
        li      r5, 0                  ; bytes received
xfer:   beq     r4, r2, rx             ; all n queued
        lb      r1, [r4 + TXQ]
        sout    0, r1, 8               ; byte k+1 is queued BEFORE byte k is awaited: the clock never parks
        inc     r4
rx:     sin     r3, 0, 8               ; full duplex: word received for this byte
        sb      r3, [r5 + RXQ]
        inc     r5
        bne     r5, r2, xfer
finish: sstat   r1, 0
        bbs     r1, SS_TXBUSY, finish
        bbs     r1, SS_HOLDFULL, finish
        sstop   0
        rdtime  r6
        addi    r6, r6, 100
        setpt   r6, CS_M               ; CS high after the last clock
        waitt   r6, 10
        lw      r2, [r0 + NREM]        ; the received bytes go to the host now
        li      r4, 0
        bz      r2, main
drain:  lb      r3, [r4 + RXQ]
        push    r3
        inc     r4
        bne     r4, r2, drain
        b       main
done:   halt    0
