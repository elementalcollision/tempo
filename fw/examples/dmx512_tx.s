; dmx512_tx.s -- DMX512-A transmitter (a lighting controller): BREAK, MARK AFTER BREAK, the start code and 1 to 512 data slots
; at 250 kbit/s, 8N2, from a universe buffer in SRAM that the host writes; every BREAK, MAB, inter-slot mark, mark before break
; and BREAK-to-BREAK floor set by the host to the clock cycle. Thread 0 only; TX on uo_out[2] (pin 10, POUT[10]).
;
; POST-FREEZE WORK, 2026-11-10. The RTL is unchanged since the v0.3-signoff tag (42399f0, 2026-09-21); this firmware, its
; independent peer model test/tempo_tb/models/dmx512.py and its tests (test/tempo_tb/tests/test_dmx512_model.py,
; test/tempo_tb/tests/test_dmx512_iss.py, test/system/test_fw_dmx512.py) were added afterwards, with no change to src/, the ISA,
; the assembler or the ISS.  DMX512 is not in the PRD; docs/RESEARCH.md listed it as not built.
;
; HOW. A UART with a timing preamble: the BREAK and the MAB are two timed writes (CLRPT, SETPT), and every bit of every slot is
; one OUTT at the cursor (ISA.md section 5's bit-banged UART), so a slot is 11 cells of exactly 200 cycles and any gap between
; slots, before a BREAK or between BREAKs is an addition to the cursor: cycle resolution, no serializer, nothing to re-align.
; The 2-entry timed-output FIFO keeps the thread two bit cells ahead of the wire. 210 words of code.
;
; THE PROTOCOL (as test/tempo_tb/models/dmx512.py has it: ANSI E1.11 itself was not available, the numbers come from secondary
; sources that the model lists with their disputes)
;   slot      start bit (space, 0), 8 data bits LSB first, 2 stop bits (mark, 1); 4 us per bit; mark is the idle level
;   packet    BREAK (space), MAB (mark), slot 0 = the start code (0x00 for dimmer data), then up to 512 data slots
;   transmit  BREAK >= 92 us (typical 176), MAB >= 12 us, BREAK to BREAK >= 1204 us and <= 1 s, every mark < 1 s
;   receive   BREAK >= 88 us, MAB >= 8 us, BREAK to BREAK 1196 us .. 1.25 s
;
; PINS   TX  uo_out[2] (pin 10): push-pull, mark = 1, to an EIA-485 transceiver's DI with DE tied high; POUT resets to 0 (a
;        space), the first instruction drives the line to mark. Nothing else is touched: no PINCFG, no serializer, no other pin.
;        Thread 1 is not used and not disturbed.
;
; MEMORY (byte addresses; the code occupies 0x000-0x347)
;   0xC00 + k  slot k: 0xC00 the start code, 0xC01..0xE00 data slots 1..512 (the host writes them at any time: see "read")
;   0xF00 NSLOT  data slots per packet, 1..512 (default 512)       0xF04 BREAK  cycles, >= 4600 = 92 us (default 8800 = 176 us)
;   0xF08 MAB    cycles, >= 600 = 12 us (default 800 = 16 us)      0xF0C MTBS   mark time between slots, cycles (default 0)
;   0xF10 MBB    mark before break, cycles from the end of the last stop bit (default 0)
;   0xF14 PERIOD minimum BREAK to BREAK, cycles (default 0); raised to 60200 = 1204 us
;   Every time is capped at 0xFFFFFF cycles (335.5 ms, under every 1 s limit). The six words are copied together once per
;   packet (see "config" below), clamped and counted. Counters, zeroed when the thread starts (SRAM survives a chip reset):
;   0xF40 packets sent, 0xF44 fields clamped (once per field per packet; a PERIOD below 60200 is not counted), 0xF48 tokens
;   dropped (C2H full), 0xF4C commands taken. 0xF20-0xF3C and 0xF60-0xF68 are the firmware's.
;
; HOST PORT. H2C commands, [31:24] the operation:
;   0x00 SEND  [23:0] = n packets (1 .. 2^24 - 1), back to back, then a token; [23:0] = 0: continuous, until the next command,
;              which the run looks for just before each of its BREAKs ("cut" below); a SEND taken there starts at that BREAK
;   0x01 STOP  ends a continuous run before its next BREAK; when idle, only its token
;   C2H tokens, one per command, when it ends (non-blocking; a full FIFO drops it and counts it):
;   0x00nnnnnn SEND n done, in C2H 8 cycles after the end of the last stop bit on the pad   0x01nnnnnn a continuous SEND ended
;   by the next command after nnnnnn packets (mod 2^24)    0x02000000 STOP    0x03000000 | op  an unknown command, ignored
; Commands queue in H2C (4 words): a SEND n runs to its end before the next is taken; only a continuous SEND looks for one
; before each BREAK. Between commands the line is at mark.
;
; TIMING CONTRACT (50 MHz; s = 0 or 1, the slot phase of the CTRL write; every number measured on the ISS (test_dmx512_iss.py)
; and the RTL (test_fw_dmx512.py); [2] = held from both sides)
;   grid       a packet whose BREAK starts on the pad at tb is low until tb + BREAK and at mark until s0 = tb + BREAK + MAB; slot
;              j (0 = the start code) starts at s_j = s0 + j (2200 + MTBS) and its bit k is on the pad from s_j + 200 k (4.00 us,
;              250 kbit/s exactly); the packet ends at e = s_N + 2200. The next BREAK of the same command, of a continuous run
;              or of a command already waiting is at max(e + MBB, tb + PERIOD') with PERIOD' = max(PERIOD, 60200): every edge
;              on that grid to the cycle (BREAK and MAB from the floors 4600 / 600 up, MTBS 0..2200, MBB, PERIOD; 512-slot
;              packets of 1,138,200 cycles)
;   first      the first BREAK is on the pad 376 + s cycles after the CTRL write when the command was queued before the run or
;              arrives within 23 + s cycles of it, and 353-354 cycles after a command that arrives later, in every configuration
;              (the RDTIME that places it comes before the configuration is read); across an idle spell the floors of the last
;              packet still hold
;   read       every slot is read from SRAM a fixed time before its start bit is on the pad, in every packet: the start code
;              591 cycles, data slot k 577 + MTBS to 578 + MTBS cycles [2]; a host write that lands earlier is in that packet,
;              a later one in the next; for a consistent packet, write the buffer between SEND n commands
;   config     the next packet's six words are copied together CFGLEAD = 320 cycles before this packet's end e: NSLOT, BREAK,
;              MAB, MTBS, MBB and PERIOD are read 315, 307, 299, 291, 283 and 275 cycles before the pad shows e; a write that
;              lands that long before applies to the next packet, two cycles later to the one after, and one cycle later to
;              the next exactly when e is an odd number of cycles after the command's first BREAK [2]; a command's first packet
;              takes them right after the command
;   cut        a continuous run looks for a command CUT = 128 cycles before each BREAK after its first: one in H2C 127 cycles
;              before the pad shows that BREAK ends the run there (a SEND then starts at that very BREAK, on the run's grid),
;              125 does not, 126 does exactly when that BREAK is an odd number of cycles after the run's first [2]
;   TIME       the floors are kept only while they lie less than 2^25 cycles ahead, so the 32-bit wrap is harmless; after a
;              silence of almost exactly 2^32 cycles (85.9 s) a floor can look ahead again and delay the next BREAK, by at most
;              2^25 cycles (0.67 s)
;   LATE       never set by a run; thread 1 and host-port traffic do not move an edge
;
; LIMITS (not done, on purpose): no receiver, no RDM (0xCC start code packets can be sent, but nothing listens for a reply); a
; packet is not atomic against host writes (see "read"); BREAK to BREAK <= 1 s is the host's to keep (512 slots with a long
; MTBS can exceed it); the EIA-485 transceiver, its DE line and the cable are outside the chip.
;
; TESTS: test_dmx512_model.py (the peer model against the sources), test_dmx512_iss.py (the grid in every configuration, the
; commands, the read point, the TIME wrap, random packets, mutants of this file all killed), test_fw_dmx512.py (the contract on
; the RTL).
.include "fw/lib/tempo.inc"

; ---------------- pins ----------------
.equ TXM, 1<<PIN_UO2            ; uo_out[2]: to the EIA-485 transceiver's DI (its DE tied high); mark = 1

; ---------------- build-time constants (50 MHz) ----------------
.equ BIT, 200                   ; 4.00 us: 250 kbit/s
.equ BRK_MIN, 4600              ; 92 us: the transmitter's minimum BREAK
.equ MAB_MIN, 600               ; 12 us: the transmitter's minimum MARK AFTER BREAK
.equ PER_MIN, 60200             ; 1204 us: the transmitter's minimum BREAK to BREAK
.equ T_MAX, 0xFFFFFF            ; 335.5 ms: the longest host-set time (all of them must stay < 1 s)
.equ NSLOT_MAX, 512
.equ LEAD, 320                  ; a command's first BREAK: LEAD cycles after the RDTIME that takes it (floors permitting)
.equ CFGLEAD, 320               ; the next packet's configuration is taken CFGLEAD cycles before this packet ends
.equ CUT, 128                   ; continuous run: a new command is looked for CUT cycles before the next BREAK
.equ RD0, 600                   ; the start code is read RD0 cycles before its start bit
.equ WIN, 0x2000000             ; a floor counts only when it lies less than 2^25 cycles ahead (TIME wrap guard)
.equ OP_SEND, 0
.equ OP_STOP, 1

; ---------------- memory (byte addresses) ----------------
.equ BUF,      0xC00            ; slot k at BUF + k: slot 0 = the start code, slots 1..512 the data
.equ V_NSLOT,  0xF00            ; host: data slots per packet, 1..512
.equ V_BREAK,  0xF04            ; host: BREAK, cycles (>= 4600)
.equ V_MAB,    0xF08            ; host: MARK AFTER BREAK, cycles (>= 600)
.equ V_MTBS,   0xF0C            ; host: mark time between slots, cycles
.equ V_MBB,    0xF10            ; host: mark before break, cycles (from the end of the last stop bit)
.equ V_PERIOD, 0xF14            ; host: minimum BREAK to BREAK, cycles (raised to 60200)
.equ V_N,      0xF20            ; in force: data slots
.equ V_BK,     0xF24            ; in force: BREAK
.equ V_MB,     0xF28            ; in force: MAB
.equ V_MT,     0xF2C            ; in force: MTBS
.equ V_BB,     0xF30            ; in force: MBB
.equ V_PD,     0xF34            ; in force: BREAK to BREAK
.equ V_END,    0xF38            ; end of the last stop bit of the last packet
.equ V_TB,     0xF3C            ; start of the last BREAK
.equ V_HAVE,   0xF60            ; 1 once a packet was sent (the floors apply)
.equ V_LEFT,   0xF64            ; packets left in this command (0: continuous)
.equ V_SENT,   0xF68            ; packets sent by this command
.equ CNT_PKT,  0xF40            ; packets sent
.equ CNT_CLAMP,0xF44            ; configuration fields clamped (once per field per packet)
.equ CNT_DROP, 0xF48            ; C2H tokens dropped (FIFO full)
.equ CNT_CMD,  0xF4C            ; commands taken

; =========================================================================
start:  setp    TXM                      ; mark (POUT resets to 0, a space)
        sw      r0, [r0 + V_HAVE]
        sw      r0, [r0 + CNT_PKT]       ; the counters count from the start (SRAM survives a chip reset)
        sw      r0, [r0 + CNT_CLAMP]
        sw      r0, [r0 + CNT_DROP]
        sw      r0, [r0 + CNT_CMD]
idle:   pop     r1                       ; the next command
        li      r6, 0                    ; taken while idle: its BREAK is placed from now
cmd:    lw      r2, [r0 + CNT_CMD]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CMD]
        srli    r2, r1, 24
        bnz     r2, notsend
        slli    r1, r1, 8
        srli    r1, r1, 8                ; count (0: continuous)
        sw      r1, [r0 + V_LEFT]
        sw      r0, [r0 + V_SENT]
        bnz     r6, cmdat                ; taken at a cut-off: it starts at the BREAK the run had placed (r3), config read
        rdtime  r3
        call    config
        addi    r3, r3, LEAD             ; earliest BREAK
        b       floors                   ; r6 = 0: a command's first packet does not look for the next command
