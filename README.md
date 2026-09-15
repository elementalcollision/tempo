# TEMPO — a timed-I/O protocol emulator ASIC

![gds](../../workflows/gds/badge.svg) ![test](../../workflows/test/badge.svg)

TEMPO is an entry for the [Jane Street Protocol Emulator ASIC Competition]
(https://blog.janestreet.com/protocol-emulator-asic-competition/): an
open-source, general-purpose protocol emulator on IHP's 130 nm SG13CMOS5L
process through Tiny Tapeout (6x4 tiles).

**Thesis: time is an operand.** Every pin operation can carry a 32-bit
timestamp that dedicated hardware honours to the cycle, so a tiny,
verifiable, 2-way barrel-threaded CPU can implement UART, SPI, I2C — and,
as stretch goals, low-speed USB and 10 Mbit Ethernet — in firmware with
zero timing jitter and no pipeline hazards.

| Document | Purpose |
|---|---|
| [docs/prd/PRD.md](docs/prd/PRD.md) | requirements, constraints, risks, milestones |
| [docs/spec/ISA.md](docs/spec/ISA.md) | instruction set (normative) |
| [docs/spec/ARCH.md](docs/spec/ARCH.md) | microarchitecture and module contracts |
| [docs/spec/HOST.md](docs/spec/HOST.md) | SPI host protocol and CSR map |
| [docs/spec/VERIFICATION.md](docs/spec/VERIFICATION.md) | verification plan |
| [docs/info.md](docs/info.md) | Tiny Tapeout datasheet page |

## Layout

```
src/         RTL (Verilog-2005), LibreLane config, SRAM blackbox
macro/       IHP SRAM macro views (GDS/LEF/LIB/CDL)
test/        cocotb tests: unit/, cosim/, system/; models/ (protocol peers, SRAM sim model)
tools/tempo/ assembler, disassembler, instruction-set simulator, host driver
fw/          firmware: protocol programs (assembly)
formal/      SymbiYosys properties
syn/         standalone Yosys synthesis (area) and FPGA scripts
docs/        specs, PRD, datasheet
```

## Quick start

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source .venv/bin/activate
make -C test            # RTL regression (Icarus + cocotb)
python -m tools.tempo.asm fw/examples/uart_tx.s -o build/uart_tx.bin
python -m tools.tempo.iss build/uart_tx.bin --trace
```

## License

Apache-2.0. Built in public.
