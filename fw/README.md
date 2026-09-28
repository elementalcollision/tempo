# TEMPO firmware

Assembly programs for the TEMPO protocol emulator. Build with
`python -m tools.tempo.asm fw/examples/<name>.s -o build/<name>.bin`.

Conventions (see `fw/lib/tempo.inc`):
* Pin-space indices: 0..7 = uio[7:0], 10..15 = uo_out[7:2], 19..23 = ui_in[7:3].
* `PERIOD_*` constants assume a 50 MHz clock; the host may patch them.
* Programs exit with `halt 0` on success, `halt N` on error. Thread 1 code,
  if any, is placed with `.org 0x200` (word address) unless noted.
* All timing is done with `OUTT`/`INT`/`WAITE` timestamps or the serializers;
  no delay loops.

| Program | Pins | What it shows |
|---|---|---|
| `blink.s` | 10 | timed toggling with `SETPT/CLRPT` |
| `fifo_echo.s` | – | host FIFO round trip |
| `uart_tx_bitbang.s` | TX 10 | ISA.md §5 bit-banged UART (timed writes) |
| `uart_tx_ser.s` | TX 10 | serializer-based UART TX from the H2C FIFO |
| `uart_rx.s` | RX 19 | watcher-anchored serializer RX to the C2H FIFO |
| `uart_echo.s` | RX 19, TX 10 | thread 0 RX + thread 1 TX through shared memory ring |
| `spi_master.s` | SCK 3, MOSI 1, MISO 2, CS 0 | serializer master mode, mode 0-3 selectable |
| `spi_slave.s` | SCK 3, MOSI 1, MISO 2, CS 0 | serializer clocked mode |
| `i2c_master.s` | SCL 2, SDA 3 | open-drain, clock stretching, ACK/NACK, repeated start |
| `ws2812.s` | 10 | 800 kHz timed pulses (bonus) |
| `trigger.s` | RX 19, out 10 (noise 11) | protocol-aware trigger / glitch scheduler: a pulse of WIDTH cycles placed OFFSET cycles after a matched UART byte sequence, jitter-free (host sweeps OFFSET in 20 ns steps) |
| `la.s` | ch0 3, ch1 0 | two-channel timestamped logic analyser: every edge with a cycle-exact timestamp and a 24-pin snapshot into SRAM rings, streamed over SPI; decoders in `tools/tempo/la.py` |
| `usb_ls_device.s` | D- 0, D+ 1 (`S_DIFF` pair) | USB 1.1 low-speed device, single thread, EP0 only: SER0 NRZI+`S_DIFF` transmit of precomputed packet records (`tools/tempo/usb_pktgen.py`), SER1 raw capture with software NRZI decode and destuffing, CRC5/CRC16 on the CRC unit, NAK-then-retry IN handling. A SYNC-hunt capture front end (every candidate D- fall qualified by two timed samples before any `SIN` is armed, so an SE0-shaped glitch or a keep-alive's own SE0 is never mistaken for SYNC, with ideal host edges — a K-shaped disturbance of 18 cycles or more still can be, when the line is K again 50 cycles after it began, and so, narrowly, can a 1-cycle SE0-shaped glitch 16-17 cycles before a SYNC whose K-to-J edges are 20-60 ns late; a single occurrence of either costs one host retry, but one that repeats at a fixed phase before every packet can prevent a control transfer from ever completing rather than just costing a retry, `docs/USB_BRINGUP.md` "What is still not covered" — and the watcher can simply be re-armed at once instead of paying an 8-bit-time idle wait) and a four-sample EOP judgement (accepts any SE0 down to 23-26 cycles, past the 670 ns/33.5-cycle USB 2.0 floor, while still rejecting a <=210 ns transition SE0) replace the first version's single-sample-anchor design; USB 2.0 8.5.3.3 control-transfer recovery (a lost/corrupted host handshake, an early or retried status stage, a lost `SET_ADDRESS` status ACK, and `td_setup` clearing a pending `SET_ADDRESS` on every new SETUP so an abandoned one cannot strand a later transfer, 9.4.6) is implemented. GET_STATUS/GET_CONFIGURATION/GET_INTERFACE answer with precomputed records too (device/interface/endpoint status, the current configuration, the one alternate setting), a control write with a 1-8 byte data stage this device does not implement is STALLed explicitly instead of timing out, and `CNT_EOPERR`/`CNT_RUNERR` diagnostic counters (a rejected EOP, a PID/run-length decode error) are readable over SPI alongside the existing `CNT_*` ones. Meets USB 2.0 7.1.18.1's inter-packet timing (host gaps from 2 bit times, ~67 cycles; host handshakes up to 7.5 bit times) at +/-0.25 % host rate and 1.25-1.5 us host EOPs; enumerates (GET_DESCRIPTOR, SET_ADDRESS, SET_CONFIGURATION) against the host model in `test/system/test_fw_usb.py`, whose `ImpairedHost` (`test/tempo_tb/models/usb.py`) drives real-bus impairments (SOP distortion, edge jitter, EOP dribble, D-/D+ skew, glitches between packets or, via `sync_glitch`, inside a packet's own SYNC field, lost/corrupted handshakes) rather than only ideal edges. Measured margins and the one option set aside (per-transition resynchronisation) are in `docs/USB_BRINGUP.md`; the test-layer summary is in `docs/spec/VERIFICATION.md` section 4. Demonstrated against the Python host model only, not a real USB host |
| `eth10_tx.s` | TD+ 10, TD- 11 (`S_DIFF`) | 10BASE-T transmitter, thread 0: Normal Link Pulses plus, on host command, one Ethernet II/IPv4/UDP frame sent Manchester-coded through SER0 with IP/UDP checksums and the CRC-32 FCS computed at run time on the CRC unit, followed by TP_IDL |
| `eth10_rx.s` | RXP 19, RXD 20 | 10BASE-T receiver: thread 0 (default `.org`) runs the link-integrity state machine on NLPs; thread 1 (`.org 0x120`, not the 0x200 default — see `rx_start`) is a Manchester frame receive on SER1, anchored by a `WAITE` on the preamble's first edge, through the SFD and a CRC-32 FCS check, entirely independent of thread 0 |
| `jtag_probe.s` | TCK 10, TDI 11, TMS 0, TDO 1 | IEEE 1149.1 JTAG master (PRD S3): SER0 in master mode drives TCK/TDI/TDO, SER1 streams TMS phase-locked 16 bits + P/2 ahead of it; RESET, SCAN_IR/SCAN_DR up to 478 bits, DISCOVER (IDCODE walk, IR-length flush, BYPASS count cross-check); TCK period >= 5 cycles (the TDO input synchronizer sets the floor) |
| `swd_probe.s` | SWCLK 10, SWDIO 0 | ADIv5 SW-DP master (PRD S3), bit-banged with timed `OUTT`/`SETPT` and `PINCFG` turnarounds: JTAG-to-SWD switch + line reset, DP/AP read/write, posted AP read via RDBUFF, WAIT retry then DAPABORT, FAULT/STICKYERR clear, parity check with RESEND; SWCLK period >= 24 cycles (even; `SETUP` itself rejects a lower P with `BAD_ARG`) — the smallest P measured fully `LATE`-free on every transaction type |
