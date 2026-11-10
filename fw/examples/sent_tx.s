; sent_tx.s -- SAE J2716 SENT transmitter (the sensor side): calibration / synchronisation pulse, status and communication
; nibble, 1 to 6 data nibbles, CRC nibble and an optional pause pulse, each pulse a falling edge, LOW ticks low and high for the
; rest, its length in clock ticks the value; the tick is chosen by the host and need not be a whole number of clock cycles.
; Thread 0 only; the SENT line on uo_out[2] (pin 10, POUT[10]).
;
; POST-FREEZE WORK, 2026-11-10. The RTL is unchanged since the v0.3-signoff tag (42399f0, 2026-09-21); this firmware, its
; independent peer model test/tempo_tb/models/sent.py and its tests (test/tempo_tb/tests/test_sent_model.py,
; test/tempo_tb/tests/test_sent_iss.py, test/system/test_fw_sent.py) were added afterwards, with no change to src/, the ISA, the
; assembler or the ISS.  SENT is not in the PRD; docs/RESEARCH.md listed it as not built.
;
; WHY SENT. Here time is the data: a nibble is the time from one falling edge to the next, 12 + value ticks, and a receiver
; learns the tick from the 56-tick calibration pulse of every message. On TEMPO every edge is a timed pin write (CLRPT at the
; cursor, SETPT LOW ticks later, ISA.md 4.5), and the cursor is kept in 24.8 fixed point, the format SPER takes, so a tick of
; 172.5 cycles (3.45 us) or a sensor clock 20 % off nominal is sent exactly. The CRC-4 runs on the CRC unit. 202 words of code.
;
; THE PROTOCOL (as test/tempo_tb/models/sent.py has it: SAE J2716 itself was not available, the numbers come from vendor
; application notes that cite it; the model lists them and their disputes)
;   message   sync 56 ticks, status 12 + s, data D1 .. Dn 12 + d each (n = 1..6, D1 first), CRC 12 + c, optional pause; the next
;             message's sync fall ends the last pulse, with no gap
;   pulse     a falling edge, low LOW ticks (default 5; the sources say five or more), high for the rest
;   CRC       x^4 + x^3 + x^2 + 1, seed 0101, over the data nibbles only; the recommended method of J2716 2010 (one zero nibble
;             after the data) by default, the legacy one of 2008, or a nibble the host supplies
;   tick      3 .. 90 us nominal, the transmitter's clock within +/-20 %: TICK is taken from 2.4 us .. 108 us
;   pause     12 .. 768 ticks, either fixed or set per message so that every message is F ticks long
; The CRC unit computes x^4 R(x) mod G for a register R that starts at its seed and takes each nibble in at the bottom
; (ISA.md 4.8, the direct algorithm), so seed 3 = 0101 x^4 mod G gives exactly the recommended CRC; the legacy CRC is the
; recommended one times x^-4 = x^3 mod G (G = (x+1)(x^3+x+1), x^7 = 1), i.e. three more zero bits through the unit.
;
; PINS   SENT  uo_out[2] (pin 10): push-pull, idle high, to the line driver (the 5 V level, slopes and filter are the driver's);
;        nothing else is touched: no PINCFG, no serializer, no other pin. Thread 1 is not used and not disturbed.
;
; MEMORY (byte addresses; the code occupies 0x000-0x327; the host writes 0xF00-0xF10 before or while the thread runs: they
; are read before every message, at the points given under "config" below)
;   0xF00 TICK   tick, 24.8 cycles (default 150 x 256 = 3 us); clamped to 120 x 256 .. 5400 x 256
;   0xF04 NDATA  data nibbles per message, 1..6 (default 6)        0xF08 LOW  low ticks of every pulse, 5..11 (default 5)
;   0xF0C PAUSE  0: no pause pulse (default); 12..768: a pause of that many ticks; 0x8000 | F: every message F ticks long, the
;                pause being F less the rest of the message, clamped to 12..768
;   0xF10 MODE   [1:0] CRC 0 recommended (default), 1 legacy, 2 or 3 the host's nibble; [4] 1 repeat (default), 0 one-shot
;   0xF20-0xF38  the words in force, scratch.  Counters, zeroed at the start of every transmission (SRAM survives a chip
;   reset): 0xF40 messages sent, 0xF44 messages repeated, 0xF48 configuration fields clamped (once per field per configuration
;   read), 0xF4C constant-length pauses clamped to 12 or 768
;
; HOST PORT. H2C: one word per message: [3:0] the status nibble (its bits 2 and 3 carry the slow serial channel, which the host
; composes message by message), [4k+3:4k] data nibble k (k = 1..n, D1 first on the wire), and in MODE 2 the CRC nibble in the
; four bits above Dn. The first word has no deadline (the thread waits in POP); after that the next word is looked for at the
; feed point of every message: repeat mode sends the last message again when there is none (a sensor transmits without pause),
; one-shot mode ends the transmission (a last falling edge so that the last pulse has its length, then HALT 0; a bare CTRL.run
; starts the next transmission). C2H is not used.
;
; TIMING CONTRACT (50 MHz; s = 0 or 1, the slot phase of the CTRL write; every number measured on the ISS (test_sent_iss.py) and
; the RTL (test_fw_sent.py); [2] = held from both sides)
;   grid       t0 = the pad cycle of a transmission's first sync fall, A = the exact time since t0 in 1/256 cycle (A += p x TICK
;              after each pulse of p ticks, with the TICK in force for that message): every falling edge is on the pad at
;              t0 + floor(A / 256) and every rising edge at t0 + floor((A + LOW x TICK) / 256), exactly, at every TICK; so an
;              edge is within one cycle of its exact time and the error never accumulates, across messages and configuration
;              changes (ISS: 8 ticks from 2.4 us .. 108 us and random streams; RTL: 2.4, 3, 3.45 and 108 us)
;   first      the first sync fall is on the pad 286 + s cycles after the CTRL write when the word was queued before the run or
;              arrives within 27 + s cycles of it, and 259-260 cycles after a word that arrives later, in every configuration
;              (the RDTIME that sets the cursor comes before the configuration is read)
;   feed       a word in H2C 47 cycles before the pad shows a message's sync fall is sent in that message; at 45 cycles it is
;              not (the last message repeats, or a one-shot transmission ends); at 46 it is sent exactly when that fall is an
;              odd number of cycles after the transmission's first sync fall (the thread issues every other cycle), which
;              at 3 us (150 cycles per tick) is never [2] (ISS at seven ticks; RTL at 150 and 151 cycles per tick, to the
;              cycle)
;   end        one-shot: the terminating fall at the end of the last pulse, LOW ticks low, and HALT on the IRQ pad 4 cycles
;              after the terminating rise
;   config     the five words are copied together CFGLEAD = 320 cycles before each message's sync fall (and before a one-shot
;              end): TICK, NDATA, LOW, PAUSE and MODE are read 315, 307, 299, 291 and 283 cycles before the pad shows that
;              fall; a write that lands that long before it applies from that message, two cycles later from the next, and
;              one cycle later as the feed boundary does (from that message exactly when the fall is odd) [2]; the first
;              message's are read right after its word is taken. A field out of range is clamped and counted
;   LATE       never set by a run; thread 1 and host-port traffic do not move an edge
;   headroom   not contract: with the worst words (the last data nibble and the CRC both 0) and no pause the code itself keeps
;              the grid and LATE clear down to 12 cycles per tick at LOW 5 and 20 at LOW 11 (a build with TICK_MIN lowered),
;              against the clamp's 120
;
; LIMITS (not done, on purpose): the slow serial channel is the host's (bits 2 and 3 of each status nibble; a repeated message
; repeats them); no receiver (ECU side); a CRC that covers the status nibble (some sensors) only through MODE 2; one output pin;
; the electrical layer is the line driver's; the chip's own clock error adds to the tick.
;
; TESTS: test_sent_model.py (the peer model against the sources), test_sent_iss.py (the grid at eight ticks, every mode, the
; exact feed boundary, clamps, random streams, mutants of this file all killed), test_fw_sent.py (the contract on the RTL).
.include "fw/lib/tempo.inc"

