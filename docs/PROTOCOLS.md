# TEMPO protocols: what is implemented and how each is checked

This page is the per-protocol evidence for TEMPO, a 2-thread barrel CPU with timestamped pin I/O (Tiny Tapeout, IHP 130 nm, 6x4 tiles, 50 MHz). Every protocol is firmware in `fw/examples/`. The judge-facing summary is [`WRITEUP.md`](WRITEUP.md); the running record is [`STATUS.md`](STATUS.md). External parts and board wiring are in [`info.md`](info.md).

Everything here is simulation. There is no silicon, no pad or electrical model, and no real device on any pin. Each protocol is checked against a Python "peer model" written by this project, from the standard where the standard was available. Rates are at the 50 MHz clock. Counts of tests are those of the tree since `81a5739` (2026-11-15), the last commit that changed a test or a program; the per-push and on-demand counts were collected again on 2026-12-27 and agree.

How to read the tables:

- **ISS**: the cycle-accurate instruction-set simulator, `tools/tempo/iss.py`. ISS tests need no HDL simulator.
- **RTL**: the Verilog in `src/`, simulated with cocotb under Icarus or Verilator. Test modules are in `test/system/`.
- **Gate level**: the same RTL test run against the synthesized netlist of `v0.3-signoff`.
- **Peer model**: a Python model of the other end of the wire (host, bus, device), in `test/tempo_tb/models/`.
- **Planted fault**: a deliberate defect inserted in the firmware or the model. A test suite "catches" it when at least one check fails: an assertion, or a rig's timeout. Since 2026-11-12 a crash of the test itself does not count. All planted faults listed below are caught.
- **Per push / on demand**: ISS tests that run on every push (`tempo-ci`) and tests marked slow, run only by the manual `tempo-slow` workflow.
- **PRD**: the requirements document, [`prd/PRD.md`](prd/PRD.md), first committed on 2026-09-15, before the RTL froze. **G1** is its goal for UART, SPI and I2C. **S1**, **S2** and **S3** are its stretch goals: low-speed USB; 10BASE-T; and JTAG, SWD, PS/2, WS2812, 1-Wire and CAN.
- **H2C / C2H**: the two FIFOs between the SPI host and the firmware, host to chip and chip to host.
- **`LATE`**: a status flag, set when a timed pin operation is given a time that has already passed.
- **`halt n`**: how a program ends; the host reads `n` as its exit code, and 0 means success.
- **`SPER`**: a serializer's bit period register, in clock cycles with 8 fractional bits (24.8 fixed point).

## 1. Firmware written after the RTL froze

The RTL froze at `v0.3-signoff` = commit `42399f0` (2026-09-21). `git diff v0.3-signoff HEAD -- src info.yaml` is empty, and in `macro/` only the README has changed. Every row below ran on that RTL. Firmware is loaded into SRAM at run time and cannot change the layout.

