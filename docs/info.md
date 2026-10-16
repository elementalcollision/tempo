<!--- Tiny Tapeout datasheet page for TEMPO. Images must be < 512 kB each, < 1 MB total. -->

## How it works

TEMPO is a general-purpose **protocol emulator**: a small 32-bit CPU whose
instruction set is built for reading pins, writing pins and hitting timing
exactly, so that UART, SPI, I2C (and, demonstrated in simulation as stretch
goals, a low-speed USB device that enumerates against a USB host model, a
10BASE-T Ethernet transmitter and receiver, a JTAG/SWD debug probe, a PS/2
keyboard device, a 1-Wire bus master and a CAN 2.0A node) are implemented
in firmware loaded after fabrication.

![Block diagram of TEMPO: two hardware threads and the core's unit bus fan
out to the TIME/pin unit (tempo_tio), two serializer units, a per-thread
CRC engine and the FIFO/IRQ unit (tempo_sys); a shared arbiter and 4 KB
SRAM sit below the core; the host SPI port reaches memory, CSRs and the
FIFOs; all pins are muxed through PINCFG.](tempo_block_diagram.png)

*TEMPO's top-level blocks, straight from `docs/spec/ARCH.md`'s module map.*

The design idea is that **time is an operand**. A free-running 32-bit
`TIME` counter is the reference for everything: `OUTT rs, rt, mask` drives
pins to a value *at* `TIME == rt`; `INT rd, rs` samples all pins *at*
`TIME == rs`; a per-thread watcher latches the exact cycle of an edge for
`WAITE`; two serializer units shift bits in or out at `t0 + k*period` with
a 24.8 fixed-point period, in NRZ, NRZI or Manchester coding, with an
optional generated clock (SPI master) or an external clock (a CS-aware SPI target).

![Two timing traces of pin 10 captured live from an Icarus simulation of
the frozen RTL, both plotted against the TIME register read live over SPI.
Top: blink.s toggles the pin with SETPT/CLRPT timed writes at an exact
2000-cycle period. Bottom: uart_tx_ser.s shifts real UART bits out through
serializer 0 at a measured 434.00-cycle bit time (115200 baud @ 50
MHz).](tempo_timing.png)

*"Time is an operand": both edges land exactly where the program told them
to, measured from a real simulation, not drawn by hand
(`scripts/docs_images/gen_timing_diagram.py`).*

Because hardware honours the timestamps, the CPU itself can be slow and
simple: two hardware threads alternate cycles (a barrel pipeline with no
hazards), each retiring one instruction every two clocks with a fixed cost.
A per-thread programmable CRC unit (up to 32 bits, 8 bits per step) covers
USB CRC5/16, Ethernet CRC-32, CAN CRC-15 and SMBus PEC.

Programs and data live in a 1024 x 32-bit IHP SRAM macro (4 KB). A host
(the RP2040 on the demo board, or any SPI master) loads programs, starts and
stops threads, exchanges data through two 4-entry FIFOs and reads status
over a 4-wire SPI slave port; an IRQ pin signals attention.

![Rendered GDS of the v0.3-signoff layout: standard-cell logic (textured
area) fills the left and centre of the 6x4-tile die; the 4 KB IHP SRAM macro
sits on the right, rotated so that its pin edge faces the logic, inside its
placement halo and power ring.](tempo_gds.png)

*The submitted `v0.3-signoff` layout (IHP sg13cmos5l, 6x4 tiles), rendered
from CI run 35644092696.*

![Map of TEMPO's 24-entry pin-space (used by OUTT/INT/PINCFG/WATCH in
ISA.md) onto the three physical Tiny Tapeout pin buses: ui_in[7:0] (host
SCK/CS_n/MOSI plus 5 user inputs, pin-space 16-23), uo_out[7:0] (host MISO
and IRQ plus 6 user outputs, pin-space 8-15), and uio[7:0] (8 user
bidirectional pins, pin-space 0-7).](tempo_pinout.png)

*TT pads and TEMPO's own pin-space numbering side by side (`info.yaml`,
`docs/spec/HOST.md`).*

## How to test

1. Provide a clock (50 MHz nominal; anything from 1 MHz up works, the
   firmware period constants scale) and release reset.
2. Over SPI (`ui_in[0]` SCK, `ui_in[1]` CS_n, `ui_in[2]` MOSI,
   `uo_out[0]` MISO; mode 0, MSB first, SCK ≤ clk/6) send command `0x08`
   and read four bytes: they spell `TEMP`.
3. Load a program with command `0x01` (WRITE_MEM, 16-bit byte address, then
   little-endian words), write CSR 2 (`CTRL`) with bit 0 set to run thread
   0, poll CSR 3 (`STATUS`) for `halted`, read CSR 6 for the exit code.
4. The repository ships firmware for UART TX/RX, SPI master and a CS-aware
   SPI target (plus an nRF24L01-style register device), I2C controller and target (24C02-style EEPROM), a USB
   low-speed device, 10BASE-T transmit/receive, JTAG/SWD
   debug probes, a PS/2 keyboard device, a 1-Wire bus master and a CAN
   2.0A node (`fw/`), an assembler and cycle-accurate simulator
   (`tools/tempo/`), and a MicroPython host driver for the TT demo board.
   A UART echo at 115200 baud on pins 10 (TX) and 19 (RX) is the quickest
   demo: load `fw/examples/uart_echo.bin`, run, and type into a terminal.
   The SPI target firmware uses uo_out[7] (pin 15) as an internal park
   clock; leave it unconnected.

## External hardware

None required. Any 3.3 V logic device to talk to (a USB-UART adapter, an
SPI flash, an I2C sensor) connects directly to the Pmod pins. Open-drain
buses (I2C, 1-Wire) need external pull-ups (the DS18B20 datasheet uses
5 kOhm). A PS/2 host pulls CLK and DATA up to 5 V, so each line needs a
bidirectional open-drain level shifter; CAN needs an external
transceiver (TX on uio[0], RX on ui_in[3]). For USB low-speed and
10BASE-T experiments external termination/level circuitry is required.
