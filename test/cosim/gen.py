#!/usr/bin/env python3
"""Constrained-random TEMPO program generator for ISS-vs-RTL co-simulation.

Emits assembly text (so the same source goes through the real assembler for both
the ISS and the RTL). Programs always terminate: conditional branches only jump
forward, loops are DJNZ with a fresh counter register and a straight-line body,
subroutines are leaf, and every blocking operation is emitted only where the
generator can prove it completes:

* `POP` / `PUSH` (blocking) only in straight-line top-level code, counted
  against the words the harness pre-loads into H2C and the C2H depth; once a
  non-blocking variant has been emitted anywhere the counts are treated as
  unknown and only `POPNB` / `PUSHNB` follow. Subroutines never touch the FIFOs.
  With two threads (common.make_program) either both threads use only the
  non-blocking ops, or each thread gets a quota of the pre-loaded words and
  of the C2H depth that every FIFO op it emits, blocking or not and times the
  iteration count inside a loop, is counted against, so every blocking op
  of both threads finds its word or its slot whatever the interleaving.
* `WAITSIG` / `WAITSIGC` only on flags the program itself has set on every
  path (tracked conservatively), otherwise as a `SIGSET` + `WAITSIG` pair.
* serializer sequences configure, start, transmit (and optionally receive
  through the uio pad loopback), wait long enough for the bits to shift, then
  read `SSTAT`; timed outputs are drained with a final `WAITT` before `HALT`,
  whether the op that queued one is in the main body or in a called
  subroutine (a subroutine returns before the thread's one `HALT`, so an
  output it queued can still be pending there).
* watcher sequences (`WATCH`/`WAITE`/`WAITP`) wait with an `RDTIME`-based
  timeout, so they complete whether or not the event happens (both outcomes
  are compared); the only waits without a timeout are level-low waits on pins
  that read as constant 0 in the harness, whose event is certain.
* the `illegal` category emits raw words with an undefined opcode (sets
  `STATUS.illegal`, executes as `NOP`) or an undefined sub-opcode of a group
  opcode (a silent no-op, ISA.md 3), with the other fields random.
* with the external stimulus (stimulus.py: the harness toggles ui_in[7:3] on
  both sides at scheduled TIMEs, `stim=True`) pins 19..23 are no longer
  constant, so they leave the no-timeout set, and `INP`/`INT` results keep
  either the low 16 bits or the five stimulus bits for the comparison.

State compared after HALT (test_cosim.py): r1..r7 and the halt code of each
thread, POUT, PINCFG, memory words 0x300..0x3FF, the C2H FIFO contents, FLAGS,
STATUS and the full pad-edge log (TIME, pin, level).

Usage: gen.py --seed N [--len 60] [--ops pins,time,mem,fifo,crc,ser,ser_rx,ser_slave,sig,timed,watch]
              [--h2c 3] [--phase-exact] -o prog.s
"""
import argparse
import random

REGS = ["r1", "r2", "r3", "r4", "r5", "r6"]  # r7 reserved for JAL link
DATA_BASE = 0xC00
DATA_WORDS = 256
FIFO_DEPTH = 4
# PINS[23:16] are ui_in[7:0]; 16..18 carry the host SPI (they toggle while the
# host polls STATUS), so INP results are masked to [15:0] right away.
INP_MASK = 0xFFFF
# Pin-space indices a serializer may drive: 8 and 9 are host-owned (MISO, IRQ).
SER_OUT_PINS = [p for p in range(16) if p not in (8, 9)]
# Receive pins: uio pads (loopback of whatever the chip drives, pull-up 1 when
# released), the POUT mirror (10..15) and the user inputs ui_in[7:3] (constant 0).
SER_IN_PINS = list(range(0, 8)) + list(range(10, 16)) + list(range(19, 24))

ALU_RR = ["add", "sub", "and", "or", "xor", "sll", "srl", "sra", "slt", "sltu", "ror"]
ALU_RI = ["addi", "andi", "ori", "xori", "slti", "sltiu"]
SHIFT_I = ["slli", "srli", "srai", "rori"]
BRANCH = ["beq", "bne", "blt", "bge", "bltu", "bgeu"]

