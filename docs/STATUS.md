# TEMPO — status after sprint 0 (2026-09-15/16 overnight build)

## What exists

| Area | State |
|---|---|
| Specs | PRD, ISA v0.1.2, microarchitecture, host protocol, verification plan, programming guide, area tracking, per-block implementation notes (`docs/`) |
| RTL | 14 Verilog-2005 modules, full-hierarchy Verilator lint clean, Yosys clean; `MEM_IMPL` selects the IHP 1024x32 SRAM macro or a generic RAM |
| Unit tests (cocotb + Icarus) | core 23, timed-I/O 44, serializer 27, FIFO 8, CRC 12, sys 19, host 32 — **165/165 pass** |
| System tests | ID/CSR, memory, run/halt, FIFO echo, timed UART TX, pin modes — **6/6 pass** on the integrated chip through the SPI host port |
| Toolchain | assembler, disassembler, cycle-accurate ISS, host protocol library, RP2040 MicroPython driver — **1173/1173 tests pass**; all 10 firmware examples assemble |
| Firmware | blink, fifo_echo, uart_tx_bitbang, uart_tx_ser, uart_rx, uart_echo (2 threads), spi_master, spi_slave, i2c_master (clock stretching, NACK), ws2812 |
| Formal (SymbiYosys) | arbiter: **proven** (k-induction); FIFO: BMC-20 pass; timed-output exactness: BMC-40 pass (induction steps need invariants) |
| Synthesis (Yosys, CMOS5L typ lib) | 333,292 um^2 std cells, 2,690 flops, + 140,183 um^2 SRAM macro; ~52% die utilisation on 6x4 tiles |
| Physical (LibreLane 3.1.0.dev3, local Docker) | template flow validated; TEMPO passes lint, synthesis, floorplan, macro placement, PDN (with extended SRAM power straps + Metal2/3 ring), placement, CTS; routing/signoff in progress at the time of writing |
| Repo | local git, 20+ commits, Apache-2.0, TT cmos5l template layout, CI workflow drafted; not yet pushed |

## Key design decisions (see PRD §3)

* "Time is an operand": `OUTT/INT/WAITE` carry cycle-exact timestamps honoured by hardware; serializers anchored to a timestamp with a 24.8 fixed-point period.
* 2-way barrel core (no hazards, fixed costs, thread isolation) with 8 GPRs and a unified 1024x32 SRAM.
* Group opcodes for SER/CRC/SYS (found and fixed during implementation: the 6-bit opcode field could not hold the original numbering).

## Open items (ordered)

1. Firmware-level tests against the protocol peer models (UART RX, echo, SPI master, I2C master) — being debugged; the serializer TX path is proven (uart_tx_ser passes).
2. ISS-vs-RTL co-simulation harness (`test/cosim`) — module path fixed; first seeds pending.
3. Area diet to ~260K um^2 logic (docs/spec/AREA.md plan): shared CRC datapath, debug read port via the existing register-file port, serializer trims.
4. LibreLane signoff: timing at slow corner, DRC/antenna via KLayout, TT precheck, gate-level simulation.
5. FIFO/TIO induction invariants for unbounded proofs; thread-isolation formal property.
6. Stretch protocols: USB low-speed, 10BASE-T; JTAG/SWD/PS2 examples.
7. Push to GitHub (public, build in public), fill in the Jane Street sign-up form, datasheet images.
