; onewire_master.s -- 1-Wire (Maxim/Analog Devices) bus master, thread 0
; only, standard speed. Line: uio[4] (pin 4), open drain, external pull-up
; (PROGRAMMING.md section 4). Every timed action is two queued edges
; (CLRPT then SETPT), exactly the thread's 2-entry timed-output FIFO
; (ISA.md 4.5); reads are `INT` (write/read slots) or the watcher
; (reset/presence, ISA.md 4.6).
;
; Slot timing (DS18B20 datasheet REV 042208, "Read/Write Time Slots" and
; "Reset and Presence Pulses"): every slot begins with the master pulling
; the line low; a '1' releases within 1-15 us, a '0' holds 60-120 us; a
; master read-slot releases within 1-15 us like a '1' write and samples
; the line by 15 us. Reset: low >= 480 us, then release; a present slave
; pulls the line low 15-60 us later (tPDHIGH) for 60-240 us (tPDLOW); the
; first ROM-command slot starts no earlier than 480 us after the release
; (tRSTH, DS18B20 AC table), whichever of that floor or presence-end plus
; settle is later.
; The host-patchable timing table below (words 1-14, byte 0x004-0x038)
; holds every one of these windows in cycles at 50 MHz (1 us = 50
; cycles); see the per-entry comments for the datasheet clause and this
; firmware's own margin.
;
; Every slot's two edges are queued before the slot begins (ISA.md 4.5),
; so pulse widths are exact regardless of software timing; the only
; place software timing matters is how far the time cursor (r3) can run
; ahead, and the datasheet's own recovery-time rule covers that: "Infinite
; recovery time can occur between bits so long as the 1-Wire bus is in
; the inactive (high) state" (DS18B20 datasheet, Hardware Configuration).
; A byte-level routine re-syncs the cursor whenever it is less than 1 us
; ahead of TIME (PROGRAMMING.md section 1), counted in CNT_RESYNC --
; within-slot timing is never at risk, since both edges of the *current*
; slot are always queued before the slot's own time arrives.
;
; CRC-8/MAXIM (Dallas/Maxim App Note 27, x^8+x^5+x^4+1, reflected, init 0)
; runs on the CRC unit: CRCCFG 7|(1<<8), CRCPOLY 0x31 (ISA.md 4.8's refin
; bit makes CRCFEED consume each byte LSB-first, matching the datasheet's
; own bit order). After the CRC byte, the residue is 0 for good data --
; the datasheet's own check ("CRC Generation": "the shift register will
; contain all 0s") -- but an all-zero ROM or scratchpad passes that check
; too, even though it can never be real data (Maxim family code 0 is
; unassigned, and DS18B20 scratchpad bytes 5-7 are hard-wired to
; 0xFF/0x0C/0x10), so it always means "no real data was captured" (a
; stuck-low bus, a device that fell off mid-transaction). ow_crc8_check
; itself rejects it explicitly -- forces a nonzero ("bad") result whenever
; every byte fed to it was zero, regardless of the arithmetic residue --
; so every one of its callers below (READ ROM, SEARCH/ALARM SEARCH's
; per-candidate check, READSP_ONE, TEMP_ALL) gets the protection for free.
;
; SEARCH ROM (F0h) / ALARM SEARCH (ECh) implement the Maxim AN187
; "1-Wire Search Algorithm" (id_bit, complement bit, direction bit per
; ROM bit, steered across passes by "last discrepancy"). ROMTAB/ALARMTAB
; hold at most 8 devices each; a search that would find a 9th stops there
; and reports TRUNC_DEV/TRUNC_ALARM = 1 (0x03 below) instead of silently
; discarding or overrunning anything. AN187 itself has no CRC step; this
; firmware's own per-candidate CRC-8 check (above) is layered on top of
; it, so a corrupted candidate must not be allowed to derail AN187's own
; traversal: a CRC-bad candidate is dropped (not stored, not counted) and
; the pass resumes from the same last-discrepancy cursor AN187 would use
; had that candidate been a real, uncorrupted device, so every other
; device on the bus is still found.
;
; Host protocol: command words on the H2C FIFO, results (and any extra
; command arguments) on the C2H FIFO / H2C FIFO respectively; every
; command that touches the bus starts by driving its own RESET unless
; documented otherwise. Commands (low byte of the H2C word):
;   0x01 RESET            -> C2H: status
;   0x02 SEARCH            -> C2H: ndev (<=8), truncated (0 complete/1 more than 8 devices matched,
;                               only the first 8 are in ROMTAB), then ndev*2 words (romlo,romhi);
;                               ROMTAB/NDEV/TRUNC_DEV updated
;   0x03 ALARM_SEARCH       -> C2H: nalarm (<=8), truncated (as above), then nalarm*2 words;
;                               ALARMTAB/NALARM/TRUNC_ALARM updated
;   0x04 READ_ROM           -> C2H: status(0 ok/1 crc_bad/nonzero reset status), romlo, romhi
;   0x05 CONVERT_ALL        -> SKIP ROM + CONVERT T (broadcast), busy-polled; C2H: status
;   0x06 CONVERT_ONE   +2   -> H2C: romlo,romhi. MATCH ROM + CONVERT T; C2H: status
;   0x07 READSP_ONE    +2   -> H2C: romlo,romhi. MATCH ROM + READ SCRATCHPAD; C2H: status,sp0..3,sp4..7,sp8
;   0x08 TEMP_ALL            -> SKIP ROM convert-all, then MATCH ROM+READ SCRATCHPAD for every
;                               family-0x28 ROMTAB device (from the last SEARCH); results in
;                               RESULTS[]; C2H: ndev processed (see RESULTS for detail)
;   0x09 WRITE_BYTE    +1   -> H2C: byte (bits 7:0). Raw write, no reset. C2H: 0
;   0x0A READ_BYTE           -> Raw read, no reset. C2H: byte
;   0x0B SKIP_ROM             -> Raw CCh, no reset. C2H: 0
;   0x0C MATCH_ROM     +2   -> H2C: romlo,romhi. Raw 55h+8 bytes, no reset. C2H: 0
;   0xFFFFFFFF -> halt 0
; Status codes (RESET and everything that starts with one): 0 ok, 1
; no_presence, 2 stuck_low (release or presence-end timeout), 3
; out_of_spec (tPDHIGH/tPDLOW outside the datasheet window).
;
; Register use: r3 is the time cursor throughout (PROGRAMMING.md section
; 1); r1/r2/r4/r5/r6 are subroutine temporaries (every subroutine below
; documents which it clobbers); r7 is the link register, manually saved
; to memory around any call that itself calls further (LR_A for
; ow_search/ow_match_rom/ow_read_rom/ow_read_sp/ow_convert_t/
; ow_push_status_sp, LR_B for ow_wbyte/ow_rbyte -- two slots suffice
; because none of these ever nest two deep with each other: each L1
; command handler below is reached by branch, not `call`, from main_loop,
; and never itself returns, so it needs no saved link of its own; the one
; L1 *helper* that itself calls further, ow_push_status_sp, is reached by
; `call` from c_readsp_one only after ow_read_sp has already returned, so
; LR_A is free for it too).
.include "fw/lib/tempo.inc"

