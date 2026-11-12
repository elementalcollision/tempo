; jtag_probe.s -- JTAG (IEEE 1149.1) debug-probe master (PRD S3).
;
; Pins: TCK = uo_out pin 10, TDI = uo_out pin 11 (both dedicated outputs),
; TMS = uio pin 0 (driven out), TDO = uio pin 1 (input). SER0 runs in master
; mode (generated clock) as the TCK/TDI/TDO engine; SER1 runs in pure
; timeline mode as the TMS stream. Both are ordinary ISA.md 4.7 timeline
; users; the only bespoke part is SER1's phase: it is started 16 bit-periods
; + P/2 (`OFF1` in jtag_run) *before* SER0, so that once both are running,
; SER1's own bit boundary `k` lands exactly P/2 cycles ahead of SER0's bit
; boundary `k+16` -- i.e. TMS for a given TCK edge is loaded and settled a
; full 16 bits' worth of shift-register margin ahead of when SER0 drives
; that edge, which is what lets jr_loop below feed both streams from a
; single, un-pipelined per-word loop without SER1 ever catching up to or
; racing SER0.
;
; SETUP's floor (P>=5) is a synchronizer-latency limit, not a made-up
; number: TDO is an external pad input, so per ISA.md 1.4/4.7 it crosses a
; fixed 2-cycle synchronizer before SER0's receiver samples it. At P=4 that
; latency consumes the whole half-bit window between the TCK edge that
; changes the TAP's registered TDO and SER0's own sample point, so every
; captured bit is one shift-register position stale -- confirmed directly:
; DISCOVER's own three-way cross-check reports CHAIN_BROKEN every time at
; P=4 (test_fw_jtag_p4_below_floor). P=5 already has enough margin and was
; measured clean, along with every P through 10 (test_fw_jtag_p5_floor and
; the wider P=5..10 sweep run during the same characterisation); the floor
; is set at the lowest of those, P=5, with nothing between 4 and 5 to
; characterize further.
;
; Host protocol: commands arrive as one H2C word, {status,value} answered as
; two C2H words (same convention as spi_master.s/i2c_master.s). Sentinel
; 0xFFFFFFFF halts thread 0 (halt 0).
;
;   op (word[7:0])   arg (word[31:16])   effect
;   0x01 SETUP       P                   P=0 -> 10; BAD_ARG if 1<=P<5
;   0x02 RESET       --                  test-logic-reset, then run-test/idle
;   0x03 DISCOVER    --                  chain discovery (see below)
;   0x04 SCAN_IR     n (1..478)          IR scan: TDI at 0x0C04.., TDO at 0x0C94..
;   0x05 SCAN_DR     n (1..478)          DR scan, same buffers
;
; SCAN_IR/SCAN_DR: the host writes ceil(n/32) 32-bit words of TDI data to
; 0x0C04, 0x0C08, ... (bit i of the scan is bit (i mod 32) of word
; 1+i/32; bit 0 is shifted in first, i.e. it ends up nearest TDO) *before*
; issuing the command, then reads back ceil(n/32) words of TDO data from
; 0x0C94, 0x0C98, ... after the {status,value} reply (value is always 0 for
; a scan). n must be 1..478: n = 0 or n > 478 is refused with status 4
; (BAD_ARG), no TCK edge is produced and the TDO buffer is not written. A
; scan of a valid length always returns status 0.
;
; DISCOVER: reset, then (1) an IDCODE DR scan long enough to walk the whole
; chain (handles bypass-only devices, which contribute a single 0 bit, and
; stops at 8 devices or at the scan's own end); (2) an IR "flush and time a
; marker" scan that both measures the chain's total IR length and leaves
; every TAP in BYPASS (a compliant TAP's all-1s instruction is mandated to
; select BYPASS); (3) a BYPASS DR scan whose leading zeros count the
; devices directly. `value` = ndev | ir_total<<8 | ndev_bypass<<16; the full
; detail (including up to 8 IDCODEs, 0 standing for "no IDCODE") is in the
; RESULT block at 0x0D10. `status`: 0 OK, 1 NO_DEVICE (ndev==0), 2
; CHAIN_BROKEN (the three device counts disagree), 4 BAD_ARG.
;
; Limitations (documented, not asserted in hardware): DISCOVER assumes no
; single device's IR is longer than IR_FLUSH_LEN bits and the chain's total
; IR length is less than N_IRFLUSH - IR_FLUSH_LEN bits, and no more than
; N_BYPASS devices are in BYPASS -- generous for realistic chains (see the
; constants below) but not unbounded. SCAN_IR/SCAN_DR support 1..478 bits
; (bounded by the 16-word TDI/TDO buffers).
.include "fw/lib/tempo.inc"

.equ TCK_PIN, 10
.equ TDI_PIN, 11
.equ TDO_PIN, 1
.equ TMS_PIN, 0

.equ TDI_BASE, 0x0C00          ; 16 words; host writes from TDI_BASE+4
.equ TMS_BASE, 0x0C40          ; 17 words (SER1's -16-bit phase needs one more)
.equ TDO_BASE, 0x0C90          ; 16 words; host reads from TDO_BASE+4
.equ PARAM_P,  0x0D00
.equ PARAM_W,  0x0D04
.equ RESULT,   0x0D10          ; status,ndev,ir_total,ndev_bypass,idcode[0..7]
.equ LRA,      0x0D40          ; lr save: subroutines called directly from main
.equ LRB,      0x0D44          ; lr save: subroutines that call jtag_run
.equ SCRATCH,  0x0D48          ; scan_common's copy of n
.equ V_NDEV,   0x0D4C          ; cmd_discover's IDCODE-parse loop state
.equ V_P,      0x0D50
.equ V_N,      0x0D54
.equ V_ACC,    0x0D58
.equ V_K,      0x0D5C

.equ N_IDCODE,    318          ; discovery scan lengths (see the module doc)
.equ N_IRFLUSH,   158
.equ IR_FLUSH_LEN, 79
.equ N_BYPASS,     94

.equ CFG0, S_TXEN | S_RXEN | S_CLKGEN | S_IDLE1 | (TDI_PIN << S_OUTPIN) | (TDO_PIN << S_INPIN) | (TCK_PIN << S_CLKPIN)
.equ CFG1, S_TXEN | (TMS_PIN << S_OUTPIN)

        li      r1, 1<<TMS_PIN          ; DIR: TMS out, TDO in (TCK/TDI are dedicated uo_out)
        pincfg  r1
        clrp    (1<<TCK_PIN)|(1<<TMS_PIN)
        setp    (1<<TDI_PIN)
        li      r1, 10
        sw      r1, [r0 + PARAM_P]      ; default P until SETUP says otherwise

main:   pop     r1
        li      r2, -1
        beq     r1, r2, done
        andi    r2, r1, 0xFF            ; op
        bfe     r3, r1, 16, 16          ; arg
        li      r4, 1
        beq     r2, r4, cmd_setup
        li      r4, 2
        beq     r2, r4, cmd_reset
        li      r4, 3
        beq     r2, r4, cmd_discover
        li      r4, 4
        beq     r2, r4, cmd_scan_ir
        li      r4, 5
        beq     r2, r4, cmd_scan_dr
        li      r1, 4                   ; BAD_ARG: unrecognised op
        push    r1
        push    r0
        b       main

cmd_setup:
        bnz     r3, setup_have_p
        li      r3, 10
        b       setup_store
setup_have_p:
        sltiu   r4, r3, 5
        bz      r4, setup_store
        li      r1, 4                   ; BAD_ARG: 1 <= P < 5 (see the module doc)
        push    r1
        push    r0
        b       main
setup_store:
        sw      r3, [r0 + PARAM_P]
        push    r0
        push    r0
        b       main

cmd_reset:
        call    jtag_do_reset
        push    r0
        push    r0
        b       main

cmd_scan_ir:
        li      r5, 1                   ; is_ir
        b       do_scan_cmd
cmd_scan_dr:
        li      r5, 0
do_scan_cmd:
        sw      r7, [r0 + LRA]
        bz      r3, scan_bad_arg
        li      r4, 479
        bltu    r3, r4, scan_n_ok
scan_bad_arg:
        li      r1, 4
        push    r1
        push    r0
        lw      r7, [r0 + LRA]
        b       main
scan_n_ok:
        mov     r1, r3                  ; n (host has already written TDI data)
        mov     r2, r5                  ; is_ir
        call    scan_common
        push    r0
        push    r0
        lw      r7, [r0 + LRA]
        b       main

; ==== DISCOVER =============================================================
cmd_discover:
        sw      r7, [r0 + LRA]
        call    jtag_do_reset

        ; ---- 1) IDCODE DR scan: TDI all-1s, walk the returned bit stream ----
        li      r1, N_IDCODE
        call    fill_ones
        li      r1, N_IDCODE
        li      r2, 0                   ; DR
        call    scan_common
        sw      r0, [r0 + V_NDEV]
        sw      r0, [r0 + V_P]
        li      r6, N_IDCODE
        sw      r6, [r0 + V_N]
disc_id_loop:
        lw      r1, [r0 + V_P]
        lw      r6, [r0 + V_N]
        bgeu    r1, r6, disc_id_done
        lw      r6, [r0 + V_NDEV]
        li      r5, 8
        bgeu    r6, r5, disc_id_done    ; idcode[] array full
        li      r2, TDO_BASE+4
        call    get_bit
        beq     r1, r0, disc_id_bypass
        ; IDCODE device: accumulate 32 bits starting at V_P
        sw      r0, [r0 + V_ACC]
        sw      r0, [r0 + V_K]
disc_id_bits:
        lw      r6, [r0 + V_K]
        li      r5, 32
        bgeu    r6, r5, disc_id_bits_done
        lw      r1, [r0 + V_P]
        add     r1, r1, r6
        li      r2, TDO_BASE+4
        call    get_bit
        sll     r1, r1, r6
        lw      r2, [r0 + V_ACC]
        or      r2, r2, r1
        sw      r2, [r0 + V_ACC]
        lw      r6, [r0 + V_K]
        inc     r6
        sw      r6, [r0 + V_K]
        b       disc_id_bits
disc_id_bits_done:
        lw      r1, [r0 + V_ACC]
        li      r6, -1
        beq     r1, r6, disc_id_done    ; all-ones end marker: stop, don't count it
        lw      r6, [r0 + V_NDEV]
        slli    r5, r6, 2
        sw      r1, [r5 + RESULT+16]
        inc     r6
        sw      r6, [r0 + V_NDEV]
        lw      r1, [r0 + V_P]
        addi    r1, r1, 32
        sw      r1, [r0 + V_P]
        b       disc_id_loop
disc_id_bypass:
        lw      r6, [r0 + V_NDEV]
        slli    r5, r6, 2
        sw      r0, [r5 + RESULT+16]    ; 0 = "no IDCODE"
        inc     r6
        sw      r6, [r0 + V_NDEV]
        lw      r1, [r0 + V_P]
        inc     r1
        sw      r1, [r0 + V_P]
        b       disc_id_loop
disc_id_done:
        lw      r1, [r0 + V_NDEV]
        sw      r1, [r0 + RESULT+4]     ; ndev

        ; ---- 2) IR flush-and-measure scan (also leaves every TAP in BYPASS) ----
        li      r1, N_IRFLUSH
        call    fill_ones
        li      r6, IR_FLUSH_LEN
        addi    r6, r6, 32              ; data-bit index -> TDI stream position (word0 is the header)
        srli    r5, r6, 5
        slli    r5, r5, 2
        andi    r6, r6, 31
        li      r1, 1
        sll     r1, r1, r6
        not     r1, r1
        lw      r2, [r5 + TDI_BASE]
        and     r2, r2, r1
        sw      r2, [r5 + TDI_BASE]     ; single 0 marker at data-bit index IR_FLUSH_LEN
        li      r1, N_IRFLUSH
        li      r2, 1                   ; IR
        call    scan_common
        li      r1, IR_FLUSH_LEN
        li      r2, TDO_BASE+4
        li      r3, N_IRFLUSH
        li      r5, 0                   ; look for the 0 marker's echo
        call    find_bit
        li      r6, IR_FLUSH_LEN
        sub     r1, r1, r6
        sw      r1, [r0 + RESULT+8]     ; ir_total

        ; ---- 3) BYPASS DR scan: leading zeros count the devices ----
        li      r1, N_BYPASS
        call    fill_ones
        li      r1, N_BYPASS
        li      r2, 0                   ; DR
        call    scan_common
        li      r1, 0
        li      r2, TDO_BASE+4
        li      r3, N_BYPASS
        li      r5, 1
        call    find_bit
        sw      r1, [r0 + RESULT+12]    ; ndev_bypass

        ; ---- cross-check + reply ----
        lw      r2, [r0 + RESULT+4]     ; ndev
        lw      r3, [r0 + RESULT+12]    ; ndev_bypass
        li      r1, 0
        beq     r2, r3, disc_status_ok
        li      r1, 2                   ; CHAIN_BROKEN
