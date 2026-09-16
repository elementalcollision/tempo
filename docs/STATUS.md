# TEMPO — status after sprint 0 and the sprint-1 physical iteration (2026-09-15/16)

## What exists

| Area | State |
|---|---|
| Specs | PRD, ISA v0.1.2, microarchitecture, host protocol, verification plan, programming guide, area tracking, per-block implementation notes (`docs/`) |
| RTL | 14 Verilog-2005 modules, full-hierarchy Verilator lint clean (incl. Verilator 5.02 in CI), Yosys clean; `MEM_IMPL` selects the IHP 1024x32 SRAM macro or a generic RAM. Core v0.3 (IR stage + slot operand capture: the instruction word and both operands are registered at the edge before a thread's slot, so execute starts from flops; same instruction costs; no combinational loop through the memory arbiter) re-verified: core 23/23, system 6/6, firmware 8/8, co-sim 24/24 |
| Unit tests (cocotb + Icarus) | core 23, timed-I/O 46, serializer 27, FIFO 8, CRC 12, sys 19, host 33 — **168/168 pass** |
| System tests | ID/CSR, memory, run/halt, FIFO echo, timed UART TX, pin modes — **6/6 pass** on the integrated chip through the SPI host port |
| Firmware tests (RTL vs. independent peer models) | blink, FIFO echo, UART TX bit-bang, UART TX serializer, UART RX (with jitter), 2-thread UART echo, SPI master (all 4 modes), I2C master (write/read/NACK/clock stretching), protocol-aware trigger (6 trials, jitter-free placement with the noise thread running), logic analyser (UART edges + pulse widths; SPI bus decode) — **11/11 pass** |
| Toolchain | assembler, disassembler, cycle-accurate ISS, host protocol library, RP2040 MicroPython driver — **1173/1173 tests pass**; all 10 firmware examples assemble |
| Firmware | blink, fifo_echo, uart_tx_bitbang, uart_tx_ser, uart_rx, uart_echo (2 threads), spi_master, spi_slave, i2c_master (clock stretching, NACK), ws2812, trigger (protocol-aware trigger / glitch scheduler), la (2-channel timestamped logic analyser + host decoders in `tools/tempo/la.py`) |
| Mutation testing | 46 representative faults planted one at a time across all 14 modules (`test/mutation/campaign.py`, `docs/MUTATION.md`): **44 of the 45 non-equivalent mutants killed (98%)**; unit tests alone 93%, formal properties 100% of the 18 they cover, firmware 29%, system 16%, co-sim 16%. The campaign found and closed 3 test gaps (watcher overrun on level, INT sample cycle, CTRL readback) and 2 gaps in the arbiter proof (steal threshold, read-valid contract); 1 accepted survivor (reset-synchronizer release timing, an STA matter), 1 mutant proven equivalent by Yosys |
| Co-simulation | independent cycle-accurate ISS vs RTL on constrained-random programs: **24/24 seeds match**; per-instruction trace tool for triage |
| Formal (SymbiYosys) | arbiter: **proven** (k-induction); FIFO: BMC-20 pass; timed-output exactness: BMC-40 pass (induction steps need invariants); **ISA checks in the riscv-formal style (`formal/isa/`)**: a trace interface on the core (`ifdef TEMPO_FORMAL`), an ISA.md spec model, per-instruction checks + PC chaining + register consistency + HALT/illegal: BMC-30 pass, 21/21 covers; fixed cost / thread isolation: BMC-26 pass; the traced core proven equivalent to the production core (Yosys equiv); 10/10 planted bugs caught; arbiter properties extended with the steal threshold and the read-valid contract |
| Synthesis (Yosys, CMOS5L typ lib) | 333,292 um^2 std cells, 2,690 flops, + 140,183 um^2 SRAM macro; ~52% die utilisation on 6x4 tiles |
| Physical (LibreLane 3.1.0.dev3, local Docker) | sprint 0: **full flow complete, GDS produced** (tag `v0.1-sprint0`): 0 routing DRC / 0 antenna violations, 62.6% utilisation incl. the SRAM macro (extended power straps + Metal2/3 ring), setup slack +0.12 ns @ 20 ns typical, -8.8 ns slow corner. Sprint-1 run 1 (core v0.2): 1 routing short in the SRAM pin channel and signoff -3.3 ns typ / -16.9 ns slow (detours + 2x optimistic in-flow wire RC, see AREA.md). **Sprint-2 (core v0.2, SRAM rotated so its pin edge faces the logic, RCX-calibrated wire RC, post-global-route repair): routing DRC 0 / antenna 0, setup slack +11.5 / +8.2 / +1.3 ns at fast / typ / slow, i.e. 50 MHz closes at every corner; hold -0.20 ns at the fast corner (16 endpoints) is the one open signoff item.** Sprint-4/5c (core v0.3, multi-corner repair) reached slow-corner +1.7 / +1.4 ns with fast-corner hold still -7 / -23 ps. **Sprint-6h (hold margins 0.30 / 0.25, run on the Mac mini): routing DRC 0 / antenna 0 / LVS clean, setup +9.9 / +6.7 / +0.95 ns and hold +0.16 / +0.35 / +0.71 ns at fast / typ / slow, TNS 0: every signoff timing check closed at every corner. It is the submission candidate (`runs/wokwi`, `src/config.json`).** |
| Gate-level simulation | the routed netlist (with the SRAM behavioural model) passes all 6 system tests |
| Repo | private GitHub repo `elementalcollision/tempo` (main + tag `v0.1-sprint0` pushed 2026-09-16), Apache-2.0, TT cmos5l template layout, CI (lint/unit/system/docs on push; GDS on tags or dispatch) |
| Compute | this Mac (18 cores) runs up to ~4 LibreLane containers; the M4 Mac mini (Tailscale, OrbStack, 12 cores) is a second hardening host driven by `scripts/remote_harden.sh` (sync / run / status / fetch); results are bit-identical to the local flow, synthesis-to-global-routing in ~5 min |

## Key design decisions (see PRD §3)

* "Time is an operand": `OUTT/INT/WAITE` carry cycle-exact timestamps honoured by hardware; serializers anchored to a timestamp with a 24.8 fixed-point period.
* 2-way barrel core (no hazards, fixed costs, thread isolation) with 8 GPRs and a unified 1024x32 SRAM.
* Group opcodes for SER/CRC/SYS (found and fixed during implementation: the 6-bit opcode field could not hold the original numbering).

## Open items (ordered)

1. ISS-vs-RTL co-simulation: **24/24 random seeds match** (registers, POUT, PINCFG, HALTCODE, 256 data words; ~2000 instructions). Next: add serializer/CRC/FIFO ops to the generator and make the ISS phase-exact relative to host writes.
3. Area diet to ~260K um^2 logic (docs/spec/AREA.md plan): shared CRC datapath, debug read port via the existing register-file port, serializer trims.
4. LibreLane signoff: **closed by sprint-6h** (all corners, hold and setup, DRC/LVS clean). Remaining: the CI GDS workflow on the tag must reproduce it. **TT precheck run locally (docs/PRECHECK.md): foundry DRC and all geometry checks pass; two checks fail for every SRAM design on CMOS5L (marker layers, macro-interrupted power stripes) and need a decision from Tiny Tapeout.**
5. FIFO/TIO induction invariants for unbounded proofs; thread-isolation formal property.
6. Stretch protocols: USB low-speed, 10BASE-T; JTAG/SWD/PS2 examples.
7. Make the repo public when ready (build in public), fill in the Jane Street sign-up form, datasheet images.
