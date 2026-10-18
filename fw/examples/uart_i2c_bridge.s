; uart_i2c_bridge.s -- UART <-> I2C bridge: two protocols at once, one on each hardware thread.
;
;   thread 0 (this file from word 0)      UART 115200 8N1 on the existing pins, TX = pin 10 (uo_out[2]), RX = pin 19 (ui_in[3]):
;                                         a small binary command protocol, SER0 = receiver, SER1 = transmitter
;   thread 1 (.org 0x200, the PC1 default) I2C controller on SCL = uio[2] (pin 2), SDA = uio[3] (pin 3), open drain, 100 kHz or
;                                         400 kHz per command, 7-bit addresses, repeated START, clock stretching
;   between them                          a job ring and a reply ring in SRAM (below).  The host FIFOs are not used at all: the
;                                         data path is UART -> SRAM -> I2C -> SRAM -> UART.
;
; The two threads run truly concurrently: a thread's instruction cost is fixed (ISA.md 1.1), so thread 1's timed pin writes
; (the I2C edges) and thread 0's serializers (the UART bit grid) never disturb each other.  The next command is received
; while the previous one is on the I2C bus, and the previous reply is transmitted while the next one is on the bus.
;
; ---- Command protocol (host -> bridge, 115200 8N1, no gap needed between bytes) ------------------------------------------
;     CMD  ADDR  N  [N data bytes, write commands only]
;   CMD   'W' (0x57) write N bytes to the target, then STOP        'w' (0x77) the same but NO STOP: the bus is held (SCL low)
;         'R' (0x52) read N bytes (the last one NACKed), then STOP  'r' (0x72) the same but no STOP; the NEXT command starts
;                                                                  with a repeated START (write pointer + read = 'w' then 'R')
;   ADDR  bits 6:0 = the 7-bit I2C address, bit 7 = 1: this command runs at 400 kHz (0: 100 kHz)
;   N     W: 0..60 (0 = an address probe: START, address, STOP)   R: 1..60
; ---- Reply (bridge -> host), always in command order ----------------------------------------------------------------------
;     W / w :  CMD  STATUS                       (2 bytes; CMD echoes the command byte received)
;     R / r :  CMD  d0 .. d(N-1)  STATUS         (N + 2 bytes; the data bytes are sent as they are read from the bus; if the
;                                                 transfer fails the missing ones are 0xFF and STATUS says why)
;     rejected command (bad CMD, N out of range): CMD STATUS=3, 2 bytes, nothing on the I2C bus
;   STATUS  0 OK   1 address NACK   2 data NACK (write)   3 rejected   4 bus timeout (SCL held low > 1 ms; both lines are
;           released, no STOP is sent, the next command starts the bus afresh; a target left holding SDA low by the
;           abandoned byte is NOT clocked free: there is no bus clear, so every later command to it times out or is NACKed)
;   Address probes make ACK polling work over the UART: after a write to an EEPROM send 'W' addr 0 until STATUS is 0.
;   A NACK (address or data) always ends with a STOP, whatever the CMD case.  A no-STOP command holds the bus (SCL low) until
;   the next accepted command (which then starts with a repeated START) or a NACK; rejected and dropped commands leave it alone.
; ---- Flow control and robustness ---------------------------------------------------------------------------------------
;   * Up to 4 commands may be in flight (accepted, reply not yet complete).  A fifth is swallowed whole and gets NO reply;
;     N_DROP counts it.  The slot of a command is freed a few slots before its last reply byte is queued, ~4,000 clocks
;     before the host can have received that byte, so a host that waits for a complete reply may reuse its slot at once.
;   * A command abandoned after 2 ms (100,000 clocks) of silence between its bytes, or by a byte with a bad start or stop bit, is
;     dropped (N_ABRT).  The host does not know a byte was cut, so the REST of that command is still coming: it is swallowed
;     with it (nothing of it reaches the I2C bus, there is no reply) until the line has been quiet for 2 ms, and the next command
;     is served after that: the host can always resynchronise by pausing 2 ms.  A bad stop bit, or a glitch that is no start bit
;     (the line must be low at the middle of the start bit), between commands is ignored; N_FERR counts all bad bytes.  The
;     receiver spends a whole frame on a glitch: the next command's start bit may fall 4,132 clocks after the glitch's falling
;     edge (4,128 loses it).
;   * The UART receiver samples each byte at the middle of its bits, anchored on the start bit's falling edge: any host
;     whose baud rate is within +-4 % of 115200 (a bit of 417 .. 452 clocks, nominal 434.03) is received.  Measured
;     (test_bridge_iss.py, every whole number of clocks per bit): gapless frames 413 .. 458 clocks per bit (bit time -4.8 % ..
;     +5.5 %, baud +5.1 % .. -5.2 %; 412 and 459 fail), frames with a one-bit gap after every byte 410 .. 458.
;   * The receiver is re-armed right after each byte's last sample, so bytes may follow each other at full line rate.  The
;     paths between two gapless bytes have this much slack before a byte is lost (instructions, 2 clocks each; measured by
;     padding with NOPs): after the N byte (classify, find a slot, write the header) 136, between two data bytes (the store
;     path, padded after the SB) 180, after the last byte of a command (publish) 172.
; ---- Starting ---------------------------------------------------------------------------------------------------------
;   Load the image, leave PC1 at its default 0x200 and start BOTH threads (in either order: thread 1 waits for thread 0's
;   SIG_READY); the start-bit watcher is armed by thread 0's second instruction, so the first command byte's start bit may fall
;   2 clocks after thread 0 starts (on the very first clock it is lost).  Restart both threads together: thread 0
;   re-initialises the mailboxes, so it must not be restarted under a running thread 1.  The host FIFOs are never used.
; ---- Resource rules (ISA.md) -----------------------------------------------------------------------------------------
;   * PINCFG is global and not masked by thread: ONE PINCFG in the whole image, in thread 1's init, before any I2C edge, and
;     thread 0 never executes one.  The UART pins are not uio pins, so thread 0 needs no direction at all; the combined word
;     only makes SCL / SDA open drain.
;   * One watcher per thread: thread 0's watches pin 19 (the UART start bit), thread 1's is the one-shot WAITP on SCL.
;   * Two serializers, both thread 0's: SER0 receives, SER1 transmits.  Thread 1 uses none (its edges are timed pin writes).
;   * Separate scratch memory (U_* thread 0, I_* thread 1); the shared mailbox words each have ONE writer.  Labels: u_ = thread
;     0, i_ = thread 1.  Thread 0 initialises the mailboxes, then SIG_READY releases thread 1.
; ---- Memory map (byte addresses) ----------------------------------------------------------------------------------------
;   0x000..0x7FF thread 0 code      0x800..0xBFF thread 1 code (.org 0x200)
;   0xC00..0xCFF job ring: 4 slots of 64 bytes: word 0 = CMD | ADDR << 8 | N << 16 | FLAGS << 24, data at +4 .. +63
;                FLAGS: bit 0 rejected, bit 1 read, bit 2 no STOP.   JHEAD / JTAIL are free-running slot counters
;   0xD00..0xD3F reply ring: 64 bytes, RHEAD / RTAIL free-running byte counters.  The I2C bus reads faster than the UART sends
;                (400 kHz: 11 us per byte against 87 us), so a burst of reads fills it and the I2C thread then waits for room with
;                SCL held low (legal: the timing minima hold, only the low phase grows)
;   0xE00.. mailbox words: JHEAD (thread 0 writes), JTAIL (thread 1), RHEAD (thread 1), RTAIL (thread 0), counters
;   0xE40.. thread 0 scratch      0xE80.. thread 1 scratch
; ---- Timing (cycles of 50 MHz) ----------------------------------------------------------------------------------------
;   I2C: the engine of i2c_master.s: SCL low / high / period 250 / 253 / 503 (100 kHz) and 70 / 55 / 125 (400 kHz) at the pad,
;        UM10204 Rev 7 Table 11 met in Sm and Fm; the same numbers with the UART busy in both directions.
;   UART TX: bit edges on the serializer grid, within 1 clock of the ideal 434.03-clock bit (measured 0.97), whatever thread
;        1 is doing; replies leave as the bytes are read, so a 400 kHz read of 60 bytes (0.7 ms on the bus) streams out over the
;        UART at 11.5 kB/s behind it (the 64-byte reply ring paces the bus when the UART is the bottleneck).
;   Latency, idle bridge: the I2C START follows the falling edge of the command's last start bit by 4,388 / 4,389 clocks
;        (write) and 4,482 / 4,483 (read) at ANY host rate in the window (the bridge samples on its own grid, anchored on that
;        edge), i.e. 49 / 50 (write) and 143 / 144 (read) clocks after the host's last stop bit ends at exactly 115200 (<= 160,
;        3.2 us), later for a host with shorter bits (417 clocks per bit: 219 / 220 and 313 / 314), BEFORE its stop bit has ended
;        for one with longer bits (452: -131 / -130 and -37 / -36).  The reply's first byte (the command
;        echo) waits for the next boundary of the free-running 434-clock TX bit grid: it starts 40 .. 473 clocks (read) / -55 ..
;        378 (write) after the last stop bit ends at 115200, depending on the phase of the host against that grid (at most 480; a
;        write's echo may start before the host's stop bit has ended).
;   Rate changes: a repeated START meets the SLOWER of the held rate and the new one in all three of its intervals: the SCL low phase
;        before it is 2 max(QD held, QD new), tHD;STA is 2 max(QD held, QD new) and tSU;STA is max(HH held, HH new) + 3.  With a 100 kHz
;        command on either side that is at least 250 clocks of low phase (Sm tLOW 235; 375 .. 570 measured with the next command queued, the code path adds to it; longer while the bus sits held and idle),
;        tSU;STA = 253 (Sm 235) and tHD;STA = 250 (Sm 200); 400 kHz on both sides keeps tSU;STA 55 and tHD;STA 70 (Fm 30 / 30).  The bus free
;        time after a STOP is TBUF = 250 clocks (>= 235 whatever rate follows; exactly 250 when the next command is already queued
;        behind a long write).  (The first version took tSU;STA and tHD;STA from the NEW command's rate: 55 / 70 clocks for a held
;        100 kHz command followed by a 400 kHz one.  At one rate the only change is that the SCL low phase before a repeated START
;        whose command is queued behind the held one grew by 4 clocks at most (the extra store in i_hold); every other pad edge is the same.)
;   Concurrency (measured): with three 30-byte reads at 400 kHz in flight 99.8 % of the SCL edges fall inside a UART TX frame,
;        26 % inside an RX frame and 26 % inside both; with a mixed 400 / 100 kHz burst 88 % / 71 % / 59 %.
; ---- Verified by test/tempo_tb/tests/test_bridge_iss.py (ISS, with 52 mutants of this file) and test/system/test_fw_bridge.py (RTL)
.include "fw/lib/tempo.inc"

