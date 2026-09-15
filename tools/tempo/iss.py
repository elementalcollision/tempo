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
"blocking instructions ... re-attempt every slot" (ISA.md 1.1).
"""

from __future__ import annotations

import argparse
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import isa

__all__ = ["Machine", "ThreadState", "main"]

MEM_WORDS = isa.MEM_WORDS
MEM_BYTES = MEM_WORDS * 4
NT = 2
TOQ_DEPTH = 2
HOST_FIFO_DEPTH = 4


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

    # timed-output FIFO (ISA.md 4.5): entries {t, val16, mask16}
    toq: List[Tuple[int, int, int]] = field(default_factory=list)

    # INT sample (ARCH.md sec 6)
    int_armed: bool = False
    int_just_armed: bool = False
    int_t: int = 0
    int_ready: bool = False
    int_val: int = 0

    # watcher (ISA.md 4.6)
    w_en: bool = False
    w_pin: int = 0
    w_cond: int = 0
    w_pending: bool = False
    w_evt_time: int = 0
    w_overrun: bool = False
    w_prev_level: int = 0
    # WAITP is WATCH+WAITE+disable in one instr; needs to remember it already
    # armed on its first attempt (u_first) so retries don't re-arm.
    waitp_armed_this_instr: bool = False

    # CRC engine (ISA.md 4.8), one per thread -- value kept LEFT-ALIGNED
    # internally (crc_l = value << (32-width)), matching tempo_crc.
    crc_l: int = 0
    crc_width: int = 32
    crc_poly: int = 0            # right-aligned, top bit implicit
    crc_refin: bool = False

    # inter-thread signal flags are process-wide (ISA.md 4.9), not per
    # thread; see Machine.signals. FIFOs/host flags likewise machine-wide.

    def read(self, r: int) -> int:
        return self.regs[r & 0x7]

    def write(self, r: int, value: int) -> None:
        r &= 0x7
        if r != 0:
            self.regs[r] = _mask32(value)


@dataclass
class _StepOutcome:
    done: bool
    pc: Optional[int] = None     # absolute new PC (word addr); None = pc+1


# ==========================================================================
# Machine
# ==========================================================================

class Machine:
    """Cycle-accurate TEMPO simulator. See the module docstring."""

    def __init__(self, mem_impl: str = "generic") -> None:
        self.mem_impl = mem_impl  # accepted for API parity; behaviourally identical
        self.mem = bytearray(MEM_BYTES)
        self.time = 0
        self.threads: List[ThreadState] = [ThreadState(0), ThreadState(1)]
        self.threads[1].pc = 0x200  # HOST.md/ISA.md: thread 1 reset PC default
        self.pc_init_1 = 0x200

        # ---- pins (ISA.md 1.4) ----
        self.pout = 0        # POUT[15:0]
        self.dir = 0         # DIR[7:0]
        self.od = 0          # OD[7:0]
        self._ext_drive = [1] * 24   # external driver per pin index (default weak pull-up = 1)
        self._sync0 = 0              # synchronizer stage 1 (24-bit raw pad vector)
        self._sync1 = 0              # synchronizer stage 2 == pins_q's [7:0]/[23:16]
        self.pin_log: List[Tuple[int, int, int]] = []   # (TIME, pin_index, value) pad OUTPUT changes
        self._prev_drive = [0] * 24  # last-logged drive value per chip-driveable pin

        # ---- misc sticky/global state ----
        self.illegal = False

        self._exec_table: Dict[str, Callable[["Machine", int, isa.Decoded, bool], _StepOutcome]] = {}
        self._register_alu_handlers()
        self._register_branch_handlers()
        self._register_mem_handlers()
        self._register_misc_handlers()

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

        def ri(fn):
            def h(m, tid, d, first):
                th = m.threads[tid]
                th.write(d.operands["rd"], fn(th.read(d.operands["rs"]), d.operands["imm"]))
                return _StepOutcome(True)
            return h

        t["ADDI"] = ri(lambda a, imm: _mask32(a + imm))
        t["ANDI"] = ri(lambda a, imm: a & imm)
        t["ORI"] = ri(lambda a, imm: a | imm)
        t["XORI"] = ri(lambda a, imm: a ^ imm)
        t["SLLI"] = ri(lambda a, imm: _mask32(a << (imm & 0x1F)))
        t["SRLI"] = ri(lambda a, imm: a >> (imm & 0x1F))
        t["SRAI"] = ri(lambda a, imm: _mask32(Machine._s32(a) >> (imm & 0x1F)))
        t["SLTI"] = ri(lambda a, imm: 1 if Machine._s32(a) < imm else 0)
        # SLTIU: sign-extend the 16-bit immediate, then compare UNSIGNED (ISA.md 3).
        t["SLTIU"] = ri(lambda a, imm: 1 if a < _mask32(imm) else 0)
        t["RORI"] = ri(lambda a, imm: _mask32((a >> (imm & 0x1F)) | (a << (32 - (imm & 0x1F)))))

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
        return (0, 0)  # extended by the serializer layer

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
        v = 0
        for i in range(8):
            v |= self._uio_pad_value(i) << i
        for i in range(10, 16):
            v |= self._pin_drive(i) << i
        for i in range(16, 24):
            v |= self._ext_drive[i] << i
        return v

    def _log_output_changes(self) -> None:
        for i in list(range(8)) + list(range(10, 16)):
            if i < 8 and not self._uio_driving(i):
                continue  # not currently driving; no output event to log
            v = self._pin_drive(i)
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

        def h_outt(m, tid, d, first):
            th = m.threads[tid]
            return m._queue_timed(th, th.read(d.operands["rt"]), th.read(d.operands["rs"]), d.operands["mask"])
        t["OUTT"] = h_outt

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

        def h_watch(m, tid, d, first):
            th = m.threads[tid]
            th.w_pin = d.operands["pin"] & 0x1F
            th.w_cond = d.operands["cond"] & 0x3
            th.w_en = bool(d.operands["enable"])
            th.w_pending = False
            th.w_overrun = False
            th.w_prev_level = m._watch_level(th)
            return _StepOutcome(True)
        t["WATCH"] = h_watch

        def h_waite(m, tid, d, first):
            th = m.threads[tid]
            rs_zero = d.operands["rs"] == 0
            timeout = (not rs_zero) and isa.sign_extend(m.time - th.read(d.operands["rs"]), 32) >= 0
            if th.w_pending:
                th.write(d.operands["rd"], th.w_evt_time)
                th.w_pending = False
                th.to_flag = 0
                return _StepOutcome(True)
            if timeout:
                th.write(d.operands["rd"], m.time)
                th.to_flag = 1
                return _StepOutcome(True)
            return _StepOutcome(False)
        t["WAITE"] = h_waite

        def h_waitp(m, tid, d, first):
            th = m.threads[tid]
            if first:
                th.w_pin = d.operands["pin"] & 0x1F
                th.w_cond = d.operands["cond"] & 0x3
                th.w_en = True
                th.w_pending = False
                th.w_overrun = False
                th.w_prev_level = m._watch_level(th)
                return _StepOutcome(False)
            rs_zero = d.operands["rs"] == 0
            timeout = (not rs_zero) and isa.sign_extend(m.time - th.read(d.operands["rs"]), 32) >= 0
            if th.w_pending:
                th.write(d.operands["rd"], th.w_evt_time)
                th.w_pending = False
                th.to_flag = 0
                th.w_en = False
                return _StepOutcome(True)
            if timeout:
                th.write(d.operands["rd"], m.time)
                th.to_flag = 1
                th.w_en = False
                return _StepOutcome(True)
            return _StepOutcome(False)
        t["WAITP"] = h_waitp

    def _queue_timed(self, th: "ThreadState", t: int, val: int, mask: int) -> _StepOutcome:
        if len(th.toq) >= TOQ_DEPTH:
            return _StepOutcome(False)
        if isa.sign_extend(self.time - t, 32) >= 0:
            th.late = True
        th.toq.append((_mask32(t), val & 0xFFFF, mask & 0xFFFF))
        return _StepOutcome(True)

    def _watch_level(self, th: "ThreadState") -> int:
        return (self.pins_q >> th.w_pin) & 1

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
        if dec.illegal:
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

        if self._trace_enabled and (outcome.done or is_first):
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
        self.trace_lines.append(f"c={self.time} t{tid} pc=0x{pc:03X} {text}")

    def step_cycle(self) -> None:
        """Advance the machine by exactly one clock cycle."""
        issuer = self.time & 1
        self._issue(issuer)
        self._execute(1 - issuer)
        self._tick_peripherals()
        self.time += 1

    def _fire_timed(self, th: "ThreadState") -> None:
        if not th.toq:
            return
        t, val, mask = th.toq[0]
        if isa.sign_extend(self.time - t, 32) >= 0:
            th.toq.pop(0)
            self._apply_pout(mask, val)

    def _tick_watcher(self, th: "ThreadState") -> None:
        if not th.w_en:
            return
        level = self._watch_level(th)
        cond = th.w_cond
        if cond == 0:
            holds = level == 0
        elif cond == 1:
            holds = level == 1
        elif cond == 2:
            holds = th.w_prev_level == 0 and level == 1
        else:
            holds = th.w_prev_level == 1 and level == 0
        if holds:
            if not th.w_pending:
                th.w_pending = True
                th.w_evt_time = self.time
            elif cond in (2, 3):
                th.w_overrun = True
        th.w_prev_level = level

    def _tick_int(self, th: "ThreadState") -> None:
        if th.int_just_armed:
            th.int_just_armed = False
            return  # capture never happens on the arming cycle itself
        if th.int_armed and not th.int_ready:
            if isa.sign_extend(self.time - th.int_t, 32) >= 0:
                th.int_val = self.pins_q
                th.int_ready = True
                th.int_armed = False

    def _tick_peripherals(self) -> None:
        # Timed-output FIFOs fire in thread order (thread 1 wins on any
        # overlapping mask bits, since it applies after thread 0 -- ISA.md 4.5).
        for th in self.threads:
            self._fire_timed(th)
        self._log_output_changes()
        for th in self.threads:
            self._tick_watcher(th)
            self._tick_int(th)
        # Advance the pad synchronizer pipeline for next cycle's pins_q.
        self._sync1 = self._sync0
        self._sync0 = self._raw_pad_vector()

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

    def run_until_halted(self, max_cycles: int) -> bool:
        for _ in range(max_cycles):
            if self._all_started_halted():
                return True
            self.step_cycle()
        return self._all_started_halted()

    # ---------------------------------------------------------------
    # Host CSR / control interface -- filled in below (layer 6)
    # ---------------------------------------------------------------
