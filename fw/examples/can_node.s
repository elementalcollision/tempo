; can_node.s -- CAN 2.0A node (ISO 11898-1 bit timing, classic/standard
; frames) through an emulated transceiver: TX drives uio[0] (push-pull,
; recessive = 1), RX senses ui_in[3]/pin 19. The bus is the wired-AND of
; every node's TX (dominant = 0), formed outside the chip by the test
; harness / external transceiver -- TEMPO only ever drives its own TX pin
; and only ever reads the bus through RX.
;
; Thread 0 = bit engine: bit timing (TQ, hard sync on SOF, resync limited
; by SJW), stuffing/destuffing, CRC-15 (via the per-thread CRC unit),
; bitwise arbitration, ACK, active error frames. Thread 1 = host agent:
; builds outgoing frames (header + CRC-15 + stuffing) from H2C commands
; and reports RX/TX to the C2H FIFO. See docs/spec/PROGRAMMING.md and
; docs/spec/ISA.md 4.6 (watcher), 4.7 (serializers -- not used here) and
; the CRC ops.
;
; Limitations: classic CAN 2.0A only. No fault confinement (no TEC/REC
; counters, error-passive or bus-off state): a frame that is never
; acknowledged -- TEMPO alone on the bus, or a corrupted stream -- is retried
; indefinitely, and thread 1 accepts no further SEND until it succeeds (there
; is no abort command). An extended (29-bit) frame is counted in CNT_EXT and
; ignored: not acknowledged, no error flag, and the node re-integrates on 11
; recessive bits. NBTC >= 100 cycles per bit (500 kbit/s at 50 MHz) is the
; floor thread 1 checks at boot.
.include "fw/lib/tempo.inc"

; ---------------- bit timing (build time; regex-patched by tests) ----------
; Default profile P500 (500 kbit/s @ 50 MHz): 10 TQ/bit, sample point 70%.
.equ CAN_BRP,  10           ; cycles per time quantum
.equ CAN_PROP, 3            ; TQ
.equ CAN_PS1,  3            ; TQ
.equ CAN_PS2,  3            ; TQ
.equ CAN_SJW,  3            ; TQ
.equ NBTC, CAN_BRP*(1+CAN_PROP+CAN_PS1+CAN_PS2)   ; cycles per bit
.equ SPC,  CAN_BRP*(1+CAN_PROP+CAN_PS1)           ; sample point, cycles after the bit start
.equ SJWC, CAN_BRP*CAN_SJW
.equ DLT,  16               ; edge wait ends DLT cycles before the sample point

.equ RXPIN, 19
.equ TXPIN, 0                ; uio[0]: undriven (external pull-up = recessive) until PINCFG.
                              ; NEVER move this to uo_out: POUT resets to 0 and uo_out is
                              ; always driven, which would hold the bus dominant through
                              ; reset and host boot.
.equ TXM, 1<<TXPIN
.equ WLOW_RX, W_EN|(W_LOW<<5)|RXPIN

; ---------------- signals ----------------
.equ SIG_TXREQ, 0x01         ; t1 -> t0: TX stream ready (t0 clears it on success)
.equ SIG_TXDONE, 0x02        ; t0 -> t1: frame sent
.equ SIG_RX, 0x04            ; unused (RX is polled via RXHEAD/RXTAIL)

; ---------------- memory (byte addresses) ----------------
.equ TXH,      0xD00         ; header shift word: wire bits 0..NHDR (LSB first)
.equ TXNH,     0xD04         ; byte index of the first wire bit after the header
.equ RXR_HDR,  0xD10         ; RX mailbox: {ID[17:7],RTR[6],IDE[5],r0[4],DLC[3:0]}
.equ RXR_D0,   0xD14
.equ RXR_D1,   0xD18
.equ RXR_TS,   0xD1C         ; SOF timestamp (TIME units, 20 ns)
.equ ERRCODE,  0xD24         ; last error/overload code (E_* below)
.equ CNT_RXOK, 0xD40
.equ CNT_TXOK, 0xD44
.equ CNT_ARB,  0xD48
.equ CNT_STUFF,0xD4C
.equ CNT_FORM, 0xD50
.equ CNT_CRC,  0xD54
.equ CNT_BIT,  0xD58
.equ CNT_ACK,  0xD5C
.equ CNT_OVL,  0xD60
.equ CNT_EXT,  0xD64
.equ CNT_DROP, 0xD68
.equ RXHEAD,   0xD30         ; RX ring head (byte offset), written by thread 0
.equ RXTAIL,   0xD34         ; RX ring tail (byte offset), written by thread 1
.equ T1_D0,    0xD80         ; thread-1 scratch
.equ T1_D1,    0xD84
.equ T1_N,     0xD88
.equ T1_V,     0xD8C
.equ T1_K,     0xD90
.equ T1_FLT,   0xD94         ; test hook: XOR mask applied to the TX CRC-15 (0 = off)
.equ RXRING,   0xC00         ; 8 records x 16 bytes {hdr,d0,d1,ts}
.equ TXS,      0xE00         ; TX stream: one byte per wire bit (bit0=level, bit1=END)

