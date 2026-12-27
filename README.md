# TEMPO — a timed-I/O protocol emulator ASIC

![gds](../../workflows/gds/badge.svg) ![tempo-ci](../../workflows/tempo-ci/badge.svg)

TEMPO is an entry for the [Jane Street Protocol Emulator ASIC Competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
a general-purpose protocol emulator on IHP's 130 nm SG13CMOS5L process through
Tiny Tapeout (6x4 tiles, 0.92 mm², 50 MHz). It is a small two-thread CPU whose
pin instructions take a time as an operand. The hardware knows about pins, time
and bits; every protocol is firmware.

**For judges: start with [docs/WRITEUP.md](docs/WRITEUP.md)** (fifteen minutes:
the idea, flexibility, timing limits, verification, limits), then
[docs/AI_USAGE.md](docs/AI_USAGE.md) (how AI tools were used).

**Everything here is simulation or formal proof. Nothing has run on silicon or
on an FPGA board.**

## The idea: time is an operand

```
outt   r4, r3, 0x0400      ; pin 10 takes r4's bit at TIME == r3 (the pad shows it one cycle later)
int    r5, r3              ; sample the 24-bit pin vector at TIME == r3
waitp  r2, r0, 19, W_FALL  ; r2 = the cycle of the next falling edge on pin 19
sstart 0, r2               ; serializer 0: bit k at r2 + k * 434.03 cycles
```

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

## Try it

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/). Nothing else for the
first four lines.

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
mkdir -p build && python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log     # the exact pad edges of blink.s
python -m pytest tools/tempo/tests -q                   # toolchain: 1,392 tests, a few seconds
make unit                                               # 212 unit tests on the RTL
make -C test                                            # 6 system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_fw_lin            # one protocol's firmware on the RTL
formal/run_fast.sh                                      # the proofs that take seconds
```

| To run | You also need |
|---|---|
| `make unit`, `make -C test ...` | [Icarus Verilog](https://github.com/steveicarus/iverilog) 12 or later (`apt install iverilog`, `brew install icarus-verilog`) |
| `make -C test SIM=verilator ...` (about 6x faster) | Verilator 5.036 or later; CI builds 5.052 |
| `formal/run_fast.sh`, `sby` | the [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases) (release 2026-09-15 in CI), unpacked to `~/ttsetup/oss-cad-suite` or named by `OSS_CAD_SUITE_BIN` |
| gate-level tests (`GATES=yes`), hardening | the IHP PDK at `2bbec755` under `PDK_ROOT`; `gds/unpack.sh` for the netlist; Docker for hardening |
| `python -m lanes.run` | `numpy` (`uv pip install numpy`) |

Other suites follow the same pattern. Firmware modules: `test_firmware`,
`test_fw_uart`, `test_fw_spi`, `test_fw_i2c`, `test_fw_bridge`, `test_fw_usb`,
`test_fw_eth`, `test_fw_jtag_swd`, `test_fw_ps2`, `test_fw_onewire`,
`test_fw_can`, `test_fw_lin`, `test_fw_ws2812`, `test_fw_sent`,
`test_fw_sent_rx`, `test_fw_dmx512`. The peer-model tests need no simulator:
`python -m pytest test/tempo_tb/tests -q` (2,944 tests, about 35 minutes;
`--runslow` adds 1,040 more). [test/README.md](test/README.md) has every
option, and [formal/README.md](formal/README.md) every proof.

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

**Workflows.** `tempo-ci` runs on every push that touches code: lint, the
toolchain tests, every example assembled, unit and system tests, the fast
proofs, the 16 firmware modules under Verilator, and the per-push peer-model
tests. `tempo-slow` (manual) adds the long sweeps and every RTL module under
Icarus. `gds` packages the layout in `gds/` with Tiny Tapeout's custom GDS
action and runs the shuttle's precheck, the gate-level tests, an independent
LVS and the layout viewer, all on GitHub-hosted runners; the layout is not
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
* `test/models/`: IHP's behavioural SRAM model and, in `gl/`, a modified copy
  of IHP's standard-cell models (Apache-2.0); each file states its changes.
* `test/Makefile`, `test/tb.v` and the `test`, `docs` and `fpga` workflows
  derive from the Tiny Tapeout Verilog template (Apache-2.0).
* sigrok-cli and libsigrokdecode are used locally by `scripts/sigrok_check.py`; they are not vendored and not installed in CI.
* The power-grid approach for the macro follows
  [Liamolucko/ttihp0p4-sram-test](https://github.com/Liamolucko/ttihp0p4-sram-test).

## License

Apache-2.0.