| Date | Commit | Added | What it shows | In the PRD? |
|---|---|---|---|---|
| 2026-09-27 | `a53a5a7` (hardened `ef8e4d8`, `735bc91`, `4b19440`) | USB 1.1 low-speed device | 1.5 Mb/s NRZI on a differential serializer pair, CRC5/CRC16 on the CRC unit, software destuffing, enumeration against a Python host | Yes, S1 |
| 2026-09-27 | `a53a5a7` | 10BASE-T transmit and receive | 10 Mb/s Manchester, run-time IP/UDP checksums and CRC-32 FCS, link pulses | Yes, S2 |
| 2026-09-27 | `a53a5a7` | JTAG master, SWD master | A second serializer streams TMS phase-locked to TCK; bit-banged SWD with turnarounds | Yes, S3 |
| 2026-09-29 | `03cf3db` | PS/2 keyboard, 1-Wire master, CAN 2.0A node | Host-inhibit detection by timed samples; watcher-timed presence pulse; software CAN bit engine with resynchronisation | Yes, S3 |
| 2026-10-14 | `b63cf39` | Clock recovery in 10BASE-T receive | A software loop trims the serializer period at run time to follow an independently clocked sender | Extends S2; the PRD asked for frame receive only |
| 2026-10-15 | `7125c5f` | CS-aware SPI target, nRF24L01-style register device, rewritten SPI master | Emulates one named third-party chip; fixes rate-dependent data corruption in the first SPI master | Master and target yes (G1); register device no |
| 2026-10-15 | `80204d4` | I2C controller rewrite (100/400/1000 kHz), 24C02-style I2C EEPROM target | Emulates a second named part on one thread with no serializer | Controller yes (G1); target no |
| 2026-10-18 | `f0ccb95` | UART with host-selected baud rate and frame format | The bit period is data: the first host word goes to `SPER` as given, so one image serves 300 baud to 1 Mbaud and six frame formats | Range yes (G1); only fixed 115200 programs existed |
| 2026-10-18 | `3750dba` | UART-to-I2C bridge | Two protocols at once, one per thread, job and reply rings in SRAM | Yes, as a use case (PRD section 5 names a UART-to-I2C bridge) |
| 2026-10-18 | `dc90d87` | LIN 2.x responder | Measures an unknown bus rate from the sync field and loads it into the serializer period; wake-up is two timed writes | No |
| 2026-10-19 | `0670e19` | WS2812 driver rewrite | Every edge a timed write inside the printed datasheet windows; a late host word halts instead of sending a mis-timed pulse. The first version (2026-09-15) had six defects | First version yes (S3); rewrite adds no protocol |
| 2026-11-10 | `d667b4e` (hardened `21ab454`) | SENT transmitter (SAE J2716, sensor side) | Tick chosen by the host in 24.8 fixed point (2.4 to 108 us); every edge a timed write at the floor of its exact time | No. `RESEARCH.md` (2026-09-16) listed SENT as a candidate |
| 2026-11-10 | `cee4302` (hardened `21ab454`) | DMX512-A transmitter | 250 kbit/s 8N2, 1 to 512 slots in SRAM; BREAK, MAB and gaps set by the host to the cycle; each bit cell one timed `OUTT` of 200 cycles | No. Same note |
| 2026-11-12 | `dbd4adb` | USB endpoint 1: NAK to an IN token once configured | The endpoint the configuration descriptor declares is now answered; 2 words of SRAM state area to spare | No |
| 2026-11-12 | `da2b808` | SENT receiver (SAE J2716, ECU side) | The other half of the transmitter: a tick learnt from each calibration pulse, intervals from the edge watcher, CRC on the CRC unit; 215 words | No |

`8f9c00d` (2026-10-15) only clarifies `docs/spec/ISA.md`. Both new programs of 2026-11-10 zero their counters at start, because the RTL tests showed SRAM survives a chip reset, which the ISS does not model.

**What was anticipated.** The PRD ([`prd/PRD.md`](prd/PRD.md), first committed 2026-09-15) names low-speed USB and 10BASE-T as stretch goals S1 and S2, and JTAG, SWD, PS/2, WS2812, 1-Wire and CAN as S3. The hardware was designed knowing that list: the differential serializer mode, Manchester coding, the programmable CRC, open-drain pin control and the watcher exist because those protocols were expected. WS2812, the trigger and the logic analyser existed before the freeze. None of the listed protocols needed a hardware change after it. Not on the list: software tracking of another device's clock, the two named third-party devices, the I2C target role, the LIN responder, SENT and DMX512. The UART-to-I2C bridge was anticipated as a use case. Where the hardware did limit the work, it is recorded below: SPI at clk/4 (PRD goal) is not reached for read data, because the SCK-to-MISO path costs three cycles.

## 2. What is implemented

"Thread" is which hardware thread has code. "SER0/SER1" are the two serializers; "CRC" is the CRC unit. Rate ceilings cite the firmware header. Detail that did not fit a cell is in section 4.