.equ E_STUFF, 1
.equ E_FORM, 2
.equ E_CRC, 3
.equ E_BIT, 4
.equ E_ACK, 5
.equ E_OVL, 6

; Build-time bit-timing floors (checked at boot by thread 1, below):
;   NBTC >= 100 cycles/bit; PHASE_SEG2 (CAN_PS2*CAN_BRP) >= 20 cycles (the
;   information-processing-time floor); 1 <= SJW <= min(4, PS1, PS2);
;   8 <= 1+PROP+PS1+PS2 <= 25 TQ/bit; PROP, PS1 in 1..8.
;
; Profiles demonstrated end-to-end (test/system/test_fw_can.py) at 50 MHz:
;   P500 (default, above)  BRP 10 PROP 3 PS1 3 PS2 3 SJW 3  100 cyc/bit = 500 kbit/s
;   P250                   BRP 10 PROP 7 PS1 6 PS2 6 SJW 4  200 cyc/bit = 250 kbit/s
;   P125                   BRP 40 PROP 3 PS1 3 PS2 3 SJW 3  400 cyc/bit = 125 kbit/s

; =========================================================================
; thread 0: bit engine
; =========================================================================
        setp    TXM                      ; recessive value first ...
        li      r1, TXM
        pincfg  r1                       ; ... then drive uio[0] (no dominant glitch)
        li      r1, 14
        crccfg  r1                       ; CRC-15, MSB first, no input/output reflection
        li      r1, 0x4599
        crcpoly r1
integ:  rdtime  r2                       ; bus integration: 11 recessive bit times
        addi    r2, r2, 11*NBTC
        waitp   r1, r2, WLOW_RX
        bnto    integ
        rdtime  r3
        addi    r3, r3, NBTC
        watch   RXPIN, W_LOW
        b       idle

; ---- bus idle: r3 = next idle bit boundary, watcher = RX level low ----
idle:   rdstat  r1
        bbs     r1, 12, tx_start         ; SIG_TXREQ
        waite   r2, r3                   ; dominant (SOF) or the boundary
        bnto    sof_rx
        addi    r3, r3, NBTC
        b       idle

; ---- another node's SOF: hard sync on the first dominant cycle ----
sof_rx: mov     r3, r2                   ; SOF starts at the edge
        rdstat  r6                       ; TX pending? then join arbitration
        lw      r7, [r0+TXH]
        addi    r1, r3, SPC
        int     r1, r1
        watch   RXPIN, W_LOW
        bbs     r1, RXPIN, sof_glitch    ; recessive at the sample point: no SOF
        addi    r3, r3, NBTC
        bbc     r6, 12, sof_rx2
        srli    r7, r7, 1                ; join: ID10 goes out at the next bit start
        outtb   r7, r3, TXM
        b       sof_tx2
sof_rx2:
        sw      r2, [r0+RXR_TS]
        li      r4, 0b01010              ; wire history, SOF (0) newest
        li      r5, 0
        li      r6, 18
        li      r7, h_hdr>>2
        crcinit r0
        b       rx_bit
sof_glitch:
        rdtime  r3
        addi    r3, r3, NBTC
        b       idle

