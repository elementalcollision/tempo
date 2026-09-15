// tempo_ser.v -- TEMPO single serializer unit (one of SER0/SER1).
//
// Implements the per-unit datapath behind opcode group 0x1D (SCFG/SPER/
// SSTART/SOUT/SIN/SSTAT/SSTOP): config/period registers, the timeline
// (period-accumulator) event generator and its Manchester quarter/half
// sub-events, clocked-slave edge detection, master clock generation, the
// TX holding+shift datapath (NRZ/NRZI/Manchester/Manchester-inverted line
// coding), the RX shift+result datapath (incl. Manchester decode with
// violation detection), the status word and the pin-override outputs.
//
// Normative reference: docs/spec/ISA.md secs 1.4, 1.5, 3 (0x1D.0-0x1D.6),
// 4.7; docs/spec/ARCH.md secs 2, 5, 7. Ambiguity resolutions (clocked/master
// modes ignore `linecode`; nbits ports carry nbits-1; SSTOP clears the
// enable bits of cfg rather than all of cfg; master-mode clock gating
// includes RX-only sessions; etc.) are recorded in docs/spec/NOTES-ser.md;
// read that file alongside this one.
//
// All `reg` state is declared up front (before any combinational `wire`
// that reads it): Icarus Verilog's elaborator wants declaration-before-use
// even though it is one flat module scope, while Verilator/yosys do not
// care either way -- declaring state first satisfies every tool.
`default_nettype none

module tempo_ser (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] time_q,
  input  wire [23:0] pins_q,

  // register writes: one-cycle strobes, all sharing `wdata` (at most one
  // strobe is ever asserted in a given cycle -- see NOTES-ser.md S2).
  input  wire        cfg_we,
  input  wire        per_we,
  input  wire        start_we,
  input  wire        stop,
  input  wire [31:0] wdata,

  // TX
  input  wire        tx_we,
  input  wire [4:0]  tx_nbits,     // nbits-1 (0..31); see NOTES-ser.md S3
  output wire        tx_ready,     // hold register free

  // RX
  input  wire        rx_arm,
  input  wire [4:0]  rx_nbits,     // nbits-1 (0..31)
  input  wire        rx_pop,
  output wire        rx_valid,
  output wire [31:0] rx_data,

  output wire [31:0] status,
  output wire [15:0] ovr_mask,
  output wire [15:0] ovr_val
);

  // ------------------------------------------------------------- state
  reg  [25:0] cfg_q;   // bits [31:26] are reserved-write-0 and not stored
  reg  [31:0] period_q;
  reg         running_q;
  reg  [31:0] t_next_q;
  reg  [7:0]  frac_q;
  // Latched (not recomputed combinationally from t_next_q) because
  // t_next_q itself advances to the *next* boundary at the very same edge
  // a bnd_ev fires; a plain "t_next_q + half_off" wire would therefore
  // reference next bit's half-point instead of the current bit's the
  // moment that edge passes. See NOTES-ser.md S11.
  reg  [31:0] t_half_q;
  reg  [31:0] t_q1_q;
  reg  [31:0] t_q3_q;

  reg         clkpin_prev_q;

  reg  [31:0] hold_data_q;
  reg  [4:0]  hold_nbits_q;   // nbits-1
  reg         hold_valid_q;

  reg  [31:0] tx_data_q;
  reg  [4:0]  tx_nbits_q;     // nbits-1 of the in-flight word
  reg  [4:0]  tx_pos_q;       // 0-based emission position
  reg         tx_active_q;
  reg         tx_sent_q;      // >=1 word fully sent since SSTART
  reg         tx_underrun_q;

  reg         rx_armed_q;
  reg  [4:0]  rx_nbits_q;    // nbits-1, latched at arm
  reg  [4:0]  rx_pos_q;
  reg  [31:0] rx_shreg_q;
  reg  [31:0] rx_result_data_q;
  reg         rx_result_valid_q;
  reg         rx_overrun_q;
  reg         rx_samp1_q;
  reg         viol_q;

  reg out_lvl_q;
  reg clk_lvl_q;
  reg tx_last_bit_q;      // bit value latched at the last tx_event, for the
  reg tx_last_active_q;   // Manchester half-event (tx_pos_q has already
                          // advanced past it by then -- see NOTES-ser.md S8)
  reg clk_cell_active_q;  // latched at each master-mode leading edge: was a
                          // word in flight when this half-cycle started? Used
                          // to still fire the matching trailing edge even if
                          // the word's last bit clears tx_active_q in between
                          // (see NOTES-ser.md S12), so the generated clock
                          // always completes the cycle it started and parks
                          // back at cpol rather than stopping at ~cpol.

  // ------------------------------------------------------------ cfg fields
  wire [4:0] out_pin   = cfg_q[4:0];
  wire [4:0] in_pin    = cfg_q[9:5];
  wire [4:0] clk_pin   = cfg_q[14:10];
  wire       tx_en     = cfg_q[15];
  wire       rx_en     = cfg_q[16];
  wire       clk_src   = cfg_q[17];
  wire       clk_gen   = cfg_q[18];
  wire       cpol      = cfg_q[19];
  wire       cpha      = cfg_q[20];
  wire       msb_first = cfg_q[21];
  wire [1:0] linecode  = cfg_q[23:22];
  wire       diff_en   = cfg_q[24];
  wire       idle_lvl  = cfg_q[25];

  wire       is_manchester = linecode[1];          // linecode 2 or 3
  wire       is_mode3      = &linecode;             // linecode == 3 (inverted)

  wire [31:0] pins_ext = {8'b0, pins_q};
  wire        pin_in_clk = pins_ext[clk_pin];
  wire        pin_in_rx  = pins_ext[in_pin];

  // ------------------------------------------------------- timeline events
  // {t_next,frac} += period each boundary (adder + 8-bit fraction carry
  // only -- no multiplier/divider). half/q1/q3 offsets are floor(period *
  // {1/2,1/4,3/4}) computed by fixed shifts of the 24.8 register (a shift
  // is free; the *3 for q3 is one shift+add, not a general multiply).
  wire [8:0]  frac_sum   = {1'b0, frac_q} + {1'b0, period_q[7:0]};
  wire        frac_carry = frac_sum[8];
  wire [31:0] t_next_new = t_next_q + {8'b0, period_q[31:8]} + {31'b0, frac_carry};

  wire [31:0] half_off  = {9'b0,  period_q[31:9]};   // floor(period/2)
  wire [31:0] q1_off    = {10'b0, period_q[31:10]};  // floor(period/4)
  /* verilator lint_off UNUSEDSIGNAL */
  // Only the high bits of these wide sums/differences are consumed below
  // (the shifted-down quotient bits of period_x3; the sign bit of each
  // diff) -- the low bits are still needed internally to produce correct
  // carries and are not dead hardware, just an unread wire range.
  wire [33:0] period_x3 = {2'b00, period_q} + {1'b0, period_q, 1'b0}; // 3*period
  wire [31:0] q3_off    = {8'b0, period_x3[33:10]};  // floor(3*period/4)

  // signed(time_q - t_next_q) >= 0  <=>  MSB of the plain subtract is 0.
  // bnd_ev uses ">=", not "==", because it must also catch a late SSTART
  // (t0 already behind time_q the instant it is issued -- ISA.md sec
  // 1.5's general late-scheduling rule) and, having done so, it always
  // self-corrects: t_next_q is bumped strictly past time_q again in the
  // very same edge (see the always block below), so the ">=" condition
  // is only ever true for exactly one cycle at a time.
  wire [31:0] bnd_diff  = time_q - t_next_q;
  /* verilator lint_on UNUSEDSIGNAL */

  wire tl_gate = running_q && !clk_src;
  wire bnd_ev  = tl_gate && !bnd_diff[31];

  // t_half_q/t_q1_q/t_q3_q, by contrast, are latched ONCE per bit cell
  // (at start_we / the previous bnd_ev) and then left alone for the rest
  // of the period -- an ">=" compare against them would stay true for
  // every remaining cycle of the cell (period-offset of them), not just
  // one, since nothing keeps bumping the target forward the way bnd_ev's
  // does. Exact equality is correct and sufficient here instead: time_q
  // advances by exactly 1 every cycle and these targets are always
  // computed slightly ahead of an already-reached boundary, so the target
  // cycle is never skipped and a stale target (still holding the
  // previous, already-passed cell's value on the very cycle a new
  // boundary lands) can never spuriously compare equal to the new,
  // larger time_q. See NOTES-ser.md S11.
  wire half_ev = tl_gate && (time_q == t_half_q);
  wire q1_ev   = tl_gate && (time_q == t_q1_q);
  wire q3_ev   = tl_gate && (time_q == t_q3_q);

  // ------------------------------------------------------------- mode mux
  wire pure_timeline = running_q && !clk_src && !clk_gen;
  wire master_mode   = running_q && !clk_src &&  clk_gen;
  wire slave_mode    = running_q &&  clk_src;
  wire clocked_like  = master_mode || slave_mode;

  wire lead_ext  = slave_mode && (clkpin_prev_q == cpol)  && (pin_in_clk == ~cpol);
  wire trail_ext = slave_mode && (clkpin_prev_q == ~cpol) && (pin_in_clk == cpol);

  // master mode reuses the timeline boundary/half events as its generated
  // leading/trailing edges (ARCH.md sec 7); slave mode detects them on the
  // external clk_pin. See NOTES-ser.md S1 for why linecode (NRZI/Manchester)
  // does not apply in either clocked-like mode.
  wire lead_pulse  = slave_mode ? lead_ext  : (master_mode ? bnd_ev  : 1'b0);
  wire trail_pulse = slave_mode ? trail_ext : (master_mode ? half_ev : 1'b0);

  wire drive_ev = clocked_like ? (cpha ? lead_pulse  : trail_pulse) : 1'b0;
  wire samp_ev  = clocked_like ? (cpha ? trail_pulse : lead_pulse ) : 1'b0;

  wire tx_event = pure_timeline ? bnd_ev : (clocked_like ? drive_ev : 1'b0);

  wire effective_manchester = is_manchester      && pure_timeline;
  wire effective_nrzi       = (linecode == 2'd1) && pure_timeline;

  // ------------------------------------------------------------------- TX
  wire [4:0] cont_idx = msb_first ? (tx_nbits_q - tx_pos_q) : tx_pos_q;
  wire [4:0] load_idx = msb_first ? hold_nbits_q            : 5'd0;
  wire       cont_bit = tx_data_q[cont_idx];
  wire       load_bit = hold_data_q[load_idx];

  // Word lifecycle.
  //  * pure timeline: a word is loaded at a boundary event when the shifter
  //    is idle and stays "active" until its last bit's boundary has passed.
  //  * clocked-like (SPI master/slave): a word stays active until its LAST
  //    BIT HAS BEEN SAMPLED (tx_done_q marks "all bits driven and sampled,
  //    waiting for the next drive event"). The next word is loaded either
  //    immediately when the shifter is idle (cpha=0 also drives its first
  //    bit right away, as SPI requires before the first leading edge) or,
  //    for gapless streams, at the drive event that follows the last sample
  //    (the trailing edge for cpha=0, the leading edge for cpha=1), so the
  //    previous word's last bit is never clobbered before it is sampled and
  //    byte framing on the wire is preserved.
  reg        tx_done_q;
  reg [4:0]  tx_samp_q;          // clocked-like: index of the next bit to be sampled

  wire load_tl    = pure_timeline && tx_event && !tx_active_q && hold_valid_q;
  wire load_idle  = clocked_like && !tx_active_q && hold_valid_q;
  wire load_chain = clocked_like && tx_active_q && tx_done_q && drive_ev && hold_valid_q;
  wire go_idle    = clocked_like && tx_active_q && tx_done_q && drive_ev && !hold_valid_q;
  wire load_fire  = load_tl || load_idle || load_chain;
  // cpha=1 idle load: the first bit is driven at the first leading edge, not now
  wire load_bypass = load_fire && !(load_idle && cpha);

  wire adv_fire  = tx_event && tx_active_q && !tx_done_q && !load_fire && (tx_pos_q <= tx_nbits_q);
  wire und_fire  = (pure_timeline && tx_event && !tx_active_q && !hold_valid_q && tx_sent_q && !load_fire) ||
                   (slave_mode && go_idle);

  wire active_bit     = load_bypass ? load_bit : cont_bit;
  wire tx_will_output = load_bypass || (tx_active_q && !tx_done_q && !go_idle);

  // master clock: runs while a TX word is in flight (through the trailing
  // edge after its last sample); RX-only masters keep it running while armed
  wire clk_active = tx_en ? ((tx_active_q && !go_idle) || load_fire) : (rx_en && rx_armed_q);

  // ------------------------------------------------------------------- RX
  wire manchester_rx_active = rx_en && is_manchester && pure_timeline;
  wire manch_bit     = is_mode3 ? ~pin_in_rx : pin_in_rx;
  wire rx_commit_bit = manchester_rx_active ? manch_bit : pin_in_rx;

  wire rx_commit_ev = pure_timeline ? (manchester_rx_active ? q3_ev : bnd_ev)
                                     : (clocked_like ? samp_ev : 1'b0);
  wire rx_fire = rx_armed_q && rx_commit_ev;

  wire [4:0]  rx_widx        = msb_first ? (rx_nbits_q - rx_pos_q) : rx_pos_q;
  wire [31:0] rx_bit_mask    = 32'd1 << rx_widx;
  wire [31:0] rx_word_merged = (rx_shreg_q & ~rx_bit_mask) | ({31'b0, rx_commit_bit} << rx_widx);
  wire        rx_word_done   = (rx_pos_q == rx_nbits_q);

  // ------------------------------------------------------------- TX/clk out
  always @(posedge clk) begin
    if (rst) begin
      out_lvl_q         <= 1'b0;
      clk_lvl_q         <= 1'b0;
      clkpin_prev_q     <= 1'b0;
      tx_last_bit_q     <= 1'b0;
      tx_last_active_q  <= 1'b0;
      clk_cell_active_q <= 1'b0;
    end else begin
      clkpin_prev_q <= pin_in_clk;

      if (stop) begin
        out_lvl_q         <= idle_lvl;
        clk_lvl_q         <= cpol;
        tx_last_active_q  <= 1'b0;
        clk_cell_active_q <= 1'b0;
      end else if (start_we) begin
        // Without this, out_lvl_q/clk_lvl_q keep whatever value they last
        // held (power-on 0, or a previous session's final level) through
        // the window between "running" going high and the first real
        // tx_event/lead_pulse -- visibly wrong whenever that stale value
        // isn't already idle_lvl/cpol (e.g. cpol=1: the clock would
        // appear to glitch low the instant SSTART fires, well before any
        // edge). See NOTES-ser.md S12.
        out_lvl_q         <= idle_lvl;
        clk_lvl_q         <= cpol;
        tx_last_active_q  <= 1'b0;
        clk_cell_active_q <= 1'b0;
      end else begin
        if (tx_event) begin
          tx_last_bit_q    <= active_bit;
          tx_last_active_q <= tx_will_output;
        end

        if (effective_manchester) begin
          if (tx_event)
            out_lvl_q <= tx_will_output ? (is_mode3 ? active_bit : ~active_bit) : idle_lvl;
          else if (half_ev)
            out_lvl_q <= tx_last_active_q ? (is_mode3 ? ~tx_last_bit_q : tx_last_bit_q) : idle_lvl;
        end else if (tx_event || load_fire || go_idle) begin
          // "|| load_fire": in a clocked-like mode with cpha=0, load_gate
          // is unconditionally 1 (ARCH.md sec 7's "drive the first bit as
          // soon as a word is loaded"), so load_fire can fire on a cycle
          // with no edge at all, i.e. tx_event (=drive_ev, edge-gated)
          // false. Without this, tx_pos_q/tx_active_q would advance
          // (in the TX always block below) but out_lvl_q would never be
          // written, leaving bit 0 invisible until the *second* edge.
          // effective_nrzi/effective_manchester are pure_timeline-only,
          // where load_gate==tx_event always, so this added condition
          // does not change anything for them. See NOTES-ser.md S8.
          if (effective_nrzi) begin
            if (tx_will_output && (active_bit == 1'b0)) out_lvl_q <= ~out_lvl_q;
          end else begin
            out_lvl_q <= tx_will_output ? active_bit : idle_lvl;
          end
        end

        if (master_mode && lead_pulse) clk_cell_active_q <= clk_active;

        if (master_mode) begin
          if (lead_pulse && clk_active)         clk_lvl_q <= ~cpol;
          else if (trail_pulse && clk_cell_active_q) clk_lvl_q <= cpol;
        end
      end
    end
  end

  // --------------------------------------------------------- cfg/period/tl
  always @(posedge clk) begin
    if (rst) begin
      cfg_q     <= 26'd0;
      period_q  <= 32'd0;
      running_q <= 1'b0;
      t_next_q  <= 32'd0;
      frac_q    <= 8'd0;
      t_half_q  <= 32'd0;
      t_q1_q    <= 32'd0;
      t_q3_q    <= 32'd0;
    end else begin
      if (cfg_we) begin
        cfg_q <= wdata[25:0];
      end else if (stop) begin
        // "release its pins to POUT": drop the enable bits so ovr_mask
        // combinationally goes to 0 (NOTES-ser.md S4).
        cfg_q[15] <= 1'b0;  // tx_en
        cfg_q[16] <= 1'b0;  // rx_en
        cfg_q[18] <= 1'b0;  // clk_gen
      end

      if (per_we) period_q <= wdata;

      if (start_we) begin
        // wdata (t0) is bit 0's boundary; half/q1/q3 offsets for it are
        // derived from period_q here directly (SPER must precede SSTART).
        t_next_q  <= wdata;
        frac_q    <= 8'd0;
        running_q <= 1'b1;
        t_half_q  <= wdata + half_off;
        t_q1_q    <= wdata + q1_off;
        t_q3_q    <= wdata + q3_off;
      end else if (stop) begin
        running_q <= 1'b0;
      end else if (bnd_ev) begin
        // t_next_q on the right-hand side here is still THIS boundary's
        // value (T_k); the half/q1/q3 offsets must be added to that, not
        // to t_next_new (T_k+1), which is what t_next_q becomes after
        // this same edge.
        t_next_q <= t_next_new;
        frac_q   <= frac_sum[7:0];
        t_half_q <= t_next_q + half_off;
        t_q1_q   <= t_next_q + q1_off;
        t_q3_q   <= t_next_q + q3_off;
      end
    end
  end

  // ------------------------------------------------------------------- TX
  always @(posedge clk) begin
    if (rst) begin
      hold_data_q   <= 32'd0;
      hold_nbits_q  <= 5'd0;
      hold_valid_q  <= 1'b0;
      tx_data_q     <= 32'd0;
      tx_nbits_q    <= 5'd0;
      tx_pos_q      <= 5'd0;
      tx_active_q   <= 1'b0;
      tx_sent_q     <= 1'b0;
      tx_underrun_q <= 1'b0;
      tx_done_q     <= 1'b0;
      tx_samp_q     <= 5'd0;
    end else if (stop) begin
      hold_valid_q  <= 1'b0;
      tx_active_q   <= 1'b0;
      tx_sent_q     <= 1'b0;
      tx_underrun_q <= 1'b0;
      tx_done_q     <= 1'b0;
      tx_samp_q     <= 5'd0;
    end else begin
      if (tx_we) begin
        hold_data_q  <= wdata;
        hold_nbits_q <= tx_nbits;
        hold_valid_q <= 1'b1;
      end

      // clocked-like sample bookkeeping (independent of the drive path)
      if (clocked_like && tx_active_q && !tx_done_q && samp_ev) begin
        if (tx_samp_q == tx_nbits_q) tx_done_q <= 1'b1;
        else                         tx_samp_q <= tx_samp_q + 5'd1;
      end
      if (go_idle) begin
        tx_active_q <= 1'b0;
        tx_done_q   <= 1'b0;
        tx_samp_q   <= 5'd0;
      end

      if (load_fire) begin
        // Bit at position 0 is emitted THIS cycle via the load_bit bypass
        // (active_bit), not through tx_data_q[cont_idx] -- so tx_pos_q
        // must already point one bit ahead of it, at 1, for the next
        // tx_event to read the correct (second) bit. A 1-bit word has no
        // second bit: it is fully sent by this same cycle's bypass, so
        // tx_active_q goes straight back to 0 instead of staying "in
        // flight" for a phantom extra bit (see NOTES-ser.md S8).
        tx_data_q    <= hold_data_q;
        tx_nbits_q   <= hold_nbits_q;
        hold_valid_q <= 1'b0;
        tx_sent_q    <= 1'b1;
        tx_done_q    <= 1'b0;
        tx_samp_q    <= 5'd0;
        if (clocked_like) begin
          // active until the last bit is sampled; pos = next bit to drive
          tx_active_q <= 1'b1;
          tx_pos_q    <= load_bypass ? 5'd1 : 5'd0;
        end else if (hold_nbits_q == 5'd0) begin
          tx_active_q <= 1'b0;   // 1-bit timeline word: fully sent by the bypass
          tx_pos_q    <= 5'd0;
        end else begin
          tx_active_q <= 1'b1;
          tx_pos_q    <= 5'd1;
        end
      end else if (adv_fire) begin
        if (clocked_like)                tx_pos_q    <= tx_pos_q + 5'd1;   // done is decided by sampling
        else if (tx_pos_q == tx_nbits_q) tx_active_q <= 1'b0;
        else                             tx_pos_q    <= tx_pos_q + 5'd1;
      end
      if (und_fire) tx_underrun_q <= 1'b1;
    end
  end

  // ------------------------------------------------------------------- RX
  always @(posedge clk) begin
    if (rst) begin
      rx_armed_q        <= 1'b0;
      rx_nbits_q         <= 5'd0;
      rx_pos_q           <= 5'd0;
      rx_shreg_q         <= 32'd0;
      rx_result_data_q   <= 32'd0;
      rx_result_valid_q  <= 1'b0;
      rx_overrun_q       <= 1'b0;
    end else if (stop) begin
      rx_armed_q        <= 1'b0;
      rx_result_valid_q <= 1'b0;
      rx_overrun_q      <= 1'b0;
    end else begin
      if (rx_arm && !rx_armed_q) begin
        rx_armed_q <= 1'b1;
        rx_nbits_q <= rx_nbits;
        rx_pos_q   <= 5'd0;
        rx_shreg_q <= 32'd0;
      end else if (rx_fire) begin
        rx_shreg_q <= rx_word_merged;
        if (rx_word_done) begin
          rx_pos_q <= 5'd0;
          if (!rx_result_valid_q) begin
            rx_result_data_q  <= rx_word_merged;
            rx_result_valid_q <= 1'b1;
          end else begin
            rx_overrun_q <= 1'b1;             // drop the newly completed word
            if (rx_pop) rx_result_valid_q <= 1'b0;
          end
        end else begin
          rx_pos_q <= rx_pos_q + 5'd1;
          if (rx_pop) rx_result_valid_q <= 1'b0;
        end
      end else begin
        if (rx_pop) rx_result_valid_q <= 1'b0;
      end
    end
  end

  // ------------------------------------------------------ Manchester RX
  always @(posedge clk) begin
    if (rst) begin
      rx_samp1_q <= 1'b0;
      viol_q     <= 1'b0;
    end else if (stop) begin
      viol_q <= 1'b0;
    end else begin
      if (manchester_rx_active && rx_armed_q && q1_ev) rx_samp1_q <= pin_in_rx;
      if (manchester_rx_active && rx_armed_q && q3_ev && (rx_samp1_q == pin_in_rx)) viol_q <= 1'b1;
    end
  end

  // ---------------------------------------------------------------- status
  wire [7:0] tx_bits_left = tx_active_q ? ({3'b0, tx_nbits_q} - {3'b0, tx_pos_q} + 8'd1) : 8'd0;
  wire [7:0] rx_bits_left = rx_armed_q  ? ({3'b0, rx_nbits_q} - {3'b0, rx_pos_q} + 8'd1) : 8'd0;

  assign tx_ready = !hold_valid_q;
  assign rx_valid = rx_result_valid_q;
  assign rx_data  = rx_result_data_q;

  assign status[0]     = rx_result_valid_q;
  assign status[1]     = rx_overrun_q;
  assign status[2]     = tx_active_q;
  assign status[3]     = hold_valid_q;
  assign status[4]     = running_q;
  assign status[5]     = tx_underrun_q;
  assign status[6]     = viol_q;
  assign status[7]     = 1'b0;
  assign status[15:8]  = tx_bits_left;
  assign status[23:16] = rx_bits_left;
  assign status[31:24] = 8'b0;

  // ------------------------------------------------------------ pin override
  // out_lvl_q/clk_lvl_q are pulled to idle_lvl/cpol at SSTOP and at
  // SSTART, but before the very first SSTART ever issued they still hold
  // their power-on reset value (0), which need not equal idle_lvl/cpol.
  // "idle when not running" (ARCH.md sec 7) is therefore applied here too,
  // at the point ovr_val is shown, rather than relying solely on the
  // registers themselves always being pinned to idle while inactive.
  wire [4:0] out_pin2      = out_pin + 5'd1;
  wire       out2_in_range = diff_en && (out_pin2 <= 5'd15);
  wire       out_shown     = running_q ? out_lvl_q : idle_lvl;
  wire       clk_shown     = running_q ? clk_lvl_q : cpol;

  genvar gi;
  generate
    for (gi = 0; gi < 16; gi = gi + 1) begin : OVR
      wire hit_out  = tx_en   && (out_pin  == gi[4:0]);
      wire hit_out2 = tx_en   && out2_in_range && (out_pin2 == gi[4:0]);
      wire hit_clk  = clk_gen && (clk_pin  == gi[4:0]);
      assign ovr_mask[gi] = hit_out || hit_out2 || hit_clk;
      assign ovr_val[gi]  = hit_out  ? out_shown  :
                             hit_out2 ? ~out_shown :
                             hit_clk  ? clk_shown  : 1'b0;
    end
  endgenerate

endmodule
