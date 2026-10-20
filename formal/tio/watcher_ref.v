// watcher_ref.v -- reference model of ONE thread's watcher, written from docs/spec/ISA.md section 4.6
// (and the opcode rows WATCH / WAITE / WAITP of section 3, section 1.5 for "reached", ARCH.md section 6
// for the unit-bus answer).  It is not a transcription of src/tempo_tio.v: every statement below quotes the
// ISA sentence it implements, and the shape is the spec's (state {en, pin, cond} + {pending, evt_time,
// overrun}; a config write, a completing wait and a condition that holds are three separate cases, in the
// priority order ARCH.md section 6 states).  The model and the RTL meet only in the proof, which fails on
// any difference between them; the RTL's interface was known to the author, its logic was not copied.
//
// The module is the combinational next-state / answer function; the registers live in the caller, so
// the same function can be (a) clocked as the reference, and (b) applied to the RTL's own state to state
// "what a cycle without a request does" (thread isolation).
//
// Condition encoding (ISA 4.6): 0 = level low, 1 = level high, 2 = rising edge, 3 = falling edge.
`default_nettype none
`include "tempo_defs.vh"

module wref_next (
    // ---- state at the start of the cycle ----
    input  wire        en_i,
    input  wire [4:0]  pin_i,
    input  wire [1:0]  cond_i,
    input  wire        pend_i,
    input  wire [31:0] evt_i,
    input  wire        ovr_i,
    // ---- the cycle ----
    input  wire [23:0] pins,        // PINS of this cycle (the registered vector, ISA 1.4 / 4.6)
    input  wire [23:0] pins_prev,   // PINS of the previous cycle
    input  wire [31:0] now,         // TIME of this cycle
    input  wire        req,         // a unit request of THIS thread is on the bus
    input  wire [5:0]  op,
    input  wire        first,       // first attempt of the instruction (ARCH 5)
    input  wire        rs_zero,     // rs field is r0
    input  wire [31:0] rs,          // value of rs
    input  wire [15:0] imm,
    input  wire        reset,       // global reset or this thread's reset
    // ---- state at the end of the cycle ----
    output reg         en_o,
    output reg  [4:0]  pin_o,
    output reg  [1:0]  cond_o,
    output reg         pend_o,
    output reg  [31:0] evt_o,
    output reg         ovr_o,
    // ---- the answer on the unit bus if the request is WATCH / WAITE / WAITP ----
    output wire        done,
    output wire [31:0] rd,
    output wire        to_val,      // TO (u_flag)
    output wire        to_we,       // TO is written (u_flag_we)
    // ---- helpers (covers / explicit rules) ----
    output wire        is_arm,      // WATCH, or the arming attempt of WAITP
    output wire        completes,   // a WAITE / WAITP attempt completes in this cycle
    output wire        timed_out,   // rs != r0 and TIME has reached rs
    output wire        holds,       // the enabled watcher's condition holds in this cycle
    output wire        is_edge
);
    wire is_watch = req && (op == `OP_WATCH);
    wire is_waite = req && (op == `OP_WAITE);
    wire is_waitp = req && (op == `OP_WAITP);

    // "WATCH, and the arming attempt of WAITP, install the configuration" (4.6, cycle-level rules)
    assign is_arm = is_watch || (is_waitp && first);
    // "WAITP is WATCH + WAITE + disable ... it re-arms on its first attempt only": every later
    // attempt of WAITP behaves as a WAITE attempt.
    wire is_wait_attempt = is_waite || (is_waitp && !first);

    // ISA 1.5: "TIME has reached t" means signed(TIME - t) >= 0.
    wire signed [31:0] dt = now - rs;
    wire reached = (dt >= 0);
    // ISA 4.6 / opcode map: "if rs is not r0 and TIME has reached rs"
    assign timed_out = (!rs_zero) && reached;
    // ISA 4.6: "WAITE completes when pending is set ... or, if rs is not r0 and TIME has reached rs";
    // "Events take priority over timeouts" (the result below picks the event first).
    assign completes = is_wait_attempt && (pend_i || timed_out);

    // ISA 4.6: conditions 0..3 on the registered PINS vector; "edges compare PINS in consecutive
    // cycles".  A pin index of 24..31 reads constant 0 (NOTES-tio.md S5; ISA is silent).
    wire [31:0] px = {8'h00, pins};
    wire [31:0] po = {8'h00, pins_prev};
    wire cur = px[pin_i];
    wire old = po[pin_i];
    reg  cond_hold;
    always @(*) begin
        case (cond_i)
            2'd0:    cond_hold = ~cur;            // level low
            2'd1:    cond_hold =  cur;            // level high
            2'd2:    cond_hold = ~old &  cur;     // rising edge
            default: cond_hold =  old & ~cur;     // falling edge
        endcase
    end
    assign is_edge = cond_i[1];
    // "While enabled, in each cycle where the condition holds"
    assign holds = en_i && cond_hold;

    // ---- the answer (ISA 3 / 4.6; ARCH 6) ----
    // WATCH completes in one slot; its unit-read data is 0 and it does not write TO (ISA 2, 4.6 last
    // paragraph).  The arming attempt of WAITP does not complete (ARCH 6: "done = 0").
    assign done   = is_watch || completes;
    // "rd = evt_time and TO = 0" by event; "rd = TIME and TO = 1" by timeout; events first.
    assign rd     = is_watch ? 32'd0 : (pend_i ? evt_i : now);
    assign to_val = ~pend_i;
    assign to_we  = is_wait_attempt;

    // ---- next state ----
    always @(*) begin
        en_o = en_i; pin_o = pin_i; cond_o = cond_i;
        pend_o = pend_i; evt_o = evt_i; ovr_o = ovr_i;
        if (reset) begin
            // ARCH 5: a thread reset clears the thread's watcher (a global reset likewise).
            en_o = 1'b0; pend_o = 1'b0; ovr_o = 1'b0;
        end else if (is_arm) begin
            // "WATCH imm writes the config, clears pending and overrun"; "the condition is first
            // evaluated in the next cycle".  WATCH: enable = imm[7]; WAITP always enables.
            en_o   = is_watch ? imm[7] : 1'b1;
            pin_o  = imm[4:0];
            cond_o = imm[6:5];
            pend_o = 1'b0;
            ovr_o  = 1'b0;
        end else if (completes) begin
            // "A WAITE or WAITP that completes in cycle c, by event or by timeout, clears pending at
            // the end of c, and a condition holding in c itself is not latched.  When the consumed
            // event was still pending in c, a coincident edge sets overrun instead."
            pend_o = 1'b0;
            if (holds && pend_i && is_edge) ovr_o = 1'b1;
            // "WAITP clears en at the end of its completing cycle; pin and cond keep their values."
            if (is_waitp) en_o = 1'b0;
        end else if (holds) begin
            // "if pending is clear, set pending and evt_time = TIME; else (edges only) set overrun."
            if (!pend_i) begin
                pend_o = 1'b1;
                evt_o  = now;
            end else if (is_edge) begin
                ovr_o = 1'b1;
            end
        end
    end
endmodule