; ---- own SOF at the next idle boundary r3 ----
tx_start:
        lw      r7, [r0+TXH]             ; bit 0 = SOF (0)
        outtb   r7, r3, TXM
        addi    r2, r3, SPC-DLT
        waite   r2, r2                   ; first dominant cycle (ours, or an earlier SOF)
        bto     sof_miss
        sub     r1, r2, r3
        bge     r1, r0, L0_1
        mov     r3, r2                   ; another node started first: hard sync on it
L0_1:   mov     r2, r3
        addi    r1, r3, SPC
        int     r1, r1
        watch   RXPIN, W_LOW
        bbs     r1, RXPIN, sof_miss
        addi    r3, r3, NBTC
        srli    r7, r7, 1
        outtb   r7, r3, TXM              ; ID10
sof_tx2:
        sw      r2, [r0+RXR_TS]
        li      r4, 0b01010
        li      r5, 0
        li      r6, 18
        crcinit r0
        b       tx_bit
sof_miss:                                ; own SOF not seen at the sample point: bit error
        addi    r3, r3, NBTC
        li      r2, E_BIT
        j       err_now

; =========================================================================
; RX loop (stuffed region). r3 = start of this bit, r4 = wire history,
; r5 = destuffed field bits, r6 = bits left in the field, r7 = field handler
; =========================================================================
rx_bit: addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC             ; r3 = nominal start of the next bit
        waite   r2, r2
        bnto    rx_edge
rx_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r1, r1, RXPIN, 1
        slli    r4, r4, 1
        or      r4, r4, r1
        crcfeed r1, 1
        slli    r5, r5, 1
        or      r5, r5, r1
        addi    r2, r4, 1
        andi    r2, r2, 0x1E
        bz      r2, rx_stuff
rx_next:
        djnz    r6, rx_bit
        jr      r7
rx_edge:                                 ; r2 = first dominant cycle since the last sample
        bbc     r4, 0, rx_samp           ; previous sample dominant: not a sync edge
        sub     r2, r2, r3
        addi    r2, r2, NBTC             ; phase error e
        addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, rx_clamp
        add     r3, r3, r2
        addi    r1, r3, SPC-NBTC
        b       rx_samp
rx_clamp:
        blt     r2, r0, L1_1
        addi    r3, r3, SJWC
        addi    r1, r3, SPC-NBTC
        b       rx_samp
L1_1:   addi    r3, r3, -SJWC
        addi    r1, r3, SPC-NBTC
        b       rx_samp

rx_stuff:                                ; the next bit is a stuff bit
        addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC
        waite   r2, r2
        bnto    rs_edge
rs_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r1, r1, RXPIN, 1
        xor     r2, r1, r4
        bbc     r2, 0, stuff_err
        slli    r4, r4, 1
        or      r4, r4, r1
        b       rx_next
rs_edge:
        bbc     r4, 0, rs_samp
        sub     r2, r2, r3
        addi    r2, r2, NBTC
        addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, rs_clamp
        add     r3, r3, r2
        addi    r1, r3, SPC-NBTC
        b       rs_samp
rs_clamp:
        blt     r2, r0, L2_1
        addi    r3, r3, SJWC
        addi    r1, r3, SPC-NBTC
        b       rs_samp
L2_1:   addi    r3, r3, -SJWC
        addi    r1, r3, SPC-NBTC
        b       rs_samp
stuff_err:
        outtb   r0, r3, TXM              ; error flag from the next bit
        li      r2, E_STUFF
        j       err_frame

; ---- RX field handlers (r6 == 0 on entry) ----
h_hdr:  sw      r5, [r0+RXR_HDR]         ; {ID[17:7], RTR[6], IDE[5], r0[4], DLC[3:0]}
        bbs     r5, 5, rx_ext
        bbs     r5, 6, h_rtr
        andi    r2, r5, 15
        slli    r2, r2, 2
        lw      r7, [r2+DLC_TBL]         ; {bits[31:16], rest/8[12:10], handler[9:0]}
        srli    r6, r7, 16
        b       rx_bit                   ; `jr r7` later uses r7[9:0] only
h_rtr:  li      r6, 15
        li      r7, h_crc>>2
        b       rx_bit
h_d0:   sw      r5, [r0+RXR_D0]          ; first 32 data bits: always exactly 32
        bfe     r6, r7, 10, 3            ; new bits since SOF, so already bit31-aligned
        slli    r6, r6, 3                ; remaining data bits (8..32)
        slli    r7, r6, 16
        ori     r7, r7, h_d1>>2          ; carry the field width for h_d1's alignment below
        b       rx_bit
