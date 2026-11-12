; eth10_rx.s -- 10BASE-T (IEEE 802.3 clause 14) link-integrity receiver,
; thread 0. Detects the partner's Normal Link Pulses (NLP, 14.2.1.1) on RXP
; = pin 19 (ui_in[3], an external comparator's digital output -- ISA.md 1.4)
; and implements a simplified version of the Figure 14-6 link-integrity
; state machine (14.2.1.7):
;   - lc_max consecutive pulses, each spaced within [link_test_min,
;     link_test_max] cycles of the previous one, bring the link up.
;   - A pulse spaced outside that window restarts the count at 1 (this
;     pulse becomes the new "pulse 1" of a fresh run).
;   - link_loss cycles with no pulse at all: the link goes down (if it was
;     up) and any in-progress count is abandoned, since there is no reason
;     to keep counting towards link-up once pulses have stopped arriving.
; All four are host-writable parameters (memory, not host CSRs), so a test
; can shrink them from the real millisecond-scale IEEE values.
;
; Thread 0 implements link integrity only. The other half of clause 14
; PMA/PLS receive -- Manchester *frame* receive -- is thread 1, below
; (rx_start, .org RXF_BASE): an on-chip demo that anchors SER1 in Manchester
; RX mode from a WAITE on the preamble's own first edge, reads the frame
; byte by byte through the SFD to the end of carrier, TRACKS THE
; TRANSMITTER'S CLOCK (a decision-directed edge-timing loop trimming SER1's
; SPER, so frames of up to 1518 bytes survive an independent oscillator
; within several hundred ppm (modelled; ISS runs at +/-200 ppm on
; 64-1518-byte frames and -600/+500 ppm on the 72-byte frame pass), and
; checks the FCS with the CRC unit,
; entirely independent of thread 0. Thread 1's own header below covers the
; algorithm, its arithmetic and its margins (see also PROGRAMMING.md's
; serializer section for the general SER1/CRC primitives thread 1 uses).
;
; Host protocol (thread 0, link integrity):
;   Before `run`, write the parameter block (WRITE_MEM), then `run` thread 0.
;   C2H (PUSHNB, so it never blocks pulse timing):
;     0x4C000001 -- link came up
;     0x4C000000 -- link went down
;   S_LINK (memory, host-readable via READ_MEM) mirrors the current state;
;   S_LC is the in-progress consecutive-pulse count (debug).
;
; Memory map (byte addresses, thread 0):
;   0x000 j start
;   0x004 P_LTMIN   link_test_min, cycles (IEEE: 2-7 ms; default here 250000 = 5 ms)
;   0x008 P_LTMAX   link_test_max, cycles (IEEE: 25-150 ms; default here 2500000 = 50 ms)
;   0x00C P_LCMAX   consecutive good pulses required (IEEE Figure 14-6: 2-10; default 4)
;   0x010 P_LLOSS   link_loss, cycles of silence that drops the link (IEEE: 50-150 ms;
;                   default here 5000000 = 100 ms)
;   0x014 S_LINK    0/1, current link state
;   0x018 S_LC      current consecutive-good-pulse count (debug)
;   0x01C S_TPREV   TIME of the last accepted pulse (debug)
;   0x020 code
;
; Thread 1 (frame receive) has its own header, protocol and memory map just
; above `rx_start` below (.org RXF_BASE = word 0x120); the host sets PC1 =
; RXF_BASE and `run`s thread 1 independently of (or alongside) thread 0.
.include "fw/lib/tempo.inc"

.equ W_RXP_RISE, W_EN | (W_RISE << 5) | PIN_UI3

        j       start
.org 1
P_LTMIN:    .word 250000        ; link_test_min: 5 ms
.org 2
P_LTMAX:    .word 2500000       ; link_test_max: 50 ms
.org 3
P_LCMAX:    .word 4             ; consecutive good pulses required
.org 4
P_LLOSS:    .word 5000000       ; link_loss: 100 ms
.org 5
S_LINK:     .word 0
.org 6
S_LC:       .word 0
.org 7
S_TPREV:    .word 0
.org 8
start:
        watch   W_RXP_RISE             ; rising-edge watcher on RXP, enabled; edges are latched
        sw      r0, [r0 + S_LINK]
        sw      r0, [r0 + S_LC]
        li      r6, 0                  ; have_prev: 0 until the first pulse of a run is seen

; ---- wait for the next rising edge, with a link_loss timeout once we have
; a previous pulse to measure silence from ----
main:
        bnz     r6, wait_timed
        waite   r1, r0                 ; no previous pulse: wait indefinitely
        b       got_pulse
wait_timed:
        lw      r2, [r0 + P_LLOSS]
        add     r3, r5, r2             ; deadline = last pulse time + link_loss
        waite   r1, r3
        bto     silence
got_pulse:
        sw      r1, [r0 + S_TPREV]
        bz      r6, run_first          ; no previous pulse in this run: this one starts it
        sub     r4, r1, r5             ; r4 = gap since the previous accepted pulse
        lw      r2, [r0 + P_LTMIN]
        blt     r4, r2, run_first      ; too close: restart the run at this pulse
        lw      r2, [r0 + P_LTMAX]
        blt     r2, r4, run_first      ; too far apart: restart the run at this pulse
        lw      r2, [r0 + S_LC]
        addi    r2, r2, 1
        sw      r2, [r0 + S_LC]
        b       have_count
run_first:
        li      r2, 1
        sw      r2, [r0 + S_LC]
have_count:
        mov     r5, r1                 ; last accepted pulse time := this one
        li      r6, 1
        lw      r2, [r0 + S_LINK]
        bnz     r2, main               ; already up: nothing more to do
        lw      r3, [r0 + P_LCMAX]
        lw      r2, [r0 + S_LC]
        blt     r2, r3, main           ; not enough consecutive good pulses yet
        li      r2, 1
        sw      r2, [r0 + S_LINK]
        li      r4, 0x4C000001
        pushnb  r4
        b       main
silence:
        lw      r2, [r0 + S_LINK]
        beq     r2, r0, reset_count    ; already down: just abandon any in-progress count
        sw      r0, [r0 + S_LINK]
        li      r4, 0x4C000000
        pushnb  r4
reset_count:
        li      r6, 0
        sw      r0, [r0 + S_LC]
        b       main

; ===========================================================================
; Thread 1 (PC1 = RXF_BASE): Manchester frame receive with clock recovery.
;
; Demonstrates the other half of clause 14 PMA/PLS receive (PRD S2): anchors
; SER1 (S_MANCH, rx_en, nominal 5.0 cycles/bit -- ISA.md 4.7 needs >= 4.0 for
; Manchester) from a WAITE on the preamble's own first edge, reads the frame
; byte by byte through the SFD to the end of carrier, follows the
; transmitter's clock while it does so, and checks the FCS with the CRC unit
; -- entirely independent of thread 0's link-integrity state machine above:
; a separate pin (RXD, ui_in[4]), a separate serializer unit (SER1) and
; thread 1's own watcher (thread 0's watcher stays armed on RXP).
;
; Why clock recovery: the transmitter runs on its own oscillator. 10 Mb/s is
; specified to +/-0.01 % per station (+/-100 ppm, i.e. +/-200 ppm between
; two stations; recalled from IEEE 802.3 clause 14, subclause unverified).
; At 200 ppm the bit cells slide 0.001 cycle per bit against SER1's grid, and
; the decode window for a sub-cycle-random edge (below) is only 2.5 cycles
; wide, so an anchor-once receiver holds a 72-byte frame only to about
; -190/+370 ppm and a 1518-byte frame only to about -9/+16 ppm (modelled,
; pure-Python cycle model; the ISS runs at +/-200 ppm on 64-1518-byte frames
; and -600/+500 ppm on the 72-byte frame pass).
;
; ---- Anchor (unchanged) ----------------------------------------------------
; WAITE's r1 is the cycle of the preamble's first rising edge (bit 0's
; mid-transition: 802.3 Manchester sends a 1 as low->high, ISA.md 4.7, the
; line idles low and the watcher is armed before the frame). RX_ANCHOR_OFFSET
; = 38 = 3 (the boundary after a mid-bit edge on a 2/3-split source) + 35
; (7 more bits) puts SSTART's t0 on bit 8's boundary: byte-aligned, one
; preamble byte past the edge. For an edge at a random sub-cycle phase the
; grid starts with the mid-bit edge 1..2 cycles after each cell boundary.
; RX_SCAN_MAX = 12 bounds the scan (6 preamble bytes + the SFD are needed).
; SSTOP clears rx_en, so SCFG is reissued before every SSTART.
;
; ---- Decode window -----------------------------------------------------------
; SER1 commits the PINS level at T+3 of each cell (T = the cell's integer
; boundary; q3 = floor(3*period/4) = 3 for SPER 0x4FF..0x501, tempo_ser.v).
; With x the bit's true cell start the sample is right iff the mid-bit edge
; (x+2.5) has shown by T+3 and the next boundary edge (x+5) has not:
; eps = T - x in [-0.5, 2.0). SER1's grid is T = floor(A/256), A the 24.8
; accumulator, so a SPER trim moves the integer boundaries only in whole-
; cycle steps when the fraction wraps. The loop below therefore regulates
; the REAL-valued phase eps_r = A/256 - x, which must lie in [0.5, 2.0) to
; decode whatever the fraction holds: centre 1.25, half-width 0.75.
;
; ---- Phase detector (every byte; used once per 4 bytes) ----------------------
; The WAITE in every iteration is the 3rd slot counting from the SIN pop P
; (SIN, ADDI, WAITE), so it executes at P+4: it consumes the watcher's
; pending stamp and re-arms it (an enabled watcher keeps latching; ISA.md
; 4.6). P = (last q3 of the byte) + 1..2, so the next stamp (consumed by the
; next iteration, which pops that byte) is the FIRST rising edge at or after
; 4..5 cycles into the next byte (3..6 when a 24.8 carry made the byte's last
; cell 4 or 6 cycles). The WAITE's operand r6 = Tc (the nominal grid time of
; the next byte) is at or before TIME unless the tracker has slewed the grid
; early by more than ~3 cycles; either way a pending stamp returns at once
; (events win over timeouts), so inside a frame the WAITE never stalls.
; Every Manchester byte holds a rising edge after its 4th cycle, so TO=1
; (no stamp) means the byte held no rising edge at all: end of carrier.
;
; Which edge was caught follows from the byte's own bits b0..b2
; (decision-directed): rising edges are mid-bit edges of 1s (half-bit index
; n = 2k+1) and boundary edges between two 0s (n = 2k). With the arm point at
; 4..5 cycles the candidates are n = 2 (b0=b1=0), 3 (b1=1), 4 (b1=b2=0) and
; 5 (b1=0, b2=1); n = 2 vs 4/5 is told apart by the stamp being earlier than
; 6.75 cycles after the byte start (the sign of Y below): inside the decode
; window n=2 stamps fall 3..5.5 cycles after it and n=4/5 stamps 8..13, so
; the split is right for any eps_r in (-0.75, 3.25), centred on the setpoint.
; Residual: with b0=1 and a 3-cycle arm point (the PREVIOUS byte ended in a
; 6-cycle cell and its SIN popped 1 cycle after completion) the n=1 edge can
; be caught and read as n=2 or n=3: one wrong 0.125-cycle decision, bounded,
; and already inside the modelled results.
; Let T_real be the REAL start of the byte that holds the stamp: its nominal
; start (Tc - 40, since r6 = Tc has already advanced to the byte after it,
; 40 cycles per byte) plus Ff/32, Ff being the trim applied so far in 1/32
; cycle -- one byte at one SPER LSB is exactly 1/32 cycle. The caught edge
; bounds the phase: eps_r in [e0, e0+1), e0 = 2.5 n - (stamp - T_real).
; In 1/32-cycle units, firmware arithmetic (1280 = 32 * 40, one byte):
;   A byte:  Y = 32 (stamp - Tc) - (Ff - RX_FF_BIAS)
;              = 32 (stamp - T_real) - 1280 + RX_FF_BIAS
;              = 32 (stamp - T_real) - 216         (Y < 0: stamp - T_real < 6.75)
;   B byte:  d = (Y + K_n) >> 3,  K_n = 244 - 80 n  (= 24 - 32 e0 + 4)
; d > 0: e0 below 0.625 (grid early: lengthen); d < 0: e0 above 0.875 (grid
; late: shorten); d = 0: hold. The setpoint e0 = 0.75 centres eps_r at 1.25.
;
; ---- Loop ------------------------------------------------------------------
; Memoryless bang-bang, one decision per group of 4 bytes (byte A measured,
; B identifies and computes d, C decides and writes SPER, D closes the
; group): SPER = 0x501 / 0x500 / 0x4FF, +/-1 LSB = +/-1/256 cycle per bit =
; +/-781 ppm of authority, 0.125 cycle per decision. "A period change moves
; only later cells" (ISA.md 4.7: q-offsets are latched when a cell starts),
; so no bit is lost or duplicated (a mid-stream SSTART, by contrast, would
; rewrite the cell's q3 equality-compare target). r2 = the trim in force;
; every byte Ff += r2. The SPER write lands in cell 5 (phase 1) or cell 4
; (phase 2) of byte D, so the model leads the hardware by at most 6 cells x
; 1/256 = 0.023 cycle, bounded, never cumulative. Each frame starts from
; SPER 0x500 (rx_wait_frame), since SSTOP does not reset the period.
; Modelled (pure-Python cycle model of tempo_ser.v/tempo_tio.v and this
; code; the ISS suite test/tempo_tb/tests/test_eth10_rx_iss.py confirms only
; +/-200 ppm on 64..1518-byte frames and -600/+500 ppm on the 72-byte frame;
; the range and margin below are the model's, not measured on RTL):
; tracks -780/+605 ppm on 64..1518-byte frames, sampling margin >= 0.36
; cycle at +/-200 ppm (0.50 at 0 ppm; 1.25 is the most any sample can have,
; half the 2.5-cycle gap between mid-bit and boundary edge). At 0 ppm the
; two edge classes straddle the hold band, so SPER toggles in about half the
; groups with zero net slew: a bounded limit cycle, not drift.
;
; ---- End of frame, FCS, length ---------------------------------------------
; End of frame = loss of carrier: the first byte whose WAITE returns TO=1.
; That (idle) byte is dropped before the CRC. The CRC lags 4 bytes: r7
; (hist) holds the last 4 bytes, oldest in bits 7:0, and each iteration
; feeds hist[7:0] before shifting the new byte in, so at end of carrier the
; CRC has seen all but the last 4 bytes and r7 is the little-endian on-wire
; FCS. CRCINIT RXF_CRC32_INIT_LAG = 0x46AF6449 is the state from which the
; first 4 (virtual, all-zero) feeds reach 0xFFFFFFFF, so S_RXFCS is
; zlib.crc32(frame minus its last 4 bytes) exactly as before. Accepted
; lengths: 64..1518 bytes after the SFD, FCS included; shorter (a runt),
; longer (1519..1523 bytes by the length gate, 1524 and up by the
; RX_MAX_GROUPS cap) or a mismatching FCS is EVT_FRAME_BAD. A failure before
; end of carrier (framing error, runt under 60 bytes, cap) waits for
; RX_QUIET cycles without a rising edge before re-arming, so the rest of a
; broken frame is not taken for a new one.
;
; ---- Cycle budget (pop deadline) ---------------------------------------------
; One completed word waits in SER1's result register; a word that completes
; while it is still full is dropped (rx_overrun), even if a SIN pops in that
; very cycle (ISA.md 4.7). Bytes are 39..41 cycles (8 cells of 4..6), every
; path from one SIN to the next is <= 17 slots = 34 cycles (scan 6, SFD 12,
; phase 1: A 14, B 14/16/17, C 16/17, D 14/15; phase 2: A 12, B 12/14/15,
; C 14/15, D 10), so every SIN reaches the receiver before its word
; completes and pops it 1..2 cycles after completion: 37 cycles (18 slots)
; of margin to the drop on every byte, and the arm point stays grid-tied.
; S_RXSSTAT keeps SER1's status from the end of every frame that reached end
; of carrier; its rx_overrun bit (1) must be 0. Its manch_viol bit (6) is a
; diagnostic only: it sets legitimately whenever eps >= 1.5.
;
; The wire source for RXD in test/system/test_fw_eth.py and
; test/tempo_tb/tests/test_eth10_rx_iss.py is the independent peer model's
; Manchester transmitter (test/tempo_tb/models/eth10.py), with an
; independent-clock mode (ppm offset, sub-cycle phase), not a TD+ loopback.
;
; Registers: r1 stamp -> Y -> d / temp   r2 trim in force (-1/0/+1)
;   r3 byte from SIN (shifted into hist at the end of each iteration)
;   r4 Ff - RX_FF_BIAS (Ff, 1/32 cycle)   r5 RXBUF pointer / group countdown
;   r6 Tc, nominal grid time of the NEXT byte   r7 hist (last 4 bytes)
;
; Host protocol (unchanged):
;   `run` thread 1 (PC1 = RXF_BASE) any time before, after, or alongside
;   thread 0 (they share no state and touch different pins/units).
;   C2H (PUSHNB, so a full FIFO never stalls the receive loop):
;     0x52000001 -- a frame was received and its FCS matched: RXBUF/S_RXFCS/
;                   S_RXFCSRX/S_RXLEN describe it
;     0x52000000 -- rejected: FCS mismatch, a 60..63-byte runt or a
;                   1519..1523-byte frame (RXBUF/S_RXFCS/S_RXFCSRX/S_RXLEN
;                   valid, for diagnosis), or a runt under 60 bytes, a frame
;                   at the 1524-byte cap, or a framing error before the SFD
;                   (those words, and RXBUF, are stale)
;   S_RXFRAMES (host-readable) counts every attempt, accepted or not.
;
; Memory map (byte addresses):
;   0x400 S_RXFRAMES  frames attempted so far, good or bad (debug)
;   0x404 S_RXFCS     last frame's FCS as computed here (CRC-32 of all but its last 4 bytes)
;   0x408 S_RXFCSRX   last frame's FCS as it arrived on the wire
;   0x40C S_RXOK      1 if the last frame's FCS matched, 0 otherwise
;   0x410-0x44B RXBUF the first 60 bytes after the SFD (dst..payload) of the last frame
;                     (partly stale after a runt or a framing error)
;   0x450 S_RXLEN     last frame's length after the SFD, FCS included (new)
;   0x454 S_RXSLEW    net slew the tracker applied, 1/32 cycle, signed; about
;                     1.28e-3 * S_RXLEN * ppm for a transmitter that is ppm slow
;                     (negative ppm: fast) (new, debug)
;   0x458 S_RXSSTAT   SER1 SSTAT at the end of the last frame that reached end of
;                     carrier (new, debug): bit 1 rx_overrun must be 0
;   0x480 code (RXF_BASE = word 0x120)
.equ RXD_PIN,          PIN_UI4                       ; ui_in[4]: frame data in (SER1)
.equ CFG_RXF,          S_MANCH | S_RXEN | (RXD_PIN << S_INPIN)
.equ SPER_10M_RXF,     0x500                         ; 5.0 cycles/bit, matches eth10_tx.s
.equ W_RXD_RISE,       W_EN | (W_RISE << 5) | RXD_PIN
.equ RX_ANCHOR_OFFSET, 38                            ; first-edge stamp -> bit 8's boundary
.equ RX_SCAN_MAX,      12                            ; preamble bytes scanned before giving up
.equ RXF_CRC32_CFG,    0x11F
.equ RXF_CRC32_POLY,   0x04C11DB7
.equ RXF_CRC32_INIT_LAG, 0x46AF6449                  ; X: 4 zero bytes fed from X give 0xFFFFFFFF
.equ RX_PFX_END,       0x44C                         ; RXBUF + 60
.equ RX_MAX_GROUPS,    366                           ; tail groups of 4 bytes: 60 + 4*366 = 1524 >= 1518 + 1
.equ RX_MIN_LEN,       64                            ; 802.3 minimum frame, dst..FCS
.equ RX_MAX_LEN1,      1519                          ; 1518 + 1: longest legal frame is 1518
.equ RX_QUIET,         24                            ; cycles without a rising edge = carrier gone (max gap inside a frame: 10)
.equ RX_FF_BIAS,       1064                          ; r4 = Ff - RX_FF_BIAS; Y<0 <=> stamp < 6.75 cycles after the byte start
.equ RX_HOLD_SHIFT,    3                             ; hold band = 2^3 = 8 units of 1/32 cycle
; K_n = 24 + (1280 - RX_FF_BIAS) - 80 n + 2^(RX_HOLD_SHIFT-1) = 244 - 80 n: d = srai(32 u' - Ff' + K_n, RX_HOLD_SHIFT)
.equ RX_K2,            84
.equ RX_K3,            4
.equ RX_K4,            -76
.equ RX_K5,            -156
.equ EVT_FRAME_OK,     0x52000001
.equ EVT_FRAME_BAD,    0x52000000

.org 0x100
S_RXFRAMES: .word 0
S_RXFCS:    .word 0
S_RXFCSRX:  .word 0
S_RXOK:     .word 0
RXBUF:      .word 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0      ; 15 words = 60 bytes
.org 0x114
S_RXLEN:    .word 0
S_RXSLEW:   .word 0
S_RXSSTAT:  .word 0

.equ RXF_BASE, 0x120
.org RXF_BASE
rx_start:
        li      r1, RXF_CRC32_CFG
        crccfg  r1
        li      r1, RXF_CRC32_POLY
        crcpoly r1

rx_wait_frame:
        li      r1, SPER_10M_RXF
        sper    1, r1                  ; the tracker leaves SPER trimmed: nominal period every frame
        watch   W_RXD_RISE            ; arm: the next rising edge is a "1" bit's mid-transition
        waite   r1, r0                 ; r1 = that edge's cycle (blocks indefinitely)
        addi    r6, r1, RX_ANCHOR_OFFSET ; r6 = t0 = start of the first popped byte (also the model Tc)
        li      r1, CFG_RXF
        scfg    1, r1                  ; SSTOP cleared rx_en last time -- reassert it every frame
        sstart  1, r6                  ; anchor: byte-aligned, 1 preamble byte past the edge
        li      r4, -RX_FF_BIAS        ; Ff := 0 (SPER is 0x500 and frac_q = 0 at SSTART)
        li      r2, 0                  ; no trim in force
        li      r5, RX_SCAN_MAX
                                       ; (SIN arms by t0+2: SSTART is >= 26 cycles before t0)

; ---- preamble / SFD scan: one WAITE per byte keeps the watcher arm point on
; the same slot as in the body (3rd slot, P+4 -> arm point 4-5 cycles after
; the next byte's grid start).  W = 6 (0x55); the SFD path is 7 slots here
; plus 5 in rx_sfd_found = 12.
rx_scan:
        sin     r3, 1, 8               ; P: pop (stalls until the byte is complete)
        addi    r6, r6, 40             ; Tc := start of the next byte
        waite   r0, r6                 ; P+4: consume the stamp, re-arm; r6 = Tc <= TIME here (no trim yet): a poll
        li      r1, 0x55
        beq     r3, r1, rx_scan_next   ; still preamble
        li      r1, 0xD5
        beq     r3, r1, rx_sfd_found
        b       rx_bad_frame           ; neither: a framing error before the SFD
rx_scan_next:
        djnz    r5, rx_scan
        b       rx_bad_frame           ; too many preamble bytes: give up

; W = 12: sin addi waite li beq li beq | li(2) crcinit li li
rx_sfd_found:
        li      r1, RXF_CRC32_INIT_LAG
        crcinit r1
        li      r5, RXBUF
        li      r7, 0                  ; hist := 0 (the four "virtual" zero bytes)

; ===========================================================================
; Phase 1: bytes 0..59 (15 groups of 4): store to RXBUF, track, CRC lagged.
; A = stamp -> Y, B = n and d, C = trim decision + SPER write, D = loop ctl.
; Common part of an iteration (9 slots): sin addi waite bto | crcfeed srli |
; sb(2) | add r4,r4,r2 ; the byte is then shifted into hist (2 slots).
; ===========================================================================
p1_a:                                  ; W = 14
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r1, r6                 ; r1 = stamp of the first rising edge of this byte at/after the arm point
        bto     rx_bad_frame           ; no edge at all in a byte before the 60th: carrier lost -> runt (< 60 bytes)
        crcfeed r7, 8                  ; lag-4: feed the oldest of the last four bytes
        srli    r7, r7, 8
        sb      r3, [r5 + 0]
        sub     r1, r1, r6             ; u' = stamp - Tc
        slli    r1, r1, 5
        sub     r1, r1, r4             ; Y = 32 u' - Ff'  (= 32 (stamp - T_real) - 1280 + RX_FF_BIAS = 32 (stamp - T_real) - 216)
        add     r4, r4, r2             ; model: this byte's cells ran at the trim in force
        slli    r3, r3, 24
        or      r7, r7, r3             ; hist := {byte, hist[31:8]}

p1_b:                                  ; W <= 17 (b1=0, Y>=0, b2=1)
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     rx_bad_frame
        crcfeed r7, 8
        srli    r7, r7, 8              ; byte A is now r7[23:16]
        sb      r3, [r5 + 1]
        add     r4, r4, r2
        bbs     r7, 17, p1_b_n3        ; A.b1 = 1: the captured edge is n = 3 (mid of bit 1)
        bbs     r1, 31, p1_b_n2        ; b1 = 0 and Y < 0 (stamp < 6.75 cycles): n = 2 (boundary into bit 1)
        bbc     r7, 18, p1_b_n4        ; A.b2 = 0: n = 4 (boundary into bit 2), else n = 5 (mid of bit 2)
        addi    r1, r1, RX_K5
        b       p1_b_join
p1_b_n4:
        addi    r1, r1, RX_K4
        b       p1_b_join
p1_b_n2:
        addi    r1, r1, RX_K2
        b       p1_b_join
p1_b_n3:
        addi    r1, r1, RX_K3
p1_b_join:
        srai    r1, r1, RX_HOLD_SHIFT  ; d > 0: e0 below the band (grid early); d < 0: above (grid late)
        slli    r3, r3, 24
        or      r7, r7, r3

p1_c:                                  ; W <= 17
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     rx_bad_frame
        crcfeed r7, 8
        srli    r7, r7, 8
        sb      r3, [r5 + 2]
        add     r4, r4, r2
        blt     r1, r0, p1_c_fast      ; d < 0: grid late -> shorten
        bz      r1, p1_c_hold
        li      r2, 1                  ; d > 0: grid early -> lengthen
        b       p1_c_wr
p1_c_fast:
        li      r2, -1
        b       p1_c_wr
p1_c_hold:
        li      r2, 0
p1_c_wr:
        addi    r1, r2, SPER_10M_RXF   ; 0x4FF / 0x500 / 0x501
        sper    1, r1
        slli    r3, r3, 24
        or      r7, r7, r3

p1_d:                                  ; W = 14 (+1 on the last group)
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     rx_bad_frame
        crcfeed r7, 8
        srli    r7, r7, 8
        sb      r3, [r5 + 3]
        add     r4, r4, r2
        slli    r3, r3, 24
        or      r7, r7, r3
        addi    r5, r5, 4
        slti    r1, r5, RX_PFX_END
        bnz     r1, p1_a
        li      r5, RX_MAX_GROUPS      ; phase 2: r5 = tail-group countdown

; ===========================================================================
; Phase 2: bytes 60.. : no store; end of frame = first byte without a rising
; edge.  The four bto sites are the end-of-carrier exits (k = group position).
; ===========================================================================
p2_a:                                  ; W = 12
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r1, r6
        bto     p2_eof0
        crcfeed r7, 8
        srli    r7, r7, 8
        sub     r1, r1, r6
        slli    r1, r1, 5
        sub     r1, r1, r4
        add     r4, r4, r2
        slli    r3, r3, 24
        or      r7, r7, r3

p2_b:                                  ; W <= 15
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     p2_eof1
        crcfeed r7, 8
        srli    r7, r7, 8
        add     r4, r4, r2
        bbs     r7, 17, p2_b_n3
        bbs     r1, 31, p2_b_n2
        bbc     r7, 18, p2_b_n4
        addi    r1, r1, RX_K5
        b       p2_b_join
p2_b_n4:
        addi    r1, r1, RX_K4
        b       p2_b_join
p2_b_n2:
        addi    r1, r1, RX_K2
        b       p2_b_join
p2_b_n3:
        addi    r1, r1, RX_K3
p2_b_join:
        srai    r1, r1, RX_HOLD_SHIFT
        slli    r3, r3, 24
        or      r7, r7, r3

p2_c:                                  ; W <= 15
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     p2_eof2
        crcfeed r7, 8
        srli    r7, r7, 8
        add     r4, r4, r2
        blt     r1, r0, p2_c_fast
        bz      r1, p2_c_hold
        li      r2, 1
        b       p2_c_wr
p2_c_fast:
        li      r2, -1
        b       p2_c_wr
p2_c_hold:
        li      r2, 0
p2_c_wr:
        addi    r1, r2, SPER_10M_RXF
        sper    1, r1
        slli    r3, r3, 24
        or      r7, r7, r3

p2_d:                                  ; W = 10
        sin     r3, 1, 8
        addi    r6, r6, 40
        waite   r0, r6
        bto     p2_eof3
        crcfeed r7, 8
        srli    r7, r7, 8
        add     r4, r4, r2
        slli    r3, r3, 24
        or      r7, r7, r3
        djnz    r5, p2_a
        b       rx_bad_frame           ; cap reached with carrier still present: over-long frame

; ---- end of carrier (no deadline from here on) ----
p2_eof0:
        li      r1, 0
        b       p2_eof
p2_eof1:
        li      r1, 1
        b       p2_eof
p2_eof2:
        li      r1, 2
        b       p2_eof
p2_eof3:
        li      r1, 3
p2_eof:                                ; r7 = on-wire FCS, r1 = byte position k in the group, r5 = groups left
        sstat   r6, 1                  ; SER1 status before SSTOP clears it: rx_overrun (bit 1) must be 0
        sstop   1
        sw      r6, [r0 + S_RXSSTAT]
        sw      r7, [r0 + S_RXFCSRX]
        crcrd   r2
        brev    r2, r2
        not     r2, r2                 ; BREV(CRCRD)^0xFFFFFFFF == zlib.crc32 (ISA.md 4.8)
        sw      r2, [r0 + S_RXFCS]
        li      r3, RX_MAX_GROUPS
        sub     r3, r3, r5
        slli    r3, r3, 2
        add     r3, r3, r1
        addi    r3, r3, 60             ; r3 = bytes received incl. FCS
        sw      r3, [r0 + S_RXLEN]
        addi    r4, r4, RX_FF_BIAS     ; Ff: net slew applied, 1/32 cycle
        sw      r4, [r0 + S_RXSLEW]
        lw      r1, [r0 + S_RXFRAMES]
        addi    r1, r1, 1
        sw      r1, [r0 + S_RXFRAMES]
        slti    r1, r3, RX_MIN_LEN     ; runt (60..63 bytes with a correct FCS must still be rejected)
        bnz     r1, rx_fcs_bad
        slti    r1, r3, RX_MAX_LEN1    ; 1519..1523 bytes: over-long (1524 and up never get here: cap)
        bz      r1, rx_fcs_bad
        bne     r2, r7, rx_fcs_bad
        li      r3, 1
        sw      r3, [r0 + S_RXOK]
        li      r3, EVT_FRAME_OK
        pushnb  r3
        b       rx_wait_frame
rx_fcs_bad:
        sw      r0, [r0 + S_RXOK]
        li      r3, EVT_FRAME_BAD
        pushnb  r3
        b       rx_wait_frame

rx_bad_frame:
        sstop   1
        lw      r2, [r0 + S_RXFRAMES]
        addi    r2, r2, 1
        sw      r2, [r0 + S_RXFRAMES]
        sw      r0, [r0 + S_RXOK]
        li      r2, EVT_FRAME_BAD
        pushnb  r2
        watch   W_RXD_RISE            ; do not re-anchor on the tail of a frame that failed mid-way:
rx_quiet:                              ; wait until RXD shows no rising edge for RX_QUIET cycles
        rdtime  r1
        addi    r1, r1, RX_QUIET
        waite   r2, r1                 ; edge -> TO=0 (keep waiting); RX_QUIET cycles of silence -> TO=1
        bnto    rx_quiet
        b       rx_wait_frame
