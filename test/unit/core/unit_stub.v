/*
 * unit_stub — test-only stand-in for the real tempo_tio/ser_block/
 * crc_block/sys units (test/unit/core). Responds generically to any
 * u_req regardless of opcode. NOT part of src/ and not covered by the
 * mandated lint commands.
 *
 * cocotb drives the response hierarchically:
 *   dut.u_stub.stub_rd.value      = <32-bit u_rd to return on completion>
 *   dut.u_stub.stub_flag.value    = <u_flag to return on completion>
 *   dut.u_stub.stub_flag_we.value = <u_flag_we to return on completion>
 *   dut.u_stub.stall_count.value  = <N: number of done=0 responses before
 *                                    done=1, i.e. attempt N+1 completes>
 */
`default_nettype none

module unit_stub (
    input  wire        clk,
    input  wire        rst,
    input  wire        u_req,
    input  wire        u_first,
    input  wire [5:0]  u_op,
    input  wire        u_f,
    input  wire        u_tid,
    input  wire [31:0] u_a,
    input  wire [31:0] u_b,
    input  wire [15:0] u_imm,
    input  wire [2:0]  u_sub,
    input  wire        u_rs_zero,
    output wire        u_done,
    output wire [31:0] u_rd,
    output wire        u_flag,
    output wire        u_flag_we
);

  reg [31:0] stub_rd;
  reg        stub_flag;
  reg        stub_flag_we;
  reg [31:0] stall_count;

  initial begin
    stub_rd      = 32'b0;
    stub_flag    = 1'b0;
    stub_flag_we = 1'b0;
    stall_count  = 32'b0;
  end

  // cnt_now = attempt number of *this* cycle's request (1 on u_first,
  // incrementing on every re-issue); done once cnt_now exceeds
  // stall_count, so stall_count=N takes exactly N+1 attempts.
  reg  [31:0] cnt_r;
  wire [31:0] cnt_now = u_first ? 32'd1 : (cnt_r + 32'd1);

  always @(posedge clk) begin
    if (rst) cnt_r <= 32'd0;
    else if (u_req) cnt_r <= cnt_now;
  end

  assign u_done    = u_req && (cnt_now > stall_count);
  assign u_rd      = stub_rd;
  assign u_flag    = stub_flag;
  assign u_flag_we = stub_flag_we;

  wire _unused = &{u_op, u_f, u_tid, u_a, u_b, u_imm, u_sub, u_rs_zero, 1'b0};

endmodule
