; fifo_echo.s — pop words from the host, add 1, push back. Halts on word 0xFFFFFFFF.
        li      r3, -1
loop:   pop     r1
        beq     r1, r3, done
        addi    r1, r1, 1
        push    r1
        b       loop
done:   halt    0