disc_status_ok:
        bnz     r2, disc_have_dev
        li      r1, 1                   ; NO_DEVICE
disc_have_dev:
        sw      r1, [r0 + RESULT]
        lw      r4, [r0 + RESULT+8]     ; ir_total
        slli    r4, r4, 8
        or      r4, r2, r4
        slli    r6, r3, 16
        or      r4, r4, r6              ; value = ndev | ir_total<<8 | ndev_bypass<<16
        push    r1
        push    r4
        lw      r7, [r0 + LRA]
        b       main

done:   halt    0

; ==== subroutines ==========================================================

; ---- fill TDI[0..W-1] with -1 for a scan of n bits (used for the
; internally-generated DISCOVER scans, which supply their own TDI data).
; In: r1 = n. Out: r2 = W. Clobbers r3,r4,r5. Leaf (no calls).
fill_ones:
        addi    r2, r1, 65
        srli    r2, r2, 5
        li      r3, 0
fo_loop:
        bgeu    r3, r2, fo_done
        slli    r4, r3, 2
        li      r5, -1
        sw      r5, [r4 + TDI_BASE]
        inc     r3
        b       fo_loop
fo_done:
        ret

; ---- bit i of the 32-bit word at [base + 4*(bitpos>>5)].
; In: r1 = bitpos, r2 = base. Out: r1 = bit (0/1). Clobbers r2,r3. Leaf.
get_bit:
        srli    r3, r1, 5
        slli    r3, r3, 2
        add     r3, r3, r2
        lw      r3, [r3+0]
        andi    r2, r1, 31
        srl     r3, r3, r2
        andi    r1, r3, 1
        ret

