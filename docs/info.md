<!--- Tiny Tapeout datasheet page for TEMPO. Images must be < 512 kB each, < 1 MB total. -->

## How it works

TEMPO is a general-purpose **protocol emulator**: a small 32-bit CPU whose
instruction set is built for reading pins, writing pins and hitting timing
exactly, so that UART, SPI and I2C (and, demonstrated in simulation as stretch
goals, a low-speed USB device that enumerates against a USB host model, a
10BASE-T Ethernet transmitter and receiver, a JTAG/SWD debug probe, a PS/2
keyboard device, a 1-Wire bus master, a CAN 2.0A node and a WS2812 / SK6812
LED driver) are implemented
in firmware loaded after fabrication; so are a UART at any baud rate from 300
to 1 Mbaud, a UART-to-I2C bridge, a LIN 2.x responder, a SENT (SAE J2716)
transmitter and receiver and a DMX512-A transmitter. The hardware only knows about pins,
time and bits. Every result quoted here is from simulation (RTL, and for
part of the suite the routed `v0.3-signoff` gate-level netlist); the chip
has not been fabricated, and no silicon result is claimed.

**Flexibility is the point.** The RTL was frozen as `v0.3-signoff` on
2026-09-21 and has not changed since (`src/` and `info.yaml` are identical to
the tag; in `macro/` only the README changed). The USB, 10BASE-T, JTAG/SWD, PS/2, 1-Wire and CAN firmware,
10BASE-T receive clock recovery, the CS-aware SPI target and nRF24L01-style
register device, the I2C 400 kHz controller with repeated START and the
24C02-style EEPROM target, a UART with a host-selected baud rate and frame
format, a UART-to-I2C bridge that runs both protocols at once (one per
hardware thread), a LIN 2.x responder that learns the bus bit rate from the
sync field, and the SENT transmitter and receiver and the DMX512-A transmitter were all written after that
date, as firmware only. Endpoint 1 of the USB device answers an IN token with a NAK once configured.

![Block diagram of TEMPO: two hardware threads and the core's unit bus fan
out to the TIME/pin unit (tempo_tio), two serializer units, a per-thread
CRC engine and the FIFO/IRQ unit (tempo_sys); a shared arbiter and 4 KB
SRAM sit below the core; the host SPI port reaches memory, CSRs and the
FIFOs; all pins are muxed through PINCFG.](tempo_block_diagram.png)

*TEMPO's top-level blocks, straight from `docs/spec/ARCH.md`'s module map.*

The design idea is that **time is an operand**. A free-running 32-bit
`TIME` counter is the reference for everything: `OUTT rs, rt, mask` drives
pins to a value *at* `TIME == rt`; `INT rd, rs` samples the 24-bit pin vector *at*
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
`docs/spec/HOST.md`). The pin vector is 24 bits; five of the 24 are the host
port (SCK, CS_n, MOSI, MISO, IRQ), so 19 pins are free for emulation: 0-7
(`uio`), 10-15 (`uo_out[2..7]`) and 19-23 (`ui_in[3..7]`).*

## How to test

### Clock, power and reset

* **Clock: exactly 50 MHz.** `clock_hz` in `info.yaml` is 50 MHz, and every
  protocol rate in `fw/` is a fixed cycle count for that clock
  (`CLK_HZ 50000000` in `fw/lib/tempo.inc`; e.g. `UART_115200` is 434.03
  cycles per bit). The firmware does **not** adapt to another clock: at any
  other frequency the baud rates, SPI/I2C/USB/Ethernet/CAN timings all
  change, and the constants must be re-derived. The SPI host port needs
  SCK <= clk/6. On the demo board the RP2350 generates the clock, and its
  accuracy is that of the board's crystal: the competition FAQ reports one
  board measured at +92 ppm and advises a dedicated oscillator on the clock
  pin where a protocol needs about 100 ppm, naming 10BASE-T. That applies to
  `eth10_tx.s`, whose bit rate is the clock divided by 5; the receiver
  `eth10_rx.s` follows the sender's clock.
