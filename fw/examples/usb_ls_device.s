; usb_ls_device.s -- USB 1.1 low-speed (1.5 Mbit/s) device, single thread.
;
; D- = uio[0] (pin 0), D+ = uio[1] (pin 1), driven as a differential pair via
; the TX serializer's S_DIFF mode; idle state is J (D- = 1, D+ = 0).
;
; TX (serializer 0, SER_TX): NRZI + S_DIFF, LSB first, idle J. Every response
; packet (ACK/NAK/STALL, the status ZLP and every GET_DESCRIPTOR data packet)
; is PRECOMPUTED off-chip -- tools/tempo/usb_pktgen.py, not part of the
; build -- into a fixed-format "packet record": {n, T(n), T(n+2), T(n+3),
; nwords, up to 4 words of stuffed logical bits, LSB-first, padded with 1s}.
; Bit-stuffing is therefore a build-time operation; the hardware does the
; NRZI encoding and the D+ = ~D- mirroring. test/tempo_tb/tests/
; test_usb_model.py regenerates every PKT_* record below from the
; descriptor bytes in test/system/test_fw_usb.py and checks both the
; generated words (byte-for-byte against the literals below) and the
; round-trip decode back to those same bytes.
;
; RX (serializer 1, SER_RX): raw NRZ level capture on D- only (no clock
; recovery, no line coding -- ISA.md 4.7 note: "the receiver commits the
; sampled line level for NRZ and NRZI alike"). NRZI decode and bit-destuffing
; are done in software, one raw bit (SIN nbits=1) at a time, so a byte is
; complete and its CRC feed can start the instant its last bit is sampled
; -- see the CRC16-in-rx_capture note below and docs/spec/PROGRAMMING.md
; section 1. SER_RX is fully reconfigured and re-armed (SCFG + SSTART) at
; the top of every rx_capture call and stopped (SSTOP) on every exit path
; (see rx_capture) -- a fresh capture per packet, not one continuous arm.
;
; CRC unit (ISA.md 4.8): CRC5 on every received token's ADDR+ENDP field,
; CRC16 on every received DATA payload (SETUP data, the status-stage ZLP).
; A bad CRC5, a bad CRC16, or a bit-stuffing violation makes the packet
; silently ignored (no response), exactly as USB requires and as the
; negative tests in test/system/test_fw_usb.py check. The SETUP-data CRC16
; (the only one over a non-trivial byte count, and thus the one that
; matters for the turnaround budget) is fed live, one byte at a time, as
; rx_capture completes each byte -- see RX_CRCLIVE and rx_capture's CRC16
; note.
;
; SINGLE-THREAD IMPLEMENTATION: every device-to-host packet, including the
; two- and four-packet GET_DESCRIPTOR sequences, is a constant precomputed
; at build time (the descriptors are fixed and their CRC16 does not depend
; on anything the host sends), so there is no runtime packet-building step
; left for a second thread to own -- the CRC unit is still exercised for
; every incoming CRC5/CRC16 check, which is what makes the negative tests
; meaningful. RX uses one serializer (D- only) with a software NRZI
; decoder and a one-off INT-based SE0 (EOP) confirmation, rather than a
; two-serializer D-/D+ arm-offset scheme, because that scheme fundamentally
; needs two threads racing each other's blocking SIN (one thread cannot
; arm a second unit while its own SIN on the first is still blocked).
; Turnaround is a fixed margin from the observed EOP time rather than a
; per-transaction-phase-adaptive budget, because with everything
; precomputed there is no phase-dependent build latency to adapt to.
;
; Enumeration script this firmware serves (test/system/test_fw_usb.py),
; PASSING end to end against the independent host model on real RTL
; (test_fw_usb_enumeration, test_fw_usb_negative, test_fw_usb_min_gap;
; PRD S1):
;   bus reset; GET_DESCRIPTOR(device, 64); bus reset; SET_ADDRESS(0x3F);
;   GET_DESCRIPTOR(device, 18); GET_DESCRIPTOR(config, 9);
;   GET_DESCRIPTOR(config, 25); SET_CONFIGURATION(1).
; Endpoint 0 only; EP1 (declared in the config/interface/endpoint
; descriptors) is never transacted with in this scope.
.include "fw/lib/tempo.inc"

.equ DM,        0                      ; D- = uio[0]
.equ DP,        1                      ; D+ = uio[1]
.equ DM_MASK,   1
.equ DIFF_MASK, 3                      ; D-,D+ together

.equ SER_TX,    0
.equ SER_RX,    1
.equ BITPER,    8533                   ; 24.8 fixed point, ~33.332 cycles/bit (-39 ppm)

