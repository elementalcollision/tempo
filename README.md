# TEMPO — a timed-I/O protocol emulator ASIC

![gds](../../workflows/gds/badge.svg) ![test](../../workflows/test/badge.svg)

TEMPO is an entry for the [Jane Street Protocol Emulator ASIC Competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
an open-source, general-purpose protocol emulator on IHP's 130 nm SG13CMOS5L
process through Tiny Tapeout (6x4 tiles, ~0.9 mm²). UART, SPI and I2C are
firmware; the hardware only knows about pins, time and bits.

## The idea: time is an operand

Bit-banging fails in two ways: branches add jitter to every edge, and a core
that busy-waits for one edge cannot do anything else. PIO answers with a
rigid one-instruction-per-cycle machine and four tiny state machines; PRU
with a deterministic single-cycle RISC. Both make the *program counter* the
timing reference. TEMPO makes a 32-bit **timebase** the reference instead:

```
        outt    r4, r3, 0x0400       ; drive pin 10 from r4 exactly when TIME == r3
        int     r5, r3               ; sample all 24 pins exactly when TIME == r3
        waitp   r2, r0, 19, W_FALL   ; r2 = the exact cycle of the next falling edge on pin 19
        sstart  0, r2                ; serializer 0: bit k at r2 + k * 434.03 cycles
```

Dedicated hardware honours every timestamp to the cycle, so the CPU can be
slow, simple and formally verifiable — and it can run ahead of the wire. That
makes a **2-way barrel-threaded core** natural: two hardware threads alternate
cycles, so there are no pipeline hazards, every instruction has a fixed cost,
and two protocols (or TX and RX of one) run concurrently with zero
interference. A full-duplex UART echo is a 50-line program with one thread per
direction.

| | RP2040 PIO | TI PRU | TEMPO |
|---|---|---|---|
| timing reference | instruction stream + delay bits | instruction count | 32-bit timebase, timestamped pin ops |
| concurrency | 4 SMs, 32 shared instructions | 2 full cores | 2 barrel threads, 1024-word SRAM |
| ALU | jump-on-decrement only | full 32-bit | small 32-bit RISC, bit-field ops |
| edge capture | WAIT pin | poll R31 | latched watcher with timestamp and timeout |
| serialization | OSR/ISR + autopush/pull | software | 2 anchored serializers: NRZ/NRZI/Manchester, SPI master/slave, differential |
| CRC | host CPU | software | per-thread programmable CRC, 8 bits/step |

## What is here

| | |
|---|---|
| `docs/prd/PRD.md` | requirements, constraints, risks |
| `docs/spec/ISA.md` | instruction set (normative, v0.1.2) |
| `docs/spec/ARCH.md` | microarchitecture and module contracts |
| `docs/spec/HOST.md` | SPI host protocol and CSR map |
| `docs/spec/PROGRAMMING.md` | how to write a protocol in an afternoon |
| `docs/spec/VERIFICATION.md`, `formal/` | verification plan; SymbiYosys properties, riscv-formal-style ISA checks with an equivalence proof, planted-bug checks |
| `docs/spec/AREA.md`, `syn/` | area tracking, standalone synthesis and FPGA scripts |
| `docs/STATUS.md`, `docs/RESEARCH.md` | current status and open items; prior art and the ranked list of additions |
| `src/` | 14 Verilog-2005 modules + LibreLane config with the IHP 1024x32 SRAM macro |
| `tools/tempo/` | assembler, disassembler, cycle-accurate simulator, host library, RP2040 driver |
| `fw/examples/` | blink, FIFO echo, UART TX (bit-bang and serializer), UART RX, 2-thread UART echo, SPI master, SPI slave, I2C master, WS2812, protocol-aware trigger/glitch scheduler, 2-channel timestamped logic analyser, USB 1.1 low-speed device, 10BASE-T transmit/receive, JTAG and SWD debug-probe masters |
| `test/` | cocotb: 168 unit tests, system tests through the SPI port, 11 firmware tests against independent UART/SPI/I2C peer models plus 23 more (4 USB, 6 10BASE-T, 13 JTAG/SWD) against their own peer models, 108 simulator-free peer-model self-tests (`test/tempo_tb/tests`), ISS-vs-RTL co-simulation |
| `test/mutation/`, `docs/MUTATION.md` | mutation-testing campaign: 46 planted RTL faults, the kill matrix per suite, findings |

## Verification, in one paragraph

Spec first: the ISA and every module contract were written before any RTL,
and each block was implemented from the contract by a different agent than
the one that wrote the golden model, so the instruction-set simulator and
the RTL are independent implementations checked against each other with
constrained-random programs. Protocol peer models (UART with ±3 % timing
checks, SPI in all four modes, I2C with clock stretching and NACK injection)
were written from the standards, not from the firmware. SymbiYosys proves
the memory arbiter unboundedly and checks the FIFO ordering and the
timed-output exactness contract to depth 20–40. The core carries a
riscv-formal-style trace interface (`ifdef TEMPO_FORMAL`): every retired
instruction is checked against a spec model written from ISA.md (operands,
result, next PC, memory, HALT, illegal; PC chaining; register consistency)
to depth 30, the ISA cost table is proven cycle-exact whatever the other
thread runs, the traced core is proven equivalent to the production core,
and ten planted bugs are all caught. A mutation campaign then planted 46
representative faults across every module and ran all suites against each:
44 of the 45 non-equivalent mutants are killed (unit tests alone 93%, the
formal properties 100% of the modules they cover, firmware 29%, system 16%,
co-simulation 16%); it found and closed three test gaps and two gaps in the
arbiter proof, and its one survivor is the reset synchronizer's release
timing, which only static timing can see. The hardening flow is the official
Tiny Tapeout LibreLane flow, run locally in Docker; the current signoff
(`v0.3-signoff`, which replaced `v0.2-signoff` on 2026-09-21) closes hold and
setup at every corner at 50 MHz (implemented against a 17 ns target: +3.59 ns
slow-corner setup slack at 20 ns) with routing DRC and LVS clean, its routed
netlist passes all 17 system and firmware tests at gate level, and the Tiny
Tapeout precheck passes all 9 checks locally, the Pin check thanks to a power
grid with no stripes over the SRAM (`docs/PRECHECK.md`, `docs/spec/AREA.md`).
The same flow runs in CI on a self-hosted runner on a Mac mini
(`docs/RUNNER.md`), because GitHub-hosted runners cannot finish it inside
their 6-hour job cap; the CI build reproduces the local signoff exactly (same
timestamp-normalised GDS hash, byte-identical netlist and LEF, every shared
final metric equal), the CI LVS and gate-level test jobs pass, and the CI
precheck passes all 9 checks: the GDS workflow is green end to end. Two
notes for anyone reusing the configuration: LibreLane 3.1.0.dev3 runs
OpenROAD single-threaded unless `OPENROAD_THREADS` is set (upstream issue
librelane#1039), and Magic's cmos5l DRC deck is switched off in favour of
the KLayout foundry DRC that the precheck runs.

## Debug-tool demos

`fw/examples/trigger.s` is a protocol-aware trigger and glitch scheduler: it
matches a byte sequence on a UART line and places a pulse a host-chosen
number of cycles after the matched frame, jitter-free, because the pulse is
scheduled from the watcher's timestamp rather than from when the CPU
noticed. `fw/examples/la.s` is a two-channel logic analyser that records
every edge with a 20 ns timestamp and a 24-pin snapshot into SRAM rings the
host streams out over SPI; `tools/tempo/la.py` decodes UART, SPI and pulse
widths from the records. Both are checked on the RTL in `test/system/test_firmware.py`.

## Quick start

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
python -m pytest tools/tempo/tests -q                    # toolchain (1254 tests)
make -C test/unit/core && make -C test/unit/tio          # ... or `make unit` for all blocks
make -C test                                             # system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_firmware           # firmware vs. protocol peer models
make -C test COCOTB_TEST_MODULES=cosim.test_cosim        # ISS-vs-RTL co-simulation (COSIM_SEEDS, COSIM_OPS)
(cd formal/isa && sby -f isa.sby bmc cover cost)         # formal ISA checks (OSS CAD Suite)
yosys -q formal/isa/equiv.ys && python3 formal/isa/mutants.py   # equivalence proof, planted bugs
python3 test/mutation/campaign.py                        # mutation campaign (all suites, ~90 min)
python -m tools.tempo.asm fw/examples/uart_echo.s -o build/uart_echo.bin
python -m tools.tempo.iss build/blink.bin --pin-log      # exact pad edge log
./tt/tt_tool.py --create-user-config --ihp && ./tt/tt_tool.py --harden --ihp   # GDS (Docker, ~2 h)
```

## License

Apache-2.0. Built in public.
