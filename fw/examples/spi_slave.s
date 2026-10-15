; spi_slave.s -- CS-aware SPI target (slave) on the uio pins: modes 0-3, either bit order, one thread.
; Pins: CS = uio[0], MOSI = uio[1], MISO = uio[2] (driven ONLY while CS is low), SCK = uio[3].
; uo_out[7] (pin 15) is the receiver's park clock: it idles at CPOL and pulses only to finish a byte that CS cut
; short.  Leave it unconnected.  Units: SER0 = receiver, SER1 = transmitter.  Thread 1 is free, see below.
;
; Host protocol (byte addresses; the host uses PUSH/POP and WRITE_MEM/READ_MEM):
;   H2C word 0, once: config c[0] = CPOL, c[1] = CPHA, c[2] = MSB first.  Push it, then run thread 0.
;     (A new mode needs a thread reset, a reload or rerun from word 0 and a new config word.)
;   TXBUF 0x400..0x43F  byte i of every frame sends TXBUF[i & 63]: byte 0 is read when CS falls, byte i+1
;                       while byte i is on the wire.  Reset-filled with 0xFF.
;   RXBUF 0x440..0x47F  received byte i of a frame lands in RXBUF[i & 63].  Read it before the next frame.
;   C2H  one token per frame, pushed after CS rises (PUSHNB: dropped when C2H is full; RXBUF is authoritative):
;        [15:0] full bytes received     [18:16] bits of an unfinished last byte, discarded (0..7)
;        [21] tx_underrun: a TX byte was queued late (MISO after it is not valid; only above the rate limit)
;        [22] late: a frame began before the target had re-armed (CS high time below the limit).  The frame
;             is skipped whole (MISO stays released, nothing is stored) and this token, with no data, reports it
; One frame = one CS-low interval: CS fall restarts the byte framing, CS rise ends the frame and drops a partial
; byte.  SCK edges while CS is high are ignored (a shared bus is fine); MISO is high-Z while CS is high.
;
; Timing contract, cycles of the 50 MHz clock (measured on the ISS and the RTL; test/tempo_tb/tests/
; test_spi_target_iss.py and test/system/test_fw_spi.py hold every number):
;   SCK period         >= 8 (6.25 MHz) if the master needs <= 1 cycle of MISO set-up, >= 10 (5 MHz, recommended)
;                      for <= 2: MISO changes 3 cycles after the SCK edge that drives it (margin = P/2 - 3).
;   CS fall -> first SCK edge   >= 20 (needs 16 for CPHA 0, 12 for CPHA 1)
;   CS high between frames      >= 100 after a whole number of bytes, >= 170 after a frame cut mid-byte
;                               (needs 78 / 146).  A frame that starts earlier is skipped and reported (bit 22);
;                               below ~30 cycles of CS high a frame can be lost without a token.
;   MISO               driven 14-15 cycles after CS falls, released <= 32 cycles after CS rises
;
; Why two units: SIN arms a receiver only on a thread's first attempt and then blocks until a word is complete,
; and SSTOP disarms it, so a receiver that is stopped at CS rise could only be re-armed by a SIN that may never
; return.  The receiver is therefore armed ONCE at boot (in timeline mode, where 8 boundaries complete the arming
; SIN in bounded time) and never stopped: between frames its clock pin is switched to the park pin (SCK is then
; ignored) and a partial byte is completed by pulsing the park pin.  The transmitter has no arming, so it is the
; unit that is stopped (flushed) at every CS rise and restarted at every CS fall.
; Thread 1 is free for other firmware that leaves alone: SER0/SER1, pins uio0-3 and uo_out[7], the uio direction
; register (PINCFG writes all of it: no PINCFG in thread 1, its outputs go on uo_out[6:2]), H2C/C2H and 0x400-0x48F.
.include "fw/lib/tempo.inc"
.equ MISO_M,    1 << PIN_UIO2
.equ PARK_PIN,  PIN_UO7
.equ PARK_M,    1 << PARK_PIN
.equ CS_LOW_W,  W_EN | (W_LOW << 5) | PIN_UIO0     ; WATCH: CS low (level)
.equ CS_HIGH_W, W_EN | (W_HIGH << 5) | PIN_UIO0    ; WATCH: CS high (level, latched: a short rise is not missed)
.equ CS_HIGH_P, (W_HIGH << 5) | PIN_UIO0           ; WAITP: CS high
.equ TS_PEND,   3                                  ; RDSTAT bit 3 = watcher pending
.equ TXBUF,     0x400
.equ RXBUF,     0x440
.equ M_LIVE,    0x480                              ; SER0 config, clock = SCK
.equ M_PARK,    0x484                              ; SER0 config, clock = park pin
.equ M_TXCFG,   0x488                              ; SER1 config

        pop     r1                      ; config
        li      r4, S_RXEN | S_CLKSRC_EXT | (PIN_UIO1 << S_INPIN) | (PIN_UIO3 << S_CLKPIN)
        li      r5, S_TXEN | S_CLKSRC_EXT | (PIN_UIO2 << S_OUTPIN) | (PIN_UIO3 << S_CLKPIN)
        li      r3, 0
        bbc     r1, 0, b_nocpol
        lui     r2, %hi(S_CPOL)
        or      r3, r3, r2
b_nocpol:
        bbc     r1, 1, b_nocpha
        lui     r2, %hi(S_CPHA)
        or      r3, r3, r2
b_nocpha:
        bbc     r1, 2, b_nomsb
        lui     r2, %hi(S_MSB)
        or      r3, r3, r2
