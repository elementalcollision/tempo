// watcher_model_props.v -- formal wrapper for the TEMPO watcher (docs/spec/ISA.md 4.6) on src/tempo_tio.v,
// reference-model formulation (tasks model_* of watcher.sby; the direct-assertion formulation is watcher_props.v).
//
// FORMULATION: reference model.  watcher_ref.v is a model of one watcher per thread written from ISA.md 4.6
// only; this wrapper clocks it next to the RTL on the same stimulus and asserts, every cycle, that the
// RTL equals the model on everything the ISA defines (pending, overrun, en, pin/cond, evt_time when it
// is observable, TIME, the unit-bus answer of WATCH / WAITE / WAITP: done, rd, TO).  On top of that,
// "rules" are asserted directly on the RTL, one ISA sentence each, over one cycle of history, so the
// model is cross-checked by a second, differently shaped statement of the same text.
//
// Builds:
//   default            plain tempo_tio instance (tasks model_bmc, model_pdr): only port-level assertions.
//   -DWP_EXPOSED       tempo_tio read, elaborated and run through `expose` by the job script (tasks
//                      model_prove, model_cover, model_bmcx): watcher state, the PINS history register, the input
//                      synchronizers and the head entries of the timed-output queues are extra output
//                      ports; the wrapper asserts the full model equivalence and the rules.
//
// PIN INDICES 24..31.  PINS has 24 bits and ISA.md says nothing about a watcher on pin 24..31.  The model's
// state (en, pending, overrun, evt_time) is compared with the RTL's, and the ISA rules are stated, only while the ISA
// defines it: `m_unk` is set by a configuration write with a pin field of 24..31 and cleared by the
// next configuration write or reset (which clear pending and overrun on both sides).  What the RTL does on such a
// pin is the contract of NOTES-tio.md S5 ("a defined constant 0 ... a hardening choice for out-of-spec
// configuration"): the S5-* assertions pin it, a separate labelled group that -DNO_S5 (task model_prove_isa)
// compiles out, so a legitimate hardening change of that choice fails the S5-* group only.
//
// INT.  The last bullet of ISA 4.6 is checked by watcher_int_props.v (the instance `int_chk` per thread).
//
// ENVIRONMENT.  The only assumption is the reset in the first cycle.  Everything else is free in every
// cycle: the unit request (u_req, u_tid, u_op, u_first, u_f, u_a, u_b, u_imm, u_rs_zero), thread
// resets, the global reset (any later cycle), the TIME restart pulse, the pad inputs, the serializer
// override.  In particular nothing is assumed about the order of requests (the core only issues thread
// T in the cycles where its phase is T, and only repeats a WAITP with u_first = 0), nor about u_a /
// u_rs_zero (the core guarantees u_a = 0 when u_rs_zero = 1): the equivalence holds for a superset.
`default_nettype none
`include "tempo_defs.vh"

module watcher_model_props (input wire clk);

  // ------------------------------------------------------------------------------------------
  // Reset: the first cycle is a reset (the only assumption); later resets are free.
  // ------------------------------------------------------------------------------------------
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;
  (* anyseq *) wire rst_free;
  wire rst = init | rst_free;

  // ------------------------------------------------------------------------------------------
  // Free stimulus
  // ------------------------------------------------------------------------------------------
  (* anyseq *) wire        time_rst;
  (* anyseq *) wire [7:0]  uio_in;
  (* anyseq *) wire [7:0]  ui_in;
  (* anyseq *) wire [15:0] ser_ovr_mask;
  (* anyseq *) wire [15:0] ser_ovr_val;
  (* anyseq *) wire        u_req;
  (* anyseq *) wire        u_first;
  (* anyseq *) wire        u_f;
  (* anyseq *) wire        u_tid;
  (* anyseq *) wire        u_rs_zero;
  (* anyseq *) wire [5:0]  u_op;
  (* anyseq *) wire [31:0] u_a;
  (* anyseq *) wire [31:0] u_b;
  (* anyseq *) wire [15:0] u_imm;
  (* anyseq *) wire [1:0]  treset;
  (* anyseq *) wire [1:0]  late_clr;

  wire [31:0] time_q; wire [15:0] pout_q, pcfg_q, pin_drive; wire [23:0] pins_q;
  wire [7:0] uio_oe_q, uio_out_q;
  wire u_done, u_flag, u_flag_we; wire [31:0] u_rd;
  wire [1:0] late_q, w_pending_q, w_overrun_q; wire [3:0] toq_level;