cmdat:  li      r6, 0
        b       brk1
notsend:
        li      r3, OP_STOP
        bne     r2, r3, badcmd
        li      r1, 2 << 24              ; STOP: nothing to stop
        call    report
        b       idle
badcmd: li      r1, 3 << 24
        or      r1, r1, r2
        call    report
        b       idle

; ---- one packet: BREAK, MAB, slot 0 .. slot N; r3 = the earliest BREAK start ----
pnext:  li      r2, CFGLEAD              ; r3 = the end of this packet: CFGLEAD cycles before it, the next one's configuration
        sub     r2, r3, r2
        waitt   r2, 0
        call    config
floors: lw      r1, [r0 + V_HAVE]
        bz      r1, brk
        li      r4, WIN
        lw      r1, [r0 + V_END]         ; mark before break
        lw      r2, [r0 + V_BB]
        add     r1, r1, r2
        sub     r2, r1, r3
        bgeu    r2, r4, fl1
        mov     r3, r1
fl1:    lw      r1, [r0 + V_TB]          ; BREAK to BREAK
        lw      r2, [r0 + V_PD]
        add     r1, r1, r2
        sub     r2, r1, r3
        bgeu    r2, r4, brk
        mov     r3, r1
brk:    bz      r6, brk1
        li      r2, CUT                  ; continuous run: CUT cycles before the BREAK, is there a new command?
        sub     r2, r3, r2
        waitt   r2, 0
        popnb   r6
        bto     brk0
        lw      r1, [r0 + V_SENT]        ; yes: the run ends here, its token, then the command
        slli    r1, r1, 8
        srli    r1, r1, 8
        li      r2, 1 << 24
        or      r1, r1, r2
        call    report
        mov     r1, r6
        li      r6, 1                    ; the command takes over this BREAK (r3)
        b       cmd