.equ OW_PIN,  PIN_UIO4
.equ OW_MASK, 1<<OW_PIN
.equ W_OW_RISE, W_EN | (W_RISE<<5) | OW_PIN
.equ W_OW_FALL, W_EN | (W_FALL<<5) | OW_PIN

; ---- data area (byte addresses; not part of the loaded image) ----
.equ ROMTAB,     0x0C00    ; 8 devices x 8 bytes MAX, from the last SEARCH (ow_search bounds NDEV at 8)
.equ NDEV,       0x0C40
.equ PRES,       0x0C44    ; {tPDL[31:16], tPDH[15:0]} of the last reset's presence pulse
.equ ROM_CUR,    0x0C48    ; 8-byte scratch ROM buffer (search-in-progress, MATCH/READ ROM)
.equ SPBUF,      0x0C50    ; 9 bytes in 3 words (last READ SCRATCHPAD)
.equ RESULTS,    0x0C60    ; 8 x 16 bytes = {status, sp[0..3], sp[4..7], sp[8]}; status 0xFF = skipped
.equ CNT_RESYNC, 0x0CE0    ; diagnostic: times a byte-level op found the cursor stale and resynced
.equ NALARM,     0x0CE4
.equ ALARMTAB,   0x0CE8    ; 8 devices x 8 bytes MAX, from the last ALARM SEARCH (same 8-entry bound)
; private scratch state
.equ S_LD,       0x0D30    ; AN187 LastDiscrepancy, persists across resets within one search
.equ LR_A,       0x0D34    ; saved r7: ow_search/ow_match_rom/ow_read_rom/ow_read_sp/ow_convert_t
.equ LR_B,       0x0D38    ; saved r7: ow_wbyte/ow_rbyte
.equ V_CMD,      0x0D3C
.equ V_TABBASE,  0x0D40
.equ V_CNTADDR,  0x0D44
.equ V_IDNUM,    0x0D48
.equ V_LASTZERO, 0x0D4C
.equ V_BYTEIDX,  0x0D50
.equ V_BITMASK,  0x0D54
.equ V_ERR,      0x0D58
.equ V_IDBIT,    0x0D5C
.equ V_DIR,      0x0D60
.equ V_I,        0x0D64
.equ V_DEVIDX,   0x0D68
.equ V_TIMEOUT,  0x0D6C
.equ V_TRUNCADDR,0x0D70    ; scratch: address of THIS search's flag below (TRUNC_DEV or TRUNC_ALARM)
.equ TRUNC_DEV,  0x0D74    ; persists: last SEARCH ROM found more than 8 matching devices (ROMTAB
                            ; holds only the first 8; the rest were never stored, not corrupted)
