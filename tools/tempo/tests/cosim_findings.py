"""The directed reproducers of co-simulation findings 15-22 and 24-26 (docs/spec/VERIFICATION.md
section 8) and their controls, with the values the RTL gives. Each runs on thread 0
alone, with no stimulus and IRQ mask 0, started as the co-simulation starts the ISS
(cosim.common.iss_machine: the harness's pad baseline, the CTRL write, align_start(0),
the start the RTL harness calibrates to). The values are thread 0's registers at the
halt, confirmed on the RTL under Icarus (test/cosim/test_findings_probe.py) and on the
generic netlist (lanes/tests/test_whatif.py).

Used by tests/test_iss_cosim_findings.py, lanes (tests/test_whatif.py,
tests/test_iss_vec.py, fastiss.py's load-time self-test) and test/cosim."""


def _edit(src, *pairs):
    for old, new in pairs:
        assert src.count(old) == 1, old
        src = src.replace(old, new)
    return src


# 15: a SIN pops the result register in the cycle a new word completes (one thread; NRZ
# timeline receiver on pin 3, 1-bit words, period 4.5)
F15_SRC = """
        li r3, 0x10060
        scfg 0, r3
        li r3, 0x480        ; SPER 4.5
        sper 0, r3
        rdtime r3
        addi r3, r3, 4
        sstart 0, r3
        sin r1, 0, 1        ; arm, pop word 1
        sin r2, 0, 1        ; pop word 2
        nop
        nop
        nop
        sin r6, 0, 1        ; pops the waiting word in the cycle the next word completes
        sstat r4, 0         ; RTL 0x10012 (overrun), ISS before the fix 0x10011
        halt 1
"""

# 16: an SCFG flips msb_first while an armed receiver is in the middle of a word (NRZ
# timeline receiver on SER1, pin 0 driven by POUT, period 8.0)
F16_SRC = """
        li r1, 255
        pincfg r1
        clrp 1
        li r1, 0x10000      ; rx_en, in_pin 0, NRZ timeline, LSB first
        scfg 1, r1
        li r1, 0x800        ; SPER 8.0
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8        ; arm; word 1 = 0x00
        setp 1              ; the first five bits of word 2 are 1
        rdtime r4
        waitt r4, 28
        li r1, 0x210000     ; the same configuration with msb_first, no SSTOP
        scfg 1, r1
        clrp 1              ; the last three bits of word 2 are 0
        sin r3, 1, 8        ; RTL 0x18, ISS before the fix 0xf8
        halt 0
"""

# 16, transmit side: an SCFG flips msb_first while SER0 is in the middle of a timeline word;
# SER1 receives it back from the uio[2] pad, LSB first. The trailing WAITT puts the last idle
# edge inside the co-simulation's window (halt + 2).
F16_TX_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs: SER1 reads uio[2] back
        li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first
        scfg 0, r1
        li r1, 0x10040      ; SER1: rx_en, in_pin 2, NRZ timeline, LSB first
        scfg 1, r1
        li r1, 0x1000       ; SPER 16.0
        sper 0, r1
        sper 1, r1
        li r2, 0x5a3c       ; word A
        sout 0, r2, 16
        li r2, 0xb2e1       ; word B
        li r6, 0x208002     ; SER0's configuration with msb_first
        rdtime r1
        addi r1, r1, 40
        addi r5, r1, 8      ; SER1 samples mid-cell
        sstart 1, r5
        sstart 0, r1
        sout 0, r2, 16      ; B follows A with no gap
        sin r3, 1, 16       ; arm; word A: 0x5a3c on both
        waitt r1, 332       ; inside B's bit 4
        scfg 0, r6          ; msb_first from B's bit 5 on, no SSTOP
        sin r4, 1, 16       ; word B as sent: RTL 0x8741, ISS before the fix 0xe9a1
        waitt r1, 520       ; the line back at idle (B ends at r1 + 512)
        halt 0
"""

# the same from the other end: MSB first to LSB first
F16_TX_REV_SRC = _edit(
    F16_TX_SRC,
    ("li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first",
     "li r1, 0x208002     ; SER0: tx_en, out_pin 2, NRZ timeline, MSB first"),
    ("li r6, 0x208002     ; SER0's configuration with msb_first", "li r6, 0x8002       ; the same with LSB first"),
    ("word A: 0x5a3c on both", "word A: 0x3c5a on both"),
    ("scfg 0, r6          ; msb_first from B's bit 5 on", "scfg 0, r6          ; LSB first from B's bit 5 on"),
    ("RTL 0x8741, ISS before the fix 0xe9a1", "RTL 0xb2ed, ISS before the fix 0x5c2d"))

# ... and Manchester (linecode 2, period 32.0)
F16_TX_MANCH_SRC = _edit(
    F16_TX_SRC,
    ("li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first",
     "li r1, 0x808002     ; SER0: tx_en, out_pin 2, Manchester timeline, LSB first"),
    ("li r1, 0x1000       ; SPER 16.0", "li r1, 0x2000       ; SPER 32.0"),
    ("li r6, 0x208002 ", "li r6, 0xa08002 "),
    ("addi r5, r1, 8      ; SER1 samples mid-cell",
     "addi r5, r1, 24     ; SER1 (NRZ) samples the second half-bit (= the bit)"),
    ("waitt r1, 332 ", "waitt r1, 664 "),
    ("waitt r1, 520       ; the line back at idle (B ends at r1 + 512)",
     "waitt r1, 1040      ; the line back at idle (B ends at r1 + 1024)"))

# 17: the pad synchronizers at the first instruction (the pads settled since the boot)
F17_WATCH_SRC = """
        watch 0, 2          ; TIME 1: rising edge on uio[0] (pulled up, never moves)
        li r3, 40
        waite r2, r3        ; RTL 0x29 (timeout), ISS before the fix 0x2 (phantom edge)
        rdstat r4           ; RTL 0x2 (TO), ISS before the fix 0x0
        halt 0
"""

# PINS [18:16] are the host's SPI pins, left out as gen.py's INP_MASK leaves them out: at
# TIME 1-3 they still carry the tail of the host's CTRL write under SpiHost (SCK = clk/8;
# the RTL reads 0x100ff, 0xff), and are idle under the lanes' host (SCK = clk/2; 0x200ff)
F17_INP_SRC = """
        inp r1              ; TIME 1: RTL 0xff, ISS before the fix 0x0
        inp r2              ; TIME 3: 0xff on both
        andi r1, r1, 65535  ; PINS [15:0]
        andi r2, r2, 65535
        halt 0