; ---------------- pins ----------------
.equ PIN_M, 1<<PIN_UO2          ; uo_out[2]: the SENT line (to the line driver), idle high

; ---------------- protocol (SAE J2716) ----------------
.equ SYNC_T, 56                 ; calibration / synchronisation pulse, ticks
.equ NIB0_T, 12                 ; a nibble pulse is 12 + value ticks
.equ CRC_POLY, 0xD              ; x^4 + x^3 + x^2 + 1 without its top bit
.equ CRC_SEED, 3                ; seed 0101 times x^4 mod the polynomial: the CRC unit then gives the recommended CRC

; ---------------- build-time constants ----------------
.equ TICK_DEF, 150*256          ; 3.00 us at 50 MHz, 24.8 fixed point cycles
.equ TICK_MIN, 120*256          ; 2.4 us = 3 us - 20 %
.equ TICK_MAX, 5400*256         ; 108 us = 90 us + 20 %
.equ LOW_MIN, 5                 ; low part of a pulse, ticks: at least 5 ...
.equ LOW_MAX, 11                ; ... and at least one tick less than the shortest pulse (12)
.equ NDATA_MAX, 6
.equ PAUSE_MIN, 12
.equ PAUSE_MAX, 768
.equ START, 256                 ; first message: its sync fall START cycles after the RDTIME that follows the first POP
.equ CFGLEAD, 320               ; the configuration is taken CFGLEAD cycles before a message's sync fall
.equ FEED, 48                   ; the next word is taken FEED cycles before a message's sync fall

