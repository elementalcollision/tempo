# lanes: lane-parallel co-simulation of TEMPO

`lanes/` runs thousands of random TEMPO programs at once, one program per
lane, on the synthesized gate-level netlist, next to a vectorised
instruction-set simulator, and compares every lane the way `test/cosim`
compares one program: registers and halt codes of both threads, POUT,
PINCFG, the 256 data words, the C2H FIFO, FLAGS, STATUS and every pad edge
(TIME, pin, level) including the IRQ line. The netlist runs bit-sliced: on
the CPU with numpy (64 lanes per `uint64`) or on the Apple GPU as one Metal
kernel through MLX (32 lanes per `uint32`, 131,072 lanes on an M5 Max).
`lanes/` changes neither the RTL nor `tools/tempo/iss.py` nor `test/cosim/`,
which remain the reference (iss.py and the co-simulation start state have
since taken the fixes of the findings 15-18 found here, VERIFICATION.md
section 8); the existing sweeps keep running as they are.

## Pieces

| Module | What it does |
|---|---|
| `netlist.py` | Yosys JSON -> flat levelised program. Two sources: the generic-gate netlist of the RTL (`synth_generic`: `synth; flatten; opt`, SRAM macro as the blackbox stub, `-DTEMPO_MEM_IHP`) and the signoff netlist `test/gate_level_netlist.v` (`read_signoff`, cell functions from the liberty file). Smart constructors fold constants (tie cells), remove buffers and delay gates, hash-cons, lower every flop flavour to a plain D flop with explicit enable/reset logic, drop dead logic, absorb inverters, levelise and renumber so each (level, op) group writes a contiguous range. RTL net names are kept (vectors that the signoff netlist split bit by bit are reassembled). Caching (`load_program`): the Yosys JSON and the compiled program in `lanes/build` are used only while `<which>.sources.json` records the SHA-256 of the design files they were made from (the RTL and its includes, or the routed netlist and the macro stub) and of the JSON itself, and those are the files here; otherwise the JSON is rebuilt, or refused where there is no Yosys, so a new routed netlist is never simulated as the old one. The programs carry the hashes, and the reports name the netlist they simulated: every run, fault and sweep block report its `netlist_digest` (a SHA-256 over its sources' hashes), the run, fault and sweep summaries also `netlist_sources`, and the fleet report every host's digest (it fails if they differ); a sweep's classification workers, and `lanes.whatif --json`, load the run's own program by that digest and never rebuild (2026-09-24). |
| `liberty.py` | Liberty reader: pin directions, `function` strings, `ff` groups. Mux cells are recognised by truth table and stay muxes. |
| `names.py` | Recovers names the signoff netlist lost (placement renamed the POUT[15:10] flops) by matching per-flop simulation traces against the generic netlist, then re-checks them on fresh programs. |
| `retrace_netlist.py` | Generates the third `netlist.py` source, `which="retrace"`: a structural Verilog netlist of the v0.3 GDS whose connectivity comes only from RETRACE's independent extraction (below), not from the routed netlist that made the layout. Run once, under RETRACE's own Python, to (re)generate `lanes/build/retrace.v`; `load_program("retrace")` afterwards needs only Yosys and the liberty file, exactly like signoff. |
| `sim_cpu.py` | Bit-sliced numpy evaluator (`BitSim`) and the lane machinery (`NetlistLanes`): power-on state, SRAM image, the SPI boot, the stimulus schedule, the PinBus pad model, the edge hash, halt detection, the post-halt window, readout by net name. |
| `sim_mlx.py` | The same, as one generated Metal kernel (`mx.fast.metal_kernel`) that runs K cycles of every lane per launch with the lane machinery on the device; state buffers are MLX arrays updated in place and shared with numpy (unified memory). A threadgroup is 16 SIMD groups over the same 32 words: each evaluates its share of the logic (the flops' next-state cones partitioned between them) and the lane machinery runs one lane per thread (see "Metal kernel" below). Bit-identical to `sim_cpu`. |
| `host.py` | The host side of a lane's boot as a per-cycle waveform: reset, `WRITE_CSR IRQ_MASK`, `PUSH` of the pre-loaded H2C words, `WRITE_CSR CTRL` (run + time_rst), SPI mode 0 exactly as `test/tempo_tb/spi_host.py` drives it. |
| `iss_vec.py` | `tools/tempo/iss.py` ported to arrays of shape [L]; lockstep-identical to the scalar `Machine`. `iss_lockstep.py` checks that and benchmarks it. |
| `stim.py` | `stimulus.make_schedule` reproduced bit for bit with numpy's MT19937 (0.6 ms instead of 8 ms per seed); `schedule_packed` goes straight to the packed event format both simulators load (0.13 ms on the M5 Max): the generator is seeded with MT19937's `init_by_array` as `random.seed` does it (no Python `Random` state copied), and each pin's last draw is found in running sums of the gaps kept at block boundaries, so only the kept events are cumulated. |
| `fastasm.py` | An assembler for the language `test/cosim/gen.py` emits, word-identical to `tools/tempo/asm.py` (0.07 ms instead of 1.3 ms per two-thread program): per-line actions cached by text, one pass, fix-ups at the end. Anything outside its subset, and anything asm.py rejects, raises `Unsupported` and the caller falls back to asm.py. |
| `fastgen.py` | `test/cosim/gen.py`'s program generation plus the assembly of its text, in C (`fastgen.c`, built with `cc` on first use into `lanes/build/` under a name hashed from the source, compiler and platform, loaded with ctypes): the same image, thread-0 length, category counts and H2C words as `pipeline.make_program` for every seed and configuration, or its `AssertionError`, in ~15 us instead of ~0.34 ms (gen.py + `fastasm`). A port, not a model: `random.Random` bit for bit (MT19937, CPython 3.12's seeding, `_randbelow`, weighted `choices`, `sample`), `Gen` statement by statement in Python's evaluation order (its text is gen.py's, character for character), asm.py's encoding of exactly gen.py's lines. What it does not reproduce raises `Unsupported` and the caller uses gen.py; no compiler, or a failed build or load-time self-test, makes it unavailable (said once per process); `LANES_FASTGEN=0` turns it off. It also records a fingerprint of the reference it follows (`gen.py`, `asm.py`, `isa.py`, `make_program` in `common.py` and `pipeline.py`) in `fastgen.REFERENCE` and is unavailable while the checkout's differs, so an edit to the generator is never met with a port of the old one: bring `fastgen.c` up to date, run `--check` (it compares with the reference as it is: `cosim.common.make_program` itself, the files of the imported modules), then record what `python -m lanes.fastgen --fingerprint` prints. `python -m lanes.fastgen --check SEEDS` compares it with the reference in parallel processes, `--bench` times it. |
| `fastiss.py` | `tools/tempo/iss.py`'s `Machine` and the lane harness around it, in C (`fastiss.c`, built with `cc` on first use through `cbuild.py`, the build and cache code it shares with `fastgen`): the ISS the supply workers run. `FastISS` has VecISS's interface and gives exactly what VecISS gives: every lane equal to the `Machine` it mirrors in every state field after every cycle, and the same readout vectors, status, cycles and coverage counters, at ~0.04 ms of ISS per program in a worker instead of VecISS's ~0.2 ms. A port, not a model: every unit statement by statement in iss.py's order, every field an `int64_t` holding the Python int it mirrors (TIME never masked), one pointer-free buffer per engine, every entry point checking the buffer's header and its arguments (pointers aligned for their type included). A load-time self-test (about 0.27 s: a per-cycle lockstep against `Machine` on gen.py programs of both thread modes, the directed reproducers of findings 15-22 and 24-26 at both slot phases (`tools/tempo/tests/cosim_findings.py`) and random images, then vectors, status, cycles and coverage against VecISS at both slot phases) and a fingerprint of what it mirrors (`fastiss.REFERENCE`: `iss.py`, `isa.py`, VecISS's harness, decode table, coverage keying, readout and snapshot, `readout.py`, `events.py`, cosim's start and read-out of a run) gate it: without a compiler, on a failed build, load or self-test, or while the reference differs it is unavailable (said once per process) and the workers use VecISS; `LANES_FASTISS=0` turns it off (`remote.sh run` and `lanes.fleet` pass it on to the mini). `python -m lanes.fastiss --lockstep SEEDS [--random] [--threads 1]` and `--harness SEEDS` are the big checks (below; at the sweeps' start TIME, time0 0, unless `--time0` says otherwise), `--worker-bench SEEDS` times the real worker with both engines. |
| `pipeline.py` | The harness's program supply: long-lived worker processes, each building programs (`fastgen`, or `make_program` with `fastasm`, `schedule_packed`, the boot waveform, static counts) into one many-lane ISS (`fastiss`, or VecISS without it; never both in one worker) whose lanes are refilled as programs finish, and a reader thread in the main process that hands out seeds and drains the packets continuously. Each worker has its own seed and packet pipes, so a worker that dies (even mid-send) costs only the seeds it held, which are reported; workers exit with their parent. |
| `jobs.py` | A seed's program as `test/cosim` builds it (`fast_make_program`: `common.make_program` with one assembly instead of two, identical output) and the per-chunk worker task (packets for a list of seeds) that `names.py`, `whatif.py` and the tests use. |
| `readout.py` | The compared state of a lane as a fixed 284-word vector, extracted for thousands of lanes at once. |
| `events.py` | The per-lane pad-edge fingerprint: a splitmix64 rolling hash of (TIME, pin, level) plus a count. |
| `run.py` | The harness (below). |
| `whatif.py` | Classifies a mismatching seed against the known causes (below): the ISS at the co-simulation's post-halt window of 2, currently the only variant (`base`) since the 2026-09-25 generator fix retired A1 (findings 15 to 18 and A1 were ISS/generator subclasses here until their fixes landed; a finding under investigation gets one the same way, one variant at halt + 2 and one at halt + post); `verdict` runs each Machine class once for both its windows (halt + 2 read from a copy, then on to halt + post), exactly the separate runs. `classify_many` re-runs up to 256 seeds in the lanes of one CPU netlist, each read out in the cycle it finishes (exactly what a one-lane run reads); `vector_verdict` classifies from a lane's readout vector instead. |
| `sweep.py` | A long unattended run: every block of seeds streams through one program supply and one netlist loop (`run.Stream`), mismatches are classified in the background as they come, one JSON report per block and a running report listing the seeds with a new cause. `--classify vector\|cpu\|both` says whether a verdict comes from the readout vector the lane was harvested with or from a CPU re-run (below). |
| `fleet.py` | One sweep over several machines (this one and the mini over ssh), streamed: each machine runs one long `lanes.sweep` that takes whole blocks as the fleet hands them out (`--assign-dir`), kept a few blocks ahead, so every pipeline fills and drains once per run and a slower machine takes fewer blocks; the reports are fetched and merged. `LANES_FASTASM`, `LANES_FASTGEN` and `LANES_FASTISS` reach every host's sweep, and the merged report lists each host's supply workers by ISS engine (`iss_engines`). |
| `mutation.py` | M6: every mutant of `test/mutation/campaign.py` synthesized to its own netlist and run against thousands of programs. |
| `faults.py` | M6: parallel fault simulation: stuck-at faults at sampled gate outputs, one per 32-lane group of one netlist, all running the same programs. |
| `trace.py` | One seed side by side: the scalar ISS's retired instructions and pad edges against the netlist's pad edges and any named RTL signal, cycle by cycle. |
| `remote.sh` | Sync and run on the Mac mini (native macOS, `~/lanes`). `run` passes `LANES_FASTASM`, `LANES_FASTGEN` and `LANES_FASTISS` on; `sync` first brings the compiled programs up to date here (the mini has no Yosys and refuses a program whose recorded sources are not its tree's; `LANES_PROGRAMS` picks which, default generic and, with their routed netlists here, signoff and retrace), and neither ships this machine's `fastgen` / `fastiss` builds nor deletes the mini's (their names hash the host's compiler). |

