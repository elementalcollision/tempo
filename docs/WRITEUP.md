# TEMPO: write-up for the judges

TEMPO is our entry to the Jane Street Protocol Emulator ASIC Competition. This
page is the entry point: what the chip is, the evidence that it can be
reprogrammed for protocols it was not designed for, which protocols are
demonstrated and how well, how it was verified, what is weak, and how to
reproduce everything. Every number below is taken from a document or test in
this repository, and each section links to its source; counts of commits,
example programs, tests and mutants are those of `main` up to `912f050`
(2026-11-10), unless a row gives its own date. **Everything is
simulation. No part of this design has been run on silicon or on an FPGA board,
and nothing here claims otherwise; the FPGA checks in section 4 are synthesis
and place-and-route only.**

| Competition item | Where |
|---|---|
| RTL | `src/` (14 Verilog-2005 modules plus the IHP 1024x32 SRAM macro) |
| Tests | `test/` (unit, system, firmware, co-simulation, mutation), `tools/tempo/tests/`, `formal/` |
| GDS and precheck | `v0.3-signoff` tag; [`STATUS.md`](STATUS.md) (Physical row), [`PRECHECK.md`](PRECHECK.md), CI run [35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696) (hardening, LVS, gate-level tests, precheck 9/9); the run's six artifacts (the submission files with the GDS, renders, hardening logs, and the precheck, LVS and gate-level reports) as zips with `SHA256SUMS.txt` on the pre-release [`v0.3-signoff`](https://github.com/elementalcollision/tempo/releases/tag/v0.3-signoff), published 2026-10-18 (the run's own Actions artifacts expire 2026-12-20); a dry run of the same workflow on `main` at `9697a2f` (2026-10-26, run [40328753431](https://github.com/elementalcollision/tempo/actions/runs/40328753431)) passed in every job and republished the layout viewer at <https://elementalcollision.github.io/tempo/> |
| Architecture and ISA | [`spec/ARCH.md`](spec/ARCH.md), [`spec/ISA.md`](spec/ISA.md), [`spec/HOST.md`](spec/HOST.md), [`spec/PROGRAMMING.md`](spec/PROGRAMMING.md), [`info.md`](info.md) (datasheet) |
| Assembler, toolchain, examples | `tools/tempo/` (assembler, disassembler, cycle-accurate simulator, host library), `fw/examples/` (27 programs), [`../fw/README.md`](../fw/README.md) |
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
directions of one) run concurrently without interfering through the core (the proofs
and their limits are in section 4). The ISA was frozen as v0.1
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
at `912f050`, 2026-11-10). The GDS and the CI run above are therefore the design
that every firmware commit below ran on. The CI run's GDS is attached to the
pre-release `v0.3-signoff` as `v0.3-signoff_tt_submission.zip`; the build tree's
`tt_submission/` is not tracked in git. Firmware is loaded into SRAM at run time;
it cannot change the layout.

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
| 2026-10-18 | `f0ccb95` | UART with a host-selected baud rate and frame format (`uart_baud.s`) | the bit period is data: the first host word goes to `SPER` as it is, so one image serves 300 baud to 1 Mbaud and six frame formats; transmitter edges exactly on the 24.8 grid, receiver exact down to 25 clocks per bit | the range is PRD G1 (300 baud to 1 Mbaud); the fixed 115200 programs were all that existed |
| 2026-10-18 | `3750dba` | UART-to-I2C bridge (`uart_i2c_bridge.s`) | two protocols at once, one per hardware thread, a job ring and a reply ring in SRAM; the I2C timing at the pad and the UART bit grid are the same with the other side at full load | yes, as a use case: PRD section 5 names a protocol bridge (thread 0 protocol A, thread 1 protocol B, shared memory as the buffer, "e.g. UART to I2C"); this is its first implementation |
| 2026-10-18 | `dc90d87` | LIN 2.x responder with automatic bit-rate detection (`lin_node.s`) | a protocol none of the design documents mention; the bus rate is measured from the sync field and loaded into the serializers' 24.8 period as `32 x (t5 - t1)`, the wake-up pulse is two timed writes | no |
| 2026-10-19 | `0670e19` | WS2812 driver rewritten (`ws2812.s`) | every pulse edge a timed `SETPT`/`CLRPT`, widths and latch inside the printed windows of WS2812B-V5/V6, WS2812 and SK6812 (RGB) with at least 20 ns to each bound; a host word that arrives late is not sent (HALT 1) instead of sent as a mis-timed pulse; the first version (2026-09-15) had six defects, among them a waveform outside the WS2812 and V5/V6 windows and a 60 us latch that met only the 50 us parts | yes, S3 (the first version; the rewrite adds no protocol) |
| 2026-11-10 | `d667b4e` (hardened by `21ab454`) | SAE J2716 SENT transmitter, sensor side (`sent_tx.s`) | a protocol not in the PRD: calibration pulse, status nibble, 1-6 data nibbles, CRC-4 on the CRC unit and an optional pause, with the tick chosen by the host in 24.8 fixed point (2.4 to 108 us, fractional ticks included); every edge a timed write at the floor of its exact time, so no error accumulates; firmware only, the RTL unchanged | no; `RESEARCH.md` (2026-09-16, before the freeze) listed SENT and DMX512 among candidate additions from the competition post's list, not built until 2026-11-10 |
| 2026-11-10 | `cee4302` (hardened by `21ab454`) | DMX512-A transmitter (`dmx512_tx.s`) | 250 kbit/s 8N2 from a universe of 1-512 slots in SRAM; the BREAK, the MAB and every gap are the host's to set to the clock cycle, each bit cell a timed `OUTT` of exactly 200 cycles; the RTL tests showed that SRAM survives a chip reset, which the ISS does not model, so both new programs now zero their counters at start; firmware only, the RTL unchanged | no; `RESEARCH.md` (2026-09-16, before the freeze) listed SENT and DMX512 among candidate additions from the competition post's list, not built until 2026-11-10 |

(`8f9c00d`, 2026-10-15, only clarifies ISA.md: `SIN` does not write the `TO` flag.)