.equ TRUNC_ALARM,0x0D78    ; persists: same, for the last ALARM SEARCH / ALARMTAB

; ---- timing table: words 1-14, byte 0x004-0x038, host-patchable ----
        j       start
.org 1
TM_LOW1:    .word 300      ; 6 us write-1/read-init low (spec 1-15 us; AN126 Table 1 suggests 6)
.org 2
TM_LOW0:    .word 3250     ; 65 us write-0 low (spec 60-120 us)
.org 3
TM_SAMP:    .word 650      ; 13 us read sample offset from slot start (spec: sample within 15 us)
.org 4
TM_SLOT:    .word 3750     ; 75 us fall-to-fall (>= 60 us slot + >= 1 us recovery, margin for both)
.org 5
TM_RSTL:    .word 25000    ; 500 us reset low (spec >= 480 us)
.org 6
TM_RSTH:    .word 750      ; 15 us settle after presence resolves; the first ROM-command bit
                            ; actually starts at max(release + TM_RSTHMIN, presence-end + this)
.org 7
TM_PDWAIT:  .word 15000    ; 300 us: timeout for the release edge, and for the presence-fall edge
.org 8
TM_PDHMIN:  .word 745      ; 14.9 us: tPDHIGH floor (15 us) minus 5-cycle measurement tolerance
.org 9
TM_PDHMAX:  .word 3005     ; 60.1 us: tPDHIGH ceiling (60 us) plus 5-cycle tolerance
.org 10
TM_PDLMIN:  .word 2995     ; 59.9 us: tPDLOW floor (60 us) minus 5-cycle tolerance (no cap: multidrop
.org 11                    ; presence pulses overlap, so tPDLOW alone is not bounded above)
TM_PDEND:   .word 15005    ; 300.1 us: presence must have ended by tPDHIGH_max + tPDLOW range's own
.org 12                    ; worst case (60+240 us); this is a generous timeout, not a spec ceiling
TM_CONV:    .word 50000    ; 1 ms CONVERT T busy-poll timeout (datasheet tCONV max is 750 ms; shrink
.org 13                    ; or grow via WRITE_MEM for real hardware vs. simulation)
TM_RSTHMIN: .word 24000    ; 480 us: tRSTH, release -> first slot (DS18B20 AC table)
.org 14
TM_SPARE2:  .word 0

.org 16
start:
        setp    OW_MASK             ; value high BEFORE enabling open drain: no glitch (POUT resets 0)
        li      r1, OW_MASK << 8
        pincfg  r1                  ; OD bit OW_PIN = 1 (DIR bit stays 0; OD ignores DIR, ISA.md 1.4)
        li      r1, 7 | (1<<8)
        crccfg  r1                  ; CRC-8/MAXIM: width 8, refin=1
        li      r1, 0x31
        crcpoly r1
        sw      r0, [r0+NDEV]
        sw      r0, [r0+NALARM]
        sw      r0, [r0+CNT_RESYNC]
        sw      r0, [r0+TRUNC_DEV]
        sw      r0, [r0+TRUNC_ALARM]

main_loop:
        pop     r1
        li      r4, -1
        beq     r1, r4, do_halt
        andi    r2, r1, 0xFF
        li      r4, 0x01
        beq     r2, r4, c_reset
        li      r4, 0x02
        beq     r2, r4, c_search
        li      r4, 0x03
        beq     r2, r4, c_alarm
        li      r4, 0x04
        beq     r2, r4, c_read_rom
        li      r4, 0x05
        beq     r2, r4, c_convert_all
        li      r4, 0x06
        beq     r2, r4, c_convert_one
        li      r4, 0x07
        beq     r2, r4, c_readsp_one
        li      r4, 0x08
        beq     r2, r4, c_temp_all
        li      r4, 0x09
        beq     r2, r4, c_write_byte
        li      r4, 0x0A
        beq     r2, r4, c_read_byte
        li      r4, 0x0B
        beq     r2, r4, c_skip_rom
        li      r4, 0x0C
        beq     r2, r4, c_match_rom
        b       main_loop               ; unknown command: ignore
do_halt:
        halt    0

; =====================================================================
; L1 command handlers (reached by branch from main_loop, never `call`ed,
; end with `b main_loop`; free to call subroutines without saving r7).
; =====================================================================

c_reset:
        call    ow_reset
        push    r1
        b       main_loop

c_search:
        li      r1, 0xF0
        li      r2, 0
        call    ow_search
        call    ow_push_result_table
        b       main_loop

c_alarm:
        li      r1, 0xEC
        li      r2, 1
        call    ow_search
        call    ow_push_result_table
        b       main_loop

c_read_rom:
        call    ow_reset
        bz      r1, crr_ok
        call    ow_push_status_rom
        b       main_loop
crr_ok:
        call    ow_read_rom
        li      r1, ROM_CUR
        li      r2, 8
        call    ow_crc8_check
        sltu    r1, r0, r1              ; 0 ok / 1 crc bad
        call    ow_push_status_rom
        b       main_loop

