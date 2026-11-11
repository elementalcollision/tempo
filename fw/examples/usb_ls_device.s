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
; round-trip decode back to those same bytes. tx_begin queues every word
; and returns with the packet still on the wire, so the caller's own
; bookkeeping (a SETUP parse, a NAK's SEQPTR resolve) overlaps the
; transmission; tx_end waits out the EOP, drives J at T(n+2) and releases
; at T(n+3) (ISA.md 4.7), and re-arms the packet-capture watcher (see
; below) the instant our own SE0 lands on D-, well before the host's own
; earliest possible next SYNC (USB 2.0 7.1.18.1).
;
; RX (serializer 1, SER_RX): raw NRZ level capture on D- only (no clock
; recovery, no line coding -- ISA.md 4.7 note: "the receiver commits the
; sampled line level for NRZ and NRZI alike"). NRZI decode and bit-
; destuffing are done in software, one raw bit (SIN nbits=1) at a time, in
; three copies of the same decode loop (PID, middle bytes, last byte) so a
; byte is complete and its CRC feed can start the instant its last bit is
; sampled, and the last byte's completion falls straight through to the
; EOP samples (see below) with no extra branching -- see the CRC16 note
; further down.
;
; CAPTURE FRONT END -- SYNC hunt (the robustness-round fix this file
; implements; measured margins for every path below, RTL and gate-level,
; are in docs/spec/VERIFICATION.md section 4 and docs/USB_BRINGUP.md).
; Every latched D- fall `e` (WATCH D-, W_FALL -- a latched edge that is
; never lost while enabled, ISA.md 4.6) is qualified by two timed PINS
; samples before any SIN is armed, so the watcher can simply be re-armed
; again immediately after a false or malformed fall instead of needing an
; 8-bit-time idle wait to recover:
;   * D- high at e+17: a spurious glitch (a pulse under one SYNC bit wide);
;     ignored -- the watcher was re-armed on entry to `cap` and has already
;     latched whatever comes next.
;   * D-/D+ both low at e+17: SE0 -- a keep-alive (7.1.7.6) or a bus-reset
;     candidate (`se0`, timed exactly as the previous file's rxp_se0_long).
;   * D- low, D+ high at e+17: a real SYNC J->K just started. A second
;     sample at e+50 tells apart SYNC's own internal J->K transitions
;     (bits 2/4 -- still J at e+50: wait for the next fall and re-test it)
;     from its closing K->K (bits 6-7 -- K at e+50: `e` is SYNC edge 6, the
;     last J->K before the PID). Both samples check only the line's level,
;     not that it actually toggled through SYNC's own KJKJKJKK pattern to
;     get there -- any fall for which both samples read K is committed as
;     SYNC edge 6: a K-shaped disturbance (D- low, D+ high, no SE0) of
;     RX_K + 1 = 18 cycles or more, when the line is K again at e+50 (it
;     lasts 51 cycles or more, or the next SYNC starts within about 50
;     cycles), or, with non-ideal host edges, a 1-cycle SE0-shaped glitch
;     16-17 cycles before the next SYNC's own first J->K. Either is a
;     false anchor; recoverable by one host retry, not eliminated
;     (docs/USB_BRINGUP.md "What is still not covered",
;     test_fw_usb_k_glitch_recovery).
; Anchoring capture on SYNC edge 6 rather than the first edge matters
; because USB 2.0 7.1.14.1's own note says the first SYNC bit must not be
; used to synchronise a receiver (T_LSOP distortion, Table 7-11); it also
; means a thread that comes back late from dispatching the previous packet
; simply tests whichever fall it gets to next and anchors on whatever SYNC
; edge that is (`cap_late`/CNT_LATE below), rather than losing the packet
; outright the way a single fixed-offset guess would. SSTART and the PID's
; first SIN arm at t8 = e6 + RX_T8, comfortably inside the host's 2-bit-
; time inter-packet floor (USB 2.0 7.1.18.1) measured from the *previous*
; packet's own EOP, not from this one's SYNC -- `cap`'s own WATCH re-arm
; happens the instant an EOP is confirmed (see below) or an error/keep-
; alive/reset path is taken, well before any CRC5/CRC16 check, address/
; endpoint compare or SETUP parse runs, exactly like the previous file's
; host-inter-packet-gap fix (`main` stays inline: capture, then dispatch,
; each ending in `b main`, no call/return overhead).
;
; EOP -- four PINS samples a..d at E + X + k*TD (E = this packet's expected
; SE0 start, computed from t8 and the packet's own byte count and stuff-bit
; count, exact to +-1 cycle; X = 6 for tokens/data, 12 for handshakes; TD =
; 12 cycles), taken unconditionally two instructions apart so each is armed
; several cycles early. The packet is accepted iff the first SE0 sample
; among a, b, c is preceded only by samples at the last bit's own level and
; is followed by a second SE0 sample TD cycles later: two SE0 samples >= 11
; cycles (220 ns) apart reject a transition SE0 of at most 210 ns (T_LST,
; 7.1.4.1), while the four samples together accept every SE0 of at least
; 670 ns (T_LEOPR, low-speed Table 7-10; 7.1.13.2.1: "a low-speed SE0
; interval may be as short as 670 ns") starting anywhere in the dribble/
; skew/jitter window (7.1.9.1 dribble of up to six bit times, Table 7-11
; T_LEOPD/T_LHESK hub delay and skew). This replaces the previous file's
; single-sample-at-S_m EOP check, which needed 34-37 cycles (680-740 ns)
; of SE0 depending on host bit rate and so could reject a spec-legal 670 ns
; EOP -- see docs/USB_BRINGUP.md for the measured before/after acceptance
; windows. On acceptance the watcher re-arms at once (`watch DM, W_FALL`,
; right after the judgement and before SSTOP, the PID dispatch, or any
; CRC/state-machine work), and turnaround stays within [2, 6.5] bit times
; (USB 2.0 7.1.18.1) for every accepted EOP across the acceptance matrix
; (test/system/test_fw_usb.py).
;
; ERRORS AND GLITCHES -- a stuffing, frame or PID error re-arms the watcher
; only once whichever comes first happens: an SE0 held for >= 12 cycles
; (its own SE0->J re-arms the watcher, exactly like a normal EOP) or 8 bit
; times of J (bus idle, `rxe_idle`); a K in between resets the idle count
; (`rxe_k`). A single short glitch on D- between packets -- SE0-shaped, or
; K-shaped under RX_K + 1 = 18 cycles -- is rejected by the SYNC hunt
; itself, in about 20 cycles, and never reaches this path at all -- it
; costs at most one lost candidate fall (the watcher is simply armed
; again), not the 8-bit-time idle wait a false anchor used to force. The
; two false-anchor residuals (a K-shaped disturbance of 18 cycles or more
; that is K again at e+50, or a 1-cycle SE0-shaped glitch just before a
; SYNC with late K-to-J edges -- see the CAPTURE FRONT END note above)
; are NOT rejected by the SYNC hunt: each reaches this path as an
; ordinary PID/frame error on the false anchor's own decode, and pays the
; full idle-wait here like any other decode failure -- long enough that
; the real packet that follows can be missed and needs a host retry.
;
; CRC unit (ISA.md 4.8): CRC5 on every received token's ADDR+ENDP field,
; CRC16 on every received DATA payload (SETUP data, the status-stage ZLP).
; A bad CRC5, a bad CRC16, or a bit-stuffing violation makes the packet
; silently ignored (no response), exactly as USB requires and as the
; negative tests in test/system/test_fw_usb.py check. CRC16 is fed live,
; one byte at a time as the NRZI/destuff loop completes each byte, and
; configured fresh right after the PID byte (refin, init 0xFFFF, poly
; 0x8005), so both the SETUP-data check (`sdd`) and the status-ZLP check
; (`dd`) share the same, standard CRC-16/USB residual (0x800D) -- one
; CRCRD, no separate feed pass and no second routine for the ZLP case. A
; received token is validated with a single compare of its address+CRC5
; bytes against EXP_TOK (this device's address folded together with the
; fixed CRC5 for EP0, kept up to date across SET_ADDRESS); CRC5 is only
; actually computed, from scratch, on a mismatch, purely to keep
; CNT_CRCERR counting genuine bad-CRC5 tokens rather than tokens addressed
; elsewhere.
;
; CONTROL TRANSFERS (USB 2.0 8.5.3.3, 8.6.4/Table 8-6, 9.4.6, 8.5.3.4): an
; OUT token received while CTLPHASE == 1 (an IN sequence still in
; progress) and OUTPH_PEND == 2 (a control READ, whose status stage is an
; OUT) is treated as the start of the status stage even when the host
; never received our last DATA packet's ACK (8.5.3.3: "if the function did
; not receive the ACK... it interprets the start of the status stage...as
; verification that the host successfully received the data"): CTLPHASE
; moves to 2 and DATA_TGT is framed for the status ZLP, covering both a
; lost/corrupted last ACK and a host that starts the status stage after
; fewer DATA packets than the device sent. Once the status stage is
; reached (CTLPHASE == 2 or 3), any error-free DATA packet there is ACKed
; again (Table 8-6: an error-free but out-of-sequence/duplicate DATA is
; ACKed and discarded), so a retried status OUT -- the host never saw our
; first ACK -- succeeds exactly like any other 8.6.4 retry. DATA_TGT is
; reset to ZLP framing on every non-SETUP token (a fresh token always
; expects, at most, a ZLP next) so a stray DATA packet elsewhere in the
; state machine is still framed and CRC-checked as a ZLP rather than
; overrunning RXBUF; SETUP alone reframes it for an 8-byte setup packet
; (5.5.5/8.4.6.4: SETUP is always accepted and aborts whatever transfer
; was in progress). A token addressed to the value a pending SET_ADDRESS
; will apply first completes that request's own status stage (9.4.6: the
; address takes effect only once the status stage completes) before being
; re-checked against the device's new address. A protocol STALL persists
; on IN/OUT until the next SETUP (8.5.3.4), matching SEQSTALL's lifetime.
;
; SINGLE-THREAD IMPLEMENTATION: every device-to-host packet, including the
; two- and four-packet GET_DESCRIPTOR sequences, is a constant precomputed
; at build time (the descriptors are fixed and their CRC16 does not depend
; on anything the host sends), so there is no runtime packet-building step
; left for a second thread to own -- the CRC unit is still exercised for
; every incoming CRC5/CRC16 check, which is what makes the negative tests
; meaningful. RX uses one serializer (D- only) with a software NRZI
; decoder, rather than a two-serializer D-/D+ arm-offset scheme, because
; that scheme fundamentally needs two threads racing each other's blocking
; SIN (one thread cannot arm a second unit while its own SIN on the first
; is still blocked). TURNAROUND (below) is a fixed margin from the received
; packet's own EOP anchor rather than a per-transaction-phase-adaptive
; budget, because with every response precomputed there is no phase-
; dependent build latency to adapt to.
;
; Enumeration script this firmware serves (test/system/test_fw_usb.py),
; PASSING end to end against the independent host model on real RTL
; (test_fw_usb_enumeration, test_fw_usb_negative, test_fw_usb_keepalive,
; test_fw_usb_gap_matrix, test_fw_usb_eop_margins, test_fw_usb_glitch_
; immunity, test_fw_usb_k_glitch_recovery, test_fw_usb_control_recovery,
; test_fw_usb_foreign_traffic; PRD S1):
;   bus reset; GET_DESCRIPTOR(device, 64); bus reset; SET_ADDRESS(0x3F);
;   GET_DESCRIPTOR(device, 18); GET_DESCRIPTOR(config, 9);
;   GET_DESCRIPTOR(config, 25); SET_CONFIGURATION(1).
; Endpoint 0 carries all transfers. EP1 (interrupt IN 0x81, declared in the
; configuration descriptor) has no data to send: once SET_CONFIGURATION(1) has
; been accepted, an IN token to this address, EP1 is answered with a NAK
; (USB 2.0 8.4.5, 5.7.1) from `td_notours`, in front of the same anchor every
; other response uses; before configuration, and for any other token PID or
; endpoint, the device stays silent. EXP_TOK1/PENDEXP1 are the EP1 twins of
; EXP_TOK/PENDEXP (the CRC5 differs with the endpoint number).
.include "fw/lib/tempo.inc"

.equ DM,        0                      ; D- = uio[0]
.equ DP,        1                      ; D+ = uio[1]
.equ DM_MASK,   1
.equ DIFF_MASK, 3                      ; D-,D+ together
.equ SER_TX,    0
.equ SER_RX,    1
.equ BITPER,    8533                   ; 24.8 fixed point, ~33.332 cycles/bit (-39 ppm)

; ---- capture front end (SYNC hunt) timing ----
.equ RX_K,      17    ; 1st qualifying sample after a candidate fall e: K for a real SYNC J->K
.equ RX_J2,     50    ; 2nd qualifying sample: J = SYNC continues (wait for the next fall),
                      ; K = e was SYNC edge 6 (bits 6-7 = K, K)
.equ RX_T8,     83    ; t8 = e6 + 83: the PID's first bit (SSTART/first SIN arm here)
.equ RX_RSTCHK, 160   ; SE0 still present at e + 160 (3.2 us): bus reset (7.1.7.5)
.equ IDLE_CYC,  267   ; 8 bit times of J = bus idle
.equ LATE_CYC,  190   ; a candidate fall older than this when its thread gets to test it: its
                      ; packet's SYNC is lost (CNT_LATE, a budget-overrun diagnostic)

; E (expected SE0 start) relative to t8, 24.8 fixed point minus the RX_K
; sample-phase offset already folded in: (8n + stuff)*BITPER/256 - 17 for
; an n-byte packet. E_OFF1 is the 1-byte-packet (PID only) base that every
; capture starts from (a handshake never advances past it); EO_TOK/
; EO_SETUP are added once the PID reveals a token (3 bytes) or SETUP (a
; token whose data stage brings 10 more bytes, via EOTAB on DATA_TGT).
.equ E_OFF1,    (8*BITPER)/256 - 17
.equ EO_TOK,    ((24*BITPER)/256 - 17) - E_OFF1
.equ EO_SETUP,  ((88*BITPER)/256 - 17) - E_OFF1
; EO_D1..EO_D7: the same formula for a 1..7-byte DATA payload (total
; packet = PID + n payload + 2 CRC16 bytes = 8*(n+3) bits), filling out
; EOTAB's own indices 1..7 -- unused before this round (every DATA_TGT in
; the original firmware was either the 0-byte ZLP, index 0/EO_TOK, or the
; 8-byte SETUP, index 8/EO_SETUP), now needed to correctly frame a 1..8-
; byte STALLed control-write data stage (sdd_wcheck) and the 1-2 byte
; GET_STATUS/GET_CONFIGURATION/GET_INTERFACE responses (sdd_get_status
; and friends only need to frame their own IN response, not the OUT side,
; but share this table's formula).
.equ EO_D1,     ((32*BITPER)/256 - 17) - E_OFF1
.equ EO_D2,     ((40*BITPER)/256 - 17) - E_OFF1
.equ EO_D3,     ((48*BITPER)/256 - 17) - E_OFF1
.equ EO_D4,     ((56*BITPER)/256 - 17) - E_OFF1
.equ EO_D5,     ((64*BITPER)/256 - 17) - E_OFF1
.equ EO_D6,     ((72*BITPER)/256 - 17) - E_OFF1
.equ EO_D7,     ((80*BITPER)/256 - 17) - E_OFF1

; ---- EOP sampling ----
.equ TX1,       6     ; EOP samples at E + TX1 + k*TD (k = 0..3), tokens/data
.equ TXH,       12    ; ... and E + TXH + k*TD, handshakes (the PID is the whole packet)
.equ TD,        12    ; sample spacing: >= 11 cycles (220 ns) rejects a <= 210 ns transition SE0

; turnaround: fixed margin (cycles) added to the EOP-accept anchor (E + 17,
; the scheduled time of the first SE0 sample this packet's own SYNC hunt
; predicted) to get the SSTART anchor of our response.
;
; USB 2.0 7.1.18.1's turnaround window (2..6.5 bit times) is measured from
; the *host's* own EOP, i.e. from the SE0-to-J transition at the end of the
; packet the host just sent -- not from E, which is the *start* of that
; SE0. The gap between the two is fixed (SE0 holds for 2 bit times before
; the J bit: USB 2.0 7.1.13.2), so translated into this firmware's own
; E-relative terms the legal window is [2, 6.5] + 2 bit times = [4, 8.5]
; bit times from E. Measured turnaround across the full acceptance matrix
; (test/system/test_fw_usb.py, RTL): see docs/USB_BRINGUP.md.
.equ TURNAROUND, 185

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
.equ ST_WDATA_STALL,4  ; an unsupported control write's own
                       ; 1..8-byte OUT data stage, framed to be STALLed
                       ; explicitly instead of silently timing out

.equ W_DM_HIGH, W_EN | (W_HIGH << 5) | DM
.equ W_DM_LOW,  W_EN | (W_LOW << 5) | DM
.equ TXCFG,     S_TXEN | S_NRZI | S_DIFF | S_IDLE1 | (DM << S_OUTPIN)

; ---- SRAM state (byte addresses) ----
.equ MYADDR,      0x0F00
.equ CTLSTATE,    0x0F04
.equ CTLPHASE,    0x0F08        ; 0 idle, 1 serving IN sequence, 2 wait OUT status, 3 status done
.equ SEQBASE,     0x0F0C
.equ SEQCOUNT,    0x0F10
.equ SEQINDEX,    0x0F14
.equ SEQSTALL,    0x0F18
.equ OUTPH_PEND,  0x0F1C        ; phase to enter once the IN sequence finishes: 0 or 2
.equ PENDACT,     0x0F20        ; 0 none, 1 apply new address
.equ PENDVAL,     0x0F24
.equ EXP_TOK,     0x0F28        ; byte1 | byte2<<8 of a token to MYADDR, EP0
.equ PKT_T0,      0x0F2C        ; t8 of the last capture (diagnostic)
.equ DATA_TGT,    0x0F30        ; last-byte slot of the next DATA packet
.equ PENDEXP,     0x0F34        ; EXP_TOK for PENDVAL (computed at SET_ADDRESS)
.equ WDATALEN,    0x0F38        ; wLength (1..8) of the OUT data
                                ; stage being STALLed (ST_WDATA_STALL); re-read
                                ; by td_out_wstall on every OUT token so a
                                ; retried data stage is framed and STALLed again
.equ MYCONFIG,    0x0F3C        ; bConfigurationValue (0 = Address
                                ; state, 1 = the only real configuration) --
                                ; GET_CONFIGURATION's own answer; also gates
                                ; GET_INTERFACE (STALL before configuration)
.equ EXP_TOK1,    0x0F40        ; byte1 | byte2<<8 of a token to MYADDR, EP1 (IN endpoint
                                ; 0x81, declared in the configuration descriptor)
.equ PENDEXP1,    0x0F44        ; EXP_TOK1 for PENDVAL (computed at SET_ADDRESS)
.equ TXT0,        0x0F4C
.equ TXREC,       0x0F50
.equ CNT_LATE,    0x0F54        ; diagnostic: a capture whose SYNC-hunt fall was already older
                                ; than LATE_CYC when this thread got to test it -- see this
                                ; file's header CAPTURE FRONT END note; test_fw_usb_gap_matrix
                                ; asserts this is 0.
.equ CNT_CRCERR,  0x0F80
.equ CNT_STUFFERR,0x0F84
.equ CNT_RESETS,  0x0F88
.equ CNT_PKTOK,   0x0F8C
.equ SEQREADY,    0x0F90        ; 0 = the current SEQINDEX's record pointer has not been
                                ; resolved yet (td_in must NAK and resolve off the critical
                                ; path -- see td_in's NAK-then-retry note); 1 = SEQPTR below
                                ; is valid and td_in can respond with real data straight away.
.equ SEQPTR,      0x0F94        ; record address resolved for the current SEQINDEX, valid
                                ; iff SEQREADY is set.
.equ CNT_EOPERR,  0x0F98        ; diagnostic: an EOP judgement rejected
                                ; a packet whose PID/data decoded cleanly (tl_bad) --
                                ; a rejected EOP, not a stuffing/CRC/PID error.
.equ CNT_RUNERR,  0x0F9C        ; diagnostic: a PID/run-length decode
                                ; error (rxerr, excluding the separately-counted
                                ; CNT_STUFFERR bit-stuffing violations).
.equ RXBUF,       0x0FA0        ; PID + up to 10 payload/CRC bytes, one per word

; ==========================================================================
; init
; ==========================================================================
        li      r1, TXCFG
        scfg    SER_TX, r1
        li      r1, BITPER
        sper    SER_TX, r1
        lui     r1, 1                   ; S_RXEN | (DM << S_INPIN), DM = 0
        scfg    SER_RX, r1
        li      r1, BITPER
        sper    SER_RX, r1
        pincfg  r0
        clrp    DIFF_MASK
        jal     dev_reset_state
        sw      r0, [r0 + CNT_CRCERR]
        sw      r0, [r0 + CNT_STUFFERR]
        sw      r0, [r0 + CNT_RESETS]
        sw      r0, [r0 + CNT_PKTOK]
        sw      r0, [r0 + CNT_LATE]
        sw      r0, [r0 + CNT_EOPERR]
        sw      r0, [r0 + CNT_RUNERR]
        b       rxe0                    ; arm once the bus has been idle (J) for 8 bits

; ==========================================================================
; capture: SYNC hunt (this file's header CAPTURE FRONT END note). `cap`
; clears the sticky LATE flag and waits for the next latched D- fall;
; `main` is the label DISPTAB (below) returns to once a packet is fully
; dispatched, which is just another route back into the capture loop.
; ==========================================================================
main:
cap:    rdstatc r0                      ; clear the sticky LATE flag
capw:   waite   r1, r0                  ; e: a latched D- fall
        addi    r2, r1, RX_K
        int     r4, r2                  ; PINS at e + 17
        rdstatc r3
        bbs     r3, 2, cap_late         ; that INT was late: too late to qualify this fall
        bbs     r4, DM, cap             ; D- high again: a spurious fall (glitch): ignore
        bbc     r4, DP, se0             ; D- low, D+ low: SE0 (keep-alive / reset / noise)
        ; K at e+17. Speculative per-packet setup while waiting for e+50.
        li      r7, 0x10F               ; CRC16 (refin), 0xFFFF after the PID (never fed)
        crccfg  r7
        li      r7, 0x8005
        crcpoly r7
        ori     r7, r0, 0xFFFF
        crcinit r7
        addi    r2, r1, RX_J2
        int     r4, r2                  ; PINS at e + 50
        bbs     r4, DM, cap             ; J: SYNC continues (or noise): wait for the next fall
        bbc     r4, DP, cap             ; SE0 here: not a SYNC
        ; K, K: e is SYNC edge 6 (bits 6, 7 = K, K). PID bit 0 at e + RX_T8 (t8).
        addi    r2, r1, RX_T8
        sstart  SER_RX, r2
        sw      r2, [r0 + PKT_T0]
        addi    r7, r2, E_OFF1          ; E if this turns out to be a 1-byte packet
        li      r4, 0x100
        li      r3, 5                   ; run countdown; SYNC's closing 1 counts (7.1.9)
; ==========================================================================
; PID loop (no stuff bit can occur inside a valid PID); its first SIN arms
; the receiver (before t8)
; ==========================================================================
rxP0:   sin     r1, SER_RX, 1
        bnz     r1, rxP0_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxpid_err
        bbc     r4, 0, rxP0
        b       rxPD0
rxP0_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxP1
        b       rxPD1
rxP1:   sin     r1, SER_RX, 1
        bz      r1, rxP1_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxpid_err
        bbc     r4, 0, rxP1
        b       rxPD1
rxP1_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxP0
; PID complete in r4[15:8]; PID[1:0] = r4[9:8]: 01 token, 11 data, 10
; handshake (the PID was the whole packet), 00 special (not for a LS function).
rxPD0:  bbs     r4, 8, rxPT0
        bbs     r4, 9, tlHK
        b       rxpid_err
rxPT0:  srli    r5, r4, 8
        sw      r5, [r0 + RXBUF]
        li      r6, RXBUF + 4
        li      r4, 0x100
        bbs     r5, 1, rxPDd0
        li      r2, RXBUF + 8           ; token: 3 bytes (PID, byte1, byte2)
        addi    r7, r7, EO_TOK
        li      r5, 0
        b       rxL0
rxPDd0: lw      r2, [r0 + DATA_TGT]     ; data: last-byte slot, E offset
        lw      r1, [r2 + (EOTAB - RXBUF - 8)]
        add     r7, r7, r1
        li      r5, 0
        b       rxL0
rxPD1:  bbs     r4, 8, rxPT1
        bbs     r4, 9, tlHJ
        b       rxpid_err
rxPT1:  srli    r5, r4, 8
        sw      r5, [r0 + RXBUF]
        li      r6, RXBUF + 4
        li      r4, 0x100
        bbs     r5, 1, rxPDd1
        li      r2, RXBUF + 8
        addi    r7, r7, EO_TOK
        li      r5, 0
        b       rxL1
rxPDd1: lw      r2, [r0 + DATA_TGT]
        lw      r1, [r2 + (EOTAB - RXBUF - 8)]
        add     r7, r7, r1
        li      r5, 0
        b       rxL1

cap_late:
        rdtime  r3
        sub     r3, r3, r1
        sltiu   r3, r3, LATE_CYC
        bnz     r3, cap
        lw      r3, [r0 + CNT_LATE]     ; a fall older than LATE_CYC when tested: its packet's
        addi    r3, r3, 1               ; SYNC is lost (budget-overrun diagnostic)
        sw      r3, [r0 + CNT_LATE]
        b       cap

; SE0 from time r1: keep-alive (ends < 3.2 us) or bus reset (7.1.7.5)
se0:    addi    r2, r1, RX_RSTCHK
        waitp   r3, r2, W_DM_HIGH       ; D- high (SE0 over) before e + 160?
        bto     se0_long
        watch   DM, W_FALL              ; re-arm at once, at the SE0->J (+3)
        b       cap
se0_long:
        inp     r3
        andi    r3, r3, DIFF_MASK
        bnz     r3, rxe0                ; not SE0 any more: noise, go find idle
bus_reset:
        lw      r1, [r0 + CNT_RESETS]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_RESETS]
        jal     dev_reset_state
        watch   DM, W_HIGH
        waite   r1, r0
        watch   DM, W_FALL
        b       cap

; ==========================================================================
; errors: re-arm the watcher the instant whichever comes first happens --
; an SE0 held for >= 12 cycles (its own SE0->J re-arms it, like a normal
; EOP) or 8 bit times of J (bus idle). A single short glitch never reaches
; this path (this file's header ERRORS AND GLITCHES note): it is rejected
; by the SYNC hunt itself and costs at most one lost candidate fall.
; ==========================================================================
rxp_stufferr:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
rxp_frameerr:
        sw      r0, [r0 + CTLSTATE]
        b       rxerr
rxpid_err:                              ; diagnostic: a PID/run-length
        lw      r1, [r0 + CNT_RUNERR]   ; decode error (a stuff-bit-timed run-length
        addi    r1, r1, 1               ; overrun, or a PID that isn't token/data/
        sw      r1, [r0 + CNT_RUNERR]   ; handshake) -- excludes CNT_STUFFERR's own
                                        ; separately-counted bit-stuffing violations
rxerr:  sstop   SER_RX
rxe0:   rdtime  r1
        addi    r1, r1, IDLE_CYC
        waitp   r2, r1, W_DM_LOW        ; D- low (K / SE0) before 8 bits of J?
        bto     rxe_idle
        addi    r3, r2, 12
        int     r4, r3
        andi    r4, r4, DIFF_MASK
        bnz     r4, rxe_k
        add     r1, r2, r0              ; SE0 for >= 12 cycles from r2
        b       se0
rxe_k:  waitp   r2, r0, W_DM_HIGH       ; wait out the K, restart the idle count
        b       rxe0
rxe_idle:
        watch   DM, W_FALL
        b       cap

; ==========================================================================
; middle bytes: NRZI decode + destuff; r2 = checkpoint slot (the byte
; before the last), r6 = next slot, r5 = stuff bits * BITPER, r7 = E base
; ==========================================================================
rxL0:   sin     r1, SER_RX, 1
        bnz     r1, rxL0_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxL0_six
        bbc     r4, 0, rxL0
        b       rxB0
rxL0_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxL1
        b       rxB1
rxL1:   sin     r1, SER_RX, 1
        bz      r1, rxL1_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxL1_six
        bbc     r4, 0, rxL1
        b       rxB1
rxL1_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxL0
rxB0:   srli    r1, r4, 8
        sw      r1, [r6 + 0]
        crcfeed r1, 8
        addi    r6, r6, 4
        li      r4, 0x100
        bne     r6, r2, rxL0
rxC0:   srli    r1, r5, 8               ; next byte is the last one: E += stuff so far
        add     r7, r7, r1
        b       rxZ0
rxB1:   srli    r1, r4, 8
        sw      r1, [r6 + 0]
        crcfeed r1, 8
        addi    r6, r6, 4
        li      r4, 0x100
        bne     r6, r2, rxL1
rxC1:   srli    r1, r5, 8
        add     r7, r7, r1
        b       rxZ1
rxL0_six:
        bbc     r4, 0, rxS0
        srli    r1, r4, 8
        sw      r1, [r6 + 0]
        crcfeed r1, 8
        addi    r6, r6, 4
        li      r4, 0x100
        beq     r6, r2, rxS0_c
rxS0:   sin     r1, SER_RX, 1
        bz      r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        b       rxL1
rxS0_c: sin     r1, SER_RX, 1
        bz      r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        srli    r1, r5, 8
        add     r7, r7, r1
        b       rxZ1
rxL1_six:
        bbc     r4, 0, rxS1
        srli    r1, r4, 8
        sw      r1, [r6 + 0]
        crcfeed r1, 8
        addi    r6, r6, 4
        li      r4, 0x100
        beq     r6, r2, rxS1_c
rxS1:   sin     r1, SER_RX, 1
        bnz     r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        b       rxL0
rxS1_c: sin     r1, SER_RX, 1
        bnz     r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        srli    r1, r5, 8
        add     r7, r7, r1
        b       rxZ0

; ==========================================================================
; last byte: its completion goes straight to the EOP samples. A stuff bit
; here moves E by one bit (33 cycles, +-1).
; ==========================================================================
rxZ0:   sin     r1, SER_RX, 1
        bnz     r1, rxZ0_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxZ0_six
        bbc     r4, 0, rxZ0
tlK:    addi    r2, r7, TX1             ; L = K
        int     r1, r2                  ; a
        addi    r2, r2, TD
        srli    r3, r4, 8               ; the last byte
        int     r7, r2                  ; b
        addi    r2, r2, TD
        int     r5, r2                  ; c
        addi    r2, r2, TD
        int     r4, r2                  ; d
        sw      r3, [r6 + 0]
        crcfeed r3, 8
        bbs     r1, DM, tl_bad
        bbc     r1, DP, tl_ab
        bbs     r7, DM, tl_bad
        bbc     r7, DP, tl_bc
        bbs     r5, DM, tl_bad
        bbc     r5, DP, tl_cd
        b       tl_bad
rxZ0_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxZ1
        b       tlJ
rxZ1:   sin     r1, SER_RX, 1
        bz      r1, rxZ1_t
        srli    r4, r4, 1
        ori     r4, r4, 0x8000
        addi    r3, r3, -1
        bz      r3, rxZ1_six
        bbc     r4, 0, rxZ1
tlJ:    addi    r2, r7, TX1             ; L = J
        int     r1, r2                  ; a
        addi    r2, r2, TD
        srli    r3, r4, 8               ; the last byte
        int     r7, r2                  ; b
        addi    r2, r2, TD
        int     r5, r2                  ; c
        addi    r2, r2, TD
        int     r4, r2                  ; d
        sw      r3, [r6 + 0]
        crcfeed r3, 8
        bbs     r1, DP, tl_bad
        bbc     r1, DM, tl_ab
        bbs     r7, DP, tl_bad
        bbc     r7, DM, tl_bc
        bbs     r5, DP, tl_bad
        bbc     r5, DM, tl_cd
        b       tl_bad
rxZ1_t: srli    r4, r4, 1
        li      r3, 6
        bbc     r4, 0, rxZ0
        b       tlK
rxZ0_six:                               ; six 1s at K: next raw bit must toggle to J
        sin     r1, SER_RX, 1
        bz      r1, rxp_stufferr
        li      r3, 6
        addi    r7, r7, 33
        bbc     r4, 0, rxZ1
        b       tlJ                     ; the stuff bit was the last raw bit (7.1.9)
rxZ1_six:
        sin     r1, SER_RX, 1
        bnz     r1, rxp_stufferr
        li      r3, 6
        addi    r7, r7, 33
        bbc     r4, 0, rxZ0
        b       tlK

; ==========================================================================
; EOP: four PINS samples a..d at E + X + k*TD (k = 0..3), taken
; unconditionally (two instructions apart, so each is armed >= 3 cycles
; early), then judged: the first SE0 sample among a, b, c must be preceded
; only by samples at the last bit's level L and followed by a second SE0
; sample. Two SE0 samples TD >= 11 cycles apart reject a <= 210 ns
; transition SE0 (7.1.4.1); the four cover every >= 670 ns SE0 starting in
; (X + TD - 33.5, X + 2*TD] around E (7.1.13.2, 7.1.9.1 dribble). See this
; file's header EOP note for the full acceptance-window discussion.
; ==========================================================================
tl_ab:  add     r5, r7, r0
tl_bc:  add     r4, r5, r0
tl_cd:  andi    r4, r4, DIFF_MASK       ; the sample after the first SE0 one
        bnz     r4, tl_bad
        addi    r7, r2, 17 + TURNAROUND - (TX1 + 3*TD)  ; r7 = response SSTART anchor
        watch   DM, W_FALL              ; EOP confirmed: arm the next capture at once
        sstop   SER_RX
        lw      r1, [r0 + RXBUF]        ; PID
        andi    r2, r1, 3
        slli    r2, r2, 2
        lw      r2, [r2 + DISPTAB]
        jr      r2
tl_bad: lw      r1, [r0 + CNT_EOPERR]   ; diagnostic: the PID/data
        addi    r1, r1, 1               ; decoded cleanly but the EOP judgement
        sw      r1, [r0 + CNT_EOPERR]   ; itself rejected this packet
        b       rxp_frameerr
DISPTAB: .word main/4, td/4, hd/4, dd/4  ; PID[1:0]: 00 special, 01 token, 10 handshake, 11 data

; handshake EOP (the PID in r4[15:8]), same judgement
tlHK:   addi    r2, r7, TXH
        int     r1, r2
        addi    r2, r2, TD
        srli    r6, r4, 8               ; PID
        int     r7, r2
        addi    r2, r2, TD
        int     r5, r2
        addi    r2, r2, TD
        int     r4, r2
        bbs     r1, DM, tl_bad
        bbc     r1, DP, th_ab
        bbs     r7, DM, tl_bad
        bbc     r7, DP, th_bc
        bbs     r5, DM, tl_bad
        bbc     r5, DP, th_cd
        b       tl_bad
tlHJ:   addi    r2, r7, TXH
        int     r1, r2
        addi    r2, r2, TD
        srli    r6, r4, 8
        int     r7, r2
        addi    r2, r2, TD
        int     r5, r2
        addi    r2, r2, TD
        int     r4, r2
        bbs     r1, DP, tl_bad
        bbc     r1, DM, th_ab
        bbs     r7, DP, tl_bad
        bbc     r7, DM, th_bc
        bbs     r5, DP, tl_bad
        bbc     r5, DM, th_cd
        b       tl_bad
th_ab:  add     r5, r7, r0
th_bc:  add     r4, r5, r0
th_cd:  andi    r4, r4, DIFF_MASK
        bnz     r4, tl_bad
        watch   DM, W_FALL              ; EOP confirmed: arm the next capture at once
        sstop   SER_RX
        add     r1, r6, r0
        b       hd

; bus reset / power-on device state (USB 2.0 7.1.7.5). Leaf.
dev_reset_state:
        sw      r0, [r0 + MYADDR]
        sw      r0, [r0 + CTLSTATE]
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + SEQSTALL]
        sw      r0, [r0 + SEQREADY]
        sw      r0, [r0 + PENDACT]
        sw      r0, [r0 + MYCONFIG]    ; 9.1.1: reset returns to the Default state (unconfigured)
        li      r1, 0x1000              ; token bytes for address 0, EP0 (CRC5 = 02h)
        sw      r1, [r0 + EXP_TOK]
        li      r1, 0xA080              ; the same for EP1: byte1 = 0x80, CRC5 = 14h
        sw      r1, [r0 + EXP_TOK1]
        li      r1, RXBUF + 8
        sw      r1, [r0 + DATA_TGT]
        jr      r7

; ==========================================================================
; tx_begin: r1 = record, r2 = SSTART anchor. Configures, starts and queues
; every word, then returns while the packet is still on the wire; the
; caller does its bookkeeping, then calls tx_end, which waits for the EOP,
; re-arms the packet-capture watcher once our own SE0 is on D-, drives J
; and releases at T(n+3). Leaf.
; ==========================================================================
tx_begin:
        sw      r1, [r0 + TXREC]
        sw      r2, [r0 + TXT0]
        li      r3, TXCFG
        scfg    SER_TX, r3
        setp    DM_MASK
        li      r3, DIFF_MASK
        pincfg  r3
        sstart  SER_TX, r2
        clrp    DIFF_MASK
        lw      r3, [r1 + 16]
        addi    r4, r1, 20
txb_loop:
        lw      r6, [r4 + 0]
        sout    SER_TX, r6, 32
        addi    r4, r4, 4
        addi    r3, r3, -1
        bnz     r3, txb_loop
        jr      r7
tx_end:
        lw      r1, [r0 + TXREC]
        lw      r2, [r0 + TXT0]
        lw      r3, [r1 + 4]
        add     r3, r3, r2
        addi    r3, r3, -2
        waitt   r3, 0
        sstop   SER_TX
        lw      r3, [r1 + 8]
        add     r3, r3, r2
        li      r4, 1
        outt    r4, r3, DIFF_MASK
        watch   DM, W_FALL              ; our SE0 is on D-: the host's next SYNC is latched
        lw      r3, [r1 + 12]
        add     r3, r3, r2
        addi    r3, r3, -2
        waitt   r3, 0
        pincfg  r0
        clrp    DIFF_MASK
        jr      r7

; ==========================================================================
; td: a token, RXBUF = {PID, byte1, byte2}
; ==========================================================================
td:     lw      r4, [r0 + RXBUF + 4]
        lw      r5, [r0 + RXBUF + 8]
        slli    r5, r5, 8
        or      r4, r4, r5
        lw      r5, [r0 + EXP_TOK]
        bne     r4, r5, td_notours
td_ours:
        li      r2, PID_IN
        beq     r1, r2, td_in
        li      r2, PID_SETUP
        beq     r1, r2, td_setup
        li      r2, PID_OUT
        bne     r1, r2, td_tokstate
        lw      r1, [r0 + CTLPHASE]     ; OUT: a control read's status stage?
        li      r2, ST_WDATA_STALL
        beq     r1, r2, td_out_wstall   ; a write's own data stage, to STALL
        li      r2, 1
        beq     r1, r2, td_out_ds       ; during the data stage: 8.5.3.3
        addi    r2, r1, -2
        bz      r2, td_out_st           ; 2: expected status stage
        addi    r2, r1, -3
        bnz     r2, td_tokstate         ; 3: a retried status OUT (Table 8-6)
td_out_st:
        li      r1, RXBUF + 8
        sw      r1, [r0 + DATA_TGT]
        li      r1, ST_STATUS_DATA
        sw      r1, [r0 + CTLSTATE]
        b       main
td_out_wstall:                          ; re-frame from WDATALEN on
        lw      r1, [r0 + WDATALEN]     ; every OUT token (not just the first),
        slli    r1, r1, 2               ; so a retried data stage is STALLed
        addi    r1, r1, RXBUF + 8       ; again too (mirrors td_out_st's own
        sw      r1, [r0 + DATA_TGT]     ; re-derive-from-CTLPHASE pattern)
        li      r1, ST_WDATA_STALL
        sw      r1, [r0 + CTLSTATE]
        b       main
td_out_ds:
        lw      r1, [r0 + OUTPH_PEND]   ; only a control READ has an OUT status stage
        addi    r1, r1, -2
        bnz     r1, td_tokstate
        li      r1, 2                   ; the host has the data (8.5.3.3): status stage
        sw      r1, [r0 + CTLPHASE]
        b       td_out_st
td_setup:
        sw      r0, [r0 + PENDACT]      ; 9.4.6: a new SETUP at the current address
                                         ; abandons any pending SET_ADDRESS -- else
                                         ; it would apply mid-transfer at this
                                         ; transfer's own last-DATA ACK (docs/
                                         ; USB_BRINGUP.md "Abandoned SET_ADDRESS")
        li      r1, RXBUF + 40
        sw      r1, [r0 + DATA_TGT]
        li      r1, ST_SETUP_DATA
        sw      r1, [r0 + CTLSTATE]
        b       main
td_in:  lw      r1, [r0 + CTLPHASE]
        li      r2, 1
        bne     r1, r2, td_tokstate
        lw      r1, [r0 + SEQSTALL]
        bnz     r1, td_in_stall
        lw      r1, [r0 + SEQINDEX]
        lw      r2, [r0 + SEQCOUNT]
        bge     r1, r2, td_tokstate
        lw      r2, [r0 + SEQREADY]
        bnz     r2, td_in_ready
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        li      r1, PKT_NAK
        jal     tx_begin
        lw      r1, [r0 + SEQINDEX]
        lw      r3, [r0 + SEQBASE]
        slli    r4, r1, 5
        slli    r5, r1, 2
        add     r4, r4, r5
        add     r4, r3, r4
        sw      r4, [r0 + SEQPTR]
        li      r1, 1
        sw      r1, [r0 + SEQREADY]
        jal     tx_end
        b       td_tokstate
td_in_ready:
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        lw      r1, [r0 + SEQPTR]
        jal     tx_begin
        li      r1, ST_HANDSHAKE
        sw      r1, [r0 + CTLSTATE]
        jal     tx_end
        b       main
td_in_stall:                            ; protocol STALL persists until the next SETUP (8.5.3.4)
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        li      r1, PKT_STALL
        jal     tx_begin
        jal     tx_end
        b       td_tokstate
td_notours:                             ; not EP0 of our address
        lw      r2, [r0 + EXP_TOK1]     ; EP1 (the declared interrupt IN endpoint)?
        bne     r4, r2, td_pend
        lw      r2, [r0 + MYCONFIG]     ; endpoint 1 exists only once configured (9.4.7):
        bz      r2, td_tokstate         ; before that, silence like any unknown endpoint
        li      r2, PID_IN
        bne     r1, r2, td_tokstate     ; only IN is answered (OUT/SETUP to EP1: silent)
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        li      r1, PKT_NAK             ; no data to send: NAK (8.4.5, 5.7.1)
        jal     tx_begin
        jal     tx_end
        b       td_tokstate
td_pend:                                ; the pending SET_ADDRESS address: its status
        lw      r2, [r0 + PENDACT]      ; stage completed (the host has moved on)
        bz      r2, td_crc5
        lw      r2, [r0 + PENDEXP]
        bne     r4, r2, td_crc5
        lw      r2, [r0 + PENDVAL]
        sw      r2, [r0 + MYADDR]
        sw      r4, [r0 + EXP_TOK]
        lw      r2, [r0 + PENDEXP1]
        sw      r2, [r0 + EXP_TOK1]
        sw      r0, [r0 + PENDACT]
        sw      r0, [r0 + CTLPHASE]
        b       td_ours
td_crc5:                                ; not a token to us: count it only if its CRC5 is bad
        li      r7, 0x104
        crccfg  r7
        li      r7, 0x1F
        crcinit r7
        li      r7, 0x05
        crcpoly r7
        lw      r4, [r0 + RXBUF + 4]
        lw      r5, [r0 + RXBUF + 8]
        crcfeed r4, 8
        andi    r7, r5, 7
        crcfeed r7, 3
        crcrd   r3
        xori    r3, r3, 0x1F
        brev    r3, r3
        srli    r3, r3, 27
        srli    r7, r5, 3
        beq     r3, r7, td_tokstate
        lw      r1, [r0 + CNT_CRCERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_CRCERR]
td_tokstate:
        sw      r0, [r0 + CTLSTATE]     ; no data/handshake is expected after this token
        li      r1, RXBUF + 8           ; a DATA packet here is framed as the status ZLP
        sw      r1, [r0 + DATA_TGT]
        b       main

; ==========================================================================
; dd: a DATA packet; RXBUF = {PID, payload, crc16}; the CRC unit holds the
; residual of everything after the PID (re-configured right after the PID
; byte -- see this file's header CRC note)
; ==========================================================================
dd:     lw      r2, [r0 + CTLSTATE]
        li      r3, ST_SETUP_DATA
        beq     r2, r3, sdd
        li      r3, ST_WDATA_STALL
        beq     r2, r3, dd_wstall
        li      r3, ST_STATUS_DATA
        bne     r2, r3, dd_ignore
        crcrd   r3                      ; status stage: any error-free DATA is ACKed
        xori    r3, r3, 0x800D          ; (8.5.3.1; a retry, Table 8-6)
        bnz     r3, dd_crcerr
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        li      r1, PKT_ACK
        jal     tx_begin
        li      r1, 3
        sw      r1, [r0 + CTLPHASE]     ; done; a retried status OUT is ACKed again
        sw      r0, [r0 + CTLSTATE]
        jal     tx_end
        b       main
dd_wstall:                              ; STALL an unsupported control
        crcrd   r3                      ; write's own data stage (8.5.3.4) instead
        xori    r3, r3, 0x800D          ; of the silent timeout this used to be
        bnz     r3, dd_crcerr           ; (docs/USB_BRINGUP.md "Standard requests");
        add     r2, r7, r0              ; corrupted data still gets no response, so
        li      r1, PKT_STALL           ; the host's own retry is what recovers it.
        jal     tx_begin                ; CTLSTATE is left as ST_WDATA_STALL (not
        jal     tx_end                  ; reset) so a retried data stage -- td_out_
        b       main                    ; wstall re-frames it -- is STALLed again too.
dd_crcerr:
        lw      r1, [r0 + CNT_CRCERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_CRCERR]
dd_ignore:
        sw      r0, [r0 + CTLSTATE]
        b       main

sdd:    li      r2, PID_DATA0
        bne     r1, r2, dd_ignore
        crcrd   r3
        xori    r3, r3, 0x800D          ; CRC-16/USB residual (CRC re-inited after the PID)
        bnz     r3, dd_crcerr
        add     r2, r7, r0              ; response anchor (from the EOP tail)
        li      r1, PKT_ACK
        jal     tx_begin                ; the ACK goes out while the request is parsed
        lw      r1, [r0 + RXBUF + 4]
        lw      r2, [r0 + RXBUF + 8]
        lw      r4, [r0 + RXBUF + 12]
        lw      r5, [r0 + RXBUF + 16]
        slli    r5, r5, 8
        or      r4, r4, r5
        lw      r5, [r0 + RXBUF + 28]
        lw      r6, [r0 + RXBUF + 32]
        slli    r6, r6, 8
        or      r5, r5, r6
        lw      r7, [r0 + RXBUF + 20]   ; fix: wIndex, low byte then high --
        lw      r6, [r0 + RXBUF + 24]   ; r7/r6 are free here (their response-
        slli    r6, r6, 8               ; anchor uses above are done); r6 is
        or      r7, r7, r6              ; reloaded below before it's needed
                                         ; again. GET_STATUS/GET_INTERFACE
                                         ; validate the full 16-bit r7: a
                                         ; non-zero high byte must STALL too
                                         ; (9.4.4/9.4.5 Request Error), not
                                         ; just a non-zero low byte.
        li      r6, 6
        beq     r2, r6, sdd_get_descriptor
        li      r6, 5
        beq     r2, r6, sdd_set_address
        li      r6, 9
        beq     r2, r6, sdd_set_configuration
        li      r6, 0
        beq     r2, r6, sdd_get_status
        li      r6, 8
        beq     r2, r6, sdd_get_configuration
        li      r6, 10
        beq     r2, r6, sdd_get_interface
sdd_wcheck:                              ; a bRequest this device does
        bbs     r1, 7, sdd_stall         ; not implement at all. Device-to-host (a
        bz      r5, sdd_stall            ; read): STALL the IN as before. wLength
        li      r6, 8                    ; == 0: no data stage to worry about, same.
        bge     r6, r5, sdd_wstall_go    ; Host-to-device with a 1..8-byte data
        b       sdd_stall                ; stage: frame it (safely, within RXBUF's
                                         ; own capacity) and STALL that DATA packet
                                         ; explicitly (8.5.3.4) instead of the
                                         ; pre-existing silent timeout (docs/
                                         ; USB_BRINGUP.md "Standard requests").
                                         ; wLength > 8 cannot be safely framed
                                         ; without risking a RXBUF overrun, so it
                                         ; keeps that pre-existing behaviour.
sdd_wstall_go:
        sw      r5, [r0 + WDATALEN]
        li      r6, ST_WDATA_STALL
        sw      r6, [r0 + CTLPHASE]
        jal     tx_end
        b       main
sdd_get_status:                          ; GET_STATUS
        bbc     r1, 7, sdd_stall         ; (device, interface or endpoint recipient
        andi    r6, r1, 0x7F             ; -- bus-powered, no remote wakeup, no
        li      r3, 2                    ; halted endpoint: 0x0000 for all three,
        blt     r3, r6, sdd_stall        ; USB 2.0 9.4.5) -- but only for a
        bz      r6, sdd_gs_go            ; standard-type request (bmRequestType
        beq     r6, r3, sdd_gs_ep        ; bits 6:5 == 0) naming a recipient that
        lw      r6, [r0 + MYCONFIG]      ; exists (9.4.4 Request Error): STALL any
        bz      r6, sdd_stall            ; class/vendor/reserved-type request, the
        bnz     r7, sdd_stall            ; Other recipient (3, USB 2.0 Table 9-2)
        b       sdd_gs_go                ; and every reserved recipient (4-31); an
                                          ; interface exists only once configured
                                          ; (9.4.5), and then only wIndex == 0
                                          ; (interface 0, checked above) or, for an
                                          ; endpoint recipient, 0x00/0x80 (EP0,
                                          ; checked at sdd_gs_ep below).
sdd_gs_ep:
        bz      r7, sdd_gs_go            ; EP0 OUT (0x00) or EP0 IN (0x80);
        li      r3, 0x80                 ; anything else names a nonexistent
        bne     r7, r3, sdd_stall        ; endpoint.
sdd_gs_go:
        li      r1, PKT_STATUS0
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_get_configuration:                   ; USB 2.0 9.4.2, valid in
        li      r6, 0x80                 ; the Address state too (MYCONFIG == 0).
        bne     r1, r6, sdd_stall
        lw      r1, [r0 + MYCONFIG]
        bz      r1, sdd_gc0
        li      r1, PKT_CONFIG1
        b       sdd_gc_go
sdd_gc0:
        li      r1, PKT_CONFIG0
sdd_gc_go:
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_get_interface:                       ; USB 2.0 9.4.4 -- interfaces
        li      r6, 0x81                 ; only exist once configured; the only
        bne     r1, r6, sdd_stall        ; interface's only alternate setting is 0.
        lw      r6, [r0 + MYCONFIG]
        bz      r6, sdd_stall
        bnz     r7, sdd_stall            ; fix: the only interface number is 0 --
                                         ; STALL (9.4.4 Request Error) on any
                                         ; other wIndex.
        li      r1, PKT_IFACE0
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        li      r1, 2
        sw      r1, [r0 + OUTPH_PEND]
        b       sdd_seq_go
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
        li      r7, 0x104               ; EXP_TOK for the new address, applied on the
        crccfg  r7                      ; status stage's ACK: byte1 = addr, byte2 = CRC5<<3
        li      r7, 0x1F
        crcinit r7
        li      r7, 0x05
        crcpoly r7
        crcfeed r4, 8
        crcfeed r0, 3
        crcrd   r3
        xori    r3, r3, 0x1F
        brev    r3, r3
        srli    r3, r3, 27
        slli    r3, r3, 11
        or      r3, r3, r4
        sw      r3, [r0 + PENDEXP]
        li      r7, 0x1F                ; the same for EP1: byte1 = addr | 0x80
        crcinit r7
        ori     r5, r4, 0x80
        crcfeed r5, 8
        crcfeed r0, 3
        crcrd   r3
        xori    r3, r3, 0x1F
        brev    r3, r3
        srli    r3, r3, 27
        slli    r3, r3, 11
        or      r3, r3, r5
        sw      r3, [r0 + PENDEXP1]
        li      r1, PKT_ZLP1
        sw      r1, [r0 + SEQBASE]
        li      r1, 1
        sw      r1, [r0 + SEQCOUNT]
        sw      r0, [r0 + OUTPH_PEND]
        b       sdd_seq_go
sdd_set_configuration:
        bnz     r1, sdd_stall
        li      r6, 1
        bge     r6, r4, sdd_sc_ok        ; only configuration values 0 and 1 exist
        b       sdd_stall
sdd_sc_ok:
        sw      r4, [r0 + MYCONFIG]      ; USB 2.0 9.4.7: applied here, not deferred
                                         ; to the status stage -- unlike SET_ADDRESS,
                                         ; nothing about receiving that status stage
                                         ; depends on the configuration value.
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
        li      r1, RXBUF + 8
        sw      r1, [r0 + DATA_TGT]
        jal     tx_end
        b       main

; ==========================================================================
; hd: a handshake while CTLSTATE = ST_HANDSHAKE (the host's reply to our DATA)
; ==========================================================================
hd:     lw      r2, [r0 + CTLSTATE]
        li      r3, ST_HANDSHAKE
        bne     r2, r3, main            ; unexpected handshake: ignored
        sw      r0, [r0 + CTLSTATE]
        li      r2, PID_ACK
        bne     r1, r2, main
        lw      r1, [r0 + CNT_PKTOK]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_PKTOK]
        lw      r1, [r0 + SEQINDEX]
        addi    r1, r1, 1
        sw      r1, [r0 + SEQINDEX]
        lw      r2, [r0 + SEQCOUNT]
        blt     r1, r2, hd_more
        lw      r1, [r0 + OUTPH_PEND]
        sw      r1, [r0 + CTLPHASE]     ; 2: wait for the OUT status stage; 0: done
        lw      r1, [r0 + PENDACT]
        bz      r1, main
        lw      r1, [r0 + PENDVAL]
        sw      r1, [r0 + MYADDR]
        lw      r1, [r0 + PENDEXP]
        sw      r1, [r0 + EXP_TOK]
        lw      r1, [r0 + PENDEXP1]
        sw      r1, [r0 + EXP_TOK1]
        sw      r0, [r0 + PENDACT]
        b       main
hd_more:
        sw      r0, [r0 + SEQREADY]     ; SEQINDEX just advanced: the new
                                        ; index's pointer is unresolved
                                        ; again -- see td_in's note.
        b       main

; E - E(1-byte) for a DATA packet, indexed by its last-byte slot (DATA_TGT)
EOTAB:  .word EO_TOK, EO_D1, EO_D2, EO_D3, EO_D4, EO_D5, EO_D6, EO_D7, EO_SETUP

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

; GET_STATUS/GET_CONFIGURATION/GET_INTERFACE responses --
; generated the same way as every record above, by tools/tempo/
; usb_pktgen.py's build_packet_record (test/tempo_tb/tests/
; test_usb_model.py regenerates and round-trip-decodes all three).
PKT_STATUS0: .word 0x0031, 0x0661, 0x06A3, 0x06C5, 0x0002, 0x00004B80, 0xFFFE9F7E, 0x00000000, 0x00000000
PKT_CONFIG0: .word 0x0029, 0x0556, 0x0599, 0x05BA, 0x0002, 0x40004B80, 0xFFFFFF3F, 0x00000000, 0x00000000
PKT_CONFIG1: .word 0x0029, 0x0556, 0x0599, 0x05BA, 0x0002, 0x81014B80, 0xFFFFFEDF, 0x00000000, 0x00000000
PKT_IFACE0: .word 0x0029, 0x0556, 0x0599, 0x05BA, 0x0002, 0x40004B80, 0xFFFFFF3F, 0x00000000, 0x00000000
