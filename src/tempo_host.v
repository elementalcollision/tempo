// tempo_host.v -- TEMPO SPI host interface (SPI slave, CSRs, memory master, FIFO access)
//
// Normative reference: docs/spec/HOST.md (protocol, CSR map), docs/spec/ARCH.md
// section 10. Ambiguities resolved here are documented in docs/spec/NOTES-host.md.
//
// Coding standard: Verilog-2005, default_nettype none, synchronous active-high
// reset, no initial blocks, no latches, no SystemVerilog, no tri-states.
//
// Port groups (ports beyond the spec's minimum list are marked ADDED):
//   clk, rst                     - clock / sync active-high reset
//   sck_i, cs_n_i, mosi_i        - raw SPI pads (2-flop synchronized inside)
//   miso_o                       - registered SPI output, 0 while cs_n high
//   h_req/h_we/h_be/h_addr/h_wdata, h_grant/h_rvalid/mem_rdata
//                                 - memory master port to tempo_arb
//   run/step/treset/resume/pc_init_1/pc_we/pc_wdata/illegal_clr/time_rst
//                                 - core control outputs
//   halted/haltcode/pc_dbg/illegal, dbg_tid/dbg_ridx/dbg_rdata
//                                 - core status / debug register read port
//   time_q/pins_q/pout_q/pcfg_q/late_q/flags_q/sig_q/h2c_level/c2h_level/
//   h2c_ovf/h2c_ovf_clr/irq       - status CSR sources
//   h_push/h_push_data/h_push_ok/h_pop/h_pop_data/flags_clr/irq_mask
//                                 - FIFO access to tempo_sys
//   rd_underrun                   - ADDED: sticky diagnostic, set if a READ_MEM
//                                    prefetch ever misses its deadline (see NOTES).
//                                    Not part of any CSR (HOST.md allocates it no
//                                    bit); cleared only by chip reset.

`default_nettype none
`include "tempo_defs.vh"

