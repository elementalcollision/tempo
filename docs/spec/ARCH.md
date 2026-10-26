# TEMPO Microarchitecture and Module Contracts — v0.1

Normative companion to `ISA.md`. All RTL is Verilog-2005 (`default_nettype
none`), single clock `clk`, synchronous active-high `rst` (derived from the
TT `rst_n` through a 2-flop synchronizer in the top level). No latches, no
tri-states inside the design, no generated clocks. Every module has
parameters with the defaults given here; the top level instantiates them
with the defaults.

## 1. Block diagram and file map

| File (`src/`) | Module | Responsibility |
|---|---|---|
| `tt_um_elementalcollision_tempo.v` | `tt_um_elementalcollision_tempo` | TT wrapper: reset sync, pin split, instantiates `tempo_top` |
| `tempo_top.v` | `tempo_top` | glue: core, arbiter, memory, TIO, SER block, CRC block, SYS, HOST; unit response mux |
| `tempo_core.v` | `tempo_core` | barrel core: fetch/execute, register files, ALU, thread control |
| `tempo_alu.v` | `tempo_alu` | combinational ALU incl. funnel shifter, BFE, SEXT, BREV, compare |
| `tempo_arb.v` | `tempo_arb` | single-port memory arbiter (core vs host, 16-cycle steal) |
| `tempo_mem.v` | `tempo_mem` | memory wrapper; `IMPL` = `"generic"` \| `"ihp"` \| `"dff"` |
| `tempo_tio.v` | `tempo_tio` | TIME, pin registers/synchronizers, timed-output FIFOs, timed sample, watchers; ops 0x34–0x3F (unchanged by the group encoding) |
| `tempo_ser.v` | `tempo_ser` | one serializer unit |
| `tempo_ser_block.v` | `tempo_ser_block` | two `tempo_ser`, decode of group opcode 0x1D (`u_sub`), pin override merge |
| `tempo_crc.v` | `tempo_crc` | one programmable CRC engine |
| `tempo_crc_block.v` | `tempo_crc_block` | one CRC per thread, decode of group opcode 0x1E (`u_sub`) |
| `tempo_sys.v` | `tempo_sys` | H2C/C2H FIFOs, thread signals, host flags, IRQ, RDSTAT; group opcode 0x1F (`u_sub`) |
| `tempo_host.v` | `tempo_host` | SPI slave, command parser, CSRs, memory master, FIFO access |
| `tempo_fifo.v` | `tempo_fifo` | generic synchronous FIFO (`DEPTH`, `WIDTH`) with level output |
| `tempo_defs.vh` | – | opcode and CSR constants (`localparam`s via `include`) |

## 2. Global timing scheme (v0.3)

* `NT = 2` threads. A free-running 1-bit `phase` toggles every cycle
  (general form: a mod-NT counter).
* **Slot cycle** of thread T: `phase == T`. In it, T *executes* from
  operand/instruction registers (`x_ir`/`x_a`/`x_b`) captured at the clock
  edge just before the slot -- one slot ahead, when T is `~phase` -- rather
  than by reading its instruction register (IR) or the register file
  directly in the slot cycle itself; and, in the same cycle, T *issues* its
  next memory request: the fetch of `next_pc` (branch already resolved) or,
  for `LW/LB/SW/SB`, the data access itself.
* The cycle after a granted request (any phase) only **latches** the SRAM
  output: into `IR` for a fetch, into a write-back register for a load --
  unchanged from v0.2. Additionally, at the edge just before each thread's
  slot, that thread's current IR (whichever of `ir_r` or the arriving SRAM
  output applies, per the rule above) and both register-file read operands
  are captured into `x_ir`/`x_a`/`x_b`, so the execute path starts entirely
  from flops: neither the SRAM's clock-to-output (the slow-corner critical
  path removed in v0.2) nor the thread-select mux on `IR`/the register-file
  read (the signoff slow-corner critical path of the v0.2 layout) sits in
  the execute path any more.