## How a lane runs

1. **Load.** Every flop and the SRAM read register at 0, the SRAM holds the
   program image and zeros (the RTL harness writes the data area with zeros;
   here nothing is X).
2. **Boot** over the real SPI host port on ui_in[2:0]: rst_n low 5 cycles,
   high 5, then `IRQ_MASK`, `PUSH`, `CTRL` with SpiHost's bit timing. SCK is
   clk/2 by default (`--half 1`). HOST.md specifies SCK <= clk/6; the port
   synchronises SCK, CS_n and MOSI through the same two flops, so write-only
   transactions arrive bit-exactly at clk/2 (`tests/test_sim_cpu.py` reads
   IRQ_MASK, the H2C words and the run bits back by name). Each transaction
   is padded to an even number of cycles: the core's slot phase runs freely
   from reset, so an odd-length transaction would move the phase relative to
   the CTRL write. With the padding the start-phase probe gives the RTL
   harness's result (`align_start(0)`, the first instruction sees TIME 1) at
   every SCK rate and for any preceding traffic.
3. **Run** with the seed's stimulus on ui_in[7:3], applied in the cycle whose
   TIME the event names (TIME is tracked per lane from the host's `time_rst`
   pulse and checked against `time_q` in the tests). Pads: uio resolves as
   PinBus does (the chip's OE wins, else the pull-up), uo is driven. Every pad
   change of a lane with TIME > 0 is folded into its edge hash.
4. **Halt** is read from `u_top.u_core.halted_r`; the lane then runs
   `--post` more cycles (64 by default: the RTL harness also keeps recording
   until its STATUS poll sees the halt) and is read out by net name.

The ISS side starts exactly as `cosim.common.iss_machine` does and stops two
cycles after the last HALT, as `cosim.common.iss_run` does.

## The harness

```bash
source scripts/env.sh
python -m lanes.run --seeds 1-10000 --lanes 4096                                # CPU (numpy)
python -m lanes.run --seeds 1-100000 --lanes 16384 --backend mlx --workers 16   # GPU (M5 Max; 11 workers on the mini)
python -m lanes.run ... --netlist signoff                                       # the signoff netlist (test/gate_level_netlist.v: v0.3-signoff)
python -m lanes.whatif --json run.json                                          # classify its mismatches
python -m lanes.sweep --start 2000001 --blocks 10 --workers 10                  # 1M seeds, classified (mini: ~4 min)
python -m lanes.fleet --start 3000001 --blocks 40                               # 4M seeds on this Mac and the mini (~7 min)
python -m lanes.trace --seed 1941 --from 560 --to 620 --signals u_top.pout_q   # one seed, side by side
lanes/remote.sh sync && lanes/remote.sh run m3 --seeds 1-10000 --lanes 4096     # on the mini
python -m pytest lanes/tests                                                    # ~6 min
```

Worker processes (`pipeline.py`) build each seed's program
(`make_program(seed, len, ALL_OPS, 3, threads=2, stim=True)` from `fastgen`,
or generated by gen.py and assembled by `fastasm` without it,
`make_schedule(seed, MAX_CYCLES)` up to `--horizon`, `irq_mask_for(seed)`),
run it on their ISS (`--iss-lanes` lanes, refilled as programs finish:
`fastiss`, the C port of `iss.py`, or VecISS when it is unavailable; the
summary's `workers_timing.iss_engines` counts the workers by engine) and hand
the main process a packet (image, boot waveform, packed
schedule, the ISS's readout vector). Each worker also checks a sample of
its programs and fails the seed on any difference: one in 256 from
`fastgen` (`pipeline.FASTGEN_CHECK`, 1 in 64 until 2026-09-21) is rebuilt
through the full reference path (gen.py assembled by `tools/tempo/asm.py`;
image, thread-0 length, category counts, H2C words), and one in 64 from
gen.py has its text assembled by `tools/tempo/asm.py` as well (the image). Both
simulators run the same words, so a generator or assembler error would
never show as a mismatch. The main
process keeps the netlist lanes full and compares readout vectors in bulk. It loads the free lanes of
each step in one `load_many` call: the engine's state afterwards is byte for
byte that of `load_arrays` lane by lane (`tests/test_load_many.py`), but the
flop-state clear (per lane a strided walk down a column of the double-buffered
state, 5,592 rows on the GPU for the generic netlist, most of a load) becomes
one masked AND per run of nearby 64-lane words, and the control fields one
block write: 2 us instead of 20-29 us per program on the M5 Max at
16,384-65,536 lanes. `LANES_LOAD_MANY=0` loads lane by lane (A/B runs),
`LANES_FASTGEN=0` in the environment turns `fastgen` off and
`LANES_FASTASM=0` the fast assembler (it assembles only gen.py's text, so a
run on `tools/tempo/asm.py` alone needs both); `LANES_FASTISS=0` runs the
workers on VecISS. A lane that runs past the stimulus horizon is re-run
at the end with the whole schedule. A mismatching seed is saved as
`fail_seed<N>.s` and re-run scalar (scalar ISS against one CPU netlist lane
keeping its edge list), which names the first differing edge.

`whatif.py` then sorts mismatches by cause: re-run scalar, anything that
does not match **base** (the ISS at the co-simulation's own post-halt window
of 2) is **new** and needs a human (`trace.py`, then `test/cosim` on the RTL
to confirm, then a new entry in VERIFICATION.md and a new variant in
`whatif.py`: a Machine subclass modelling the finding until the ISS takes
the fix, as findings 15-18 were, F15 to F17, until iss.py took their fixes
on 2026-09-24). **A1** (a generator artefact: a timed output still queued at
HALT, matching only with a longer ISS post-halt window, VERIFICATION.md
section 8) was classified the same way, a variant here, until the 2026-09-25
fix went into the generator itself instead of widening the ISS's window
(`test/cosim/gen.py`, `lanes/fastgen.c`: a called subroutine's queued timed
output now gets the drain too); A1 is retired from `VARIANTS`, so a mismatch
of that shape is now reported `new`, a finding, like any other. The re-run's
netlist side is ~95% of the cost, and
a CPU netlist cycle costs about as much for 64 lanes as for one, so seeds are
classified in chunks sharing one netlist (`classify_many`): the 1,095
mismatches of a million seeds take 18 s instead of 390 s on 16 cores, with the
same cause for every seed and identical netlist results (every compared field
and all 183,174 recorded pad edges) to the one-lane runs.

`sweep.py` runs a sweep as one stream: all blocks go through one program
supply and one netlist loop, so the pipeline fills and drains once, not once
per block; mismatches go to a small process pool 64 at a time while the run
goes on; a block's report is written once its seeds have settled and their
classifications are back. Failures stay loud: a classification that fails is
retried seed by seed and a seed that still fails is reported with its diffs; a
supply worker that dies is reported and its blocks are written "incomplete"
with what they found; SIGTERM or an exception stops every worker (none is left
running) and marks the report "aborted". Exit status 2 means some seed could
not be built, run or classified; 1, a new cause or a mismatch that does not
reproduce; 0, only known causes.

Classifying from the lane (`sweep.py --classify`, 2026-09-21). The re-run
used to be the netlist state the variants are tried against, but the lane
of the main run already holds that state: `run.Stream` hands the sink, with
each mismatch, the readout vector it compared, the lane's cycles to DONE
and a digest of the image, boot waveform and packed schedule the lane was
given (its packet's: a packet carrying another seed's inputs is caught
there, an engine that loads a lane wrongly is not; one injected that way
got the vector verdict "new", went to the CPU re-run and was reported as a
disagreement), and `whatif.vector_verdict` tries the variants against the
vector.
- **Why it is exact.** Nothing compared changes once a lane is DONE. The
  core is halted and the host port idle; the edge hash stops at DONE; the
  one writer left, the timed-output queue (POUT), fires at most ~49 cycles
  after the last HALT (gen.py queues at most 48 ahead; seen at most 41),
  inside the 64-cycle window. Measured: 0 changes from DONE to DONE+300 in
  44,865 lanes (two and one thread, 8,192 of them with the stimulus kept
  toggling and recorded), 0 at DONE+63 and DONE+255 in 50,000 more. The
  vector the GPU harvests equals the CPU re-run's DONE vector for every seed
  compared (20,380 in the investigation, the 347 GPU mismatches below), and
  every mismatching seed classified both ways got the same cause (550 in the
  investigation, 453 here).
  `tests/test_whatif.py` keeps a 2,048-seed guard (DONE equals DONE+255),
  so a generator change that lets compared state move after DONE fails.
- **Modes.** `cpu`: the re-run for every seed, as before. `both`: the
  re-run is recorded for every seed and the vector verdict checked against
  it (the default until the vector path had run at scale: 5,000,000 seeds
  on the M5 Max and 2,000,000 on the mini, 7,549 mismatches, 0
  disagreements, 0 digest mismatches). `vector`, the default since: the
  vector verdict is recorded; the re-run still decides "base" and "new" (so
  they mean what they always meant, and "new" keeps its first differing
  edge), a lane whose inputs digest differs from the rebuilt seed's
  (reported), a lane whose cycles reached `--horizon` (below it the lane
  applied only the stimulus events the cut schedule keeps: TIME < cycles),
  and any failure of the vector path; and 1 seed in 16, chosen by a hash of
  the seed, is re-run as a check: 64 to a netlist during the run, the rest
  in one round once the last classifications are back, off the block's
  path (the sweep, and each fleet host, still waits for them at its end).
  A check compares the lane's vector word for word with the re-run's
  readout, and the causes; a disagreement, a digest mismatch, or a vector
  verdict or check that raised exits 2 (the seed is still classified on the
  CPU, but a vector path failing for every seed would otherwise make
  `vector` a quiet `cpu`). The vector modes need `--post 64`; with less the
  sweep falls back to `cpu`.
  The recorded fields are the same in every mode; a "classify" summary
  beside them (block reports, `sweep_report.json`, the fleet report) counts
  the paths and lists every disagreement.
- **Evidence.** `tests/test_sweep.py`: the three modes give the same block
  reports; flipped words in a lane's vector come out as before (a matching
  seed not reproduced) and as disagreements. 300,000 GPU seeds
  (2,000,001-2,300,000, M5 Max, 3 workers): the same block reports in all
  three modes, 347 mismatches, 0 disagreements in 347 checks (`both`) and 24
  (`vector`); 58.0 s `cpu`, 55.7 s `vector`, 69.6 s `both` (the workers set
  the pace here).
- **Cost.** Classification CPU per mismatching seed (M5 Max, shared; the 106
  of 2,000,001-2,100,000, chunks of 64 as the sweep sends them): 152 ms
  before, 129 ms with `--classify cpu` (one ISS run per class, the schedule
  from the job), 51 ms `vector`. `both` cost 147 ms while the vector verdict
  and the re-run each ran the ISS variants; the re-run now reuses the vector
  verdict's runs (`verdict(runs=)`, also for a vector verdict sent to the
  CPU), and `both` costs what `cpu` does to within 1% (3.18 against 3.17 G
  instructions a seed on the 106, 3.00 against 2.99 G on the 347 GPU
  mismatches below; the same verdicts and diffs). Of the
  51 ms, 24 ms is the vector path (rebuild 6 ms, digest 0.6 ms, ISS variants
  17 ms) and 3.3 s the one check task of 10 sampled seeds. A check task is
  one CPU netlist stepped until its slowest lane is done, so a few seeds
  cost nearly as much as 64 (~90 ms a seed at 64): the 347 GPU mismatches
  with their 24 samples in one task take 33 ms a seed (the task 3.7 s), and
  the same samples as two tasks of 12 take 1.7 times the instructions for
  2.9 and 3.4 s. So the sweep sends a task of 64 whenever 64 samples wait
  and the rest in one round after the last classifications; it used to send
  one batch beside the last classifications and another after them, both
  in the sweep's tail (19 + 5 and 23 + 1 in the 300,000-seed runs).
  End to end on the mini (1,000,000 seeds, interleaved): `--classify cpu`
  89.7 / 91.5 s, `vector` 80.5 / 80.3 s, 15% less CPU in all, identical.

## The retrace netlist

`--netlist retrace` runs the harness on a third source, next to generic and
signoff: a structural Verilog netlist of the v0.3 layout whose connectivity
comes **only** from RETRACE's own GDS extraction
(`github.com/elementalcollision/retrace`, `tools/retrace/extract.py` under
`tech.IHP_SG13CMOS5L`) -- not from `test/gate_level_netlist.v` or `nl.v` that
LibreLane produced when it made the layout in the first place, and not from
the DEF's own connectivity either (its `NETS` section is read only to
*label* instances and nets that the GDS extraction already found -- see
"Names" below). Where signoff answers "does the routed netlist that was
signed off behave
like the RTL", retrace answers a different, independent question: "does the
*GDS that goes to the Tiny Tapeout portal*, read back with nothing but a
polygon-and-label extractor and the IHP LEF, behave like the RTL". It is the
same GDS `tools/tempo/lvs.py`'s LVS already checks structurally (placement
against DEF, net partitions against DEF/nl.v, pin geometry against the LEF);
`lanes --netlist retrace` runs that same extraction through thousands of
random programs on the vectorised ISS instead, a functional check with no
placed-and-routed netlist in the loop at all.

