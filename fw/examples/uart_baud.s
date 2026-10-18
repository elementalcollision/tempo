; uart_baud.s -- full-duplex UART with a HOST-SELECTED BAUD RATE (300 baud .. 1 Mbaud and beyond, at 50 MHz) and frame format (8N1,
; 8N2, 8E1, 8O1, 8E2, 8O2): receiver on pin 19 (ui[3]), transmitter on pin 10 (uo[2]), one thread each.  The other uart_*.s programs
; are fixed at 115200 and stay as they are; this one takes its bit period from the first H2C word, so one image serves every rate.
;
; Host protocol (H2C):
;   word 0 (first, once; a baud change = thread reset + a new word 0 + run, see "Restart"):
;       [28:0]  the bit period in 50 MHz clocks, 24.8 fixed point, exactly what SPER takes: round(50e6 * 256 / baud).
;               9600 baud = 1,333,333 (5208.33 clocks), 115200 = 111,111 (434.03), 1 Mbaud = 12,800 (50.00), 300 = 42,666,667
;               (166,666.67).  Proven from 300 baud to 1 Mbaud; the field holds 25 clocks (2 Mbaud) up to 2^21 clocks (24 baud).
;               With [31:29] clear the word IS the period and the frame is 8N1.
;       [29]    two stop bits on transmit (the receiver takes one or two: it looks at the first)
;       [30]    odd parity (when [31] is set)
;       [31]    a parity bit after the 8 data bits (even unless [30])
;   words 1..:  a byte [7:0] each, sent on pin 10 (thread 1 blocks while H2C is empty); a word >= 0x100 ends the transmitter: it
;               waits until the last frame is on the line, then thread 1 halts with code 0.  The 4-entry H2C FIFO is the only
;               buffer: push the next byte within one frame time of the last (10 bits) and the frames are gapless.
; C2H, one word per received frame (PUSHNB: a frame is dropped, and counted, when the host has not drained the FIFO):
;       [7:0] the byte   [8] framing error (start bit sampled 1 or stop bit sampled 0)   [9] parity error (parity formats only)
;       A framing error wins over a parity error (the parity bit is not looked at).  A break reads as 0x100.  A start glitch of
;       less than half a bit reads as 0x1FF and the receiver is then deaf for the frame it thinks it saw.
; READ_MEM words (zeroed at every start):  0xFE0 word 0 as received   0xFE4 framing errors   0xFE8 parity errors   0xFEC dropped frames
; Halt codes: thread 0 halts 1 when the period is below the floor of its format (25 clocks without parity, 37 with; nothing is
;       started and thread 1 stays blocked), thread 1 halts 0 after the end word.  Thread 0 = setup + receiver, thread 1 = transmitter
;       (.org 0x200, thread 1's reset PC).  Loopback: wire pin 10 to pin 19.
; Restart (a new baud or format without a chip reset): both FIFOs and the signal flags survive a thread reset, so first end the
;       transmitter (end word, wait for thread 1's halt 0: H2C is then empty) and pop C2H empty -- a word left in H2C would be taken as
;       word 0 (a byte or 0x100 is below the floor: halt 1; an end word such as 0x12345 would read as a 291-clock period), and a word left
;       in C2H would be read as the new session's.  Then stop the threads, write PC1 = 0x200 (thread 1's reset vector), pulse
;       CTRL.rst0|rst1, push the new word 0 and run both (word 0 may also come after the run command: thread 0 waits in POP).  The program
;       SSTOPs both serializers and zeroes its counters first, so a restart in the middle of a received or a transmitted frame starts the
;       new session clean (the peer sees the abandoned frame cut short).  Thread 1 waits until thread 0 runs and has cleared SIG_TX, then
;       for SIG_TX: the start order of the two does not matter, and a flag left by a session that ran thread 0 alone is not taken.
;
; Proven contract (ISS: test/tempo_tb/tests/test_uart_baud_iss.py, RTL: test/system/test_fw_uart.py; clocks of the 50 MHz clock):
;   * TX: every pad edge is on the 24.8 grid T_k = t0 + floor(k * p / 256) EXACTLY, fractional periods included (9600 baud = 5208.33
;     clocks; the independent UartMonitor, tolerance 1 clock, decodes it and a fit of the edges to the grid leaves no residue), at
;     9600 19200 38400 57600 115200 230400 460800 921600 1000000 baud on the ISS and at 9600 115200 921600 1000000 on the RTL, and at 300
;     baud on the ISS.  Frames are gapless; a frame starts at the first grid boundary after its byte reaches the shift register (up to
;     one bit time later); the line idles high from the first instruction (SETP), before the serializer takes it over.
;   * RX: gapless frames from a sender at the programmed period are exact at those rates and in all six formats (ISS: every rate;
;     RTL: 115200 and 1 Mbaud).  The C2H word of a good frame is pushed at most 19 clocks (31 with parity) after the centre of the stop
;     bit (ISS, eight start phases, nine rates 9600 .. 1 Mbaud: measured 15.8-18.4 / 28.1-30.4); the error paths take longer (below).
;   * Floors (gapless frames from a 1-stop-bit sender, every start phase, byte sets with b7 = 0): exact from 25 clocks per bit
;     (8N1/8N2, 2.00 Mbaud) and 37 clocks (parity formats, 1.35 Mbaud), NOT exact one clock below, on the ISS and on the RTL.  Below
;     the floor the program refuses to start (halt 1).  With idle bits between the frames the receiver works lower (ISS and RTL:
;     17 clocks 8N1 with 0.5 or 1 idle bit; parity formats 25 / 19 clocks with 0.5 / 1 idle bit); the guard stays at the gapless numbers.
;   * Sender-clock window: a sender whose bit time is (1 + x) times the programmed period is received exactly for x within
;     (three 4-byte sequences incl. 0x00 0x80 0x7F 0x55 0xAA, four start phases, 0.1 % steps; one step further out fails):
;                                gapless frames          one idle bit between frames
;        8N1  1 Mbaud        -4.0 .. +5.6 %            -5.4 .. +5.6 %
;             921600         -4.1 .. +5.4              -5.4 .. +5.5
;             460800         -4.6 .. +5.4              -5.5 .. +5.4
;             230400         -4.7 .. +5.5              -5.4 .. +5.5
;             115200         -4.8 .. +5.5              -5.5 .. +5.5
;             57600..9600    -4.9 .. +5.5              -5.5 .. +5.5
;        8E1  1 Mbaud        -2.3 .. +4.9              -4.9 .. +4.9
;             115200         -4.4 .. +5.0              -4.9 .. +5.0
;        8O2  1 Mbaud        -4.8 .. +5.0              -4.8 .. +5.0     (its 2 stop bits are one idle bit already)
;             115200         -4.9 .. +4.9              -4.9 .. +4.9
;     The ISS gives every row.  The RTL is identical to the 0.1 % wherever it was measured: test_fw_uart_window holds 1 Mbaud (both
;     columns), 921600 and 115200 at the edges and one step beyond; a one-off scan of 8N1 at 1 Mbaud, 921600, 460800 and 115200 in
;     both columns matched row for row.  Holding in EVERY row of error-free streams: a sender within +-2 % (the narrowest row is 8E1
;     gapless at 1 Mbaud, -2.3 %).
;     (b7 = 0 bytes decide both sides: a slow sender is sampled before its stop bit starts, a fast one after its last data bit ends.)
;     The gapless fast side is cut short by the time the receiver needs to re-arm its watcher before the next start bit.
;   * Errors and drops: a frame with a low stop bit, a wrong parity bit, a break or a start glitch is reported as above and counted; a
;     host that does not drain C2H makes the firmware drop (counted); a restart in the middle of a frame is clean; a run across the
;     TIME wrap (2^32 clocks) is exact (ISS).  The receiver's way from SIN's return back to its WAITE takes longer on these paths (ISS,
;     clocks, pc trace):          good frame   low stop bit   start glitch   parity error   dropped
;                  8N1 / 8N2         14            24             22              --            22
;                  parity formats    26            24             22              34            34
;     i.e. a parity error or a drop costs 4 slots (8 clocks) more, a low stop bit in 8N1/8N2 5 slots, a start glitch in 8N1/8N2 4; the
;     framing errors of the parity formats cost none.  So the GAPLESS frame right after a parity error or a dropped frame is exact only
;     from 33 clocks per bit (8N1/8N2) and 45 (parity formats), at four start phases, and NOT one clock below (ISS and RTL); between
;     those and the floors 25 / 37 it can be misframed (the receiver resyncs at the next idle line).  After a low stop bit the line is
;     low until the sender idles: with one idle bit the frames are exact at the floors (ISS).  At 1 Mbaud, gapless, the frames after a
;     parity error or a drop take a narrower fast-sender window than a clean stream (ISS, 0.1 % steps; the slow side is not narrowed):
;                                after a parity error     after a drop      clean stream
;                  8N1                      --              -3.4 .. +5.6       -4.0 .. +5.6
;                  8E1                -1.0 .. +5.0          -0.9 .. +5.0       -2.3 .. +4.9
;                  8O1                -1.0 .. +4.9              --                 --
;
; How it works:
;   * TX: serializer 1, timeline mode, NRZ, LSB first, idle 1.  The timeline is anchored once (SSTART) and runs for ever, so every start
;     bit lands on the 24.8 grid and frames are gapless when the host keeps up (SOUT blocks while the holding register is full).  The
;     frame {stop(s), [parity], data, start = 0} is built in a register; the parity bit comes from the thread's CRC unit used as a 1-bit
;     running XOR (width 1, polynomial 1).
;   * RX: serializer 0, timeline mode.  A persistent falling-edge WATCH on pin 19 latches the start bit; WAITE returns its timestamp r2;
;     SSTART anchors the timeline at r2 + HALF (HALF = period / 2 rounded: the centre of the start bit) and the whole frame is taken by
;     ONE SIN (10 or 11 samples at T_k = t0 + floor(k * period), each at the centre of its bit).  The synchronizer delay is the same
;     for the edge stamp and for the samples, so it cancels; the fraction of the period is carried by the serializer's accumulator,
;     which is why 5208.33 clocks per bit needs no software.
;   * The watcher is re-armed (WATCH clears the data-bit edges it latched) as the FIRST thing after SIN returns, before the frame is
;     checked and pushed: the stop bit is still on the line, and a start bit that follows it at once is latched while the frame is
;     decoded.  The decode never blocks (PUSHNB) and the loop-back is the conditional branch of that push: 11 slots from SIN to the
;     next SIN in 8N1 (that is the 25-clock floor), 17 with parity (37).  The counters live in registers and are mirrored to memory
;     with one SW when they change, so a parity error or a drop costs 4 slots more, a low stop bit 5, not a read-modify-write.
;   * Registers: thread 0  r1 framing errors, r2 scratch, r3 frame word, r4 expected XOR of a valid parity frame, r5 parity errors
;                (the format bits until setup is done), r6 HALF, r7 dropped frames;
;                thread 1  r1 frame, r2 scratch, r3 stop-bit mask, r4 odd flag, r5 parity flag, r6 extra bits (parity + 2nd stop).
.include "fw/lib/tempo.inc"
.equ RXPIN,   PIN_UI3
.equ TXPIN,   PIN_UO2
.equ STAT,    0xFE0
.equ CFGW,    STAT + 0
.equ NFERR,   STAT + 4
.equ NPERR,   STAT + 8
.equ NDROP,   STAT + 12
.equ SIG_TX,  0x01
.equ PMIN_N,  25 * 256                 ; smallest bit period (clocks, 24.8) the receiver is proven for: 8N1 / 8N2 gapless
.equ PMIN_P,  37 * 256                 ; ... the parity formats gapless

; ---------------- thread 0: setup, then the receiver ----------------
        setp    1 << TXPIN              ; the line idles high from the first instruction, before the serializer takes it over
        sstop   0                       ; a restart (thread reset, new word 0) finds both units idle ...
        sstop   1
        sigclr  SIG_TX
        sw      r0, [r0 + NFERR]        ; ... and the counters zero
        sw      r0, [r0 + NPERR]
        sw      r0, [r0 + NDROP]
        pop     r1                      ; H2C word 0
        sw      r1, [r0 + CFGW]
        srli    r5, r1, 29              ; format: [2] parity, [1] odd, [0] two stop bits
        slli    r1, r1, 3
        srli    r1, r1, 3               ; r1 = period (24.8)
        li      r2, PMIN_N
        bbc     r5, 2, pmin
        li      r2, PMIN_P
pmin:   bltu    r1, r2, badper
        li      r2, S_RXEN | (RXPIN << S_INPIN)
        scfg    0, r2
        sper    0, r1
        li      r2, S_TXEN | S_IDLE1 | (TXPIN << S_OUTPIN)
        scfg    1, r2
        sper    1, r1
        rdtime  r2
        addi    r2, r2, 64
        sstart  1, r2                   ; the TX timeline, for ever
        sigset  SIG_TX                  ; thread 1 may start
        addi    r6, r1, 256
        srli    r6, r6, 9               ; HALF = round(period / 2) clocks
        bfe     r4, r5, 1, 1
        xori    r4, r4, 1               ; r4 = 1 for even parity, 0 for odd: what the XOR of a valid frame's bits is
        crccfg  r0                      ; the CRC unit as a 1-bit running XOR: width 1, polynomial 1
        li      r2, 1
        crcpoly r2
        watch   RXPIN, W_FALL
        bfe     r2, r5, 2, 1            ; a parity format?
        mov     r1, r0                  ; from here the counters live in registers (r1 framing, r5 parity, r7 dropped) and are
        mov     r5, r0                  ; mirrored to memory with one SW when they change: an error costs 3-4 slots, not 5-7
        mov     r7, r0
        bnz     r2, rxpar

; ---- 8N1 / 8N2: 10 samples ----
rx:     waite   r2, r0                  ; timestamp of the start bit's falling edge (latched since the last WATCH)
        add     r2, r2, r6
        sstart  0, r2                   ; timeline anchored at the centre of the start bit
        sin     r3, 0, 10               ; start, 8 data, stop (blocks until the stop bit has been sampled)
        watch   RXPIN, W_FALL           ; re-arm at once: drops the data-bit edges, latches the next start bit
        sstop   0
        bbs     r3, 0, rxferr           ; start bit sampled 1
        bbc     r3, 9, rxferr           ; stop bit sampled 0
        bfe     r3, r3, 1, 8
rxput:  pushnb  r3
        bnto    rx                      ; pushed: next frame (the loop-back is the conditional branch, one slot less)
        addi    r7, r7, 1               ; C2H full: the frame is dropped and counted
        sw      r7, [r0 + NDROP]
        b       rx
rxferr: bfe     r3, r3, 1, 8
        ori     r3, r3, 0x100
        addi    r1, r1, 1
        sw      r1, [r0 + NFERR]
        b       rxput

; ---- parity formats: 11 samples (start, 8 data, parity, stop) ----
rxpar:  waite   r2, r0
        add     r2, r2, r6
        sstart  0, r2
        sin     r3, 0, 11
        watch   RXPIN, W_FALL
        sstop   0
        bbs     r3, 0, rpferr
        bbc     r3, 10, rpferr
        crcinit r0
        crcfeed r3, 8                   ; bits 7..0: start, data 0..6
        srli    r2, r3, 8
        crcfeed r2, 3                   ; bits 10..8: data 7, parity, stop: the XOR of all 11 is data ^ parity ^ 1
        crcrd   r2
        bfe     r3, r3, 1, 8
        beq     r2, r4, rppush          ; even: 1, odd: 0
        ori     r3, r3, 0x200           ; parity error
        addi    r5, r5, 1
        sw      r5, [r0 + NPERR]
rppush: pushnb  r3
        bnto    rxpar
        addi    r7, r7, 1
        sw      r7, [r0 + NDROP]
        b       rxpar
rpferr: bfe     r3, r3, 1, 8
        ori     r3, r3, 0x100
        addi    r1, r1, 1
        sw      r1, [r0 + NFERR]
        b       rppush

badper: halt    1

; ---------------- thread 1: the transmitter ----------------
.org 0x200
t1wait: rdstat  r1                      ; SIG_TX survives a thread reset: a flag left by a session that ran thread 0 alone would pass the
        bbc     r1, 11, t1wait          ; old word 0.  So wait until thread 0 runs (RDSTAT[11]) ...
        rdtime  r1
        waitt   r1, 64                  ; ... and has executed its SIGCLR (its 4th instruction), then for its fresh SIGSET:
        waitsigc SIG_TX                 ; thread 0 has set up both serializers and stored word 0
        lw      r1, [r0 + CFGW]
        srli    r2, r1, 29
        srli    r5, r2, 2               ; parity flag
        bfe     r4, r2, 1, 1            ; odd flag
        andi    r2, r2, 1               ; two stop bits
        slli    r3, r2, 1
        addi    r3, r3, 1               ; 1 or 3: the stop bit(s)
        addi    r1, r5, 8
        sll     r3, r3, r1              ; ... at bit 8 (no parity) or 9
        add     r6, r5, r2              ; frame length - 10
        crccfg  r0                      ; width 1, no reflection
        li      r1, 1
        crcpoly r1                      ; x + 1: the CRC is the running XOR of the bits fed
tx:     pop     r1                      ; a byte, or >= 0x100 to end
        srli    r2, r1, 8
        bnz     r2, drain
        beq     r5, r0, txnp
        crcinit r0
        crcfeed r1, 8
        crcrd   r2                      ; even parity bit
        xor     r2, r2, r4              ; odd parity: inverted
        slli    r2, r2, 8
        or      r1, r1, r2
txnp:   or      r1, r1, r3              ; stop bit(s)
        slli    r1, r1, 1               ; start bit 0
        beq     r6, r0, tx10
        addi    r2, r6, -1
        beq     r2, r0, tx11
        sout    1, r1, 12
        b       tx
tx10:   sout    1, r1, 10
        b       tx
tx11:   sout    1, r1, 11
        b       tx
drain:  sstat   r1, 1
        bbs     r1, SS_TXBUSY, drain
        bbs     r1, SS_HOLDFULL, drain
        halt    0
