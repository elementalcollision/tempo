; ps2_keyboard.s -- PS/2 keyboard DEVICE emulation, single thread (PRD S3).
;
; TEMPO plays the keyboard: it drives CLK and DATA open-drain and generates
; the clock in both directions, exactly as a real PS/2 keyboard does. Thread
; 0 does everything; thread 1 is left free for the host to use.
;
; Standard: IBM Personal System/2 Hardware Interface Technical Reference
; (1988) -- like the USB 2.0 citations in usb_ls_device.s, cited inline by
; chapter and figure, not linked (external, not in this repo).
;   * "Keyboard and Auxiliary Device Controller (Type 1)": "Auxiliary
;     Device/System Timings" Fig 7 (bit definitions), "System Receiving
;     Data" steps 1-7 / Fig 8 (device -> host bit timing: T1 DATA-change to
;     CLK-fall 5-25 us, T2 CLK-rise to DATA-change 5..(T4-5) us, T3 CLK low
;     30-50 us, T4 CLK high 30-50 us, T5 CLK high > 50 us before the next
;     transmission), "System Sending Data" steps 1-8 / Fig 9 (host -> device:
;     CLK low/high 30-50 us, device samples DATA 5-25 us after the rise), and
;     "Signals" Fig 10 (open collector, pulled up externally).
;   * "Keyboards (101- and 102-Key)": "Buffer", "Power-On Routine",
;     "Commands from the System" (Fig 1), "Commands to the System" (Fig 6),
;     "Set 2 Scan-Code Tables" (Figs 12-16), "Clock and Data Signals", "Data
;     Stream" (Fig 18), "Data Output", "Data Input".
;
; Pins (both open-drain, docs/spec/ISA.md 1.4/4.6): CLK = uio0 (pin 0),
; DATA = uio1 (pin 1). LEDs (Set/Reset Status Indicators, command 0xED):
; Scroll = pin 10, Num = pin 11, Caps = pin 12 (uo_out[4:2]).
;
; Host (SPI) protocol.
;   H2C key-event word:
;     [7:0]  set-2 make code
;     [8]    break (send the F0 prefix first)
;     [9]    extended (send the E0 prefix first)
;     [10]   raw: queue [7:0] alone, ignoring [9:8]
;     0xFFFFFFFF: release both lines and `halt 0`
;   C2H: `PUSHNB 0x100|b` for every host-to-device byte accepted with good
;   parity (never blocks; the host byte is simply dropped via the C2H
;   FIFO's own overflow if C2H is full -- C_DROP counts a different thing,
;   a key event dropped while scanning is disabled).
;
; Parameter block (host-patchable before `run`; byte addresses, all in core
; clocks at 50 MHz) and state/counters: see the SRAM MAP below. The defaults
; meet every IBM figure with margin at 50 MHz; P_LOW/P_HIGH in [1500,2500],
; P_T1 in [250,1250] with P_HIGH-P_T1>=350, P_SAMP in
; [350, min(1250, P_HIGH-P_T1-50)] and P_IDLE>=2560 all run clean (no LATE,
; no model error) on the ISS sweep in test/tempo_tb/tests/test_ps2_iss.py.
;
; Register discipline:
;   r6 = TIME CLK was last known low -- idle loop only; reloaded from
;        S_TEND (the last generated CLK rise, or an abort time) after every
;        frame, so a stale r6 is never read across a transmit/receive.
;   r7 = link register (`CALL`/`RET`, ISA.md 6). A leaf call is fine as is;
;        a routine that itself calls another (send_resp/send_scan wrapping
;        tx_byte) saves r7 to S_LR1 first, since there is only one r7.
;   r1-r5 = scratch, not preserved across calls.
;
; Known limitation (the 11th-clock race): tb_bit's last contention check
; before the 11th CLK fall is the INT CHK_PRE (16) cycles before it. A host
; inhibit that starts in the last 18 cycles (0.36 us) before that fall is
; not seen: the byte is counted sent (C_TX) and is not resent, although the
; host has seen only 10 device clocks. An inhibit 20 or more cycles earlier
; aborts the frame and the byte is resent whole; an inhibit after the 11th
; fall is the normal post-frame inhibit and aborts nothing. IBM "Data Input"
; does not allow the system to inhibit a transmission beyond the 10th clock.
;
; A command received while a Reset (0xFF) is still waiting for its own
; lines-high acceptance window overrides that Reset -- IBM "Reset (Hex FF)":
; "until another command is sent that overrides the previous command".
;
; Why timed bit-banging, not the serializers (docs/spec/PROGRAMMING.md 3,
; 10): a bit period is 4000 cycles (80 us) -- about 2000 instruction slots,
; of which this firmware uses on the order of 30 -- so software timing has
; enormous margin. SPI mode CPOL=1/CPHA=0 changes data at the rising edge,
; which violates Fig 8's T2 (>=5 us after the rise); the serializer cannot
; place the start bit's own T1 before the first CLK fall, cannot check for
; host contention per bit, cannot abort mid-byte without `SSTOP` (which
; clears tx_en/rx_en/clk_gen on every call, ISA.md 4.7) plus a full `SCFG`
; re-issue, and has no receive-direction extra clocks or ACK bit.
;
; Why INT checkpoints, not the watcher, for contention: this device drives
; CLK itself, so a CLK watcher would fire on the device's own edges, not the
; host's. Host contention (an 8042-style inhibit) is only visible while CLK
; is released, so the firmware samples CLK with plain `INT` at two points
; per bit -- CHK_PRE cycles before each fall it is about to drive, and
; CHK_REL cycles after each release -- both chosen so the per-thread timed-
; output queue (depth 2, ISA.md 4.5) is always empty at the check, so
; `SETP` at that point releases both lines at once with nothing queued to
; fire late.
;
; SRAM map (byte addresses; state is zeroed by `start`, so the loaded image
; need not cover it):
;   0x000        j start
;   0x004 P_LOW  CLK low half-period       (default 2000 = 40 us)
;   0x008 P_HIGH CLK high half-period      (default 2000 = 40 us)
;   0x00C P_T1   DATA change -> CLK fall   (default 1000 = 20 us)
;   0x010 P_IDLE CLK high before start bit (default 2750 = 55 us)
;   0x014 P_SAMP RX sample after CLK rise  (default  750 = 15 us)
;   0x018 P_LEAD RTS seen -> first RX fall (default 2000 = 40 us)
;   0x01C P_ACC  reset-ACK acceptance wait (default 25500 = 510 us)
;   0x020 P_BAT  BAT duration after reset  (default 20,000,000 = 400 ms)
;   0x024 P_POR  BAT duration after power-on (default 30,000,000 = 600 ms)
;   0xE00 S_LEDS current LED bits
;   0xE04 S_MODE 0 normal, 1 awaiting ED option, 2 F3, 3 F0, 4 reset (awaiting acceptance)
;   0xE08 S_EN   scanning enabled
;   0xE0C S_LAST last byte sent other than FE (for Resend)
;   0xE10 S_RQ   pending response bytes, packed LSB first
;   0xE14 S_RQN  number of pending response bytes
;   0xE18 S_SBH  scan-ring head
;   0xE1C S_SBN  scan-ring count
;   0xE20 S_TYPM typematic value (stored only; typematic repeat is a host job)
;   0xE24 S_TXB  byte currently being transmitted
;   0xE28 S_LR1  saved r7 (one level of nested CALL)
;   0xE2C S_LR2  saved r7 (reserved; unused at one level of nesting today)
;   0xE30 S_TEND TIME of the last CLK rise this device generated, or of an abort
;   0xE34 S_SET  scan-code set last selected by the host (F0); set 2 is what
;                key_event encodes -- F0 with option 1..3 only records the
;                value for the host to read back over READ_MEM
;   0xE40 C_TX    frames sent
;   0xE44 C_TXAB  frames aborted by host inhibit
;   0xE48 C_RX    host->device frames received with good parity
;   0xE4C C_PAR   host parity errors
;   0xE50 C_FRM   host framing errors (stop bit 0)
;   0xE54 C_HAB   host aborted its own frame (held CLK low)
;   0xE58 C_OVR   scan-ring overrun (key dropped)
;   0xE5C C_LATE  a timed op was queued after its deadline (RDSTATC bit 2)
;   0xE60 C_DROP  key event dropped while scanning disabled
;   0xE80..0xEBF  16-word scan-code ring
.include "fw/lib/tempo.inc"