**Regenerating it.** `lanes/build/retrace.v` is generated, untracked (like
the rest of `lanes/build`), and does not ship with the tree -- everyone who
wants to run `--netlist retrace` (re)generates it once:

```bash
# needs RETRACE's own Python (gdstk, shapely), not lanes' .venv
/path/to/Jane_Street_Reverse_ASIC/.venv/bin/python -m lanes.retrace_netlist \
    /path/to/v0.3/tt_um_elementalcollision_tempo.gds /path/to/v0.3/tt_um_elementalcollision_tempo.def
# afterwards, under lanes' own Python: only Yosys and the liberty file are needed, exactly as for signoff
python -m lanes.run --seeds 1-10000 --netlist retrace
```

`lanes/retrace_netlist.py` has the full recipe and why each rule holds
(instances named from DEF placement only; net *labels* from DEF's `NETS`,
an (instance, pin) -> name lookup on each net's driver, never connectivity
-- see "Names" below; an unmatched GDS instance a hard error; physical cells
dropped; the SRAM macro's per-bit LEF pins regrouped into the bus
connections tempo's own macro stub declares; supply pins dropped by the
LEF's `USE` field, since the macro's are `VDD!`/`VSS!`/`VDDARRAY!`, not
`tech.supply_pins`' `VDD`/`VSS`; the pad-ring's own `VGND`/`VPWR` ports
dropped, matching `nl.v`'s purely digital port list). Before any of that,
RETRACE's own electrical sanity check (`tools.tempo.lvs.check_sanity`, which
also runs `check_supplies`) runs on the raw extraction and refuses -- before
a single line of Verilog is written -- any undriven signal net with a load,
any net with more than one driver, or any supply problem: the check that
stops a planted short (a Metal2 bridge between two driven nets, say) from
quietly becoming a two-driver net in `retrace.v`, which Yosys can still
"prove" equivalent to the routed netlist (it is still simulatable, just
wrong) and only `lanes.netlist.compile_json` would otherwise catch, further
downstream, with a less specific error. `netlist.py`'s caching
(`which="retrace"`) works exactly as for signoff: `lanes/build/retrace.sources.json`
records the SHA-256 of `retrace.v`, the macro stub and the provenance file
below, which must be there and must record `retrace.v`'s own SHA-256 (the
generator writes both files whole, netlist first, so an interrupted run
leaves a pair `load_program` refuses); a stale or missing `retrace.v` is an
error, not silently rebuilt (there is
nothing to rebuild it *from* here -- only `lanes.retrace_netlist`, under
RETRACE's Python, can).

**Provenance.** `lanes/build/retrace.v.provenance.json`, written beside the
netlist: the SHA-256 of the GDS, DEF and LEFs read, RETRACE's git commit and
whether its tree was dirty, the SHA-256 of the `extract.py` that ran, the
resulting instance/net/port counts and extraction diagnostics, the
sanity-check summary, the net-naming counts (how many nets got a DEF label
vs. kept a generated name, and why -- e.g. an undriven single-pin net), and
the tool versions (gdstk, shapely, Python). It answers "which GDS, which
RETRACE commit, what did extraction find" without re-running anything.

**Names.** Net *labels* come from the DEF, connectivity still only from the
GDS: for each extracted signal net, `retrace_netlist.py` finds its driver --
the (instance, output pin) the LEF says drives it, a top-level input port
driving its own net, a tie cell driving its own -- and looks that
(instance, pin) up in the DEF's `NETS` section (an (instance, pin) -> name
lookup only, exactly as instance naming already uses DEF placement only --
never to join, split or re-route anything), then uses the DEF net name it
finds there, escaped for Verilog where needed, as the net's own name; port
nets keep their port names. This is the same label OpenROAD itself wrote
for that net into `nl.v` (`test/gate_level_netlist.v`, which
`lanes.netlist.read_signoff` reads exactly the same way for both
`which="signoff"` and `which="retrace"`), so `load_program("retrace")`'s
recovery (`lanes/names.py`, unchanged, run unconditionally for any
`which != "generic"`) sees exactly what signoff's sees: the same handful of
bits placement renamed during layout (`POUT[15:10]`), and none ambiguous --
because retrace.v's labels are the *same* labels, from the same GDS's own
layout, as signoff's, not a separate naming scheme that happens to cover
more ground. A net the DEF cannot name this way (no driver -- ordinarily a
single, otherwise-unused pin; `check_sanity` above already refuses any
undriven net that has a load) keeps its generated name (`n1234`); a driven
net absent from the DEF, or two nets that would collide on one DEF name, is
refused rather than guessed at, since either means the GDS and its DEF
disagree -- which the sanity check and RETRACE's own LVS should already
catch.

**Testing.** `lanes/tests/test_retrace.py` (skipped, like `test_signoff.py`,
when the program cannot be loaded here: `lanes.tests.buildenv.can_load`)
checks that retrace has signoff's gate and flop counts, recovers exactly the
names signoff recovers with nothing ambiguous, and that a handful of seeds
match the ISS and read out exactly as on signoff.

**Results (2026-09-26, the Mac mini, v0.3 GDS 7b7680ca...).** The sanity
check passes (0 undriven, 0 multiply driven, one POWER and one GROUND net);
62,262 of 62,262 instances match a DEF placement, none ambiguous; 35,436
nets take a DEF label and 170 single-pin nets keep a generated one (the
unrouted outputs of the 168 `clkload` cells and two others). Yosys proves
retrace.v equivalent to `test/gate_level_netlist.v` at all 3,046 compare
points, and `load_program("retrace")` compiles to the same program as
signoff, gate for gate: the same nets, inputs, outputs, flops, SRAM
connections and 526 levelled gate groups (the only differences are the
source path and the 168 extra labels). The v0.3-signoff checks, repeated with
retrace beside generic and signoff at the current source: every seed's
readout digest is the same on all three netlists and every program matches
the ISS for seeds 1-100,000 with two threads and with one and for
2,000,001-3,000,000 (1,200,000 programs); the classified sweep of that
million on retrace matches all 1,000,000; the 4,096 stuck-at faults give the
same report on retrace and signoff, field for field (3,131 detected, 915
hung, 965 undetected: 76.4%); the whole suite passes there. Negative
controls: the generator refuses copies of the GDS with a planted Metal2
bridge (two drivers) or RETRACE's six planted faults, and a copy of
retrace.v with two cell inputs swapped or one flop's D moved fails the
equivalence check (exactly at the affected flops or outputs) and is caught
by lanes too (a mismatch within 16,000 seeds, or the name recovery refusing
the program).

## Results (2026-09-18)