| Protocol and role | Rates | Threads and units | Firmware |
|---|---|---|---|
| UART TX and RX, fixed rate | 115200 baud (434.03 cycles per bit) | Bit-banged or SER0 TX; watcher plus SER0 RX; echo: thread 0 RX, thread 1 TX | [`uart_tx_bitbang.s`](../fw/examples/uart_tx_bitbang.s), [`uart_tx_ser.s`](../fw/examples/uart_tx_ser.s), [`uart_rx.s`](../fw/examples/uart_rx.s), [`uart_echo.s`](../fw/examples/uart_echo.s) |
| UART, host-selected baud and format | 300 baud to 1 Mbaud; 8N1, 8N2, 8E1, 8O1, 8E2, 8O2; RX floor 25 clocks per bit (37 with parity) | Thread 0 RX (watcher, one `SIN` per frame); thread 1 TX (SER1); CRC as 1-bit parity | [`uart_baud.s`](../fw/examples/uart_baud.s) |
| UART-to-I2C bridge | UART 115200 8N1; I2C 100 or 400 kHz per command; up to 60 data bytes; 4 commands in flight | Thread 0 UART, thread 1 I2C; rings in SRAM; host FIFOs unused | [`uart_i2c_bridge.s`](../fw/examples/uart_i2c_bridge.s) |
| SPI controller | Modes 0-3, either bit order; clk/6 (8.33 MHz) full duplex | Thread 0; SER0 master mode | [`spi_master.s`](../fw/examples/spi_master.s) |
| SPI target | Modes 0-3, either bit order; SCK at most clk/8; CS-aware | One thread; SER in slave mode; pin 15 internal park clock | [`spi_slave.s`](../fw/examples/spi_slave.s) |
| SPI register device (nRF24L01-style) | Minimum period 28 cycles (CPHA 0), 46 (CPHA 1) | One thread, on the SPI target | [`spi_regdev.s`](../fw/examples/spi_regdev.s) |
| I2C controller | 100 kHz, 400 kHz, 1 MHz; repeated START; clock stretching | Thread 0; open drain; no serializer | [`i2c_master.s`](../fw/examples/i2c_master.s) |
| I2C target (24C02-style EEPROM) | 100 and 400 kHz; follows the controller's clock; never stretches | One thread; no serializer; thread 1 and both SERs free | [`i2c_target.s`](../fw/examples/i2c_target.s) |
| USB 1.1 low-speed device | 1.5 Mb/s; endpoint 0, plus a NAK for the declared endpoint 1 once configured; enumeration and standard requests | One thread; SER0 TX (NRZI, differential), SER1 raw capture; CRC5/CRC16 on the CRC | [`usb_ls_device.s`](../fw/examples/usb_ls_device.s) |
| 10BASE-T transmit | 10 Mb/s Manchester (5 cycles per bit); link pulses; UDP frame | Thread 0; SER0 differential; CRC-32 FCS on the CRC | [`eth10_tx.s`](../fw/examples/eth10_tx.s) |
| 10BASE-T receive | Link integrity; 64 to 1518 byte frames; sender clock within +/-200 ppm (1518-byte frames on the RTL at +200 and -200 ppm; the sweep on the ISS); FCS check | Thread 0 link state machine; thread 1 frame receive on SER1 with clock recovery | [`eth10_rx.s`](../fw/examples/eth10_rx.s) |
| JTAG master | TCK period at least 5 cycles; scans up to 478 bits; device discovery | SER0 master mode (TCK/TDI/TDO); SER1 streams TMS | [`jtag_probe.s`](../fw/examples/jtag_probe.s) |
| SWD master (ADIv5) | SWCLK period at least 24 cycles (2.08 MHz) | Bit-banged timed writes; CRC as 1-bit parity | [`swd_probe.s`](../fw/examples/swd_probe.s) |
| PS/2 keyboard device | IBM PS/2 Technical Reference timing | One thread; bit-banged; open drain | [`ps2_keyboard.s`](../fw/examples/ps2_keyboard.s) |
| 1-Wire master | Standard speed; reset and presence timed by the watcher | Thread 0; CRC-8/MAXIM on the CRC | [`onewire_master.s`](../fw/examples/onewire_master.s) |
| CAN 2.0A node | 500 kbit/s; 250 and 125 kbit/s as build profiles | Thread 0 bit engine, thread 1 frame builder; CRC-15 on the CRC | [`can_node.s`](../fw/examples/can_node.s) |
| LIN 2.x responder | Bit time 2400 to 52500 clocks (20.83 kbit/s to 952 bit/s), learned from the sync field | Thread 0; SER0 response, SER1 receive; thread 1 free | [`lin_node.s`](../fw/examples/lin_node.s) |
| WS2812 / SK6812 (RGB) driver | 781.25 kbit/s, 24-bit GRB, 30.72 us per LED; 320 us latch | Thread 0; every edge a timed `SETPT`/`CLRPT`; thread 1 unused | [`ws2812.s`](../fw/examples/ws2812.s) |
| SENT transmitter (SAE J2716) | Tick 2.4 to 108 us in 24.8 fixed point; 1 to 6 data nibbles | Thread 0; timed `CLRPT`/`SETPT`; CRC-4 on the CRC | [`sent_tx.s`](../fw/examples/sent_tx.s) |
| SENT receiver (SAE J2716, ECU side) | Tick learnt from each 56-tick calibration pulse, accepted 120 to 5,400 cycles (2.4 to 108 us); nominal tick set by the host (standard 3 us = 150 cycles); at most 102 cycles of handling per edge, against 1,440 cycles between edges at the fastest accepted tick | Thread 0 only, pin 19 (`ui_in[3]`); edge watcher; CRC-4 on the CRC; records to the host FIFO | [`sent_rx.s`](../fw/examples/sent_rx.s) |
| DMX512-A transmitter | 250 kbit/s 8N2; 1 to 512 slots; bit cell exactly 200 cycles | Thread 0; one timed `OUTT` per bit; universe in SRAM | [`dmx512_tx.s`](../fw/examples/dmx512_tx.s) |
| Protocol-aware trigger | Pulse a chosen number of cycles after a matched UART byte sequence | Edge watcher plus timed output | [`trigger.s`](../fw/examples/trigger.s) |
| Two-channel logic analyser | Every edge with a 20 ns timestamp and a 24-pin snapshot, streamed over SPI | Edge watcher plus SRAM rings | [`la.s`](../fw/examples/la.s); decoders in `tools/tempo/la.py` |