c_convert_all:
        call    ow_reset
        bz      r1, cva_ok
        push    r1
        b       main_loop
cva_ok:
        li      r1, 0xCC
        call    ow_wbyte
        call    ow_convert_t
        push    r1
        b       main_loop

c_convert_one:
        pop     r1
        li      r4, ROM_CUR
        sw      r1, [r4+0]
        pop     r1
        sw      r1, [r4+4]
        call    ow_reset
        bz      r1, cvo_ok
        push    r1
        b       main_loop
cvo_ok:
        call    ow_match_rom
        call    ow_convert_t
        push    r1
        b       main_loop

c_readsp_one:
        pop     r1
        li      r4, ROM_CUR
        sw      r1, [r4+0]
        pop     r1
        sw      r1, [r4+4]
        call    ow_reset
        bz      r1, rso_ok
        call    ow_push_status_sp_zero
        b       main_loop
rso_ok:
        call    ow_match_rom
        call    ow_read_sp
        call    ow_push_status_sp
        b       main_loop

c_temp_all:
        call    ow_reset
        bz      r1, cta_ok
        push    r1
        b       main_loop
cta_ok:
        li      r1, 0xCC
        call    ow_wbyte
        call    ow_convert_t
        sw      r0, [r0+V_DEVIDX]
cta_loop:
        lw      r4, [r0+V_DEVIDX]
        lw      r5, [r0+NDEV]
        beq     r4, r5, cta_done
        slli    r6, r4, 3
        addi    r6, r6, ROMTAB
        lw      r1, [r6+0]
        li      r2, ROM_CUR
        sw      r1, [r2+0]
        lw      r1, [r6+4]
        sw      r1, [r2+4]
        lb      r1, [r2+0]
        li      r5, 0x28
        bne     r1, r5, cta_skip
        call    ow_reset
        bnz     r1, cta_skip
        call    ow_match_rom
        call    ow_read_sp
        li      r1, SPBUF
        li      r2, 9
        call    ow_crc8_check
        sltu    r6, r0, r1
        b       cta_store
cta_skip:
        li      r6, 0xFF                ; skipped: not family 0x28, or a bus fault mid-loop
cta_store:
        lw      r4, [r0+V_DEVIDX]
        slli    r5, r4, 4
        addi    r5, r5, RESULTS
        sw      r6, [r5+0]
        bnz     r6, cta_next
        li      r1, SPBUF
        lw      r2, [r1+0]
        sw      r2, [r5+4]
        lw      r2, [r1+4]
        sw      r2, [r5+8]
        lw      r2, [r1+8]
        sw      r2, [r5+12]
cta_next:
        lw      r4, [r0+V_DEVIDX]
        addi    r4, r4, 1
        sw      r4, [r0+V_DEVIDX]
        b       cta_loop
cta_done:
        lw      r1, [r0+NDEV]
        push    r1
        b       main_loop

c_write_byte:
        pop     r1
        andi    r1, r1, 0xFF
        call    ow_wbyte
        push    r0
        b       main_loop

c_read_byte:
        call    ow_rbyte
        push    r1
        b       main_loop

c_skip_rom:
        li      r1, 0xCC
        call    ow_wbyte
        push    r0
        b       main_loop

c_match_rom:
        pop     r1
        li      r4, ROM_CUR
        sw      r1, [r4+0]
        pop     r1
        sw      r1, [r4+4]
        call    ow_match_rom
        push    r0
        b       main_loop

; =====================================================================
; L1 helper leaves (no `call` inside; safe to invoke from anywhere)
; =====================================================================

; ow_push_status_rom: in r1=status; pushes status, ROM_CUR lo, ROM_CUR hi.
ow_push_status_rom:
        push    r1
        li      r4, ROM_CUR
        lw      r1, [r4+0]
        push    r1
        lw      r1, [r4+4]
        push    r1
        ret

; ow_push_status_sp: in r1 unused (computed here); pushes status,sp0..3,sp4..7,sp8(padded).
; Reached by `call` from c_readsp_one and itself calls ow_crc8_check, so r7
; must be saved/restored around that nested call like any other routine
; that calls further -- LR_A is free here (ow_read_sp, the only other
; LR_A user on this path, has already returned to c_readsp_one).
ow_push_status_sp:
        sw      r7, [r0+LR_A]
        li      r1, SPBUF
        li      r2, 9
        call    ow_crc8_check
        lw      r7, [r0+LR_A]
        sltu    r1, r0, r1
        push    r1
        li      r4, SPBUF
        lw      r1, [r4+0]
        push    r1
        lw      r1, [r4+4]
        push    r1
        lw      r1, [r4+8]
        push    r1
        ret

; ow_push_status_sp_zero: pushes {status=r1 (already nonzero), 0, 0, 0}
ow_push_status_sp_zero:
        push    r1
        push    r0
        push    r0
        push    r0
        ret