h_d1:   srli    r1, r7, 16               ; N = bits captured this field (8/16/24/32);
        li      r2, 32                   ; r5's low N bits are the new bytes (bit 0 newest)
        sub     r2, r2, r1               ; -- left-justify them so byte 4 lands at bit 31
        sll     r5, r5, r2               ; (a no-op when N==32, i.e. DLC 8)
        sw      r5, [r0+RXR_D1]
        li      r6, 15
        li      r7, h_crc>>2
        b       rx_bit
h_dlast:                                 ; DLC 1-3: header bits still linger above r5's low
        srli    r1, r7, 16               ; N captured bits, so r5 must be left-justified too.
        li      r2, 32                   ; r7 is still h_hdr's DLC_TBL word (bits[31:16]=N),
        sub     r2, r2, r1               ; untouched since h_hdr set it.
        sll     r5, r5, r2               ; (a no-op when N==32, i.e. DLC 4)
        sw      r5, [r0+RXR_D0]
        li      r6, 15
        li      r7, h_crc>>2
        b       rx_bit
rx_ext: li      r1, CNT_EXT              ; extended frame: not supported, ignore it
        jal     r2, cnt_inc
        j       integ

; ---- receiver tail: r3 = start of the CRC delimiter ----
h_crc:  crcrd   r6                       ; 0: CRC ok (the CRC bits were fed too)
        bnz     r6, L4_1
        addi    r2, r3, NBTC
        outtb   r0, r2, TXM              ; ACK slot dominant (queued ahead)
L4_1:   jal     bitsamp                  ; CRC delimiter
        bbc     r1, 0, rt_form_ack
        bnz     r6, L5_2
        addi    r2, r3, NBTC
        li      r1, 1
        outtb   r1, r2, TXM              ; release at the ACK delimiter
L5_2:   jal     bitsamp                  ; ACK slot
        jal     bitsamp                  ; ACK delimiter
        bbc     r1, 0, rt_form
        bnz     r6, rt_crc
        li      r6, 6
L6_3:   jal     bitsamp                  ; EOF 1..6
        bbc     r1, 0, rt_form
        djnz    r6, L6_3
        lw      r1, [r0+RXHEAD]          ; valid for a receiver after EOF bit 6:
        lw      r2, [r0+RXTAIL]          ; copy the record into the RX ring,
        addi    r5, r1, 16               ; split around EOF bit 7 to keep each gap short
        andi    r5, r5, 0x7F
        beq     r5, r2, rt_drop
        lw      r2, [r0+RXR_HDR]
        sw      r2, [r1+RXRING]
        lw      r2, [r0+RXR_D0]
        sw      r2, [r1+RXRING+4]
        mov     r6, r1
        jal     bitsamp                  ; EOF 7
        lw      r2, [r0+RXR_D1]
        sw      r2, [r6+RXRING+8]
        lw      r2, [r0+RXR_TS]
        sw      r2, [r6+RXRING+12]
        sw      r5, [r0+RXHEAD]
        li      r1, CNT_RXOK
        jal     r2, cnt_inc
        bbc     r4, 0, rt_ovl            ; receiver: dominant last EOF bit = overload
        j       ifs
rt_drop:
        li      r1, CNT_DROP
        jal     r2, cnt_inc
        jal     bitsamp                  ; EOF 7
        bbc     r1, 0, rt_ovl
        j       ifs
rt_form_ack:                             ; CRC delimiter dominant
        bz      r6, rt_form2             ; ACK dominant already queued at r3
rt_form:
        outtb   r0, r3, TXM
rt_form2:
        li      r2, E_FORM
        j       err_frame
rt_crc: outtb   r0, r3, TXM              ; CRC error: flag from EOF bit 1
        li      r2, E_CRC
        j       err_frame
rt_ovl: outtb   r0, r3, TXM
        li      r2, E_OVL
        j       err_frame

; =========================================================================
; TX loop, header field (arbitration): RX processing + monitoring.
; r7 = header shift word, bit 0 = the wire bit being sent now.
; =========================================================================
tx_bit: addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC
        waite   r2, r2
        bnto    tx_edge
