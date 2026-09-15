"""Shared cocotb helpers for test/unit/core (cocotb 2.0.1)."""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

import enc

CLK_PERIOD_NS = 10
AW = 10
WORD_MASK = 0xFFFFFFFF


def to_signed32(v):
    v &= WORD_MASK
    return v - 0x1_0000_0000 if v & 0x8000_0000 else v


async def start_clock(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_PERIOD_NS, unit="ns").start())


async def begin_reset(dut):
    """Assert rst and drive every control input to an idle level. Program
    memory should be loaded (via load_program) after this and before
    end_reset, per the task brief ("cocotb writes the memory array
    hierarchically before releasing reset")."""
    dut.rst.value = 1
    dut.run.value = 0
    dut.step.value = 0
    dut.treset.value = 0
    dut.resume.value = 0
    dut.pc_init_1.value = 0
    dut.illegal_clr.value = 0
    dut.pc_we.value = 0
    dut.pc_wdata.value = 0
    dut.dbg_tid.value = 0
    dut.dbg_ridx.value = 0
    dut.h_req.value = 0
    dut.h_we.value = 0
    dut.h_be.value = 0
    dut.h_addr.value = 0
    dut.h_wdata.value = 0
    await RisingEdge(dut.clk)


async def end_reset(dut, extra_cycles=3):
    for _ in range(extra_cycles):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


def load_program(dut, words, base=0):
    """Poke `words` into u_mem.mem[base:base+len(words)] hierarchically."""
    for i, w in enumerate(words):
        dut.u_mem.mem[base + i].value = int(w) & WORD_MASK


def read_mem(dut, addr):
    return int(dut.u_mem.mem[addr].value) & WORD_MASK


async def setup(dut, program=None, base=0, program1=None, base1=None, pc_init_1=0x100):
    """Start the clock, enter reset, load program(s), leave reset. `base1`
    defaults to `pc_init_1` (thread 1's reset PC) since that's where
    thread 1 will actually fetch from."""
    if base1 is None:
        base1 = pc_init_1
    await start_clock(dut)
    await begin_reset(dut)
    dut.pc_init_1.value = pc_init_1
    if program is not None:
        load_program(dut, program, base)
    if program1 is not None:
        load_program(dut, program1, base1)
    await end_reset(dut)


async def settle(dut, ns=1):
    await Timer(ns, unit="ns")


async def read_reg(dut, tid, ridx):
    dut.dbg_tid.value = tid
    dut.dbg_ridx.value = ridx
    await settle(dut)
    return int(dut.dbg_rdata.value) & WORD_MASK


async def run_to_halt(dut, tid, run_value=None, max_cycles=20000):
    """Set `run` (defaults to just bit `tid`) and wait for halted[tid]."""
    if run_value is None:
        run_value = (1 << tid)
    dut.run.value = run_value
    n = 0
    while True:
        await RisingEdge(dut.clk)
        n += 1
        if (int(dut.halted.value) >> tid) & 1:
            return n
        assert n < max_cycles, "thread %d did not halt within %d cycles" % (tid, max_cycles)


def haltcode_of(dut, tid):
    return (int(dut.haltcode.value) >> (8 * tid)) & 0xFF


def pc_of(dut, tid, aw=AW):
    return (int(dut.pc_dbg.value) >> (aw * tid)) & ((1 << aw) - 1)


def halted_bit(dut, tid):
    return (int(dut.halted.value) >> tid) & 1


async def assert_halts_ok(dut, tid, run_value=None, max_cycles=20000):
    """Run thread `tid` to HALT and assert it signalled success (code 0)."""
    await run_to_halt(dut, tid, run_value=run_value, max_cycles=max_cycles)
    code = haltcode_of(dut, tid)
    assert code == 0, "thread %d HALTed with code %d (expected 0)" % (tid, code)


def prog(*instrs_or_lists):
    """Flatten a mix of single encoded words and lists (e.g. enc.li(...))
    into one flat list of words."""
    out = []
    for x in instrs_or_lists:
        if isinstance(x, list):
            out.extend(x)
        else:
            out.append(x)
    return out


class Asm:
    """Minimal two-pass label assembler for branch/jump-offset bookkeeping
    in tests, built directly on enc.py. `branch(encoder, target, *args)`
    resolves to a PC-relative offset (encoder's last positional arg is the
    offset, e.g. enc.beq(rs, rt, off) or enc.djnz(rd, off) or
    enc.bbs(rs, bit, off11)); `jump(encoder, target, *args)` resolves to an
    absolute word address (enc.j / enc.jal)."""

    def __init__(self):
        self.words = []
        self.labels = {}
        self.fixups = []

    def here(self):
        return len(self.words)

    def label(self, name):
        self.labels[name] = len(self.words)
        return self

    def emit(self, w_or_list):
        if isinstance(w_or_list, list):
            self.words.extend(w_or_list)
        else:
            self.words.append(w_or_list)
        return self

    def branch(self, encoder, target, *args):
        idx = len(self.words)
        self.words.append(0)
        self.fixups.append((idx, "rel", encoder, args, target))
        return self

    def jump(self, encoder, target, *args):
        idx = len(self.words)
        self.words.append(0)
        self.fixups.append((idx, "abs", encoder, args, target))
        return self

    def li_label(self, rd, target):
        """rd <- word address of `target` (a single ORI rd,r0,addr: label
        addresses always fit in 16 bits, AW=10)."""
        idx = len(self.words)
        self.words.append(0)
        self.fixups.append((idx, "li", None, (rd,), target))
        return self

    def resolve(self):
        import enc as _enc
        for idx, mode, encoder, args, target in self.fixups:
            addr = self.labels[target]
            if mode == "abs":
                self.words[idx] = encoder(*args, addr)
            elif mode == "rel":
                self.words[idx] = encoder(*args, addr - (idx + 1))
            elif mode == "li":
                (rd,) = args
                self.words[idx] = _enc.ori(rd, 0, addr & 0xFFFF)
        return self.words