`define WP_DUT_PORTS \
    .clk(clk), .rst(rst), .time_rst(time_rst), .time_q(time_q), \
    .uio_in(uio_in), .ui_in(ui_in), \
    .pout_q(pout_q), .pcfg_q(pcfg_q), .pins_q(pins_q), .pin_drive(pin_drive), \
    .uio_oe_q(uio_oe_q), .uio_out_q(uio_out_q), \
    .ser_ovr_mask(ser_ovr_mask), .ser_ovr_val(ser_ovr_val), \
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid), \
    .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_rs_zero(u_rs_zero), .treset(treset), \
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we), \
    .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q), \
    .toq_level(toq_level), .late_clr(late_clr)

`ifdef WP_EXPOSED
  // Internal registers of tempo_tio as extra ports (job script: proc, memory_map, expose).
  wire [1:0]  x_en;                 // thr[g].w_en_q
  wire [9:0]  x_pin;                // thr[g].w_pin_q
  wire [3:0]  x_cond;               // thr[g].w_cond_q
  wire [63:0] x_evt;                // thr[g].w_evt_r
  wire [23:0] x_prev;               // pins_prev
  wire [7:0]  x_uio_s0, x_uio_s1, x_ui_s0, x_ui_s1;   // input synchronizer flops
  wire [1:0]  x_cnt0, x_cnt1;       // thr[g].toq_cnt_q
  wire [31:0] x_t0, x_t1;           // thr[g].toq_t_q[0]    head entry of the timed-output queue
  wire [15:0] x_v0, x_v1, x_m0, x_m1;   // thr[g].toq_val_q[0], toq_mask_q[0]
  wire [1:0]  x_iarm, x_irdy;       // thr[g].int_armed_q, int_ready_q   the INT sampler (watcher_int_props.v)
  wire [31:0] x_it0, x_it1;         // thr[g].int_t_q
  wire [23:0] x_iv0, x_iv1;         // thr[g].int_val_q
  tempo_tio dut (`WP_DUT_PORTS,
    .\thr[0].w_en_q (x_en[0]), .\thr[1].w_en_q (x_en[1]),
    .\thr[0].w_pin_q (x_pin[4:0]), .\thr[1].w_pin_q (x_pin[9:5]),
    .\thr[0].w_cond_q (x_cond[1:0]), .\thr[1].w_cond_q (x_cond[3:2]),
    .\thr[0].w_evt_r (x_evt[31:0]), .\thr[1].w_evt_r (x_evt[63:32]),
    .pins_prev (x_prev),
    .uio_sync0 (x_uio_s0), .uio_sync1 (x_uio_s1), .ui_sync0 (x_ui_s0), .ui_sync1 (x_ui_s1),
    .\thr[0].toq_cnt_q (x_cnt0), .\thr[1].toq_cnt_q (x_cnt1),
    .\thr[0].toq_t_q[0] (x_t0), .\thr[1].toq_t_q[0] (x_t1),
    .\thr[0].toq_val_q[0] (x_v0), .\thr[1].toq_val_q[0] (x_v1),
    .\thr[0].toq_mask_q[0] (x_m0), .\thr[1].toq_mask_q[0] (x_m1),
    .\thr[0].int_armed_q (x_iarm[0]), .\thr[1].int_armed_q (x_iarm[1]),
    .\thr[0].int_ready_q (x_irdy[0]), .\thr[1].int_ready_q (x_irdy[1]),
    .\thr[0].int_t_q (x_it0), .\thr[1].int_t_q (x_it1),
    .\thr[0].int_val_q (x_iv0), .\thr[1].int_val_q (x_iv1));
`else
  tempo_tio #(.NT(2), .TOQ_DEPTH(2)) dut (`WP_DUT_PORTS);
`endif
`undef WP_DUT_PORTS

  // ------------------------------------------------------------------------------------------
  // TIME (ISA 1.5): "0 in the first cycle after reset ... increments by one every clock"; the host
  // pulse time_rst restarts it (ARCH 6: TIME <= 0).
  // ------------------------------------------------------------------------------------------
  reg [31:0] m_time;
  always @(posedge clk) if (rst || time_rst) m_time <= 32'd0; else m_time <= m_time + 32'd1;
  always @(*) if (!init) assert(time_q == m_time);                              // [P-TIME]

  // The registered PINS vector the watcher evaluates (ISA 1.4 / 4.6) is the unit's `pins_q` port
  // (ARCH 6: "synchronized pin vector"); the previous cycle's vector is the model's own register.
  // How `pins_q` itself relates to the pads and POUT is checked separately below ([P-SYNC] .. [P-POUT]).
  // (no reset convention: the ISA does not give the edge-detect register's reset value, and the watcher is
  //  disabled in the first cycle after a reset, so nothing observable depends on it)
  reg [23:0] m_prev; reg m_prst;
  always @(posedge clk) begin m_prev <= pins_q; m_prst <= rst; end

  // ------------------------------------------------------------------------------------------
  // reachability helper (ISA 1.5)
  // ------------------------------------------------------------------------------------------
  function reached;
    input [31:0] now_v; input [31:0] t;
    reg signed [31:0] d;
    begin d = now_v - t; reached = (d >= 0); end
  endfunction

  // condition holds, restated (rules below are separate from the model's own `cond_hold`)
  function cond_holds;
    input [23:0] pins; input [23:0] prev; input [4:0] pin; input [1:0] cond;
    reg [31:0] a, b; reg c, o;
    begin
      a = {8'h00, pins}; b = {8'h00, prev}; c = a[pin]; o = b[pin];
      case (cond)
        2'd0: cond_holds = ~c;
        2'd1: cond_holds =  c;
        2'd2: cond_holds = ~o & c;
        default: cond_holds = o & ~c;
      endcase
    end
  endfunction


  // ------------------------------------------------------------------------------------------
  // POUT after cycle c (ISA 1.4, 4.4, 4.5), used by [P-POUT] and [R-UO]:
  //   the immediate write of the request in c (OUTP / OUTPB / SETP / CLRP with f = 0, "update POUT at
  //   the end of the execute cycle", bits 8 and 9 of a mask ignored), then each thread's head entry if
  //   it fires in c ("fires in the first cycle c in which signed(TIME - t) >= 0 ... takes effect at the
  //   end of cycle c"; thread 1 after thread 0 so its bits win; a timed firing beats an immediate
  //   write); bits 9:8 are host-owned; reset value 0.
  // ------------------------------------------------------------------------------------------
  wire        imm_wr  = u_req && (u_op == `OP_OUTP || (!u_f && (u_op == `OP_SETP || u_op == `OP_CLRP)));
  wire [15:0] imm_val = (u_op == `OP_OUTP) ? (u_f ? {16{u_a[0]}} : u_a[15:0])       // OUTP / OUTPB
                      : (u_op == `OP_SETP) ? 16'hFFFF : 16'h0000;                    // SETP / CLRP
  wire [15:0] pout_a  = imm_wr ? ((pout_q & ~u_imm) | (imm_val & u_imm)) : pout_q;
`ifdef WP_EXPOSED
  wire        fire0   = (x_cnt0 != 2'd0) && reached(time_q, x_t0);
  wire        fire1   = (x_cnt1 != 2'd0) && reached(time_q, x_t1);
  wire [15:0] pout_b  = fire0 ? ((pout_a & ~x_m0) | (x_v0 & x_m0)) : pout_a;
  wire [15:0] pout_c  = fire1 ? ((pout_b & ~x_m1) | (x_v1 & x_m1)) : pout_b;
  wire        q_idle  = (x_cnt0 == 2'd0) && (x_cnt1 == 2'd0);
`else
  wire [15:0] pout_c  = pout_a;             // only used under toq_level == 0
  wire        q_idle  = (toq_level == 4'd0);
`endif
  wire [15:0] pout_exp = rst ? 16'h0000 : (pout_c & 16'hFCFF);

  // stages of the uo-stamp end-to-end rule [R-UO-STAMP]
  reg  [1:0]  uo_a;       // stage 1: the antecedent held in the previous cycle (c)
  reg  [1:0]  uo_b;       // stage 2: ... and cycle c+1 was not disturbed
  reg  [31:0] uo_t;       // TIME of the previous cycle
  reg  [1:0]  uo_imm;     // the write of cycle c was an immediate one (covers)
  reg  [1:0]  uo_timed;   // a timed entry fired in cycle c (covers)
  always @(posedge clk) uo_t <= time_q;

  // ==========================================================================================
  // One model + one set of rules + covers per thread
  // ==========================================================================================
  genvar g;
  generate for (g = 0; g < 2; g = g + 1) begin : th

    wire mine    = u_req && (u_tid == g);          // this cycle's unit request belongs to thread g
    wire reset_g = rst || treset[g];

    // ---------------- the model: registers + the combinational step ----------------
    reg        m_en;  reg [4:0] m_pin;  reg [1:0] m_cond;
    reg        m_pend; reg [31:0] m_evt; reg m_ovr;
    reg        m_cfgw;                // a configuration has been written since the last reset
    wire        n_en;  wire [4:0] n_pin;  wire [1:0] n_cond;
    wire        n_pend; wire [31:0] n_evt; wire n_ovr;
    wire        n_done; wire [31:0] n_rd; wire n_to; wire n_to_we;
    wire        n_arm, n_comp, n_tmo, n_hold, n_edge;
    wref_next mdl (
      .en_i(m_en), .pin_i(m_pin), .cond_i(m_cond), .pend_i(m_pend), .evt_i(m_evt), .ovr_i(m_ovr),
      .pins(pins_q), .pins_prev(m_prev), .now(m_time),
      .req(mine), .op(u_op), .first(u_first), .rs_zero(u_rs_zero), .rs(u_a), .imm(u_imm),
      .reset(reset_g),
      .en_o(n_en), .pin_o(n_pin), .cond_o(n_cond), .pend_o(n_pend), .evt_o(n_evt), .ovr_o(n_ovr),
      .done(n_done), .rd(n_rd), .to_val(n_to), .to_we(n_to_we),
      .is_arm(n_arm), .completes(n_comp), .timed_out(n_tmo), .holds(n_hold), .is_edge(n_edge));
    reg        m_unk;                 // since the last config write / reset the watcher is enabled on pin 24..31 (ISA silent)
    always @(posedge clk) begin
      m_en <= n_en; m_pin <= n_pin; m_cond <= n_cond; m_pend <= n_pend; m_evt <= n_evt; m_ovr <= n_ovr;
      if (reset_g) m_cfgw <= 1'b0; else if (n_arm) m_cfgw <= 1'b1;
      if (reset_g) m_unk <= 1'b0; else if (n_arm) m_unk <= (n_pin >= 5'd24);
    end

    // ---------------- [INT] the sampler: the last bullet of ISA 4.6 (watcher_int_props.v) ----------------
    // a port-level property of thread g's INT ops (u_done / u_rd), checked in every build; the coupling to the
    // RTL's sampler registers is asserted only where they are exposed
    wire int_wr_chg = imm_wr && (((imm_val ^ pout_q) & u_imm & 16'hFC00) != 16'd0);
`ifdef WP_EXPOSED
    wint_check #(.EXPOSED(1)) int_chk (
      .clk(clk), .live(!init), .clr(reset_g), .req(mine && (u_op == `OP_INT)), .first(u_first), .rs(u_a),
      .time_q(time_q), .pins_q(pins_q), .wr_chg(int_wr_chg), .done(u_done), .rd(u_rd),
      .x_armed(x_iarm[g]), .x_ready(x_irdy[g]), .x_t(g == 0 ? x_it0 : x_it1), .x_val(g == 0 ? x_iv0 : x_iv1));
