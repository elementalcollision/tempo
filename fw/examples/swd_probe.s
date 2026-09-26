; swd_probe.s -- SWD (ADIv5.2 SW-DP, SWD protocol v1, DPv1) debug-probe
; master (PRD S3). Bit-banged with timed OUTT/SETPT/CLRPT for the clock and
; data, INT for sampling, and PINCFG turnarounds anchored by WAITT, all per
; ISA.md 4.5's timed-op contract: swd_wr/swd_idle queue one falling-edge
; OUTT and one rising-edge SETPT per bit against a pair of cursors (r3 = F,
; r5 = R = F + P/2) that the caller advances by P (r2) every bit; swd_hdr
; resyncs those cursors to "now" at the start of every transaction, since
; TIME keeps running while the thread is off doing other work between
; transactions.
;
; SETUP's floor (P>=24, even) is a software timing-budget limit, measured
; directly rather than hand-derived: below it, the fixed per-bit cost of
; the OUTT/SETPT queuing loop (andi/srli/add/add/djnz around the timed
; ops -- ordinary instructions, 2 clocks each per ISA.md 1.1) starts to
; compete with the P-cycle deadline itself, so entries are appended after
; `TIME` has already reached their target and ISA.md 4.5's LATE condition
; fires (visible in STATUS.late0/`RDSTAT`). P=24 (the default) is
; LATE-free on every transaction type measured (DP/AP read/write, posted
; read + RDBUFF, WAIT retry, FAULT, RESEND, test_fw_swd_p24_floor). At
; P=22, write transactions already trip LATE; at P=20, LATE fires on
; reads too, though every transaction type still comes back with the
; right data and no model-side turnaround or host-drive violation. Below
; that the accumulated skew moves a data-phase sample outside its window:
; P=18 silently returns *wrong* register data with ACK still OK (caught
; only by an independent peer model, never by the firmware's own status
; codes), and P<=16 desyncs the request/ACK phase itself (PROTO_ERR).
; Rather than accept a range (P=20, P=22) where every transaction still
; reads back correctly but the timed queue is provably missing its own
; deadline, the floor is set at P=24 -- the smallest even P with no
; observed LATE at all, not merely the smallest P with no observed data
; corruption (test_fw_swd_p22_below_floor covers the new boundary).
;
; Pins: SWCLK = uo_out pin 10 (always an output), SWDIO = uio pin 0
; (bidirectional; PINCFG drives/releases it).
;
; IMPORTANT register discipline (ISA.md 4.5/4.7):
; r2 = P (cycles/bit), r3 = the next falling-edge time cursor F, r5 = the
; next rising-edge time cursor R = F + P/2. These three are set once by
; SETUP and from then on are read and advanced *only* by swd_wr/swd_idle/
; swd_hdr/swd_read/swd_write; swd_hdr resyncs r3/r5 to "now" at the start of
; every transaction if they have drifted into the past, so nothing else in
; this file ever needs to preserve them across a call -- but nothing else
; may use r2, r3 or r5 for anything, ever, or a resync could pick up a
; stale value that still looks like a plausible future time. Every other
; subroutine here uses only r1, r4, r6, r7 (r7 = lr, saved to memory around
; any nested call, since there is no stack).
;
; Host protocol: commands arrive as one H2C word, {status,value} answered
; as two C2H words (same convention as jtag_probe.s / spi_master.s).
; WRITE_DP/WRITE_AP/WRITE_SELECT/WRITE_ABORT take a second H2C word (the
; data to write). Sentinel 0xFFFFFFFF halts thread 0 (halt 0).
;
;   op (word[7:0])     arg (word[31:16])   effect
;   0x01 SETUP         P (0 -> 24; BAD_ARG if odd or 1<=P<24)
;   0x02 CONNECT       --                  JTAG->SWD switch + line reset + DPIDR read
;   0x03 READ_DP       A (0/4/8/0xC)       reply {ack, data}
;   0x04 WRITE_DP      A                   + H2C data word; reply {ack, 0}
;   0x05 READ_AP       A                   AP read + RDBUFF follow-up; reply {ack, data}
;   0x06 WRITE_AP      A                   + H2C data word; reply {ack, 0}
;   0x07 WRITE_SELECT  --                  + H2C data word (SELECT register); reply {ack, 0}
;   0x08 WRITE_ABORT   --                  + H2C data word (ABORT register); reply {ack, 0}
;
; `ack` (the status word): 0 OK, 1 WAIT_TIMEOUT (8 WAITs, then ABORT.DAPABORT),
; 2 FAULT (sticky flags cleared via ABORT before reporting), 3 PARITY_ERR
; (bad RDATA parity, confirmed by a RESEND re-read), 4 BAD_ARG (SETUP only),
; 5 PROTO_ERR (a response that is neither OK, WAIT nor FAULT).
;
; Limitation: READ_AP/WRITE_AP address only the four registers of whatever
; AP bank SELECT currently points to (CSW/TAR/DRW/IDR-style, at A =
; 0/4/8/0xC) -- exactly the primitive a real debug adapter exposes; the
; firmware has no notion of which AP register that is. WRITE_AP's ADIv5
; "posted" write completion is not separately confirmed (a real driver
; reads CTRL/STAT afterward, which the host can do with READ_DP(4)).
.include "fw/lib/tempo.inc"

