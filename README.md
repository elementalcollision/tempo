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
| `docs/spec/VERIFICATION.md`, `formal/` | verification plan, SymbiYosys properties |
| `docs/spec/AREA.md`, `syn/` | area tracking, standalone synthesis and FPGA scripts |
| `docs/STATUS.md` | current status and open items |
| `src/` | 14 Verilog-2005 modules + LibreLane config with the IHP 1024x32 SRAM macro |
| `tools/tempo/` | assembler, disassembler, cycle-accurate simulator, host library, RP2040 driver |
| `fw/examples/` | blink, FIFO echo, UART TX (bit-bang and serializer), UART RX, 2-thread UART echo, SPI master, SPI slave, I2C master, WS2812, protocol-aware trigger/glitch scheduler, 2-channel timestamped logic analyser |
| `test/` | cocotb: 165 unit tests, system tests through the SPI port, firmware tests against independent UART/SPI/I2C peer models, ISS-vs-RTL co-simulation |

## Verification, in one paragraph

Spec first: the ISA and every module contract were written before any RTL,
and each block was implemented from the contract by a different agent than
the one that wrote the golden model, so the instruction-set simulator and
the RTL are independent implementations checked against each other with
constrained-random programs. Protocol peer models (UART with ±3 % timing
checks, SPI in all four modes, I2C with clock stretching and NACK injection)
were written from the standards, not from the firmware. SymbiYosys proves
the memory arbiter unboundedly and checks the FIFO ordering and the
timed-output exactness contract to depth 20–40. The hardening flow is the
official Tiny Tapeout LibreLane flow, run locally in Docker.

## Quick start

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
python -m pytest tools/tempo/tests -q                    # toolchain (1173 tests)
make -C test/unit/core && make -C test/unit/tio          # ... or `make unit` for all blocks
make -C test                                             # system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_firmware           # firmware vs. protocol peer models
make -C test COCOTB_TEST_MODULES=cosim.test_cosim        # ISS-vs-RTL co-simulation
python -m tools.tempo.asm fw/examples/uart_echo.s -o build/uart_echo.bin
python -m tools.tempo.iss build/blink.bin --pin-log      # exact pad edge log
./tt/tt_tool.py --create-user-config --ihp && ./tt/tt_tool.py --harden --ihp   # GDS (Docker)
```

## License

Apache-2.0. Built in public.