`else
    wint_check #(.EXPOSED(0)) int_chk (
      .clk(clk), .live(!init), .clr(reset_g), .req(mine && (u_op == `OP_INT)), .first(u_first), .rs(u_a),
      .time_q(time_q), .pins_q(pins_q), .wr_chg(int_wr_chg), .done(u_done), .rd(u_rd),
      .x_armed(1'b0), .x_ready(1'b0), .x_t(32'd0), .x_val(24'd0));
`endif

    // ---------------- [M] RTL == model, every cycle ----------------
    wire watch_op = mine && (u_op == `OP_WATCH || u_op == `OP_WAITE || u_op == `OP_WAITP);
    always @(*) if (!init && !m_unk) begin
      // state visible on ports                                                      ISA 4.6: {pending, overrun}
      assert(w_pending_q[g] == m_pend);                                              // [M-PEND]
      assert(w_overrun_q[g] == m_ovr);                                               // [M-OVR]
      // the unit-bus answer of the three watcher instructions                       ISA 3, 4.6, ARCH 6
      if (watch_op) begin
        assert(u_done == n_done);                                                    // [M-DONE]
        if (n_done) begin
          assert(u_rd == n_rd);                                                      // [M-RD]
          assert(u_flag_we == n_to_we);                                              // [M-TOWE]
          if (n_to_we) assert(u_flag == n_to);                                       // [M-TO]
        end
      end
