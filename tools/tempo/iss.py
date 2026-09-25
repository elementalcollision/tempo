"""TEMPO instruction-set simulator: a cycle-accurate golden model of the
architecture in ``docs/spec/ARCH.md`` section 2 (the ``NT=2`` barrel core)
and the peripheral semantics in ``docs/spec/ISA.md`` section 4.

Per-cycle model
----------------
``TIME`` increments every clock; ``phase = TIME % 2`` selects which thread
*issues* this cycle (may make one memory request) while the *other* thread
*executes* (decodes/commits whatever it fetched/requested one cycle ago) --
see ARCH.md section 2's diagram. Concretely, each thread carries small
pipeline-bridge state (``fetch_pending``, ``mem_pending``/``data_pending``
for the second slot of ``LW/LB/SW/SB``, ``ir``/``ir_valid`` for blocking-op
re-attempts) that is written during its issue turn and consumed during its
*next* execute turn, one cycle later -- this reproduces the registered
1-cycle SRAM read latency without a literal pipeline-register simulation.
Since the two threads' issue cycles never coincide (ARCH.md section 2),
they never contend for the memory port in this model; host memory access
(``read_word``/``write_word``) is treated as an instantaneous side channel
(see NOTES-toolchain.md) rather than a cycle-accurate arbiter steal.

Every *unit* op (opcodes routed through ARCH.md section 5's "unit request
bus": ``0x34-0x3F`` tio, ``0x1D`` SER, ``0x1E`` CRC, ``0x1F`` SYS) is
dispatched to a handler that returns whether it completes *this* execute
cycle; if not, the thread caches the instruction (``ir``/``ir_valid``) and
retries on its next execute turn without re-fetching, matching
"blocking instructions ... re-attempt every slot" (ISA.md 1.1). Every unit
op writes its unit's read data to rd in the slot it completes, as the RTL
does (``tempo_core.v:381-383, 397``): the handlers of the ops with a
destination write it themselves, and ``_execute`` writes it for the others
(``UNIT_OPS_WITHOUT_RD``: 0, or the thread's CRC value before the op), so a
non-zero rd field on one of those is written too (VERIFICATION.md section 8,
finding 26).
"""

from __future__ import annotations

import argparse
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import isa

__all__ = ["Machine", "ThreadState", "UNIT_OPS_WITHOUT_RD", "main"]

MEM_WORDS = isa.MEM_WORDS
MEM_BYTES = MEM_WORDS * 4
NT = 2
TOQ_DEPTH = 2
HOST_FIFO_DEPTH = 4


def _is_unit_op(opcode: int) -> bool:
    """Routed through the unit bus (tempo_core.v:332): TIO 0x34-0x3F and the group opcodes."""
    return opcode >= 0x34 or opcode in isa.GROUP_OPCODES


# The unit ops without a destination of their own. The RTL writes every unit op's read data
# u_rd to the rd field when the op completes (rd_we_op = 1 for every unit op, the value u_rd;
# tempo_core.v:381-383, 397; the write at completion, :348, 454-457), and for these the units
# return 0 (TIO, tempo_tio.v:430; SER, tempo_ser_block.v:124-126; SYS, tempo_sys.v:208) or,
# for CRCCFG, CRCINIT, CRCPOLY and CRCFEED, the thread's CRC value as it stood before the op
# (registered state read at the width in force before it, tempo_crc_block.v:121,
# tempo_crc.v:32, 92). The assembler encodes their rd as 0, which drops the write
# (VERIFICATION.md section 8, finding 26). The undefined sub-opcodes of the group opcodes
# behave the same way (item 14).
UNIT_OPS_WITHOUT_RD = frozenset(d.mnemonic for d in isa.OPCODE_TABLE
                                if _is_unit_op(d.opcode) and "rd" not in d.operand_names)


def _mask32(v: int) -> int:
    return v & 0xFFFFFFFF


def _bit_reverse32(v: int) -> int:
    v &= 0xFFFFFFFF
    r = 0
    for _ in range(32):
        r = (r << 1) | (v & 1)
        v >>= 1
    return r


# ==========================================================================
# Thread state
# ==========================================================================

@dataclass
class ThreadState:
    tid: int
    pc: int = 0
    regs: List[int] = field(default_factory=lambda: [0] * 8)

    ir: int = 0
    ir_valid: bool = False
    fetch_pending: bool = False

    # bridges the 2-slot LW/LB/SW/SB access across issue/execute turns
    mem_pending: bool = False
    data_pending: bool = False
    pend_addr: int = 0
    pend_is_load: bool = False
    pend_is_byte: bool = False
    pend_rd: int = 0
    pend_wdata: int = 0

    halted: bool = False
    haltcode: int = 0
    to_flag: int = 0
    late: bool = False          # sticky LATE (ISA.md 1.2)

    run: bool = False           # host CTRL run bit (level)
    step_arm: bool = False      # host CTRL step pulse -> armed for 1 instr

    retired: int = 0

    # timed-output FIFO (ISA.md 4.5): entries {t, val16, mask16}, and the enqueue TIME (-1 after a time_rst)
    toq: List[Tuple[int, int, int, int]] = field(default_factory=list)   # (t, val, mask, enqueue TIME)

    # INT sample (ARCH.md sec 6)
    int_armed: bool = False
    int_just_armed: bool = False
    int_t: int = 0
    int_ready: bool = False
    int_val: int = 0

    # watcher (ISA.md 4.6): registered state, updated at the end of each cycle
    # by Machine._tick_watcher from the registered PINS vector and from what
    # the cycle's instruction requested (w_cfg / w_consume / w_disable), in
    # the priority order of tempo_tio.v: a WATCH (or WAITP arm) clears
    # pending and overrun and installs the config from the next cycle on; a
    # WAITE/WAITP completing this cycle consumes pending, and an event of the
    # same cycle is not latched (an edge counts as overrun instead when the
    # event being consumed was pending); a completing WAITP disables the
    # watcher with it.
    w_en: bool = False
    w_pin: int = 0
    w_cond: int = 0
    w_pending: bool = False
    w_evt_time: int = 0
    w_overrun: bool = False
    w_cfg: tuple | None = None       # (en, pin, cond) written this cycle
    w_consume: bool = False          # a WAITE/WAITP completed this cycle
    w_disable: bool = False          # ... and it was a WAITP

    # CRC engine (ISA.md 4.8), one per thread -- value kept LEFT-ALIGNED
    # internally (crc_l = value << (32-width)), matching tempo_crc.
    crc_l: int = 0
    crc_width: int = 32
    crc_poly: int = 0            # left-aligned at the width in force when CRCPOLY ran, top bit
                                 # implicit: the RTL's poly_l; a later CRCCFG leaves it (finding 25)
    crc_refin: bool = False

    # inter-thread signal flags are process-wide (ISA.md 4.9), not per
    # thread; see Machine.signals. FIFOs/host flags likewise machine-wide.

    def read(self, r: int) -> int:
        return self.regs[r & 0x7]

    def write(self, r: int, value: int) -> None:
        r &= 0x7
        if r != 0:
            self.regs[r] = _mask32(value)

    def crc_value(self) -> int:
        """The CRC value right-aligned at the width in force (CRCRD; the CRC unit's u_rd)."""
        return (self.crc_l if self.crc_width >= 32 else (self.crc_l >> (32 - self.crc_width))) & 0xFFFFFFFF


@dataclass
class _StepOutcome:
    done: bool
    pc: Optional[int] = None     # absolute new PC (word addr); None = pc+1


# ==========================================================================
# Serializer (ISA.md 4.7 / ARCH.md sec 7): one instance per unit (0, 1).
# ==========================================================================