tx_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r1, r1, RXPIN, 1
        xor     r2, r1, r7
        bbs     r2, 0, tx_mism
        srli    r7, r7, 1
        outtb   r7, r3, TXM              ; next wire bit
tx_proc:
        slli    r4, r4, 1
        or      r4, r4, r1
        crcfeed r1, 1
        slli    r5, r5, 1
        or      r5, r5, r1
        addi    r2, r4, 1
        andi    r2, r2, 0x1E
        bz      r2, tx_stuff
tx_next:
        djnz    r6, tx_bit
        j       tx_hdr_end
tx_edge:
        bbc     r4, 0, tx_samp
        sub     r2, r2, r3
        addi    r2, r2, NBTC
        bbs     r7, 0, L7_2              ; sending recessive: resync
        bge     r2, r0, tx_samp          ; sending dominant: no resync on e >= 0
L7_2:   addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, tx_clamp
        add     r3, r3, r2
        addi    r1, r3, SPC-NBTC
        b       tx_samp
tx_clamp:
        blt     r2, r0, L8_1
        addi    r3, r3, SJWC
        addi    r1, r3, SPC-NBTC
        b       tx_samp
L8_1:   addi    r3, r3, -SJWC
        addi    r1, r3, SPC-NBTC
        b       tx_samp
tx_mism:                                 ; monitored != sent
        bbc     r7, 0, tx_biterr         ; sent dominant, saw recessive: bit error
        sltiu   r2, r6, 7                ; r6 >= 7: ID10..ID0, RTR (arbitration field)
        bnz     r2, tx_biterr
        li      r7, h_hdr>>2             ; arbitration lost: receive from here on
        lw      r1, [r0+CNT_ARB]
        addi    r1, r1, 1
        sw      r1, [r0+CNT_ARB]
        li      r1, 0
rx_lost:                                 ; continue as the RX loop with b = 0
        slli    r4, r4, 1
        crcfeed r1, 1
        slli    r5, r5, 1
        addi    r2, r4, 1
        andi    r2, r2, 0x1E
        bz      r2, rx_stuff
        j       rx_next
tx_biterr:
        outtb   r0, r3, TXM
        li      r2, E_BIT
        j       err_frame

tx_stuff:                                ; stuff bit inside the header, while sending
        addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC
        waite   r2, r2
        bnto    ts_edge
ts_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r1, r1, RXPIN, 1
        xor     r2, r1, r7
        bbs     r2, 0, tx_biterr         ; a stuff bit can't lose arbitration
        srli    r7, r7, 1
        outtb   r7, r3, TXM
        slli    r4, r4, 1
        or      r4, r4, r1
        b       tx_next
ts_edge:
        bbc     r4, 0, ts_samp
        sub     r2, r2, r3
        addi    r2, r2, NBTC
        bbs     r7, 0, L9_2
        bge     r2, r0, ts_samp
L9_2:   addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, ts_clamp
        add     r3, r3, r2
        addi    r1, r3, SPC-NBTC
        b       ts_samp
ts_clamp:
        blt     r2, r0, L10_1
        addi    r3, r3, SJWC
        addi    r1, r3, SPC-NBTC
        b       ts_samp
L10_1:  addi    r3, r3, -SJWC
        addi    r1, r3, SPC-NBTC
        b       ts_samp

; ---- header sent: switch to the lean loop over the byte stream ----
tx_hdr_end:
        lw      r5, [r0+TXNH]            ; byte index of the bit already queued
        addi    r5, r5, TXS
        lb      r7, [r5]
        lb      r6, [r5+1]
        addi    r5, r5, 1
        andi    r4, r4, 1
; ---- lean TX loop: r7 = this bit's byte (queued), r6 = next byte, r5 -> r6
txl_bit:
        addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC
        waite   r2, r2
        bnto    txl_edge
txl_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r4, r1, RXPIN, 1
        xor     r2, r4, r7
        bbs     r2, 0, tx_biterr
        outtb   r6, r3, TXM
        bbs     r7, 1, tx_tail           ; END: that was the last stuffed bit
        mov     r7, r6
        lb      r6, [r5+1]
        addi    r5, r5, 1
        b       txl_bit