; turnaround: fixed margin (cycles), added to RX_SM (the received packet's
; own EOP: the scheduled time of its first SE0 sample -- rx_capture's
; comment) to get the SSTART anchor of our response. Every response here is
; an O(1) lookup (precomputed packet, pointer already resolved before the
; token arrives), so a single fixed margin covers all of them.
;
; USB 2.0 7.1.18.1's turnaround window (2..6.5 bit times) is measured from
; the *host's* own EOP, i.e. from the SE0-to-J transition at the end of the
; packet the host just sent -- not from RX_SM, which is the *start* of that
; SE0. The gap between the two is fixed (SE0 holds for 2 bit times before
; the J bit: USB 2.0 7.1.13.2), so translated into this firmware's own
; RX_SM-relative terms the legal window is [2, 6.5] + 2 bit times = [4,
; 8.5] bit times from RX_SM, i.e. ~133..283 cycles at this bit rate (see
; UsbLsHostModel._drive_bits/_check_turnaround in test/tempo_tb/models/
; usb.py, which now measures its own turnaround the same way -- from its
; EOP's SE0-to-J transition, not from when it finally releases the bus).
;
; 230 (previously 170, then briefly 120): every dispatch path here now
; costs the same, low, fixed overhead to reach its own SSTART call --
; setup_data_dispatch's/status_data_dispatch's/handshake_dispatch's ACK,
; and td_in's NAK-then-retry responses (below) all resolve in O(1), no
; SEQBASE lookup or multi-word SOUT loop on the critical path -- so a
; single margin comfortably inside [133, 283] covers every response.
; Verified against the full enumeration script (RTL, not just the ISS):
; docs/spec/VERIFICATION.md L3.
.equ TURNAROUND, 230

; ---- wire PIDs (byte, with the standard 4-bit check nibble) ----
.equ PID_OUT,    0xE1
.equ PID_IN,     0x69
.equ PID_SETUP,  0x2D
.equ PID_DATA0,  0xC3
.equ PID_DATA1,  0x4B
.equ PID_ACK,    0xD2

; ---- control-transfer states (what the next captured packet must be) ----
.equ ST_TOKEN,      0
.equ ST_SETUP_DATA, 1
.equ ST_STATUS_DATA,2
.equ ST_HANDSHAKE,  3

; ---- SRAM state (byte addresses) ----
.equ MYADDR,      0x0F00
.equ CTLSTATE,    0x0F04
.equ CTLPHASE,    0x0F08        ; 0 idle, 1 serving IN sequence, 2 wait OUT status
.equ SEQBASE,     0x0F0C
.equ SEQCOUNT,    0x0F10
.equ SEQINDEX,    0x0F14
.equ SEQSTALL,    0x0F18
.equ OUTPH_PEND,  0x0F1C        ; phase to enter once the IN sequence finishes: 0 or 2
.equ PENDACT,     0x0F20        ; 0 none, 1 apply new address
.equ PENDVAL,     0x0F24
.equ EDGE_TIME,   0x0F28
.equ PKT_T0,      0x0F2C
.equ EXPECT_TGT,  0x0F30        ; RXBUF + expected byte count*4
.equ RX_RESET,    0x0F34
.equ RX_FRAMEERR, 0x0F38
.equ RX_STUFFERR, 0x0F3C
.equ RX_SM,       0x0F40
.equ SAVEDLR,     0x0F44
.equ SAVEDLR2,    0x0F48
.equ TXT0,        0x0F4C
.equ RX_STATUS,   0x0F54        ; RX_RESET | RX_FRAMEERR<<1 | RX_STUFFERR<<2,
                                ; written alongside the three separate words
                                ; below so a caller on a tight turnaround
                                ; budget (main's default token-capture path)
                                ; can test all three with one LW instead of
                                ; three -- see main's comment.
.equ RX_CRCLIVE,  0x0F50        ; 1 = rx_capture feeds every completed byte
                                ; (PID included), as it completes, into the
                                ; CRC16 engine main_setup_data pre-armed
                                ; (crccfg/crcinit/crcpoly); set right before
                                ; rx_capture, cleared right after. Not used
                                ; for CRC5 (token_dispatch feeds it after
                                ; the capture instead) -- see rx_capture's
                                ; and token_dispatch's/setup_data_dispatch's
                                ; CRC notes.
.equ CNT_CRCERR,  0x0F80
.equ CNT_STUFFERR,0x0F84
.equ CNT_RESETS,  0x0F88
.equ CNT_PKTOK,   0x0F8C
.equ SEQREADY,    0x0F90        ; 0 = the current SEQINDEX's record pointer
                                ; has not been resolved yet (td_in must NAK
                                ; and resolve off the critical path -- see
                                ; td_in's NAK-then-retry note); 1 = SEQPTR
                                ; below is valid and td_in can respond with
                                ; real data straight away. Cleared whenever
                                ; SEQINDEX changes (sdd_seq_go2, handshake_
                                ; dispatch's hd_more) or a new sequence
                                ; starts; set (with SEQPTR) once td_in has
                                ; resolved a given SEQINDEX's pointer.
.equ SEQPTR,      0x0F94        ; record address resolved for the current
                                ; SEQINDEX, valid iff SEQREADY is set.
.equ RXBUF,       0x0FA0        ; 11 bytes, one per word: 0x0FA0..0x0FC8

; ==========================================================================
; init
; ==========================================================================
        li      r1, S_TXEN | S_NRZI | S_DIFF | S_IDLE1 | (DM << S_OUTPIN)
        scfg    SER_TX, r1
        li      r1, BITPER
        sper    SER_TX, r1
        li      r1, S_RXEN | (DM << S_INPIN)
        scfg    SER_RX, r1
        li      r1, BITPER
        sper    SER_RX, r1
        pincfg  r0
        clrp    DIFF_MASK
        sw      r0, [r0 + MYADDR]
        sw      r0, [r0 + CTLSTATE]
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + CNT_CRCERR]
        sw      r0, [r0 + CNT_STUFFERR]
        sw      r0, [r0 + CNT_RESETS]
        sw      r0, [r0 + CNT_PKTOK]
        sw      r0, [r0 + RX_CRCLIVE]
        sw      r0, [r0 + SEQREADY]

; ==========================================================================
; main loop: always waiting for the next packet, whatever CTLSTATE expects.
; ==========================================================================
main:
        lw      r1, [r0 + CTLSTATE]
        li      r2, 3
        beq     r1, r2, main_handshake
        li      r2, 1
        beq     r1, r2, main_setup_data
        li      r2, 2
        beq     r1, r2, main_status_data
        ; ST_TOKEN (default)
        li      r1, RXBUF + 12          ; 3 bytes expected
        sw      r1, [r0 + EXPECT_TGT]
        ; CRC5 is armed and fed together in token_dispatch, after this
        ; capture returns, not here ahead of it -- purely an ordering
        ; choice (keeps token_dispatch's own PID-then-CRC5 sequence
        ; together in one place), not a hardware requirement: arming CRC5
        ; (or any other width) ahead of an rx_capture call does not
        ; corrupt anything, verified directly on RTL -- see
        ; token_dispatch's own note for the isolated repros.
        jal     rx_capture
        ; one LW (RX_STATUS) instead of three, on this path only: td_in's
        ; response to an IN token is this firmware's tightest turnaround
        ; (an IN token to the next GET_DESCRIPTOR data packet), and every
        ; cycle saved before the dispatch that may call tx_send adds
        ; margin against the 6.5-bit-time ceiling (verified against the
        ; full enumeration script on RTL, not just the ISS:
        ; docs/spec/VERIFICATION.md L3). The other three rx_capture callers
        ; (main_setup_data, main_status_data, main_handshake) keep the
        ; three-LW form: none of them sit on as tight a budget, so there is
        ; no call to touch code that already works.
        lw      r2, [r0 + RX_STATUS]
        bz      r2, main_token_ok
        bbs     r2, 0, do_reset
        bbs     r2, 1, main
        b       count_stufferr
main_token_ok:
        jal     token_dispatch
        b       main

main_setup_data:
        li      r1, RXBUF + 44          ; PID + 8 payload + 2 crc = 11 bytes
        sw      r1, [r0 + EXPECT_TGT]
        ; arm the CRC16 engine and tell rx_capture to feed it live (one byte
        ; per completed byte, in the ~25-cycle idle window before the next
        ; bit) instead of leaving a separate 8-byte feed loop in the
        ; post-capture critical path -- see rx_capture's CRC16 note and
        ; setup_data_dispatch, which only reads the already-fed result.
        li      r1, 0x10F
        crccfg  r1
        li      r1, 0xFFFF
        crcinit r1
        li      r1, 0x8005
        crcpoly r1
        li      r1, 1
        sw      r1, [r0 + RX_CRCLIVE]
        jal     rx_capture
        sw      r0, [r0 + RX_CRCLIVE]
        lw      r2, [r0 + RX_RESET]
        bnz     r2, do_reset
        lw      r2, [r0 + RX_FRAMEERR]
        bnz     r2, setup_abort
        lw      r2, [r0 + RX_STUFFERR]
        bnz     r2, setup_abort_cnt
        jal     setup_data_dispatch
        b       main
setup_abort_cnt:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
setup_abort:
        sw      r0, [r0 + CTLSTATE]
        b       main

main_status_data:
        li      r1, RXBUF + 12          ; PID + 0 payload + 2 crc = 3 bytes
        sw      r1, [r0 + EXPECT_TGT]
        jal     rx_capture
        lw      r2, [r0 + RX_RESET]
        bnz     r2, do_reset
        lw      r2, [r0 + RX_FRAMEERR]
        bnz     r2, status_abort
        lw      r2, [r0 + RX_STUFFERR]
        bnz     r2, status_abort_cnt
        jal     status_data_dispatch
        b       main
status_abort_cnt:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
status_abort:
        sw      r0, [r0 + CTLSTATE]
        b       main

main_handshake:
        li      r1, RXBUF + 4           ; PID only = 1 byte
        sw      r1, [r0 + EXPECT_TGT]
        jal     rx_capture
        lw      r2, [r0 + RX_RESET]
        bnz     r2, do_reset
        lw      r2, [r0 + RX_FRAMEERR]
        bnz     r2, hs_abort
        lw      r2, [r0 + RX_STUFFERR]
        bnz     r2, hs_abort_cnt
        jal     handshake_dispatch
        b       main
hs_abort_cnt:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
hs_abort:
        sw      r0, [r0 + CTLSTATE]
        b       main

count_stufferr:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
        b       main

; a bus reset (sustained SE0 right after the falling edge that started this
; capture) zeroes the device address and any in-flight control-transfer
; state (USB 2.0 7.1.7.5); the host will re-enumerate from scratch.
do_reset:
        lw      r1, [r0 + CNT_RESETS]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_RESETS]
        sw      r0, [r0 + MYADDR]
        sw      r0, [r0 + CTLSTATE]
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + SEQSTALL]
        sw      r0, [r0 + SEQREADY]
        sw      r0, [r0 + PENDACT]
        b       main

; ==========================================================================
; rx_capture: wait for the next packet's SYNC and capture EXPECT_TGT bytes
; (as byte-addresses, RXBUF..EXPECT_TGT) via software NRZI decode + bit
; destuffing, one raw bit at a time from the RX serializer (SER_RX, D- only,
; nbits=1). Outputs (memory): RX_RESET, RX_FRAMEERR, RX_STUFFERR (0/1 each),
; RX_SM (the EOP anchor: the scheduled time of the first SE0 sample). See
; docs/spec/PROGRAMMING.md section 1 and ISA.md 4.7.
;
; nbits=1 (rather than a wider word) matters here, not just for simplicity:
; SIN cannot hand over a bit before the *whole* word containing it has been
; sampled, so with any wider word the last few bits of a packet whose length
; isn't a multiple of the word size would sit trapped in a word that also
; spans past the real EOP, arriving only after that word's un-needed tail
; bits had already gone by on the wire -- silently pushing the turnaround
; anchor computed below into the past. One bit at a time, the bit that
; completes the capture is available the instant it is sampled.
;
; SYNC (the first 8 raw bits) is fixed and never bit-stuffed. Its bit0 is
; always 0 (K, the same transition the watcher's falling edge already
; reports); bit1 distinguishes a real packet (J, toggles back to 1) from a
; bus reset or keep-alive (SE0 sustained, stays 0). Bits 2..7 (K,J,K,J,K,K)
; are consumed for their timing only.
;
; SER_RX is stopped at the end of every capture (below, on every exit path)
; and re-armed here (SCFG, since SSTOP drops rx_en), before the
; falling-edge wait rather than after it, so the SCFG/SSTART sequence
; itself never lengthens the edge-to-t0 critical path.
;
; Every capture reads its own SYNC field correctly, including a
; back-to-back one, because rx_capture's `t0` gives the first `SIN`
; enough margin to be armed before the timeline's first boundary. `SIN`
; only *arms* a stopped receiver on its first attempt, and that arming --
; like every SER config write -- "take[s] effect from the cycle after the
; instruction executes" (ISA.md 4.7's cycle-level rules), while the
; timeline's very first boundary event at `t0` can land in the *same*
; cycle the first `SIN` is issued (fixed, deterministic instruction timing
; from the SW/ADDI/SW/SSTART/SIN sequence below `waite`, independent of
; `t0`'s own value). Were that boundary to land there with too little
; margin, it would be wasted (the receiver not yet armed) and the timeline
; would self-correct to the *next* one a full bit period later -- sampling
; bit 0 where bit 1 should be, bit 1 where bit 2 should be, and so on for
; the entire capture, so SYNC's bit 1 (the packet/reset discriminator)
; would read SYNC's bit 2 instead -- 0 (K) for every real packet's SYNC
; pattern (K,J,K,J,K,J,K,K) -- misreading essentially every packet as a
; bus reset, with each resulting `do_reset` sending this same, still-armed
; SIN loop straight back around to watch for the next transition already
; in flight on the wire (SYNC keeps toggling), cascading resets through a
; real token's own bit pattern. `+24` below (rather than `+16`) avoids
; this: `SIN`'s own issue point is a fixed ~16 cycles after `e` regardless
; of `t0`, so `t0` needs enough margin past that for the arm to take
; effect (one more cycle) before the timeline's first boundary -- `+24`
; leaves a comfortable margin on both sides while still sampling bit 0
; well inside its ~33-cycle window (verified against the ISS, incl. the
; full enumeration script above, not just isolated captures:
; docs/spec/VERIFICATION.md L3).
; ==========================================================================
rx_capture:
        sw      r7, [r0 + SAVEDLR]
rxc_rearm:
        sw      r0, [r0 + RX_RESET]
        sw      r0, [r0 + RX_FRAMEERR]
        sw      r0, [r0 + RX_STUFFERR]
        sw      r0, [r0 + RX_STATUS]     ; RX_RESET|RX_FRAMEERR<<1|RX_STUFFERR<<2,
                                          ; so a caller in a hurry (main's
                                          ; default token path) can test all
                                          ; three with one LW instead of
                                          ; three -- see main's comment.
        li      r7, S_RXEN | (DM << S_INPIN)
        scfg    SER_RX, r7
        ; LEVEL, not EDGE: a falling-edge watcher only catches a bus reset
        ; whose SE0 *begins* while this thread is already here watching.
        ; If the reset instead started earlier -- while this thread was
        ; still busy elsewhere (dispatch, tx_send, ...) and hadn't armed a
        ; watcher yet -- D- is already low by the time WATCH installs, and
        ; a falling-edge condition (ISA.md 4.6: "edges compare PINS in
        ; consecutive cycles") never fires on a level that was already
        ; low, so the reset is silently missed; main's own loop then just
        ; waits for whatever real edge comes next (the host's own next
        ; token), with the intervening reset never counted. `W_LOW`
        ; (level) instead fires the very next cycle if D- is *already*
        ; low when armed (ISA.md 4.6: "the condition is first evaluated in
        ; the next cycle"), exactly like an edge for a genuine fresh
        ; transition, but additionally covers the already-low case a pure
        ; edge cannot. The two SIN reads below (bit0, bit1) then confirm
        ; SE0 is actually sustained -- via bit1 specifically -- before
        ; do_reset is ever taken, exactly as before; a real reset (host
        ; SE0 sustained for far longer, USB 2.0 7.1.7.5) reads that way
        ; regardless of whether "e" below is this reset's true start or
        ; just "now" mid-reset, so nothing about that check changes.
        watch   DM, W_LOW
        waite   r1, r0                  ; r1 = e (D- observed low)
        sw      r1, [r0 + EDGE_TIME]
        addi    r2, r1, 24              ; t0 = e+24 (see the margin note above)
        sw      r2, [r0 + PKT_T0]
        sstart  SER_RX, r2
        sin     r1, SER_RX, 1           ; SYNC bit0 (always 0; not inspected)
        sin     r1, SER_RX, 1           ; SYNC bit1: 1 (J) = packet, 0 (SE0) = reset
        andi    r1, r1, 1
        bnz     r1, rxc_sync_ok
        sin     r1, SER_RX, 1           ; a reset needs SE0 > 2.5 us (USB 2.0
        sin     r1, SER_RX, 1           ; 7.1.7.5); sample three bits further
        sin     r1, SER_RX, 1           ; (~e+157) so a 2-bit-time SE0 then J
        andi    r1, r1, 1               ; -- an LS keep-alive (7.1.7.6) -- is
        bnz     r1, rxc_keepalive       ; recognised and ignored, not reset
        li      r2, 1
        sw      r2, [r0 + RX_RESET]
        sw      r2, [r0 + RX_STATUS]
        sstop   SER_RX
        ; Wait out the rest of this reset's SE0 before returning: USB 2.0
        ; 7.1.7.5 lets a reset's SE0 run far longer than one bit period
        ; (thousands of cycles), and a level-low watch condition (the fix
        ; above, W_LOW) "re-triggers every cycle it still holds" (ISA.md
        ; 4.6) -- so looping straight back to main -> rx_capture and
        ; re-arming immediately would treat the *same* still-ongoing
        ; reset as a fresh one, over and over, for as long as SE0 lasts
        ; (confirmed: 28 separate CNT_RESETS increments from one 5000-
        ; cycle bus_reset() before this fix), corrupting the reset count
        ; and misaligning the very next real capture's own timing right
        ; at the eventual SE0-to-J transition. Confirming D- is back high
        ; first makes one sustained reset count as exactly one, and
        ; guarantees rx_capture's next arm starts from an already-idle
        ; bus. (If D- is already high by the time we get here, W_HIGH
        ; fires on the very next cycle, same as W_LOW does for an
        ; already-low arm -- see that fix's own note.)
        watch   DM, W_HIGH
        waite   r1, r0
        lw      r7, [r0 + SAVEDLR]
        jr      r7
rxc_keepalive:
        ; Keep-alive, not a reset: wait for D- back high (the J that follows
        ; the keep-alive's SE0), then re-arm from rxc_rearm without touching
        ; RX_RESET or the reset counter.
        sstop   SER_RX
        watch   DM, W_HIGH
        waite   r1, r0
        b       rxc_rearm
rxc_sync_ok:
        sin     r1, SER_RX, 1           ; consume SYNC bits 2..7 (K,J,K,J,K,K):
        sin     r1, SER_RX, 1           ; fixed, unstuffed, only their timing
        sin     r1, SER_RX, 1           ; matters (racc, below).
        sin     r1, SER_RX, 1
        sin     r1, SER_RX, 1
        sin     r1, SER_RX, 1
        ; r2=prev(0, SYNC's last raw level = K), r3=run(0), r4=acc(sentinel=1),
        ; r5=racc(8*BITPER, 8 raw bits already consumed), r6=RXPTR
        li      r2, 0
        li      r3, 0
        li      r4, 1
        li      r5, 8*8533
        li      r6, RXBUF
rxc_bit:
        sin     r1, SER_RX, 1
        andi    r1, r1, 1               ; r1 = raw D- level just sampled
        addi    r5, r5, BITPER
        xor     r7, r1, r2
        mov     r2, r1                  ; prev = raw level
        xori    r7, r7, 1               ; r7 = NRZI bit (1 hold / 0 toggle)
        bbs     r3, 5, rxc_must_stuff    ; run==6 (0b111111 unary) -> mandatory stuff bit
        bz      r7, rxc_run_reset
        slli    r3, r3, 1
        ori     r3, r3, 1
        b       rxc_insert
rxc_run_reset:
        li      r3, 0
        b       rxc_insert
rxc_must_stuff:
        bnz     r7, rxc_stuff_violation
        li      r3, 0
        b       rxc_bit                  ; discard the stuff bit, don't insert
rxc_insert:
        slli    r4, r4, 1
        or      r4, r4, r7
        andi    r7, r4, 0x100
        bz      r7, rxc_bit
        ; byte complete: acc's low 9 bits are (sentinel, b0..b7 MSB-first);
        ; BREV + >>24 recovers the byte with b0 as its LSB.
        brev    r7, r4
        srli    r7, r7, 24
        sw      r7, [r6 + 0]
        ; CRC16 note: when RX_CRCLIVE is set (main_setup_data only -- see
        ; token_dispatch's CRC note for why a token's CRC5 is deliberately
        ; NOT fed live here) feed every completed byte -- PID included --
        ; into the CRC16 engine the caller already armed, the instant it
        ; completes: this includes the packet's own trailing CRC16 field,
        ; which (fed right after the payload, into the same running CRC)
        ; makes the engine settle on a fixed residual once the field is
        ; uncorrupted (the standard "check by continuing the CRC" trick), so
        ; setup_data_dispatch needs only CRCRD, not a second feed pass over
        ; RXBUF. Feeding the PID byte too (rather than excluding byte 0,
        ; which needs an extra compare against RXBUF this loop cannot
        ; afford -- below) just shifts the residual to a different fixed
        ; constant (0x2128, not the CRC-16/USB catalogue's usual 0x800D;
        ; setup_data_dispatch checks the PID itself before ever looking at
        ; this result, so a non-DATA0 PID feeding a meaningless residual is
        ; harmless); verified against 20 random 8-byte payload/CRC pairs.
        ; r1 is free here (this iteration's raw-bit sample, already folded
        ; into r4/r7). This must stay a single branch plus CRCFEED (~8
        ; cycles worst case, skipped entirely when RX_CRCLIVE is clear): the
        ; byte-complete path already spends most of the ~33-cycle idle
        ; window before the next bit on framing (brev/store/pointer-and-
        ; length bookkeeping below), and an extra compare here was measured
        ; (ISS) to occasionally push a payload byte's total past one bit
        ; period, overrunning that byte's result register and corrupting
        ; every bit after it.
        lw      r1, [r0 + RX_CRCLIVE]
        bz      r1, rxc_no_feed
        crcfeed r7, 8
rxc_no_feed:
        addi    r6, r6, 4
        li      r4, 1
        lw      r7, [r0 + EXPECT_TGT]
        bne     r6, r7, rxc_bit
        b       rxc_capture_done
rxc_stuff_violation:
        li      r7, 1
        sw      r7, [r0 + RX_STUFFERR]
        slli    r7, r7, 2
        sw      r7, [r0 + RX_STATUS]
        sstop   SER_RX
        lw      r7, [r0 + SAVEDLR]
        jr      r7
rxc_capture_done:
        sstop   SER_RX
        lw      r1, [r0 + PKT_T0]
        srli    r7, r5, 8
        add     r7, r7, r1               ; r7 = S_m: the next raw-bit boundary,
        sw      r7, [r0 + RX_SM]         ; where the EOP's SE0 must begin
        int     r1, r7
        andi    r1, r1, 3                ; D- and D+ both 0 == SE0
        bz      r1, rxc_eop_ok
        li      r1, 1
        sw      r1, [r0 + RX_FRAMEERR]
        slli    r1, r1, 1
        sw      r1, [r0 + RX_STATUS]
rxc_eop_ok:
        lw      r7, [r0 + SAVEDLR]
        jr      r7

; ==========================================================================
; check_crc16: in r1 = payload byte count (0 or 8), payload at RXBUF+4.., its
; CRC16 field (lo, hi bytes) immediately after. Used by status_data_dispatch
; (the status-stage ZLP, r1=0): feeds the payload then the CRC16 field
; itself into the same running CRC and checks for the fixed "good CRC"
; residual 0x800D (CRC-16/USB, refin=1, poly 0x8005, init 0xFFFF: a linear
; CRC always settles there once the field it protects is fed uncorrupted,
; regardless of what precedes it -- verified against 20 random
; payload/length pairs and the CRC catalogue's CRC-16/USB vector), rather
; than computing the expected CRC and comparing it against the received
; field separately. setup_data_dispatch's 8-byte SETUP data instead feeds
; live during rx_capture (RX_CRCLIVE) and reads the same residual directly
; -- see rx_capture's CRC16 note; this routine's r1=8 path is unused now
; but kept working (and covered by tools/tempo/tests) as the fallback a
; caller with an untimed capture can still reach for. out: r3 = 1 if valid.
; ==========================================================================
check_crc16:
        sw      r7, [r0 + SAVEDLR2]
        li      r7, 0x10F
        crccfg  r7
        li      r7, 0xFFFF
        crcinit r7
        li      r7, 0x8005
        crcpoly r7
        li      r2, RXBUF + 4
        mov     r4, r1
        beq     r4, r0, c16_feed_done
c16_loop:
        lw      r5, [r2 + 0]
        crcfeed r5, 8
        addi    r2, r2, 4
        addi    r4, r4, -1
        bnz     r4, c16_loop
c16_feed_done:
        lw      r5, [r2 + 0]              ; feed the CRC16 field itself
        crcfeed r5, 8                     ; (lo byte) into the same running
        lw      r5, [r2 + 4]              ; CRC, then the hi byte, so CRCRD
        crcfeed r5, 8                     ; below settles on the magic value
        crcrd   r3                        ; iff the field is uncorrupted.
        xori    r3, r3, 0x800D
        sltiu   r3, r3, 1
        lw      r7, [r0 + SAVEDLR2]
        jr      r7

; ==========================================================================
; tx_send: in r1 = packet-record address, r2 = SSTART anchor t0 (already
; RX_SM + TURNAROUND). Drives D-/D+ only while transmitting (ISA.md 4.7):
; PINCFG enables DIR just before t0; the EOP (SE0 for ~2 bits, then J for
; ~1 bit, then release) follows the record's precomputed
; T(n)/T(n+2)/T(n+3) offsets.
;
; `tx_en` is re-armed (a fresh `SCFG`, the same configuration init uses)
; before every `PINCFG` call, because `SSTOP` (below) "clears tx_en, rx_en
; and clk_gen" (ISA.md 4.7) every time this routine's transmission
; finishes, and init's own `SCFG` only ever runs once, at boot. Without
; the re-arm, `PINCFG` would re-enable DIR (output) on D-/D+ while `tx_en`
; was still clear, and ISA.md 4.7 is explicit that with `tx_en` clear "the
; pin shows [POUT] again" -- so the wire would show whatever POUT was left
; at by the previous call's handover (`clrp DIFF_MASK`, below: 0,0, SE0)
; from the moment DIR flips to output, before `SSTART` or a single real
; SYNC/PID bit, on the *second* and every later call regardless of which
; dispatch path called tx_send and regardless of TURNAROUND. Pre-setting
; POUT itself to idle J (`SETP`, not `CLRP`) below, ahead of `PINCFG`,
; keeps the handover glitch-free even in the cycle before the re-arm
; takes effect.
; ==========================================================================
tx_send:
        sw      r7, [r0 + SAVEDLR2]
        sw      r2, [r0 + TXT0]
        li      r3, S_TXEN | S_NRZI | S_DIFF | S_IDLE1 | (DM << S_OUTPIN)
        scfg    SER_TX, r3
        setp    DM_MASK                  ; POUT = J (D-=1, D+=0) ahead of
                                          ; PINCFG, glitch-free handover
        li      r3, DIFF_MASK
        pincfg  r3
        sstart  SER_TX, r2
        ; Put POUT back to SE0 now that the serializer (not POUT) drives
        ; the pins from here on (tx_en is set, DIR is output): invisible
        ; right now, but this is what SSTOP hands the pins back to, below
        ; -- the EOP's own required SE0 stretch (USB 2.0 7.1.13.2), not
        ; the J this routine's own entry above pre-sets for the *start*
        ; of transmission. Without this, POUT would stay at the entry's J
        ; the whole way through, so SSTOP (below) would hand the pins back
        ; showing J instead of SE0 -- an EOP with no SE0 at all, which
        ; every ACK/NAK/STALL response's own check (PID byte only) would
        ; miss, but which would leave every multi-word DATA response's own
        ; transmission never terminating on the wire (the host would keep
        ; sampling the held J as an unbroken run of NRZI "1" bits, past
        ; its own bit-stuffing and CRC16 fields, until its 800-bit cap).
        clrp    DIFF_MASK
        lw      r3, [r1 + 16]            ; nwords
        addi    r4, r1, 20               ; &word0
        li      r5, 0
tx_wordloop:
        beq     r5, r3, tx_words_done
        lw      r6, [r4 + 0]
        sout    SER_TX, r6, 32
        addi    r4, r4, 4
        addi    r5, r5, 1
        b       tx_wordloop
tx_words_done:
        lw      r2, [r0 + TXT0]
        lw      r3, [r1 + 4]             ; Tn
        add     r3, r3, r2
        addi    r3, r3, -2
        waitt   r3, 0
        sstop   SER_TX
        lw      r3, [r1 + 8]             ; Tn2
        add     r3, r3, r2
        li      r4, 1
        outt    r4, r3, DIFF_MASK        ; D- = 1, D+ = 0 (J) at T(n+2)
        lw      r3, [r1 + 12]            ; Tn3
        add     r3, r3, r2
        addi    r3, r3, -2
        waitt   r3, 0
        pincfg  r0
        clrp    DIFF_MASK
        lw      r7, [r0 + SAVEDLR2]
        jr      r7

; ==========================================================================
; token_dispatch: RXBUF = {PID, byte1, byte2} (3 bytes), the token just
; captured while CTLSTATE was ST_TOKEN.
;
; Arming the CRC unit to width 5 ahead of an rx_capture call does not
; corrupt a later token capture or a later transmission: three
; independent, isolated repros on this RTL (arming CRC5 width 5
; immediately before rx_capture with nothing else changed; the same but
; with the exact instruction count preserved via dead `ADDI r6,r0,0`
; padding instead of real CRC instructions; and arming width 16 -- CRC16's
; own width, already used elsewhere in this file without issue -- in the
; same spot) all reproduce the identical byte-for-byte symptom whenever
; tx_send's own tx_en re-arm (see its own note) is missing, which shows
; the CRC unit and its width are not the cause -- the cause is tx_send:
; SSTOP (ISA.md 4.7) clears tx_en, and tx_send re-arms it before every
; PINCFG so the pins never show stale POUT instead of the serializer.
; CRC5 is checked here, after rx_capture returns (inlined, no jal/return,
; PID checked before the CRC5 check so the *only* cycles that matter --
; on td_in's own path -- are spent there and nowhere else): that ordering
; is correct and kept, but not because arming it earlier is unsafe.
;
; TURNAROUND (see its own comment) covers every response below, including
; td_in's NAK-then-retry pair: USB 2.0 explicitly allows a device to NAK
; an IN token it isn't ready to answer (the host must simply retry, which
; the peer model's control_read loop already does), so td_in answers a
; SEQINDEX's first IN-token attempt with a plain, immediate NAK -- the
; same low, fixed overhead as PKT_ACK/PKT_STALL, no SRAM lookup beyond
; what every td_in call already does -- and resolves the real record
; pointer only afterward, off the critical path (there are thousands of
; cycles of slack before the host's retry even starts driving its own IN
; token), caching it (SEQREADY/SEQPTR) so the second attempt answers with
; a single cached-pointer load. Verified by direct SRAM inspection
; (SEQREADY/SEQPTR/CTLPHASE) that the state machine itself resolves and
; transitions correctly, and against the full enumeration script on RTL
; (not just the ISS) that both the NAK and the real, multi-word
; GET_DESCRIPTOR response that follows it complete and are read back
; correctly by the independent host model -- docs/spec/VERIFICATION.md L3.
; ==========================================================================
token_dispatch:
        sw      r7, [r0 + SAVEDLR]
        lw      r1, [r0 + RXBUF]
        lw      r4, [r0 + RXBUF + 4]     ; byte1 (addr[6:0]|ep0)
        lw      r5, [r0 + RXBUF + 8]     ; byte2 (ep[3:1]|crc5<<3)
        ; PID_IN checked first (not alphabetically/protocol order): td_in's
        ; response is this firmware's tightest turnaround (an IN token to
        ; the next GET_DESCRIPTOR data packet -- see this routine's CRC
        ; note), so every cycle matters on that path and none on the
        ; other two's.
        li      r2, PID_IN
        beq     r1, r2, td_is_token
        li      r2, PID_SETUP
        beq     r1, r2, td_is_token
        li      r2, PID_OUT
        beq     r1, r2, td_is_token
        b       td_ignore
td_is_token:
        mov     r6, r1                   ; r6 = PID, survives the crc5 check
        li      r7, 0x104
        crccfg  r7
        li      r7, 0x1F
        crcinit r7
        li      r7, 0x05
        crcpoly r7
        crcfeed r4, 8                    ; byte1 (no need to copy it to r1
        andi    r7, r5, 7                ; first: nothing below reads r1's
        crcfeed r7, 3                    ; old value until it is overwritten)
        crcrd   r3
        xori    r3, r3, 0x1F
        brev    r3, r3
        srli    r3, r3, 27               ; r3 = computed CRC5 field
        srli    r7, r5, 3                ; r7 = received CRC5 field
        xor     r3, r3, r7
        sltiu   r3, r3, 1
        bz      r3, td_crcerr
        andi    r1, r4, 0x7F             ; addr
        srli    r2, r4, 7
        andi    r2, r2, 1
        andi    r3, r5, 7
        slli    r3, r3, 1
        or      r2, r2, r3               ; r2 = ep
        lw      r3, [r0 + MYADDR]
        bne     r1, r3, td_ignore
        bnz     r2, td_ignore            ; only EP0 is implemented
        li      r1, PID_IN               ; checked first -- see the PID-check
        beq     r6, r1, td_in            ; note above.
        li      r1, PID_SETUP
        beq     r6, r1, td_setup
        li      r1, PID_OUT
        beq     r6, r1, td_out
        b       td_ignore
td_setup:
        li      r1, ST_SETUP_DATA
        sw      r1, [r0 + CTLSTATE]
        b       td_done
td_out:
        lw      r1, [r0 + CTLPHASE]
        li      r2, 2
        bne     r1, r2, td_ignore
        li      r1, ST_STATUS_DATA
        sw      r1, [r0 + CTLSTATE]
        b       td_done
td_in:
        lw      r1, [r0 + CTLPHASE]
        li      r2, 1
        bne     r1, r2, td_ignore
        lw      r1, [r0 + SEQSTALL]
        bnz     r1, td_in_stall
        lw      r1, [r0 + SEQINDEX]
        lw      r2, [r0 + SEQCOUNT]
        bge     r1, r2, td_ignore
        lw      r2, [r0 + SEQREADY]
        bnz     r2, td_in_ready
        ; first attempt for this SEQINDEX: NAK now (same low, fixed
        ; overhead as PKT_ACK/PKT_STALL -- no SEQBASE lookup on this path)
        ; and resolve the record pointer afterward, off the critical path,
        ; for the retry the host is required to send -- see this routine's
        ; NAK-then-retry note above.
        li      r1, PKT_NAK
        lw      r2, [r0 + RX_SM]
        addi    r2, r2, TURNAROUND
        jal     tx_send
        lw      r1, [r0 + SEQINDEX]
        lw      r3, [r0 + SEQBASE]
        slli    r4, r1, 5                ; *36 = *32 + *4, no MUL on this ISA
        slli    r5, r1, 2
        add     r4, r4, r5
        add     r4, r3, r4               ; r4 = resolved record addr
        sw      r4, [r0 + SEQPTR]
        li      r1, 1
        sw      r1, [r0 + SEQREADY]
        b       td_done
td_in_ready:
        ; retry for a SEQINDEX already resolved: single cached-pointer
        ; load, no SEQBASE arithmetic -- same shape/cost as the NAK path
        ; above, just a different record.
        lw      r1, [r0 + SEQPTR]
        lw      r2, [r0 + RX_SM]
        addi    r2, r2, TURNAROUND
        jal     tx_send
        li      r1, ST_HANDSHAKE
        sw      r1, [r0 + CTLSTATE]
        b       td_done
td_in_stall:
        li      r1, PKT_STALL
        lw      r2, [r0 + RX_SM]
        addi    r2, r2, TURNAROUND
        jal     tx_send
        sw      r0, [r0 + CTLPHASE]      ; a STALL is terminal; the next SETUP clears it
        b       td_done
td_crcerr:
        lw      r1, [r0 + CNT_CRCERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_CRCERR]
td_ignore:
td_done:
        lw      r7, [r0 + SAVEDLR]
        jr      r7

; ==========================================================================
; setup_data_dispatch: RXBUF = {PID, 8 setup bytes, crc16 lo, crc16 hi}.
; The CRC16 was already fed live, byte by byte, during rx_capture
; (RX_CRCLIVE, main_setup_data) -- PID included, then the trailing CRC16
; field itself, all into the same running CRC -- so the check here is just
; CRCRD against the fixed residual, not a second pass over RXBUF (that pass
; alone was ~100 cycles of the ~140-cycle overrun that blew the
; 6.5-bit-time turnaround budget for this response). 0x2128 (not the
; CRC-16/USB catalogue's usual 0x800D) because PID_DATA0 was fed first; see
; rx_capture's CRC16 note.
; ==========================================================================
setup_data_dispatch:
        sw      r7, [r0 + SAVEDLR]
        lw      r1, [r0 + RXBUF]
        li      r2, PID_DATA0
        bne     r1, r2, sdd_ignore
        crcrd   r3
        xori    r3, r3, 0x2128
        sltiu   r3, r3, 1
        bz      r3, sdd_crcerr
        li      r1, PKT_ACK
        lw      r2, [r0 + RX_SM]
        addi    r2, r2, TURNAROUND
        jal     tx_send
        lw      r1, [r0 + RXBUF + 4]     ; bmRequestType
        lw      r2, [r0 + RXBUF + 8]     ; bRequest
        lw      r4, [r0 + RXBUF + 12]    ; wValue lo
        lw      r5, [r0 + RXBUF + 16]    ; wValue hi
        slli    r5, r5, 8
        or      r4, r4, r5               ; r4 = wValue
        lw      r5, [r0 + RXBUF + 28]    ; wLength lo
        lw      r6, [r0 + RXBUF + 32]    ; wLength hi
        slli    r6, r6, 8
        or      r5, r5, r6               ; r5 = wLength
        li      r6, 6
        beq     r2, r6, sdd_get_descriptor
        li      r6, 5
        beq     r2, r6, sdd_set_address
        li      r6, 9
        beq     r2, r6, sdd_set_configuration
        b       sdd_stall
sdd_get_descriptor:
        li      r6, 0x80
        bne     r1, r6, sdd_stall
        srli    r6, r4, 8                ; descriptor type
        li      r1, 1
        beq     r6, r1, sdd_dev_desc
        li      r1, 2
        beq     r6, r1, sdd_cfg_desc
        b       sdd_stall
sdd_dev_desc:
        li      r1, PKT_DEV0
        sw      r1, [r0 + SEQBASE]
        li      r1, 3
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_cfg_desc:
        li      r6, 9
        bge     r6, r5, sdd_cfg9         ; wLength <= 9
        li      r1, PKT_CFG25_0
        sw      r1, [r0 + SEQBASE]
        li      r1, 4
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_cfg9:
        li      r1, PKT_CFG9_0
        sw      r1, [r0 + SEQBASE]
        li      r1, 2
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_set_address:
        bnz     r1, sdd_stall            ; bmRequestType must be 0x00
        andi    r4, r4, 0x7F
        li      r1, 1
        sw      r1, [r0 + PENDACT]
        sw      r4, [r0 + PENDVAL]
        li      r1, PKT_ZLP1
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        sw      r0, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_set_configuration:
        bnz     r1, sdd_stall
        sw      r0, [r0 + PENDACT]
        li      r1, PKT_ZLP1
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        sw      r0, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_stall:
        sw      r0, [r0 + SEQBASE]
        sw      r0, [r0 + SEQCOUNT]
        li      r1, 1
        sw      r1, [r0 + SEQSTALL]
        sw      r0, [r0 + OUTPH_PEND]
        b       sdd_seq_go2
sdd_seq_go:
        sw      r0, [r0 + SEQSTALL]
sdd_seq_go2:
        sw      r0, [r0 + SEQINDEX]
        sw      r0, [r0 + SEQREADY]     ; new sequence: td_in must NAK+resolve
                                        ; SEQINDEX 0 fresh (see td_in's note)
        li      r1, 1
        sw      r1, [r0 + CTLPHASE]
        sw      r0, [r0 + CTLSTATE]      ; ST_TOKEN: wait for the IN token next
        lw      r7, [r0 + SAVEDLR]
        jr      r7
sdd_crcerr:
        lw      r1, [r0 + CNT_CRCERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_CRCERR]
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
sdd_ignore:
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7

; ==========================================================================
; status_data_dispatch: RXBUF = {PID, crc16 lo, crc16 hi} (the OUT status ZLP).
; ==========================================================================
status_data_dispatch:
        sw      r7, [r0 + SAVEDLR]
        lw      r1, [r0 + RXBUF]
        li      r2, PID_DATA1
        bne     r1, r2, ssd_ignore
        li      r1, 0
        jal     check_crc16
        bz      r3, ssd_crcerr
        li      r1, PKT_ACK
        lw      r2, [r0 + RX_SM]
        addi    r2, r2, TURNAROUND
        jal     tx_send
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
ssd_crcerr:
        lw      r1, [r0 + CNT_CRCERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_CRCERR]
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
ssd_ignore:
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7

; ==========================================================================
; handshake_dispatch: RXBUF = {PID} (1 byte) -- the host's reply to a DATA
; packet we just sent (expected: ACK).
; ==========================================================================
handshake_dispatch:
        sw      r7, [r0 + SAVEDLR]
        lw      r1, [r0 + RXBUF]
        li      r2, PID_ACK
        bne     r1, r2, hd_notack
        lw      r1, [r0 + CNT_PKTOK]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_PKTOK]
        lw      r1, [r0 + SEQINDEX]
        addi    r1, r1, 1
        sw      r1, [r0 + SEQINDEX]
        lw      r2, [r0 + SEQCOUNT]
        blt     r1, r2, hd_more
        lw      r1, [r0 + OUTPH_PEND]
        li      r2, 2
        beq     r1, r2, hd_go_status
        lw      r1, [r0 + PENDACT]
        bz      r1, hd_no_action
        lw      r1, [r0 + PENDVAL]
        sw      r1, [r0 + MYADDR]
        sw      r0, [r0 + PENDACT]
hd_no_action:
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
hd_go_status:
        li      r1, 2
        sw      r1, [r0 + CTLPHASE]
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
hd_more:
        sw      r0, [r0 + SEQREADY]     ; SEQINDEX just advanced: the new
                                        ; index's pointer is unresolved
                                        ; again -- see td_in's note.
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7
hd_notack:
        sw      r0, [r0 + CTLSTATE]
        lw      r7, [r0 + SAVEDLR]
        jr      r7

; ---- precomputed packet records: {n, Tn, Tn2, Tn3, nwords, w0, w1, w2, w3} ----
; generated offline (stuffed logical bits; hardware NRZI-encodes and mirrors D+).
PKT_ACK: .word 0x0010, 0x0215, 0x0257, 0x0279, 0x0001, 0xFFFFD280, 0x00000000, 0x00000000, 0x00000000
PKT_NAK: .word 0x0010, 0x0215, 0x0257, 0x0279, 0x0001, 0xFFFF5A80, 0x00000000, 0x00000000, 0x00000000
PKT_STALL: .word 0x0010, 0x0215, 0x0257, 0x0279, 0x0001, 0xFFFF1E80, 0x00000000, 0x00000000, 0x00000000
PKT_ZLP1: .word 0x0020, 0x042A, 0x046D, 0x048E, 0x0001, 0x00004B80, 0x00000000, 0x00000000, 0x00000000
PKT_DEV0: .word 0x0060, 0x0C7F, 0x0CC2, 0x0CE3, 0x0003, 0x01124B80, 0x00000110, 0x77110800, 0x00000000
PKT_DEV1: .word 0x0061, 0x0CA1, 0x0CE3, 0x0D05, 0x0004, 0x957EC380, 0x0201757D, 0x6B900000, 0xFFFFFFFE
PKT_DEV2: .word 0x0031, 0x0661, 0x06A3, 0x06C5, 0x0002, 0x01004B80, 0xFFFF1E3F, 0x00000000, 0x00000000
PKT_CFG9_0: .word 0x0060, 0x0C7F, 0x0CC2, 0x0CE3, 0x0003, 0x02094B80, 0x01010019, 0xCB0F8000, 0x00000000
PKT_CFG9_1: .word 0x0028, 0x0535, 0x0577, 0x0599, 0x0002, 0xC132C380, 0xFFFFFF6A, 0x00000000, 0x00000000
PKT_CFG25_0: .word 0x0060, 0x0C7F, 0x0CC2, 0x0CE3, 0x0003, 0x02094B80, 0x01010019, 0xCB0F8000, 0x00000000
PKT_CFG25_1: .word 0x0061, 0x0CA1, 0x0CE3, 0x0D05, 0x0004, 0x0932C380, 0x01000004, 0x1B6A01BF, 0xFFFFFFFF
PKT_CFG25_2: .word 0x0061, 0x0CA1, 0x0CE3, 0x0D05, 0x0004, 0x00004B80, 0x03810507, 0x5FAD0008, 0xFFFFFFFF
PKT_CFG25_3: .word 0x0028, 0x0535, 0x0577, 0x0599, 0x0002, 0xC00AC380, 0xFFFFFFB8, 0x00000000, 0x00000000