.equ UART_TXP, PIN_UO2                 ; pin 10
.equ UART_RXP, PIN_UI3                 ; pin 19
.equ HALF_BIT, 217                     ; centre of the start bit, from its falling edge
.equ U_IDLE_TMO, 100000                ; 2 ms between the bytes of one command
.equ MAXN, 60                          ; data bytes per command
.equ NSLOTS, 4
.equ REPQ_SIZE, 64
.equ REPQ_MASK, 63
.equ SIG_JOB, 0x01                     ; thread 0 -> thread 1: a job was published
.equ SIG_READY, 0x02                   ; thread 0 -> thread 1: the mailboxes are initialised

.equ ST_OK, 0
.equ ST_ANACK, 1
.equ ST_DNACK, 2
.equ ST_REJECT, 3
.equ ST_TIMEOUT, 4

.equ JOBQ, 0x0C00
.equ REPQ, 0x0D00
.equ JHEAD, 0x0E00                     ; thread 0 writes
.equ JTAIL, 0x0E04                     ; thread 1 writes
.equ RHEAD, 0x0E08                     ; thread 1 writes
.equ RTAIL, 0x0E0C                     ; thread 0 writes
.equ N_DROP, 0x0E10                    ; thread 0: commands swallowed because all 4 slots were busy
.equ N_FERR, 0x0E14                    ; thread 0: bytes with a bad stop (or start) bit
.equ N_ABRT, 0x0E18                    ; thread 0: commands abandoned (silence, bad stop bit)
.equ N_JOBS, 0x0E1C                    ; thread 1: jobs completed
; thread 0 scratch
.equ U_CMD, 0x0E40
.equ U_ADDR, 0x0E44
.equ U_N, 0x0E48
.equ U_FLAGS, 0x0E4C
.equ U_STORE, 0x0E50                   ; data bytes still to store in the slot
.equ U_SKIP, 0x0E54                    ; data bytes still to swallow
; thread 1 scratch
.equ I_SLOT, 0x0E80
.equ I_HDR, 0x0E84
.equ I_DPTR, 0x0E88
.equ I_NREM, 0x0E8C
.equ I_HELD, 0x0E90                    ; 0, or (the previous job left the bus held, no STOP) the QD of the rate it ran at
.equ I_POSTED, 0x0E94                  ; data bytes of a read already queued for the host
.equ I_STAT, 0x0E98
.equ I_HELDHH, 0x0E9C                  ; the HH of the rate that holds the bus (valid while I_HELD is nonzero)