* Costs are unchanged: one instruction per slot; a load or store takes two
  slots (execute + data access, then a write-back/fetch slot). A stalled
  instruction stays in the IR and re-executes in the next slot; its slot
  issues nothing (free for the host).

```
cycle:      0          1          2          3          4
phase:      0          1          0          1          0
T0:      X(I0)+fetch  IR<=I1     X(I1)+fetch  IR<=I2     X(I2)...
T1:      IR<=J0      X(J0)+fetch IR<=J1      X(J1)+fetch ...
```
(the fetch of I0/J0 was issued in the preceding slot)

## 3. `tempo_core`

```verilog
module tempo_core #(parameter NT = 2, parameter AW = 10) (
  input  wire        clk, rst,
  // memory request (issue cycle); rdata is valid in the next cycle
  output reg         mem_req,      // 1 = wants the port this cycle
  output reg         mem_we,
  output reg  [3:0]  mem_be,
  output reg  [AW-1:0] mem_addr,   // word address
  output reg  [31:0] mem_wdata,
  input  wire        mem_grant,    // arbiter granted the port this cycle
  input  wire [31:0] mem_rdata,    // registered SRAM output
  // thread control (from host CSRs)
  input  wire [NT-1:0] run,        // level
  input  wire [NT-1:0] step,       // one-cycle pulse: complete one instruction
  input  wire [NT-1:0] treset,     // one-cycle pulse: reset thread state
  input  wire [NT-1:0] resume,     // one-cycle pulse: clear halted
  input  wire [AW-1:0] pc_init_1,  // reset PC of thread 1 (thread 0 resets to 0)
  output wire [NT-1:0] halted,
  output wire [NT*8-1:0] haltcode, // packed, thread 0 in [7:0]
  output wire [NT*AW-1:0] pc_dbg,  // packed current PCs
  output reg         illegal,      // sticky until treset of any thread (host reads/clears)
  // unit request bus (execute cycle of the requesting thread)
  output reg         u_req,        // instruction is a unit op and is being attempted
  output reg         u_first,      // first attempt of this instruction (not a re-issue)
  output reg  [5:0]  u_op,
  output reg         u_f,
  output reg         u_tid,        // requesting thread (NT=2 ⇒ 1 bit; width = $clog2(NT) if NT>2)
  output reg  [31:0] u_a,          // value of rs
  output reg  [31:0] u_b,          // value of rt
  output reg  [15:0] u_imm,
  output reg  [2:0]  u_sub,        // rt field of the instruction: sub-opcode of the SER/CRC/SYS groups
  output reg         u_rs_zero,    // rs field == r0 (used by WAITE "no timeout")
  input  wire        u_done,       // combinational: instruction completes this cycle
  input  wire [31:0] u_rd,         // result to write to rd when done
  input  wire        u_flag,       // new TO flag value when done (only for ops that define TO)
  input  wire        u_flag_we     // 1 = write TO with u_flag on completion
);
```

