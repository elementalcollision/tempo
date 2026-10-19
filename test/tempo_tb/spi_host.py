"""SpiHost: cocotb SPI master driving TEMPO's host port (ui_in[2:0]/uo_out[0]).

Implements every command in docs/spec/HOST.md section 1, built directly
from that spec (not from tools/). SPI mode 0 (CPOL=0, CPHA=0), MSB first,
CS_n low per transaction, all multi-byte values little-endian.

    ui_in[0]  SCK    (driven here)
    ui_in[1]  CS_n   (driven here)
    ui_in[2]  MOSI   (driven here)
    uo_out[0] MISO   (read here)
    uo_out[1] IRQ    (read via .irq)

HOST.md: the slave samples MOSI on the rising SCK edge and presents the
next MISO bit shortly after that same edge (2-3 core clocks later), so a
standard mode-0 master that samples MISO on the rising edge always sees a
stable bit. This driver sets MOSI before the rising edge and samples MISO
immediately before driving the rising edge.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

from cocotb.triggers import ClockCycles, NextTimeStep

__all__ = ["SpiHost", "CSR", "HCMD"]


def _bit(signal, i: int) -> int:
    """Bit i of a vector as 0/1, reading only that bit: an X or Z elsewhere in
    the vector (gate-level simulation) must not turn this bit into 0."""
    return 1 if str(signal.value)[-1 - i] == "1" else 0


def _safe_int(signal, default: int = 0) -> int:
    try:
        return int(signal.value)
    except ValueError:
        return default


# ---- host SPI commands (HOST.md section 1) --------------------------------
class HCMD:
    NOP = 0x00
    WRITE_MEM = 0x01
    READ_MEM = 0x02
    WRITE_CSR = 0x03
    READ_CSR = 0x04
    PUSH = 0x05
    POP = 0x06
    STATUS = 0x07
    ID = 0x08


# ---- CSR indices (HOST.md section 2 / src/tempo_defs.vh) ------------------
class CSR:
    ID = 0x00
    VERSION = 0x01
    CTRL = 0x02
    STATUS = 0x03
    PC0 = 0x04
    PC1 = 0x05
    HALTCODE = 0x06
    TIME = 0x07
    PINS = 0x08
    POUT = 0x09
    PINCFG = 0x0A
    FLAGS = 0x0B
    IRQ_MASK = 0x0C
    SIGNALS = 0x0D
    SCRATCH = 0x0E
    H2C_FREE = 0x0F
    T0_R0 = 0x10
    T1_R0 = 0x18


CTRL_RUN0 = 1 << 0
CTRL_RUN1 = 1 << 1
CTRL_STEP0 = 1 << 4
CTRL_STEP1 = 1 << 5
CTRL_RST0 = 1 << 8
CTRL_RST1 = 1 << 9
CTRL_TIME_RST = 1 << 16
CTRL_CLR_ILLEGAL = 1 << 17

STATUS_HALTED0 = 1 << 0
STATUS_HALTED1 = 1 << 1
STATUS_RUN0 = 1 << 2
STATUS_RUN1 = 1 << 3

ID_WORD = 0x504D4554  # "TEMP" little-endian (tempo_defs.vh TEMPO_ID_WORD)
ID_BYTES = bytes([0x54, 0x45, 0x4D, 0x50])  # T E M P


def _read_words_file(path) -> list[int]:
    """One word per line: hex (0x..) or decimal, blank lines and #/; comments ignored."""
    words = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        words.append(int(line, 0) & 0xFFFFFFFF)
    return words


def _backdoor_array(dut):
    """tempo_mem's generic RTL array (src/tempo_mem.v, IMPL="generic"), or
    None when this run simulates the gate-level netlist or the IHP SRAM
    macro (MEM=ihp), where only the real SPI path is meaningful.

    Loading a test's image over SPI is most of the simulated cycles of a
    short firmware test (the core sits halted for it, at 64 core clocks per
    byte), and it repeats in every test; writing the array directly removes
    those cycles. The firmware then starts earlier in absolute time, so the
    run is not cycle-identical to an SPI-loaded one, but the chip goes
    through the same sequence of output states
    (scripts/sim_equiv/compare.py sequence). TEMPO_SPI_LOAD (make
    SPI_LOAD=yes) turns the backdoor off too, to record that comparison."""
    if (os.environ.get("TEMPO_GL_NETLIST") or os.environ.get("TEMPO_MEM_IHP")
            or os.environ.get("TEMPO_SPI_LOAD")):
        return None
    try:
        return dut.user_project.u_top.u_mem.mem
    except AttributeError as e:
        raise RuntimeError(
            "SpiHost(backdoor=True): dut.user_project.u_top.u_mem.mem is not "
            "visible (renamed in src/, or not public in this simulator build)"
        ) from e