.equ CK, 1<<10
.equ IO, 1<<0

.equ PARAM_P,   0x0D00
.equ LRSAVE,    0x0D80          ; swd_read/swd_write's own lr save
.equ WDATA,     0x0D88
.equ RDATA,     0x0D8C
.equ WPAR,      0x0D90
.equ ACKS,      0x0D98
.equ LR2,       0x0D9C          ; swd_hdr's own lr save

.equ LR_L1,     0x0DA0          ; main-dispatched cmd_* subroutines' lr save
.equ LR_L2,     0x0DA4          ; xact's own lr save
.equ X_APNDP,   0x0DA8
.equ X_RNW,     0x0DAC
.equ X_A,       0x0DB0
.equ X_WDATA,   0x0DB4
.equ X_RDATA,   0x0DB8
.equ X_REQ,     0x0DBC
.equ X_RETRY,   0x0DC0
.equ BR_A2,     0x0DC4
.equ BR_A3,     0x0DC8

.equ REQ_ABORT,  0x81           ; fixed SWD request bytes (APnDP=0,A=0/8; see build_req)
.equ REQ_RESEND, 0x95

        li      r3, 24
        call    swd_setup_common
main:   pop     r1
        li      r4, -1
        beq     r1, r4, done
        bfe     r6, r1, 16, 16          ; arg (A, for the register commands; r6 is not reserved)
        andi    r1, r1, 0xFF            ; op (reuse r1: r2/r3/r5 are reserved, see the header comment)
        li      r4, 1
        beq     r1, r4, cmd_setup
        li      r4, 2
        beq     r1, r4, cmd_connect
        li      r4, 3
        beq     r1, r4, cmd_read_dp
        li      r4, 4
        beq     r1, r4, cmd_write_dp
        li      r4, 5
        beq     r1, r4, cmd_read_ap
        li      r4, 6
        beq     r1, r4, cmd_write_ap
        li      r4, 7
        beq     r1, r4, cmd_write_select
        li      r4, 8
        beq     r1, r4, cmd_write_abort
        li      r1, 4                   ; BAD_ARG: unrecognised op
        push    r1
        push    r0
        b       main

cmd_setup:
        bnz     r6, cs_have_p
        li      r6, 24
cs_have_p:
        andi    r4, r6, 1
        bnz     r4, cs_bad              ; P must be even
        li      r4, 24                  ; BAD_ARG: 1 <= P < 24 (see the module doc)
        bltu    r6, r4, cs_bad
        mov     r3, r6                  ; swd_setup_common's calling convention: r3 = P
        call    swd_setup_common
        push    r0
        push    r0
        b       main
cs_bad: li      r1, 4
        push    r1
        push    r0
        b       main

