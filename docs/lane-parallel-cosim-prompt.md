# Prompt: lane-parallel gate-level co-simulation of TEMPO on Apple silicon (Metal/MLX)

> **Record.** The prompt that started the `lanes/` work on 2026-09-18, kept as written, but for one word generalised on 2026-12-27, as part of the record of AI use ([`AI_USAGE.md`](AI_USAGE.md)). It is not an instruction to a reader of this repository: `lanes/` exists, and [`../lanes/README.md`](../lanes/README.md) describes it.

*(Paste this into a new Claude Code session opened in this repository. Written 2026-09-18.)*

## Goal

Build `lanes/`, a lane-parallel simulator that runs thousands of random TEMPO
programs at once, one program per lane, on the synthesized gate-level netlist,
in lockstep with a vectorised instruction-set simulator, and compares every
lane the way `test/cosim` compares one program. First bit-sliced on the CPU
(64 lanes per 64-bit word, numpy), then on the Apple GPU through MLX (custom
Metal kernels via `mx.fast.metal_kernel`, or a hand-written Metal compute
kernel if MLX gets in the way). The aim is millions of random programs per
night on an M-series Mac against the netlist that goes to silicon, as a
verification-methodology result for the competition write-up, and to keep
finding cycle-level disagreements between the models.

The Apple Neural Engine is out of scope (not programmable for this); the GPU
is the target. Nothing in this project changes the RTL, the existing ISS
(`tools/tempo/iss.py`) or the existing co-simulation harness; those stay the
reference and the existing sweeps keep running as they are.

## What TEMPO is (read these first)

TEMPO is an open-source protocol-emulator ASIC (Jane Street competition,
IHP SG13CMOS5L through Tiny Tapeout, 6x4 tiles): a 2-way barrel-threaded
32-bit core with a 1024x32 SRAM, timestamped pin operations against a 32-bit
TIME counter, two serializers, per-thread CRC, an SPI host port and a 24-bit
pin space. Files to read, in this order:

- `README.md`, then `docs/spec/ISA.md` (instruction set, 85 mnemonics; the
  "Cycle-level rules" bullets in 4.6 and 4.7 are what the models must agree
  on) and `docs/spec/ARCH.md` sections 2 to 7 (microarchitecture, pin space,
  module contracts).
- `tools/tempo/iss.py`: the scalar golden model, cycle-exact, validated
  against the RTL by the sweeps below. Its docstrings and comments are the
  most precise statement of the cycle-level behaviour (the pad register
  stage, the two-flop input synchronizer, PINS[15:8] = POUT, registered
  watcher state, the serializer word lifecycle, timed-output queues that
  cannot fire in their enqueue cycle, RDSTAT bits). Port its semantics; do
  not re-derive them from the RTL.
- `test/cosim/`: `gen.py` (constrained-random program generator: every
  program terminates by construction; categories incl. FIFOs, CRC,
  serializers in timeline, master and slave-clock modes, signals, timed
  outputs, watcher, undefined encodings), `common.py` (`make_program`,
  `iss_machine`, `iss_run`, the compared state `COMPARE_KEYS`, the pad-pin
  set `PAD_PINS`, `irq_mask_for`, the start-phase calibration), `stimulus.py`
  (per-seed schedule of external toggles on ui_in[7:3], applied in the cycle
  whose TIME the event names), `test_cosim.py` (the RTL harness: what it
  loads, in what order, what it compares), `coverage.py`.
- `docs/spec/VERIFICATION.md` section 3 (the co-simulation as it stands) and
  section 8 (the fourteen ISS-vs-RTL findings so far; the RTL was right each
  time; the last one is a spec inaccuracy).