"""

# 18: tx_bits_left of a 32-bit word in a clocked mode between the drive and the sample of
# its last bit (SER0 as an SPI slave, cpol 0, cpha 0, LSB first, out pin 2, in pin 3, clock
# on uo[4] = POUT bit 12 toggled by software)
F18_SRC = """
        li r1, 176226       ; out_pin 2 | in_pin 3 | clk_pin 12 | tx_en | clk_src
        scfg 0, r1
        sstart 0, r0
        li r2, 0x89ABCDEF
        sout 0, r2, 32
        nop
        nop
        li r4, 31
L1:
        setp 0x1000         ; leading edge: sample
        clrp 0x1000         ; trailing edge: drive the next bit
        djnz r4, L1
        nop
        nop
        sstat r3, 0         ; RTL 0x2014 (tx_bits_left 32), ISS before the fix 0x14 (0)
        halt 0
"""


# 19: tx_en does not stop the transmitter: a timeline word goes on unseen while it is clear (SER0, NRZ
# timeline on uio[2], period 8.0; tx_en cleared inside bit 4 and set again inside bit 9)
F19_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs
        li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first
        scfg 0, r1
        li r1, 0x800        ; SPER 8.0
        sper 0, r1
        li r2, 0xf0f0
        sout 0, r2, 16
        li r5, 0x2          ; the same configuration without tx_en
        li r6, 0x8002
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 36        ; inside bit 4
        scfg 0, r5          ; tx_en off, no SSTOP
        waitt r1, 76        ; inside bit 9
        sstat r3, 0         ; RTL 0x614 (6 bits left), ISS before the fix 0xb14 (the word frozen)
        scfg 0, r6          ; tx_en on: the RTL shows bits 10-15, the old ISS sent bits 5-15
        waitt r1, 140
        halt 0
"""

# ... and with tx_en clear from the start, a second SOUT waits for the first word to load
F19_HOLD_SRC = """
        li r1, 0x2          ; SER0: out_pin 2, NRZ timeline, tx_en clear
        scfg 0, r1
        li r1, 0x400        ; SPER 4.0
        sper 0, r1
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        li r2, 0x1234
        sout 0, r2, 8
        sout 0, r2, 8       ; the hold register frees when the first word loads
        sstat r3, 0         ; RTL 0x71c; ISS before the fix: the second SOUT never completed
        halt 0
"""

# ... Manchester (linecode 2, period 16.0): tx_en set again inside the second half of bit 9 shows
# that half, as the half-bit event also runs with tx_en clear
F19_MANCH_SRC = _edit(
    F19_SRC,
    ("li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first",
     "li r1, 0x808002     ; SER0: tx_en, out_pin 2, Manchester timeline, LSB first"),
    ("li r1, 0x800        ; SPER 8.0", "li r1, 0x1000       ; SPER 16.0"),
    ("li r5, 0x2          ;", "li r5, 0x800002     ;"),
    ("li r6, 0x8002", "li r6, 0x808002"),
    ("waitt r1, 36 ", "waitt r1, 72 "),
    ("waitt r1, 76        ; inside bit 9", "waitt r1, 154       ; inside the second half of bit 9"),
    ("sstat r3, 0         ; RTL 0x614 (6 bits left), ISS before the fix 0xb14 (the word frozen)",
     "sstat r3, 0         ; RTL 0x614 (6 bits left)"),
    ("scfg 0, r6          ; tx_en on: the RTL shows bits 10-15, the old ISS sent bits 5-15",
     "scfg 0, r6          ; tx_en on: the second half of bit 9, then bits 10-15"),
    ("waitt r1, 140", "waitt r1, 280"))

# ... and in a clocked mode: an external-clock slave (clock uo[4] = POUT bit 12, held low) with tx_en
# clear loads a word at once and, cpha 0, drives its bit 0 on the load; setting tx_en shows it
F19_SLAVE_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs
        clrp 0x1000         ; the slave's clock low
        li r1, 0x23062      ; SER0: slave, clk_pin 12, out_pin 2, in_pin 3, cpol 0, cpha 0, LSB first, tx_en clear
        scfg 0, r1
        sstart 0, r0
        li r2, 0x5
        sout 0, r2, 4       ; loads at once: bit 0 (1) on the line, unseen
        li r1, 0x2B062      ; the same with tx_en
        scfg 0, r1          ; uio[2] shows the line
        nop
        nop
        nop
        inp r3
        andi r3, r3, 4      ; RTL 0x4, ISS before the fix 0 (the line was left idle)
        sstat r4, 0
        sstop 0
        nop
        halt 0
"""

# 20: one word register for every mode: an SCFG from timeline to SPI master mid-word (no
# SSTOP) goes on with the word and runs the master clock on uo[5] (pin 13)
F20_SRC = """
        li r1, 255
        pincfg r1
        li r1, 0x8002       ; SER0: tx_en, out_pin 2, NRZ timeline, LSB first
        scfg 0, r1
        li r1, 0x800        ; SPER 8.0
        sper 0, r1
        li r2, 0xf0f0
        sout 0, r2, 16
        li r5, 0x4B462      ; the same unit as an SPI master: clk_gen, clk_pin 13, in_pin 3
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 36        ; inside bit 4
        scfg 0, r5          ; no SSTOP
        waitt r1, 60
        sstat r3, 0         ; RTL 0x814 (the word goes on), ISS before the fix 0x10 (no word, no clock)
        waitt r1, 200
        sstat r4, 0         ; 0x10 on both
        halt 0
"""

# ... and from SPI master to timeline mid-word, a second word queued: the timeline boundaries
# send the rest of the master's word before the queued one loads
F20_REV_SRC = """
        li r1, 255
        pincfg r1
        li r1, 0x4B462      ; SER0: SPI master, out_pin 2, in_pin 3, clk_pin 13, cpol 0, cpha 0, LSB first
        scfg 0, r1
        li r1, 0x800        ; SPER 8.0
        sper 0, r1
        li r2, 0xf0f0
        sout 0, r2, 16
        li r2, 0x5555
        li r5, 0x8002       ; the same unit as an NRZ timeline unit
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        sout 0, r2, 8       ; queued behind the first word
        waitt r1, 36        ; inside bit 4
        scfg 0, r5          ; no SSTOP
        waitt r1, 60
        sstat r3, 0         ; RTL 0x71c, ISS before the fix 0x514 (the queued word loaded at once)
        waitt r1, 300
        sstat r4, 0         ; 0x30 on both (underrun)
        halt 0
