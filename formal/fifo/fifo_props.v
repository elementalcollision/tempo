// Formal wrapper for tempo_fifo (DEPTH=4; WIDTH=8 to keep the solver fast, WIDTH=32 as tempo_sys
// instantiates it: `define FIFO_WIDTH, default 8, set by the prove32/cover32 tasks of fifo.sby).
// Properties: level tracks pushes/pops; never over/underflow; FIFO ordering via
// a two-token scoreboard (classic "any two values keep their order" trick).
//
// Two builds of this file (see fifo.sby):
//   plain      (task bmc)               the DUT is instantiated as it is; the properties below,
//                                       checked to a bounded depth.
//   -DEXPOSED  (tasks prove, cover,     the DUT's registers (head_r, tail_r, level_r and the four
//               prove32, cover32)       storage words) come out as extra output ports, added by
//                                       `expose -dff` in the .sby script (open-source Yosys does
//                                       not resolve hierarchical references; expose only adds
//                                       ports, the DUT's logic is unchanged and src/ is untouched).
//                                       The invariants of section "Invariants" are asserted as well,
//                                       which makes the whole property set inductive, so k-induction
//                                       proves it unboundedly. The covers show the interesting
//                                       states are reachable under the same assumptions.
`default_nettype none
`ifndef FIFO_WIDTH
`define FIFO_WIDTH 8
`endif
module fifo_props (input wire clk);
  localparam DEPTH = 4;               // the invariants are written for four slots
  localparam WIDTH = `FIFO_WIDTH;     // must equal the -chparam WIDTH of the same task in fifo.sby (checked there:
                                      // `logger -werror "Resizing cell port"` fails the job on a mismatch)
  reg rst = 1'b1;
  wire push, pop;
  wire [WIDTH-1:0] pdata;
  wire [WIDTH-1:0] qdata;
  wire full, empty;
  wire [2:0] level;

  // free inputs
  reg f_push, f_pop; reg [WIDTH-1:0] f_pdata;
  always @(*) begin f_push = $anyseq; f_pop = $anyseq; f_pdata = $anyseq; end
  assign push = f_push; assign pop = f_pop; assign pdata = f_pdata;

`ifdef EXPOSED
  // The DUT's internal state (the extra ports added by `expose -dff` in fifo.sby). The module
  // is elaborated with the task's WIDTH and DEPTH=4 as its defaults (`hierarchy -chparam`), so it
  // is instantiated here without parameters.
  wire [1:0] x_head, x_tail;
  wire [2:0] x_level;
  wire [WIDTH-1:0] x_mem0, x_mem1, x_mem2, x_mem3;
  tempo_fifo dut (
    .clk(clk), .rst(rst), .push(push), .pdata(pdata), .pop(pop),
    .qdata(qdata), .full(full), .empty(empty), .level(level),
    .head_r(x_head), .tail_r(x_tail), .level_r(x_level),
    .\mem[0] (x_mem0), .\mem[1] (x_mem1), .\mem[2] (x_mem2), .\mem[3] (x_mem3));
`else
  tempo_fifo #(.WIDTH(WIDTH), .DEPTH(DEPTH)) dut (
    .clk(clk), .rst(rst), .push(push), .pdata(pdata), .pop(pop),
    .qdata(qdata), .full(full), .empty(empty), .level(level));
`endif

  // reset for the first cycle only
  reg init = 1'b1;
  always @(posedge clk) begin init <= 1'b0; rst <= 1'b0; end
  always @(*) if (init) assume(rst);

  // reference model: level counter
  reg [2:0] m_level;
  wire eff_push = push & (!full | pop);
  wire eff_pop  = pop & !empty;
  always @(posedge clk) begin
    if (rst) m_level <= 0;
    else m_level <= m_level + {2'b0, eff_push} - {2'b0, eff_pop};
  end
  always @(*) if (!init) begin
    assert(level == m_level);
    assert(full  == (level == DEPTH));
    assert(empty == (level == 0));
    assert(level <= DEPTH);
  end

  // Ordering scoreboard (two-token method). The environment pushes the
  // symbolic value tokA at most once, tokB at most once and only after tokA,
  // and tokA != tokB. Then: tokB may never be popped before tokA has been,
  // and tokA is never popped twice.
  (* anyconst *) reg [WIDTH-1:0] tokA, tokB;
  reg seenA, seenB, outA;
  always @(*) assume(tokA != tokB);
  always @(*) if (!init) begin
    if (eff_push && pdata == tokA) assume(!seenA);
    if (eff_push && pdata == tokB) assume(seenA && !seenB);
  end
  always @(posedge clk) begin
    if (rst) begin seenA <= 0; seenB <= 0; outA <= 0; end
    else begin
      if (eff_push && pdata == tokA) seenA <= 1;
      if (eff_push && pdata == tokB) seenB <= 1;
      if (eff_pop && qdata == tokA) outA <= 1;
    end
  end
  always @(*) if (!init && eff_pop) begin
    if (qdata == tokB) assert(seenB && outA);   // B leaves only after A left
    if (qdata == tokA) assert(seenA && !outA);  // A leaves exactly once
  end