.equ CLK, PIN_UIO0
.equ DAT, PIN_UIO1
.equ CLK_M, 1<<CLK
.equ DAT_M, 1<<DAT
.equ LED_SH, PIN_UO2
.equ LED_M, 7<<PIN_UO2
.equ CHK_REL, 300               ; contention check 6 us after our own CLK release
.equ CHK_PRE, 16                ; contention check 16 cycles before our own CLK fall
.equ TX_LEAD, 200               ; decide whether to start a byte this long before the start bit
.equ SETTLE, 10                 ; our own uio release reaches PINS 3 cycles later (ISA.md 1.4); leave margin

; ---- parameter block (host-patchable before run; byte addresses) ----
.equ A_LOW,  0x04
.equ A_HIGH, 0x08
.equ A_T1,   0x0C
.equ A_IDLE, 0x10
.equ A_SAMP, 0x14
.equ A_LEAD, 0x18
.equ A_ACC,  0x1C
.equ A_BAT,  0x20
.equ A_POR,  0x24

; ---- state (byte addresses) ----
.equ S_LEDS, 0xE00
.equ S_MODE, 0xE04
.equ S_EN,   0xE08
.equ S_LAST, 0xE0C
.equ S_RQ,   0xE10
.equ S_RQN,  0xE14
.equ S_SBH,  0xE18
.equ S_SBN,  0xE1C
.equ S_TYPM, 0xE20
.equ S_TXB,  0xE24
.equ S_LR1,  0xE28
.equ S_LR2,  0xE2C
.equ S_TEND, 0xE30              ; TIME of the last CLK rise we generated (or of an abort)
.equ S_SET,  0xE34              ; scan-code set the host last selected (F0); set 2 is what the key helper encodes
.equ C_TX,   0xE40
.equ C_TXAB, 0xE44
.equ C_RX,   0xE48
.equ C_PAR,  0xE4C
.equ C_FRM,  0xE50
.equ C_HAB,  0xE54
.equ C_OVR,  0xE58
.equ C_LATE, 0xE5C
.equ C_DROP, 0xE60
.equ SB_BASE, 0xE80              ; 16-word scan-code ring
.equ S_END,  0xEC0