; ---- (re)initialise pins, CRC-1 config, and the bus timing cursor.
; In: r3 = P. Clobbers r1,r2,r4,r5,r6 (and r2/r3/r5 deliberately, as the
; fresh cursor). Leaf (no calls).
swd_setup_common:
        sw      r3, [r0 + PARAM_P]
        li      r1, IO
        pincfg  r1
        clrp    CK
        setp    IO
        li      r1, 0                   ; CRC-1 = even parity (width 1, poly x+1)
        crccfg  r1
        li      r1, 1
        crcpoly r1
        mov     r2, r3
        rdtime  r3
        addi    r3, r3, 60
        srli    r5, r2, 1
        add     r5, r3, r5
        ret

cmd_connect:
        sw      r7, [r0 + LR_L1]
        ; resync the cursor: unlike swd_hdr's own calls (which always resync
        ; first), this is the first timed write of a fresh command, and an
        ; arbitrary amount of real time has passed since SETUP last set r3/r5
        ; (the host round trip over SPI) -- an un-resynced r3 here would be
        ; far in the past, making every OUTT/SETPT fire immediately (LATE)
        ; instead of P cycles apart, corrupting the whole switch sequence.
        rdtime  r4
        addi    r3, r4, 100
        srli    r6, r2, 1
        add     r5, r3, r6
        li      r1, -1
        li      r6, 32
        call    swd_wr
        li      r1, -1
        li      r6, 24
        call    swd_wr
        li      r1, 0xE79E
        li      r6, 16
        call    swd_wr
        li      r1, -1
        li      r6, 32
        call    swd_wr
        li      r1, -1
        li      r6, 24
        call    swd_wr
        li      r1, 0
        li      r6, 8
        call    swd_wr
        sw      r0, [r0 + X_APNDP]
        li      r6, 1
        sw      r6, [r0 + X_RNW]
        sw      r0, [r0 + X_A]
        call    xact
        push    r1
        lw      r6, [r0 + X_RDATA]
        push    r6
        lw      r7, [r0 + LR_L1]
        b       main

cmd_read_dp:
        sw      r7, [r0 + LR_L1]
        sw      r6, [r0 + X_A]
        sw      r0, [r0 + X_APNDP]
        li      r4, 1
        sw      r4, [r0 + X_RNW]
        call    xact
        push    r1
        lw      r4, [r0 + X_RDATA]
        push    r4
        lw      r7, [r0 + LR_L1]
        b       main

cmd_write_dp:
        sw      r7, [r0 + LR_L1]
        sw      r6, [r0 + X_A]
        pop     r6
        sw      r6, [r0 + X_WDATA]
        sw      r0, [r0 + X_APNDP]
        sw      r0, [r0 + X_RNW]
        call    xact
        push    r1
        push    r0
        lw      r7, [r0 + LR_L1]
        b       main

cmd_read_ap:
        sw      r7, [r0 + LR_L1]
        sw      r6, [r0 + X_A]
        li      r4, 1
        sw      r4, [r0 + X_APNDP]
        sw      r4, [r0 + X_RNW]
        call    xact                    ; posted: this value is stale
        sw      r0, [r0 + X_APNDP]
        li      r4, 1
        sw      r4, [r0 + X_RNW]
        li      r4, 0xC
        sw      r4, [r0 + X_A]
        call    xact                    ; RDBUFF: the value actually requested
        push    r1
        lw      r4, [r0 + X_RDATA]
        push    r4
        lw      r7, [r0 + LR_L1]
        b       main

cmd_write_ap:
        sw      r7, [r0 + LR_L1]
        sw      r6, [r0 + X_A]
        pop     r6
        sw      r6, [r0 + X_WDATA]
        li      r4, 1
        sw      r4, [r0 + X_APNDP]
        sw      r0, [r0 + X_RNW]
        call    xact
        push    r1
        push    r0
        lw      r7, [r0 + LR_L1]
        b       main

cmd_write_select:
        sw      r7, [r0 + LR_L1]
        pop     r6
        sw      r6, [r0 + X_WDATA]
        sw      r0, [r0 + X_APNDP]
        sw      r0, [r0 + X_RNW]
        li      r6, 8
        sw      r6, [r0 + X_A]
        call    xact
        push    r1
        push    r0
        lw      r7, [r0 + LR_L1]
        b       main

