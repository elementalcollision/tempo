; i2c_target.s -- I2C target (slave): a 24C02-style 2 Kbit serial EEPROM (256 x 8, 8-byte pages) on SCL = uio[2] (pin 2),
; SDA = uio[3] (pin 3), open drain.  One thread (thread 0), pure watcher / timed-I/O firmware: no serializer, no clock
; stretching, 100 kHz (Sm) and 400 kHz (Fm) from the same code (it follows whatever clock the controller gives it).
; Thread 1, SER0, SER1 and every pin except uio2/uio3 are free (PINCFG is written once, here, by thread 0).
;
; Host protocol (H2C, once, before thread 0 runs; an empty H2C at boot means the defaults 0x50 and 0):
;   word 0: [6:0] 7-bit device address, [31:8] write-cycle time tWR in 50 MHz clocks (0 = instant, max 2^24 - 1).  After a
;           STOP that ended a transaction which wrote data, the device does not ACK its address for tWR clocks (ACK polling,
;           like the real part's ~5 ms internal write cycle); 250000 clocks = 5 ms.  The test is the unsigned elapsed time
;           since that STOP, made at the next START, so TIME wrapping (every 2^32 clocks = 86 s) never blocks the device.
; The array lives at byte 0x400..0x4FF (ERASED = 0xFF, part of the program image so a thread reset keeps it, as a
; non-volatile part does); the host reads and writes it with READ_MEM / WRITE_MEM at any time.
; C2H token, one per STOP that ended a transaction addressed to this device (PUSHNB: dropped when C2H is full):
;   [7:0] the address pointer after the transaction   [8] data bytes were written   [9] bytes were read
;   [10] LATE: a clock pulse was first looked at after it had already ended (the firmware is slower than the master)
;
; Device model (24C02 datasheet semantics):
;   write      S addr+W  wordaddr  data...  P       first byte after the address = word address (pointer); each further
;              byte is stored at the pointer, the pointer then advances inside its 8-byte page (wraps within the page)
;   cur. read  S addr+R  data... (NACK) P          bytes from the pointer; the pointer advances after every byte sent
;                                                  (ACKed or not) and wraps 255 -> 0
;   random     S addr+W wordaddr  Sr addr+R  data... (NACK) P     the repeated START needs no STOP in between
;   An unmatched address, or a matched one during the write cycle, is not acknowledged; the device then ignores the
;   bus until the next START or STOP.  General call and 10-bit addresses are not supported.
;
; Timing contract (cycles of the 50 MHz clock; measured on the ISS and the RTL; UM10204 Table 11 limits in brackets):
;   works for any controller inside Sm and Fm: SCL low >= 30 (Fm 65), SCL high >= 7 (Fm 30), data set-up/hold as the standard
;   requires; the clean ceiling of a symmetric clock is 30/30 (833 kHz).  Fm+ (1 MHz) is NOT supported: the target reports it
;   (token bit 10) instead of failing silently.  It never stretches SCL and never needs to.
;   SDA changes DLY + 3 = 25 clocks (500 ns) after the pad falls, whatever the phase (tVD;DAT/ACK 0.9 us = 45 [Fm], 3.45 us [Sm]).
;
; How it works:
;   * ONE routine, `pulse`, handles one SCL pulse.  It blocks on the latched SCL RISE (WATCH rise, armed at the end of the
;     previous pulse), samples SDA with INP (5-6 clocks after the pad rise), arms the FALL, then POLLS (INP, 3 slots = 6
;     clocks per round, first round 15-16 clocks after the rise) until SCL falls or SDA moves while SCL is high: SDA 1->0
;     with SCL high is a (repeated) START, 0->1 a STOP.  Neither can come sooner than tSU;STA / tSU;STO = 30 clocks after the
;     rise (observed 32) and each stays on the line >= 30 clocks (tHD;STA) / 65 (tBUF), so a 6-clock poll cannot miss one; a
;     START or STOP at any bit (not only at a byte boundary) is handled the same way.  The single watcher is free for the
;     clock because the data line is polled, not watched.
;   * SDA is driven with timed writes (OUTTB / SETPT / CLRPT, open drain) at the observed SCL fall time + DLY.  The drive is the
;     first (or second) instruction after `pulse` returns, 12-19 clocks after the fall time stamp.  The smallest DLY with no LATE
;     over every poll phase is 20 (19: LATE in half the runs); DLY = 22 keeps one slot (2 clocks) spare for a stolen host slot, and
;     the pad delay is then the constant 25 clocks.
;   * Bits are counted by a sentinel in the shift register (no counter register): receive r2 = 1, shift in, stop when
;     the sentinel reaches bit 7 (address, 7 bits) or bit 8 (byte); transmit r2 = byte<<1 | 1, stop when the low byte is 0.
;   * The address compare is done during the low phase before the 8th pulse, so the ACK costs only the branch.
;   * Registers: r1 pulse pattern / scratch, r2 shift register, r3 flag (mismatch / word-address pending / next bit),
;     r4 SCL fall time + DLY (the SDA drive time), r5 ADDRESS POINTER (kept for ever), r6 sampled bit, r7 link of `pulse`.
.include "fw/lib/tempo.inc"
.equ SCL,        PIN_UIO2
.equ SDA,        PIN_UIO3
.equ SCL_M,      1 << SCL
.equ SDA_M,      1 << SDA
.equ PM,         SCL_M | SDA_M
.equ W_RISE_SCL, W_EN | (W_RISE << 5) | SCL
.equ W_FALL_SCL, W_EN | (W_FALL << 5) | SCL
.equ W_FALL_SDA, W_EN | (W_FALL << 5) | SDA
.equ DLY,        22                    ; SDA drive time after the observed SCL fall (clocks)
.equ EE,         0x400
.equ M_OWN,      0x500
.equ M_TWR,      0x504
.equ M_WST,      0x508                 ; TIME of the STOP that started the last write cycle
.equ M_ACT,      0x50C                 ; a transaction addressed to this device is in progress
.equ M_FL,       0x510                 ; token flags: bit0 wrote, bit1 read, bit2 late
.equ M_WPEND,    0x514                 ; nonzero: a write cycle may still be running (elapsed is checked at the next START)

        popnb   r1                     ; host config
        bto     b_default
        andi    r2, r1, 0x7F
        srli    r1, r1, 8
        b       b_cfg
b_default:
        li      r2, 0x50
        li      r1, 0
b_cfg:  sw      r2, [r0 + M_OWN]
        sw      r1, [r0 + M_TWR]
        sw      r0, [r0 + M_WST]
        sw      r0, [r0 + M_WPEND]
        sw      r0, [r0 + M_ACT]
        sw      r0, [r0 + M_FL]
        li      r5, 0                  ; address pointer
        setp    PM                     ; released BEFORE open drain is enabled: no glitch
        li      r1, PM << 8
        pincfg  r1
        watch   W_FALL_SDA
idle:   waite   r0, r0                 ; an SDA fall ...
        inp     r1
        andi    r1, r1, SCL_M
        bnz     r1, st_start           ; ... with SCL high is a START
        watch   W_FALL_SDA             ; (a data edge while SCL is low: keep waiting)
        b       idle
st_start:
        watch   W_RISE_SCL             ; the first clock rise comes >= tHD;STA + tLOW later
; ---- address byte: 7 bits, compare, R/W bit, ACK
st_addr:                               ; (START hold + first SCL low >= 95 clocks at the Fm minima: room for the busy test)
        li      r3, 0                  ; r3 = 1: a write cycle is running (ACK polling: do not acknowledge)
        lw      r1, [r0 + M_WPEND]
        bz      r1, sa_go
        rdtime  r4
        lw      r1, [r0 + M_WST]
        sub     r1, r4, r1             ; clocks since the write cycle started: unsigned, so no 2^31 (43 s) TIME wrap matters
        lw      r4, [r0 + M_TWR]
        sltu    r3, r1, r4             ; 1 = still inside tWR
        sw      r3, [r0 + M_WPEND]     ; cleared once it is over, so a later wrap of the elapsed time cannot revive it
sa_go:  li      r2, 1
sa_bit: call    pulse
        slli    r2, r2, 1
        or      r2, r2, r6
        bbc     r2, 7, sa_bit          ; r2 = 0x80 | addr7
        lw      r1, [r0 + M_OWN]
        xori    r4, r2, 0x80
        sub     r1, r1, r4
        sltu    r1, r0, r1             ; 1 = not our address
        or      r3, r3, r1             ; r3 = 1: do not acknowledge
        call    pulse                  ; 8th pulse: R/W
        outtb   r3, r4, SDA_M          ; ACK = drive low when r3 = 0 (r4 = fall + DLY)
        bnz     r3, st_foreign
        li      r1, 1
        sw      r1, [r0 + M_ACT]
        bbs     r6, 0, st_rd
; ---- the controller writes
st_wr:  li      r3, 1                  ; the first byte is the word address
        call    pulse                  ; 9th pulse: our ACK is on the wire
        setpt   r4, SDA_M              ; release
wr_byte:
        li      r2, 1
wr_bit: call    pulse
        slli    r2, r2, 1
        or      r2, r2, r6
        bbc     r2, 7, wr_bit          ; 7 bits
        call    pulse                  ; 8th bit
        clrpt   r4, SDA_M              ; ACK (first: it is the time-critical part)
        slli    r2, r2, 1
        or      r2, r2, r6             ; r2[7:0] = the byte
        call    pulse                  ; 9th pulse
        setpt   r4, SDA_M              ; release
        bz      r3, wr_data
        andi    r5, r2, 0xFF           ; word address
        li      r3, 0
        b       wr_byte
wr_data:
        sb      r2, [r5 + EE]
        addi    r1, r5, 1              ; the pointer advances inside its 8-byte page
        andi    r1, r1, 7
        andi    r5, r5, 0xF8
        or      r5, r5, r1
        lw      r1, [r0 + M_FL]
        ori     r1, r1, 1
        sw      r1, [r0 + M_FL]
        b       wr_byte
; ---- the controller reads.  r2 = (byte << 1) | 1: bit 8 is the next bit to send, the sentinel reaches bit 8 after 8
; shifts (r2[7:0] = 0), and r3 = that bit, prepared one pulse ahead so a drive is a single OUTTB right after `pulse`
; (every drive site is the first or second instruction after a return: 19 clocks after the fall at the latest, DLY = 22).
st_rd:  lw      r1, [r0 + M_FL]
        ori     r1, r1, 2
        sw      r1, [r0 + M_FL]
        lb      r2, [r5 + EE]
        slli    r2, r2, 1
        ori     r2, r2, 1
        bfe     r3, r2, 8, 1
        call    pulse                  ; the 9th clock: our address ACK is on the wire
        outtb   r3, r4, SDA_M          ; bit 7 (r4 = fall + DLY)
        b       tx_after
tx_bit: call    pulse                  ; the clock of the bit just driven
        outtb   r3, r4, SDA_M          ; the next bit, or (after the 8th) the release
tx_after:
        andi    r1, r2, 0xFF
        bz      r1, tx_rel             ; r2[7:0] = 0: the release has just been driven
        slli    r2, r2, 1
        bfe     r3, r2, 8, 1           ; the bit after: after the 8th it is the sentinel = 1 = release
        b       tx_bit
tx_rel: addi    r5, r5, 1              ; the pointer advances after every byte sent
        andi    r5, r5, 0xFF
        lb      r2, [r5 + EE]          ; prefetch the next byte
        slli    r2, r2, 1
        ori     r2, r2, 1
        bfe     r3, r2, 8, 1
        call    pulse                  ; the controller's ACK / NACK clock: r6 = SDA (0 = ACK)
        bnz     r6, st_foreign         ; NACK: the transfer is over
        outtb   r3, r4, SDA_M          ; bit 7 of the next byte
        b       tx_after
; ---- not for us (or finished): watch the bus until a START or STOP
st_foreign:
        call    pulse
        b       st_foreign
; ---- a (repeated) START seen inside a pulse
ev_start:
        watch   W_RISE_SCL
        b       st_addr
; ---- a STOP seen inside a pulse
ev_stop:
        watch   W_FALL_SDA             ; latch the next START first (tBUF >= 1.3 us gives time for the rest)
        lw      r1, [r0 + M_ACT]
        bz      r1, idle
        lw      r1, [r0 + M_FL]
        andi    r2, r1, 1
        bz      r2, e_tok
        lw      r2, [r0 + M_TWR]       ; data was written: the write cycle starts now
        sw      r2, [r0 + M_WPEND]     ; (tWR = 0: nothing pending, the START path stays short)
        rdtime  r6
        sw      r6, [r0 + M_WST]
e_tok:  slli    r1, r1, 8
        or      r1, r1, r5
        pushnb  r1
        sw      r0, [r0 + M_ACT]
        sw      r0, [r0 + M_FL]
        b       idle

; ---- one SCL pulse.  Out: r6 = SDA sampled right after the rise, r4 = observed SCL fall time + DLY, SCL low.
; Clobbers r1, r4, r6.  A START or STOP seen while SCL is high does not return: it jumps to ev_start / ev_stop.
pulse:  waite   r0, r0                 ; SCL rise (latched)
        inp     r1                     ; SDA is stable from tSU;DAT before this edge
        watch   W_FALL_SCL             ; latch the fall
        bbc     r1, SCL, p_late        ; SCL already low: the pulse is over
        bfe     r6, r1, SDA, 1
        bnz     r6, p_pol1
p_pol0: inp     r4                     ; SDA was 0: SCL fall = end of pulse, SDA 0 -> 1 = STOP
        bbc     r4, SCL, p_fall
        bbc     r4, SDA, p_pol0
        b       ev_stop
p_pol1: inp     r4                     ; SDA was 1: SDA 1 -> 0 = (repeated) START
        bbc     r4, SCL, p_fall
        bbs     r4, SDA, p_pol1
        b       ev_start
p_fall: waite   r4, r0                 ; r4 = SCL fall time
        watch   W_RISE_SCL             ; latch the next rise
        addi    r4, r4, DLY
        ret
p_late: lw      r1, [r0 + M_FL]        ; SCL was already low when first looked at: too slow for this clock
        ori     r1, r1, 4
        sw      r1, [r0 + M_FL]
        rdtime  r4
        watch   W_RISE_SCL
        addi    r4, r4, DLY
        li      r6, 1
        ret

; ---- the array: erased (0xFF)
.org 0x100
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
        .word 0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF,0xFFFFFFFF