@dataclass
class SerState:
    idx: int
    # config (SCFG): all 0 at power-on, as the RTL's cfg_q (tempo_ser.v:325), so a unit
    # used before its first SCFG runs LSB first, NRZ, timeline (finding 24)
    out_pin: int = 0
    in_pin: int = 0
    clk_pin: int = 0
    tx_en: bool = False
    rx_en: bool = False
    clk_src: bool = False    # 0 internal timeline, 1 external clock
    clk_gen: bool = False    # drive clk_pin (master)
    cpol: bool = False
    cpha: bool = False
    msb_first: bool = False
    linecode: int = 0        # 0 NRZ, 1 NRZI, 2 Manchester, 3 Manchester-inv
    diff: bool = False
    idle: int = 0

    period: int = 0          # 24.8 fixed point (raw SPER value)
    t0: int = 0
    t_next: int = 0
    frac: int = 0
    running: bool = False
    # Sub-event targets of the current cell, latched at SSTART and at every
    # boundary from the period in force then (the RTL's t_half/t_q1/t_q3):
    # a period change mid-cell does not move this cell's events.
    t_half: int = 0
    t_q1: int = 0
    t_q3: int = 0
    cur_bit_start: int = 0   # t_next as of the start of the CURRENT bit period
                             # (t_next itself advances to the NEXT boundary the
                             # instant the current one fires, so quarter/mid/
                             # three-quarter sub-events must be computed from
                             # this frozen snapshot, not from live t_next)
    mid_done: bool = False
    rx_q1_done: bool = False
    rx_q3_done: bool = False
    rx_sample1: int = 0
    rx_sample2: int = 0

    tx_hold: int = 0
    tx_hold_nbits: int = 0
    tx_hold_valid: bool = False
    tx_cur_bit: int = 0      # tx_last_bit_q: the bit of the last transmit event
    tx_line_level: int = 0
    tx_started: bool = False
    tx_underrun: bool = False
    tx_last_active: bool = False   # a bit was output at the last transmit event (Manchester mid-bit needs it)

    rx_armed: bool = False
    rx_nbits: int = 0
    rx_shift: int = 0        # rx_shreg_q: written in place, cleared only by the arming SIN
    rx_count: int = 0
    rx_data: int = 0
    rx_valid: bool = False
    # Cycle-level registration (mirrors the RTL): a SOUT word and a SIN arm
    # take effect from the cycle after the instruction executes, so a bit
    # boundary in the same cycle still sees the previous state.
    tx_hold_time: int = -1
    rx_arm_time: int = -1
    # ... and a SIN's pop likewise: the RTL tests the registered
    # rx_result_valid_q (tempo_ser.v:468), so a word completing in the cycle
    # a SIN pops the result register is dropped and sets overrun
    # (VERIFICATION.md section 8, finding 15). The three, and the enqueue
    # stamp of each timed-output queue entry (ThreadState.toq), are TIMEs of
    # past cycles: a time_rst clears them (write_csr), as nothing registered
    # in an earlier cycle is pending after it (the RTL keeps no stamp; a
    # queued entry fires once the restarted TIME reaches its target,
    # tempo_tio.v:241).
    rx_pop_time: int = -1
    rx_overrun: bool = False
    rx_prev_level: int = 0
    manch_viol: bool = False

    clk_prev: int = 0
    clk_level: int = 0       # master mode: currently-driven clock level
    # SCFG/SPER/SSTART/SSTOP are register writes: they take effect after
    # the events of the cycle they execute in (the RTL's cfg_q/period_q/
    # running_q update at the clock edge). Queued here, applied by
    # Machine._ser_apply_pending at the end of the cycle's serializer tick.
    pend_cfg: Optional[int] = None
    pend_period: Optional[int] = None
    pend_start: Optional[int] = None
    pend_stop: bool = False
    # The in-flight word: one register for every mode, as the RTL's tx_data_q,
    # tx_nbits_q, tx_pos_q, tx_active_q and tx_done_q (tempo_ser.v:76-79, 218),
    # so a word in flight carries across an SCFG mode switch (finding 20). The
    # word is never shifted: position tx_pos goes out as bit msb_first ?
    # nbits-1-pos : pos (cont_idx, the msb_first in force then; finding 16).
    # Timeline: loaded at a boundary with the shifter idle, active until the
    # boundary of its last bit. Clocked-like (SPI master/slave): active until
    # its last bit has been SAMPLED (tx_done); the next word loads immediately
    # when idle or at the drive event after the last sample (gapless); a
    # master's clock runs, with tx_en set, while a word is in flight and, with
    # tx_en clear, while an rx_en receiver is armed (tempo_ser.v:238).
    tx_active: bool = False
    tx_done: bool = False
    tx_pos: int = 0          # 5 bits, as tx_pos_q (tempo_ser.v:78)
    tx_samp: int = 0
    tx_nbits_idx: int = 0
    tx_data: int = 0
    clk_cell_active: bool = False


# ==========================================================================
# Machine
# ==========================================================================