cmd_write_abort:
        sw      r7, [r0 + LR_L1]
        pop     r6
        sw      r6, [r0 + X_WDATA]
        sw      r0, [r0 + X_APNDP]
        sw      r0, [r0 + X_RNW]
        sw      r0, [r0 + X_A]
        call    xact                    ; DP write, A=0 -> ABORT (same status codes as every other command)
        push    r1
        push    r0
        lw      r7, [r0 + LR_L1]
        b       main

done:   halt    0

; ==== transaction engine ====================================================

; ---- build an SWD request byte from [X_APNDP],[X_RNW],[X_A].
; Out: r1 = request byte. Clobbers r1,r4,r6. Leaf.
build_req:
        lw      r1, [r0 + X_A]
        srli    r4, r1, 2
        andi    r4, r4, 1
        sw      r4, [r0 + BR_A2]
        lw      r1, [r0 + X_A]
        srli    r4, r1, 3
        andi    r4, r4, 1
        sw      r4, [r0 + BR_A3]
        lw      r1, [r0 + X_APNDP]
        lw      r4, [r0 + X_RNW]
        xor     r6, r1, r4
        lw      r4, [r0 + BR_A2]
        xor     r6, r6, r4
        lw      r4, [r0 + BR_A3]
        xor     r6, r6, r4              ; parity
        slli    r6, r6, 5
        lw      r1, [r0 + X_APNDP]
        slli    r1, r1, 1
        or      r6, r6, r1
        lw      r1, [r0 + X_RNW]
        slli    r1, r1, 2
        or      r6, r6, r1
        lw      r1, [r0 + BR_A2]
        slli    r1, r1, 3
        or      r6, r6, r1
        lw      r1, [r0 + BR_A3]
        slli    r1, r1, 4
        or      r6, r6, r1
        ori     r1, r6, 0x81            ; | start(bit0) | park(bit7)
        ret

; ---- one DP/AP register access, with WAIT retry (8 attempts, then
; ABORT.DAPABORT), FAULT handling (ABORT clears sticky flags, then reports),
; and a RESEND retry on a read's bad parity. In: [X_APNDP],[X_RNW],[X_A],
; [X_WDATA] (writes only). Out: r1 = status (0 OK,1 WAIT_TIMEOUT,2 FAULT,
; 3 PARITY_ERR,5 PROTO_ERR); [X_RDATA] = data (reads, status 0 only).
; Clobbers r1,r4,r6; saves/restores its own r7 around swd_read/swd_write.
xact:
        sw      r7, [r0 + LR_L2]
        call    build_req
        sw      r1, [r0 + X_REQ]
        li      r6, 0
        sw      r6, [r0 + X_RETRY]
xact_retry:
        lw      r1, [r0 + X_REQ]
        lw      r6, [r0 + X_RNW]
        bnz     r6, xact_do_read
        lw      r6, [r0 + X_WDATA]
        sw      r6, [r0 + WDATA]
        call    swd_write
        li      r4, 0
        b       xact_have_ack
xact_do_read:
        call    swd_read
xact_have_ack:
        li      r6, 1
        beq     r1, r6, xact_check_parity
        li      r6, 2
        beq     r1, r6, xact_wait
        li      r6, 4
        beq     r1, r6, xact_fault
        li      r1, 5                   ; PROTO_ERR: neither OK, WAIT nor FAULT
        b       xact_done
xact_wait:
        lw      r6, [r0 + X_RETRY]
        inc     r6
        sw      r6, [r0 + X_RETRY]
        li      r1, 8
        bltu    r6, r1, xact_retry
        li      r1, REQ_ABORT
        li      r6, 1                   ; DAPABORT
        sw      r6, [r0 + WDATA]
        call    swd_write
        li      r1, 1                   ; WAIT_TIMEOUT
        b       xact_done
xact_fault:
        li      r1, REQ_ABORT
        li      r6, 0x1E                ; clear STKCMP/STKERR/WDERR/ORUNERR
        sw      r6, [r0 + WDATA]
        call    swd_write
        li      r1, 2                   ; FAULT
        b       xact_done
xact_check_parity:
        lw      r6, [r0 + X_RNW]
        bz      r6, xact_ok             ; a write has no RDATA parity to check
        bz      r4, xact_ok
        li      r1, REQ_RESEND
        call    swd_read
        li      r6, 1
        bne     r1, r6, xact_proto2
        bz      r4, xact_ok
        li      r1, 3                   ; PARITY_ERR: still bad after RESEND
        b       xact_done
