// tempo_tio.v -- TEMPO timed-I/O unit.
//
// Implements opcodes 0x34-0x3F (INP, INT, OUTP, OUTT, SETP/SETPT, CLRP/CLRPT,
// PINCFG, RDTIME, WAITT, WATCH, WAITE, WAITP): TIME counter, pin
// synchronizers, POUT/DIR/OD registers, per-thread timed-output FIFOs,
// per-thread timed-sample (INT) capture and per-thread edge/level watcher.
//
// Normative reference: docs/spec/ISA.md secs 1.4, 1.5, 3 (0x34-0x3F), 4.4,
// 4.5, 4.6, 4.10; docs/spec/ARCH.md secs 2, 5, 6, 11. Ambiguity resolutions
// are recorded in docs/spec/NOTES-tio.md; read that file alongside this one.
//
// Coding standard: Verilog-2005, default_nettype none, synchronous
// active-high reset, no latches, no initial blocks, no SystemVerilog.

`default_nettype none
`include "tempo_defs.vh"

module tempo_tio #(
    parameter NT        = 2,
    parameter TOQ_DEPTH = 2
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          time_rst,          // host pulse: TIME <= 0 (ISA 1.5)
    output reg  [31:0]   time_q,

    // pads (ARCH 6 / ISA 1.4)
    input  wire [7:0]    uio_in,
    input  wire [7:0]    ui_in,
    output wire [15:0]   pout_q,            // POUT register (host readback)
    output wire [15:0]   pcfg_q,            // {OD, DIR}
    output wire [23:0]   pins_q,            // synchronized pin vector
    output wire [15:0]   pin_drive,         // final output values incl. serializer override
    output wire [7:0]    uio_oe_q,          // final OE for uio
    output wire [7:0]    uio_out_q,         // final driven value for uio (added; see NOTES-tio.md S1)

    // serializer override (ARCH 6/7)
    input  wire [15:0]   ser_ovr_mask,
    input  wire [15:0]   ser_ovr_val,

    // unit bus (ARCH 5/6)
    input  wire          u_req,
    input  wire          u_first,
    input  wire [5:0]    u_op,
    input  wire          u_f,
    input  wire          u_tid,
    input  wire [31:0]   u_a,
    input  wire [31:0]   u_b,
    input  wire [15:0]   u_imm,
    input  wire          u_rs_zero,
    input  wire [NT-1:0] treset,
    output reg            u_done,
    output reg  [31:0]    u_rd,
    output reg             u_flag,
    output reg             u_flag_we,

    output wire [NT-1:0]   late_q,
    output wire [NT-1:0]   w_pending_q,
    output wire [NT-1:0]   w_overrun_q,
    output wire [NT*2-1:0] toq_level,       // per-thread fill level (0..TOQ_DEPTH)
    input  wire [NT-1:0]   late_clr         // pulse from RDSTATC
);

    // ------------------------------------------------------------------
    // Width helpers for the per-thread timed-output FIFO.
    // ------------------------------------------------------------------
    localparam TCW = $clog2(TOQ_DEPTH + 1);                    // count: 0..TOQ_DEPTH
    localparam TQW = (TOQ_DEPTH > 1) ? $clog2(TOQ_DEPTH) : 1;  // slot index

    // ------------------------------------------------------------------
    // reached(t) := signed(time_q - t) >= 0  (ISA 1.5)
    //
    // `now_v` is an explicit argument (always called as reached(time_q, t)
    // below) rather than an implicit reference to the module-scope time_q
    // register. A function that reads outer-scope state without it also
    // appearing in its argument list is legal Verilog, but at least one
    // simulator in this project's toolchain (Icarus Verilog) does not
    // treat a continuous assignment that calls such a function as
    // sensitive to that outer-scope signal, so wires built on it never
    // re-evaluate as time_q free-runs. Passing time_q explicitly makes
    // every dependency a literal token in the calling expression, which
    // is sensitivity-list-safe everywhere. See NOTES-tio.md.
    // ------------------------------------------------------------------
    /* verilator lint_off UNUSEDSIGNAL */
    function reached;
        input [31:0] now_v;
        input [31:0] t;
        reg   [31:0] diff;    // only the sign bit is consumed, by design
        begin
            diff    = now_v - t;
            reached = ~diff[31];
        end
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */

    // ------------------------------------------------------------------
    // TIME (ISA 1.5): 0 in the first cycle after reset, +1/clock,
    // time_rst pulse restarts at 0.
    // ------------------------------------------------------------------
    always @(posedge clk) begin
        if (rst)
            time_q <= 32'd0;
        else if (time_rst)
            time_q <= 32'd0;
        else
            time_q <= time_q + 32'd1;
    end

    // ------------------------------------------------------------------
    // Pin synchronizers (ISA 1.4): 2 flops on uio_in/ui_in. pins_q[15:8]
    // is POUT's own driven value (no delay). pins_prev for edge detect.
    // ------------------------------------------------------------------
    reg [7:0] uio_sync0, uio_sync1;
    reg [7:0] ui_sync0,  ui_sync1;

    always @(posedge clk) begin
        if (rst) begin
            uio_sync0 <= 8'd0;
            uio_sync1 <= 8'd0;
            ui_sync0  <= 8'd0;
            ui_sync1  <= 8'd0;
        end else begin
            uio_sync0 <= uio_in;
            uio_sync1 <= uio_sync0;
            ui_sync0  <= ui_in;
            ui_sync1  <= ui_sync0;
        end
    end

    reg [15:0] pout_r;   // POUT storage (bits 9:8 hard-wired to 0 below)

    assign pins_q = {ui_sync1, pout_r[15:8], uio_sync1};

    reg [23:0] pins_prev;
    always @(posedge clk) begin
        if (rst)
            pins_prev <= 24'd0;
        else
            pins_prev <= pins_q;
    end

    // Zero-extended to 32 bits so a watcher pin index of 24..31 (out of
    // the 24-bit PINS space) is a safe, defined constant-0 read rather
    // than an out-of-range part-select. See NOTES-tio.md S5.
    wire [31:0] pins_q_x    = {8'd0, pins_q};
    wire [31:0] pins_prev_x = {8'd0, pins_prev};

    // ------------------------------------------------------------------
    // DIR/OD (ISA 1.4, PINCFG). Shared by both threads; only global rst
    // clears them (treset does not -- see NOTES-tio.md S12).
    // ------------------------------------------------------------------
    reg [7:0] dir_q, od_q;
    wire pincfg_we = u_req && (u_op == `OP_PINCFG);

    always @(posedge clk) begin
        if (rst) begin
            dir_q <= 8'd0;
            od_q  <= 8'd0;
        end else if (pincfg_we) begin
            dir_q <= u_a[7:0];
            od_q  <= u_a[15:8];
        end
    end

    assign pcfg_q = {od_q, dir_q};

    // pin_drive / uio_oe_q / uio_out_q (ARCH 6)
    assign pin_drive  = (pout_r & ~ser_ovr_mask) | (ser_ovr_val & ser_ovr_mask);
    assign uio_oe_q   = (od_q  & ~pin_drive[7:0]) | (~od_q & dir_q);
    assign uio_out_q  = (~od_q) & pin_drive[7:0];

    // ------------------------------------------------------------------
    // Immediate pin write decode (OUTP/SETP/CLRP with f=0) -- ISA 4.4.
    // ------------------------------------------------------------------
    wire imm_active = u_req && ( (u_op == `OP_OUTP) ||
                                  (u_op == `OP_SETP && !u_f) ||
                                  (u_op == `OP_CLRP && !u_f) );

    // OUTP/OUTT broadcast forms (ISA v0.1.2): f=1 -> OUTPB/OUTTB, value =
    // {16{rs[0]}} (bit 0 of rs copied to every masked pin) instead of
    // rs[15:0]. Timing/FIFO/LATE/done semantics are unchanged either way.
    wire [15:0] bcast_val = {16{u_a[0]}};
    wire [15:0] outp_val  = u_f ? bcast_val : u_a[15:0];

    wire [15:0] imm_val  = (u_op == `OP_OUTP) ? outp_val :
                            (u_op == `OP_SETP) ? 16'hFFFF  : 16'h0000;
    wire [15:0] imm_mask = u_imm;

    wire [15:0] pout_after_imm = imm_active ? ((pout_r & ~imm_mask) | (imm_val & imm_mask))
                                             : pout_r;

    // pout_stage[0] = after the immediate write; pout_stage[g+1] = after
    // thread g's timed FIFO fires (if it does). thread (NT-1) is applied
    // last and wins on overlapping mask bits (ISA 4.5 / ARCH 6).
    // split_var: the per-thread chain stage[g] -> stage[g+1] is not a loop,
    // but Verilator < 5.03 treats the unpacked array as one signal (UNOPTFLAT).
    wire [15:0] pout_stage [0:NT] /* verilator split_var */;
    assign pout_stage[0] = pout_after_imm;

    // ------------------------------------------------------------------
    // Per-thread state: timed-output FIFO, INT sampler, watcher, late.
    // ------------------------------------------------------------------
    wire        toq_full_arr   [0:NT-1];
    wire        int_ready_arr  [0:NT-1];
    wire [23:0] int_val_arr    [0:NT-1];
    wire        waite_done_arr [0:NT-1];   // pending | (timeout && !rs_zero)
    wire [31:0] evt_arr        [0:NT-1];

    genvar g;
    generate
        for (g = 0; g < NT; g = g + 1) begin : thr

            wire req_this = u_req && (u_tid == g);

            wire is_outt  = req_this && (u_op == `OP_OUTT);
            wire is_setp  = req_this && (u_op == `OP_SETP);
            wire is_clrp  = req_this && (u_op == `OP_CLRP);
            wire is_int   = req_this && (u_op == `OP_INT);
            wire is_watch = req_this && (u_op == `OP_WATCH);
            wire is_waite = req_this && (u_op == `OP_WAITE);
            wire is_waitp = req_this && (u_op == `OP_WAITP);

            // ============= Timed-output FIFO (ISA 4.5 / ARCH 6) =============
            reg [31:0] toq_t_q    [0:TOQ_DEPTH-1];
            reg [15:0] toq_val_q  [0:TOQ_DEPTH-1];
            reg [15:0] toq_mask_q [0:TOQ_DEPTH-1];
            reg [TCW-1:0] toq_cnt_q;

            wire toq_push_req  = is_outt || (is_setp && u_f) || (is_clrp && u_f);
            // OUTTB (is_outt && u_f): broadcast bit 0 of rs, same as OUTPB.
            wire [15:0] toq_push_val  = is_outt ? outp_val :
                                         is_setp ? 16'hFFFF  : 16'h0000;
            wire [15:0] toq_push_mask = u_imm;
            wire [31:0] toq_push_time = u_b;

            wire toq_full   = (toq_cnt_q == TOQ_DEPTH[TCW-1:0]);
            wire toq_push_accept = toq_push_req && !toq_full;

            // head (index 0) fires when reached(); never in its push cycle
            // since fire reads only already-registered state (see NOTES-tio.md S3).
            wire toq_fire = (toq_cnt_q != {TCW{1'b0}}) && reached(time_q, toq_t_q[0]);

            wire toq_late_set = toq_push_accept && reached(time_q, toq_push_time);

            // tail index = (count - 1 if firing this cycle else count); only
            // read while toq_push_accept, which guarantees count < DEPTH, so
            // only the low TQW bits of the TCW-wide subtraction are needed.
            /* verilator lint_off UNUSEDSIGNAL */
            wire [TCW-1:0] toq_tail_full = toq_cnt_q - {{(TCW-1){1'b0}}, toq_fire};
            /* verilator lint_on UNUSEDSIGNAL */
            wire [TQW-1:0] toq_tail_idx  = toq_tail_full[TQW-1:0];

            integer qi;
            always @(posedge clk) begin
                if (rst || treset[g]) begin
                    toq_cnt_q <= {TCW{1'b0}};
                    for (qi = 0; qi < TOQ_DEPTH; qi = qi + 1) begin
                        toq_t_q[qi]    <= 32'd0;
                        toq_val_q[qi]  <= 16'd0;
                        toq_mask_q[qi] <= 16'd0;
                    end
                end else begin
                    // shift down on fire (index DEPTH-1 left stale/don't-care)
                    if (toq_fire) begin
                        for (qi = 0; qi < TOQ_DEPTH - 1; qi = qi + 1) begin
                            toq_t_q[qi]    <= toq_t_q[qi + 1];
                            toq_val_q[qi]  <= toq_val_q[qi + 1];
                            toq_mask_q[qi] <= toq_mask_q[qi + 1];
                        end
                    end
                    // push into the (possibly just-freed) tail slot; issued
                    // textually after the shift so it wins if both target
                    // the same index (last nonblocking write wins, IEEE
                    // 1364-2005 sec 9.3 -- intentional, see NOTES-tio.md).
                    if (toq_push_accept) begin
                        toq_t_q[toq_tail_idx]    <= toq_push_time;
                        toq_val_q[toq_tail_idx]  <= toq_push_val;
                        toq_mask_q[toq_tail_idx] <= toq_push_mask;
                    end
                    toq_cnt_q <= toq_cnt_q - {{(TCW-1){1'b0}}, toq_fire}
                                           + {{(TCW-1){1'b0}}, toq_push_accept};
                end
            end

            assign toq_full_arr[g]        = toq_full;
            assign toq_level[g*2 +: 2]    = toq_cnt_q[1:0];

            assign pout_stage[g+1] = toq_fire ? ((pout_stage[g] & ~toq_mask_q[0]) |
                                                  (toq_val_q[0]  &  toq_mask_q[0]))
                                               : pout_stage[g];

            // ============= INT timed sample (ISA 4.5) =============
            reg        int_armed_q, int_ready_q;
            reg [31:0] int_t_q;
            reg [23:0] int_val_q;

            wire int_arm      = is_int && u_first;
            wire int_consume  = is_int && !u_first && int_ready_q;
            wire int_capture  = int_armed_q && reached(time_q, int_t_q);
            wire int_late_set = int_arm && reached(time_q, u_a);

            always @(posedge clk) begin
                if (rst || treset[g]) begin
                    int_armed_q <= 1'b0;
                    int_ready_q <= 1'b0;
                    int_t_q     <= 32'd0;
                    int_val_q   <= 24'd0;
                end else if (int_arm) begin
                    int_armed_q <= 1'b1;
                    int_t_q     <= u_a;
                    int_ready_q <= 1'b0;
                end else if (int_capture) begin
                    int_val_q   <= pins_q;
                    int_ready_q <= 1'b1;
                    int_armed_q <= 1'b0;
                end else if (int_consume) begin
                    int_ready_q <= 1'b0;
                end
            end

            assign int_ready_arr[g] = int_ready_q;
            assign int_val_arr[g]   = int_val_q;

            // ============= Watcher (ISA 4.6) =============
            reg       w_en_q;
            reg [4:0] w_pin_q;
            reg [1:0] w_cond_q;
            reg       w_pending_r;
            reg [31:0] w_evt_r;
            reg       w_overrun_r;

            wire w_cfg_we = is_watch || (is_waitp && u_first);
            wire w_cfg_en = is_watch ? u_imm[7] : 1'b1;   // WAITP always arms en=1

            wire pin_cur = pins_q_x[w_pin_q];
            wire pin_old = pins_prev_x[w_pin_q];
            wire cond_hold = (w_cond_q == 2'd0) ? ~pin_cur :
                              (w_cond_q == 2'd1) ?  pin_cur :
                              (w_cond_q == 2'd2) ? (~pin_old &  pin_cur)
                                                  : ( pin_old & ~pin_cur);

            wire waite_or_waitp_active = is_waite || (is_waitp && !u_first);
            wire wait_formula_done     = w_pending_r | (!u_rs_zero & reached(time_q, u_a));
            wire consume               = waite_or_waitp_active && wait_formula_done;
            wire waitp_finish          = is_waitp && !u_first && wait_formula_done;

            // en/pin/cond: config only changes via WATCH or a WAITP arm
            // (u_first), or is cleared when a WAITP attempt completes.
            always @(posedge clk) begin
                if (rst || treset[g]) begin
                    w_en_q   <= 1'b0;
                    w_pin_q  <= 5'd0;
                    w_cond_q <= 2'd0;
                end else if (w_cfg_we) begin
                    w_en_q   <= w_cfg_en;
                    w_pin_q  <= u_imm[4:0];
                    w_cond_q <= u_imm[6:5];
                end else if (waitp_finish) begin
                    w_en_q <= 1'b0;
                end
            end

            // pending/evt_time and overrun are independent so that an edge
            // coincident with a WAITE/WAITP consumption still latches an
            // overrun rather than being silently absorbed (NOTES-tio.md S7).
            always @(posedge clk) begin
                if (rst || treset[g]) begin
                    w_pending_r <= 1'b0;
                    w_evt_r     <= 32'd0;
                    w_overrun_r <= 1'b0;
                end else begin
                    if (w_cfg_we)
                        w_pending_r <= 1'b0;
                    else if (consume)
                        w_pending_r <= 1'b0;
                    else if (w_en_q && cond_hold && !w_pending_r) begin
                        w_pending_r <= 1'b1;
                        w_evt_r     <= time_q;
                    end

                    if (w_cfg_we)
                        w_overrun_r <= 1'b0;
                    else if (w_en_q && cond_hold && w_pending_r && w_cond_q[1])
                        w_overrun_r <= 1'b1;
                end
            end

            assign w_pending_q[g]     = w_pending_r;
            assign w_overrun_q[g]     = w_overrun_r;
            assign waite_done_arr[g]  = wait_formula_done;
            assign evt_arr[g]         = w_evt_r;

            // ============= late (sticky; FIFO push-already-due or INT arm-already-due) =====
            reg late_r;
            always @(posedge clk) begin
                if (rst || treset[g])
                    late_r <= 1'b0;
                else if (toq_late_set || int_late_set)
                    late_r <= 1'b1;
                else if (late_clr[g])
                    late_r <= 1'b0;
            end
            assign late_q[g] = late_r;

        end
    endgenerate

    // ------------------------------------------------------------------
    // POUT register update (ISA 4.4/4.5, ARCH 6): bits 9:8 (host-owned,
    // uo_out[1:0]) are hard-wired to 0 every cycle regardless of any op.
    // ------------------------------------------------------------------
    always @(posedge clk) begin
        if (rst) begin
            pout_r <= 16'd0;
        end else begin
            pout_r[15:10] <= pout_stage[NT][15:10];
            pout_r[9:8]   <= 2'b00;
            pout_r[7:0]   <= pout_stage[NT][7:0];
        end
    end

    assign pout_q = pout_r;

    // ------------------------------------------------------------------
    // Unit-bus response mux (ARCH 5/6). Purely combinational; opcodes
    // outside 0x34..0x3F fall to the default (done=0, rd=0).
    // ------------------------------------------------------------------
    always @* begin
        u_done    = 1'b0;
        u_rd      = 32'd0;
        u_flag    = 1'b0;
        u_flag_we = 1'b0;

        if (u_req) begin
            case (u_op)
                `OP_INP: begin
                    u_done = 1'b1;
                    u_rd   = {8'b0, pins_q};
                end

                `OP_INT: begin
                    u_done = u_first ? 1'b0 : int_ready_arr[u_tid];
                    u_rd   = {8'b0, int_val_arr[u_tid]};
                end

                `OP_OUTP: begin
                    u_done = 1'b1;
                end

                `OP_OUTT: begin
                    u_done = !toq_full_arr[u_tid];
                end

                `OP_SETP: begin
                    u_done = u_f ? !toq_full_arr[u_tid] : 1'b1;
                end

                `OP_CLRP: begin
                    u_done = u_f ? !toq_full_arr[u_tid] : 1'b1;
                end

                `OP_PINCFG: begin
                    u_done = 1'b1;
                end

                `OP_RDTIME: begin
                    u_done = 1'b1;
                    u_rd   = time_q;
                end

                `OP_WAITT: begin
                    u_done = reached(time_q, u_a + {{16{u_imm[15]}}, u_imm});
                end

                `OP_WATCH: begin
                    u_done = 1'b1;
                end

                `OP_WAITE: begin
                    u_done    = waite_done_arr[u_tid];
                    u_rd      = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;
                    u_flag    = !w_pending_q[u_tid];
                    u_flag_we = 1'b1;
                end

                `OP_WAITP: begin
                    u_flag_we = 1'b1;
                    if (u_first) begin
                        u_done = 1'b0;
                        u_flag = 1'b0;
                        u_rd   = 32'd0;
                    end else begin
                        u_done = waite_done_arr[u_tid];
                        u_rd   = w_pending_q[u_tid] ? evt_arr[u_tid] : time_q;
                        u_flag = !w_pending_q[u_tid];
                    end
                end

                default: begin
                    u_done = 1'b0;
                    u_rd   = 32'd0;
                end
            endcase
        end
    end

endmodule