class Machine:
    """Cycle-accurate TEMPO simulator. See the module docstring."""

    def __init__(self, mem_impl: str = "generic") -> None:
        self.mem_impl = mem_impl  # accepted for API parity; behaviourally identical
        self.mem = bytearray(MEM_BYTES)
        self.time = 0
        # Which TIME parity thread 0 issues on (see align_start): the RTL's
        # barrel slot counter free-runs from reset while TIME is reset by the
        # host, so their relative phase is whatever the host's CTRL write
        # happened to land on; the default (0) is thread 0 on even TIME.
        self.slot_phase = 0
        self.threads: List[ThreadState] = [ThreadState(0), ThreadState(1)]
        self.threads[1].pc = 0x200  # HOST.md/ISA.md: thread 1 reset PC default
        self.pc_init_1 = 0x200

        # ---- pins (ISA.md 1.4) ----
        self.pout = 0        # POUT[15:0]
        self.dir = 0         # DIR[7:0]
        self.od = 0          # OD[7:0]
        self._ext_drive = [1] * 24   # external driver per pin index (default weak pull-up = 1)
        # 0 from reset; align_start settles these four to the pads (VERIFICATION.md section 8, finding 17)
        self._sync0 = 0              # synchronizer stage 1 (24-bit raw pad vector)
        self._sync1 = 0              # synchronizer stage 2 == pins_q's [7:0]/[23:16]
        self._pins_tick = 0          # PINS as registered for the current cycle (see step_cycle)
        self._pins_prev = 0          # ... and for the previous one (RTL pins_prev, edge detection)
        self.pin_log: List[Tuple[int, int, int]] = []   # (TIME, pin_index, value) pad OUTPUT changes
        self._prev_drive = [0] * 24  # last-logged drive value per chip-driveable pin

        # ---- misc sticky/global state ----
        self.illegal = False

        # ---- serializers (ISA.md 4.7) ----
        self.ser: List[SerState] = [SerState(0), SerState(1)]

        # ---- host FIFOs, signals, flags (ISA.md 4.9) ----
        self.c2h: List[int] = []     # core -> host
        self.h2c: List[int] = []     # host -> core
        self.signals = 0             # 8 inter-thread signal flags (shared)
        self.host_flags = 0          # 8 flags set by IRQ, W1C by host
        self.irq_mask = 0            # 10 bits (HOST.md CSR 0x0C)
        self.scratch = 0
        self._h2c_ovf = False        # sticky STATUS.h2c_ovf

        self._exec_table: Dict[str, Callable[["Machine", int, isa.Decoded, bool], _StepOutcome]] = {}
        self._register_alu_handlers()
        self._register_branch_handlers()
        self._register_mem_handlers()
        self._register_misc_handlers()
        self._register_ser_handlers()
        self._register_crc_handlers()
        self._register_sys_handlers()

        self._trace_enabled = False
        self.trace_lines: List[str] = []

    # ---------------------------------------------------------------
    # Loading
    # ---------------------------------------------------------------

    def load_words(self, words: Sequence[int], base_word: int = 0) -> None:
        base = (base_word * 4) & 0xFFF
        for i, w in enumerate(words):
            addr = (base + 4 * i) & 0xFFF
            self.mem[addr:addr + 4] = struct.pack("<I", _mask32(w))

    def load_bin(self, path) -> None:
        data = Path(path).read_bytes()
        if len(data) % 4 != 0:
            raise ValueError(f"binary image length {len(data)} is not a multiple of 4")
        n = len(data) // 4
        words = struct.unpack(f"<{n}I", data)
        self.load_words(words, 0)

    # ---------------------------------------------------------------
    # Direct memory access (host side channel -- see module docstring)
    # ---------------------------------------------------------------

    def read_word(self, byte_addr: int) -> int:
        a = byte_addr & 0xFFF & ~3
        return struct.unpack_from("<I", self.mem, a)[0]

    def write_word(self, byte_addr: int, value: int) -> None:
        a = byte_addr & 0xFFF & ~3
        struct.pack_into("<I", self.mem, a, _mask32(value))

    def dump_words(self, start_word: int, n: int) -> List[int]:
        out = []
        for i in range(n):
            out.append(self.read_word(((start_word + i) * 4) & 0xFFF))
        return out

    @property
    def mem_words(self) -> List[int]:
        return self.dump_words(0, MEM_WORDS)

    # ---------------------------------------------------------------
    # Architectural state accessors (cosim API)
    # ---------------------------------------------------------------

    def regs(self, tid: int) -> List[int]:
        return list(self.threads[tid & 1].regs)

    def pc(self, tid: int) -> int:
        return self.threads[tid & 1].pc

    def halted(self, tid: int) -> bool:
        return self.threads[tid & 1].halted

    def haltcode(self, tid: int) -> int:
        return self.threads[tid & 1].haltcode

    def retired(self, tid: int) -> int:
        return self.threads[tid & 1].retired

    @property
    def pincfg(self) -> int:
        return ((self.od & 0xFF) << 8) | (self.dir & 0xFF)

    @property
    def cycle(self) -> int:
        return self.time

    # ---------------------------------------------------------------
    # ALU helpers
    # ---------------------------------------------------------------

    @staticmethod
    def _s32(v: int) -> int:
        return isa.sign_extend(v, 32)

    def _register_alu_handlers(self) -> None:
        t = self._exec_table

        def r3(fn):
            def h(m, tid, d, first):
                th = m.threads[tid]
                a, b = th.read(d.operands["rs"]), th.read(d.operands["rt"])
                th.write(d.operands["rd"], fn(a, b))
                return _StepOutcome(True)
            return h

        t["NOP"] = lambda m, tid, d, first: _StepOutcome(True)
        t["ADD"] = r3(lambda a, b: _mask32(a + b))
        t["SUB"] = r3(lambda a, b: _mask32(a - b))
        t["AND"] = r3(lambda a, b: a & b)
        t["OR"] = r3(lambda a, b: a | b)
        t["XOR"] = r3(lambda a, b: a ^ b)
        t["SLL"] = r3(lambda a, b: _mask32(a << (b & 0x1F)))
        t["SRL"] = r3(lambda a, b: a >> (b & 0x1F))
        t["SRA"] = r3(lambda a, b: _mask32(Machine._s32(a) >> (b & 0x1F)))
        t["SLT"] = r3(lambda a, b: 1 if Machine._s32(a) < Machine._s32(b) else 0)
        t["SLTU"] = r3(lambda a, b: 1 if a < b else 0)
        t["ROR"] = r3(lambda a, b: _mask32((a >> (b & 0x1F)) | (a << (32 - (b & 0x1F)))))

        def h_brev(m, tid, d, first):
            th = m.threads[tid]
            th.write(d.operands["rd"], _bit_reverse32(th.read(d.operands["rs"])))
            return _StepOutcome(True)
        t["BREV"] = h_brev

        def h_sext(m, tid, d, first):
            th = m.threads[tid]
            bit = d.operands["bit"] & 0x1F
            width = bit + 1
            val = th.read(d.operands["rs"]) & ((1 << width) - 1)
            th.write(d.operands["rd"], _mask32(isa.sign_extend(val, width)))
            return _StepOutcome(True)
        t["SEXT"] = h_sext

        def h_bfe(m, tid, d, first):
            th = m.threads[tid]
            pos, width = d.operands["pos"] & 0x1F, d.operands["width"]
            th.write(d.operands["rd"], (th.read(d.operands["rs"]) >> pos) & ((1 << width) - 1))
            return _StepOutcome(True)
        t["BFE"] = h_bfe

        def ri(fn, key="imm"):
            # NOTE: isa.py names the immediate operand 'imm' for ADDI/ANDI/
            # ORI/XORI/SLTI/SLTIU but 'shamt' for SLLI/SRLI/SRAI/RORI (see
            # isa.py's OPCODE_TABLE) -- `key` must match, or this raises
            # KeyError (caught by test_iss_alu.py's immediate-shift tests).
            def h(m, tid, d, first):
                th = m.threads[tid]
                th.write(d.operands["rd"], fn(th.read(d.operands["rs"]), d.operands[key]))
                return _StepOutcome(True)
            return h

        t["ADDI"] = ri(lambda a, imm: _mask32(a + imm))
        t["ANDI"] = ri(lambda a, imm: a & imm)
        t["ORI"] = ri(lambda a, imm: a | imm)
        t["XORI"] = ri(lambda a, imm: a ^ imm)
        t["SLLI"] = ri(lambda a, sh: _mask32(a << (sh & 0x1F)), key="shamt")
        t["SRLI"] = ri(lambda a, sh: a >> (sh & 0x1F), key="shamt")
        t["SRAI"] = ri(lambda a, sh: _mask32(Machine._s32(a) >> (sh & 0x1F)), key="shamt")
        t["SLTI"] = ri(lambda a, imm: 1 if Machine._s32(a) < imm else 0)
        # SLTIU: sign-extend the 16-bit immediate, then compare UNSIGNED (ISA.md 3).
        t["SLTIU"] = ri(lambda a, imm: 1 if a < _mask32(imm) else 0)
        t["RORI"] = ri(lambda a, sh: _mask32((a >> (sh & 0x1F)) | (a << (32 - (sh & 0x1F)))), key="shamt")

        def h_lui(m, tid, d, first):
            m.threads[tid].write(d.operands["rd"], _mask32(d.operands["imm"] << 16))
            return _StepOutcome(True)
        t["LUI"] = h_lui

    def _register_branch_handlers(self) -> None:
        t = self._exec_table

        def branch(cond):
            def h(m, tid, d, first):
                th = m.threads[tid]
                a, b = th.read(d.operands["rs"]), th.read(d.operands["rt"])
                if cond(a, b):
                    return _StepOutcome(True, pc=(th.pc + 1 + d.operands["off"]) & 0x3FF)
                return _StepOutcome(True)
            return h

        t["BEQ"] = branch(lambda a, b: a == b)
        t["BNE"] = branch(lambda a, b: a != b)
        t["BLT"] = branch(lambda a, b: Machine._s32(a) < Machine._s32(b))
        t["BGE"] = branch(lambda a, b: Machine._s32(a) >= Machine._s32(b))
        t["BLTU"] = branch(lambda a, b: a < b)
        t["BGEU"] = branch(lambda a, b: a >= b)

        def h_j(m, tid, d, first):
            return _StepOutcome(True, pc=d.operands["target"] & 0x3FF)
        t["J"] = h_j

        def h_jal(m, tid, d, first):
            th = m.threads[tid]
            th.write(d.operands["rd"], (th.pc + 1) & 0x3FF)
            return _StepOutcome(True, pc=d.operands["target"] & 0x3FF)
        t["JAL"] = h_jal

        def h_jr(m, tid, d, first):
            th = m.threads[tid]
            return _StepOutcome(True, pc=th.read(d.operands["rs"]) & 0x3FF)
        t["JR"] = h_jr

        def h_jalr(m, tid, d, first):
            th = m.threads[tid]
            target = th.read(d.operands["rs"]) & 0x3FF
            th.write(d.operands["rd"], (th.pc + 1) & 0x3FF)
            return _StepOutcome(True, pc=target)
        t["JALR"] = h_jalr

        def h_djnz(m, tid, d, first):
            th = m.threads[tid]
            v = _mask32(th.read(d.operands["rd"]) - 1)
            th.write(d.operands["rd"], v)
            if v != 0:
                return _StepOutcome(True, pc=(th.pc + 1 + d.operands["off"]) & 0x3FF)
            return _StepOutcome(True)
        t["DJNZ"] = h_djnz

        def h_bto(want):
            def h(m, tid, d, first):
                th = m.threads[tid]
                if th.to_flag == want:
                    return _StepOutcome(True, pc=(th.pc + 1 + d.operands["off"]) & 0x3FF)
                return _StepOutcome(True)
            return h
        t["BTO"] = h_bto(1)
        t["BNTO"] = h_bto(0)

        def h_bb(want):
            def h(m, tid, d, first):
                th = m.threads[tid]
                bit = (th.read(d.operands["rs"]) >> (d.operands["bit"] & 0x1F)) & 1
                if bit == want:
                    return _StepOutcome(True, pc=(th.pc + 1 + d.operands["off"]) & 0x3FF)
                return _StepOutcome(True)
            return h
        t["BBS"] = h_bb(1)
        t["BBC"] = h_bb(0)

        def h_halt(m, tid, d, first):
            th = m.threads[tid]
            th.halted = True
            th.haltcode = d.operands["imm"] & 0xFF
            return _StepOutcome(True)
        t["HALT"] = h_halt

    def _register_mem_handlers(self) -> None:
        t = self._exec_table

        def h_load(is_byte):
            def h(m, tid, d, first):
                th = m.threads[tid]
                addr = _mask32(th.read(d.operands["rs"]) + d.operands["imm"]) & 0xFFF
                th.mem_pending = True
                th.pend_is_load = True
                th.pend_is_byte = is_byte
                th.pend_addr = addr if is_byte else (addr & ~3)
                th.pend_rd = d.operands["rd"]
                return _StepOutcome(True)
            return h
        t["LW"] = h_load(False)
        t["LB"] = h_load(True)

        def h_store(is_byte):
            def h(m, tid, d, first):
                th = m.threads[tid]
                addr = _mask32(th.read(d.operands["rs"]) + d.operands["imm"]) & 0xFFF
                th.mem_pending = True
                th.pend_is_load = False
                th.pend_is_byte = is_byte
                th.pend_addr = addr if is_byte else (addr & ~3)
                th.pend_wdata = th.read(d.operands["rt"])
                return _StepOutcome(True)
            return h
        t["SW"] = h_store(False)
        t["SB"] = h_store(True)

    # ---------------------------------------------------------------
    # Pins (ISA.md 1.4, ARCH.md sec 6)
    # ---------------------------------------------------------------

    def set_input(self, pin_index: int, value: int) -> None:
        """Drive an external value onto a pad input (bits 0-7, 16-23)."""
        self._ext_drive[pin_index & 0x1F] = 1 if value else 0

    def _ser_override(self) -> Tuple[int, int]:
        """Combined {mask,val} of pins the serializers claim (tempo_ser.v OVR
        block): a unit claims out_pin (and out_pin+1 with `diff`) while
        tx_en is set and clk_pin while clk_gen is set, whether or not it is
        running; a stopped unit shows idle / cpol. Within a unit the data
        pin wins over the clock pin; between units, unit 1 wins. out_pin
        16-31 is reserved (ISA.md 4.7): the RTL computes out_pin+1 in 5 bits
        (tempo_ser.v:525-526), so out_pin 31 with diff claims pin 0 there
        and nothing here (VERIFICATION.md section 8, entry 23)."""
        mask = 0
        val = 0
        for s in self.ser:
            m = 0
            v = 0
            out = s.tx_line_level if s.running else s.idle
            clk = s.clk_level if s.running else (1 if s.cpol else 0)
            if s.clk_gen and s.clk_pin < 16:
                m |= 1 << s.clk_pin
                v = (v & ~(1 << s.clk_pin)) | (clk << s.clk_pin)
            if s.tx_en and s.diff and s.out_pin < 15:
                m |= 1 << (s.out_pin + 1)
                v = (v & ~(1 << (s.out_pin + 1))) | ((1 - out) << (s.out_pin + 1))
            if s.tx_en and s.out_pin < 16:
                m |= 1 << s.out_pin
                v = (v & ~(1 << s.out_pin)) | (out << s.out_pin)
            if m == 0:
                continue
            val = (val & ~m) | (v & m)
            mask |= m
        return mask & 0xFFFF, val & 0xFFFF

    def _pin_drive(self, i: int) -> int:
        """What the chip wants to drive at pin-space index i (0-7 uio, 10-15
        uo_out), before DIR/OD gating -- POUT, or a serializer override."""
        ovr_mask, ovr_val = self._ser_override()
        if (ovr_mask >> i) & 1:
            return (ovr_val >> i) & 1
        return (self.pout >> i) & 1

    def _uio_driving(self, i: int) -> bool:
        if (self.od >> i) & 1:
            return self._pin_drive(i) == 0
        return (self.dir >> i) & 1 == 1

    def _uio_pad_value(self, i: int) -> int:
        if self._uio_driving(i):
            return self._pin_drive(i)
        return self._ext_drive[i]

    def _raw_pad_vector(self) -> int:
        # bit 9 is the IRQ line (uo_out[1]), combinational in the RTL from
        # registered state (flags, C2H fill, halted), so its pad timing is a
        # POUT write's; it is logged but never enters PINS (PINS[9] = POUT[9] = 0)
        v = (1 if self.irq_line() else 0) << 9
        for i in range(8):
            v |= self._uio_pad_value(i) << i
        for i in range(10, 16):
            v |= self._pin_drive(i) << i
        for i in range(16, 24):
            v |= self._ext_drive[i] << i
        return v

    def _log_output_changes(self, pad_q: int) -> None:
        # uio pins: log the resolved PAD level (so open-drain pins, which
        # alternate between driven-low and released/pulled-up, are visible);
        # uo pins: log the driven value. `pad_q` is this cycle's pad vector
        # (see _tick_peripherals), so an output written at TIME t is logged
        # at t + 1, exactly when the RTL's pad changes.
        for i in list(range(8)) + list(range(9, 16)):
            v = (pad_q >> i) & 1
            if v != self._prev_drive[i]:
                self._prev_drive[i] = v
                self.pin_log.append((self.time, i, v))

    @property
    def pins_q(self) -> int:
        """Synchronized 24-bit PINS vector (ARCH.md sec 6): bits [7:0] and
        [23:16] are the 2-flop synchronized pads; bits [15:8] mirror POUT
        with no extra delay."""
        return (self._sync1 & 0xFF00FF) | (self.pout & 0xFF00)

    def _apply_pout(self, mask: int, val: int) -> None:
        # ISA.md 4.4: bits 8,9 of any mask are ignored (host-owned pins).
        eff_mask = mask & ~0x300 & 0xFFFF
        self.pout = (self.pout & ~eff_mask & 0xFFFF) | (val & eff_mask)

    def _register_misc_handlers(self) -> None:
        t = self._exec_table

        def h_inp(m, tid, d, first):
            m.threads[tid].write(d.operands["rd"], m.pins_q)
            return _StepOutcome(True)
        t["INP"] = h_inp

        def h_int(m, tid, d, first):
            th = m.threads[tid]
            if first:
                th.int_t = th.read(d.operands["rs"])
                th.int_ready = False
                th.int_armed = True
                th.int_just_armed = True
                if isa.sign_extend(m.time - th.int_t, 32) >= 0:
                    th.late = True
                return _StepOutcome(False)
            if th.int_ready:
                th.write(d.operands["rd"], th.int_val)
                th.int_ready = False
                return _StepOutcome(True)
            return _StepOutcome(False)
        t["INT"] = h_int

        def h_outp(m, tid, d, first):
            th = m.threads[tid]
            m._apply_pout(d.operands["mask"], th.read(d.operands["rs"]))
            return _StepOutcome(True)
        t["OUTP"] = h_outp

        def h_outpb(m, tid, d, first):
            th = m.threads[tid]
            bit = th.read(d.operands["rs"]) & 1
            m._apply_pout(d.operands["mask"], 0xFFFF if bit else 0)
            return _StepOutcome(True)
        t["OUTPB"] = h_outpb

        def h_outt(m, tid, d, first):
            th = m.threads[tid]
            return m._queue_timed(th, th.read(d.operands["rt"]), th.read(d.operands["rs"]), d.operands["mask"])
        t["OUTT"] = h_outt

        def h_outtb(m, tid, d, first):
            th = m.threads[tid]
            bit = th.read(d.operands["rs"]) & 1
            return m._queue_timed(th, th.read(d.operands["rt"]), 0xFFFF if bit else 0, d.operands["mask"])
        t["OUTTB"] = h_outtb

        def h_setp(m, tid, d, first):
            m._apply_pout(d.operands["mask"], 0xFFFF)
            return _StepOutcome(True)
        t["SETP"] = h_setp

        def h_setpt(m, tid, d, first):
            th = m.threads[tid]
            return m._queue_timed(th, th.read(d.operands["rt"]), 0xFFFF, d.operands["mask"])
        t["SETPT"] = h_setpt

        def h_clrp(m, tid, d, first):
            m._apply_pout(d.operands["mask"], 0)
            return _StepOutcome(True)
        t["CLRP"] = h_clrp

        def h_clrpt(m, tid, d, first):
            th = m.threads[tid]
            return m._queue_timed(th, th.read(d.operands["rt"]), 0, d.operands["mask"])
        t["CLRPT"] = h_clrpt

        def h_pincfg(m, tid, d, first):
            th = m.threads[tid]
            v = th.read(d.operands["rs"])
            m.dir = v & 0xFF
            m.od = (v >> 8) & 0xFF
            return _StepOutcome(True)
        t["PINCFG"] = h_pincfg

        def h_rdtime(m, tid, d, first):
            m.threads[tid].write(d.operands["rd"], m.time)
            return _StepOutcome(True)
        t["RDTIME"] = h_rdtime

        def h_waitt(m, tid, d, first):
            th = m.threads[tid]
            target = _mask32(th.read(d.operands["rs"]) + d.operands["imm"])
            if isa.sign_extend(m.time - target, 32) >= 0:
                return _StepOutcome(True)
            return _StepOutcome(False)
        t["WAITT"] = h_waitt

        # The watcher's registers are written at the end of the cycle by
        # _tick_watcher; the handlers only record what the instruction asks
        # for and read the registered state (as the RTL's u_rd/u_flag do).
        def h_watch(m, tid, d, first):
            th = m.threads[tid]
            th.w_cfg = (bool(d.operands["enable"]), d.operands["pin"] & 0x1F, d.operands["cond"] & 0x3)
            return _StepOutcome(True)
        t["WATCH"] = h_watch

        def _wait_attempt(m, th, d, one_shot):
            rs_zero = d.operands["rs"] == 0
            timeout = (not rs_zero) and isa.sign_extend(m.time - th.read(d.operands["rs"]), 32) >= 0
            if not (th.w_pending or timeout):
                return _StepOutcome(False)
            # events take priority over timeouts (ISA.md 4.6)
            th.write(d.operands["rd"], th.w_evt_time if th.w_pending else m.time)
            th.to_flag = 0 if th.w_pending else 1
            th.w_consume = True
            th.w_disable = one_shot
            return _StepOutcome(True)

        def h_waite(m, tid, d, first):
            return _wait_attempt(m, m.threads[tid], d, False)
        t["WAITE"] = h_waite

        def h_waitp(m, tid, d, first):
            th = m.threads[tid]
            if first:
                th.w_cfg = (True, d.operands["pin"] & 0x1F, d.operands["cond"] & 0x3)
                return _StepOutcome(False)
            return _wait_attempt(m, th, d, True)
        t["WAITP"] = h_waitp

    def _queue_timed(self, th: "ThreadState", t: int, val: int, mask: int) -> _StepOutcome:
        if len(th.toq) >= TOQ_DEPTH:
            return _StepOutcome(False)
        if isa.sign_extend(self.time - t, 32) >= 0:
            th.late = True
        # the entry is written into the queue at the end of this cycle (RTL):
        # it can fire from the next cycle on, so a late target fires one
        # cycle after the instruction and shows on the pad the cycle after
        th.toq.append((_mask32(t), val & 0xFFFF, mask & 0xFFFF, self.time))
        return _StepOutcome(True)

    # ---------------------------------------------------------------
    # Serializers (ISA.md 4.7, ARCH.md sec 7)
    # ---------------------------------------------------------------

    # ---------------------------------------------------------------
    # CRC (ISA.md 4.8): one engine per thread, state left-aligned internally.
    # ---------------------------------------------------------------

    def _register_crc_handlers(self) -> None:
        t = self._exec_table

        def h_crccfg(m, tid, d, first):
            th = m.threads[tid]
            v = th.read(d.operands["rs"])
            th.crc_width = (v & 0x1F) + 1
            th.crc_refin = bool((v >> 8) & 1)
            return _StepOutcome(True)
        t["CRCCFG"] = h_crccfg

        def h_crcinit(m, tid, d, first):
            th = m.threads[tid]
            v = th.read(d.operands["rs"])
            width = th.crc_width
            th.crc_l = v & 0xFFFFFFFF if width >= 32 else (v & ((1 << width) - 1)) << (32 - width)
            return _StepOutcome(True)
        t["CRCINIT"] = h_crcinit

        def h_crcpoly(m, tid, d, first):
            # latched left-aligned at the width in force now, poly_l <= wdata << (32 - width)
            # (tempo_crc.v:87-88); CRCCFG does not touch it (tempo_crc.v:79-80 writes only
            # width_m1) (finding 25)
            th = m.threads[tid]
            th.crc_poly = (th.read(d.operands["rs"]) << (32 - th.crc_width)) & 0xFFFFFFFF
            return _StepOutcome(True)
        t["CRCPOLY"] = h_crcpoly

        def h_crcfeed(m, tid, d, first):
            th = m.threads[tid]
            rs_val = th.read(d.operands["rs"])
            # n = imm[3:0], clamped 0 -> 1 and 9..15 -> 8 (tempo_crc_block.v:64-66; finding 25)
            n = min(max(d.operands["n"], 1), 8)
            poly_l = th.crc_poly
            order = range(0, n) if th.crc_refin else range(n - 1, -1, -1)
            for i in order:
                bit = (rs_val >> i) & 1
                msb = (th.crc_l >> 31) & 1
                fb = msb ^ bit
                th.crc_l = (th.crc_l << 1) & 0xFFFFFFFF
                if fb:
                    th.crc_l ^= poly_l
            return _StepOutcome(True)
        t["CRCFEED"] = h_crcfeed

        def h_crcrd(m, tid, d, first):
            th = m.threads[tid]
            th.write(d.operands["rd"], th.crc_value())
            return _StepOutcome(True)
        t["CRCRD"] = h_crcrd

    # ---------------------------------------------------------------
    # Host FIFOs, signals, flags (ISA.md 4.9 / 4.10)
    # ---------------------------------------------------------------

    def _register_sys_handlers(self) -> None:
        t = self._exec_table

        def h_push(nb):
            def h(m, tid, d, first):
                th = m.threads[tid]
                if len(m.c2h) >= HOST_FIFO_DEPTH:
                    if nb:
                        th.to_flag = 1
                        return _StepOutcome(True)
                    return _StepOutcome(False)
                m.c2h.append(_mask32(th.read(d.operands["rs"])))
                if nb:
                    th.to_flag = 0
                return _StepOutcome(True)
            return h
        t["PUSH"] = h_push(False)
        t["PUSHNB"] = h_push(True)

        def h_pop(nb):
            def h(m, tid, d, first):
                th = m.threads[tid]
                if not m.h2c:
                    if nb:
                        th.to_flag = 1
                        th.write(d.operands["rd"], 0)
                        return _StepOutcome(True)
                    return _StepOutcome(False)
                val = m.h2c.pop(0)
                th.write(d.operands["rd"], val)
                if nb:
                    th.to_flag = 0
                return _StepOutcome(True)
            return h
        t["POP"] = h_pop(False)
        t["POPNB"] = h_pop(True)

        def h_sigset(m, tid, d, first):
            m.signals = (m.signals | d.operands["mask"]) & 0xFF
            return _StepOutcome(True)
        t["SIGSET"] = h_sigset

        def h_sigclr(m, tid, d, first):
            m.signals = (m.signals & ~d.operands["mask"]) & 0xFF
            return _StepOutcome(True)
        t["SIGCLR"] = h_sigclr

        def h_waitsig(clear):
            def h(m, tid, d, first):
                mask = d.operands["mask"] & 0xFF
                if m.signals & mask:
                    if clear:
                        m.signals &= ~mask & 0xFF
                    return _StepOutcome(True)
                return _StepOutcome(False)
            return h
        t["WAITSIG"] = h_waitsig(False)
        t["WAITSIGC"] = h_waitsig(True)

        def h_irq(m, tid, d, first):
            m.host_flags = (m.host_flags | d.operands["mask"]) & 0xFF
            return _StepOutcome(True)
        t["IRQ"] = h_irq

        def h_rdstat(clear_late):
            def h(m, tid, d, first):
                th = m.threads[tid]
                other = m.threads[1 - tid]
                val = (
                    (tid & 1)
                    | (th.to_flag << 1)
                    | ((1 if th.late else 0) << 2)
                    | ((1 if th.w_pending else 0) << 3)
                    | ((1 if th.w_overrun else 0) << 4)
                    | ((min(len(m.c2h), 4) & 0x7) << 5)
                    | ((min(len(m.h2c), 4) & 0x7) << 8)
                    | ((1 if (other.run and not other.halted) else 0) << 11)   # other thread active: RTL run_active = run & ~halted
                    | ((m.signals & 0xFF) << 12)
                    | ((min(len(th.toq), 2) & 0x3) << 20)
                )
                th.write(d.operands["rd"], val & 0xFFFFFFFF)
                if clear_late:
                    th.late = False
                return _StepOutcome(True)
            return h
        t["RDSTAT"] = h_rdstat(False)
        t["RDSTATC"] = h_rdstat(True)

    def push(self, word: int) -> bool:
        """Host pushes a word into H2C for the core's POP/POPNB to read
        (HOST.md PUSH command). Returns False (word dropped, STATUS.h2c_ovf
        set) if H2C is already full."""
        if len(self.h2c) >= HOST_FIFO_DEPTH:
            self._h2c_ovf = True
            return False
        self.h2c.append(_mask32(word))
        return True

    def pop(self) -> Optional[int]:
        """Host pops one word from C2H (filled by the core's PUSH/PUSHNB),
        or None if empty (HOST.md POP command)."""
        if not self.c2h:
            return None
        return self.c2h.pop(0)

    # ---------------------------------------------------------------
    # Host CSR interface (HOST.md section 2)
    # ---------------------------------------------------------------

    def irq_line(self) -> bool:
        return bool(
            (self.host_flags & self.irq_mask & 0xFF)
            or (((self.irq_mask >> 8) & 1) and self.c2h)
            or (((self.irq_mask >> 9) & 1) and any(t.halted for t in self.threads))
        )

    def _thread_reset(self, tid: int) -> None:
        old = self.threads[tid]
        new_th = ThreadState(tid)
        new_th.pc = 0 if tid == 0 else self.pc_init_1
        # ARCH.md sec 5: a thread reset clears per-thread pending state
        # (armed samples, watcher, timed-output FIFO) but CRC is unaffected.
        new_th.crc_l, new_th.crc_width = old.crc_l, old.crc_width
        new_th.crc_poly, new_th.crc_refin = old.crc_poly, old.crc_refin
        self.threads[tid] = new_th
        self.illegal = False  # sticky until treset of ANY thread (ARCH.md sec 3)

    def read_csr(self, idx: int) -> int:
        if idx == 0x00:
            return 0x504D4554
        if idx == 0x01:
            return 0x00000001
        if idx == 0x02:
            return (1 if self.threads[0].run else 0) | ((1 if self.threads[1].run else 0) << 1)
        if idx == 0x03:
            v = (
                (1 if self.threads[0].halted else 0)
                | ((1 if self.threads[1].halted else 0) << 1)
                | ((1 if self.threads[0].run else 0) << 2)
                | ((1 if self.threads[1].run else 0) << 3)
                | ((min(len(self.h2c), 4) & 0x7) << 4)
                | ((min(len(self.c2h), 4) & 0x7) << 8)
                | ((1 if self._h2c_ovf else 0) << 11)
                | ((1 if self.illegal else 0) << 12)
                | ((1 if self.threads[0].late else 0) << 13)
                | ((1 if self.threads[1].late else 0) << 14)
                | ((1 if self.irq_line() else 0) << 15)
                | ((self.host_flags & 0xFF) << 16)
                | ((self.signals & 0xFF) << 24)
            )
            self._h2c_ovf = False  # cleared by reading STATUS
            return v & 0xFFFFFFFF
        if idx == 0x04:
            return self.threads[0].pc & 0x3FF
        if idx == 0x05:
            return self.threads[1].pc & 0x3FF
        if idx == 0x06:
            return (self.threads[0].haltcode & 0xFF) | ((self.threads[1].haltcode & 0xFF) << 8)
        if idx == 0x07:
            return self.time & 0xFFFFFFFF
        if idx == 0x08:
            return self.pins_q & 0xFFFFFF
        if idx == 0x09:
            return self.pout & 0xFFFF
        if idx == 0x0A:
            return (self.dir & 0xFF) | ((self.od & 0xFF) << 8)
        if idx == 0x0B:
            return self.host_flags & 0xFF
        if idx == 0x0C:
            return self.irq_mask & 0x3FF
        if idx == 0x0D:
            return self.signals & 0xFF
        if idx == 0x0E:
            return self.scratch & 0xFFFFFFFF
        if idx == 0x0F:
            return HOST_FIFO_DEPTH - len(self.h2c)
        if 0x10 <= idx <= 0x17:
            r = idx - 0x10
            return self.threads[0].regs[r] if r else 0
        if 0x18 <= idx <= 0x1F:
            r = idx - 0x18
            return self.threads[1].regs[r] if r else 0
        return 0

    def write_csr(self, idx: int, value: int) -> None:
        value &= 0xFFFFFFFF
        if idx == 0x02:
            for tid in (0, 1):
                run_bit = (value >> tid) & 1
                self.threads[tid].run = bool(run_bit)
                if run_bit:
                    self.threads[tid].halted = False   # "writing 1 also pulses resume"
                if (value >> (4 + tid)) & 1:
                    self.threads[tid].step_arm = True  # step pulse
                if (value >> (8 + tid)) & 1:
                    self._thread_reset(tid)            # rst pulse (also clears run, done in _thread_reset via fresh ThreadState)
            if (value >> 16) & 1:
                # time_rst pulse: only time_q restarts (tempo_tio.v:103). The thread slot
                # toggles every cycle whatever TIME (tempo_core.v:109-112), so the next cycle
                # keeps the alternation; and the registration stamps, TIMEs of earlier
                # cycles, are cleared (finding 15)
                self.slot_phase = (self.slot_phase + self.time) & 1
                self.time = 0
                for s in self.ser:
                    s.tx_hold_time = s.rx_arm_time = s.rx_pop_time = -1
                for th in self.threads:
                    th.toq = [(t, v, m, -1) for t, v, m, _ in th.toq]
            if (value >> 17) & 1:
                self.illegal = False                   # clr_illegal pulse
        elif idx == 0x04:
            if not self.threads[0].run:
                self.threads[0].pc = value & 0x3FF
        elif idx == 0x05:
            self.threads[1].pc = value & 0x3FF
            self.pc_init_1 = value & 0x3FF
        elif idx == 0x0B:
            self.host_flags &= ~(value & 0xFF)         # W1C
        elif idx == 0x0C:
            self.irq_mask = value & 0x3FF
        elif idx == 0x0E:
            self.scratch = value

    def _register_ser_handlers(self) -> None:
        t = self._exec_table

        def h_scfg(m, tid, d, first):
            th = m.threads[tid]
            m.ser[d.operands["u"]].pend_cfg = th.read(d.operands["rs"]) & 0xFFFFFFFF
            return _StepOutcome(True)
        t["SCFG"] = h_scfg

        def h_sper(m, tid, d, first):
            th = m.threads[tid]
            m.ser[d.operands["u"]].pend_period = th.read(d.operands["rs"]) & 0xFFFFFFFF
            return _StepOutcome(True)
        t["SPER"] = h_sper

        def h_sstart(m, tid, d, first):
            th = m.threads[tid]
            m.ser[d.operands["u"]].pend_start = th.read(d.operands["rs"]) & 0xFFFFFFFF
            return _StepOutcome(True)
        t["SSTART"] = h_sstart

        def h_sout(m, tid, d, first):
            th = m.threads[tid]
            s = m.ser[d.operands["u"]]
            if s.tx_hold_valid:
                return _StepOutcome(False)
            nbits = d.operands["nbits"]
            # the full word, as the RTL's hold register: in clocked modes a
            # drive event that lands after the last bit was driven but before
            # it was sampled re-indexes the word past its length (wrapped),
            # and the bit it shows must be the same in both models
            s.tx_hold = th.read(d.operands["rs"]) & 0xFFFFFFFF
            s.tx_hold_nbits = nbits
            s.tx_hold_valid = True
            s.tx_hold_time = m.time
            return _StepOutcome(True)
        t["SOUT"] = h_sout

        def h_sin(m, tid, d, first):
            th = m.threads[tid]
            s = m.ser[d.operands["u"]]
            if first and not s.rx_armed:
                s.rx_armed = True
                s.rx_arm_time = m.time
                s.rx_nbits = d.operands["nbits"]
                s.rx_shift = 0
                s.rx_count = 0
            if s.rx_valid:
                th.write(d.operands["rd"], s.rx_data)
                s.rx_valid = False
                s.rx_pop_time = m.time      # finding 15 (rx_pop_0, tempo_ser_block.v:93)
                return _StepOutcome(True)
            return _StepOutcome(False)
        t["SIN"] = h_sin

        def h_sstat(m, tid, d, first):
            th = m.threads[tid]
            s = m.ser[d.operands["u"]]
            # every mode: tx_active and tx_nbits_q - tx_pos_q + 1 (tempo_ser.v:499, 508; finding 20)
            left = (s.tx_nbits_idx - s.tx_pos + 1) if s.tx_active else 0
            status = (
                (1 if s.rx_valid else 0)
                | ((1 if s.rx_overrun else 0) << 1)
                | ((1 if s.tx_active else 0) << 2)
                | ((1 if s.tx_hold_valid else 0) << 3)
                | ((1 if s.running else 0) << 4)
                | ((1 if s.tx_underrun else 0) << 5)
                | ((1 if s.manch_viol else 0) << 6)
                | ((left & 0xFF) << 8)
                | (((max(0, s.rx_nbits - s.rx_count) if s.rx_armed else 0) & 0xFF) << 16)
            )
            th.write(d.operands["rd"], status)
            return _StepOutcome(True)
        t["SSTAT"] = h_sstat

        def h_sstop(m, tid, d, first):
            m.ser[d.operands["u"]].pend_stop = True
            return _StepOutcome(True)
        t["SSTOP"] = h_sstop

    def _ser_rx_push_bit(self, s: SerState, bit: int) -> None:
        # The word is assembled in place, as tempo_ser.v:249-251 does it
        # (NOTES-ser.md S6, an indexed mux): the k-th bit of a word replaces
        # bit msb_first ? nbits-1-k : k, with the msb_first in force at this
        # commit; the register is cleared only by the arming SIN (h_sin,
        # tempo_ser.v:463), not when a word completes, and the completed word
        # is the whole register (finding 16). The result register is free only
        # if no SIN popped it this cycle (tempo_ser.v:468, finding 15).
        if not s.rx_armed:
            return
        widx = ((s.rx_nbits - 1 - s.rx_count) if s.msb_first else s.rx_count) & 31
        s.rx_shift = ((s.rx_shift & ~(1 << widx)) | ((bit & 1) << widx)) & 0xFFFFFFFF
        s.rx_count += 1
        if s.rx_count >= s.rx_nbits:
            if not s.rx_valid and s.rx_pop_time != self.time:
                s.rx_data = s.rx_shift
                s.rx_valid = True
            else:
                s.rx_overrun = True
            s.rx_count = 0

    @staticmethod
    def _ser_latch_targets(s: SerState, cell_start: int) -> None:
        s.cur_bit_start = cell_start
        s.t_half = (cell_start + (s.period >> 9)) & 0xFFFFFFFF
        s.t_q1 = (cell_start + (s.period >> 10)) & 0xFFFFFFFF
        s.t_q3 = (cell_start + ((3 * s.period) >> 10)) & 0xFFFFFFFF

    def _ser_hold_visible(self, s: SerState) -> bool:
        return s.tx_hold_valid and s.tx_hold_time < self.time

    def _rx_active(self, s: SerState) -> bool:
        # the RTL's rx_fire is rx_armed_q && commit event: rx_en does not gate
        # plain sampling (it gates the Manchester receive path and the clock
        # of a master with tx_en clear, a receive-only master)
        return s.rx_armed and s.rx_arm_time < self.time

    def _ser_boundary_tx(self, s: SerState) -> None:
        """A timeline boundary's transmit step (tempo_ser.v:221-231, 284-310,
        410-440), on the word register of every mode (finding 20) and whether
        or not tx_en is set: the word lifecycle and the line level do not read
        tx_en, which gates the pin override (_ser_override,
        tempo_ser.v:533-534; finding 19) and, in master mode, selects what runs
        the generated clock (tempo_ser.v:238, _ser_tick_clocked; finding 21).
        A word loads at a boundary with the shifter idle and its first bit
        goes out through load_idx; each later boundary sends position tx_pos
        through cont_idx, with the msb_first in force then, so a flip mid-word
        sends the rest of the word from the other end (finding 16). & 31:
        both indices are 5 bits."""
        hold_vis = self._ser_hold_visible(s)
        load = not s.tx_active and hold_vis
        if load:
            bit = (s.tx_hold >> (((s.tx_hold_nbits - 1) if s.msb_first else 0) & 31)) & 1
            will = True
        else:
            bit = (s.tx_data >> (((s.tx_nbits_idx - s.tx_pos) if s.msb_first else s.tx_pos) & 31)) & 1
            will = s.tx_active and not s.tx_done
        if not s.tx_active and not hold_vis and s.tx_started:
            s.tx_underrun = True
        if load:
            s.tx_data = s.tx_hold
            s.tx_nbits_idx = s.tx_hold_nbits - 1
            s.tx_hold_valid = False
            s.tx_started = True
            s.tx_done = False
            s.tx_samp = 0
            s.tx_active = s.tx_nbits_idx > 0        # a 1-bit word is sent by the load alone
            s.tx_pos = 1 if s.tx_active else 0
        elif s.tx_active and not s.tx_done and s.tx_pos <= s.tx_nbits_idx:
            if s.tx_pos == s.tx_nbits_idx:
                s.tx_active = False                 # its last bit goes out now
            else:
                s.tx_pos += 1
        s.tx_cur_bit = bit
        s.tx_last_active = will
        if s.linecode == 1:                         # NRZI holds the line when no bit goes out
            if will and bit == 0:
                s.tx_line_level = 1 - s.tx_line_level
        elif not will:
            s.tx_line_level = s.idle
        else:
            s.tx_line_level = (1 - bit) if s.linecode == 2 else bit

    def _ser_mid_tx(self, s: SerState) -> None:
        # Manchester second half-bit; idle when no bit is in flight (RTL half_ev)
        if not s.tx_last_active:
            s.tx_line_level = s.idle
        elif s.linecode == 2:
            s.tx_line_level = s.tx_cur_bit
        elif s.linecode == 3:
            s.tx_line_level = 1 - s.tx_cur_bit

    def _ser_boundary_rx_simple(self, s: SerState) -> None:
        # NRZ and NRZI alike commit the sampled level (ISA.md 4.7: NRZI is a
        # transmit-side line code; decode in software).
        level = (self._pins_tick >> s.in_pin) & 1
        s.rx_prev_level = level
        self._ser_rx_push_bit(s, level)

    def _ser_rx_manchester_finish(self, s: SerState) -> None:
        if s.rx_sample1 == s.rx_sample2:
            s.manch_viol = True
        self._ser_rx_push_bit(s, s.rx_sample2 if s.linecode == 2 else 1 - s.rx_sample2)

    def _ser_tick_timeline(self, s: SerState) -> None:
        if not s.running:
            return
        manchester = s.linecode in (2, 3)

        # Sub-events fire on exact equality with the targets latched for the
        # current cell (the RTL's t_q1/t_half/t_q3): a receiver armed after a
        # sub-event's time has passed must not get that sample late, and a
        # period change mid-cell does not move this cell's events.
        rx_on = self._rx_active(s)
        manchester_rx = manchester and s.rx_en      # RTL manchester_rx_active
        if manchester_rx and rx_on and self.time == s.t_q1:
            s.rx_sample1 = (self._pins_tick >> s.in_pin) & 1
        if manchester and self.time == s.t_half:        # not gated by tx_en (finding 19)
            self._ser_mid_tx(s)
        if manchester_rx and rx_on and self.time == s.t_q3:
            s.rx_sample2 = (self._pins_tick >> s.in_pin) & 1
            self._ser_rx_manchester_finish(s)

        if isa.sign_extend(self.time - s.t_next, 32) >= 0:
            self._ser_latch_targets(s, s.t_next)
            self._ser_boundary_tx(s)
            if rx_on and not manchester_rx:
                self._ser_boundary_rx_simple(s)
            combined = (s.t_next << 8) | s.frac
            combined += s.period
            s.t_next = (combined >> 8) & 0xFFFFFFFF
            s.frac = combined & 0xFF

    def _ser_master_events(self, s: SerState) -> Tuple[bool, bool]:
        """Advance the timeline accumulators of a master-mode unit and return
        (boundary, half) events; the accumulators run from SSTART on whether
        or not the generated clock is active (tempo_ser.v)."""
        half_ev = self.time == s.t_half
        bnd_ev = False
        if isa.sign_extend(self.time - s.t_next, 32) >= 0:
            bnd_ev = True
            self._ser_latch_targets(s, s.t_next)
            combined = (s.t_next << 8) | s.frac
            combined += s.period
            s.t_next = (combined >> 8) & 0xFFFFFFFF
            s.frac = combined & 0xFF
        return bnd_ev, half_ev

    def _ser_tick_clocked(self, s: SerState, master: bool) -> None:
        """One cycle of an SPI-like unit (master: generated clock from the
        timeline events; slave: edges of pins_q[clk_pin]), mirroring the
        tempo_ser.v word lifecycle exactly (NOTES-ser.md S1, S8): NRZI /
        Manchester do not apply, a word is loaded the moment the shifter is
        idle (cpha=0 also drives its first bit right away) or at the drive
        event after its last sample, and it stays active until that sample.
        The word register is the timeline path's too (finding 20)."""
        if master:
            lead, trail = self._ser_master_events(s)
        else:
            # clk_prev is the previous cycle's level (_tick_serializers)
            level = (self._pins_tick >> s.clk_pin) & 1
            cpol = 1 if s.cpol else 0
            lead = s.clk_prev == cpol and level != cpol
            trail = s.clk_prev != cpol and level == cpol
        drive_ev = lead if s.cpha else trail
        samp_ev = trail if s.cpha else lead

        hold_vis = self._ser_hold_visible(s)
        load_idle = (not s.tx_active) and hold_vis
        load_chain = s.tx_active and s.tx_done and drive_ev and hold_vis
        go_idle = s.tx_active and s.tx_done and drive_ev and not hold_vis
        load_fire = load_idle or load_chain
        load_bypass = load_fire and not (load_idle and s.cpha)
        adv_fire = drive_ev and s.tx_active and not s.tx_done and not load_fire and s.tx_pos <= s.tx_nbits_idx

        cont_idx = (s.tx_nbits_idx - s.tx_pos) if s.msb_first else s.tx_pos
        load_idx = (s.tx_hold_nbits - 1) if s.msb_first else 0
        cont_bit = (s.tx_data >> (cont_idx & 31)) & 1
        load_bit = (s.tx_hold >> (load_idx & 31)) & 1
        active_bit = load_bit if load_bypass else cont_bit
        tx_will_output = load_bypass or (s.tx_active and not s.tx_done and not go_idle)
        rx_on = self._rx_active(s)
        if s.tx_en:
            clk_active = (s.tx_active and not go_idle) or load_fire
        else:
            clk_active = s.rx_en and rx_on      # the registered arm, rx_armed_q (tempo_ser.v:238; finding 21)
        pin_in = (self._pins_tick >> s.in_pin) & 1

        # ---- register updates (all computed from the pre-cycle state above)
        if s.tx_active and not s.tx_done and samp_ev:
            if s.tx_samp == s.tx_nbits_idx:
                s.tx_done = True
            else:
                s.tx_samp += 1
        if go_idle:
            s.tx_active = False
            s.tx_done = False
            s.tx_samp = 0
        if load_fire:
            s.tx_data = s.tx_hold
            s.tx_nbits_idx = s.tx_hold_nbits - 1
            s.tx_hold_valid = False
            s.tx_started = True
            s.tx_done = False
            s.tx_samp = 0
            s.tx_active = True
            s.tx_pos = 1 if load_bypass else 0
        elif adv_fire:
            s.tx_pos = (s.tx_pos + 1) & 31   # 5 bits (tempo_ser.v:78, 436): wraps after bit 32 (finding 18)
        if (not master) and go_idle:
            s.tx_underrun = True             # slave mode only; a master never underruns
        if drive_ev:                         # tx_event of a clocked-like unit (tempo_ser.v:195, 284-287)
            s.tx_cur_bit = active_bit
            s.tx_last_active = tx_will_output
        if drive_ev or load_fire or go_idle:   # not gated by tx_en (tempo_ser.v:294; finding 19)
            s.tx_line_level = active_bit if tx_will_output else s.idle
        if master:
            cell_was_active = s.clk_cell_active
            if lead:
                s.clk_cell_active = clk_active
            if lead and clk_active:
                s.clk_level = 0 if s.cpol else 1
            elif trail and cell_was_active:
                s.clk_level = 1 if s.cpol else 0
        if rx_on and samp_ev:
            self._ser_rx_push_bit(s, pin_in)

    def _ser_apply_pending(self, s: SerState) -> None:
        if s.pend_cfg is not None:
            v = s.pend_cfg
            s.pend_cfg = None
            s.out_pin = v & 0x1F
            s.in_pin = (v >> 5) & 0x1F
            s.clk_pin = (v >> 10) & 0x1F
            s.tx_en = bool((v >> 15) & 1)
            s.rx_en = bool((v >> 16) & 1)
            s.clk_src = bool((v >> 17) & 1)
            s.clk_gen = bool((v >> 18) & 1)
            s.cpol = bool((v >> 19) & 1)
            s.cpha = bool((v >> 20) & 1)
            s.msb_first = bool((v >> 21) & 1)
            s.linecode = (v >> 22) & 0x3
            s.diff = bool((v >> 24) & 1)
            s.idle = (v >> 25) & 1
        if s.pend_period is not None:
            s.period = s.pend_period
            s.pend_period = None
        if s.pend_start is not None:
            # ISA.md 4.7 / NOTES-ser.md S12: anchor the timeline, start, and
            # re-idle the line and clock levels (SPER must precede SSTART).
            s.t0 = s.pend_start
            s.pend_start = None
            s.t_next = s.t0
            self._ser_latch_targets(s, s.t0)
            s.frac = 0
            s.running = True
            s.tx_line_level = s.idle
            s.clk_level = 1 if s.cpol else 0
            s.tx_last_active = False        # half-bits idle until a tx_event (tempo_ser.v:281; finding 20)
            s.clk_cell_active = False
        elif s.pend_stop:
            # ISA.md 4.7 "stop, flush buffers, release its pins to POUT", as
            # the RTL does it (NOTES-ser.md S4/S12): the enable bits are
            # dropped so the pins go back to POUT, and every buffer and
            # sticky flag is cleared, including a received word that was
            # never popped (a later SIN must wait for a fresh word).
            s.running = False
            s.tx_en = False
            s.rx_en = False
            s.clk_gen = False
            s.tx_hold_valid = False
            s.tx_started = False
            s.tx_underrun = False
            s.tx_line_level = s.idle
            s.clk_level = 1 if s.cpol else 0
            s.tx_last_active = False        # tempo_ser.v:269 (finding 20)
            s.rx_armed = False
            s.rx_valid = False
            s.rx_overrun = False
            s.manch_viol = False
            s.tx_active = False
            s.tx_done = False
            s.tx_samp = 0
            s.clk_cell_active = False
        s.pend_stop = False

    def _tick_serializers(self) -> None:
        for s in self.ser:
            if s.running:
                if not s.clk_src and not s.clk_gen:
                    self._ser_tick_timeline(s)
                else:
                    self._ser_tick_clocked(s, master=not s.clk_src)
            # clkpin_prev_q <= pins[clk_pin] every cycle, in every mode, running
            # or not, with the clk_pin in force before this cycle's SCFG
            # (tempo_ser.v:264; finding 22)
            s.clk_prev = (self._pins_tick >> s.clk_pin) & 1
            self._ser_apply_pending(s)

    # ---------------------------------------------------------------
    # Core cycle model
    # ---------------------------------------------------------------

    def _issue(self, tid: int) -> None:
        th = self.threads[tid]
        if th.mem_pending:
            th.data_pending = True
            th.mem_pending = False
            return
        if (th.run or th.step_arm) and not th.halted and not th.ir_valid:
            th.fetch_pending = True

    def _execute(self, tid: int) -> None:
        th = self.threads[tid]

        if th.data_pending:
            th.data_pending = False
            if th.pend_is_load:
                word = self.read_word(th.pend_addr)
                if th.pend_is_byte:
                    lane = th.pend_addr & 3
                    val = (word >> (8 * lane)) & 0xFF
                else:
                    val = word
                th.write(th.pend_rd, val)
            else:
                if th.pend_is_byte:
                    a = th.pend_addr & 0xFFF
                    self.mem[a] = th.pend_wdata & 0xFF
                else:
                    self.write_word(th.pend_addr, th.pend_wdata)
            return  # "no instruction executes" this cycle (ARCH.md sec 3)

        if th.fetch_pending:
            instr = self.read_word(th.pc * 4)
            th.fetch_pending = False
            is_first = True
        elif th.ir_valid:
            instr = th.ir
            is_first = False
        else:
            return  # idle

        dec = isa.decode(instr)
        # A unit op without a destination of its own (UNIT_OPS_WITHOUT_RD, or an undefined
        # sub-opcode of a group opcode) writes its unit's read data to the rd field in the slot
        # it completes, as every unit op does on the RTL (tempo_core.v:381-383, 397): 0, or the
        # thread's CRC value as it stands before the op (finding 26). The operands are read by
        # the handler before this write.
        no_rd = dec.opcode in isa.GROUP_OPCODES if dec.illegal else dec.mnemonic in UNIT_OPS_WITHOUT_RD
        u_rd = (th.crc_value() if dec.opcode == isa.CRC_OP else 0) if no_rd else 0
        if dec.illegal:
            # An undefined opcode executes as NOP and sets the sticky
            # `illegal` (ARCH.md sec 3 rule 6). An undefined sub-opcode of a
            # group opcode (SER 0x1D.7, CRC 0x1E.5-7, SYS 0x1F.7) is accepted
            # by its unit, completes in one slot and is not flagged (the core
            # only checks the opcode field) and has no effect but the rd
            # write below: 0 from SER and SYS, the thread's CRC value from
            # CRC (ISA.md 3). f is not part of it: every defined mnemonic
            # that is not one of an f pair decodes with either f (isa.py,
            # findings 25 and 26).
            if dec.opcode not in isa.GROUP_OPCODES:
                self.illegal = True
            outcome = _StepOutcome(True)
        else:
            handler = self._exec_table.get(dec.mnemonic)
            if handler is None:
                # Not yet wired up by a later layer -- treat as a 1-cycle no-op
                # rather than crash, so partially-built layers stay testable.
                outcome = _StepOutcome(True)
            else:
                outcome = handler(self, tid, dec, is_first)
        if no_rd and outcome.done:
            th.write(dec.rd, u_rd)

        if self._trace_enabled and outcome.done:
            self._emit_trace(tid, th.pc, dec)

        if outcome.done:
            th.ir_valid = False
            th.pc = (th.pc + 1) & 0x3FF if outcome.pc is None else outcome.pc
            th.retired += 1
            if th.step_arm:
                th.step_arm = False
        else:
            th.ir = instr
            th.ir_valid = True

    def _emit_trace(self, tid: int, pc: int, dec: isa.Decoded) -> None:
        from . import disasm
        text = disasm.disassemble_word(dec.word, pc)
        th = self.threads[tid]
        suffix = ""
        if "rd" in dec.operands:
            r = dec.operands["rd"]
            if r != 0:
                suffix = f" -> r{r}={th.regs[r]}"
        self.trace_lines.append(f"c={self.time} t{tid} pc=0x{pc:03X} {text}{suffix}")

    def step_cycle(self) -> None:
        """Advance the machine by exactly one clock cycle."""
        # The pads show the output registers as they stood at the start of
        # the cycle: an immediate pin write executed this cycle (SETP/OUTP/
        # PINCFG), a timed output firing this cycle and a serializer bit
        # boundary this cycle all reach the pads next cycle (RTL pout_r /
        # out_lvl_q), and PINS two cycles after that.
        pad_q = self._raw_pad_vector()
        # PINS is a registered vector: the peripherals (serializers, watcher,
        # INT capture) sample it as it stood at the start of the cycle, so a
        # POUT write executed this cycle is not visible to them (bits [15:8]
        # mirror POUT) before the next cycle.
        self._pins_tick = self.pins_q
        issuer = (self.time + self.slot_phase) & 1
        self._issue(issuer)
        self._execute(1 - issuer)
        self._tick_peripherals(pad_q)
        self.time += 1

    def _fire_timed(self, th: "ThreadState") -> None:
        if not th.toq:
            return
        t, val, mask, enq = th.toq[0]
        if enq < self.time and isa.sign_extend(self.time - t, 32) >= 0:
            th.toq.pop(0)
            self._apply_pout(mask, val)

    def _tick_watcher(self, th: "ThreadState") -> None:
        # End-of-cycle register update in the priority order of tempo_tio.v
        # (see ThreadState): the condition is evaluated on the registered
        # config and on this cycle's and the previous cycle's PINS vectors.
        level = (self._pins_tick >> th.w_pin) & 1
        prev = (self._pins_prev >> th.w_pin) & 1
        cond = th.w_cond
        if cond == 0:
            holds = level == 0
        elif cond == 1:
            holds = level == 1
        elif cond == 2:
            holds = prev == 0 and level == 1
        else:
            holds = prev == 1 and level == 0
        event = th.w_en and holds
        was_pending = th.w_pending
        if th.w_cfg is not None:
            th.w_pending = False
            th.w_overrun = False
        else:
            if th.w_consume:
                th.w_pending = False
            elif event and not was_pending:
                th.w_pending = True
                th.w_evt_time = self.time
            if event and was_pending and cond >= 2:
                th.w_overrun = True
        if th.w_cfg is not None:
            th.w_en, th.w_pin, th.w_cond = th.w_cfg
            th.w_cfg = None
        elif th.w_disable:
            th.w_en = False
        th.w_consume = False
        th.w_disable = False

    def _tick_int(self, th: "ThreadState") -> None:
        if th.int_just_armed:
            th.int_just_armed = False
            return  # capture never happens on the arming cycle itself
        if th.int_armed and not th.int_ready:
            if isa.sign_extend(self.time - th.int_t, 32) >= 0:
                th.int_val = self._pins_tick
                th.int_ready = True
                th.int_armed = False

    def _tick_peripherals(self, pad_q: int) -> None:
        # `pad_q` is this cycle's pad vector, latched by step_cycle before
        # the execute phase (output register stage, see there). External
        # inputs are not registered on the way in.
        # Timed-output FIFOs fire in thread order (thread 1 wins on any
        # overlapping mask bits, since it applies after thread 0 -- ISA.md 4.5).
        for th in self.threads:
            self._fire_timed(th)
        self._tick_serializers()
        self._log_output_changes(pad_q)
        for th in self.threads:
            self._tick_watcher(th)
            self._tick_int(th)
        # Advance the pad synchronizer pipeline for next cycle's pins_q.
        self._pins_prev = self._pins_tick
        self._sync1 = self._sync0
        self._sync0 = pad_q

    def run(self, cycles: int) -> None:
        for _ in range(cycles):
            self.step_cycle()

    def _all_started_halted(self) -> bool:
        # A thread that was never started (run bit never set) shouldn't
        # block "until halted" forever -- only threads actually running
        # need to reach HALT. Tests that deliberately run a companion
        # thread forever alongside the one under test should use run(N)
        # with an explicit cycle budget instead (see e.g. the cost-model
        # tests), exactly as this simulator's own test suite does.
        return all(th.halted or not th.run for th in self.threads)

    def align_start(self, time0: int) -> None:
        """Make thread 0's first issue slot fall on TIME == time0, as measured
        on the RTL (co-simulation start-phase calibration): call right after
        the CTRL write that sets run/time_rst. TIME and the thread slot
        parity are set together so that every TIME-relative behaviour
        (RDTIME, WAITT, timed outputs, serializer timelines, watcher stamps)
        lines up with the RTL from the first instruction on.

        The pad synchronizers and the edge-detect register are cleared only
        by the chip reset (tempo_tio.v:109-139) and clock through the host's
        boot (program load, CTRL write), so at the first instruction they
        hold the settled pads: both stages, PINS and pins_prev are loaded
        here from the pad vector as it stands, so set the pad inputs first
        (VERIFICATION.md section 8, finding 17). A Machine never aligned (the
        standalone ISS) starts them at 0, as straight out of reset."""
        self.time = time0 & 0xFFFFFFFF
        self.slot_phase = time0 & 1
        v = self._raw_pad_vector() & 0xFF00FF      # [15:8] of PINS is POUT; bit 9 (IRQ) never enters it
        self._sync0 = v
        self._sync1 = v
        self._pins_tick = self.pins_q
        self._pins_prev = self.pins_q

    def run_until_halted(self, max_cycles: int) -> bool:
        for _ in range(max_cycles):
            if self._all_started_halted():
                return True
            self.step_cycle()
        return self._all_started_halted()


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.tempo.iss", description="TEMPO instruction-set simulator")
    ap.add_argument("input", help="binary image (.bin)")
    ap.add_argument("--cycles", type=int, default=1_000_000, help="max cycles to simulate (default 1000000)")
    ap.add_argument("--trace", action="store_true", help="print a per-instruction trace")
    ap.add_argument("--pin-log", action="store_true", help="print the pad output-change log")
    args = ap.parse_args(argv)

    m = Machine()
    m.load_bin(args.input)
    m.threads[0].run = True
    m._trace_enabled = args.trace

    m.run_until_halted(args.cycles)

    if args.trace:
        for line in m.trace_lines:
            print(line)
    if args.pin_log:
        for t, pin, val in m.pin_log:
            print(f"t={t} pin={pin} val={val}")

    return m.haltcode(0)


if __name__ == "__main__":
    sys.exit(main())