.equ M_NORM, 0
.equ M_ED,   1
.equ M_F3,   2
.equ M_F0,   3
.equ M_RST,  4

        j       start
.org 1
        .word   2000            ; P_LOW   CLK low, 40 us
        .word   2000            ; P_HIGH  CLK high, 40 us
        .word   1000            ; P_T1    DATA change -> CLK fall, 20 us
        .word   2750            ; P_IDLE  CLK high before a start bit, 55 us
        .word   750             ; P_SAMP  RX sample after CLK rise, 15 us
        .word   2000            ; P_LEAD  RTS seen -> first RX CLK fall, 40 us
        .word   25500           ; P_ACC   reset ACK accepted: lines high 510 us
        .word   20000000        ; P_BAT   BAT after reset, 400 ms
        .word   30000000        ; P_POR   BAT after power-on, 600 ms
.org 12
start:
        setp    CLK_M|DAT_M             ; release values before open drain: no glitch
        li      r1, (CLK_M|DAT_M) << 8
        pincfg   r1
        li      r1, S_LEDS
        li      r2, S_END
zl:     sw      r0, [r1 + 0]
        addi    r1, r1, 4
        bne     r1, r2, zl
        lw      r1, [r0 + A_POR]
        call    bat
        rdtime  r6

; ---------------------------------------------------------------- idle
; Polled about every 38 cycles (3 loads): CLK low (own frame in
; progress or a fresh inhibit), request-to-send (CLK high, DATA low), a
; pending response or scan byte whose P_IDLE gap has elapsed, or a key event
; from the host FIFO. IBM only requires this poll at intervals up to 10 ms.
idle:   inp     r1
        bbc     r1, CLK, i_low
        bbc     r1, DAT, rts            ; CLK high, DATA low: host request-to-send
        rdtime  r2
        sub     r2, r2, r6              ; cycles CLK has been continuously high
        lw      r4, [r0 + S_RQN]
        bnz     r4, i_resp
        lw      r5, [r0 + S_MODE]
        li      r4, M_RST
        beq     r5, r4, i_rst
        bnz     r5, i_poll              ; awaiting an option byte: no scan output yet
        lw      r4, [r0 + S_SBN]
        bz      r4, i_poll
        lw      r4, [r0 + A_IDLE]
        add     r3, r6, r4              ; start bit exactly P_IDLE after CLK was last low
        addi    r4, r4, -TX_LEAD
        blt     r2, r4, i_poll
        call    send_scan
        lw      r6, [r0 + S_TEND]
        b       idle
