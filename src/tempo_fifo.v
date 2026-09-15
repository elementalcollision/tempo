/*
 * tempo_fifo — generic synchronous FIFO with registered storage and a fill-level output.
 * See docs/spec/ARCH.md §1 (file map) and the TEMPO RTL task brief.
 * Copyright (c) 2026 Dave Graham. SPDX-License-Identifier: Apache-2.0
 *
 * Semantics:
 *   - Synchronous, active-high reset. All storage is registered (no latches).
 *   - `qdata` always shows the current head entry combinationally.
 *   - Simultaneous push and pop are both honoured whenever the FIFO is not
 *     empty (level unchanged: one entry leaves from the head, one enters at
 *     the tail).
 *   - A push into a FULL fifo is honoured too, but only if `pop` is asserted
 *     in the same cycle (the pop frees the slot the push consumes) -- net
 *     level unchanged. A push into a full fifo with no simultaneous pop is
 *     ignored (dropped).
 *   - A pop from an EMPTY fifo is always ignored (there is no head entry to
 *     remove); this holds even if `push` is asserted in the same cycle --
 *     the newly pushed word is not visible at `qdata` until the next cycle.
 */
`default_nettype none

module tempo_fifo #(
  parameter WIDTH = 32,
  parameter DEPTH = 4
) (
  input  wire                         clk,
  input  wire                         rst,
  input  wire                         push,
  input  wire [WIDTH-1:0]             pdata,
  input  wire                         pop,
  output wire [WIDTH-1:0]             qdata,
  output wire                         full,
  output wire                         empty,
  output wire [$clog2(DEPTH+1)-1:0]   level
);

  localparam LEVELW = $clog2(DEPTH+1);
  // Pointer width: at least 1 bit even for DEPTH==1 (an all-zero-width reg
  // would not elaborate). DEPTH==4 (the only depth this project uses) gives
  // the "2-bit pointers + count" shape called out in the design brief.
  localparam PTRW = (DEPTH < 2) ? 1 : $clog2(DEPTH);
  // Unsized here and sliced to PTRW bits at each use (below) so pointer-vs-
  // last-index compares are exactly PTRW bits wide on both sides.
  localparam PTR_LAST = DEPTH - 1;

  reg [WIDTH-1:0]  mem [0:DEPTH-1];
  reg [PTRW-1:0]   head_r, tail_r;
  reg [LEVELW-1:0] level_r;

  assign full  = (level_r == DEPTH);
  assign empty = (level_r == {LEVELW{1'b0}});
  assign level = level_r;
  assign qdata = mem[head_r];

  // Accept decisions: a push is accepted unless the fifo is full without a
  // simultaneous pop; a pop is accepted unless the fifo is currently empty.
  wire do_push = push & (~full | pop);
  wire do_pop  = pop  & ~empty;

  always @(posedge clk) begin
    if (rst) begin
      head_r  <= {PTRW{1'b0}};
      tail_r  <= {PTRW{1'b0}};
      level_r <= {LEVELW{1'b0}};
    end else begin
      if (do_push) begin
        mem[tail_r] <= pdata;
        tail_r      <= (tail_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : tail_r + 1'b1;
      end
      if (do_pop) begin
        head_r <= (head_r == PTR_LAST[PTRW-1:0]) ? {PTRW{1'b0}} : head_r + 1'b1;
      end
      case ({do_push, do_pop})
        2'b10:   level_r <= level_r + 1'b1;
        2'b01:   level_r <= level_r - 1'b1;
        default: level_r <= level_r; // 00 (no change) or 11 (one in, one out)
      endcase
    end
  end

endmodule
