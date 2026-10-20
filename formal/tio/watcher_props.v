// watcher_props.v -- formal contract of the TEMPO watcher (docs/spec/ISA.md section 4.6, with 1.4, 1.5 and the
// unit-bus interface of docs/spec/ARCH.md section 6 / NOTES-tio.md), direct-assertion formulation (tasks prove pdr bmc cover cover0 cover1 pad padcover of watcher.sby).
//
// One assertion (or a small group) per sentence of ISA.md 4.6, each stated over the ports of tempo_tio and
// over the few registers of the watcher the ports do not show (en, pin, cond, evt_time, and the edge-detect
// register), which the job script makes ports with Yosys `expose` (open-source Yosys does not resolve
// hierarchical references).  Nothing here was copied from the RTL: every rule is written from the text of
// the spec, as a statement about two consecutive cycles ("what happens at the end of cycle t"), using copies
// q_* of the previous cycle's inputs and state.  On top of those, a symbolic-cycle formulation of the
// headline property (section SC) and an end-to-end check of "a POUT write in cycle c is stamped c+1" (UO).
//
// THREADS.  The watcher of one thread G is described; G is a solver-chosen constant ((* anyconst *)), so the
// proof covers both threads (G = 0 and G = 1) in one run, and the other thread (u_tid != G) is whatever the
// bus does.  `-DGSEL=0` / `-DGSEL=1` pin G for the cover runs, which then report each thread separately.
//
// ENVIRONMENT.  Exactly one fact in the main proof: the very first cycle is a reset cycle (`init`; the flip-flops
// of the RTL have no initial values, so the state of cycle 0 is arbitrary and the reset defines the start).
// Everything else is free in every cycle and unconstrained by any protocol: rst (a further reset can come at any
// time), time_rst, the pads uio_in / ui_in, the serializer override, treset of both threads, late_clr, and the
// whole unit bus (u_req, u_first, u_op, u_f, u_tid, u_a, u_b, u_imm, u_rs_zero), so a blocking op may be
// re-issued or abandoned in any pattern, WAITP may be re-issued with u_first = 1 or without ever having armed,
// ops of both threads interleave arbitrarily.  There is no `assume` in the main build; reset in the first cycle
// is `rst = init | rst_free`.  No assumption talks about internal state.  The one real assumption of the file
// (a pad that the chip drives reads the level it drives) is in section PAD, compiled only with -DPAD.
//
// PIN INDICES 24..31.  PINS is 24 bits wide and ISA.md says nothing about a watcher on pin 24..31 (reserved, "pin[4:0]"
// is 5 bits).  The ISA rules below are therefore stated only for watchers the ISA defines: a disabled one, or one on
// pin 0..23 (`okG`).  What an enabled watcher on pin 24..31 does is the contract of NOTES-tio.md S5 ("a defined
// constant 0 ... a hardening choice for out-of-spec configuration, not a functional path"): it is asserted by the
// separate, labelled S5_* group (section S5), which -DNO_S5 compiles out (tasks prove_isa), so a legitimate hardening
// change of that choice fails the S5 group only and none of the ISA rules.
//
// INT.  The last bullet of ISA 4.6 (INT captures the same registered PINS vector, a POUT write and a capture in the
// same cycle do not see each other) is checked by watcher_int_props.v, shared with the model formulation.
//
// SOUNDNESS.  Every rule about internal state is asserted.  The only link between the ghost registers of this
// file (prev_pins, the q_* copies) and the RTL is asserted too (I_prev).
`default_nettype none
`include "tempo_defs.vh"

module watcher_props (input wire clk);

  // ======================================================================================================
  // Environment: reset in the first cycle, everything else free.
  // ======================================================================================================
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;
  reg rst_free;
  always @(*) rst_free = $anyseq;
  wire rst = init | rst_free;                    // synchronous, active high; the first cycle is a reset cycle

  reg        time_rst, u_req, u_first, u_f, u_tid, u_rs_zero;
  reg [5:0]  u_op;
  reg [31:0] u_a, u_b;
  reg [15:0] u_imm, ser_ovr_mask, ser_ovr_val;
  reg [7:0]  uio_in, ui_in;
  reg [1:0]  treset, late_clr;
  always @(*) begin
    time_rst = $anyseq; u_req = $anyseq; u_first = $anyseq; u_f = $anyseq; u_tid = $anyseq; u_rs_zero = $anyseq;
    u_op = $anyseq; u_a = $anyseq; u_b = $anyseq; u_imm = $anyseq; ser_ovr_mask = $anyseq; ser_ovr_val = $anyseq;
    uio_in = $anyseq; ui_in = $anyseq; treset = $anyseq; late_clr = $anyseq;
  end

`ifdef GSEL
  wire G = `GSEL;                                // cover runs: one thread at a time