class SpiHost:
    """SPI master for TEMPO's host port.

    Drives the dedicated tb.v registers host_sck/host_cs_n/host_mosi
    (ui_in[2:0]); user pins ui_in[7:3] live in tb.ui_user and belong to PinBus.
    """

    def __init__(self, dut, sck_period_cycles: int = 8, backdoor: bool = False):
        """backdoor=True makes the memory preloads (load_program, preload_mem)
        write tempo_mem's RTL array directly instead of over SPI; see
        _backdoor_array. Every other command, and every write_mem, still goes
        over the wire."""
        if sck_period_cycles % 2 != 0 or sck_period_cycles < 2:
            raise ValueError("sck_period_cycles must be a positive even number")
        self.dut = dut
        self.period = sck_period_cycles
        self.half = sck_period_cycles // 2
        self._mem = _backdoor_array(dut) if backdoor else None
        # idle: SCK=0 (mode 0), CS_n=1 (deasserted), MOSI=0
        self._set_bit(0, 0)
        self._set_bit(1, 1)
        self._set_bit(2, 0)

    # ------------------------------------------------------------------
    # bit/byte-level SPI primitives
    # ------------------------------------------------------------------
    def _set_bit(self, bit: int, value: int) -> None:
        # tb.v splits ui_in: bit 0 = host_sck, 1 = host_cs_n, 2 = host_mosi are
        # dedicated registers owned by this driver (no read-modify-write).
        sig = (self.dut.host_sck, self.dut.host_cs_n, self.dut.host_mosi)[bit]
        sig.value = 1 if value else 0

    def _get_miso(self) -> int:
        return _bit(self.dut.uo_out, 0)

    @property
    def irq(self) -> int:
        """Current level of uo_out[1] (IRQ)."""
        return _bit(self.dut.uo_out, 1)

    async def _cs_assert(self) -> None:
        # Callers may arrive from a ReadOnly phase (after a model's wait_cycle);
        # move to the next timestep before writing.
        await NextTimeStep()
        self._set_bit(1, 0)
        await ClockCycles(self.dut.clk, self.half)

    async def _cs_deassert(self) -> None:
        await ClockCycles(self.dut.clk, self.half)
        self._set_bit(1, 1)
        await ClockCycles(self.dut.clk, self.half)

    async def _xfer_byte(self, tx_byte: int) -> int:
        rx = 0
        for i in range(8):
            bit = (tx_byte >> (7 - i)) & 1
            self._set_bit(2, bit)                       # MOSI valid before rising edge
            await ClockCycles(self.dut.clk, self.half)
            rx = (rx << 1) | self._get_miso()            # mode 0: sample MISO on the rising edge
            self._set_bit(0, 1)                          # rising edge: slave samples MOSI, then advances MISO
            await ClockCycles(self.dut.clk, self.half)
            self._set_bit(0, 0)                          # falling edge
        return rx & 0xFF

    async def _transact(self, tx_bytes: bytes) -> bytes:
        await self._cs_assert()
        rx = bytearray()
        for b in tx_bytes:
            rx.append(await self._xfer_byte(b))
        await self._cs_deassert()
        return bytes(rx)

    # ------------------------------------------------------------------
    # HOST.md section 1 commands
    # ------------------------------------------------------------------
    async def id(self) -> bytes:
        """Returns the 4-byte ID string (b"TEMP" once RTL matches spec)."""
        rx = await self._transact(bytes([HCMD.ID, 0, 0, 0, 0]))
        return bytes(rx[1:5])

    async def write_mem(self, byte_addr: int, words) -> None:
        words = list(words)
        tx = bytearray([HCMD.WRITE_MEM, byte_addr & 0xFF, (byte_addr >> 8) & 0xFF])
        for w in words:
            tx += struct.pack("<I", w & 0xFFFFFFFF)
        await self._transact(bytes(tx))

    async def read_mem(self, byte_addr: int, n: int) -> list[int]:
        tx = bytes([HCMD.READ_MEM, byte_addr & 0xFF, (byte_addr >> 8) & 0xFF, 0x00]) + bytes(4 * n)
        rx = await self._transact(tx)
        data = rx[4:4 + 4 * n]
        return [struct.unpack_from("<I", data, 4 * i)[0] for i in range(n)]

    async def write_csr(self, idx: int, v: int) -> None:
        tx = bytes([HCMD.WRITE_CSR, idx & 0xFF]) + struct.pack("<I", v & 0xFFFFFFFF)
        await self._transact(tx)

    async def read_csr(self, idx: int) -> int:
        tx = bytes([HCMD.READ_CSR, idx & 0xFF, 0x00]) + bytes(4)
        rx = await self._transact(tx)
        return struct.unpack_from("<I", rx, 3)[0]

    async def push(self, words) -> None:
        tx = bytearray([HCMD.PUSH])
        for w in words:
            tx += struct.pack("<I", w & 0xFFFFFFFF)
        await self._transact(bytes(tx))

    async def pop(self) -> list[int]:
        """Returns the list of words popped from the C2H FIFO (may be empty)."""
        await self._cs_assert()
        await self._xfer_byte(HCMD.POP)
        await self._xfer_byte(0x00)          # dummy byte (HOST.md section 1)
        n = await self._xfer_byte(0x00)      # C2H fill level
        words = []
        for _ in range(n):
            b = bytearray(4)
            for i in range(4):
                b[i] = await self._xfer_byte(0x00)
            words.append(struct.unpack("<I", bytes(b))[0])
        await self._cs_deassert()
        return words

    async def status(self) -> int:
        rx = await self._transact(bytes([HCMD.STATUS, 0, 0, 0, 0]))
        return struct.unpack_from("<I", rx, 1)[0]

    # ------------------------------------------------------------------
    # convenience helpers (HOST.md section 3 boot sequence)
    # ------------------------------------------------------------------
    async def load_program(self, path_or_words, base: int = 0, chunk_words: int = 64) -> int:
        """Write a program image to memory via WRITE_MEM (or the backdoor,
        see preload_mem). Accepts either a list of 32-bit words or a path to
        a one-word-per-line text file. Returns the number of words written."""
        if isinstance(path_or_words, (str, Path)):
            words = _read_words_file(path_or_words)
        else:
            words = list(path_or_words)
        await self.preload_mem(base, words, chunk_words)
        return len(words)

    async def preload_mem(self, byte_addr: int, words, chunk_words: int = 64) -> None:
        """Fill memory before the threads run: over SPI (WRITE_MEM in
        chunks), or with backdoor=True straight into the RTL array, which
        takes no simulated time. Only for setup a test does not itself check
        the host port with; a write the firmware must see while it runs
        belongs in write_mem. The backdoor writes immediately, so unlike the
        SPI path it must not be called from a ReadOnly phase (e.g. straight
        after a model's wait_cycle)."""
        words = list(words)
        if self._mem is not None:
            for i, w in enumerate(words):
                self._mem[(byte_addr >> 2) + i].value = w & 0xFFFFFFFF
            return
        addr = byte_addr
        for i in range(0, len(words), chunk_words):
            chunk = words[i:i + chunk_words]
            await self.write_mem(addr, chunk)
            addr += 4 * len(chunk)

    async def run(self, threads=(0,)) -> None:
        """WRITE_CSR CTRL = run bits (HOST.md 3.5): sets exactly the given
        threads running (also pulses `resume` for each, clearing halted)."""
        mask = 0
        for t in threads:
            mask |= 1 << (t & 1)
        await self.write_csr(CSR.CTRL, mask)

    async def stop(self, threads=(0, 1)) -> None:
        """Write CTRL with the given run bits cleared (all others 0)."""
        await self.write_csr(CSR.CTRL, 0)

    async def set_pc1(self, word_addr: int) -> None:
        """WRITE_CSR PC1 = word_addr, then pulse CTRL.rst1 (HOST.md 3.4)."""
        await self.write_csr(CSR.PC1, word_addr & 0x3FF)
        await self.write_csr(CSR.CTRL, CTRL_RST1)

    async def wait_halted(self, thread: int, timeout_cycles: int = 200_000, poll_period: int = 32) -> int:
        """Poll STATUS until `thread` is halted; returns the STATUS value.
        Raises TimeoutError after ~timeout_cycles core-clock cycles."""
        halted_bit = 1 << (thread & 1)
        iterations = max(1, timeout_cycles // poll_period)
        for _ in range(iterations):
            status = await self.status()
            if status & halted_bit:
                return status
            await ClockCycles(self.dut.clk, poll_period)
        raise TimeoutError(
            f"thread {thread} did not halt within ~{timeout_cycles} clk cycles"
        )

    async def haltcode(self, thread: int) -> int:
        v = await self.read_csr(CSR.HALTCODE)
        return (v >> (8 * (thread & 1))) & 0xFF