i_resp: lw      r4, [r0 + A_IDLE]
        add     r3, r6, r4
        addi    r4, r4, -TX_LEAD
        blt     r2, r4, i_poll
        call    send_resp
        lw      r6, [r0 + S_TEND]
        b       idle
i_rst:  lw      r4, [r0 + A_ACC]
        blt     r2, r4, i_poll
        lw      r1, [r0 + A_BAT]
        call    bat
        rdtime  r6
        b       idle
i_low:  rdtime  r6
i_poll: popnb   r1
        bto     idle
        call    key_event
        b       idle

; ---------------------------------------------------------------- receive
; A request-to-send (CLK high, DATA low, IBM "Data Input"): confirm 1 us
; later against a glitch, then clock the 10-11 bit frame in.
rts:    rdtime  r3
        addi    r4, r3, 50              ; confirm 1 us later (glitch filter)
        int     r4, r4
        bbc     r4, CLK, i_low
        bbs     r4, DAT, idle
        lw      r4, [r0 + A_LEAD]
        add     r3, r3, r4              ; first CLK fall
        call    rx_byte
        li      r4, -1
        beq     r1, r4, rx_done         ; host aborted its own frame
        bbc     r1, 9, rx_ferr          ; stop bit 0 (after any extra framing-error clocks)
        andi    r4, r1, 0x1FF           ; odd parity over data + parity bit
        srli    r5, r4, 8
        xor     r4, r4, r5
        andi    r4, r4, 0xFF
        srli    r5, r4, 4
        xor     r4, r4, r5
        srli    r5, r4, 2
        xor     r4, r4, r5
        srli    r5, r4, 1
        xor     r4, r4, r5
        bbc     r4, 0, rx_perr
        andi    r1, r1, 0xFF
        lw      r4, [r0 + C_RX]
        addi    r4, r4, 1
        sw      r4, [r0 + C_RX]
        ori     r4, r1, 0x100
        pushnb  r4
        call    command
        b       rx_done
rx_ferr:
        lw      r4, [r0 + C_FRM]
        addi    r4, r4, 1
        sw      r4, [r0 + C_FRM]
        b       rx_resend
rx_perr:
        lw      r4, [r0 + C_PAR]
        addi    r4, r4, 1
        sw      r4, [r0 + C_PAR]
rx_resend:
        li      r4, 0xFE                ; Resend request replaces any pending response
        sw      r4, [r0 + S_RQ]
        li      r4, 1
        sw      r4, [r0 + S_RQN]
rx_done:
        call    chk_late
        lw      r6, [r0 + S_TEND]
        b       idle

