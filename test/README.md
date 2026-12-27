# TEMPO test suite

The tests by kind (docs/spec/VERIFICATION.md has the full layer map, L0-L6); the
first four live here:

| What | Where | Run with |
|---|---|---|
| L3 system tests (cocotb, full chip + SPI host) | `test/system/` | `make -C test` (this directory) |
| L5 gate-level tests (same system tests, post-synthesis netlist) | `test/system/` | `make -C test GATES=yes` |
| L1 unit tests (cocotb, one RTL module at a time) | `test/unit/<module>/` | `make unit` (repo root) or `make -C test/unit/<module>` |
| Harness self-tests (pure Python, no simulator) | `test/tempo_tb/tests/` | `pytest test/tempo_tb/tests` (add `--runslow` for the on-demand sweeps) |
| Formal proofs (SymbiYosys, Yosys; not under `test/`) | `formal/` | `formal/run_fast.sh` for the fast set (17 SymbiYosys tasks, the equivalence and mutant scripts), which the `formal` job of `tempo-ci` runs; `formal/README.md` has every job |

## Setup

```bash
source scripts/env.sh     # from the repo root
```

This puts on `PATH` the project's cocotb 2.0.1 virtualenv (`.venv/bin`), on
macOS Homebrew's `bin` (Icarus Verilog 13 and Verilator there), and the OSS CAD
Suite where it is unpacked, and sets `PDK_ROOT`. On Linux the simulators are
the system's own: cocotb fails to load on the suite's Icarus, so the script
sets `ICARUS_BIN_DIR` to the system's (`/usr/local/bin` or `/usr/bin`) when
the suite's would be found first; the README's "Try it" has the note. After a change of simulator or of its version
run `make -C test clean` first: a `sim_build` made by another Icarus version
is not rebuilt and does not run. Machine-specific locations (where the tools and the PDK live, the
remote build host) go in the untracked `scripts/local.env`; copy
`scripts/local.env.example`. Without it the defaults are
`~/ttsetup/{oss-cad-suite,pdk}`. Verify with `cocotb-config --version` and
`iverilog -V`.

## Running the system tests

```bash
make -C test              # RTL sim, generic on-chip memory
make -C test MEM=ihp      # RTL sim against the behavioural IHP SRAM macro
make -C test GATES=yes    # gate-level sim (needs PDK_ROOT and a synthesized
                           # test/gate_level_netlist.v -- see below)
```

`make -C test` (equivalently `cd test && make`) always works from the repo
root; it does not depend on the caller's working directory. `make test`
from the repo root's own `Makefile` does the same thing.

Output: `test/results.xml` (JUnit; CI fails the build if it contains a
`failure`), `test/tb.fst` (waveform -- open with `gtkwave test/tb.fst
test/tb.gtkw` or `surfer test/tb.fst`), and
`test/sim_build/{rtl,gl}{,_nodump}/` for compiled simulation artifacts
(a separate directory per `NO_DUMP` setting -- see the `NO_DUMP` row
below).

### Firmware modules

Each firmware module runs one or more programs from `fw/examples/` on the RTL
against its peer models: `make -C test NO_DUMP=yes
COCOTB_TEST_MODULES=<module> COCOTB_RESULTS_FILE=results_<module>.xml`.
`test_firmware` (11 tests: the original UART, SPI, I2C, trigger and
logic-analyser programs), `test_fw_usb` (11), `test_fw_eth` (8),
`test_fw_jtag_swd` (15), `test_fw_ps2` (3), `test_fw_onewire` (10),
`test_fw_can` (9), `test_fw_spi` (7), `test_fw_i2c` (5),
`test_fw_uart` (11: `uart_baud.s`, a UART at a host-selected baud rate and
frame format), `test_fw_bridge` (10: `uart_i2c_bridge.s`, UART and I2C at once on
the two threads), `test_fw_lin` (7: `lin_node.s`, a LIN 2.x responder), `test_fw_sent` (7:
`sent_tx.s`), `test_fw_sent_rx` (4: `sent_rx.s`, a SENT receiver on pin 19, driven by
the model `models/sent.py`), `test_fw_dmx512` (6: `dmx512_tx.s`) and
`test_fw_ws2812` (10: `ws2812.s`, a WS2812B-V5 / V6, WS2812 and SK6812 LED
driver on pin 10, judged by the datasheet receiver `models/ws2812.py`; its
TIME-wrap test deposits the TIME register, so it runs on Icarus RTL only and is
skipped under Verilator and at gate level). Each one has an ISS counterpart in
`test/tempo_tb/tests/` that carries the sweeps; the RTL module checks the same
contract numbers at the boundary points. Whole modules under Icarus on the Mac
mini (2026-10-19, default harness, with up to 13 jobs sharing the machine):
`test_firmware` 56 s, `test_fw_eth` 46 s, `test_fw_spi` 123 s, `test_fw_i2c`
102 s, `test_fw_uart` 383 s, `test_fw_bridge` 1,326 s, `test_fw_lin` 1,779 s
(`test_system` was 7 s on 2026-10-18); `test_fw_ws2812` took 58 s, with no claim
about the load on the machine. Under Verilator on the laptop (`REC=yes`):
`test_firmware` 12 s, `test_fw_eth` 6 s, `test_fw_spi` 20 s, `test_fw_i2c` 21 s,
`test_fw_uart` 56 s, `test_fw_bridge` 162 s, `test_fw_lin` 168 s; `test_fw_ws2812` takes 8 s under Verilator 5.052 (9 pass,
1 skip). The `rtl` job of `tempo-ci` runs all 16 firmware modules
under Verilator, in nine matrix jobs (134 tests; since 2026-11-12, when
`test_fw_sent_rx` joined `rtl (sent-dmx512)`). `tempo-slow` runs 19 modules
under Icarus: `test_system`, `test_firmware`, the 15 `test_fw_*`,
`test_rp2040_host_rtl` and `test_errata_v015`.

