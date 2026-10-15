; spi_regdev.s -- an nRF24L01-style SPI register device on the uio pins (a protocol TEMPO was not designed for),
; built on the CS-aware target of spi_slave.s: one thread, SER0 = receiver, SER1 = transmitter, park clock on
; uo_out[7] (pin 15, leave unconnected).  Pins: CS = uio[0], MOSI = uio[1], MISO = uio[2], SCK = uio[3].
; Host, once at start: H2C word 0 = config c[0] = CPOL, c[1] = CPHA, c[2] = MSB first (an nRF24L01 is mode 0, MSB first).
;
; Protocol (nRF24L01 datasheet section 8.3): the command byte shifts in while STATUS (register 7) shifts out;
; data bytes follow.
;   R_REGISTER 000AAAAA : data bytes out = register A, byte 0 first (a 5-byte address register LSB first)
;   W_REGISTER 001AAAAA : data bytes in -> register A (bits 6:4 of STATUS are write-1-to-clear); the bytes shifted
;                         out meanwhile are the register's old contents
;   NOP 0xFF and any other command: STATUS, then the data bytes read register (cmd & 31); nothing is written
;   (payload FIFOs, FLUSH_*, the radio: not emulated).
; Register file: 32 registers x 8 bytes at 0x400 (register A at 0x400 + 8*A) with the datasheet reset values in the
; program image; reads and writes auto-increment through the file (wrapping at 256 bytes).  The host reads and
; writes it with READ_MEM / WRITE_MEM (e.g. sets STATUS.RX_DR, 0x40, and watches the master clear it).
; A data byte cut short by CS rising is discarded: the register keeps its value.
; C2H token per frame (PUSHNB, dropped when C2H is full):
;   [15:0] bytes received, the command included   [18:16] bits of an unfinished last byte, discarded
;   [22] late: a frame began before the device had re-armed (CS high below the limit); it was skipped whole
;        (nothing read or written, MISO released) and this token, with no data, reports it
;   [31:24] the command byte (0 when none arrived)
;
; Timing contract, cycles of the 50 MHz clock (measured on the ISS and the RTL):
;   SCK period  >= 32 (1.56 MHz) in modes 0 and 2, >= 52 (0.96 MHz) in modes 1 and 3: the first data byte
;               depends on the command still shifting in and must be queued before the next leading edge
;               (CPHA 0: its first bit is driven when it is queued) or before the next leading edge, which drives
;               it (CPHA 1).  Every later byte is queued a byte ahead.
;   CS fall -> first SCK edge >= 20;  CS high >= 100 after whole bytes, >= 170 after a frame cut mid-byte;
;   MISO driven 14-15 cycles after CS falls, released <= 32 cycles after CS rises in modes 0 and 2 and <= 48 in modes
;   1 and 3 (measured worst case 31 / 43): in CPHA 1 the command byte completes on the last clock edge, so the
;   command-only path finishes its reply bookkeeping before it sees CS rise.
; Thread 1: as spi_slave.s (no PINCFG, not uio0-3 / uo_out[7] / SER0 / SER1 / H2C / C2H / 0x400-0x50F).
.include "fw/lib/tempo.inc"
.equ MISO_M,    1 << PIN_UIO2
.equ PARK_PIN,  PIN_UO7
.equ PARK_M,    1 << PARK_PIN
.equ CS_LOW_W,  W_EN | (W_LOW << 5) | PIN_UIO0
.equ CS_HIGH_W, W_EN | (W_HIGH << 5) | PIN_UIO0
.equ CS_HIGH_P, (W_HIGH << 5) | PIN_UIO0
.equ TS_PEND,   3
.equ REGS,      0x400                              ; 32 x 8 bytes
.equ ST_OFF,    0x38                               ; STATUS = register 7
.equ M_LIVE,    0x500
.equ M_PARK,    0x504
.equ M_TXCFG,   0x508
.equ M_CMD,     0x50C                              ; the frame's command byte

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
        pincfg  r0                      ; (a restart: nothing driven, both units stopped)
        sstop   1
        sstop   0
        lui     r2, %hi(S_CLKSRC_EXT)   ; arm the receiver once, in timeline mode (see spi_slave.s)
        xor     r2, r4, r2
        scfg    0, r2
        li      r2, 8 << 8
        sper    0, r2
        rdtime  r2
        addi    r2, r2, 8
        sstart  0, r2
        sin     r0, 0, 8                ; arms; completes after 8 boundaries
        scfg    0, r4                   ; slave mode on the park pin: frozen
        mov     r7, r4
        jal     r4, scrub
        waitp   r0, r0, CS_HIGH_P       ; start outside a frame
        watch   CS_LOW_W
        b       rearm

