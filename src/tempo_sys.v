/*
 * tempo_sys — host FIFOs (C2H/H2C), inter-thread signals, host flags/IRQ,
 * and thread status (RDSTAT). Decodes the SYS group opcode (u_op == OP_SYS
 * = 6'h1F) with sub-opcode u_sub[2:0] from the shared unit bus. See
 * docs/spec/ARCH.md §5, §9, docs/spec/ISA.md §3, §4.9, §4.10, and the
 * v0.1.1 encoding-fix note in docs/spec/CHANGELOG.md (the original
 * 0x50-0x56 opcode range didn't fit the 6-bit op field and was replaced by
 * this group-opcode + sub-opcode scheme). Copyright (c) 2026 Dave Graham.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Port list follows the exact names/widths used by tempo_top.v's
 * instantiation of u_sys. NT is a parameter (array port widths scale with
 * it) but, as with tempo_tio and tempo_crc_block, u_tid is a fixed 1-bit
 * scalar per tempo_core's contract, so this block -- like its siblings --
 * is only correct for NT=2.
 *
 * This block has no treset input: none of its state is "per-thread pending
 * state" in the ARCH.md §5 sense (armed samples / watcher / timed-output
 * FIFO). The C2H/H2C FIFOs, signal flags and host flags are all shared
 * across threads, and RDSTAT reads other blocks' per-thread state, which
 * they reset via their own treset inputs.
 *
 * See docs/spec/NOTES-sys.md for the ambiguities resolved in this file,
 * most importantly: the "full FIFO + simultaneous pop" rescue is applied
 * symmetrically to both the C2H (thread push / host pop) and H2C (host
 * push / thread pop) directions, because tempo_fifo grants it unconditionally
 * and h_push_ok / h_h2c_ovf must stay truthful about what the FIFO actually
 * did.
 */
`default_nettype none
`include "tempo_defs.vh"

