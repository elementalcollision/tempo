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
; destuffing are done in software, one raw bit (SIN nbits=1) at a time, so a
; byte is complete and its CRC feed can start the instant its last bit is
; sampled -- see the CRC16 note below.
;
; HOST INTER-PACKET GAP (USB 2.0 7.1.18.1, the fix this file implements): a
; real host or hub may start its next packet as little as 2 bit times (~67
; cycles) after the SE0-to-J transition that ends the previous packet's
; EOP -- whoever sent it -- and a host's handshake after a device DATA
; packet may follow the device's own EOP by as little as 2 bit times too.
; Meeting that floor means the *next* packet's SYNC must be timestamped
; before this firmware does any validation of the packet just received, not
; after: the packet-capture watcher (WATCH D-, W_FALL -- a latched edge that
; is never lost while enabled, ISA.md 4.6) is armed as the very first thing
; on every exit path -- rx_end, right after the EOP sample, ~45 cycles
; before the host's own SE0-to-J; tx_end, ~9 cycles after our own SE0 lands
; on D-; and every keep-alive/reset/error path -- well before any CRC5/
; CRC16 check, address/endpoint compare, state-machine update or SETUP
; parse runs. `main` is inline (capture, then dispatch, each ending in `b
; main`, no call/return overhead); the only receive-side deadline left is
; reaching the next WAITE by e+76 (e = the latched J->K time), so the first
; SIN of the next capture is armed before t2 = e+83 (raw SYNC bit 2's
; sample, mid-bit phase 17 -- ISA.md 4.7: an SSTART/arm "takes effect from
; the cycle after"). Measured margins for every path in this file (RTL, not
; just the ISS) are in docs/spec/VERIFICATION.md section 4 and
; test_fw_usb_gap_matrix's own docstring; CNT_LATE (below) counts
; any capture armed too late to make that deadline and is 0 across the full
; acceptance matrix (test/system/test_fw_usb.py, test_fw_usb_gap_matrix).
;
; Because the watcher is armed before the next SYNC can legally start,
; there is no search for where SYNC ends: the first J-to-K the watcher
; latches after re-arming *is* the next SYNC, so its timestamp is exact
; even while this thread is still busy dispatching the previous packet.
; Right after popping raw SYNC bit 2, INP tells apart a real SYNC (K) from
; an LS keep-alive whose SE0 already ended (J, 7.1.7.6) or a longer SE0
; that needs a WAITP-timed check for a bus reset (7.1.7.5) versus noise.
;
; CRC unit (ISA.md 4.8): CRC5 on every received token's ADDR+ENDP field,
; CRC16 on every received DATA payload (SETUP data, the status-stage ZLP).
; A bad CRC5, a bad CRC16, or a bit-stuffing violation makes the packet
; silently ignored (no response), exactly as USB requires and as the
; negative tests in test/system/test_fw_usb.py check. CRC16 is fed live,
; one byte at a time as the NRZI/destuff loop completes each byte, and
; re-initialised right after the PID byte, so both the SETUP-data check
; (setup_data_dispatch's `sdd`) and the status-ZLP check share the same,
; standard CRC-16/USB residual (0x800D) -- one CRCRD, no separate feed pass
; and no second routine for the ZLP case. A received token is validated
; with a single 16-bit compare of its address+CRC5 bytes against EXP_TOK
; (this device's address folded together with the fixed CRC5 for EP0, kept
; up to date across SET_ADDRESS); CRC5 is only actually computed, from
; scratch, on a mismatch, purely to keep CNT_CRCERR counting genuine bad-
; CRC5 tokens rather than tokens addressed elsewhere.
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
; packet's own EOP anchor (RX_SM = calc_sm's `r2` before the margin is
; added) rather than a per-transaction-phase-adaptive budget, because with
; every response precomputed there is no phase-dependent build latency to
; adapt to.
;
; Enumeration script this firmware serves (test/system/test_fw_usb.py),
; PASSING end to end against the independent host model on real RTL
; (test_fw_usb_enumeration, test_fw_usb_negative, test_fw_usb_keepalive,
; test_fw_usb_gap_matrix; PRD S1):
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

