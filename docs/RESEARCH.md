# Research notes: prior art and candidate additions (2026-09-16)

> Section 1 was re-checked against primary sources on 2026-11-11 and replaced.
> Sections 2-4 (candidate additions, ranked) are the notes of 2026-09-16, kept as
> the record. Several candidates were built later; the "Done" notes inside
> sections 2-4 say which (for example SENT and DMX512-A transmitters on
> 2026-11-10, simulation only).


Purpose: identify credible additions that strengthen TEMPO against the two
things the competition post says it will judge on, "unique functionality" and
"novel approaches to design and verification methodologies", and its explicit
prompts: "look at the PIO state machines on the RP2040 or the PRU cores on TI's
Sitara parts, and consider what you'd do differently", "useful tool for
hardware debugging and reverse engineering", "formal methods, random
constrained tests, AI-assisted verification", "show us anything else your
architecture makes possible" ([post](https://blog.janestreet.com/protocol-emulator-asic-competition/)).

## 1. Where TEMPO sits against the prior art

Re-checked against primary sources on 2026-11-11 and replaced. The 2026-09-16
version of this section contained statements that the check found wrong or
unsupported; they are corrected below.

### 1.1 Scope and method

The survey covers vendor datasheets, reference manuals and application notes
(Raspberry Pi, Texas Instruments, XMOS, Parallax, NXP) and the original PRET
and FlexPRET papers. PDFs were downloaded and read as text where possible.
Where a primary source could not be opened, the claim is marked "not
verified" in the text and listed in 1.5. No search term contained the project
or author name. The TEMPO column below is taken from this repository, not
re-verified here. Quotes are under 15 words and name their source. Bracketed
numbers refer to the source list under the table.

### 1.2 Comparison with the four named families

| | RP2040 PIO (RP2350 in brackets) | TI PRU (PRU-ICSS, ICSSG) | XMOS xCORE | PRET / FlexPRET | TEMPO |
|---|---|---|---|---|---|
| Timing reference | Cycle counting: one instruction per state-machine clock, a 5-bit delay field shared with side-set, a 16.8 fractional clock divider. No timestamp or timer source found in the instruction set [1,2] | Non-pipelined, deterministic core [7]; a separate IEP timer, 64-bit, with compare and capture [6,7]; a per-core CYCLE counter, secondary sources only (not verified) | Per-port 16-bit counters with timed output and timestamped or conditional input; 32-bit 100 MHz timers [9,10] | `deadline` (relative cycle timer) in PRET; `get_time` and `delay_until` (absolute, against a register) in FlexPRET [12-15] | 32-bit timebase; OUTT, INT, the watcher and the serializers take a timestamp register operand |
| Concurrency | 4 state machines per block, 2 blocks [3 blocks, 12] [1,2] | 2 PRU cores per subsystem; ICSSG adds 2 RTU and 2 TX cores, 2 or 3 subsystems per chip [6] | Up to 8 hardware threads per tile, round-robin, guaranteed minimum MIPS [11] | Thread-interleaved pipelines: PRET has 6 threads in 6 stages; FlexPRET has fine-grained threads with flexible slots [13,14] | 2 barrel threads, fixed instruction cost |
| Arithmetic | No add. Jumps on X, Y decrement and X!=Y, invert, bit-reverse, shifts; no AND, OR, XOR [1] | Full 32-bit RISC with MPY/MAC [6] | Full 32-bit CPU [11] | Full ISA (RISC-V for FlexPRET) [14,15] | Small 32-bit RISC, 8 GPRs, bit-field ops |
| Edge capture | `WAIT` on GPIO, pin or IRQ; `JMP PIN`; `IN PINS`; no hardware timestamp [1] | Poll R31 or `wbs`/`wbc`; 16-bit parallel capture; IEP capture inputs; eCAP [6,8] | Conditional input (`pinseq`, `pinsneq`) with timestamp; timeout through a select with a timer [9] | Not in the cores; Zimmer's thesis sketches timed-port hardware and does not add it to FlexPRET [15] | Latched watcher returns the cycle of the edge, with timeout |
| Serialization | OSR and ISR shift registers, autopush, autopull, FIFOs [1] | Hardware 28-bit shift-in and shift-out modes, parallel capture [6] | Serialising buffered ports, transfer widths up to 32, strobes, integer clock divider [9] | Software bit banging on FlexPRET threads [15] | 2 serializers anchored to a timestamp, 24.8 fractional period, rewritable at run time |
| CRC | None in PIO. The DMA sniffer computes CRC-32 and CRC-16-CCITT, fixed polynomials, over DMA-moved data [1,2] | CRC16/32 accelerator on AM64x, AM62x, AM65x and some AM57x and AM437x; none on AM335x [6] | Not found in the xCORE documents read (not searched for) | None found | Per-thread programmable CRC, 8 bits per step |
| Program store | 32 instruction slots per block, shared by its 4 state machines, written by the host [1] | 4 to 16 KB instruction RAM per core, by device [6] | Shared per-tile SRAM, 64 KB on the parts in the flyer [11] | Per-thread scratchpads (PRET) [13] | 1024 x 32 SRAM shared by 2 threads, loaded over SPI |
| Host visibility | The host reads each state machine's PC and current instruction and FIFO levels, and can force-execute an instruction; instruction memory is write-only [1,5] | Debugger support not verified | Debugger and static timing analyser (XTA) [11] | Simulator and FPGA research platforms (not verified) | Every register, PC, TIME, pins and FIFO level readable and single-steppable over SPI CSRs while running |
| Scale | Commercial silicon in RP2040 and RP2350 | 200 to 333 MHz commercial Sitara SoCs [6] | Commercial MCUs; 4 to 8 threads per tile [10,11] | FPGA and research prototypes | About 0.9 mm^2, 130 nm, 24 Tiny Tapeout tiles, 50 MHz, open PDK |