; ---- first bit-position >= start, < limit, in the buffer at base, equal
; to target. In: r1 = start, r2 = base, r3 = limit, r5 = target (0/1).
; Out: r1 = index found, or r3 (== limit) if none. Clobbers r4,r6. Leaf.
find_bit:
fb_loop:
        bgeu    r1, r3, fb_ret
        srli    r4, r1, 5
        slli    r4, r4, 2
        add     r4, r4, r2
        lw      r4, [r4+0]
        andi    r6, r1, 31
        srl     r4, r4, r6
        andi    r4, r4, 1
        beq     r4, r5, fb_ret
        inc     r1
        b       fb_loop
fb_ret:
        ret

; ---- build the TMS/TDI framing for one IR or DR scan of n bits and run
; the engine. In: r1 = n, r2 = is_ir (0 = DR, 1 = IR). Assumes the caller
; has already written the n data bits' worth of TDI words (host, for an
; explicit SCAN_IR/SCAN_DR; fill_ones + a marker edit, for DISCOVER).
; Clobbers r1-r6; saves/restores its own r7 around the call to jtag_run.
scan_common:
        sw      r7, [r0 + LRB]
        sw      r1, [r0 + SCRATCH]
        addi    r4, r1, 65
        srli    r4, r4, 5              ; W = (n+65)/32
        sw      r4, [r0 + PARAM_W]
        li      r5, 0                   ; byte offset into TMS_BASE