; RX_PH: the mid-bit sample phase (cycles past an edge) the capture anchors
; to; RX_T2: the resulting timestamp of raw SYNC bit 2, where SSTART/the
; first SIN arm the receiver -- see this file's header note on the host
; inter-packet-gap fix for why the anchor is this early (t2, not a fully
; validated SYNC) and docs/spec/VERIFICATION.md section 4 (also
; test_fw_usb_gap_matrix's docstring) for the measured margins this
; leaves against both the +/-0.25% host bit-rate tolerance (7.1.11)
; and the WAITE-by-e+76 re-arm deadline.
.equ RX_PH,     17
.equ RX_T2,     RX_PH + (2*BITPER)/256      ; 83 cycles past e
.equ RX_RSTCHK, 160 - RX_T2                 ; reset confirmation at e+160 (3.2 us of SE0)
.equ IDLE_CYC,  267                         ; 8 bit times of J = bus idle

; turnaround: fixed margin (cycles) added to RX_SM (calc_sm's result before
; this margin -- the received packet's own EOP anchor: the scheduled time
; of its first SE0 sample) to get the SSTART anchor of our response.
;
; USB 2.0 7.1.18.1's turnaround window (2..6.5 bit times) is measured from
; the *host's* own EOP, i.e. from the SE0-to-J transition at the end of the
; packet the host just sent -- not from RX_SM, which is the *start* of that
; SE0. The gap between the two is fixed (SE0 holds for 2 bit times before
; the J bit: USB 2.0 7.1.13.2), so translated into this firmware's own
; RX_SM-relative terms the legal window is [2, 6.5] + 2 bit times = [4,
; 8.5] bit times from RX_SM. Measured turnaround across the full
; acceptance matrix (test/system/test_fw_usb.py, RTL): 3.60..4.50 bit
; times -- see docs/spec/VERIFICATION.md section 4 and
; test_fw_usb_gap_matrix's own docstring.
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

.equ W_DM_HIGH, W_EN | (W_HIGH << 5) | DM
.equ W_DM_LOW,  W_EN | (W_LOW << 5) | DM
.equ TXCFG,     S_TXEN | S_NRZI | S_DIFF | S_IDLE1 | (DM << S_OUTPIN)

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
.equ EXP_TOK,     0x0F28        ; byte1 | byte2<<8 of a token to MYADDR, EP0
.equ PKT_T0,      0x0F2C        ; t2 of the last capture
.equ DATA_TGT,    0x0F30        ; RXBUF end pointer for the next DATA packet
.equ PENDEXP,     0x0F34        ; EXP_TOK for PENDVAL (computed at SET_ADDRESS)
.equ RX_END,      0x0F38        ; RXBUF end pointer of the last packet
.equ RX_STUFF,    0x0F3C        ; its stuff bits * BITPER
.equ TXT0,        0x0F4C
.equ TXREC,       0x0F50
.equ CNT_LATE,    0x0F54        ; diagnostic: a capture armed after t2 (budget
                                ; overrun -- see this file's header note);
                                ; test_fw_usb_gap_matrix asserts this is 0.
.equ CNT_CRCERR,  0x0F80
.equ CNT_STUFFERR,0x0F84
.equ CNT_RESETS,  0x0F88
.equ CNT_PKTOK,   0x0F8C
.equ SEQREADY,    0x0F90        ; 0 = the current SEQINDEX's record pointer
                                ; has not been resolved yet (td_in must NAK
                                ; and resolve off the critical path -- see
                                ; td_in's NAK-then-retry note); 1 = SEQPTR
                                ; below is valid and td_in can respond with
                                ; real data straight away.
.equ SEQPTR,      0x0F94        ; record address resolved for the current
                                ; SEQINDEX, valid iff SEQREADY is set.
.equ RXBUF,       0x0FA0        ; 11 bytes, one per word: 0x0FA0..0x0FC8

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
        b       rxp_idle                ; arm once the bus has been idle (J) for 8 bits

; ==========================================================================
; main: capture one packet (watcher armed W_FALL on D-, SER_RX stopped on
; entry), re-arm for the next one the moment its EOP is confirmed, then
; dispatch on the PID type. Keep-alives, resets and malformed packets are
; consumed here and never reach a dispatcher. See this file's header note
; on the host inter-packet-gap fix for why re-arming (rx_end, tx_end and
; every error/keep-alive/reset exit) always happens before validation.
; ==========================================================================
main:
        waite   r1, r0                  ; e: latched first D- fall (SYNC J->K or SE0 start)
        addi    r2, r1, RX_T2           ; t2 = raw bit 2's sample point
        sstart  SER_RX, r2
        sin     r1, SER_RX, 1           ; raw bit 2 (first SIN arms)
        inp     r4                      ; D-/D+ now (~t2 + 3)
        andi    r4, r4, DIFF_MASK
        addi    r3, r4, -1
        bz      r3, rxp_keepalive       ; J: the fall was an SE0 already over (keep-alive)
        addi    r3, r4, -2
        bnz     r3, rxp_se0_long        ; SE0 (or SE1): reset candidate
        rdtime  r3                      ; K, as SYNC bit 2 must be; armed in time?
        sub     r3, r3, r2
        sltiu   r3, r3, 28              ; on time: popped at t2+1..2 (checked <= t2+16); late: >= t2+34
        bz      r3, rxp_late            ; armed after t2: the sample was bit 3 or later
        sin     r1, SER_RX, 1           ; raw bit 3: J = 1 for SYNC
        bz      r1, rxp_noise
        sw      r2, [r0 + PKT_T0]
        li      r7, 0x10F               ; CRC16 (refin), fed live; re-inited after the PID
        crccfg  r7
        li      r7, 0x8005
        crcpoly r7
        sin     r1, SER_RX, 1           ; raw bit 4 (K)
        li      r2, RXBUF + 4           ; first target: the PID byte
        li      r3, 5                   ; run countdown; SYNC's closing 1 counts (7.1.9)
        li      r4, 0x100               ; byte accumulator, sentinel at bit 8
        li      r5, 0                   ; stuff bits * BITPER
        li      r6, RXBUF
        sin     r1, SER_RX, 1           ; raw bit 5 (J)
        sin     r1, SER_RX, 1           ; raw bit 6 (K)
        sin     r1, SER_RX, 1           ; raw bit 7 (K): the closing '1' of SYNC
        bnz     r1, rxp_noise
; ---- NRZI decode + destuff, two states: rxL0 = previous raw level 0 (K),
; rxL1 = previous raw level 1 (J). NRZI 1 (hold) enters bit 15 of r4, NRZI 0
; (toggle) enters as 0; the sentinel reaching bit 0 marks a complete byte
; (bits 15..8, LSB first). r3 counts down consecutive 1s.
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
rxB0:   srli    r7, r4, 8
        sw      r7, [r6 + 0]
        crcfeed r7, 8
        addi    r6, r6, 4
        li      r4, 0x100
        bne     r6, r2, rxL0
        li      r1, RXBUF + 4
        beq     r6, r1, rxP0
        b       rx_end
rxB1:   srli    r7, r4, 8
        sw      r7, [r6 + 0]
        crcfeed r7, 8
        addi    r6, r6, 4
        li      r4, 0x100
        bne     r6, r2, rxL1
        li      r1, RXBUF + 4
        beq     r6, r1, rxP1
        b       rx_end
; six 1s: the next raw bit is a stuff bit (must toggle) and is dropped; the
; sixth 1 may itself complete a byte (store it first)
rxL0_six:
        bbc     r4, 0, rxS0
        srli    r7, r4, 8
        sw      r7, [r6 + 0]
        crcfeed r7, 8
        addi    r6, r6, 4
        li      r4, 0x100
        beq     r6, r2, rxS0_end
rxS0:   sin     r1, SER_RX, 1
        bz      r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        b       rxL1
rxS0_end:
        sin     r1, SER_RX, 1
        bz      r1, rxp_stufferr
        addi    r5, r5, BITPER
        b       rx_end
rxL1_six:
        bbc     r4, 0, rxS1
        srli    r7, r4, 8
        sw      r7, [r6 + 0]
        crcfeed r7, 8
        addi    r6, r6, 4
        li      r4, 0x100
        beq     r6, r2, rxS1_end
rxS1:   sin     r1, SER_RX, 1
        bnz     r1, rxp_stufferr
        li      r3, 6
        addi    r5, r5, BITPER
        b       rxL0
rxS1_end:
        sin     r1, SER_RX, 1
        bnz     r1, rxp_stufferr
        addi    r5, r5, BITPER
        b       rx_end
; PID complete (r7 = PID): the rest of the packet's length from its type
rxP0:   andi    r1, r7, 3
        ori     r7, r0, 0xFFFF
        crcinit r7
        addi    r1, r1, -1
        bz      r1, rxP0_tok
        addi    r1, r1, -2
        bnz     r1, rx_end              ; handshake/special: the PID is the packet
        lw      r2, [r0 + DATA_TGT]
        b       rxL0
rxP0_tok:
        li      r2, RXBUF + 12
        b       rxL0
rxP1:   andi    r1, r7, 3
        ori     r7, r0, 0xFFFF
        crcinit r7
        addi    r1, r1, -1
        bz      r1, rxP1_tok
        addi    r1, r1, -2
        bnz     r1, rx_end
        lw      r2, [r0 + DATA_TGT]
        b       rxL1
rxP1_tok:
        li      r2, RXBUF + 12
        b       rxL1
; ---- EOP: the next raw sample (S_m) must be the SE0's first
rx_end: sin     r1, SER_RX, 1           ; the sample at S_m
        inp     r7                      ; D-/D+ ~S_m + lag + 2 (the SE0 lasts >= S_m + 45)
        watch   DM, W_FALL              ; next packet: its SYNC J->K is latched from here on
        sstop   SER_RX
        andi    r7, r7, DIFF_MASK
        bnz     r7, rxp_frameerr
        sw      r6, [r0 + RX_END]
        sw      r5, [r0 + RX_STUFF]
        lui     r1, 1
        scfg    SER_RX, r1              ; rx_en back (SSTOP cleared it)
        lw      r1, [r0 + RXBUF]        ; PID
        andi    r2, r1, 3
        slli    r2, r2, 2
        lw      r2, [r2 + DISPTAB]
        jr      r2
DISPTAB: .word main/4, td/4, hd/4, dd/4  ; PID[1:0]: 00 special, 01 token, 10 handshake, 11 data

rxp_keepalive:                          ; SE0 over by e + 83 (<= 1.66 us): LS keep-alive (7.1.7.6)
        watch   DM, W_FALL              ; re-arm first: the next SYNC may follow 2 bit times on
        sstop   SER_RX
        rdtime  r3
        sub     r3, r3, r2
        sltiu   r3, r3, 28              ; on time: popped at t2+1..2 (checked <= t2+16); late: >= t2+34
        bz      r3, rxp_late
        lui     r1, 1
        scfg    SER_RX, r1
        b       main
rxp_se0_long:                           ; still SE0 at e + 83: a reset if still SE0 at e + 160
        sstop   SER_RX
        addi    r1, r2, RX_RSTCHK
        waitp   r3, r1, W_DM_HIGH       ; D- back high (SE0 over) before e + 160?
        bnto    rxp_se0_end             ; yes: 1.7..3.2 us of SE0, neither: re-arm at once
        inp     r1
        andi    r1, r1, DIFF_MASK
        bz      r1, rxp_bus_reset       ; SE0 for 3.2 us (> 2.5 us, 7.1.7.5): bus reset
        b       rxp_noise
rxp_se0_end:
        watch   DM, W_FALL
        lui     r1, 1
        scfg    SER_RX, r1
        b       main
rxp_bus_reset:                          ; SE0 >= 3.2 us: bus reset, counted once
        lw      r1, [r0 + CNT_RESETS]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_RESETS]
        jal     dev_reset_state
        watch   DM, W_HIGH              ; wait out the SE0 (level: fires at once if over)
        waite   r1, r0
        watch   DM, W_FALL
        lui     r1, 1
        scfg    SER_RX, r1
        b       main
rxp_late:
        lw      r1, [r0 + CNT_LATE]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_LATE]
        b       rxp_noise
rxp_stufferr:
        lw      r1, [r0 + CNT_STUFFERR]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_STUFFERR]