txl_edge:
        bbc     r4, 0, txl_samp
        sub     r2, r2, r3
        addi    r2, r2, NBTC
        bbs     r7, 0, L11_2
        bge     r2, r0, txl_samp
L11_2:  addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, txl_clamp
        add     r3, r3, r2
        addi    r1, r3, SPC-NBTC
        b       txl_samp
txl_clamp:
        blt     r2, r0, L12_1
        addi    r3, r3, SJWC
        addi    r1, r3, SPC-NBTC
        b       txl_samp
L12_1:  addi    r3, r3, -SJWC
        addi    r1, r3, SPC-NBTC
        b       txl_samp

; ---- transmitter tail: r3 = start of the CRC delimiter (recessive queued) ----
tx_tail:
        jal     bitsamp                  ; CRC delimiter
        bbc     r1, 0, rt_form
        jal     bitsamp                  ; ACK slot: someone must pull it dominant
        bbs     r1, 0, tt_ack
        jal     bitsamp                  ; ACK delimiter
        bbc     r1, 0, rt_form
        li      r6, 7
L13_3:  jal     bitsamp                  ; EOF 1..7: any dominant is a form error
        bbc     r1, 0, rt_form
        djnz    r6, L13_3
        sigclr  SIG_TXREQ                ; valid for the transmitter after EOF bit 7
        sigset  SIG_TXDONE
        li      r1, CNT_TXOK
        jal     r2, cnt_inc
        j       ifs
tt_ack: outtb   r0, r3, TXM              ; ACK error: flag from the ACK delimiter
        li      r2, E_ACK
        j       err_frame

; =========================================================================
; bitsamp: one bit with resync (non-critical paths). r3 = start of this bit
; (advanced), r4 = wire history (updated). Returns r1 = bit. Uses r2, lr r7.
; =========================================================================
bitsamp:
        addi    r1, r3, SPC
        addi    r2, r3, SPC-DLT
        addi    r3, r3, NBTC
        waite   r2, r2
        bnto    bs_edge
bs_samp:
        int     r1, r1
        watch   RXPIN, W_LOW
        bfe     r1, r1, RXPIN, 1
        slli    r4, r4, 1
        or      r4, r4, r1
        ret
bs_edge:
        bbc     r4, 0, bs_fix
        sub     r2, r2, r3
        addi    r2, r2, NBTC
        blt     r2, r0, L14_2
        inp     r1                       ; e >= 0 while we drive dominant: no resync
        bbc     r1, TXPIN, bs_fix
L14_2:  addi    r1, r2, SJWC
        sltiu   r1, r1, 2*SJWC+1
        bz      r1, bs_clamp
        add     r3, r3, r2
        b       bs_fix
bs_clamp:
        blt     r2, r0, L15_1
        addi    r3, r3, SJWC
        b       bs_fix
L15_1:  addi    r3, r3, -SJWC
bs_fix: addi    r1, r3, SPC-NBTC
        b       bs_samp

; =========================================================================
; error / overload frame. Entry: dominant queued at r3 (first flag bit),
; r2 = code. Sends 6 dominant bits, waits for recessive, 7 more recessive
; bits, then intermission.
; =========================================================================
err_now:                                 ; flag from the next bit boundary
        outtb   r0, r3, TXM
err_frame:
        sw      r2, [r0+ERRCODE]
        slli    r1, r2, 2
        addi    r1, r1, CNT_STUFF-4      ; E_STUFF -> CNT_STUFF, ...
        jal     r2, cnt_inc
        addi    r3, r3, 6*NBTC
        li      r1, 1
        outtb   r1, r3, TXM              ; release after 6 bits
        li      r4, 0
        li      r6, 8
L16_1:  jal     bitsamp                  ; superposed flags: up to 6 more dominant bits
        bbs     r1, 0, L17_2
        djnz    r6, L16_1
        j       integ                    ; stuck dominant: re-integrate
L17_2:  li      r6, 7
L18_3:  jal     bitsamp                  ; error delimiter bits 2..8
        bbc     r1, 0, rt_form
        djnz    r6, L18_3
; ---- intermission: 2 bits sampled here, the third is part of `idle` ----
ifs:    jal     bitsamp
        bbc     r1, 0, rt_ovl
        jal     bitsamp
        bbc     r1, 0, rt_ovl
        addi    r3, r3, NBTC             ; end of intermission bit 3
        b       idle

