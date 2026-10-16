<!--- Tiny Tapeout datasheet page for TEMPO. Images must be < 512 kB each, < 1 MB total. -->

## How it works

TEMPO is a general-purpose **protocol emulator**: a small 32-bit CPU whose
instruction set is built for reading pins, writing pins and hitting timing
exactly, so that UART, SPI and I2C (and, demonstrated in simulation as stretch
goals, a low-speed USB device that enumerates against a USB host model, a
10BASE-T Ethernet transmitter and receiver, a JTAG/SWD debug probe, a PS/2
keyboard device, a 1-Wire bus master and a CAN 2.0A node) are implemented
in firmware loaded after fabrication. The hardware only knows about pins,
time and bits. Every result quoted here is from simulation (RTL, and for
part of the suite the routed `v0.3-signoff` gate-level netlist); the chip
has not been fabricated, and no silicon result is claimed.

**Flexibility is the point.** The RTL was frozen as `v0.3-signoff` on
2026-09-21 and has not changed since (`src/`, `macro/` and `info.yaml` are
identical at HEAD). The USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire and CAN firmware,
10BASE-T receive clock recovery, the CS-aware SPI target and nRF24L01-style
register device, and the I2C 400 kHz controller with repeated START and the
24C02-style EEPROM target were all written after that date, as firmware only.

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
hazards), and every instruction has a fixed cost in slots (most take one
slot, i.e. two clocks; loads and stores take two slots).
A per-thread programmable CRC unit (up to 32 bits, 8 bits per step) covers
USB CRC5/16, Ethernet CRC-32, CAN CRC-15 and SMBus PEC.

Programs and data live in a 1024 x 32-bit IHP SRAM macro (4 KB). A host
(any SPI master, for example the RP2350 on the Tiny Tapeout ETR demo board)
loads programs, starts and stops threads, exchanges data through two
4-entry FIFOs and reads status over a 4-wire SPI slave port; an IRQ pin
signals attention. The SRAM is volatile (see "Power and reset" below).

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

### Clock, power and reset

* **Clock: exactly 50 MHz.** `clock_hz` in `info.yaml` is 50 MHz, and every
  protocol rate in `fw/` is a fixed cycle count for that clock
  (`CLK_HZ 50000000` in `fw/lib/tempo.inc`; e.g. `UART_115200` is 434.03
  cycles per bit). The firmware does **not** adapt to another clock: at any
  other frequency the baud rates, SPI/I2C/USB/Ethernet/CAN timings all
  change, and the constants must be re-derived. The SPI host port needs
  SCK <= clk/6.