; rx_byte: r3 = time of the first CLK fall. Clocks 1..10 sample d0..d7,
; parity, stop 15 us after each rise (Fig 9 step 4-6: 5-25 us); then the
; line-control (ACK) bit on clock 11 (IBM "Data Input" step 7-8). Returns
; r1[9:0] = {stop, parity, d7..d0}, or r1 = -1 if the host held CLK low
; (aborted its own transmission) at any post-release check.
rx_byte:
        li      r2, 10
        li      r1, 0
rb_bit: clrpt   r3, CLK_M
        lw      r4, [r0 + A_LOW]
        add     r3, r3, r4
        setpt   r3, CLK_M
        addi    r4, r3, CHK_REL
        int     r4, r4                  ; our own release must be visible by now
        bbc     r4, CLK, rb_hab
        lw      r5, [r0 + A_SAMP]
        add     r4, r3, r5
        int     r4, r4
        bfe     r4, r4, DAT, 1
        srli    r1, r1, 1
        slli    r4, r4, 9
        or      r1, r1, r4
        lw      r4, [r0 + A_HIGH]
        add     r3, r3, r4              ; next fall
        djnz    r2, rb_bit
        bbs     r1, 9, rb_ack
        li      r2, 16                  ; framing error: keep clocking until DATA is released
rb_fr:  clrpt   r3, CLK_M
        lw      r4, [r0 + A_LOW]
        add     r3, r3, r4
        setpt   r3, CLK_M
        addi    r4, r3, CHK_REL
        int     r4, r4
        bbc     r4, CLK, rb_hab
        lw      r5, [r0 + A_SAMP]
        add     r4, r3, r5
        int     r4, r4
        lw      r5, [r0 + A_HIGH]
        add     r3, r3, r5
        bbs     r4, DAT, rb_ack         ; released: now the line-control bit
        djnz    r2, rb_fr
        b       rb_hab                  ; host never released DATA: give up
rb_ack: lw      r4, [r0 + A_T1]
        sub     r4, r3, r4
        clrpt   r4, DAT_M               ; line-control (ACK) bit, T1 before clock 11
        clrpt   r3, CLK_M
        lw      r4, [r0 + A_LOW]
        add     r3, r3, r4
        setpt   r3, CLK_M
        sw      r3, [r0 + S_TEND]
        lw      r4, [r0 + A_HIGH]
        lw      r5, [r0 + A_T1]
        sub     r4, r4, r5
        add     r4, r3, r4
        setpt   r4, DAT_M               ; release DATA T2 after the rise
        waitt   r4, SETTLE
        ret
rb_hab: setp    CLK_M|DAT_M             ; the timed-output queue is empty at every check above
        rdtime  r4
        sw      r4, [r0 + S_TEND]
        lw      r4, [r0 + C_HAB]
        addi    r4, r4, 1
        sw      r4, [r0 + C_HAB]
        li      r1, -1
        ret

; ---------------------------------------------------------------- transmit
; tx_byte: r1 = byte. Returns r1 = 0 sent, 1 aborted by host inhibit (the
; caller leaves the byte queued to retry once the line clears).
tx_byte:
        sw      r1, [r0 + S_TXB]
        andi    r4, r1, 0xFF            ; odd parity bit = ~xor(d7..d0)
        srli    r5, r4, 4
        xor     r4, r4, r5
        srli    r5, r4, 2
        xor     r4, r4, r5
        srli    r5, r4, 1
        xor     r4, r4, r5
        xori    r4, r4, 1
        andi    r4, r4, 1
        slli    r4, r4, 9
        andi    r1, r1, 0xFF
        slli    r1, r1, 1
        or      r1, r1, r4
        ori     r1, r1, 0x400           ; {stop, parity, data, start}
        rdtime  r4                      ; r3 = requested start-bit time; not earlier
        addi    r4, r4, 20              ; than 20 cycles from now
        sub     r5, r3, r4              ; signed difference: TIME wraps every 86 s
        bge     r5, r0, tb_go
        mov     r3, r4