; ---------------- memory (byte addresses) ----------------
.equ V_TICK,  0xF00             ; host: tick, 24.8 cycles
.equ V_NDATA, 0xF04             ; host: data nibbles per message, 1..6
.equ V_LOW,   0xF08             ; host: low ticks of every pulse, 5..11
.equ V_PAUSE, 0xF0C             ; host: 0 no pause pulse; 12..768 fixed pause ticks; 0x8000 | F constant message length F ticks
.equ V_MODE,  0xF10             ; host: [1:0] CRC 0 recommended, 1 legacy, 2 or 3 the host's nibble; [4] 1 repeat, 0 end
.equ V_TQ,    0xF20             ; in force: tick (24.8)
.equ V_LQ,    0xF24             ; in force: low time (24.8)
.equ V_N,     0xF28             ; in force: data nibbles
.equ V_PS,    0xF2C             ; in force: pause word
.equ V_MD,    0xF30             ; in force: mode
.equ V_K,     0xF34             ; scratch: nibbles left
.equ V_CRC,   0xF38             ; the CRC nibble of the message on the wire
.equ CNT_MSG, 0xF40             ; messages sent
.equ CNT_REP, 0xF44             ; messages repeated (no new word at the feed point)
.equ CNT_CLAMP, 0xF48           ; configuration fields clamped (counted once per field per message)
.equ CNT_PCLAMP, 0xF4C          ; constant-length pauses clamped to 12 / 768 ticks

; =========================================================================
start:  setp    PIN_M                    ; the line idles high (POUT resets to 0)
        sw      r0, [r0 + CNT_MSG]       ; the counters count this transmission (SRAM survives a chip reset)
        sw      r0, [r0 + CNT_REP]
        sw      r0, [r0 + CNT_CLAMP]
        sw      r0, [r0 + CNT_PCLAMP]
        li      r1, 3
        crccfg  r1                       ; CRC width 4, MSB first
        li      r1, CRC_POLY
        crcpoly r1
        pop     r5                       ; the first message word: no deadline
        rdtime  r3
        call    config
        addi    r3, r3, START            ; r3 = the cursor (integer cycles) ...
        li      r6, 0                    ; ... and r6 its fraction (1/256 cycle)
        b       go
