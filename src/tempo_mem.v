/*
 * tempo_mem — memory wrapper behind tempo_arb. See docs/spec/ARCH.md
 * section 4. IMPL="generic" (sim/FPGA, inferred BRAM) and "dff" (same,
 * used with a reduced AW as a fallback) share one implementation; IMPL=
 * "ihp" instantiates the IHP SG13 1024x32 macro instead.
 *
 * rdata is registered and holds its value until the next enabled read in
 * every IMPL: the "generic"/"dff" path only updates it when (en && !we),
 * and the "ihp" macro's A_DOUT (see test/models/RM_IHPSG13_1P_core_
 * behavioral_bm_bist.v) only updates on A_REN, which is wired to
 * (en && !we) as well -- a write never disturbs rdata.
 */
`default_nettype none

module tempo_mem #(
    parameter AW   = 10,
    parameter IMPL = "generic"
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          en,
    input  wire          we,
    input  wire [3:0]    be,
    input  wire [AW-1:0] addr,
    input  wire [31:0]   wdata,
    output wire [31:0]   rdata
);

  // "generic"/"dff" storage, declared unconditionally (not inside
  // `generate`) so its hierarchical path is simply <instance>.mem, e.g.
  // `dut.u_mem.mem`, for testbenches that preload it (test/unit/core).
  // For IMPL="ihp" these two are provably unread/unwritten (the block
  // below that drives them does not elaborate) and are expected to be
  // swept away by synthesis `opt`; tempo_core does not instantiate
  // tempo_mem, so this has no bearing on the tempo_core-rooted yosys
  // cell-count check, and the mandated verilator lint command elaborates
  // tempo_mem at its default parameter (IMPL="generic"), so that path is
  // never linted unused either way.
  //
  // The array itself is never reset -- BRAM inference requires that (a
  // per-word synchronous reset of 2**AW words is not how any BRAM or real
  // SRAM works), and a real SRAM macro has no bulk reset either; only the
  // registered read-data output resets. See docs/spec/NOTES-core.md.
  reg [31:0] mem [0:(1<<AW)-1];
  reg [31:0] rdata_r;

  generate
    if (IMPL == "ihp") begin : g_ihp
      // ---------------------------------------------------------------
      // IHP SG13 1024x32 single-port SRAM macro.
      // ---------------------------------------------------------------
      wire [9:0] sram_addr;
      if (AW == 10) begin : g_addr_eq
        assign sram_addr = addr;
      end else if (AW < 10) begin : g_addr_lt
        assign sram_addr = {{(10 - AW){1'b0}}, addr};
      end else begin : g_addr_gt
        assign sram_addr = addr[9:0];
      end

      wire [31:0] bm = {{8{be[3]}}, {8{be[2]}}, {8{be[1]}}, {8{be[0]}}};

      RM_IHPSG13_1P_1024x32_c2_bm_bist u_sram (
          .A_CLK       (clk),
          .A_MEN       (1'b1),
          .A_WEN       (we & en),
          .A_REN       (en & !we),
          .A_ADDR      (sram_addr),
          .A_DIN       (wdata),
          .A_DLY       (1'b1),
          .A_DOUT      (rdata),
          .A_BM        (bm),
          .A_BIST_CLK  (1'b0),
          .A_BIST_EN   (1'b0),
          .A_BIST_MEN  (1'b0),
          .A_BIST_WEN  (1'b0),
          .A_BIST_REN  (1'b0),
          .A_BIST_ADDR (10'b0),
          .A_BIST_DIN  (32'b0),
          .A_BIST_BM   (32'b0)
      );
    end else begin : g_generic
`ifndef SYNTHESIS
      // Simulation/FPGA model only: start from all-zero contents so that a
      // program reading a never-written word gets 0 (as the ISS models) rather
      // than X. Real SRAM powers up with random contents; firmware must not
      // rely on this. Yosys treats this as a memory init (fine for BRAM).
      integer init_i;
      initial begin
        for (init_i = 0; init_i < (1 << AW); init_i = init_i + 1) mem[init_i] = 32'd0;
      end
`endif
      always @(posedge clk) begin
        if (en && we) begin
          if (be[0]) mem[addr][7:0]   <= wdata[7:0];
          if (be[1]) mem[addr][15:8]  <= wdata[15:8];
          if (be[2]) mem[addr][23:16] <= wdata[23:16];
          if (be[3]) mem[addr][31:24] <= wdata[31:24];
        end
      end

      always @(posedge clk) begin
        if (rst) rdata_r <= 32'b0;
        else if (en && !we) rdata_r <= mem[addr];
      end

      assign rdata = rdata_r;
    end
  endgenerate

endmodule
