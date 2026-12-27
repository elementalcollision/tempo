# TEMPO: write-up for the judges

TEMPO is an entry to the Jane Street Protocol Emulator ASIC Competition: a small
two-thread CPU whose pin instructions take a time as an operand, so that
protocols are firmware. This page says what the chip is, why it can be
reprogrammed for protocols it was not designed for, its timing limits, how it
was verified, and what is weak. It is about 7,000 words with its tables: allow
half an hour for all of it. Sections 1 to 3 and section 8 (the idea, what is
new, flexibility, limits; 2,800 words) are the short version, about twelve
minutes.

**Everything here is simulation or formal proof. Nothing has run on silicon or
on an FPGA board.** Numbers are those of the tree on 2026-11-15 unless a row
says otherwise. The tables of sections 5 and 6 name the test or file behind
each row, and [`PROTOCOLS.md`](PROTOCOLS.md) does so for each protocol.

| You want | Go to |
|---|---|
| RTL, layout, precheck | `src/` (14 Verilog modules and the IHP 1024x32 SRAM macro); [`gds/`](../gds/README.md) (the signed-off layout); the `gds` workflow (precheck, gate-level test, a second LVS by the owner's own extractor) |
| Instruction set, architecture, host port | [`spec/ISA.md`](spec/ISA.md), [`spec/ARCH.md`](spec/ARCH.md), [`spec/HOST.md`](spec/HOST.md), [`spec/PROGRAMMING.md`](spec/PROGRAMMING.md) |
| Toolchain and examples | `tools/tempo/` (assembler, disassembler, simulator, host library), `fw/examples/` (28 programs), [`../fw/README.md`](../fw/README.md) |
| Pins, clock and reset, loading a program, external parts | [`info.md`](info.md) (the datasheet Tiny Tapeout publishes) |
| Evidence per protocol | [`PROTOCOLS.md`](PROTOCOLS.md) |
| Verification in detail | [`spec/VERIFICATION.md`](spec/VERIFICATION.md), [`../formal/README.md`](../formal/README.md), [`MUTATION.md`](MUTATION.md) |
| How AI tools were used | [`AI_USAGE.md`](AI_USAGE.md) |
| Dated record, open items | [`STATUS.md`](STATUS.md) (the project's working record: long, and in the order the work was done), [`COMPETITION.md`](COMPETITION.md) (the rules, item by item) |

## 1. The idea: time is an operand

Bit-banging a protocol fails in two ways. Branches add jitter to every edge,
and a core that waits for one edge can do nothing else. TEMPO has a free-running
32-bit cycle counter, `TIME`, and its pin instructions name the cycle they act
in:

```
outt   r4, r3, 0x0400      ; pin 10 takes r4's bit at TIME == r3 (the pad shows it one cycle later)
int    r5, r3              ; sample the 24-bit pin vector at TIME == r3
waitp  r2, r0, 19, W_FALL  ; r2 = the cycle of the next falling edge on pin 19 (a start bit)
addi   r2, r2, 217         ; half a bit later: the centre of the start bit
sstart 0, r2               ; serializer 0 samples bit k at r2 + k * 434.03 cycles (115200 baud)
```

The first two lines are single instructions. The last three are how
[`fw/examples/uart_rx.s`](../fw/examples/uart_rx.s) anchors its receiver on the edge of the start bit.

The timestamp is an ordinary register, so firmware computes it with ordinary
arithmetic. Hardware next to the pins acts on it: a two-entry queue of timed
writes per thread, a sampler, an edge watcher that records an edge's cycle,
and two bit serializers whose bit period is a 24.8 fixed-point number of cycles.
The CPU only has to stay ahead of the wire. It is therefore small: two
hardware threads take alternate clock cycles (a barrel core), with no pipeline
hazards and a fixed cost per instruction. One thread can run a
transmitter while the other runs a receiver, or two protocols can run at once.

**A worked example.** A LIN responder must answer at the master's bit rate,
which it does not know. The master sends a sync byte, `0x55`, whose five falling
edges span eight bit times. `lin_node.s` reads the cycle of the first and the
fifth edge from the watcher and subtracts: `S = t5 - t1`. One bit time is `S/8`
cycles, and the serializer wants that number times 256, so the firmware writes
`32 * S` into the period register. No divider, no table of rates. The response
then leaves at the master's bit time to within 0.02 % at all 16 rates swept
from 1 to 20.8 kbit/s, in simulation (the 16 rates on the instruction-set
simulator, `test/tempo_tb/tests/test_lin_iss.py`; 4 rates on the RTL,
`test/system/test_fw_lin.py`). LIN is in none of the design documents; the
program was written four weeks after the hardware froze.

The chip is 24 Tiny Tapeout tiles (6x4: an outline of 1289.28 x 710.64 um, 0.92 mm², in
Tiny Tapeout's tile table; the rules allow up to 8x4) on IHP SG13CMOS5L, at 50 MHz. Of its 24 pins, 5 are the host SPI port and 19 are free
for protocols, 8 of them bidirectional with open-drain control. Around the core:
the timed-I/O unit, the two serializers (NRZ, NRZI, Manchester, SPI clocked
modes, differential pairs), a programmable CRC engine for each thread (up
to 32 bits, 8 bits per step), 4 KB of SRAM for code and data, and host FIFOs.
Each thread has eight 32-bit registers, of which `r0` reads as zero. Code and
data share the 1024 words of SRAM. The instruction set
([`spec/ISA.md`](spec/ISA.md); 77 rows in its opcode map) is ordinary
arithmetic, branches and loads, with the timed pin operations, the edge
watcher, the serializers, the CRC and the FIFOs as instructions beside them.
For scale: `fifo_echo.s` is 7 words, `blink.s` is 10, and the USB device is
958, two short of the 960 it can use.
The hardware has line codes and a CRC but no protocol state machine: no
framing, no addressing and no handshakes. The [README](../README.md) has a
block diagram and a timing trace from the RTL.

**Two capabilities to look at first.**

* *A bit rate learned from the bus.* The LIN responder of the worked example
  sets its bit period from the master's sync byte with one subtraction and
  one shift. Its response leaves within 0.02 % of the master's bit time at 16
  rates from 1 to 20.8 kbit/s on the instruction-set simulator and at 4 rates
  on the RTL (`test/system/test_fw_lin.py`, 7 tests; all 7 also pass on the
  gate-level netlist, section 8). The hardware was not designed for LIN: the
  program was written four weeks after the freeze. Untested: a real LIN bus
  and transceiver.
* *Two protocols at once.* `uart_i2c_bridge.s` runs a UART on one hardware
  thread and an I2C controller on the other, with job and reply rings in SRAM
  between them, and needs nothing from the host while it runs. 10 tests drive
  both sides at once on the RTL (`test/system/test_fw_bridge.py`), and all 10
  pass on the gate-level netlist. Behind it is a machine-checked proof that a
  thread's program counter, registers and requests do not depend on what the
  other thread runs (section 6 gives its scope: the core alone, with shared
  memory contents and shared units outside it). The requirements document
  names such a bridge as a use; the program was written after the freeze,
  with no hardware change. Untested: real pads and a real I2C target.

Nothing has run on silicon.

## 2. Closest relatives, and what is different

Tying pin events to a hardware time base is not new, and we do not claim it.

* **XMOS xCORE** ports take a time on I/O: output at a port-counter value, input
  with a timestamp, input conditional on a pin pattern, with hardware
  serializers and several hardware threads per tile. It is the nearest relative.
* **The PRET machines** (Ip and Edwards; Lickly et al.; FlexPRET) add deadline
  and delay-until instructions to thread-interleaved cores with no pipeline
  hazards, the same structure as TEMPO's two-thread barrel.
* **The Parallax Propeller** waits on a global counter held in a register; the
  **Motorola TPU and eTPU** capture and compare on a time base.

The competition post names two others, and asks what we would do differently.
**RP2040 PIO** times I/O by counting instructions (one per divided clock, plus
delay bits); it has no adder and no timestamp, and 32 instructions per block
shared by four state machines. **TI's PRU** is a deterministic 32-bit core that
polls or shifts its pins and reads a separate timer. In both, a program's timing
follows from how many instructions it runs. In TEMPO it does not: the program says when. A timed write or a timed sample
whose time has already passed is carried out at once and sets a flag (`LATE`),
so the program can tell. Two late cases set no flag and are for the program
to check against `TIME`: a serializer started at a time already past works through its overdue bits
one per cycle until it has caught up, and a write that waits in
the two-entry queue behind one with a later time fires after it
([`spec/ISA.md`](spec/ISA.md) 1.5).

What we did not find in any of these, after a search of vendor documents and
the papers ([`RESEARCH.md`](RESEARCH.md) has the sources): the timestamp as a
plain register operand across a whole family of I/O instructions on a core this
small; one instruction that returns an edge's cycle into a register, with a
timeout; serializers that start at a timestamp and whose fractional bit period
firmware rewrites while they run (used for software clock recovery in
`eth10_rx.s` and for the LIN example above); and machine-checked proofs of fixed
instruction cost and thread isolation (section 6 gives their scope). We found no earlier design that combines
them. A larger machine such as xCORE does more; TEMPO's contribution is that
this much fits in 24 tiles and is small enough to check formally.

## 3. Flexibility: new protocols without new hardware

The RTL was signed off as `v0.3-signoff` (`42399f0`) on 2026-09-21.
`git diff v0.3-signoff HEAD -- src info.yaml` is empty, and in `macro/` only a
README has changed. Everything below was written or rewritten afterwards as firmware, loaded
into SRAM at run time. Twelve of the 28 programs existed before the freeze:
blink, the FIFO echo, four fixed-rate UART programs, the trigger, the logic
analyser, and first versions of the SPI controller, the SPI target, the I2C
controller and the WS2812 driver. The table says which rows are new and which
rewrite one of those.

| Date | Firmware | New or rewritten | What it shows |
|---|---|---|---|
| 2026-09-27 | USB 1.1 low-speed device; 10BASE-T transmit and receive; JTAG and SWD masters | new | the two stretch goals and two debug protocols, on the serializers and the CRC unit |
| 2026-09-29 | PS/2 keyboard device, 1-Wire master, CAN 2.0A node | new | open-drain timing, watcher-timed slots, a software CAN bit engine on one thread with the frame builder on the other |
| 2026-10-14 | clock recovery for 10BASE-T receive | new, in the receiver of 2026-09-27 | a software tracking loop trims the serializer period to follow an independently clocked sender |
| 2026-10-15 | SPI controller and SPI target; I2C controller, now also at 400 kHz and 1 MHz | rewritten | a target that follows chip select; a controller that buffers the whole frame, so the clock never waits for the host (the first version corrupted data at some rates); I2C at three rates, with repeated START |
| 2026-10-15 | an nRF24L01-style SPI register device; a 24C02-style I2C EEPROM target | new | two specific third-party parts emulated; the I2C target role |
| 2026-10-18 | UART at any baud rate; UART-to-I2C bridge; LIN responder | new | the bit rate as data (300 baud to 1 Mbaud from one image); two protocols at once; a bit rate learned from the bus |
| 2026-10-19 | WS2812 driver | rewritten | every edge a timed write inside the datasheet windows |
| 2026-11-10 | SENT (SAE J2716) transmitter; DMX512-A transmitter | new | pulse widths and gaps set by the host to the clock cycle |
| 2026-11-12 | SENT receiver | new | the edge watcher as an input: 215 words, the tick learnt from each frame |

Stated plainly: the hardware was designed knowing the competition's list.
USB, 10BASE-T, JTAG, SWD, PS/2, 1-Wire, CAN and WS2812 are named in the
requirements document, written six days before the freeze; the differential,
Manchester, CRC and open-drain features exist because of them.
What the table shows is that none of them needed a hardware change, and that
LIN, SENT (both directions), DMX512, the two emulated parts, the I2C target role and the clock
recovery were not on that list (an SPI target was). Two qualifications, both
in [`PROTOCOLS.md`](PROTOCOLS.md) section 1: the project's research notes of
2026-09-16 named SENT and DMX512 as candidates, and the requirements document
names a UART-to-I2C bridge as a use. LIN is in none of the design documents. Where the hardware did limit us: SPI read data reaches clk/6 as
controller and clk/8 as target, not the clk/4 we aimed for (the input
synchronizer path costs three cycles).

### Try it: edit a program, run it, load it

A protocol is one assembly file. [`spec/PROGRAMMING.md`](spec/PROGRAMMING.md)
is the guide to writing one: the time cursor, anchoring on an observed edge,
when to use a serializer, open-drain buses, two threads. The path from an edit
to the pins, with the tools of section 10 installed:

```bash
mkdir -p build
# blink.s toggles pin 10 every 1000 cycles; make it pin 11 every 250
sed 's/1000/250/g; s/PIN_UO2/PIN_UO3/g' fw/examples/blink.s > build/myblink.s
python -m tools.tempo.asm build/myblink.s -o build/myblink.bin
python -m tools.tempo.iss build/myblink.bin --pin-log | grep 'pin=11'
```

The simulator prints the pad edges with their cycles: `t=34 pin=11 val=1`,
`t=284 pin=11 val=0`, and so on every 250 cycles. The same image runs on the
RTL. `test_fw_blink` in `test/system/test_firmware.py` is fifteen lines: it
boots the chip, loads the program through the SPI port, runs thread 0 and
checks every gap between edges.
`make -C test COCOTB_TEST_MODULES=test_firmware COCOTB_TESTCASE=test_fw_blink`
runs it in a few seconds. A copy of it is the test of your program once three
things are changed: the file it loads (put yours in `fw/examples/`), the pin it
watches (it watches pin 10, and the edit above moved the output to pin 11) and
the gap it expects.

On a board the host does what that test does. `tools/tempo/rp2040_host.py`
(MicroPython, for the Tiny Tapeout demo board) has `boot()`, `load_bin()`,
`set_pc1()` and `run()`; [`info.md`](info.md) gives the steps and the raw SPI
commands ("Quick check" and "On the Tiny Tapeout demo board"), and
[`spec/HOST.md`](spec/HOST.md) section 3 the boot sequence. The driver has run
against the RTL in simulation and never on a board.

A new protocol usually starts from the nearest example: `lin_node.s` for a bus
whose rate must be measured, `sent_rx.s` for pulse widths, `dmx512_tx.s` for
gaps set to the cycle, `uart_i2c_bridge.s` for two protocols at once.

## 4. Protocols demonstrated

Each is real firmware on the RTL, checked against a Python model of the other
end of the wire (a "peer model") that was written from the standard, where
there is one and it could be read, and not from the firmware; the exceptions
are named below the table. [`PROTOCOLS.md`](PROTOCOLS.md) has rates, pins, test counts
and the known gaps for each.

| Protocol | Roles and rates (50 MHz) | RTL tests |
|---|---|---|
| UART | TX, RX, two-thread echo at 115200; any rate from 300 baud (9600 on the RTL) to 1 Mbaud, six frame formats | 4 + 11 |
| SPI | controller, modes 0-3, to clk/6 (8.33 MHz); target to clk/8; a register device | 7 + 1 |
| I2C | controller at 100 kHz, 400 kHz, 1 MHz, clock stretching; EEPROM target at 100 and 400 kHz | 5 + 1 |
| UART-to-I2C bridge | both at once, one per thread | 10 |
| USB 1.1 low speed | device, enumeration on endpoint 0, 1.5 Mb/s, a NAK on endpoint 1 | 11 |
| 10BASE-T | transmit; receive with link integrity and clock recovery, 10 Mb/s | 8 |
| JTAG, SWD | masters (debug probes) | 15 |
| PS/2, 1-Wire, CAN 2.0A | keyboard device; bus master; node at 500 kbit/s | 3, 10, 9 |
| LIN 2.x | responder, bit rate learned, 952 bit/s to 20.8 kbit/s | 7 |
| WS2812, DMX512-A | transmitters | 10, 6 |
| SENT | transmitter; receiver (2026-11-12) | 7, 4 |
| Trigger, logic analyser | a pulse placed from an edge's timestamp; two-channel capture | 3 |
| Blink, FIFO echo | the two smallest programs | 2 |

That is 134 tests in 16 modules. The peer models have 3,984 tests of their own
that need no simulator, including runs of the firmware on the instruction-set
simulator; 2,944 are the per-push set (47 of them, the decoder checks of
section 6, skip in CI). The largest gaps, in one place: no real
device was ever connected; USB transmit packets are encoded and CRC'd by a host
tool at build time, while receive is done on the chip, because an on-chip
encoder needs at least 970 words and 960 are available
([`PROTOCOLS.md`](PROTOCOLS.md) has the sum); DMX512 is transmit-only; the
SENT and DMX512 models are built from secondary sources because the standards
are sold; 300 baud is shown on the simulator only.

### What runs on the chip, and what the host does

The host is whatever drives the SPI port. It loads the program and starts the
threads; after that it passes data through two FIFOs or reads and writes the
SRAM. In every program the chip does the bit timing, the framing and the
protocol's checks while it runs, and the host supplies payload and settings.
One piece of protocol work is done off the chip: USB transmit encoding.

| Protocol | On the chip | From or to the host |
|---|---|---|
| UART | start and stop bits, parity, sampling, bit timing | bytes through the FIFOs; for `uart_baud.s` one word first, with the bit period and frame format |
| SPI controller | SCK, chip select and shifting of a whole buffered frame | a descriptor (length, mode, clock period) and the bytes to send; the received bytes |
| SPI target, register device | chip-select handling, MISO drive; for the register device, the command decode | mailbox buffers and the register file, in SRAM; one FIFO word per frame |
| I2C controller | START, STOP, repeated START, ACK and NACK, clock stretching, timing at the pad | a descriptor per transfer (address, rate, length) and its data; read bytes and a status word |
| I2C EEPROM target | address match, ACK, address pointer, page write, sequential read | the 256 bytes in SRAM, the bus address and the write time; one FIFO word per transaction |
| UART-to-I2C bridge | both protocols, and the command protocol between them | nothing while it runs: commands arrive over the UART |
| USB low-speed device | finding SYNC, NRZI decode, destuffing, CRC5 and CRC16 checks, handshakes, the control-transfer state machine | **transmit packets are encoded off the chip**: `tools/tempo/usb_pktgen.py` does NRZI, bit stuffing and CRC16 at build time and the records sit in the image; counters are readable over SPI |
| 10BASE-T | link pulses, Manchester coding, IP and UDP checksums and the FCS on transmit; link integrity, clock recovery and the FCS check on receive | a command to send the frame, whose contents are fixed in the image; link and frame events through the FIFO, the frame's first 60 bytes and its length in SRAM |
| JTAG, SWD | TAP sequencing, turnarounds, parity, WAIT retries | one command word per operation (reset, scan, discover; a DP or AP read or write); JTAG scan data in SRAM |
| PS/2 keyboard | frames, parity, inhibit handling, the answers to the PC's commands | key events |
| 1-Wire master | reset and presence, time slots, the ROM search, CRC-8 | commands (read ROM, search, convert, read scratchpad) and their results |
| CAN node | bit timing, resynchronisation, stuffing, CRC-15, arbitration, ACK, error frames | frames to send; received frames and completions |
| LIN responder | break detection, rate measurement, identifier parity, checksums, the response | a frame table in SRAM; the master role and the sleep state are left to the host |
| WS2812 | every pulse edge and the latch gap | one 24-bit colour word per LED |
| SENT | pulse timing and the CRC nibble on transmit; tick learning, decoding and the CRC check on receive | one word per message and five configuration words on transmit; the nominal tick, and one word per received event |
| DMX512 | BREAK, the marks and every bit cell | the universe (1 to 512 slots) in SRAM, the gap lengths, send and stop commands |
| Trigger, logic analyser | the byte match and the pulse; a timestamp for every edge | pattern, offset and width; the analyser's protocol decoders run on the host (`tools/tempo/la.py`) |

[`../fw/README.md`](../fw/README.md) gives the host protocol of each program in
a line or two, and each file's header gives it in full.

## 5. Timing envelope

What the timed instructions can and cannot do, measured on the instruction-set
simulator (rows marked RTL were repeated on the RTL and agreed). The last
column names the test or the text behind each row; three rows were measured
with programs that were not kept, and say so. One cycle is
20 ns. Pads are ideal in simulation: Tiny Tapeout estimates about 10 ns of
round trip through pads and mux (quoted in the
[competition FAQ](https://blog.janestreet.com/protocol-emulator-asic-competition/#faq),
which adds that no CMOS5L silicon exists yet to measure), and that is not
modelled.

| Quantity | Value | Where it is checked |
|---|---|---|
| Earliest on-time stamp | one cycle after the cycle the write executes; the pad shows a write one cycle after its stamp. A stamp already reached is carried out at once and sets `LATE`. A late serializer start and a write queued behind a later one are not flagged (section 2) | [`spec/ISA.md`](spec/ISA.md) 4.5; on the RTL `test/unit/tio/test_late.py`; on the simulator `tools/tempo/tests/test_iss_errata_v015.py` |
| Timed-write queue | 2 entries per thread; a third write waits | `test/unit/tio/test_outt.py` (RTL) |
| Edges on an exact grid, one thread | one every 5 cycles (100 ns) indefinitely; every 4 cycles in bursts | measured on the simulator on 2026-11-11 with programs that were not committed; [`STATUS.md`](STATUS.md) records the 5-cycle figure |
| Same, two threads on one pin | one every 3 cycles (60 ns) | the same measurement |
| Serializer bit period | 2.0 cycles accepted in simulation (25 Mb/s); the firmware demonstrates 5 cycles (10 Mb/s) | [`spec/ISA.md`](spec/ISA.md) 4.7 (the contract is 2.0 cycles or more); `eth10_tx.s` |
| Input edge to its timestamp | 2 cycles (RTL) | cases `pad_*` of `tools/tempo/tests/errata_v015.py`, run on the simulator by `tools/tempo/tests/test_iss_errata_v015.py` and on the RTL by `test/system/test_errata_v015.py` (the manual `tempo-slow` workflow) |
| Input edge to a scheduled response | 10 cycles (200 ns), with no jitter, because the response is placed from the timestamp and not from when the thread woke (RTL) | the same cases with a response 7 cycles after the stamp (`pad_60_k7`, `pad_61_k7`): 2 + 7 + 1 |
| Two edges both timestamped | 3 cycles apart or more; one pending event per thread | cases `two_*` of the same file, simulator and RTL |
| Timed sampling | one sample every 7 cycles from one thread | measured on the simulator; the program was not committed |
| Time base | `TIME` wraps after 85.9 s; a stamp may lie up to 42.9 s ahead | 2^32 and 2^31 cycles of 20 ns; [`spec/ISA.md`](spec/ISA.md) 1.5 |
| Effect of the other thread | none on any number above (RTL for the response latency). A host memory access that has waited 16 cycles takes one slot from a thread, the one documented exception | the fixed-cost and isolation proofs of section 6; [`spec/ISA.md`](spec/ISA.md) 1.3 for the exception |

These are limits of the loops we wrote, not proof that nothing faster exists.

## 6. How it was verified

The specification came first, and two readings of it were made to agree: the
RTL, and a cycle-accurate instruction-set simulator written by a different
agent. Most behaviour is checked by more than one layer; section 8 lists what
rests on one layer only.

| Layer | What | Result | Evidence; to rerun |
|---|---|---|---|
| Unit tests | each block alone, cocotb | 212 | `test/unit/`; `make unit` |
| System tests | the chip through its SPI port | 6, also on the gate-level netlist in CI | `test/system/test_system.py`; `make -C test` |
| Firmware against peer models | section 4 | 134 on the RTL; most modules also by hand on the gate-level netlist | `test/system/test_fw_*.py` and [`PROTOCOLS.md`](PROTOCOLS.md) sections 3 and 5; `make -C test COCOTB_TEST_MODULES=test_fw_lin` for one module |
| Simulator against RTL | constrained-random two-thread programs, every pad edge compared | 272 seeds with 35,434 pad edges identical; then 1,200,000 programs against three gate-level netlists | [`spec/VERIFICATION.md`](spec/VERIFICATION.md) sections 3 and 8; `make -C test COCOTB_TEST_MODULES=cosim.test_cosim COSIM_SEEDS=24`; [`../lanes/README.md`](../lanes/README.md) for the gate-level sweeps |
| Formal | table below | all pass; 17 tasks run on every push | [`../formal/README.md`](../formal/README.md); `formal/run_fast.sh` |
| Planted faults in the RTL, by hand | 46 hand-written faults, every suite run on each | 45 of 45 non-equivalent faults caught; the initial run caught 88 % and the gaps it showed were closed | [`MUTATION.md`](MUTATION.md); `test/mutation/campaign.py` |
| Planted faults in the RTL, generated | two lists of 96 faults drawn mechanically from the Verilog text, each fixed before any run | 78 of 96 killed on the second list with no test added; the four results are in the table below | [`MUTATION.md`](MUTATION.md), "Generated faults" and "Second draw"; `test/mutation/generate.py` |
| Planted faults in firmware and models | text faults that a named check must catch; since 2026-11-12 a crash of the test does not count as a catch | 483 in firmware, 101 in models, all caught | [`PROTOCOLS.md`](PROTOCOLS.md) section 3 has the count per protocol; `python -m pytest test/tempo_tb/tests -q` |
| Third-party decoders | sigrok decoders judge simulator traces of 13 example groups | 41 checks pass; run locally, not in CI | [`SIGROK.md`](SIGROK.md); `python scripts/sigrok_check.py` |
| Layout | Tiny Tapeout precheck; a second LVS by the owner's own extractor (section 7) | precheck passes on the shuttle's flow; 62,262 of 62,262 placements match | the `gds` workflow; section 9 and [`PRECHECK.md`](PRECHECK.md) |

The generated faults, in full. A list is drawn by a script from the Verilog
text and fixed before any test runs on it. The first row is the one to quote: a list drawn after the tests were written,
run with none added. 13 of its 96 faults repeat faults of the first list, for
which tests had by then been written; without those 13 it is 67 of 83 killed
(80.7 %), and 67 of the 76 not proven equivalent (88.2 %).

| List of 96 generated faults | Tests | Killed, of 96 | Killed, of those not proven equivalent |
|---|---|---|---|
| second, drawn 2026-11-15 | as they stood | 78 (81.2 %) | 78 of 88 (88.6 %) |
| second | after 5 tests written for its survivors | 83 (86.5 %) | 83 of 88 (94.3 %) |
| first, drawn 2026-11-12 | as they stood | 69 (71.9 %) | 69 of 85 (81.2 %) |
| first | after tests for 13 of the 16 gaps it showed | 82 (85.4 %) | 82 of 85 (96.5 %) |

The 3 gaps of the first list that have no test are reset values the
specification does not define ([`MUTATION.md`](MUTATION.md)).

The decoders (sigrok, written by others) found one firmware defect on
2026-11-12: after a longer scan, `jtag_probe.s` left the TAPs in Capture-IR, not
Run-Test/Idle. It was a real gap in our own tests, which never checked the TAP
state after such a scan. One instruction fixes it, and a test that failed on the
RTL before the fix pins it. [`SIGROK.md`](SIGROK.md) has the method and four
decoder limits, each reproduced without TEMPO.

The simulator-versus-RTL comparison ran in two rounds. The first, in the
project's first days while the RTL was still being written, found two
problems of the test set-up, not of either model: simulation memory that
started undefined, and a one-cycle phase between `TIME` and the host's start
command. They were handled in the simulation memory model and the program
generator ([`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 7). The
second round recorded 26 differences, all of them after the Verilog last changed (2026-09-16). None led to an RTL change. In the 14
of 2026-09-17 the RTL followed the specification and the simulator did not.
The gate-level sweeps and the reviews of their findings added 12 more: 4 on
2026-09-18 and 8 on 2026-09-24 and 2026-09-25, after the layout was signed off,
when an RTL fix would have meant a new signoff. Across the 26 the simulator was
corrected in 25 and the specification's text in at least 16; four RTL corners
are written down and left as they are, one of them a reserved configuration
([`spec/VERIFICATION.md`](spec/VERIFICATION.md) section 8 has the table). For
the later entries an RTL fix was not on the table, so the 26 do not show that
the RTL has no defect.

| Proof | Method | Holds within |
|---|---|---|
| Memory arbiter | k-induction | a host that keeps requesting until granted |
| FIFO level, flags and ordering | k-induction, 18 of 18 covers | depth 4, widths 8 and 32 |
| A timed write changes its pins in exactly its cycle | k-induction, 12 of 12 covers | one write, thread 0, no restart of `TIME`; queue order is unit-tested, not proven |
| Each instruction against a model written from the specification | bounded, 21 of 21 covers | 30 cycles from reset |
| Fixed instruction cost, whatever the other thread runs | k-induction and PDR, 30 of 30 covers | memory port granted, units not stalling, not a thread's first instruction |
| Thread isolation: a thread's PC, registers and requests do not depend on the other thread | k-induction and PDR | the core alone; shared memory contents and shared units are outside it |
| Edge watcher, both threads | k-induction in two formulations and PDR, 66, 69 and 92 covers | only a reset in the first cycle is assumed |

All are proofs of the RTL, not of the netlist. k-induction shows that a
property holds for the first k cycles after reset, and that any k consecutive
cycles in which it holds are followed by one in which it holds. PDR
(property-directed reachability) proves the same kind of property by finding
the supporting invariants itself. Induction and PDR results hold for a run of any length; a bounded proof holds for the stated number of cycles.
A cover is a reachability check: it shows that the proof's assumptions still
allow the case of interest, so that the proof is not true only because nothing
can happen. [`../formal/README.md`](../formal/README.md) lists every task and
what the proofs leave out.

## 7. Techniques worth a look

* **Faults planted in the proofs and the models, not only in the RTL.** Every
  proof is run against scratch copies of the RTL with a fault planted (124 for
  the watcher), and must fail where expected. Every peer model and firmware
  suite has its own planted faults. This finds a check that cannot fail.
* **Gate-level co-simulation in lanes** ([`../lanes/README.md`](../lanes/README.md)):
  the netlist is compiled once to array operations, and thousands of random
  programs run side by side, each compared with the simulator. It found the last
  dozen of the 26 differences.
* **A second LVS by a separate extractor.** RETRACE
  (<https://github.com/elementalcollision/retrace>) is a GDS reverse-engineering
  toolchain by the same owner, in its own public repository. Its extractor is
  independent of the Magic and Netgen flow that signed the layout off; it was
  not written by a third party. The `gds` workflow runs it on the committed
  layout, and its tests plant six faults in a copy of the layout and require
  each to be reported where it was planted.
* **An outside review before submission** by a model that had not worked on the
  project ([`AI_USAGE.md`](AI_USAGE.md)). Of its 39 points, the main one was that
  the signed-off layout had never been run through the shuttle's flow. Its open
  items were closed or answered by 2026-11-12 ([`STATUS.md`](STATUS.md)).

## 8. Limits

* **Simulation only.** Every protocol is shown against a model this project
  wrote, not a real host, bus or device. The models are independent of the
  firmware, not of us. Decoders written by others now
  agree with the simulator traces of 13 example groups: framing and content
  only, run locally, none for SENT or 10BASE-T.
* **No electrical model.** Pad delay and slew, thresholds, 5 V levels,
  transceivers and termination are outside simulation. 10 Mb/s Manchester is a
  20 MHz edge rate, near what the pads are estimated to carry.
* **Common-mode risk.** Every agent was a Claude model. Separate sessions reduce
  shared mistakes; they do not make them independent. The checks that do not
  rest on a model's judgement carry the weight: proofs, gate-level runs, planted
  faults, the foundry DRC, the third-party decoders.
* **One layer only.** UART at 300 baud is shown on the simulator, not the RTL
  (9600 baud is the slowest RTL rate). The points at which the SENT and DMX512
  transmitters read their configuration are measured on the simulator only.
  10BASE-T receive from a sender with its own clock is tested on the RTL at
  four points (72 bytes at -600 and +500 ppm, 1518 bytes at +200 and -200 ppm;
  `test_fw_eth10_rx_independent_clock`); the sweep over offsets from -700 to
  +500 ppm, phases and frame lengths is on the simulator only. The rules for the `LATE` flag are pinned by unit tests and
  have no proof; nor has the order of the timed-write queue.
* **Gate level is partial.** CI runs the 6 system tests there. The firmware
  modules were run by hand on the same netlist, except the SENT transmitter,
  DMX512, 7 of the 10 1-Wire tests and the demo-board host driver. These runs
  were made by hand and are not repeated on every push. The USB and JTAG programs changed on 2026-11-12,
  after most of their gate-level runs; their 10 and 5 older tests were run
  again on 2026-12-27 on the programs as they are, and pass. Every gate-level
  result quoted here is for the program as it is in the repository: each was
  either run after the program's last change or is for an image that
  assembles to the same bytes today ([`PROTOCOLS.md`](PROTOCOLS.md),
  section 5; [`STATUS.md`](STATUS.md), the two gate-level sections).
* **The planted faults are ours.** 46 hand-written faults are not a random
  sample, and the co-simulation and system tests alone each catch only 7 of 45.
  The mechanical list initially gave 71.9 %; 85.4 % is after tests for its survivors. Two gaps were structurally invisible: Manchester tests moved the pin exactly on the sample cycles, and a core fault needed the host to win memory on a load's write-back cycle, which never happened.
* **The host port's read timing differs from its specification.** The port
  was specified to change MISO on the falling clock edge. As built it changes
  MISO about three core clocks after each rising edge, so a host must sample
  at or before the rising edge; a host that samples later reads every bit one
  position late. The test host and the demo-board driver sample that way.
  Found on 2026-10-17, after the freeze, and recorded as an erratum, not
  changed in the hardware ([`spec/HOST.md`](spec/HOST.md)).
* **Not an FPGA design.** It needs 10,543 logic cells; the iCE40UP5K has 5,280.
* **Tile size.** The rules say to set 8x4; the entry is 6x4. The organisers
  have answered that a 6x4 entry is accepted as it is and that 8x4 is the maximum, not a requirement (reply received by 2026-11-19; [`COMPETITION.md`](COMPETITION.md)).
  The rules page also says that each winner takes a full 8x4 slot and that
  designs which make the most of the area will be favoured (page read
  2026-12-27). TEMPO uses 24 of the 32 tiles. Why 6x4: it is the size the
  design was specified for ([`prd/PRD.md`](prd/PRD.md), goal G3) and signed
  off on (2026-09-21), seven weeks before the organisers confirmed 8x4 on
  2026-11-09. Moving to 8x4 would be a new floorplan and a full re-signoff,
  with no RTL change waiting to use the extra tiles, and two trial runs of
  the hardening on the shuttle's current tools failed (one in placement, one
  on setup timing; section 9). The entry keeps the layout whose checks are on
  record and leaves eight tiles unused.

## 9. The layout

**One run.** The committed layout comes from one run of Tiny Tapeout's
LibreLane flow: `gds` workflow run 35644092696 of 2026-09-21, at `42399f0`,
tagged `v0.3-signoff`. It used `TinyTapeout/tt-gds-action@ihp-cmos5l` at
`3412659`, LibreLane 3.1.0.dev3 and IHP-Open-PDK `2bbec755`. Nothing in its output was edited by hand: unpacked, the GDS, LEF and netlist
in [`gds/`](../gds/README.md) are byte for byte the files of the run's
submission artifact, and the routed DEF is from the same run; all four have
checksums. GitHub has since expired
that run's logs and artifacts; the six artifact zips are attached to the
[`v0.3-signoff` release](https://github.com/elementalcollision/tempo/releases/tag/v0.3-signoff)
(since 2026-12-27 the submission zip there is a copy without the `docs/`
folder it was made with; its other entries are unchanged, and the release
notes give both checksums).

**Result.** 62,262 cells at 71 % utilisation. The flow was run with a 17 ns
clock (`CLOCK_PERIOD` in `src/config.json`) to leave margin. The chip is
specified at 50 MHz, 20 ns, where the slow corner has +3.59 ns of setup slack;
hold is met in every corner ([`spec/AREA.md`](spec/AREA.md), "Adopted:
v0.3-signoff").

**Why the layout is committed and not rebuilt in CI.** The flow took 2 h 21 min
on the 12-core machine of that run. On GitHub's 2-core hosted runner it was
cancelled at the six-hour limit (run 35144218577, 2026-09-16), and for the
4-core runner a public repository gets, our projection is 5 to 5.5 hours, too
close to the limit to rely on ([`spec/AREA.md`](spec/AREA.md)). The repository
therefore follows the route the competition FAQ gives for such designs: the
`gds` workflow takes the files in `gds/`, packages them with Tiny Tapeout's
custom GDS action and runs the shuttle's precheck, the six system tests on the
gate-level netlist and the second LVS, on GitHub-hosted runners. It passed on
`main` on 2026-11-11 (run 42974372964) and again on 2026-12-27 (run
52095052752) against the action and the precheck as they were on that day; a
run on the submitted commit goes with the submission
([`PRECHECK.md`](PRECHECK.md) has the history). The README's "Quick start"
has the command that hardens it again. Two trial runs of the newer upstream
flow on 2026-11-09 did not produce a layout (the first failed in placement
after LibreLane's default synthesis strategy changed; the second, with the old
strategy, failed setup timing at 17 ns), which is why the signed-off layout is
the one submitted ([`STATUS.md`](STATUS.md), "Organisers' update and the
official flow").

**The SRAM macro's power straps.** Tiny Tapeout reserves the top metal on this
process, so the foundry macro's Metal4 power straps cannot be reached from
above. One script, `macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/extend_pdn.py`,
lengthens the straps in the macro's GDS and LEF together: 19 um above the macro
and 27 um below it for VDD! and VSS!, and above only for VDDARRAY!. A
Metal2/Metal3 ring (`src/pdn_cfg.tcl`) connects to them by vias, and no power
stripe runs over the macro. This is in place of the template's
`ExtendPowerStripes` step, after the approach of Liamolucko/ttihp0p4-sram-test.
Running that script is the one manual step on an input to the flow; the
macro's [README](../macro/RM_IHPSG13_1P_1024x32_c2_bm_bist/README.md) has the
recipe and the checksums. What checks the result:

* The flow's own LVS (Netgen): "Circuits match uniquely", 35,713 devices and
  35,648 nets on each side, with the macro as a black box
  (`runs/wokwi/66-netgen-lvs/reports/lvs.netgen.rpt` in
  `v0.3-signoff_GDS_logs.zip` of the release).
* The second LVS (RETRACE): 62,262 of 62,262 placements match, no net is
  undriven or driven twice, and the supplies are not shorted. Neither LVS looks
  inside the SRAM.
* The flow's IR-drop report: all shapes of VPWR and of VGND are connected, and
  the worst drop is 1.40 mV on VPWR and 1.16 mV on VGND (typical corner, 17 ns
  clock; `runs/wokwi/58-openroad-irdropreport/irdrop.rpt` in
  `v0.3-signoff_GDS_logs.zip` of the release).
* The organisers answered that the macro with its modified views is accepted
  and that the shuttle uses the GDS as submitted (reply received by
  2026-11-20; [`COMPETITION.md`](COMPETITION.md)).

**DRC.** The sign-off DRC is KLayout with the foundry's SG13CMOS5L deck, run by
the precheck; it passes. The flow's Magic DRC step is switched off
(`RUN_MAGIC_DRC` in `src/config.json`): on an earlier layout Magic's deck for
this process reported 177,215 errors, which the flow was already set to ignore,
and the step took 29 minutes ([`spec/AREA.md`](spec/AREA.md)). The tree does
not record where those errors were. The other departures from the flow's
defaults (65 % placement density, placement halos round the macro, repair
steps after global routing, wire RC values) are commented one by one in
`src/config.json`.

## 10. Reproduce it

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh
mkdir -p build && python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log        # the exact pad edges, no simulator needed
python -m pytest tools/tempo/tests -q                      # toolchain, 1,392 tests, seconds
make unit                                                  # 212 unit tests (needs Icarus Verilog)
make -C test COCOTB_TEST_MODULES=test_fw_lin               # one protocol on the RTL (about 20 min under Icarus)
formal/run_fast.sh                                         # the fast proofs (needs the OSS CAD Suite)
```

The README lists the prerequisites and the other suites, and one thing to
know on Linux (cocotb has to run on the system's Icarus, not the OSS CAD
Suite's; `scripts/env.sh` sees to it). The lines were run from a fresh clone on a new Linux machine on
2026-12-27; with the README's prerequisites every count matched.

## 11. AI tools

Claude models built TEMPO under one human, Dave Graham, who set the
architecture and scope and made every sign-off and merge decision. The agents
wrote the specification drafts, RTL, simulator, firmware, tests, proofs and this
page; every commit names the models. [`AI_USAGE.md`](AI_USAGE.md) says what was
delegated, what the human reviewed, how independence was kept, and where the
agents were wrong.
