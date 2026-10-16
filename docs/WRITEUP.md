# TEMPO: write-up for the judges

TEMPO is our entry to the Jane Street Protocol Emulator ASIC Competition. This
page is the entry point: what the chip is, the evidence that it can be
reprogrammed for protocols it was not designed for, which protocols are
demonstrated and how well, how it was verified, what is weak, and how to
reproduce everything. Every number below is taken from a document or test in
this repository, and each section links to its source. **Everything is
simulation. No part of this design has been run on silicon or on an FPGA, and
nothing here claims otherwise.**

| Competition item | Where |
|---|---|
| RTL | `src/` (14 Verilog-2005 modules plus the IHP 1024x32 SRAM macro) |
| Tests | `test/` (unit, system, firmware, co-simulation, mutation), `tools/tempo/tests/`, `formal/` |
| GDS and precheck | `v0.3-signoff` tag; [`STATUS.md`](STATUS.md) (Physical row), [`PRECHECK.md`](PRECHECK.md), CI run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696) (hardening, LVS, gate-level tests, precheck 9/9) |
| Architecture and ISA | [`spec/ARCH.md`](spec/ARCH.md), [`spec/ISA.md`](spec/ISA.md), [`spec/HOST.md`](spec/HOST.md), [`spec/PROGRAMMING.md`](spec/PROGRAMMING.md), [`info.md`](info.md) (datasheet) |
| Assembler, toolchain, examples | `tools/tempo/` (assembler, disassembler, cycle-accurate simulator, host library), `fw/examples/` (22 programs), [`../fw/README.md`](../fw/README.md) |
| Verification write-up | [`spec/VERIFICATION.md`](spec/VERIFICATION.md), [`MUTATION.md`](MUTATION.md), [`STATUS.md`](STATUS.md), and section 4 below |
| How AI tools were used | [`AI_USAGE.md`](AI_USAGE.md), and section 8 below |

## 1. TEMPO in one page

**What it is.** A 32-bit, two-thread barrel-scheduled CPU with a 32-bit free-running
`TIME` counter as the timing reference for every pin operation. It is built on
IHP SG13CMOS5L through Tiny Tapeout (6x4 tiles, about 0.9 mm²) and closes timing at
50 MHz (20 ns clock; implemented against a 17 ns target, +3.59 ns of slow-corner
setup slack when re-timed at 20 ns). Around the core are: a timed-I/O unit
(timestamped output queue, timestamped input sample, and an edge watcher that
latches the exact cycle of an edge), two bit serializers (NRZ, NRZI, Manchester,
SPI master and slave, differential pairs), a programmable per-thread CRC engine
(up to 32 bits, 8 bits per step), 4 KB of SRAM shared by code and data, host FIFOs,
and a four-wire SPI host port through which the host loads programs and reads
results. Of the chip's 24 I/O pads, 5 are the host port and 19 are free for emulation
(all 8 bidirectional pads, with per-pin output enable and open-drain mode, among them).
The hardware knows about pins, time and bits. It has no protocol logic.

