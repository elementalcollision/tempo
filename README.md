# TEMPO — a timed-I/O protocol emulator ASIC

![gds](../../workflows/gds/badge.svg) ![test](../../workflows/test/badge.svg)

TEMPO is an entry for the [Jane Street Protocol Emulator ASIC Competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
an open-source, general-purpose protocol emulator on IHP's 130 nm SG13CMOS5L
process through Tiny Tapeout (6x4 tiles, ~0.9 mm²). UART, SPI and I2C are
firmware; so, demonstrated in simulation as stretch goals, are a USB 1.1
low-speed device, a 10BASE-T transmitter/receiver, a JTAG/SWD debug probe, a
PS/2 keyboard device, a 1-Wire bus master, a CAN 2.0A node and a WS2812 /
SK6812 LED driver. Firmware written after the RTL froze adds a UART at any
baud rate from 300 to 1 Mbaud, a UART-to-I2C bridge that runs both protocols
at once, a LIN 2.x responder that learns the bus bit rate from every
header, a SENT (SAE J2716) sensor transmitter at any tick time and a DMX512-A
lighting controller. The hardware only knows about pins, time and bits.

**For judges:** Start with [docs/WRITEUP.md](docs/WRITEUP.md) (architecture, flexibility evidence, protocol matrix, verification) and [docs/AI_USAGE.md](docs/AI_USAGE.md) (how AI tools were used).

## Status

`v0.3-signoff` (commit 42399f0) is the submission layout: 50 MHz, implemented
against a 17 ns target, with +3.59 ns of slow-corner setup slack re-timed at
20 ns (TNS 0) and a power grid that passes Tiny Tapeout's Pin check without a
waiver. Its GDS workflow — CI run
[35644092696](https://github.com/elementalcollision/tempo/actions/runs/35644092696)
of 2026-09-21 — is green end to end: hardening, independent LVS (RETRACE),
gate-level tests, the Tiny Tapeout precheck (9/9) and the layout viewer all
pass. The run's six artifact zips and `SHA256SUMS.txt` are attached to the
`v0.3-signoff` pre-release (published 2026-10-18); the run's own Actions
artifacts expire on 2026-12-20.

The rendered layout was published at <https://elementalcollision.github.io/tempo/>
by that run's viewer job (2026-09-21); because Pages was then in legacy
(branch) mode, the next build of `main` (87223d3, 23:54 UTC that day)
redeployed the branch's files over it. On 2026-10-26 the site was unpublished
and re-created in GitHub Pages' "GitHub Actions" mode, so only the GDS
workflow's viewer job publishes to it, and every path returned 404 (checked
2026-10-26) until the viewer job of run
[40328753431](https://github.com/elementalcollision/tempo/actions/runs/40328753431)
republished it at 15:16 UTC that day (HTTP 200 at 17:32 UTC). That run is a dry
run of the GDS workflow, dispatched on `main` (9697a2f) on 2026-10-26, 35 days
after the tag run: all five jobs (`gds`, `lvs`, `gl_test`, `viewer`, `precheck`)
passed, in 4 h 17 min. The GDS badge above follows the default branch, whose
latest GDS run is that one, so it should show a pass (not viewed: the repository
is private); no GDS run on `main` had passed before it. `docs/STATUS.md` has the
job times and one open question about the run's `tt_submission` artifact.

What remains is the sequence decided on 2026-10-26, in this order: the final
GDS run on `main` by about 2027-01-08 (and a `v*` tag if wanted), with time
kept for one rerun; the final GitHub Release with that run's artifacts, the
viewer link, the precheck log and a pointer to `docs/WRITEUP.md`, because a
public repository keeps Actions artifacts for 90 days; a tempo-ci dispatch
on the commit to be judged (pushes touching only docs start no run); the
self-hosted runner's removal (`docs/RUNNER.md`); a publish-safety scan of the
tracked tree and a logged-out check of this README's links and badges; then
making the repository public, about 2027-01-14, before the 2027-01-18
deadline (no time or timezone is given, so the plan works to 2027-01-17), and
submitting through the Jane Street form (and the Tiny Tapeout portal, if it is
required: an open question, `docs/COMPETITION.md`). `git diff v0.3-signoff HEAD -- src
info.yaml macro` is empty up to 9697a2f and must stay so; `docs/STATUS.md`
("Open items") holds the checklist.

## The idea: time is an operand

Bit-banging fails in two ways: branches add jitter to every edge, and a core
that busy-waits for one edge cannot do anything else. PIO answers with a
rigid one-instruction-per-cycle machine and four tiny state machines; PRU
with a deterministic single-cycle RISC. Both make the *program counter* the
timing reference. TEMPO makes a 32-bit **timebase** the reference instead:

```
        outt    r4, r3, 0x0400       ; drive pin 10 from r4 exactly when TIME == r3
        int     r5, r3               ; sample all 24 pins exactly when TIME == r3
        waitp   r2, r0, 19, W_FALL   ; r2 = the exact cycle of the next falling edge on pin 19
        sstart  0, r2                ; serializer 0: bit k at r2 + k * 434.03 cycles
```

Dedicated hardware honours every timestamp to the cycle, so the CPU can be
slow, simple and formally verifiable — and it can run ahead of the wire. That
makes a **2-way barrel-threaded core** natural: two hardware threads alternate
cycles, so there are no pipeline hazards, every instruction has a fixed cost,
and two protocols (or TX and RX of one) run concurrently without
interfering through the core (the proofs and their limits are under
Verification below). A full-duplex UART echo is a 50-line program with one thread per
direction.

| | RP2040 PIO | TI PRU | TEMPO |
|---|---|---|---|
| timing reference | instruction stream + delay bits | instruction count | 32-bit timebase, timestamped pin ops |
| concurrency | 4 SMs, 32 shared instructions | 2 full cores | 2 barrel threads, 1024-word SRAM |
| ALU | jump-on-decrement only | full 32-bit | small 32-bit RISC, bit-field ops |
| edge capture | WAIT pin | poll R31 | latched watcher with timestamp and timeout |
| serialization | OSR/ISR + autopush/pull | software | 2 anchored serializers: NRZ/NRZI/Manchester, SPI master/slave, differential |
| CRC | host CPU | software | per-thread programmable CRC, 8 bits/step |

![Block diagram of TEMPO: two hardware threads and the core's unit bus fan out
to the TIME/pin unit (tempo_tio), two serializer units, a per-thread CRC
engine and the FIFO/IRQ unit (tempo_sys); a shared arbiter and 4 KB SRAM sit
below the core; the host SPI port reaches memory, CSRs and the FIFOs; all pins
are muxed through PINCFG.](docs/tempo_block_diagram.png)

*TEMPO's top-level blocks, straight from `docs/spec/ARCH.md`'s block diagram and file map.*

![Two timing traces of pin 10 captured live from an Icarus simulation of the
frozen RTL: blink.s toggling the pin with SETPT/CLRPT at an exact 2000-cycle
period, and uart_tx_ser.s shifting real UART bits out through serializer 0 at
a measured 434.00-cycle bit time (115200 baud @ 50 MHz).](docs/tempo_timing.png)

*"Time is an operand", measured from a real simulation, not drawn by hand
(`scripts/docs_images/gen_timing_diagram.py`).*

## What is here

| | |
|---|---|
| `docs/prd/PRD.md` | requirements, constraints, risks |
| `docs/spec/ISA.md` | instruction set (normative, v0.1.4; `docs/spec/CHANGELOG.md`) |
| `docs/spec/ARCH.md` | microarchitecture and module contracts |
| `docs/spec/HOST.md` | SPI host protocol and CSR map |
| `docs/spec/PROGRAMMING.md` | how to write a protocol in an afternoon, including the stretch protocols |
| `docs/spec/VERIFICATION.md`, `formal/` | verification plan; SymbiYosys properties, riscv-formal-style ISA checks with an equivalence proof, planted-bug checks |
| `docs/spec/AREA.md`, `syn/` | area tracking, standalone synthesis and FPGA scripts, every hardening run to date |
| `docs/STATUS.md`, `docs/RESEARCH.md` | current status and open items; prior art and the ranked list of additions |
| `docs/PRECHECK.md` | the Tiny Tapeout precheck log and how the Pin check is passed without a waiver |
| `docs/RUNNER.md` | the self-hosted Mac-mini runner the GDS hardening job needs (GitHub-hosted runners can't finish it inside their 6-hour cap) |
| `docs/RUNPOD.md` | the RunPod CPU-pod recipe for running LibreLane flow variants in parallel |
| `docs/COMPETITION.md` | the competition checklist: deadline, judging criteria, what to submit |
| `docs/info.md` | the Tiny Tapeout datasheet source (how it works, how to test), with the images above |
| `src/` | 14 Verilog-2005 modules + LibreLane config with the IHP 1024x32 SRAM macro |
| `tools/tempo/` | assembler, disassembler, cycle-accurate simulator, host library, MicroPython host driver for the Tiny Tapeout demo board and its demo script (tools/tempo/rp2040_host.py, tools/tempo/board/; tested against the RTL in simulation, not yet run on hardware) |
| `fw/examples/` | blink, FIFO echo, UART TX (bit-bang and serializer), UART RX, 2-thread UART echo, UART at a host-selected baud rate and frame format (300 baud to 1 Mbaud, six formats), UART-to-I2C bridge (two protocols at once, one per thread), SPI master (to clk/6), CS-aware SPI target (to clk/8), nRF24L01-style SPI register device, I2C controller (100/400 kHz and 1 MHz, repeated START) and I2C target (24C02-style EEPROM), WS2812 / SK6812 LED driver (781.25 kbit/s, every printed datasheet window of the WS2812B-V5/V6, WS2812 and SK6812 (RGB) met in simulation, against third-party datasheet copies; the legacy WS2812B sheets need a second build; a late word is not sent), protocol-aware trigger/glitch scheduler, 2-channel timestamped logic analyser, USB 1.1 low-speed device, 10BASE-T transmit/receive (receive with clock recovery), JTAG and SWD debug-probe masters, PS/2 keyboard device, 1-Wire bus master, CAN 2.0A node, LIN 2.x responder with automatic bit-rate detection, SENT (SAE J2716) transmitter with a host-chosen tick in 24.8 fixed point (2.4-108 us), DMX512-A transmitter with every BREAK, MAB and gap set to the clock cycle |
| `test/` | cocotb (counts up to 9697a2f, 2026-10-20): 168 unit tests, system tests through the SPI port, 11 firmware tests against independent UART/SPI/I2C peer models plus 103 more (10 USB, 8 10BASE-T, 13 JTAG/SWD, 3 PS/2, 10 1-Wire, 9 CAN, 7 SPI target, register device and master, 5 I2C (controller and target), 11 UART at any baud rate, 10 UART-to-I2C bridge, 7 LIN, 10 WS2812; added 2026-11-10: 7 SENT, 6 DMX512) against their own peer models, 3321 simulator-free peer-model self-tests (2366 per push, 955 on demand) (`test/tempo_tb/tests`, including a 370-case USB robustness sweep against `ImpairedHost`, `docs/USB_BRINGUP.md`, and ISS-driven PS/2, 1-Wire, CAN, clock-recovery, UART, bridge, LIN and WS2812 sweeps, `test_ps2_iss.py`/`test_onewire_iss.py`/`test_can_iss.py`/`test_eth10_rx_iss.py`/`test_uart_baud_iss.py`/`test_bridge_iss.py`/`test_lin_iss.py`/`test_ws2812_iss.py`), ISS-vs-RTL co-simulation |
| `test/tempo_tb/models/` | the independent protocol peer models themselves — UART, SPI, I2C, USB, 10BASE-T (`eth10.py`), JTAG, SWD, PS/2 (`ps2.py`), 1-Wire (`onewire.py`), CAN (`can.py`), LIN (`lin.py`), WS2812 (`ws2812.py`), SENT (`sent.py`), DMX512-A (`dmx512.py`) and the UART-to-I2C bridge's reference (`bridge.py`) — each with its own self-test file in `test/tempo_tb/tests/` |
| `test/mutation/`, `docs/MUTATION.md` | mutation-testing campaign: 46 planted RTL faults, the kill matrix per suite, findings |
| `lanes/` | lane-parallel ISS-vs-netlist co-simulation at scale: numpy on the CPU or one generated Metal kernel on the Apple GPU via MLX, thousands to millions of random programs per sweep (see `lanes/README.md`) |
| `scripts/layout_check/` | netlist-equivalence and GDS-hash-normalisation checks used to verify LibreLane flow-variant candidates against the current signoff |
| `scripts/docs_images/` | generates the datasheet images (block diagram, timing, GDS render, pinout) from the frozen RTL and the signoff GDS |
| `.github/workflows/` | `tempo-ci` (on every push that touches anything it tests (pushes touching only docs, markdown, `lanes/`, `test/cosim/` or `scripts/` other than `scripts/sim_equiv/` start no run), as parallel jobs: lint, assembling every firmware example, unit and system tests on Icarus; the firmware suites, the full 1-Wire module included, under Verilator; an Icarus-vs-Verilator parity check on `test_firmware`; and the peer-model self-tests without the on-demand sweep cases, in six shards. A newer push cancels a run still in progress, and a commit already tested on another branch is not re-tested), `tempo-slow` (manual dispatch only: the full peer-model sweeps including the cases marked slow, and every RTL module under Icarus), `test` (the TT template's original system-only workflow), `docs` (the TT datasheet build), `gds` (hardening on the self-hosted runner, then independent LVS, gate-level tests, precheck and the layout viewer, on tags or manual dispatch), `lvs` (the independent RETRACE LVS, also runnable standalone), `fpga` (an on-demand ICE40UP5K FPGA bitstream build via TT's action, workflow_dispatch only) |

## Verification, in one paragraph

Spec first: the ISA and every module contract were written before any RTL,
and each block was implemented from the contract by a different agent than
the one that wrote the golden model, so the instruction-set simulator and
the RTL are independent implementations checked against each other with
constrained-random programs. Protocol peer models (UART with ±3 % timing
checks, SPI in all four modes, I2C controller and target models with UM10204 timing checks, clock stretching and NACK injection,
a LIN master and bus with the LIN 2.2A timing checks)
were written from the standards, not from the firmware. SymbiYosys proves
the memory arbiter, the FIFO ordering, the timed-output exactness
contract and the edge watcher's contract (ISA.md 4.6, both threads)
unboundedly (the timed-output one inside a stated environment). The core
carries a riscv-formal-style trace interface (`ifdef TEMPO_FORMAL`): every
retired instruction is checked against a spec model written from ISA.md
(operands, result, next PC, memory, HALT, illegal; PC chaining; register
consistency) to depth 30; the ISA cost table is proven cycle-exact whatever
the other thread runs (for every instruction after a thread's first, with the
memory port always granted and the units never stalling) and each thread's PC, registers and requests to the SRAM and
the units are proven independent of the other thread, both unboundedly (the
second at core level: shared SRAM contents and the shared units are outside
it); the traced core is proven equivalent to the production core, and ten
planted bugs are all caught. A mutation campaign then planted 46
representative faults across 13 of the 14 RTL modules (all but `tempo_top`)
and ran all suites against each:
44 of the 45 non-equivalent mutants are killed (unit tests alone 93%, the
formal properties 100% of the modules they cover, the twelve protocol
firmware modules against their peer models 73%, `test_firmware` alone 29%,
system 16%, co-simulation 16%); it found and closed three test gaps and two gaps in the
arbiter proof, and its one survivor is the reset synchronizer's release
timing, which only static timing can see.

The hardening flow is the official Tiny Tapeout LibreLane flow, run locally
in Docker; the current signoff (`v0.3-signoff`, which replaced `v0.2-signoff`
on 2026-09-21) closes hold and setup at every corner at 50 MHz (implemented
against a 17 ns target: +3.59 ns slow-corner setup slack at 20 ns) with
routing DRC and LVS clean, its routed netlist passes all 17 system and
firmware tests at gate level, and the Tiny Tapeout precheck passes all 9
checks locally, the Pin check thanks to a power grid with no stripes over the
SRAM (`docs/PRECHECK.md`, `docs/spec/AREA.md`). The same flow runs in CI on a
self-hosted runner on a Mac mini (`docs/RUNNER.md`), because GitHub-hosted
runners cannot finish it inside their 6-hour job cap; the CI build reproduces
the local signoff exactly (same timestamp-normalised GDS hash, byte-identical
netlist and LEF, every shared final metric equal), the CI LVS and gate-level
test jobs pass, and the CI precheck passes all 9 checks: the GDS workflow of
the `v0.3-signoff` tag run is green end to end. Two notes for anyone reusing
the configuration: LibreLane 3.1.0.dev3 runs OpenROAD single-threaded unless
`OPENROAD_THREADS` is set (upstream issue librelane#1039), and Magic's cmos5l
DRC deck is switched off in favour of the KLayout foundry DRC that the
precheck runs.

The seven stretch protocols (PRD S1-S3) get the same treatment as UART/SPI/
I2C. `usb.py` (written from USB 2.0), `eth10.py` (IEEE 802.3-2008 clause 14; its Manchester transmitter also has an independent-clock mode, with its own ppm offset, sub-cycle phase, DCD, jitter and TP_IDL plateau),
`jtag.py` (IEEE 1149.1), `swd.py` (ADIv5), `ps2.py` (the IBM PS/2 Hardware
Interface Technical Reference), `onewire.py` (the DS18B20 datasheet and
Maxim AN187), `can.py` (ISO 11898-1) and `ws2812.py` (the WS2812B-V5/V6,
WS2812 and SK6812 datasheets) are independent
Python peer models, not derived from the firmware, each with its own
negative tests — a bad CRC5/CRC16 or a stuffing violation for USB, a
corrupted FCS for Ethernet, DAPABORT/RESEND and bad-parity recovery for
SWD, a host inhibit/abort mid-frame for PS/2, a CRC-faulted or all-zero
ROM/scratchpad and an out-of-spec presence pulse for 1-Wire, stuff/form/CRC
bus faults for CAN, known-bad waveforms built from the datasheet numbers
for WS2812 — run against the RTL and, like every other protocol
test, against the `v0.3-signoff` gate-level netlist (`test_fw_usb` 10/10,
`test_fw_eth` 8/8, `test_fw_jtag_swd` 13/13, `test_fw_ps2` 3/3,
`test_fw_onewire` 10/10 (3 of them also at `GATES=yes`, selected with
`COCOTB_TESTCASE`), `test_fw_can` 9/9, `test_fw_ws2812` 9 of 10 (the TIME-wrap
test runs on Icarus RTL only)). The two new 10BASE-T clock-recovery tests skip their 1518-byte frames at gate level by design, and runt and over-long Ethernet frames are also swept in the simulator-free ISS test (`test_eth10_rx_iss.py`). USB's
own `ImpairedHost` (`test/tempo_tb/models/usb.py`) adds real-bus impairments
— SOP distortion, edge jitter, EOP dribble, D-/D+ skew, glitches (between
packets, or, via `sync_glitch`, inside a packet's own SYNC field),
lost/corrupted handshakes — each tied to a USB 2.0 tolerance; the EOP,
glitch, handshake-loss and foreign-traffic cases are checked in a
370-case ISS sweep as well as on RTL and at gate level (`GATES=yes
NO_DUMP=yes`), and the jitter, skew and bit-rate margins are measured and
spot-checked by regression tests in `docs/USB_BRINGUP.md`.
RETRACE (`github.com/elementalcollision/retrace`), an independently written
extractor, gives the sign-off GDS a second, LibreLane-independent LVS in CI:
it checks placements, net partitioning, pin geometry and electrical sanity
against the design's own DEF, netlist and LEF, and six deliberately planted
faults are each caught where they were planted.

Three more firmware programs were written on 2026-10-18, after the freeze and
with no change to the RTL: `uart_baud.s` (a UART whose baud rate, 300 baud to
1 Mbaud, and frame format the host chooses with the first H2C word; the
transmitter's pad edges are exactly on the 24.8 fixed-point grid and the
receiver's floors and sender-clock windows are published and checked from both
sides), `uart_i2c_bridge.s` (a UART command protocol on one hardware thread
driving an I2C controller on the other, with a job ring and a reply ring in
SRAM between them; the I2C timing at the pad and the UART bit grid are both
unchanged by the other's load) and `lin_node.s` (a LIN 2.x responder that
measures the sync field with the watcher and loads `32 x (t5 - t1)` straight
into the serializers' period: the response leaves at the master's bit rate to
0.02 %). Each has a peer model written from its standard (or the standard's
own tables), an ISS test module with per-push checks and on-demand sweeps,
planted firmware faults (35, 42 and 53) each of which a designated check must
catch, and an RTL module (`test_fw_uart`, `test_fw_bridge`, `test_fw_lin`); the
measured limits are in the file headers and `docs/STATUS.md`.

Two more were written on 2026-11-10, again with no change to the RTL:
`sent_tx.s`, a SAE J2716 SENT transmitter whose tick the host chooses in the
same 24.8 fixed-point format the serializers take, so every falling and rising
edge lands at floor() of its exact time with no accumulated error, at 2.4 to
108 us per tick, fractional ticks included, with the CRC-4 on the CRC unit;
and `dmx512_tx.s`, a DMX512-A transmitter that sends every bit cell, BREAK
and MARK AFTER BREAK as a timed write, so each timing parameter of the packet
is the host's to set to the clock cycle. Each has a peer model written from
secondary sources on its standard (the SAE and ANSI texts were not
available), an ISS test module (143 and 148 checks per push, with 48 and 51
planted firmware faults each caught by a designated check) and an RTL module
(`test_fw_sent`, `test_fw_dmx512`).

A separate lane-parallel co-simulator (`lanes/`) re-runs the ISS-vs-netlist
comparison at scale — one random two-thread program per lane, tens of
thousands to millions per sweep, on the CPU (numpy) or the Apple GPU (one
generated Metal kernel via MLX) — and is how the project found the last
dozen of its twenty-six ISS modelling errors (`docs/STATUS.md`,
`docs/spec/VERIFICATION.md` §8): every one was a bug in the golden model,
none in the frozen RTL, each confirmed on the RTL itself with a directed
reproducer, plus one generator artefact (a timed output still queued at
`HALT` from inside a subroutine). With those fixed, 1,200,000 programs give the same result on the generic,
`v0.3-signoff` and RETRACE-extracted netlists and match the ISS on every one,
and the same harness runs stuck-at fault simulation (76.4% of 4,096 faults
detected on the `v0.3-signoff` netlist) and the mutation catalogue at scale.

A ten-variant, then eight-variant, design-space exploration of the
LibreLane knobs on RunPod CPU pods (`docs/RUNPOD.md`) is what found the
settings `v0.3-signoff` adopted (65% placement density, a 17 ns clock
target): each candidate was validated on the pod itself with the gate-level
tests, a re-timing at the real 20 ns clock and the Tiny Tapeout precheck
before being adopted. Not every diagnosis survives scrutiny, either: an
early read of a USB firmware symptom as a CRC5/serializer/RTL interaction
was investigated with directed, cycle-by-cycle repros and withdrawn — the
actual cause was a firmware bug (`SSTOP` clearing `tx_en`) with no RTL or
ISS involvement, recorded in `docs/spec/VERIFICATION.md` as the finding it
is rather than a hardware defect.

## Debug-tool demos

`fw/examples/trigger.s` is a protocol-aware trigger and glitch scheduler: it
matches a byte sequence on a UART line and places a pulse a host-chosen
number of cycles after the matched frame, jitter-free, because the pulse is
scheduled from the watcher's timestamp rather than from when the CPU
noticed. `fw/examples/la.s` is a two-channel logic analyser that records
every edge with a 20 ns timestamp and a 24-pin snapshot into SRAM rings the
host streams out over SPI; `tools/tempo/la.py` decodes UART, SPI and pulse
widths from the records. Both are checked on the RTL in
`test/system/test_firmware.py`. `fw/examples/jtag_probe.s` and
`fw/examples/swd_probe.s` are a third kind of debug tool: a JTAG master
(DISCOVER, SCAN_IR/SCAN_DR) and an ADIv5 SWD master (DP/AP read/write,
posted reads, WAIT/FAULT/parity recovery), built the same way as the
protocol firmware and each checked against its own peer model in
`test_fw_jtag_swd` (`test/system/`).

## Quick start

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r test/requirements.txt
source scripts/env.sh                                    # PATH, PDK_ROOT; machine-specific locations (tools, PDK, the remote build host) go in the untracked scripts/local.env (copy scripts/local.env.example); defaults are ~/ttsetup/{oss-cad-suite,pdk}
python -m pytest tools/tempo/tests -q                    # toolchain (1324 tests; this count and the ones below: up to 9697a2f, 2026-10-20)
python -m pytest test/tempo_tb/tests -q                  # protocol peer-model self-tests, no simulator (2366 per push: 2362 run and 4 skip by design; 35 min on the Mac mini with other jobs running, measured before the 20 bridge tests of the rate-change fix and the 262 WS2812 tests, which take 133 s there)
python -m pytest test/tempo_tb/tests -q --runslow        # ... plus the 955 on-demand sweep cases (3321 tests: 3219 pass in one whole-suite run on the local Dagger engine, `scripts/dagger_slow.py`, 2026-10-26, 98 strict-xfail rows pin the replaced SPI master and 4 cases skip by design; 65 to 67 min per quarter with four shards at once on the Mac mini, 2026-10-18, before the 34 bridge tests of the rate-change fix and the 90 on-demand WS2812 tests, which take 14.5 min there)
make -C test/unit/core && make -C test/unit/tio          # ... or `make unit` for all blocks
make -C test                                             # system tests through the SPI host port
make -C test COCOTB_TEST_MODULES=test_firmware           # UART/SPI/I2C firmware vs. protocol peer models (11 tests)
make -C test COCOTB_TEST_MODULES=test_fw_usb             # USB 1.1 low-speed device, stretch (10 tests)
make -C test COCOTB_TEST_MODULES=test_fw_eth             # 10BASE-T transmit/receive with clock recovery, stretch (8 tests)
make -C test COCOTB_TEST_MODULES=test_fw_jtag_swd        # JTAG + SWD debug probes, stretch (13 tests)
make -C test COCOTB_TEST_MODULES=test_fw_ps2             # PS/2 keyboard device, stretch (3 tests)
make -C test COCOTB_TEST_MODULES=test_fw_onewire         # 1-Wire bus master, stretch (10 tests, slow: ~11-16k cycles/s)
make -C test SIM=verilator COCOTB_TEST_MODULES=test_fw_can  # any RTL module, about 6x faster in simulation under Verilator >= 5.036
make -C test COCOTB_TEST_MODULES=test_fw_can             # CAN 2.0A node, stretch (9 tests)
make -C test COCOTB_TEST_MODULES=test_fw_spi             # SPI target, nRF24L01-style register device, fast SPI master (7 tests)
make -C test COCOTB_TEST_MODULES=test_fw_i2c             # I2C controller (100/400 kHz, 1 MHz) and 24C02-style target (5 tests)
make -C test COCOTB_TEST_MODULES=test_fw_uart            # UART at a host-selected baud rate (9600 baud to 1 Mbaud) and frame format (11 tests)
make -C test COCOTB_TEST_MODULES=test_fw_bridge          # UART-to-I2C bridge, two protocols at once (10 tests)
make -C test COCOTB_TEST_MODULES=test_fw_lin             # LIN 2.x responder with automatic bit-rate detection (7 tests)
make -C test COCOTB_TEST_MODULES=test_fw_ws2812          # WS2812 / SK6812 LED driver against a datasheet receiver model (10 tests; the TIME-wrap test runs on Icarus RTL only)
make -C test COCOTB_TEST_MODULES=test_fw_sent            # SENT (SAE J2716) transmitter against a receiver model (7 tests)
make -C test COCOTB_TEST_MODULES=test_fw_dmx512          # DMX512-A transmitter against a receiver model (6 tests)
make -C test COCOTB_TEST_MODULES=cosim.test_cosim        # ISS-vs-RTL co-simulation (COSIM_SEEDS, COSIM_OPS)
python -m lanes.run --seeds 1-10000 --lanes 4096         # lane-parallel ISS-vs-netlist co-simulation, at scale
(cd formal/isa && sby -f isa.sby bmc cover cost)         # formal ISA checks (OSS CAD Suite)
yosys -q formal/isa/equiv.ys && python3 formal/isa/mutants.py   # equivalence proof, planted bugs
python3 test/mutation/campaign.py                        # mutation campaign (all suites; `protocols` alone takes 3,536-4,230 s per surviving mutant, `--suites` selects)
python -m tools.tempo.asm fw/examples/blink.s -o build/blink.bin
python -m tools.tempo.iss build/blink.bin --pin-log      # exact pad edge log
git clone -b ihp-sg13cmos5l https://github.com/TinyTapeout/tt-support-tools tt   # once: TT's tools (tt/ is gitignored)
./tt/tt_tool.py --create-user-config --ihp && ./tt/tt_tool.py --harden --ihp   # GDS (Docker, ~2 h)
```

## License

Apache-2.0.