* **Power and reset.** Tiny Tapeout powers a design only while it is
  selected (the top module's `ena` is 1 while powered). Deselecting TEMPO
  powers it down and **loses the SRAM and all thread state**, and SRAM
  contents are undefined at power-up. After every (re)select: supply the
  clock, hold `rst_n` low for at least 2 clocks, release, then **reload the
  program** before running it. Nothing survives a deselect. On the demo
  board `TempoHost.boot()` does all of this (below).

### Quick check

1. Over SPI (`ui_in[0]` SCK, `ui_in[1]` CS_n, `ui_in[2]` MOSI,
   `uo_out[0]` MISO; mode 0, MSB first) send command `0x08` and read four
   bytes: they spell `TEMP`. **Sample MISO at or before the rising SCK
   edge**, not after it: the chip changes MISO a few core clocks after each
   rising edge (`docs/spec/HOST.md` erratum). A master that samples after the
   rising edge reads `A8 8A 9A A0`.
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

With the MicroPython driver (`host` as made in the next section):

```python
host.load_bin("build/uart_echo.bin")     # writes, then reads back and compares
host.set_pc1(0x200)                      # PC1 = 0x200, then the rst1 pulse
host.run(run0=True, run1=True)           # CTRL = 0x3
```

The same sequence (load, `PC1` = `0x200` plus `rst1`, run threads 0 and 1)
is what `test_fw_uart_echo` in `test/system/test_firmware.py` runs in RTL
simulation, and `test_demo_script_uart_echo` in
`test/system/test_rp2040_host_rtl.py` runs it through the MicroPython driver
itself, byte-echoing on pin 19 / pin 10 in RTL simulation.

### On the Tiny Tapeout demo board (ETR, RP2350)

**Not yet run on hardware.** What is checked: the driver, unmodified, against
the RTL through a fake `machine.Pin` and the demo board's reset/clock/enable
sequence (`test/system/test_rp2040_host_rtl.py`), and against a model of the
host port and a fake TT SDK object (`tools/tempo/tests/test_rp2040_host.py`).
What is not: the SDK itself, the board, MicroPython timing, and whether
`tt_um_elementalcollision_tempo` is in the shuttle index on the board.

Host-port wiring is the board's own (TT SDK `GPIOMapTTDBv3`, tt-micropython-
firmware d485c7a): SCK `ui_in[0]` = RP GPIO17, CS_n `ui_in[1]` = GPIO18, MOSI
`ui_in[2]` = GPIO19, MISO `uo_out[0]` = GPIO33, IRQ `uo_out[1]` = GPIO34;
project clock GPIO16, project reset GPIO14, project mux GPIO0-2. The old
example's GPIO 2-6 are the mux and management lines on this board: do not use
them. The SPI is bit-banged because machine.SPI needs SCK on a GPIO with
`gpio & 3 == 2` (MicroPython `ports/rp2/machine_spi.c`) and GPIO17 is not one.

1. On the PC, assemble the program (thread 1 programs sit at word `0x200`):
   `mkdir -p build && python -m tools.tempo.asm fw/examples/uart_echo.s -o build/uart_echo.bin`
   (and `blink.s` the same way for a one-thread program).
2. Copy to the board: `mpremote fs mkdir :lib`, then
   `mpremote fs cp tools/tempo/rp2040_host.py :lib/rp2040_host.py`,
   `mpremote fs cp tools/tempo/board/demo.py :demo.py`,
   `mpremote fs cp build/uart_echo.bin :uart_echo.bin`.
   Optionally add the section from `tools/tempo/board/config.ini.tempo` to
   the board's `config.ini` (mode `ASIC_RP_CONTROL`, 50 MHz, CS_n idling
   high, start in reset). The driver does not depend on it.
3. Run it: `mpremote run tools/tempo/board/demo.py`, or at the REPL
   `import demo; demo.run("uart_echo.bin", pc1=0x200)` (a one-thread program
   such as `blink.bin`: `demo.run("blink.bin")`, no `pc1`). `demo.py` makes
   the SDK object itself and runs the SDK's board probe first when `main.py`
   has not (a fresh interpreter, which `mpremote run` may start; without the
   probe the SDK cannot find the project in the shuttle). Which is:

```python
from rp2040_host import TempoHost
host = TempoHost.from_tt(tt)        # tt = DemoBoard.get(), the SDK object
host.boot()                         # see below; checks the ID is "TEMP"
host.load_bin("uart_echo.bin")
host.set_pc1(0x200)                 # only for a program that uses thread 1
host.run(True, True)
```

`boot()` is correct after every project select. It (1) enables the project
(`tt.shuttle.tt_um_elementalcollision_tempo.enable()`, which powers it up) and
checks that the SDK selected it, (2) looks the SDK's pin objects up again (a
`config.ini` section with `mode =` makes the SDK replace them) and drives
SCK/CS_n/MOSI as outputs at their idle levels, refusing to if one of them is an
input reading high (a DIP switch is on), (3) makes `ui_in[3..7]`
inputs, (4) starts the project clock at 50 MHz (`tt.clock_project_PWM`, the
SDK resolves it to a 100 MHz RP system clock) and checks the SDK reports 50 MHz,
(5) holds `rst_n` low for 2 ms **with the clock running** (100,000 clocks;
HOST.md needs 2), (6) releases it and reads the ID. The SDK's own reset is not
relied on: with no `config.ini` section for the project the SDK pulses reset
once per session before it starts the clock (and leaves the `ui_in` directions
alone); with a section it pulses reset after the clock starts, or, if
`start_in_reset` is set, asserts reset and then starts the clock while it is
held, and a section with `mode =` also re-initialises every pin.

