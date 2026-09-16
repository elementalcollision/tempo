; trigger.s — protocol-aware trigger / glitch scheduler (hardware-debugging demo).
;
; Watches a UART line (115200 8N1 on pin 19, e.g. a target's console TX) and,
; when the last bytes received equal a host-supplied pattern, drives a pulse on
; pin 10 that starts OFFSET cycles after the end of the matched frame's stop bit
; and lasts WIDTH cycles (both in 20 ns steps at 50 MHz). The pulse is placed
; from the watcher's timestamp of the frame's start bit, not from the moment
; the CPU noticed the match, so its position has no software jitter: it does
; not depend on when the frame arrived relative to the thread's slot, nor on
; what the other thread is doing. This is what fault-injection and trigger
; tools (ChipWhisperer "UART trigger" + ext_offset, PhyWhisperer) implement in
; dedicated hardware; here it is 40 instructions.
;
; Host protocol: a parameter block in memory (byte addresses below), written
; with WRITE_MEM before `run` and updated at any time (e.g. to sweep OFFSET in
; 1-cycle steps between frames). Each pulse pushes two words to the C2H FIFO:
; the scheduled rise time (TIME domain) and the thread status word (bit 2 =
; LATE: the pulse could not be placed because OFFSET was too small; the flag is
; cleared again so it refers to one pulse). Frames with framing errors are
; ignored. Matches do not overlap: the byte history is cleared after a pulse.
; After P_COUNT pulses the program waits for the last pulse and halts with 0
; (P_COUNT = 0: run until the host stops it).
;
; Thread 1 (optional, .org 0x200, host sets PC1 = 0x200) is a "noise" thread
; that toggles pin 11 and hammers memory as fast as it can, to demonstrate that
; it cannot move the pulse by a single cycle.
.include "fw/lib/tempo.inc"
.equ PIN_RX,    PIN_UI3             ; 19: the line being watched
.equ PIN_TRIG,  PIN_UO2             ; 10: trigger / glitch output (idle low)
.equ PIN_NOISE, PIN_UO3             ; 11: toggled by thread 1
.equ TRIG_MASK, 1 << PIN_TRIG
.equ HALF_BIT,  217                 ; 434.03 / 2 cycles at 115200, 50 MHz
.equ FRAME_CYC, 4340                ; start edge -> end of the stop bit (10 bits)
; parameter block (byte addresses)
.equ P_PATTERN, 0x0FE0              ; bytes to match, most recently received in bits 7:0
.equ P_MASK,    0x0FE4              ; 0xFF (1 byte), 0xFFFF (2), 0xFFFFFF (3), 0xFFFFFFFF (4)
.equ P_OFFSET,  0x0FE8              ; pulse start: cycles after the matched frame's stop bit
.equ P_WIDTH,   0x0FEC              ; pulse width in cycles (>= 1)
.equ P_COUNT,   0x0FF0              ; halt after this many pulses (0 = run forever)
.equ SCRATCH,   0x0FF8              ; thread 1 scratch word

; r1 temp, r2 timestamp / rise time, r3 received word, r4 byte history,
; r5 fall time, r6 pulses fired
        clrp    TRIG_MASK
        li      r1, S_RXEN | (PIN_RX << S_INPIN)
        scfg    0, r1
        li      r1, UART_115200
        sper    0, r1
byte:   waitp   r2, r0, PIN_RX, W_FALL   ; r2 = cycle of the start-bit edge (exact)
        addi    r1, r2, HALF_BIT
        sstart  0, r1                    ; sample at the centre of every bit
        sin     r3, 0, 10                ; start + 8 data + stop, LSB first
        sstop   0
        bbs     r3, 0, byte              ; start bit must be 0
        bbc     r3, 9, byte              ; stop bit must be 1
        srli    r3, r3, 1
        andi    r3, r3, 0xFF
        slli    r4, r4, 8
        or      r4, r4, r3               ; history = (history << 8) | byte
        lw      r1, [r0 + P_MASK]
        and     r5, r4, r1
        lw      r1, [r0 + P_PATTERN]
        bne     r5, r1, byte
        ; matched: place the pulse relative to the frame's timestamp
        lw      r1, [r0 + P_OFFSET]
        addi    r2, r2, FRAME_CYC
        add     r2, r2, r1               ; rise = edge + FRAME_CYC + OFFSET
        lw      r1, [r0 + P_WIDTH]
        add     r5, r2, r1               ; fall = rise + WIDTH
        setpt   r2, TRIG_MASK
        clrpt   r5, TRIG_MASK
        rdstatc r1                       ; bit 2 = LATE (then cleared)
        push    r2
        push    r1
        mov     r4, r0                   ; non-overlapping matches
        addi    r6, r6, 1
        lw      r1, [r0 + P_COUNT]
        bne     r6, r1, byte
        waitt   r5, 1                    ; let the last pulse finish
        halt    0

; ---------------- thread 1: noise ----------------
.org 0x200
noise:  setp    1 << PIN_NOISE
        lw      r1, [r0 + SCRATCH]
        clrp    1 << PIN_NOISE
        addi    r1, r1, 1
        sw      r1, [r0 + SCRATCH]
        b       noise
