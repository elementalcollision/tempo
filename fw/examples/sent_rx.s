; sent_rx.s -- SAE J2716 SENT receiver (the ECU side): learns the tick from the 56-tick calibration / synchronisation pulse of every
; message, decodes the status, 1 to 6 data nibbles and the CRC nibble from the falling-edge-to-falling-edge intervals (12 + value
; ticks), checks the CRC, handles the optional pause pulse, and reports each good frame and each error class to the host.
; Thread 0 only; the SENT line (after the line receiver) on ui_in[3] (pin 19).
;
; POST-FREEZE WORK, 2026-11-12. The RTL is unchanged since the v0.3-signoff tag (42399f0, 2026-09-21); this firmware, the stream
; helpers added to the independent peer model test/tempo_tb/models/sent.py (stream_edges, Drive) and its tests
; (test/tempo_tb/tests/test_sent_rx_iss.py, test_sent_stream.py, test/system/test_fw_sent_rx.py) were added afterwards, with no
; change to src/, the ISA, the assembler or the ISS. It is the other half of sent_tx.s: that one writes edges at computed times,
; this one reads them with the edge watcher.
;
; WHY. Time is the data, and the receiver has no clock of its own to trust: it measures. WATCH on the falling edge latches every
; fall and WAITE returns the TIME of it (ISA.md 4.6), so an interval is a subtraction, exact to the cycle, whatever the thread was
; doing between edges. The calibration pulse is T = 56 ticks in cycles; a nibble is round(56 d / T) - 12 for an interval d, done
; with shifts, adds and compares (no divider, no loop over the quotient); the CRC runs on the CRC unit (ISA.md 4.8): the same
; polynomial 0xD and seed 3 as sent_tx.s (seed 3 = 0101 x^4 mod G, so the unit's direct algorithm gives exactly the recommended
; CRC of J2716 2010 after the data nibbles; the legacy CRC of 2008 is three more zero bits). A table or software CRC was not
; needed: the unit does the SENT 4-bit CRC with that seed (checked against the model's crc4 by every test stream).
;
; IMAGE: 215 words of code (0x000-0x35B), plus the four default configuration words at 0xF00.
;
; THE PROTOCOL (as test/tempo_tb/models/sent.py has it; SAE J2716 itself was not available, see the model for its sources and
; disputes)
;   message   sync 56 ticks, status 12 + s, data D1..Dn 12 + d (n = 1..6), CRC 12 + c, optional pause (12..768 ticks); the next
;             message's sync fall closes the last pulse, no gap. Intervals are measured from fall to fall; a nibble is
;             round-half-up(d / tick) - 12 and must be 0..15 (11.5 <= d/tick < 27.5)
;   tick      learnt from every message: T = the interval of its calibration pulse (cycles), which must lie within +-20 % of the
;             nominal 56 ticks (the model's figure, from the NXP and TI notes; one note says +-25 %: not used), edges inclusive,
;             exact in integers: 40 T >= 7 NOM and 80 T <= 21 NOM with NOM the nominal tick in 24.8 cycles
;
; CONFIGURATION (byte addresses; the host writes them before CTRL.run; they are read once when the thread starts, so a change
; needs the thread restarted)
;   0xF00 NOM     nominal tick, 24.8 cycles (default 150 x 256 = 3 us); clamped to 150 x 256 .. 4500 x 256 (3 us .. 90 us) and
;                 counted. Accepted measured ticks are therefore 0.8 x 150 = 120 .. 1.2 x 4500 = 5400 cycles (2.4 us .. 108 us)
;   0xF04 NDATA   data nibbles per message 1..6 (default 6); clamped and counted
;   0xF08 PAUSE   0: no pause pulse after the CRC nibble (default); non-zero: one pause pulse after every message
;   0xF0C MODE    bit 0: 0 recommended CRC (default), 1 legacy CRC; other bits ignored
;   The receiver cannot tell a pause pulse from the next calibration pulse by length alone, so PAUSE must match the sender.
;
; STATE (r5): HUNT silent, looking for a calibration pulse in the window; EXPECT a calibration pulse is due right after a good
;   message (one that is not in the window is reported); MSG in a message; PAUSE the pause pulse is due. After any error the
;   receiver hunts silently, as the model does; a pulse of nibble length that is out of range but in the calibration window (a
;   message cut short by the next one) is reported and taken as the new calibration pulse.
;
; HOST PORT. C2H, one word per event, PUSHNB: a full FIFO (4 entries) drops the record and counts it (0xF54); the counters stay
; exact. Bits [31:28] are the type:
;   0 FRAME   good CRC: [3:0] status, [4k+3:4k] data nibble k (k = 1..n, D1 first), as the H2C word of sent_tx.s; unused nibbles 0
;   1 CRC     [3:0] status, [7:4] received CRC nibble, [11:8] computed CRC nibble, [15:12] n; the data is not delivered
;   2 CAL     [23:0] the interval (cycles, clipped to 2^24-1) of a pulse that was due to be a calibration pulse and is not
;   3 NIB     [27:24] position (0 status, 1..n data, n+1 CRC), [23:0] the interval (cycles, clipped): out of 12..27 ticks
;   4 PAUSE   [23:0] the interval: the pause pulse is outside 12..768 ticks (the frame was reported before)
; A FRAME / CRC record is pushed when the CRC nibble's closing fall has been seen, before the pause pulse.
; COUNTERS (SRAM, zeroed at start): 0xF40 good frames, 0xF44 CRC errors, 0xF48 CAL, 0xF4C NIB, 0xF50 PAUSE, 0xF54 records
;   dropped, 0xF58 configuration fields clamped, 0xF5C calibration pulses accepted, 0xF60 the last accepted calibration interval.
; In force (scratch): 0xF20-0xF38.
;
; TIMING BUDGET (50 MHz; measured on the ISS, test_sent_rx_iss.py E16; the RTL is checked in test_fw_sent_rx.py)
;   per edge   the handler runs from the WAITE that returns an edge to the next WAITE: at most 102 cycles over a stream with every
;              path (sync, nibbles 0 and 15, good and bad CRC, pause, every error); start-up (counter zeroing, configuration)
;              takes 3006 cycles before the first WAITE, and the first fall is only a reference
;   interval   the shortest interval is 12 ticks: 1440 cycles at the lowest accepted tick (120 cycles), 1800 at the standard
;              3 us tick. The watcher latches one fall while the handler runs (ISA.md 4.6, a second one sets overrun and is lost),
;              and the handler is far shorter than the interval, so no fall is ever pending for more than one handler run
;   latency    the C2H record is visible 86 cycles after the closing fall of a good frame on the pad, 110 after a CRC error
;   headroom   not contract: with NOM_MIN lowered the worst stream (all nibbles 0, 12 ticks) is received down to 6 cycles per tick
;   range      supported measured tick: 120 .. 5400 cycles (2.4 us .. 108 us): tested at 120, 150 and 180 (nominal 150), 138 and 207 (nominal 172.5), 3600 and 5400 (nominal 4500); a calibration pulse 0.1 % outside the window is a CAL error
;
; LIMITS (not done, on purpose): only falling edges are watched, so the low time of a pulse (>= 5 ticks) is not checked; no check
; that successive calibration pulses differ by under 1/64; no deglitching: a fall closer than one handler run to the last is
; lost, and any extra fall is an out-of-range interval; a pulse that is not a whole number of ticks is rounded, not flagged (the
; model flags more than 0.25 tick); no constant-message-length check; the slow serial channel in the status nibble is not decoded
; (the status is delivered whole); the nominal tick and the pause setting are configuration, not learnt; the electrical layer is
; the line receiver's; a line stuck low or high gives no edge and so no record.
;
; TESTS: test_sent_rx_iss.py (peer-model-driven scenarios, planted faults all killed), test_sent_stream.py (the model helpers),
; test_fw_sent_rx.py (the RTL).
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
        sub     r1, r1, r7               ; u = x - 23 T; x < 23 T wraps to a huge unsigned number: caught below too
        lw      r7, [r0 + V_T]
        slli    r7, r7, 5
        bgeu    r1, r7, nibbad           ; u >= 32 T (or wrapped): not a nibble; 11.5 <= d/tick < 27.5 is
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
