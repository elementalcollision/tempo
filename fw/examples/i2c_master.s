; i2c_master.s -- I2C controller (master) on SCL = uio[2] (pin 2), SDA = uio[3] (pin 3), open drain.
; Standard-mode 100 kHz, Fast-mode 400 kHz and Fast-mode Plus 1 MHz (host-selectable per transaction), 7-bit addresses,
; clock stretching (the observed SCL rise anchors every following edge; 1 ms timeout), START / repeated START / STOP.
;
; Host protocol (H2C FIFO).  A descriptor word d (the 100 kHz, STOP-terminated descriptors of the first version are
; unchanged):
;   d[7:0]    address byte (addr << 1 | R/W)        d[15:8]  n data bytes        d[16]  1 = read
;   d[17]     NOSTOP: leave the bus held (SCL low, no STOP) after this transaction; the NEXT descriptor then begins with a
;             repeated START instead of a START (write pointer + NOSTOP, then read = the usual combined transfer).
;             A NACK ends the transaction with a STOP whatever d[17] says.
;   d[19:18]  rate: 0 = 100 kHz (low 250, high 253 clocks), 1 = 400 kHz (low 70, high 55), 2 = 1 MHz (low 28, high 22),
;             3 = custom: the NEXT H2C word t gives QD = t[7:0] (SCL low = 2*QD clocks, SDA moves QD after the fall) and
;             HH = t[15:8] (SCL falls HH clocks after the OBSERVED rise, so the high phase is HH + 3 clocks)
;   d[31:20]  0 (reserved).   d = 0xFFFFFFFF   halt 0 (a held bus gets its STOP first)
;   A write descriptor is followed by n data words (bytes in [7:0]).  A read needs n >= 1 (after the address ACK the target
;   already drives its first data bit).  A held bus is released by the next descriptor without NOSTOP (a write with n = 0 is
;   an address probe: Sr, address, STOP) or by halt 0.  Custom timing words need 1 <= QD <= HH (the ACK and read-bit sample is
;   taken QD after the observed rise, the fall comes HH after it); a timing the thread cannot keep is reported as LATE (0x200).
; Results (C2H FIFO): a read pushes each byte; then ONE status word per descriptor: 0 = OK, 0x100 = address NACK,
; 0x101 = data NACK (the unsent data words of a NACKed write are discarded), plus 0x200 if the thread fell behind the
; schedule during it (RDSTAT LATE: the wire timing may be off).  halt 2 = clock-stretch timeout (no status word).
;
; Timing (cycles of 50 MHz; QD = half the SCL low phase, HH = cursor offset after the observed SCL rise).  Every edge is a
; timed write at the time cursor r3:  SCL falls at C; SDA changes at C + QD; SCL is released at C + 2QD; the rise is
; observed 3 clocks later (WAITP, ISA.md 4.6); SCL falls again at (observed + HH).  So: tLOW = 2QD, tHIGH = HH + 3,
; tSU;DAT = tHD;DAT = QD, tHD;STA = 2QD, tSU;STA = tSU;STO = HH + 3, tBUF >= 2QD.  UM10204 minima (Table 11): Sm 4.7 / 4.0 us
; (235 / 200 clocks), Fm 1.3 / 0.6 us (65 / 30), Fm+ 0.5 / 0.26 us (25 / 13); the three presets meet them with margin.
; Rate changes between descriptors (each descriptor has its own rate).  LQD remembers the QD of the rate that last left the bus (a STOP
; or a held bus), LHH the HH of the held one.  tBUF = tLOW in every mode (4.7 / 1.3 / 0.5 us), so the START after a STOP comes at least
; 2 max(QD old, QD new) after it: i2c_stop leaves the cursor 2QD(old) after the STOP and bus_free adds 2 (QD new - QD old) when the next
; rate is the slower one (a Fm -> Sm change leaves >= 250 clocks, not the 70 of Fm).  A repeated START follows a held bus: its SCL low
; phase, tSU;STA and tHD;STA meet the SLOWER of the two rates, 2 max(QD), max(HH) + 3 and 2 max(QD) -- a held 100 kHz transaction
; keeps its 250-clock tLOW (the design value; UM10204 asks 235) before a 400 kHz repeated START, and a 100 kHz one after a held
; 400 kHz transaction gets its own.  A sequence at ONE rate is unchanged (the max of equal values, a delta of zero).
; Registers: r1 data, r2 bit counter / temp, r3 time cursor ("SCL falls at r3"), r4 timestamps / NACK flag,
; r5 = QD, r6 = HH, r7 link.  Subroutines clobber r1, r2, r4; main keeps its state in memory.
.include "fw/lib/tempo.inc"
.equ SCL, PIN_UIO2
.equ SDA, PIN_UIO3
.equ SCL_M, 1<<SCL
.equ SDA_M, 1<<SDA
.equ TMO, 50000                        ; 1 ms clock-stretch timeout
.equ MARGIN, 100                       ; cursor lead before a START
.equ BMARGIN, 24                       ; cursor lead after a host operation that may have blocked
.equ NREM, 0x0FF0
.equ DESC, 0x0FF4
.equ HELD, 0x0FF8                      ; 1 = the previous transaction left the bus held (NOSTOP)
.equ LQD, 0x0FE8                       ; QD of the rate that last left the bus (STOP or held); -1 before the first
.equ LHH, 0x0FE4                       ; HH of the rate that holds the bus (valid while HELD)
.equ W_SCL_HIGH, W_EN|(W_HIGH<<5)|SCL

        setp    SCL_M|SDA_M            ; value high BEFORE enabling open drain: no glitch
        li      r1, (SCL_M|SDA_M) << 8 ; open-drain on SCL/SDA (OD bits [15:8])
        pincfg  r1                     ; both lines now released (pulled up)
        sw      r0, [r0 + HELD]
        li      r1, -1
        sw      r1, [r0 + LQD]         ; no rate has left the bus yet: nothing to wait for
        rdtime  r3
        addi    r3, r3, MARGIN
