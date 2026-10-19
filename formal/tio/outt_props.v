// Timed-output exactness: if thread 0 issues OUTT with val/mask at time t while
// signed(time_q - t) < 0 and no other pin write targets the masked bits, then
// pout_q & mask == val & mask in every cycle after time_q == t (until another
// write), and pout_q & mask is unchanged before that.
// Written against ARCH.md section 6 port list; adjust names if the RTL differs.
//
// Two builds of this file (see outt_exact.sby):
//
//  * default (task `bmc`): the wrapper as it always was; the DUT is a plain tempo_tio instance
//    and only the two exactness assertions and the one on the bits outside MASK (added later,
//    a pure addition: see "Bits outside MASK" below) are present.
//
//  * -DOUTT_EXPOSED (tasks `prove` and `cover`): the same stimulus, assumptions and exactness
//    assertions, plus the induction invariants over the timed-output FIFO of thread 0 and
//    thread 1, which live inside tempo_tio (generate block thr[g]: toq_cnt_q, toq_t_q[],
//    toq_val_q[], toq_mask_q[]).  The Yosys front end does not resolve hierarchical references
//    (dut.thr[0].toq_cnt_q is an undriven wire), so the job reads tempo_tio first, runs proc and
//    memory_map on it and uses `expose` to turn those registers into extra output ports of
//    tempo_tio; this wrapper then connects them (the `.\thr[0].toq_cnt_q (...)` connections
//    below).  `expose` only sets the port flag on existing wires: no cell is added, removed or
//    changed, so the logic of tempo_tio is untouched.  src/ is not edited.
//
// Soundness of the OUTT_EXPOSED build:
//  - The environment assumptions are exactly the ones of the default build (u_tid == 0, the op set
//    {OUTT, RDTIME, INP}, the single OUTT with fixed val/mask/time, accepted before its deadline,
//    MASK[9:8] == 0, reset in the first cycle).  Nothing is assumed about internal state.
//  - Every invariant over internal state below is ASSERTED, so it is proven as part of the
//    induction, never assumed.
//  - The exactness assertions are the originals; the only change is the window the "unchanged"
//    one speaks about (see "TIME wrap" below; this narrowing of an existing assertion is
//    disclosed in formal/README.md and needs the owner's sign-off).  One assertion is added
//    ("Bits outside MASK"); nothing is weakened or removed.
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