sc_zero_tms:                            ; clear words 0..W inclusive: SER1 runs 16 bits ahead, so the
        srli    r6, r5, 2               ; last 16 TCK edges read word W, and a stale TMS=1 left there
        bltu    r4, r6, sc_zero_done    ; by a longer scan would move the TAP after the scan (2026-11-12)
        sw      r0, [r5 + TMS_BASE]
        addi    r5, r5, 4
        b       sc_zero_tms
sc_zero_done:
        lw      r5, [r0 + TMS_BASE+4]
        li      r6, 0x2000              ; DR walk: TMS=1 at edge 29 (stream bit 45)
        bz      r2, sc_walk_have_mask
        li      r6, 0x3000              ; IR walk: also edge 28 (stream bit 44)
sc_walk_have_mask:
        or      r5, r5, r6
        sw      r5, [r0 + TMS_BASE+4]
        ; tail: TMS=1 at edges 32+n-1 (Exit1, stream bit n+47) and 32+n (Update, n+48)
        lw      r1, [r0 + SCRATCH]
        addi    r5, r1, 47
        srli    r6, r5, 5
        slli    r6, r6, 2
        andi    r5, r5, 31
        li      r4, 1
        sll     r4, r4, r5
        lw      r5, [r6 + TMS_BASE]
        or      r5, r5, r4
        sw      r5, [r6 + TMS_BASE]
        lw      r1, [r0 + SCRATCH]
        addi    r5, r1, 48
        srli    r6, r5, 5
        slli    r6, r6, 2
        andi    r5, r5, 31
        li      r4, 1
        sll     r4, r4, r5
        lw      r5, [r6 + TMS_BASE]
        or      r5, r5, r4
        sw      r5, [r6 + TMS_BASE]
        ; TDI: word0 (the header) is don't-care; pad any words beyond the
        ; data region so memory holds a defined value.
        li      r5, -1
        sw      r5, [r0 + TDI_BASE]
        lw      r1, [r0 + SCRATCH]
        addi    r4, r1, 31
        srli    r4, r4, 5              ; ceil(n/32) data words
        inc     r4                     ; first pad word index
        lw      r6, [r0 + PARAM_W]