* **Power and reset.** Tiny Tapeout powers a design only while it is
  selected (the top module's `ena` is 1 while powered). Deselecting TEMPO
  powers it down and **loses the SRAM and all thread state**, and SRAM
  contents are undefined at power-up. After every (re)select: supply the
  clock, hold `rst_n` low for at least 2 clocks, release, then **reload the
  program** before running it. Nothing survives a deselect.

### Quick check

1. Over SPI (`ui_in[0]` SCK, `ui_in[1]` CS_n, `ui_in[2]` MOSI,
   `uo_out[0]` MISO; mode 0, MSB first) send command `0x08` and read four
   bytes: they spell `TEMP`.
2. Single-thread program: load it with command `0x01` (WRITE_MEM, 16-bit
   byte address, then little-endian words), write CSR 2 (`CTRL`) = 1 to run
   thread 0, poll CSR 3 (`STATUS`) bit 0 (`halted0`), read CSR 6
   (`HALTCODE`) for the exit code (0 = success). Command and CSR formats are
   in `docs/spec/HOST.md`.

### Demo: full-duplex UART echo at 115200 baud (two threads)

The repository ships firmware as assembly (`fw/examples/*.s`), not as
binaries, so assemble it first (Python 3; the output is about 2.1 KB
because thread 1's code sits at word address `0x200`):

```
mkdir -p build
python -m tools.tempo.asm fw/examples/uart_echo.s -o build/uart_echo.bin
```

`uart_echo.s` is a **two-thread** program: thread 0 receives on pin 19
(`ui_in[3]`), thread 1 (placed with `.org 0x200`) transmits on pin 10
(`uo_out[2]`), and both run forever. After the clock/reset steps above:

1. `WRITE_MEM` the image at byte address 0 (`host.load_bin("build/uart_echo.bin")`
   in `tools/tempo/rp2040_host.py`).
2. `WRITE_CSR` 5 (`PC1`) = `0x200`: thread 1's start address, as a word
   address.
3. `WRITE_CSR` 2 (`CTRL`) = `0x200`: bit 9, `rst1`, a pulse that loads
   thread 1's PC from `PC1`.
4. `WRITE_CSR` 2 (`CTRL`) = `0x3`: `run0` and `run1`, both threads running.
5. Type into a terminal at 115200 8N1 attached to pin 19 (RX) and pin 10
   (TX); the characters come back. Write `CTRL` = 0 to stop.

With the MicroPython driver:

```python
# from rp2040_host import TempoHost, CSR_PC1, CSR_CTRL
host.load_bin("build/uart_echo.bin")
host.set_csr(CSR_PC1, 0x200)
host.set_csr(CSR_CTRL, 0x200)            # rst1 pulse
host.run(run0=True, run1=True)           # CTRL = 0x3
```

The same sequence (load, `PC1` = `0x200` plus `rst1`, run threads 0 and 1)
is what `test_fw_uart_echo` in `test/system/test_firmware.py` runs in RTL
simulation. The MicroPython driver was written for the RP2040 API and has
not yet been run on hardware.

### Firmware in the repository

UART TX/RX and echo, SPI controller and a CS-aware SPI target (plus an
nRF24L01-style register device), I2C controller and target (24C02-style
EEPROM), a USB low-speed device, 10BASE-T transmit/receive, JTAG/SWD debug
probes, a PS/2 keyboard device, a 1-Wire bus master and a CAN 2.0A node
(`fw/`, pin table in `fw/README.md`); an assembler and cycle-accurate
simulator (`tools/tempo/`); and the MicroPython host driver. Only one
protocol image is loaded at a time, and several protocols use the same pins.

## What the design needs externally

The chip drives 3.3 V logic directly: a USB-UART adapter, an SPI flash or
an I2C sensor connects to the Pmod pins with no other parts. Pin numbers
are TEMPO pin-space (0-7 = `uio[0..7]`, 10-15 = `uo_out[2..7]`, 19-23 =
`ui_in[3..7]`). What the repository documents for each protocol:

| Protocol (firmware) | Pins | External parts, as documented |
|---|---|---|
| UART (`uart_echo.s`, `uart_tx_ser.s`, `uart_rx.s`) | TX 10, RX 19 | none (3.3 V UART) |
| SPI controller (`spi_master.s`) | CS 0, MOSI 1, MISO 2, SCK 3 | none |
| SPI target, nRF24L01-style device (`spi_slave.s`, `spi_regdev.s`) | CS 0, MOSI 1, MISO 2, SCK 3; pin 15 (`uo_out[7]`) | none. The firmware uses `uo_out[7]` internally as a park clock: leave it unconnected |
| I2C controller, 24C02-style target (`i2c_master.s`, `i2c_target.s`) | SCL 2, SDA 3 (open drain) | pull-ups on SCL and SDA (the repo gives no value) |
| USB low-speed device (`usb_ls_device.s`) | D- 0, D+ 1 | per `docs/USB_BRINGUP.md` (bring-up not done, nothing tested on a real host): a 1.5 kOhm pull-up from D- to 3.0-3.6 V, applied only while VBUS is present, and RC edge shaping on D-/D+. It gives no series-resistor value. If a host MCU is wired to the same `uio` pins, keep its GPIOs as inputs (unconfirmed against the board wiring). Its bit timing assumes 50.000 MHz; about +/-0.5 % total rate error, the host's included, is tolerated |
| 10BASE-T (`eth10_tx.s`, `eth10_rx.s`) | TD+ 10, TD- 11; RXP 19, RXD 20 | RXP (link pulses) is the digital output of an external comparator (`eth10_rx.s` header); RXD is the frame-data input; TD+/TD- are logic-level outputs. The repo does not specify magnetics or termination |
| JTAG, SWD (`jtag_probe.s`, `swd_probe.s`) | JTAG: TCK 10, TDI 11, TMS 0, TDO 1. SWD: SWCLK 10, SWDIO 0 | none documented (3.3 V target) |
| PS/2 keyboard (`ps2_keyboard.s`) | CLK 0, DATA 1 (open drain), LEDs 10-12 | a PC host pulls CLK/DATA up to 5 V: bidirectional open-drain level shifting on each line |
| 1-Wire master (`onewire_master.s`) | DQ 4 (open drain) | external pull-up on DQ (value per the device datasheet; the repo gives none) |
| CAN 2.0A (`can_node.s`) | TX 0 (push-pull, recessive 1), RX 19 | an external CAN transceiver forms the bus |

Host SPI port and IRQ (all protocols): `ui_in[0]` SCK, `ui_in[1]` CS_n,
`ui_in[2]` MOSI, `uo_out[0]` MISO, `uo_out[1]` IRQ.

## Design, verification and AI use

Architecture: `docs/spec/ARCH.md`; instruction set: `docs/spec/ISA.md`;
toolchain and examples: `tools/tempo/`, `fw/`; verification: ISS-vs-RTL
co-simulation, formal checks of the ISA and the memory arbiter, independent
protocol peer models, and a mutation campaign (`docs/spec/VERIFICATION.md`,
`docs/MUTATION.md`); write-up: `docs/WRITEUP.md`. The design, firmware, tests
and documentation were produced by Dave Graham working with Claude (Anthropic)
models as coding and verification assistants; commits carry `Co-Authored-By`
trailers for the models used. Details: `docs/AI_USAGE.md`.
