// Formal wrapper for tempo_fifo (DEPTH=4, WIDTH=8 to keep the solver fast).
// Properties: level tracks pushes/pops; never over/underflow; FIFO ordering via
// a two-token scoreboard (classic "any two values keep their order" trick).
`default_nettype none
module fifo_props (input wire clk);
  localparam DEPTH = 4;
  localparam WIDTH = 8;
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

  tempo_fifo #(.WIDTH(WIDTH), .DEPTH(DEPTH)) dut (
    .clk(clk), .rst(rst), .push(push), .pdata(pdata), .pop(pop),
    .qdata(qdata), .full(full), .empty(empty), .level(level));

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
endmodule