`ifdef WP_EXPOSED
      if (m_pend) assert(x_evt[32*g +: 32] == m_evt);                                // [M-EVT]  (evt_time is observable only while pending)
`endif
    end
`ifdef WP_EXPOSED
    // state not visible on ports                                                    ISA 4.6: {en, pin, cond}  (a configuration write sets them, nothing else does)
    always @(*) if (!init && !m_unk) begin
      if (m_cfgw) begin
        assert(x_pin[5*g +: 5] == m_pin);                                            // [M-PIN]
        assert(x_cond[2*g +: 2] == m_cond);                                          // [M-COND]
      end
      // en: a completing WAITP clears it, and whether it completes depends on pending (unknown while m_unk)
      assert(x_en[g] == m_en);                                                       // [M-EN]
    end
`endif
`ifndef NO_S5
    // NOTES-tio S5, not the ISA: the same comparison for the watchers the ISA leaves open (pin 24..31 reads constant 0)
    always @(*) if (!init && m_unk) begin
      assert(w_pending_q[g] == m_pend);                                              // [S5-PEND]
      assert(w_overrun_q[g] == m_ovr);                                               // [S5-OVR]
      if (watch_op) begin
        assert(u_done == n_done);                                                    // [S5-DONE]
        if (n_done) begin
          assert(u_rd == n_rd);                                                      // [S5-RD]
          assert(u_flag_we == n_to_we);                                              // [S5-TOWE]
          if (n_to_we) assert(u_flag == n_to);                                       // [S5-TO]
        end
      end
`ifdef WP_EXPOSED
      if (m_pend) assert(x_evt[32*g +: 32] == m_evt);                                // [S5-EVT]
      assert(x_en[g] == m_en);                                                       // [S5-EN]
      if (m_cfgw) begin
        assert(x_pin[5*g +: 5] == m_pin);                                            // [S5-PIN]
        assert(x_cond[2*g +: 2] == m_cond);                                          // [S5-COND]
      end
