; eth10_tx.s -- 10BASE-T (IEEE 802.3 clause 14) Ethernet transmitter, thread 0
; only. Manchester at 10 Mbit/s (SPER = 5.0 cycles/bit at 50 MHz) on SER0,
; S_DIFF: TD+ = pin 10 (uo_out[2]), TD- = pin 11 (uo_out[3], driven as the
; automatic complement). While the serializer is not driving (before the
; first frame, between frames, and after TP_IDL) POUT drives both pins to 0V.
;
; Two independent activities share thread 0's one instruction stream:
;   (a) Normal Link Pulses (NLP, 14.2.1.1): a 100 ns (5-cycle) positive pulse
;       on {TD+,TD-} every P_NLP cycles, made with two timed POUT writes
;       (OUTT) queued just before they are due so the hardware fires them
;       exactly on time regardless of what the CPU is doing elsewhere.
;   (b) On a host command, one fixed Ethernet II / IPv4 / UDP frame with the
;       IPv4/UDP checksums and the FCS (CRC-32 via the thread's CRC unit)
;       computed at run time, sent as Manchester through SER0, followed by
;       TP_IDL (14.3.1.2.1: a single held positive pulse, not a return to
;       true silence, so a receiver's squelch/carrier-sense can tell "frame
;       just ended" from "still receiving"). TX_IDL_HOLD=13 cycles (260 ns)
;       below is the *intended extra hold* past the frame's real last bit
;       this firmware asks for; the actual measured plateau is ~18 cycles
;       (360 ns) -- TX_IDL_HOLD plus the fixed instruction latency between
;       SSTAT clearing (sf_wait_done, below) and SSTOP's pin release taking
;       effect, which is not itself part of the 260 ns figure. See
;       test/system/test_fw_eth.py's test_fw_eth10_tx_frame for the actual
;       [16, 20]-cycle (320-400 ns) band this is checked against and why.
; Link pulses are suspended for the duration of a frame and restart exactly
; one P_NLP after the start of that frame's TP_IDL (14.2.1.1), which is why
; the main loop resets the NLP schedule at the end of send_frame instead of
; free-running through the transmit.
;
; TP_IDL's start is detected by polling SSTAT (SS_TXBUSY/SS_HOLDFULL), not
; by waiting for a fixed TIME computed as t0 + NWORDS*32*5: SSTART's own
; dispatch latency (the CPU reaches the actual `sstart` instruction some
; cycles after the `t0` value it was given, and a late SSTART, ISA.md
; sec 1.5, starts the timeline at once: bit 0 goes out in the cycle after
; the `sstart`, and the boundaries still behind TIME follow one per cycle
; until the t0 grid is caught up) means bit 0 does not
; always fire exactly at t0, so a t0-relative guess for "the frame is done"
; can land before the real last bit has actually gone out -- on real
; hardware this was observed to land at the *same* cycle real data
; finished, leaving a TP_IDL plateau of only ~1 cycle instead of the
; intended TX_IDL_HOLD. Polling the unit's own tx_busy/hold_full status
; is exact regardless of that dispatch latency.
;
; Manchester mid-bit quantisation vs. clause 14 jitter: SPER_10M = 0x500 is
; exactly 5.0 cycles/bit (100 ns at 50 MHz, no 24.8 fractional remainder),
; but the hardware's mid-bit point is a single floor(period/2) = floor(2.5)
; = 2-cycle offset from each bit boundary (ISA.md 4.7), so every bit's own
; two halves split 2 cycles (40 ns) then 3 cycles (60 ns) -- not 2.5+2.5,
; since there is no half-cycle at a 50 MHz clock. This is a fixed, entirely
; deterministic 2/3-cycle (equivalently, +-10 ns from the ideal 50 ns
; midpoint) split, the same on every single bit of every frame -- duty-cycle
; quantisation from encoding a 10 Mbit/s (100 ns) signal on a 50 MHz (20 ns)
; grid, not random jitter, and not data-dependent. IEEE 802.3 clause
; 14.3.1.2.3's own transmit-timing allowance for 10BASE-T, per UNH-IOL
; 10BASE-Te #14.1.10/#14.1.11, is +-11 ns at the 8.0/8.5 BT crossings with
; the twisted-pair model, +-20 ns without it. This hardware's fixed 2/3-
; cycle split gives +-10 ns at the 8.5 BT crossing -- inside the +-11 ns
; figure, but without margin to spare. test/tempo_tb/models/eth10.py's
; Eth10Monitor uses tol_cycles=1.5 (30 ns) -- three times this 10 ns
; quantisation, looser than the standard's own tolerance -- so the
; monitor's self-clocking decoder (which re-derives each bit's window
; from the actual first edge, not a free-running clock) comfortably
; absorbs this hardware's known, bounded quantisation without being so
; loose it would also wave through a real, larger timing fault (a full
; bit period off is still 5 cycles away). tol_cycles is a test-harness
; margin, not a claim that this hardware meets clause 14's transmit
; jitter spec with room to spare.
;
; Host protocol:
;   H2C word 1          -> send the frame with a correct FCS
;   H2C word 3          -> send the frame with FCS ^ 1 (negative test: the
;                          peer model/receiver must reject it)
;   H2C word 0xFFFFFFFF -> halt 0
;   C2H                 -> the FCS actually put on the wire (PUSHNB, so a
;                          full C2H FIFO can never stall NLP timing)
;
; Memory map (byte addresses):
;   0x000 j start
;   0x004 P_NLP      NLP period, cycles (host-writable; default 800000 = 16 ms,
;                    a real firmware would use this constant directly --
;                    test/system/test_fw_eth.py shortens it to 1000 = 20 us
;                    and scales the peer model's clause-14 timers to match)
;   0x008 S_FRAMES   frames sent so far (debug)
;   0x00C S_T0       TIME of the last frame's bit-0 boundary (debug)
;   0x010 S_FCS      last FCS value put on the wire (debug / host readback)
;   0x014 S_NLPNEXT  TIME of the next NLP rising edge not yet queued (internal;
;                    not part of the host-facing protocol)
;   0x018 S_CORRUPT  0/1: corrupt the FCS on the frame now being sent (internal)
;   0x01C S_SAVEDLR  send_frame's saved link register, so it can itself call
;                    leaf subroutines without losing its return address
;                    (internal; TEMPO has one link register, r7, so a routine
;                    that calls another must save it across that call)
;   0x020-0x067 FRAME, 72 bytes on the wire (preamble+SFD, header, FCS
;               placeholder); see the byte layout below.
;   0x068...    code
;
; FRAME layout (offsets relative to FRAME):
;   +0..+6  0x55 x7, +7 0xD5             preamble + SFD
;   +8..+13 dst  ff:ff:ff:ff:ff:ff       (broadcast)
;   +14..+19 src 02:54:45:4d:50:4f
;   +20..+21 ethertype 0x0800 (IPv4)
;   +22..+41 IPv4 header (20 bytes); checksum at +32..+33 (computed here)
;            169.254.0.42 -> 255.255.255.255, TTL 64, protocol 17 (UDP),
;            total length 46, id 0, flags 0x4000 (DF)
;   +42..+49 UDP header (8 bytes): 4660 -> 3341, length 26,
;            checksum at +48..+49 (computed here, with the pseudo-header)
;   +50..+67 payload, 18 bytes, "Hello from TEMPO!\n" (the host may replace
;            these 18 bytes -- see test/system/test_fw_eth.py -- by writing
;            the 5 words at absolute address 0x050; the first word's low two
;            bytes are the UDP checksum field and are ignored, since it is
;            always recomputed before the frame is sent)
;   +68..+71 FCS (CRC-32 over +8..+67, i.e. dst..payload, 60 bytes; computed
;            here). Stored (and sent) as a 32-bit little-endian word, which
;            is exactly the FCS's 4 little-endian wire bytes (LSB-first
;            transmission, ISA.md 4.8's BREV(CRCRD)^0xFFFFFFFF == zlib.crc32).
;
; Default frame's checksums (verified against a from-scratch Python
; implementation and zlib.crc32, not derived from this firmware):
; IP checksum 0x9097, UDP checksum 0x6584, FCS 0x38EF3C94 (wire bytes
; 94 3c ef 38).
.include "fw/lib/tempo.inc"

; ---- serializer config words (fw/lib/tempo.inc primitives combined here) ----
.equ CFG_TX_PRE, S_MANCH | S_DIFF | (PIN_UO2 << S_OUTPIN)                ; tx_en=0, idle=0
.equ CFG_TX_ON,  CFG_TX_PRE | S_TXEN
.equ CFG_TX_END, CFG_TX_ON  | S_IDLE1
.equ SPER_10M,   0x500                       ; 5.0 cycles/bit, 24.8 fixed point

.equ TD_MASK, (1 << PIN_UO2) | (1 << PIN_UO3)   ; TD+ (pin 10), TD- (pin 11)
.equ TD_HI,   (1 << PIN_UO2)                    ; {TD+=1, TD-=0}: a positive NLP pulse
.equ NLP_WIDTH, 5                               ; 100 ns at 50 MHz
.equ NLP_LOOKAHEAD, 64                          ; queue the next NLP pair this far ahead
.equ TX_IDL_HOLD, 13                            ; extra cycles TP_IDL holds positive
                                                 ; after the real end of the frame (260 ns)

.equ NWORDS, 18                     ; 72-byte frame / 4
.equ FCS_WORDS, 15                  ; words covered by the FCS (dst..payload, 60 bytes)
.equ IP_HDR_LEN, 20
.equ UDP_SPAN, 26                   ; UDP header + payload, 8+18 bytes (contiguous)
.equ UDP_LEN, 26                    ; baked into the template's UDP length field
.equ PSEUDO_TAIL, 0x0011 + UDP_LEN  ; pseudo-header's (zero,proto=17) + udp length, pre-summed

; CRC-32 (Ethernet FCS): width 32, refin 1 (ISA.md 4.8 / docs/spec/ISA.md 4.8)
.equ CRC32_CFG,  0x11F
.equ CRC32_INIT, 0xFFFFFFFF
.equ CRC32_POLY, 0x04C11DB7

.equ H2C_SEND,       1
.equ H2C_SEND_BADFCS, 3
.equ H2C_HALT,       0xFFFFFFFF

        j       start
.org 1
P_NLP:      .word 800000       ; 16 ms default; test/system/test_fw_eth.py shortens this
.org 2
S_FRAMES:   .word 0
.org 3
S_T0:       .word 0
.org 4
S_FCS:      .word 0
.org 5
S_NLPNEXT:  .word 0
.org 6
S_CORRUPT:  .word 0
.org 7
S_SAVEDLR:  .word 0
.org 8
FRAME:
        .byte 0x55,0x55,0x55,0x55,0x55,0x55,0x55,0xD5      ; preamble + SFD
        .byte 0xFF,0xFF,0xFF,0xFF,0xFF,0xFF                ; dst (broadcast)
        .byte 0x02,0x54,0x45,0x4D,0x50,0x4F                ; src
        .byte 0x08,0x00                                    ; ethertype = IPv4
        .byte 0x45,0x00                                    ; version/IHL, DSCP/ECN
        .byte 0x00,0x2E                                    ; total length = 46
        .byte 0x00,0x00                                    ; identification
        .byte 0x40,0x00                                    ; flags (DF), frag offset
        .byte 0x40,0x11                                    ; TTL=64, protocol=UDP(17)
        .byte 0x00,0x00                                    ; header checksum (computed)
        .byte 0xA9,0xFE,0x00,0x2A                          ; src ip 169.254.0.42
        .byte 0xFF,0xFF,0xFF,0xFF                          ; dst ip 255.255.255.255
        .byte 0x12,0x34                                    ; udp src port 4660
        .byte 0x0D,0x0D                                    ; udp dst port 3341
        .byte 0x00,0x1A                                    ; udp length = 26
        .byte 0x00,0x00                                    ; udp checksum (computed)
        .string "Hello from TEMPO!\n"                      ; 18-byte payload
        .word 0                                            ; FCS (computed)

.equ FCS_START, FRAME + 8           ; = FRAME + 2*4, first byte covered by the FCS
.equ IP_HDR, FRAME + 22
.equ IP_CKSUM, FRAME + 32
.equ UDP_HDR, FRAME + 42
.equ UDP_CKSUM, FRAME + 48
.equ UDP_PSEUDO_IPS, FRAME + 34     ; src ip + dst ip, 8 bytes (part of the pseudo-header)

; ---------------------------------------------------------------------------
start:
        li      r1, CRC32_CFG
        crccfg  r1
        li      r1, CRC32_POLY
        crcpoly r1                      ; width already 32 from CRCCFG above (ISA.md 4.8)
        rdtime  r1
        addi    r1, r1, 200
        sw      r1, [r0 + S_NLPNEXT]    ; first NLP pulse ~4 us after boot

; ---- main loop: keep the NLP schedule fed, and poll for a host command ----
main:
        lw      r1, [r0 + S_NLPNEXT]
        rdtime  r2
        sub     r2, r1, r2              ; r2 = S_NLPNEXT - now
        slti    r2, r2, NLP_LOOKAHEAD   ; due (or already late)?
        beq     r2, r0, main_poll
        li      r6, TD_HI
        outt    r6, r1, TD_MASK         ; rise at r1
        addi    r5, r1, NLP_WIDTH
        outt    r0, r5, TD_MASK         ; fall at r1+5: exactly a 100 ns pulse
        lw      r4, [r0 + P_NLP]
        add     r1, r1, r4
        sw      r1, [r0 + S_NLPNEXT]
main_poll:
        popnb   r1
        bto     main                    ; H2C empty: keep polling/pulsing
        li      r2, H2C_HALT
        beq     r1, r2, do_halt
        li      r2, 1
        sub     r2, r1, r2              ; 0 for cmd 1, 2 for cmd 3
        srli    r2, r2, 1               ; 0 = send clean, 1 = corrupt the FCS
        sw      r2, [r0 + S_CORRUPT]
        call    send_frame
        b       main
do_halt:
        halt    0

; ---------------------------------------------------------------------------
; send_frame: compute the IPv4/UDP checksums and the FCS (corrupting it if
; S_CORRUPT is set), then transmit the frame through SER0 and TP_IDL, and
; restart the NLP schedule one P_NLP after TP_IDL's start. Calls leaf
; subroutines, so it saves/restores its own r7 (TEMPO has one link register)
; around them.
send_frame:
        sw      r7, [r0 + S_SAVEDLR]

        ; ---- IPv4 header checksum ----
        sb      r0, [r0 + IP_CKSUM + 0]
        sb      r0, [r0 + IP_CKSUM + 1]
        li      r1, 0
        li      r2, IP_HDR
        li      r3, IP_HDR_LEN
        call    cksum_add
        call    cksum_fold
        not     r1, r1
        andi    r1, r1, 0xFFFF
        srli    r4, r1, 8
        sb      r4, [r0 + IP_CKSUM + 0]
        sb      r1, [r0 + IP_CKSUM + 1]

        ; ---- UDP checksum (pseudo-header: src ip, dst ip, zero+proto, udp length) ----
        sb      r0, [r0 + UDP_CKSUM + 0]
        sb      r0, [r0 + UDP_CKSUM + 1]
        li      r1, 0
        li      r2, UDP_PSEUDO_IPS
        li      r3, 8
        call    cksum_add
        li      r4, PSEUDO_TAIL
        add     r1, r1, r4
        li      r2, UDP_HDR
        li      r3, UDP_SPAN
        call    cksum_add
        call    cksum_fold
        not     r1, r1
        andi    r1, r1, 0xFFFF
        bnz     r1, sf_udp_nz
        li      r1, 0xFFFF               ; RFC 768: an all-zero checksum is sent as all-ones
sf_udp_nz:
        srli    r4, r1, 8
        sb      r4, [r0 + UDP_CKSUM + 0]
        sb      r1, [r0 + UDP_CKSUM + 1]

        ; ---- FCS ----
        call    compute_fcs              ; -> r1
        lw      r2, [r0 + S_CORRUPT]
        beq     r2, r0, sf_fcs_ok
        xori    r1, r1, 1                ; negative test: one flipped bit
sf_fcs_ok:
        sw      r1, [r0 + FRAME + 68]
        sw      r1, [r0 + S_FCS]
        pushnb  r1                       ; report the FCS actually sent (never blocks)
        lw      r2, [r0 + S_FRAMES]
        addi    r2, r2, 1
        sw      r2, [r0 + S_FRAMES]

        ; ---- transmit: Manchester, SER0, S_DIFF, 5.0 cycles/bit ----
        li      r1, CFG_TX_PRE
        scfg    0, r1
        li      r1, SPER_10M
        sper    0, r1
        rdtime  r2
        addi    r2, r2, 64               ; t0: comfortably in the future
        sw      r2, [r0 + S_T0]
        addi    r3, r2, -3
        waitt   r3, 0                    ; close to t0 before connecting the pins
        li      r1, CFG_TX_ON
        scfg    0, r1                    ; tx_en=1
        sstart  0, r2                    ; anchor the timeline at t0=r2, start

        li      r4, FRAME
        li      r5, NWORDS
sf_txloop:
        lw      r6, [r4 + 0]
        sout    0, r6, 32                ; blocks while the holding register is full
        addi    r4, r4, 4
        djnz    r5, sf_txloop

        li      r1, CFG_TX_END
        scfg    0, r1                    ; idle=1: the next no-word boundary starts TP_IDL
sf_wait_done:
        sstat   r1, 0                    ; poll for the real end of the frame (see the
        bbs     r1, SS_TXBUSY, sf_wait_done    ; header note above on why a t0-relative
        bbs     r1, SS_HOLDFULL, sf_wait_done  ; guess is not used here)

        rdtime  r6                       ; T_end = TP_IDL's start, measured for real
        lw      r4, [r0 + P_NLP]
        add     r5, r6, r4
        sw      r5, [r0 + S_NLPNEXT]     ; NLPs restart exactly one P_NLP after TP_IDL start

        addi    r3, r6, TX_IDL_HOLD      ; hold TP_IDL positive a further TX_IDL_HOLD cycles
        waitt   r3, 0
        sstop   0                        ; release TD+/TD- to POUT (0,0): TP_IDL -> 0 V

        lw      r7, [r0 + S_SAVEDLR]
        ret

; ---------------------------------------------------------------------------
; cksum_add: one's-complement running sum of 16-bit big-endian words over
; [r2, r2+r3), r3 bytes (must be even -- true of every span used above).
; In/out: r1 = accumulator (32-bit, not yet folded/complemented).
; In: r2 = base address, r3 = length in bytes. Clobbers r2, r4, r5, r6. Leaf.
cksum_add:
        add     r6, r2, r3               ; r6 = end address
ca_loop:
        beq     r2, r6, ca_done
        lb      r4, [r2 + 0]
        lb      r5, [r2 + 1]
        slli    r4, r4, 8
        or      r4, r4, r5
        add     r1, r1, r4
        addi    r2, r2, 2
        b       ca_loop
ca_done:
        ret

; cksum_fold: fold r1 (32-bit accumulated sum) into 16 bits with end-around
; carry. In/out: r1. Clobbers r4. Leaf.
cksum_fold:
        srli    r4, r1, 16
        andi    r1, r1, 0xFFFF
        add     r1, r1, r4
        srli    r4, r1, 16
        andi    r1, r1, 0xFFFF
        add     r1, r1, r4
        ret

; compute_fcs: CRC-32 (Ethernet FCS) over FCS_START .. FCS_START+FCS_WORDS*4-1
; (dst..payload, 60 bytes), fed LSB-first per byte (refin=1, ISA.md 4.8).
; Out: r1 = FCS = BREV(CRCRD) ^ 0xFFFFFFFF (== zlib.crc32 of that span).
; Clobbers r2, r3, r4. Leaf.
compute_fcs:
        li      r1, CRC32_INIT
        crcinit r1
        li      r2, FCS_START
        li      r3, FCS_WORDS
cf_loop:
        lw      r4, [r2 + 0]
        crcfeed r4, 8                    ; byte 0 (lowest address) first
        srli    r4, r4, 8
        crcfeed r4, 8                    ; byte 1
        srli    r4, r4, 8
        crcfeed r4, 8                    ; byte 2
        srli    r4, r4, 8
        crcfeed r4, 8                    ; byte 3 (highest address)
        addi    r2, r2, 4
        djnz    r3, cf_loop
        crcrd   r1
        brev    r1, r1
        not     r1, r1
        ret
