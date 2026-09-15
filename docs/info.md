<!--- Tiny Tapeout datasheet page for TEMPO. Images must be < 512 kB each, < 1 MB total. -->

## How it works

TEMPO is a general-purpose **protocol emulator**: a small 32-bit CPU whose
instruction set is built for reading pins, writing pins and hitting timing
exactly, so that UART, SPI, I2C (and, as stretch goals, low-speed USB and
10 Mbit Ethernet) are implemented in firmware loaded after fabrication.

The design idea is that **time is an operand**. A free-running 32-bit
`TIME` counter is the reference for everything: `OUTT rs, rt, mask` drives
pins to a value *at* `TIME == rt`; `INT rd, rs` samples all pins *at*
`TIME == rs`; a per-thread watcher latches the exact cycle of an edge for
`WAITE`; two serializer units shift bits in or out at `t0 + k*period` with
a 24.8 fixed-point period, in NRZ, NRZI or Manchester coding, with an
optional generated clock (SPI master) or an external clock (SPI slave).
Because hardware honours the timestamps, the CPU itself can be slow and
simple: two hardware threads alternate cycles (a barrel pipeline with no
hazards), each retiring one instruction every two clocks with a fixed cost.
A per-thread programmable CRC unit (up to 32 bits, 8 bits per step) covers
USB CRC5/16, Ethernet CRC-32, CAN CRC-15 and SMBus PEC.

Programs and data live in a 1024 x 32-bit IHP SRAM macro (4 KB). A host
(the RP2040 on the demo board, or any SPI master) loads programs, starts and
stops threads, exchanges data through two 4-entry FIFOs and reads status
over a 4-wire SPI slave port; an IRQ pin signals attention.

## How to test

1. Provide a clock (50 MHz nominal; anything from 1 MHz up works, the
   firmware period constants scale) and release reset.
2. Over SPI (`ui_in[0]` SCK, `ui_in[1]` CS_n, `ui_in[2]` MOSI,
   `uo_out[0]` MISO; mode 0, MSB first, SCK ≤ clk/6) send command `0x08`
   and read four bytes: they spell `TEMP`.
3. Load a program with command `0x01` (WRITE_MEM, 16-bit byte address, then
   little-endian words), write CSR 2 (`CTRL`) with bit 0 set to run thread
   0, poll CSR 3 (`STATUS`) for `halted`, read CSR 6 for the exit code.
4. The repository ships firmware for UART TX/RX, SPI master/slave and I2C
   master (`fw/`), an assembler and cycle-accurate simulator
   (`tools/tempo/`), and a MicroPython host driver for the TT demo board.
   A UART echo at 115200 baud on pins 10 (TX) and 19 (RX) is the quickest
   demo: load `fw/examples/uart_echo.bin`, run, and type into a terminal.

## External hardware

None required. Any 3.3 V logic device to talk to (a USB-UART adapter, an
SPI flash, an I2C sensor) connects directly to the Pmod pins. Open-drain
buses (I2C) need external pull-ups. For USB low-speed and 10BASE-T
experiments external termination/level circuitry is required.
