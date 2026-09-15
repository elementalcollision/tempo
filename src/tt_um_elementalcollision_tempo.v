/*
 * TEMPO — timed-I/O protocol emulator (Jane Street ASIC competition entry)
 * Tiny Tapeout wrapper. See docs/spec/ARCH.md section 11 for the pin map.
 * Copyright (c) 2026 Dave Graham
 * SPDX-License-Identifier: Apache-2.0
 */
`default_nettype none

module tt_um_elementalcollision_tempo (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  // Reset synchronizer: rst_n is an ordinary pad input on Tiny Tapeout.
  reg [1:0] rst_sync;
  always @(posedge clk) begin
    rst_sync <= {rst_sync[0], ~rst_n};
  end
  wire rst = rst_sync[1] | ~rst_n;   // assert immediately, release synchronously

  wire       host_miso;
  wire       irq;
  wire [15:0] pin_drive;
  wire [7:0] uio_oe_q;
  wire [7:0] uio_out_q;

  tempo_top #(
`ifdef TEMPO_MEM_IHP
      .MEM_IMPL("ihp")
`else
      .MEM_IMPL("generic")
`endif
  ) u_top (
      .clk       (clk),
      .rst       (rst),
      .host_sck  (ui_in[0]),
      .host_cs_n (ui_in[1]),
      .host_mosi (ui_in[2]),
      .host_miso (host_miso),
      .irq       (irq),
      .ui_in     (ui_in),
      .uio_in    (uio_in),
      .pin_drive (pin_drive),
      .uio_out_q (uio_out_q),
      .uio_oe_q  (uio_oe_q)
  );

  assign uo_out  = {pin_drive[15:10], irq, host_miso};
  assign uio_out = uio_out_q;
  assign uio_oe  = uio_oe_q;

  // pin_drive[7:0] reach the pads through uio_out_q/uio_oe_q (open-drain aware);
  // pin_drive[9:8] are the host-owned uo_out[1:0] positions.
  wire _unused = &{ena, pin_drive[9:0], 1'b0};

endmodule