module tempo_sys #(
  parameter NT         = 2,
  parameter FIFO_DEPTH  = 4
) (
  input  wire         clk,
  input  wire         rst,

  // ---------------------------------------------------------- unit bus
  input  wire         u_req,
  input  wire         u_first,    // unused: no sys op has per-attempt arming state
  input  wire [5:0]   u_op,
  input  wire         u_f,
  input  wire         u_tid,
  input  wire [31:0]  u_a,
  input  wire [31:0]  u_b,        // unused: no sys op reads rt
  input  wire [15:0]  u_imm,
  input  wire [2:0]   u_sub,      // sub-opcode (v0.1.1 group-opcode scheme)
  input  wire         u_rs_zero,  // unused: only WAITE (tempo_tio) needs it
  output reg           u_done,
  output reg  [31:0]   u_rd,
  output reg           u_flag,
  output reg           u_flag_we,

  // --------------------------------------------------- host-facing FIFOs
  input  wire         h_push,
  input  wire [31:0]  h_push_data,
  output wire         h_push_ok,
  input  wire         h_pop,
  output wire [31:0]  h_pop_data,
  output wire [2:0]   h_c2h_level,
  output wire [2:0]   h_h2c_level,
  output wire         h_h2c_full,
  output wire         h_c2h_empty,
  output reg          h_h2c_ovf,      // sticky; cleared by h_h2c_ovf_clr
  input  wire         h_h2c_ovf_clr,

  // -------------------------------------------------------- host flags
  output reg  [7:0]   flags_q,
  input  wire [7:0]   flags_clr,      // W1C pulse from host

  input  wire [9:0]   irq_mask,
  output wire         irq,

  // ------------------------------------------------- inter-thread signals
  output reg  [7:0]   sig_q,

  // ------------------------------------ status inputs from other blocks
  input  wire [NT-1:0]    to_q,
  input  wire [NT-1:0]    late_q,
  input  wire [NT-1:0]    w_pending_q,
  input  wire [NT-1:0]    w_overrun_q,
  input  wire [2*NT-1:0]  toq_level,
  input  wire [NT-1:0]    run_active,
  input  wire [NT-1:0]    halted,

  output wire [NT-1:0]    late_clr
);

  /* verilator lint_off UNUSEDSIGNAL */
  wire _unused_ports = &{u_first, u_b, u_rs_zero, u_imm[15:8], 1'b0};
  /* verilator lint_on UNUSEDSIGNAL */

  // ================================================================
  // Group-opcode gate: every sys op requires u_op==OP_SYS; the specific
  // operation is then u_sub. Sub-opcode 7 is undefined (no SUB_* macro
  // claims it): per docs/spec/CHANGELOG.md v0.1.1 it's a harmless no-op,
  // u_done=1, handled by the `default` case further below.
  // ================================================================
  wire sys_active = u_req && (u_op == `OP_SYS);

  // ================================================================
  // C2H / H2C FIFOs
  // ================================================================
  wire c2h_full, h2c_empty;
  wire [31:0] h2c_qdata;

  wire push_attempt = sys_active && (u_sub == `SUB_PUSH);
  wire pop_attempt  = sys_active && (u_sub == `SUB_POP);

  // pop_now first (no forward dependency): icarus requires a wire be
  // declared before use even in continuous-assignment form.
  wire pop_now  = pop_attempt  && !h2c_empty;

  // "Room" for a push on each direction. A push into a full fifo is still
  // accepted by tempo_fifo when a simultaneous pop is asserted on the same
  // instance (net level unchanged), so both push_now/pop_now and the room
  // checks account for that -- see docs/spec/NOTES-sys.md.
  wire c2h_room = !c2h_full   | h_pop;    // thread push, possibly rescued by a host pop
  wire h2c_room = !h_h2c_full | pop_now;  // host push, possibly rescued by a thread pop

  wire push_now = push_attempt && c2h_room;

  tempo_fifo #(.WIDTH(32), .DEPTH(FIFO_DEPTH)) u_c2h_fifo (
    .clk(clk), .rst(rst),
    .push(push_now), .pdata(u_a),
    .pop(h_pop),
    .qdata(h_pop_data),
    .full(c2h_full), .empty(h_c2h_empty),
    .level(h_c2h_level)
  );

  tempo_fifo #(.WIDTH(32), .DEPTH(FIFO_DEPTH)) u_h2c_fifo (
    .clk(clk), .rst(rst),
    .push(h_push), .pdata(h_push_data),
    .pop(pop_now),
    .qdata(h2c_qdata),
    .full(h_h2c_full), .empty(h2c_empty),
    .level(h_h2c_level)
  );

  assign h_push_ok = h_push && h2c_room;
  wire   h2c_ovf_event = h_push && !h2c_room;

  always @(posedge clk) begin
    if (rst) h_h2c_ovf <= 1'b0;
    else     h_h2c_ovf <= (h_h2c_ovf & !h_h2c_ovf_clr) | h2c_ovf_event;
  end

  // ================================================================
  // Host flags (set by IRQ, W1C by host)
  // ================================================================
  wire irq_set_now = sys_active && (u_sub == `SUB_IRQ);

  always @(posedge clk) begin
    if (rst) flags_q <= 8'b0;
    else     flags_q <= (flags_q & ~flags_clr) | (irq_set_now ? u_imm[7:0] : 8'b0);
  end

  assign irq = |(flags_q & irq_mask[7:0]) | (irq_mask[8] & !h_c2h_empty) | (irq_mask[9] & |halted);

  // ================================================================
  // Inter-thread signal flags
  // ================================================================
  wire wsig_hit      = |(sig_q & u_imm[7:0]);
  wire waitsigc_fire  = sys_active && (u_sub == `SUB_WAITSIG) && u_f && wsig_hit;

  always @(posedge clk) begin
    if (rst) begin
      sig_q <= 8'b0;
    end else if (sys_active && u_sub == `SUB_SIGSET) begin
      sig_q <= sig_q | u_imm[7:0];
    end else if ((sys_active && u_sub == `SUB_SIGCLR) || waitsigc_fire) begin
      sig_q <= sig_q & ~u_imm[7:0]; // SIGCLR, and WAITSIGC's atomic clear (== sig_q & mask cleared)
    end
  end

  // ================================================================
  // RDSTAT / RDSTATC (ISA §4.10)
  // ================================================================
  wire other_run        = u_tid ? run_active[0]   : run_active[1];
  wire [1:0] toq_lvl_sel = u_tid ? toq_level[3:2]  : toq_level[1:0];

  wire [31:0] rdstat_word = {
    10'b0,                    // [31:22]
    toq_lvl_sel,               // [21:20]
    sig_q,                     // [19:12]
    other_run,                 // [11]
    h_h2c_level,               // [10:8]
    h_c2h_level,                // [7:5]
    w_overrun_q[u_tid],        // [4]
    w_pending_q[u_tid],        // [3]
    late_q[u_tid],             // [2]
    to_q[u_tid],                // [1]
    u_tid                       // [0]
  };

  wire rdstatc_fire = sys_active && (u_sub == `SUB_RDSTAT) && u_f;
  assign late_clr = rdstatc_fire ? (u_tid ? 2'b10 : 2'b01) : 2'b00;

  // ================================================================
  // Unit-bus response (combinational; side effects above register at
  // the clock edge in the same cycle done=1 is asserted).
  // ================================================================
  always @(*) begin
    u_done    = 1'b0;
    u_rd      = 32'd0;
    u_flag    = 1'b0;
    u_flag_we = 1'b0;

    if (sys_active) begin
      case (u_sub)
        `SUB_PUSH: begin
          if (u_f) begin // PUSHNB
            u_done    = 1'b1;
            u_flag    = !c2h_room;
            u_flag_we = 1'b1;
          end else begin // PUSH (blocking)
            u_done = c2h_room;
          end
        end

        `SUB_POP: begin
          u_rd = h2c_empty ? 32'd0 : h2c_qdata;
          if (u_f) begin // POPNB
            u_done    = 1'b1;
            u_flag    = h2c_empty;
            u_flag_we = 1'b1;
          end else begin // POP (blocking)
            u_done = !h2c_empty;
          end
        end

        `SUB_SIGSET:  u_done = 1'b1;
        `SUB_SIGCLR:  u_done = 1'b1;
        `SUB_WAITSIG: u_done = wsig_hit;   // f=0 WAITSIG, f=1 WAITSIGC (clear handled above)
        `SUB_IRQ:     u_done = 1'b1;

        `SUB_RDSTAT: begin
          u_done = 1'b1;
          u_rd   = rdstat_word;
        end

        default: u_done = 1'b1; // u_sub==7: undefined, harmless no-op (CHANGELOG v0.1.1)
      endcase
    end
  end

endmodule