; cnt_inc: mem32[r1] += 1 (link r2, clobbers r6)
cnt_inc:
        lw      r6, [r1]
        addi    r6, r6, 1
        sw      r6, [r1]
        jr      r2

; DLC -> first RX field after the header: {bits << 16 | (rest/8) << 10 | handler}
DLC_TBL:
        .word   (15<<16)|(h_crc>>2)
        .word   (8<<16)|(h_dlast>>2), (16<<16)|(h_dlast>>2), (24<<16)|(h_dlast>>2), (32<<16)|(h_dlast>>2)
        .word   (32<<16)|(1<<10)|(h_d0>>2), (32<<16)|(2<<10)|(h_d0>>2), (32<<16)|(3<<10)|(h_d0>>2)
        .word   (32<<16)|(4<<10)|(h_d0>>2), (32<<16)|(4<<10)|(h_d0>>2), (32<<16)|(4<<10)|(h_d0>>2)
        .word   (32<<16)|(4<<10)|(h_d0>>2), (32<<16)|(4<<10)|(h_d0>>2), (32<<16)|(4<<10)|(h_d0>>2)
        .word   (32<<16)|(4<<10)|(h_d0>>2), (32<<16)|(4<<10)|(h_d0>>2)

; =========================================================================
; thread 1: host agent. H2C: {op[7:0]=1 SEND, ID[26:16], RTR[15], DLC[11:8]}
; + D0 (bytes 0..3, byte 0 first on the wire in bits 31:24) + D1; 0xFFFFFFFF halts.
; C2H: RX record {0x1, hdr}, D0, D1, SOF time; TX done {0x2, 0}.
; =========================================================================
        .org    0x200
t1:     li      r1, NBTC                 ; ---- bit-timing floor checks (halt 0xC1 on failure) ----
        li      r2, 100
        blt     r1, r2, bad_cfg          ; NBTC < 100 cycles/bit
        li      r1, CAN_PS2*CAN_BRP
        li      r2, 20
        blt     r1, r2, bad_cfg          ; PHASE_SEG2 < 20 cycles (IPT floor)
        li      r1, CAN_SJW
        li      r2, 1
        blt     r1, r2, bad_cfg          ; SJW < 1
        li      r2, 4
        blt     r2, r1, bad_cfg          ; SJW > 4
        li      r2, CAN_PS1
        blt     r2, r1, bad_cfg          ; SJW > PS1
        li      r2, CAN_PS2
        blt     r2, r1, bad_cfg          ; SJW > PS2
        li      r1, 1+CAN_PROP+CAN_PS1+CAN_PS2
        li      r2, 8
        blt     r1, r2, bad_cfg          ; TQ/bit < 8
        li      r2, 25
        blt     r2, r1, bad_cfg          ; TQ/bit > 25
        li      r1, CAN_PROP
        li      r2, 1
        blt     r1, r2, bad_cfg          ; PROP < 1
        li      r2, 8
        blt     r2, r1, bad_cfg          ; PROP > 8
        li      r1, CAN_PS1
        li      r2, 1
        blt     r1, r2, bad_cfg          ; PS1 < 1
        li      r2, 8
        blt     r2, r1, bad_cfg          ; PS1 > 8
        b       cfg_ok
bad_cfg:
        halt    0xC1
cfg_ok: li      r1, 14
        crccfg  r1
        li      r1, 0x4599
        crcpoly r1
t1_loop:
        lw      r1, [r0+RXTAIL]
        lw      r2, [r0+RXHEAD]
        bne     r1, r2, t1_rx
        rdstat  r2
        bbs     r2, 13, t1_txd           ; SIG_TXDONE
        bbs     r2, 12, t1_loop          ; a frame is still pending: no new SEND yet
        popnb   r1
        bnto    t1_cmd
        b       t1_loop
t1_rx:  lw      r2, [r1+RXRING]
        lui     r3, 0x1000
        or      r2, r2, r3
        push    r2
        lw      r2, [r1+RXRING+4]
        push    r2
        lw      r2, [r1+RXRING+8]
        push    r2
        lw      r2, [r1+RXRING+12]
        push    r2
        addi    r1, r1, 16
        andi    r1, r1, 0x7F
        sw      r1, [r0+RXTAIL]
        b       t1_loop
