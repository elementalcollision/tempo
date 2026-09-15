// tb_ser.v -- cocotb test harness for tempo_ser_block.
//
// tempo_ser_block (unlike tempo_tio) does not own TIME -- it takes time_q
// as an input, generated elsewhere in the real system by tempo_tio. This
// harness supplies that missing piece: a free-running 32-bit counter
// incrementing every cycle from 0 on reset (ISA.md sec 1.5), plus a
// `pins_q` input the Python testbench drives directly to model the pad
// values a protocol peer would present. All tempo_ser_block unit-bus ports
// and outputs are passed straight through so cocotb can drive/observe them
// hierarchically (dut.<port>.value).
`default_nettype none
`include "tempo_defs.vh"

module tb_ser (
  input  wire        clk,
  input  wire        rst,

  input  wire [23:0] pins_q,
  output reg  [31:0] time_q,

  input  wire        u_req,
  input  wire        u_first,
  input  wire [5:0]  u_op,
  input  wire        u_f,
  input  wire        u_tid,
  input  wire [31:0] u_a,
  input  wire [31:0] u_b,
  input  wire [15:0] u_imm,
  input  wire [2:0]  u_sub,
  output wire        u_done,
  output wire [31:0] u_rd,
  output wire        u_flag,
  output wire        u_flag_we,

  output wire [15:0] ovr_mask,
  output wire [15:0] ovr_val
);

  always @(posedge clk) begin
    if (rst) time_q <= 32'd0;
    else     time_q <= time_q + 32'd1;
  end

  tempo_ser_block dut (
    .clk(clk), .rst(rst), .time_q(time_q), .pins_q(pins_q),
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
    .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_sub(u_sub),
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we),
    .ovr_mask(ovr_mask), .ovr_val(ovr_val)
  );

endmodule