tb_go:  li      r2, 11
tb_bit: outtb   r1, r3, DAT_M           ; DATA <- bit k (0 drives low, 1 releases)
        lw      r4, [r0 + A_T1]
        add     r3, r3, r4              ; fall k
        addi    r4, r3, -CHK_PRE
        int     r4, r4
        bbc     r4, CLK, tb_ab          ; host holds CLK low: inhibited
        clrpt   r3, CLK_M
        lw      r4, [r0 + A_LOW]
        add     r3, r3, r4              ; rise k
        setpt   r3, CLK_M
        li      r5, 1
        beq     r2, r5, tb_last         ; after clock 11 the byte is delivered: no
                                         ; contention check left to make, so skip the
                                         ; CHK_REL margin -- but still wait for the rise
                                         ; itself (SETTLE only), so C_TX/S_TEND/S_LAST
                                         ; are recorded right after the wire finishes,
                                         ; not 300 cycles late (and not early: setpt only
                                         ; queues the rise, ISA.md 4.5, it does not block
                                         ; for it)
        addi    r4, r3, CHK_REL
        int     r4, r4
        bbc     r4, CLK, tb_ab
        b       tb_nx
tb_last: waitt   r3, SETTLE              ; our own CLK release reaches PINS SETTLE
                                         ; cycles later (ISA.md 1.4), as rb_ack also waits
tb_nx:  lw      r4, [r0 + A_HIGH]
        lw      r5, [r0 + A_T1]
        sub     r4, r4, r5
        add     r3, r3, r4              ; next DATA change, T2 after the rise
        srli    r1, r1, 1
        djnz    r2, tb_bit
        sub     r3, r3, r4              ; back to the 11th rise
        sw      r3, [r0 + S_TEND]
        lw      r1, [r0 + S_TXB]
        li      r4, 0xFE
        beq     r1, r4, tb_nl           ; a Resend is never itself the "last byte"
        sw      r1, [r0 + S_LAST]
tb_nl:  lw      r4, [r0 + C_TX]
        addi    r4, r4, 1
        sw      r4, [r0 + C_TX]
        li      r1, 0
chk_late:                               ; counts a timed op queued after its own deadline
        rdstatc r4
        bbc     r4, 2, cl_x
        lw      r4, [r0 + C_LATE]
        addi    r4, r4, 1
        sw      r4, [r0 + C_LATE]
cl_x:   ret
tb_ab:  setp    CLK_M|DAT_M
        rdtime  r4
        sw      r4, [r0 + S_TEND]
        lw      r4, [r0 + C_TXAB]
        addi    r4, r4, 1
        sw      r4, [r0 + C_TXAB]
        li      r1, 1
        ret

send_resp:
        sw      r7, [r0 + S_LR1]
        lw      r1, [r0 + S_RQ]
        andi    r1, r1, 0xFF
        call    tx_byte
        bnz     r1, sr_x
        lw      r1, [r0 + S_RQ]
        srli    r1, r1, 8
        sw      r1, [r0 + S_RQ]
        lw      r1, [r0 + S_RQN]
        addi    r1, r1, -1
        sw      r1, [r0 + S_RQN]
sr_x:   lw      r7, [r0 + S_LR1]
        ret

send_scan:
        sw      r7, [r0 + S_LR1]
        lw      r1, [r0 + S_SBH]
        slli    r1, r1, 2
        lw      r1, [r1 + SB_BASE]
        call    tx_byte
        bnz     r1, ss_x
        lw      r1, [r0 + S_SBH]
        addi    r1, r1, 1
        andi    r1, r1, 15
        sw      r1, [r0 + S_SBH]
        lw      r1, [r0 + S_SBN]
        addi    r1, r1, -1
        sw      r1, [r0 + S_SBN]
ss_x:   lw      r7, [r0 + S_LR1]
        ret

; ---------------------------------------------------------------- key events
; H2C word -> up to 3 raw bytes in the scan-code ring (make/break x
; extended). -1 (all ones) is the host's shutdown signal.
key_event:
        li      r4, -1
        beq     r1, r4, quit
        lw      r4, [r0 + S_EN]
        bz      r4, ke_drop
        andi    r2, r1, 0xFF
        li      r3, 1
        bbs     r1, 10, ke_put          ; raw byte: queue [7:0] alone
        bbc     r1, 8, ke_nf0
        slli    r2, r2, 8
        ori     r2, r2, 0xF0
        addi    r3, r3, 1
