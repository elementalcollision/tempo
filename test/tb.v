/* TEMPO cocotb testbench wrapper -- Tiny Tapeout template style.
 * See docs/spec/VERIFICATION.md layer L3/L5 and test/README.md.
 *
 * Instantiates the top-level DUT (info.yaml top_module) as `user_project`,
 * matching test/tb.gtkw's saved signal paths (tb.user_project.*). All pin
 * driving/observing is done from Python (test/tempo_tb/pins.py PinBus,
 * spi_host.py) via the boundary ports below -- never hierarchically, apart
 * from SpiHost(backdoor=True)'s program preload into tempo_mem's array and,
 * at gate level, tempo_tb/gl_init.py's flop initialisation.
 */
`default_nettype none
`timescale 1ns / 1ps

module tb ();

  // Dump the signals to a FST file (viewable with gtkwave/surfer via
  // test/tb.gtkw). Icarus selects FST format from the .fst extension.
  // `make NO_DUMP=yes` (test/Makefile) defines NO_DUMP and skips this: a
  // full-hierarchy FST of the gate-level netlist (every standard-cell net,
  // not just RTL registers) grows without bound on a long GATES=yes run
  // (docs/USB_BRINGUP.md; test_fw_usb_k_glitch_recovery's own two full
  // control transfers never finished a dumped GATES=yes run at multiple
  // GB and climbing) -- the dump is optional exactly because nothing here
  // needs it to determine pass/fail, only a human debugging a failure
  // with gtkwave/surfer does.
`ifndef NO_DUMP
  initial begin
    $dumpfile("tb.fst");
    $dumpvars(0, tb);
    #1;
  end
`endif

  // TT boundary ports, driven/observed from the cocotb test.
  reg        clk;
  reg        rst_n;
  reg        ena;
  // ui_in is split so that the SPI host driver (bits 2:0) and the user-pin
  // model (bits 7:3) own separate registers: two cocotb read-modify-writes
  // of one signal in the same timestep would clobber each other.
  reg        host_sck;
  reg        host_cs_n;
  reg        host_mosi;
  reg  [4:0] ui_user;
  wire [7:0] ui_in = {ui_user, host_mosi, host_cs_n, host_sck};
  reg  [7:0] uio_in;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;

  // IHP gate-level netlists (nl) have no power pins, so the instantiation is
  // identical for RTL and gate-level simulation.
  tt_um_elementalcollision_tempo user_project (
      .ui_in  (ui_in),    // Dedicated inputs
      .uo_out (uo_out),   // Dedicated outputs
      .uio_in (uio_in),   // IOs: input path
      .uio_out(uio_out),  // IOs: output path
      .uio_oe (uio_oe),   // IOs: enable path (1 = drive)
      .ena    (ena),      // enable -- goes high when the design is selected
      .clk    (clk),
      .rst_n  (rst_n)
  );

  // Equivalence recorder, `make REC=yes` (test/Makefile) only: logs every
  // change on the chip's boundary inputs and outputs (X/Z read as 0) and a
  // running hash of the outputs sampled at each rising clock edge, so that
  // two runs of the same tests (a harness or simulator change against its
  // baseline) can be compared with scripts/sim_equiv/compare.py. Passive:
  // it only reads the ports. +rec=<prefix> names <prefix>.in.log and
  // <prefix>.out.log (default "rec").
`ifdef TEMPO_REC
  function [7:0] rec_c8(input [7:0] v);
    integer i;
    begin
      for (i = 0; i < 8; i = i + 1) rec_c8[i] = (v[i] === 1'b1);
    end
  endfunction
  string     rec_prefix;
  integer    rec_in, rec_out;
  reg [63:0] rec_hash = 64'd0;
  initial begin
    if (!$value$plusargs("rec=%s", rec_prefix)) rec_prefix = "rec";
    rec_in  = $fopen({rec_prefix, ".in.log"}, "w");
    rec_out = $fopen({rec_prefix, ".out.log"}, "w");
  end
  always @(ui_in or uio_in or ena or rst_n)
    $fdisplay(rec_in, "%0t %h %h %b %b", $time, rec_c8(ui_in), rec_c8(uio_in),
              ena === 1'b1, rst_n === 1'b1);
  always @(uo_out or uio_out or uio_oe)
    $fdisplay(rec_out, "%0t %h %h %h", $time, rec_c8(uo_out), rec_c8(uio_out), rec_c8(uio_oe));
  always @(posedge clk)
    rec_hash <= (rec_hash * 64'd1099511628211) ^ {40'd0, rec_c8(uo_out), rec_c8(uio_out), rec_c8(uio_oe)};
  final begin
    $fdisplay(rec_out, "hash %h", rec_hash);
    $fclose(rec_in);
    $fclose(rec_out);
  end
`endif

endmodule