sc_pad:
        bgeu    r4, r6, sc_pad_done
        slli    r5, r4, 2
        li      r1, -1
        sw      r1, [r5 + TDI_BASE]
        inc     r4
        b       sc_pad
sc_pad_done:
        call    jtag_run
        lw      r7, [r0 + LRB]
        ret

; ---- test-logic-reset (TMS=1 x8) then run-test/idle. Leaf (calls jtag_run
; directly); saves/restores its own r7.
jtag_do_reset:
        sw      r7, [r0 + LRB]
        li      r1, 2
        sw      r1, [r0 + PARAM_W]
        li      r1, 0x00FF0000          ; edges 0..7 = TMS 1 (stream bits 16..23)
        sw      r1, [r0 + TMS_BASE]
        sw      r0, [r0 + TMS_BASE+4]
        li      r1, -1
        sw      r1, [r0 + TDI_BASE]
        sw      r1, [r0 + TDI_BASE+4]
        call    jtag_run
        lw      r7, [r0 + LRB]
        ret

; ---- the vector engine: SER0 (TCK/TDI/TDO, master mode) and SER1 (TMS,
; timeline, phase-locked -16 bits) shift out PARAM_W 32-bit words each,
; PARAM_P clocks/bit, and PARAM_W TDO words are captured. See the module
; doc for the SETUP floor this timing was validated down to. Leaf.
jtag_run:
        sstop   0
        sstop   1
        li      r1, CFG0
        scfg    0, r1
        li      r1, CFG1
        scfg    1, r1
        lw      r2, [r0 + PARAM_P]
        slli    r1, r2, 8
        sper    0, r1
        sper    1, r1
        slli    r4, r2, 4
        srli    r5, r2, 1
        add     r4, r4, r5              ; OFF1 = 16P + P/2
        lw      r1, [r0 + TMS_BASE]
        lw      r5, [r0 + TDI_BASE]
        lw      r2, [r0 + TDI_BASE+4]
        lw      r6, [r0 + TMS_BASE+4]
        rdtime  r3
        add     r3, r3, r4
        addi    r3, r3, 64              ; t0
        sub     r4, r3, r4              ; t0' = t0 - OFF1
        sstart  1, r4
        sstart  0, r3
        sout    1, r1, 32               ; TMS[0] -> SER1 hold (loads at t0')
        sout    0, r5, 32               ; TDI[0] -> SER0 shifter (idle load)
        sout    0, r2, 32               ; TDI[1] -> SER0 hold
        sout    1, r6, 32               ; TMS[1] -> waits for t0', then hold
        lw      r6, [r0 + PARAM_W]
        slli    r6, r6, 2               ; W*4
        li      r4, 0
jr_loop:
        sin     r1, 0, 32               ; RX[j]
        sw      r1, [r4 + TDO_BASE]
        addi    r5, r4, 8
        bgeu    r5, r6, jr_notdi
        lw      r1, [r4 + TDI_BASE+8]
        sout    0, r1, 32               ; TDI[j+2]
jr_notdi:
        bltu    r6, r5, jr_notms
        lw      r1, [r4 + TMS_BASE+8]
        sout    1, r1, 32               ; TMS[j+2]
jr_notms:
        addi    r4, r4, 4
        bltu    r4, r6, jr_loop
jr_wait:
        sstat   r1, 0
        bbs     r1, SS_TXBUSY, jr_wait
        sstop   0
        sstop   1
        ret
