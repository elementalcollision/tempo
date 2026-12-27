# TEMPO — a timed-I/O protocol emulator ASIC

![gds](../../workflows/gds/badge.svg) ![tempo-ci](../../workflows/tempo-ci/badge.svg)

TEMPO is an entry for the [Jane Street Protocol Emulator ASIC Competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
a general-purpose protocol emulator on IHP's 130 nm SG13CMOS5L process through
Tiny Tapeout (6x4 tiles, 0.92 mm², 50 MHz). It is a small two-thread CPU whose
pin instructions take a time as an operand. The hardware knows about pins, time
and bits; every protocol is firmware.

**For judges: start with [docs/WRITEUP.md](docs/WRITEUP.md)** (half an hour in
full: the idea, flexibility, timing limits, verification, limits; its sections
1 to 3 and 8 are a twelve-minute version), then
[docs/AI_USAGE.md](docs/AI_USAGE.md) (how AI tools were used).

**Everything here is simulation or formal proof. Nothing has run on silicon or
on an FPGA board.**

## The idea: time is an operand

```
outt   r4, r3, 0x0400      ; pin 10 takes r4's bit at TIME == r3 (the pad shows it one cycle later)
int    r5, r3              ; sample the 24-bit pin vector at TIME == r3
waitp  r2, r0, 19, W_FALL  ; r2 = the cycle of the next falling edge on pin 19 (a start bit)
addi   r2, r2, 217         ; half a bit later: the centre of the start bit
sstart 0, r2               ; serializer 0 samples bit k at r2 + k * 434.03 cycles (115200 baud)
```

The first two lines are single instructions. The last three are how
`fw/examples/uart_rx.s` anchors its receiver on the edge of the start bit.

`TIME` is a free-running 32-bit cycle counter. Firmware computes a timestamp
with ordinary arithmetic and hardware next to the pins acts on it, so the CPU
only has to stay ahead of the wire. Two hardware threads take alternate clock
cycles, with no pipeline hazards and a fixed cost per instruction: one can
transmit while the other receives, or two protocols can run at once.

| | RP2040 PIO | TI PRU | XMOS xCORE | TEMPO |
|---|---|---|---|---|
| timing | counts instructions, plus delay bits | deterministic core; a separate timer | port counters and timers: timed output, timestamped input | 32-bit time base; pin instructions take a timestamp register |
| concurrency | 4 state machines per block | 2 cores per subsystem | up to 8 hardware threads per tile | 2 barrel threads, fixed cost |
| arithmetic | no adder | full 32-bit | full 32-bit | small 32-bit RISC |
| edge capture | wait on a pin, no timestamp | poll or capture inputs | conditional input sets a timestamp | a watcher returns the edge's cycle, with a timeout |
| serialization | shift registers with FIFOs | hardware shift modes | serializing ports | 2 serializers started at a timestamp, fractional bit period rewritable while running |
| scale | commercial microcontroller | commercial processor | commercial microcontroller | 24 Tiny Tapeout tiles |

Timed I/O is not new: XMOS xCORE and the PRET research machines are the nearest
relatives. What TEMPO adds, and how it differs, is in
[docs/WRITEUP.md](docs/WRITEUP.md) section 2, with sources in
[docs/RESEARCH.md](docs/RESEARCH.md).

![Block diagram of TEMPO: two hardware threads and the core's unit bus fan out
to the TIME/pin unit, two serializer units, a CRC engine and the FIFO/IRQ unit;
a shared arbiter and 4 KB SRAM sit below the core; the host SPI port reaches
memory, control registers and the FIFOs.](docs/tempo_block_diagram.png)

![Two timing traces of pin 10 from a simulation of the RTL: blink.s toggling
the pin at an exact 2000-cycle period, and uart_tx_ser.s shifting UART bits out
through serializer 0 at 434 cycles per bit.](docs/tempo_timing.png)

## What it runs

UART (fixed rate, and any rate from 300 baud to 1 Mbaud), SPI controller and
target, I2C controller and target, a UART-to-I2C bridge running both at once,
a USB 1.1 low-speed device (endpoint 0, and a NAK for its declared endpoint 1), 10BASE-T transmit and receive with clock recovery,
JTAG and SWD debug probes, PS/2, 1-Wire, CAN 2.0A, LIN, WS2812, SENT (transmit and receive) and
DMX512-A, plus a protocol-aware trigger and a logic analyser. Most of them were
written after the hardware froze, with no hardware change.
[docs/PROTOCOLS.md](docs/PROTOCOLS.md) has the evidence and the gaps for each.

## Quick start

Two ways in: run the tools and the tests (minutes), or build the layout again
(hours).

### Try it

Needs Python 3.12, [uv](https://docs.astral.sh/uv/), `git` and `make`. The
first five lines need no simulator. cocotb 2.0.1 installs as a wheel on macOS
and on x86-64 Linux; on arm64 Linux it is compiled during the first line, which
needs `g++` and `python3-dev` as well.

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
mkdir -p build && python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log     # the exact pad edges of blink.s
python -m pytest tools/tempo/tests -q                   # toolchain: 1,392 tests, a few seconds
make unit                                               # 212 unit tests on the RTL
make -C test                                            # 6 system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_fw_lin            # one protocol's firmware on the RTL (about 20 min under Icarus)
formal/run_fast.sh                                      # the fast proofs, about a minute in all
```

| To run | You also need |
|---|---|
| `make unit`, `make -C test ...` | [Icarus Verilog](https://github.com/steveicarus/iverilog) 12 or later (`apt install iverilog`, `brew install icarus-verilog`) |
| `make -C test SIM=verilator ...` (about 6x faster) | Verilator 5.036 or later. Homebrew's is new enough (5.054 on 2026-12-27); Ubuntu 24.04's package is 5.020, so CI builds 5.052 from source (the `verilator` job of `.github/workflows/tempo-ci.yaml`) |
| `formal/run_fast.sh`, `sby` | the [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases) (release 2026-09-15 in CI), unpacked to `~/ttsetup/oss-cad-suite` or named by `OSS_CAD_SUITE_BIN`; then `source scripts/env.sh` again, which adds the suite to `PATH` only where it finds it. On Linux see the note below the table |
| gate-level tests (`GATES=yes`), hardening | the IHP PDK at `2bbec755` under `PDK_ROOT`; the netlist from `gds/unpack.sh`, copied to `test/gate_level_netlist.v` (the commands are in [test/README.md](test/README.md#gate-level-simulation-what-to-know)); Docker for hardening |
| `python -m lanes.run` | `numpy` (`uv pip install numpy`), and `yosys` from the OSS CAD Suite on `PATH`: the netlist it simulates is built on first use |

**On Linux, cocotb runs on the system's Icarus, not the suite's.**
`scripts/env.sh` puts the suite ahead of the system `PATH`, and with the
suite's own Icarus cocotb fails to load (`make unit` and `make -C test` failed
that way on Ubuntu 24.04, arm64, on 2026-12-27). So on Linux the script also
sets `ICARUS_BIN_DIR`, the variable cocotb's makefiles take the simulator
from, to `/usr/local/bin` or `/usr/bin` when the suite's Icarus would be found
first and one of those two holds `iverilog` and `vvp`. `PATH` itself is as
before, so `yosys` and `sby` still come from the suite. An Icarus installed
somewhere else is named with `export ICARUS_BIN_DIR=...` before the script is
sourced; a value already set is kept. On macOS the script does none of this
(Homebrew's Icarus comes first there), and CI never has both in one job.
x86-64 Linux was not checked.

The nine lines were run on 2026-12-27 from a fresh clone in a new Ubuntu 24.04
container (arm64, Icarus 12.0 from `apt`, the suite of 2026-09-15). With the
packages named here, and the suite kept off `PATH` for the `make` lines (the
script did not yet set `ICARUS_BIN_DIR`), every line passed and every count
matched ([docs/STATUS.md](docs/STATUS.md), "Reproduction on a fresh machine").
The script's change was checked the same day in a second container with the
suite unpacked: `make -C test`, `make unit` and `formal/run_fast.sh` passed in
one shell.
The `test_fw_lin` line took 18.5 minutes there; `test_firmware` is the quick
one to try first (about a minute under Icarus).

Other suites follow the same pattern. Firmware modules: `test_firmware`,
`test_fw_uart`, `test_fw_spi`, `test_fw_i2c`, `test_fw_bridge`, `test_fw_usb`,
`test_fw_eth`, `test_fw_jtag_swd`, `test_fw_ps2`, `test_fw_onewire`,
`test_fw_can`, `test_fw_lin`, `test_fw_ws2812`, `test_fw_sent`,
`test_fw_sent_rx`, `test_fw_dmx512`. The peer-model tests need no simulator:
`python -m pytest test/tempo_tb/tests -q` (2,944 tests, 35 to 50 minutes; 47
of them need `sigrok-cli` and are skipped without it, and 4 skip by design;
`--runslow` adds 1,040 more). [test/README.md](test/README.md) has every
option, and [formal/README.md](formal/README.md) every proof.

### Harden the layout again

The layout in `gds/` was built by Tiny Tapeout's action
`tt-gds-action@ihp-cmos5l` at `3412659`. These are that action's steps with the
versions it used; a local run with them gave the same layout as the tag run
(equal normalised GDS hash, [docs/PRECHECK.md](docs/PRECHECK.md), 2026-09-21).

```bash
source scripts/env.sh                         # PDK=ihp-sg13cmos5l, PDK_ROOT, LIBRELANE_TAG=3.1.0.dev3
git clone -b ihp-sg13cmos5l https://github.com/TinyTapeout/tt-support-tools tt   # once; tt/ is git-ignored
git -C tt checkout f6bf5c58                   # the tools commit of the tag run (its commit_id.json)
pip install -r tt/requirements.txt librelane==3.1.0.dev3
./tt/tt_tool.py --create-user-config --ihp
./tt/tt_tool.py --harden --ihp                # LibreLane in Docker; 2 h 21 min on 12 cores in the tag run
```

It needs Docker and IHP-Open-PDK at `2bbec755` under `PDK_ROOT`. The tools
branch has had one commit since the tag run (`d66cf179`, the 8x4 tile size).
[gds/README.md](gds/README.md) lists the files to replace afterwards and their
checksums, and [docs/RUNNER.md](docs/RUNNER.md) describes the runner of the
tag run. This was not run again for the submission: the last full hardening
was the dry run of 2026-10-26 (run 40328753431, the same action and versions,
every job passing). The newer `ttihp27a` line of the action did not produce a
layout in two trials ([docs/WRITEUP.md](docs/WRITEUP.md), section 9).

## What is here


| | |
|---|---|
| `src/` | 14 Verilog-2005 modules, the SRAM macro's stub, and the LibreLane configuration |
| `gds/` | the signed-off layout (GDS, LEF, netlist, DEF) with checksums; [gds/README.md](gds/README.md) |
| `macro/` | the IHP 1024x32 SRAM macro, with its power straps extended; the README there has the checksums and the recipe |
| `docs/spec/` | instruction set (`ISA.md`, normative), architecture, host port, programming guide, verification plan |
| `tools/tempo/` | assembler, disassembler, cycle-accurate simulator, host library, and a MicroPython driver for the Tiny Tapeout demo board (tested against the RTL, not yet on a board) |
| `fw/` | 28 example programs and the shared include file; [fw/README.md](fw/README.md) |
| `test/` | unit, system and firmware tests (cocotb), protocol peer models and their own tests, simulator-versus-RTL co-simulation, the fault-planting campaign |
| `scripts/` | helpers; `sigrok_check.py` has third-party protocol decoders judge simulator traces ([docs/SIGROK.md](docs/SIGROK.md)) |
| `formal/` | SymbiYosys properties and their planted-fault checks |
| `lanes/` | gate-level co-simulation of many random programs side by side, on CPU or GPU |
| `docs/` | the write-up, protocol evidence, AI use, the dated status record, the datasheet page (`info.md`) |

**Working records.** `docs/STATUS.md`, `docs/prd/PRD.md`, `docs/RESEARCH.md`,
`docs/RUNNER.md`, `docs/RUNPOD.md`, `docs/handoff/`,
`docs/lane-parallel-cosim-prompt.md` and `docs/tt-precheck-message.md` are the
project's working records, kept as they were written. They are dated and long;
the write-up and [docs/PROTOCOLS.md](docs/PROTOCOLS.md) carry what a first
reader needs, and name the record where a figure comes from one.

**Workflows.** `tempo-ci` runs on every push that touches code: lint, the
toolchain tests, every example assembled, unit and system tests, the fast
proofs, the 16 firmware modules under Verilator, and the per-push peer-model
tests. `tempo-slow` (manual) adds the long sweeps and every RTL module under
Icarus. `gds` packages the layout in `gds/` with Tiny Tapeout's custom GDS
action and runs the shuttle's precheck, the gate-level tests, a second LVS (RETRACE, the owner's own extractor) and the layout viewer, all on GitHub-hosted runners; the layout is not
hardened there: the flow was cancelled at the six-hour limit on GitHub's
2-core runner and is projected at 5 to 5.5 hours on the 4-core runner of a
public repository ([docs/WRITEUP.md](docs/WRITEUP.md) section 9,
[gds/README.md](gds/README.md)). `test` and `docs` are the
Tiny Tapeout template's. `fpga` (manual) is the template's iCE40UP5K build; it
is expected to fail and is named so, because the design needs 10,543 logic
cells and that part has 5,280.

## Third-party files

* `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/`: IHP's SRAM macro from IHP-Open-PDK
  (Apache-2.0, IHP PDK Authors), GDS and LEF modified as its README describes.
* `test/models/`: IHP's behavioural SRAM model (two files, unmodified) and, in
  `gl/`, a modified copy of IHP's standard-cell models, which states its
  changes (Apache-2.0, IHP PDK Authors).
* `test/Makefile`, `test/tb.v`, `test/tb.gtkw`, `info.yaml`, `src/config.json`
  and the `test`, `docs`, `fpga` and `gds` workflows derive from the Tiny
  Tapeout Verilog template (Apache-2.0); `src/config.json` also draws on
  [urish/ttihp-sram-test](https://github.com/urish/ttihp-sram-test)
  (Apache-2.0).
* sigrok-cli and libsigrokdecode are used locally by `scripts/sigrok_check.py`; they are not vendored and not installed in CI.
* `src/pdn_cfg.tcl` and `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/extend_pdn.py`
  are modified from
  [Liamolucko/ttihp0p4-sram-test](https://github.com/Liamolucko/ttihp0p4-sram-test)
  (Apache-2.0). The first descends from
  [urish/ttihp-sram-test](https://github.com/urish/ttihp-sram-test) and
  LibreLane's default `pdn_cfg.tcl` (Apache-2.0; Copyright 2025 LibreLane
  Contributors, Copyright 2020-2022 Efabless Corporation); the second credits
  [FPGA-Research/heichips25-tapeout](https://github.com/FPGA-Research/heichips25-tapeout)
  (Apache-2.0).
* `gds/`: this project's layout; it embeds IHP's standard cells and the SRAM
  macro above, from IHP-Open-PDK (Apache-2.0, IHP PDK Authors).

## License

Apache-2.0 ([LICENSE](LICENSE)) covers the design, firmware, tools and
documentation in this repository, except the third-party files listed above,
which keep their own copyright and terms (all of them also Apache-2.0).