ke_nf0: bbc     r1, 9, ke_put
        slli    r2, r2, 8
        ori     r2, r2, 0xE0
        addi    r3, r3, 1
ke_put: lw      r4, [r0 + S_SBN]
        li      r5, 16
        sub     r5, r5, r4              ; free slots
        bltu    r5, r3, ke_ovr
ke_lp:  lw      r5, [r0 + S_SBH]
        add     r5, r5, r4
        andi    r5, r5, 15
        slli    r5, r5, 2
        andi    r1, r2, 0xFF
        sw      r1, [r5 + SB_BASE]
        srli    r2, r2, 8
        addi    r4, r4, 1
        djnz    r3, ke_lp
        sw      r4, [r0 + S_SBN]
        ret
ke_ovr: lw      r5, [r0 + C_OVR]        ; the whole key event is discarded; the IBM
        addi    r5, r5, 1               ; overrun code 0x00 takes the next free slot,
        sw      r5, [r0 + C_OVR]        ; or replaces the last byte when the ring is full
        li      r5, 16
        bltu    r4, r5, ke_ov1
        addi    r4, r4, -1
ke_ov1: lw      r5, [r0 + S_SBH]
        add     r5, r5, r4
        andi    r5, r5, 15
        slli    r5, r5, 2
        sw      r0, [r5 + SB_BASE]
        addi    r4, r4, 1
        sw      r4, [r0 + S_SBN]
        ret
ke_drop:
        lw      r4, [r0 + C_DROP]
        addi    r4, r4, 1
        sw      r4, [r0 + C_DROP]
        ret
quit:   setp    CLK_M|DAT_M
        halt    0