- `test/tempo_tb/pins.py` (PinBus: how the pad model resolves uio pins with
  the chip's OE, an external drive and a pull-up, and how it logs edges) and
  `test/tempo_tb/spi_host.py` (the host SPI protocol, mode 0, 8 core clocks
  per SCK period by default; HOST.md has the command set).
- The netlists: `test/gate_level_netlist.v` is the signoff netlist
  (`v0.3-signoff` since 2026-09-21: 62,262 instances, i.e. 62,261 standard
  cells plus the SRAM macro `RM_IHPSG13_1P_1024x32_c2_bm_bist` once; of the
  cells, fill/decap/tie about 29,500, delay gates `sg13cmos5l_dlygate4sd3_1`
  7,064 (hold buffers: logically wires), flops 2,832 (2,825
  `sg13cmos5l_dfrbpq_1`, 7 `sg13cmos5l_dfrbpq_2`); sprint-6h's, the signoff
  netlist before it, had 62,150 standard cells, about 7,200 delay gates and
  the same 2,832 flops); cell functions are in the
  liberty file
  `$PDK_ROOT/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib`
  (`function` attributes; `scripts/env.sh` sets PDK_ROOT). The behavioural
  SRAM model is `test/models/RM_IHPSG13_1P_1024x32_c2_bm_bist.v` (port names
  and the one-cycle read latency). `syn/synth_cmos5l.sh` runs Yosys on the
  RTL (source list in `info.yaml`) and can also write a generic-gate JSON
  (`write_json`) if you add it to the template `syn/synth_cmos5l.ys`.

Environment: macOS on Apple silicon, Python 3.12 in `.venv` (`uv`), `source
scripts/env.sh`. The Mac mini (`docs/RUNNER.md`, `scripts/remote_cosim.sh`
for syncing and running) is a second M-series machine for long runs; MLX
runs there too. Icarus and cocotb are available for cross-checks.

## Architecture

1. **Netlist compiler** (`lanes/netlist.py`). Input: Yosys JSON. Two sources,
   both must work: (a) the generic-gate netlist of the RTL (`synth -top
   tt_um_elementalcollision_tempo; flatten; opt; write_json`: `$_AND_`,
   `$_OR_`, `$_XOR_`, `$_NOT_`, `$_MUX_`, `$_DFF_P_`/`$_DFFE_`/`$_SDFF_`
   variants, and the memory as `$mem_v2` or as the blackboxed macro); (b) the
   signoff netlist read back with `read_verilog test/gate_level_netlist.v` plus
   `read_liberty -lib` for the cells, with the cell functions taken from the
   liberty `function` strings (parse them; the set of distinct cells is small)
   and the SRAM macro as a blackbox handled by the evaluator. Constant-propagate
   tie cells, drop fill/decap, treat buffers and delay gates as wires, levelise
   the combinational logic, and emit a flat program: for each level a table of
   (op, inputs, output) grouped by op, then the flop update list (D, Q, reset,
   enable), then the memory ports. Keep net names, so state can be poked and
   read by RTL name (`u_top.u_core.rf[...]`, `time_q`, `pout_r`, the FIFO
   registers).
2. **Evaluator, CPU first** (`lanes/sim_cpu.py`): every net is a numpy
   `uint64` vector of W words, so L = 64·W lanes; a cycle evaluates the levels
   with vectorised gather/op/scatter per op type, then clocks the flops. The
   SRAM is an explicit per-lane array `[L, 1024]` of uint32 with the macro's
   read latency. Pads: implement PinBus semantics per lane (uio: chip OE wins,
   else external drive, else pull-up 1; uo: driven; ui_in[7:3]: the stimulus
   schedule per lane; ui_in[2:0]: the SPI host, see below).
3. **Loading and running a lane the way the RTL harness does**: initialise
   the SRAM directly (the program image from `make_program`, the data area
   zero: in this simulator memory is not X), reset, then drive the *real* host
   SPI protocol on ui_in[2:0] per lane for what remains: the H2C pre-load
   (`PUSH`), `IRQ_MASK`, and the `CTRL` write that starts the threads and
   resets TIME. The host bit timing is identical in every lane and only the
   data bits differ, so a single driver produces one MOSI bit per lane per
   cycle. Use the fastest legal SCK (`sck_period_cycles=2`). After the run,
   read state by name (registers, POUT, PINCFG, HALTCODE, memory, C2H storage,
   FLAGS, STATUS) rather than through SPI, and log pad edges per lane as
   (TIME, pin, level): a rolling 64-bit hash per lane plus a count is enough
   to detect a mismatch; a mismatching lane is re-run scalar for triage.
4. **Vectorised ISS** (`lanes/iss_vec.py`): a faithful port of
   `tools/tempo/iss.py` to arrays of shape [L]: per cycle fetch, decode
   (opcode arrays), execute every mnemonic under a lane mask (85 masked
   handlers; the SIMD divergence is acceptable), then the peripherals exactly
   as `Machine._tick_peripherals` orders them. Validate it first by running it
   in lockstep with the scalar `Machine` on the same programs (state
   bit-identical every cycle, `pin_log` identical); only then use it against
   the netlist. Provide `align_start`/`slot_phase` and the start-phase
   calibration as `test/cosim/common.py` does (a probe program on the netlist,
   then the ISS time that reproduces it).
5. **Harness** (`lanes/run.py`): seeds → `make_program(seed, length, ops,
   h2c_words, threads, stim=True)`, `make_schedule(seed, MAX_CYCLES)`,
   `irq_mask_for(seed)`; both simulators for `MAX_CYCLES` or until every lane
   has halted; compare per lane with the same keys as `COMPARE_KEYS` (regs and
   halt code of both threads, POUT, PINCFG, the 256 data words, C2H, FLAGS,
   STATUS, pad edges incl. the IRQ line); report matching lanes, mismatching
   seeds (write `fail_seed<N>.s` like `test_cosim.py`), throughput in
   lane-cycles per second and programs per second; category coverage as
   `coverage.py` does.
6. **GPU** (`lanes/sim_mlx.py`): the same compiled netlist evaluated by an MLX
   custom Metal kernel: one thread per lane-word, the levelised gate program
   unrolled or table-driven, `uint32` lanes, flops double-buffered, the SRAM
   as a device array; the host driver, stimulus and pad model on the device
   too, so a whole run stays on the GPU and only per-lane results come back.
   Same results as the CPU evaluator, bit for bit.

## Milestones (each with its acceptance check)

- **M1**: compiler + CPU evaluator on the generic-gate netlist. Check: one
  lane per seed for seeds 1..8 (two threads, all categories, stimulus,
  IRQ_MASK) reproduces the end state that `cosim.common.iss_run` gives (the
  ISS equals the RTL on these seeds, so the ISS is a valid oracle here); then
  the same with 64 lanes carrying 64 different seeds.
- **M2**: vectorised ISS lockstep-identical to the scalar ISS on 256
  programs (two threads, all categories, stimulus).
- **M3**: full harness at 4,096 lanes on the CPU, every compare key,
  10,000 seeds in one run on the mini; report throughput; any mismatch
  triaged with the existing scalar tools (`test_trace.py`, the probes) and,
  if it is a modelling difference, recorded as a finding in
  `docs/spec/VERIFICATION.md` section 8 (the RTL netlist is the reference).
- **M4**: MLX/Metal evaluator, bit-identical to M3, at least ten times the
  CPU throughput; 100,000 seeds in one run.
- **M5**: the signoff netlist (liberty functions, the SRAM macro model)
  as the simulated design, same seeds, same results: gate-level co-simulation
  at scale.
- **M6 (stretch)**: mutation testing at scale: plant one fault per lane
  group in the compiled netlist and measure the kill rate across thousands of
  programs (`test/mutation/campaign.py` and `docs/MUTATION.md` show the fault
  catalogue and the current 46-mutant result).

## Pitfalls to plan for

Reset and X: flops start at their reset value under `rst_n` low, the SRAM at
zero (the RTL sim has X there; the generator never reads before writing).
Thread slot phase and TIME: the CTRL write's `time_rst` restarts TIME; the
first instruction sees TIME 1 in the RTL; calibrate as the harness does.
The pad model: OE, open-drain (`PINCFG`), pull-ups, the two-flop synchronizer
(a level applied at TIME t is in PINS from t + 2), PINS[15:8] is POUT itself.
The serializers' fractional periods and sub-events, master-clock gating,
slave mode on an external clock: port from `iss.py`, then test against the
netlist with `test/cosim/test_ser_probe.py`-style directed programs before
trusting random results. The barrel: two threads alternate cycles; blocking
instructions retry every slot. Host FIFOs: depth 4, the host only pre-loads.
Performance: a netlist of roughly 20,000 logic gates and 2,800 flops at 64
lanes per word is a few million word-ops per cycle on the CPU; expect
thousands of cycles per second at 4,096 lanes, i.e. on the order of a
thousand 60-step programs per second; the GPU should give an order of
magnitude more. Measure, do not assume; the vectorised ISS in numpy may be
the bottleneck, in which case move it to MLX too.

## Working agreements

Work in `lanes/` with its own README and pytest tests (small designs from
`syn/dummy/` for the compiler; the scalar ISS for the vectorised ISS). Keep
`docs/spec/VERIFICATION.md` and `docs/STATUS.md` current as milestones land.
Small commits with clear messages; the repo is private; long runs go on the
Mac mini. Report results as they are, including the throughput numbers and
every mismatch, and never adjust a model to make a comparison pass without a
finding that says which side was wrong and why.