| Milestone | Check | Result |
|---|---|---|
| M1 | generic-gate netlist on the CPU evaluator vs `cosim.common.iss_run`: seeds 1..8 one lane each; 64 seeds in 64 lanes | all match, every key incl. every pad edge (`tests/test_sim_cpu.py`) |
| M2 | vectorised ISS vs scalar `Machine`, whole state every cycle | 256 two-thread + 64 one-thread seeds, 335,447 lane-cycles, identical; three adversarial reviews (every handler diffed, 7.5 M lane-cycles of directed lockstep, iss.py's uncovered paths exercised) found nothing |
| M3 | 10,000 seeds, 4,096 CPU lanes, on the mini | 9,992 match; 8 mismatch (5 A1, 3 finding 15), all 8 reproduced with identical diffs by `test_cosim` on the RTL under Icarus |
| M4 | Metal evaluator bit-identical to the CPU one; 100,000 seeds in one run | identical state every 16 cycles (`tests/test_sim_mlx.py`); 100,000 seeds in 97.6 s: 99,908 match, 92 mismatch, all explained: 57 A1, 23 finding 15, 12 finding 16 (VERIFICATION.md section 8; 20 of them re-run on the RTL with `test_cosim`, identical diffs) |
| M5 | the signoff netlist (v0.2-signoff, sprint-6h: 30,734 gates from sg13cmos5l cells, 2,832 flops; for v0.3-signoff see the row of 2026-09-24) | same start phase; Metal bit-identical to CPU on it; the same 100,000 seeds: the compared state equals the generic netlist's for every seed (per-seed digests), the same 92 mismatches with the same diffs |
| single-thread | 50,000 single-thread seeds (both serializer units in one thread, master/slave pairs), GPU | 49,933 match; 67 mismatch: 31 A1, 8 finding 15, 28 of new findings 17 (the ISS's cold pad synchronizer at the start of the co-simulation) and 18 (the RTL's 5-bit transmit position counter), 8 of them re-run on the RTL with identical diffs |
| sweep | 1,000,000 two-thread seeds (300,001-1,300,000), GPU, `lanes/sweep.py` | 19 minutes including classification: 998,866 match; 1,134 mismatches, all known causes (756 A1, 282 finding 15, 96 finding 16) |
| sweep | 500,000 single-thread seeds (100,001-600,000), GPU | 11 minutes: 499,419 match; 581 mismatches, all known causes (253 A1, 257 findings 17/18, 58 finding 15, 13 finding 16) |
| supply | 1,000,000 two-thread seeds (1-1,000,000) on the mini with the streaming supply (`pipeline.py`, `fastasm.py`) | 215 s: 998,905 match; 1,095 mismatches, all known causes (721 A1, 278 finding 15, 96 finding 16); seeds 1-100,000 give M4's 92 with the same diffs |
| streamed sweep | 1,000,000 two-thread seeds (2,000,001-3,000,000) on the mini, `lanes/sweep.py --workers 10` | 236 s including classification (the per-block sweep: 458 s): 998,880 match; 1,120 mismatches, all known causes (791 A1, 259 finding 15, 70 finding 16), identical block by block to the per-block sweep |
| fleet | 4,000,000 two-thread seeds (3,000,001-7,000,000) on the M5 Max (16 workers) and the mini (10 workers), `lanes/fleet.py` | 474 s including classification, 8,440 programs/s: 3,995,617 match; 4,383 mismatches, all known causes (3,055 A1, 1,040 finding 15, 288 finding 16) |
| streamed fleet, the mini alone | 4,000,000 two-thread seeds (15,000,001-19,000,000), one long sweep taking blocks as handed out | 710 s including classification, 5,635 programs/s (four 1M segments: 771 s); lanes 89% busy; 3,995,713 match; 4,287 mismatches, all known causes |
| fleet, after the host-side speed-ups | 4,000,000 two-thread seeds (7,000,001-11,000,000), same machines | 389 s including classification, 10,293 programs/s (M5 Max 140-146 s per million, the mini 194 s): 3,995,667 match; 4,333 mismatches, all known causes (3,086 A1, 961 finding 15, 285 finding 16, 1 finding 15 + A1) |
| Metal kernel and VecISS rework, the mini (2026-09-21) | 1,000,000 two-thread seeds (2,000,001-3,000,000), `lanes/sweep.py --workers 10`, interleaved with e280b48 (before the rework) | 173.3 / 174.0 s including classification, 5,771 / 5,749 programs/s (e280b48: 196.9 / 197.6 s); identical block by block to the per-block sweep (998,880 match; 1,120 mismatches, all known causes). The kernel's raw rate went from 10.3 to 101 M lane-cycles/s, so only 11% of its lane-cycles are useful (84% before): the workers set the pace (1.08 ms building and 0.42 ms of ISS per program). Also identical: 32,768 lanes 179.3 s, 12 workers 175.9 s (neither helps); `--iss-lanes 8192` 167.4 / 167.8 / 168.1 s, 5,975 programs/s at best (against 173.3-181.9 s for 4,096, interleaved), now the default cap |
| fastgen, the mini (2026-09-21) | the same 1,000,000 seeds, `lanes/sweep.py --workers 10`, `lanes` (0ede423) and `lanes-fastgen` interleaved | 117.7 / 118.1 s including classification, 8,493 / 8,468 programs/s, against 188.5 / 186.0 s (5,305 / 5,376); identical block by block to the per-block sweep, every one of the million programs built by fastgen. A worker's build went from 1.12 to 0.41 ms per program (its ISS 0.34 ms); the workers now wait for the main process (220 of their 990 s), so 8 or 12 workers (117.9 / 119.9 s) and 32,768 lanes (120.6 s) change nothing, and the kernel's lane-cycles are 19% useful |
| classification from the lane's vector, the mini (2026-09-22) | the same 1,000,000 seeds, `--classify cpu` and `vector` interleaved (after the 1-in-256 fastgen check) | 89.7 / 91.5 s against 80.5 / 80.3 s (12,428 / 12,452 programs/s), 15% less CPU (user 850-870 s against 725 s); identical block by block; 1,120 verdicts from the vector, 80 sampled CPU checks, 0 disagreements |
| fastiss, the mini (2026-09-22) | the same 1,000,000 seeds, `LANES_FASTISS=0` and 1 interleaved, at the final source | 80.6 / 79.2 s against 55.7 / 55.5 s: 17,950 / 18,031 programs/s (65 M/hour), identical block by block with the same coverage counts; the workers' ISS 0.30 -> 0.06 ms per program; the GPU's lane-cycles 82% useful instead of 34%, so the netlist is near its limit again |
| v0.3-signoff, the mini (2026-09-24) | the chip's current routed netlist (`v0.3-signoff`, 42399f0: the tag run's `tt_submission` netlist, SHA-256 6db88c1a...; 30,736 gates, 2,832 flops once compiled) against the generic netlist, with the v0.2-signoff netlist of M5 (b6082247...) as the control: every seed's readout digest (`lanes.run --save-vectors`) for seeds 1-100,000 with two threads (M5's), the same seeds with one thread, and the benchmark million (2,000,001-3,000,000); the classified sweep of that million; `tests/test_signoff.py` and the whole suite on the v0.3 build; 4,096 stuck-at faults | every compared field and the pad-edge hash equal to the generic netlist's for all 1,200,000 programs, on both signoff netlists; the same mismatching seeds with the same diffs (92, 116 and 1,120; the 92 are M5's, and seeds 1-50,000 of one thread give the 67 of the single-thread row); the sweep identical block by block to the generic one run next to it (791 A1, 259 finding 15, 70 finding 16, nothing new; 80 sampled CPU checks, 0 disagreements), 57.9 s each at nice 5 on an otherwise idle machine (the workers set the pace, so the larger netlist costs no sweep time), and again identical with the committed code (56.5 s); both signoff netlists keep POUT[7:0]'s names and have the same six renamed flops (POUT[15:10]) recovered by trace matching; stuck-at faults detected: 76.4% on v0.3 (3,131 of 4,096) and 75.8% on v0.2 (3,106: M6's run repeated exactly, the same hangs and the same curve); the sites are drawn from each netlist, so the two are not the same faults, and the difference is within one standard error |
| M6 | the RTL mutation catalogue (`test/mutation/campaign.py`) and gate-level stuck-at faults at scale | 33 of the 45 mutants that change the netlist killed with ~4,094 programs each (the campaign's 6-seed co-simulation: 7); the survivors are host-side paths, r0 writes, reset timing, one equivalent mutant and two generator gaps. 4,096 stuck-at faults, one per 32-lane group of one netlist: 74.7% (generic) / 75.8% (signoff, v0.2; 76.4% on v0.3, 2026-09-24) detected with 256 programs each (VERIFICATION.md 4b) |

The counts by cause above were made before `iss.py` took the fixes of
findings 15-18 (2026-09-24, VERIFICATION.md section 8) and before the
generator took the fix of A1 (2026-09-25, section 8). The seeds section 8
names for 15-18 and for A1 all match on the fixed ISS / generator, and
`lanes/whatif.py`'s `VARIANTS` now has no cause left besides `base`. On the
fixed ISS (the mini, repeated on 2026-09-25 with findings 24, 25 and 26, the same counts each time): the benchmark million gives 999,209 matches and 791 A1 (`--classify both`, 0 disagreements), 3,000,001-7,000,000 gives 3,055 A1 and 500,000 single-thread seeds 253 A1, the A1 counts of the earlier sweeps of the same seeds with nothing else. The ports at that source, on the mini: `fastiss --lockstep` 0 divergent on 20,000 two-thread and 10,000 one-thread gen.py programs, 5,000 at time0 1 and 15,000 random images; `--harness` 0 differ on 1,400,000 seeds; VecISS lockstep 0 divergent on 2,500 seeds (2.7 M lane-cycles). With A1 fixed in the generator (the mini, 2026-09-25) the same three sweeps match on every seed: 1,000,000 (`--classify both`), 4,000,000 and 500,000 matches, no mismatch; `fastgen --check` 0 mismatches on 300,000 seeds, `fastiss --lockstep` 0 divergent on 30,000 programs, `--harness` 0 differ on 1,300,000 seeds, VecISS lockstep 0 divergent on 2,000 seeds. With A1 retired, `VARIANTS` names no cause besides `base`, so `--classify vector`'s "trust a known cause, sample-check it later" shortcut is currently unreachable: every mismatch, in every mode, now gets a full CPU cross-check (a change in cost, not in correctness -- with the generator fixed, a real mismatch should not occur, so there is nothing left it would have been trusted to skip).

Throughput (M5 Max, 18 cores; the mini is an M4 Pro):

| | lane-cycles/s |
|---|---|
| numpy evaluator, generic netlist, 4,096 lanes | 0.85 M (signoff 0.79 M) |
| Metal evaluator, generic netlist, 4,096 / 16,384 / 32,768 / 65,536 / 131,072 lanes | 63 M / 176 M / 265 M / 252 M / 227 M (until 2026-09-21: 6.7 M / 17 M / 27 M / 48 M / 78 M) |
| vectorised ISS, 4,096 lanes, one core | 3.0-3.3 M |
| fastiss (C), one core, the workers' loop | 21.5 M |
| scalar ISS, one core | 0.05 M |

End to end, first version (M5 Max, 16 worker processes each building a chunk
of programs and running it on a fresh vectorised ISS, the same 20,000 seeds):
the GPU harness 752 programs/s, the CPU harness 266 programs/s, both with the
same 21 mismatches; M4's 100,000 seeds took 97.6 s (1,024 programs/s). The
netlist simulation itself is 26 times faster on the GPU at those lane counts
(17.4 M against 0.66 M lane-cycles/s) and up to 96 times at 131,072 lanes,
but the GPU was busy only 8-30% of the time: building each program in Python
(`make_program`, mostly the assembler) plus its ISS run cost ~5 ms of CPU per
seed, and that set the pace. Each program is ~960 cycles on the ISS and
~1,450 on the netlist lane (boot and post-halt window included).

End to end with the streaming supply (`pipeline.py`, `fastasm.py`;
2026-09-18):

| Run | Before | Now |
|---|---|---|
| M4's run on the M5 Max: 100,000 seeds, 16,384 lanes, 16 workers | 97.6 s, 1,024 programs/s | 26.6 s, 3,759 programs/s; the same 92 mismatches, diffs and category counts (first measured as 33.6 s while a stray process held a core) |
| 1,000,000 seeds on the mini: 16,384 lanes, 11 workers | (the M5 Max's million-seed sweep: 19 minutes including classification) | 215 s, 4,651 programs/s (16.7 million an hour), lanes 85% busy, plus 6.5 minutes to classify; 1,095 mismatches, all known causes (721 A1, 278 finding 15, 96 finding 16); seeds 1-100,000 give M4's 92 with the same diffs |

What changed, per two-thread program:

| | Before | Now |
|---|---|---|
| Assembly | asm.py twice, 1.3-1.7 ms | `fastasm`, 0.07 ms |
| Stimulus schedule | 0.84 ms | `schedule_packed`, 0.54 ms; since 2026-09-19 0.13 ms (M5 Max, 0.38 ms before; see below) |
| Program generation (`gen.py`, unchanged) | 0.85 ms | 0.85 ms, now the largest single cost; since 2026-09-21 `fastgen`, 0.015 ms including the assembly (see below) |
| Vectorised ISS | 1,024 lanes per chunk of seeds, then idle waiting for the chunk's slowest program | 4,096 lanes per worker, refilled as programs finish: 0.56 ms per program (mini) |

Two bugs mattered as much as the rewrites. VecISS copied its whole schedule
table whenever it added a row, which cost 16 ms per load once the table was
past 2,000 rows (29 of a worker's 76 s). The main process read the workers'
pipe only between GPU steps, so each step took on ~450 programs while about
14,000 lanes sat idle and the workers blocked on their writes; a reader
thread now drains the pipe continuously. On the mini a worker now builds a
program in 1.47 ms and runs its ISS in 0.56 ms, and 11 workers roughly
balance the 16,384-lane GPU at ~5,000 programs/s. More GPU lanes do not
help: the workers become the limit and each GPU step takes longer, which
lengthens the end-of-run tail (100,000 seeds on the mini: 2,644 programs/s
at 32,768 lanes, 2,365 at 65,536). On the M5 Max the 16 workers set the pace
(1.5 ms building and 1.1 ms of ISS per program there). A 100,000-seed run
spends ~20 of its ~35 s filling and draining the pipeline. The first packets
arrive after ~6 s, and the last long programs keep the GPU stepping at
~1,000 cycles/s. Long runs are the efficient unit.

Sweeps (2026-09-19). Classifying the mismatches with one scalar netlist
lane per seed took longer than finding them (6.5 minutes on 16 cores for the
1,095 of a million seeds), and `sweep.py` ran each 100,000-seed block as its
own run, paying the pipeline's fill and drain every time. With batched
classification and the streamed sweep, a million seeds on the mini take 236 s
including classification (4,236 programs/s, 15 million an hour), against
458 s for the per-block sweep with batched classification, with identical
results block by block. Classification in the background costs the run a
little CPU on the mini's 12 cores, so 10 workers do slightly better there than
11 (236-240 s against 246 s).

Host-side speed-ups (2026-09-19, each proven exact and adversarially
reviewed). Loading the free lanes in one batch (`load_many`: one masked clear
per run of nearby state words instead of a cache-missing column walk per
lane) takes the main loop from ~25 to ~5 us per program. The workers' per-program
work is cheaper: the stimulus schedule 0.38 -> 0.13 ms (Python's MT19937
seeding reproduced directly, pin ends found from block sums, only the kept
events accumulated; identical to `make_schedule` on ~2.4 million checks),
the boot waveform from a cached template, cheaper VecISS lane resets; a
program's build 0.78 -> 0.49 ms. Measured back to back on the mini, a million
seeds with classification: 237.5 and 238.7 s before, 196.7 and 196.7 s after
(5,084 programs/s), identical results; the M5 Max's 100,000-seed run 26.1 ->
20.8 s. Lowering the workers' priority (`--nice`) made no measurable
difference on the mini, and 32,768 lanes do not beat 16,384 there any more
(199.5 s): the mini is now balanced at ~5,000 programs/s between its 10
workers and its GPU loop. Across both machines (`lanes/fleet.py`) 4,000,000
seeds take 389 s, 10,293 programs/s (37 million an hour); with only four
segments the M5 Max finished ~100 s before the mini, so `--segment 5`
balances such a run better. Run-to-run drift on the mini between sessions is
~5%, so compare back to back.

Measuring locally needs care. Outputs go to `*.noindex` directories by
default, so Spotlight does not index the thousands of report files. zsh (the
default shell, and the one Claude Code's tools use) runs every `cmd &` job at
nice 5 (its BG_NICE option): a sweep started that way on a busy machine loses
the CPU to everything else, and its main loop falls behind (lanes 40% busy
instead of 80%); start long local jobs from bash or with `setopt
NO_BG_NICE` (`run`/`sweep` print a warning when they run niced). A laptop
with memory pressure (tens of GB compressed) runs a sweep at about half speed
whatever the code; check `top` before trusting a timing.

Worker build costs (2026-09-19, M5 Max, one worker, medians of alternating
runs while other jobs shared the machine, so approximate). `schedule_packed`
went from 0.38 ms to 0.13 ms per seed: the generator is seeded with numpy's
`init_by_array` (reusing one MT19937 per thread) instead of copying a Python
`Random`'s state into a new one, and each pin's last draw is found from
running sums of the gaps at every 128th draw plus one 128-draw cumulative
sum, where it had cumulated all ~10,000 gaps of every pin. Only the kept
events (t < 16,384) are cumulated, the last pin's draws stop at its kept
events, and the events are ordered by a radix sort on t. About 45 us of the
remaining 0.13 ms is MT19937 itself (~42,000 draws). The boot waveform is a
cached bit-timing template with the data bits placed on MOSI (20 us to 2 us),
static counts loop only over the mnemonics present (13 to 7 us), the words
go through `array.array` (8 to 2 us), and `VecISS.load` resets a lane with
one assignment per block of fields (the thread and serializer fields are rows
of four blocks; 28 to 11 us). `Built` went from 0.78 ms to 0.49 ms and one
worker (4,096 ISS lanes, 12,000 two-thread seeds) from 730 to 951
programs/s; the ISS (0.44 ms per program) and `gen.py` (~0.25 ms) are now
most of what is left. Exactness: 248,001 seeds (1-100,000, 100,000 random
below 2^63, seeds around 2^31, 2^32, 2^63 and 2^64, negative seeds, keys of up
to 7 words, random horizons and keeps including keep > horizon and horizons
before the first event, and 20,000 seeds with the fallback paths forced) give
`make_schedule`'s events and the previous implementation's arrays exactly;
the worker's packets and coverage totals for 12,000 seeds hash identically
before and after; a VecISS lockstep against the previous one (3,000 programs
in reused lanes, every state array after every load and step) is identical;
`tests/test_stim.py` carries a 2,700-seed version.

Program generation in C (`fastgen`, 2026-09-21; this Mac, one process while
other jobs kept the load at 1-4, medians of five interleaved blocks of 3,000
seeds). With the schedule, the waveform and the loads cheap, `gen.py` was
most of a program's build. `fastgen.c` ports it, together with
`random.Random` and asm.py's encoding of its lines, and is called through
ctypes. A two-thread program (the harness default) takes 12.2 us in C and
14.5 us through `fastgen.make_program` returning the numpy image (17.7 us as
a list), against 340 us for gen.py + `fastasm` (gen.py alone 249 us) and
1.84 ms for the reference (gen.py + asm.py); one thread 9.2 / 10.9 us
against 238 us. Of the 12 us, seeding the program's four `Random`s takes
2.4 us: `init_by_array` is a ~1,250-step serial chain, 4.9 us each as first
written, and the four chains now run interleaved with `mt[i - 1]` kept in a
register. Encoding takes ~1 us and generation (~220 lines) the rest.
`Built` went from 500 to 177 us per program, of which ~29 us was its
1-in-64 check against the reference (now `cosim.common.make_program` itself,
2.6 ms a call on a loaded M5 Max: ~40 us per program); a supply worker's build time per
program (`Built` plus the ISS load, 2 workers, 600 seeds, so rough) went
from 0.63 to 0.30 ms. The vectorised ISS (0.44 ms per program in the
paragraph above) is now most of a worker's time.

fastgen's exactness (`python -m lanes.fastgen --check`, 5 processes, one
library build for all of it): the image, thread-0 length, category counts in order, H2C
words and the generated source text agree with gen.py + asm.py on 782,000
seeds. They cover the harness default (two threads, length 60, h2c 3, all
ops, stim on) on seeds 1-200,000 and 2,000,001-2,200,000, and 20,000 seeds
each of: one thread; stim off, with two threads and with one; lengths 8, 20,
120 and 200 with two threads and 200 with one; h2c 0 and 4; seeds
0-19,999, 2^32 + k and -20,000..-1; five random ops subsets and the empty
set. Another 2,000 seeds of 2^64 + k were run with one thread. There were 0
mismatches and 0 fallbacks. On 5,943 seeds both paths raise the same layout
`AssertionError` with the same generated text: 4 at length 120 and 5,928 at
length 200 with two threads, 11 at length 200 with one. The random core
matched `random.Random` value for value and state for state on ~1,350
random call scripts and the seeding on ~700 keys (up to 20,800 bits,
negative), and the port's text matched gen.py for random `Gen` arguments;
ASan and UBSan found nothing. An adversarial review then found no wrong
program but gaps around the port, fixed the same day: `gen_text` gave words
for label prefixes that are not asm names (where asm.py fails, or reads
`X:nop;1:` as a label and a nop); two test-helper RNG calls reported a raise
where Python answers; nothing tested `random() * total` landing exactly on a
cumulative weight (now crafted states cover all 2,048 weight sets
`Gen.simple()` uses, 31,042 exact hits); the key words depended on the
host's byte order; the build cache missed a read-only `lanes/build`,
compiled the file on disk rather than the hashed bytes and left killed
builds' temporaries; and, most important, nothing tied the port to the
reference it copies, so a gen.py edit the self-test misses would have left
fastgen building the old generator's programs (hence `fastgen.REFERENCE`).
After those changes seeds 1-100,000 and 2,000,001-2,100,000 of the harness
default, 10,000 at length 200 (2,927 both raise), 5,000 of 2^64 + k with one
thread and 5,000 negative seeds (ops mem,pins,sig, h2c 0, stim off) agree
again, with 0 mismatches and 0 fallbacks, and a UBSan build passes the
tests. On the mini (its own compiler and library) 5,000,001 seeds in 13
configurations agree, with 0 mismatches and 0 fallbacks: the harness
default on 3,000,001-6,000,000, one thread on 1-500,000, stim off, lengths
100 and 120 (91 seeds raise the same `AssertionError` on both paths), h2c
0-4, seeds around 2^31 and three ops subsets. So do 1,300,002 more in 12
other configurations (negative seeds, 2^32 and 2^63 +- k, h2c 16, lengths 30,
150 and 200, three more ops subsets) and 300,000 random `Gen` argument sets
(text, counts and words, or both refusing). A recheck of those fixes found
that the reference the checks compared with was a copy of `make_program`'s
construction, so after an edit to `make_program` the documented recovery
(`--check`, then `--fingerprint`) would have passed a stale port. The
reference is now `cosim.common.make_program` itself, and the fingerprint
reads the files of the modules the process imported. `tests/test_fastgen.py` carries a 3,000-program version plus those
cases, the build cache and the fallback paths (15 s).

Where a sweep's time goes with fastgen (2026-09-21, the mini, 1M-seed
sweeps as above). This used an instrumented driver around the unchanged
sweep, macOS `sample` and per-thread CPU. The main process is not the limit:
- **Main loop:** 53 ms per iteration, a 42 ms GPU step (the same with 3,000
  or 16,000 live lanes) plus 11 ms of host work. It loads about 513 packets
  per iteration, everything the supply buffer holds, which is nearly empty.
- **Threads:** the main thread waits in `mx.eval` 74% of the time (it
  releases the GIL, checked), and the reader thread uses about 20% of a core.
- **GPU:** 18-20% of its lane-cycles are useful, so it could take about five
  times as many programs.

The machine's CPU is the limit. A million programs cost about 1,040
CPU-seconds on its 12 cores (8 performance, 4 efficiency):
- **Workers:** about 0.75 ms per program. The ISS is about 0.34 ms. The
  build is about 0.25 ms, of which the stimulus schedule is 61% (it draws
  every pin's toggles to MAX_CYCLES = 300,000, about 52,000 random numbers)
  and the 1-in-64 reference check 16% (now 1 in 256: ~4%).
- **Classification:** about 0.2 ms per program, spread over 4 processes.
  With 2 the run waits for classification at the end (136.6 s). Per
  mismatching seed on the M5 Max it takes about 108 ms: 66 ms re-simulating
  on the CPU netlist, 25 ms of scalar ISS variants, 17 ms rebuilding the
  program and the whole schedule.
- **Main process:** about 0.04 ms per program.

The workers' "waiting for the main process" (22% of their time) is a
symptom of the CPU limit, not of the transport:
- On an idle machine the pipes carry 142,000 packets/s.
- Under load, socket pairs with 8 MB buffers cut the workers' waiting from
  223 s to 27 s, but their build and ISS got slower by as much. The wall
  time was unchanged (122.0 / 120.4 s against 123.1 / 119.9 s).
- 8, 10 or 12 workers take the same time.

All these runs gave identical results block by block.

The ISS in C (`fastiss`, 2026-09-22; M5 Max, one process at a time unless
said). With fastgen the ISS was the largest share of a worker's time (0.34
of its 0.75 ms per program on the mini). `fastiss.c` (~1,600 lines) ports
`iss.py`'s `Machine` statement by statement, every unit in iss.py's order,
inside VecISS's lane harness (load as `cosim.common.iss_machine`, the
RUN / POST / DONE / TIMEOUT machine, the packed or listed schedule with the
horizon filter, the post-halt window), with VecISS's coverage counters and
`readout.py`'s vectors. One struct per lane, memory inline; each live lane
is stepped `n` cycles before the next (lanes never interact and the
coverage counters are sums, so this is VecISS's `step(n)` exactly);
dispatch is a `switch` on the decoded mnemonic. Every field is an `int64_t`
holding the value of the Python int it mirrors: TIME is never masked (the
serializers' sub-events compare it for equality with 32-bit targets, as
iss.py does), the -1 sentinels stay negative, and what Python allows and C
does not is written out (a rotate by 0, a width-32 mask, `& 31` of a bit
index of -1 (the transmit and receive bit indices), Python's floor `>>`).
The state is one buffer the wrapper owns, with no pointers in it (a
lane's schedule stays outside it, in the copy `load` makes as VecISS makes
one, and `fi_step` gets its address; the decode table is the library's
own, built when it is
loaded). Every entry point checks the whole header (all of it but the
coverage counters) and its arguments, pointers aligned for their type
included; `fi_step` checks the lane fields that index memory before it
steps a lane, and the rest of a lane, written only by `fi_load` and
`fi_step`, is trusted. The counters the wrapper exposes writable wrap as
VecISS's int64 arrays do. A lane-cycle costs ~47 ns
(21.5 M lane-cycles/s per process in the harness runs below, VecISS 3.5 M
at 8,192 lanes), whatever the number of live lanes, so a worker's drain is
nearly free. The real worker (`python -m lanes.fastiss --worker-bench
1-40000`, 8,192 ISS lanes): its ISS takes 0.041 ms per program instead of
VecISS's 0.190, and its whole time 0.243 ms instead of 0.401 (building and
loading ~0.18 ms either way); at 1,024 ISS lanes fastiss is the same (0.040
ms) while VecISS's fixed cost per cycle makes it 0.527 ms. The four runs'
packets and coverage are identical.

Evidence (`python -m lanes.fastiss`, 5 processes; on the source as first
committed, whose checks defaulted to time0 1, except where said):

- Per-cycle lockstep against `iss.py` (`--lockstep`: the lane's state, every
  field of `machine_snapshot` and the memory after every cycle; at the end
  the snapshot dicts, `result()` against `iss_state` and the readout vector
  against `to_vector`; the `Machine` is driven by the reference's schedule
  loop on the events the harness keeps, `harness_events`): 25,000
  two-thread and 25,000 one-thread gen.py programs of the harness default
  at time0 1 (24.0 M and 32.0 M lane-cycles), 4,996
  two-thread programs of length 120 started at time0 0 (8.8 M; 4 of the
  5,000 seeds fail `make_program`'s layout check), and 24,000 random
  images, 12,000 per thread mode (91.6 M lane-cycles: every encoding
  including the undefined ones, serializer setups, timed
  outputs of both threads, waits near TIME, TIME near 2^31 and 2^32 and a
  negative time0, 0-4 H2C words, random IRQ masks, packed schedules or
  events on every input pad, post windows 0-5, max_cycles 300-16,384 so
  many lanes time out): 0 divergences. Every mnemonic retired in each run.
- The workers' loop on both engines (`--harness`: per seed the status,
  cycles and readout vector, and the coverage counters of every task of
  16,384 seeds; fastiss's lane count, 256 to 4,096, and step, 1 to 1,000,
  varied between tasks): 1,000,000 seeds of the harness default, 150,000
  one-thread seeds, and 100,000 seeds with a horizon of 800
  (47,878 TIMEOUTs), all at time0 1: 0 differences. time0 1 is the slot
  phase the sweeps do not use (`run.calibrate_start` gives time0 0 on the
  generic netlist); the checks default to 0 since (`SWEEP_TIME0`).
- The same campaign ran once more before the last source change (the
  planted-fault hooks, compiled out): 55,000 gen.py programs, 24,000 random
  images and 1,150,000 harness seeds, 0 differences.
- ASan + UBSan (`-fno-sanitize-recover=all`; ASan's runtime preloaded, so one
  process per run): 3,000 gen.py programs and 2,500 random images in
  lockstep and 20,000 harness seeds; UBSan alone 3,500 more lockstep
  programs and 10,000 one-thread harness seeds at a horizon of 900 (5,798
  TIMEOUTs). Nothing found; both builds stop on the planted faults (a
  signed overflow, a read one byte past a schedule).
- After the adversarial verification's fixes (no wrong result was found; the
  fixes are the header, argument and queue-count checks, the schedule copied
  at load and never left stale by an interrupted load, `step(n)` past int64,
  the lockstep's schedule filter, the checks' default time0 0, the
  fingerprint's constants), on the source as committed now: `--lockstep` on
  5,000 two-thread and 5,000 one-thread gen.py programs at time0 0 (4.8 M
  and 6.3 M lane-cycles) and 2,000 random images per thread mode (12.3 M),
  and `--harness` on 100,000 seeds at time0 0 (95.4 M lane-cycles): 0
  differences. UBSan on 2,000 gen.py programs and 600 random images in
  lockstep and 10,000 harness seeds, ASan + UBSan on 300 gen.py programs,
  200 random images and 3,000 harness seeds, and the new C-side checks
  (every header field corrupted, queue counts out of range, misaligned
  pointers, the counters at INT64_MAX) on both builds: nothing found; both
  still stop on the planted faults. The step time is unchanged (25.9 M
  lane-cycles/s for both builds on the same 12,000 programs, one process),
  the self-test still 0.16 s. The verification's own runs at time0 0 found
  no difference either: on the mini (M4 Pro, Apple clang 21, fd60739)
  `--harness` on 1,700,000 seeds (1,000,000 two-thread, 300,000 one-thread,
  100,000 at a horizon of 800, 300,000 on an `-O3` build), the real worker
  on 200,000 sweep seeds and `--lockstep` on 10,000 programs per thread
  mode; here 65,536 harness seeds.
- The checks catch what they are for: builds with a planted fault
  (`-DFI_MUTANT`: ADD computing SUB, an inverted Manchester violation test,
  WAITT left out of the coverage counters, the readout's LATE bits swapped,
  a post window a cycle short) all fail the load-time self-test, and
  `tests/test_fastiss.py` shows each caught by the check meant for it: the
  lockstep sees the state faults (the Manchester one in only 11 of 60
  gen.py programs, hence the random images), only the comparison with
  VecISS sees the coverage fault, the result check the readout fault.
- End to end (`lanes.run --seeds 1-100000 --lanes 16384 --backend mlx
  --workers 4`, M4's seeds, at the sweeps' time0 0), with
  `LANES_FASTISS=0` and without: the same
  92 mismatches with the same diffs, the same coverage and category
  counts; the wall time went from 14.1 to 9.5 s (7,105 to 10,572
  programs/s), the workers' ISS from 0.23 to 0.05 ms per program and their
  CPU time from 45.5 to 25.9 s. Building programs (0.19 ms) is now most of
  a worker's time.
- Findings 15-18 (2026-09-24): `fastiss.c` takes `iss.py`'s changes (the
  `SIN` pop cycle, `rx_pop_time`; the received word written in place; the
  timeline transmit word indexed live, then in `tx_tl_nbits_idx`, since 20
  in the clocked path's word register; the 5-bit clocked `tx_pos`) and
  `fi_load` settles the pad synchronizers as `align_start` does;
  `REFERENCE` re-recorded. The self-test also runs the directed
  reproducers at both slot phases (40 cases after the recheck of 19-22, 44
  since finding 24, 54 since finding 25, 64 since finding 26):
  its gen.py programs do not reach 15, 18, the transmit side of 16, 19-22
  or 24-26. Here:
  `--lockstep` on gen.py seeds 1-300 per thread mode at time0 0 and 1-200
  at time0 1, random images 1-5,000 (two threads) and 1-3,000 (one
  thread), and `--harness` on seeds 1-3,000 per thread mode at time0 0
  and 1-1,000 at time0 1: 0 differences. Eleven builds, each with part of
  a fix left out or altered, all fail the self-test.
- Findings 19-22 (2026-09-24, from the review of 15-18): `fastiss.c` takes
  `iss.py`'s changes (the transmitter runs whatever `tx_en`; one word
  register for the timeline and clocked paths, `SSTAT` reading it in every
  mode; a receive-only master's clock on the registered arm; `clk_prev`
  recorded for every unit every cycle, `ser_apply_pending` no longer
  reading the lane) and `REFERENCE` is re-recorded (only the `iss.py` key
  changed). `iss.py`'s other change, a `time_rst` clearing the registration
  stamps, has no counterpart: neither port models host CSR writes. Here:
  `--lockstep` on gen.py seeds 1-300 (two threads) and 1-600 (one thread)
  at time0 0 and 1-600 per thread mode at time0 1, random images 1-500 per
  thread mode, and `--harness` on seeds 1-3,000 per thread mode at time0 0
  and 1-1,500 (one thread) at time0 1: 0 differences. Seven builds, each
  with one of the changes left out or altered (the timeline boundary, the
  half-bit or the clocked line level gated by `tx_en`, a mode switch
  abandoning the word, the unregistered arm, `clk_prev` only in the slave
  tick, no bit recorded at a clocked drive), all fail the self-test.
- The recheck of 19-22 (2026-09-24): `fastiss.c` and VecISS take
  `iss.py`'s clear of `tx_last_active` on `SSTART` and `SSTOP`
  (`ser_apply_pending`, VERIFICATION.md entry 20) and `REFERENCE` is
  re-recorded (only the `iss.py` key changed). `iss.py`'s other changes, a
  `time_rst` keeping the thread-slot alternation and clearing the
  timed-output queue's enqueue stamps, have no counterpart (no host CSR
  writes in the ports). The self-test runs the three new reproducers
  (`F20_MANCH`, `F20_LASTACT`, `F20_LASTACT_SSTOP`); a build without either
  clear fails it (`tx_last_active` differs at TIME 90 or 70), and VecISS
  without it fails `test_lockstep_findings_15_22`. Here: `--lockstep` on
  gen.py seeds 1-300 per thread mode at time0 0 and 1-200 (two threads) at
  time0 1, random images 1-500 (two threads) and 1-300 (one thread), and
  `--harness` on seeds 1-3,000 (two threads) and 1-2,000 (one thread) at
  time0 0 and 1-1,000 at time0 1: 0 differences.