main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        sw      r1, [r0 + DESC]
        bfe     r2, r1, 8, 8           ; n
        sw      r2, [r0 + NREM]
        bfe     r2, r1, 18, 2          ; rate
        li      r4, 3
        bne     r2, r4, m_preset
        pop     r2                     ; custom timing word
        b       m_set
m_preset:
        slli    r2, r2, 2
        lw      r2, [r2 + RATES]
m_set:  andi    r5, r2, 0xFF           ; QD
        srli    r6, r2, 8
        andi    r6, r6, 0xFF           ; HH
        rdstatc r4                     ; this transaction's LATE starts clear
        call    resync_start           ; (never moves the cursor backwards past queued writes: FIFO order would delay them)
        lw      r2, [r0 + HELD]
        bz      r2, m_fresh
        call    i2c_rstart
        b       m_addr
m_fresh:
        call    bus_free               ; a slower rate than the one that STOPped needs a longer bus free time
        call    i2c_start
m_addr: lw      r1, [r0 + DESC]
        andi    r1, r1, 0xFF
        call    i2c_wbyte              ; r4 = 1 on NACK
        bnz     r4, nack_addr
        lw      r1, [r0 + DESC]
        bbs     r1, 16, rd_start
wr_loop:
        lw      r2, [r0 + NREM]
        bz      r2, finish_ok
        dec     r2
        sw      r2, [r0 + NREM]
        pop     r1                     ; may block with SCL low ...
        call    resync                 ; ... so the cursor is brought up to date before the byte starts
        call    i2c_wbyte
        bnz     r4, nack_data
        b       wr_loop
rd_start:
        add     r3, r3, r5             ; i2c_rbyte releases SDA AT the cursor: first byte, QD after the address ACK clock
rd_loop:
        lw      r2, [r0 + NREM]
        bz      r2, finish_ok
        dec     r2
        sw      r2, [r0 + NREM]
        mov     r1, r2                 ; nonzero -> ACK, zero (last byte) -> NACK
        call    resync                 ; (the previous push may have blocked with SCL low)
        call    i2c_rbyte
        push    r1                     ; may block (C2H full) with SCL low
        b       rd_loop