.equ SCL, PIN_UIO2
.equ SDA, PIN_UIO3
.equ SCL_M, 1<<SCL
.equ SDA_M, 1<<SDA
.equ TMO, 50000                        ; 1 ms clock-stretch timeout
.equ MARGIN, 100                       ; cursor lead before a START
.equ TBUF, 250                         ; bus free time after a STOP, whatever the next command's rate (Sm tBUF 4.7 us = 235 clocks)
.equ BMARGIN, 24                       ; cursor lead after an operation that may have blocked
.equ W_SCL_HIGH, W_EN|(W_HIGH<<5)|SCL

; =========================================================================================================================
; thread 0: UART front end
; =========================================================================================================================
        setp    1<<UART_TXP             ; the TX line idles high from the first instruction
        watch   UART_RXP, W_FALL        ; the start-bit watcher: armed first (a start bit 2 clocks later is latched), then re-armed after every byte, never in between
        sw      r0, [r0 + JHEAD]        ; thread 0 initialises every mailbox word, then releases thread 1
        sw      r0, [r0 + JTAIL]
        sw      r0, [r0 + RHEAD]
        sw      r0, [r0 + RTAIL]
        sw      r0, [r0 + N_DROP]
        sw      r0, [r0 + N_FERR]
        sw      r0, [r0 + N_ABRT]
        sw      r0, [r0 + N_JOBS]
        li      r1, S_RXEN | (UART_RXP << S_INPIN)
        scfg    0, r1                   ; SER0: receiver, timeline mode
        li      r1, UART_115200
        sper    0, r1
        li      r1, S_TXEN | S_IDLE1 | (UART_TXP << S_OUTPIN)
        scfg    1, r1                   ; SER1: transmitter, NRZ, idle high
        li      r1, UART_115200
        sper    1, r1
        rdtime  r2
        addi    r2, r2, 64
        sstart  1, r2
        sigset  SIG_READY