"""

# ... and a clocked word whose bits have all been driven is not ended by timeline boundaries: an
# external-clock slave (clock uo[4] = POUT bit 12 toggled by software, cpol 0, cpha 0) after 7 edge
# pairs of an 8-bit word (every bit driven, 7 sampled), switched to NRZ timeline, stays busy
F20_DRIVEN_SRC = """
        li r1, 255
        pincfg r1
        li r1, 176226       ; SER0: slave, clk_pin 12, out_pin 2, in_pin 3, tx_en, cpol 0, cpha 0
        scfg 0, r1
        sstart 0, r0
        li r2, 0xA5
        sout 0, r2, 8
        nop
        nop
        li r4, 7
L1:
        setp 0x1000         ; leading edge: sample
        clrp 0x1000         ; trailing edge: drive the next bit
        djnz r4, L1
        li r1, 0x200        ; SPER 2.0
        sper 0, r1
        li r1, 0x8002       ; the same unit as an NRZ timeline unit, no SSTOP
        scfg 0, r1
        rdtime r5
        waitt r5, 200
        sstat r3, 0         ; RTL 0x14 (busy, 0 bits left), ISS before the fix 0x30 (ended, underrun)
        sstop 0
        nop
        halt 0
"""

# ... and a Manchester half-bit repeats the bit of the last transmit event, also a clocked drive edge: an
# SPI master (cpha 0) sending 0x5a on uio[2], switched to Manchester timeline between its boundary at t0 + 16
# (a sample edge) and its half-bit at t0 + 24, which repeats bit 1, driven at t0 + 8
F20_MANCH_SRC = """
        li r1, 255
        pincfg r1
        li r1, 0x84B462     ; SER0: SPI master, clk_pin 13, out_pin 2, in_pin 3, cpol 0, cpha 0, LSB first
        scfg 0, r1
        li r1, 0x1000       ; SPER 16.0
        sper 0, r1
        li r2, 0x5a
        sout 0, r2, 8       ; loads at once: bit 0 on the line
        li r5, 0x808002     ; the same unit as a Manchester timeline unit (linecode 2)
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 16        ; the master's second boundary
        scfg 0, r5          ; no SSTOP
        waitt r1, 29
        inp r3
        andi r3, r3, 4      ; uio[2] after the half-bit: RTL 0x4 (bit 1), ISS with no drive-edge record 0
        sstat r4, 0
        sstop 0
        nop
        halt 0
"""

# ... and SSTART and SSTOP clear that record (tempo_ser.v:269, 281): SER0 sends 0xff (Manchester timeline on
# uio[2], period 16.0), is switched to an SPI master (cpha 0) at bit 3's boundary, drives bit 4 at TIME 83, is
# restarted by SSTART at TIME 89 (no SSTOP; the master's boundary is a sample edge, no transmit event), then
# switched back to Manchester timeline before the master's first half-bit, which then drives the idle level
F20_LASTACT_SRC = """
        li r1, 255
        pincfg r1
        li r1, 0x808002     ; SER0: tx_en, out_pin 2, Manchester timeline, LSB first, idle 0
        scfg 0, r1
        li r1, 0x1000       ; SPER 16.0
        sper 0, r1
        li r2, 0xff
        sout 0, r2, 8
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 40        ; inside bit 2
        nop                 ; no SSTOP
        li r1, 0x84B462     ; the same unit as an SPI master: clk_gen, clk_pin 13, in_pin 3, cpol 0, cpha 0
        scfg 0, r1
        li r1, 0x2000       ; SPER 32.0
        sper 0, r1
        li r5, 0x808002
        rdtime r1
        addi r1, r1, 4
        sstart 0, r1        ; clears the record of the last bit sent
        waitt r1, 2         ; after the master's first boundary, before its half-bit at t0 + 16
        scfg 0, r5          ; Manchester timeline again, no SSTOP
        waitt r1, 22
        inp r3
        andi r3, r3, 4      ; uio[2] after the half-bit: RTL 0 (idle), ISS before the fix 0x4 (the stale bit)
        sstat r4, 0
        waitt r1, 70
        sstop 0
        nop
        halt 0
"""

# 21: a receive-only SPI master's clock starts from the registered arm (SER1, clock on uo[5] =
# pin 13, in pin 0 pulled up, period 4.0): the SIN's arm lands on a boundary here, so the ISS
# before the fix drove one clock cycle early (pad edges from TIME 18 against the RTL's 22; the
# registers agree). The clock runs while the receiver is armed: SSTOP ends it inside the
# co-simulation's window.
F21_SRC = """
        li r1, 0x53400      ; SER1: rx_en, clk_gen, clk_pin 13, in_pin 0, cpol 0, cpha 0, no tx_en
        scfg 1, r1
        li r1, 0x400        ; SPER 4.0
        sper 1, r1
        rdtime r1
        addi r1, r1, 6
        sstart 1, r1
        sin r2, 1, 4        ; arm, in a boundary cycle
        sstat r3, 1
        sstop 1
        nop
        halt 0
"""

# 22: external clock edges are detected against the previous cycle's clk_pin level in every mode:
# a timeline receiver whose clk_pin rose after its SSTART, switched to an external-clock slave
# (no SSTOP), sees no edge (SER1, in pin 0, clk_pin 12 = uo[4] = POUT bit 12, period 64.0)
F22_SRC = """
        li r1, 255
        pincfg r1
        clrp 0x1001
        li r1, 0x13000      ; SER1: rx_en, in_pin 0, clk_pin 12 (unused), NRZ timeline
        scfg 1, r1
        li r1, 0x4000       ; SPER 64.0
        sper 1, r1
        li r5, 0x33000      ; the same unit as an external-clock slave, cpol 0
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 4        ; arm; word 1
        setp 0x1000         ; uo[4] high
        nop
        nop
        nop
        nop
        scfg 1, r5          ; no SSTOP
        nop
        nop
        nop
        nop
        sstat r3, 1         ; RTL 0x40010 (4 bits left), ISS before the fix 0x30010 (a phantom edge sampled)
        halt 0