finish_ok:
        lw      r1, [r0 + DESC]
        bbs     r1, 17, f_hold
        call    resync
        call    i2c_stop
        sw      r0, [r0 + HELD]
        b       f_status
f_hold: li      r1, 1
        sw      r1, [r0 + HELD]
        sw      r5, [r0 + LQD]         ; the rate that holds the bus: the repeated START must meet it too
        sw      r6, [r0 + LHH]
f_status:
        li      r4, 0
        b       status
nack_addr:
        call    i2c_stop
        li      r4, 0x100
        b       nack_common
nack_data:
        call    i2c_stop
        li      r4, 0x101
nack_common:
        sw      r0, [r0 + HELD]
        lw      r1, [r0 + DESC]
        bbs     r1, 16, status         ; read descriptor: nothing queued to drain
        lw      r2, [r0 + NREM]        ; write descriptor: discard its unsent data words
nk_drain:
        bz      r2, status
        pop     r1
        dec     r2
        b       nk_drain
status: rdstat  r1                     ; LATE -> status bit 9
        andi    r1, r1, 4
        slli    r1, r1, 7
        or      r4, r4, r1
        push    r4
        b       main
stretch_err:
        setp    SCL_M|SDA_M
        halt    2
done:   lw      r2, [r0 + HELD]
        bz      r2, d_halt
        call    resync_start
        call    i2c_stop               ; a held bus is released with a STOP before halting
d_halt: halt    0

; ---- cursor re-sync.  The cursor may only move FORWARD: keep it if it is still ahead (queued writes), else lead TIME.
resync_start:
        rdtime  r4
        addi    r4, r4, MARGIN
        b       rs_cmp
resync: rdtime  r4
        addi    r4, r4, BMARGIN
rs_cmp: sub     r2, r3, r4
        srli    r2, r2, 20             ; 0 <= cursor - target < 2^20: still ahead
        bz      r2, rs_ok
        mov     r3, r4
rs_ok:  ret

; ---- bus free time.  Precondition: r3 is the earliest START the rate that STOPped allows (i2c_stop: STOP + 2QD(old)), r5 is the QD
; of the NEXT transaction.  Postcondition: r3 >= STOP + 2QD(new) as well (tBUF = tLOW minimum in every mode).  The cursor may have
; moved later since the STOP (a slow host), then the START only comes later still.
bus_free:
        lw      r2, [r0 + LQD]
        bgeu    r2, r5, bf_ok          ; the old rate's 2QD is enough
        sub     r2, r5, r2
        add     r3, r3, r2
        add     r3, r3, r2             ; + 2 (QD new - QD old)
bf_ok:  ret

; ---- START condition.  Precondition: bus idle (both high), r3 in the future.  Postcondition: SCL driven low at r3.
i2c_start:
        clrpt   r3, SDA_M              ; SDA falls while SCL high
        add     r3, r3, r5
        add     r3, r3, r5             ; tHD;STA = 2QD
        clrpt   r3, SCL_M              ; SCL low
        ret

; ---- repeated START.  Precondition: SCL low at r3 (a transaction left the bus held).  Postcondition: SCL low at r3.
; The held rate (LQD, LHH) and this one (r5, r6): the low phase and tHD;STA are 2 max(QD), tSU;STA is max(HH) + 3.
i2c_rstart:
        lw      r1, [r0 + LQD]
        lw      r2, [r0 + LHH]
        bgeu    r1, r5, rs_qd
        mov     r1, r5                 ; r1 = max(QD held, QD new)
rs_qd:  bgeu    r2, r6, rs_hh
        mov     r2, r6                 ; r2 = max(HH held, HH new)
rs_hh:  add     r3, r3, r1
        setpt   r3, SDA_M              ; SDA high while SCL low
        add     r3, r3, r1
        setpt   r3, SCL_M              ; release SCL
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH     ; r4 = time SCL observed high
        bto     stretch_err
        add     r3, r4, r2             ; tSU;STA = max(HH) + 3
        clrpt   r3, SDA_M              ; SDA falls while SCL high
        add     r3, r3, r1
        add     r3, r3, r1             ; tHD;STA = 2 max(QD)
        clrpt   r3, SCL_M
        ret