**The idea: time is an operand.** Bit-banging normally fails in two ways: branches
add jitter to every edge, and a core that busy-waits for one edge can do nothing
else. PIO and the PRU both make the *program counter* the timing reference. TEMPO
makes the timebase the reference (the full argument is in the README section "The
idea", and [`prd/PRD.md`](prd/PRD.md) section 3):

```
        outt    r4, r3, 0x0400       ; drive pin 10 from r4 exactly when TIME == r3
        int     r5, r3               ; sample all 24 pins exactly when TIME == r3
        waitp   r2, r0, 19, W_FALL   ; r2 = the exact cycle of the next falling edge on pin 19
        sstart  0, r2                ; serializer 0: bit k at r2 + k * 434.03 cycles
```

Dedicated hardware honours each timestamp to the cycle, so the CPU can be slow and
simple (and so formally checkable) and can run ahead of the wire. That in turn makes
a two-way barrel thread schedule natural: the threads alternate cycles, there are no
pipeline hazards, every instruction has a fixed cost, and two protocols (or the two
directions of one) run concurrently without interfering. The ISA was frozen as v0.1
on 2026-09-15. v0.1.1 and v0.1.2 (also 2026-09-15, before the RTL froze) fixed the opcode
encoding and added the broadcast forms `OUTPB`/`OUTTB`; v0.1.3 (2026-09-25) and v0.1.4
(2026-10-15) only write down behaviour the RTL always had
([`spec/CHANGELOG.md`](spec/CHANGELOG.md)).

Start with [`spec/ARCH.md`](spec/ARCH.md) (block diagram, module contracts),
[`spec/ISA.md`](spec/ISA.md) (normative instruction set), [`spec/HOST.md`](spec/HOST.md)
(SPI host protocol, CSR map), [`spec/PROGRAMMING.md`](spec/PROGRAMMING.md) (how to write
a protocol; section 10 collects the patterns from the stretch protocols) and
[`info.md`](info.md) (the Tiny Tapeout datasheet source, with the block diagram, a
measured timing trace and the pinout).

## 2. Flexibility: new protocols without new hardware

This is the question the architecture exists to answer, so the evidence is dated.

**The RTL has not changed since the signoff.** `v0.3-signoff` is commit `42399f0`,
dated 2026-09-21. `git diff 42399f0 HEAD -- src info.yaml macro` is empty (checked
when this page was written). The GDS in `tt_submission/` and the CI run above are
therefore the design that every firmware commit below ran on. Firmware is loaded
into SRAM at run time; it cannot change the layout.

Firmware written **after** the freeze, in date order:

| Date | Commit | Added in firmware | What it shows | In the PRD? |
|---|---|---|---|---|
| 2026-09-27 | `a53a5a7` (hardened by `ef8e4d8`, `735bc91`, `4b19440`, 09-27 to 09-28) | USB 1.1 low-speed device (`usb_ls_device.s`) | 1.5 Mb/s NRZI plus differential pair on a serializer, CRC5/CRC16 on the CRC unit, software bit-destuffing, enumeration against a Python host, and a real-bus robustness round | yes, S1 |
| 2026-09-27 | `a53a5a7` | 10BASE-T transmit and receive (`eth10_tx.s`, `eth10_rx.s`) | 10 Mb/s Manchester, run-time IP/UDP checksums and CRC-32 FCS, link pulses | yes, S2 |
| 2026-09-27 | `a53a5a7` | JTAG master, SWD master (`jtag_probe.s`, `swd_probe.s`) | a second serializer streaming TMS phase-locked to TCK; bit-banged SWD with turnarounds | yes, S3 |
| 2026-09-29 | `03cf3db` | PS/2 keyboard device, 1-Wire master, CAN 2.0A node | host-inhibit detection by timed samples; microsecond-exact slots with a watcher-timed presence pulse; software CAN bit engine with resynchronisation on thread 0 and frame builder on thread 1 | yes, S3 |
| 2026-10-14 | `b63cf39` | Clock recovery for 10BASE-T receive (`eth10_rx.s`, thread 1) | a software tracking loop that trims the serializer period at run time to follow an independently clocked sender | extends S2; the PRD asked for frame receive, not for tracking another clock |
| 2026-10-15 | `7125c5f` | CS-aware SPI target (`spi_slave.s`, rewritten), the nRF24L01-style register device (`spi_regdev.s`), and a corrected, buffered `spi_master.s` | emulating one specific third-party chip (STATUS byte during the command, `R_REGISTER`/`W_REGISTER`, write-1-to-clear STATUS, a 32 x 8-byte register file); a fix for rate-dependent data corruption in the first SPI master | the register device is not in the PRD; SPI master and target are (G1) |
| 2026-10-15 | `80204d4` | I2C controller rewritten for 100/400 kHz and 1 MHz with repeated START, and a 24C02-style I2C EEPROM target (`i2c_master.s`, `i2c_target.s`) | emulating a second specific part (256 x 8, 8-byte page write, random and sequential read, ACK polling with a host-set write time) on one thread with no serializer | the target is not in the PRD; the controller is (G1) |

(`8f9c00d`, 2026-10-15, only clarifies ISA.md: `SIN` does not write the `TO` flag.)

**Stated plainly about what was anticipated.** The PRD ([`prd/PRD.md`](prd/PRD.md), first
committed 2026-09-15, six days before the freeze) names low-speed USB and 10BASE-T as
stretch goals S1 and S2, and lists JTAG/SWD, PS/2, WS2812, 1-Wire and CAN as stretch
goal S3 (section 1 of the PRD calls JTAG, SWD, PS/2 and CAN "also interesting"). So the
hardware was designed knowing that list: the differential serializer mode, Manchester
coding, the programmable CRC, open-drain pin control and the watcher exist because those
protocols were on the horizon. WS2812 was written before the freeze (2026-09-15), as were
the trigger and logic-analyser demos (2026-09-16). What the post-freeze table shows is that
none of the listed protocols needed a hardware change once the freeze came, and the last
three rows show things that were **not** on that list: tracking another device's clock in
software, two named third-party devices (an nRF24L01-style register device and a 24C02-style
EEPROM), an I2C target role, and reworks of the SPI and I2C firmware.
Where the hardware did limit us it is recorded too: the PRD goal of SPI at clk/4 is not met for
read data, because the SCK-to-MISO path costs three cycles (a two-flop input synchroniser
plus a registered output), so the master runs full duplex to clk/6 and the target to clk/8
([`STATUS.md`](STATUS.md), "SPI target and controller").

## 3. Protocol matrix

Rates are at the 50 MHz clock and are measured in simulation (ISS and RTL) unless marked.
"Thread" is which hardware thread has code; "units" are the serializers (SER0/SER1) and
CRC engine.

**What is implemented**

| Protocol and role | Rates | Threads and units | Firmware (`fw/examples/`) |
|---|---|---|---|
| UART TX and RX | 115200 baud (434.03 cycles/bit, fractional period) | TX bit-banged or SER0; RX watcher plus serializer; echo uses thread 0 for RX and thread 1 for TX | `uart_tx_bitbang.s`, `uart_tx_ser.s`, `uart_rx.s`, `uart_echo.s` |
| SPI controller | modes 0-3, either bit order; full duplex to clk/6 (8.33 MHz); exact at every even period from 6 to 100 cycles (ISS) | thread 0; serializer in master mode | `spi_master.s` |
| SPI target | modes 0-3, either bit order; ceiling SCK <= clk/8, 5 MHz recommended; CS-aware | one thread; a serializer in slave (external-clock) mode; pin 15 used internally as a park clock (leave unconnected) | `spi_slave.s` |
| SPI register device (nRF24L01-style) | measured minimum period 28 cycles (CPHA 0) and 46 (CPHA 1); documented limit 1.56 MHz and 0.96 MHz | one thread, as the SPI target | `spi_regdev.s` |
| I2C controller | 100 kHz (99.4 measured), 400 kHz (400.0), 1 MHz; repeated START, clock stretching (1 ms timeout), ACK/NACK | thread 0 only, open drain, no serializer | `i2c_master.s` |
| I2C target (24C02-style EEPROM) | 100 and 400 kHz, following whatever clock the controller gives (clean to a 30/30-cycle symmetric clock, 833 kHz); never stretches SCL; host-configurable 7-bit address | one thread, no serializer; thread 1 and both serializers stay free | `i2c_target.s` |
| USB 1.1 low-speed device | 1.5 Mb/s; EP0 only; enumeration and standard requests | one thread; SER0 transmit (NRZI, differential), SER1 raw capture, CRC5/CRC16 on the CRC unit | `usb_ls_device.s` |
| 10BASE-T transmit | 10 Mb/s Manchester (5 cycles per bit); link pulses and a UDP frame | thread 0; SER0 differential; CRC-32 FCS on the CRC unit | `eth10_tx.s` |
| 10BASE-T receive | link integrity; frames of 64-1518 bytes from a sender whose clock is offset by up to +/-200 ppm (ISS); FCS check | thread 0 link state machine, thread 1 frame receive on SER1 with clock recovery | `eth10_rx.s` |
| JTAG master | TCK period >= 5 cycles; scans up to 478 bits; device discovery | SER0 master mode (TCK/TDI/TDO) plus SER1 streaming TMS | `jtag_probe.s` |
| SWD master (ADIv5) | SWCLK period >= 24 cycles (about 2.08 MHz) | bit-banged with timed writes; the CRC unit configured as a 1-bit parity | `swd_probe.s` |
| PS/2 keyboard device | per IBM PS/2 Technical Reference timing | one thread, bit-banged, open drain | `ps2_keyboard.s` |
| 1-Wire master | standard speed; reset and presence timed by the watcher | thread 0; CRC-8/MAXIM on the CRC unit | `onewire_master.s` |
| CAN 2.0A node | 500 kbit/s default; 250 and 125 kbit/s as build-time profiles | thread 0 bit engine, thread 1 frame builder; CRC-15 on the CRC unit | `can_node.s` |
| WS2812 driver | 800 kHz pulse train | thread 0, one pin, timed writes | `ws2812.s` |
| Protocol-aware trigger / glitch scheduler | places a pulse a chosen number of cycles after a matched UART byte sequence | edge watcher plus timed output | `trigger.s` |
| Two-channel timestamped logic analyser | every edge with a 20 ns timestamp and a 24-pin snapshot, streamed over SPI | edge watcher plus SRAM rings | `la.s` (decoders in `tools/tempo/la.py`) |

**How each is checked, and the known gaps.** Every "peer model" is a Python model
written from the standard and kept independent of the firmware (section 4). Counts are
cocotb tests unless stated.

| Protocol | RTL test module (Icarus) | Simulator-free ISS tests | Gate level (`v0.3-signoff` netlist) | Gaps, stated honestly |
|---|---|---|---|---|
| UART | `test_firmware`, 4 UART tests of its 11, vs. `UartMonitor`/`UartDriver` (+/-3 % timing checks) | `test_uart_models.py` | yes, with the other `test_firmware` tests | RTL tests run at 115200 only; the 300 baud to 1 Mbaud goal in the PRD is not exercised by an RTL test (the period is a host-patchable constant) |
| SPI controller | `test_firmware` (all four modes, period 200) and `test_fw_spi` (7 tests shared with the target and register device; RTL checks periods 6, 8, 12, 24, 44, 100) | `test_spi_target_iss.py` (includes 3 planted-fault checks on `spi_master.s`) | measured with the original `spi_master.s`; the rewrite has not been run at gate level | clk/4 not reached for read data (hardware path, above) |
| SPI target, register device | `test_fw_spi` (7), vs. a master peer with set-up/hold and CS timing checks and an nRF24L01 register oracle | same file; 34 planted firmware faults all caught (21 target, 10 register device, 3 controller) | not run | not run at gate level; first Verilator run is in CI |
| I2C controller | `test_firmware` (1 test) and `test_fw_i2c` (5 tests with the target), vs. a UM10204 timing monitor | `test_i2c_master_iss.py`, `test_i2c_model.py` | measured with the first `i2c_master.s`; the 2026-10 rewrite has not been run at gate level | 1 MHz is digital timing only: rise time, 50 ns spike filter and sink current are not modelled |
| I2C target | `test_fw_i2c`, vs. a 24C02 oracle (`eeprom24.py`) and the timing monitor | `test_i2c_target_iss.py` | not run | 100 and 400 kHz only: 1 MHz (Fm+) is not supported, and the target reports it instead of failing silently |
| USB low-speed | `test_fw_usb`, 10 tests, vs. a Python USB host (`usb.py`, `ImpairedHost`) | 370-case robustness sweep (`test_usb_robustness_iss.py`) | 10/10 | host model only (no real host, hub or cable); transmit packets are NRZI-encoded, bit-stuffed and CRC'd off-chip by `usb_pktgen.py` because the responses are fixed at build time, while receive-side CRC, NRZI decode and destuffing run on chip; a K-shaped line disturbance repeated at a fixed phase before every packet can stop a control transfer completing ([`USB_BRINGUP.md`](USB_BRINGUP.md)) |
| 10BASE-T | `test_fw_eth`, 8 tests (transmit; link integrity; frame receive; clock recovery; runt and corrupt-FCS rejects) | `test_eth10_rx_iss.py`; static checks of the assembled receive image in `test_eth10_rx_static.py` | 8/8 (the 1518-byte clock-recovery frames are skipped at gate level by design) | 10 Mb/s Manchester is a 20 MHz edge rate, at the edge of what the PRD expects of the pads; Python monitor only |
| JTAG, SWD | `test_fw_jtag_swd`, 13 tests, vs. a JTAG TAP chain and an ADIv5 SW-DP model | `test_jtag_model.py`, `test_swd_model.py` | 13/13 | models only; SWD at period 24 is the smallest value measured free of late writes |
| PS/2 | `test_fw_ps2`, 3 tests, vs. a keyboard-controller model | `test_ps2_iss.py` (19 cases) | 3/3 | an inhibit in the last 18 cycles before the 11th clock fall is not told apart from an abort; a real PC needs 5 V open-drain level shifting |
| 1-Wire | `test_fw_onewire`, 10 tests, vs. DS18B20 and ROM-only device models that log any master timing violation | `test_onewire_iss.py` (133 cases) | 3 of 10 tests | standard speed only; slow in simulation; 5 firmware defects were found by these tests and fixed (`STATUS.md` item 6) |
| CAN 2.0A | `test_fw_can`, 9 tests, vs. a CAN node and bus model (stuff, form and CRC faults injected) | `test_can_iss.py` (10 cases) | 9/9 | standard frames only; no fault confinement (an unacknowledged frame is retried forever); needs an external transceiver; at an opposite-sign +/-1.1 % oscillator corner the peer model occasionally mis-samples and a retransmission recovers it |
| WS2812 | none | none | none | **assembled only: the repo has no behavioural test for it**; treat it as an unverified bonus |
| Trigger, logic analyser | `test_firmware` (trigger over 6 trials with a noise thread running; 2 logic-analyser tests) | `tools/tempo/tests/test_la.py` | yes | the analyser is two channels |

In the RTL columns the per-push CI configuration runs these same modules under Verilator
(`.github/workflows/tempo-ci.yaml`, jobs `rtl (firmware)`, `rtl (onewire)`, `rtl (spi)`,
`rtl (i2c)`); this page does not assert a CI result for any commit after the signoff tag. For the
two newest modules, [`STATUS.md`](STATUS.md) records that CI is their first Verilator run.

## 4. How it was verified

Verification is layered so that no layer is the only evidence for anything important
([`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 1 has the full table).

| Layer | What it is | Numbers (source) |
|---|---|---|
| Lint, synthesis | Verilator `-Wall` over the full hierarchy; Yosys | clean (`STATUS.md`) |
| Unit tests | each block in isolation, cocotb on Icarus | 168/168: core 23, timed I/O 46, serializer 27, FIFO 8, CRC 12, sys 19, host 33 |
| System tests | full chip through the SPI host port | 6/6 |
| Firmware vs. peer models | the real firmware binaries on the real RTL against Python models of the other end | 76 tests across 9 modules (11 + 10 + 8 + 13 + 3 + 10 + 9 + 7 + 5) |
| Peer-model self-tests | the models themselves, no simulator, including negative tests | 2095 tests: 1520 per push, 575 on demand (1997 pass; 98 are strict expected-failure rows pinning the replaced SPI master) |
| Toolchain | assembler, disassembler, simulator, host library | 1254 tests; all 22 examples assemble |
| ISS-vs-RTL co-simulation | independent cycle-accurate simulator vs. RTL on constrained-random two-thread programs, every pad edge compared | 280 seeds on the final tree, 296/296 two-thread seeds, 272 seeds with all 35,434 pad edges identical |
| Lane-parallel co-simulation (`lanes/`) | the same comparison against the gate-level netlist at scale, on CPU (numpy) or Apple GPU (one generated Metal kernel) | 1,200,000 programs: identical compared state on the generic, `v0.3-signoff` and RETRACE-extracted netlists, all matching the ISS; multi-million-seed sweeps beyond that with every mismatch classified |
| Formal (SymbiYosys) | arbiter proven unboundedly (k-induction); FIFO ordering BMC depth 20; timed-output exactness BMC depth 40; riscv-formal-style per-instruction checks against a spec model written from ISA.md, BMC depth 30 with 21/21 covers; cycle-exact instruction cost whatever the other thread runs, depth 26; the traced core proven equivalent to the production core by Yosys | 10/10 planted ISA bugs caught |
| Mutation testing | 46 faults planted one at a time across all 14 modules, every suite run on each ([`MUTATION.md`](MUTATION.md)) | **44 of 45 non-equivalent mutants killed (98 %)**; by suite: unit 93 %, formal 100 % of the 18 it covers, firmware 29 %, system 16 %, co-simulation 16 %; the campaign exposed 3 test gaps and 2 gaps in the arbiter proof, all closed; 1 accepted survivor (reset-release timing, an STA matter); 1 mutant proven equivalent by Yosys. At scale the lane co-simulation kills 33 of the 45 mutants that change the netlist |
| Firmware mutation | planted text faults in the 2026-10 firmware, each required to fail its check while the unmutated text passes | SPI: all 34 caught (`test_spi_target_iss.py`); I2C: 28 + 22, all killed (`test_i2c_target_iss.py`, `test_i2c_master_iss.py`, per `80204d4`); 10BASE-T receive: 7 killed (`b63cf39`) |
| Stuck-at faults | 4,096 stuck-at faults on random gate outputs of the `v0.3-signoff` netlist, 256 programs per fault | 76.4 % detected (in the earlier generic-netlist run the undetected faults sat mostly in the host port, whose read path no lane compares, and in the serializers) |
| Gate level | routed `v0.3-signoff` netlist (with SRAM model) | 6/6 system tests, 11/11 firmware tests (measured before the 2026-10 SPI and I2C rewrites), and the stretch suites in section 3; Yosys proves the netlist equivalent to the earlier sprint-6h signoff netlist (3,046 of 3,046 compare points) |
| Independent LVS | RETRACE, an extractor written separately from LibreLane's Magic/Netgen, on the signoff GDS | clean, and 6 faults planted in a copy of the GDS are each caught where planted; Netgen LVS also clean; Tiny Tapeout precheck 9/9 |
| Icarus/Verilator parity | per-push CI runs the firmware suites under Verilator (about 6x faster) | a `parity` job records both simulators on `test_firmware` and requires the same inputs and the same output hash at every clock edge; the harness shortcuts and the backdoor program load were each compared against the slow path ([`spec/VERIFICATION.md`](spec/VERIFICATION.md) header; the recorded comparison covers the eight modules that existed on 2026-10-02, and `test_fw_eth`'s record predates its clock-recovery firmware) |

**Coverage that exists.** We report what is measured: mutation kill rates (above), the
stuck-at figure (76.4 % of a 4,096-fault sample, not of all gates), formal cover
goals (21/21 for the ISA checks), and instruction coverage of the random programs (the
generated programs retire every mnemonic of the ISA, with both outcomes of every branch,
wait and non-blocking FIFO op; ISS-side report, `test/cosim/coverage.py`).
[`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 5 describes functional coverage
collection in cocotb; that is a plan which was never implemented, so we do not cite it.

**The independence principle.** The ISA and every module contract were written before
any RTL. Each block was implemented from its contract by a different agent than the one
that wrote the golden model, so the instruction-set simulator and the RTL are two
independent readings of the same spec that are then forced to agree. The protocol peer
models (UART, SPI, I2C, USB, 10BASE-T, JTAG, SWD, PS/2, 1-Wire, CAN) were written from the
standards (USB 2.0, IEEE 802.3 clause 14, IEEE 1149.1, ADIv5, the IBM PS/2 reference, the
DS18B20 datasheet with Maxim AN187, ISO 11898-1, UM10204), not from the firmware, and each
has negative tests of its own (bad CRC5/CRC16, stuffing violations, a corrupted FCS, parity
errors, out-of-spec presence pulses). The comparison pays off in the direction you would
want: co-simulation and then the lane-parallel sweeps recorded 26 ISS-vs-RTL differences
(`spec/VERIFICATION.md` section 8, entries 1-26: ISS modelling errors, one of them a spec
inaccuracy, and one, entry 23, a reserved configuration recorded and left as it is), **none in the frozen RTL**; the later ones were each confirmed on the RTL
with a directed reproducer ([`STATUS.md`](STATUS.md) item 2, `spec/VERIFICATION.md` sections 7 and 8). Not every
diagnosis survived: an early read of a USB symptom as an RTL interaction was investigated
cycle by cycle and withdrawn, because it was a firmware bug (`SSTOP` clears `tx_en`).

## 5. What the architecture makes possible

* **Timestamped edges.** `WAITP`/`WAITE` return the cycle of the edge even when the thread
  wakes late, and a serializer can be anchored to that timestamp. The trigger example
  places its pulse from the watcher's stamp, so placement is jitter-free with a second
  thread making noise (6 trials in `test_fw_trigger`). The UART receiver, the CAN
  resynchronisation and the 1-Wire presence classification all rely on the same stamp.
* **Timed outputs.** `OUTT` lets the CPU queue pin changes ahead of the wire. The I2C
  controller's asymmetric 400 kHz clock (70 low / 55 high cycles to meet UM10204 at the pad)
  and WS2812's 20-cycle and 40-cycle pulses are placed the same way, with no delay loops.
* **A software PLL.** The serializer period is a run-time 24.8 fixed-point register.
  `eth10_rx.s` uses it to recover the clock of an independently clocked 10BASE-T sender by
  decision-directed edge timing, trimming the period by one least-significant bit per four
  bytes, across 64-1518-byte frames at +/-200 ppm (ISS) while thread 0 independently runs
  link integrity. The hardware has no clock-recovery block; it has a writable period.
* **One CRC engine, five protocols.** The same programmable unit does the USB CRC5 and CRC16,
  the Ethernet CRC-32 FCS, the CAN CRC-15, the 1-Wire CRC-8/MAXIM and SWD's parity bit.
* **Deterministic two-thread interleave.** Instruction cost is fixed and checked cycle-exact
  (bounded model checking, depth 26) whatever the other thread executes. Used in `uart_echo.s` (RX on one thread, TX
  on the other), `can_node.s` (bit engine and frame builder), `eth10_rx.s` (link state
  machine and frame receive) and the trigger test. The SPI target and the I2C EEPROM target each
  use a single thread (the I2C target's header lists thread 1 and both serializers as free),
  so a second protocol can share the chip; we have not built and tested such a combined design
  beyond the examples just listed.
* **An I2C target that never stretches.** `i2c_target.s` answers a 24C02-style address,
  page write, random and sequential read, and ACK polling at 100 and 400 kHz on one thread
  without ever holding SCL low. It is built from the edge watcher and timed outputs alone, and
  drives SDA a fixed 25 clocks (500 ns) after SCL falls, whatever the phase.

## 6. Limitations and honest status

* **Simulation only.** No silicon, no FPGA bring-up claimed. Every protocol is demonstrated
  against a Python model written by this project, not against a real USB host, PC keyboard
  controller, CAN transceiver, DS18B20, nRF24L01 or EEPROM. The models are independent of the
  firmware but are not independent of us.
* **Electrical effects are not modelled.** Simulation sees ideal digital pins. Pad slew,
  the Tiny Tapeout mux latency (about 10-20 ns), rise times, glitch filters, 5 V levels (PS/2),
  CAN transceivers and USB/Ethernet termination are outside the model, and the PRD's risk table
  already flags 10 Mb/s Manchester as at the edge of pad capability. Pad characterisation has
  not been done.
* **Rate limits that come from the hardware.** SPI to clk/6 (controller) and clk/8 (target),
  not the clk/4 goal; JTAG TCK >= 5 cycles; SWD >= 24; I2C 1 MHz is timing only.
* **Weak spots in verification.** Alone, the firmware, system and co-simulation suites kill only
  29 %, 16 % and 16 % of the planted RTL faults, so the unit tests and the formal properties carry
  most of that evidence; the stuck-at figure is 76.4 % on a sample; the co-simulation does not yet
  exercise host activity during a run (so the blocking FIFO operations never actually block there;
  the FIFO-echo firmware test covers that); functional coverage is not implemented; the new SPI
  and I2C firmware has not been run at gate level.
* **Known protocol gaps** are listed per row in section 3 (UART at 115200 only in RTL tests,
  WS2812 untested, USB false-SYNC cases, no CAN fault confinement, standard-speed 1-Wire only).
* **Process.** The signoff, the GDS workflow and the precheck are green at `v0.3-signoff`.
  Submitting through the Tiny Tapeout portal and making the repository public (deadline
  2027-01-18) remain ([`STATUS.md`](STATUS.md) item 7, [`COMPETITION.md`](COMPETITION.md)).

## 7. Reproduce it

From a clean checkout (the README "Quick start" has the full list):

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
python -m pytest tools/tempo/tests -q                    # toolchain (1254 tests)
python -m pytest test/tempo_tb/tests -q                  # peer-model self-tests, no simulator (1520 per push)
make unit                                                # 168 unit tests on Icarus
make -C test                                             # 6 system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_firmware           # UART/SPI/I2C firmware vs. peer models (11 tests)
make -C test SIM=verilator COCOTB_TEST_MODULES=test_fw_can   # any RTL module, about 6x faster under Verilator >= 5.036
python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log      # exact pad edge log
```

Other suites follow the same pattern: `test_fw_usb`, `test_fw_eth`, `test_fw_jtag_swd`,
`test_fw_ps2`, `test_fw_onewire`, `test_fw_can`, `test_fw_spi`, `test_fw_i2c` (module names for
`COCOTB_TEST_MODULES`), and `cosim.test_cosim` for the ISS-vs-RTL comparison. The formal checks
are `(cd formal/isa && sby -f isa.sby bmc cover cost)` and `yosys -q formal/isa/equiv.ys`
(OSS CAD Suite). Long runs: the mutation campaign (`python3 test/mutation/campaign.py`) takes about
90 minutes, the peer-model sweep with the on-demand cases about 57 minutes, and hardening
(`./tt/tt_tool.py --harden --ihp`, Docker) about two hours. Run gate-level tests with `GATES=yes`
(see `test/README.md` for the extra flags the stretch suites need).

## 8. How AI tools were used

TEMPO was built with Claude models under the direction of its one human author, Dave Graham, who
is the author of all 241 commits in the git history. The commits carry `Co-Authored-By`
trailers for the models that worked on them: Claude Fable 5.1 (107 commits), Claude Opus 5
(106), Claude Opus 5.5 (24), Claude Sonnet 5 (7), Claude Sonnet 5.5 (5) and Claude Haiku 5.5
(3); a commit may name more than one. The method is spec-first: the PRD, ISA and module contracts
came first, one agent implemented each block from its contract with its own tests, and a
different agent wrote the golden model and the co-simulation harness, so the RTL author and
the golden-model author were never the same agent. The same applies to this document, which was
drafted by an AI model from the repository's own records. The full account is in [`AI_USAGE.md`](AI_USAGE.md).