`else
  (* anyconst *) reg G;                          // the thread whose watcher is described (0 or 1)
`endif

  // ======================================================================================================
  // The unit under test.  The ports named \thr[..] and pins_prev are not in the RTL's port list: the job
  // script adds them with `expose`.
  // ======================================================================================================
  wire [31:0] time_q;
  wire [15:0] pout_q, pcfg_q, pin_drive;
  wire [23:0] pins_q;
  wire [7:0]  uio_oe_q, uio_out_q;
  wire        u_done, u_flag, u_flag_we;
  wire [31:0] u_rd;
  wire [1:0]  late_q, w_pending_q, w_overrun_q;
  wire [3:0]  toq_level;
  wire        en0, en1;                          // thr[g].w_en_q    watcher enable
  wire [4:0]  pin0, pin1;                        // thr[g].w_pin_q   watched pin
  wire [1:0]  cond0, cond1;                      // thr[g].w_cond_q  condition
  wire [31:0] evt0, evt1;                        // thr[g].w_evt_r   evt_time
  wire [23:0] ex_prev;                           // pins_prev        the edge-detect register
  wire        iarm0, iarm1, irdy0, irdy1;        // thr[g].int_armed_q / int_ready_q   the INT sampler (watcher_int_props.v)
  wire [31:0] it0, it1;                          // thr[g].int_t_q
  wire [23:0] iv0, iv1;                          // thr[g].int_val_q

  tempo_tio dut (
    .clk(clk), .rst(rst), .time_rst(time_rst), .time_q(time_q),
    .uio_in(uio_in), .ui_in(ui_in),
    .pout_q(pout_q), .pcfg_q(pcfg_q), .pins_q(pins_q), .pin_drive(pin_drive),
    .uio_oe_q(uio_oe_q), .uio_out_q(uio_out_q),
    .ser_ovr_mask(ser_ovr_mask), .ser_ovr_val(ser_ovr_val),
    .u_req(u_req), .u_first(u_first), .u_op(u_op), .u_f(u_f), .u_tid(u_tid),
    .u_a(u_a), .u_b(u_b), .u_imm(u_imm), .u_rs_zero(u_rs_zero), .treset(treset),
    .u_done(u_done), .u_rd(u_rd), .u_flag(u_flag), .u_flag_we(u_flag_we),
    .late_q(late_q), .w_pending_q(w_pending_q), .w_overrun_q(w_overrun_q), .toq_level(toq_level),
    .late_clr(late_clr),
    .\thr[0].w_en_q (en0),     .\thr[1].w_en_q (en1),
    .\thr[0].w_pin_q (pin0),   .\thr[1].w_pin_q (pin1),
    .\thr[0].w_cond_q (cond0), .\thr[1].w_cond_q (cond1),
    .\thr[0].w_evt_r (evt0),   .\thr[1].w_evt_r (evt1),
    .pins_prev(ex_prev),
    .\thr[0].int_armed_q (iarm0), .\thr[1].int_armed_q (iarm1),
    .\thr[0].int_ready_q (irdy0), .\thr[1].int_ready_q (irdy1),
    .\thr[0].int_t_q (it0),       .\thr[1].int_t_q (it1),
    .\thr[0].int_val_q (iv0),     .\thr[1].int_val_q (iv1));

  // ======================================================================================================
  // Spec vocabulary.
  // ======================================================================================================
  // ISA 1.5: "TIME has reached t" means signed(TIME - t) >= 0.
  function reached;
    input [31:0] now_v;
    input [31:0] t;
    reg   [31:0] d;
    begin d = now_v - t; reached = ~d[31]; end
  endfunction

  // ISA 4.6: conditions 0 = level low, 1 = level high, 2 = rising edge, 3 = falling edge; edges compare the
  // PINS vector of this cycle (cur) with the one of the previous cycle (old).  PINS is 24 bits wide: a pin
  // index 24..31 reads as constant 0 (NOTES-tio.md S5).
  function cond_holds;
    input [4:0]  pin;
    input [1:0]  cond;
    input [23:0] cur;
    input [23:0] old;
    reg   [31:0] cx, ox;
    reg          c, o;
    begin
      cx = {8'd0, cur}; ox = {8'd0, old};
      c = cx[pin];      o = ox[pin];
      case (cond)
        2'd0:    cond_holds = ~c;
        2'd1:    cond_holds = c;
        2'd2:    cond_holds = ~o & c;
        default: cond_holds = o & ~c;
      endcase
    end
  endfunction

  // ======================================================================================================
  // Ghost registers.
  //  prev_pins : "the previous cycle's PINS" (ISA 1.4, 4.6), nothing else: no reset convention.
  //  d1/d2     : the 2-flop synchroniser of ISA 1.4 as a delay line of the pad inputs (2-cycle latency).
  //  age       : cycles since the last reset, saturating at 2.  The ISA does not give the reset value of the
  //              synchroniser flops or of the edge-detect register, so the properties that talk about them
  //              (I_pins_uio, I_pins_ui, I_prev) are asserted only where it no longer matters (age == 2, resp.
  //              the previous cycle was not a reset).  The watcher itself cannot see those values: it is
  //              disabled in the first cycle after a reset (R_en), and an edge needs an enabled watcher.
  // ======================================================================================================
  reg [23:0] prev_pins;
  reg [7:0]  d1_uio, d2_uio, d1_ui, d2_ui;
  reg [1:0]  age;
  always @(posedge clk) begin
    prev_pins <= pins_q;
    d1_uio    <= uio_in;   d2_uio <= d1_uio;
    d1_ui     <= ui_in;    d2_ui  <= d1_ui;
    if (rst) age <= 2'd0; else if (age != 2'd2) age <= age + 2'd1;
  end

  // ======================================================================================================
  // The watcher of thread G, this cycle ("c"): state, and what the bus asks of it.
  // ======================================================================================================
  wire        pendG  = G ? w_pending_q[1] : w_pending_q[0];
  wire        ovrG   = G ? w_overrun_q[1] : w_overrun_q[0];
  wire        enG    = G ? en1   : en0;
  wire [4:0]  pinG   = G ? pin1  : pin0;
  wire [1:0]  condG  = G ? cond1 : cond0;
  wire [31:0] evtG   = G ? evt1  : evt0;
  wire        edgeG  = condG[1];                                              // conditions 2, 3
  wire        okG    = !enG || (pinG < 5'd24);                                    // the ISA defines this watcher's reads
  wire        s5G    = !okG;                                                      // enabled on pin 24..31: NOTES-tio S5, not the ISA
  wire        rqG    = u_req && (u_tid == G);                                 // an op of thread G
  wire        watchG = rqG && (u_op == `OP_WATCH);
  wire        armG   = rqG && (u_op == `OP_WAITP) && u_first;                 // arming attempt of WAITP
  wire        instG  = watchG | armG;                                         // installs a configuration
  // an install whose pin field is 24..31: the ISA leaves open what such a configuration does (NOTES-tio S5)
  wire        s5instG = instG && (u_imm[4:0] >= 5'd24);
  wire        attG   = rqG && ((u_op == `OP_WAITE) || ((u_op == `OP_WAITP) && !u_first));   // a wait attempt
  wire        toG    = !u_rs_zero && reached(time_q, u_a);                    // "rs is not r0 and TIME has reached rs"
  // ISA 4.6: WAITE completes when pending is set, or if rs is not r0 and TIME has reached rs.
  wire        compG  = attG && (pendG || toG);
  wire        finG   = compG && (u_op == `OP_WAITP);                          // WAITP completing
  // ISA 4.6: while enabled, the condition holds (on this cycle's registered PINS vector and the previous one).
  wire        evG    = okG && enG && cond_holds(pinG, condG, pins_q, prev_pins);   // (0 for a watcher the ISA leaves open)
  wire        otherG = u_req && (u_tid != G);                                 // an op of the other thread
  wire        wpnfG  = rqG && (u_op == `OP_WAITP) && !u_first;                // a non-first attempt of WAITP
  wire        clrG   = rst || (G ? treset[1] : treset[0]);                    // reset / thread reset of G

  // what cycle t looked like, seen from t+1
  reg        q_pend, q_ovr, q_en, q_ev, q_edge, q_watch, q_arm, q_inst, q_comp, q_fin, q_other, q_clr, q_rst, q_wpnf, q_ok, q_s5, q_s5inst;
  reg [4:0]  q_pin;
  reg [1:0]  q_cond;
  reg [31:0] q_evt, q_time;
  reg [15:0] q_imm;
  reg        q_time_rst;
  always @(posedge clk) begin
    q_pend <= pendG;  q_ovr <= ovrG;  q_en <= enG;  q_pin <= pinG;  q_cond <= condG;  q_evt <= evtG;
    q_ev <= evG;  q_edge <= edgeG;  q_watch <= watchG;  q_arm <= armG;  q_inst <= instG;  q_comp <= compG;
    q_fin <= finG;  q_other <= otherG;  q_clr <= clrG;  q_rst <= rst;  q_time <= time_q;  q_imm <= u_imm;
    q_time_rst <= time_rst;  q_wpnf <= wpnfG;  q_ok <= okG;  q_s5 <= s5G;  q_s5inst <= s5instG;
  end

  // ======================================================================================================
  // I.  The PINS vector and TIME (ISA 1.4, 1.5; ARCH 6).  The watcher reads this vector.
  // ======================================================================================================
  // ISA 1.4: pins [15:8] are POUT[15:8] (own driven value, no delay); ARCH 6: pins_q[15:8] = pout_q[15:8].
  always @(*) I_pins_uo: assert(pins_q[15:8] == pout_q[15:8]);
  // ISA 1.4: pins [7:0] and [23:16] are the pads passed through a 2-flop synchroniser (2-cycle latency).
  // (from the second cycle after a reset on: the ISA does not give the flops' reset value)
  always @(*) if (!init && age == 2'd2) begin
    I_pins_uio: assert(pins_q[7:0]   == d2_uio);
    I_pins_ui:  assert(pins_q[23:16] == d2_ui);
  end
  // ISA 4.6 / 1.4: the edge-detect register is the previous cycle's PINS ("run continuously from reset").  Links
  // the ghost prev_pins, used by every rule below, to the RTL register.  Not asserted in the cycle after a reset
  // cycle (the ISA does not give its reset value; the watcher is disabled then, so no rule depends on it).
  always @(*) if (!init && !q_rst) I_prev: assert(ex_prev == prev_pins);
  // ISA 1.5: TIME is 0 in the first cycle after reset and increments by one every clock; the host pulse
  // time_rst restarts it at 0 (ARCH 6).
  always @(*) if (!init) begin
    if (q_rst || q_time_rst) I_time_zero: assert(time_q == 32'd0);
    else                     I_time_inc:  assert(time_q == q_time + 32'd1);
  end

  // ======================================================================================================
  // W.  The watcher of thread G, rules about the transition from cycle t (q_*) to t+1 (the state now).
  // ======================================================================================================
  always @(*) if (!init) begin
    // ---- reset, thread reset (ARCH 5: a thread reset clears the watcher; reset clears everything) ----
    if (q_clr) begin
      R_en:   assert(!enG);
      R_pend: assert(!pendG);
      R_ovr:  assert(!ovrG);
    end else begin
      // ---- ISA 4.6 "WATCH imm writes the config" (pin = imm[4:0], cond = imm[6:5], enable = imm[7], ISA 3) ----
      if (q_watch && !q_s5inst) begin
        C_watch_en:   assert(enG   == q_imm[7]);
        C_watch_pin:  assert(pinG  == q_imm[4:0]);
        C_watch_cond: assert(condG == q_imm[6:5]);
      end
      // ---- "WAITP ... re-arms on its first attempt": pin = imm[4:0], cond = imm[6:5], enabled ----
      if (q_arm && !q_s5inst) begin
        C_arm_en:   assert(enG);
        C_arm_pin:  assert(pinG  == q_imm[4:0]);
        C_arm_cond: assert(condG == q_imm[6:5]);
      end
      // ---- "WAITP clears en at the end of its completing cycle; pin and cond keep their values" ----
      if (q_fin) begin
        C_fin_en:   assert(!enG);
        C_fin_keep: assert(pinG == q_pin && condG == q_cond);
      end
      // ---- nothing else touches the configuration: not WAITE, not a non-completing or non-first WAITP,
      //      not any other op, not the other thread's WATCH / WAITP ----
      if (!q_inst && !q_fin) C_hold: assert(enG == q_en && pinG == q_pin && condG == q_cond);

      // ---- pending ----
      // "WATCH ... clears pending ... at the end of its cycle; the condition is first evaluated the next cycle"
      // (the arming attempt of WAITP likewise): a condition holding in the installing cycle is not latched.
      if (q_inst)                     P_install: assert(!pendG);
      // "A WAITE or WAITP that completes in cycle c, by event or by timeout, clears pending at the end of c,
      //  and a condition holding in c itself is not latched."
      else if (q_comp)                P_consume: assert(!pendG);
      // (a watcher on pin 24..31: the ISA leaves its condition open, section S5 has the NOTES-tio reading)
      else if (!q_ok)                 ;
      // "While enabled, in each cycle where the condition holds: if pending is clear, set pending and
      //  evt_time = TIME"
      else if (q_ev && !q_pend) begin
        P_set:   assert(pendG);
        P_stamp: assert(evtG == q_time);
      end
      // nothing else changes pending (a held event stays, a clear pending stays clear)
      else                            P_hold: assert(pendG == q_pend);
      // a pending event stays until a wait consumes it or a config write clears it, whatever the condition does
      if (q_pend && !q_inst && !q_comp) P_sticky: assert(pendG);
      // the timestamp of a pending event is not overwritten by a later event ("else (edges only) set overrun")
      if (q_pend && pendG)            P_keep_evt: assert(evtG == q_evt);

      // ---- overrun ----
      // "WATCH ... clears pending and overrun"; the arming attempt of WAITP likewise
      if (q_inst)                              O_install: assert(!ovrG);
      else if (!q_ok)                          ;
      // "else (edges only) set overrun": a held event and an edge: overrun, also when this very cycle consumes
      // the pending event ("When the consumed event was still pending in c, a coincident edge sets overrun")
      else if (q_ev && q_pend && q_edge)       O_edge: assert(ovrG);
      // nothing else sets or clears it
      else                                     O_hold: assert(ovrG == q_ovr);
      // "(edges only)": a LEVEL condition never sets overrun
      if (q_ev && q_pend && !q_edge && !q_inst) O_level_never: assert(ovrG == q_ovr);
      // overrun stays until WATCH / the arming attempt of WAITP / a thread reset clears it, whatever the condition does
      if (q_ovr && !q_inst)                    O_sticky: assert(ovrG);
    end

    // ---- thread isolation (ISA 1.1: each thread has its own watcher): an op of the OTHER thread, whatever
    //      it is, leaves this watcher to run on its own: configuration kept, pending / overrun only moved by
    //      this watcher's own condition, nothing cleared ----
    if (q_other && !q_clr) begin
      X_cfg:  assert(enG == q_en && pinG == q_pin && condG == q_cond);
      if (q_ok) begin
        X_pend: assert(pendG == (q_pend | q_ev));
        X_ovr:  assert(ovrG  == (q_ovr | (q_ev & q_pend & q_edge)));
        if (q_ev && !q_pend) X_evt: assert(evtG == q_time);
      end
      if (q_pend)          X_pend_kept: assert(pendG);                   // nothing the other thread does clears these
      if (q_ovr)           X_ovr_kept:  assert(ovrG);
      if (q_pend)          X_keep: assert(evtG == q_evt);
    end
  end

  // ---- a pending event needs an enabled watcher: ISA 4.6 sets pending only "while enabled", and WATCH with enable = 0
  //      and the WAITP that clears en at its completing cycle both clear pending in the same step; a thread reset
  //      clears both.  An invariant of every reachable state, asserted; it keeps the rules above robust to
  //      equivalent variants that differ only on the unreachable "pending but disabled" states.
  always @(*) if (!init) INV_pend_en: assert(!pendG || enG);

  // ---- "Level conditions re-trigger every cycle the level holds ... a level condition simply re-triggers in c+1"
  //      A WAITE completing in c by a pending event, while the level holds in c, is followed - if the level
  //      still holds in c+1 and nothing suppresses that cycle - by a new pending event in c+2 stamped TIME(c+1).
  reg        rt1, rt2;
  reg [31:0] rt_tq;
  always @(posedge clk) begin
    rt_tq <= time_q;
    rt1 <= !init && compG && pendG && !finG && evG && !edgeG && !clrG;
    rt2 <= !init && rt1 && !pendG && evG && !instG && !compG && !clrG;
  end
  always @(*) if (!init && rt2) L_retrigger: assert(pendG && evtG == rt_tq);

`ifndef NO_S5
  // ======================================================================================================
  // S5.  The contract of NOTES-tio.md S5 -- NOT the ISA, which is silent on a watcher on pin 24..31: PINS has 24 bits
  //      and an index 24..31 reads as a defined constant 0, in this cycle and in the previous one, so level low holds
  //      in every cycle and level high, rising and falling never hold ("cond=low reads constant-true,
  //      cond=high/rising/falling never trigger").  The same transition rules as above, for the watchers the ISA
  //      leaves open, in the one compact form: this group is the only place the choice is pinned, and -DNO_S5
  //      (task prove_isa) compiles it out.
  // ======================================================================================================
  always @(*) if (!init && !q_clr && q_s5inst) begin       // the configuration is stored as written
    S5_cfg:   assert(enG == (q_watch ? q_imm[7] : 1'b1) && pinG == q_imm[4:0] && condG == q_imm[6:5]);
  end
  always @(*) if (!init && !q_clr && q_s5) begin
    S5_pend:  assert(pendG == (q_inst ? 1'b0 : q_comp ? 1'b0 : (q_pend | (q_cond == 2'd0))));
    S5_ovr:   assert(ovrG  == (q_inst ? 1'b0 : q_ovr));                 // level low never sets overrun, the others never hold
    if (!q_inst && !q_comp && !q_pend && q_cond == 2'd0) S5_stamp: assert(evtG == q_time);
  end
`endif

  // ---- unit-bus answers of thread G's ops in the current cycle (ISA 3, 4.6; ARCH 6) ----
  always @(*) begin
    // "WATCH ... completes in one slot"; ISA 2: a unit op's read data is 0 for the TIO ops that have none
    if (watchG)         D_watch: assert(u_done);
    if (watchG)         D_watch_rd: assert(u_rd == 32'd0);
    // ARCH 6: the arming attempt of WAITP returns done = 0 (the wait starts with the next attempt)
    if (armG)           D_arm:   assert(!u_done);
    if (attG) begin
      // "WAITE completes when pending is set ... or, if rs is not r0 and TIME has reached rs"
      D_done:   assert(u_done == (pendG || toG));
      // "never completes on timeout with rs = r0"
      if (u_rs_zero) D_no_r0: assert(u_done == pendG);
      if (u_done) begin
        D_flag_we: assert(u_flag_we);
        // by event: rd = evt_time and TO = 0 -- "Events take priority over timeouts" (also when TIME has reached rs)
        if (pendG) begin
          D_evt_rd: assert(u_rd == evtG);
          D_evt_to: assert(!u_flag);
        end else begin
          // by timeout: rd = TIME and TO = 1
          D_to_rd:  assert(u_rd == time_q);
          D_to_to:  assert(u_flag);
        end
      end
    end
    // "TO is written by WAITE, WAITP, PUSHNB and POPNB ... No other instruction changes it": the timed-I/O unit
    // writes it for WAITE / WAITP only
    if (u_req && u_op != `OP_WAITE && u_op != `OP_WAITP) D_flag_other: assert(!u_flag_we);
  end

  // ======================================================================================================
  // U.  POUT writes reach PINS[15:8] in the next cycle (ISA 4.4, 4.6).  An immediate pin op executed in cycle t
  //     shows in PINS[15:8] from t+1 (a timed firing in the same cycle would win: only claimed with both timed
  //     output queues empty at t, which toq_level shows); without a write nothing moves.
  // ======================================================================================================
  reg        p_req, p_f, p_rst;
  reg [5:0]  p_op;
  reg [31:0] p_a;
  reg [15:0] p_imm;
  reg [3:0]  p_toq;
  reg [23:0] p_pins;
  always @(posedge clk) begin
    p_req <= u_req;  p_f <= u_f;  p_rst <= rst;  p_op <= u_op;  p_a <= u_a;  p_imm <= u_imm;  p_toq <= toq_level;
    p_pins <= pins_q;
  end
  wire        p_imm_op = p_req && ((p_op == `OP_OUTP) || (p_op == `OP_SETP && !p_f) || (p_op == `OP_CLRP && !p_f));
  wire [15:0] p_wval   = (p_op == `OP_OUTP) ? (p_f ? {16{p_a[0]}} : p_a[15:0]) :      // OUTP / OUTPB
                         (p_op == `OP_SETP) ? 16'hFFFF : 16'h0000;                    // SETP / CLRP
  wire [15:0] p_wmask  = p_imm & 16'hFCFF;                                            // bits 8, 9 are host-owned
  always @(*) if (!init && !p_rst && p_toq == 4'd0) begin
    if (p_imm_op) U_write: assert(pins_q[15:8] == ((p_pins[15:8] & ~p_wmask[15:8]) | (p_wval[15:8] & p_wmask[15:8])));
    else          U_hold:  assert(pins_q[15:8] == p_pins[15:8]);
  end

  // ======================================================================================================
  // SC.  Symbolic cycle.  The solver picks ONE cycle c (the first cycle in which the free input `pick` is
  //      high).  Ghost registers record what the cycle c looked like (condition, pending, which op, TIME),
  //      and the outcome is asserted afterwards, for ever:
  //        an enabled watcher whose condition holds in c
  //          - with pending clear (and not suppressed by the rules of ISA 4.6) is pending with
  //            evt_time == TIME(c) in c+1, stays pending with that very timestamp until WATCH / the arming
  //            attempt of WAITP / a completing WAITE or WAITP / a thread reset consumes it, and the WAITE
  //            that completes it returns that timestamp with TO = 0;
  //          - with pending set and an edge condition sets overrun, which stays set until WATCH / the
  //            arming attempt of WAITP / a thread reset.
  //      The suppressions are exactly those of the spec: the condition is not latched in a cycle in which
  //      WATCH / the arming attempt of WAITP installs a configuration, in which a WAITE / WAITP completes by
  //      timeout (pending was clear), or which resets the thread.
  // ======================================================================================================
  reg pick;
  always @(*) pick = $anyseq;
  reg picked = 1'b0;
  wire at_c = !init && !rst && pick && !picked;                        // the chosen cycle c

  reg [31:0] gt;                                                       // TIME in cycle c
  reg        c_valid;                                                  // this is c+1
  reg [1:0]  c_cond;
  reg        tr_pend = 1'b0, tr_ovr = 1'b0;                            // the latched event / the overrun of c is still there
  always @(posedge clk) begin
    if (at_c) begin
      picked <= 1'b1;  gt <= time_q;
    end
    c_valid <= at_c;  c_cond <= condG;
    tr_pend <= !(instG | compG | clrG) & (tr_pend | (at_c & evG & !pendG));
    tr_ovr  <= !(instG | clrG)         & (tr_ovr  | (at_c & evG & edgeG & pendG));
  end

  // outcome in c+1 (q_* is cycle c)
  always @(*) if (!init && c_valid) begin
    // (a) latched with the exact timestamp
    if (q_ev && !q_pend && !q_inst && !q_comp && !q_clr)
      SC_latched:   assert(pendG && evtG == gt);
    // (b) pending was set: an edge sets overrun (also in the cycle that consumes the pending event)
    if (q_ev && q_pend && q_edge && !q_inst && !q_clr)
      SC_overrun:   assert(ovrG);
    // (c) the suppressed cases: nothing is latched
    if (q_inst && !q_clr)                     SC_install:   assert(!pendG && !ovrG);
    if (q_comp && !q_inst && !q_clr)          SC_completed: assert(!pendG);
    // headline: an edge while enabled, not suppressed, is either latched with the exact timestamp or sets overrun
    if (q_ev && q_edge && !q_inst && !q_clr && !(q_comp && !q_pend))
      SC_head:      assert((!q_pend && pendG && evtG == gt) || (q_pend && ovrG));
  end
  // for ever after
  always @(*) if (!init) begin
    // ghost bookkeeping (asserted, not assumed): the tracking flags only exist once the cycle c has been picked,
    // and only the first pick sets `gt`
    if (tr_pend || tr_ovr || c_valid) SC_picked: assert(picked);
    if (tr_pend) begin
      SC_stays:     assert(pendG && evtG == gt);
      // the wait that consumes it completes and returns the timestamp of the edge cycle with TO = 0
      if (attG) begin
        SC_waite_done: assert(u_done);
        SC_waite_rd:   assert(u_rd == gt);
        SC_waite_to:   assert(!u_flag && u_flag_we);
      end
    end
    if (tr_ovr)     SC_ovr_stays: assert(ovrG);
  end

  // ======================================================================================================
  // UO.  "A POUT write executed in cycle c is in PINS[15:8] from c+1, so a watcher on a uo pin stamps it
  //      c+1" (ISA 4.6), end to end: an immediate pin op in cycle w that changes uo pin i (i in 10..15, bits
  //      8, 9 are host-owned) is seen by the watcher of thread G enabled on pin i with a condition the new
  //      level satisfies (level, or the edge in the direction of the change): unless that watcher is busy
  //      (pending already set, or a suppressing op / reset in w+1), it is pending in w+2 with evt_time =
  //      TIME(w) + 1.  No timed firing may be in flight in w (both timed-output queues empty, as on U), no
  //      reset / TIME restart in w.
  // ======================================================================================================
  wire [15:0] wval  = (u_op == `OP_OUTP) ? (u_f ? {16{u_a[0]}} : u_a[15:0]) : ((u_op == `OP_SETP) ? 16'hFFFF : 16'h0000);
  wire        imm_o = u_req && ((u_op == `OP_OUTP) || (u_op == `OP_SETP && !u_f) || (u_op == `OP_CLRP && !u_f));
  reg  [5:0]  uo_s1, uo_nb, uo_nb2, uo_s2;                             // bit k is uo pin 10 + k; uo_nb2: new level at w+2
  reg  [31:0] uo_tw1, uo_tw;                                           // TIME one / two cycles ago
  integer k;
  always @(posedge clk) begin
    uo_tw1 <= time_q;  uo_tw <= uo_tw1;                                // in w+2, uo_tw is TIME(w)
    for (k = 0; k < 6; k = k + 1) begin
      uo_s1[k] <= !init && imm_o && u_imm[10+k] && (wval[10+k] != pins_q[10+k]) && (toq_level == 4'd0) && !rst && !time_rst;
      uo_nb[k] <= wval[10+k];  uo_nb2[k] <= uo_nb[k];
      // the cycle w+1: the watcher is on this pin with a condition satisfied by the change, and is free
      uo_s2[k] <= !init && uo_s1[k] && enG && (pinG == 5'd10 + k) && !pendG && !instG && !compG && !clrG &&
                  (((condG == 2'd2 || condG == 2'd1) && uo_nb[k]) || ((condG == 2'd3 || condG == 2'd0) && !uo_nb[k]));
    end
  end
  always @(*) if (!init && (|uo_s2)) UO_stamp: assert(pendG && evtG == uo_tw + 32'd1);

  // ======================================================================================================
  // INT.  The last bullet of ISA 4.6: INT captures the same registered PINS vector, and a POUT write and a
  //       capture in the same cycle do not see each other (watcher_int_props.v, shared with the other wrapper).
  //       Thread G's sampler; the other thread's INT ops are free and must not disturb it (they are not `req`).
  // ======================================================================================================
  wire wr_chg = imm_o && (((wval ^ pout_q) & u_imm & 16'hFC00) != 16'd0);
`ifdef INT_NOCPL
  // task pdr: no coupling invariants (they are an aid of the k-induction; abc pdr finds what it needs, faster without)
  wint_check #(.EXPOSED(0)) int_chk (
    .clk(clk), .live(!init), .clr(clrG), .req(rqG && (u_op == `OP_INT)), .first(u_first), .rs(u_a),
    .time_q(time_q), .pins_q(pins_q), .wr_chg(wr_chg), .done(u_done), .rd(u_rd),
    .x_armed(1'b0), .x_ready(1'b0), .x_t(32'd0), .x_val(24'd0));
`else
  wint_check #(.EXPOSED(1)) int_chk (
    .clk(clk), .live(!init), .clr(clrG), .req(rqG && (u_op == `OP_INT)), .first(u_first), .rs(u_a),
    .time_q(time_q), .pins_q(pins_q), .wr_chg(wr_chg), .done(u_done), .rd(u_rd),
    .x_armed(G ? iarm1 : iarm0), .x_ready(G ? irdy1 : irdy0), .x_t(G ? it1 : it0), .x_val(G ? iv1 : iv0));
`endif

`ifdef PAD
  // ======================================================================================================
  // PAD.  "On a uio pin the pad and the input synchronizer add two more cycles (c+3)" (ISA 4.6).  This is the
  //       only part of the proof that needs an environment assumption, so it lives in its own build (tasks
  //       pad, padcover; -DPAD) and the main proof (prove, pdr, bmc, cover) does not have it:
  //         ASSUMPTION  a pad the chip drives (uio_oe_q[k]) reads the level it drives (uio_in[k] ==
  //         uio_out_q[k], in the same cycle): the board net follows the driver, nothing else fights it.
  //         It says nothing about a pad the chip does not drive, nor about any internal state.
  //       Property: an immediate pin op in cycle w that changes a driven uio pin k (the pad was driven to the
  //       other level in w, and is driven to the new level in w+1) is stamped TIME(w) + 3 by a watcher of
  //       thread G enabled on pin k with a condition the new level satisfies (same busy conditions as UO),
  //       with no reset and no TIME restart in w .. w+2.
  // ======================================================================================================
  integer pk;
  always @(*) for (pk = 0; pk < 8; pk = pk + 1) if (uio_oe_q[pk]) assume(uio_in[pk] == uio_out_q[pk]);

  reg [7:0]  pd_s1, pd_s2, pd_s3, pd_s4, pd_nb, pd_nb2, pd_nb3;       // stages w+1 .. w+4; bit k = uio pin k; pd_nbN: new level, N cycles after w
  reg [7:0]  pd_nb4;                                                   // new level, at w+4
  always @(posedge clk) pd_nb4 <= pd_nb3;
  reg [31:0] pd_t1, pd_t2, pd_t3;                                      // TIME(w) pipeline: at w+4 pd_t3 = TIME(w+1)
  reg [31:0] pd_tw;
  integer pj;
  always @(posedge clk) begin
    pd_t1 <= time_q;  pd_t2 <= pd_t1;  pd_t3 <= pd_t2;  pd_tw <= pd_t3;                 // at w+4: pd_tw = TIME(w)
    for (pj = 0; pj < 8; pj = pj + 1) begin
      // w: the write flips a driven pad
      pd_s1[pj] <= !init && imm_o && u_imm[pj] && (wval[pj] != uio_out_q[pj]) && uio_oe_q[pj] && (toq_level == 4'd0) &&
                   !rst && !time_rst;
      pd_nb[pj] <= wval[pj];  pd_nb2[pj] <= pd_nb[pj];  pd_nb3[pj] <= pd_nb2[pj];
      // w+1: the pad is driven to the new level
      pd_s2[pj] <= !init && pd_s1[pj] && uio_oe_q[pj] && (uio_out_q[pj] == pd_nb[pj]) && !rst && !time_rst;
      // w+2: nothing disturbs the synchroniser
      pd_s3[pj] <= !init && pd_s2[pj] && !rst && !time_rst;
      // w+3: the new level is in PINS; the watcher is on this pin, free, with a satisfied condition
      pd_s4[pj] <= !init && pd_s3[pj] && enG && (pinG == pj) && !pendG && !instG && !compG && !clrG &&
                   (((condG == 2'd2 || condG == 2'd1) && pd_nb3[pj]) || ((condG == 2'd3 || condG == 2'd0) && !pd_nb3[pj]));
    end
  end
  always @(*) if (!init && (|pd_s4)) PAD_stamp: assert(pendG && evtG == pd_tw + 32'd3);
  always @(*) if (!init) begin
    cv_pad_rise:  cover(|(pd_s4 & pd_nb4) && condG == 2'd2 && pendG && evtG == pd_tw + 32'd3);
    cv_pad_fall:  cover(|(pd_s4 & ~pd_nb4) && condG == 2'd3 && pendG && evtG == pd_tw + 32'd3);
    cv_pad_level: cover(|(pd_s4 & pd_nb4) && condG == 2'd1 && pendG && evtG == pd_tw + 32'd3);
  end
`endif

  // ======================================================================================================
  // Non-vacuity (task cover): every case the rules above are about is reachable.
  // ======================================================================================================
  always @(*) if (!init) begin
    // condition 0..3 latched with the exact stamp (watcher G, single event, nothing suppressing)
    cv_cond0: cover(!q_clr && q_ev && !q_pend && q_cond == 2'd0 && !q_inst && !q_comp && pendG && evtG == q_time);
    cv_cond1: cover(!q_clr && q_ev && !q_pend && q_cond == 2'd1 && !q_inst && !q_comp && pendG && evtG == q_time);
    cv_cond2: cover(!q_clr && q_ev && !q_pend && q_cond == 2'd2 && !q_inst && !q_comp && pendG && evtG == q_time);
    cv_cond3: cover(!q_clr && q_ev && !q_pend && q_cond == 2'd3 && !q_inst && !q_comp && pendG && evtG == q_time);
    // overrun on an edge with pending set; no overrun on a level
    cv_overrun_rise: cover(!q_clr && q_ev && q_pend && q_cond == 2'd2 && !q_ovr && !q_comp && ovrG && pendG);
    cv_overrun_fall: cover(!q_clr && q_ev && q_pend && q_cond == 2'd3 && !q_ovr && !q_comp && ovrG && pendG);
    cv_level_no_overrun_hi: cover(!q_clr && q_ev && q_pend && q_cond == 2'd1 && !q_inst && !ovrG && pendG);
    cv_level_no_overrun_lo: cover(!q_clr && q_ev && q_pend && q_cond == 2'd0 && !q_inst && !ovrG && pendG);
    // a coincident edge / level in the completion cycle
    cv_coincident_edge_consume: cover(!q_clr && q_comp && q_pend && q_ev && q_edge && !q_ovr && ovrG && !pendG);
    cv_coincident_edge_timeout: cover(!q_clr && q_comp && !q_pend && q_ev && q_edge && !ovrG && !pendG);
    cv_coincident_level_consume: cover(!q_clr && q_comp && q_pend && q_ev && !q_edge && !ovrG && !pendG);
    cv_coincident_level_timeout: cover(!q_clr && q_comp && !q_pend && q_ev && !q_edge && !ovrG && !pendG);
    // WATCH / arming attempt: condition in the installing cycle is not latched; clears pending and overrun
    cv_install_cycle_event: cover(!q_clr && q_inst && q_ev && !pendG && !ovrG);
    cv_watch_clears: cover(!q_clr && q_watch && q_pend && q_ovr && !pendG && !ovrG);
    cv_watch_en0: cover(!q_clr && q_watch && !q_imm[7] && !enG);
    cv_arm_clears: cover(!q_clr && q_arm && q_pend && q_ovr && !pendG && !ovrG && enG);
    // WAITP: finishing clears en, keeps pin/cond; later attempts do not re-arm
    cv_waitp_fin_keeps: cover(!q_clr && q_fin && q_en && !enG && pinG == q_pin && condG == q_cond && !pendG);
    cv_waitp_fin_event: cover(!q_clr && q_fin && q_pend && !enG);
    cv_waitp_fin_timeout: cover(!q_clr && q_fin && !q_pend && !enG);
    cv_waitp_nofirst_noarm: cover(!q_clr && q_wpnf && !q_comp && q_en && enG && {q_cond, q_pin} != q_imm[6:0] &&
                                  pinG == q_pin && condG == q_cond);
    // a completing WAITE leaves the configuration alone
    cv_waite_event_keeps_cfg: cover(!q_clr && q_comp && !q_fin && q_pend && enG && q_en && pinG == q_pin && condG == q_cond);
    // the other thread's ops do not disturb this watcher
    cv_other_thread_event: cover(!q_clr && q_other && q_ev && !q_pend && pendG && evtG == q_time);
    cv_other_thread_pending_kept: cover(!q_clr && q_other && q_pend && pendG && q_ovr && ovrG);
    cv_other_thread_overrun: cover(!q_clr && q_other && q_ev && q_pend && q_edge && !q_ovr && ovrG);
    // thread reset / reset
    cv_treset: cover(q_clr && !q_rst && q_pend && q_en && !pendG && !enG);
    cv_hold_pending: cover(!q_clr && !q_ev && q_pend && pendG && evtG == q_evt && q_en);
    // a watcher on pin 24..31 (NOTES-tio S5): level low holds every cycle, the other conditions never hold
    cv_s5_low:        cover(!q_clr && q_s5 && q_cond == 2'd0 && !q_pend && !q_inst && !q_comp && pendG && evtG == q_time);
    cv_s5_high_never: cover(!q_clr && q_s5 && q_cond == 2'd1 && !q_pend && !q_inst && !q_comp && !pendG);
    cv_s5_edge_never: cover(!q_clr && q_s5 && q_cond[1] && !q_pend && !q_inst && !q_comp && !pendG && !ovrG);
    // an enabled watcher the ISA defines (pin 0..23) is the generic case: the rules above are not vacuous for it
    cv_isa_pin_latch: cover(!q_clr && q_ev && q_ok && q_en && q_pin < 5'd24 && !q_pend && !q_inst && !q_comp && pendG && evtG == q_time);
    // the PINS vector: pads through the synchroniser
    cv_sync_uio: cover(!q_rst && pins_q[7:0] != 8'd0 && pins_q[7:0] != prev_pins[7:0]);
    cv_sync_ui:  cover(!q_rst && pins_q[23:16] != 8'd0 && pins_q[23:16] != prev_pins[23:16]);
    // POUT write visible in the next cycle
    cv_u_write: cover(!p_rst && p_toq == 4'd0 && p_imm_op && pins_q[15:8] != p_pins[15:8]);
    cv_level_retrigger: cover(rt2 && pendG && evtG == rt_tq);
    // symbolic cycle: each outcome
    cv_sc_cond0: cover(c_valid && q_ev && !q_pend && !q_inst && !q_comp && !q_clr && c_cond == 2'd0 && pendG && evtG == gt);
    cv_sc_cond1: cover(c_valid && q_ev && !q_pend && !q_inst && !q_comp && !q_clr && c_cond == 2'd1 && pendG && evtG == gt);
    cv_sc_cond2: cover(c_valid && q_ev && !q_pend && !q_inst && !q_comp && !q_clr && c_cond == 2'd2 && pendG && evtG == gt);
    cv_sc_cond3: cover(c_valid && q_ev && !q_pend && !q_inst && !q_comp && !q_clr && c_cond == 2'd3 && pendG && evtG == gt);
    cv_sc_overrun2: cover(c_valid && q_ev && q_pend && c_cond == 2'd2 && !q_inst && !q_clr && ovrG);
    cv_sc_overrun3: cover(c_valid && q_ev && q_pend && c_cond == 2'd3 && !q_inst && !q_clr && ovrG);
    cv_sc_overrun_consume: cover(c_valid && q_ev && q_pend && q_edge && q_comp && !q_inst && !q_clr && ovrG && !pendG);
    cv_sc_install: cover(c_valid && q_ev && q_inst && !q_clr && !pendG && !ovrG);
    cv_sc_timeout_suppressed: cover(c_valid && q_ev && !q_pend && q_comp && !q_inst && !q_clr && !pendG);
    cv_sc_waite_rd: cover(tr_pend && attG && u_done && u_rd == gt && !u_flag && gt != time_q);
    cv_sc_long_pending: cover(tr_pend && !c_valid && time_q - gt > 32'd3 && pendG);
    cv_sc_ovr_stays: cover(tr_ovr && !c_valid && ovrG && time_q - gt > 32'd3);
    // POUT write stamped c+1 on a uo pin, rising / falling / level
    cv_uo_rise:  cover(|(uo_s2 & uo_nb2) && condG == 2'd2 && pendG && evtG == uo_tw + 32'd1);
    cv_uo_fall:  cover(|(uo_s2 & ~uo_nb2) && condG == 2'd3 && pendG && evtG == uo_tw + 32'd1);
    cv_uo_level_hi: cover(|(uo_s2 & uo_nb2) && condG == 2'd1 && pendG && evtG == uo_tw + 32'd1);
    cv_uo_level_lo: cover(|(uo_s2 & ~uo_nb2) && condG == 2'd0 && pendG && evtG == uo_tw + 32'd1);
  end
  always @(*) begin
    // WAITE / WAITP results
    cv_prio:        cover(attG && pendG && toG && u_done && u_rd == evtG && !u_flag && evtG != time_q);
    cv_timeout:     cover(attG && !pendG && toG && u_done && u_rd == time_q && u_flag);
    cv_event_only:  cover(attG && pendG && !toG && u_done && !u_flag);
    cv_r0_wait:     cover(attG && u_rs_zero && u_a == 32'd0 && !pendG && !u_done);
    cv_waitp_first: cover(armG && !u_done);
    cv_waitp_again: cover(rqG && u_op == `OP_WAITP && !u_first && u_done && pendG);
    cv_watch_done:  cover(watchG && u_done);
  end
endmodule
