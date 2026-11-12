# Third-party decoder cross-check (sigrok)

Decoders written by others (libsigrokdecode) judge the pad traces of the firmware examples on the ISS. sigrok-cli 0.7.2, libsigrok 0.5.2, libsigrokdecode 0.5.3 (Homebrew). Date 2026-11-12.

Run `python scripts/sigrok_check.py` (41 checks, 54 s) or `pytest test/tempo_tb/tests/test_sigrok_decoders.py` (76 s). Local only: the pytest file skips with a reason without `sigrok-cli`; not in CI.

| Example | Decoder | Compared | Result |
|---|---|---|---|
| uart_tx_ser, uart_tx_bitbang, uart_echo, uart_baud (8 cases) | uart | bytes, parity | pass |
| i2c_master, i2c_target, both chips | i2c | S/Sr/P, address, data, ACK | pass |
| spi_master, spi_slave, spi_regdev | spi | MOSI/MISO per frame | pass |
| can_node | can | ID, data, ACK, CRC-15 (script) | pass |
| lin_node | uart+lin | ID parity, data, checksum | pass |
| dmx512_tx | dmx512 | break, MAB, slots | pass, see 1 |
| onewire_master | onewire_link+network | ROM, scratchpad | pass, see 2 |
| jtag_probe | jtag | TAP path, TDI/TDO | pass; defect fixed, see 5 |
| swd_probe | swd | request, ACK, data, parity | pass |
| ps2_keyboard | ps2 | 9 frames | windowed, see 3 |
| ws2812 | rgb_led_ws281x | colours | legacy build, see 4 |
| usb_ls_device | usb_signalling+usb_packet | packets, CRC | pass |
| uart_i2c_bridge | uart x2 + i2c | one trace | pass |

Decoder limits, each reproduced on a stream built without TEMPO:
1. dmx512 mis-frames back-to-back slots (mark time 0, the default, legal); 1 clock fixes it.
2. onewire_link warns "recovery" if the slot after the reset follows tRSTH (480 us) by under 1 us; firmware: 480.06 us.
3. ps2 takes the CLK fall that opens the next frame as a dummy 12th bit: later frames shift, the last is lost.
4. rgb_led_ws281x reads '1' only above 50 % duty; the default build sends exactly 50 % (inside the V5/V6 windows).

5. **Firmware defect found and fixed (2026-11-12).** After DISCOVER, `SCAN_DR` of 63-65 or 127-129 bits (also 31, 32) left the TAP in Capture-IR, not Run-Test/Idle, with status 0 and correct data. `scan_common` cleared TMS words 0..W-1, but the last 16 TCK edges use word W, which held bits of an earlier, longer scan. The project's own tests had not checked the TAP state after such a scan. `jtag_probe.s` now clears word W; `jtag_stale_tms` passes, the old loop bound is a planted fault here, and `test_fw_jtag_scan_after_longer_scan_ends_in_idle` shows the same on the RTL.

Not covered: SENT, eth10 (no decoder); trigger, la (no protocol); host-to-device PS/2; cut SPI frames; DMX packets under 512 slots (decoder assumes 512); 2 stop bits (decoder has none). The decoders do not check CAN or 1-Wire CRCs.

Limits: traces come from the ISS (cycle-accurate to the RTL by co-simulation), not silicon. Decoders accept timing a standard may forbid and check framing and content, not electrical levels. Planted faults (bit time, parity, CAN polynomial, SPI CPOL, I2C ACK) each make a check fail.