"""


# 24: the ISS's power-on state differs from the RTL reset: a unit used before its first SCFG runs
# the reset configuration, cfg_q = 0 (tempo_ser.v:325), so msb_first = cfg_q[21] = 0 (LSB first);
# the ISS started SerState.msb_first at 1. SER1 receives on pin 0 (in_pin 0, NRZ timeline),
# driven by POUT, period 8.0
F24_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs: pin 0 shows POUT bit 0
        clrp 1
        li r1, 0x800        ; SPER 8.0; no SCFG: in_pin 0, NRZ timeline, cfg_q 0
        sper 1, r1
        rdtime r1
        addi r1, r1, 8
        sstart 1, r1
        sin r2, 1, 8        ; arm; word 1 = 0x00
        setp 1              ; the first four bits of word 2 are 1
        rdtime r4
        waitt r4, 28
        clrp 1              ; the last four are 0
        sin r3, 1, 8        ; RTL 0xf (LSB first), ISS before the fix 0xf0 (MSB first)
        sstat r5, 1
        halt 0
"""

# 24, transmit side: SER0 sends 0x01 (8 bits) with no SCFG, so its first bit goes out in the reset bit
# order (RTL bit 0 = 1, the ISS before the fix bit 7 = 0); an SCFG inside bit 0's cell connects the
# unit to uio[2] (tx_en, out_pin 2, LSB first), and the pad shows that bit until the next boundary
F24_TX_SRC = """
        li r1, 255
        pincfg r1           ; uio[7:0] outputs
        li r1, 0x800        ; SPER 8.0; no SCFG
        sper 0, r1
        li r2, 1
        sout 0, r2, 8
        li r3, 0x8002       ; tx_en, out_pin 2, NRZ timeline, LSB first
        rdtime r1
        addi r1, r1, 8
        sstart 0, r1
        waitt r1, 2         ; inside bit 0's cell
        scfg 0, r3
        waitt r1, 6
        inp r4
        andi r4, r4, 4      ; uio[2]: RTL 0x4 (bit 0 of 0x01), ISS before the fix 0 (bit 7)
        sstat r5, 0
        waitt r1, 72        ; the word over (its last boundary is r1 + 56)
        halt 0
"""

# ... and its controls, where the two always agreed: an explicit SCFG before SPER, LSB first (0) or
# MSB first (0x200000)
F24_SCFG0_SRC = _edit(
    F24_SRC,
    ("        li r1, 0x800        ; SPER 8.0; no SCFG: in_pin 0, NRZ timeline, cfg_q 0",
     "        scfg 1, r0          ; in_pin 0, NRZ timeline, LSB first\n        li r1, 0x800        ; SPER 8.0"),
    ("RTL 0xf (LSB first), ISS before the fix 0xf0 (MSB first)", "0xf on both"))
F24_SCFG_MSB_SRC = _edit(
    F24_SRC,
    ("        li r1, 0x800        ; SPER 8.0; no SCFG: in_pin 0, NRZ timeline, cfg_q 0",
     "        li r1, 0x200000     ; in_pin 0, NRZ timeline, MSB first\n        scfg 1, r1\n"
     "        li r1, 0x800        ; SPER 8.0"),
    ("RTL 0xf (LSB first), ISS before the fix 0xf0 (MSB first)", "0xf0 on both"))
F24_TX_SCFG0_SRC = _edit(
    F24_TX_SRC,
    ("        li r1, 0x800        ; SPER 8.0; no SCFG",
     "        scfg 0, r0          ; out_pin 0, NRZ timeline, LSB first, tx_en clear\n"
     "        li r1, 0x800        ; SPER 8.0"),
    ("RTL 0x4 (bit 0 of 0x01), ISS before the fix 0 (bit 7)", "0x4 on both (bit 0 of 0x01)"))



# 25: CRCPOLY latches the polynomial left-aligned at the width in force when it executes,
# poly_l <= rs << (32 - width) (tempo_crc.v:87-88); CRCCFG writes only the width (tempo_crc.v:79-80),
# so a width change after CRCPOLY leaves poly_l where it was. The ISS kept the polynomial as written
# and aligned it to the width of each feed. Here it is written at the power-on width 32 (a CRC
# programmed before its first CRCCFG)
F25_SRC = """
        li r1, 7
        crcpoly r1          ; at the power-on width 32: poly_l = 0x7
        li r1, 7
        crccfg r1           ; width 8, refin 0: poly_l stays 0x7, below the window
        crcinit r0          ; value 0
        li r1, 0xff
        crcfeed r1, 8       ; the byte 0xff, MSB first
        crcrd r2            ; RTL 0x0, ISS before the fix 0xf3 (CRC-8 of 0xff, poly 0x07)
        halt 0
"""

# ... a width change later in a program, to a wider CRC
F25_W16_SRC = """
        li r1, 7
        crccfg r1           ; width 8
        li r1, 0x21
        crcpoly r1          ; poly_l = 0x21000000
        li r1, 15
        crccfg r1           ; width 16: poly_l stays 0x21000000
        crcinit r0
        li r1, 1
        crcfeed r1, 8
        crcrd r2            ; RTL 0x2100, ISS before the fix 0x21
        halt 0
"""

# ... and to a narrower one: the polynomial's low bits stay below the window, and the register
# carries them up into it
F25_W8_SRC = """
        li r1, 15
        crccfg r1           ; width 16
        li r1, 0x1021
        crcpoly r1          ; poly_l = 0x10210000
        li r1, 7
        crccfg r1           ; width 8: poly_l stays 0x10210000
        crcinit r0
        li r1, 0xff
        crcfeed r1, 8
        crcrd r2            ; RTL 0x1e, ISS before the fix 0x83 (CRC-8, poly 0x21)
        li r1, 0x5a
        crcfeed r1, 8
        crcrd r3            ; RTL 0xf8, ISS before the fix 0xe1
        halt 0
"""