Per-thread state (`NT` copies): `pc[AW-1:0]`, `ir[31:0]`, `ir_valid`,
`ir_fresh`, `fetch_pending` (a fetch was granted last cycle),
`data_pending` (a load's data access was granted last cycle),
`wb_pending`/`wb_data[31:0]` (load data awaiting write-back),
`mem_rd[2:0]`, `mem_byte`, `mem_lo[1:0]`, `halted`, `haltcode[7:0]`,
`to_flag`, `step_arm`, `regs[1..7][31:0]`.

Slot-cycle rules for thread T (v0.2; `active = (run | step_arm) & !halted`):
1. If `wb_pending`: write `rd` from the latched load data (word, or byte
   lane `mem_lo` zero-extended), clear it, and issue a fetch of `pc`.
2. Else if `ir_valid && active`: execute `instr = ir` (`u_first =
   ir_fresh`). For `LW/LB/SW/SB` the data access is issued now
   (`we = is_store`, byte enables per lane, `SB` data replicated into all
   lanes) and the instruction completes iff it is granted. Otherwise, when
   the instruction completes, the fetch of `next_pc` is issued (except after
   `HALT`).
3. Else if `active && !ir_valid`: issue a fetch of `pc`.
4. Else: `mem_req = 0` (slot is free).

In the cycle after a granted fetch: `ir <= mem_rdata`, `ir_valid <= 1`,
`ir_fresh <= 1`. After a granted load: `wb_data <= mem_rdata`,
`wb_pending <= 1`. A host `pc_we` while the thread is stopped discards a
prefetched IR.
Execute details:
3. Decode `instr`, read `rs`, `rt` (from the register file; r0 = 0),
   compute ALU result / branch target / memory address.
4. Determine `done`: 1 for non-unit ops; `u_done` for unit ops. Unit ops
   are opcodes 0x34–0x3F (TIO) and the group opcodes 0x1D (SER), 0x1E (CRC),
   0x1F (SYS); the `rt` field is exported as `u_sub`. Ops that always
   complete (0x36, 0x38 f=0, 0x39 f=0, 0x3A, 0x3B, ...) are still routed
   through the unit bus and the unit returns `u_done = 1`.
5. If `done`: write `rd` (ALU result, link, `u_rd` — for every unit op,
   since instructions without a destination encode rd = r0), update `pc`
   (`pc+1`, branch target, jump target), `ir_valid <= 0`, `to_flag` per
   `u_flag_we`; for `LW/LB/SW/SB` set `mem_pending` and friends; for
   `HALT` set `halted`, `haltcode`; if `step_arm` clear it.
   If `!done`: the IR is kept, `ir_fresh <= 0`, `pc` unchanged.
6. Unknown opcode: treated as `NOP`, `illegal <= 1`.

`treset[T]`: clears all per-thread state, `pc <= (T==0) ? 0 : pc_init_1`,
registers to 0. `resume[T]`: `halted <= 0`. `step[T]`: `step_arm <= 1`
(acts as `run` until one instruction completes).

Register file: 7 x 32-bit flops per thread; two combinational read ports,
one write port; written only in the thread's execute cycle. No forwarding
is ever required because a thread's next read happens ≥ NT−1 cycles after
its write. Writes to r0 are dropped.

ALU (`tempo_alu`) is purely combinational: `a`, `b`, `op`, `imm`, results
`y[31:0]`, `lt`, `ltu`, `eq`.

## 4. `tempo_arb` and `tempo_mem`

```verilog
module tempo_arb #(parameter AW = 10, parameter STEAL = 16) (
  input  wire clk, rst,
  // core (higher priority unless host has waited STEAL cycles)
  input  wire c_req, c_we, input wire [3:0] c_be, input wire [AW-1:0] c_addr, input wire [31:0] c_wdata,
  output wire c_grant,
  // host
  input  wire h_req, h_we, input wire [3:0] h_be, input wire [AW-1:0] h_addr, input wire [31:0] h_wdata,
  output wire h_grant,          // same cycle; rdata valid next cycle
  output reg  h_rvalid,         // registered h_grant & !h_we
  // memory
  output wire m_en, m_we, output wire [3:0] m_be, output wire [AW-1:0] m_addr, output wire [31:0] m_wdata
);
```
Rule: `h_grant = h_req & (!c_req | steal)`; `c_grant = c_req & !h_grant`;
`steal` = host has been requesting for ≥ STEAL consecutive cycles without
a grant. `m_en = c_grant | h_grant`.

```verilog
module tempo_mem #(parameter AW = 10, parameter IMPL = "generic") (
  input  wire clk, rst,
  input  wire en, we, input wire [3:0] be, input wire [AW-1:0] addr, input wire [31:0] wdata,
  output wire [31:0] rdata   // registered; holds value until next enabled read
);
```
* `IMPL="generic"`: `reg [31:0] mem[0:2**AW-1]` with byte enables — used
  for simulation and FPGA (inferred BRAM).
* `IMPL="ihp"`: instantiates `RM_IHPSG13_1P_1024x32_c2_bm_bist` with
  `A_MEN=1`, `A_WEN=we&en`, `A_REN=en&!we`, `A_BM` = byte-enable expanded
  to bits, `A_DLY=1`, BIST inputs tied off. Behaviour matches "generic"
  (write-through not relied upon).
* `IMPL="dff"`: same as generic but `AW` may be reduced (fallback if the
  macro flow fails).

Read-after-write to the same address in consecutive cycles is never
required by the core (a thread's fetch never immediately follows its own
store to the same word in the *same* slot); the host must not rely on it
either.

## 5. Unit request bus and response mux

All units share the `u_*` bus. Each unit decodes the opcodes it owns and
drives its own `done/rd/flag/flag_we`; `tempo_top` selects by opcode range:

| Opcode | Unit | Sub-opcode (`u_sub` = rt field) |
|---|---|---|
| 0x34–0x3F | `tempo_tio` | – |
| 0x1D (`SER`) | `tempo_ser_block` | 0 SCFG, 1 SPER, 2 SSTART, 3 SOUT, 4 SIN, 5 SSTAT, 6 SSTOP; `u_f` = unit |
| 0x1E (`CRC`) | `tempo_crc_block` | 0 CRCCFG, 1 CRCINIT, 2 CRCPOLY, 3 CRCFEED, 4 CRCRD |
| 0x1F (`SYS`) | `tempo_sys` | 0 PUSH, 1 POP, 2 SIGSET, 3 SIGCLR, 4 WAITSIG, 5 IRQ, 6 RDSTAT; `u_f` = NB/C variant |

Contract for every unit op:
* The unit may change state only in a cycle where `u_req` is high and the
  op belongs to it. It must be **idempotent under re-issue**: if it returns
  `done = 0`, a later identical request (same thread, same op) must
  continue, not restart, the operation. `u_first` marks the first attempt.
* When `done = 1` the unit performs its side effects in that same cycle
  (registered at the clock edge) and the core commits.
* A thread reset (`treset[T]`, delivered to all units) must clear any
  per-thread pending state (armed samples, watcher, timed-output FIFO,
  CRC unaffected).

## 6. `tempo_tio`

```verilog
module tempo_tio #(parameter NT = 2, parameter TOQ_DEPTH = 2) (
  input  wire clk, rst,
  input  wire time_rst,                   // host pulse: TIME <= 0
  output reg  [31:0] time_q,
  // pads
  input  wire [7:0]  uio_in, input wire [7:0] ui_in,
  output wire [15:0] pout_q,              // POUT register (for host readback)
  output wire [15:0] pcfg_q,              // {OD, DIR}
  output wire [23:0] pins_q,              // synchronized pin vector
  output wire [15:0] pin_drive,           // final output values incl. serializer override
  output wire [7:0]  uio_oe_q,            // final OE for uio
  // serializer override
  input  wire [15:0] ser_ovr_mask, input wire [15:0] ser_ovr_val,
  // unit bus
  input  wire u_req, u_first, input wire [5:0] u_op, input wire u_f, input wire u_tid,
  input  wire [31:0] u_a, u_b, input wire [15:0] u_imm, input wire u_rs_zero,
  input  wire [NT-1:0] treset,
  output reg  u_done, output reg [31:0] u_rd, output reg u_flag, output reg u_flag_we,
  output wire [NT-1:0] late_q, output wire [NT-1:0] w_pending_q, w_overrun_q,
  output wire [NT*2-1:0] toq_level,       // per-thread fill level (0..2)
  input  wire [NT-1:0] late_clr           // pulse from RDSTATC
);
```
* `pins_q[7:0]`, `pins_q[23:16]` = 2-flop synchronized pads; `pins_q[15:8]
  = pout_q[15:8]`.
* `pin_drive = (pout_q & ~ser_ovr_mask) | (ser_ovr_val & ser_ovr_mask)`;
  bits 8,9 unused by the top level.
* `uio_oe_q[i] = od[i] ? ~pin_drive[i] : dir[i]`; `uio_out[i] = od[i] ? 0 : pin_drive[i]`.
* Timed-output FIFO per thread: entries `{t[31:0], val[15:0], mask[15:0]}`;
  head fires when `!(time_q - t)[31]` (signed ≥ 0); firing applies to
  `pout` at the clock edge; thread 1 applied after thread 0 in the same
  cycle. `OUTT/SETPT/CLRPT`: `done = !full`; on done push (val/mask per
  op; `SETPT`: val = 16'hFFFF, `CLRPT`: val = 0). If at push time
  `!(time_q - t)[31]` already, set `late[tid]`.
* Immediate ops: `OUTP/SETP/CLRP/PINCFG`: `done = 1`, apply at edge
  (timed firings win on overlapping bits in the same cycle).
* `INP`: `done = 1`, `u_rd = pins_q`. `RDTIME`: `u_rd = time_q`.
* `INT`: per-thread `{samp_armed, samp_t, samp_ready, samp_val[23:0]}`.
  `u_first` ⇒ arm (`samp_t <= u_a`, ready <= 0; if already reached ⇒ late).
  In each later cycle if armed and reached: capture `pins_q`, ready <= 1,
  armed <= 0. Request with `!u_first`: `done = samp_ready`, `u_rd =
  samp_val`, clear ready.
* `WAITT`: `done = !(time_q - (u_a + sext(u_imm)))[31]`.
* Watcher per thread as in ISA 4.6; `WATCH` writes config, clears state,
  done = 1. `WAITE`: `done = pending | (timeout && !u_rs_zero)`, `u_rd =
  pending ? evt_time : time_q`, `u_flag = !pending`, `u_flag_we = 1`.
  `WAITP`: on `u_first` write config from `u_imm` (enable = 1) and clear
  state, return `done = 0`; afterwards as `WAITE`; on done set `en <= 0`.
* Edge detection uses `pins_q` of this cycle vs the previous cycle.
  Priority in the `pending` update: a config write (`WATCH`, `WAITP` arm)
  clears it, else a completing wait clears it, else a condition holding
  with `pending` clear sets it with `evt_time <= time_q`; a condition
  holding with `pending` set (edge conditions) sets `overrun`
  independently, so an edge coincident with the consumption is counted as
  an overrun rather than absorbed (NOTES-tio.md S7). Cycle-level
  consequences for programs are listed in ISA.md 4.6.

## 7. `tempo_ser` / `tempo_ser_block`

```verilog
module tempo_ser (
  input  wire clk, rst,
  input  wire [31:0] time_q, input wire [23:0] pins_q,
  // register writes (one-cycle strobes with data)
  input  wire cfg_we, per_we, start_we, stop, input wire [31:0] wdata,
  input  wire tx_we, input wire [4:0] tx_nbits,  output wire tx_ready,  // hold register free
  input  wire rx_arm, input wire [4:0] rx_nbits,  input wire rx_pop, output wire rx_valid, output wire [31:0] rx_data,
  output wire [31:0] status,
  output wire [15:0] ovr_mask, ovr_val      // pins this unit is currently driving
);
```
`tempo_ser_block` decodes `u_op == 0x1D` with `u_sub` and maps `SCFG/SPER/SSTART/SSTOP` to strobes with `done=1`;
`SOUT`: `done = tx_ready` (strobe on done); `SIN`: on `u_first` and the
receiver idle ⇒ `rx_arm`; `done = rx_valid` (pop on done); `SSTAT`:
`u_rd = status`. Unit index = `u_f`. Override merge: OR of both units'
masks; unit 1 wins on overlap.

Serializer internals (timeline mode): `t_next[31:0]` = next boundary,
`frac[7:0]` accumulator; `period[23:0].[7:0]`. At `SSTART`: `t_next <= t0`,
`frac <= 0`, `running <= 1`. When `!(time_q - t_next)[31]` and running ⇒
boundary event; `{t_next, frac} += period` (integer part + carry). A
half-period event for Manchester/master clock is computed by a second
accumulator at `t_next + (period >> 1)`. Boundary event handling: TX shift
one bit (or load holding register when the current word is done), RX
sample `pins_q[in_pin]`. Clocked mode: boundary/half events are replaced
by the rising/falling edges of `pins_q[clk_pin]` mapped through
`cpol/cpha`.

Pin override: when `tx_en`, `ovr_mask` includes `out_pin` (and `out_pin+1`
if `diff`); when `clk_gen`, includes `clk_pin`. Indexes ≥ 16 are ignored.

## 8. `tempo_crc`

```verilog
module tempo_crc (
  input  wire clk, rst,
  input  wire cfg_we, init_we, poly_we, input wire [31:0] wdata,
  input  wire feed_we, input wire [3:0] feed_n, input wire [7:0] feed_bits,  // bits already ordered LSB-first-to-feed by the block
  output wire [31:0] value
);
```
Internally left-aligned: `crc_l = value << (32-width)`. 8 unrolled steps,
`feed_n` selects how many apply. `tempo_crc_block` instantiates one per
thread and orders the bits per `refin`.

## 9. `tempo_sys`

FIFOs: `tempo_fifo #(WIDTH=32, DEPTH=4)` x2. Host side ports:
`h_push, h_push_data, h_pop, h_pop_data, h_c2h_level, h_h2c_level,
h_h2c_full, h_c2h_empty`. Flags: `flags_q[7:0]`, `flags_clr[7:0]` (host W1C).
`irq_mask[9:0]` from host; `irq = |(flags & mask[7:0]) | (mask[8] &
!c2h_empty) | (mask[9] & |halted)`. Signals `sig_q[7:0]`. Ops per ISA 4.9,
4.10; `RDSTAT` needs `to_flag`, `late`, watcher bits, levels, and whether the
other thread is active (`run & ~halted`, ISA.md 4.10) — passed in as inputs.

## 10. `tempo_host` — see `HOST.md`

SPI in the core clock domain: `sck`, `cs_n`, `mosi` pass through 2-flop
synchronizers; rising edge of `sck` samples `mosi`, falling edge updates
`miso`. Requires `f_sck ≤ f_clk / 6`. `cs_n` high resets the byte counter
and command state. The parser is a byte-level state machine.

## 11. Top-level pin assignment (`tt_um_elementalcollision_tempo`)

| TT pin | Function |
|---|---|
| `ui_in[0]` | host SPI SCK |
| `ui_in[1]` | host SPI CS_n |
| `ui_in[2]` | host SPI MOSI |
| `ui_in[7:3]` | user inputs (pin space 19..23) |
| `uo_out[0]` | host SPI MISO |
| `uo_out[1]` | IRQ (active high) |
| `uo_out[7:2]` | user outputs (pin space 10..15) |
| `uio[7:0]` | user bidirectional (pin space 0..7) |

## 12. Parameters summary

| Parameter | Default | Where |
|---|---|---|
| `NT` | 2 | core, tio, sys |
| `AW` | 10 | core, arb, mem |
| `TOQ_DEPTH` | 2 | tio |
| `FIFO_DEPTH` | 4 | sys |
| `STEAL` | 16 | arb |
| `MEM_IMPL` | "generic" (sim/FPGA) / "ihp" (ASIC) | top |
| `CRC_STEPS` | 8 | crc |
