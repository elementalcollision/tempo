"""Nrf24Regs: the oracle for fw/examples/spi_regdev.s, an nRF24L01-style SPI register device.

A pure-Python model of the command/register behaviour that firmware emulates, written from the nRF24L01 datasheet
(section 8.3 SPI commands, table 28 register map and reset values) and independent of the firmware's memory layout
decisions: it predicts only what is visible on the wire -- the bytes a master reads back for a given sequence of
frames -- and the register file after them.  `mem` is the 32 x 8-byte file the firmware keeps at 0x400 (register A
at 8*A).

Emulated: R_REGISTER, W_REGISTER (STATUS bits 6:4 write-1-to-clear), NOP, and "any other command": STATUS out, data
bytes read register (cmd & 31), nothing written.  Not emulated: payload FIFOs, FLUSH_*, ACK payloads, the radio.
Used by test/tempo_tb/tests/test_spi_target_iss.py and test/system/test_fw_spi.py.
"""

RESET = {
    0x00: [0x08], 0x01: [0x3F], 0x02: [0x03], 0x03: [0x03], 0x04: [0x03], 0x05: [0x02], 0x06: [0x0E], 0x07: [0x0E],
    0x0A: [0xE7] * 5, 0x0B: [0xC2] * 5, 0x0C: [0xC3], 0x0D: [0xC4], 0x0E: [0xC5], 0x0F: [0xC6], 0x10: [0xE7] * 5,
    0x17: [0x11],
}


class Nrf24Regs:
    def __init__(self):
        self.mem = bytearray(256)
        for r, v in RESET.items():
            self.mem[r * 8:r * 8 + len(v)] = bytes(v)

    @property
    def status(self) -> int:
        return self.mem[0x38]

    def frame(self, tx) -> bytes:
        """The MISO bytes the device shifts out for one frame of MOSI bytes `tx` (at least the command byte)."""
        out = [self.mem[0x38]]
        cmd = tx[0]
        base = (cmd & 0x1F) * 8
        write = (cmd >> 5) == 1
        for d, b in enumerate(tx[1:]):
            off = (base + d) & 0xFF
            out.append(self.mem[off])                  # the reply is read before this byte is written
            if write:
                if off == 0x38:
                    self.mem[off] &= ~(b & 0x70) & 0xFF
                else:
                    self.mem[off] = b
        return bytes(out)