### Variables

| Variable | Default | Meaning |
|---|---|---|
| `SIM` | `icarus` | cocotb simulator backend. `verilator` (RTL only, Verilator >= 5.036) runs the same tests about 6x faster in simulation; see "Simulators" below |
| `GATES` | unset | `yes` selects the gate-level flow: the PDK's `sg13cmos5l_io`/`sg13cmos5l_udp` models, `test/models/gl/sg13cmos5l_stdcell_gl.v` (the PDK's stdcell models with a 50 ps clock-to-Q on every flop, see below) plus `test/gate_level_netlist.v` (the flow's `final/nl/*.nl.v`, copied in by hand; in the `gds` workflow the `gl_test` job copies it from the `tt_submission` artifact, which the custom GDS action packages from the netlist kept in `gds/`, see "Gate-level simulation: what to know"), with `-DGL_TEST -DFUNCTIONAL -DUSE_POWER_PINS -DSIM -DUNIT_DELAY=#1` (the IHP models ignore `UNIT_DELAY`). Exports `TEMPO_GL_NETLIST` so the tests' `boot()` X-initialises the flops (`tempo_tb/gl_init.py`) |
| `GL_ZERO_DELAY` | unset | `1` uses the unmodified PDK stdcell models (zero delay) instead of `test/models/gl/` |
| `MEM` | unset | `ihp` (RTL sim only, i.e. not combined with `GATES=yes`) substitutes `test/models/RM_IHPSG13_1P_{core_behavioral,1024x32_c2}_bm_bist.v` for `tempo_mem`'s generic `reg [31:0] mem[]` array, with `-DTEMPO_MEM_IHP -DFUNCTIONAL` |
| `PDK_ROOT` | unset | required only for `GATES=yes`; the IHP PDK install root |
| `UPDATE_EXPECT` | unset | `1` creates/overwrites `test/system/expect/*.txt` golden waveform files instead of comparing against them (`tempo_tb.ascii_wave.expect`) |
| `COCOTB_TESTCASE` | unset | comma-separated test function name(s) to run instead of the whole module, e.g. `COCOTB_TESTCASE=test_run_halt make -C test` |
| `NO_DUMP` | unset | `yes` skips `tb.v`'s `$dumpvars` (`-DNO_DUMP`) -- needed for `test_fw_usb` at gate level, whose longer multi-control-transfer tests grow an unbounded FST (`docs/USB_BRINGUP.md`). cocotb's Icarus makefile only rebuilds `sim.vvp` when a Verilog source changes, never on `COMPILE_ARGS`, so `test/Makefile` gives each `NO_DUMP` setting its own `sim_build/{rtl,gl}{,_nodump}` directory instead of silently reusing a binary built with the other setting |
| `REC` | unset | `yes` compiles `tb.v`'s equivalence recorder in (its own `sim_build`); see "Proving a harness or simulator change" below |
| `REC_PREFIX` | `test/rec` | where `REC=yes` writes `<prefix>.in.log` and `<prefix>.out.log`; give parallel runs distinct absolute prefixes |
| `SHORTCUTS` | unset | `no` runs the harness as it was before the speed-ups of `3d3ec56`: cocotb's Python clock instead of the GPI clock (`tempo_tb/clock.py`), no GPI log filter (`GPI_LOG_LEVEL` unexported), every `uio_in` write made even when unchanged (`tempo_tb/pins.py`), and the 1 ns settle wait in RTL as well as at gate level. Sets `TEMPO_TB_NO_SHORTCUTS`. Changes only the Python side, so it shares the build directory (no rebuild); it exists to re-record the equivalence evidence, see "Proving a harness or simulator change" |
| `SPI_LOAD` | unset | `yes` makes `SpiHost(backdoor=True)` load over SPI too (sets `TEMPO_SPI_LOAD`, `tempo_tb/spi_host.py`), as the gate-level flow and `MEM=ihp` already do. Python side only, no rebuild. Loading costs about 11.5 ms of simulated time per boot, so `test_fw_uart.py` multiplies its `TIMEOUT` by 4 whenever the backdoor is off (`SPI_LOAD=yes`, `GATES=yes` or `MEM=ihp`) |
| `VLT_SEED` | unset | `SIM=verilator` only: randomise the power-on state of every flop with this seed instead of zeroing it (`tempo_mem`'s array keeps its simulation zero-fill, `src/tempo_mem.v`) |
| `VLT_PUBLIC` | `tb` | `SIM=verilator` only: `tb` publishes just the testbench ports and the preloaded memory array (`test/verilator.vlt`); `all` keeps cocotb's `--public-flat-rw` for code that reaches deeper into `dut.user_project` (then add `VLT_WARN=-Wno-fatal`) |
| `VLT_ARGS`, `VLT_BUILD`, `VLT_WARN` | unset | extra Verilator arguments, C++ build arguments (e.g. `-j4`), and warning flags |
| `GPI_LOG_LEVEL` | `INFO` | cocotb's native log level, exported by `test/Makefile`: set, it filters GPI debug messages before they reach Python (about 5-9% of an Icarus run's instructions) without changing the log; `SHORTCUTS=no` unexports it |

`test/Makefile` sets `COCOTB_TOPLEVEL=tb`, `COCOTB_TEST_MODULES=test_system`,
and exports `PYTHONPATH` so `test/tempo_tb` and `test/system` (hence
`enc_min`) are importable regardless of the invoking shell's own
`PYTHONPATH`.

### Simulators

Icarus Verilog is the reference: 4-state, so uninitialised state shows up
as X, and the only simulator the gate-level flow (`GATES=yes`) runs on.
`make -C test SIM=verilator` runs the same RTL tests about 6x faster in
simulation (4.7-8.5x per module, Icarus 13 against Verilator 5.052; each
Verilator build adds about 9 s, so the short modules gain little end to
end). Verilator is 2-state and cycle based, and is what per-push CI runs the
firmware suites on. The two are kept honest against each other: CI records
`test_firmware` under both (`REC=yes`) and requires the same inputs and the
same outputs at every rising clock edge (`scripts/sim_equiv/compare.py
sampled`), and the full Icarus set runs on demand in the `tempo-slow`
workflow. `VLT_SEED=<n>` gives Verilator's flops a random power-on state,
as partial cover for the X behaviour it cannot model.

### Program loading: SPI or backdoor

`SpiHost.load_program` loads over the host SPI port, 64 core clocks per byte
with the core halted. The firmware modules construct `SpiHost(dut,
backdoor=True)`, which writes the image (and `preload_mem` setup data)
straight into `tempo_mem`'s RTL array instead and takes no simulated time;
it switches itself off against the gate-level netlist and `MEM=ihp`, where
only the SPI path is meaningful, and under `SPI_LOAD=yes`. `test_system` keeps
the SPI path, because it tests the loader itself. A backdoor-loaded run starts
the firmware earlier, so it is not cycle-identical to an SPI-loaded one; it
does go through the same sequence of output states, MISO masked
(`scripts/sim_equiv/compare.py sequence`). SPI loading adds about 11.5 ms of
simulated time per boot; `test_fw_uart_window` boots once per window point (26 ms
become 464 ms), so `test_fw_uart.py` multiplies its `TIMEOUT` by 4 when the backdoor is off.

### Proving a harness or simulator change

`make REC=yes REC_PREFIX=<prefix>` records every change on the chip's
boundary inputs and outputs and a hash of the outputs at each rising clock
edge. Record the tests before and after a change and compare:

```bash
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/before COCOTB_TEST_MODULES=test_fw_can
# ... make the change ...
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/after COCOTB_TEST_MODULES=test_fw_can
python3 scripts/sim_equiv/compare.py sampled /tmp/before /tmp/after
```

`exact` requires byte-identical logs, `sampled` the same inputs at every
rising clock edge plus the same output hash (writes may move within a
cycle), and `sequence` the same order of output states regardless of
timing, MISO masked.

The three properties of docs/spec/VERIFICATION.md ("Simulators and
equivalence") are re-recorded per firmware module `M` (all with `REC=yes`,
each recording under its own absolute `REC_PREFIX`):

```bash
M=test_fw_spi
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/on COCOTB_TEST_MODULES=$M     # the default harness, Icarus
# 1. the harness's shortcuts off (SHORTCUTS=no): same inputs at every edge, byte-identical output log
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/off COCOTB_TEST_MODULES=$M SHORTCUTS=no
python3 scripts/sim_equiv/compare.py sampled /tmp/on /tmp/off && cmp /tmp/on.out.log /tmp/off.out.log
# 2. Icarus against Verilator
make -C test SIM=verilator REC=yes REC_PREFIX=/tmp/vlt COCOTB_TEST_MODULES=$M
python3 scripts/sim_equiv/compare.py sampled /tmp/on /tmp/vlt
# 3. backdoor load against SPI load (SPI_LOAD=yes)
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/spi COCOTB_TEST_MODULES=$M SPI_LOAD=yes
python3 scripts/sim_equiv/compare.py sequence /tmp/on /tmp/spi
```

`SHORTCUTS=no` and `SPI_LOAD=yes` change only the Python side, so they reuse the
`sim_build` directory of the default run. `test_firmware` must be recorded with
`COCOTB_RANDOM_SEED=12345` on every one of these runs (as CI's `parity` job
does): its UART RX test draws jitter from cocotb's seeded random, so unseeded
runs differ from each other. The other firmware modules are deterministic
(`test_fw_ws2812` takes its random words from `random.Random(7)` and
`random.Random(11)`).

`test_fw_ws2812_time_wrap` deposits the TIME register, so it runs on Icarus RTL
only and Verilator skips it. Steps 1 and 3 record the whole module (10 tests);
for step 2 record the Icarus side with the other nine tests selected, so that
both recordings hold the same tests:

```bash
make -C test NO_DUMP=yes REC=yes REC_PREFIX=/tmp/on9 COCOTB_TEST_MODULES=test_fw_ws2812 \
  COCOTB_TESTCASE=test_fw_ws2812_reference,test_fw_ws2812_stream,test_fw_ws2812_limits,test_fw_ws2812_words,test_fw_ws2812_restart,test_fw_ws2812_host_traffic,test_fw_ws2812_overflow,test_fw_ws2812_neighbour,test_fw_ws2812_legacy_build
python3 scripts/sim_equiv/compare.py sampled /tmp/on9 /tmp/vlt     # /tmp/vlt as in step 2
```

At gate level (Icarus only) the shortcut check is `exact`, recorded one test per
run with its own `REC_PREFIX`:

```bash
make -C test GATES=yes NO_DUMP=yes REC=yes REC_PREFIX=/tmp/gl_on COCOTB_TEST_MODULES=test_fw_eth COCOTB_TESTCASE=<test>
make -C test GATES=yes NO_DUMP=yes REC=yes REC_PREFIX=/tmp/gl_off COCOTB_TEST_MODULES=test_fw_eth COCOTB_TESTCASE=<test> SHORTCUTS=no
python3 scripts/sim_equiv/compare.py exact /tmp/gl_on /tmp/gl_off
```

`test_fw_ws2812` was recorded at gate level as the whole module in one run per
setting (its 9 tests; `time_wrap` is skipped there), without `COCOTB_TESTCASE`.

The modules recorded this way on 2026-10-19 (eight, `test_fw_ws2812` among
them) and their results are in
docs/spec/VERIFICATION.md ("Simulators and equivalence"); a `test_fw_uart`
SPI-load run took 2,318 s on the Mac mini (that one figure is recorded here
only).

### Regenerating a waveform golden file

The first time a new `ascii_wave.expect(name, text)` call runs (or after an
intentional change to what it renders), create its golden:

```bash
UPDATE_EXPECT=1 make -C test COCOTB_TESTCASE=test_uart_tx_bitbang
```

then re-run without `UPDATE_EXPECT` and inspect `git diff` on the new
`test/system/expect/*.txt` file before committing it.

### Gate-level simulation: what to know

A flattened netlist starts with every flop at X, and 4-state simulation does
not always see that synchronous reset logic drives a D input to a constant:
synthesis can produce D = f(rst, q) that is 0 for every real q but X when q
is X. The sprint-6h netlist has one such flop (a timed-output queue counter,
D = ~(q | ~q) during reset) whose X then spreads into POUT and every output,
while the sprint-2 netlist happened not to. Silicon has no X. `boot()`
therefore forces every flop output to 0 for the first cycles of reset and
releases the forces while reset is still asserted (`tempo_tb/gl_init.py`),
after which the flops capture their real reset values. Two more details: the
PDK cell models are zero-delay, so `test/models/gl/` gives the flops a 50 ps
clock-to-Q to keep delta-cycle ordering from acting as hold violations; and
`SpiHost`/`PinBus` read output bits individually, because an X on any other
bit of `uo_out` used to make an integer conversion of the whole vector fail
and MISO read as 0. SDF back-annotation of the flow's `final/sdf/` was tried
first and would be the better cure, but Icarus 13 aborts in `vpi_scan` on
this netlist's SDF (even with the interconnect entries removed).

The long firmware suites run at gate level one test per job
(`COCOTB_TESTCASE=<test>`, `GATES=yes NO_DUMP=yes`), all in parallel: on
2026-10-19, up to 13 jobs at once on the 12-core Mac mini (Icarus 13, cocotb
2.0.1, the `v0.3-signoff` netlist). Per test: `test_fw_spi` 172 to 1,370 s,
`test_fw_i2c` 182 to 408 s, `test_fw_uart` 172 to 7,203 s, `test_fw_bridge` 545
to 2,810 s, `test_fw_lin` 618 to 5,254 s, `test_firmware` 9 to 205 s,
`test_fw_eth` 44 to 126 s; `test_fw_ws2812` ran as one module in 265 s. The
longest single tests were `test_fw_uart_window` 7,203 s, `test_fw_lin_limits`
5,254 s, `test_fw_lin_autobaud` 3,832 s, `test_fw_uart_spaced_floor` 3,702 s and
`test_fw_uart_error_recovery` 3,257 s. Results: `test_fw_spi` 7/7,
`test_fw_i2c` 5/5, `test_fw_uart` 11/11, `test_fw_bridge` 10/10, `test_fw_lin`
7/7, `test_firmware` 11/11, `test_fw_eth` 8/8 (its two clock-recovery tests skip
their 1518-byte frames there by design) and `test_fw_ws2812` 9 of 10 (the
TIME-wrap test is Icarus RTL only); `test_rp2040_host_rtl` was not run at gate
level.

In the `gds` workflow (since `02c49ed`, 2026-11-11) the `gl_test` job takes its
netlist from `gds/`, the netlist of the `v0.3-signoff` tag run, not from a
hardening step of its own: the `gds` job unpacks `gds/` (`gds/unpack.sh`, which
checks `gds/SHA256SUMS`), the custom GDS action packages it into the
`tt_submission` artifact, and `gl_test` copies
`tt_submission/tt_um_elementalcollision_tempo.v` to `test/gate_level_netlist.v`
and runs `GATES=yes make` (the default `test_system`, 6 tests; 6 of 6 in run
42949214523). See `gds/README.md`. Locally, `gds/unpack.sh` puts the same
netlist at `runs/wokwi/final/nl/tt_um_elementalcollision_tempo.nl.v`, and the
system tests on it passed 6/6 on 2026-11-11. The commands, from the repository
root after `source scripts/env.sh`:

```bash
gds/unpack.sh                                   # unpacks to runs/wokwi/final/ and checks gds/SHA256SUMS
cp runs/wokwi/final/nl/tt_um_elementalcollision_tempo.nl.v test/gate_level_netlist.v
make -C test GATES=yes NO_DUMP=yes              # test_system on the netlist, 6 tests
make -C test GATES=yes NO_DUMP=yes COCOTB_TEST_MODULES=test_fw_usb COCOTB_TEST_FILTER=test_fw_usb_ep1_nak   # one test of one module
```

`PDK_ROOT` must hold IHP-Open-PDK at `2bbec755`. A whole clone works; the
`gl_test` job of `.github/workflows/gds.yaml` fetches only the two folders of
cell models that the simulation reads (its step "Fetch the IHP cell models").
`COCOTB_TEST_FILTER` is a regular expression searched in the test's name, so a
name that begins another test's name selects both; a `$` at its end does not
reach cocotb through `make`.

## Running the unit tests (L1)

```bash
make unit                         # every test/unit/<module>/ that exists
make -C test/unit/<module>        # one module
```

`make unit` runs every `test/unit/<module>/` that has a Makefile: `core`,
`crc`, `fifo`, `host`, `ser`, `sys`, `tio` and `top` (212 `@cocotb.test` functions on
2026-11-15: core 26, crc 13, fifo 8, host 38, ser 42, sys 21, tio 62,
top 2; 207 on 2026-11-12; 190 on 2026-11-11, 168 up to 9697a2f, 2026-10-20; the 17 added on
2026-11-12 are tests for survivors of the generated faults, `docs/MUTATION.md`). `top` (`test/unit/top/`, 2026-11-11) tests
the reset synchronizer in the Tiny Tapeout wrapper through its internal `rst`
net, so it runs on RTL only, not on the gate-level netlist. Each Makefile includes cocotb's `Makefile.sim` with its
own toplevel and test modules (`TOPLEVEL`/`MODULE`; `core` uses
`COCOTB_TEST_MODULES`) for one RTL module or a small testbench around it
(`tb_core`, `tb_host`, `tb_ser`), per docs/spec/VERIFICATION.md L1.

## Running the co-simulation (L2)

```bash
make -C test COCOTB_TEST_MODULES=cosim.test_cosim COSIM_SEEDS=24
```

| Variable | Meaning |
|---|---|
| `COSIM_SEEDS`, `COSIM_SEED0` | number of random programs and the first seed (default 8, 1) |
| `COSIM_LEN` | program length in generator steps (default 60) |
| `COSIM_OPS` | comma list of categories: `pins,time,mem,fifo,crc,ser,ser_rx,ser_slave,sig,timed,watch,illegal` (default all) |
| `COSIM_H2C` | words pre-loaded into the H2C FIFO on both sides (default 3) |
| `COSIM_THREADS` | 2 (default): a second random program runs on thread 1 (even seeds give both threads a quota of the H2C words and the C2H depth and use blocking FIFO ops too, odd seeds use the non-blocking ops only); 1: thread 0 only |
| `COSIM_STIM` | 1 (default): the harness toggles the user inputs ui_in[7:3] at scheduled TIMEs on both sides (`cosim/stimulus.py`); 0: they stay 0 |

Compared after HALT: both threads' registers and halt codes, POUT, PINCFG, the
data words, the C2H contents, FLAGS, STATUS, and the full pad-edge log
(TIME, pin, level) of the 14 pad pins and the IRQ line (under a random
`IRQ_MASK` per seed) against the ISS's pin log. A mismatching seed's program is
saved as `test/cosim/fail_seed<N>.s`.
Triage: `SEED=<N> make -C test COCOTB_TEST_MODULES=cosim.test_trace` prints
the first diverging instruction; `cosim.test_ser_probe` sweeps serializer
receive timing and pad latency (`PROBE_*` variables); `cosim.test_watch_probe`
sweeps the watcher (pin kind, condition, immediate and timed edges, gap
before the wait, timeouts around the event time; `PROBE_*` variables);
`cosim.test_stim_probe` checks the external stimulus schedule's timing on
the watcher, `INT` and `INP` (`PROBE_SEEDS`, `PROBE_PINS`);
`cosim.test_ser_trace` prints a serializer unit's registers cycle by cycle in
both models (`SEED`, `SER_UNIT`, `SER_ARM`); `cosim.test_findings_probe` runs
the directed reproducers of co-simulation findings 15-22 and 24-26 and their
controls (`tools/tempo/tests/cosim_findings.py`, VERIFICATION.md section 8) on
the RTL and the ISS and checks the recorded RTL values.
`python3 test/cosim/coverage.py`
(no simulator) reports which mnemonics a seed range generates and retires on
the ISS, and the outcomes of the conditional and blocking instructions.

## Running the harness self-tests (no simulator)

```bash
pytest test/tempo_tb/tests              # the per-push set (what tempo-ci runs)
pytest test/tempo_tb/tests --runslow    # plus the on-demand sweep cases (or TEMPO_RUN_SLOW=1)
pytest test/tempo_tb/tests --shard 1/6  # one sixth of either, as CI splits it across jobs (tempo-ci: sixths of the
                                        # per-push set, --shard K/6; tempo-slow: --runslow in eighths, --shard K/8)
```

Cases marked `@pytest.mark.slow` are the long ISS sweep points: the 1-Wire
host-delay, reset-after-read and SEARCH device-count sweeps, the
temperature round-trip values, the largest 1-Wire model SEARCH/MATCH
ROM runs, the 10BASE-T clock-recovery sweeps S1-S5 in
`test_eth10_rx_iss.py` (ppm x frame length x phase, payload patterns,
jitter/DCD, random cases, the old firmware's ppm map), the UART sweeps S1-S6
in `test_uart_baud_iss.py` (300 baud duplex, the sender-clock window at every
rate, random fractional periods, every format at every rate, the floors in
1/8-clock steps, the receive latency), the bridge sweeps BS01-BS07 in
`test_bridge_iss.py` (every whole clock per bit, seeded random streams, every
length, every mutant against every check, the whole 256-byte EEPROM over the
UART, the echo latency at every host phase, the next command arriving around
the end of a held transaction) and the LIN sweeps S1-S13 in
`test_lin_iss.py` (bit rates 1 to 20.8 kbit/s, break, tolerance and sync
bounds at several rates, random sequences, all 64 identifiers, the shipped
100 ms idle reset), the WS2812 sweeps S01-S13 in `test_ws2812_iss.py` (ramps,
random sessions, the arrival, first-word and stall sweeps, the rate grid, the 30 fps
law, the latch at the 50, 80, 280 and 300 us resets, the waveform grid over every
datasheet bound, the straddle and alias-band scans, neighbour workloads and the
killer x mutant cross matrix) and the two long checks of `test_ws2812_model.py`.
The two WS2812 files together are 262 tests per push (133 s on the Mac mini) and
90 slow ones (14.5 minutes there). Each sweep keeps representative cases in the per-push set,
chosen so the per-push run still fails against every 1-Wire firmware
defect fixed so far when that defect is put back (`test_onewire_iss.py`'s
`_per_push`). The rest run with `--runslow` locally and in the manual
`tempo-slow` CI workflow (`test/tempo_tb/tests/conftest.py`).

### Third-party decoder checks (sigrok)

`test/tempo_tb/tests/test_sigrok_decoders.py` (47 tests: 41 checks and 6 planted
faults) runs `scripts/sigrok_check.py`, which feeds the ISS pad traces of the
examples to the decoders of sigrok-cli (0.7.2, libsigrokdecode 0.5.3) and
compares what they decode with what was sent. `python scripts/sigrok_check.py`
runs the 41 checks alone (54 s on 2026-11-12). Without `sigrok-cli` on `PATH`
the tests skip with a stated reason, so they run on a developer's machine and
skip in CI; they are counted in the per-push set (2,944 on 2026-11-12) but do
not run there. [`docs/SIGROK.md`](../docs/SIGROK.md) has the table and the
decoder limits. Not covered: SENT and 10BASE-T (no decoder).

These validate `test/tempo_tb/ascii_wave.py` (golden-file rendering) and
the independent protocol peer models and oracles in `test/tempo_tb/models/`
(the Layout tree below lists them) against each other and against a
hand-rolled I2C master stub, using
`test/tempo_tb/tests/fake_pins.py` -- a pure-Python, cocotb-free
`PinBus`-shaped stub with a manually driven cycle clock (`FakePinBus`).
This is what makes it possible to validate the protocol models before any
RTL exists, and to keep validating them in isolation afterwards. See that
file's docstring for how it composes two independent `FakePinBus` *views*
of one shared bus to model real open-drain contention (e.g. an I2C slave
and master both driving SDA). New I2C peers share a bus through `I2cBus` views (wired-AND + journal, peers see the pad one cycle late).

A plain import/compile check for the cocotb-dependent modules (which
`pytest` alone doesn't exercise, since it never touches `cocotb.*` APIs):

```bash
cd test && PYTHONPATH=system:. python -c "
import tempo_tb, tempo_tb.models.uart, tempo_tb.models.spi, tempo_tb.models.i2c
import test_system, enc_min
"
```

### Running `tempo-slow` on a local Dagger engine

`python3 scripts/dagger_slow.py` runs the `tempo-slow` workflow on a local
[Dagger](https://dagger.io) engine instead of GitHub's runners. The host needs
only the `dagger` CLI, a container runtime for its engine and Python 3 (the
script uses the standard library alone).

```bash
python3 scripts/dagger_slow.py                   # HEAD: every Icarus module and 24 peer-model shards, all at once
python3 scripts/dagger_slow.py --ref <ref>       # the committed tree of another ref
python3 scripts/dagger_slow.py --source <dir>    # a directory as it is, uncommitted edits included
python3 scripts/dagger_slow.py --shards 8 --parallel 8 --timeout 120
python3 scripts/dagger_slow.py --select peer:0/64 --select icarus:test_system   # a smoke test
```

It mirrors the workflow's two jobs, each run as its own `dagger` process
against the engine: `python -m pytest test/tempo_tb/tests -q --runslow --shard
K/N` for every shard K (`--shards N`, default 24; the workflow itself uses 8),
and `make -C test NO_DUMP=yes COCOTB_TEST_MODULES=<module>
COCOTB_RESULTS_FILE=results_<module>.xml` for every module in the workflow's
matrix. The module list is read from the workflow file, and the script stops if
the workflow's pytest, make, pip or apt command no longer matches the one it
runs. The tree is `git archive` of the ref (default `HEAD`), so it tests what CI
would check out. The container is `ubuntu:24.04` with apt `python3`,
`python3-venv`, `python3-pip`, `python3-dev`, `build-essential`, `make` and
`iverilog`, and a virtualenv holding `test/requirements.txt`. That base is
cached by the engine; the test steps get a fresh run id on every invocation, so
they always run. Unlike GitHub's runner, the Python is Ubuntu's own 3.12, the
container runs as root on the engine's CPU architecture, and the jobs share
the engine's CPUs: with no `--parallel` cap they all run at once, and each
job's `run` time includes that contention.

`report.md` (also printed) lists the versions in the container, the tree, one
line per job (result, test counts, in-container `run` time, whole-process
`wall` time) and the peer-model totals; `results.json` and a directory per job
(test log, exit status, JUnit file, dagger's own log) sit beside it under
`--out` (default `dagger-slow-<timestamp>` in the system temp directory). A
job passes only if the dagger process, the test command and the results all
say so: for a peer-model shard, pytest exit status 0, a summary line with no
failed or error, and as many tests as its round-robin share of
`pytest --collect-only --runslow` (counted in the same container); for an
Icarus module, `make` exit status 0 and a JUnit file with no failure or error
and as many testcases as `@cocotb.test` decorators in
`test/system/<module>.py`. When every shard ran, the report also checks that
their totals add up to the collection count. The exit status is non-zero if any
job failed or the totals differ.

Measured on 2026-10-26 (`docs/data/dagger-slow-2026-10-26/report.md`): the
whole workflow at `9697a2f` (the Icarus matrix has 18 modules since 2026-11-11, 19 since 2026-11-12), 24 shards and the 15 modules at once on an Apple
M5 Max whose OrbStack VM gives the engine 18 CPUs, passed in 58 min 10 s. The
peer-model shards gave 3219 passed, 98 strict xfails and 4 skips by design,
3321 in all, the collection count; the 15 modules passed with 128 testcases.
The longest jobs, sharing the CPUs, were shard 23/24 (58 min 5 s),
`test_fw_lin` (48 min 59 s), `test_fw_bridge` (44 min 12 s) and
`test_fw_onewire` (42 min 31 s). The same workflow on GitHub's 2-vCPU runners
(run 40328758235, the same day) took 69 to 116 minutes for each of six shards
and lost the other two at the 120-minute limit; those two passed on the Mac
mini (recorded in `docs/STATUS.md` by `1dfd224`).

## Running the mutation campaign

`python3 test/mutation/campaign.py` plants one RTL fault at a time in a scratch
copy of the repo and records which suites kill it (`unit`, `system`, `firmware`,
`protocols`, `cosim`, `formal`); the matrix is `docs/MUTATION.md`, the verdicts
`test/mutation/results.json` (docs/spec/VERIFICATION.md section 4b). One suite
can be added to the existing results without re-running the others; the other
suites' verdicts stay the earlier run's, so do this only when the RTL has not
changed (the `protocols` column was added on 2026-10-19 this way):

```bash
python3 test/mutation/campaign.py --suites protocols --merge --no-equiv --jobs 10
```

`--no-equiv` keeps the earlier Yosys equivalence verdicts. `protocols` runs the
twelve protocol modules of "Firmware modules" above under Icarus
(`NO_DUMP=yes`), shortest first, and the first module that fails kills the
mutant, so a survivor runs all twelve: about an hour under Icarus (3,536 to
4,230 s each on the Mac mini, 10 mutants at a time). A module with no result
after 5,400 s counts as a kill and is named in the detail.

### Generated faults and what counts as a kill

The 96 machine-generated RTL faults of 2026-11-12 (`docs/MUTATION.md`, "Generated
faults") are made and run with:

```bash
python3 test/mutation/generate.py --check        # the committed list regenerates identically (about 1 minute)
python3 test/mutation/campaign.py --generated --jobs 4 --gen-out <dir>/results.json   # the run, 32 minutes
python3 test/mutation/campaign.py --generated --gen-equiv --gen-out <dir>/results.json
python3 test/mutation/campaign.py --generated --gen-witness --gen-out <dir>/results.json
python3 test/mutation/campaign.py --generated --gen-report --gen-out <dir>/results.json
```

It runs the 8 unit suites, the 6 system tests and the fast formal jobs, not the
firmware suites. The committed results are `test/mutation/results_generated.json`.

Planted faults in the peer models and the firmware (the `*_iss.py` and
`*_model.py` files) count as killed only by a failed check: an
`AssertionError`, or a rig's `TimeoutError`. Since 2026-11-12 any other
exception, a crash of the test itself, does not count (six faults had been
"killed" that way). One weak spot of that date was closed on 2026-11-15: `HANG` in
`i2c_iss_rig.py` mapped several crash types to a hang verdict and is now the
rig's `TimeoutError` only.

## Layout

```
test/
  Makefile              cocotb Makefile for the system tests (this doc)
  tb.v                  TT testbench wrapper (instantiates the DUT as `user_project`)
  tb.gtkw               saved GTKWave layout for test/tb.fst
  requirements.txt      pytest / cocotb / pyyaml pins
  models/               IHP SRAM macro models for MEM=ihp (behavioural + wrapper)
  tempo_tb/             the harness package (see its own module docstrings)
    pins.py             PinBus: TT pin-space <-> DUT boundary port resolution
    spi_host.py         SpiHost: HOST.md SPI master + boot-sequence helpers
    ascii_wave.py       waveform rendering + golden-file expect()
    models/             independent peer models: UART, SPI, I2C, USB, 10BASE-T, JTAG, SWD, PS/2,
                        1-Wire, CAN, LIN, WS2812, SENT, DMX512, plus the nRF24L01 and 24C02 oracles and the bridge reference
    tests/              pytest unit tests for everything above (no simulator)
  system/
    test_system.py      the L3 cocotb tests
    test_firmware.py, test_fw_*.py  the firmware modules of "Firmware modules" above
    test_cosim_dbg.py, test_spi_dbg.py  debug benches (a co-sim seed's PC and registers;
                        the SPI master's SCK/MOSI edges)
    test_rp2040_host_rtl.py  tools/tempo/rp2040_host.py (MicroPython, unmodified) driving the RTL
                        through a cocotb bridge thread and a fake machine.Pin / time / TT SDK object
                        (both SDK enable() paths: with and without a config.ini section; every pin
                        read takes simulated time, so a MISO sample after the rising edge fails):
                        `make -C test NO_DUMP=yes COCOTB_TEST_MODULES=test_rp2040_host_rtl`
                        (8 tests, about 5 minutes under Icarus; TEMPO_RP2040_HOST=<path> tests another copy)
    enc_min.py           small local TEMPO instruction encoder (ISA.md)
    expect/             golden waveform files for ascii_wave.expect()
  unit/<module>/        L1 per-module cocotb tests: core, crc, fifo, host, ser, sys, tio, top
  cosim/                L2 ISS-vs-RTL co-simulation: gen.py, common.py, test_cosim.py, triage tools
```

## Assumptions worth knowing about

* Pin-space indices follow ISA.md 1.4 / ARCH.md 11 exactly: `0..7` = `uio[7:0]`,
  `8`/`9` = `uo_out[0]`/`uo_out[1]` (host MISO/IRQ), `10..15` = `uo_out[7:2]`,
  `16..18` = `ui_in[0:2]` (host SCK/CS_n/MOSI), `19..23` = `ui_in[7:3]`.
  `PinBus.set_input`/`get_output` only accept the non-host ranges; the host
  pins are driven/read directly by `SpiHost`.
* `SpiHost` and `PinBus` both read-modify-write `ui_in` so that user-pin
  drives (`PinBus`, bits 7:3) and host SPI drives (`SpiHost`, bits 2:0)
  never clobber each other. Construct `PinBus` before `SpiHost` (or before
  any test code drives pins) so there is a defined (0) baseline to
  read-modify-write from.
* `HALT` does not clear the host's `CTRL.run` bit; tests that load a second
  program into an already-halted thread explicitly clear `run` and pulse
  `treset` first (see `test_system._stop_and_reset_thread`).
* `ascii_wave`/models talk to any object exposing `resolved(pin)`,
  `set_input(pin, value)`, `watch(*pins)`, `.cycle`, and `async
  wait_cycle()` -- never a raw `dut` -- which is what lets the same model
  code run against the real `PinBus` (cocotb) and `FakePinBus` (plain
  asyncio, pytest) unmodified.