; ---- one command: header, data, publish
u_main:
        rdtime  r6
        lui     r1, 0x4000
        add     r6, r6, r1              ; deadline "never" (2^30 clocks): a timeout here just waits again
        call    u_getb
        srli    r2, r1, 8
        bnz     r2, u_main              ; timeout or bad stop bit between commands: wait for a CMD byte again
        sw      r1, [r0 + U_CMD]
        call    u_getbt
        srli    r2, r1, 8
        bnz     r2, u_abort
        sw      r1, [r0 + U_ADDR]
        call    u_getbt
        srli    r2, r1, 8
        bnz     r2, u_abort
        sw      r1, [r0 + U_N]
        ; ---- classify: r1 = N.  store = data bytes to put in the slot, skip = data bytes to swallow, flags
        lw      r2, [r0 + U_CMD]
        andi    r3, r2, 0x20            ; lower case = no STOP
        srli    r3, r3, 3               ; -> FLAGS bit 2
        andi    r2, r2, 0xDF            ; fold 'w' / 'r' onto 'W' / 'R'
        li      r4, 'W'
        beq     r2, r4, u_cw
        li      r4, 'R'
        bne     r2, r4, u_crej0         ; unknown command: rejected, no data assumed
        beq     r1, r0, u_crej0         ; a read of 0 bytes
        li      r4, MAXN
        blt     r4, r1, u_crej0
        ori     r3, r3, 2               ; FLAGS bit 1: read
        li      r4, 0                   ; store
        li      r5, 0                   ; skip
        b       u_cdone
u_cw:   li      r4, MAXN
        blt     r4, r1, u_crejw
        mov     r4, r1                  ; store = N
        li      r5, 0
        b       u_cdone
u_crejw:
        mov     r5, r1                  ; too long: swallow its N data bytes to keep the framing
        li      r4, 0
        ori     r3, r3, 1
        b       u_cdone
u_crej0:
        li      r4, 0
        li      r5, 0
        ori     r3, r3, 1
u_cdone:
        sw      r3, [r0 + U_FLAGS]
        sw      r4, [r0 + U_STORE]
        sw      r5, [r0 + U_SKIP]
        ; ---- is a slot free?
        lw      r2, [r0 + JHEAD]
        lw      r3, [r0 + JTAIL]
        sub     r3, r2, r3              ; commands in flight
        sltiu   r3, r3, NSLOTS
        bz      r3, u_drop
        andi    r2, r2, NSLOTS-1
        slli    r2, r2, 6
        addi    r2, r2, JOBQ            ; this command's slot
        lw      r3, [r0 + U_CMD]
        lw      r4, [r0 + U_ADDR]
        slli    r4, r4, 8
        or      r3, r3, r4
        lw      r4, [r0 + U_N]
        slli    r4, r4, 16
        or      r3, r3, r4
        lw      r4, [r0 + U_FLAGS]
        slli    r4, r4, 24
        or      r3, r3, r4
        sw      r3, [r2]                ; header word (not yet published)
        addi    r5, r2, 4               ; r5 = data pointer (u_getb keeps r5)