**Stated plainly about what was anticipated.** The PRD ([`prd/PRD.md`](prd/PRD.md), first
committed 2026-09-15, six days before the freeze) names low-speed USB and 10BASE-T as
stretch goals S1 and S2, and lists JTAG/SWD, PS/2, WS2812, 1-Wire and CAN as stretch
goal S3 (section 1 of the PRD calls JTAG, SWD, PS/2 and CAN "also interesting"). So the
hardware was designed knowing that list: the differential serializer mode, Manchester
coding, the programmable CRC, open-drain pin control and the watcher exist because those
protocols were on the horizon. WS2812 was written before the freeze (2026-09-15, and rewritten on 2026-10-19, the table's row for `0670e19`), as were
the trigger and logic-analyser demos (2026-09-16). What the post-freeze table shows is that
none of the listed protocols needed a hardware change once the freeze came, and the last
rows show things that were **not** on that list: tracking another device's clock in
software, two named third-party devices (an nRF24L01-style register device and a 24C02-style
EEPROM), an I2C target role, reworks of the SPI, I2C and WS2812 firmware, and, on 2026-10-18, a LIN
responder that measures an unknown bit rate from the bus. (The UART-to-I2C bridge of the same
date was anticipated: it is the PRD's own section-5 use case.) The last two rows are
2026-11-10, seven weeks after the freeze: a SENT transmitter and a DMX512-A transmitter, not in the PRD (the research notes of 2026-09-16 had named both as candidates from the competition post's list), and nothing in the hardware was designed for them, written as firmware only on the RTL of 2026-09-21.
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
| UART at a host-selected baud rate and frame format | 300 baud (ISS) / 9600 baud (RTL) to 1 Mbaud, 8N1, 8N2, 8E1, 8O1, 8E2, 8O2; TX edges exactly on the 24.8 grid; RX exact from 25 clocks per bit (37 with parity) and from a sender within -4.0 % .. +5.6 % (8N1, 1 Mbaud, gapless) | thread 0 receiver (watcher plus one `SIN` per frame), thread 1 transmitter (SER1 timeline); the CRC unit as a 1-bit XOR for parity | `uart_baud.s` |
| UART-to-I2C bridge | UART 115200 8N1 (host within -4.8 % .. +5.5 %), I2C 100 and 400 kHz per command, up to 60 data bytes, repeated START, clock stretching, 4 commands in flight | thread 0 UART (SER0 receives, SER1 transmits), thread 1 I2C controller, a job ring and a reply ring in SRAM; host FIFOs unused | `uart_i2c_bridge.s` |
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
| LIN 2.x responder (slave node) | any bus bit time from 2400 to 52500 clocks (20.83 kbit/s .. 952 bit/s) learned from the sync field; response bit time within 0.02 % of the master's; classic and enhanced checksums; publish and subscribe; wake up | thread 0; SER0 response, SER1 byte receiver and readback; thread 1 free | `lin_node.s` |
| WS2812 driver | 781.25 kbit/s (1,280 ns bit, highs of 360 and 640 ns), 30.72 us per LED, 24-bit GRB; the printed windows of WS2812B-V5, WS2812B-V6, WS2812 and SK6812 (RGB) met with at least 20 ns to every bound; the legacy WS2812B sheets need a second build (two `.equ` lines); 320 us latch | thread 0, DIN on pin 10, every edge a timed `SETPT`/`CLRPT`; no serializer, thread 1 unused | `ws2812.s` |
| SENT transmitter (SAE J2716, sensor side) | tick 2.4 to 108 us in 24.8 fixed point (3 to 90 us +/-20 %), 1-6 data nibbles, recommended or legacy CRC-4, fixed or constant-length pause, repeat-last or one-shot; every edge exactly on the 24.8 grid (8 ticks measured on the ISS, 3 on the RTL) | thread 0, SENT line on pin 10, every edge a timed `CLRPT`/`SETPT`; CRC-4 on the CRC unit; no serializer, thread 1 unused | `sent_tx.s` |
| DMX512-A transmitter | 250 kbit/s, 8N2, LSB first, 1-512 slots; BREAK >= 92 us (default 176), MAB >= 12 us (default 16), BREAK-to-BREAK >= 1204 us, all set by the host to the cycle; a bit cell is exactly 200 cycles (4.00 us) | thread 0, TX on pin 10, every bit cell a timed `OUTT`; universe buffer in SRAM written by the host; H2C commands SEND n, SEND 0 (continuous) and STOP; no serializer, thread 1 unused | `dmx512_tx.s` |
| Protocol-aware trigger / glitch scheduler | places a pulse a chosen number of cycles after a matched UART byte sequence | edge watcher plus timed output | `trigger.s` |
| Two-channel timestamped logic analyser | every edge with a 20 ns timestamp and a 24-pin snapshot, streamed over SPI | edge watcher plus SRAM rings | `la.s` (decoders in `tools/tempo/la.py`) |

**How each is checked, and the known gaps.** Every "peer model" is a Python model
written from the standard (for SENT and DMX512, from secondary sources, since the standards were not available) and kept independent of the firmware (section 4). Counts are
cocotb tests unless stated.

| Protocol | RTL test module (Icarus) | Simulator-free ISS tests | Gate level (`v0.3-signoff` netlist) | Gaps, stated honestly |
|---|---|---|---|---|
| UART | `test_firmware`, 4 UART tests of its 11, vs. `UartMonitor`/`UartDriver` (+/-3 % timing checks); `test_fw_uart`, 11 tests of `uart_baud.s` at 9600 baud to 1 Mbaud and six formats, vs. the same peers in their exact-timing modes (1-clock edge tolerance, no per-bit drift) | `test_uart_models.py`; `test_uart_baud_iss.py` (188 per push, 102 on demand; 35 planted faults, all caught) | `test_firmware` yes; `test_fw_uart` 11/11 | the fixed-rate programs are tested at 115200 only; `uart_baud.s` is tested on the RTL from 9600 baud and at 300 baud on the ISS only; the senders are ideal Python senders with a chosen clock error, not a real UART; the gapless floors (25 clocks per bit, 37 with parity) rise to 33 and 45 for the frame after a parity error or a dropped frame |
| UART-to-I2C bridge | `test_fw_bridge`, 10 tests, both protocols on the pads in every test, vs. a host `UartDriver`, an exact 8N1 decoder on the bridge's TX pad, a register target with UM10204 monitors that judge each command at its own rate (and a rate-aware monitor at every repeated START between the two rates), and a register-file reference | `test_bridge_iss.py` (89 per push, 121 on demand; 52 planted faults, all caught) | 10/10 | no bus clear (a target left holding SDA low by an abandoned byte is not freed); UART at 115200 only; the I2C side has the electrical limits of `i2c_master.s` |
| LIN 2.x responder | `test_fw_lin`, 7 tests, vs. a LIN master, wired-AND bus with a transceiver's delays and a reference slave written from LIN 2.2A | `test_lin_model.py` (35, against the standard's tables), `test_lin_iss.py` (169 per push, 67 on demand; 53 planted faults, all caught) | 7/7 | not in the PRD; slave node only (no master, sporadic or event-triggered frames, sleep state machine or diagnostic transport); a faster step beyond +18 % needs 100 ms of idle bus; ideal digital pins, no transceiver electrical model |
| SPI controller | `test_firmware` (all four modes, period 200) and `test_fw_spi` (7 tests shared with the target and register device; RTL checks periods 6, 8, 12, 24, 44, 100) | `test_spi_target_iss.py` (includes 3 planted-fault checks on `spi_master.s`) | `test_fw_spi` 7/7 and `test_firmware` 11/11, both with the 2026-10 `spi_master.s` | clk/4 not reached for read data (hardware path, above) |
| SPI target, register device | `test_fw_spi` (7), vs. a master peer with set-up/hold and CS timing checks and an nRF24L01 register oracle | same file; 34 planted firmware faults all caught (21 target, 10 register device, 3 controller) | 7/7 (`test_fw_spi`) | register device SCK limit 1.56 MHz (modes 0/2) and 0.96 MHz (modes 1/3); the nRF24L01 side is a Python oracle, not a real chip |
| I2C controller | `test_firmware` (1 test) and `test_fw_i2c` (5 tests with the target), vs. a UM10204 timing monitor | `test_i2c_master_iss.py`, `test_i2c_model.py` | `test_fw_i2c` 5/5 and `test_firmware` 11/11, both with the 2026-10 `i2c_master.s` | 1 MHz is digital timing only: rise time, 50 ns spike filter and sink current are not modelled |
| I2C target | `test_fw_i2c`, vs. a 24C02 oracle (`eeprom24.py`) and the timing monitor | `test_i2c_target_iss.py` | 5/5 (`test_fw_i2c`) | 100 and 400 kHz only: 1 MHz (Fm+) is not supported, and the target reports it instead of failing silently |
| USB low-speed | `test_fw_usb`, 10 tests, vs. a Python USB host (`usb.py`, `ImpairedHost`) | 370-case robustness sweep (`test_usb_robustness_iss.py`) | 10/10 | host model only (no real host, hub or cable); transmit packets are NRZI-encoded, bit-stuffed and CRC'd off-chip by `usb_pktgen.py` because the responses are fixed at build time, while receive-side CRC, NRZI decode and destuffing run on chip; a K-shaped line disturbance repeated at a fixed phase before every packet can stop a control transfer completing ([`USB_BRINGUP.md`](USB_BRINGUP.md)) |
| 10BASE-T | `test_fw_eth`, 8 tests (transmit; link integrity; frame receive; clock recovery; runt and corrupt-FCS rejects) | `test_eth10_rx_iss.py`; static checks of the assembled receive image in `test_eth10_rx_static.py` | 8/8 (the 1518-byte clock-recovery frames are skipped at gate level by design) | 10 Mb/s Manchester is a 20 MHz edge rate, at the edge of what the PRD expects of the pads; Python monitor only |
| JTAG, SWD | `test_fw_jtag_swd`, 13 tests, vs. a JTAG TAP chain and an ADIv5 SW-DP model | `test_jtag_model.py`, `test_swd_model.py` | 13/13 | models only; SWD at period 24 is the smallest value measured free of late writes |
| PS/2 | `test_fw_ps2`, 3 tests, vs. a keyboard-controller model | `test_ps2_iss.py` (19 cases) | 3/3 | an inhibit in the last 18 cycles before the 11th clock fall is not told apart from an abort; a real PC needs 5 V open-drain level shifting |
| 1-Wire | `test_fw_onewire`, 10 tests, vs. DS18B20 and ROM-only device models that log any master timing violation | `test_onewire_iss.py` (133 cases) | 3 of 10 tests | standard speed only; slow in simulation; 5 firmware defects were found by these tests and fixed (listed in the message of `03cf3db`) |
| CAN 2.0A | `test_fw_can`, 9 tests, vs. a CAN node and bus model (stuff, form and CRC faults injected) | `test_can_iss.py` (10 cases) | 9/9 | standard frames only; no fault confinement (an unacknowledged frame is retried forever); needs an external transceiver; at an opposite-sign +/-1.1 % oscillator corner the peer model occasionally mis-samples and a retransmission recovers it |
| WS2812 | `test_fw_ws2812`, 10 tests, vs. a passive datasheet receiver (`ws2812.py`, seven part profiles, written from the datasheets and not from the firmware): reference frames, word format, latch time, the feed boundary to the cycle (a word 37 cycles ahead of its pulse is sent, 36 is cut), late words, restart and abort, a neighbour thread, H2C overflow, the second build; `time_wrap` deposits the TIME register and runs on Icarus RTL only | `test_ws2812_model.py` (17: 15 per push, 2 on demand; 112 bound probes, 59 planted model faults, all caught); `test_ws2812_iss.py` (335: 247 per push, 88 on demand; 85 planted firmware faults, all caught) | 9 pass, 1 skipped by design (`time_wrap`) | simulation only, never driven to real LEDs; the datasheets are third-party copies that disagree in places, none checked against a Worldsemi master; the default build does not meet the legacy WS2812B sheets or the 0.35/0.9 table, a second build does but then fails V5/V6, and neither meets the Worldsemi Mar-2017 table; SK6812 RGBW (32 bits) is not supported; a later word in H2C less than 37 cycles before its first pulse is not sent (HALT 1; the first word has no deadline); a 5 V part's input threshold against the 3.3 V pad is a board matter, not modelled |
| SENT transmitter | `test_fw_sent`, 7 tests, vs. `sent.py`, written by an agent that did not see the firmware: the 24.8 grid at three ticks, the feed boundary through the host port at both parities of the sync fall, the first sync fall | `test_sent_model.py` (31; 20 planted model faults, all caught); `test_sent_iss.py` (195: 143 per push, 52 on demand; 48 planted firmware faults, each killed by its designated scenario) | not run | SAE J2716 is sold and was not available, so the model is built from vendor application notes and other secondary sources, and the points where they disagree are listed in it (tick range 3-90 us against 3-10 us, +/-20 % against +/-25 % clock tolerance, a CRC over the data nibbles only); transmitter only (no ECU-side receiver); the configuration read points are measured on the ISS only; the RTL module is not yet in `tempo-ci.yaml` or `tempo-slow.yaml` (the model and ISS suites run in both, by directory) |
| DMX512-A transmitter | `test_fw_dmx512`, 6 tests, vs. `dmx512.py`, written by an agent that did not see the firmware: every edge on the grid, a 512-slot packet of 1,138,200 cycles, host traffic checked slot by slot | `test_dmx512_model.py` (33; 22 planted model faults, all caught); `test_dmx512_iss.py` (181: 148 per push, 33 on demand; 51 planted firmware faults, all killed) | not run | ANSI E1.11 is sold and was not available: the model is built from secondary sources (a bit time of 3.92-4.08 us where one source prints 4.02, LSB first from the UART convention, no minimum slot count are the model's decisions); transmitter only (no receiver, no RDM); the slot read points, the configuration points and the command cut-off are measured on the ISS only; the RTL module is not yet in `tempo-ci.yaml` or `tempo-slow.yaml` (the model and ISS suites run in both, by directory) |
| Trigger, logic analyser | `test_firmware` (trigger over 6 trials with a noise thread running; 2 logic-analyser tests) | `tools/tempo/tests/test_la.py` | yes | the analyser is two channels |

In the RTL columns the per-push CI configuration runs these same modules under Verilator
(`.github/workflows/tempo-ci.yaml`, jobs `rtl (firmware)`, `rtl (onewire)`, `rtl (spi)`,
`rtl (i2c)`, `rtl (uart)`, `rtl (bridge)`, `rtl (lin)`, `rtl (ws2812)`); this page does not assert a per-push `tempo-ci` result for any
commit after the signoff tag. The UART, bridge and LIN modules were run under Verilator 5.052 on the
laptop with the CI command before they were added (11/11, 10/10, 7/7). The SPI, I2C, UART, bridge and LIN
modules, `test_firmware` and `test_fw_eth` also passed every test under Verilator 5.052 on the laptop in the
2026-10-19 equivalence re-record (section 4), as did `test_fw_ws2812` (9 pass and 1 skip).
`test_fw_sent` (7/7) and `test_fw_dmx512` (6/6) passed on Icarus 13 (Mac mini) and on Verilator 5.052
(laptop) on 2026-11-10; neither is in a workflow yet. The on-demand cases (`-m slow`) belong to the
`tempo-slow` workflow, which passed whole on a local Dagger engine (`scripts/dagger_slow.py`, 2026-10-26,
58 min 10 s, at `9697a2f`; on GitHub's runners two of its eight shards reached the 120-minute limit with no
failure and pass on the Mac mini).

## 4. How it was verified

Verification is layered so that no layer is the only evidence for anything important
([`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 1 has the full table).

| Layer | What it is | Numbers (source) |
|---|---|---|
| Lint, synthesis | Verilator `-Wall` over the full hierarchy; Yosys | clean (`STATUS.md`) |
| Unit tests | each block in isolation, cocotb on Icarus | 168/168: core 23, timed I/O 46, serializer 27, FIFO 8, CRC 12, sys 19, host 33 |
| System tests | full chip through the SPI host port | 6/6 |
| Firmware vs. peer models | the real firmware binaries on the real RTL against Python models of the other end | 127 tests across 15 modules (11 + 10 + 8 + 13 + 3 + 10 + 9 + 7 + 5 + 11 + 10 + 7 + 10 + 7 + 6) |
| Peer-model self-tests | the models themselves, no simulator, including negative tests | 3761 tests: 2721 per push, 1040 on demand (3659 pass: 3219 in the one whole-suite run on the local Dagger engine at `9697a2f`, 2026-10-26, which also had 98 strict expected-failure rows pinning the replaced SPI master and 4 cases that skip by design, plus the 440 of the SENT and DMX512 suites, which passed in their own runs on 2026-11-10) |
| Toolchain | assembler, disassembler, simulator, host library | 1324 tests; all 27 examples assemble (a CI step assembles every `fw/examples/*.s`) |
| ISS-vs-RTL co-simulation | independent cycle-accurate simulator vs. RTL on constrained-random two-thread programs, every pad edge compared | 280 seeds on the final tree, 296/296 two-thread seeds, 272 seeds with all 35,434 pad edges identical |
| Lane-parallel co-simulation (`lanes/`) | the same comparison against the gate-level netlist at scale, on CPU (numpy) or Apple GPU (one generated Metal kernel) | 1,200,000 programs: identical compared state on the generic, `v0.3-signoff` and RETRACE-extracted netlists, all matching the ISS; multi-million-seed sweeps beyond that with every mismatch classified |
| Formal (SymbiYosys) | arbiter proven unboundedly (k-induction); since 2026-10-19 also unbounded (k-induction): the FIFO (depth 4, widths 8 and 32; level, full/empty and two-token ordering; 18/18 covers) and timed-output exactness (an `OUTT`/`OUTTB` accepted before its deadline T leaves the masked pin bits unchanged through cycle T and sets them exactly from T+1, inside a fixed environment: thread 0 only, one pin write, no `TIME` restart or thread reset, inputs low; the "unchanged" clause is stated through cycle T with a ghost flag, because the literal signed-difference formula is false 2^31 cycles after T; 12/12 covers), the bounded runs (BMC depth 20 and 40) kept; riscv-formal-style per-instruction checks against a spec model written from ISA.md, BMC depth 30 with 21/21 covers; cycle-exact instruction cost whatever the other thread runs, unbounded (k-induction and ABC PDR, the BMC depth-26 run kept) with the memory port always granted and the units never stalling (a thread's first instruction, stalled units and a grant taken by the host are outside it); core-level thread isolation, unbounded for both threads: in two copies of the core the observed thread's PC, registers, flags and everything it drives to the SRAM and the units are identical whatever the other thread does, given the same SRAM and unit answers in both copies (shared SRAM contents and the shared units are outside it); the traced core proven equivalent to the production core by Yosys; the edge watcher's contract (ISA.md 4.6 with its cycle-level rules, both threads, the `INT` sampler's half of the last rule), unbounded since 2026-10-20 (k-induction in a direct and in a reference-model formulation, both written from the ISA text, and ABC PDR on the direct one and on the port-level part of the other; the only assumption is a reset in the first cycle, and the `pad` task adds that a driven `uio` pad reads the level it drives, for the c+3 stamp of a write on a `uio` pin; the serializers' sampling of `PINS`, the LATE flag of an `INT`, liveness and the queue management of timed outputs are outside it; 66/66, 69/69 and 92/92 covers) | 10/10 planted ISA bugs caught; the FIFO proof rejects 3 campaign mutants and 5 order faults, the timed-output proof 2 campaign mutants, the cost proofs 5 timing mutants and the isolation proofs 5 cross-thread leak mutants, and the watcher proofs 124 planted faults with every verdict as expected (100 required faults rejected, seven of the eight `tempo_tio` campaign entries among them) ([`../formal/README.md`](../formal/README.md), which also records the limits) |
| Mutation testing | 46 faults planted one at a time across 13 of the 14 RTL modules (all but `tempo_top`), every suite run on each ([`MUTATION.md`](MUTATION.md)) | **44 of 45 non-equivalent mutants killed (98 %)**; by suite: unit 93 %, formal 100 % of the 23 it covers, protocols 73 % (33 of 45: the twelve protocol firmware modules against their peer models, added on 2026-10-19 to the 2026-09-16 results, same RTL; the SENT and DMX512 modules came later and are not in it), firmware 29 % (`test_firmware` alone), system 16 %, co-simulation 16 %; the protocols suite kills 17 mutants that no other simulation suite kills (all four CRC mutants among them), and its 12 survivors are formal-only (2), flags no protocol program reads (2), host activity during a run (7) and the reset synchronizer (1), so the any-suite rate is unchanged; the campaign exposed 3 test gaps and 2 gaps in the arbiter proof, all closed; 1 accepted survivor (reset-release timing, an STA matter); 1 mutant proven equivalent by Yosys. At scale the lane co-simulation kills 33 of the 45 mutants that change the netlist |
| Firmware mutation | planted text faults in the firmware of 2026-10 and 2026-11, each required to fail its check while the unmutated text passes | SPI: all 34 caught (`test_spi_target_iss.py`); I2C: 28 + 22 + 11, all killed (`test_i2c_target_iss.py`, `test_i2c_master_iss.py`; the 28 and 22 per `80204d4`, the 11 are the mutants of the rate-change fixes and of the remembered rate's power-on value); 10BASE-T receive: 7 killed (`b63cf39`); UART at any baud rate: all 35 killed (`test_uart_baud_iss.py`); UART-to-I2C bridge: all 52 killed (`test_bridge_iss.py`); LIN responder: all 53 killed, none called equivalent (`test_lin_iss.py`); WS2812 driver: all 85 killed, each by its designated check, and 4 further text changes that are equivalent to the shipped file survive every check, as the test asserts (`test_ws2812_iss.py`); SENT transmitter: 48 killed (`test_sent_iss.py`); DMX512 transmitter: 51 killed (`test_dmx512_iss.py`) |
| Stuck-at faults | 4,096 stuck-at faults on random gate outputs of the `v0.3-signoff` netlist, 256 programs per fault | 76.4 % detected (in the earlier generic-netlist run the undetected faults sat mostly in the host port, whose read path no lane compares, and in the serializers) |
| Gate level | routed `v0.3-signoff` netlist (with SRAM model) | 6/6 system tests, 11/11 firmware tests (`test_firmware`, run again on 2026-10-19 with the 2026-10 SPI and I2C controller firmware), and the stretch suites in section 3. On 2026-10-19 the October modules were run at gate level on the same netlist (byte-identical to the local `tt_submission/` and so to the tag run's; Icarus 13, each test its own job except `test_fw_ws2812`, which ran as one module): `test_fw_spi` 7/7, `test_fw_i2c` 5/5, `test_fw_uart` 11/11, `test_fw_bridge` 10/10, `test_fw_lin` 7/7, `test_fw_ws2812` 9 pass and 1 skip, and `test_fw_eth` 8/8 again on its clock-recovery firmware. The host driver against the RTL (`test_rp2040_host_rtl`) is not run at gate level. Yosys proves the netlist equivalent to the earlier sprint-6h signoff netlist (3,046 of 3,046 compare points). `test_fw_sent` and `test_fw_dmx512` have not been run at gate level |
| Independent LVS | RETRACE, an extractor written separately from LibreLane's Magic/Netgen, on the signoff GDS | clean, and 6 faults planted in a copy of the GDS are each caught where planted; Netgen LVS also clean; Tiny Tapeout precheck 9/9 |
| Icarus/Verilator parity | per-push CI runs the firmware suites under Verilator (about 6x faster) | a `parity` job records both simulators on `test_firmware` and requires the same inputs and the same output hash at every clock edge; the harness shortcuts (`make SHORTCUTS=no` restores the slow path) and the backdoor program load (`make SPI_LOAD=yes` loads every image over SPI) were each compared against the slow path ([`spec/VERIFICATION.md`](spec/VERIFICATION.md) header). The recorded comparison covers fourteen modules: the eight that existed on 2026-10-02, the five October modules (`test_fw_spi`, `test_fw_i2c`, `test_fw_uart`, `test_fw_bridge`, `test_fw_lin`) and `test_fw_ws2812`, with `test_firmware` and `test_fw_eth` re-recorded on 2026-10-19 on their current firmware and `test_fw_ws2812` recorded for the first time that day; only `test_rp2040_host_rtl` is not in it. On 2026-10-19 the eight re-recorded modules passed every test in every run and gave: shortcuts on and off sampled-equivalent with byte-identical output logs, 8/8; Icarus and Verilator 5.052 sampled-equivalent, 8/8; backdoor and SPI load the same sequence of output states, 8/8, with some gaps changing length (308 of 1,145 in `test_fw_uart`, which boots once per sweep point, 7 of 8,845 in `test_firmware` and 25 of 6,941 in `test_fw_ws2812`); at gate level `test_fw_eth` (8 tests) and `test_fw_ws2812` (9 tests) byte-identical with and without the shortcuts, the exact check, with the same final output hash for `test_fw_ws2812`. `test_fw_ws2812_time_wrap` deposits the TIME register, which only the Icarus RTL can do: Verilator and the gate level skip it, so the Icarus-versus-Verilator comparison of `test_fw_ws2812` is over its other nine tests (the shortcuts comparison on Icarus includes it). `test_fw_sent` and `test_fw_dmx512` passed on both simulators on 2026-11-10 but are not in this recorded comparison |
| FPGA synthesis and place and route (no board) | `scripts/dagger_fpga.py` on a local Dagger engine, 2026-11-09 and 2026-11-10, at `293d57b` (the RTL of `912f050`): Yosys and nextpnr only, with the generic RAM of `src/tempo_mem.v` in place of the IHP macro; no board was used and no bitstream was loaded | TEMPO does **not fit** the iCE40UP5K, the part of the Tiny Tapeout FPGA workflow: nextpnr needs 10,543 logic cells of the 5,280 there. Of the ECP5 parts tried (25K, 45K, 85K), it fits the smallest, the LFE5U-25K (9,804 of 24,288 TRELLIS_COMB, 40 %), but at a 50 MHz target the default flow reaches 37.9 to 40.6 MHz on the 25K, 45K and 85K parts, and the Gowin GW2A-18 42.1 MHz. A 195-job sweep (parts, speed grades, synthesis variants, seeds) found one configuration that closes 50 MHz on every seed: ECP5 speed grade 8 with `synth_ecp5 -cmp2softlogic` (9 of 9 jobs; 25K 50.0 to 58.3 MHz, 45K 53.9 to 54.5, 85K 51.7 to 53.8). These are place-and-route estimates, and which boards carry a speed-grade-8 part is not established ([`data/dagger-fpga-2026-11-10/report.md`](data/dagger-fpga-2026-11-10/report.md)) |

**Coverage that exists.** We report what is measured: mutation kill rates (above), the
stuck-at figure (76.4 % of a 4,096-fault sample, not of all gates), formal cover
goals (21/21 for the ISA checks, 18/18 for the FIFO at each width, 12/12 for timed output, 30/30 for cost, 7/7 for each isolation job and 66/66, 69/69 and 92/92 for the watcher jobs), and instruction coverage of the random programs (the
generated programs retire every mnemonic of the ISA, with both outcomes of every branch,
wait and non-blocking FIFO op; ISS-side report, `test/cosim/coverage.py`).
[`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 5 describes functional coverage
collection in cocotb; that is a plan which was never implemented, so we do not cite it.

**The independence principle.** The ISA and every module contract were written before
any RTL. Each block was implemented from its contract by a different agent than the one
that wrote the golden model, so the instruction-set simulator and the RTL are two
independent readings of the same spec that are then forced to agree. The protocol peer
models (UART, SPI, I2C, USB, 10BASE-T, JTAG, SWD, PS/2, 1-Wire, CAN, LIN, WS2812) were written from the
standards (USB 2.0, IEEE 802.3 clause 14, IEEE 1149.1, ADIv5, the IBM PS/2 reference, the
DS18B20 datasheet with Maxim AN187, ISO 11898-1, UM10204, the LIN Specification Package 2.2A, and for WS2812 the WS2812, WS2812B and SK6812 datasheets as hosted by third parties), not from the firmware, and each
has negative tests of its own (bad CRC5/CRC16, stuffing violations, a corrupted FCS, parity
errors, out-of-spec presence pulses, pulses outside a datasheet window). The SENT and DMX512 models are the exception to
"from the standards": SAE J2716 and ANSI E1.11 are sold and were not available, so an agent that did not see the firmware
wrote them from vendor application notes and other secondary sources, and each model lists the points where those disagree.
A separate review by Claude Opus 5.5 of the first versions of the two programs found contract statements that held only
in part (for example a DMX start code read up to 40,000 cycles before its BREAK where the header said 25); `21ab454`
fixed each and pinned it from both sides on the ISS. The comparison pays off in the direction you would
want: co-simulation and then the lane-parallel sweeps recorded 26 ISS-vs-RTL differences
(`spec/VERIFICATION.md` section 8, entries 1-26: ISS modelling errors, one of them a spec
inaccuracy, and one, entry 23, a reserved configuration recorded and left as it is), **none in the frozen RTL**; the later ones were each confirmed on the RTL
with a directed reproducer (`spec/VERIFICATION.md` sections 7 and 8). Not every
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
  and WS2812's 18-cycle and 32-cycle pulses are placed the same way, with no delay loops.
* **A software PLL.** The serializer period is a run-time 24.8 fixed-point register.
  `eth10_rx.s` uses it to recover the clock of an independently clocked 10BASE-T sender by
  decision-directed edge timing, trimming the period by one least-significant bit per four
  bytes, across 64-1518-byte frames at +/-200 ppm (ISS) while thread 0 independently runs
  link integrity. The hardware has no clock-recovery block; it has a writable period.
* **One CRC engine, seven protocols.** The same programmable unit does the USB CRC5 and CRC16,
  the Ethernet CRC-32 FCS, the CAN CRC-15, the 1-Wire CRC-8/MAXIM, SWD's parity bit, the UART
  parity bit of `uart_baud.s` (as a 1-bit XOR) and the SENT CRC-4.
* **Deterministic two-thread interleave.** Instruction cost is fixed and proven cycle-exact for
  every run length (k-induction and ABC PDR; the bounded run to depth 26 is kept) whatever the other thread
  executes, with the memory port granted and the units not stalling (a thread's first instruction,
  stalled units and a grant taken by the host are outside the proof). Used in `uart_echo.s` (RX on one thread, TX
  on the other), `can_node.s` (bit engine and frame builder), `eth10_rx.s` (link state
  machine and frame receive), the trigger test and `uart_i2c_bridge.s`, which runs a UART on one
  thread and an I2C controller on the other. The SPI target and the I2C EEPROM target each
  use a single thread (the I2C target's header lists thread 1 and both serializers as free),
  so a second protocol can share the chip; the bridge is the one combined design built and
  tested.
* **A bit rate that is data.** `uart_baud.s` writes the host's period word to `SPER` as it is, so one
  image serves 300 baud to 1 Mbaud; `lin_node.s` goes further and measures the rate: the sync byte's
  five falling edges give `S = t5 - t1`, eight bit times, and `32 x S` is exactly one bit time in the
  serializers' 24.8 format, so the response leaves at the master's bit time to 0.02 % with no divider.
  LIN is in none of the design documents.
* **Two protocols, two threads, no interference.** In `uart_i2c_bridge.s` the I2C pad minima
  (UM10204 Table 11 at 100 and 400 kHz) and the UART TX bit grid (within 1 clock of the ideal) are the
  same with both UART directions at line rate and the bus busy as with the other side idle, which
  is what fixed instruction cost and alternating thread slots promise. The core's side of that is
  proven, unbounded, for both threads: in two copies of the core the observed thread's PC, registers,
  flags and everything it drives to the SRAM and the units are identical whatever the other thread
  runs. The proof is core-level: it gives both copies the same SRAM and unit answers, so shared SRAM
  contents (thread 1's stores changing what thread 0 reads) and the shared units are outside it, and
  the pad-level result above is a test of the bridge, not a proof.
* **An I2C target that never stretches.** `i2c_target.s` answers a 24C02-style address,
  page write, random and sequential read, and ACK polling at 100 and 400 kHz on one thread
  without ever holding SCL low. It is built from the edge watcher and timed outputs alone, and
  drives SDA a fixed 25 clocks (500 ns) after SCL falls, whatever the phase.
* **Pulse widths and gaps as data, to the cycle.** `sent_tx.s` takes the SENT tick from the host in 24.8
  fixed point (2.4 to 108 us, fractional ticks included) and places every edge at the floor of its exact
  time, so the error never accumulates; `dmx512_tx.s` lets the host set the BREAK, the MAB and every gap
  to the clock cycle. Both were added after the RTL froze, use only timed pin writes (and, for SENT, the
  CRC unit), and are not in the PRD.

## 6. Limitations and honest status

* **Simulation only.** No silicon, no FPGA board and no FPGA bring-up claimed. Every protocol is demonstrated
  against a Python model written by this project, not against a real USB host, PC keyboard
  controller, CAN or LIN transceiver, DS18B20, nRF24L01, WS2812 LED, EEPROM, SENT receiver or DMX512 device. The models are independent of the
  firmware but are not independent of us.
* **Electrical effects are not modelled.** Simulation sees ideal digital pins. Pad slew,
  the Tiny Tapeout mux latency (about 10-20 ns), rise times, glitch filters, 5 V levels (PS/2, and a WS2812 part's input threshold against the 3.3 V pad),
  CAN transceivers and USB/Ethernet termination are outside the model, and the PRD's risk table
  already flags 10 Mb/s Manchester as at the edge of pad capability. Pad characterisation has
  not been done.
* **Rate limits that come from the hardware.** SPI to clk/6 (controller) and clk/8 (target),
  not the clk/4 goal; JTAG TCK >= 5 cycles; SWD >= 24; I2C 1 MHz is timing only.
* **Not an FPGA design.** TEMPO does not fit the iCE40UP5K (10,543 logic cells needed, 5,280 there),
  the part of the Tiny Tapeout FPGA workflow. In place and route on an ECP5 it closes 50 MHz on every seed only at speed
  grade 8 with `synth_ecp5 -cmp2softlogic` (section 4). No board was used, so no FPGA hardware result exists.
* **Weak spots in verification.** Alone, `test_firmware`, the system tests and the co-simulation kill
  only 29 %, 16 % and 16 % of the planted RTL faults; the twelve protocol firmware modules together
  kill 73 % (33 of 45, 2026-10-19), 17 of them that no other simulation suite kills, but they leave 12
  survivors in classes firmware cannot see by construction (two that only the formal properties catch,
  flags no protocol program reads, host activity during a run, the reset-synchronizer bypass), so the
  unit tests and the formal properties still carry that evidence; the stuck-at figure is 76.4 % on a sample; the co-simulation does not yet
  exercise host activity during a run (so the blocking FIFO operations never actually block there;
  the FIFO-echo firmware test covers that); functional coverage is not implemented; at gate level
  `test_fw_onewire` runs 3 of its 10 tests, the two 10BASE-T clock-recovery tests skip their 1518-byte
  frames, `test_fw_ws2812_time_wrap` is skipped, `test_rp2040_host_rtl` is not run and neither are `test_fw_sent` and `test_fw_dmx512`.
* **Scope of the formal proofs.** Unbounded means inside the stated environment. Timed output:
  thread 0, one pin write, no `TIME` restart or thread reset (the host can do both), inputs low.
  Cost: memory port always granted, units never stalling, nothing said of a thread's first
  instruction. Isolation: core-level, with the same SRAM and unit answers given to both copies of the
  core, so shared SRAM contents and the shared units are outside it. FIFO: depth 4. The k-induction
  jobs for the FIFO, timed output, cost and isolation read the RTL through Yosys `expose` (`src/` is
  untouched, and `expose_equiv.ys` proves the exposed module equal to the plain one), but that check
  leaves out the `memory_map` step, which has its own cross-check only for the FIFO (a bounded miter,
  depth 26). The edge watcher's contract (ISA.md 4.6 with its cycle-level rules, and the `INT` sampler's half of the last one)
  is proven unbounded for both threads by `tio/watcher.sby` (2026-10-20; k-induction in a direct and a reference-model
  formulation, ABC PDR on the direct one and on the port-level part of the other). Its only assumption is that the first cycle is a reset; nothing is assumed about
  internal state. The `pad` task adds that a `uio` pad the chip drives reads the level it drives, for the c+3 stamp of
  a write on a `uio` pin. It leaves out the serializers' sampling of `PINS`, the LATE flag of an `INT`, liveness, and the push, order, full and
  LATE management of the timed-output queues (the timed-output proof above, thread 0 only); the reset values of the
  input synchroniser flops are not pinned (a `WATCH` or `WAITP` arm in the first cycle after a reset can latch a
  phantom level event if a flop left reset at 1); it covers NT = 2, TOQ_DEPTH = 2 and the RTL, not the netlist; and a watcher on
  pin 24..31, which the ISA does not define, is a separate group that pins the RTL's choice (NOTES-tio S5). See
  `formal/README.md`.
* **Known protocol gaps** are listed per row in section 3 (300 baud on the ISS only, no LIN master,
  no bus clear in the bridge, USB false-SYNC cases, no CAN fault confinement,
  standard-speed 1-Wire only, SENT and DMX512 transmit-only with models built from secondary sources).
* **Process.** The signoff, the GDS workflow and the precheck are green at `v0.3-signoff`
  (run 35644092696). A dry run of the GDS workflow on `main` at `9697a2f` (2026-10-26, run
  40328753431, 4 h 17 min) also passed in every job, the `precheck` job included, and republished
  the layout viewer; whether its GDS, LEF and netlist equal the tag run's has not been checked (its
  `tt_submission` artifact is 2,855,192 bytes smaller, unexplained; [`STATUS.md`](STATUS.md),
  "GDS dry run on `main` (2026-10-26)"). The organisers' update of 2026-11-09 (read 2026-11-10) confirms 8x4 tiles as the maximum area for the
  March 2027 shuttle and adds an FAQ: the write-up is weighed heavily and flexibility comes first. TEMPO is 6x4,
  which the template's `info.yaml` still lists and is taken as valid; the choice between 6x4 and 8x4 is open. The
  organisers' official flow (`tt-gds-action@ttihp27a`, LibreLane 3.1.0.dev4) differs from the one TEMPO has used,
  and two trial runs on a branch tried it (approved 2026-11-10, dispatched 2026-11-09 21:13 and 21:25 UTC, which is 2026-11-10 local time). The first (run 42700519007) failed in hardening at
  detailed placement: the new default synthesis strategy (`DELAY 4`) raised the synthesized cell area by 24 % (430,015
  against 345,828 um^2). The second (run 42702325196), with `SYNTH_STRATEGY` set back to `AREA 0` as in the
  signoff, routed but failed LibreLane's final check on setup in the slow corner against the 17 ns target (the real clock is 20 ns; whether that layout meets it is not known, because the slack
  figures were not downloaded). The flow
  of the signoff and the dry run (`ihp-cmos5l`) passed end to end at `v0.3-signoff` and in the dry run of 2026-10-26 (run 40328753431); `src/` and the workflows on `main` were not
  changed, and whether and how to make the official flow pass is open ([`STATUS.md`](STATUS.md),
  "Organisers' update and the official flow (2026-11-10)"). The repository is private. The plan, decided on 2026-10-26, is a final
  GDS run on `main` by about 2027-01-08, with time kept for one rerun; a final GitHub Release
  that holds that run's artifacts, the layout viewer link, the precheck log and a pointer to
  this page; the removal of the self-hosted runner from the GDS workflow; the repository made
  public about 2027-01-14; and then the submission through the Jane Street form, and through
  the Tiny Tapeout portal if that is required. The deadline is 2027-01-18; the announcement
  gives no time or timezone, so the plan works to 2027-01-17. The ordered steps are in the
  "Open items" and "Submission and repository (2026-10-26)" sections of
  [`STATUS.md`](STATUS.md), and the open questions to the organisers are in
  [`COMPETITION.md`](COMPETITION.md).

## 7. Reproduce it

From a clean checkout (the README "Quick start" has the full list):

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
python -m pytest tools/tempo/tests -q                    # toolchain (1324 tests)
python -m pytest test/tempo_tb/tests -q                  # peer-model self-tests, no simulator (2721 per push)
make unit                                                # 168 unit tests on Icarus
make -C test                                             # 6 system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_firmware           # UART/SPI/I2C firmware vs. peer models (11 tests)
make -C test SIM=verilator COCOTB_TEST_MODULES=test_fw_can   # any RTL module, about 6x faster under Verilator >= 5.036
python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log      # exact pad edge log
```

Other suites follow the same pattern: `test_fw_usb`, `test_fw_eth`, `test_fw_jtag_swd`,
`test_fw_ps2`, `test_fw_onewire`, `test_fw_can`, `test_fw_spi`, `test_fw_i2c`, `test_fw_uart`,
`test_fw_bridge`, `test_fw_lin`, `test_fw_ws2812`, `test_fw_sent`, `test_fw_dmx512` (module names for
`COCOTB_TEST_MODULES`), and `cosim.test_cosim` for the ISS-vs-RTL comparison. The formal checks
are `(cd formal/isa && sby -f isa.sby bmc cover cost)` and `yosys -q formal/isa/equiv.ys`
(OSS CAD Suite); the unbounded proofs are `(cd formal/fifo && sby -f fifo.sby prove prove32)`,
`(cd formal/tio && sby -f outt_exact.sby prove)`, `(cd formal/tio && sby -f watcher.sby prove model_prove model_pdr pdr)` and `(cd formal/isa && sby -f isa.sby cost_prove cost_pdr iso_prove iso_pdr iso1_pdr)`
(seconds each, except `cost_pdr` and the `iso*_pdr` jobs at 0.5 to 3 minutes and the watcher's `pdr` task at 10 to 22 minutes; `formal/README.md` lists the rest). Long runs: the mutation
campaign (`python3 test/mutation/campaign.py`) took about 90 minutes with its first five suites (the `protocols` suite is added to
the results with `--suites protocols --merge --no-equiv`, 10 mutants at a time on the Mac mini, a surviving mutant running
all twelve modules for 3,536 to 4,230 s), the peer-model sweep with the on-demand cases 65 to 67 minutes per quarter with four shards at once on the Mac mini (2026-10-18), and hardening
(`./tt/tt_tool.py --harden --ihp`, Docker) about two hours. The whole `tempo-slow` workflow runs on a local Dagger
engine with `scripts/dagger_slow.py` (58 min 10 s at `9697a2f`, 2026-10-26), and the FPGA checks with `scripts/dagger_fpga.py`
(the fit check took 12 min 26 s of jobs at `293d57b`). Run gate-level tests with `GATES=yes`
(see `test/README.md` for the extra flags the stretch suites need). The simulator and harness equivalence of
section 4 is re-recorded with `make REC=yes`, adding `SHORTCUTS=no` for the harness without its shortcuts or
`SPI_LOAD=yes` to load every image over SPI, and compared with `scripts/sim_equiv/compare.py`.

## 8. How AI tools were used

TEMPO was built with Claude models under the direction of its one human author, Dave Graham, who
is the author of all 279 commits in the git history (275 non-merge commits and 4 merges, up to `912f050`, 2026-11-10). The commits carry `Co-Authored-By`
trailers for the models that worked on them: Claude Fable 5.1 (107 commits), Claude Opus 5
(106), Claude Opus 5.5 (62), Claude Sonnet 5 (7), Claude Sonnet 5.5 (27) and Claude Haiku 5.5
(9); a commit may name more than one. The method is spec-first: the PRD, ISA and module contracts
came first, one agent implemented each block from its contract with its own tests, and a
different agent wrote the golden model and the co-simulation harness, so the RTL author and
the golden-model author were never the same agent. The same applies to this document, which was
drafted by an AI model from the repository's own records. The full account is in [`AI_USAGE.md`](AI_USAGE.md).