Where the ceilings come from (header of each file):

- SPI controller clk/6: the target's clock-to-out plus the 2-cycle input synchronizer (`spi_master.s:8-9`). SPI target clk/8: MISO changes 3 cycles after the SCK edge (`spi_slave.s:22-23`).
- JTAG period 5: the 2-cycle input synchronizer on TDO (`jtag_probe.s:16-27`).
- SWD period 24: a software timing-budget limit, the per-bit queuing loop, not a hardware limit (`swd_probe.s:11-14`). At period 22 writes set LATE; at 18 reads return wrong data.
- CAN 500 kbit/s is the floor checked at boot (`can_node.s:88-96`).
- SENT: the tick is clamped at 120 cycles (2.4 us); the code keeps the grid down to 12 cycles per tick but that is not a stated contract (`sent_tx.s:34`, `:73-75`).
- SENT receiver: the tick range follows from the 56-tick calibration pulse accepted within +/-20 % of the host-set nominal; the shortest interval is 12 ticks (`sent_rx.s` header).
- The 10BASE-T rate is 2.5 times the serializer's 2.0-cycle minimum period; the mid-bit split is 2 plus 3 cycles (`eth10_tx.s:44-52`).

## 3. How each is checked

"RTL" modules run under Verilator in `tempo-ci` unless the CI column says otherwise. Totals on 2026-11-12: 134 firmware RTL tests in 16 modules; 2,944 ISS and model tests per push (47 of them the sigrok tests, which skip in CI), 1,040 on demand. Planted-fault counts are the lengths of the mutant lists in the test files.