`ifdef EXPOSED
  // ---------------------------------------------------------------- Invariants
  // Everything in this section is ASSERTED (proven inductively together with the properties
  // above); nothing is assumed. They tie the scoreboard (seenA, seenB, outA) to the storage.
  // Slot s is "occupied" iff its distance from the head, (s - head) mod 4, is below the
  // level. Free slots hold stale words (the storage is not reset, and popped words stay in
  // place), so the invariants say nothing about them.
  wire [WIDTH*DEPTH-1:0] x_mem = {x_mem3, x_mem2, x_mem1, x_mem0};
  wire [2*DEPTH-1:0] sd;            // sd[2s +: 2]: distance of slot s from the head
  wire [DEPTH-1:0] occ, isA, isB;   // slot s is occupied (and holds tokA / holds tokB)
  genvar gs, gt;
  generate for (gs = 0; gs < DEPTH; gs = gs + 1) begin : g_slot
    wire [1:0] dist = gs[1:0] - x_head;
    assign sd[2*gs +: 2] = dist;
    assign occ[gs] = ({1'b0, dist} < x_level);
    assign isA[gs] = occ[gs] && (x_mem[WIDTH*gs +: WIDTH] == tokA);
    assign isB[gs] = occ[gs] && (x_mem[WIDTH*gs +: WIDTH] == tokB);
  end endgenerate

  always @(*) if (!init) begin
    // I1  pointers: the next write goes to the first free slot (to the head slot when full)
    assert(x_tail == x_head + x_level[1:0]);       // tail = head + level (mod DEPTH)
    // I2  tokA is in a slot exactly while it is in the FIFO, and in only one
    if (|isA)  assert(seenA && !outA);             // stored => pushed and not yet popped
    if (seenA && !outA) assert(|isA);              // pushed and not yet popped => stored
    assert((isA & (isA - 1'b1)) == {DEPTH{1'b0}}); // at most one occupied slot holds tokA
    if (outA)  assert(seenA);                      // popped => was pushed
    // I3  tokB is stored only after it was pushed
    if (|isB)  assert(seenB);
  end
  // I4  order: a stored tokB has either seen tokA leave, or tokA is stored closer to the head
  generate for (gs = 0; gs < DEPTH; gs = gs + 1) begin : g_ord
    wire [DEPTH-1:0] a_before;
    for (gt = 0; gt < DEPTH; gt = gt + 1) begin : g_t
      assign a_before[gt] = isA[gt] && (sd[2*gt +: 2] < sd[2*gs +: 2]);
    end
    always @(*) if (!init && isB[gs]) assert(outA || (|a_before));
  end endgenerate

  // ---------------------------------------------------------------------- Covers
  // Non-vacuity: the states the invariants are about are reachable under the assumptions
  // above (task cover). Position = distance from the head.
  reg a_in, b_in; reg [1:0] a_pos, b_pos; reg stale_a, stale_b;
  integer ci;
  always @(*) begin
    a_in = |isA; b_in = |isB; a_pos = 0; b_pos = 0; stale_a = 0; stale_b = 0;
    for (ci = 0; ci < DEPTH; ci = ci + 1) begin
      if (isA[ci]) a_pos = sd[2*ci +: 2];
      if (isB[ci]) b_pos = sd[2*ci +: 2];
      if (!occ[ci] && x_mem[WIDTH*ci +: WIDTH] == tokA) stale_a = 1;
      if (!occ[ci] && x_mem[WIDTH*ci +: WIDTH] == tokB) stale_b = 1;
    end
  end
  always @(*) if (!init) begin
    cover(a_in && b_in && a_pos == 0 && b_pos == 1);                 // A at the head, B right behind it
    cover(a_in && b_in && a_pos == 0 && b_pos == 3);                 // full: A at the head, B at the tail
    cover(a_in && b_in && a_pos == 1 && b_pos == 2);                 // A and B in the middle
    cover(isA[3] && isB[0]);                                         // both stored, B in the slot after the wrap
    cover(a_in && b_in && x_tail < x_head);                          // both stored, tail has wrapped past the head
    cover(a_in && !b_in && a_pos == 3);                              // A is the newest of four entries
    cover(eff_pop && qdata == tokA && b_in);                         // A leaves while B waits
    cover(eff_pop && qdata == tokB && outA);                         // B leaves after A
    cover(eff_pop && qdata == tokB && outA && x_level == 1);         // ... as the last entry
    cover(eff_pop && qdata == tokA && eff_push && pdata == tokB && x_level == DEPTH);  // full: A leaves, B takes its slot
    cover(eff_push && pdata == tokB && a_in);                        // B pushed while A is still stored
    cover(eff_push && pdata == tokB && outA);                        // B pushed after A left
    cover(push && full && !pop && pdata == tokA && !seenA);          // push of A into a full FIFO is dropped
    cover(push && pop && empty && pdata == tokA && !seenA);          // A pushed while popping an empty FIFO
    cover(eff_push && x_tail == DEPTH-1 && eff_pop && x_head == DEPTH-1);  // both pointers wrap in one cycle
    cover(outA && stale_a);                                          // a stale copy of A sits in a free slot
    cover(outA && seenB && stale_b);                                 // ... and of B (B has been popped)
    cover(seenB && outA && x_level == 0 && stale_a && stale_b);      // everything came and went, copies remain
  end
`endif
endmodule