; ---- a frame.  r2 = token accumulator (flags | bytes received), r3 = received byte, r4 = write pointer
; (-1: not a write), r5 = next reply offset, r7 = receiver park config
cw:     sstat   r1, 0                   ; wait for the command byte (the one deadline)
        bbs     r1, SS_RXVALID, cmd
        rdstat  r6
        bbc     r6, TS_PEND, cw
        b       fend
cmd:    sin     r3, 0, 8                ; valid: does not block
        andi    r4, r3, 0x1F
        slli    r4, r4, 3               ; register offset
        lb      r1, [r4 + REGS]
        sout    1, r1, 8                ; data byte 0 out (the holding register is free)
        addi    r5, r4, 1
        addi    r2, r2, 1
        sb      r3, [r0 + M_CMD]
        srli    r6, r3, 5
        li      r1, 1
        beq     r6, r1, poll            ; W_REGISTER: r4 = write pointer
        li      r4, -1
poll:   rdstat  r6
        bbs     r6, TS_PEND, fend
        sstat   r1, 0
        bbs     r1, SS_RXVALID, take
        sstat   r1, 1
        bbs     r1, SS_HOLDFULL, poll
        andi    r1, r5, 0xFF            ; queue the next data byte, a byte ahead
        lb      r1, [r1 + REGS]
        sout    1, r1, 8
        addi    r5, r5, 1
        b       poll
take:   sin     r3, 0, 8                ; a data byte: count it, write it if this is a write command
        addi    r2, r2, 1
        blt     r4, r0, poll            ; not a write command
        li      r1, ST_OFF
        bne     r4, r1, t_plain
        lb      r1, [r0 + REGS + ST_OFF] ; STATUS: write 1 to clear bits 6:4
        andi    r3, r3, 0x70
        and     r6, r1, r3
        sub     r3, r1, r6
t_plain:
        sb      r3, [r4 + REGS]
        addi    r4, r4, 1
        andi    r4, r4, 0xFF
        b       poll

; wbyte (link r5, used at CS rise only, when r5 is free): the take path above as a subroutine.  Uses r1, r3, r6.
wbyte:  sin     r3, 0, 8
        addi    r2, r2, 1
        blt     r4, r0, wb_ret          ; not a write command
        li      r1, ST_OFF
        bne     r4, r1, wb_plain
        lb      r1, [r0 + REGS + ST_OFF] ; STATUS: write 1 to clear bits 6:4
        andi    r3, r3, 0x70
        and     r6, r1, r3
        sub     r3, r1, r6
wb_plain:
        sb      r3, [r4 + REGS]
        addi    r4, r4, 1
        andi    r4, r4, 0xFF
wb_ret: jr      r5

; ---- CS rose
fend:   pincfg  r0                      ; MISO released
        watch   CS_LOW_W                ; latch the next CS fall from now on
        scfg    0, r7                   ; receiver frozen
        sstop   1                       ; transmitter flushed
f_last: sstat   r1, 0
        bbs     r1, SS_RXVALID, f_byte  ; a byte that completed before CS rose
        bfe     r1, r1, 16, 8           ; rx_bits_left
        li      r6, 8
        sub     r1, r6, r1
        andi    r1, r1, 7
        bz      r1, f_tok
        slli    r6, r1, 16
        or      r2, r2, r6
        jal     r4, scrub
f_tok:  andi    r6, r2, 0xFFFF
        bz      r6, f_push              ; no command byte arrived
        lb      r6, [r0 + M_CMD]
        slli    r6, r6, 24
        or      r2, r2, r6
f_push: pushnb  r2
rearm:  lw      r1, [r0 + M_TXCFG]
        scfg    1, r1
        li      r2, 0
        lw      r6, [r0 + M_LIVE]
        li      r7, MISO_M
        rdstat  r1
        bbs     r1, TS_PEND, late       ; CS fell again before we were ready
idle:   waite   r1, r0                  ; CS low
        lb      r1, [r0 + REGS + ST_OFF]
        sout    1, r1, 8                ; byte 0 out: STATUS, as it is when CS falls
        sstart  1, r0
        pincfg  r7                      ; MISO driven
        scfg    0, r6                   ; receiver follows SCK
        watch   CS_HIGH_W
        lw      r7, [r0 + M_PARK]
        b       cw
