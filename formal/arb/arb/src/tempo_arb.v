/*
 * tempo_arb — single-port memory arbiter: core vs. host, with a 16-cycle
 * (STEAL) host steal guarantee. See docs/spec/ARCH.md section 4.
 *
 * Priority: the core wins whenever both request, unless the host has been
 * requesting for >= STEAL consecutive cycles without being granted, in
 * which case the host steals exactly one slot (ISA.md 1.3: "steals one
 * slot"); once granted, the wait counter clears, so the core reclaims
 * priority immediately afterwards and the host must accrue another STEAL
 * cycles of waiting to steal again.
 */
`default_nettype none

// tempo_core/tempo_alu, tempo_arb and tempo_mem are siblings under
// tempo_top.v (not part of the mandated 4-file lint invocation), so a
// per-file lint run finds three unrelated top-level modules by design.
// verilator lint_off MULTITOP
module tempo_arb #(
    parameter AW    = 10,
    parameter STEAL = 16
) (
    input  wire        clk,
    input  wire        rst,
    // core (higher priority unless host has waited STEAL cycles)
    input  wire         c_req,
    input  wire         c_we,
    input  wire [3:0]   c_be,
    input  wire [AW-1:0] c_addr,
    input  wire [31:0]  c_wdata,
    output wire         c_grant,
    // host
    input  wire         h_req,
    input  wire         h_we,
    input  wire [3:0]   h_be,
    input  wire [AW-1:0] h_addr,
    input  wire [31:0]  h_wdata,
    output wire         h_grant,  // same cycle; rdata valid next cycle
    output reg          h_rvalid, // registered h_grant & !h_we
    // memory
    output wire         m_en,
    output wire         m_we,
    output wire [3:0]   m_be,
    output wire [AW-1:0] m_addr,
    output wire [31:0]  m_wdata
);

  // Consecutive cycles the host has requested without being granted.
  // The count never exceeds STEAL (at STEAL the host is granted and the
  // counter clears), so $clog2(STEAL+1) bits suffice.
  localparam CW = (STEAL < 1) ? 1 : $clog2(STEAL + 1);
  reg [CW-1:0] steal_cnt;
  wire         steal = (steal_cnt >= STEAL[CW-1:0]);

  assign h_grant = h_req & (!c_req | steal);
  assign c_grant = c_req & !h_grant;

  always @(posedge clk) begin
    if (rst) steal_cnt <= {CW{1'b0}};
    else if (h_req && !h_grant) steal_cnt <= steal_cnt + {{(CW-1){1'b0}}, 1'b1};
    else steal_cnt <= {CW{1'b0}};
  end

  always @(posedge clk) begin
    if (rst) h_rvalid <= 1'b0;
    else h_rvalid <= h_grant & !h_we;
  end

  assign m_en    = c_grant | h_grant;
  assign m_we    = h_grant ? h_we    : c_we;
  assign m_be    = h_grant ? h_be    : c_be;
  assign m_addr  = h_grant ? h_addr  : c_addr;
  assign m_wdata = h_grant ? h_wdata : c_wdata;

endmodule
