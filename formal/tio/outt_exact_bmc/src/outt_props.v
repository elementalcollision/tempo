// Timed-output exactness: if thread 0 issues OUTT with val/mask at time t while
// signed(time_q - t) < 0 and no other pin write targets the masked bits, then
// pout_q & mask == val & mask in every cycle after time_q == t (until another
// write), and pout_q & mask is unchanged before that.
// Written against ARCH.md section 6 port list; adjust names if the RTL differs.
`default_nettype none
`include "tempo_defs.vh"
module outt_props (input wire clk);
  reg rst = 1'b1; reg init = 1'b1;
  always @(posedge clk) begin init <= 0; rst <= 0; end
  always @(*) if (init) assume(rst);

  wire [31:0] time_q; wire [15:0] pout_q, pcfg_q, pin_drive; wire [23:0] pins_q; wire [7:0] uio_oe_q, uio_out_q;
  wire u_done, u_flag, u_flag_we; wire [31:0] u_rd;
  wire [1:0] late_q, w_pending_q, w_overrun_q; wire [3:0] toq_level;

  // free stimulus
  reg u_req, u_first, u_f, u_tid, u_rs_zero; reg [5:0] u_op; reg [31:0] u_a, u_b; reg [15:0] u_imm;
  always @(*) begin u_req=$anyseq; u_first=$anyseq; u_f=$anyseq; u_tid=$anyseq; u_rs_zero=$anyseq; u_op=$anyseq; u_a=$anyseq; u_b=$anyseq; u_imm=$anyseq; end

  tempo_tio #(.NT(2), .TOQ_DEPTH(2)) dut (
    .clk(clk), .rst(rst), .time_rst(1'b0), .time_q(time_q),
    .uio_in(8'h00), .ui_in(8'h00),
    .pout_q(pout_q), .pcfg_q(pcfg_q), .pins_q(pins_q), .pin_drive(pin_drive), .uio_oe_q(uio_oe_q), .uio_out_q(uio_out_q),
    .ser_ovr_mask(16'h0000), .ser_ovr_val(16'h0000),
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
    .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_rs_zero(u_rs_zero), .treset(2'b00),
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we),
    .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q), .toq_level(toq_level), .late_clr(2'b00));

  // Restrict the environment: only thread 0 issues, only OUTT, one accepted write
  // ever (a "tracked" write); all other requests are non-pin ops.
  (* anyconst *) reg [31:0] T; (* anyconst *) reg [15:0] VAL, MASK;
  reg tracked; reg [15:0] before; reg [15:0] expect_val;
  // OUTT (f=0) writes rs bits in place; OUTTB (f=1) broadcasts rs[0] (ISA v0.1.2)
  wire [15:0] issued_val = u_f ? {16{u_a[0]}} : u_a[15:0];
  wire accept = u_req && u_done && (u_op == `OP_OUTT) && (u_tid == 1'b0);
  always @(*) begin
    if (!init) begin
      assume(u_tid == 1'b0);
      // the only pin-writing op allowed is a single OUTT; other ops must be harmless reads
      assume(u_op == `OP_OUTT || u_op == `OP_RDTIME || u_op == `OP_INP);
      if (u_op == `OP_OUTT) begin assume(u_a[15:0] == VAL); assume(u_b == T); assume(u_imm == MASK); end
      if (tracked) assume(u_op != `OP_OUTT);
      assume(MASK[9:8] == 2'b00);
    end
  end
  always @(posedge clk) begin
    if (rst) begin tracked <= 0; before <= 0; expect_val <= 0; end
    else if (accept && !tracked) begin
      tracked <= 1; before <= pout_q; expect_val <= issued_val;
    end
  end
  always @(*) if (!init && accept && !tracked) assume($signed(time_q - T) < 0);

  // exactness
  always @(*) if (!init && tracked) begin
    if ($signed(time_q - T) <= 0)  assert((pout_q & MASK) == (before & MASK));   // unchanged up to and including cycle T
    if ($signed(time_q - T) > 0)   assert((pout_q & MASK) == (expect_val & MASK)); // holds from cycle T+1 on
  end
endmodule