rxp_frameerr:
        sw      r0, [r0 + CTLSTATE]
rxp_noise:
        sstop   SER_RX
; wait for >= 8 bit times of J (bus idle) before re-arming; a D- low that
; lasts 160 cycles is checked for SE0 (reset)
rxp_idle:
        lui     r1, 1
        scfg    SER_RX, r1
        rdtime  r1
        addi    r1, r1, 160
        waitp   r2, r1, W_DM_HIGH
        bto     rxp_idle_low
        rdtime  r1
        addi    r1, r1, IDLE_CYC
        waitp   r2, r1, W_DM_LOW
        bnto    rxp_idle
        watch   DM, W_FALL
        b       main
rxp_idle_low:                           ; D- low for 160 cycles: SE0 now and 100 cycles on = reset
        inp     r1
        andi    r1, r1, DIFF_MASK
        bnz     r1, rxp_idle
        rdtime  r1
        addi    r1, r1, 100
        int     r1, r1
        andi    r1, r1, DIFF_MASK
        bnz     r1, rxp_idle
        b       rxp_bus_reset

; bus reset / power-on device state (USB 2.0 7.1.7.5). Leaf.
dev_reset_state:
        sw      r0, [r0 + MYADDR]
        sw      r0, [r0 + CTLSTATE]
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + SEQSTALL]
        sw      r0, [r0 + SEQREADY]
        sw      r0, [r0 + PENDACT]
        li      r1, 0x1000              ; token bytes for address 0, EP0 (CRC5 = 02h)
        sw      r1, [r0 + EXP_TOK]
        li      r1, RXBUF + 12
        sw      r1, [r0 + DATA_TGT]
        jr      r7

