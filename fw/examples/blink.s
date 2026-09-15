; blink.s — toggle pin 10 with exact 1000-cycle half periods using timed writes,
; 20 toggles, then halt 0. Demonstrates SETPT/CLRPT and the timed-output FIFO.
.include "fw/lib/tempo.inc"
        rdtime  r1
        addi    r1, r1, 32          ; first edge in the near future
        li      r2, 10              ; 10 periods
loop:   setpt   r1, 1<<PIN_UO2      ; high at r1
        addi    r1, r1, 1000
        clrpt   r1, 1<<PIN_UO2      ; low at r1+1000
        addi    r1, r1, 1000
        djnz    r2, loop
        waitt   r1, 0
        halt    0