brk0:   li      r6, 1
brk1:   sw      r3, [r0 + V_TB]
        clrpt   r3, TXM                  ; BREAK
        lw      r1, [r0 + V_BK]
        add     r3, r3, r1
        setpt   r3, TXM                  ; MARK AFTER BREAK
        lw      r1, [r0 + V_MB]
        add     r3, r3, r1               ; r3 = the start bit of slot 0
        li      r2, RD0
        sub     r2, r3, r2
        waitt   r2, 0                    ; the start code is read RD0 cycles before its start bit
        lw      r4, [r0 + V_N]
        li      r5, 0
slot:   lb      r1, [r5 + BUF]
        ori     r1, r1, 0x300            ; two stop bits above the data
        slli    r1, r1, 11               ; the start bit (0) at bit 10, the pin; the data LSB first above it
        li      r2, 11
bit:    outt    r1, r3, TXM              ; pin 10 <- bit 10 of r1 at r3
        srli    r1, r1, 1
        addi    r3, r3, BIT
        djnz    r2, bit
        addi    r5, r5, 1
        blt     r4, r5, pdone
        lw      r2, [r0 + V_MT]          ; mark time between slots
        add     r3, r3, r2
        b       slot
pdone:  sw      r3, [r0 + V_END]         ; the end of the last stop bit
        li      r1, 1
        sw      r1, [r0 + V_HAVE]
        lw      r1, [r0 + CNT_PKT]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_PKT]
        lw      r1, [r0 + V_SENT]
        addi    r1, r1, 1
        sw      r1, [r0 + V_SENT]
        lw      r1, [r0 + V_LEFT]
        li      r6, 1                    ; continuous: look for a command before the next BREAK
        bz      r1, pnext
        li      r6, 0
        addi    r1, r1, -1
        sw      r1, [r0 + V_LEFT]
        bnz     r1, pnext                ; more packets of this count
        waitt   r3, 0                    ; the last stop bit is on the wire
        lw      r1, [r0 + V_SENT]        ; SEND n done
        call    report
        b       idle