Deselecting the project (enabling another one, or `tt.shuttle.disable()`)
powers TEMPO down and loses the SRAM: call `boot()` and `load_bin()` again.

Load time is unmeasured. The SPI is bit-banged in MicroPython through the SDK's
pin objects (several calls per bit, two 2 us waits per bit), so a 2 KB image
written and read back (about 4,400 bytes on the wire) will take on the order of
seconds, not milliseconds. `tempo_host.v` has no timeout (no `timeout` or
`watchdog` in it), so a slow load should cost only time.

**Shared pins on the board.** `ui_in[0..7]` are shared by the eight DIP
switches (SW1), the INPUT Pmod and the RP2350. Keep DIP switches 1-3 off:
they are the host SPI lines, and the SDK leaves a `ui_in` that reads high as an
input and only logs an error (`from_tt` raises instead). In the SDK's default
`ASIC_RP_CONTROL` mode the RP drives all of `ui_in` as outputs, including
`ui_in[3]` (pin 19) and `ui_in[4]` (pin 20), where firmware reads its UART RX
and the 10BASE-T inputs; `boot()` turns `ui_in[3..7]` into inputs so a USB-UART
adapter or comparator on the INPUT Pmod can drive them, and DIP switches 4-8
must then be off too unless they are the stimulus. Do not connect anything to
`ui_in[0..2]` of the INPUT Pmod. Setting `force_shuttle` in `config.ini`'s
`[DEFAULT]` only skips the SDK's read of the shuttle ROM (at start-up if a
default `project` is set, at the first use of `tt.shuttle`, inside `boot()`,
if not); that read works the project clock and reset lines and `uo_out`, and
only its fallback for older chips writes `ui_in`. It does not stop the RP
driving `ui_in`: in `ASIC_RP_CONTROL` mode `DemoBoard()` makes every `ui_in`
an output whether or not it is set, so a device on the INPUT Pmod is driven against from the start of
`DemoBoard()` until `boot()` releases `ui_in[3..7]`. `uo_out[0..1]` (MISO, IRQ) also
feed the 7-segment display and the OUTPUT Pmod. The bidirectional Pmod
(`uio`) is left as inputs by `enable()`; leave `uio_in` out of `config.ini`
(SDK d485c7a sets a bit to 1 where the config says 0).

### Firmware in the repository

UART TX/RX and echo (fixed 115200, or at a host-selected baud rate and
frame format), a UART-to-I2C bridge, SPI controller and a CS-aware SPI target
(plus an nRF24L01-style register device), I2C controller and target
(24C02-style EEPROM), a LIN 2.x responder, a USB low-speed device, 10BASE-T transmit/receive, JTAG/SWD debug
probes, a PS/2 keyboard device, a 1-Wire bus master, a CAN 2.0A node, a SENT
transmitter and receiver and a DMX512-A transmitter (`fw/`, pin table in `fw/README.md`); an assembler and cycle-accurate
simulator (`tools/tempo/`); and the MicroPython host driver and board demo
(`tools/tempo/rp2040_host.py`, `tools/tempo/board/`). Only one
protocol image is loaded at a time, and several protocols use the same pins.

## What the design needs externally

The chip drives 3.3 V logic directly: a USB-UART adapter, an SPI flash or
an I2C sensor connects to the Pmod pins with no other parts. Pin numbers
are TEMPO pin-space (0-7 = `uio[0..7]`, 10-15 = `uo_out[2..7]`, 19-23 =
`ui_in[3..7]`). What the repository documents for each protocol:

