// Formal wrapper for tempo_arb: mutual exclusion, core priority, bounded host wait.
`default_nettype none
module arb_props (input wire clk);
  localparam AW = 10;
  localparam STEAL = 16;
  reg rst = 1'b1;
  reg init = 1'b1;
  always @(posedge clk) begin init <= 0; rst <= 0; end
  always @(*) if (init) assume(rst);

  reg c_req, c_we, h_req, h_we; reg [3:0] c_be, h_be; reg [AW-1:0] c_addr, h_addr; reg [31:0] c_wdata, h_wdata;
  always @(*) begin
    c_req = $anyseq; c_we = $anyseq; c_be = $anyseq; c_addr = $anyseq; c_wdata = $anyseq;
    h_req = $anyseq; h_we = $anyseq; h_be = $anyseq; h_addr = $anyseq; h_wdata = $anyseq;
  end
  wire c_grant, h_grant, h_rvalid, m_en, m_we; wire [3:0] m_be; wire [AW-1:0] m_addr; wire [31:0] m_wdata;

  tempo_arb #(.AW(AW), .STEAL(STEAL)) dut (
    .clk(clk), .rst(rst),
    .c_req(c_req), .c_we(c_we), .c_be(c_be), .c_addr(c_addr), .c_wdata(c_wdata), .c_grant(c_grant),
    .h_req(h_req), .h_we(h_we), .h_be(h_be), .h_addr(h_addr), .h_wdata(h_wdata), .h_grant(h_grant), .h_rvalid(h_rvalid),
    .m_en(m_en), .m_we(m_we), .m_be(m_be), .m_addr(m_addr), .m_wdata(m_wdata));

  // host keeps requesting until granted (a well-behaved master)
  reg h_waiting; reg [5:0] wait_cnt;
  always @(posedge clk) begin
    if (rst) begin h_waiting <= 0; wait_cnt <= 0; end
    else begin
      if (h_req && !h_grant) begin h_waiting <= 1; wait_cnt <= wait_cnt + 1; end
      else begin h_waiting <= 0; wait_cnt <= 0; end
    end
  end
  always @(*) if (!init && h_waiting) assume(h_req);

  always @(*) if (!init) begin
    assert(!(c_grant && h_grant));                 // mutual exclusion
    assert(m_en == (c_grant | h_grant));
    if (c_grant) begin assert(m_addr == c_addr); assert(m_we == c_we); assert(m_wdata == c_wdata); assert(m_be == c_be); end
    if (h_grant) begin assert(m_addr == h_addr); assert(m_we == h_we); assert(m_wdata == h_wdata); assert(m_be == h_be); end
    if (c_req && !h_grant) assert(c_grant);        // core loses only to a steal
    assert(wait_cnt <= STEAL + 1);                 // bounded host wait
    if (h_req && !c_req) assert(h_grant);          // free slot goes to the host
    // ... and not before: the core keeps the port until the host has waited
    // STEAL cycles (ISA 1.3 "if none appears within 16 cycles, steals one slot";
    // mutation campaign arb_steal_early passed the bounds above alone)
    if (c_req && wait_cnt < STEAL) assert(c_grant);
  end
  // h_rvalid is exactly "a host read was granted last cycle" (arb_rvalid_on_write)
  reg past_valid, past_h_read;
  always @(posedge clk) begin
    past_valid  <= !rst;
    past_h_read <= h_grant & !h_we;
  end
  always @(*) if (!init && past_valid) assert(h_rvalid == past_h_read);
endmodule
