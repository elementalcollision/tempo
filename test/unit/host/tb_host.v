// tb_host.v -- cocotb test harness for tempo_host.
//
// Instantiates tempo_host plus:
//   - a simple 1024x32 memory with an arbiter-like handshake: h_grant fires
//     `grant_delay` core-clock cycles after h_req asserts (0 = same-cycle
//     grant; cocotb pokes `grant_delay` before a transfer to emulate the
//     STEAL=16 path, up to 17 cycles per HOST.md's "at most 16+1 cycles").
//     h_rvalid/mem_rdata follow the tempo_arb contract: registered one cycle
//     after grant.
//   - a 4-entry POP stub queue so successive POPs return distinct data
//     (a plain static stub could not exercise the pop-advances-the-data
//     path); cocotb preloads pop_fifo_mem[] and c2h_level before a POP test.
//   - plain stub registers for every other status/FIFO input, driven
//     directly by cocotb.
//
// This is a testbench, not synthesizable RTL: initial blocks are normal here
// (waveform dump only); clk/rst are driven from the cocotb side.

`default_nettype none
`timescale 1ns/1ps

module tb_host;

  reg clk;
  reg rst;

  // ---- SPI pads ----
  reg  sck;
  reg  cs_n;
  reg  mosi;
  wire miso;

  // ---- memory master ----
  wire        h_req;
  wire        h_we;
  wire [3:0]  h_be;
  wire [9:0]  h_addr;
  wire [31:0] h_wdata;
  wire        h_grant;
  wire        h_rvalid;
  wire [31:0] mem_rdata;

  // ---- core control ----
  wire [1:0]  run;
  wire [1:0]  step;
  wire [1:0]  treset;
  wire [1:0]  resume;
  wire [9:0]  pc_init_1;
  wire [1:0]  pc_we;
  wire [9:0]  pc_wdata;
  wire        illegal_clr;
  wire        time_rst;
  reg  [1:0]  halted;
  reg  [15:0] haltcode;
  reg  [19:0] pc_dbg;
  reg         illegal;
  wire        dbg_tid;
  wire [2:0]  dbg_ridx;
  reg  [31:0] dbg_rdata;

  // ---- status inputs ----
  reg  [31:0] time_q;
  reg  [23:0] pins_q;
  reg  [15:0] pout_q;
  reg  [15:0] pcfg_q;
  reg  [1:0]  late_q;
  reg  [7:0]  flags_q;
  reg  [7:0]  sig_q;
  reg  [2:0]  h2c_level;
  reg  [2:0]  c2h_level;
  reg         h2c_ovf;
  wire        h2c_ovf_clr;
  reg         irq;

  // ---- FIFO access ----
  wire        h_push;
  wire [31:0] h_push_data;
  reg         h_push_ok;
  wire        h_pop;
  wire [31:0] h_pop_data;
  wire [7:0]  flags_clr;
  wire [9:0]  irq_mask;

  wire        rd_underrun;

  // =========================================================================
  // programmable arbiter + 4KB memory model
  // =========================================================================
  reg [7:0] grant_delay; // cocotb sets this (0 or up to 17) before a transfer
  reg [7:0] req_cnt;

  wire grant_now = h_req && (req_cnt >= grant_delay);
  assign h_grant = grant_now;

  reg [31:0] mem [0:1023];

  reg        h_rvalid_r;
  reg [31:0] mem_rdata_r;
  assign h_rvalid  = h_rvalid_r;
  assign mem_rdata = mem_rdata_r;

  always @(posedge clk) begin
    if (rst) begin
      req_cnt     <= 8'd0;
      h_rvalid_r  <= 1'b0;
      mem_rdata_r <= 32'd0;
    end else begin
      h_rvalid_r <= 1'b0;
      if (h_req) begin
        if (grant_now) begin
          req_cnt <= 8'd0;
          if (h_we) begin
            if (h_be[0]) mem[h_addr][7:0]   <= h_wdata[7:0];
            if (h_be[1]) mem[h_addr][15:8]  <= h_wdata[15:8];
            if (h_be[2]) mem[h_addr][23:16] <= h_wdata[23:16];
            if (h_be[3]) mem[h_addr][31:24] <= h_wdata[31:24];
          end else begin
            h_rvalid_r  <= 1'b1;
            mem_rdata_r <= mem[h_addr];
          end
        end else begin
          req_cnt <= req_cnt + 8'd1;
        end
      end else begin
        req_cnt <= 8'd0;
      end
    end
  end

  // =========================================================================
  // POP stub queue: 4 preloaded words, advances one entry per h_pop pulse
  // =========================================================================
  reg [31:0] pop_fifo_mem [0:3];
  reg [1:0]  pop_fifo_rdptr;
  assign h_pop_data = pop_fifo_mem[pop_fifo_rdptr];

  always @(posedge clk) begin
    if (rst)        pop_fifo_rdptr <= 2'd0;
    else if (h_pop) pop_fifo_rdptr <= pop_fifo_rdptr + 2'd1;
  end

  // =========================================================================
  // DUT
  // =========================================================================
  tempo_host dut (
      .clk(clk), .rst(rst),
      .sck_i(sck), .cs_n_i(cs_n), .mosi_i(mosi), .miso_o(miso),
      .h_req(h_req), .h_we(h_we), .h_be(h_be), .h_addr(h_addr), .h_wdata(h_wdata),
      .h_grant(h_grant), .h_rvalid(h_rvalid), .mem_rdata(mem_rdata),
      .run(run), .step(step), .treset(treset), .resume(resume), .pc_init_1(pc_init_1),
      .pc_we(pc_we), .pc_wdata(pc_wdata), .illegal_clr(illegal_clr), .time_rst(time_rst),
      .halted(halted), .haltcode(haltcode), .pc_dbg(pc_dbg), .illegal(illegal),
      .dbg_tid(dbg_tid), .dbg_ridx(dbg_ridx), .dbg_rdata(dbg_rdata),
      .time_q(time_q), .pins_q(pins_q), .pout_q(pout_q), .pcfg_q(pcfg_q), .late_q(late_q),
      .flags_q(flags_q), .sig_q(sig_q), .h2c_level(h2c_level), .c2h_level(c2h_level),
      .h2c_ovf(h2c_ovf), .h2c_ovf_clr(h2c_ovf_clr), .irq(irq),
      .h_push(h_push), .h_push_data(h_push_data), .h_push_ok(h_push_ok),
      .h_pop(h_pop), .h_pop_data(h_pop_data), .flags_clr(flags_clr), .irq_mask(irq_mask),
      .rd_underrun(rd_underrun)
  );

  initial begin
    if ($test$plusargs("DUMP")) begin
      $dumpfile("tb_host.vcd");
      $dumpvars(0, tb_host);
    end
  end

endmodule
