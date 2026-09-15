// syn/dummy/dummy_top.v
//
// Minimal, self-contained (no SRAM/blackbox) design used to prove that
// syn/synth_cmos5l.sh + syn/report.py work end to end, and that the
// FPGA flow in syn/fpga/build_ice40.sh can drive a design through the
// tt_fpga_top wrapper, before the real TEMPO RTL exists.
//
// It follows the standard Tiny Tapeout tt_um_* port list so it can stand
// in for the real top module in both flows:
//   TOP=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/synth_cmos5l.sh
//   TOP_MODULE=dummy_top SRC_OVERRIDE=syn/dummy/dummy_top.v syn/fpga/build_ice40.sh
//
// Deliberately hierarchical (two counter instances feeding a bank of 2:1
// muxes) so the per-module rollup in report.py, and the LibreLane-style
// mux2 techmap in synth_cmos5l.ys, both have something real to show.
// dummy_top is declared first so its name matches the filename, per the
// lint tool's DECLFILENAME convention.
`default_nettype none

module dummy_top (
    input  wire [7:0] ui_in,   // Dedicated inputs
    output wire [7:0] uo_out,  // Dedicated outputs
    input  wire [7:0] uio_in,  // IOs: Input path
    output wire [7:0] uio_out, // IOs: Output path
    output wire [7:0] uio_oe,  // IOs: Enable path (active high: 0=input, 1=output)
    input  wire        ena,    // always 1 when the design is powered, so
                                // check for this to see whether you're
                                // paused (ena=0) or running (ena=1)
    input  wire        clk,    // clock
    input  wire        rst_n   // reset_n - low to reset
);

  wire       en_count = ui_in[0];
  wire       sel_mode = ui_in[1];
  wire [7:0] count_a;
  wire [7:0] count_b;
  wire [7:0] muxed;

  dummy_counter #(.WIDTH(8)) u_count_a (
      .clk  (clk),
      .rst_n(rst_n),
      .en   (en_count),
      .count(count_a)
  );

  dummy_counter #(.WIDTH(8)) u_count_b (
      .clk  (clk),
      .rst_n(rst_n),
      .en   (en_count & sel_mode),
      .count(count_b)
  );

  genvar i;
  generate
    for (i = 0; i < 8; i = i + 1) begin : g_mux
      dummy_mux2 u_mux (
          .sel(sel_mode),
          .a  (count_a[i]),
          .b  (count_b[i]),
          .y  (muxed[i])
      );
    end
  endgenerate

  assign uo_out  = muxed;
  assign uio_out = 8'h00;
  assign uio_oe  = 8'h00;

  // Standard TT idiom: fold genuinely-unused signals into a single wire.
  // A leading underscore keeps the lint pass quiet about this net specifically.
  wire _unused = &{ena, uio_in, ui_in[7:2], 1'b0};

endmodule

// Two more modules share this file so a single SRC_OVERRIDE=<this file>
// entry is enough to exercise the whole hierarchy (see header comment).
// The lint tool otherwise expects one module per file matching the
// filename; scope that check off for these two on purpose.
/* verilator lint_off DECLFILENAME */
module dummy_counter #(
    parameter WIDTH = 8
) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             en,
    output reg  [WIDTH-1:0] count
);
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n)
      count <= {WIDTH{1'b0}};
    else if (en)
      count <= count + 1'b1;
  end
endmodule

module dummy_mux2 (
    input  wire sel,
    input  wire a,
    input  wire b,
    output wire y
);
  assign y = sel ? a : b;
endmodule
/* verilator lint_on DECLFILENAME */