; ow_push_result_table: pushes count (from V_CNTADDR), then the truncated
; flag (from V_TRUNCADDR), then count*2 words (lo,hi) from V_TABBASE. Set
; by ow_search just before it returns.
ow_push_result_table:
        lw      r6, [r0+V_CNTADDR]
        lw      r6, [r6+0]
        push    r6
        lw      r1, [r0+V_TRUNCADDR]
        lw      r1, [r1+0]
        push    r1
        sw      r0, [r0+V_I]
prt_loop:
        lw      r4, [r0+V_I]
        beq     r4, r6, prt_done
        slli    r5, r4, 3
        lw      r2, [r0+V_TABBASE]
        add     r5, r5, r2
        lw      r1, [r5+0]
        push    r1
        lw      r1, [r5+4]
        push    r1
        addi    r4, r4, 1
        sw      r4, [r0+V_I]
        b       prt_loop
prt_done:
        ret

; =====================================================================
; L2 subroutines: called via `call` from an L1 handler above, and
; themselves `call` byte/bit-level routines -- each saves its own r7 to
; LR_A before its first nested call and restores it before its own ret.
; =====================================================================

; ow_search: in r1=command byte (0xF0/0xEC), r2=0 normal/1 alarm.
; Out: r1=count found, capped at 8 (also readable via V_CNTADDR); the
; table's own TRUNC_DEV/TRUNC_ALARM word (via V_TRUNCADDR) is left 1 if
; a 9th matching device existed and was NOT stored, 0 if the enumeration
; was complete. Fills ROMTAB/NDEV (r2=0) or ALARMTAB/NALARM (r2=1);
; leaves r3 positioned after the last reset issued (the pass that found
; the last device, the one whose presence check failed/ran dry, or the
; one that found the table already full).
ow_search:
        sw      r7, [r0+LR_A]
        sw      r1, [r0+V_CMD]
        li      r4, ROMTAB
        li      r5, NDEV
        li      r6, TRUNC_DEV
        bz      r2, srch_settab
        li      r4, ALARMTAB
        li      r5, NALARM
        li      r6, TRUNC_ALARM
srch_settab:
        sw      r4, [r0+V_TABBASE]
        sw      r5, [r0+V_CNTADDR]
        sw      r6, [r0+V_TRUNCADDR]
        sw      r0, [r0+S_LD]
        sw      r0, [r5+0]
        sw      r0, [r6+0]
srch_pass:
        call    ow_reset
        bnz     r1, srch_done
        lw      r1, [r0+V_CMD]
        call    ow_wbyte
        li      r4, 1
        sw      r4, [r0+V_IDNUM]
        sw      r0, [r0+V_LASTZERO]
        sw      r0, [r0+V_BYTEIDX]
        li      r4, 1
        sw      r4, [r0+V_BITMASK]
        sw      r0, [r0+V_ERR]
srch_bit:
        call    ow_rbit
        sw      r1, [r0+V_IDBIT]
        call    ow_rbit                 ; r1 = cmp_bit
        mov     r2, r1
        lw      r1, [r0+V_IDBIT]
        bz      r1, srch_no_fault
        bz      r2, srch_no_fault
        li      r4, 1
        sw      r4, [r0+V_ERR]
        b       srch_bit_end
srch_no_fault:
        bne     r1, r2, srch_have_dir   ; id_bit != cmp_bit -> direction = id_bit (already in r1); not
                                         ; a discrepancy among the active devices, so last_zero is untouched
        lw      r4, [r0+V_IDNUM]
        lw      r5, [r0+S_LD]
        blt     r4, r5, srch_use_old
        beq     r4, r5, srch_dir1
        li      r1, 0                   ; id_bit_number > last_discrepancy: a new branch point, force 0
        b       srch_check_zero
srch_use_old:
        lw      r4, [r0+V_BYTEIDX]
        addi    r5, r4, ROM_CUR
        lb      r4, [r5+0]
        lw      r5, [r0+V_BITMASK]
        and     r4, r4, r5
        sltu    r1, r0, r4              ; r1 = the earlier pass's own bit here (0 or 1)
srch_check_zero:
        ; AN187: last_zero is updated whenever the chosen direction is 0,
        ; whether that 0 came from re-using an earlier pass's bit or from
        ; a fresh branch point here -- an earlier, unrelated discrepancy's
        ; own still-unexplored 1-branch must not be lost (id_bit_number ==
        ; last_discrepancy, forced to 1, is the only case exempt: that IS
        ; the branch being explored this pass).
        bnz     r1, srch_have_dir
        lw      r4, [r0+V_IDNUM]
        sw      r4, [r0+V_LASTZERO]
        b       srch_have_dir
srch_dir1:
        li      r1, 1
srch_have_dir:
        sw      r1, [r0+V_DIR]
        lw      r4, [r0+V_BYTEIDX]
        addi    r5, r4, ROM_CUR
        lb      r4, [r5+0]
        lw      r6, [r0+V_BITMASK]
        bz      r1, srch_clrbit
        or      r4, r4, r6
        b       srch_setbyte