xact_proto2:
        li      r1, 5
        b       xact_done
xact_ok:
        li      r1, 0
xact_done:
        lw      r6, [r0 + RDATA]
        sw      r6, [r0 + X_RDATA]
        lw      r7, [r0 + LR_L2]
        ret

; ==== low-level SWD primitives (timing validated by direct P-sweep
; measurement -- see the module doc for the SETUP floor this was
; validated down to) =========================================================

; ---- write r6 bits of r1, LSB first (host drives SWDIO). Leaf.
swd_wr:
        andi    r4, r1, 1
        outt    r4, r3, CK|IO           ; falling edge + data
        setpt   r5, CK                  ; rising edge
        srli    r1, r1, 1
        add     r3, r3, r2
        add     r5, r5, r2
        djnz    r6, swd_wr
        ret

; ---- idle: r6 cycles with SWDIO driven 0. Leaf.
swd_idle:
        outt    r0, r3, CK|IO
        setpt   r5, CK
        add     r3, r3, r2
        add     r5, r5, r2
        djnz    r6, swd_idle
        ret

; ---- request-phase header shared by read and write: r1 = request byte.
; Sends cycles 0..7, queues the trn clock (cycle 8), releases SWDIO inside
; cycle 8. Returns r3/r5 = F_8/R_8. Calls swd_wr; saves/restores its own r7.
swd_hdr:
        sw      r7, [r0 + LR2]
        rdtime  r4                      ; resync the cursor (the clock may pause when idle)
        sub     r6, r3, r4
        slti    r6, r6, 40
        bz      r6, h_sync
        addi    r3, r4, 40
        srli    r6, r2, 1
        add     r5, r3, r6
h_sync: li      r6, 8
        call    swd_wr                  ; cycles 0..7
        clrpt   r3, CK                  ; cycle 8 (trn) clock
        setpt   r5, CK                  ; completes once R_7 has fired (FIFO depth 2)
        sub     r4, r5, r2
        waitt   r4, 1                   ; guard: TIME >= R_7 + 1
        pincfg  r0                      ; release SWDIO inside cycle 8
        lw      r7, [r0 + LR2]
        ret

; ---- read transaction. r1 = request. Out: r1 = ACK (1 OK, 2 WAIT, 4 FAULT,
; else invalid), r4 = 1 on RDATA parity error; data in [RDATA]. Calls
; swd_hdr; saves/restores its own r7.
swd_read:
        sw      r7, [r0 + LRSAVE]
        call    swd_hdr
        add     r3, r3, r2
        add     r5, r5, r2
        clrpt   r3, CK                  ; cycle 9
        setpt   r5, CK
        int     r4, r5                  ; ACK[0] @ R_9
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 10
        add     r5, r5, r2
        setpt   r5, CK
        andi    r7, r4, 1
        bbc     r7, 0, r_nodata         ; ACK[0] = 0: WAIT, FAULT or invalid -> no data phase
        int     r4, r5                  ; ACK[1] @ R_10
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 11
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 1
        or      r7, r7, r4
        int     r4, r5                  ; ACK[2] @ R_11
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 12
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 2
        or      r7, r7, r4              ; r7 = ACK
        li      r6, 32
r_loop: int     r4, r5                  ; D0..D31 @ R_12..R_43
        add     r3, r3, r2
        clrpt   r3, CK
        add     r5, r5, r2
        setpt   r5, CK
        slli    r4, r4, 31
        srli    r1, r1, 1
        or      r1, r1, r4
        djnz    r6, r_loop
        int     r4, r5                  ; parity @ R_44
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 45 (trn)
        add     r5, r5, r2
        setpt   r5, CK
        clrp    IO                      ; idle level for when the host drives again
        add     r3, r3, r2
        add     r5, r5, r2
        outt    r0, r3, CK|IO           ; cycle 46: fall + SWDIO 0
        setpt   r5, CK                  ; completes once R_45 has fired
        sub     r6, r5, r2
        waitt   r6, 1                   ; guard: TIME >= R_45 + 1
        li      r6, IO
        pincfg  r6                      ; host drives again inside cycle 46
        add     r3, r3, r2
        add     r5, r5, r2
        sw      r7, [r0 + ACKS]
        li      r6, 7
        call    swd_idle                ; 47..53 (keeps r1, r4)
        andi    r4, r4, 1
        sw      r1, [r0 + RDATA]
        crcinit r0
        crcfeed r1, 8
        srli    r6, r1, 8
        crcfeed r6, 8
        srli    r6, r1, 16
        crcfeed r6, 8
        srli    r6, r1, 24
        crcfeed r6, 8
        crcrd   r6
        xor     r4, r4, r6              ; 1 = RDATA parity error
        lw      r1, [r0 + ACKS]
        lw      r7, [r0 + LRSAVE]
        ret
