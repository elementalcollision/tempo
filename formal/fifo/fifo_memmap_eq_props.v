// Cross-check of the exposed flow of fifo.sby against the plain RTL (not a property of the FIFO).
// tempo_fifo_x is tempo_fifo as the prove/cover tasks read it (WIDTH=8, DEPTH=4, proc, the storage
// array turned into flip-flops by memory_map, `expose -dff`); tempo_fifo is the plain RTL as the
// bmc task reads it, with the storage kept as a memory array. Same inputs, free reset after the
// first cycle. The two storages start arbitrary and independent; the only words read while the FIFO
// is not empty were written after reset, so the visible outputs must be identical.
// formal/fifo/expose_equiv.ys covers `expose` itself; this covers memory_map against the array.
`default_nettype none
module fifo_memmap_eq_props (input wire clk);
  localparam WIDTH = 8;
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;
  reg rst, push, pop; reg [WIDTH-1:0] pdata;
  always @(*) begin rst = $anyseq; push = $anyseq; pop = $anyseq; pdata = $anyseq; end
  always @(*) if (init) assume(rst);
  wire [WIDTH-1:0] q_a, q_b; wire f_a, f_b, e_a, e_b; wire [2:0] l_a, l_b;
  wire [1:0] xh, xt; wire [2:0] xl; wire [WIDTH-1:0] m0, m1, m2, m3;
  tempo_fifo #(.WIDTH(WIDTH), .DEPTH(4)) plain (.clk(clk), .rst(rst), .push(push), .pdata(pdata), .pop(pop),
    .qdata(q_a), .full(f_a), .empty(e_a), .level(l_a));
  tempo_fifo_x mapped (.clk(clk), .rst(rst), .push(push), .pdata(pdata), .pop(pop),
    .qdata(q_b), .full(f_b), .empty(e_b), .level(l_b),
    .head_r(xh), .tail_r(xt), .level_r(xl), .\mem[0] (m0), .\mem[1] (m1), .\mem[2] (m2), .\mem[3] (m3));
  always @(*) if (!init) begin
    assert(l_a == l_b); assert(f_a == f_b); assert(e_a == e_b);
    if (!e_a) assert(q_a == q_b);
  end
  // non-vacuity: a full FIFO with a simultaneous push and pop, outputs still equal
  always @(*) if (!init) cover(l_a == 4 && q_a == q_b && push && pop);
endmodule
