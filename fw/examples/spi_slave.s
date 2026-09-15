; spi_slave.s — SPI slave (mode selectable) using serializer 0 in clocked mode.
; Pins: CS = uio[0] (input, pin 0), MOSI = uio[1] (input, pin 1), MISO = uio[2]
; (output, pin 2), SCK = uio[3] (input, pin 3). Config word first from H2C:
; c[0] = CPOL, c[1] = CPHA, c[2] = MSB first. Then the H2C FIFO holds bytes to
; transmit (the host keeps it topped up); when it is empty 0xFF is sent.
; Every received byte is pushed to C2H; receiving 0x04 halts with code 0.
.include "fw/lib/tempo.inc"
.equ MISO_M, 1<<PIN_UIO2

        pop     r1                     ; config
        li      r4, S_TXEN | S_RXEN | S_CLKSRC_EXT | (PIN_UIO2 << S_OUTPIN) | (PIN_UIO1 << S_INPIN) | (PIN_UIO3 << S_CLKPIN)
        bbc     r1, 0, s_no_cpol
        lui     r5, %hi(S_CPOL)
        or      r4, r4, r5
s_no_cpol:
        bbc     r1, 1, s_no_cpha
        lui     r5, %hi(S_CPHA)
        or      r4, r4, r5
s_no_cpha:
        bbc     r1, 2, s_no_msb
        lui     r5, %hi(S_MSB)
        or      r4, r4, r5
s_no_msb:
        scfg    0, r4
        li      r1, MISO_M             ; MISO is our only output
        pincfg  r1
        sstart  0, r0                  ; clocked mode: just enable
        li      r6, 4                  ; EOT
        popnb   r2                     ; first byte to send (0xFF if none)
        bnto    first_ok
        li      r2, 0xFF
first_ok:
        sout    0, r2, 8
loop:   popnb   r2
        bnto    have
        li      r2, 0xFF
have:   sout    0, r2, 8               ; queue next TX byte (blocks while hold full)
        sin     r3, 0, 8               ; wait for a received byte
        push    r3
        bne     r3, r6, loop
        halt    0