r_nodata:                               ; sample ACK[1], ACK[2], then idle from cycle 13
        int     r4, r5                  ; ACK[1] @ R_10
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 11
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 1
        or      r7, r7, r4
        int     r4, r5                  ; ACK[2] @ R_11
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 12 (trn)
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 2
        or      r7, r7, r4
        sw      r7, [r0 + ACKS]
        b       x_redrive

; ---- write transaction. r1 = request, [WDATA] = data. Out: r1 = ACK.
; Calls swd_hdr; saves/restores its own r7.
swd_write:
        sw      r7, [r0 + LRSAVE]
        lw      r4, [r0 + WDATA]        ; WDATA parity (CRC-1), before the packet
        crcinit r0
        crcfeed r4, 8
        srli    r6, r4, 8
        crcfeed r6, 8
        srli    r6, r4, 16
        crcfeed r6, 8
        srli    r6, r4, 24
        crcfeed r6, 8
        crcrd   r6
        sw      r6, [r0 + WPAR]
        call    swd_hdr
        lw      r7, [r0 + WDATA]
        add     r3, r3, r2
        add     r5, r5, r2
        clrpt   r3, CK                  ; cycle 9
        setpt   r5, CK
        int     r4, r5                  ; ACK[0] @ R_9
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 10
        add     r5, r5, r2
        setpt   r5, CK
        andi    r6, r4, 1
        int     r4, r5                  ; ACK[1] @ R_10
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 11
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 1
        or      r6, r6, r4
        int     r4, r5                  ; ACK[2] @ R_11
        add     r3, r3, r2
        clrpt   r3, CK                  ; cycle 12 (trn)
        add     r5, r5, r2
        setpt   r5, CK
        andi    r4, r4, 1
        slli    r4, r4, 2
        or      r6, r6, r4              ; r6 = ACK
        addi    r4, r6, -1
        bnz     r4, w_notok             ; WAIT/FAULT: idle from cycle 13
        andi    r4, r7, 1
        add     r3, r3, r2
        add     r5, r5, r2
        outt    r4, r3, CK|IO           ; cycle 13: WDATA[0]
        setpt   r5, CK                  ; completes once R_12 has fired
        sub     r4, r5, r2
        waitt   r4, 1                   ; guard: TIME >= R_12 + 1
        li      r4, IO
        pincfg  r4                      ; host drives from cycle 13
        sw      r6, [r0 + ACKS]
        srli    r1, r7, 1
        add     r3, r3, r2
        add     r5, r5, r2
        li      r6, 31
        call    swd_wr                  ; 14..44
        lw      r1, [r0 + WPAR]
        li      r6, 1
        call    swd_wr                  ; 45
        li      r6, 8
        b       x_tail
w_notok:
        sw      r6, [r0 + ACKS]
x_redrive:                              ; r3/r5 = F/R of the trn cycle just queued
        clrp    IO
        add     r3, r3, r2
        add     r5, r5, r2
        outt    r0, r3, CK|IO           ; first idle cycle
        setpt   r5, CK                  ; completes once the trn rise has fired
        sub     r6, r5, r2
        waitt   r6, 1
        li      r6, IO
        pincfg  r6
        add     r3, r3, r2
        add     r5, r5, r2
        li      r6, 7
x_tail: call    swd_idle
        lw      r1, [r0 + ACKS]
        lw      r7, [r0 + LRSAVE]
        ret