- Finding 24 (2026-09-25, an audit of the ISS's power-on state):
  `iss.py`'s `SerState.msb_first` starts at 0, as the RTL's `cfg_q`;
  VecISS takes the default from `SerState` with no change, and
  `fastiss.c`'s `reset_lane` no longer sets it. `REFERENCE` is re-recorded
  (only the `iss.py` key changed). The self-test runs the two new
  reproducers (`F24`, `F24_TX`); a build that keeps `msb_first = 1` fails it
  at load (`ser.0.msb_first: 1 / 0`). Here: `--lockstep` on gen.py seeds
  1-600 per thread mode at time0 0 and 1-300 per thread mode at time0 1,
  random images 1-1,000 per thread mode, and `--harness` on seeds 1-4,000
  per thread mode at time0 0 and 1-1,500 per thread mode at time0 1: 0
  differences; VecISS (`lanes.iss_lockstep`, time0 0) on seeds 1-256 per
  thread mode: 0 divergent.
- Finding 25 (2026-09-25, from the audit of 24): `iss.py`'s `CRCPOLY`
  stores the polynomial left-aligned at the width in force (`crc_poly`,
  now the RTL's `poly_l`) and `CRCFEED` XORs it as stored and clamps n to
  1..8; VecISS and `fastiss.c` do the same (`CRCPOLY` through `crc_align`,
  the clamp in `crc_feed`), the field keeping its name and its place in
  `TH_SCALARS`. `REFERENCE` is re-recorded (only the `iss.py` key
  changed). The self-test runs the four new reproducers (`F25`, `F25_W16`,
  `F25_W8`, `F25_CLAMP`); the build from before the change fails it at load
  (`threads.0.crc_poly: 17019 / 2230714368`, at cycle 8 of a gen.py
  program: the field's meaning changed) and one without the clamp at
  `F25_CLAMP` (`threads.0.crc_l`, TIME 14). Here: `--lockstep` on gen.py
  seeds 1-1,000 per thread mode at time0 0 and 1-500 (two threads) at
  time0 1, random images 1-1,000 (two threads) and 1-500 (one thread), and
  `--harness` on seeds 1-5,000 (two threads) and 1-3,000 (one thread) at
  time0 0 and 1-2,000 at time0 1: 0 differences; VecISS
  (`lanes.iss_lockstep`) on seeds 1-256 per thread mode at time0 0 and 1:
  0 divergent.
  Its review: the CRC members decode with either f (`isa.py`, `f_value`
  None; VecISS's decode table is built from it, `fastiss.c`'s `MN_DEFS`
  has f -1 for them). `REFERENCE` is re-recorded again (the `iss.py` and
  `isa.py` keys), and so is `fastgen.REFERENCE`'s `isa.py` key (the
  encodings are unchanged: `fastgen --check` on seeds 1-300 at one and two
  threads, 0 mismatches). The self-test runs `F25_F1` too; a build with the
  old `MN_DEFS` is refused at load (`CRCCFG is (opcode, sub, f) (30, 0,
  0), tools/tempo/isa.py's (30, 0, -1)`). Here: `--lockstep` on gen.py
  seeds 1-150 per thread mode at time0 0 and 1-100 (two threads) at time0
  1, random images 1-150 (two threads) and 1-100 (one thread), and
  `--harness` on seeds 1-300 (two threads) and 1-200 (one thread) at
  time0 0 and 1-200 at time0 1: 0 differences; VecISS on seeds 1-64 per
  thread mode at time0 0 and 1: 0 divergent.
- Finding 26 (2026-09-25, from the review of 25): the 55 mnemonics outside
  the f pairs that isa.py defined with f = 0 only decode with either f
  (`f_value` None; VecISS's decode table is built from it, `fastiss.c`'s
  `MN_DEFS` has f -1 for them), and a unit op without a destination writes
  its unit's read data to a non-zero rd field when it completes (`iss.py`'s
  `UNIT_OPS_WITHOUT_RD`: 0, or the CRC value before the op; VecISS wraps
  those handlers, `with_u_rd`; `fastiss.c` writes rd after its switch from
  `crc_before`). `REFERENCE` is re-recorded (the `iss.py` and `isa.py`
  keys), and so is `fastgen.REFERENCE`'s `isa.py` key (the encodings are
  unchanged: `fastgen --check` on seeds 1-3,000 per thread mode and, with
  `--ops` limited to the `illegal` category (two threads: with mem, sig and
  crc), 1-2,000 per thread mode, 0 mismatches). The self-test runs the five new
  reproducers (`F26_F1`, `F26_F1_TIO`, `F26_RD`, `F26_RD_TIMED`,
  `F26_F1_RD`); builds without the rd write, with the CRC value read after
  the op, with rd written on a blocked attempt, or with the old decode are
  all refused at load, and the random images alone catch the first three
  (164, 15 and 54 of 200 divergent). Here: `--lockstep` on gen.py seeds
  1-600 per thread mode at time0 0 and 1-300 per thread mode at time0 1,
  random images 1-3,000 (two threads) and 1-1,500 (one thread), and
  `--harness` on seeds 1-4,000 (two threads) and 1-3,000 (one thread) at
  time0 0 and 1-1,500 per thread mode at time0 1: 0 differences; VecISS
  (`lanes.iss_lockstep`) on seeds 1-128 per thread mode at time0 0 and 1-64
  (two threads) at time0 1, and against `Machine` on fastiss's random
  images 1-800 (two threads) and 1-500 (one thread) at time0 0 and
  801-1,100 (two threads) at time0 1: 0 divergent (74 of the first 100
  diverge without the rd write).