srch_clrbit:
        not     r6, r6
        and     r4, r4, r6
srch_setbyte:
        sb      r4, [r5+0]
        lw      r1, [r0+V_DIR]
        call    ow_wbit
        lw      r4, [r0+V_IDNUM]
        addi    r4, r4, 1
        sw      r4, [r0+V_IDNUM]
        lw      r5, [r0+V_BITMASK]
        slli    r5, r5, 1
        andi    r6, r5, 0x100
        bz      r6, srch_mask_ok
        li      r5, 1
        lw      r4, [r0+V_BYTEIDX]
        addi    r4, r4, 1
        sw      r4, [r0+V_BYTEIDX]
srch_mask_ok:
        sw      r5, [r0+V_BITMASK]
        lw      r4, [r0+V_IDNUM]
        addi    r5, r4, -65
        bnz     r5, srch_bit
srch_bit_end:
        lw      r4, [r0+V_ERR]
        bnz     r4, srch_done
        li      r1, ROM_CUR
        li      r2, 8
        call    ow_crc8_check
        bnz     r1, srch_crc_bad        ; corrupted candidate: drop it, keep enumerating (AN187 has
                                         ; no CRC step of its own -- this firmware's own per-candidate
                                         ; check must not erase every other, still-undiscovered device)
        lw      r6, [r0+V_CNTADDR]
        lw      r2, [r6+0]
        li      r4, 8
        beq     r2, r4, srch_full       ; table already holds 8: stop here, do not overrun it
        slli    r5, r2, 3
        lw      r4, [r0+V_TABBASE]
        add     r5, r5, r4
        li      r4, ROM_CUR
        lw      r1, [r4+0]
        sw      r1, [r5+0]
        lw      r1, [r4+4]
        sw      r1, [r5+4]
        addi    r2, r2, 1
        sw      r2, [r6+0]
srch_crc_bad:                           ; shared tail: resume from AN187's own last-discrepancy
                                         ; cursor, whether this candidate was stored or dropped
        lw      r4, [r0+V_LASTZERO]
        sw      r4, [r0+S_LD]
        bnz     r4, srch_pass
        b       srch_done
srch_full:                              ; this candidate is real (good CRC) but the 9th: not stored
        lw      r5, [r0+V_TRUNCADDR]
        li      r4, 1
        sw      r4, [r5+0]
srch_done:
        lw      r6, [r0+V_CNTADDR]
        lw      r1, [r6+0]
        lw      r7, [r0+LR_A]
        ret

; ow_match_rom: in r3=cursor (already past a fresh ow_reset); reads the
; 8-byte ROM from ROM_CUR. Sends 55h + 8 bytes. Out: r3 advanced.
ow_match_rom:
        sw      r7, [r0+LR_A]
        li      r1, 0x55
        call    ow_wbyte
        sw      r0, [r0+V_I]
mr_loop:
        lw      r4, [r0+V_I]
        addi    r5, r4, ROM_CUR
        lb      r1, [r5+0]
        call    ow_wbyte
        lw      r4, [r0+V_I]
        addi    r4, r4, 1
        sw      r4, [r0+V_I]
        addi    r5, r4, -8
        bnz     r5, mr_loop
        lw      r7, [r0+LR_A]
        ret

; ow_read_rom: in r3=cursor (already past a fresh ow_reset). Sends 33h,
; reads 8 bytes into ROM_CUR. Out: r3 advanced.
ow_read_rom:
        sw      r7, [r0+LR_A]
        li      r1, 0x33
        call    ow_wbyte
        sw      r0, [r0+V_I]
rr_loop:
        call    ow_rbyte
        lw      r4, [r0+V_I]
        addi    r5, r4, ROM_CUR
        sb      r1, [r5+0]
        addi    r4, r4, 1
        sw      r4, [r0+V_I]
        addi    r5, r4, -8
        bnz     r5, rr_loop
        lw      r7, [r0+LR_A]
        ret

; ow_read_sp: in r3=cursor (already past a reset+ROM-select). Sends BEh,
; reads 9 bytes into SPBUF. Out: r3 advanced.
ow_read_sp:
        sw      r7, [r0+LR_A]
        li      r1, 0xBE
        call    ow_wbyte
        sw      r0, [r0+V_I]
rsp_loop:
        call    ow_rbyte
        lw      r4, [r0+V_I]
        addi    r5, r4, SPBUF
        sb      r1, [r5+0]
        addi    r4, r4, 1
        sw      r4, [r0+V_I]
        addi    r5, r4, -9
        bnz     r5, rsp_loop
        lw      r7, [r0+LR_A]
        ret