msg:    li      r2, CFGLEAD
        sub     r2, r3, r2
        waitt   r2, 0                    ; CFGLEAD cycles before this message's sync fall: take the configuration
        call    config                   ; the configuration in force from this message's sync fall on
        li      r2, FEED
        sub     r2, r3, r2
        waitt   r2, 0                    ; FEED cycles before this message's sync fall: is there a new word?
        popnb   r1
        bto     nonew
        mov     r5, r1
        b       go
nonew:  lw      r2, [r0 + V_MD]
        bbc     r2, 4, finish            ; one-shot: the transmission ends
        lw      r2, [r0 + CNT_REP]       ; repeat the last message
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_REP]
go:     li      r1, SYNC_T
        call    pulse                    ; calibration / synchronisation pulse
        andi    r1, r5, 15
        addi    r1, r1, NIB0_T
        call    pulse                    ; status and communication nibble
        li      r1, CRC_SEED
        crcinit r1
        srli    r4, r5, 4                ; r4 = D1 in bits 3:0
        lw      r1, [r0 + V_N]
        sw      r1, [r0 + V_K]
dl:     andi    r1, r4, 15
        crcfeed r1, 4                    ; the CRC covers the data nibbles only
        addi    r1, r1, NIB0_T
        call    pulse                    ; data nibble
        srli    r4, r4, 4
        lw      r1, [r0 + V_K]
        addi    r1, r1, -1
        sw      r1, [r0 + V_K]
        bnz     r1, dl
        lw      r2, [r0 + V_MD]
        andi    r2, r2, 3
        bnz     r2, crc1
        crcrd   r1                       ; recommended (J2716 2010): seed, data nibbles, one zero nibble
        b       crc3
crc1:   li      r1, 1
        bne     r2, r1, crc2
        crcfeed r0, 3                    ; legacy: the recommended value times x^3 (= x^-4 mod the polynomial)
        crcrd   r1
        b       crc3
crc2:   andi    r1, r4, 15               ; the host's nibble: the one above Dn
crc3:   sw      r1, [r0 + V_CRC]
        addi    r1, r1, NIB0_T
        call    pulse                    ; CRC nibble
        lw      r2, [r0 + V_PS]
        bz      r2, mend
        bbc     r2, 15, pfix
        andi    r1, r2, 0x7FFF           ; constant message length F: pause = F - the ticks of this message
        addi    r1, r1, -(SYNC_T + 2*NIB0_T)
        lw      r2, [r0 + V_CRC]
        sub     r1, r1, r2
        andi    r2, r5, 15
        sub     r1, r1, r2               ; the status nibble
        srli    r4, r5, 4
        lw      r2, [r0 + V_N]
        sw      r2, [r0 + V_K]
ps1:    andi    r2, r4, 15
        sub     r1, r1, r2
        addi    r1, r1, -NIB0_T          ; each data nibble
        srli    r4, r4, 4
        lw      r2, [r0 + V_K]
        addi    r2, r2, -1
        sw      r2, [r0 + V_K]
        bnz     r2, ps1
        li      r2, PAUSE_MIN
        bge     r1, r2, ps2
        mov     r1, r2
        lw      r2, [r0 + CNT_PCLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_PCLAMP]
ps2:    li      r2, PAUSE_MAX
        bge     r2, r1, pcall
        mov     r1, r2
        lw      r2, [r0 + CNT_PCLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_PCLAMP]
        b       pcall
pfix:   mov     r1, r2                   ; a fixed pause (clamped by config)
pcall:  call    pulse                    ; pause pulse
mend:   lw      r2, [r0 + CNT_MSG]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_MSG]
        b       msg