u_sl:   lw      r2, [r0 + U_STORE]
        bz      r2, u_sk
        addi    r2, r2, -1
        sw      r2, [r0 + U_STORE]
        call    u_getbt
        srli    r2, r1, 8
        bnz     r2, u_abort
        sb      r1, [r5]
        addi    r5, r5, 1
        b       u_sl
u_sk:   lw      r2, [r0 + U_SKIP]
        bz      r2, u_ske
        addi    r2, r2, -1
        sw      r2, [r0 + U_SKIP]
        call    u_getbt
        srli    r2, r1, 8
        bnz     r2, u_abort
        b       u_sk
u_ske:  bz      r5, u_main              ; r5 = 0: a dropped command, nothing to publish
u_pub:  lw      r2, [r0 + JHEAD]        ; publish: the slot is complete
        addi    r2, r2, 1
        sw      r2, [r0 + JHEAD]
        sigset  SIG_JOB
        b       u_main
u_drop: lw      r2, [r0 + N_DROP]       ; no free slot: swallow the whole command, no reply
        addi    r2, r2, 1
        sw      r2, [r0 + N_DROP]
        lw      r2, [r0 + U_STORE]
        lw      r3, [r0 + U_SKIP]
        add     r2, r2, r3
        sw      r2, [r0 + U_SKIP]
        sw      r0, [r0 + U_STORE]
        li      r5, 0                   ; (r5 = the data pointer of an accepted command, never 0)
        b       u_sk
u_abort:
        lw      r2, [r0 + N_ABRT]       ; the unpublished slot is simply reused
        addi    r2, r2, 1
        sw      r2, [r0 + N_ABRT]
u_flush:
        srli    r2, r1, 8               ; r1 = what cut the command, then each byte swallowed
        xori    r2, r2, 1
        bz      r2, u_main              ; 0x100: the line has been quiet for 2 ms, the next byte is a CMD
        call    u_getbt                 ; a bad byte cut it: the rest of the command is still coming, swallow it until 2 ms of silence
        b       u_flush

