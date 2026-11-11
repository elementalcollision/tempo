; sent_rx.s -- draft
.include "fw/lib/tempo.inc"

.equ RXPIN, PIN_UI3             ; ui_in[3] = pin 19: the SENT line (after the line receiver)

.equ CRC_POLY, 0xD
.equ CRC_SEED, 3
.equ NOM_DEF, 150*256
.equ NOM_MIN, 150*256
.equ NOM_MAX, 4500*256
.equ N_MAX, 6
.equ DCLIP, 0xFFFFFF

.equ T_FRAME, 0
.equ T_CRC,   1
.equ T_CAL,   2
.equ T_NIB,   3
.equ T_PAUSE, 4

.equ S_HUNT, 0
.equ S_EXPECT, 1
.equ S_MSG, 2
.equ S_PAUSE, 3

.equ V_NOM,   0xF00
.equ V_NDATA, 0xF04
.equ V_PAUSE, 0xF08
.equ V_MODE,  0xF0C
.equ V_LOWC,  0xF20
.equ V_HIGHC, 0xF24
.equ V_N,     0xF28
.equ V_PS,    0xF2C
.equ V_MD,    0xF30
.equ V_T,     0xF34
.equ V_A23,   0xF38
.equ C_GOOD,  0xF40
.equ C_CRC,   0xF44
.equ C_CAL,   0xF48
.equ C_NIB,   0xF4C
.equ C_PAUSE, 0xF50
.equ C_DROP,  0xF54
.equ C_CLAMP, 0xF58
.equ C_SYNC,  0xF5C
.equ V_LAST,  0xF60

start:  li      r1, 3
        crccfg  r1
        li      r1, CRC_POLY
        crcpoly r1
        sw      r0, [r0 + C_GOOD]
        sw      r0, [r0 + C_CRC]
        sw      r0, [r0 + C_CAL]
        sw      r0, [r0 + C_NIB]
        sw      r0, [r0 + C_PAUSE]
        sw      r0, [r0 + C_DROP]
        sw      r0, [r0 + C_CLAMP]
        sw      r0, [r0 + C_SYNC]
        sw      r0, [r0 + V_LAST]
        call    config
        watch   RXPIN, W_FALL
        waite   r6, r0                   ; the first fall: only a reference
        li      r5, S_HUNT
main:   waite   r1, r0                   ; the next fall
        sub     r2, r1, r6               ; d = the interval that ends here
        mov     r6, r1
        srli    r7, r2, 24
        bz      r7, noclip
        li      r2, DCLIP
noclip: bbs     r5, 1, inmsg
caltest:
        slli    r3, r2, 3
        slli    r4, r2, 5
        add     r3, r3, r4               ; 40 d
        lw      r4, [r0 + V_LOWC]
        bltu    r3, r4, notcal
        slli    r3, r3, 1                ; 80 d
        lw      r4, [r0 + V_HIGHC]
        bltu    r4, r3, notcal
        sw      r2, [r0 + V_T]           ; a calibration pulse: T = d
        sw      r2, [r0 + V_LAST]
        slli    r1, r2, 4
        slli    r3, r2, 2
        slli    r4, r2, 1
        add     r1, r1, r3
        add     r1, r1, r4
        add     r1, r1, r2
        sw      r1, [r0 + V_A23]         ; 23 T
        li      r1, C_SYNC
        call    bump
        li      r1, CRC_SEED
        crcinit r1
        li      r3, 0                    ; acc
        li      r4, 0                    ; position
        li      r5, S_MSG
        b       main
notcal: bz      r5, main                 ; hunting: silent
        li      r1, T_CAL<<28
        or      r1, r1, r2
        call    report
        li      r1, C_CAL
        call    bump
        li      r5, S_HUNT
        b       main
inmsg:  bbs     r5, 0, inpause
        slli    r1, r2, 7
        slli    r7, r2, 4
        sub     r1, r1, r7               ; x = 112 d
        lw      r7, [r0 + V_A23]
        bltu    r1, r7, nibbad
        sub     r1, r1, r7               ; u = x - 23 T
        lw      r7, [r0 + V_T]
        slli    r7, r7, 5
        bgeu    r1, r7, nibbad           ; u >= 32 T
        lw      r7, [r0 + V_T]
        slli    r7, r7, 4
        li      r2, 0
        bltu    r1, r7, k8
        sub     r1, r1, r7
        ori     r2, r2, 8
k8:     srli    r7, r7, 1
        bltu    r1, r7, k4
        sub     r1, r1, r7
        ori     r2, r2, 4
k4:     srli    r7, r7, 1
        bltu    r1, r7, k2
        sub     r1, r1, r7
        ori     r2, r2, 2