; =========================================================================
; report: r1 = token, pushed without blocking; a full C2H drops it and counts it. Clobbers r1.
report: pushnb  r1
        bnto    rp1
        lw      r1, [r0 + CNT_DROP]
        addi    r1, r1, 1
        sw      r1, [r0 + CNT_DROP]
rp1:    ret

; config: the host's words, clamped, into the words in force. Clobbers r1, r2.
config: lw      r1, [r0 + V_NSLOT]       ; the host's six words, copied in one go (44 cycles), then clamped in place
        sw      r1, [r0 + V_N]
        lw      r1, [r0 + V_BREAK]
        sw      r1, [r0 + V_BK]
        lw      r1, [r0 + V_MAB]
        sw      r1, [r0 + V_MB]
        lw      r1, [r0 + V_MTBS]
        sw      r1, [r0 + V_MT]
        lw      r1, [r0 + V_MBB]
        sw      r1, [r0 + V_BB]
        lw      r1, [r0 + V_PERIOD]
        sw      r1, [r0 + V_PD]
        lw      r1, [r0 + V_N]
        li      r2, 1
        bgeu    r1, r2, cg1
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg1:    li      r2, NSLOT_MAX
        bgeu    r2, r1, cg2
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg2:    sw      r1, [r0 + V_N]
        lw      r1, [r0 + V_BK]
        li      r2, BRK_MIN
        bgeu    r1, r2, cg3
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg3:    li      r2, T_MAX
        bgeu    r2, r1, cg4
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg4:    sw      r1, [r0 + V_BK]
        lw      r1, [r0 + V_MB]
        li      r2, MAB_MIN
        bgeu    r1, r2, cg5
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg5:    li      r2, T_MAX
        bgeu    r2, r1, cg6
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg6:    sw      r1, [r0 + V_MB]
        lw      r1, [r0 + V_MT]
        li      r2, T_MAX
        bgeu    r2, r1, cg7
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg7:    sw      r1, [r0 + V_MT]
        lw      r1, [r0 + V_BB]
        li      r2, T_MAX
        bgeu    r2, r1, cg8
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg8:    sw      r1, [r0 + V_BB]
        lw      r1, [r0 + V_PD]
        li      r2, PER_MIN
        bgeu    r1, r2, cg9
        mov     r1, r2                   ; the default 0 lands here: not counted
cg9:    li      r2, T_MAX
        bgeu    r2, r1, cg10
        mov     r1, r2
        lw      r2, [r0 + CNT_CLAMP]
        addi    r2, r2, 1
        sw      r2, [r0 + CNT_CLAMP]
cg10:   sw      r1, [r0 + V_PD]
        ret

; =========================================================================
; image defaults (the host overwrites them through the host port)
; =========================================================================
.org V_NSLOT/4
.word 512, 8800, 800, 0, 0, 0           ; 512 slots, BREAK 176 us, MAB 16 us, no MTBS, no MBB, BREAK to BREAK floor 1204 us