f_byte: andi    r6, r2, 0xFFFF
        bnz     r6, f_data
        sin     r3, 0, 8                ; the command byte completed as CS rose
        sb      r3, [r0 + M_CMD]
        addi    r2, r2, 1
        b       f_last
f_data: jal     r5, wbyte
        b       f_last
late:   waitp   r0, r0, CS_HIGH_P       ; skip that frame whole (MISO stays released) and report it
        watch   CS_LOW_W
        lui     r2, 0x40
        pushnb  r2
        b       rearm

; ---- scrub (link r4; r7 = the receiver's park config): see spi_slave.s.  Uses r1, r3, r6.
scrub:  sstat   r1, 0
        bbc     r1, SS_RXVALID, sc_bits
        sin     r0, 0, 8
sc_bits:
        bfe     r3, r1, 16, 8
        li      r6, 8
        beq     r3, r6, sc_ret
        bz      r3, sc_ret
        bfe     r6, r7, 19, 1
        xori    r1, r6, 1
sc_pls: outpb   r1, PARK_M
        outpb   r6, PARK_M
        djnz    r3, sc_pls
        sin     r0, 0, 8
sc_ret: jr      r4

; ---- register file reset values (nRF24L01 datasheet table 28), 8 bytes per register
.org 0x100
        .byte 0x08,0,0,0,0,0,0,0                       ; 00 CONFIG
        .byte 0x3F,0,0,0,0,0,0,0                       ; 01 EN_AA
        .byte 0x03,0,0,0,0,0,0,0                       ; 02 EN_RXADDR
        .byte 0x03,0,0,0,0,0,0,0                       ; 03 SETUP_AW
        .byte 0x03,0,0,0,0,0,0,0                       ; 04 SETUP_RETR
        .byte 0x02,0,0,0,0,0,0,0                       ; 05 RF_CH
        .byte 0x0E,0,0,0,0,0,0,0                       ; 06 RF_SETUP
        .byte 0x0E,0,0,0,0,0,0,0                       ; 07 STATUS
        .byte 0,0,0,0,0,0,0,0                          ; 08 OBSERVE_TX
        .byte 0,0,0,0,0,0,0,0                          ; 09 RPD
        .byte 0xE7,0xE7,0xE7,0xE7,0xE7,0,0,0           ; 0A RX_ADDR_P0
        .byte 0xC2,0xC2,0xC2,0xC2,0xC2,0,0,0           ; 0B RX_ADDR_P1
        .byte 0xC3,0,0,0,0,0,0,0                       ; 0C RX_ADDR_P2
        .byte 0xC4,0,0,0,0,0,0,0                       ; 0D RX_ADDR_P3
        .byte 0xC5,0,0,0,0,0,0,0                       ; 0E RX_ADDR_P4
        .byte 0xC6,0,0,0,0,0,0,0                       ; 0F RX_ADDR_P5
        .byte 0xE7,0xE7,0xE7,0xE7,0xE7,0,0,0           ; 10 TX_ADDR
        .byte 0,0,0,0,0,0,0,0                          ; 11 RX_PW_P0
        .byte 0,0,0,0,0,0,0,0                          ; 12 RX_PW_P1
        .byte 0,0,0,0,0,0,0,0                          ; 13 RX_PW_P2
        .byte 0,0,0,0,0,0,0,0                          ; 14 RX_PW_P3
        .byte 0,0,0,0,0,0,0,0                          ; 15 RX_PW_P4
        .byte 0,0,0,0,0,0,0,0                          ; 16 RX_PW_P5
        .byte 0x11,0,0,0,0,0,0,0                       ; 17 FIFO_STATUS
        .byte 0,0,0,0,0,0,0,0                          ; 18
        .byte 0,0,0,0,0,0,0,0                          ; 19
        .byte 0,0,0,0,0,0,0,0                          ; 1A
        .byte 0,0,0,0,0,0,0,0                          ; 1B
        .byte 0,0,0,0,0,0,0,0                          ; 1C DYNPD
        .byte 0,0,0,0,0,0,0,0                          ; 1D FEATURE
        .byte 0,0,0,0,0,0,0,0                          ; 1E
        .byte 0,0,0,0,0,0,0,0                          ; 1F