; ---- u_getbt: receive one byte with the 2 ms inter-byte deadline.  u_getb: the same with the deadline in r6 (signed time).
; Returns r1 = byte 0..255, 0x100 = deadline reached, 0x200 = bad start / stop bit.  Clobbers r1-r4 and r6; keeps r5.
; While it waits it feeds the transmitter from the reply ring (SER1's holding register), so replies go out while commands
; come in.  The start-bit watcher is armed on entry to the program and re-armed by this routine right after each byte's
; last sample (the stop bit is high there), so a following byte that starts without a gap is latched, not missed.
u_getbt:
        rdtime  r6
        li      r1, U_IDLE_TMO
        add     r6, r6, r1
u_getb:
u_gp:   lw      r2, [r0 + RTAIL]
        lw      r3, [r0 + RHEAD]
        beq     r2, r3, u_gr            ; nothing to send
        sstat   r4, 1
        bbs     r4, SS_HOLDFULL, u_gr   ; both SER1 words busy: next time round
        andi    r3, r2, REPQ_MASK
        addi    r3, r3, REPQ
        lb      r3, [r3]
        ori     r3, r3, 0x100           ; stop bit
        slli    r3, r3, 1               ; start bit
        sout    1, r3, 10
        addi    r2, r2, 1
        sw      r2, [r0 + RTAIL]
u_gr:   rdstat  r4
        bbs     r4, 3, u_ge             ; watcher pending: a start bit
        rdtime  r4
        sub     r4, r4, r6
        bge     r4, r0, u_gt            ; deadline reached
        b       u_gp
u_gt:   li      r1, 0x100
        ret
u_ge:   waite   r2, r0                  ; r2 = the cycle of the start bit's falling edge
        watch   0                       ; off while the byte's own edges go by
        addi    r2, r2, HALF_BIT
        sstart  0, r2
        sin     r1, 0, 10               ; start + 8 data + stop, LSB first
        sstop   0
        watch   UART_RXP, W_FALL        ; re-armed at once: the next start bit may follow in ~200 clocks
        bbs     r1, 0, u_gbad           ; start bit must be 0
        bbc     r1, 9, u_gbad           ; stop bit must be 1
        srli    r1, r1, 1
        andi    r1, r1, 0xFF
        ret
u_gbad: lw      r2, [r0 + N_FERR]
        addi    r2, r2, 1
        sw      r2, [r0 + N_FERR]
        li      r1, 0x200
        ret

; =========================================================================================================================
; thread 1: I2C controller (the engine of i2c_master.s) fed from the job ring
; =========================================================================================================================
; Registers: r1 data, r2 temp, r3 time cursor ("SCL falls at r3"), r4 timestamps / NACK flag, r5 = QD, r6 = HH, r7 link.
; Timing: tLOW = 2QD (before a repeated START 2 max(QD held, QD new)), tHIGH = HH + 3, tSU;DAT = tHD;DAT = QD, tHD;STA = 2QD (at a
; repeated START 2 max(QD held, QD new)), tSU;STA = HH + 3 (max(HH held, HH new) + 3), tSU;STO = HH + 3, tBUF >= TBUF = 250
; (>= the Sm minimum of 235 whatever rate comes next).
.org 0x200
        waitsigc SIG_READY              ; thread 0 has initialised the mailboxes
        setp    SCL_M|SDA_M             ; value high BEFORE enabling open drain: no glitch
        li      r1, (SCL_M|SDA_M) << 8  ; open drain on SCL / SDA (OD bits [15:8])
        pincfg  r1                      ; the ONLY PINCFG: both lines released (pulled up)
        sw      r0, [r0 + I_HELD]
        rdtime  r3
        addi    r3, r3, MARGIN
i_main: lw      r1, [r0 + JTAIL]
        lw      r2, [r0 + JHEAD]
        bne     r1, r2, i_job
        waitsigc SIG_JOB                ; idle: block until thread 0 publishes (the ring is the truth, the flag a wake-up)
        b       i_main
i_job:  andi    r1, r1, NSLOTS-1
        slli    r1, r1, 6
        addi    r1, r1, JOBQ
        sw      r1, [r0 + I_SLOT]
        lw      r1, [r1]                ; header word
        sw      r1, [r0 + I_HDR]
        sw      r0, [r0 + I_POSTED]
        andi    r1, r1, 0xFF
        call    i_post                  ; the reply starts with the command byte
        lw      r1, [r0 + I_HDR]
        bbs     r1, 24, i_reject
        bfe     r2, r1, 16, 8           ; N
        sw      r2, [r0 + I_NREM]
        lw      r2, [r0 + I_SLOT]
        addi    r2, r2, 4
        sw      r2, [r0 + I_DPTR]
        bfe     r2, r1, 15, 1           ; 1 = 400 kHz
        slli    r2, r2, 2
        lw      r2, [r2 + i_rates]
        andi    r5, r2, 0xFF            ; QD
        srli    r6, r2, 8
        andi    r6, r6, 0xFF            ; HH
        call    i_resync_start          ; (never moves the cursor backwards past queued writes)
        lw      r2, [r0 + I_HELD]
        bz      r2, i_fresh
        call    i_rstart
        b       i_addr
i_fresh:
        call    i_start
i_addr: lw      r1, [r0 + I_HDR]
        bfe     r2, r1, 8, 7            ; 7-bit address
        slli    r2, r2, 1
        bfe     r1, r1, 25, 1           ; read flag
        or      r1, r1, r2              ; address byte
        call    i_wbyte                 ; r4 = 1 on NACK
        bnz     r4, i_nack_addr
        lw      r1, [r0 + I_HDR]
        bbs     r1, 25, i_rd_start
i_wr_loop:
        lw      r2, [r0 + I_NREM]
        bz      r2, i_finish_ok
        addi    r2, r2, -1
        sw      r2, [r0 + I_NREM]
        lw      r2, [r0 + I_DPTR]
        lb      r1, [r2]
        addi    r2, r2, 1
        sw      r2, [r0 + I_DPTR]
        call    i_resync                ; (the loads above took a few slots of the low phase)
        call    i_wbyte
        bnz     r4, i_nack_data
        b       i_wr_loop
i_rd_start:
        add     r3, r3, r5              ; i_rbyte releases SDA AT the cursor: first byte, QD after the address ACK clock
i_rd_loop:
        lw      r2, [r0 + I_NREM]
        bz      r2, i_finish_ok
        addi    r2, r2, -1
        sw      r2, [r0 + I_NREM]
        mov     r1, r2                  ; nonzero -> ACK, zero (the last byte) -> NACK
        call    i_resync                ; (the previous post may have blocked with SCL low)
        call    i_rbyte
        call    i_post                  ; may block (reply ring full) with SCL low: legal, the timing minima only
        lw      r2, [r0 + I_POSTED]
        addi    r2, r2, 1
        sw      r2, [r0 + I_POSTED]
        b       i_rd_loop
i_finish_ok:
        lw      r1, [r0 + I_HDR]
        bbs     r1, 26, i_hold          ; no-STOP command: leave the bus held
        call    i_resync
        call    i_stop
        sw      r0, [r0 + I_HELD]
        b       i_ok
i_hold: sw      r5, [r0 + I_HELD]       ; nonzero = held: the QD of the rate that holds it
        sw      r6, [r0 + I_HELDHH]     ; and its HH: the repeated START must meet it too
i_ok:   li      r4, ST_OK
        b       i_status
i_nack_addr:
        call    i_stop
        li      r4, ST_ANACK
        b       i_nack
i_nack_data:
        call    i_stop
        li      r4, ST_DNACK
i_nack: sw      r0, [r0 + I_HELD]
        b       i_status
i_reject:
        li      r4, ST_REJECT
        b       i_status
i_stretch_err:
        setp    SCL_M|SDA_M             ; release both lines; what was queued has long fired (the timeout is 1 ms)
        sw      r0, [r0 + I_HELD]
        li      r4, ST_TIMEOUT
; r4 = status.  The slot is released first, then a read that came up short is padded to N bytes, then the status goes out.
i_status:
        sw      r4, [r0 + I_STAT]
        lw      r1, [r0 + JTAIL]
        addi    r1, r1, 1
        sw      r1, [r0 + JTAIL]        ; slot free
        lw      r1, [r0 + I_HDR]
        bbs     r1, 24, i_st_post       ; rejected: 2-byte reply
        bbc     r1, 25, i_st_post       ; write: no data bytes
i_pad:  lw      r1, [r0 + I_HDR]
        bfe     r2, r1, 16, 8
        lw      r1, [r0 + I_POSTED]
        beq     r1, r2, i_st_post
        addi    r1, r1, 1
        sw      r1, [r0 + I_POSTED]
        li      r1, 0xFF
        call    i_post
        b       i_pad
i_st_post:
        lw      r1, [r0 + I_STAT]
        call    i_post
        lw      r1, [r0 + N_JOBS]
        addi    r1, r1, 1
        sw      r1, [r0 + N_JOBS]
        b       i_main

; ---- i_post: queue r1 for the host; waits while the reply ring is full.  Clobbers r2, r4.
i_post: lw      r2, [r0 + RHEAD]
        lw      r4, [r0 + RTAIL]
        sub     r4, r2, r4
        sltiu   r4, r4, REPQ_SIZE
        bz      r4, i_post
        andi    r4, r2, REPQ_MASK
        addi    r4, r4, REPQ
        sb      r1, [r4]
        addi    r2, r2, 1
        sw      r2, [r0 + RHEAD]
        ret

; ---- cursor re-sync.  The cursor may only move FORWARD: keep it if it is still ahead (queued writes), else lead TIME.
i_resync_start:
        rdtime  r4
        addi    r4, r4, MARGIN
        b       i_rs_cmp
i_resync:
        rdtime  r4
        addi    r4, r4, BMARGIN
i_rs_cmp:
        sub     r2, r3, r4
        srli    r2, r2, 20              ; 0 <= cursor - target < 2^20: still ahead
        bz      r2, i_rs_ok
        mov     r3, r4
i_rs_ok:
        ret

; ---- START condition.  Precondition: bus idle (both high), r3 in the future.  Postcondition: SCL driven low at r3.
i_start:
        clrpt   r3, SDA_M               ; SDA falls while SCL high
        add     r3, r3, r5
        add     r3, r3, r5              ; tHD;STA = 2QD
        clrpt   r3, SCL_M               ; SCL low
        ret

; ---- repeated START.  Precondition: SCL low at r3 (a job left the bus held).  Postcondition: SCL low at r3.
; The held rate (I_HELD = QD, I_HELDHH = HH) and this command's (r5, r6): the low phase and tHD;STA are 2 max(QD), tSU;STA is
; max(HH) + 3 -- the slower rate's, whichever side it is on, so a repeated START with a 100 kHz command on either side meets Sm's
; 4.7 / 4.7 / 4.0 us (tLOW / tSU;STA / tHD;STA).  Both at one rate: the max of equal values, the same edges as before.
i_rstart:
        lw      r1, [r0 + I_HELD]       ; QD of the rate the bus was held at
        lw      r2, [r0 + I_HELDHH]     ; HH of the rate the bus was held at
        bgeu    r1, r5, i_rs_qd
        mov     r1, r5                  ; r1 = max(held QD, this command's QD)
i_rs_qd:
        bgeu    r2, r6, i_rs_hh
        mov     r2, r6                  ; r2 = max(held HH, this command's HH)
i_rs_hh:
        add     r3, r3, r1
        setpt   r3, SDA_M               ; SDA high while SCL low
        add     r3, r3, r1
        setpt   r3, SCL_M               ; release SCL
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH      ; r4 = time SCL observed high
        bto     i_stretch_err
        add     r3, r4, r2              ; tSU;STA = max(HH) + 3
        clrpt   r3, SDA_M               ; SDA falls while SCL high
        add     r3, r3, r1
        add     r3, r3, r1              ; tHD;STA = 2 max(QD)
        clrpt   r3, SCL_M
        ret

; ---- STOP condition.  Precondition: SCL low at r3.
i_stop: add     r3, r3, r5
        clrpt   r3, SDA_M               ; SDA low while SCL low
        add     r3, r3, r5
        setpt   r3, SCL_M               ; release SCL
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH      ; r4 = time SCL observed high
        bto     i_stretch_err
        add     r3, r4, r6              ; tSU;STO = HH + 3
        setpt   r3, SDA_M               ; SDA rises while SCL high = STOP
        addi    r3, r3, TBUF            ; bus free time before the next START: the NEXT command's rate is not known here
        ret

; ---- Write byte r1[7:0] MSB first, then read ACK.  Returns r4 = 1 if NACK.  SCL low at r3 before and after.
i_wbyte:
        li      r2, 8
i_wb_bit:
        add     r3, r3, r5
        bbs     r1, 7, i_wb_one
        clrpt   r3, SDA_M
        b       i_wb_clk
i_wb_one:
        setpt   r3, SDA_M
i_wb_clk:
        add     r3, r3, r5
        setpt   r3, SCL_M               ; release SCL at r3
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH      ; wait for the (possibly stretched) high
        bto     i_stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M               ; SCL low HH after the observed high
        slli    r1, r1, 1
        djnz    r2, i_wb_bit
        ; ACK bit: release SDA, clock, sample SDA QD after the observed rise
        add     r3, r3, r5
        setpt   r3, SDA_M
        add     r3, r3, r5
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     i_stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M               ; queued BEFORE the sample: the fall is HH after the rise, whatever the INT costs
        add     r4, r4, r5
        int     r4, r4                  ; sample all pins at observed_high + QD
        bfe     r4, r4, SDA, 1          ; 1 = NACK
        ret

; ---- Read byte.  In: r1 != 0 -> send ACK, r1 == 0 -> NACK.  Out: r1 = byte.
; Precondition: the cursor r3 is the time SDA is released (SCL low since QD before it).  Postcondition: r3 = the time SDA is
; released again after the ACK clock (a queued write at r3).  The ACK request rides in r1 bit 8 (bit 16 after 8 shifts).
i_rbyte:
        sltu    r2, r0, r1              ; r2 = 1 if ACK requested
        slli    r1, r2, 8
        li      r2, 8                   ; bit counter
        setpt   r3, SDA_M               ; release SDA so the slave can drive it
        add     r3, r3, r5              ; the rise, QD later
i_rb_bit:
        sub     r4, r3, r5
        waitt   r4, 0                   ; the previous fall has happened: WAITP below is a LEVEL wait and must not see the old high
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     i_stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M               ; the fall, queued before the sample
        add     r4, r4, r5
        int     r4, r4                  ; sample QD after the observed rise
        bfe     r4, r4, SDA, 1
        slli    r1, r1, 1
        or      r1, r1, r4
        djnz    r2, i_rb_more
        ; ACK (drive SDA low) or NACK (leave released) during the 9th clock
        add     r3, r3, r5              ; fall + QD
        bbc     r1, 16, i_rb_nack
        clrpt   r3, SDA_M
        b       i_rb_ack_clk
i_rb_nack:
        setpt   r3, SDA_M
i_rb_ack_clk:
        add     r3, r3, r5
        setpt   r3, SCL_M
        li      r4, TMO
        add     r4, r4, r3              ; timeout = cursor + TMO
        waitp   r4, r4, W_SCL_HIGH
        bto     i_stretch_err
        add     r3, r4, r6
        clrpt   r3, SCL_M
        add     r3, r3, r5
        setpt   r3, SDA_M               ; release SDA after the ACK clock
        andi    r1, r1, 0xFF
        ret
i_rb_more:
        add     r3, r3, r5
        add     r3, r3, r5              ; next rise: 2QD after the fall
        b       i_rb_bit

; ---- rate presets: QD | HH << 8, indexed by ADDR bit 7
i_rates:
        .word   125 | (250 << 8)        ; 100 kHz: low 250, high 253 (period 503 = 99.4 kHz)
        .word   35 | (52 << 8)          ; 400 kHz: low 70, high 55 (period 125 = 400.0 kHz)