; ---------------------------------------------------------------- BAT
; bat: r1 = duration. LEDs on, lines ignored for the duration (IBM "During
; the BAT (Basic Assurance Test) ... activity on the Clock and Data lines is
; ignored"), LEDs off, state defaults, queue 0xAA (BAT completion code).
bat:    li      r2, LED_M
        outp    r2, LED_M
        rdtime  r3
        add     r3, r3, r1
        waitt   r3, 0
        outp    r0, LED_M
        sw      r0, [r0 + S_LEDS]
        sw      r0, [r0 + S_MODE]
        sw      r0, [r0 + S_SBN]
        sw      r0, [r0 + S_SBH]
        li      r2, 0x2B                ; typematic default (10.9 cps, 500 ms delay)
        sw      r2, [r0 + S_TYPM]
        li      r2, 2
        sw      r2, [r0 + S_SET]
        li      r2, 1
        sw      r2, [r0 + S_EN]
        sw      r2, [r0 + S_RQN]
        li      r2, 0xAA
        sw      r2, [r0 + S_RQ]
        ret

; ---------------------------------------------------------------- commands
; command: r1 = a received byte with good parity (IBM "Commands from the
; System" Fig 1 and "Commands to the System" Fig 6).
command:
        sw      r0, [r0 + S_RQN]        ; a new input always discards any pending response
        lw      r2, [r0 + S_MODE]
        li      r4, 0xFE
        bne     r1, r4, cm_nfe
        lw      r1, [r0 + S_LAST]       ; Resend: the mode is left exactly as it was
        li      r2, 1
        b       cm_q
cm_nfe: li      r4, 0xED
        bgeu    r1, r4, cm_cmd          ; a command code (0xED..0xFF) always ends an option wait
        li      r4, M_ED
        beq     r2, r4, cm_edopt
        li      r4, M_F3
        beq     r2, r4, cm_f3opt
        li      r4, M_F0
        beq     r2, r4, cm_f0opt
        b       cm_bad
cm_edopt:
        andi    r1, r1, 7
        sw      r1, [r0 + S_LEDS]
        slli    r1, r1, LED_SH
        outp    r1, LED_M
        b       cm_ack0
cm_f3opt:
        sw      r1, [r0 + S_TYPM]       ; stored only; the SPI host owns typematic repeat
        b       cm_ack0
cm_f0opt:
        bnz     r1, cm_f0set
        lw      r1, [r0 + S_SET]        ; sub-command 0: ACK, then the current set
        slli    r1, r1, 8
        ori     r1, r1, 0xFA
        li      r2, 2
        sw      r0, [r0 + S_MODE]
        b       cm_q
cm_f0set:
        li      r4, 4
        bgeu    r1, r4, cm_f0bad
        sw      r1, [r0 + S_SET]        ; 1..3: acknowledged and recorded for the SPI host
        b       cm_ack0
cm_f0bad:
        sw      r0, [r0 + S_MODE]
        b       cm_bad
cm_cmd: li      r4, M_RST
        bne     r2, r4, cm_c2
        li      r4, 1                   ; a Reset waiting for lines-high acceptance is overridden
        sw      r4, [r0 + S_EN]
cm_c2:  sw      r0, [r0 + S_MODE]
        li      r4, 0xFF
        beq     r1, r4, cm_ff
        li      r4, 0xF2
        beq     r1, r4, cm_f2
        li      r4, 0xEE
        beq     r1, r4, cm_ee
        li      r4, 0xED
        beq     r1, r4, cm_ed
        li      r4, 0xF3
        beq     r1, r4, cm_f3
        li      r4, 0xF0
        beq     r1, r4, cm_f0
        li      r4, 0xF4
        beq     r1, r4, cm_f4
        li      r4, 0xF5
        beq     r1, r4, cm_f5
        li      r4, 0xF6
        bltu    r1, r4, cm_bad          ; 0xEF, 0xF1 (and anything else below 0xF6): invalid
        beq     r1, r4, cm_f6
        b       cm_clr_ack              ; 0xF7..0xFD: acknowledged, buffer cleared
cm_ff:  li      r4, M_RST
        sw      r4, [r0 + S_MODE]
        sw      r0, [r0 + S_EN]
        sw      r0, [r0 + S_SBN]
        b       cm_ack
cm_f2:  li      r1, 0x83ABFA            ; FA AB 83, LSB (first byte sent) first
        li      r2, 3
        b       cm_q
cm_ee:  li      r1, 0xEE
        li      r2, 1
        b       cm_q
cm_ed:  li      r4, M_ED
        sw      r4, [r0 + S_MODE]
        b       cm_ack
cm_f3:  li      r4, M_F3
        sw      r4, [r0 + S_MODE]
        b       cm_ack
cm_f0:  li      r4, M_F0
        sw      r4, [r0 + S_MODE]
        b       cm_clr_ack
cm_f4:  li      r4, 1                   ; Enable: scanning starts (or resumes)
        sw      r4, [r0 + S_EN]
        b       cm_clr_ack
cm_f5:  sw      r0, [r0 + S_EN]         ; Default Disable: stop scanning, then the defaults below
cm_f6:                                  ; Set Default: scan-code set + typematic back to their
                                         ; power-on defaults (IBM: "resets all conditions to the
                                         ; power-on default state"); S_EN is left as it was, so
                                         ; F6 neither starts nor stops scanning.
        li      r4, 2                   ; power-on default scan-code set (matches `bat` below)
        sw      r4, [r0 + S_SET]
        li      r4, 0x2B                ; typematic default (10.9 cps, 500 ms delay)
        sw      r4, [r0 + S_TYPM]
cm_clr_ack:
        sw      r0, [r0 + S_SBN]
        b       cm_ack
cm_ack0:
        sw      r0, [r0 + S_MODE]
cm_ack: li      r1, 0xFA
        li      r2, 1
cm_q:   sw      r1, [r0 + S_RQ]
        sw      r2, [r0 + S_RQN]
        ret
cm_bad: li      r1, 0xFE
        li      r2, 1
        b       cm_q
