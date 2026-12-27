# TEMPO — Product Requirements Document

> **Record.** The requirements document, first written on 2026-09-15 before the first implementation and amended with dated notes until 2026-11-19. It is kept as the plan the design is measured against. What was built is described in [`../spec/ISA.md`](../spec/ISA.md) and [`../WRITEUP.md`](../WRITEUP.md), whose section 8 lists the limits.

**Project:** TEMPO, a timed-I/O protocol emulator ASIC
**Competition:** Jane Street Protocol Emulator ASIC Competition
(https://blog.janestreet.com/protocol-emulator-asic-competition/)
**Process / vehicle:** IHP SG13CMOS5L (130 nm) via Tiny Tapeout, 6x4 tiles
**Deadline:** design submission 2027-01-18, 23:59 AoE (organisers' reply received by 2026-11-19); target shuttle March 2027 CMOS5L
**Status:** v0.1 — architecture frozen for first implementation pass (2026-09-15)
**License:** Apache-2.0 (open source)

---

## 1. Problem statement (from the brief)

Jane Street asks for "an open-source, general-purpose protocol emulator ASIC":
a tiny CPU whose instruction set is designed for reading pins, writing pins,
counting cycles and hitting timing precisely enough that real hardware
protocols can be implemented in firmware rather than fixed logic. The chip
must remain reprogrammable for protocols invented after fabrication. Judges
weigh novelty of the design *and* of the verification methodology (formal,
constrained random, AI-assisted). The stated inspirations are the RP2040 PIO
state machines and the TI Sitara PRU cores, with the explicit prompt
"consider what you'd do differently".

Required protocols: UART, SPI, I2C. Stretch: low-speed USB (1.5 Mb/s) and
10 Mbit Ethernet. Also interesting: JTAG, SWD, PS/2, CAN.

## 2. Hard constraints (verified against the template and PDK on 2026-09-15)

| Constraint | Value | Source |
|---|---|---|
| Die area | 6x4 tiles = 1289.28 x 710.64 um (0.916 mm^2) | tt-support-tools `tech/ihp-sg13cmos5l/tile_sizes.yaml` |
| Logic budget | ~1K cells/tile => ~24K cells nominal | competition blog |
| I/O | 8 in (`ui_in`), 8 out (`uo_out`), 8 bidir (`uio`, per-pin OE), `clk`, `rst_n` | TT template |
| Clock | external, up to ~50-66 MHz; template default 20 ns period | TT specs/FAQ, `src/config.json` |
| Std cells | `sg13cmos5l_stdcell` (84 cells; DFF ~49-53 um^2, NAND2 7.3 um^2) | PDK liberty |
| SRAM | IHP `RM_IHPSG13_1P_*` macros available in CMOS5L PDK (symlink to sg13g2 SRAM); 1024x32 = 416.64 x 336.46 um (140,183 um^2, 15% of die) | PDK `libs.ref/sg13cmos5l_sram` |
| Flow | LibreLane 3.1.0.dev3 via `tt-gds-action@ihp-cmos5l`; PDK pinned to IHP-Open-PDK `2bbec755` | tt-gds-action |
| Verification CI | cocotb 2.0.1 + Icarus 13; gate-level sim on `nl` netlist | TT template |
| Top module | `tt_um_<github user>_<name>`; here `tt_um_elementalcollision_tempo` | TT rules |

## 3. Product thesis: "time is an operand"

Bit-banging fails in two ways: (a) jitter — branches and loads make edge
timing depend on the code path, and (b) attention — a core busy waiting for
one edge cannot service anything else. PIO attacks (a) with a rigid
one-instruction-per-cycle machine and side-set, and (b) with four tiny state
machines. PRU attacks (a) with a deterministic single-cycle RISC and leaves (b)
to the programmer. Both make the *program counter* the timing reference.

TEMPO makes the **timebase** the reference instead. Every pin operation may
carry a 32-bit timestamp, and dedicated hardware honours it to the cycle,
independently of when the instruction happened to issue:

* `OUTT rs, rt, mask` — drive pins to `rs` under `mask` *at TIME == rt*.
* `INT rd, rs` — sample all pins *at TIME == rs*, return them in `rd`.
* `WAITE rd` — wait for a watched edge; `rd` receives the cycle-exact
  timestamp at which the edge occurred, even if the thread woke later.
* `WAITT rs, imm` — sleep until `TIME >= rs + imm`.
* Serializer units are *anchored* to a timestamp (`SSTART unit, t0`), so bit
  k of a word is driven or sampled at exactly `t0 + k*period` with a 24.8
  fixed-point period.

Because timing is enforced by hardware, the CPU can be a simple, slow,
verifiable machine, and it can *run ahead of the wire*. That in turn makes a
**2-way barrel-threaded core** attractive: two hardware threads alternate
cycles, so there are no pipeline hazards at all (each thread's instruction
fully completes before its next one issues), every instruction has a fixed
cost, and two protocols (or TX and RX of one protocol) run concurrently with
zero interference. The same trick gives determinism that PRU buys with
silicon and PIO buys with rigidity.

What we consciously do differently from PIO/PRU:

| Aspect | PIO | PRU | TEMPO |
|---|---|---|---|
| Timing reference | instruction stream + delay bits | instruction count | 32-bit timebase; timestamped pin ops |
| Concurrency | 4 SMs, 32 shared instructions | 2 full cores | 2 barrel threads, 1024-word shared SRAM |
| ALU | none (jmp-on-decrement only) | full 32-bit | small 32-bit RISC (add/sub/logic/shift/bitfield) |
| Edge capture | WAIT pin | poll R31 | persistent watcher with timestamp + timeout |
| Serialization | OSR/ISR + autopush/pull | software | 2 anchored serializers, NRZ/NRZI/Manchester, differential, ext-clock |
| CRC | software on host | software | per-thread programmable CRC (up to 32-bit, 8 bits/step) |
| Host interface | AHB FIFOs/DMA | shared memory | SPI slave with memory/CSR/FIFO commands |

## 4. Goals and non-goals

### Goals (v1.0, tape-out)
G1. Implement UART (TX and RX, 300 baud to 1 Mbaud), SPI master and slave
    (mode 0-3, up to clk/4), and I2C master (100/400 kHz, clock stretching,
    ACK/NACK, repeated start) entirely in firmware, with cocotb-verified
    reference programs.
    Measured in simulation (ISS and RTL), 2026-10: I2C controller at 100 kHz (99.4), 400 kHz (400.0,
    low/high 1.4/1.1 us) and 1 MHz with UM10204 Rev 7 Table 11 met at the pad, repeated START, clock
    stretching; I2C target (24C02-style EEPROM) at 100 and 400 kHz, exact chip-to-chip to 820 kHz;
    electrical Fm/Fm+ (rise time, 50 ns spike filter, sink current) not modelled.
    Measured in simulation (ISS and RTL), 2026-10: SPI master full duplex to
    clk/6, target to clk/8 (5 MHz recommended); clk/4 not reached for read data
    (3-cycle SCK-to-MISO path).
    Measured in simulation, 2026-10-18 (`fw/examples/uart_baud.s`, baud rate and
    frame format chosen by the host with the first H2C word): the transmitter's
    pad edges lie exactly on the 24.8 fixed-point grid from 9600 baud to
    1 Mbaud on the RTL (9600, 115200, 921600, 1 Mbaud) and on the ISS (nine
    rates, and 300 baud), fractional periods included (9600 baud = 5208.33
    clocks); the receiver is exact from 25 clocks per bit (2 Mbaud; 37 clocks with
    parity), takes a sender within -4.0 % .. +5.6 % of the programmed rate at
    1 Mbaud (8N1, gapless), and handles 8N1, 8N2, 8E1, 8O1, 8E2 and 8O2. 300 baud
    is proven on the ISS only. The fixed 115200 programs are unchanged.
G2. Deterministic timing: any output edge scheduled with a timestamp lands on
    the pad in the specified clock cycle (formally verified on the RTL).
G3. Fit in 6x4 tiles with margin (<= 70% of the logic area after the SRAM),
    close timing at 50 MHz (20 ns) on the slow corner, pass TT precheck and
    gate-level simulation.
G4. Reprogrammable after fabrication: programs loaded over the host SPI port
    into on-chip SRAM; no protocol knowledge in hardware.
G5. Verification that is itself a showcase: ISS-vs-RTL constrained-random
    co-simulation, SymbiYosys properties for the timing contract, the host
    port and the FIFOs, protocol peer models in Python, and ASCII-waveform
    expect tests in the Hardcaml style.
G6. Complete toolchain: assembler, disassembler, cycle-accurate instruction-
    set simulator, host driver (cocotb and MicroPython/RP2040 for the TT demo
    board), and a firmware library of protocol programs.

### Stretch (v1.x, before tape-out if area/time allow)
S1. Low-speed USB device (1.5 Mb/s NRZI + bit stuffing, CRC5/16) using the
    differential serializer mode and the CRC unit; demonstrate enumeration in
    simulation against a Python USB host model.
    **Status: done in simulation** (`fw/examples/usb_ls_device.s`,
    `test/system/test_fw_usb.py`). It meets USB 2.0 7.1.18.1's
    inter-packet timing (host gaps from 2 bit times) at +/-0.25 % host
    rate and 1.25-1.5 us host EOPs, and a robustness round
    (`docs/USB_BRINGUP.md`) went past that ideal-edge model: a SYNC-hunt
    capture front end and a four-sample EOP judgement accept any SE0 down
    to 23-26 cycles (past the 670 ns spec floor) without mistaking an
    SE0-shaped glitch for SYNC, with ideal host edges (a K-shaped
    disturbance of 18 cycles or more just before a packet, or lasting 51
    cycles or more, and, narrowly, a 1-cycle SE0-shaped glitch 16-17
    cycles before a SYNC whose K-to-J edges are 20-60 ns late, are both
    still accepted as a false anchor; a single occurrence costs one host
    retry, but one repeating at a fixed phase before every packet can
    prevent a control transfer from ever completing instead —
    `docs/USB_BRINGUP.md`), and USB 2.0 8.5.3.3 control-transfer
    recovery (a lost/corrupted handshake, an early or retried status
    stage, and a pending `SET_ADDRESS` abandoned after its own SETUP
    stage, 9.4.6) is implemented, along with GET_STATUS/GET_CONFIGURATION/
    GET_INTERFACE (precomputed records) and an explicit STALL of an
    unsupported control write's own 1-8 byte data stage — checked against
    `ImpairedHost`
    (`test/tempo_tb/models/usb.py`), which drives SOP distortion, jitter,
    EOP dribble, D-/D+ skew, glitches (between packets, or, via
    `sync_glitch`, inside a packet's own SYNC field -- a confirmed
    post-round finding, characterized as always either safe or a
    correctly-rejected CRC error, both recovered by one host retry) and
    lost/corrupted handshakes, still only a Python host model, not a
    real USB host or hub. See
    `docs/USB_BRINGUP.md` ("What is still not covered") and
    `docs/spec/VERIFICATION.md` section 4 for what remains untested.
S2. 10BASE-T Ethernet transmit (Manchester, 10 Mb/s) of a fixed UDP frame
    with hardware CRC-32; receive of link pulses / a frame with the Manchester
    decode mode.
    **Status: done in simulation** (`fw/examples/eth10_tx.s`/`eth10_rx.s`,
    `test/system/test_fw_eth.py`). Receive with clock recovery (64-1518-byte
    frames from an independently clocked sender) is done in simulation: the ISS cases
    pass at +/-200 ppm on 64-1518-byte frames and at -600/+500 ppm on the
    72-byte frame, and `test_fw_eth` passes 8/8 on RTL (Icarus and
    Verilator 5.052, which per-push CI uses) and 8/8 at gate level (the two clock-recovery tests skip
    their 1518-byte frames there by design).
S3. JTAG/SWD probe, PS/2, WS2812, 1-Wire, CAN bit timing — each as a firmware
    example with a peer model.
    **Status: done in simulation** — JTAG and SWD
    (`fw/examples/jtag_probe.s`/`swd_probe.s`,
    `test/system/test_fw_jtag_swd.py`), WS2812 (`fw/examples/ws2812.s`,
    `test/system/test_fw_ws2812.py` on RTL and at gate level,
    `test/tempo_tb/tests/test_ws2812_iss.py` on the ISS),
    PS/2 as a keyboard device (`fw/examples/ps2_keyboard.s`,
    `test/system/test_fw_ps2.py`), 1-Wire as a bus master for
    DS18B20-class devices (`fw/examples/onewire_master.s`,
    `test/system/test_fw_onewire.py`) and CAN bit timing as a CAN 2.0A
    node (`fw/examples/can_node.s`, `test/system/test_fw_can.py`), each
    against an independent Python peer model; none has been tried on
    real hardware.
S4. Logic-analyzer mode: stream timestamped edges to the host FIFO.
    **Status: done in simulation** (`fw/examples/la.s`, `tools/tempo/la.py`,
    `test_fw_la_uart_pulses` and `test_fw_la_spi_decode` in
    `test/system/test_firmware.py`). The edges go into rings in SRAM that the
    host reads over SPI, not through the FIFO (`docs/spec/PROGRAMMING.md`
    section 9).
S5. 4 hardware threads and/or 8 KB SRAM if area permits after first P&R.
    **Status: not done.** The signed-off design (`v0.3-signoff`) has 2
    threads and one 1024 x 32 (4 KB) SRAM macro.

### Non-goals
* No general-purpose SoC features (no interrupts to a host CPU beyond one
  IRQ pin, no DMA, no caches, no multiplier/divider).
* No analog: differential signalling is emulated with complementary pins
  and external resistors; no PHY.
* Not a RISC-V. The ISA is purpose-built and tiny; a compiler is out of scope
  (assembler + macros only).

## 5. Users and use cases

* **Hardware debug / reverse engineering** (Jane Street's stated use): talk to
  an unknown device over any serial protocol, with cycle-exact timing, from a
  script on a laptop via the TT demo board.
* **Protocol bridge**: thread 0 speaks protocol A, thread 1 protocol B,
  shared memory as the buffer (e.g. UART to I2C).
* **Timing attacks / glitch injection**: a `OUTT` pulse of exact width at an
  exact offset from an observed edge (`WAITE` timestamp + `OUTT`).
* **Education**: the program *is* the timing diagram.

## 6. System architecture (summary; details in `docs/spec/`)

```
                ┌─────────────────────────────────────────────────────┐
  ui_in[2:0] ───┤ HOST (SPI slave, CSRs, H2C/C2H FIFOs, debug)        │
  uo_out[1:0]◄──┤                                                     │
                │   ┌──────────────┐   ┌───────────────────────────┐  │
                │   │  MEM ARBITER │◄─►│ SRAM 1024x32 (RM_IHPSG13) │  │
                │   └──────┬───────┘   └───────────────────────────┘  │
                │          │ fetch / load / store / host               │
                │   ┌──────┴────────────────────────────────────────┐ │
                │   │ TEMPO-2 barrel core: 2 threads x (PC, r1..r7) │ │
                │   │ 2-stage F/X, 1 instr per 2 cycles per thread  │ │
                │   └──────┬────────────────────────────────────────┘ │
                │          │ unit request/response (blocking ops)      │
                │   ┌──────┴───────┐ ┌────────┐ ┌────────┐ ┌────────┐  │
                │   │ TIME + timed │ │ SER0   │ │ SER1   │ │ CRC x2 │  │
                │   │ out/in/watch │ │        │ │        │ │        │  │
                │   └──────┬───────┘ └───┬────┘ └───┬────┘ └────────┘  │
                │          └─────────────┴──────────┘                  │
                │                  PIN BLOCK (24-bit pin space,        │
  ui_in[7:3] ──►│                  sync, OE, open-drain)               │
  uo_out[7:2]◄──┤                                                     │
  uio[7:0]  ◄──►│                                                     │
                └─────────────────────────────────────────────────────┘
```

## 7. Requirements

### 7.1 Functional
| ID | Requirement | Verification |
|---|---|---|
| F1 | 32-bit ISA per `docs/spec/ISA.md`; 8 GPRs/thread (r0=0); 1024x32 unified instruction/data SRAM, byte-addressable data | ISS co-sim, directed tests |
| F2 | 2 hardware threads, strict alternate-cycle issue; fixed instruction costs (1 slot normal, 2 slots load/store) | formal (isolation), directed |
| F3 | 24-bit pin space: uio[7:0], uo_out[7:0], ui_in[7:0]; per-pin dir + open-drain on uio | directed, GL sim |
| F4 | Timed output slots (2 per thread), timed input sample (1 per thread), persistent edge watcher with timestamp and timeout (1 per thread) | formal: exactness; random |
| F5 | Two serializer units: timeline- or ext-clock-driven, TX/RX, NRZ/NRZI/Manchester, differential out, 24.8 fixed-point period, double-buffered | protocol tests |
| F6 | Two programmable CRC units (<= 32-bit poly, 1..8 bits/step, reflect) | vs Python crc reference |
| F7 | Host SPI slave: mem read/write, CSR, FIFO push/pop, thread run/halt/step/reset, ID | cocotb host model, formal |
| F8 | H2C and C2H FIFOs (4 x 32 each), 8 thread signals, 8 host flags, IRQ pin | directed |
| F9 | `HALT imm8` exposes an exit code to the host (test harness convention) | all tests |
| F10 | FPGA build of the same RTL with inferred BRAM (iCE40UP5K TT board) | yosys/nextpnr CI |

### 7.2 Performance
| ID | Requirement |
|---|---|
| P1 | 50 MHz core clock with positive slack at slow corner (1.08 V, 125 C); goal 66 MHz typ |
| P2 | Timed output resolution 1 cycle (20 ns); scheduling window +-2^31 cycles |
| P3 | Per-thread throughput 25 MIPS at 50 MHz; UART 1 Mbaud, SPI 12.5 MHz (serializer), I2C 400 kHz. Measured in simulation (ISS and RTL), 2026-10: UART 1 Mbaud (50 clocks per bit) in both directions at the same time with the transmitter exactly on the 24.8 grid, receiver floor 25 clocks per bit (2 Mbaud; 37 with parity), a good frame's C2H word pushed at most 19 clocks (31 with parity) after the centre of the stop bit (ISS); SPI master full duplex to clk/6, target to clk/8 (5 MHz recommended); clk/4 not reached for read data (3-cycle SCK-to-MISO path); I2C 400 kHz: controller period 125 clocks with Fm timing, target exact at 400 kHz (ISS and RTL) |
| P4 | Host SPI SCK up to clk/6 |

### 7.3 Physical
| ID | Requirement |
|---|---|
| A1 | 6x4 tiles; SRAM macro placed per `src/config.json` MACROS; PDN per IHP SRAM example |
| A2 | Logic utilisation <= 60% of non-macro area after P&R (leave room for CTS/hold buffers) |
| A3 | Pass `tt-gds-action` precheck (DRC, pin check, top-metal rules) |

### 7.4 Deliverables
D1 RTL (`src/`), D2 spec docs, D3 toolchain (`tools/tempo`), D4 firmware
(`fw/`), D5 tests (`test/`, `formal/`), D6 datasheet `docs/info.md`, D7 CI
workflows (TT template + our own), D8 area/timing reports (`syn/`, `runs/`).

## 8. Risks and mitigations

| Risk | Mitigation |
|---|---|
| SRAM macro integration on CMOS5L via TT flow is "not trivial" (TT docs) | memory behind a 1-cycle synchronous interface with three implementations: IHP macro, generic RTL (FPGA/sim), DFF fallback (256 words) selectable by parameter; try the macro flow in week 1 |
| Area growth after P&R (CTS, hold buffers, routing at 60% util) | synthesize early with CMOS5L liberty (`syn/`), track cell area per module in CI, keep NUM_THREADS/FIFO depth/SRAM size as parameters |
| Timing at 50 MHz through SRAM Q -> decode -> ALU -> RF | execute stage reads the SRAM output register directly; no forwarding paths; barrel design removes hazards |
| ISA churn breaking firmware | ISA v0.1 frozen for the sprint; changes only via `docs/spec/CHANGELOG.md` with assembler + ISS + RTL updated together |
| Host pins vs. emulation pins | host uses ui_in[2:0] + uo_out[1:0]; 19 pins remain incl. all 8 bidirectional |
| TT mux latency (~10-20 ns pad to tile) and pad slew limit fast protocols | bit rates capped by pad specs (documented); 10 Mb/s Manchester is 20 MHz edge rate — at the edge of pad capability, treated as stretch |

## 9. Milestones

| When | Milestone |
|---|---|
| Sprint 0 (tonight) | PRD, ISA/arch/host specs, assembler + ISS, RTL v0.1 of all blocks, cocotb harness, UART/SPI/I2C firmware, first synthesis area numbers, local git repo |
| Week 1 | Full regression green in RTL, ISS co-sim, first LibreLane GDS with SRAM macro, area/timing report |
| Week 2-3 | Formal properties, FPGA bring-up on TT FPGA board, USB LS + Ethernet TX stretch |
| Week 4+ | GL-sim, precheck, docs/datasheet, public repo hygiene, sign-up form, submission |

## 10. Success criteria for the competition entry

1. All three required protocols demonstrated in firmware with passing
   cocotb tests against independent Python peer models.
2. A formal proof (SymbiYosys, unbounded where possible) that timed outputs
   land on the requested cycle and that threads cannot perturb each other's
   timing.
3. Clean GDS from the TT flow, GL simulation passing, area report published.
4. Documentation good enough that a stranger can write a new protocol in an
   afternoon (ISA reference + worked examples + ISS).
