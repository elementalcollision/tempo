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
; byte by byte through the SFD and the 60-byte Ethernet payload, and checks
; the FCS with the CRC unit, entirely independent of thread 0. Thread 1's
; own header below covers the anchor arithmetic and its margins directly,
; verified against real RTL (see also PROGRAMMING.md's serializer section
; for the general SER1/CRC primitives thread 1 uses).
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
;   0x008 P_LTMAX   link_test_max, cycles (IEEE: 10-25 ms; default here 2500000 = 50 ms)
;   0x00C P_LCMAX   consecutive good pulses required (IEEE Figure 14-6: 2-10; default 4)
;   0x010 P_LLOSS   link_loss, cycles of silence that drops the link (IEEE ~50-150 ms;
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
; Thread 1 (PC1 = RXF_BASE): Manchester frame receive.
;
; Demonstrates the other half of clause 14 PMA/PLS receive (PRD S2): anchors
; SER1 (S_MANCH, rx_en, 5.0 cycles/bit -- ISA.md 4.7 needs >= 4.0 for
; Manchester) from a WAITE on the preamble's own first edge, reads the frame
; byte by byte through the SFD and the 60-byte Ethernet payload, and checks
; the FCS with the CRC unit -- entirely independent of thread 0's
; link-integrity state machine above: a separate pin (RXD, ui_in[4]) and a
; separate serializer unit (SER1).
;
; No clock recovery, and none is needed here: TX and RX share one 50 MHz
; system clock (this is one chip's own demo, not two independently-clocked
; PHYs), so there is no FREQUENCY drift between whatever drives RXD and this
; receiver's own timeline to correct for. SPER_10M_RXF = 0x500 (5.0
; cycles/bit exactly -- no 24.8 fractional remainder) means SER1's anchored
; timeline accumulates *zero* rounding error from the first sampled bit to
; the last, for a frame of any length. The only thing this design solves,
; once per frame, is PHASE: where the transmitter's bit boundaries fall
; relative to TIME, found from a single edge timestamp. The margins:
;   - Anchor lead time: WAITE's r1 is the cycle of the preamble's first
;     rising edge (a "1" bit's mid-transition -- 802.3's Manchester line
;     code has bit 1 as low->high, ISA.md 4.7 -- and, since the line idles
;     at 0 and this watcher is armed before any transmission starts, this
;     really is bit 0's own mid-transition, not some later preamble bit's).
;     RX_ANCHOR_OFFSET = 38 cycles places SSTART's t0 at that edge's own
;     bit boundary (+3 cycles: half a 5-cycle bit rounds down to 2, so the
;     boundary after a mid-transition is 5-2=3 cycles later) plus 7 more
;     full bit periods (+35): landing exactly 8 bits after the detected
;     edge's bit, i.e. exactly 1 preamble byte later and byte-aligned (8 is
;     a multiple of 8, which is what lets the scan below read clean 0x55
;     bytes instead of a bit-rotated pattern). Four instructions -- ADDI,
;     LI, SCFG, SSTART -- separate WAITE completing from SSTART executing,
;     each 1 slot (2 clocks at NUM_THREADS=2, ISA.md 1.1): about 4 slots,
;     8 or more clocks, against a 38-cycle budget, about a 4x margin,
;     comfortably before TIME could reach t0 and trigger the
;     self-correcting late-SSTART rule (ISA.md 1.5) instead of anchoring
;     exactly where intended.
;   - Preamble margin: landing byte-aligned after 1 of the preamble's 7
;     bytes leaves 6 more 0x55 bytes before the SFD; RX_SCAN_MAX = 12 gives
;     a further margin over the 7 scan iterations actually needed (6
;     preamble bytes + the SFD itself) before giving up as a framing error,
;     so a little extra jitter from a future edit would degrade gracefully
;     (fewer preamble bytes of margin) rather than break outright.
;   - Per-byte CPU budget: 8 bits/byte * 5 cycles/bit = 40 cycles between
;     one SIN completing and the next word needing to be popped; the
;     per-byte body -- SIN, CRCFEED, SB (2 slots), ADDI, DJNZ -- is 6
;     slots, 12 clocks (NUM_THREADS=2, ISA.md 1.1), about a 3x margin
;     against the 40-cycle budget, so there is no realistic risk of the
;     RTL's rx_overrun (SSTAT bit 1, ISA.md 4.7) -- not explicitly checked
;     here, a natural hardening item for a non-demo receiver.
; This fixed-size, single-transmitter setup is exactly what makes zero
; clock recovery sufficient: the anchored timeline does not drift no matter
; how long the frame is, but a *second*, independently-clocked transmitter
; (two separate chips, each with its own oscillator) would need actual
; clock recovery (a DPLL bit-tracking the incoming edges each bit), which
; this design does not attempt and PRD S2 does not ask for.
;
; The one real gotcha this took a wrong ISS run to find, kept here for
; whoever next touches this: SSTOP clears tx_en, rx_en *and* clk_gen
; (ISA.md 4.7), so SCFG (which sets rx_en) must be reissued before every
; SSTART, not just once at start -- otherwise the second and later frames
; silently fall back to the serializer's plain, non-Manchester receive path
; (still assembling 8-bit "words" from raw per-boundary pin samples, so
; nothing crashes or hangs -- it just silently decodes noise instead of the
; real frame). rx_wait_frame below redoes the SCFG every time for exactly
; this reason.
;
; The wire source for RXD in test/system/test_fw_eth.py is the independent
; peer model's own Manchester transmitter (test/tempo_tb/models/eth10.py),
; not a TD+ (this chip's own SER0 output) loopback: driving RXD from a
; genuinely independent source -- including a frame with a deliberately
; corrupted FCS that must be rejected -- proves this receiver against
; something other than this chip's own transmitter, the same independence
; principle as every other peer model in this codebase (VERIFICATION.md
; section 4). A TD+-to-RXD loopback would only prove TX and RX agree with
; each other, not that either is correct against the standard.
;
; Host protocol:
;   `run` thread 1 (PC1 = RXF_BASE) any time before, after, or alongside
;   thread 0 (they share no state and touch different pins/units).
;   C2H (PUSHNB, so a full FIFO never stalls the receive loop):
;     0x52000001 -- a frame was received and its FCS matched: RXBUF/S_RXFCS/
;                   S_RXFCSRX hold that frame's body/computed/on-wire FCS
;     0x52000000 -- a frame was received but rejected: either the FCS did
;                   not match (RXBUF/S_RXFCS/S_RXFCSRX are still valid, for
;                   diagnosis) or a framing error was found before the SFD
;                   (the preamble/SFD scan gave up; RXBUF is stale/undefined)
;   S_RXFRAMES (host-readable) counts every attempt, accepted or not.
;
; Memory map (byte addresses):
;   0x400 S_RXFRAMES  frames attempted so far, good or bad (debug)
;   0x404 S_RXFCS     last frame's FCS as computed here from the received bytes
;   0x408 S_RXFCSRX   last frame's FCS as it arrived on the wire
;   0x40C S_RXOK      1 if the last frame's FCS matched, 0 otherwise
;   0x410-0x44C RXBUF 60 bytes, dst..payload (Ethernet header + IPv4/UDP +
;                     payload) of the last frame that reached the FCS check
;   0x480 code (RXF_BASE = word 0x120)
.equ RXD_PIN,          PIN_UI4                       ; ui_in[4]: frame data in (SER1)
.equ CFG_RXF,          S_MANCH | S_RXEN | (RXD_PIN << S_INPIN)
.equ SPER_10M_RXF,     0x500                         ; 5.0 cycles/bit, matches eth10_tx.s
.equ W_RXD_RISE,       W_EN | (W_RISE << 5) | RXD_PIN
.equ RX_ANCHOR_OFFSET, 38                            ; see the header above
.equ RX_SCAN_MAX,      12                            ; preamble bytes scanned before giving up
.equ RXF_CRC32_CFG,    0x11F
.equ RXF_CRC32_POLY,   0x04C11DB7
.equ RXF_CRC32_INIT,   0xFFFFFFFF
.equ EVT_FRAME_OK,     0x52000001
.equ EVT_FRAME_BAD,    0x52000000

.org 0x100
S_RXFRAMES: .word 0
S_RXFCS:    .word 0
S_RXFCSRX:  .word 0
S_RXOK:     .word 0
RXBUF:      .word 0,0,0,0,0,0,0,0,0,0,0,0,0,0,0      ; 15 words = 60 bytes

.equ RXF_BASE, 0x120
.org RXF_BASE
rx_start:
        li      r1, SPER_10M_RXF
        sper    1, r1
        li      r1, RXF_CRC32_CFG
        crccfg  r1
        li      r1, RXF_CRC32_POLY
        crcpoly r1

rx_wait_frame:
        watch   W_RXD_RISE            ; arm: the next rising edge is a "1" bit's mid-transition
        waite   r1, r0                 ; r1 = that edge's cycle (blocks indefinitely)
        addi    r2, r1, RX_ANCHOR_OFFSET
        li      r1, CFG_RXF
        scfg    1, r1                  ; SSTOP cleared rx_en last time -- reassert it every frame
        sstart  1, r2                  ; anchor: byte-aligned, 1 preamble byte past the edge

        li      r5, RX_SCAN_MAX
rx_scan:
        sin     r3, 1, 8               ; first SIN arms nbits=8; later ones just pop (ISA.md 4.7)
        li      r4, 0x55
        beq     r3, r4, rx_scan_next   ; still preamble
        li      r4, 0xD5
        beq     r3, r4, rx_sfd_found
        b       rx_bad_frame           ; neither: a framing error before the SFD
rx_scan_next:
        djnz    r5, rx_scan
        b       rx_bad_frame           ; too many preamble bytes: give up

rx_sfd_found:
        li      r1, RXF_CRC32_INIT
        crcinit r1
        li      r4, RXBUF
        li      r5, 60                 ; dst..payload, 60 bytes (eth10_tx.s's FCS_WORDS*4)
rx_body_loop:
        sin     r3, 1, 8
        crcfeed r3, 8                  ; LSB-first per byte, refin=1 (ISA.md 4.8), matches TX
        sb      r3, [r4 + 0]
        addi    r4, r4, 1
        djnz    r5, rx_body_loop

        sin     r3, 1, 8               ; FCS, 4 bytes, LSB-first -> a little-endian 32-bit word
        mov     r5, r3
        sin     r3, 1, 8
        slli    r3, r3, 8
        or      r5, r5, r3
        sin     r3, 1, 8
        slli    r3, r3, 16
        or      r5, r5, r3
        sin     r3, 1, 8
        slli    r3, r3, 24
        or      r5, r5, r3

        sstop   1
        sw      r5, [r0 + S_RXFCSRX]
        crcrd   r1
        brev    r1, r1
        not     r1, r1                 ; BREV(CRCRD)^0xFFFFFFFF == zlib.crc32 (ISA.md 4.8)
        sw      r1, [r0 + S_RXFCS]
        lw      r2, [r0 + S_RXFRAMES]
        addi    r2, r2, 1
        sw      r2, [r0 + S_RXFRAMES]
        bne     r1, r5, rx_fcs_bad
        li      r2, 1
        sw      r2, [r0 + S_RXOK]
        li      r2, EVT_FRAME_OK
        pushnb  r2
        b       rx_wait_frame
rx_fcs_bad:
        sw      r0, [r0 + S_RXOK]
        li      r2, EVT_FRAME_BAD
        pushnb  r2
        b       rx_wait_frame

rx_bad_frame:
        sstop   1
        lw      r2, [r0 + S_RXFRAMES]
        addi    r2, r2, 1
        sw      r2, [r0 + S_RXFRAMES]
        sw      r0, [r0 + S_RXOK]
        li      r2, EVT_FRAME_BAD
        pushnb  r2
        b       rx_wait_frame