module tempo_host #(
  parameter FIFO_DEPTH = 4        // must match tempo_sys H2C/C2H depth (ARCH.md default 4)
) (
  input  wire        clk,
  input  wire        rst,

  // ---- SPI pads (raw, synchronized inside) ----
  input  wire        sck_i,
  input  wire        cs_n_i,
  input  wire        mosi_i,
  output reg         miso_o,

  // ---- memory master to the arbiter (word address) ----
  output reg         h_req,
  output reg         h_we,
  output reg  [3:0]  h_be,
  output reg  [9:0]  h_addr,
  output reg  [31:0] h_wdata,
  input  wire        h_grant,
  input  wire        h_rvalid,
  input  wire [31:0] mem_rdata,

  // ---- core control ----
  output reg  [1:0]  run,
  output reg  [1:0]  step,
  output reg  [1:0]  treset,
  output reg  [1:0]  resume,
  output reg  [9:0]  pc_init_1,
  output reg  [1:0]  pc_we,
  output reg  [9:0]  pc_wdata,
  output reg         illegal_clr,
  output reg         time_rst,
  input  wire [1:0]  halted,
  input  wire [15:0] haltcode,
  input  wire [19:0] pc_dbg,
  input  wire        illegal,
  output wire        dbg_tid,
  output wire [2:0]  dbg_ridx,
  input  wire [31:0] dbg_rdata,

  // ---- status inputs ----
  input  wire [31:0] time_q,
  input  wire [23:0] pins_q,
  input  wire [15:0] pout_q,
  input  wire [15:0] pcfg_q,
  input  wire [1:0]  late_q,
  input  wire [7:0]  flags_q,
  input  wire [7:0]  sig_q,
  input  wire [2:0]  h2c_level,
  input  wire [2:0]  c2h_level,
  input  wire        h2c_ovf,
  output reg         h2c_ovf_clr,
  input  wire        irq,

  // ---- FIFO access to tempo_sys ----
  output reg         h_push,
  output reg  [31:0] h_push_data,
  input  wire        h_push_ok,     // accepted but not gated on (see NOTES-host.md)
  output reg         h_pop,
  input  wire [31:0] h_pop_data,
  output reg  [7:0]  flags_clr,
  output reg  [9:0]  irq_mask,

  // ---- ADDED: sticky READ_MEM prefetch-underrun diagnostic ----
  output reg         rd_underrun
);

  // =========================================================================
  // 2-flop synchronizers + 1 extra flop for edge detection
  // =========================================================================
  reg sck_meta, sck_s, sck_p;
  reg cs_meta,  cs_s;
  reg mosi_meta, mosi_s;

  wire sck_rise = sck_s & ~sck_p;
  // MISO is paced off sck_rise too (see "MISO bit shifter" below) rather than
  // a separately-detected falling edge: with a true 2-flop synchronizer plus
  // a 3rd flop for edge detection, the pad-to-register latency is close to
  // half an SCK period at the fastest allowed rate (SCK = clk/6, i.e. a
  // 3-clock half-period) and a falling-edge-triggered update does not
  // reliably beat the master's next rising-edge sample. Pacing off sck_rise
  // instead gives a full SCK period (6 clocks) of margin: at each detected
  // rising edge (other than the byte-completing one, which the byte FSM
  // below loads directly) the bit *for the following sample* is prepared,
  // which only has to be ready before the *next* rising edge is detected --
  // comfortably inside a full period. See docs/spec/NOTES-host.md.

  // =========================================================================
  // bit / byte framing
  // =========================================================================
  reg  [2:0] bit_cnt;
  reg  [6:0] rx_shift;
  wire [7:0] rx_byte   = {rx_shift, mosi_s};
  wire       byte_done = sck_rise & (bit_cnt == 3'd7);

  // =========================================================================
  // byte-level command state machine
  // =========================================================================
  localparam [3:0]
    ST_CMD   = 4'd0,
    ST_ADDR0 = 4'd1,
    ST_ADDR1 = 4'd2,
    ST_IDX   = 4'd3,
    ST_DUMMY = 4'd4,
    ST_WDATA = 4'd5,
    ST_RDATA = 4'd6,
    ST_POPLV = 4'd7,
    ST_POPDT = 4'd8,
    ST_DONE  = 4'd9;

  localparam [31:0] ID_WORD = `TEMPO_ID_WORD;

  reg [3:0] st;
  reg [7:0] cmd_r;
  reg [9:0] addr_word;   // next word address to access (WRITE_MEM/READ_MEM)
  reg [7:0] idx_r;       // CSR index
  reg [1:0] bw;          // byte-in-word position for 4-byte transfers (0..3)
  reg [2:0] pop_rem;     // POP words remaining to send
  // h_pop_data (the FIFO head) only reflects a pop the cycle *after* h_pop
  // is seen asserted by the FIFO. pop_wait tracks h_pop delayed by exactly
  // 1 cycle, so "if (pop_wait) dreg <= h_pop_data" below captures on the
  // first cycle the new head is valid. See docs/spec/NOTES-host.md.
  reg       pop_wait;

  // shared 32-bit holding/shift register for every 4-byte (or 2-byte address)
  // field -- the only wide register duplicated per logical use is pf_buf,
  // which is architecturally required for the READ_MEM prefetch pipeline
  // (word k is draining out of dreg while word k+1 is being fetched).
  reg  [31:0] dreg;
  reg  [7:0]  tx_shift;

  // RX byte shifts into dreg MSB-first-arrival -> LSB-of-word (little-endian):
  // after 4 shifts, dreg == the 32-bit LE word; after 2 shifts (address),
  // dreg[31:16] == {addr_hi, addr_lo}.
  wire [31:0] dreg_shift_in = {rx_byte, dreg[31:8]};

  // READ_MEM prefetch buffer
  reg  [31:0] pf_buf;
  reg         pf_valid;
  wire        pf_ready = pf_valid | h_rvalid;
  wire [31:0] pf_data  = h_rvalid ? mem_rdata : pf_buf;

  // SCRATCH CSR
  reg [31:0] scratch_r;

  // =========================================================================
  // combinational STATUS word (HOST.md section 2)
  // =========================================================================
  wire [31:0] status_value = {
    sig_q,              // [31:24]
    flags_q,            // [23:16]
    irq,                // [15]
    late_q[1],          // [14] late1
    late_q[0],          // [13] late0
    illegal,            // [12]
    h2c_ovf,            // [11]
    c2h_level,          // [10:8]
    1'b0,               // [7]  reserved
    h2c_level,          // [6:4]
    run[1],             // [3]  run1
    run[0],             // [2]  run0
    halted[1],          // [1]  halted1
    halted[0]           // [0]  halted0
  };

  wire [2:0] h2c_free = FIFO_DEPTH[2:0] - h2c_level;

  // =========================================================================
  // combinational CSR read mux
  // =========================================================================
  reg [31:0] csr_rd;
  always @(*) begin
    case (idx_r)
      `CSR_ID:       csr_rd = `TEMPO_ID_WORD;
      `CSR_VERSION:  csr_rd = `TEMPO_VERSION;
      `CSR_CTRL:     csr_rd = {30'b0, run[1], run[0]};
      `CSR_STATUS:   csr_rd = status_value;
      `CSR_PC0:      csr_rd = {22'b0, pc_dbg[9:0]};
      `CSR_PC1:      csr_rd = {22'b0, pc_dbg[19:10]};
      `CSR_HALTCODE: csr_rd = {16'b0, haltcode};
      `CSR_TIME:     csr_rd = time_q;
      `CSR_PINS:     csr_rd = {8'b0, pins_q};
      `CSR_POUT:     csr_rd = {16'b0, pout_q};
      `CSR_PINCFG:   csr_rd = {16'b0, pcfg_q};
      `CSR_FLAGS:    csr_rd = {24'b0, flags_q};
      `CSR_IRQ_MASK: csr_rd = {22'b0, irq_mask};
      `CSR_SIGNALS:  csr_rd = {24'b0, sig_q};
      `CSR_SCRATCH:  csr_rd = scratch_r;
      `CSR_H2C_FREE: csr_rd = {29'b0, h2c_free};
      default: begin
        if (idx_r[7:4] == 4'h1)      // 0x10-0x1F: debug registers
          csr_rd = dbg_rdata;
        else
          csr_rd = 32'h0;            // unlisted: read 0
      end
    endcase
  end

  assign dbg_tid  = idx_r[3];
  assign dbg_ridx = idx_r[2:0];

  // =========================================================================
  // main sequential block
  // =========================================================================
  always @(posedge clk) begin
    if (rst) begin
      sck_meta <= 1'b0; sck_s <= 1'b0; sck_p <= 1'b0;
      cs_meta  <= 1'b1; cs_s  <= 1'b1;
      mosi_meta<= 1'b0; mosi_s<= 1'b0;

      bit_cnt  <= 3'd0;
      rx_shift <= 7'd0;

      st        <= ST_CMD;
      cmd_r     <= 8'h00;
      addr_word <= 10'd0;
      idx_r     <= 8'h00;
      bw        <= 2'd0;
      pop_rem   <= 3'd0;
      pop_wait  <= 1'b0;

      dreg     <= 32'd0;
      tx_shift <= 8'd0;
      miso_o   <= 1'b0;

      pf_buf      <= 32'd0;
      pf_valid    <= 1'b0;
      rd_underrun <= 1'b0;

      h_req   <= 1'b0;
      h_we    <= 1'b0;
      h_be    <= 4'h0;
      h_addr  <= 10'd0;
      h_wdata <= 32'd0;

      run         <= 2'b00;
      step        <= 2'b00;
      treset      <= 2'b00;
      resume      <= 2'b00;
      pc_init_1   <= 10'h200;
      pc_we       <= 2'b00;
      pc_wdata    <= 10'd0;
      illegal_clr <= 1'b0;
      time_rst    <= 1'b0;

      h_push      <= 1'b0;
      h_push_data <= 32'd0;
      h_pop       <= 1'b0;
      flags_clr   <= 8'd0;
      irq_mask    <= 10'd0;
      h2c_ovf_clr <= 1'b0;

      scratch_r <= 32'd0;

    end else begin
      // ---- pad synchronizers (free-running) ----
      sck_meta  <= sck_i;  sck_s  <= sck_meta;  sck_p <= sck_s;
      cs_meta   <= cs_n_i; cs_s   <= cs_meta;
      mosi_meta <= mosi_i; mosi_s <= mosi_meta;

      // ---- default pulse clears (levels/regs hold unless overridden below) ----
      step        <= 2'b00;
      treset      <= 2'b00;
      resume      <= 2'b00;
      pc_we       <= 2'b00;
      illegal_clr <= 1'b0;
      time_rst    <= 1'b0;
      h_push      <= 1'b0;
      h_pop       <= 1'b0;
      flags_clr   <= 8'b0;
      h2c_ovf_clr <= 1'b0;

      // ---- bit counter / RX shift ----
      if (cs_s) begin
        bit_cnt <= 3'd0;
      end else if (sck_rise) begin
        bit_cnt  <= bit_cnt + 3'd1;
        rx_shift <= {rx_shift[5:0], mosi_s};
      end

      // ---- memory master handshake (independent of byte framing) ----
      if (h_req && h_grant) h_req <= 1'b0;
      if (h_rvalid) begin
        pf_buf   <= mem_rdata;
        pf_valid <= 1'b1;
      end

      // ---- deferred POP data capture: h_pop_data (the FIFO head) only
      // reflects a pop the cycle after h_pop is seen asserted, so pop_wait
      // (= h_pop delayed by 1 cycle) captures it on the first valid cycle.
      // See docs/spec/NOTES-host.md.
      pop_wait <= h_pop;
      if (pop_wait) dreg <= h_pop_data;

      // ---- MISO bit driver: tx_shift holds the CURRENT byte statically --
      // it is only (re)loaded by the byte-level FSM below, once per
      // byte_done, together with miso_o's first (MSB) bit. On every other
      // detected rising edge (full-period margin), advance miso_o to the
      // next bit of that SAME byte, indexed by bit_cnt (0..6 here, since
      // bit_cnt==7 is byte_done): bit_cnt=i has just seen bit (7-i) sampled,
      // so the next bit to expose is (7-(i+1)) = (6-i).
      if (cs_s) begin
        miso_o   <= 1'b0;
        tx_shift <= 8'h00;
      end else if (sck_rise && !byte_done) begin
        miso_o <= tx_shift[3'd6 - bit_cnt];
      end

      // ---- byte-level command FSM ----
      if (cs_s) begin
        st    <= ST_CMD;
        cmd_r <= 8'h00;
        bw    <= 2'd0;
      end else if (byte_done) begin
        case (st)
          // -------------------------------------------------- ST_CMD
          ST_CMD: begin
            cmd_r <= rx_byte;
            case (rx_byte)
              `HCMD_WRITE_MEM: st <= ST_ADDR0;
              `HCMD_READ_MEM:  st <= ST_ADDR0;
              `HCMD_WRITE_CSR: st <= ST_IDX;
              `HCMD_READ_CSR:  st <= ST_IDX;
              `HCMD_PUSH: begin
                st <= ST_WDATA;
                bw <= 2'd0;
              end
              `HCMD_POP: st <= ST_DUMMY;
              `HCMD_STATUS: begin
                st          <= ST_RDATA;
                bw          <= 2'd1;
                dreg        <= status_value;
                miso_o      <= status_value[7]; // MSB of byte0 (status_value[7:0])
                tx_shift    <= status_value[7:0];
                h2c_ovf_clr <= 1'b1;
              end
              `HCMD_ID: begin
                st       <= ST_RDATA;
                bw       <= 2'd1;
                dreg     <= ID_WORD;
                miso_o   <= ID_WORD[7];
                tx_shift <= ID_WORD[7:0];
              end
              default: st <= ST_DONE; // NOP and unknown commands
            endcase
          end

          // -------------------------------------------------- ST_ADDR0/1
          ST_ADDR0: begin
            dreg <= dreg_shift_in;
            st   <= ST_ADDR1;
          end

          ST_ADDR1: begin
            dreg <= dreg_shift_in;
            if (cmd_r == `HCMD_WRITE_MEM) begin
              addr_word <= dreg_shift_in[27:18];
              st        <= ST_WDATA;
              bw        <= 2'd0;
            end else begin // HCMD_READ_MEM
              addr_word <= dreg_shift_in[27:18] + 10'd1; // word after word0
              st        <= ST_DUMMY;
              h_req     <= 1'b1;
              h_we      <= 1'b0;
              h_be      <= 4'hF;
              h_addr    <= dreg_shift_in[27:18];          // word0
            end
          end

          // -------------------------------------------------- ST_IDX
          ST_IDX: begin
            idx_r <= rx_byte;
            if (cmd_r == `HCMD_WRITE_CSR) begin
              st <= ST_WDATA;
              bw <= 2'd0;
            end else begin // HCMD_READ_CSR
              st <= ST_DUMMY;
            end
          end

          // -------------------------------------------------- ST_DUMMY
          ST_DUMMY: begin
            case (cmd_r)
              `HCMD_READ_MEM: begin
                if (pf_ready) begin
                  dreg     <= pf_data;
                  miso_o   <= pf_data[7];
                  tx_shift <= pf_data[7:0];
                end else begin
                  dreg        <= 32'h0;
                  miso_o      <= 1'b0;
                  tx_shift    <= 8'h00;
                  rd_underrun <= 1'b1;
                end
                bw       <= 2'd1;
                pf_valid <= 1'b0;
                st       <= ST_RDATA;
                // kick prefetch of word1
                h_req    <= 1'b1;
                h_we     <= 1'b0;
                h_be     <= 4'hF;
                h_addr   <= addr_word;
                addr_word<= addr_word + 10'd1;
              end
              `HCMD_READ_CSR: begin
                dreg     <= csr_rd;
                miso_o   <= csr_rd[7];
                tx_shift <= csr_rd[7:0];
                bw       <= 2'd1;
                st       <= ST_RDATA;
                if (idx_r == `CSR_STATUS) h2c_ovf_clr <= 1'b1;
              end
              `HCMD_POP: begin
                pop_rem  <= c2h_level;
                miso_o   <= 1'b0;             // level byte's bit7 is always 0 (3-bit level)
                tx_shift <= {5'b0, c2h_level};
                st       <= ST_POPLV;
              end
              default: st <= ST_DONE;
            endcase
          end

          // -------------------------------------------------- ST_WDATA
          ST_WDATA: begin
            if (bw != 2'd3) begin
              dreg <= dreg_shift_in;
              bw   <= bw + 2'd1;
            end else begin
              dreg <= dreg_shift_in;
              bw   <= 2'd0;
              case (cmd_r)
                `HCMD_WRITE_MEM: begin
                  h_req     <= 1'b1;
                  h_we      <= 1'b1;
                  h_be      <= 4'hF;
                  h_addr    <= addr_word;
                  h_wdata   <= dreg_shift_in;
                  addr_word <= addr_word + 10'd1;
                  st        <= ST_WDATA; // repeat for next word
                end
                `HCMD_WRITE_CSR: begin
                  st <= ST_DONE; // single word, no repeat
                  case (idx_r)
                    `CSR_CTRL: begin
                      run[0]      <= dreg_shift_in[8] ? 1'b0 : dreg_shift_in[0];
                      run[1]      <= dreg_shift_in[9] ? 1'b0 : dreg_shift_in[1];
                      step[0]     <= dreg_shift_in[4];
                      step[1]     <= dreg_shift_in[5];
                      treset[0]   <= dreg_shift_in[8];
                      treset[1]   <= dreg_shift_in[9];
                      resume[0]   <= dreg_shift_in[0];
                      resume[1]   <= dreg_shift_in[1];
                      time_rst    <= dreg_shift_in[16];
                      illegal_clr <= dreg_shift_in[17];
                    end
                    `CSR_PC0: begin
                      if (!run[0]) begin
                        pc_we[0] <= 1'b1;
                        pc_wdata <= dreg_shift_in[9:0];
                      end
                    end
                    `CSR_PC1: begin
                      pc_init_1 <= dreg_shift_in[9:0];
                      if (!run[1]) begin
                        pc_we[1] <= 1'b1;
                        pc_wdata <= dreg_shift_in[9:0];
                      end
                    end
                    `CSR_FLAGS:    flags_clr <= dreg_shift_in[7:0];
                    `CSR_IRQ_MASK: irq_mask  <= dreg_shift_in[9:0];
                    `CSR_SCRATCH:  scratch_r <= dreg_shift_in;
                    default: ; // unlisted CSR: ignore write
                  endcase
                end
                `HCMD_PUSH: begin
                  h_push      <= 1'b1;
                  h_push_data <= dreg_shift_in;
                  st          <= ST_WDATA; // repeat for next word
                end
                default: st <= ST_DONE;
              endcase
            end
          end

          // -------------------------------------------------- ST_RDATA
          ST_RDATA: begin
            if (bw != 2'd3) begin
              miso_o   <= dreg[8*bw+7];
              tx_shift <= dreg[8*bw +: 8];
              bw       <= bw + 2'd1;
            end else begin
              miso_o   <= dreg[31];
              tx_shift <= dreg[31:24];
              bw       <= 2'd0;
              if (cmd_r == `HCMD_READ_MEM) begin
                if (pf_ready) begin
                  dreg <= pf_data;
                end else begin
                  dreg        <= 32'h0;
                  rd_underrun <= 1'b1;
                end
                pf_valid  <= 1'b0;
                h_req     <= 1'b1;
                h_we      <= 1'b0;
                h_be      <= 4'hF;
                h_addr    <= addr_word;
                addr_word <= addr_word + 10'd1;
                st        <= ST_RDATA; // auto-increment continues indefinitely
              end else begin
                st <= ST_DONE; // READ_CSR/STATUS/ID: single word
              end
            end
          end

          // -------------------------------------------------- ST_POPLV
          ST_POPLV: begin
            if (pop_rem == 3'd0) begin
              st <= ST_DONE;
            end else begin
              dreg     <= h_pop_data;
              miso_o   <= h_pop_data[7];
              tx_shift <= h_pop_data[7:0];
              bw       <= 2'd1;
              st       <= ST_POPDT;
            end
          end

          // -------------------------------------------------- ST_POPDT
          ST_POPDT: begin
            if (bw != 2'd3) begin
              miso_o   <= dreg[8*bw+7];
              tx_shift <= dreg[8*bw +: 8];
              bw       <= bw + 2'd1;
            end else begin
              miso_o   <= dreg[31];
              tx_shift <= dreg[31:24];
              bw       <= 2'd0;
              h_pop    <= 1'b1;         // word fully shifted out -> pop it now
              pop_rem  <= pop_rem - 3'd1;
              // pop_wait (derived from h_pop above) captures the next
              // h_pop_data automatically once it becomes valid; nothing
              // needed here beyond the h_pop pulse itself.
              st <= (pop_rem == 3'd1) ? ST_DONE : ST_POPDT;
            end
          end

          // -------------------------------------------------- ST_DONE
          ST_DONE: begin
            miso_o   <= 1'b0;
            tx_shift <= 8'h00; // further bytes (if any) output 0
          end

          default: st <= ST_DONE;
        endcase
      end
    end
  end

  // h_push_ok is accepted per the port spec but intentionally not gated on:
  // tempo_sys is the source of truth for whether a push landed (it sets the
  // sticky h2c_ovf itself when h_push fires while full). See NOTES-host.md.
  wire _unused = &{h_push_ok, 1'b0};

endmodule