`define OUTT_DUT_PORTS \
    .clk(clk), .rst(rst), .time_rst(1'b0), .time_q(time_q), \
    .uio_in(8'h00), .ui_in(8'h00), \
    .pout_q(pout_q), .pcfg_q(pcfg_q), .pins_q(pins_q), .pin_drive(pin_drive), .uio_oe_q(uio_oe_q), .uio_out_q(uio_out_q), \
    .ser_ovr_mask(16'h0000), .ser_ovr_val(16'h0000), \
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid), \
    .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_rs_zero(u_rs_zero), .treset(2'b00), \
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we), \
    .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q), .toq_level(toq_level), .late_clr(2'b00)

`ifdef OUTT_EXPOSED
  // Internal state of tempo_tio, exposed as ports by the job script (NT = 2, TOQ_DEPTH = 2, the
  // defaults, pinned there with chparam; the instance below therefore carries no #(...) override).
  wire [1:0]  toq0_cnt, toq1_cnt;            // thr[g].toq_cnt_q: entries queued for thread g
  wire [31:0] toq0_t;                         // thr[0].toq_t_q[0]    head entry of thread 0
  wire [15:0] toq0_val, toq0_mask;            // thr[0].toq_val_q[0], toq_mask_q[0]
  tempo_tio dut (`OUTT_DUT_PORTS,
    .\thr[0].toq_cnt_q (toq0_cnt), .\thr[1].toq_cnt_q (toq1_cnt),
    .\thr[0].toq_t_q[0] (toq0_t), .\thr[0].toq_val_q[0] (toq0_val), .\thr[0].toq_mask_q[0] (toq0_mask));
`else
  tempo_tio #(.NT(2), .TOQ_DEPTH(2)) dut (`OUTT_DUT_PORTS);
`endif
`undef OUTT_DUT_PORTS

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

  // Bits outside MASK (both builds).  The property says a timed write updates "exactly the masked
  // bits": the bits outside MASK must keep the value they had when the write was accepted, from
  // then on, before and after the deadline.  Without this a fault that drives value bits outside
  // MASK into POUT would pass both the exactness assertions below (they look through MASK only).
  // POUT[9:8] are left out: tempo_tio hard-wires them to 0 (pout_r[9:8] <= 2'b00) and MASK[9:8] == 0
  // is assumed above, so they never move; including them would only make the check depend on the
  // arbitrary starting state of those two flip-flops in the induction step.
  // Scope note: in this wrapper POUT is 0 outside MASK when the write is accepted (the one write
  // ever), so the assertion catches a write that SETS unmasked bits; a fault that CLEARS
  // unmasked bits that were already 1 cannot be told apart here (see x_clear_unmasked in
  // mutants.py).
  always @(*) if (!init && tracked)
    assert((pout_q & ~MASK & 16'hFCFF) == (before & ~MASK & 16'hFCFF));

`ifndef OUTT_EXPOSED
  // exactness
  always @(*) if (!init && tracked) begin
    if ($signed(time_q - T) <= 0)  assert((pout_q & MASK) == (before & MASK));   // unchanged up to and including cycle T
    if ($signed(time_q - T) > 0)   assert((pout_q & MASK) == (expect_val & MASK)); // holds from cycle T+1 on
  end
`else
  // ---------------------------------------------------------------------------------------------
  // TIME wrap.  TIME is 32 bits and "reached" is signed(TIME - t) >= 0, so signed(TIME - T) is
  // negative for the (up to) 2^31 cycles before the deadline, 0 at cycle T, positive for the next
  // 2^31 - 1 cycles and negative again from cycle T + 2^31 (TIME - T = 2^31 = -2^31 signed).
  // The original second assertion, "signed(TIME - T) <= 0  ->  POUT & MASK == before & MASK",
  // read literally therefore claims that the write is undone 2^31 cycles after its deadline
  // (POUT & MASK is expect & MASK from T+1 on and nothing ever writes it again): it is false for
  // runs longer than 2^31 cycles after T, which no bounded check can reach.  An unbounded proof
  // must not assert it there.  `pastT` records that the deadline has been passed (signed
  // difference seen > 0); the "unchanged" assertion is guarded by !pastT, which is exactly the
  // window "from the accept until cycle T" that the original text meant, and the "set" assertion
  // is kept as written and also asserted for ever after (pastT).  In the first 2^31 cycles after
  // the deadline the assertions below are the original ones, word for word.
  // ---------------------------------------------------------------------------------------------
  reg pastT;
  always @(posedge clk) begin
    if (rst) pastT <= 1'b0;
    else if (tracked && $signed(time_q - T) > 0) pastT <= 1'b1;
  end

  // exactness (the original assertions, windowed as explained above)
  always @(*) if (!init && tracked) begin
    if (!pastT && $signed(time_q - T) <= 0) assert((pout_q & MASK) == (before & MASK));   // unchanged up to and including cycle T
    if ($signed(time_q - T) > 0)            assert((pout_q & MASK) == (expect_val & MASK)); // holds from cycle T+1 on
    if (pastT)                              assert((pout_q & MASK) == (expect_val & MASK)); // ... and for ever after
  end

  // ---------------------------------------------------------------------------------------------
  // Strengthening invariants for the induction step (all asserted).  They say where the one
  // tracked entry is, and that nothing else can be in a queue:
  //
  //   phase 0  nothing tracked yet      thread 0 queue empty
  //   phase 1  tracked, waiting         exactly one entry in thread 0's queue (slot 0) holding
  //                                     {T, expect_val, MASK}; TIME has not passed T
  //                                     (signed(TIME - T) <= 0, so it fires at the first cycle
  //                                     with TIME == T and not before); POUT & MASK still
  //                                     equals before & MASK
  //   phase 2  tracked, fired           thread 0 queue empty; POUT & MASK == expect & MASK;
  //                                     TIME is past T (signed(TIME - T) > 0, or it has wrapped
  //                                     and pastT remembers it)
  //
  // plus: thread 1 never receives an entry (u_tid == 0 is assumed), so its queue stays empty and
  // it never writes POUT.
  // ---------------------------------------------------------------------------------------------
  always @(*) if (!init) begin
    assert(toq1_cnt == 2'd0);                                   // thread 1 queue empty
    if (!tracked) begin
      assert(toq0_cnt == 2'd0);                                 // phase 0
      assert(!pastT);
    end
    if (tracked && toq0_cnt != 2'd0) begin                      // phase 1
      assert(toq0_cnt == 2'd1);
      assert(toq0_t    == T);
      assert(toq0_val  == expect_val);
      assert(toq0_mask == MASK);
      assert($signed(time_q - T) <= 0);
      assert(!pastT);
      assert((pout_q & MASK) == (before & MASK));
    end
    if (tracked && toq0_cnt == 2'd0) begin                      // phase 2
      assert((pout_q & MASK) == (expect_val & MASK));
      assert($signed(time_q - T) > 0 || pastT);
    end
  end

  // ---------------------------------------------------------------------------------------------
  // Non-vacuity (task `cover`): every state the invariants and the exactness assertions talk about
  // is reachable under the assumptions above, so none of them holds only because its antecedent
  // can never happen.
  // ---------------------------------------------------------------------------------------------
  wire changes     = |((expect_val ^ before) & MASK);           // the write really flips a masked bit
  wire changes_now = |((issued_val ^ pout_q) & MASK);           // at accept time: the write will flip a masked bit
  wire [15:0] mask_no_low1 = MASK & (MASK - 16'd1);             // MASK without its lowest set bit
  wire multi_bit = (mask_no_low1 & (mask_no_low1 - 16'd1)) != 16'h0000;   // MASK has at least 3 bits
  reg tight;                                                    // accepted one cycle before the deadline
  always @(posedge clk) begin
    if (rst) tight <= 1'b0;
    else if (accept && !tracked) tight <= ($signed(time_q - T) == -1);
  end
  always @(*) if (!init) begin
    // the entry is queued and waiting, three cycles before the deadline, with RDTIME / INP traffic
    cover(tracked && toq0_cnt == 2'd1 && $signed(time_q - T) == -3 && u_req && u_op == `OP_RDTIME);
    cover(tracked && toq0_cnt == 2'd1 && $signed(time_q - T) == -3 && u_req && u_op == `OP_INP);
    // accepted as OUTT and as OUTTB, in the tightest on-time case and well ahead of the deadline
    cover(accept && !tracked && !u_f && $signed(time_q - T) == -1 && changes_now);
    cover(accept && !tracked &&  u_f && $signed(time_q - T) == -1 && changes_now);
    cover(accept && !tracked && !u_f && $signed(time_q - T) == -6);
    cover(accept && !tracked &&  u_f && $signed(time_q - T) == -6);
    // cycle T: the head fires now, POUT not yet changed
    cover(tracked && toq0_cnt == 2'd1 && $signed(time_q - T) == 0 && changes && ((pout_q ^ before) & MASK) == 16'h0000);
    // cycle T + 1: the queue is empty and the masked bits of POUT have changed
    cover(tracked && toq0_cnt == 2'd0 && $signed(time_q - T) == 1 && changes && ((pout_q ^ before) & MASK) == ((expect_val ^ before) & MASK));
    cover(tracked && toq0_cnt == 2'd0 && $signed(time_q - T) == 1 && changes && tight);
    // a few cycles later the new value is still there, with traffic going on
    cover(tracked && toq0_cnt == 2'd0 && $signed(time_q - T) == 4 && changes && u_req && u_op == `OP_RDTIME);
    // the written value has bits set outside MASK (which the write must leave alone) and the write goes through
    cover(tracked && toq0_cnt == 2'd0 && $signed(time_q - T) == 1 && changes && (|(expect_val & ~MASK & 16'hFCFF)));
    // a multi-bit mask, only some of whose bits change
    cover(tracked && toq0_cnt == 2'd0 && $signed(time_q - T) == 2 && multi_bit && changes && ((expect_val ^ before) & MASK) != MASK);
  end
`endif
endmodule