`endif
    end
`endif

    // Strengthening invariants of the MODEL (asserted, not assumed): the model's configuration is
    // only enabled after a configuration write, and an event can only be pending while enabled.
    always @(*) if (!init) begin
      assert(!m_en || m_cfgw);                                                       // [INV-EN-CFG]
      assert(!(m_cfgw && m_pin >= 5'd24) || m_unk);                                  // [INV-UNK]  m_unk is set by the install that wrote the pin
      assert(!m_pend || m_en);                                                       // [INV-PEND-EN]
    end

    // covers of the pin 24..31 split: both sides of `m_unk` are reached with an event latched (so neither the ISA
    // comparison nor the S5 one is vacuous)
    always @(*) if (!init) begin
      cover(!m_unk && m_en && m_pin < 5'd24 && m_pend && w_pending_q[g]);              // C-ISA-PEND
      cover(m_unk && m_en && m_pin >= 5'd24 && m_cond == 2'd0 && m_pend && w_pending_q[g]);   // C-S5-PEND (level low reads constant true)
      cover(m_unk && m_en && m_pin >= 5'd24 && m_cond != 2'd0 && !m_pend && !w_pending_q[g]); // C-S5-NEVER (the other conditions never trigger)
    end

    // ---------------- previous-cycle history, for the rules ----------------
    reg         p_ok;                  // the previous cycle was not the initial one
    reg         p_req, p_first, p_rs_zero, p_rst, p_other, p_other_w;
    reg  [5:0]  p_op;
    reg  [31:0] p_rs, p_time;
    reg  [15:0] p_imm;
    reg  [23:0] p_pins, p_pprev;
    always @(posedge clk) begin
      p_ok <= !init;
      p_req <= mine; p_op <= u_op; p_first <= u_first; p_rs_zero <= u_rs_zero; p_rs <= u_a; p_imm <= u_imm;
      p_rst <= reset_g; p_time <= time_q; p_pins <= pins_q; p_pprev <= m_prev;
      p_other <= u_req && (u_tid != g);
      p_other_w <= u_req && (u_tid != g) && (u_op == `OP_WATCH || u_op == `OP_WAITE || u_op == `OP_WAITP);
    end

`ifdef WP_EXPOSED
    wire        r_en   = x_en[g];
    wire [4:0]  r_pin  = x_pin[5*g +: 5];
    wire [1:0]  r_cond = x_cond[2*g +: 2];
    wire [31:0] r_evt  = x_evt[32*g +: 32];
    wire        r_pend = w_pending_q[g];
    wire        r_ovr  = w_overrun_q[g];
    reg         p_en;  reg [4:0] p_pin;  reg [1:0] p_cond;  reg p_pend;  reg [31:0] p_evt;  reg p_ovr;
    always @(posedge clk) begin
      p_en <= r_en; p_pin <= r_pin; p_cond <= r_cond; p_pend <= r_pend; p_evt <= r_evt; p_ovr <= r_ovr;
    end

    // what the previous cycle was, in the rules' terms
    wire p_watch = p_req && (p_op == `OP_WATCH);
    wire p_arm   = p_watch || (p_req && p_op == `OP_WAITP && p_first);       // installs a configuration
    wire p_waitp_nf = p_req && (p_op == `OP_WAITP) && !p_first;
    wire p_wait  = (p_req && p_op == `OP_WAITE) || p_waitp_nf;               // a WAITE-like attempt
    wire p_tmo   = !p_rs_zero && reached(p_time, p_rs);                      // rs != r0 and TIME reached rs
    wire p_comp  = p_wait && (p_pend || p_tmo);                              // the attempt completes in c
    wire p_hold  = p_en && cond_holds(p_pins, p_pprev, p_pin, p_cond);       // enabled and the condition holds in c
    wire p_oedge = p_hold && p_pend && p_cond[1];                            // an edge while the event is still pending
    wire p_s5    = p_en && (p_pin >= 5'd24);                                 // the ISA leaves this watcher's reads open (NOTES-tio S5)
    // the previous cycle installed a configuration with a pin field of 24..31: what is stored is NOTES-tio S5's, not the ISA's
    wire p_s5inst = p_arm && (p_imm[4:0] >= 5'd24);

    // ---------------- [R] ISA 4.6 rules, directly on the RTL (one cycle of history) ----------------
    always @(*) if (!init && p_ok && !p_rst) begin
      // "WATCH imm writes the config, clears pending and overrun"; enable = imm[7]  (ISA 3, 4.6)
      if (p_watch) begin
        if (!p_s5inst) assert(r_en == p_imm[7] && r_pin == p_imm[4:0] && r_cond == p_imm[6:5]);   // [R-WATCH-CFG]
        assert(!r_pend && !r_ovr);                                                  // [R-WATCH-CLR]
      end
      // "the arming attempt of WAITP installs the configuration and clears pending and overrun at the
      //  end of its cycle" (enable = 1: WAITP is WATCH + WAITE + disable)
      if (p_req && p_op == `OP_WAITP && p_first) begin
        if (!p_s5inst) assert(r_en && r_pin == p_imm[4:0] && r_cond == p_imm[6:5]);               // [R-ARM-CFG]
        assert(!r_pend && !r_ovr);                                                  // [R-ARM-CLR]
      end
      // "While enabled, in each cycle where the condition holds: if pending is clear, set pending and
      //  evt_time = TIME" -- except in a cycle that writes the config or completes a wait
      if (!p_s5 && !p_arm && !p_comp && p_hold && !p_pend) begin
        assert(r_pend && r_evt == p_time);                                          // [R-LATCH]
      end
      // ... and only then: a pending that was not there before needs an enabled, holding condition
      if (!p_s5 && !p_pend && r_pend) begin
        assert(p_hold && !p_arm && !p_comp && r_evt == p_time);                     // [R-LATCH-ONLY]
      end
      // pending stays set, with the same evt_time, until a wait consumes it or a config write clears it
      if (!p_arm && !p_comp && p_pend) begin
        assert(r_pend && r_evt == p_evt);                                           // [R-STICKY]
      end
      // "else (edges only) set overrun": an edge while pending is set sets overrun, also in the cycle
      // in which the pending event is consumed ("a coincident edge sets overrun instead")
      if (!p_s5 && !p_arm && p_oedge) begin
        assert(r_ovr);                                                              // [R-OVR-EDGE]
      end
      // ... a level condition never does, and nothing but a config write clears it: overrun is
      // sticky and only set by the case above
      if (!p_s5 && !p_arm && !p_oedge) begin
        assert(r_ovr == p_ovr);                                                     // [R-OVR-HOLD]
      end
      // overrun stays until a config write (or reset) clears it, whatever the condition does
      if (!p_arm && p_ovr) begin
        assert(r_ovr);                                                              // [R-OVR-STICKY]
      end
      // "A WAITE or WAITP that completes in cycle c ... clears pending at the end of c, and a
      //  condition holding in c itself is not latched"
      if (p_comp) begin
        assert(!r_pend);                                                            // [R-COMP-CLR]
      end
      // "WAITP clears en at the end of its completing cycle; pin and cond keep their values"
      if (p_comp && p_waitp_nf) begin
        assert(!r_en && r_pin == p_pin && r_cond == p_cond);                        // [R-WAITP-EN]
      end
      // "re-arms on its first attempt only": no other cycle changes the configuration (a WAITP
      // attempt with u_first = 0 never rewrites it, whatever its imm)
      if (!p_arm && !(p_comp && p_waitp_nf)) begin
        assert(r_en == p_en && r_pin == p_pin && r_cond == p_cond);                 // [R-CFG-FROZEN]
      end
      // ISOLATION: a request of the other thread (or none) leaves this thread's watcher on its
      // own course -- the idle step, written out
      if (!p_req) begin
        assert(r_en == p_en && r_pin == p_pin && r_cond == p_cond);                 // [R-ISO-CFG]
        if (!p_s5) begin
          assert(r_pend == (p_pend | p_hold));                                      // [R-ISO-PEND]
          assert(r_ovr  == (p_ovr | p_oedge));                                      // [R-ISO-OVR]
          if (!p_pend && p_hold) assert(r_evt == p_time);                           // [R-ISO-EVT]
        end
        if (p_pend) assert(r_evt == p_evt);                                         // [R-ISO-EVT2]
      end
    end

    // The answer of WAITE / WAITP / WATCH in terms of the RTL's own state (no model)
    wire wait_now = mine && (u_op == `OP_WAITE || (u_op == `OP_WAITP && !u_first));
    wire tmo_now  = !u_rs_zero && reached(time_q, u_a);
    always @(*) if (!init) begin
      if (wait_now) begin
        assert(u_done == (r_pend || tmo_now));                                      // [R-WAIT-DONE]
        if (u_done &&  r_pend) assert(u_rd == r_evt  && !u_flag && u_flag_we);      // [R-WAIT-EVENT]  rd = evt_time, TO = 0
        if (u_done && !r_pend) assert(u_rd == time_q &&  u_flag && u_flag_we);      // [R-WAIT-TIMEOUT] rd = TIME, TO = 1
        if (u_rs_zero && !r_pend) assert(!u_done);                                  // [R-WAIT-NOTMO]  never completes on timeout with rs = r0
      end
      if (mine && u_op == `OP_WAITP && u_first) assert(!u_done);                    // [R-ARM-NODONE]
      if (mine && u_op == `OP_WATCH) assert(u_done && u_rd == 32'd0 && !u_flag_we); // [R-WATCH-DONE]
      assert(r_en || !r_pend);                                                      // [R-DISABLED-NOPEND] derived lemma
    end

    // ---------------- [R-UO] end to end: a POUT write in cycle c is stamped c+1 ----------------
    // ISA 4.6: "A POUT write executed in cycle c is in PINS[15:8] from cycle c+1, so a watcher on a uo
    // pin stamps it c+1".  Cycle c: POUT bit b (b in 10..15, the uo pins that are not host-owned)
    // changes, by whatever write -- an immediate OUTP / OUTPB / SETP / CLRP or a firing timed entry,
    // pout_exp being the spec'd POUT of cycle c+1 -- while thread g's watcher is enabled on pin b with
    // the matching edge condition (rising for 0 -> 1, falling for 1 -> 0) and has no event pending;
    // in cycle c thread g does not write its config (WATCH / WAITP arm), does not finish a WAITP, and
    // there is no reset; in cycle c+1 thread g's request is not an arm or a completing wait and there
    // is no reset.  Then in cycle c+2 pending is set and evt_time is TIME of cycle c+1.
    wire [15:0] uo_chg = (pout_exp ^ pout_q) & 16'hFC00;
    reg ant;
    integer i;
    wire arm_k  = mine && (u_op == `OP_WATCH || (u_op == `OP_WAITP && u_first));
    wire cmp_k  = wait_now && (r_pend || tmo_now);
    always @(*) begin
      ant = 1'b0;
      for (i = 10; i < 16; i = i + 1)
        if (uo_chg[i] && r_en && !r_pend && r_pin == i &&
            ((pout_exp[i] && r_cond == 2'd2) || (!pout_exp[i] && r_cond == 2'd3)))
          ant = 1'b1;
      if (reset_g || arm_k || (cmp_k && u_op == `OP_WAITP)) ant = 1'b0;
    end
    always @(posedge clk) begin
      uo_a[g] <= !init && ant;
      uo_b[g] <= !init && uo_a[g] && !arm_k && !cmp_k && !reset_g;
      uo_imm[g]   <= imm_wr;
      uo_timed[g] <= fire0 || fire1;
    end
    always @(*) if (!init && uo_b[g]) assert(r_pend && r_evt == uo_t);              // [R-UO-STAMP]

    // ---------------- covers (non-vacuity) ----------------
    // an event is latched, for each condition (observed on the RTL: pending rises in c+1, stamped c)
    wire latched = p_ok && !p_pend && r_pend && !p_rst;
    reg  arm_seen;           // cycle c was an arm and the new config holds in c+1 (so the event is stamped c+1)
    always @(posedge clk) arm_seen <= !init && p_ok && p_arm && r_en && cond_holds(pins_q, m_prev, r_pin, r_cond) &&
                                      !arm_k && !cmp_k && !reset_g;
    reg  lvl_a;              // cycle c completed a wait with a level condition holding (pending not latched in c)
    always @(posedge clk) lvl_a <= !init && p_ok && p_comp && p_hold && !p_cond[1] && !p_arm;
    always @(*) if (!init) begin
      cover(latched && p_cond == 2'd0 && p_hold);                                   // C-LATCH-LOW
      cover(latched && p_cond == 2'd1 && p_hold);                                   // C-LATCH-HIGH
      cover(latched && p_cond == 2'd2 && p_hold);                                   // C-LATCH-RISE
      cover(latched && p_cond == 2'd3 && p_hold);                                   // C-LATCH-FALL
      cover(p_ok && !p_ovr && r_ovr && p_cond == 2'd2 && p_oedge && !p_comp);       // C-OVR-RISE
      cover(p_ok && !p_ovr && r_ovr && p_cond == 2'd3 && p_oedge && !p_comp);       // C-OVR-FALL
      cover(p_ok && p_pend && p_hold && p_cond == 2'd0 && !p_comp && !p_arm && !r_ovr);   // C-NOOVR-LOW
      cover(p_ok && p_pend && p_hold && p_cond == 2'd1 && !p_comp && !p_arm && !r_ovr);   // C-NOOVR-HIGH
      cover(wait_now && r_pend && tmo_now && u_done && u_rd == r_evt && u_rd != time_q && !u_flag);   // C-PRIO-EVENT
      cover(wait_now && !r_pend && tmo_now && u_done && u_rd == time_q && u_flag);                    // C-TIMEOUT
      cover(wait_now && !r_pend && u_rs_zero && !u_done);                                             // C-NOTMO
      cover(wait_now && r_pend && !tmo_now && u_done && !u_flag && !u_rs_zero);                       // C-EVENT-ONLY
      cover(p_ok && p_comp && p_pend && p_hold && p_cond == 2'd2 && r_ovr && !p_ovr);                 // C-COINC-RISE
      cover(p_ok && p_comp && p_pend && p_hold && p_cond == 2'd3 && r_ovr && !p_ovr);                 // C-COINC-FALL
      cover(p_ok && p_comp && !p_pend && p_hold && !r_pend && !r_ovr);                                // C-COMP-NOLATCH
      cover(p_ok && p_watch && p_pend && !r_pend);                                                    // C-WATCH-CLR
      cover(p_ok && p_watch && !p_imm[7] && !r_en && p_ovr && !r_ovr);                                // C-WATCH-OFF
      cover(mine && u_op == `OP_WAITP && u_first && !u_done);                                         // C-WAITP-ARM
      cover(wait_now && u_op == `OP_WAITP && u_done && r_pend);                                       // C-WAITP-DONE
      cover(p_ok && p_waitp_nf && p_imm[6:0] != {p_cond, p_pin} && !p_comp && p_en &&
            r_en == p_en && r_pin == p_pin && r_cond == p_cond);                                      // C-WAITP-NOREARM
      cover(p_ok && p_waitp_nf && p_comp && !r_en && p_en && r_pin == p_pin);                         // C-WAITP-EN-CLR
      cover(p_ok && p_other && p_pend && r_pend);                                                     // C-ISO-PEND
      cover(p_ok && p_other && p_hold && !p_pend && r_pend);                                          // C-ISO-LATCH
      cover(lvl_a && r_pend && r_evt == time_q - 32'd1);                                              // C-RETRIG
      cover(uo_b[g] && r_pend && r_cond == 2'd2);                                                     // C-UO-STAMP-RISE
      cover(uo_b[g] && r_pend && r_cond == 2'd3);                                                     // C-UO-STAMP-FALL
      cover(uo_b[g] && r_pend && uo_imm[g] && r_pin >= 5'd10);                                         // C-UO-STAMP-IMM
      cover(uo_b[g] && r_pend && uo_timed[g]);                                                        // C-UO-STAMP-TIMED
      cover(latched && p_pin >= 5'd24 && p_cond == 2'd0);                                             // C-PIN-OUT-OF-RANGE (reads 0)
      cover(p_ok && p_arm && p_hold && !r_pend);                                                      // C-ARM-CYCLE-NOLATCH (old config holds in the arming cycle)
      cover(p_ok && p_other_w && p_pend && r_pend && r_evt == p_evt);                                 // C-ISO-OTHER-WAIT-PENDING
      cover(p_ok && p_other_w && p_hold && !p_pend && r_pend && r_evt == p_time);                     // C-ISO-OTHER-WAIT-LATCH
      cover(p_ok && p_other_w && p_en && r_en && r_pin == p_pin && r_cond == p_cond);                 // C-ISO-OTHER-WAIT-CFG
      cover(arm_seen && r_pend && r_evt == time_q - 32'd1);                                           // C-EARLIEST (event in the cycle after the arm)
    end
`endif // WP_EXPOSED

  end endgenerate

  // ==========================================================================================
  // [P] Where `pins_q` comes from (ISA 1.4, 4.4, 4.5)
  // ==========================================================================================
  // [P-SYNC]  "bits [7:0] and [23:16] are pad inputs passed through a 2-flop synchronizer (2-cycle
  //           latency)".  Checked from the second cycle after a reset on (the reset value of the
  //           flops is not specified by the ISA).
  reg [7:0] h_uio1, h_uio2, h_ui1, h_ui2;
  reg [1:0] age;
  always @(posedge clk) begin
    h_uio1 <= uio_in; h_uio2 <= h_uio1; h_ui1 <= ui_in; h_ui2 <= h_ui1;
    if (rst) age <= 2'd0; else if (age != 2'd2) age <= age + 2'd1;
  end
  always @(*) if (!init && age == 2'd2) begin
    assert(pins_q[7:0]   == h_uio2);                                                // [P-SYNC-UIO]
    assert(pins_q[23:16] == h_ui2);                                                 // [P-SYNC-UI]
  end
  // [P-SELF]  "bits [15:8] are POUT[15:8] (own driven value, no delay)"; ARCH 6: pins_q[15:8] = pout_q[15:8]
  always @(*) if (!init) assert(pins_q[15:8] == pout_q[15:8]);                      // [P-SELF]
  // [R-TO-ONLY]  "TO is written by WAITE, WAITP, PUSHNB and POPNB ... No other instruction changes it": of the
  //              timed-I/O ops only WAITE and WAITP write the flag.
  always @(*) if (!init && u_req && u_op != `OP_WAITE && u_op != `OP_WAITP) assert(!u_flag_we);   // [R-TO-ONLY]
  // [P-HOST]  bits 8, 9 are host-owned: POUT never holds them
  always @(*) if (!init) assert(pout_q[9:8] == 2'b00);                              // [P-HOST]

  // [P-PAD]  the pad drive of the uio pins (ISA 1.4 / ARCH 6): "DIR[i] = 1: uio[i] driven (OE = 1)";
  //          "OD[i] = 1: open-drain: uio_oe[i] = ~POUT[i], uio_out[i] = 0"; pin_drive = POUT with the
  //          serializer override on top.  Together with [P-POUT] (POUT in c+1), [P-SYNC] (two flops) this
  //          is the chain behind "on a uio pin the pad and the input synchronizer add two more cycles
  //          (c+3)"; the pad itself (a board that follows the driven value) is outside the chip.
  wire [15:0] drive_exp = (pout_q & ~ser_ovr_mask) | (ser_ovr_val & ser_ovr_mask);
  always @(*) if (!init) begin
    assert(pin_drive == drive_exp);                                                 // [P-PAD-DRIVE]
    assert(uio_oe_q  == ((pcfg_q[15:8] & ~pin_drive[7:0]) | (~pcfg_q[15:8] & pcfg_q[7:0])));   // [P-PAD-OE]
    assert(uio_out_q == (~pcfg_q[15:8] & pin_drive[7:0]));                          // [P-PAD-OUT]
  end
  // [P-PINCFG]  "PINCFG rs: {OD[7:0], DIR[7:0]} = rs[15:0]", updated at the end of the execute cycle;
  //             reset value 0; nothing else changes it (a thread reset does not: NOTES-tio S9).
  wire [15:0] pcfg_exp = rst ? 16'h0000 : ((u_req && u_op == `OP_PINCFG) ? u_a[15:0] : pcfg_q);
  reg  [15:0] p_pcfg_exp; reg p_ok_c;
  always @(posedge clk) begin p_pcfg_exp <= pcfg_exp; p_ok_c <= !init; end
  always @(*) if (!init && p_ok_c) assert(pcfg_q == p_pcfg_exp);                    // [P-PINCFG]

  // [P-POUT]  "A POUT write executed in cycle c is in PINS[15:8] from cycle c+1": the POUT register in
  // cycle c+1 is pout_exp of cycle c.  Full form (exposed build): the head entries of both queues are
  // visible; plain build: only with both queues empty.
  reg [15:0] p_pout_exp; reg p_ok_g, p_qidle;
  always @(posedge clk) begin p_pout_exp <= pout_exp; p_ok_g <= !init; p_qidle <= q_idle; end
`ifdef WP_EXPOSED
  always @(*) if (!init && p_ok_g) assert(pout_q == p_pout_exp);                    // [P-POUT]
  // strengthening invariants for the induction (ASSERTED, not assumed): the synchronizer flops hold
  // the delayed pad inputs, and the edge-detect register is the previous cycle's PINS
  always @(*) if (!init) begin
    if (age != 2'd0) begin assert(x_uio_s0 == h_uio1); assert(x_ui_s0 == h_ui1); end                      // [INV-SYNC0]
    if (age == 2'd2) begin assert(x_uio_s1 == h_uio2); assert(x_ui_s1 == h_ui2); end                      // [INV-SYNC1]
    if (!m_prst) assert(x_prev == m_prev);                                          // [M-PREV]  (not in the cycle after a reset cycle)
  end
`else
  always @(*) if (!init && p_ok_g && p_qidle) assert(pout_q == p_pout_exp);         // [P-POUT-EMPTYQ]
`endif

endmodule
