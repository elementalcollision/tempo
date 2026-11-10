# Research notes: prior art and candidate additions (2026-09-16)

Purpose: identify credible additions that strengthen TEMPO against the two
things the competition post says it will judge on, "unique functionality" and
"novel approaches to design and verification methodologies", and its explicit
prompts: "look at the PIO state machines on the RP2040 or the PRU cores on TI's
Sitara parts, and consider what you'd do differently", "useful tool for
hardware debugging and reverse engineering", "formal methods, random
constrained tests, AI-assisted verification", "show us anything else your
architecture makes possible" ([post](https://blog.janestreet.com/protocol-emulator-asic-competition/)).

## 1. Where TEMPO sits against the prior art

| Engine | Timing model | Program store | Compute | Debug visibility | Notable |
|---|---|---|---|---|---|
| RP2040/RP2350 PIO ([SDK](https://github.com/raspberrypi/pico-sdk/blob/master/src/rp2_common/hardware_pio/include/hardware/pio.h), [limits](https://rp2040pio-docs.readthedocs.io/en/latest/pio-programs.html)) | cycle counting on a 16.8 fractional clock divider; no timestamps; 1-cycle output and 2-cycle input synchroniser latency ([pico-feedback #280](https://github.com/raspberrypi/pico-feedback/issues/280)) | 32 instructions shared by 4 state machines | no arithmetic beyond decrement-and-jump, no logic beyond invert | internal state (X, Y, ISR, OSR, shift counts) not readable from the host; "debugging directly on the chip is technically rather impossible" | side-set, autopush/pull, DMA, IRQ flags; 12 state machines on RP2350 |
| TI PRU-ICSS ([TI overview](https://software-dl.ti.com/processor-sdk-linux/esd/AM62X/latest/exports/docs/common/PRU-ICSS/Overview.html), [SPRAC90](https://www.ti.com/lit/an/sprac90g/sprac90g.pdf)) | single-cycle deterministic RISC at 200-333 MHz; time comes from a separate IEP timer peripheral | 8-16 KB IRAM per core | full 32-bit RISC, MAC, CRC16/32 accelerator | JTAG/debugger | 20 GPI/GPO per core, shift-in/out modes, industrial Ethernet firmware |
| XMOS xCORE ports ([AN03000](https://www.xmos.com/documentation/XM-015252-AN/pdf/AN03000_v1.0.0.pdf), [arch guide](https://www.xmos.com/documentation/XM-014363-PC/html/prog-guide/arch-hw-guide/index.html)) | 100 MHz timers with "wait until time", clocked/timestamped/buffered ports that serialise in hardware | 64 KB per tile | full CPU, 8 hardware threads, 5-stage pipeline round-robin | debugger, static timing analyser | the closest philosophical relative: ports are resources with time semantics, threads are hardware |
| Parallax Propeller 2 smart pins ([datasheet](https://www.parallax.com/propeller-2/)) | per-pin autonomous state machines: async/sync serial to clk/3, NCO, PWM, quadrature, 16 timing measurements | 8 cogs with 512-long RAMs | 8 x 32-bit cores | none for smart-pin internals | per-pin hardware does the protocol; cog polls |
| Glasgow Interface Explorer ([docs](https://glasgow-embedded.org/en/intro.html)) | FPGA gateware per "applet", cycle-accurate built-in logic analyser that correlates pin changes with applet commands | FPGA bitstream per applet | host Python | logic analyser | the reference tool for the "debugging and reverse engineering" use the post mentions |
| **TEMPO** | **time is an operand**: 32-bit TIME, outputs scheduled at a timestamp (OUTT), inputs sampled at a timestamp (INT), watchers that return the timestamp of an edge/pattern with timeouts; serializers anchored to a timestamp with a 24.8 fractional period | 1024 x 32 SRAM, shared by 2 barrel threads, loaded over SPI at run time | 32-bit ALU, 8 GPRs, 2 CRC engines, 2 serializers, FIFOs, signals | every register, PC, TIME, pins and FIFO level readable and single-steppable over the host SPI CSRs while running | 24-bit pin space with masked broadcast, thread isolation with fixed instruction costs |

What TEMPO already does differently from the two engines the post names:
timestamps instead of cycle counting (a program's timing does not depend on
how many instructions it executes between events, which is XMOS's insight,
not PIO's), a real ALU and memory, two hazard-free threads with fixed costs,
and complete host visibility. Those are the things to state plainly in the
submission.

## 2. Candidate additions, ranked by novelty per unit of effort

Effort is in agent-hours on the current infrastructure; area is against the
~333K um^2 of logic already synthesised (about 1K cells per tile budget).

### 2a. Firmware and demos (no RTL change; days, not weeks)

1. **Protocol-aware trigger and glitch scheduler.** *Done 2026-09-16: `fw/examples/trigger.s`, `test_fw_trigger`.* Fault-injection and
   side-channel tooling triggers a scope or glitch a programmable number of
   cycles after a decoded protocol event (ChipWhisperer Husky's UART pattern
   trigger and edge-counter trigger; PhyWhisperer's trigger delay of 0 to
   1,048,576 cycles of a 240 MHz clock:
   [Husky triggers](https://github.com/newaetech/chipwhisperer-jupyter/blob/main/demos/husky/02%20-%20Husky%20Triggers.ipynb),
   [PhyWhisperer](https://chipwhisperer.readthedocs.io/en/latest/Tools/PhyWhisperer.html)).
   TEMPO does this in firmware: WATCH returns the timestamp of the matching
   edge, the program decodes the byte, and OUTT fires the trigger at
   `t_event + N` with 20 ns resolution and zero software jitter. Demo: UART
   byte-pattern trigger and SPI-transaction trigger with a cycle-exact
   offset, measured against the peer model. This is exactly the "hardware
   debugging and reverse engineering" use the post calls out, and no PIO
   program can express it (no timestamps, no arithmetic).
2. **Timestamped logic-analyser capture.** *Done 2026-09-16: `fw/examples/la.s` + `tools/tempo/la.py`, `test_fw_la_uart_pulses`, `test_fw_la_spi_decode`.* A firmware mode that logs
   (timestamp, pin vector) on every change into SRAM and streams it out over
   the host SPI, i.e. the applet-side logic analyser that Glasgow uses to
   debug bidirectional protocols. Reuses INT/WATCH and the H2C/C2H FIFOs.
3. **Baud-rate autodetection and I2C bus sniffing** (Glasgow's UART applet
   autodetects baud from frames). Straightforward with edge timestamps.
   *Partly done 2026-10-18: `fw/examples/lin_node.s` measures the bus bit rate
   from the LIN sync field (`dc90d87`) and `uart_baud.s` runs at a
   host-selected baud rate (`f0ccb95`); UART baud detection from frames and
   I2C sniffing were not built.*
4. **CAN 2.0A at 500 kbit/s** (the post lists CAN): 100 cycles per bit, bit
   stuffing in firmware, CRC-15 on the CRC unit, arbitration by reading back
   the bus with INT at the sample point. A more convincing stretch than
   another UART variant. *Done 2026-09-29 (`03cf3db`): `fw/examples/can_node.s`,
   simulation only.*
5. **USB low speed (1.5 Mbit/s)**: 33 cycles per bit; NRZI and the serializer
   handle the line code, bit stuffing and CRC5/CRC16 in firmware plus the
   CRC unit. Feasible for device-side enumeration replies; a host-side
   keep-alive/SOF generator is the easier first demo. *Done 2026-09-27
   (`a53a5a7`): `fw/examples/usb_ls_device.s`, simulation only, against a
   Python host model.*
6. **10BASE-T** (the other stretch goal) needs 10 Mbit/s Manchester, i.e.
   2.5 cycles per half-bit at 50 MHz: not an integer, so it needs either a
   100 MHz serializer clock or the DDR output stage in 2c below. Flag it as
   the reason for that RTL item rather than promise it. *Done 2026-09-27
   (`a53a5a7`): `fw/examples/eth10_tx.s` and `eth10_rx.s`, simulation only,
   with no RTL change: at 5.0 cycles per bit the two halves of each bit are 2
   and 3 cycles (`docs/spec/PROGRAMMING.md` section 10).*
7. Protocols where "time is an operand" is the whole story: SENT (nibble
   pulse widths), 1-Wire (reset/presence timing), DMX512/DALI (UART-like
   with break timing), PS/2, JTAG/SWD (the post's list). Each is an
   afternoon of firmware plus a peer model. *Done in part, simulation only:
   JTAG and SWD 2026-09-27 (`a53a5a7`), PS/2 and 1-Wire 2026-09-29
   (`03cf3db`), and, after the RTL freeze with no RTL change, a SENT
   transmitter (`fw/examples/sent_tx.s`: any tick from 2.4 to 108 us in
   24.8 fixed point, every edge at floor() of its exact time) and a
   DMX512-A transmitter (`fw/examples/dmx512_tx.s`: every BREAK, MAB and
   gap to the clock cycle) on 2026-11-10, each against a peer model
   written from secondary sources (the SAE and ANSI texts were not
   available; `docs/STATUS.md`); DALI was not built.*

### 2b. Verification (the judges' stated emphasis)

1. **Formal ISA checking in the riscv-formal style.** *Done 2026-09-16: `formal/isa/` (TFI trace, spec model, BMC-30 checks, covers, fixed-cost check, equivalence proof, 10 planted bugs caught).* Add a trace interface
   to the core (one retire channel: order, instruction word, PC before and
   after, rs/rt values read, rd written, memory address/data/mask, TIME),
   write one bounded check per instruction against the ISA.md semantics,
   plus PC-forward/backward, register-file consistency and liveness checks
   ([riscv-formal procedure](https://yosyshq.readthedocs.io/projects/riscv-formal/en/latest/procedure.html),
   [RVFI](https://github.com/YosysHQ/riscv-formal/blob/main/docs/source/rvfi.rst)).
   Then prove with Yosys `eqy` that the core with and without the trace
   interface is equivalent, so the proofs apply to the production core. The
   ISA-level Python model we already use for co-simulation can generate the
   per-instruction expectations. Effort: 2-3 agent days; the payoff is a
   custom-ISA core with machine-checked instruction semantics, which is rare
   in this space.
2. **Mutation testing of the regression.** *Done 2026-09-16: `test/mutation/campaign.py`, `docs/MUTATION.md` (46 faults, 98% killed, 5 gaps closed; suite `protocols`, the twelve protocol modules against their peer models, added 2026-10-19: 73% killed against `test_firmware`'s 29%).* Inject representative RTL faults
   (off-by-one in a timestamp compare, swapped thread select, stuck FIFO
   pointer) and record the kill rate of unit, system, firmware and co-sim
   suites; publish the catalogue (as in
   [this tutorial repo](https://github.com/bvarbanov90/basic-cpu-rtl-verif-tutorial) and the
   [serial-router campaign](https://github.com/rohan-js/serial-router-uvm-verification)).
   Cheap, and it turns "we have 1,400 tests" into a measured number.
3. **Hardcaml port of one block with an equivalence proof.** Port the CRC
   engine or the timed-output unit to Hardcaml, generate Verilog, and prove
   equivalence to the hand-written module (Yosys `eqy` for the sequential
   check; `hardcaml_verify` offers SAT for combinational equivalence and
   NuSMV/BMC for sequential checks:
   [hardcaml_verify](https://ocaml.org/p/hardcaml_verify/latest),
   [Hardcaml paper](https://arxiv.org/html/2312.15035v1)). Two independent
   implementations proven equal is a stronger verification artefact than a
   port alone, and it speaks the judges' language.
4. **Finish the unbounded proofs.** *Done 2026-10-19 (`formal/README.md`):
   FIFO ordering (DEPTH 4 at WIDTH 8 and 32) and timed-output exactness
   (inside the environment the proof states) are proven unbounded by
   k-induction with asserted invariants, fixed instruction cost is proven
   unbounded (with the memory port always granted and the units never
   stalling; a thread's first instruction, stalled units and stolen grants
   are not covered), and so is core-level thread isolation.* *Done 2026-10-20
   (`formal/tio/watcher.sby`, `4c99188`): the watcher contract of ISA.md 4.6
   for both threads, with the `INT` sampler's half of its last bullet, proven
   unbounded; `formal/README.md` lists what it leaves out.* FIFO ordering and
   timed-output exactness were BMC-only (depth 20 and 40); the missing pieces
   were invariants for k-induction, plus a thread-isolation property (thread
   1's activity cannot change thread 0's timing) which is TEMPO's central
   architectural claim. The isolation proof is core-level: thread 0's PC,
   registers and what it drives to the SRAM and the units do not depend on
   thread 1, and the reverse, given identical SRAM and unit answers; shared
   SRAM contents and the shared units are outside it.
5. **AI-assisted verification, documented as such.** The post says the
   organisers expect it; the record of this project already contains the
   evidence: eight parallel agents writing spec-first tests, an independent
   ISS written from the spec, and the co-simulation and peer-model tests
   that found the encoding overflow, the POP duplicate, the serializer
   lifecycle bug and the RDTIME phase offset. Add one experiment: generate
   SymbiYosys properties from ISA.md with an agent and report which ones
   prove, which fail, and why.
6. **Gate-level simulation with SDF** on the final netlist (we have GL sim
   without timing) and a hardware-in-the-loop run on the FPGA build.

### 2c. Architecture (RTL; each needs re-verification, so schedule after
the physical closure)

1. **Half-cycle output timing (DDR output stage).** A negative-edge output
   register per pin doubles edge-placement resolution to 10 ns at 50 MHz
   with a handful of flops, no analog blocks. Anything finer in a
   standard-cell flow means digital DLL/phase-interpolation work of the
   kind used in all-digital CDRs ([Verbeke et al. 2017](https://doi.org/10.1109/jssc.2017.2755690),
   [Sonntag and Stonick 2006](https://doi.org/10.1109/jssc.2006.875292)),
   which is out of scope for a 6x4 tile at 130 nm. The DDR stage is also
   what 10BASE-T needs.
2. **Double-rate input sampling** for edge timestamps (sample on both
   edges, resolve to half a cycle). Same cost class.
3. **Timestamp FIFO on INT/WATCH** (depth 4-8) so bursts of edges are
   captured without the thread having to service each one; this is the
   hardware half of the logic-analyser demo.
4. **Multi-chip time base**: a sync-in pin that resets or captures TIME
   makes two TEMPOs share a timebase, the same PHY-level timestamping idea
   that 10BASE-T1S PTP work relies on ([Microchip AN1847](https://ww1.microchip.com/downloads/aemDocuments/documents/AIS/ApplicationNotes/ApplicationNotes/LAN8650-1-Time-Synch-AN-60001847.pdf)).
   Cheap, and it makes "time is an operand" scale beyond one chip.
5. **Area diet** (planned, not done; the RTL has been frozen since
   `v0.3-signoff`, 2026-09-21): shared CRC datapath, debug read through the
   register-file port, serializer trims; frees room for 1-3 above.

## 3. What not to chase

Sub-nanosecond edge placement, analog PHYs (real 10BASE-T needs an MLT/
transformer front end anyway), and a third thread: the area and timing
budget is better spent on the verification items, which is where the post
puts its weight.

## 4. Suggested order

1. Trigger/glitch scheduler demo and logic-analyser capture (firmware, this
   week; both are unique-functionality items). **Done.**
2. riscv-formal-style ISA checks plus the with/without-trace equivalence
   proof; mutation campaign. **Done: ISA checks, equivalence, and the mutation campaign over all
   suites (`docs/MUTATION.md`).**
3. Hardcaml port of one block with equivalence proof.
4. CAN and USB-LS firmware (**done**, 2026-09-29 and 2026-09-27); DDR output
   stage and timestamp FIFO in RTL, then re-run the physical flow (not done;
   the RTL has been frozen since `v0.3-signoff`, 2026-09-21).
