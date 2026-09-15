; fifo_echo.s -- smoke program for tools/tempo (NOT fw/examples).
;
; Echoes words from H2C to C2H unchanged, until it pops the sentinel value
; 0xFFFFFFFF (which is consumed but not echoed), then halts.
;
; Test harness usage: host.push(...) a sequence of words ending with
; 0xFFFFFFFF, run to halt, then host.pop() the echoed words back.

.equ SENTINEL, 0xFFFFFFFF

loop:   pop     r1
        li      r2, SENTINEL
        bne     r1, r2, echo
        halt    0
echo:   push    r1
        b       loop