| Protocol | RTL tests (peer) | ISS tests | Gate level | CI |
|---|---|---|---|---|
| UART | `test_firmware` (4 of its 11 tests; UART monitor/driver, +/-3 %); `test_fw_uart` (11; exact-timing peers) | `test_uart_models.py`; `test_uart_baud_iss.py` 188 per push, 102 on demand; 35 planted faults | `test_firmware` and `test_fw_uart` 11/11 | `rtl (firmware)`, `rtl (uart)` |
| UART-to-I2C bridge | `test_fw_bridge` (10; UART driver, 8N1 decoder, register target with UM10204 monitors per rate, register-file reference) | `test_bridge_iss.py` 89 per push, 121 on demand; 52 planted faults | 10/10 | `rtl (bridge)` |
| LIN 2.x responder | `test_fw_lin` (7; LIN master, wired-AND bus with transceiver delays, reference slave from LIN 2.2A) | `test_lin_model.py` 35; `test_lin_iss.py` 170 per push, 67 on demand; 53 planted faults | 7/7 | `rtl (lin)` |
| SPI controller | `test_firmware` (four modes, period 200); `test_fw_spi` (7, shared; periods 6, 8, 12, 24, 44, 100) | In `test_spi_target_iss.py`: 3 planted faults on the master | `test_fw_spi` 7/7, `test_firmware` 11/11 | `rtl (spi)`, `rtl (firmware)` |
| SPI target and register device | `test_fw_spi` (7; master peer with set-up, hold and CS checks; nRF24L01 register oracle) | `test_spi_target_iss.py` 227 per push, 287 on demand; 34 planted faults (21 target, 10 register device, 3 controller) | 7/7 | `rtl (spi)` |
| I2C controller | `test_firmware` (1); `test_fw_i2c` (5; UM10204 timing monitor) | `test_i2c_master_iss.py` 141 per push, 58 on demand; `test_i2c_model.py`; 22 planted faults (+11 for the rate-change fix) | `test_fw_i2c` 5/5, `test_firmware` 11/11 | `rtl (i2c)` |
| I2C target | `test_fw_i2c` (24C02 oracle `eeprom24.py`, timing monitor) | `test_i2c_target_iss.py` 59 per push, 58 on demand; 28 planted faults | 5/5 | `rtl (i2c)` |
| USB low-speed | `test_fw_usb` (11; Python host `usb.py`, `ImpairedHost`; `test_fw_usb_ep1_nak` is new on 2026-11-12) | `test_usb_robustness_iss.py` 385 per push; 4 planted faults (endpoint 1) | 11/11 on the program as it is: `test_fw_usb_ep1_nak` on 2026-11-15, the other 10 on 2026-12-27 (they first passed on the program before `dbd4adb`) | `rtl (firmware)` |
| 10BASE-T | `test_fw_eth` (8: transmit, link integrity, frame receive, clock recovery, runt and bad-FCS rejects) | `test_eth10_rx_iss.py` 50 per push, 84 on demand; `test_eth10_rx_static.py` 31; 7 planted faults | 8/8; the 1518-byte frames are skipped at gate level by design | `rtl (firmware)` |
| JTAG, SWD | `test_fw_jtag_swd` (15; JTAG TAP chain, ADIv5 SW-DP model) | `test_jtag_model.py` 10, `test_swd_model.py` 13 | 15/15 on the programs as they are: the 8 SWD tests in the first run of 13 (`swd_probe.s` is unchanged since); the 478-bit scan limit and `test_fw_jtag_scan_after_longer_scan_ends_in_idle` on 2026-11-15; the other 5 JTAG tests on 2026-12-27 (they first passed on the program before `f7a76c0`) | `rtl (firmware)` |
| PS/2 | `test_fw_ps2` (3; keyboard-controller model) | `test_ps2_iss.py` 33 per push; `test_ps2_model.py` 16; 6 planted faults (the sample point) | 3/3 | `rtl (firmware)` |
| 1-Wire | `test_fw_onewire` (10; DS18B20 and ROM-only models that log any master timing violation) | `test_onewire_iss.py` 48 per push, 85 on demand | 3 of 10 tests | `rtl (onewire)` |
| CAN 2.0A | `test_fw_can` (9; CAN node and bus model with stuff, form and CRC faults injected) | `test_can_iss.py` 10 per push | 9/9 | `rtl (firmware)` |
| WS2812 | `test_fw_ws2812` (10; datasheet receiver `ws2812.py`, seven part profiles, written from datasheets, not from the firmware) | `test_ws2812_model.py` 15 per push, 2 on demand; 59 planted model faults. `test_ws2812_iss.py` 247 per push, 88 on demand; 85 planted firmware faults | 9 pass, 1 skipped by design (`time_wrap`) | `rtl (ws2812)` |
| SENT transmitter | `test_fw_sent` (7; `sent.py`, written by an agent that did not see the firmware) | `test_sent_model.py` 31; 20 planted model faults. `test_sent_iss.py` 143 per push, 52 on demand; 48 planted firmware faults, each killed by its designated scenario | Not run | `rtl (sent-dmx512)`, first green run 42942154294 (2026-11-11): 7/7 |
| SENT receiver | `test_fw_sent_rx` (4; the same model, `sent.py`, drives the line; Icarus and Verilator) | `test_sent_rx_iss.py` 117 per push, 47 planted faults, each killed by a scenario's problem list, and a loop test with `sent_tx.s` on thread 0 feeding `sent_rx.s` on thread 1 (ISS only); `test_sent_stream.py` 9 (the model's stream helpers) | 4/4 on 2026-11-15 | `rtl (sent-dmx512)` (it now also runs `test_fw_sent_rx`) |
| DMX512-A transmitter | `test_fw_dmx512` (6; `dmx512.py`, written by an agent that did not see the firmware) | `test_dmx512_model.py` 33; 22 planted model faults. `test_dmx512_iss.py` 148 per push, 33 on demand; 51 planted firmware faults | Not run | `rtl (sent-dmx512)`, same run: 6/6 |
| Trigger, logic analyser | `test_firmware` (trigger over 6 trials with a noise thread; 2 logic-analyser tests) | `tools/tempo/tests/test_la.py` | Yes | `rtl (firmware)` |

Planted faults in this table: 483 in firmware (UART 35, bridge 52, LIN 53, SPI 34, I2C controller 22 and 11, I2C target 28, USB 4, 10BASE-T 7, PS/2 6, WS2812 85, SENT transmitter 48, SENT receiver 47, DMX512 51) and 101 in the models (WS2812 59, SENT 20, DMX512 22). The 3 in the SPI controller row are among the 34 of the row below it.

**Known gaps, per protocol.** Section 4 has the longer notes.