# 25, CRCFEED's n: imm[3:0] clamped 0 -> 1 and 9..15 -> 8 (tempo_crc_block.v:64-66); the ISS fed imm[3:0]
# bits. The assembler takes n 1..8 only, so the other values are hand-encoded (CRCFEED r1 = 0x78160000 | n).
# n 0 feeds 0xff, whose k low bits give a different CRC for every k in 1..8, so r3 pins "one bit"
F25_CLAMP_SRC = """
        li r1, 7
        crccfg r1           ; width 8, refin 0
        li r1, 7
        crcpoly r1          ; CRC-8, poly 0x07
        crcinit r0
        li r1, 0xabc
        .word 0x7816000c    ; crcfeed r1, 12
        crcrd r2            ; RTL 0x3d (8 bits: 0xbc), ISS before the fix 0xbf (12 bits: 0xabc)
        crcinit r0
        li r1, 0xff
        .word 0x78160000    ; crcfeed r1, 0
        crcrd r3            ; RTL 0x7 (1 bit; 2..8 bits give 0x9 .. 0xf3, all different), ISS before the fix 0x0 (none)
        li r1, 0x107
        crccfg r1           ; refin 1
        crcinit r0
        li r1, 0xabc
        .word 0x7816000f    ; crcfeed r1, 15
        crcrd r4            ; RTL 0xb3 (bits 0-7, LSB first), ISS before the fix 0xd0 (bits 0-14)
        halt 0
"""

# ... and its controls, where the two always agreed: CRCCFG before CRCPOLY, the order gen.py writes
# them in (gen.py:340-342); n 8, 1 and 8 assembled, which give the clamped feeds' values; a value
# carried across width changes (CRCINIT at width 32, CRCCFG after data was fed) and a CRCCFG that
# changes refin but not the width after CRCPOLY
F25_CFG_FIRST_SRC = _edit(
    F25_SRC,
    ("""        li r1, 7
        crcpoly r1          ; at the power-on width 32: poly_l = 0x7
        li r1, 7
        crccfg r1           ; width 8, refin 0: poly_l stays 0x7, below the window
""", """        li r1, 7
        crccfg r1           ; width 8, refin 0
        li r1, 7
        crcpoly r1          ; at width 8: poly_l = 0x07000000
"""),
    ("RTL 0x0, ISS before the fix 0xf3 (CRC-8 of 0xff, poly 0x07)", "0xf3 on both"))
F25_CLAMP_1_8_SRC = _edit(
    F25_CLAMP_SRC,
    (".word 0x7816000c    ; crcfeed r1, 12", "crcfeed r1, 8"),
    ("RTL 0x3d (8 bits: 0xbc), ISS before the fix 0xbf (12 bits: 0xabc)", "0x3d on both"),
    (".word 0x78160000    ; crcfeed r1, 0", "crcfeed r1, 1"),
    ("RTL 0x7 (1 bit; 2..8 bits give 0x9 .. 0xf3, all different), ISS before the fix 0x0 (none)", "0x7 on both"),
    (".word 0x7816000f    ; crcfeed r1, 15", "crcfeed r1, 8"),
    ("RTL 0xb3 (bits 0-7, LSB first), ISS before the fix 0xd0 (bits 0-14)", "0xb3 on both"))
F25_VALUE_SRC = """
        li r1, 0x12345678
        crcinit r1          ; at the power-on width 32
        li r1, 0x107
        crccfg r1           ; width 8, refin 1: bits 23..0 of the value stay below the window
        li r1, 0x31
        crcpoly r1          ; at width 8: poly_l = 0x31000000
        li r2, 0xa5
        crcfeed r2, 8       ; LSB first; the bits below the window shift into it
        crcrd r3            ; 0x1c
        li r1, 7
        crccfg r1           ; refin 0, the same width
        li r2, 0x2d
        crcfeed r2, 6       ; MSB first from bit 5
        crcrd r4            ; 0x48
        li r1, 15
        crccfg r1           ; width 16, after data was fed: the window widens
        crcrd r5            ; 0x489e
        li r1, 3
        crccfg r1           ; width 4
        crcrd r6            ; 0x4
        halt 0
"""

# 25, the f field (bit 16): the CRC unit never reads it (u_f unused, tempo_crc_block.v:40; CRCCFG to
# CRCFEED decoded from u_sub alone, :45-48), so a CRC op with f = 1 does what it does with f = 0.
# isa.py defined the CRC members with f = 0 only, so the ISS took f = 1 for an undefined sub-opcode:
# the unit untouched, its value written to rd. The assembler writes f = 0, so the words are
# hand-encoded (isa.encode(...) | 1 << 16). Each of the four f = 1 ops alone changes r2: CRCCFG
# ignored 0x58fd (width 32), CRCPOLY 0x0, CRCINIT 0xf3, CRCFEED 0x5a
F25_F1_SRC = """
        li r1, 7
        .word 0x78110000    ; crccfg r1, f = 1: width 8, refin 0
        li r1, 7
        .word 0x78150000    ; crcpoly r1, f = 1: CRC-8, poly 0x07
        li r1, 0x5a
        .word 0x78130000    ; crcinit r1, f = 1
        li r1, 0xff
        .word 0x78170008    ; crcfeed r1, 8, f = 1
        crcrd r2            ; RTL 0x72, ISS before the fix 0x0 (none of the four ran)
        .word 0x79890000    ; crcrd r3, f = 1: RTL 0x72, ISS before the fix 0x0 (the value, as CRCRD)
        halt 0
"""

# ... and its control: the same program assembled, f = 0
F25_F0_SRC = _edit(
    F25_F1_SRC,
    (".word 0x78110000    ; crccfg r1, f = 1:", "crccfg r1           ;"),
    (".word 0x78150000    ; crcpoly r1, f = 1:", "crcpoly r1          ;"),
    (".word 0x78130000    ; crcinit r1, f = 1", "crcinit r1"),
    (".word 0x78170008    ; crcfeed r1, 8, f = 1", "crcfeed r1, 8"),
    ("RTL 0x72, ISS before the fix 0x0 (none of the four ran)", "0x72 on both"),
    (".word 0x79890000    ; crcrd r3, f = 1: RTL 0x72, ISS before the fix 0x0 (the value, as CRCRD)",
     "crcrd r3            ; 0x72 on both"))