# Watcher (ISA.md 4.6). Pins that read as constant 0 in the co-simulation
# harness: the host-owned uo pins 8/9 (POUT bits 8/9 are never written), the
# undriven user inputs ui_in[7:3] (19..23) and out-of-range indices (24..31
# read 0). A level-low wait on one of them is the only wait whose event is
# certain, so it is the only place a WAITE/WAITP without timeout (rs = r0) is
# emitted. Pins 16..18 (host SPI) toggle under the host's STATUS polls, which
# the ISS does not model, so they are never watched.
W_LOW, W_HIGH, W_RISE, W_FALL = 0, 1, 2, 3
CONST_LOW_PINS = (8, 9, 19, 20, 21, 22, 23, 24, 27, 31)
CONST_LOW_PINS_STIM = (8, 9, 24, 27, 31)        # with the external stimulus, 19..23 toggle
WATCH_PINS = [p for p in range(32) if p not in (16, 17, 18)]
UO_PINS = (10, 11, 12, 13, 14, 15)     # PINS[15:8] is POUT itself: no DIR, no synchronizer
WAIT_TIMEOUTS = (-4, 0, 1, 2, 3, 4, 5, 6, 8, 12, 16, 24, 40)   # cycles from RDTIME to the timeout

ALL_OPS = ("pins", "time", "mem", "fifo", "crc", "ser", "ser_rx", "ser_slave", "sig", "timed", "watch", "illegal")

# Undefined encodings (ISA.md 3): opcodes 0x0F, 0x1B, 0x1C and 0x2F, and the
# undefined sub-opcodes of the group opcodes SER 0x1D (sub 7), CRC 0x1E (5..7)
# and SYS 0x1F (7); the sub-opcode is the rt field (bits 19:17).
UNDEFINED_OPCODES = (0x0F, 0x1B, 0x1C, 0x2F)
UNDEFINED_SUBS = ((0x1D, 7), (0x1E, 5), (0x1E, 6), (0x1E, 7), (0x1F, 7))