k2:     srli    r7, r7, 1
        bltu    r1, r7, k1
        ori     r2, r2, 1
k1:     lw      r1, [r0 + V_N]           ; r2 = the nibble
        addi    r1, r1, 1
        beq     r4, r1, crcnib
        slli    r1, r4, 2
        sll     r1, r2, r1
        or      r3, r3, r1
        bz      r4, nextp
        crcfeed r2, 4
nextp:  addi    r4, r4, 1
        b       main
crcnib: lw      r1, [r0 + V_MD]
        bz      r1, c1
        crcfeed r0, 3
c1:     crcrd   r1
        bne     r1, r2, crcbad
        mov     r1, r3
        call    report
        li      r1, C_GOOD
        call    bump
        li      r3, 0
        b       afterm
crcbad: slli    r1, r1, 8
        slli    r2, r2, 4
        or      r1, r1, r2
        andi    r2, r3, 15
        or      r1, r1, r2
        lw      r2, [r0 + V_N]
        slli    r2, r2, 12
        or      r1, r1, r2
        li      r2, T_CRC<<28
        or      r1, r1, r2
        call    report
        li      r1, C_CRC
        call    bump
        li      r3, 1
afterm: lw      r1, [r0 + V_PS]
        bz      r1, noP
        li      r5, S_PAUSE
        b       main
noP:    li      r5, S_EXPECT
        bz      r3, main
        li      r5, S_HUNT
        b       main
nibbad: slli    r1, r4, 24
        or      r1, r1, r2
        li      r3, T_NIB<<28
        or      r1, r1, r3
        call    report
        li      r1, C_NIB
        call    bump
        li      r5, S_HUNT
        b       caltest
inpause:
        slli    r1, r2, 7
        slli    r7, r2, 4
        sub     r1, r1, r7
        lw      r7, [r0 + V_A23]
        bltu    r1, r7, pbad
        lw      r7, [r0 + V_T]
        slli    r4, r7, 10
        slli    r5, r7, 9
        add     r4, r4, r5
        add     r4, r4, r7
        bgeu    r1, r4, pbad
        li      r5, S_EXPECT
        bz      r3, main
        li      r5, S_HUNT
        b       main
pbad:   li      r1, T_PAUSE<<28
        or      r1, r1, r2
        call    report
        li      r1, C_PAUSE
        call    bump
        li      r5, S_HUNT
        b       main

report: pushnb  r1
        bnto    rp1
        lw      r3, [r0 + C_DROP]
        addi    r3, r3, 1
        sw      r3, [r0 + C_DROP]
rp1:    ret
bump:   lw      r3, [r1 + 0]
        addi    r3, r3, 1
        sw      r3, [r1 + 0]
        ret

; config: the host's words, clamped, into the words in force. Clobbers r1..r4.
config: lw      r1, [r0 + V_NOM]
        li      r2, NOM_MIN
        bgeu    r1, r2, cf1
        mov     r1, r2
        lw      r3, [r0 + C_CLAMP]
        addi    r3, r3, 1
        sw      r3, [r0 + C_CLAMP]
cf1:    li      r2, NOM_MAX
        bgeu    r2, r1, cf2
        mov     r1, r2
        lw      r3, [r0 + C_CLAMP]
        addi    r3, r3, 1
        sw      r3, [r0 + C_CLAMP]
cf2:    slli    r2, r1, 3
        sub     r2, r2, r1
        sw      r2, [r0 + V_LOWC]        ; 7 NOM
        slli    r2, r1, 4
        slli    r3, r1, 2
        add     r2, r2, r3
        add     r2, r2, r1
        sw      r2, [r0 + V_HIGHC]       ; 21 NOM
        lw      r1, [r0 + V_NDATA]
        li      r2, 1
        bgeu    r1, r2, cf3
        mov     r1, r2
        lw      r3, [r0 + C_CLAMP]
        addi    r3, r3, 1
        sw      r3, [r0 + C_CLAMP]
cf3:    li      r2, N_MAX
        bgeu    r2, r1, cf4
        mov     r1, r2
        lw      r3, [r0 + C_CLAMP]
        addi    r3, r3, 1
        sw      r3, [r0 + C_CLAMP]
cf4:    sw      r1, [r0 + V_N]
        lw      r1, [r0 + V_PAUSE]
        sltu    r1, r0, r1               ; 1 if non-zero
        sw      r1, [r0 + V_PS]
        lw      r1, [r0 + V_MODE]
        andi    r1, r1, 1
        sw      r1, [r0 + V_MD]
        ret

.org V_NOM/4
.word NOM_DEF, 6, 0, 0
