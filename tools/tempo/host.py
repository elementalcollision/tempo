"""TEMPO host-protocol byte-sequence builder/parser (``docs/spec/HOST.md``
section 1: SPI commands, and section 2: CSR map).

This module does **no I/O of its own** -- it only builds the MOSI byte
sequence for a transaction and parses the corresponding MISO bytes a real
(or simulated) SPI master would have captured. It is meant to be driven by:

* the cocotb SPI driver in ``test/cocotb`` (bit-bang or use a BFM to shift
  these exact bytes), and
* ``rp2040_host.py``, a MicroPython driver that does the actual I/O.

Protocol notes
---------------
SPI mode 0, MSB first, ``CS_n`` active low, byte granular. All multi-byte
values are little-endian. For read-style commands, the MOSI bytes after
the command are largely "don't care" (0x00 is conventional) -- the
resulting MISO bytes at those positions carry the response; parse_*
functions document exactly which MISO byte offsets matter.

``POP`` is the one command whose *length* depends on the response: the
host does not know the C2H fill level ``n`` until the slave reports it
mid-transaction. This module resolves that by always clocking enough
dummy bytes for the worst case (a full 4-entry FIFO) and having
``parse_pop`` read the level byte, then take exactly that many words from
what follows and ignore the (dummy) rest -- ``build_pop``'s docstring
below spells out the exact byte layout, matching the coordinator's
clarified MOSI sequence ``06 00 00 [4 bytes per word]...``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence, Tuple

__all__ = [
    "HostProtocol",
    "CMD",
    "CSR",
    "FIFO_DEPTH",
]

# ---- SPI command bytes (HOST.md section 1 / tempo_defs.vh) ----
class CMD:
    NOP = 0x00
    WRITE_MEM = 0x01
    READ_MEM = 0x02
    WRITE_CSR = 0x03
    READ_CSR = 0x04
    PUSH = 0x05
    POP = 0x06
    STATUS = 0x07
    ID = 0x08


# ---- CSR indices (HOST.md section 2) ----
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


FIFO_DEPTH = 4
ID_BYTES = bytes([0x54, 0x45, 0x4D, 0x50])  # "TEMP" ASCII, as returned MSB-first over MISO


def _le32(value: int) -> bytes:
    return (value & 0xFFFFFFFF).to_bytes(4, "little")


def _addr16(byte_addr: int) -> bytes:
    return (byte_addr & 0xFFFF).to_bytes(2, "little")


@dataclass(frozen=True)
class HostProtocol:
    """Stateless builder/parser for TEMPO SPI transactions. All methods are
    pure functions of their arguments (no I/O, no held state)."""

    # -- NOP --------------------------------------------------------------

    def build_nop(self, n: int = 1) -> bytes:
        return bytes([CMD.NOP]) * n

    # -- WRITE_MEM ----------------------------------------------------------

    def build_write_mem(self, byte_addr: int, words: Sequence[int]) -> bytes:
        out = bytearray([CMD.WRITE_MEM])
        out += _addr16(byte_addr)
        for w in words:
            out += _le32(w)
        return bytes(out)

    # -- READ_MEM -----------------------------------------------------------

    def build_read_mem(self, byte_addr: int, n_words: int) -> bytes:
        """MOSI bytes: cmd, addr_lo, addr_hi, dummy, then n_words*4 dummy
        bytes to clock the words out."""
        out = bytearray([CMD.READ_MEM])
        out += _addr16(byte_addr)
        out += bytes(1 + 4 * n_words)  # 1 dummy byte + 4 per word
        return bytes(out)

    def parse_read_mem(self, miso: bytes, n_words: int) -> List[int]:
        """Words start right after the command+addr+dummy header (4 bytes)."""
        words = []
        for i in range(n_words):
            off = 4 + 4 * i
            words.append(int.from_bytes(miso[off:off + 4], "little"))
        return words

    # -- WRITE_CSR ----------------------------------------------------------

    def build_write_csr(self, idx: int, value: int) -> bytes:
        return bytes([CMD.WRITE_CSR, idx & 0xFF]) + _le32(value)

    # -- READ_CSR -----------------------------------------------------------

    def build_read_csr(self, idx: int) -> bytes:
        """MOSI: cmd, idx, dummy, then 4 dummy bytes to clock the value out."""
        return bytes([CMD.READ_CSR, idx & 0xFF]) + bytes(1 + 4)

    def parse_read_csr(self, miso: bytes) -> int:
        return int.from_bytes(miso[3:7], "little")

    # -- PUSH (host -> H2C) --------------------------------------------------

    def build_push(self, words: Sequence[int]) -> bytes:
        out = bytearray([CMD.PUSH])
        for w in words:
            out += _le32(w)
        return bytes(out)

    # -- POP (C2H -> host) ----------------------------------------------------

    def build_pop(self, max_words: int = FIFO_DEPTH) -> bytes:
        """MOSI bytes for POP: cmd(1) + dummy(1, per HOST.md "one dummy
        byte") + dummy(1, to clock in the level byte) + max_words*4 dummy
        bytes (worst case: a full FIFO) to clock the words out. Matches the
        clarified sequence ``06 00 00 [4 bytes per word]...``. Use
        ``parse_pop`` on the captured MISO bytes; it reads the real fill
        level and ignores whatever trailing dummy-clocked bytes weren't
        real words."""
        return bytes([CMD.POP]) + bytes(2 + 4 * max_words)

    def parse_pop(self, miso: bytes) -> Tuple[int, List[int]]:
        """Returns (level, words). MISO byte 2 (after cmd+dummy) is the
        C2H fill level; words follow starting at byte 3, LE, `level` of
        them -- any further clocked bytes (from build_pop's worst-case
        padding) are ignored."""
        level = miso[2]
        words = []
        for i in range(level):
            off = 3 + 4 * i
            words.append(int.from_bytes(miso[off:off + 4], "little"))
        return level, words

    # -- STATUS ---------------------------------------------------------------

    def build_status(self) -> bytes:
        """No index byte -- just clock out 4 bytes after the command."""
        return bytes([CMD.STATUS]) + bytes(4)

    def parse_status(self, miso: bytes) -> int:
        return int.from_bytes(miso[1:5], "little")

    # -- ID -----------------------------------------------------------------

    def build_id(self) -> bytes:
        return bytes([CMD.ID]) + bytes(4)

    def parse_id(self, miso: bytes) -> bytes:
        return bytes(miso[1:5])

    def is_valid_id(self, miso: bytes) -> bool:
        return self.parse_id(miso) == ID_BYTES
