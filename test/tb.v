/* TEMPO cocotb testbench wrapper -- Tiny Tapeout template style.
 * See docs/spec/VERIFICATION.md layer L3/L5 and test/README.md.
 *
 * Instantiates the top-level DUT (info.yaml top_module) as `user_project`,
 * matching test/tb.gtkw's saved signal paths (tb.user_project.*). All pin
 * driving/observing is done from Python (test/tempo_tb/pins.py PinBus,
 * spi_host.py) via the boundary ports below -- never hierarchically.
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

endmodule