; ow_convert_t: in r3=cursor (already past a reset+ROM-select). Sends
; 44h, then polls read slots until a '1' (done) or TM_CONV wall-clock
; cycles pass. Out: r1 = 0 ok / 1 timeout; r3 advanced.
ow_convert_t:
        sw      r7, [r0+LR_A]
        li      r1, 0x44
        call    ow_wbyte
        rdtime  r4
        lw      r5, [r0+TM_CONV]
        add     r4, r4, r5
        sw      r4, [r0+V_TIMEOUT]
cv_poll:
        call    ow_rbit
        bnz     r1, cv_done_ok
        rdtime  r4
        lw      r5, [r0+V_TIMEOUT]
        sub     r4, r4, r5              ; wrap-safe: compare the signed gap, not the raw times
        blt     r4, r0, cv_poll         ; (a deadline that crosses TIME==0x80000000 must not fire early)
        li      r1, 1
        b       cv_ret
cv_done_ok:
        li      r1, 0
cv_ret:
        lw      r7, [r0+LR_A]
        ret

; ow_reset: reset pulse + presence detection (leaf: uses only core
; watcher/timed-I/O ops, calls nothing). In: r3 = cursor (end of the last
; slot incl. recovery, or release + tRSTH after the last reset). The reset
; starts at the cursor while it is at or ahead of TIME + 2 us, so a reset
; issued with no host round trip since the last slot or reset keeps that
; slot's recovery and tRSTH tail; r3 is resynced to TIME + 2 us only when
; it is behind, or more than TM_RSTHMIN (480 us) ahead, which no queued
; slot or tRSTH tail can be (TIME wrapped during a long host idle),
; PROGRAMMING.md section 1. Out: r1 = status
; (0 ok / 1 no_presence / 2 stuck_low / 3 out_of_spec); r3 left at "first
; ROM-command-bit slot".
ow_reset:
        rdtime  r4
        addi    r4, r4, 100             ; earliest start: TIME + 2 us
        sub     r5, r3, r4              ; how far the cursor (end of the last slot incl. recovery,
                                         ; or release + tRSTH after the last reset) is beyond that
        blt     r5, r0, rst_resync      ; cursor already behind: resync (PROGRAMMING.md section 1)
        lw      r2, [r0+TM_RSTHMIN]
        blt     r2, r5, rst_resync      ; further ahead than any queued slot can be: TIME wrapped
        b       rst_go                  ; during a long host idle -- resync
rst_resync:
        mov     r3, r4
rst_go:
        clrpt   r3, OW_MASK
        lw      r2, [r0+TM_RSTL]
        add     r4, r3, r2
        setpt   r4, OW_MASK
        waitt   r3, 8                   ; arm the release watcher only once this reset's own fall is in
                                         ; PINS (uio: +3 cycles, ISA.md 4.6): a rising edge before it (a
                                         ; device ending its '0' of the previous read slot) is not the release
        watch   W_OW_RISE
        lw      r2, [r0+TM_PDWAIT]
        add     r5, r4, r2
        waite   r1, r5                  ; r1 = release edge time (or TIME if the release itself is late)
        bto     ow_stuck
        watch   W_OW_FALL
        lw      r2, [r0+TM_PDWAIT]
        add     r5, r1, r2
        waite   r2, r5                  ; r2 = presence-fall time
        bto     ow_no_presence
        mov     r6, r2                  ; r6 = fall time
        watch   W_OW_RISE
        lw      r2, [r0+TM_PDEND]
        add     r5, r6, r2
        waite   r2, r5                  ; r2 = presence-end time
        bto     ow_stuck
        watch   0
        sub     r4, r6, r1              ; tPDH
        sub     r5, r2, r6              ; tPDL
        lw      r3, [r0+TM_RSTHMIN]
        add     r3, r1, r3              ; r3 = release + tRSTH (480 us floor, DS18B20 AC table);
                                         ; r1 (release time) is still live here, ahead of the checks
                                         ; below that reuse it as a temporary
        lw      r1, [r0+TM_PDHMIN]
        blt     r4, r1, ow_out_of_spec
        lw      r1, [r0+TM_PDHMAX]
        blt     r1, r4, ow_out_of_spec
        lw      r1, [r0+TM_PDLMIN]
        blt     r5, r1, ow_out_of_spec
        slli    r1, r5, 16
        or      r1, r1, r4
        sw      r1, [r0+PRES]
        li      r1, 0
        b       rst_cursor
ow_out_of_spec:
        watch   0
        li      r1, 3
rst_cursor:                             ; r3 = max(release + tRSTH, presence-end + settle); r2 is
                                         ; still presence-end time on both the ok and out-of-spec exits
        lw      r4, [r0+TM_RSTH]
        add     r4, r2, r4              ; presence end + settle
        sub     r5, r4, r3
        blt     r5, r0, rst_keep        ; release+tRSTH is already the later of the two: keep r3
        mov     r3, r4                  ; presence-end+settle is later: take that instead
rst_keep:
        ret
ow_no_presence:
        watch   0
        rdtime  r3
        addi    r3, r3, 100             ; cursor for whatever the host does next; no device to talk to
        li      r1, 1
        ret