t1_txd: sigclr  SIG_TXDONE
        lui     r1, 0x2000
        push    r1
        b       t1_loop
t1_cmd: li      r2, -1
        beq     r1, r2, t1_halt
        bfe     r2, r1, 16, 11           ; ID
        slli    r2, r2, 7
        bbc     r1, 15, L19_1
        ori     r2, r2, 0x40             ; RTR
L19_1:  bfe     r3, r1, 8, 4
        or      r2, r2, r3               ; r2 = 18 header bits after SOF
        pop     r4
        sw      r4, [r0+T1_D0]
        pop     r4
        sw      r4, [r0+T1_D1]
        li      r6, 0                    ; data bytes = RTR ? 0 : min(DLC, 8)
        bbs     r2, 6, L20_2
        andi    r6, r2, 15
        sltiu   r1, r6, 9
        bnz     r1, L20_2
        li      r6, 8
L20_2:  sw      r6, [r0+T1_N]
        crcinit r0                       ; CRC-15 over SOF..data (SOF = 0 adds nothing)
        srli    r1, r2, 16
        crcfeed r1, 2
        srli    r1, r2, 8
        crcfeed r1, 8
        crcfeed r2, 8
        li      r3, TXS
        li      r5, 0b10101              ; so that SOF + 4 dominant bits stuff
        sw      r2, [r0+T1_V]
        li      r2, 0
        li      r4, 1
        jal     t1_bits                  ; SOF
        lw      r2, [r0+T1_V]
        li      r4, 18
        jal     t1_bits                  ; ID, RTR, IDE, r0, DLC
        li      r1, TXS
        sub     r1, r3, r1
        sw      r1, [r0+TXNH]            ; byte index of the first bit after the header
        sw      r0, [r0+T1_K]
L21_3:  lw      r1, [r0+T1_K]
        lw      r6, [r0+T1_N]
        beq     r1, r6, L24_6
        addi    r6, r1, 1
        sw      r6, [r0+T1_K]
        sltiu   r6, r1, 4
        bz      r6, L22_4
        lw      r2, [r0+T1_D0]
        b       L23_5
L22_4:  lw      r2, [r0+T1_D1]
L23_5:  andi    r1, r1, 3
        slli    r1, r1, 3
        sll     r2, r2, r1               ; byte k (byte 0 = bits 31:24) to the top
        srli    r2, r2, 24
        crcfeed r2, 8
        li      r4, 8
        jal     t1_bits
        b       L21_3
L24_6:  crcrd   r2
        lw      r1, [r0+T1_FLT]          ; fault injection (test only): XOR into the CRC
        xor     r2, r2, r1
        li      r4, 15
        jal     t1_bits
        lb      r1, [r3-1]               ; END on the last stuffed bit
        ori     r1, r1, 2
        sb      r1, [r3-1]
        li      r1, 1                    ; CRC delimiter (recessive) after END
        sb      r1, [r3]
        lw      r6, [r0+TXNH]            ; header shift word: wire bits 0..TXNH
        li      r4, TXS
        add     r6, r6, r4
        li      r2, 0
L25_7:  lb      r1, [r6]
        andi    r1, r1, 1
        slli    r2, r2, 1
        or      r2, r2, r1
        addi    r6, r6, -1
        bge     r6, r4, L25_7
        sw      r2, [r0+TXH]
        sigset  SIG_TXREQ
        b       t1_loop
t1_halt:
        halt    0

; t1_bits: append r4 (>= 1) bits of r2, MSB first, to the TX stream at r3,
; inserting a complement bit after 5 equal wire bits (r5 = wire history).
; Clobbers r1, r4, r6; link r7.
t1_bits:
        addi    r4, r4, -1
        srl     r1, r2, r4
        andi    r1, r1, 1
        sb      r1, [r3]
        addi    r3, r3, 1
        slli    r5, r5, 1
        or      r5, r5, r1
        addi    r6, r5, 1
        andi    r6, r6, 0x1E
        bnz     r6, L26_1
        xori    r1, r1, 1
        sb      r1, [r3]
        addi    r3, r3, 1
        slli    r5, r5, 1
        or      r5, r5, r1
L26_1:  bnz     r4, t1_bits
        jr      r7