# 26 (a): f (bit 16) outside the defined pairs. The RTL reads f only for BTO/BNTO (tempo_core.v:310),
# the TIO pairs (tempo_tio.v:175-183, 229, 455-459), the SYS pairs (tempo_sys.v:167, 199, 215, 226) and
# as SER's unit (tempo_ser_block.v:49-50), so the other 55 mnemonics run with f = 1 as with f = 0, and
# none sets STATUS.illegal (tempo_core.v:400-415 checks the opcode alone). isa.py defined them with
# f = 0 only, so the ISS took f = 1 for an undefined opcode (a NOP setting STATUS.illegal) or, for
# SIGSET, SIGCLR and IRQ, an undefined sub-opcode (no effect, 0 to rd). The assembler writes f = 0,
# so the words are hand-encoded (isa.encode(...) | 1 << 16). Core ops: ALU, branch, store, load, HALT,
# and SYS's SIGSET
F26_F1_SRC = """
        li r2, 5
        li r3, 9
        .word 0x04a70000    ; add r1, r2, r3, f = 1: RTL 0xe, ISS before the fix 0x0 (an illegal NOP)
        .word 0x84270001    ; bne r2, r3, +1, f = 1: taken on the RTL
        addi r5, r0, 0x11   ; RTL 0x0 (skipped), ISS before the fix 0x11
        .word 0xc4030c08    ; sw r1, [r0 + 0xc08], f = 1: data word 0x302 RTL 0xe, ISS before the fix 0
        .word 0xc3010c08    ; lw r6, [r0 + 0xc08], f = 1: RTL 0xe, ISS before the fix 0x0
        .word 0x7c050005    ; sigset 5, f = 1
        rdstat r4           ; RTL 0x5000 (signals 5), ISS before the fix 0x0
        .word 0xb8010003    ; halt 3, f = 1: the RTL halts, HALTCODE 3
        li r7, 7            ; RTL 0x0 (not reached), ISS before the fix 0x7 (and HALTCODE 0)
        halt 0
"""

# ... TIO ops (unit ops the core never flags): PINCFG, WAITT (blocking), WAITP (its first attempt arms
# the watcher) and RDTIME
F26_F1_TIO_SRC = """
        li r1, 0x30f0
        .word 0xe8110000    ; pincfg r1, f = 1: RTL DIR 0xf0, OD 0x30, ISS before the fix unchanged
        rdtime r2
        .word 0xf0210028    ; waitt r2, 40, f = 1: the RTL waits until TIME reaches r2 + 40
        rdtime r3
        sub r3, r3, r2      ; RTL 0x2a, ISS before the fix 0x4
        inp r4
        andi r4, r4, 0xff   ; RTL 0xf, ISS before the fix 0xff
        .word 0xfe810008    ; waitp r5, r0, 8, f = 1 (pin 8, POUT bit 8, is low): RTL 0x38, ISS before the fix 0x0
        .word 0xef010000    ; rdtime r6, f = 1
        sub r6, r6, r5      ; RTL 0x3, ISS before the fix 0x0
        halt 0
"""

# 26 (b): a non-zero rd field on a unit op without a destination. The core writes every unit op's read
# data u_rd to rd when it completes (tempo_core.v:381-383, 397; the write at done, :348, 454-457):
# 0 from TIO, SER and SYS (tempo_tio.v:430, tempo_ser_block.v:124-126, tempo_sys.v:208), the thread's
# CRC value before the op from CRC (tempo_crc_block.v:121, tempo_crc.v:92). The ISS left rd alone.
# The assembler encodes their rd as 0, so the words are hand-encoded (isa.encode(...) | rd << 23)
F26_RD_SRC = """
        li r1, 0x5a
        crcinit r1          ; width 32: value 0x5a
        li r3, 0x77
        li r1, 7
        .word 0x79900000    ; crccfg r1, rd = r3: RTL 0x5a (the value before, at width 32), ISS before the fix 0x77
        li r2, 0x77
        li r1, 0xff
        .word 0xe9100000    ; pincfg r1, rd = r2: RTL 0x0, ISS before the fix 0x77
        li r4, 0x77
        .word 0x7e040005    ; sigset 5, rd = r4: RTL 0x0, ISS before the fix 0x77
        li r5, 0x77
        .word 0x76800000    ; scfg 0, r0, rd = r5: RTL 0x0, ISS before the fix 0x77
        li r6, 0x77
        .word 0x7f600000    ; push r6, rd = r6: C2H 0x77 on both (rs read first), r6 RTL 0x0, ISS before the fix 0x77
        rdtime r7
        .word 0xf3f00014    ; waitt r7, 20, rd = r7: the wait reads r7 every slot, rd is written when it completes:
                            ; RTL 0x0, ISS before the fix 0x1d
        halt 0
"""

# ... the timed outputs, blocking on the full queue (two entries): rd is written in the slot the op
# enqueues, and the last one's rd is its own rt, which it reads in every slot until then
F26_RD_TIMED_SRC = """
        li r2, 0x77
        li r3, 0x77
        li r4, 0x77
        li r6, 1
        rdtime r1
        addi r1, r1, 30
        .word 0xdd620400    ; outt r6, r1, 0x400, rd = r2: RTL 0x0, ISS before the fix 0x77
        .word 0xe1830800    ; setpt r1, 0x800, rd = r3: RTL 0x0, ISS before the fix 0x77; the queue is full
        .word 0xe6030400    ; clrpt r1, 0x400, rd = r4: waits for an entry to fire; RTL 0x0, ISS before the fix 0x77
        rdtime r7           ; 0x2b
        .word 0xdce31000    ; outtb r6, r1, 0x1000, rd = r1: waits; RTL 0x0, ISS before the fix 0x27
        rdtime r5           ; 0x2f on both: the retries used the old r1
        waitt r7, 16
        halt 0
"""

# 26, (a) and (b) together: SIGSET, SIGCLR and IRQ with f = 1 and rd != 0, and a CRC op (decoded with
# either f since 25) with rd != 0. The ISS before the fix wrote 0 to the rd of the first three (the
# undefined sub-opcode path, the RTL's value by chance) but did not run them; decoding them with
# either f alone gives 0x77 in r3, r5 and r6
F26_F1_RD_SRC = """
        li r3, 0x77
        .word 0x7d85005a    ; sigset 0x5a, f = 1, rd = r3: 0x0 on both
        li r5, 0x77
        .word 0x7e8b005a    ; irq 0x5a, f = 1, rd = r5: 0x0 on both; FLAGS RTL 0x5a, ISS before the fix 0x0
        li r6, 0x77
        .word 0x7f07000f    ; sigclr 0x0f, f = 1, rd = r6: 0x0 on both
        rdstat r4           ; RTL 0x50000 (signals 0x50), ISS before the fix 0x0
        li r1, 0x33
        crcinit r1
        li r1, 0x5a
        li r7, 0x77
        .word 0x7b930000    ; crcinit r1, f = 1, rd = r7: RTL 0x33 (the value before the op), ISS before the fix 0x77
        crcrd r2            ; 0x5a on both
        halt 0
"""

