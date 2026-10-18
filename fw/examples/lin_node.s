; lin_node.s -- LIN 2.x responder (a slave node) with automatic bit rate detection from the sync field: break detection,
; sync-field measurement, protected identifier parity, classic and enhanced checksums, publish and subscribe with a frame
; table in SRAM, readback of its own transmission, and a wake up request. LIN Specification Package Revision 2.2A.
;
; POST-FREEZE WORK, 2026-10-18. The RTL is unchanged since 42399f0 (2026-09-21); this firmware, its independent peer
; model test/tempo_tb/models/lin.py and its tests (test/tempo_tb/tests/test_lin_iss.py, test/system/test_fw_lin.py) were
; added afterwards, with no change to src/, the ISA, the assembler or the ISS.
;
; WHY LIN. It is a protocol TEMPO was not designed for (the PRD, RESEARCH.md, ARCH.md and ISA.md do not mention it) and it
; is the one that exercises what the architecture is for. A LIN slave does not know the bus bit rate (1 to 20 kbit/s): it
; learns it from every header. So the three mechanisms of the ISA carry the whole protocol: (1) the watcher timestamps the
; edges -- the length of the break, the five falling edges of the sync byte 0x55 (2.3.1.2: 2, 4, 6 and 8 bit times apart,
; 6.4.2) and every start bit; (2) the serializers are reprogrammed at run time: SPER is a 24.8 fixed point period, and
; 32 x (t5 - t1) of the sync field (eight bit times in cycles) is exactly one bit time in that format, so the measured period goes into SPER with no
; divider, no prescaler and no rounding -- the response leaves at the master's bit time to the cycle (2604.1667 cycles at
; 19200 bit/s are kept as a fraction); (3) timed outputs make the wake up pulse, exact to the cycle. On a fixed-function
; microcontroller this is a LIN-aware UART or a LIN controller peripheral; here it is about 370 words of code.
;
; PINS (a LIN transceiver's TXD/RXD interface; the bus itself, 12 V, the pull-up and the wake-up pin are the transceiver's)
;   RXD  ui_in[3] (pin 19): the bus level, the node's own TXD included (the readback)
;   TXD  uio[0]   (pin 0):  push-pull, recessive = 1, driven by serializer 0; not driven by anything else before PINCFG
; SERIALIZERS: SER0 = response transmitter (NRZ, LSB first, idle 1, timeline mode), SER1 = byte receiver and readback
; (NRZ, LSB first, timeline mode, anchored at the middle of the start bit of every byte). Both get the measured period.
; SER1 is configured once (SCFG at start), and every byte ends with SSTOP, which clears its rx_en: from the first byte on it
; runs with rx_en = 0. That is fine for an NRZ timeline receiver: rx_en gates only the Manchester decoder and the
; receive-only master clock (tempo_ser.v, manchester_rx_active and clk_active); the sampling is armed by SIN. SER0 is
; configured again for every published frame.
;
; MEMORY (byte addresses; the code occupies 0x000-0x5BB)
;   Thread 1 is free for firmware that leaves alone SER0 and SER1, uio[0] (PINCFG writes DIR and OD of all the uio pins at
;   once: no PINCFG in thread 1 unless it keeps DIR[0] = 1 and OD[0] = 0; POUT bit 0 is TXD), the H2C and C2H FIFOs and
;   0xC00-0xFFF; it may sit at its reset address 0x800.
;   BUF  0xC00 + 8 * id   data bytes of frame id: what a published frame sends / what the last good subscribed frame carried
;   FTAB 0xE00 + 4 * id   frame table, one word per identifier: [3:0] data length 1..8 (0 or > 8: not served),
;                         [4] 1 = this node publishes, 0 = it subscribes, [5] 1 = enhanced checksum (60 and 61: always classic)
;   0xF00 NOMT   nominal bit time in cycles (default 2604 = 19200 bit/s); only the first break after reset or after
;                100 ms of silence uses it; the host may patch it before it starts the thread
;   0xF04 TBRK   break threshold in force (cycles)          0xF08 S    eight bit times of the last good sync (cycles)
;   0xF0C P      serializer period (24.8) = 32 S            0xF10 HALF half a bit time = S >> 4
;   0xF14 PID    last protected identifier received          0xF18 FLAGS bit 0 successful_transfer, bit 1 error_in_response
;                                                                      (2.7.4; sticky, the host clears them by writing 0)
;   0xF60 staging area of the frame being transferred       0xF80 + 4 * status  counters, one word per status code
; The image carries a demonstration table: 0x01 subscribe 2 bytes enhanced, 0x02 publish 4 bytes enhanced (11 22 33 44),
; 0x3C master request subscribe 8 bytes classic, 0x3D slave response publish 8 bytes classic. The host overwrites FTAB,
; BUF and NOMT through the host port before or while the node runs (the table is read at every header).
;
; HOST PORT. C2H: one word per frame event, {len << 12 | status << 8 | id}; non-blocking (PUSHNB): when the 4-entry FIFO is
; full the token is dropped and counted (status 12); the counters are always exact.
;   0 RXOK subscribed frame received, data committed to BUF     1 TXOK published frame sent and read back right
;   2 CHK checksum wrong (nothing committed)    3 FRAMING stop bit not 1 / start bit not 0 in a response field
;   4 SHORT a new break arrived inside a response that had >= 1 field (reported when that break is confirmed)
;   5 BITERR readback differs from what was sent: transmission aborted   6 SYNC header ignored (sync field not plausible)
;   7 PARITY protected identifier parity wrong: header ignored   8 PIDFRM framing error / dominant stop bit in the PID
;   9 WAKEUP wake up pulse sent    10 IGN header of an identifier this node does not serve (counter only, no token)
;   11 CMD unknown host command (counter only)    12 DROP token dropped, C2H full (counter only)
; H2C: one command, 0x01 << 24 | width: drive TXD dominant for `width` cycles (clamped to 12500 .. 250000 = 250 us .. 5 ms,
; 2.6.2) with two timed writes, then report WAKEUP. It is looked at every 0.5 ms while the bus is idle (not inside a frame).
;
; WHAT IT DOES (the standard's frame processor, Figure 2.14)
;   hunt     waits for a falling edge; a dominant time of >= K = 11 local bit times (2.3.1.1: "break detection threshold of
;            11 dominant local slave bit times") is a break. K is 11 * NOMT after reset and after 100 ms without an edge, and
;            floor(11 S / 8) -- 11 bit times of the last measured rate -- afterwards, so a response byte of 0x00 (9 bit
;            times) is never a break. The delimiter length is not checked (2.3.1.1); the first sync edge is awaited for up to
;            two break lengths after the break (2.3.2: the break field may take the 13.6 T of slack of THeader_Maximum).
;   sync     five falling edges, the first within two break lengths of the break's end and each of the others within one
;            break length of the one before; S = t5 - t1; accepted if
;            8 * 2400 <= S <= 8 * 52500 (20.83 kbit/s .. 952 bit/s) and every interval d satisfies |4 d - S| <= S >> 4
;            (+-6.25 %); then both serializers get the period P = 32 S, and HALF = S >> 4 and K = floor(11 S / 8) are stored.
;   PID      one byte, bit k sampled HALF + floor(k P / 256) cycles after its falling edge (the middle of the bit +-2 cycles);
;            parity P0 = ID0^ID1^ID2^ID4, P1 = ~(ID1^ID3^ID4^ID5) (2.3.1.3); the table is read; ids 60 and 61: classic.
;   publish  data + checksum staged from BUF, the response starts 11 bit times after the PID's falling edge (one bit time
;            after the PID, response space 1), bytes back to back; every byte is read back by SER1 and compared (2.5:
;            detected no later than the end of the byte, then the transmission is aborted); the next byte is queued only
;            after the previous one read back right.
;   subscribe  data bytes and checksum, each re-synchronised on its own start bit (6.4.3), any spaces; committed to BUF
;            only when the checksum is right (2.3.1.5: inverted 8-bit sum with carry; enhanced adds the PID).
;   a break while a byte is expected (response or PID) starts the new frame (2.3.1.2): ten dominant samples, then the line
;            must stay dominant for K, else it was a 0x00 byte with a dominant stop bit (a framing error).
;
; TIMING CONTRACT (50 MHz; T = bus bit time in cycles; every number below is measured, both-sided where marked [2], on the
; RTL (test_fw_lin.py) and on the ISS over the sweeps of test_lin_iss.py)
;   bit rates       any T with 2400 <= T <= 52500 [2] (the 52500 end on the ISS only); headroom, not contract: on the ISS the code follows 250 cycles per bit
;   break           K - 1 cycles dominant is not a break, K is [2] (first frame K = 11 * NOMT = 28644 at the default NOMT);
;                   the nominal bit time may be up to floor(13 T / 11) = +18.18 % over the bus's [2] (the standard asks
;                   for FTOL_UNSYNC = 14 %, Table 6.1); a step to a rate so much faster that 13 T_new < 11 T_old is missed
;                   until the bus has been idle for 100 ms
;   delimiter       from 29 cycles (0.58 us) [2] up to 2 x the break's dominant time less 1 cycle [2] (a 13 T break: 26 T; the
;                   longest delimiter THeader_Maximum allows after it is 14.6 T). Lower end: the node re-arms the edge watcher
;                   28-29 cycles after the break's rising edge (28 works on one of the two issue-slot phases of that edge, 27
;                   never). Upper end: the first sync edge is awaited for up to 2 x break after the break's end (2 x break
;                   itself works on one of the two phases, 2 x break + 1 never)
;   sync intervals  |4 d - S| <= S >> 4, exact [2]: at 19200 bit/s an edge may be moved 325 cycles, not 326
;   sample point    within 2 cycles of the middle of the bit [2]: a data bit valid only in a window of +-2 cycles around the
;                   middle is read right (all ten bits of every byte, at 19.2, 20, 9.6, 2.4 and 1.2 kbit/s), one valid only in
;                   that window moved 3 cycles either way is not. So 7/16 T .. 9/16 T of 6.4.3 holds, and so does a window of
;                   0.47 T .. 0.53 T at those rates
;   response        starts floor(11 S / 8) + 5 cycles after the PID's falling edge [2] (11 T of the measured rate, plus the pad
;                   and synchroniser delay: one bit time after the PID, response space 1.002 bit at 19.2 kbit/s), bytes back to
;                   back, bit time = the master's to 0.02 % [2] at all 16 rates swept from 1 to 20.8 kbit/s (the quantisation of
;                   S / 8; the standard allows 2 %, FTOL_SYNC). Behind a transceiver whose TXD-to-bus and bus-to-RXD delays
;                   are 300 cycles (6 us) each, the start is 598 cycles later and the readback still compares right (20 and
;                   19.2 kbit/s)
;   master after the sync   a master whose PID / data bit time is off the sync-measured one by -4.95 % .. +5.53 % is still
;                   received, -5.05 % / +5.58 % is not [2] (measured at 19200 bit/s: -4.975 % / +5.559 %, the 9.5 T / 9 T
;                   of a 10-bit field; FTOL_SYNC asks for 2 %)
;   wake up         exactly the requested cycles (clamped), starting within 0.5 ms of the command
;   frames          a break may follow the last stop bit of a published or subscribed frame at once (inter-frame space 0)
;   spaces          response space, inter-byte spaces, sync-to-PID gaps: any, up to BUS_IDLE = 4 s (2.6.3); nodes do not check
;                   THeader_Maximum / TResponse_Maximum (2.3.2)
;
; LIMITS (not done, on purpose): master role, event-triggered and sporadic frames (the host can do them through the table),
; sleep state machine and wake up retry policy (150 .. 250 ms, 3 tries, 1.5 s: the host's), response_error signal (the host
; publishes it from FLAGS), diagnostic transport layer (frames 60 / 61 carry bytes; the transport protocol is the host's).
; A glitch that looks like a start bit is a framing error (the frame is abandoned). A header cut after its break is given up
; two break lengths after the break, one cut inside the sync field one break length after its last edge; a new header that
; starts inside that window is lost. A wake-up pulse from another node is not reported: one shorter than K is silent, one of
; K or more cycles (573 us at the default NOMT) is taken for a break and ends as a SYNC error (no sync field follows); the
; host learns of a wake-up from the transceiver. A bus stuck dominant blocks the node (and the wake-up command) for BUS_IDLE.
; The host writing FLAGS races the node's read-modify-write.
;
; TESTS: test_lin_model.py (the peer model against the standard's tables), test_lin_iss.py (exact bounds, sweeps, random
; frames against the reference slave, 53 mutants of this file all killed), test_fw_lin.py (the contract on the RTL).
.include "fw/lib/tempo.inc"

; ---------------- pins (a LIN transceiver's TXD/RXD interface) ----------------
.equ RXD,   PIN_UI3             ; ui_in[3] = pin 19: transceiver RXD, the bus level (own TXD included)
.equ TXM,   1<<PIN_UIO0         ; uio[0]: transceiver TXD, push-pull, recessive = 1
.equ TXCFG, S_TXEN | S_IDLE1 | (PIN_UIO0 << S_OUTPIN)       ; serializer 0: the response transmitter
.equ RXCFG, S_RXEN | (PIN_UI3 << S_INPIN)                    ; serializer 1: byte receiver and readback

; ---------------- build-time constants ----------------
.equ NOMT_DEFAULT, 2604         ; nominal bit time, clock cycles (19200 bit/s at 50 MHz); the host may patch V_NOMT
.equ TMIN,  2400                ; accepted measured bit times: 20.83 kbit/s ...
.equ TMAX,  52500               ; ... down to 952 bit/s (the LIN range is 1 to 20 kbit/s, 6.3)
.equ POLL,  25000               ; idle: wake up every 0.5 ms to look at the host FIFO
.equ IDLE_RST, 5000000          ; 100 ms without a falling edge: back to the nominal break threshold
.equ BUS_IDLE, 200000000        ; 4 s: bus inactivity (2.6.3), the longest wait inside a frame
.equ WK_MIN, 12500              ; wake up pulse 250 us ...
.equ WK_MAX, 250000             ; ... to 5 ms (2.6.2)
.equ CMD_WAKEUP, 1

; ---------------- memory (byte addresses) ----------------
.equ BUF,    0xC00              ; BUF[id*8 .. id*8+7]: data of frame id (published / last received)
.equ FTAB,   0xE00              ; FTAB[id]: [3:0] length (0 = not served), [4] publish, [5] enhanced checksum
.equ V_NOMT, 0xF00
.equ V_TBRK, 0xF04
.equ V_S,    0xF08
.equ V_P,    0xF0C
.equ V_HALF, 0xF10
.equ V_PID,  0xF14
.equ V_FLAGS,0xF18
.equ V_ID,   0xF1C
.equ V_N,    0xF20
.equ V_ENT,  0xF24
.equ V_EPID, 0xF28
.equ V_EDGE, 0xF2C
.equ V_BLEN, 0xF30
.equ V_CTX,  0xF34              ; 0: break hunt; 1: a break where the PID should be; 2 + k: where field k of a response should be
.equ V_SYN,  0xF40              ; five falling edge times of the sync field
.equ RXTMP,  0xF60              ; staging: response bytes and checksum
.equ CNT,    0xF80              ; counters, one word per status code

.equ ST_RXOK,   0
.equ ST_TXOK,   1
.equ ST_CHK,    2
.equ ST_FRAMING,3
.equ ST_SHORT,  4
.equ ST_BITERR, 5
.equ ST_SYNC,   6
.equ ST_PARITY, 7
.equ ST_PIDFRM, 8
.equ ST_WAKEUP, 9
.equ ST_IGN,    10
.equ ST_CMD,    11
.equ ST_DROP,   12
.equ ST_QUIET,  10              ; statuses from here on are only counted

; =========================================================================
start:  setp    TXM                      ; recessive first ...
        li      r1, TXM
        pincfg  r1                       ; ... then drive uio[0]
        li      r1, RXCFG
        scfg    1, r1
        li      r1, CNT
        li      r2, 16
clr:    sw      r0, [r1 + 0]
        addi    r1, r1, 4
        djnz    r2, clr
        sw      r0, [r0 + V_FLAGS]
        sw      r0, [r0 + V_CTX]
tbrk_nom:                                ; break threshold from the nominal bit time: 11 * NOMT
        lw      r1, [r0 + V_NOMT]
        slli    r2, r1, 3
        slli    r3, r1, 1
        add     r2, r2, r3
        add     r1, r1, r2
        sw      r1, [r0 + V_TBRK]

; ---- idle: wait for a falling edge; look at the host FIFO and the idle time on the way ----
hunt:   rdtime  r6                       ; r6 = last bus activity
        watch   RXD, W_FALL
huntk:  rdtime  r6                       ; r6 = last bus activity (the watcher is already armed and latching)
hw:     rdtime  r5
        li      r4, POLL
        add     r5, r5, r4
        waite   r2, r5                   ; r2 = time of the falling edge
        bto     poll
; ---- a falling edge at r2: the start of a break? ----
brk1:   watch   RXD, W_HIGH
        call    waithigh                 ; r3 = first cycle the line is high again
        bto     brk_no
        sub     r4, r3, r2               ; r4 = dominant time
        lw      r5, [r0 + V_TBRK]
        bltu    r4, r5, brk_no           ; shorter than 11 local bit times: not a break
        lw      r1, [r0 + V_CTX]
        sw      r0, [r0 + V_CTX]
        li      r5, 3
        bltu    r1, r5, brk_go           ; hunting, or the PID's place, or no field received yet
        sw      r3, [r0 + V_EDGE]        ; a break after >= 1 response field: the response was too short
        sw      r4, [r0 + V_BLEN]
        li      r1, ST_SHORT
        call    report
        lw      r3, [r0 + V_EDGE]
        lw      r4, [r0 + V_BLEN]
brk_go:
; ---- break: the sync field (5 falling edges, 2 bit times apart) ----
        watch   RXD, W_FALL
        li      r1, V_SYN
        li      r6, 5
        add     r2, r3, r4               ; first window: up to 2 x break after the break's end (2.3.2: THeader_Maximum slack)
sy1:    add     r5, r2, r4               ; the later edges: within one break length of the one before
        waite   r2, r5
        bto     sync_bad
        sw      r2, [r1 + 0]
        addi    r1, r1, 4
        djnz    r6, sy1
        watch   RXD, W_FALL              ; latch the PID's start bit while we calculate
        lw      r2, [r0 + V_SYN + 16]
        lw      r3, [r0 + V_SYN]
        sub     r2, r2, r3               ; r2 = S, eight bit times
        li      r3, 8*TMIN
        bltu    r2, r3, sync_bad
        li      r3, 8*TMAX
        bltu    r3, r2, sync_bad
        srli    r5, r2, 4                ; every interval within +-6.25 %: |4d - S| <= S/16
        li      r6, 4
        li      r1, V_SYN
sv1:    lw      r3, [r1 + 0]
        lw      r4, [r1 + 4]
        sub     r3, r4, r3
        slli    r3, r3, 2
        sub     r3, r3, r2
        bge     r3, r0, sv2
        neg     r3, r3
sv2:    bltu    r5, r3, sync_bad
        addi    r1, r1, 4
        djnz    r6, sv1
        sw      r2, [r0 + V_S]
        slli    r3, r2, 5                ; period in 24.8 fixed point: S/8 * 256
        sw      r3, [r0 + V_P]
        sper    0, r3                    ; the serializers take the bus bit time
        sper    1, r3
        srli    r3, r2, 4                ; half a bit time
        sw      r3, [r0 + V_HALF]
        mov     r1, r2
        call    x11
        srli    r1, r1, 3                ; 11 bit times: the break threshold of the next frame
        sw      r1, [r0 + V_TBRK]

; ---- protected identifier ----
        call    waitfall
        bto     hunt
        call    rxbyte                   ; r1 = byte, r5 = 0 ok / 1 framing / 2 break
        bnz     r5, hdr_bad
        sw      r1, [r0 + V_PID]
        sw      r2, [r0 + V_EPID]
        call    pidchk                   ; r6 = id, r3 = 0 if the two parity bits are right
        sw      r6, [r0 + V_ID]
        sw      r0, [r0 + V_N]
        bnz     r3, pid_parity
        slli    r3, r6, 2
        lw      r4, [r3 + FTAB]
        andi    r5, r4, 15               ; r5 = data length
        beq     r5, r0, ignore
        li      r3, 8
        bltu    r3, r5, ignore
        srli    r3, r6, 1
        li      r2, 30
        bne     r3, r2, nf1
        andi    r4, r4, 0xFFDF           ; identifiers 60 and 61 always use the classic checksum
nf1:    sw      r4, [r0 + V_ENT]
        sw      r5, [r0 + V_N]
        bbs     r4, 4, txf

; ---- subscribed frame: receive the data bytes and the checksum ----
        li      r6, 0
rxl:    call    waitfall
        bto     rx_quiet
        call    rxbyte
        bnz     r5, rx_bad
        lw      r3, [r0 + V_N]
        beq     r6, r3, rx_cs
        sb      r1, [r6 + RXTMP]
        addi    r6, r6, 1
        b       rxl
rx_cs:  mov     r6, r1                   ; the received checksum
        call    csinit
        lw      r5, [r0 + V_N]
        call    chksum
        bne     r3, r6, rx_cserr
        lw      r1, [r0 + V_ID]          ; valid: the data become visible
        slli    r1, r1, 3
        lw      r5, [r0 + V_N]
        li      r2, 0
cp1:    lb      r3, [r2 + RXTMP]
        add     r4, r1, r2
        sb      r3, [r4 + BUF]
        addi    r2, r2, 1
        bne     r2, r5, cp1
        li      r1, ST_RXOK
        call    report
        b       huntk
rx_cserr:
        li      r1, ST_CHK
        call    report
        b       huntk
rx_bad: li      r3, 2
        beq     r5, r3, rx_brk
        li      r1, ST_FRAMING
        call    report
        b       hunt
rx_brk: addi    r3, r6, 2                ; ten dominant samples: a break if it lasts 11 bit times, else a framing error
        sw      r3, [r0 + V_CTX]
        b       brk1
rx_quiet:
        beq     r6, r0, hunt
        li      r1, ST_SHORT
        call    report
        b       hunt

; ---- published frame: stage data + checksum, send with serializer 0, read back with serializer 1 ----
txf:    lw      r1, [r0 + V_ID]
        slli    r1, r1, 3
        li      r2, 0
st1:    add     r4, r1, r2
        lb      r3, [r4 + BUF]
        sb      r3, [r2 + RXTMP]
        addi    r2, r2, 1
        bne     r2, r5, st1
        call    csinit
        lw      r5, [r0 + V_N]
        call    chksum
        sb      r3, [r5 + RXTMP]
        lw      r1, [r0 + V_S]
        call    x11
        srli    r1, r1, 3                ; 11 bit times after the PID's start bit = its end + 1 bit
        lw      r3, [r0 + V_EPID]
        add     r6, r3, r1               ; r6 = start of the first response byte
        li      r1, TXCFG
        scfg    0, r1
        sstart  0, r6
        lw      r1, [r0 + V_HALF]
        add     r1, r6, r1
        sstart  1, r1                    ; read back in the middle of each bit
        li      r4, 0
txl:    lb      r1, [r4 + RXTMP]
        ori     r1, r1, 0x100            ; stop bit
        slli    r1, r1, 1                ; start bit
        mov     r3, r1
        sout    0, r1, 10
        sin     r2, 1, 10                ; the same ten bits as the bus carried them
        bne     r2, r3, tx_bit
        addi    r4, r4, 1
        bge     r5, r4, txl              ; N data bytes and the checksum
        watch   RXD, W_FALL              ; the next break may follow the last stop bit at once
tx_wt:  sstat   r1, 0
        bbs     r1, SS_TXBUSY, tx_wt
        sstop   0
        sstop   1
        li      r1, ST_TXOK
        call    report
        b       huntk
tx_bit: sstop   0                        ; readback mismatch: abort
        sstop   1
        li      r1, ST_BITERR
        call    report
        b       hunt

; ---- header and frame rejects ----
hdr_bad:
        li      r3, 2
        bne     r5, r3, hb1
        li      r3, 1                    ; a break where the PID should be, if it lasts 11 bit times
        sw      r3, [r0 + V_CTX]
        b       brk1
hb1:    sw      r0, [r0 + V_ID]
        li      r1, ST_PIDFRM
        call    report
        b       hunt
brk_no: lw      r1, [r0 + V_CTX]         ; not a break after all
        sw      r0, [r0 + V_CTX]
        beq     r1, r0, hunt
        li      r3, 1
        beq     r1, r3, hb1
        li      r1, ST_FRAMING           ; a response field of eight dominant bits and a dominant stop bit
        call    report
        b       hunt
sync_bad:
        sw      r0, [r0 + V_ID]
        sw      r0, [r0 + V_N]
        li      r1, ST_SYNC
        call    report
        b       hunt
pid_parity:
        li      r1, ST_PARITY
        call    report
        b       hunt
ignore: li      r1, ST_IGN
        call    report
        b       hunt

; ---- host commands, idle housekeeping ----
poll:   popnb   r1
        bto     pidle
        srli    r3, r1, 24
        li      r4, CMD_WAKEUP
        bne     r3, r4, pbad
        slli    r1, r1, 8
        srli    r1, r1, 8                ; pulse width, cycles
        li      r3, WK_MIN
        bgeu    r1, r3, pw1
        mov     r1, r3
pw1:    li      r3, WK_MAX
        bgeu    r3, r1, pw2
        mov     r1, r3
pw2:    rdtime  r2
        addi    r2, r2, 32
        clrpt   r2, TXM                  ; TXD dominant at r2 ...
        add     r3, r2, r1
        setpt   r3, TXM                  ; ... recessive again r1 cycles later
        waitt   r3, 16
        sw      r0, [r0 + V_ID]
        sw      r0, [r0 + V_N]
        li      r1, ST_WAKEUP
        call    report
        b       hunt
pbad:   li      r1, ST_CMD
        call    report
        b       hw
pidle:  rdtime  r1
        sub     r1, r1, r6
        li      r2, IDLE_RST
        bltu    r1, r2, hw
        lw      r1, [r0 + V_NOMT]        ; 100 ms idle: back to 11 * NOMT; the watcher is not re-armed (a latched edge stays)
        call    x11
        sw      r1, [r0 + V_TBRK]
        b       huntk

; =========================================================================
; subroutines (return with r7)
; =========================================================================
; waitfall: r2 = time of the next falling edge; TO = 1 after BUS_IDLE without one
waitfall:
        rdtime  r5
        li      r4, BUS_IDLE
        add     r5, r5, r4
        waite   r2, r5
        ret
; waithigh: r3 = first cycle with the line high; TO = 1 after BUS_IDLE
waithigh:
        rdtime  r5
        li      r4, BUS_IDLE
        add     r5, r5, r4
        waite   r3, r5
        ret
; rxbyte: r2 = falling edge of a start bit. Samples ten bits at the middle of each bit time.
;   r1 = data byte; r5 = 0 ok, 1 framing error (start/stop), 2 all ten samples dominant (a break)
rxbyte: lw      r3, [r0 + V_HALF]
        add     r3, r3, r2
        sstart  1, r3
        sin     r1, 1, 10
        sstop   1
        watch   RXD, W_FALL              ; latch the next field's start bit
        beq     r1, r0, rxb_brk
        andi    r3, r1, 1
        bnz     r3, rxb_fe
        bbc     r1, 9, rxb_fe
        srli    r1, r1, 1
        andi    r1, r1, 0xFF
        li      r5, 0
        ret
rxb_fe: srli    r1, r1, 1
        andi    r1, r1, 0xFF
        li      r5, 1
        ret
rxb_brk:
        li      r5, 2
        ret
; pidchk: r1 = protected identifier byte. r6 = frame id; r3 = 0 when P0 = ID0^ID1^ID2^ID4 and
;   P1 = ~(ID1^ID3^ID4^ID5) (2.3.1.3) match bits 6 and 7 (clobbers r4, r5)
pidchk: andi    r6, r1, 0x3F
        andi    r3, r6, 0x17
        srli    r4, r3, 4
        xor     r3, r3, r4
        srli    r4, r3, 2
        xor     r3, r3, r4
        srli    r4, r3, 1
        xor     r3, r3, r4
        andi    r3, r3, 1                ; P0
        slli    r5, r3, 6
        or      r5, r5, r6
        andi    r3, r6, 0x3A
        srli    r4, r3, 4
        xor     r3, r3, r4
        srli    r4, r3, 2
        xor     r3, r3, r4
        srli    r4, r3, 1
        xor     r3, r3, r4
        andi    r3, r3, 1
        xori    r3, r3, 1                ; P1
        slli    r3, r3, 7
        or      r5, r5, r3               ; the protected identifier it should be
        xor     r3, r5, r1
        ret
; x11: r1 = 11 * r1 (clobbers r2, r3)
x11:    slli    r2, r1, 3
        slli    r3, r1, 1
        add     r2, r2, r3
        add     r1, r1, r2
        ret
; csinit: r3 = initial checksum sum: the PID for an enhanced checksum, else 0 (clobbers r4)
csinit: lw      r4, [r0 + V_ENT]
        li      r3, 0
        bbc     r4, 5, ci1
        lw      r3, [r0 + V_PID]
ci1:    ret
; chksum: r3 = initial sum, r5 = byte count. Adds RXTMP[0..r5-1] with end-around carry; r3 = inverted sum
;   (clobbers r2, r4)
chksum: li      r2, 0
cs1:    bge     r2, r5, cs2
        lb      r4, [r2 + RXTMP]
        add     r3, r3, r4
        srli    r4, r3, 8
        andi    r3, r3, 0xFF
        add     r3, r3, r4
        addi    r2, r2, 1
        b       cs1
cs2:    xori    r3, r3, 0xFF
        ret
; report: r1 = status. Counts it; below ST_QUIET also pushes {N << 12 | status << 8 | id} (non-blocking)
report: slli    r2, r1, 2
        lw      r3, [r2 + CNT]
        addi    r3, r3, 1
        sw      r3, [r2 + CNT]
        lw      r4, [r0 + V_FLAGS]
        li      r3, 2
        bgeu    r1, r3, rp1
        ori     r4, r4, 1                ; successful_transfer
        b       rp3
rp1:    li      r3, 6
        bgeu    r1, r3, rp3
        ori     r4, r4, 2                ; error_in_response
rp3:    sw      r4, [r0 + V_FLAGS]
        li      r3, ST_QUIET
        bgeu    r1, r3, rp4
        lw      r3, [r0 + V_ID]
        slli    r4, r1, 8
        or      r3, r3, r4
        lw      r4, [r0 + V_N]
        slli    r4, r4, 12
        or      r3, r3, r4
        pushnb  r3
        bnto    rp4
        lw      r3, [r0 + CNT + 4*ST_DROP]
        addi    r3, r3, 1
        sw      r3, [r0 + CNT + 4*ST_DROP]
rp4:    ret

; =========================================================================
; image defaults (the host overwrites them through the host port)
; =========================================================================
.org BUF/4 + 2*2                         ; BUF[2*8]: published data of frame 0x02
.byte 0x11, 0x22, 0x33, 0x44
.org BUF/4 + 61*2                        ; BUF[61*8]: slave response frame 0x3D
.byte 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7
.org FTAB/4 + 1
.word 0x22, 0x34                         ; 0x01 subscribe 2 bytes enhanced; 0x02 publish 4 bytes enhanced
.org FTAB/4 + 60
.word 0x08, 0x18                         ; 0x3C master request subscribe 8; 0x3D slave response publish 8 (classic)
.org V_NOMT/4
.word NOMT_DEFAULT