- `tests/test_fastiss.py` (44 tests, 35 s) runs a few hundred programs of
  each kind at both slot phases, the supply through real workers with
  `LANES_FASTISS=0` and 1 (identical packets and coverage), every fallback
  path and the C side's refusals;
  `tests/test_pipeline.py` compares fastiss's supply with `jobs.run_chunk`
  on VecISS.

The workers run no spot check of fastiss. fastgen has one because both
simulators run the words it builds, so a wrong word never shows as a
mismatch. The ISS is the other side of the comparison: every vector fastiss
produces is compared with the netlist's, and a wrong one is a mismatch that
`whatif` re-runs on the scalar `iss.py`, which agrees with the netlist; the
verdict is `base`, the seed is listed under `not_reproduced` and the sweep
exits 1. That covers every program, not a sample, and names the seed; a
wrong TIMEOUT is re-run on the scalar ISS with the whole schedule anyway.
What the netlist cannot see is (1) a fastiss error that reproduces an RTL
divergence on the same seed and field, hiding a finding: a port checked
against iss.py cycle by cycle would have to go wrong in exactly the RTL's
way, and any other fastiss error shows up as a mismatch, which the sweeps
no longer expect at all (~1,120 per million before iss.py took the fixes
of findings 15-18, ~790 of them A1, none since the 2026-09-25 generator
fix of A1); and (2) the coverage counters, which nothing
downstream compares. A sample cannot check those cheaply either: they are
sums over all lanes, one program's share is not separable, and
recomputing it means
re-running the program on VecISS (~0.3 s for one lane) or instrumenting
iss.py. They are two keyed increments at the end of an execute turn, the
self-test compares them with VecISS in every worker process (it catches the
planted coverage fault), and `--harness` compared them on 1.35 million
seeds here (100,000 at the sweeps' time0 0). A scalar re-run of 1 program
in 2,048 (~10-20 ms) would cost 5-10 us
per program, 12-25% of fastiss's ISS time, and detect nothing the netlist
comparison does not. What guards fastiss is its self-test in every process,
the `REFERENCE` gate (after a change to what it mirrors: update
`fastiss.c`, run `--lockstep` on gen.py programs and random images and
`--harness`, which check against the reference as it is, then record
`--fingerprint`), and the netlist comparison. Not changed: `jobs.run_chunk`
(mutation, faults, names and their tests) and `iss_lockstep` keep VecISS;
`whatif`, `trace` and `run.scalar_pair` use the scalar `Machine`. On the
mini, whose compiler differs, at the final source (its own build, which
passes the self-test): `--lockstep` on 5,000 two-thread and 5,000
one-thread gen.py programs and 2,000 random images and `--harness` on
500,000 seeds, 0 differences; and 1M-seed sweeps with `LANES_FASTISS=0`
and 1 interleaved, identical block by block with the same coverage
counts, 80.6 / 79.2 s against 55.7 / 55.5 s (the workers' ISS 0.30 ->
0.06 ms per program; the GPU's lane-cycles 82% useful instead of 34%).

Metal kernel (2026-09-21, M5 Max; medians of interleaved runs in fresh
processes while other jobs shared the machine, so approximate). The kernel ran
one thread per 32-lane word through all 22,894 gates as straight-line code
(28,646 lines; per cycle 2,796 scalar state loads and 2,764 stores). A
256-cycle step took about as long for 1 live lane as for all (0.25 against
0.27 s at 16,384 lanes) and grew only slowly with lanes (0.18 / 0.27 / 0.32 /
0.35 s at 4,096 / 16,384 / 32,768 / 65,536): latency, not work. The
threadgroup size did not matter (32 to 512 threads: 0.27 to 0.32 s), the lane
machinery alone took 0.004 s, and pointing every state load at 8 cache-resident
rows (wrong results, timing only) cut the step to 0.096 s: the kernel waited
on its state loads, with only 16 SIMD groups in flight at 16,384 lanes and
~1,000 values live in the one thread. Now:

* a threadgroup is 16 SIMD groups over the same 32 words; the logic is split
  into 16 blocks by partitioning the roots (every flop's D and the outputs the
  machinery reads) so that each block's union of cones is small: greedy by
  decreasing cone, weighing a state word read as 2 gates, then single-root
  moves that cut the duplicated work within 1.1 times the largest block
  (16 blocks evaluate 32,500 gates for the 22,894); the lane machinery runs one
  lane per thread, the input and read-register planes by `simd_ballot`;
* during a launch the state lives in a working copy in which each block's
  flops are grouped by fours (by the blocks that read them), so blocks read and
  write it as uint4 quads: ~2,000 quad loads and ~700 quad stores per cycle per
  threadgroup instead of ~9,000 scalar loads; the launch copies the current
  half of `st` in and the last half back, so the host's layout and code are
  unchanged.

Step time at 16,384 lanes went 0.27 -> 0.070 s (16 blocks) -> 0.062 (lane
machinery per lane) -> 0.035 (weighing state reads, loads hoisted) -> 0.025
(uint4 quads, hoisting no longer helps) -> 0.024 (moves). Final, against the
old kernel: 16,384 lanes 0.247 -> 0.0238 s per 256-cycle step (17 -> 176 M
lane-cycles/s), 32,768 lanes 0.306 -> 0.0317 s (27 -> 265 M), one live lane
of 16,384 0.231 -> 0.0213 s; 4,096 / 65,536 / 131,072 lanes 9.4x / 5.2x /
2.9x. `run.main` on seeds 1-20,000 (16,384 lanes, 12 workers): 14.8 -> 9.7 s
wall (netlist 13.1 -> 6.3 s), and on 1-100,000 (16 workers) 21.2-23.5 -> 18.4-18.8
s, now bound by the workers; every summary field and every per-seed readout
digest identical, as are `lanes.faults` reports (512 sites, 2 rounds) and
the signoff netlist's state (Metal against numpy every 32 cycles). Where a
step goes now: pointing the loads at cache-resident quads leaves 0.010 s,
dropping the lane machinery 0.021, the barriers 0.022; one threadgroup alone
takes 0.018 s (its 16 SIMD groups share one core, each two to three times
slower than alone), 32 of them 0.032. Tried and dropped: 16 lanes per thread
(ushort; slower), 8 / 12 / 20 / 24 / 32 SIMD groups (slower than 16), staging
the most shared quads in threadgroup memory, prefetching loads further ahead,
a register-pressure scheduler for the blocks, `max_total_threads_per_threadgroup`,
another MUX form (no change). The first launch compiles the kernel (~8 s; Metal
caches it for later processes).

A compiler finding (2026-09-21, the mini's M4 Pro). Taking the SIMD group from
Metal's `simdgroup_index_in_threadgroup` attribute, not the thread's position,
made `test_sim_mlx` fail there, always at cycle 464: one lane's `rx_shreg_q`
got a bit at the wrong index (the attributes give the same values as the
position on both GPUs, checked). The state before that cycle and the lane's
inputs equal `sim_cpu`'s, and no flipped input bit gives the GPU's result.
Replaying the Comb block that stores those flops in Python gives `sim_cpu`'s
values, and one wrong value in it (the gate `v3914 = Q501.z | ~Q197.w`, or the
quad component feeding its only partner) reproduces what the GPU stored for
all 265 of the block's flops. The same source is exact on the M5 Max. An extra
barrier per cycle, one cycle per launch and a fresh working buffer each launch
change nothing, and checking every ballot's active mask (unrelated code) makes
it pass. So the M4 Pro's shader compiler miscompiled that variant. The kernel
keeps the position-derived indices, which are exact on both GPUs: the tests
pass on both, and on the mini `run.main --backend mlx` over seeds
5,000,001-6,000,000 gives every seed's readout digest identical to the old
per-word kernel's (the tree of 2026-09-19, before batched loading), with the
same 1,118 mismatches and diffs (223.5 -> 147.3 s wall, the workers' gains
included; the kernel's raw rate 10.4 -> 102 M lane-cycles/s, so 12% of its
lane-cycles are useful instead of 80%: the lanes now wait for the workers'
programs). A kernel change is therefore checked on both GPUs, against
`sim_cpu` (the tests) and against an earlier kernel over many seeds
(`run.main --save-vectors`), before its results count.

Vectorised ISS costs (2026-09-21, M5 Max, one worker in-process, 4,096 ISS
lanes, 12,000 two-thread seeds; five alternating runs in fresh processes each
while other sessions loaded the machine, so approximate). A VecISS cycle costs
a fixed ~0.4 ms of numpy calls once ~1,000 lanes are active plus ~0.12 us per
lane (before: ~0.5 ms plus ~0.23 us). At 4,096 lanes the stable `argsort` of
the mnemonic ids had been a 100 us timsort on int64 keys (now a radix sort on
uint8), 2D fancy indexing (`mem[ln, pc]`, `regs[le, rs]`, the timed-output
queues) cost 2-3 times flat indexing, and most per-lane work went through
gathers of the active lanes although nearly all lanes are active; now, with at
least 20% of the lanes active, `_cycle_full` computes the pads, the
synchronizer, the issue / execute selection, the serializer override and the
pad log on whole arrays and writes them back where a lane is active (the old
gathered `_cycle` remains below that, and both give identical state). Also:
the pad-edge fold runs as prefix rounds over lanes ordered by edge count (a
cycle's few lanes with 5-12 edges no longer cost a full numpy round each), the
watcher's condition is a 16-entry table and it writes only what changes, a
clocked serializer's update runs only on units with a clock edge or an idle
unit with a visible hold word, the tick's received bits are shifted in with one
`_rx_push`, CRCFEED XORs the fed bits into the register up front, and the
worker reads its finished lanes out with one `readout_vectors` call (15 us to
1-2 us per program). Steady state 1.56 -> 1.01 ms per cycle (0.36 -> 0.23 ms per
program); the worker's ISS 0.47 -> 0.33 ms per program and 887 -> 1,017
programs/s (medians; ranges 0.43-0.51 / 0.32-0.36 ms, 811-964 / 953-1,089
programs/s). About a quarter of that run's ISS time is its end: ~4,400 cycles
with fewer than 512 lanes still running, at 0.15-0.3 ms each, where the fixed
cost dominates. More ISS lanes amortize the fixed cost: `--iss-lanes 8192`
costs 0.17-0.24 ms per program in steady state (one process / six concurrent
ones) against 0.23-0.33 at 4,096, for ~40 MB more per worker and a longer
pipeline fill. On the mini a million-seed sweep takes 167.4-168.1 s with it
against 173.3-181.9 s (three runs each, interleaved; ISS 0.33 against 0.43 ms
per program), so it is now the default cap (`run.ISS_LANES_MAX`). Tried and
dropped: one handler call per group of similar mnemonics (1% faster), skipping
blocked WAITT / SIN retries before the execute pipeline and the watcher on
whole arrays (both slower: per-call cost, not lane count, dominates at these
sizes). Exactness: every state array of the previous VecISS and the new one
after every step on 28,100 programs (one- and two-thread, packed / list / no
schedules, time0 0-5, post 0/2/5, timeouts, idle and reloaded lanes, event
lists, each cycle path forced, 64 to 4,096 lanes), directed checks of every
rewritten formula on random states, the lockstep against `tools/tempo/iss.py`
at `LANES_LOCKSTEP_N=1024`, and the worker's packets and coverage for 12,000
seeds hash identically; `tests/test_iss_vec.py` runs the two cycle paths side
by side and checks `readout_vectors` against `to_vector(result())`. On the
mini, `run.main` over seeds 5,000,001-5,300,000 (numpy netlist) gives the same
332 mismatching seeds with the same diffs, and the same readout digest for
every seed, as the tree of 2026-09-19.

## Limits and choices

* Two-valued, zero-delay, single clock: the netlists are simulated
  functionally (the signoff netlist's timing is STA's business); async resets
  would be simulated as synchronous (none are used: every signoff flop's
  RESET_B is tied high).
* The compared state of a finished lane is read after the launch or chunk in
  which it finished (up to 255 cycles later on the GPU, 63 on the CPU).
  Nothing compared changes after DONE (above: the core halted, the host port
  idle, the stimulus pins held at their last level and their edges no longer
  recorded, the last timed output fired inside the 64-cycle window), so
  neither the verdicts nor the wording of a mismatch depend on when it is
  read; `--classify vector` relies on it and needs `--post 64`. The M3 (CPU)
  and M4 (GPU) diffs of their common seeds are identical.
* Every checked mismatch so far comes from the ISS or the generator; none
  from the RTL. The netlist lanes agree with the RTL under Icarus on all 20
  seeds re-run with `test_cosim`.
* SCK = clk/2 is outside HOST.md's clk/6 limit (write-only traffic, checked
  functionally); `--half 3` gives a legal rate.
