; ws2812.s -- WS2812 / WS2812B ("NeoPixel") and SK6812 (RGB) LED driver, thread 0 only, DIN on uo_out[2] (pin 10, POUT[10]).
; Every pulse edge is a timed pin write at the time cursor r3 (SETPT at r3, CLRPT at r3 + T; ISA.md 4.5), so the widths are
; exact whatever the software does, and the 2-entry timed-output FIFO throttles the CPU to the wire.  Nothing but this program
; touches the pad: no PINCFG, no serializer; thread 1 is not used and not disturbed.  Checked against the datasheet model
; test/tempo_tb/models/ws2812.py by test/tempo_tb/tests/test_ws2812_iss.py (ISS, with a mutant matrix) and
; test/system/test_fw_ws2812.py (RTL and gate level).
;
; WAVEFORM (50 MHz, 1 cycle = 20 ns; the pad shows an edge on the cycle after it fires, so high = T exactly):
;   '0'  high T0H = 18 cycles = 360 ns,  low 46 cycles = 920 ns       bit period PER = 64 cycles = 1280 ns
;   '1'  high T1H = 32 cycles = 640 ns,  low 32 cycles = 640 ns       (781.25 kbit/s; LED to LED with no gap)
;   One LED = 24 bits, G7..G0 R7..R0 B7..B0 (GRB, most significant bit first) = 1536 cycles = 30.72 us.
;
; PARTS.  Datasheet windows (third-party hosted copies of the Worldsemi sheets, none checked against a master; the peer model
; test/tempo_tb/models/ws2812.py is written from them, not from this file) met with >= 20 ns (one cycle) to every printed
; bound, reset included:
;   met      WS2812B-V5 (T0H 220-380, T1H 580-1000, T0L 580-1000, T1L 580-1000 ns, reset > 280 us)
;            WS2812B-V6 / WS2812B-2020-V6 (same, and T0H+T0L, T1H+T1L >= 1250 ns)
;            WS2812 original 5050 (0.35/0.7/0.8/0.6 us +-150 ns, cycle 1.25 us +-600 ns, reset > 50 us)
;            SK6812 RGB, LEDYi sheet (T0H 200-400, T1H 600-1000 ns; T0L >= 800 and T1L >= 200 ns, both < 20 us (its Note 3);
;            cycle >= 1200 ns; reset > 80 us)
;   NOT met  the legacy WS2812B sheets (0.4/0.8/0.85/0.45 us +-150 ns): T1H 640 < 650 and T1L 640 > 600 ns; the 0.35/0.9/0.9/0.35
;            table; the Worldsemi Mar-2017 table.  No single waveform meets the legacy and the V5/V6 tables with margin (the
;            T1L windows 300-600 and 580-1000 ns touch at 580-600), so the legacy parts are a second build: edit the .equ lines
;            T1H, 39 and PER, 63 (T0H stays 18).  That gives T0H 360, T0L 900, T1H 780, T1L 480 ns; it meets WS2812, WS2812B, the
;            0.35/0.9 table and SK6812, not V5/V6.  The 24-bit GRB word is the WS2812 family's; SK6812 RGBW (32 bits) is not
;            supported.
;   3.3 V: the pad's drive level against a 5 V part's VIH (legacy 0.7 VDD, V5 2.7 V, V6 0.55 VDD) is a board matter, not modelled.
;
; RESET / LATCH.  After the last bit the line stays low LATCH = 16000 cycles (320 us) from the end of the last bit period, so
; HALT comes >= 16032 cycles (320.6 us) after the last fall (16036 / 16050 with a timely terminator, last bit 1 / 0): more
; than every printed reset (50, 80, 280 and the 2017 table's 300 us).  HALT therefore means "latched".
;
; HOST PROTOCOL (HOST.md).  PUSH the words into H2C, CTRL.run in either order.  H2C holds 4 words and a PUSH to a full FIFO is
; DROPPED (only the sticky STATUS.h2c_ovf shows it), so check STATUS[6:4] / CSR H2C_FREE before pushing.
;   word    one LED: w[23:16] = G, w[15:8] = R, w[7:0] = B; w[31:24] is ignored.  0x00000000 is black.
;   0xFFFFFFFF  ends the frame (white is 0x00FFFFFF).  A terminator first gives an empty frame: no edge, only the wait.
;   The first word has no deadline: the first rise is 76-77 cycles after CTRL.run when the word was queued before the run or comes
;   within 9 cycles of it, and 67-68 cycles after a word that comes 10 or more cycles after the run.
;   Every later word must be in H2C >= 37 cycles (740 ns) before the pad rises for its first bit; sustained, one word per
;   1536 cycles (30.72 us), so a host that tops H2C up to 4 words whenever it has room is safe, and 4 queued words ride out
;   a stall of about 4 x 30.72 us.  The terminator may come any time later.  Words after it belong to the next frame.
;   Halt codes (HALTCODE, HOST.md section 4):  0  every LED sent, line low >= 320 us (latched).
;     1  a word was late: LED k, the first that was late, and all after it were NOT sent, because a pulse out of its window
;        would be taken for another colour or a reset.  The words up to the terminator are still consumed, so the frames
;        stay framed; LEDs 0..k-1 show the new frame, the others keep their colour; r5 = k (CSR T0_R5, valid after the halt).
;        A missing terminator leaves the thread in POP with the line low; CTRL.rst0 recovers.
;   LATE (STATUS.late0) is never set by a timely run: no timed write is pushed after its deadline.
;   Restart: HALT leaves PC on "b start", so a bare CTRL.run begins the next frame; the pad is driven low first.
;   Do not clear CTRL.run, write CTRL.time_rst or single-step during a frame.  CTRL.rst0 in a frame leaves the strip mid-frame
;   and may leave the pad high (reset flushes the timed FIFO, not POUT): restart with H2C empty, wait > 300 us, then push.
;
; TIME.  The cursor is only ever compared with TIME as a difference, so the 32-bit wrap (85.9 s) is harmless.  After a very long
; silence (about 2^31 cycles, 43 s, or more) the cursor lies far from TIME on one side or the other; that is judged late too
; (code 1, never a hang), except within 2.5 us of exactly 2^32 cycles (85.9 s), which cannot be told from no silence.
;
; Registers: r1 word, r2 scratch / bit count, r3 cursor (pad-edge deadline of the next bit), r4 fall deadline, r5 LEDs sent,
; r6 = -1 (terminator), r7 = 1 once a word was late.
.include "fw/lib/tempo.inc"
.equ PIN_M, 1<<PIN_UO2
.equ T0H, 18
.equ T1H, 32
.equ PER, 64
.equ LATCH, 16000
.equ START, 64
.equ LEAD, 32
.equ SPAN, 128

start:  clrp    PIN_M                  ; release a pad left high by an aborted frame
        li      r5, 0
        li      r6, -1
        li      r7, 0
        pop     r1                     ; the first word: the thread may start before the host has pushed it
        rdtime  r3
        addi    r3, r3, START          ; first deadline: taken after the word arrived, so it is never late
        b       word
led:    pop     r1
word:   beq     r1, r6, done           ; terminator before any check: a late terminator is harmless
        rdtime  r2
        sub     r2, r3, r2             ; cycles from now to this LED's first deadline
        addi    r2, r2, -LEAD          ; ... minus what the first SETPT needs (16 cycles) with 16 to spare
        sltiu   r2, r2, SPAN           ; unsigned: 0 <= lead - LEAD < SPAN.  Late (negative) and a cursor from the far
        beq     r2, r0, cut            ; future/past (a TIME wrap, a 2^31 silence) are both rejected
        slli    r1, r1, 8              ; bit 23 -> bit 31
        li      r2, 24
bit:    setpt   r3, PIN_M
        bbs     r1, 31, one
        addi    r4, r3, T0H
        b       fall
one:    addi    r4, r3, T1H
fall:   clrpt   r4, PIN_M
        addi    r3, r3, PER
        slli    r1, r1, 1
        djnz    r2, bit
        addi    r5, r5, 1
        b       led
cut:    li      r7, 1
drain:  pop     r1                     ; consume the rest of the frame
        bne     r1, r6, drain
done:   rdtime  r2
        sub     r2, r3, r2
        slti    r2, r2, SPAN           ; signed: keep the cursor unless it lies >= SPAN ahead (stale across a wrap)
        bnz     r2, keep
        rdtime  r3
keep:   addi    r3, r3, LATCH          ; low >= LATCH after the last fall: > every printed reset time
        waitt   r3, 0
        bnz     r7, bad
        halt    0
        b       start
bad:    halt    1
        b       start