# ... and the controls, where the two always agreed: F26_F1 and F26_F1_TIO assembled (f = 0), F26_RD
# assembled (rd = 0); the defined pairs' f = 1 forms (BNTO, OUTPB, WAITSIGC, SETPT, RDSTATC, POPNB,
# PUSHNB), which the fix leaves as they were; and undefined encodings with f = 1 and rd != 0 (an
# undefined opcode: a NOP setting STATUS.illegal, rd untouched; undefined sub-opcodes: the unit's
# read data, entry 14), the only words of gen.py's illegal category
F26_F0_SRC = _edit(
    F26_F1_SRC,
    (".word 0x04a70000    ; add r1, r2, r3, f = 1: RTL 0xe, ISS before the fix 0x0 (an illegal NOP)",
     "add r1, r2, r3      ; 0xe on both"),
    (".word 0x84270001    ; bne r2, r3, +1, f = 1: taken on the RTL", "bne r2, r3, sk      ; taken"),
    ("        addi r5, r0, 0x11   ; RTL 0x0 (skipped), ISS before the fix 0x11",
     "        addi r5, r0, 0x11   ; skipped: 0x0 on both\nsk:"),
    (".word 0xc4030c08    ; sw r1, [r0 + 0xc08], f = 1: data word 0x302 RTL 0xe, ISS before the fix 0",
     "sw r1, [r0 + 0xc08]"),
    (".word 0xc3010c08    ; lw r6, [r0 + 0xc08], f = 1: RTL 0xe, ISS before the fix 0x0",
     "lw r6, [r0 + 0xc08] ; 0xe on both"),
    (".word 0x7c050005    ; sigset 5, f = 1", "sigset 5"),
    ("RTL 0x5000 (signals 5), ISS before the fix 0x0", "0x5000 on both"),
    (".word 0xb8010003    ; halt 3, f = 1: the RTL halts, HALTCODE 3", "halt 3"),
    ("RTL 0x0 (not reached), ISS before the fix 0x7 (and HALTCODE 0)", "not reached"))
F26_F1_TIO_F0_SRC = _edit(
    F26_F1_TIO_SRC,
    (".word 0xe8110000    ; pincfg r1, f = 1: RTL DIR 0xf0, OD 0x30, ISS before the fix unchanged",
     "pincfg r1"),
    (".word 0xf0210028    ; waitt r2, 40, f = 1: the RTL waits until TIME reaches r2 + 40", "waitt r2, 40"),
    ("RTL 0x2a, ISS before the fix 0x4", "0x2a on both"),
    ("RTL 0xf, ISS before the fix 0xff", "0xf on both"),
    (".word 0xfe810008    ; waitp r5, r0, 8, f = 1 (pin 8, POUT bit 8, is low): RTL 0x38, ISS before the fix 0x0",
     "waitp r5, r0, 8, 0  ; 0x38 on both"),
    (".word 0xef010000    ; rdtime r6, f = 1", "rdtime r6"),
    ("RTL 0x3, ISS before the fix 0x0", "0x3 on both"))
F26_RD0_SRC = _edit(
    F26_RD_SRC,
    (".word 0x79900000    ; crccfg r1, rd = r3: RTL 0x5a (the value before, at width 32), ISS before the fix 0x77",
     "crccfg r1"),
    (".word 0xe9100000    ; pincfg r1, rd = r2: RTL 0x0, ISS before the fix 0x77", "pincfg r1"),
    (".word 0x7e040005    ; sigset 5, rd = r4: RTL 0x0, ISS before the fix 0x77", "sigset 5"),
    (".word 0x76800000    ; scfg 0, r0, rd = r5: RTL 0x0, ISS before the fix 0x77", "scfg 0, r0"),
    (".word 0x7f600000    ; push r6, rd = r6: C2H 0x77 on both (rs read first), r6 RTL 0x0, ISS before the fix 0x77",
     "push r6"),
    (""".word 0xf3f00014    ; waitt r7, 20, rd = r7: the wait reads r7 every slot, rd is written when it completes:
                            ; RTL 0x0, ISS before the fix 0x1d""", "waitt r7, 20        ; r7 0x1d on both"))
F26_PAIRS_SRC = """
        popnb r1            ; H2C empty: TO = 1, r1 0x0
        bnto a              ; not taken (BTO would be)
        addi r2, r0, 1      ; 0x1
a:
        li r3, 0x5501
        outpb r3, 0xfc00    ; bit 0 of r3 to POUT[15:10] (OUTP would write 0x5400)
        inp r4
        andi r4, r4, 0xfc00 ; 0xfc00
        sigset 0x3
        waitsigc 0x1        ; clears signal 0
        rdtime r6
        setpt r6, 0x400     ; already due: LATE
        rdstatc r5          ; 0x2006 (signals 0x2, LATE, TO), then clears LATE
        rdstat r6           ; 0x2002
        pushnb r0           ; C2H 0x0
        halt 0
"""
F26_UNDEF_SRC = """
        li r1, 0x5a
        crcinit r1
        li r3, 0x77
        li r4, 0x77
        li r5, 0x77
        .word 0xbdab1234    ; undefined opcode 0x2F, f = 1, rd = r3: STATUS.illegal set, r3 0x77
        .word 0x7a2b1234    ; CRC.5, f = 1, rd = r4: the CRC value 0x5a
        .word 0x7eaf1234    ; SYS.7, f = 1, rd = r5: 0x0
        halt 0
"""