What the table corrects from the 2026-09-16 version:

- PIO: the host can read more state than stated then. SMx_ADDR gives the
  current PC, an SMx_INSTR read gives the instruction currently addressed,
  and writing SMx_INSTR executes an instruction immediately (SDK
  `pio_sm_exec`), so injected IN, PUSH and MOV can move X, Y, ISR and OSR out
  through the FIFOs [1,5]. The quote "debugging directly on the chip is
  technically rather impossible" comes from the community site
  rp2040pio-docs, not from Raspberry Pi [3]. That site also says the state
  registers and instruction memory cannot be read; the datasheet shows the
  first is only partly true. The `in x,32` then `push` idiom itself was not
  found in a primary source (not verified); the mechanism is.
- PIO: the instruction set has no AND, OR or XOR and no add, but it has more
  than "invert": bit-reverse, shifts, rotates, SET of 5-bit constants and
  jumps on !X, X--, !Y, Y--, X!=Y, PIN and !OSRE [1].
- PIO: the datasheet gives a 2-flop input synchroniser, "two cycles of
  latency", bypassable per GPIO (RP2040 datasheet 3.5.6.3). The 1-cycle output
  latency in the 2026-09-16 version comes from a forum thread [4], not the
  datasheet. Four state machines and 32 instructions are per block; RP2040 has
  2 blocks, RP2350 has 3 blocks and 12 state machines [1,2].
- PIO: hardware CRC exists next to the PIO as the DMA sniffer, not in the PIO.
  That PIO data can be sniffed rests on the DMA request table listing the PIO
  FIFOs; it is an inference.
- PRU: serialization is not software only. The PRU has hardware 28-bit
  shift-in and shift-out modes [6]. CRC is not software only: AM64x, AM62x and
  AM65x have a hardware CRC16/32 accelerator, and only AM335x lacks one [6].
  Time does not come only from the IEP timer; a CYCLE counter in the PRU
  control registers is reported by secondary sources only. Instruction RAM is
  4 to 16 KB, not 8 to 16 KB; it is 6 to 12 KB by core type on AM64x. GPI and
  GPO counts are 17 in and 16 out on AM335x and 20 and 20 on AM62x, not "20
  per core" [6]. The TI SDK calls the core a "Non pipelined CPU which is 100% deterministic"
  [7]; "every instruction takes one cycle" is not stated in a primary source
  read, and TI marks some operations multi-cycle [8].
