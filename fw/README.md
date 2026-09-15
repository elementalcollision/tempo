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