finish: li      r1, 0
        call    pulse                    ; a last falling edge ends the last pulse; low LOW ticks, then high
        lw      r2, [r0 + V_LQ]
        add     r2, r2, r6
        srli    r2, r2, 8
        add     r2, r2, r3
        waitt   r2, 2                    ; the rise is on the pad
        halt    0
        b       start

; =========================================================================
; pulse: r1 = length in ticks (0..1023). Falling edge at the cursor (r3, fraction r6), rising edge LOW ticks later, then
;   the cursor moves on by r1 ticks; every edge is floor() of its exact 24.8 time. Clobbers r1, r2.
pulse:  clrpt   r3, PIN_M
        lw      r2, [r0 + V_LQ]
        add     r2, r2, r6
        srli    r2, r2, 8
        add     r2, r2, r3
        setpt   r2, PIN_M
        lw      r2, [r0 + V_TQ]          ; r6 += r1 * tick, shift and add
pm:     bbc     r1, 0, pm1
        add     r6, r6, r2
pm1:    slli    r2, r2, 1
        srli    r1, r1, 1
        bnz     r1, pm
        srli    r2, r6, 8
        add     r3, r3, r2
        andi    r6, r6, 0xFF
        ret

; config: the host's words, clamped, into the words in force (V_TQ, V_LQ, V_N, V_PS, V_MD). Clobbers r1, r2, r4.
config: lw      r1, [r0 + V_TICK]        ; the host's five words, copied in one go (32 cycles), then clamped in place
        sw      r1, [r0 + V_TQ]
        lw      r1, [r0 + V_NDATA]
        sw      r1, [r0 + V_N]
        lw      r1, [r0 + V_LOW]
        sw      r1, [r0 + V_K]
        lw      r1, [r0 + V_PAUSE]
        sw      r1, [r0 + V_PS]
        lw      r1, [r0 + V_MODE]
        sw      r1, [r0 + V_MD]
        lw      r1, [r0 + V_TQ]
        li      r2, TICK_MIN
        bgeu    r1, r2, cf1
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf1:    li      r2, TICK_MAX
        bgeu    r2, r1, cf2
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf2:    sw      r1, [r0 + V_TQ]
        lw      r2, [r0 + V_K]           ; low ticks
        li      r4, LOW_MIN
        bgeu    r2, r4, cf3
        mov     r2, r4
        lw      r4, [r0 + CNT_CLAMP]
        addi    r4, r4, 1
        sw      r4, [r0 + CNT_CLAMP]
cf3:    li      r4, LOW_MAX
        bgeu    r4, r2, cf4
        mov     r2, r4
        lw      r4, [r0 + CNT_CLAMP]
        addi    r4, r4, 1
        sw      r4, [r0 + CNT_CLAMP]
cf4:    li      r4, 0                    ; V_LQ = low * tick
cf5:    add     r4, r4, r1
        djnz    r2, cf5
        sw      r4, [r0 + V_LQ]
        lw      r1, [r0 + V_N]
        li      r2, 1
        bgeu    r1, r2, cf6
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf6:    li      r2, NDATA_MAX
        bgeu    r2, r1, cf7
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf7:    sw      r1, [r0 + V_N]
        lw      r1, [r0 + V_PS]
        andi    r1, r1, 0xFFFF
        bz      r1, cf10                 ; no pause pulse
        bbs     r1, 15, cf10             ; constant length: clamped per message
        li      r2, PAUSE_MIN            ; a fixed pause, 12..768 ticks
        bgeu    r1, r2, cf8
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf8:    li      r2, PAUSE_MAX
        bgeu    r2, r1, cf10
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cf10:   sw      r1, [r0 + V_PS]
        ret

; =========================================================================
; image defaults (the host overwrites them through the host port)
; =========================================================================
.org V_TICK/4
.word TICK_DEF, 6, 5, 0, 0x10           ; 3 us, six data nibbles, low 5 ticks, no pause, recommended CRC, repeat
