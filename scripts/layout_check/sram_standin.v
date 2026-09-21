// Equivalence stand-in for the IHP SRAM macro (used by netlist_equiv.sh):
// every SRAM input is captured in a named register, so its logic cone is a
// compare point, and A_DOUT comes from a named register, a cut point shared by
// both netlists.
module RM_IHPSG13_1P_1024x32_c2_bm_bist (
    input A_CLK, input A_MEN, input A_WEN, input A_REN, input [9:0] A_ADDR,
    input [31:0] A_DIN, input A_DLY, output [31:0] A_DOUT, input [31:0] A_BM,
    input A_BIST_CLK, input A_BIST_EN, input A_BIST_MEN, input A_BIST_WEN,
    input A_BIST_REN, input [9:0] A_BIST_ADDR, input [31:0] A_BIST_DIN, input [31:0] A_BIST_BM);
  (* keep *) reg [31:0] sq_dout;
  (* keep *) reg [3:0] sq_ctl; (* keep *) reg [9:0] sq_addr; (* keep *) reg [31:0] sq_din; (* keep *) reg [31:0] sq_bm;
  (* keep *) reg [4:0] sq_bctl; (* keep *) reg [9:0] sq_baddr; (* keep *) reg [31:0] sq_bdin; (* keep *) reg [31:0] sq_bbm;
  (* keep *) reg sq_bclk;
  always @(posedge A_CLK) begin
    sq_ctl <= {A_MEN, A_WEN, A_REN, A_DLY}; sq_addr <= A_ADDR; sq_din <= A_DIN; sq_bm <= A_BM;
    sq_bctl <= {A_BIST_EN, A_BIST_MEN, A_BIST_WEN, A_BIST_REN, 1'b0}; sq_baddr <= A_BIST_ADDR;
    sq_bdin <= A_BIST_DIN; sq_bbm <= A_BIST_BM; sq_bclk <= A_BIST_CLK;
    sq_dout <= sq_dout ^ A_DIN;
  end
  assign A_DOUT = sq_dout;
endmodule