class Gen:
    def __init__(self, seed, length=60, pins=False, time_ops=False, mem=True,
                 fifo=False, crc=False, ser=False, ser_rx=False, ser_slave=False, sig=False, timed=False,
                 watch=False, illegal=False, h2c_words=0, phase_exact=False, label_prefix="L", ser_units=(0, 1), blocking_fifo=True,
                 sig_bits=(0, 1, 2, 3, 4, 5, 6, 7), handshake_bit=None, wait_bits=(), fifo_quota=None,
                 stim=False):
        """Two-thread programs (common.make_program): each thread gets its own
        Gen with a label prefix; shared resources are partitioned so that
        every blocking operation still completes: blocking_fifo=False makes
        both threads use the non-blocking FIFO ops (the other thread may
        drain or fill the FIFOs), fifo_quota=(pops, pushes) instead gives the
        thread a share of the H2C words and of the C2H depth that all its
        FIFO ops are counted against, sig_bits are the flags this thread may set,
        clear and wait on, handshake_bit is a flag it sets first thing and
        never clears (the other thread may wait on it: wait_bits), ser_units
        are the serializer units this thread may configure (ser_slave needs
        both)."""
        self.r = random.Random(seed)
        self.length = length
        self.pins = pins
        self.time_ops = time_ops
        self.mem = mem
        self.fifo = fifo
        self.crc = crc
        self.ser = ser
        self.ser_rx = ser_rx
        self.ser_slave = ser_slave and len(ser_units) == 2
        self.ser_units = tuple(ser_units)
        self.blocking_fifo = blocking_fifo
        self.sig_bits = tuple(sig_bits)
        self.handshake_bit = handshake_bit
        self.wait_bits = tuple(wait_bits)
        self.label_prefix = label_prefix
        self.sig = sig
        self.timed = timed
        self.watch = watch
        self.illegal = illegal
        self.stim = stim
        self.const_low_pins = CONST_LOW_PINS_STIM if stim else CONST_LOW_PINS
        self.phase_exact = phase_exact
        self.lines = []
        self.nlabel = 0
        # generation context
        self.depth = 0            # > 0 inside loop / branch / subroutine bodies
        self.in_sub = False
        self.h2c_left = h2c_words  # words guaranteed still in H2C at this point (top level)
        self.c2h_used = 0          # C2H entries guaranteed used (top level)
        self.fifo_quota = fifo_quota
        self.pop_left, self.push_left = fifo_quota if fifo_quota else (0, 0)
        self.loop_mult = 1         # iteration count of the enclosing loop (FIFO ops in it execute that often)
        self.sig_known = 0         # signal flags known set on every path to here
        self.used_timed = False
        self.called_subs = set()  # sub labels actually reached by call() (A1: see generate())
        self.uses = {}             # category -> count (coverage summary)

    # ------------------------------------------------------------------ helpers
    def label(self):
        self.nlabel += 1
        return f"{self.label_prefix}{self.nlabel}"

    def sig_mask(self, bits=None):
        """A random non-empty mask over this thread's own flag bits."""
        bits = list(self.sig_bits if bits is None else bits)
        m = 0
        for b in self.r.sample(bits, self.r.randint(1, len(bits))):
            m |= 1 << b
        return m

    def emit(self, s):
        self.lines.append("        " + s)

    def reg(self, exclude=()):
        return self.r.choice([x for x in REGS if x not in exclude])

    def imm16s(self):
        return self.r.choice([0, 1, -1, 2, 0x7FFF, -0x8000, self.r.randint(-32768, 32767)])

    def imm16u(self):
        return self.r.choice([0, 1, 0xFFFF, 0x8000, self.r.randint(0, 0xFFFF)])

    def word(self):
        return self.r.choice([0, -1, 0x12345678, 0x80000000, self.r.getrandbits(32)])

    # --------------------------------------------------------------- categories
    def cat_alu_rr(self):
        op = self.r.choice(ALU_RR)
        rd, rs, rt = self.reg(), self.reg(), self.reg()
        c = self.r.random()
        if c < 0.04:
            rd = "r0"                      # writes to r0 are dropped
        elif c < 0.08:
            rs = "r0"                      # r0 reads as 0
        elif op in ("sra", "srl", "ror", "slt", "sltu") and c < 0.45:
            # a negative first operand separates sra from srl and slt from sltu
            self.emit(f"li {rs}, {-self.r.randint(1, 1 << 31)}")
        self.emit(f"{op} {rd}, {rs}, {rt}")

    def cat_alu_ri(self):
        op = self.r.choice(ALU_RI)
        imm = self.imm16u() if op in ("andi", "ori", "xori") else self.imm16s()
        self.emit(f"{op} {self.reg()}, {self.reg()}, {imm}")

    def cat_shift(self):
        self.emit(f"{self.r.choice(SHIFT_I)} {self.reg()}, {self.reg()}, {self.r.randint(0, 31)}")

    def cat_lui(self):
        self.emit(f"lui {self.reg()}, {self.imm16u()}")

    def cat_li(self):
        self.emit(f"li {self.reg()}, {self.word()}")

    def cat_brev(self):
        self.emit(f"brev {self.reg()}, {self.reg()}")

    def cat_sext(self):
        self.emit(f"sext {self.reg()}, {self.reg()}, {self.r.randint(0, 31)}")

    def cat_bfe(self):
        pos = self.r.randint(0, 31)
        self.emit(f"bfe {self.reg()}, {self.reg()}, {pos}, {self.r.randint(1, 32 - pos)}")

    def cat_nop(self):
        self.emit("nop")

    def cat_mem(self):
        base = self.reg()
        off = self.r.randint(0, DATA_WORDS - 17) * 4
        self.emit(f"li {base}, {DATA_BASE + self.r.randint(0, 15) * 4}")
        lane = self.r.randint(0, 3)
        if self.r.random() < 0.5:
            if self.r.random() < 0.6:
                self.emit(f"sw {self.reg(exclude=(base,))}, [{base} + {off}]")
            else:
                self.emit(f"sb {self.reg(exclude=(base,))}, [{base} + {off + lane}]")
        else:
            if self.r.random() < 0.05:
                self.emit(f"lw r0, [{base} + {off}]")        # a discarded load
            elif self.r.random() < 0.6:
                self.emit(f"lw {self.reg(exclude=(base,))}, [{base} + {off}]")
            else:
                self.emit(f"lb {self.reg(exclude=(base,))}, [{base} + {off + lane}]")

    def cat_pins(self):
        m = self.r.getrandbits(16)
        c = self.r.random()
        if c < 0.3:
            self.emit(f"setp {m}")
        elif c < 0.6:
            self.emit(f"clrp {m}")
        elif c < 0.75:
            self.emit(f"outp {self.reg()}, {m}")
        elif c < 0.8:
            self.emit(f"outpb {self.reg()}, {m}")     # bit 0 of rs broadcast to the masked pins
        elif c < 0.9:
            rd = self.reg()
            self.emit(f"inp {rd}")
            self._keep_pins(rd)
        else:
            self.emit(f"pincfg {self.reg()}")

    def _keep_pins(self, rd):
        """After INP/INT: keep the comparable part of PINS, dropping the host
        SPI pins 16..18 (see INP_MASK): the low 16 bits, or with the external
        stimulus sometimes the five stimulus bits 19..23 instead."""
        if self.stim and self.r.random() < 0.4:
            self.emit(f"bfe {rd}, {rd}, 19, 5")
        else:
            self.emit(f"andi {rd}, {rd}, {INP_MASK}")

    def cat_time(self):
        rt = self.reg()
        self.emit(f"rdtime {rt}")
        self.emit(f"waitt {rt}, {self.r.randint(0, 40)}")
        if not self.phase_exact:
            self.emit(f"li {rt}, 0")     # absolute TIME differs between ISS and RTL without calibration

    def cat_timed(self):
        rt = self.reg()
        rs = self.reg(exclude=(rt,))
        k = self.r.randint(0, 48) if self.phase_exact else self.r.randint(8, 48)  # k < ~4 is LATE
        m = self.r.getrandbits(16)
        self.emit(f"rdtime {rt}")
        self.emit(f"addi {rt}, {rt}, {k}")
        c = self.r.random()
        if c < 0.3:
            self.emit(f"setpt {rt}, {m}")
        elif c < 0.6:
            self.emit(f"clrpt {rt}, {m}")
        elif c < 0.78:
            self.emit(f"outt {rs}, {rt}, {m}")
        elif c < 0.85:
            self.emit(f"outtb {rs}, {rt}, {m}")
        else:
            # timed input sample: PINS at TIME == rt (LATE when already passed)
            self.emit(f"int {rs}, {rt}")
            self._keep_pins(rs)
            return
        self.used_timed = True

    def _to_branch(self):
        """A forward branch on the TO flag right after a non-blocking op."""
        lab = self.label()
        self.emit(f"{self.r.choice(['bto', 'bnto'])} {lab}")
        self.depth += 1
        self.block(self.r.randint(1, 2))
        self.depth -= 1
        self.lines.append(f"{lab}:")

    def cat_fifo(self):
        if self.fifo_quota is not None:
            # two-thread protocol: every FIFO op, blocking or not, is charged
            # to this thread's share (times the loop count inside a loop)
            push = self.r.random() < 0.5
            left = self.push_left if push else self.pop_left
            if left < self.loop_mult:
                self.emit(f"rdstat {self.reg()}")       # the fill levels instead
                return
            blocking = self.depth == 0 and self.r.random() < 0.6
            if push:
                self.push_left -= self.loop_mult
                self.emit(f"{'push' if blocking else 'pushnb'} {self.reg()}")
            else:
                self.pop_left -= self.loop_mult
                self.emit(f"{'pop' if blocking else 'popnb'} {self.reg()}")
            if not blocking and self.r.random() < 0.4:
                self._to_branch()
            return
        if self.r.random() < 0.5:
            rs = self.reg()
            if self.blocking_fifo and self.depth == 0 and self.c2h_used < FIFO_DEPTH and self.r.random() < 0.6:
                self.emit(f"push {rs}")
                self.c2h_used += 1
            else:
                self.emit(f"pushnb {rs}")
                self.c2h_used = FIFO_DEPTH          # unknown from here on: no more blocking pushes
                if self.r.random() < 0.4:
                    self._to_branch()
        else:
            rd = self.reg()
            if self.blocking_fifo and self.depth == 0 and self.h2c_left > 0 and self.r.random() < 0.6:
                self.emit(f"pop {rd}")
                self.h2c_left -= 1
            else:
                self.emit(f"popnb {rd}")
                self.h2c_left = 0                   # unknown from here on: no more blocking pops
                if self.r.random() < 0.4:
                    self._to_branch()

    def cat_crc(self):
        ra = self.reg()
        rb = self.reg(exclude=(ra,))
        width = self.r.randint(1, 32)
        refin = self.r.randint(0, 1)
        self.emit(f"li {ra}, {(width - 1) | (refin << 8)}")
        self.emit(f"crccfg {ra}")
        self.emit(f"li {ra}, {self.r.getrandbits(width)}")
        self.emit(f"crcpoly {ra}")
        self.emit(f"li {ra}, {self.r.getrandbits(width)}")
        self.emit(f"crcinit {ra}")
        for _ in range(self.r.randint(1, 4)):
            self.emit(f"li {rb}, {self.r.getrandbits(32)}")
            self.emit(f"crcfeed {rb}, {self.r.randint(1, 8)}")
        self.emit(f"crcrd {self.reg()}")

    def cat_crc_light(self):
        if self.r.random() < 0.6:
            self.emit(f"crcfeed {self.reg()}, {self.r.randint(1, 8)}")
        else:
            self.emit(f"crcrd {self.reg()}")

    def cat_ser(self):
        u = self.r.choice(self.ser_units)
        ra = self.reg()
        rb = self.reg(exclude=(ra,))
        out_pin = self.r.choice(SER_OUT_PINS)
        diff = 1 if (self.r.random() < 0.2 and out_pin < 15 and (out_pin + 1) in SER_OUT_PINS) else 0
        clk_gen = self.r.randint(0, 1)
        clk_pin = self.r.choice([p for p in SER_OUT_PINS if p not in (out_pin, out_pin + 1)])
        linecode = self.r.randint(0, 3)
        rx_en = 1 if (self.ser_rx and self.r.random() < 0.6) else 0
        if rx_en and out_pin < 8 and self.r.random() < 0.7:
            in_pin = out_pin                       # pad loopback through the uio pin
        else:
            in_pin = self.r.choice(SER_IN_PINS)
        cfg = (out_pin | (in_pin << 5) | (clk_pin << 10) | (1 << 15) | (rx_en << 16)
               | (clk_gen << 18) | (self.r.randint(0, 1) << 19) | (self.r.randint(0, 1) << 20)
               | (self.r.randint(0, 1) << 21) | (linecode << 22) | (diff << 24)
               | (self.r.randint(0, 1) << 25))
        per = self.r.randint(0x400 if linecode >= 2 else 0x200, 0x600)   # 2.0 .. 6.0 cycles/bit (>= 4.0 Manchester)
        self.emit(f"li {ra}, {cfg}")
        self.emit(f"scfg {u}, {ra}")
        self.emit(f"li {ra}, {per}")
        self.emit(f"sper {u}, {ra}")
        if rx_en and in_pin < 8:
            self.emit(f"li {ra}, {0x00FF}")        # DIR = all uio outputs, OD = 0: the pad shows the serializer
            self.emit(f"pincfg {ra}")
        self.emit(f"rdtime {ra}")
        self.emit(f"addi {ra}, {ra}, 8")
        self.emit(f"sstart {u}, {ra}")
        bits = 0
        for _ in range(self.r.randint(1, 2)):
            nb = self.r.randint(1, 32)
            self.emit(f"li {rb}, {self.r.getrandbits(32)}")
            self.emit(f"sout {u}, {rb}, {nb}")
            bits += nb
        if rx_en:
            nb_rx = self.r.randint(1, 32)
            self.emit(f"sin {self.reg(exclude=(ra,))}, {u}, {nb_rx}")
            bits += nb_rx
        wait = (bits + 2) * ((per >> 8) + 1) + 32
        self.emit(f"rdtime {ra}")
        self.emit(f"waitt {ra}, {wait}")
        self.emit(f"sstat {self.reg()}, {u}")
        if self.r.random() < 0.6:
            self.emit(f"sstop {u}")

    def cat_ser_slave(self):
        """SPI master/slave pair through the uio pad loopback: one unit generates
        the clock on uio pin A and sends on B, the other runs on that clock
        (clk_src), receives B and sends back on C, which the master receives.
        Completion is guaranteed: both units are stopped first (a word left
        in flight would block SOUT forever), the slave is enabled and its word
        queued before the clock starts, its receive asks for fewer bits than
        the master clocks (one edge may pass before the registered arm), the
        master's sample events keep running while it runs, and both units are
        stopped at the end."""
        m_u = self.r.randint(0, 1)
        s_u = 1 - m_u
        a, b, c = self.r.sample(range(8), 3)
        cpol_m, cpha_m = self.r.randint(0, 1), self.r.randint(0, 1)
        if self.r.random() < 0.7:
            cpol_s, cpha_s = cpol_m, cpha_m
        else:
            cpol_s, cpha_s = self.r.randint(0, 1), self.r.randint(0, 1)
        ra = self.reg()
        rb = self.reg(exclude=(ra,))
        cfg_s = (c | (b << 5) | (a << 10) | (1 << 15) | (1 << 16) | (1 << 17)
                 | (cpol_s << 19) | (cpha_s << 20) | (self.r.randint(0, 1) << 21))
        cfg_m = (b | (c << 5) | (a << 10) | (1 << 15) | (1 << 16) | (1 << 18)
                 | (cpol_m << 19) | (cpha_m << 20) | (self.r.randint(0, 1) << 21))
        per = self.r.randint(0x200, 0x600)
        self.emit(f"sstop {s_u}")                 # start from idle units: a word left in flight by an
        self.emit(f"sstop {m_u}")                 # earlier pass (loop) or sequence would block SOUT forever
        self.emit(f"li {ra}, {0x00FF}")           # all uio pins driven (clock and both data lines)
        self.emit(f"pincfg {ra}")
        self.emit(f"li {ra}, {cfg_s}")
        self.emit(f"scfg {s_u}, {ra}")
        self.emit(f"sstart {s_u}, r0")            # slave: enable
        nb_s = self.r.randint(1, 32)
        self.emit(f"li {rb}, {self.r.getrandbits(32)}")
        self.emit(f"sout {s_u}, {rb}, {nb_s}")    # slave word ready before the clock starts
        self.emit(f"li {ra}, {cfg_m}")
        self.emit(f"scfg {m_u}, {ra}")
        self.emit(f"li {ra}, {per}")
        self.emit(f"sper {m_u}, {ra}")
        self.emit(f"rdtime {ra}")
        self.emit(f"addi {ra}, {ra}, 16")
        self.emit(f"sstart {m_u}, {ra}")
        total = 0
        for i in range(self.r.randint(1, 2)):
            nb = self.r.randint(3 if i == 0 else 1, 32)
            self.emit(f"li {rb}, {self.r.getrandbits(32)}")
            self.emit(f"sout {m_u}, {rb}, {nb}")
            total += nb
        nb_rx = self.r.randint(1, min(32, total - 2))
        self.emit(f"sin {self.reg(exclude=(ra,))}, {s_u}, {nb_rx}")
        nb_m = self.r.randint(1, 32)
        self.emit(f"sin {self.reg(exclude=(ra,))}, {m_u}, {nb_m}")
        wait = (total + nb_m + 4) * ((per >> 8) + 1) + 32
        self.emit(f"rdtime {ra}")
        self.emit(f"waitt {ra}, {wait}")
        self.emit(f"sstat {self.reg()}, {s_u}")
        self.emit(f"sstat {self.reg()}, {m_u}")
        self.emit(f"sstop {s_u}")                 # leave both idle (see the SSTOPs at the start)
        self.emit(f"sstop {m_u}")

    def cat_sig(self):
        c = self.r.random()
        if c < 0.35:
            m = self.sig_mask()
            self.emit(f"sigset {m}")
            if self.depth == 0:
                self.sig_known |= m
        elif c < 0.55 and not self.in_sub:
            m = self.sig_mask()
            self.emit(f"sigclr {m}")
            self.sig_known &= ~m
        elif c < 0.8 and not self.in_sub:
            if self.wait_bits and self.r.random() < 0.3:
                # the other thread's start handshake: set first thing there, never cleared
                self.emit(f"waitsig {self.sig_mask(self.wait_bits)}")
                return
            clear = self.r.random() < 0.5
            op = "waitsigc" if clear else "waitsig"
            if self.depth == 0 and self.sig_known:
                m = self.sig_mask([b for b in self.sig_bits if (self.sig_known >> b) & 1])
                self.emit(f"{op} {m}")
            else:
                m = self.sig_mask()
                self.emit(f"sigset {m}")
                self.emit(f"{op} {m}")
            if clear:
                self.sig_known &= ~m
            elif self.depth == 0:
                self.sig_known |= m
        elif c < 0.9:
            self.emit(f"irq {self.r.randint(1, 255)}")
        else:
            self.emit(f"{self.r.choice(['rdstat', 'rdstatc'])} {self.reg()}")

    def cat_illegal(self):
        """An undefined encoding (ISA.md 3): an undefined opcode executes as
        NOP and sets STATUS.illegal (compared); an undefined sub-opcode of a
        group opcode completes unflagged and writes the unit's read data to
        rd. The other fields are random."""
        if self.r.random() < 0.5:
            op = self.r.choice(UNDEFINED_OPCODES)
            word = (op << 26) | self.r.getrandbits(26)
        else:
            # an undefined sub-opcode still writes rd with the unit's read
            # data (0, or the CRC value), so rd is chosen like any other
            # destination: never the enclosing loop's counter
            op, sub = self.r.choice(UNDEFINED_SUBS)
            rd = 0 if self.r.random() < 0.2 else int(self.reg()[1:])
            word = (op << 26) | (rd << 23) | (self.r.getrandbits(3) << 20) | (sub << 17) | self.r.getrandbits(17)
        self.emit(f".word {word:#010x}")

    # Watcher (ISA.md 4.6): three shapes, see the module docstring.
    def _wait_timeout(self, rt):
        """rt = TIME + K for a WAITE/WAITP timeout; K spans already-passed to comfortably late."""
        self.emit(f"rdtime {rt}")
        self.emit(f"addi {rt}, {rt}, {self.r.choice(WAIT_TIMEOUTS)}")

    def _watch_filler(self, n):
        for _ in range(n):
            self.r.choice([self.cat_nop, self.cat_alu_rr, self.cat_alu_ri, self.cat_shift])()

    def cat_watch(self):
        c = self.r.random()
        if c < 0.25:
            self._watch_const()
        elif c < 0.65:
            self._watch_own()
        else:
            self._watch_any()

    def _watch_const(self):
        """Level-low on a pin that reads 0: the event is certain, so no timeout
        (rs = r0). A second WAITE sees the level re-trigger the watcher."""
        p = self.r.choice(self.const_low_pins)
        rd = self.reg()
        if self.r.random() < 0.5:
            self.emit(f"watch {p}, {W_LOW}")
            self._watch_filler(self.r.randint(0, 2))
            self.emit(f"waite {rd}, r0")
            if self.r.random() < 0.5:
                self.emit(f"waite {self.reg()}, r0")
        else:
            self.emit(f"waitp {rd}, r0, {p | (W_LOW << 5)}")
        if self.r.random() < 0.5:
            self.emit(f"rdstat {self.reg()}")

    def _watch_own(self):
        """Edges the program makes itself: on a uo pin (PINS[15:8] is POUT) or a
        uio pin it drives (DIR set first), by immediate or timed writes, one to
        three toggles (a second edge of the watched sense sets overrun), then
        WAITE after WATCH, or a one-shot WAITP armed after the writes (so only
        timed edges landing after the arm are seen). Always with a timeout: the
        other thread may write any pin at any time."""
        uio = self.r.random() < 0.3
        p = self.r.randint(0, 7) if uio else self.r.choice(UO_PINS)
        rt = self.reg()
        rd = self.reg(exclude=(rt,))
        if uio:
            self.emit(f"li {rt}, 255")
            self.emit(f"pincfg {rt}")               # DIR = all uio outputs, OD = 0
        level = self.r.randint(0, 1)
        self.emit(f"{'setp' if level else 'clrp'} {1 << p}")
        c = self.r.random()
        if c < 0.7:
            cond = W_RISE if level == 0 else W_FALL
        elif c < 0.85:
            cond = W_HIGH if level == 0 else W_LOW
        else:
            cond = self.r.randint(0, 3)
        one_shot = self.r.random() < 0.3
        if not one_shot:
            self.emit(f"watch {p}, {cond}")
        for _ in range(self.r.randint(1, 3)):
            level = 1 - level
            mask = (1 << p) | (self.r.getrandbits(16) if self.r.random() < 0.2 else 0)
            if self.r.random() < 0.3:
                self.emit(f"rdtime {rt}")
                self.emit(f"addi {rt}, {rt}, {self.r.randint(2, 12)}")
                self.emit(f"{'setpt' if level else 'clrpt'} {rt}, {mask}")
                self.used_timed = True
            else:
                self.emit(f"{'setp' if level else 'clrp'} {mask}")
            self._watch_filler(self.r.randint(0, 2))
        self._wait_timeout(rt)
        if one_shot:
            self.emit(f"waitp {rd}, {rt}, {p | (cond << 5)}")
        else:
            self.emit(f"waite {rd}, {rt}")
            if self.r.random() < 0.3:
                self._wait_timeout(rt)
                self.emit(f"waite {self.reg(exclude=(rt,))}, {rt}")
        if self.r.random() < 0.5:
            self.emit(f"rdstat {self.reg()}")

    def _watch_any(self):
        """Any pin (uio loopback, POUT mirror, constant inputs, out-of-range
        indices), any condition, enabled or not, random pin traffic in between,
        a timeout."""
        p = self.r.choice(WATCH_PINS)
        cond = self.r.randint(0, 3)
        rt = self.reg()
        rd = self.reg(exclude=(rt,))
        one_shot = self.r.random() < 0.3
        if not one_shot:
            if self.r.random() < 0.15:
                self.emit(f"watch {p | (cond << 5)}")      # enable = 0: only the timeout completes the wait
            else:
                self.emit(f"watch {p}, {cond}")
        for _ in range(self.r.randint(0, 3)):
            if self.pins and self.r.random() < 0.6:
                self.cat_pins()
            else:
                self._watch_filler(1)
        self._wait_timeout(rt)
        if one_shot:
            self.emit(f"waitp {rd}, {rt}, {p | (cond << 5)}")
        else:
            self.emit(f"waite {rd}, {rt}")
        if self.r.random() < 0.5:
            self.emit(f"rdstat {self.reg()}")

    # ------------------------------------------------------------- structure
    def simple(self):
        """One straight-line step (an instruction or a short deterministic sequence)."""
        cats = [(self.cat_alu_rr, 30), (self.cat_alu_ri, 20), (self.cat_shift, 8), (self.cat_lui, 6),
                (self.cat_li, 6), (self.cat_brev, 4), (self.cat_sext, 4), (self.cat_bfe, 4), (self.cat_nop, 1)]
        if self.mem:
            cats.append((self.cat_mem, 10))
        if self.pins:
            cats.append((self.cat_pins, 5))
        if self.time_ops:
            cats.append((self.cat_time, 3))
        if self.timed:
            cats.append((self.cat_timed, 4))
        if self.fifo and not self.in_sub:
            cats.append((self.cat_fifo, 5))
        if self.crc:
            cats.append((self.cat_crc, 3))
            cats.append((self.cat_crc_light, 2))
        if self.ser:
            cats.append((self.cat_ser, 3))
        if self.ser_slave:
            cats.append((self.cat_ser_slave, 2))
        if self.sig:
            cats.append((self.cat_sig, 4))
        if self.watch:
            cats.append((self.cat_watch, 4))
        if self.illegal:
            cats.append((self.cat_illegal, 1))
        fn = self.r.choices([c for c, _ in cats], weights=[w for _, w in cats])[0]
        self.uses[fn.__name__[4:]] = self.uses.get(fn.__name__[4:], 0) + 1
        fn()

    def block(self, n):
        for _ in range(n):
            self.simple()

    def forward_branch(self):
        lab = self.label()
        op = self.r.choice(BRANCH + ["bbs", "bbc", "bz", "bnz", "j"])
        if op == "j":
            self.emit(f"j {lab}")                    # the block below is skipped (dead code)
        elif op in ("bbs", "bbc"):
            self.emit(f"{op} {self.reg()}, {self.r.randint(0, 31)}, {lab}")
        elif op in ("bz", "bnz"):
            self.emit(f"{op} {self.reg()}, {lab}")
        else:
            self.emit(f"{op} {self.reg()}, {self.reg()}, {lab}")
        self.depth += 1
        self.block(self.r.randint(1, 4))
        self.depth -= 1
        self.lines.append(f"{lab}:")

    def loop(self):
        cnt = self.reg()
        lab = self.label()
        n = self.r.randint(1, 5)
        self.emit(f"li {cnt}, {n}")
        self.lines.append(f"{lab}:")
        # body must not touch the counter
        saved = REGS[:]
        self.depth += 1
        self.loop_mult = n
        try:
            REGS.remove(cnt)
            self.block(self.r.randint(1, 3))
        finally:
            REGS[:] = saved
            self.depth -= 1
            self.loop_mult = 1
        self.emit(f"djnz {cnt}, {lab}")

    def call(self, subs):
        if subs:
            sub = self.r.choice(subs)
            self.called_subs.add(sub)
            if self.r.random() < 0.3:
                rx = self.reg()
                self.emit(f"li {rx}, ({sub} >> 2)")   # word address of the subroutine
                self.emit(f"jalr r7, {rx}")           # indirect call; the subroutine's RET is JR r7
            else:
                self.emit(f"call {sub}")

    def generate(self):
        subs = [self.label() for _ in range(self.r.randint(0, 2))]
        if self.handshake_bit is not None:
            self.emit(f"sigset {1 << self.handshake_bit}")   # "I have started": the other thread may wait on it
        body_len = self.length
        while body_len > 0:
            k = self.r.random()
            if k < 0.65:
                self.simple(); body_len -= 1
            elif k < 0.80:
                self.forward_branch(); body_len -= 3
            elif k < 0.92:
                self.loop(); body_len -= 3
            else:
                self.call(subs); body_len -= 1
        drain_emitted = self.used_timed
        if drain_emitted:
            rt = self.reg()
            self.emit(f"rdtime {rt}")
            self.emit(f"waitt {rt}, 64")            # let every queued timed output fire before HALT
        halt_index = len(self.lines)
        self.emit(f"halt {self.r.randint(0, 255)}")
        # A1: a subroutine can queue a timed output too (simple() doesn't gate
        # timed/watch on in_sub), but subroutine bodies are only generated
        # here, after the check above and after HALT is already emitted. If
        # the top level never used a timed op, this loop's check couldn't see
        # one coming, so track each sub's own used_timed and, once we know
        # whether a *called* one queued anything, splice a drain before the
        # already-emitted HALT. Fixed registers only (no self.reg()/r.random()
        # draw), so this changes no program that doesn't need the drain and
        # perturbs no later random content of one that does.
        sub_timed = {}
        for s in subs:
            self.lines.append(f"{s}:")
            self.in_sub = True
            self.depth += 1
            outer_timed, self.used_timed = self.used_timed, False
            self.block(self.r.randint(1, 4))
            sub_timed[s] = self.used_timed
            self.used_timed = outer_timed or self.used_timed
            self.depth -= 1
            self.in_sub = False
            self.emit("ret")
        if not drain_emitted and any(sub_timed.get(s) for s in self.called_subs):
            self.lines[halt_index:halt_index] = ["        rdtime r1", "        waitt r1, 64"]
        return "\n".join(["; generated by test/cosim/gen.py"] + self.lines) + "\n"


def gen_kwargs(ops):
    """Map an op-name set (see ALL_OPS) to Gen keyword arguments."""
    ops = set(ops)
    return dict(pins="pins" in ops, time_ops="time" in ops, mem="mem" in ops, fifo="fifo" in ops,
                crc="crc" in ops, ser="ser" in ops, ser_rx="ser_rx" in ops, ser_slave="ser_slave" in ops,
                sig="sig" in ops, timed="timed" in ops, watch="watch" in ops, illegal="illegal" in ops)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--ops", default="pins,time,mem", help="comma list from: " + ",".join(ALL_OPS) + " (or 'all')")
    ap.add_argument("--h2c", type=int, default=0, help="words the harness pre-loads into H2C")
    ap.add_argument("--phase-exact", action="store_true")
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    ops = set(ALL_OPS) if a.ops == "all" else set(a.ops.split(","))
    g = Gen(a.seed, a.len, h2c_words=a.h2c, phase_exact=a.phase_exact, **gen_kwargs(ops))
    with open(a.out, "w") as f:
        f.write(g.generate())


if __name__ == "__main__":
    main()
