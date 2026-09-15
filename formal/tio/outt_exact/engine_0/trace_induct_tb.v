`ifndef VERILATOR
module testbench;
  reg [4095:0] vcdfile;
  reg clock;
`else
module testbench(input clock, output reg genclock);
  initial genclock = 1;
`endif
  reg genclock = 1;
  reg [31:0] cycle = 0;
  wire [0:0] PI_clk = clock;
  outt_props UUT (
    .clk(PI_clk)
  );
`ifndef VERILATOR
  initial begin
    if ($value$plusargs("vcd=%s", vcdfile)) begin
      $dumpfile(vcdfile);
      $dumpvars(0, testbench);
    end
    #5 clock = 0;
    while (genclock) begin
      #5 clock = 0;
      #5 clock = 1;
    end
  end
`endif
  initial begin
`ifndef VERILATOR
    #1;
`endif
    UUT.before = 16'b1111100010101110;
    UUT.dut.dir_q = 8'b00000000;
    UUT.dut.od_q = 8'b00000000;
    UUT.dut.pins_prev = 24'b000000000000000000000000;
    UUT.dut.pout_r = 16'b1100000001110001;
    UUT.dut.\thr[0] .int_armed_q = 1'b0;
    UUT.dut.\thr[0] .int_ready_q = 1'b0;
    UUT.dut.\thr[0] .int_t_q = 32'b10000000000000000000000000000000;
    UUT.dut.\thr[0] .int_val_q = 24'b000000000000000000000000;
    UUT.dut.\thr[0] .late_r = 1'b0;
    UUT.dut.\thr[0] .toq_cnt_q = 2'b11;
    UUT.dut.\thr[0] .w_cond_q = 2'b00;
    UUT.dut.\thr[0] .w_en_q = 1'b0;
    UUT.dut.\thr[0] .w_evt_r = 32'b00000000000000000000000000000000;
    UUT.dut.\thr[0] .w_overrun_r = 1'b0;
    UUT.dut.\thr[0] .w_pending_r = 1'b0;
    UUT.dut.\thr[0] .w_pin_q = 5'b00000;
    UUT.dut.\thr[1] .int_armed_q = 1'b0;
    UUT.dut.\thr[1] .int_ready_q = 1'b0;
    UUT.dut.\thr[1] .int_t_q = 32'b10000000000000000000000000000000;
    UUT.dut.\thr[1] .int_val_q = 24'b000000000000000000000000;
    UUT.dut.\thr[1] .late_r = 1'b0;
    UUT.dut.\thr[1] .toq_cnt_q = 2'b11;
    UUT.dut.\thr[1] .w_cond_q = 2'b00;
    UUT.dut.\thr[1] .w_en_q = 1'b0;
    UUT.dut.\thr[1] .w_evt_r = 32'b00000000000000000000000000000000;
    UUT.dut.\thr[1] .w_overrun_r = 1'b0;
    UUT.dut.\thr[1] .w_pending_r = 1'b0;
    UUT.dut.\thr[1] .w_pin_q = 5'b00000;
    UUT.dut.time_q = 32'b10110001111111111111111111101100;
    UUT.dut.ui_sync0 = 8'b00000000;
    UUT.dut.ui_sync1 = 8'b00000000;
    UUT.dut.uio_sync0 = 8'b00000000;
    UUT.dut.uio_sync1 = 8'b00000000;
    UUT.expect_val = 16'b1101001100100001;
    UUT.init = 1'b0;
    UUT.tracked = 1'b1;
    UUT.MASK = 16'b1100000000100001;
    UUT.T = 32'b01010110000001010001110000000000;
    UUT.VAL = 16'b0001001100100000;
    UUT.dut.\thr[0] .toq_mask_q[1'b1] = 16'b0100101100000001;
    UUT.dut.\thr[0] .toq_mask_q[1'b0] = 16'b1001010011111111;
    UUT.dut.\thr[0] .toq_t_q[1'b0] = 32'b10110001111111111111111111111110;
    UUT.dut.\thr[0] .toq_t_q[1'b1] = 32'b00110100000000000001000010100011;
    UUT.dut.\thr[0] .toq_val_q[1'b1] = 16'b1100010001110000;
    UUT.dut.\thr[0] .toq_val_q[1'b0] = 16'b1100010001110001;
    UUT.dut.\thr[1] .toq_mask_q[1'b1] = 16'b0010011110000100;
    UUT.dut.\thr[1] .toq_mask_q[1'b0] = 16'b0010011110000100;
    UUT.dut.\thr[1] .toq_t_q[1'b0] = 32'b10110001111111111111111111111100;
    UUT.dut.\thr[1] .toq_t_q[1'b1] = 32'b10010001111111111111111111111111;
    UUT.dut.\thr[1] .toq_val_q[1'b1] = 16'b1000110001011011;
    UUT.dut.\thr[1] .toq_val_q[1'b0] = 16'b1000110001011011;

    // state 0
  end
  always @(posedge clock) begin
    // state 1
    if (cycle == 0) begin
    end

    // state 2
    if (cycle == 1) begin
    end

    // state 3
    if (cycle == 2) begin
    end

    // state 4
    if (cycle == 3) begin
    end

    // state 5
    if (cycle == 4) begin
    end

    // state 6
    if (cycle == 5) begin
    end

    // state 7
    if (cycle == 6) begin
    end

    // state 8
    if (cycle == 7) begin
    end

    // state 9
    if (cycle == 8) begin
    end

    // state 10
    if (cycle == 9) begin
    end

    // state 11
    if (cycle == 10) begin
    end

    // state 12
    if (cycle == 11) begin
    end

    // state 13
    if (cycle == 12) begin
    end

    // state 14
    if (cycle == 13) begin
    end

    // state 15
    if (cycle == 14) begin
    end

    // state 16
    if (cycle == 15) begin
    end

    // state 17
    if (cycle == 16) begin
    end

    // state 18
    if (cycle == 17) begin
    end

    // state 19
    if (cycle == 18) begin
    end

    // state 20
    if (cycle == 19) begin
    end

    genclock <= cycle < 20;
    cycle <= cycle + 1;
  end
endmodule