- **UART.** Fixed-rate programs tested at 115200 only. `uart_baud.s` is tested on RTL from 9600 baud; 300 baud is ISS only. Senders are ideal Python senders with a set clock error. Floors rise to 33 and 45 clocks after a parity error or dropped frame.
- **UART-to-I2C bridge.** No bus clear: a target left holding SDA low is not freed. UART at 115200 only. I2C side has the limits of `i2c_master.s`.
- **LIN 2.x responder.** Not in the PRD. Slave only: no master, sporadic or event-triggered frames, sleep state machine or diagnostic transport. A faster rate step beyond +18 % needs 100 ms of idle bus. Ideal digital pins.
- **SPI controller.** clk/4 not reached for read data (hardware path)
- **SPI target and register device.** Register device SCK limit 1.56 MHz (modes 0/2), 0.96 MHz (modes 1/3). The nRF24L01 side is a Python oracle, not a chip. 98 slow rows in this file run the replaced first SPI master and are expected to fail (see notes)
- **I2C controller.** 1 MHz is digital timing only: rise time, the 50 ns spike filter and sink current are not modelled.
- **I2C target.** 100 and 400 kHz only. 1 MHz (Fm+) is not supported; the target reports that instead of failing silently.
- **USB low-speed.** Endpoint 0 carries all transfers; endpoint 1 only NAKs (see notes). Transmit packets are NRZI-encoded, bit-stuffed and CRC'd off-chip by `usb_pktgen.py`; receive CRC, NRZI decode and destuffing run on chip. Host model only: no real host, hub or cable. A K-shaped disturbance repeated at a fixed phase before every packet can stop a control transfer completing.
- **10BASE-T.** A 20 MHz edge rate, at the edge of what the PRD expects of the pads. Python monitor only. The five default link-timer words are checked statically against the standard's windows (see notes); the timers themselves are not run against a timing-exact link partner.
- **JTAG, SWD.** Models only. SWD at period 24 is the smallest value measured free of late writes. A firmware defect fixed on 2026-11-12 (see notes) had passed every test until a third-party decoder was asked.
- **PS/2.** The host model has a strict mode that drives each bit only inside the 5 to 25 us window; six planted faults on the sample point (early and late) are caught. A late sample of the stop bit alone is not detected. An inhibit in the last 18 cycles before the 11th clock fall is not told apart from an abort. A real PC needs 5 V open-drain level shifting.
- **1-Wire.** Standard speed only. Slow in simulation. Five firmware defects were found by these tests and fixed (listed in the message of `03cf3db`)
- **CAN 2.0A.** Standard frames only. No fault confinement: an unacknowledged frame is retried forever. Needs an external transceiver. At an opposite-sign +/-1.1 % oscillator corner the peer model occasionally mis-samples and a retransmission recovers it.
- **WS2812.** Never driven to real LEDs. The datasheets are third-party copies that disagree; none checked against a Worldsemi master. Default build misses the legacy WS2812B sheets; a second build meets them but fails V5/V6. SK6812 RGBW is not supported. A later H2C word under 37 cycles before its pulse is not sent (HALT 1). 5 V input threshold not modelled.
- **SENT transmitter.** SAE J2716 was not available; the model is built from vendor notes and secondary sources, with the disagreements listed in it. Configuration read points are measured on the ISS only.
- **SENT receiver.** Same sources as the transmitter, so the receiver and the model share their reading of the standard. Not implemented: the 1/64 check between successive calibration pulses, low-time checks, deglitching, the slow serial channel; the nominal tick and the pause setting are host configuration, not learnt. A fall closer than one handler run to the last is lost.
- **DMX512-A transmitter.** ANSI E1.11 was not available; secondary sources only. Transmitter only: no receiver, no RDM. Slot read points, configuration points and the command cut-off are measured on the ISS only.
- **Trigger, logic analyser.** The analyser has two channels.

`test_fw_sent`, `test_fw_sent_rx` and `test_fw_dmx512` are also in the `tempo-slow` Icarus matrix. The `tempo-slow` workflow is started by hand. Its Icarus matrix runs 19 modules: `test_system`, `test_firmware`, the 15 `test_fw_*` modules, `test_rp2040_host_rtl` and `test_errata_v015`. The ISS counts above come from `pytest test/tempo_tb/tests --collect-only` with and without `-m slow`.

## 3a. Third-party decoder check

On 2026-11-12 decoders written by others (sigrok-cli 0.7.2, libsigrokdecode 0.5.3) judged the pad traces of the examples on the ISS: 41 checks, all pass, 47 pytest tests (the 41 checks and 6 planted faults, each of which makes a check fail). They run locally and skip with a stated reason when `sigrok-cli` is absent, so they are not in CI. The method, the table of decoders and the limits are in [`SIGROK.md`](SIGROK.md). In short:

| Protocol | Decoder result on 2026-11-12 |
|---|---|
| UART (4 examples, 8 rate and format cases) | bytes and parity agree |
| I2C controller and target, UART-to-I2C bridge | start, address, data and ACK agree; the bridge trace is read by the UART and I2C decoders at once |
| SPI controller and both targets | MOSI and MISO per frame agree |
| CAN, LIN, DMX512, 1-Wire, SWD, USB low speed (49 packets) | agree; the decoders do not check the CAN or 1-Wire CRCs, which a script checks for CAN |
| JTAG | agrees after the fix; it found the defect described in the JTAG note |
| PS/2 (device to host), WS2812 | agree within the limits below |
| SENT, 10BASE-T | no decoder exists; not covered |
| Trigger, logic analyser, PS/2 host to device | not protocols a decoder reads, or not covered |

Four limitations of the decoders were found, each reproduced on an ideal stream built without TEMPO, so they are not firmware faults: (1) the DMX512 decoder mis-frames back-to-back slots, which is the legal zero mark time between slots; (2) the 1-Wire decoder warns of recovery when the slot after the reset follows the 480 us release by under 1 us; (3) the PS/2 decoder loses a start bit after each frame; (4) the WS281x decoder reads a '1' only above 50 % duty, and the default build sends exactly 50 %. The traces come from the simulator, not from silicon, and the decoders check framing and content, not electrical levels.

## 4. Notes per protocol

**UART (`uart_baud.s`).** TX edges fall exactly on the 24.8 fixed-point grid. RX is exact from 25 clocks per bit and from a sender within -4.0 % to +5.6 % (8N1, 1 Mbaud, gapless). The bridge's UART side tolerates a host within -4.8 % to +5.5 %. Below the receive floor the program halts with code 1 (`uart_baud.s:9`, `:22`, `:43-44`).

**SPI.** The target ceiling is 6.25 MHz (clk/8) if the master needs at most 1 cycle of MISO set-up, 5 MHz (clk/10) for 2 cycles. The controller is exact at every even period from 6 to 100 (ISS). The 98 slow rows marked `xfail(strict=True)` in `test_spi_target_iss.py` run the replaced first `spi_master.s` on the same transfers: it is exact above a period cliff and wrong at or below it, and it fails whenever C2H is not drained. A row that starts passing fails the run. They are in the on-demand count.

**I2C.** Measured rates: 99.4 kHz and 400.0 kHz. The target is clean down to a 30/30-cycle symmetric clock (833 kHz). Clock stretching times out at 1 ms.

**USB.** The configuration descriptor declares an interrupt-IN endpoint 0x81. Until 2026-11-12 the firmware never answered it. Now, once `SET_CONFIGURATION(1)` has been accepted, an IN token to endpoint 1 of the device's address gets a NAK (`usb_ls_device.s` header; `test_fw_usb_ep1_nak`). The turnaround is 4.080 bit times on the RTL and the ISS; the model accepts 2.0 to 6.5. The device stays silent before configuration, after a bus reset, for OUT or SETUP to endpoint 1, for endpoint 2 and for another address. The image is 958 words; the state area starts at word 960, so 2 words are free, and a test guards that margin. Transmit responses are fixed at build time, which is why `usb_pktgen.py` builds them off-chip. An on-chip encoder was costed on 2026-11-12 and does not fit. Of the 958 words, 126 are the packet tables. A builder that made the packet records in SRAM would still need those 126 words for the records, plus about 12 words for the raw descriptors: 958 + 12 = 970 words before any builder code, against the 960-word ceiling. No builder was written. Transmit NRZI, stuffing and CRC16 therefore stay off-chip; receive NRZI decode, destuffing, CRC5 and CRC16 checks and the handshakes are on-chip. See [`USB_BRINGUP.md`](USB_BRINGUP.md) for the robustness round.

**JTAG.** On 2026-11-12 the third-party JTAG decoder (section 3a) showed a defect in `jtag_probe.s`. A scan of n bits uses TMS words 0 to W with W = (n+65)/32, because the TMS serializer runs 16 bits ahead; `scan_common` cleared only words 0 to W-1. After DISCOVER, a `SCAN_DR` of 31 or 32, 63 to 65, or 127 to 129 bits returned status 0 and correct data but left the TAPs in Capture-IR, not Run-Test/Idle. No test of the project checked the TAP state after such a scan; the project's own TAP model agrees with the decoder once asked. The fix (`f7a76c0`) is one instruction: the loop bound now includes word W. The new test failed on the RTL before the fix (TAP states CapIR) and passes after it (15 of 15 on Icarus).