; ---- STOP condition.  Precondition: SCL low at r3.
i2c_stop:
        add     r3, r3, r5
        clrpt   r3, SDA_M              ; SDA low while SCL low
        add     r3, r3, r5
        setpt   r3, SCL_M              ; release SCL
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH     ; r4 = time SCL observed high
        bto     stretch_err
        add     r3, r4, r6             ; tSU;STO = HH + 3
        setpt   r3, SDA_M              ; SDA rises while SCL high = STOP
        sw      r5, [r0 + LQD]         ; the rate of this STOP, for bus_free
        add     r3, r3, r5
        add     r3, r3, r5             ; bus free time before the next START (>= tLOW)
        ret

; ---- Write byte r1[7:0] MSB first, then read ACK.  Returns r4 = 1 if NACK.
; Precondition/postcondition: SCL low at r3.
i2c_wbyte:
        li      r2, 8
wb_bit: add     r3, r3, r5
        bbs     r1, 7, wb_one
        clrpt   r3, SDA_M
        b       wb_clk
wb_one: setpt   r3, SDA_M
wb_clk: add     r3, r3, r5
        setpt   r3, SCL_M              ; release SCL at r3
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH     ; wait for the (possibly stretched) high
        bto     stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M              ; SCL low HH after the observed high
        slli    r1, r1, 1
        djnz    r2, wb_bit
        ; ACK bit: release SDA, clock, sample SDA QD after the observed rise
        add     r3, r3, r5
        setpt   r3, SDA_M
        add     r3, r3, r5
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M              ; queued BEFORE the sample: the fall is HH after the rise, whatever the INT costs
        add     r4, r4, r5
        int     r4, r4                 ; sample all pins at observed_high + QD
        bfe     r4, r4, SDA, 1         ; 1 = NACK
        ret

; ---- Read byte.  In: r1 != 0 -> send ACK, r1 == 0 -> NACK.  Out: r1 = byte.
; Precondition: the cursor r3 is the time SDA is released (SCL low since QD before it).  Postcondition: r3 = the time SDA is
; released again after the ACK clock (a queued write at r3, so the cursor is never behind a pending write, even when
; the next transaction uses a smaller QD).  The ACK request rides in r1 bit 8 (it is at bit 16 after 8 shifts), so the
; counter is a plain DJNZ and the ACK drive after the 8th bit is only 7 slots behind the sample.
i2c_rbyte:
        sltu    r2, r0, r1             ; r2 = 1 if ACK requested
        slli    r1, r2, 8
        li      r2, 8                  ; bit counter
        setpt   r3, SDA_M              ; release SDA so the slave can drive it
        add     r3, r3, r5             ; the rise, QD later
rb_bit: sub     r4, r3, r5
        waitt   r4, 0                  ; the previous fall has happened: WAITP below is a LEVEL wait and must not see the old high
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M              ; the fall, queued before the sample
        add     r4, r4, r5
        int     r4, r4                 ; sample QD after the observed rise
        bfe     r4, r4, SDA, 1
        slli    r1, r1, 1
        or      r1, r1, r4
        djnz    r2, rb_more
        ; ACK (drive SDA low) or NACK (leave released) during the 9th clock
        add     r3, r3, r5             ; fall + QD
        bbc     r1, 16, rb_nack
        clrpt   r3, SDA_M
        b       rb_ack_clk
rb_nack:
        setpt   r3, SDA_M
rb_ack_clk:
        add     r3, r3, r5
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3             ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M
        add     r3, r3, r5
        setpt   r3, SDA_M              ; release SDA after the ACK clock
        andi    r1, r1, 0xFF
        ret
rb_more:
        add     r3, r3, r5
        add     r3, r3, r5             ; next rise: 2QD after the fall
        b       rb_bit

; ---- rate presets: QD | HH << 8
RATES:  .word   125 | (250 << 8)       ; 100 kHz: low 250, high 253 (period 503 = 99.4 kHz, as the first version)
        .word   35 | (52 << 8)         ; 400 kHz: low 70, high 55 (period 125 = 400.0 kHz)
        .word   14 | (19 << 8)         ; 1 MHz:   low 28, high 22 (period 50)
