; uart_rx.s — 8N1 UART receiver on pin 19 using the watcher to timestamp the start
; bit and serializer 0 (RX, timeline mode) anchored at the centre of the start bit.
; Received bytes are pushed to the C2H FIFO. Framing errors push 0x100|byte.
; Stops after receiving 0x04 (EOT).
.include "fw/lib/tempo.inc"
.equ HALF_BIT, 217                       ; 434/2 at 115200, 50 MHz
        li      r1, S_RXEN | (PIN_UI3 << S_INPIN)
        scfg    0, r1
        li      r1, UART_115200
        sper    0, r1
        li      r6, 4                    ; EOT
byte:   waitp   r2, r0, PIN_UI3, W_FALL  ; one-shot: arm now, r2 = cycle of the start-bit edge
                                         ; (a persistent watcher would latch data-bit edges)
        addi    r2, r2, HALF_BIT         ; centre of the start bit
        sstart  0, r2
        sin     r3, 0, 10                ; start + 8 data + stop, LSB first
        sstop   0
        bbs     r3, 0, ferr              ; start bit must be 0
        bbc     r3, 9, ferr              ; stop bit must be 1
        srli    r3, r3, 1
        andi    r3, r3, 0xFF
        push    r3
        beq     r3, r6, done
        b       byte
ferr:   srli    r3, r3, 1
        andi    r3, r3, 0xFF
        ori     r3, r3, 0x100
        push    r3
        b       byte
done:   halt    0