**10BASE-T.** The receive tests use an independently clocked Python sender; the 1518-byte clock-recovery frames run at RTL only. The transmitter's bit rate is the chip clock divided by 5, so its accuracy is the board clock's: 10BASE-T allows 100 ppm, and the competition FAQ reports one demo board measured at +92 ppm and advises a dedicated oscillator for this case ([`info.md`](info.md), "Clock, power and reset"). `test_eth10_rx_static.py` checks that the five shipped default timer words lie inside the windows of IEEE 802.3 clause 14 as quoted by the UNH-IOL "MAU Test Suite v5.2" (read 2026-11-12; the standard itself was not read): link loss 50 to 150 ms, link test minimum 2 to 7 ms, link test maximum 25 to 150 ms, link count maximum 2 to 10, link pulse spacing 16 +/- 8 ms.

**PS/2.** The device samples host data `P_SAMP` cycles after the clock rise (default 750 cycles, 15 us, inside the 5 to 25 us window; `ps2_keyboard.s:95`, `:189`). A review experiment on 2026-11-11 set `P_SAMP` to 150 and no test failed. On 2026-11-12 we found why: a timed read at `CHK_REL` = 300 cycles holds the thread until 6 us, so the early value was not an early sample on the wire, and the fault showed only in the `C_LATE` counter, which no receive test checked. Now the host model has a strict mode, the tests check `C_LATE`, and six planted faults (early and late) are caught. Limit: a late sample of the stop bit alone is not detected.

**1-Wire.** Gate level runs a 3-test subset chosen with `COCOTB_TESTCASE`; the other 7 tests were not run at gate level.

**WS2812.** Timing windows are met with at least 20 ns to each bound for WS2812B-V5/V6, WS2812 and SK6812 (RGB). A host word 37 cycles ahead of its pulse is sent; 36 is cut. `time_wrap` deposits the TIME register and runs on Icarus RTL only.

**SENT receiver.** Measured on the ISS and repeated on the RTL: at most 102 cycles of handling per edge; the closing-edge-to-record latency is 86 cycles after a good frame; the shortest interval at the fastest accepted tick is 1,440 cycles. The CRC polynomial is 0xD with seed 3 (the legacy CRC adds three zero bits). Records to the host: frame, CRC error, calibration error, nibble-range error, pause error; a full FIFO drops the record and counts it.

**SENT and DMX512.** Both peer models were written by an agent that did not see the firmware, from secondary sources. The disagreements between sources (SENT tick range 3 to 90 us against 3 to 10 us; clock tolerance +/-20 % against +/-25 %; a CRC over the data nibbles only; a DMX512 bit time of 3.92 to 4.08 us where one source prints 4.02; LSB first taken from the UART convention; no minimum slot count) are model decisions, not checked against the standards. A 512-slot DMX512 packet is 1,138,200 cycles.

## 5. What is not demonstrated

- No silicon, no real device or board on any pin, and no pad, rise-time, threshold or level-shifting model. The I/O timing of the pads is a Tiny Tapeout estimate, not a measurement.
- Roles that are absent: LIN master; CAN fault confinement and extended frames; DMX512 receiver and RDM; USB hub or host, and any USB endpoint that carries data (endpoint 1 only NAKs); bus clear in the UART-to-I2C bridge; I2C 1 MHz target; 1-Wire overdrive; SK6812 RGBW.
- Gate level was not run for the SENT transmitter, DMX512 and 7 of the 10 1-Wire tests. The SENT receiver, the 478-bit and the Idle-after-scan JTAG tests and `test_fw_usb_ep1_nak` were run at gate level on 2026-11-15, one test per run on the laptop (`docs/STATUS.md`, "Gate-level runs and the I2C rig (2026-11-15)"); the other tests of `test_fw_usb` and `test_fw_jtag_swd` were not repeated then, although two of the programs had changed on 2026-11-12 (`usb_ls_device.s` in `dbd4adb`, `jtag_probe.s` in `f7a76c0`). They were repeated on 2026-12-27 on the programs as they are: the 10 USB tests and the 5 JTAG tests pass (`docs/STATUS.md`, "Gate-level runs on the current USB and JTAG programs (2026-12-27)"). The 8 SWD passes are for the image as it is (`swd_probe.s` has not changed), and every other program with a gate-level result assembles to the same bytes now as when it was run (compared on 2026-12-27). `test_rp2040_host_rtl` has no gate-level run.
- Peer models come from this project. For SENT and DMX512 the standards were not read; for WS2812 the datasheets disagree with each other.