- PRU "JTAG/debugger" is dropped because no source read supports it.
- XMOS: the pipeline depth is not stated here, because the architecture flyer
  figure labels four stages and the programming guide says five [11]. The 64 KB
  per tile holds for the parts in the flyer, not for every xCORE device. The
  nearest relative of the TEMPO watcher is the XMOS conditional input, now in
  the table.
- Propeller 2 is no longer a table column; it is under 1.3 with the corrected
  figures.

Sources for the table (document names are given where no URL was recorded):

1. RP2040 datasheet RP-008371-DS-1, sections 2.5.5.2, 3.1, 3.2.1, 3.4.1 to
   3.4.8, 3.5.6.3: "All PIO instructions execute in one clock cycle."
2. RP2350 datasheet RP-008373-DS-2, section 11.1, 11.1.1, DMA CRC list.
3. rp2040pio-docs (community): https://rp2040pio-docs.readthedocs.io/en/latest/pio-programs.html
4. pico-feedback issue 280: https://github.com/raspberrypi/pico-feedback/issues/280
   (the commenter's identity was not verified)
5. pico-sdk `pio.h`: https://github.com/raspberrypi/pico-sdk/blob/master/src/rp2_common/hardware_pio/include/hardware/pio.h
6. TI SPRAC90G, tables 1-1, 2-1, 3-1, 4-1: https://www.ti.com/lit/an/sprac90g/sprac90g.pdf
7. TI MCU+ SDK, AM64x PRU guide: https://software-dl.ti.com/mcu-plus-sdk/esd/AM64X/latest/exports/docs/api_guide_am64x/COMPONENT_PRU_GUIDE_INTRO.html
8. TI SPRUIJ2 (PRU assembly reference), Table 3 and the `wbs` entry; no URL recorded.
9. XMOS, "Introduction to XS1 ports", XM004136A, sections 1.1 to 4.2: "Port counters are 16-bit"; no URL recorded.
10. XMOS AN03000 (timers): https://www.xmos.com/documentation/XM-015252-AN/html/doc/rst/an03000.html ; AN03001 (clock blocks and ports): https://www.xmos.com/documentation/XM-015254-AN/html/doc/rst/an03001.html
11. XMOS architecture guide: https://www.xmos.com/documentation/XM-014363-PC/html/prog-guide/arch-hw-guide/index.html ; xCORE Architecture Flyer XM-005135-PC (no URL recorded); Timing Analyzer manual: https://www.xmos.com/documentation/XM-001727-PC/html/
12. Ip and Edwards, "A Processor Extension for Cycle-Accurate Real-Time Software", EUC 2006, LNCS 4096, pp. 449-458: https://www.cs.columbia.edu/~sedwards/papers/ip2006processor.pdf
13. Lickly, Liu, Kim, Patel, Edwards, Lee, "Predictable Programming on a Precision Timed Architecture", CASES 2008, DOI 10.1145/1450095.1450117: https://www.cs.columbia.edu/~sedwards/papers/lickly2008predictable.pdf . Also Edwards and Lee, "The Case for the Precision Timed (PRET) Machine", DAC 2007, DOI 10.1145/1278480.1278545.
14. Zimmer, Broman, Shaver, Lee, "FlexPRET", RTAS 2014, pp. 101-110; tech report UCB/EECS-2013-172: https://www2.eecs.berkeley.edu/Pubs/TechRpts/2013/EECS-2013-172.html
15. Zimmer, PhD thesis, UCB/EECS-2015-181 (2015-08), sections 2.3.1, 3.3, 3.6.1, 5.2: https://www2.eecs.berkeley.edu/Pubs/TechRpts/2015/EECS-2015-181.pdf

### 1.3 Other relatives

- **Parallax Propeller 1** (P8X32A datasheet Rev 1.4, 4.6 and instruction
  table): 8 cogs, a global read-only 32-bit System Counter, and `WAITCNT D,S`,
  "Wait for CNT = D, then add S into D", an absolute-time wait on a register
  that repeats by adding S; `WAITPEQ` and `WAITPNE` wait for pin patterns. It has
  no capture-with-timestamp instruction; a cog reads CNT. This is the closest
  relative of an absolute wait on a register. Read through a search extract of
  https://cdn.sparkfun.com/datasheets/Dev/Propeller/Propeller-P8X32A-Datasheet-v1.4.0_1.pdf
  (not verified against the full text).
- **Parallax Propeller 2** (P2X8C4M64P datasheet, 2021-07-09): 8 cogs, a
  64-bit free-running counter, `GETCT`, `ADDCT1` and `WAITCT1` with an optional
  timeout, and 64 smart pins with autonomous modes: synchronous serial up to
  clock/2, asynchronous serial up to clock/3, NCO, PWM, quadrature, "16
  different 32-bit measurements" (datasheet feature list). The 512-long cog RAM
  figure in the 2026-09-16 version is not verified and is removed.
- **Motorola TPU and Freescale eTPU**: a microengine serving timer channels
  against time-base registers. TPU: 16 channels, two 16-bit time bases, 16-bit
  capture and match registers per channel (TPU Reference Manual, 1.2:
  https://www.nxp.com/docs/en/reference-manual/TPURM.pdf). eTPU: 24-bit time
  bases, two action units per channel, "TCRs can be read but not written by
  the host" (https://www.nxp.com/docs/en/user-guide/AN2933.pdf ,
  https://www.nxp.com/docs/en/application-note/AN4756.pdf). Capture of the time
  base on an edge and output at a match are done in channel hardware. Host
  visibility of the engines was not verified.
- **NXP FlexIO**: 32-bit shifters, 16-bit timers and pins, used to emulate
  UART, SPI, I2C, I2S and LIN. The timers are baud counters and triggers, with
  no timestamp operand (https://www.nxp.com/docs/en/application-note/AN12174.pdf).
  The four nxp.com links in this item and the one above returned HTTP 404 when
  checked on 2026-12-27; NXP's document numbers are TPURM, AN2933, AN4756 and
  AN12174. This section was last revised on 2026-11-11.
- **CDC 6600 peripheral processors and other barrel processors**: ten
  peripheral processors time-shared on one set of logic through a register
  "barrel" (Thornton, "Design of a Computer: The Control Data 6600", 1970, not
  read; the description is from Zimmer's thesis chapters 2 and 5.2 and a
  secondary extract). Zimmer also notes the TI PRUs as single-threaded [15].
  Ubicom IP2022 and Scenix SX run "soft peripherals" on a deterministic RISC;
  no evidence was found that they are barrel-threaded, and none is claimed.
- **Glasgow Interface Explorer**: an FPGA board (iCE40 on revC, ECP5 on revD)
  with per-applet gateware in Amaranth. Its documentation advertises a "built-in
  cycle-accurate logic analyzer", and a caution on the same page says it was
  removed from the codebase (https://glasgow-embedded.org/en/intro.html). The
  2026-09-16 version described the analyser as present; that is stale. Glasgow
  stays in the list as a debugging and reverse-engineering tool, not as a
  timing-model comparison.
- **Baochip-1x BIO** (2026): four PicoRV32 RV32E cores with private 4 KiB
  instruction memory; registers x16 to x19 are blocking 8-deep FIFOs and the x20
  "quantum" register halts a core until a divider pulse or GPIO event. A 22 nm
  open-source SoC; its author gives timing by cycle counting or quantum snap
  (https://www.bunniestudios.com/blog/2026/bio-the-bao-i-o-coprocessor/,
  blog post of 2026-03-21, first 100,000 characters read).
- **MCU input-capture and output-compare timers**: a free-running counter with
  capture on an edge and compare for a pin action is a standard feature; the
  TPU and eTPU manuals above are concrete instances. No general-purpose MCU
  timer manual was looked up.
- **Other PRET-line work**: Bui, Lee, Liu, Patel, Reineke, "Temporal Isolation
  on Multiprocessing Architectures", DAC 2011, pp. 274-279
  (https://ptolemy.berkeley.edu/projects/chess/pubs/839.html), listed from its
  abstract page only. PTARM (thread-interleaved, ARM ISA) and Patmos / T-CREST
  (single-threaded; link seen, unread: https://www.jopdesign.com/doc/patmos.pdf)
  are mentioned second-hand and not verified.
- **Open re-implementations of PIO on FPGA** exist
  (https://github.com/jeras/fpga_pio; a second, lawrie/fpga_pio, was seen in a
  search listing only).

### 1.4 What is in prior work and what we did not find

In prior work, with the source:

- Timed port I/O with a time operand, timestamped input, and conditional input
  with a timestamp: XMOS XS1 ports. Hardware serialisers on ports: XMOS.
- Cores that read a global counter and wait for an absolute value held in a
  register: Propeller 1 `WAITCNT`, Propeller 2 `ADDCT1` and `WAITCT1` with
  timeout, FlexPRET `delay_until`.
- Capture and compare on a time base in per-channel hardware, serviced by a
  small programmable engine: Motorola TPU and Freescale eTPU. Edge timestamps
  are standard in MCU timers.
- Thread-interleaved, hazard-free pipelines for I/O and real-time work: the
  CDC 6600 peripheral processors, PRET and FlexPRET. Two hazard-free threads
  with fixed instruction costs also describe PRET (Lickly 2008).
- A `deadline` or `delay_until` instruction giving cycle-exact software timing,
  used for bit-banged video and serial: Ip and Edwards, Lickly et al.
- A port that "could read or write directly at a specified time", described on
  a thread-interleaved timing-instruction core as a possible extension, citing
  XMOS and declining to add it: Zimmer's thesis, section 3.6.1. It is a design
  sketch, not an implementation.
- Shifters plus timers for protocol emulation: NXP FlexIO. Small PIO-style
  state machines: RP2040. An open PIO-like I/O coprocessor in silicon:
  Baochip BIO (2026).
- A 16.8 fractional per-bit clock divider: RP2040 PIO. It has the same form as
  TEMPO's 24.8 period but is not anchored to a timestamp.

Combinations and details we did not find in prior work. These are search
results, not assertions about all prior art.

1. A minimal core on which the timestamp is an ordinary register operand of a
   family of general I/O instructions (drive, sample, watch, serialise).
   Closest: XMOS (time is a port-clocked 16-bit operand set through a trigger
   or timed statement) and the Propeller (a counter register compared by a
   wait). Searched: the XMOS XS1 ports documents, the Propeller 1 and 2
   datasheets, the FlexPRET thesis, the TPU and eTPU manuals. Instruction-set
   encodings were not read exhaustively.
2. A watcher that returns the exact edge cycle into a general register, with a
   timeout, with the thread parked in one instruction. Closest: XMOS
   conditional input (a timestamp is set when the condition is met) plus a
   select with a timer for the timeout, which are two resources with the
   timeout as a separate event; eTPU capture with a window mask; Propeller 2
   smart pins with `WAITSE1` and a timeout. Same sources searched.
3. Serializers anchored at a given timestamp, with a fractional bit period
   that can be rewritten while running, used for software clock recovery and
   LIN bit-rate learning. Closest: XMOS timed serialisation (starts at a
   port-counter value, integer divider), the PIO fractional divider, FlexIO
   timers, Propeller 2 smart-pin serial modes. Only documentation of those
   families was searched; patent literature and soft-UART and auto-baud
   conference papers were not.
4. Machine-checked proofs of fixed instruction cost and thread isolation in an
   I/O core. Closest: XMOS XTA (static timing analysis of compiled code) and
   WCET-oriented PRET designs. We found no published formal proof artefacts for
   XMOS, PRU, PIO or FlexPRET; FlexPRET's thesis reports analysis and
   evaluation, as far as read. The search for "formal verification" was not
   run against every source.
5. The packaging: about 0.9 mm^2 in 130 nm on an open PDK (Tiny Tapeout). We
   found no earlier Tiny Tapeout design of this kind. The hits were general
   CPUs (UART- or SPI-loaded RISC-V and 8-bit cores, an 8-bit MCU with an I/O
   mux, tinypipcore) and not timestamp-I/O engines. The gallery pages were not
   crawled, so this is "found none", not "none exists".

Searches made, as phrased: "Tiny Tapeout timestamped I/O programmable protocol
state machine CPU"; "open source Verilog RP2040 PIO clone ... tiny tapeout OR
openMPW"; GitHub repository search "timestamped GPIO output cycle-accurate
programmable I/O processor verilog protocol emulator" (zero hits). Plus the
vendor and paper sources named above.

Strongest wording the evidence supports: we found no prior design that
combines items 1 to 3, that is, a timestamp register operand across drive,
sample, watch and serialise, a one-instruction watcher that returns the edge
cycle or a timeout, and timestamp-anchored serializers with a fractional
period that software can rewrite, in one instruction set. Time as an operand is
not claimed as new: XMOS, the Propeller, FlexPRET and Zimmer's thesis cover
large parts of it.

What TEMPO does differently from PIO and PRU, stated narrowly: a program's
timing does not depend on how many instructions run between events (XMOS and
the Propeller have this too, PIO does not); there is an ALU and a memory the
size of a small RISC core; two threads have fixed instruction costs (as in
PRET); and the host can read and single-step every register while the core
runs. PIO's host can already read the PC and the current instruction (1.2), so
the difference is in the completeness of the view, not its existence.

### 1.5 Not verified

Primary sources that could not be read, and the statements that rest on
secondary sources:

- A primary sentence that PRU instructions take one cycle each (tried SPRUIJ2,
  the AM64x SDK page; SPRUHF8 was blocked).
- The PRU CYCLE register: only TI E2E forum threads and a community page; the
  reference manual register page was not readable. The IEP details at quote
  level (TRM SPRUIM2H, too large for the fetcher) come from a search summary of
  it; the SPRAC90G rows and the SDK guide support the IEP's existence.
- PRU debugger and JTAG support; host visibility of the TPU and eTPU.
- XMOS: the exact XC timed-I/O operator spellings (reached only through search
  summaries); AN10070 and the select-with-timer timeout at quote level;
  whether xCORE has a CRC unit (not searched); newer xcore parts' memory size.
- PTARM and Patmos primary papers; the Bui et al. full text; the FlexPRET RTAS
  DOI.
- The CDC 6600 primary text (Thornton 1970); the Propeller 1 datasheet beyond a
  search extract.
- The pico-feedback commenter's identity; the RP2040 and RP2350 system clock
  rate; the `in x,32` / `push` idiom for reading PIO state.
- The TEMPO column, which is copied from this repository and was not
  re-verified.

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
   program can express it (no timestamp source, no add).
2. **Timestamped logic-analyser capture.** *Done 2026-09-16: `fw/examples/la.s` + `tools/tempo/la.py`, `test_fw_la_uart_pulses`, `test_fw_la_spi_decode`.* A firmware mode that logs
   (timestamp, pin vector) on every change into SRAM and streams it out over
   the host SPI, i.e. the logic analyser that Glasgow's documentation advertises for debugging
   bidirectional protocols (its caution says it was removed; section 1.3). Reuses INT/WATCH and the H2C/C2H FIFOs.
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
   custom-ISA core with machine-checked instruction semantics (section 1.4
   records that no published proofs were found for the compared cores).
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
   week; both are functionality items). **Done.**
2. riscv-formal-style ISA checks plus the with/without-trace equivalence
   proof; mutation campaign. **Done: ISA checks, equivalence, and the mutation campaign over all
   suites (`docs/MUTATION.md`).**
3. Hardcaml port of one block with equivalence proof.
4. CAN and USB-LS firmware (**done**, 2026-09-29 and 2026-09-27); DDR output
   stage and timestamp FIFO in RTL, then re-run the physical flow (not done;
   the RTL has been frozen since `v0.3-signoff`, 2026-09-21).