; r2 = RX_SM + TURNAROUND: the response's SSTART anchor. RX_SM = t2 +
; floor(((6 + 8n) + stuff) * BITPER / 256), the S_m sample time. Leaf.
calc_sm:
        lw      r3, [r0 + RX_END]
        lw      r3, [r3 + (SMTAB - RXBUF - 4)]
        lw      r4, [r0 + RX_STUFF]
        add     r3, r3, r4
        srli    r3, r3, 8
        lw      r2, [r0 + PKT_T0]
        add     r2, r2, r3
        addi    r2, r2, TURNAROUND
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
        li      r2, PID_IN
        beq     r1, r2, td_in
        li      r2, PID_SETUP
        beq     r1, r2, td_setup
        li      r2, PID_OUT
        bne     r1, r2, td_tokstate
        lw      r1, [r0 + CTLPHASE]     ; OUT: status stage of a control read
        li      r2, 2
        bne     r1, r2, td_tokstate
        li      r1, RXBUF + 12
        sw      r1, [r0 + DATA_TGT]
        li      r1, ST_STATUS_DATA
        sw      r1, [r0 + CTLSTATE]
        b       main
td_setup:
        li      r1, RXBUF + 44
        sw      r1, [r0 + DATA_TGT]
        li      r1, ST_SETUP_DATA
        sw      r1, [r0 + CTLSTATE]
        b       main