ow_stuck:
        watch   0
        rdtime  r3
        addi    r3, r3, 100
        li      r1, 2
        ret

; =====================================================================
; L3 byte-level subroutines: called from L2 (or directly from an L1
; handler for the raw WRITE_BYTE/READ_BYTE primitives). Each saves its
; own r7 to LR_B, and resyncs r3 whenever it is less than 1 us ahead of
; TIME (the composable primitives may be issued with an arbitrary host
; delay between them; the datasheet's own "infinite recovery time" rule
; makes this safe -- PROGRAMMING.md section 1 / this file's header
; comment).
; =====================================================================

; ow_wbyte: in r1=byte (sent LSB first), r3=cursor. Out: r3 advanced.
ow_wbyte:
        sw      r7, [r0+LR_B]
        rdtime  r4
        sub     r5, r4, r3
        lw      r4, [r0+TM_SLOT]
        addi    r5, r5, 50              ; resync whenever the cursor is less than 1 us ahead of TIME
        blt     r5, r0, wby_cursor_ok
        rdtime  r3
        srli    r4, r4, 3
        add     r3, r3, r4
        lw      r4, [r0+CNT_RESYNC]
        addi    r4, r4, 1
        sw      r4, [r0+CNT_RESYNC]
wby_cursor_ok:
        mov     r6, r1
        li      r2, 8
wby_loop:
        andi    r1, r6, 1
        call    ow_wbit
        srli    r6, r6, 1
        djnz    r2, wby_loop
        lw      r7, [r0+LR_B]
        ret

; ow_rbyte: in r3=cursor. Out: r1=byte (LSB first), r3 advanced.
ow_rbyte:
        sw      r7, [r0+LR_B]
        rdtime  r4
        sub     r5, r4, r3
        lw      r4, [r0+TM_SLOT]
        addi    r5, r5, 50              ; resync whenever the cursor is less than 1 us ahead of TIME
        blt     r5, r0, rby_cursor_ok
        rdtime  r3
        srli    r4, r4, 3
        add     r3, r3, r4
        lw      r4, [r0+CNT_RESYNC]
        addi    r4, r4, 1
        sw      r4, [r0+CNT_RESYNC]
rby_cursor_ok:
        li      r6, 0
        li      r2, 0
rby_loop:
        call    ow_rbit
        sll     r4, r1, r2
        or      r6, r6, r4
        addi    r2, r2, 1
        addi    r5, r2, -8
        bnz     r5, rby_loop
        mov     r1, r6
        lw      r7, [r0+LR_B]
        ret

; =====================================================================
; L4 leaves: the single-slot primitives. No calls, no saved r7.
; =====================================================================

; ow_wbit: in r1=bit(0/1), r3=cursor. Out: r3 advanced by TM_SLOT.
ow_wbit:
        bz      r1, wb0
        clrpt   r3, OW_MASK
        lw      r4, [r0+TM_LOW1]
        add     r4, r3, r4
        setpt   r4, OW_MASK
        b       wb_done
wb0:    clrpt   r3, OW_MASK
        lw      r4, [r0+TM_LOW0]
        add     r4, r3, r4
        setpt   r4, OW_MASK
wb_done:
        lw      r4, [r0+TM_SLOT]
        add     r3, r3, r4
        ret

; ow_rbit: in r3=cursor. Out: r1=bit sampled, r3 advanced by TM_SLOT.
ow_rbit:
        clrpt   r3, OW_MASK
        lw      r4, [r0+TM_LOW1]
        add     r4, r3, r4
        setpt   r4, OW_MASK
        lw      r5, [r0+TM_SAMP]
        add     r5, r3, r5
        int     r4, r5
        bfe     r1, r4, OW_PIN, 1
        lw      r4, [r0+TM_SLOT]
        add     r3, r3, r4
        ret

; ow_crc8_check: in r1=base byte address, r2=byte count. Out: r1 =
; CRC-8/MAXIM residue over those bytes, forced nonzero ("bad") whenever
; every byte fed was zero -- even though the arithmetic residue is 0 for
; an all-zero span too, that span is never real data (see the CRC header
; comment above), so 0 = valid now means both a good residue AND at
; least one nonzero byte. Leaf; assumes CRCCFG/CRCPOLY already set (done
; once at `start`). Clobbers r2,r4,r6.
ow_crc8_check:
        crcinit r0
        mov     r6, r1
        li      r1, 0                   ; r1 doubles as the bitwise-OR of every byte fed (all-zero test)
cc_loop:
        lb      r4, [r6+0]
        or      r1, r1, r4
        crcfeed r4, 8
        addi    r6, r6, 1
        djnz    r2, cc_loop
        bnz     r1, cc_nonzero          ; at least one byte was nonzero: the residue speaks for itself
        li      r1, 1                   ; every byte was zero: force "bad" regardless of the residue
        ret
cc_nonzero:
        crcrd   r1
        ret
