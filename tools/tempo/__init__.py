"""TEMPO toolchain: assembler, disassembler, instruction-set simulator and
host-protocol helpers for the TEMPO CPU (see docs/spec/ISA.md, ARCH.md,
HOST.md).

Modules:
    isa            -- opcode table, encode()/decode(), register aliases.
    asm            -- two-pass assembler (``python -m tools.tempo.asm``).
    disasm         -- disassembler, round-trips through ``asm``.
    iss            -- cycle-accurate instruction-set simulator.
    host           -- HostProtocol SPI byte-sequence builder (no I/O).
    rp2040_host    -- MicroPython-compatible driver for an RP2040 host.
"""

__version__ = "0.1.0"