td_in:
        lw      r1, [r0 + CTLPHASE]
        li      r2, 1
        bne     r1, r2, td_tokstate
        lw      r1, [r0 + SEQSTALL]
        bnz     r1, td_in_stall
        lw      r1, [r0 + SEQINDEX]
        lw      r2, [r0 + SEQCOUNT]
        bge     r1, r2, td_tokstate
        lw      r2, [r0 + SEQREADY]
        bnz     r2, td_in_ready
        jal     calc_sm                 ; first attempt at this SEQINDEX: NAK, resolve after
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
        jal     calc_sm
        lw      r1, [r0 + SEQPTR]
        jal     tx_begin
        li      r1, ST_HANDSHAKE
        sw      r1, [r0 + CTLSTATE]
        jal     tx_end
        b       main
td_in_stall:
        jal     calc_sm
        li      r1, PKT_STALL
        jal     tx_begin
        sw      r0, [r0 + CTLPHASE]
        jal     tx_end
        b       td_tokstate
td_notours:                             ; not a token to us: count it only if its CRC5 is bad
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
        b       main

; ==========================================================================
; dd: a DATA packet; RXBUF = {PID, payload, crc16}; the CRC unit holds the
; residual of everything after the PID (re-inited right after the PID byte
; -- see this file's header CRC note)
; ==========================================================================
dd:     lw      r2, [r0 + CTLSTATE]
        li      r3, ST_SETUP_DATA
        beq     r2, r3, sdd
        li      r3, ST_STATUS_DATA
        bne     r2, r3, main            ; unexpected DATA: ignored
        li      r2, PID_DATA1           ; status stage (OUT, DATA1 ZLP)
        bne     r1, r2, dd_ignore
        crcrd   r3
        xori    r3, r3, 0x800D
        bnz     r3, dd_crcerr
        jal     calc_sm
        li      r1, PKT_ACK
        jal     tx_begin
        sw      r0, [r0 + CTLPHASE]
        sw      r0, [r0 + CTLSTATE]
        jal     tx_end
        b       main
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
        jal     calc_sm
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
        sw      r0, [r0 + PENDACT]
        b       main
hd_more:
        sw      r0, [r0 + SEQREADY]     ; SEQINDEX just advanced: the new
                                        ; index's pointer is unresolved
                                        ; again -- see td_in's note.
        b       main

; (6 + 8n) * BITPER, n = 1..11: raw bits from raw bit 2 to the EOP's first SE0
; sample for an n-byte packet, 24.8 fixed point (plus BITPER per stuff bit)
SMTAB:  .word (6+8*1)*BITPER, (6+8*2)*BITPER, (6+8*3)*BITPER, (6+8*4)*BITPER
        .word (6+8*5)*BITPER, (6+8*6)*BITPER, (6+8*7)*BITPER, (6+8*8)*BITPER
        .word (6+8*9)*BITPER, (6+8*10)*BITPER, (6+8*11)*BITPER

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
