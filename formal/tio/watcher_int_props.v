// watcher_int_props.v -- the INT half of the last "Cycle-level rules" bullet of docs/spec/ISA.md section 4.6:
//
//     "INT captures the same registered PINS vector (4.5), and the serializers sample it too: a POUT write and a
//      capture or sample in the same cycle do not see each other."
//
// and the INT sentences it points at (ISA 4.5): "INT rd, rs arms a per-thread sample at t = rs. The sample is
// captured at the end of the first cycle c >= (arming cycle + 1) in which TIME has reached t. The instruction
// completes in the next execute cycle after capture; rd receives the 24-bit PINS value that was current in cycle
// c."  ARCH.md section 6 gives the unit-bus side: "u_first => arm (samp_t <= u_a, ready <= 0 ...). In each later
// cycle if armed and reached: capture pins_q ... Request with !u_first: done = samp_ready, u_rd = samp_val";
// ARCH.md section 5: a thread reset clears "armed samples".
//
// This is a port-level property, so it is checked by every wrapper (watcher_props.v and watcher_model_props.v,
// exposed or plain), once per thread, on the unit bus (u_done, u_rd) and nothing else of the RTL:
//
//   * a ghost sampler (armed, t, ready, val) is clocked next to the RTL from the bus, TIME, PINS and the resets
//     only; it takes `val = pins_q` of the capture cycle c, that is the registered vector of cycle c itself, which
//     is how "a POUT write executed in c is not seen by the capture in c" is stated: pins_q[15:8] is pout_q, the
//     register a write of cycle c reaches only at c+1 (I_pins_uo / P-SELF);
//   * the INT request of this thread must then complete (u_done) exactly when the ghost says the sample has been
//     captured and not yet consumed, never in its arming cycle, and return {8'b0, val}.
//
// What is left open is not asserted.  ARCH.md does not say what a re-arm in the very cycle in which the previous
// arm would capture does (arm and capture compete for `ready`/`armed`); after such a cycle the ghost is `open`
// (spec silent) until the next reset of the thread and the bus answer is not asserted.  The coupling invariants
// below (only where the RTL registers are exposed, tasks other than the plain model_pdr / model_bmc) hold there
// too: they relate two state machines that are clocked by the same cycle and say nothing about the spec.
//
// Not covered here, and said so: the serializers' own sampling of PINS (tempo_ser).  The LATE flag set by an
// INT armed with a time already reached (ISA 4.5 "late => LATE") is not the sample.
`default_nettype none

module wint_check #(parameter EXPOSED = 0) (
  input wire        clk,
  input wire        live,       // 0 in the very first cycle (the state of cycle 0 is arbitrary; its reset defines the start)
  input wire        clr,        // reset, or this thread's reset, in this cycle
  input wire        req,        // an INT request of THIS thread is on the unit bus in this cycle
  input wire        first,      // u_first
  input wire [31:0] rs,         // u_a
  input wire [31:0] time_q,
  input wire [23:0] pins_q,
  input wire        wr_chg,     // an immediate pin write that changes a uo bit executes in this cycle (covers only)
  input wire        done,       // u_done
  input wire [31:0] rd,         // u_rd
  // the RTL's own sampler registers (EXPOSED = 1 only): coupling invariants for the induction
  input wire        x_armed,
  input wire        x_ready,
  input wire [31:0] x_t,
  input wire [23:0] x_val
);
  function reached;             // ISA 1.5: signed(TIME - t) >= 0
    input [31:0] now_v;
    input [31:0] t;
    reg   [31:0] d;
    begin d = now_v - t; reached = ~d[31]; end
  endfunction

  reg        armed, ready, open;
  reg [31:0] t;
  reg [23:0] val;
  reg [1:0]  arm_age;           // cycles since the arm (saturating at 3): covers
  reg        cap_wr;            // the capture cycle also executed a pin write: covers
  reg        just_cap;          // this is the cycle after a capture: covers
  wire       capture = armed && reached(time_q, t);
  wire       do_arm  = !clr && req && first;
  wire       do_cap  = !clr && !(req && first) && capture;
  always @(posedge clk) begin
    just_cap <= do_cap;
    if (clr) begin
      armed <= 1'b0; ready <= 1'b0; open <= 1'b0; cap_wr <= 1'b0;
    end else if (do_arm) begin                          // arm: the sample time is rs, any earlier sample is dropped
      open  <= open | capture;                          // arm and capture in one cycle: spec silent
      armed <= 1'b1; t <= rs; ready <= 1'b0; arm_age <= 2'd0; cap_wr <= 1'b0;
    end else if (do_cap) begin                          // captured at the end of cycle c: the vector OF cycle c
      val <= pins_q; ready <= 1'b1; armed <= 1'b0; cap_wr <= wr_chg;
    end else if (req && !first && ready) begin         // the instruction completes: the sample is consumed
      ready <= 1'b0;
    end
    if (!clr && !do_arm && armed && arm_age != 2'd3) arm_age <= arm_age + 2'd1;
  end

  always @(*) if (live && req) begin
    // "completes in the next execute cycle after capture": never in the arming cycle
    if (first)  INT_arm_nodone: assert(!done);
    else if (!open) begin
      INT_done: assert(done == ready);                   // exactly when captured and not consumed
      if (ready) INT_rd: assert(rd == {8'd0, val});      // rd = the PINS value current in the capture cycle
    end
  end

  // Coupling of the ghost to the RTL registers (asserted, not assumed), only where they are exposed.
  generate if (EXPOSED) begin : cpl
    always @(*) if (live) begin
      INT_CPL_ARMED: assert(x_armed == armed);
      INT_CPL_READY: assert(x_ready == ready);
      if (armed) INT_CPL_T:   assert(x_t == t);
      if (ready) INT_CPL_VAL: assert(x_val == val);
    end
  end endgenerate

  // Non-vacuity.
  always @(*) if (live) begin
    cv_int_arm_plus1:    cover(capture && arm_age == 2'd0 && !open);                              // the earliest capture: arm + 1
    cv_int_waited:       cover(capture && arm_age == 2'd3 && !open);                               // armed for a while, then TIME reaches t
    cv_int_complete:     cover(req && !first && done && ready && !open && rd[23:0] != pins_q && rd[31:24] == 8'd0);   // a sample older than this cycle's PINS
    cv_int_not_ready:    cover(req && !first && !done && armed && !open);                          // blocked: armed, not captured
    cv_int_arm:          cover(req && first && !done);
    cv_int_rearm:        cover(req && first && (armed || ready) && !capture);                      // a re-arm drops the earlier sample
    cv_int_open:         cover(req && first && capture);                                           // the spec-silent corner is reachable
    // the write of cycle c and the capture of cycle c do not see each other: in c+1 PINS has the new POUT, the sample the old
    cv_int_write_not_seen:  cover(just_cap && cap_wr && ready && pins_q[15:8] != val[15:8] && !open);
    cv_int_write_not_seen2: cover(req && !first && done && cap_wr && ready && rd[15:8] != pins_q[15:8] && !open);
  end
endmodule