b_nomsb:
        or      r4, r4, r3
        or      r5, r5, r3
        sw      r4, [r0 + M_LIVE]
        sw      r5, [r0 + M_TXCFG]
        addi    r4, r4, (PARK_PIN - PIN_UIO3) << S_CLKPIN
        sw      r4, [r0 + M_PARK]
        outpb   r1, PARK_M              ; park pin idles at CPOL (config bit 0)
        li      r1, -1
        li      r6, 60
b_fill: sw      r1, [r6 + TXBUF]        ; TXBUF = 0xFF x 64
        addi    r6, r6, -4
        bge     r6, r0, b_fill
        pincfg  r0                      ; (a restart: nothing driven, both units stopped)
        sstop   1
        sstop   0
        ; arm the receiver once, in timeline mode, with the park pin as its (unused) clock pin
        lui     r2, %hi(S_CLKSRC_EXT)
        xor     r2, r4, r2
        scfg    0, r2
        li      r2, 8 << 8              ; 8 cycles per bit
        sper    0, r2
        rdtime  r2
        addi    r2, r2, 8
        sstart  0, r2
        sin     r0, 0, 8                ; arms; completes after 8 boundaries (~72 cycles)
        scfg    0, r4                   ; slave mode on the park pin: frozen before the next boundary (8 cycles)
        mov     r7, r4
        jal     r4, scrub               ; (defensive: byte aligned, nothing waiting)
        waitp   r0, r0, CS_HIGH_P       ; start outside a frame
        watch   CS_LOW_W
        b       rearm

; ---- a frame: r3 token flags, r4 next TX index, r5 bytes received, r7 receiver park config
poll:   rdstat  r6
        bbs     r6, TS_PEND, fend       ; CS rose
        sstat   r1, 0
        bbs     r1, SS_RXVALID, take
        sstat   r2, 1
        bbs     r2, SS_HOLDFULL, poll
        andi    r2, r4, 63              ; holding register free: queue the next TX byte
        lb      r2, [r2 + TXBUF]
        sout    1, r2, 8                ; non-blocking: the holding register is free
        addi    r4, r4, 1
        b       poll
take:   sin     r1, 0, 8                ; valid: does not block
        andi    r2, r5, 63
        sb      r1, [r2 + RXBUF]
        addi    r5, r5, 1
        b       poll

; ---- CS rose
fend:   pincfg  r0                      ; MISO released
        watch   CS_LOW_W                ; latch the next CS fall from now on (level: even if CS is low already)
        scfg    0, r7                   ; receiver frozen: clocked by the park pin, SCK ignored from here on
        sstat   r2, 1
        sstop   1                       ; transmitter flushed (shifter and holding register)
        bbc     r2, SS_UNDERRUN, f_last
        lui     r6, 0x20                ; tx_underrun -> token bit 21
        or      r3, r3, r6
f_last: sstat   r1, 0
        bbs     r1, SS_RXVALID, f_byte  ; a byte that completed before CS rose
        bfe     r2, r1, 16, 8           ; rx_bits_left (8 = byte aligned)
        li      r6, 8
        sub     r2, r6, r2
        andi    r2, r2, 7               ; bits of an unfinished byte
        bz      r2, f_tok
        slli    r6, r2, 16
        or      r3, r3, r6
        jal     r4, scrub               ; finish the byte from the park pin and drop it
f_tok:  andi    r2, r5, 0xFFFF
        or      r3, r3, r2
        pushnb  r3
rearm:  lw      r1, [r0 + M_TXCFG]
        scfg    1, r1                   ; (SSTOP cleared tx_en)
        li      r3, 0
        li      r4, 1                   ; next TX index (byte 0 is queued at CS fall)
        li      r5, 0
        lw      r6, [r0 + M_LIVE]       ; receiver live config, for the fall path
        li      r7, MISO_M
        rdstat  r1
        bbs     r1, TS_PEND, late       ; CS fell again before we were ready
idle:   waite   r1, r0                  ; CS low (the watcher has been armed since the CS rise)
        lb      r2, [r0 + TXBUF]
        sout    1, r2, 8                ; byte 0 -> holding register (unit stopped)
        sstart  1, r0                   ; -> shifter; CPHA 0 drives its first bit now
        pincfg  r7                      ; MISO driven
        scfg    0, r6                   ; receiver follows SCK
        watch   CS_HIGH_W               ; latch the CS rise
        lw      r7, [r0 + M_PARK]
        b       poll
f_byte: sin     r1, 0, 8
        andi    r2, r5, 63
        sb      r1, [r2 + RXBUF]
        addi    r5, r5, 1
        b       f_last
late:   waitp   r0, r0, CS_HIGH_P       ; skip that frame whole (MISO stays released) ...
        watch   CS_LOW_W
        lui     r3, 0x40
        pushnb  r3                      ; ... and report it: late, no data
        b       rearm

; ---- scrub (link r4; r7 = the receiver's park config): bring the frozen receiver to "8 bits to go, nothing
; waiting" by pulsing the park pin bits_left times, then drop the completed word.  Uses r1, r2, r6.
scrub:  sstat   r1, 0
        bbc     r1, SS_RXVALID, sc_bits
        sin     r0, 0, 8                ; a word waiting (boot only): drop it
sc_bits:
        bfe     r2, r1, 16, 8           ; rx_bits_left (popping does not change it)
        li      r6, 8
        beq     r2, r6, sc_ret
        bz      r2, sc_ret              ; not armed (cannot happen after boot)
        bfe     r6, r7, 19, 1           ; idle level = CPOL
        xori    r1, r6, 1               ; leading level
sc_pls: outpb   r1, PARK_M              ; one park-pin pulse = one sample, whatever CPHA
        outpb   r6, PARK_M
        djnz    r2, sc_pls
        sin     r0, 0, 8                ; the word is complete now: drop it
sc_ret: jr      r4