| Protocol (firmware) | Pins | External parts, as documented |
|---|---|---|
| UART (`uart_echo.s`, `uart_tx_ser.s`, `uart_rx.s`, `uart_baud.s`) | TX 10, RX 19 | none (3.3 V UART) |
| UART-to-I2C bridge (`uart_i2c_bridge.s`) | UART TX 10, RX 19; SCL 2, SDA 3 (open drain) | a 3.3 V UART adapter on the host side; pull-ups on SCL and SDA (the repo gives no value) |
| SPI controller (`spi_master.s`) | CS 0, MOSI 1, MISO 2, SCK 3 | none |
| SPI target, nRF24L01-style device (`spi_slave.s`, `spi_regdev.s`) | CS 0, MOSI 1, MISO 2, SCK 3; pin 15 (`uo_out[7]`) | none. The firmware uses `uo_out[7]` internally as a park clock: leave it unconnected |
| I2C controller, 24C02-style target (`i2c_master.s`, `i2c_target.s`) | SCL 2, SDA 3 (open drain) | pull-ups on SCL and SDA (the repo gives no value) |
| USB low-speed device (`usb_ls_device.s`) | D- 0, D+ 1 | per `docs/USB_BRINGUP.md` (bring-up not done, nothing tested on a real host): a 1.5 kOhm pull-up from D- to 3.0-3.6 V, applied only while VBUS is present, and RC edge shaping on D-/D+. It gives no series-resistor value. If a host MCU is wired to the same `uio` pins, keep its GPIOs as inputs (unconfirmed against the board wiring). Its bit timing assumes 50.000 MHz; about +/-0.5 % total rate error, the host's included, is tolerated |
| 10BASE-T (`eth10_tx.s`, `eth10_rx.s`) | TD+ 10, TD- 11; RXP 19, RXD 20 | RXP (link pulses) is the digital output of an external comparator (`eth10_rx.s` header); RXD is the frame-data input; TD+/TD- are logic-level outputs. The repo does not specify magnetics or termination |
| JTAG, SWD (`jtag_probe.s`, `swd_probe.s`) | JTAG: TCK 10, TDI 11, TMS 0, TDO 1. SWD: SWCLK 10, SWDIO 0 | none documented (3.3 V target) |
| PS/2 keyboard (`ps2_keyboard.s`) | CLK 0, DATA 1 (open drain), LEDs 10-12 | a PC host pulls CLK/DATA up to 5 V: bidirectional open-drain level shifting on each line |
| 1-Wire master (`onewire_master.s`) | DQ 4 (open drain) | external pull-up on DQ (value per the device datasheet; the repo gives none) |
| CAN 2.0A (`can_node.s`) | TX 0 (push-pull, recessive 1), RX 19 | an external CAN transceiver forms the bus |
| LIN 2.x responder (`lin_node.s`) | TXD 0 (push-pull, recessive 1), RXD 19 | an external LIN transceiver forms the bus (its 12 V side, pull-up and wake-up pin are its own). The firmware reads its own transmission back, so RXD must show the bus level including the node's own TXD |
| SENT transmitter, the sensor side (`sent_tx.s`) | SENT 10 (push-pull, idle high) | a SENT line driver: the 5 V level, slopes and filter are the driver's (`sent_tx.s` header). The repo documents no other part |
| SENT receiver, the ECU side (`sent_rx.s`) | SENT 19 (`ui_in[3]`, input) | a SENT line receiver: the pin takes the line after it, at logic level (`sent_rx.s` header: "after the line receiver"); the 5 V level, pull-up and filtering are the receiver's. The repo documents no other part. Only falling edges are watched; there is no deglitching |
| DMX512-A transmitter (`dmx512_tx.s`) | TX 10 (push-pull, mark = 1) | an EIA-485 transceiver, TX to its DI with DE tied high; the transceiver, its DE line and the cable are outside the chip (`dmx512_tx.s` header). The repo documents no termination or biasing |
| WS2812 / SK6812 LED driver (`ws2812.s`) | DIN 10 | the LED strip's data input. Whether a 3.3 V pad meets a 5 V part's input-high threshold (legacy 0.7 VDD, V5 2.7 V, V6 0.55 VDD) is a board matter, not modelled |

Host SPI port and IRQ (all protocols): `ui_in[0]` SCK, `ui_in[1]` CS_n,
`ui_in[2]` MOSI, `uo_out[0]` MISO, `uo_out[1]` IRQ.

## Design, verification and AI use

Architecture: `docs/spec/ARCH.md`; instruction set: `docs/spec/ISA.md` (v0.1.5);
toolchain and examples: `tools/tempo/`, `fw/`; verification: ISS-vs-RTL
co-simulation, formal checks of the ISA, the memory arbiter, the FIFOs,
timed-output exactness, fixed instruction cost, thread isolation and the
watcher (`formal/README.md` gives the scope of each; 6 SymbiYosys files, 38
tasks), independent protocol peer models, and a mutation campaign
(`docs/spec/VERIFICATION.md`, `docs/MUTATION.md`); write-up:
`docs/WRITEUP.md`. Counts on 2026-11-15: 212 unit tests; 134 RTL
firmware tests across 16 modules, plus 6 system tests; 1392 toolchain tests;
3984 peer-model tests (2944 on every push, of which 47 skip in CI, 1040 on demand); 46 planted RTL
faults, 45 of the 45 not proven equivalent killed by at least one suite; 96 machine-generated RTL faults, 69 killed (71.9 %) initially, 82 (85.4 %) after tests were written for the survivors, 3 left untested because the specification does not define them; a second list of 96, drawn on 2026-11-15 and run with no test added, 78 killed (81.2 %), and 83 (86.5 %) after five tests. The design, firmware, tests
and documentation were produced by Dave Graham working with Claude (Anthropic)
models as coding and verification assistants; commits carry `Co-Authored-By`
trailers for the models used. Details: `docs/AI_USAGE.md`.