# (name, source, ((register number, RTL value), ...)): one per finding and case
REPRODUCERS = (
    ("F15", F15_SRC, ((4, 0x10012),)),
    ("F16", F16_SRC, ((3, 0x18),)),
    ("F16_TX", F16_TX_SRC, ((3, 0x5A3C), (4, 0x8741))),
    ("F16_TX_REV", F16_TX_REV_SRC, ((3, 0x3C5A), (4, 0xB2ED))),
    ("F16_TX_MANCH", F16_TX_MANCH_SRC, ((3, 0x5A3C), (4, 0x8741))),
    ("F17_WATCH", F17_WATCH_SRC, ((2, 0x29), (4, 0x2))),
    ("F17_INP", F17_INP_SRC, ((1, 0xFF), (2, 0xFF))),
    ("F18", F18_SRC, ((3, 0x2014),)),
    ("F19", F19_SRC, ((3, 0x614),)),
    ("F19_MANCH", F19_MANCH_SRC, ((3, 0x614),)),
    ("F19_HOLD", F19_HOLD_SRC, ((3, 0x71C),)),
    ("F19_SLAVE", F19_SLAVE_SRC, ((3, 0x4), (4, 0x314))),
    ("F20", F20_SRC, ((3, 0x814), (4, 0x10))),
    ("F20_REV", F20_REV_SRC, ((3, 0x71C), (4, 0x30))),
    ("F20_DRIVEN", F20_DRIVEN_SRC, ((3, 0x14),)),
    ("F20_MANCH", F20_MANCH_SRC, ((3, 0x4), (4, 0x514))),
    ("F20_LASTACT", F20_LASTACT_SRC, ((3, 0x0), (4, 0x314))),
    ("F20_LASTACT_SSTOP", _edit(F20_LASTACT_SRC, ("        nop                 ; no SSTOP",
                                                  "        sstop 0             ; mid-word")), ((3, 0x0), (4, 0x10))),
    ("F21", F21_SRC, ((2, 0xF), (3, 0x40010))),
    ("F22", F22_SRC, ((3, 0x40010),)),
    ("F24", F24_SRC, ((2, 0x0), (3, 0xF), (5, 0x80010))),
    ("F24_TX", F24_TX_SRC, ((4, 0x4), (5, 0x614))),
    ("F25", F25_SRC, ((2, 0x0),)),
    ("F25_W16", F25_W16_SRC, ((2, 0x2100),)),
    ("F25_W8", F25_W8_SRC, ((2, 0x1E), (3, 0xF8))),
    ("F25_CLAMP", F25_CLAMP_SRC, ((2, 0x3D), (3, 0x7), (4, 0xB3))),
    ("F25_F1", F25_F1_SRC, ((2, 0x72), (3, 0x72))),
    ("F26_F1", F26_F1_SRC, ((1, 0xE), (4, 0x5000), (5, 0x0), (6, 0xE), (7, 0x0))),
    ("F26_F1_TIO", F26_F1_TIO_SRC, ((3, 0x2A), (4, 0xF), (5, 0x38), (6, 0x3))),
    ("F26_RD", F26_RD_SRC, ((2, 0x0), (3, 0x5A), (4, 0x0), (5, 0x0), (6, 0x0), (7, 0x0))),
    ("F26_RD_TIMED", F26_RD_TIMED_SRC, ((1, 0x0), (2, 0x0), (3, 0x0), (4, 0x0), (5, 0x2F), (7, 0x2B))),
    ("F26_F1_RD", F26_F1_RD_SRC, ((2, 0x5A), (3, 0x0), (4, 0x50000), (5, 0x0), (6, 0x0), (7, 0x33))),
)


# the same programs where the two models always agreed: the fixes must leave them as they were
CONTROLS = (
    ("F15_2_NOPS", _edit(F15_SRC, ("        nop\n        nop\n        nop\n", "        nop\n        nop\n")),
     ((4, 0x10010),)),
    ("F15_4_NOPS", _edit(F15_SRC, ("        nop\n        nop\n        nop\n", "        nop\n" * 4)), ((4, 0x10012),)),
    ("F16_NO_FLIP", _edit(F16_SRC, ("li r1, 0x210000", "li r1, 0x10000")), ((3, 0x1F),)),
    ("F16_TX_NO_FLIP", _edit(F16_TX_SRC, ("li r6, 0x208002", "li r6, 0x8002  ")), ((3, 0x5A3C), (4, 0xB2E1))),
    ("F18_30_PAIRS", _edit(F18_SRC, ("li r4, 31", "li r4, 30")), ((3, 0x114),)),
    ("F18_31_BITS", _edit(F18_SRC, ("sout 0, r2, 32", "sout 0, r2, 31"), ("li r4, 31", "li r4, 30")), ((3, 0x14),)),
    ("F18_16_BITS", _edit(F18_SRC, ("sout 0, r2, 32", "sout 0, r2, 16"), ("li r4, 31", "li r4, 15")), ((3, 0x14),)),
    ("F19_TX_EN_KEPT", _edit(F19_SRC, ("li r5, 0x2          ;", "li r5, 0x8002       ;")), ((3, 0x614),)),
    ("F20_NO_SWITCH", _edit(F20_SRC, ("li r5, 0x4B462", "li r5, 0x8002 ")), ((3, 0x814), (4, 0x30))),
    ("F21_1_NOP", _edit(F21_SRC, ("        sin r2, 1, 4", "        nop\n        sin r2, 1, 4")), ((2, 0xF), (3, 0x40010))),
    ("F22_PIN_LOW", _edit(F22_SRC, ("        setp 0x1000 ", "        nop         ")), ((3, 0x40010),)),
    ("F24_SCFG0", F24_SCFG0_SRC, ((2, 0x0), (3, 0xF), (5, 0x80010))),
    ("F24_SCFG_MSB", F24_SCFG_MSB_SRC, ((2, 0x0), (3, 0xF0), (5, 0x80010))),
    ("F24_TX_SCFG0", F24_TX_SCFG0_SRC, ((4, 0x4), (5, 0x614))),
    ("F25_CFG_FIRST", F25_CFG_FIRST_SRC, ((2, 0xF3),)),
    ("F25_CLAMP_1_8", F25_CLAMP_1_8_SRC, ((2, 0x3D), (3, 0x7), (4, 0xB3))),
    ("F25_VALUE", F25_VALUE_SRC, ((3, 0x1C), (4, 0x48), (5, 0x489E), (6, 0x4))),
    ("F25_F0", F25_F0_SRC, ((2, 0x72), (3, 0x72))),
    ("F26_F0", F26_F0_SRC, ((1, 0xE), (4, 0x5000), (5, 0x0), (6, 0xE), (7, 0x0))),
    ("F26_F1_TIO_F0", F26_F1_TIO_F0_SRC, ((3, 0x2A), (4, 0xF), (5, 0x38), (6, 0x3))),
    ("F26_RD0", F26_RD0_SRC, ((2, 0x77), (3, 0x77), (4, 0x77), (5, 0x77), (6, 0x77), (7, 0x1D))),
    ("F26_PAIRS", F26_PAIRS_SRC, ((1, 0x0), (2, 0x1), (4, 0xFC00), (5, 0x2006), (6, 0x2002))),
    ("F26_UNDEF", F26_UNDEF_SRC, ((3, 0x77), (4, 0x5A), (5, 0x0))),
)
