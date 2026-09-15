# TEMPO RP2040 host driver (MicroPython).
#
# Loads a .bin image onto a TEMPO chip on the Tiny Tapeout demo board over
# bit-banged SPI and runs it. Not executed as part of this toolchain's own
# test suite (no MicroPython interpreter here) -- kept intentionally small,
# dependency-free, and free of f-strings/type hints so it runs unmodified
# under MicroPython.
#
# Wiring (ARCH.md sec 11 / HOST.md):
#   RP2040 SCK  -> chip ui_in[0]
#   RP2040 CS   -> chip ui_in[1]  (active low)
#   RP2040 MOSI -> chip ui_in[2]
#   RP2040 MISO <- chip uo_out[0]
#   (chip uo_out[1] = IRQ, active high, optional interrupt input on RP2040)
#
# Usage (from the REPL or a boot script):
#   from rp2040_host import TempoHost
#   host = TempoHost(sck=2, cs=3, mosi=4, miso=5, irq=6)
#   host.boot()
#   host.load_bin("prog.bin")
#   host.set_csr(CSR_CTRL, 0x01)          # run thread 0
#   halted = host.wait_halted(0)
#   print(host.get_csr(CSR_HALTCODE) & 0xFF)

import time

try:
    from machine import Pin
except ImportError:
    Pin = None  # allows import (e.g. for lint/testing) off-device

# ---- command bytes (HOST.md section 1) ----
CMD_NOP = 0x00
CMD_WRITE_MEM = 0x01
CMD_READ_MEM = 0x02
CMD_WRITE_CSR = 0x03
CMD_READ_CSR = 0x04
CMD_PUSH = 0x05
CMD_POP = 0x06
CMD_STATUS = 0x07
CMD_ID = 0x08

# ---- CSR indices (HOST.md section 2) ----
CSR_ID = 0x00
CSR_VERSION = 0x01
CSR_CTRL = 0x02
CSR_STATUS = 0x03
CSR_PC0 = 0x04
CSR_PC1 = 0x05
CSR_HALTCODE = 0x06
CSR_TIME = 0x07
CSR_PINS = 0x08
CSR_POUT = 0x09
CSR_PINCFG = 0x0A
CSR_FLAGS = 0x0B
CSR_IRQ_MASK = 0x0C
CSR_SIGNALS = 0x0D
CSR_SCRATCH = 0x0E
CSR_H2C_FREE = 0x0F

ID_BYTES = bytes([0x54, 0x45, 0x4D, 0x50])  # "TEMP"


class TempoHost:
    """Bit-banged SPI-mode-0 master talking to one TEMPO chip."""

    def __init__(self, sck, cs, mosi, miso, irq=None, delay_us=2):
        self.sck = Pin(sck, Pin.OUT, value=0)
        self.cs = Pin(cs, Pin.OUT, value=1)
        self.mosi = Pin(mosi, Pin.OUT, value=0)
        self.miso = Pin(miso, Pin.IN)
        self.irq = Pin(irq, Pin.IN) if irq is not None else None
        self.delay_us = delay_us

    def _half_bit(self):
        if self.delay_us:
            time.sleep_us(self.delay_us)

    def _xfer_byte(self, out_byte):
        in_byte = 0
        for i in range(8):
            bit = (out_byte >> (7 - i)) & 1
            self.mosi.value(bit)
            self._half_bit()
            self.sck.value(1)          # rising edge: slave samples MOSI
            self._half_bit()
            in_bit = self.miso.value()
            in_byte = (in_byte << 1) | in_bit
            self.sck.value(0)          # falling edge: slave updates MISO
            self._half_bit()
        return in_byte

    def _xfer(self, out_bytes):
        result = bytearray(len(out_bytes))
        self.cs.value(0)
        for i in range(len(out_bytes)):
            result[i] = self._xfer_byte(out_bytes[i])
        self.cs.value(1)
        return bytes(result)

    # ---- primitives -----------------------------------------------------

    def read_id(self):
        miso = self._xfer(bytes([CMD_ID, 0, 0, 0, 0]))
        return miso[1:5]

    def boot(self, reset_pin=None, settle_ms=5):
        if reset_pin is not None:
            reset_pin.value(0)
            time.sleep_ms(settle_ms)
            reset_pin.value(1)
            time.sleep_ms(settle_ms)
        ident = self.read_id()
        if ident != ID_BYTES:
            raise RuntimeError("TEMPO ID mismatch: got " + str(ident))

    def write_mem(self, byte_addr, words):
        out = bytearray([CMD_WRITE_MEM, byte_addr & 0xFF, (byte_addr >> 8) & 0xFF])
        for w in words:
            out.append(w & 0xFF)
            out.append((w >> 8) & 0xFF)
            out.append((w >> 16) & 0xFF)
            out.append((w >> 24) & 0xFF)
        self._xfer(out)

    def read_mem(self, byte_addr, n_words):
        out = bytearray([CMD_READ_MEM, byte_addr & 0xFF, (byte_addr >> 8) & 0xFF])
        out += bytes(1 + 4 * n_words)
        miso = self._xfer(out)
        words = []
        for i in range(n_words):
            off = 4 + 4 * i
            v = miso[off] | (miso[off+1] << 8) | (miso[off+2] << 16) | (miso[off+3] << 24)
            words.append(v)
        return words

    def set_csr(self, idx, value):
        out = bytearray([CMD_WRITE_CSR, idx & 0xFF])
        out.append(value & 0xFF)
        out.append((value >> 8) & 0xFF)
        out.append((value >> 16) & 0xFF)
        out.append((value >> 24) & 0xFF)
        self._xfer(out)

    def get_csr(self, idx):
        miso = self._xfer(bytes([CMD_READ_CSR, idx & 0xFF, 0, 0, 0, 0, 0]))
        return miso[3] | (miso[4] << 8) | (miso[5] << 16) | (miso[6] << 24)

    def push(self, words):
        out = bytearray([CMD_PUSH])
        for w in words:
            out.append(w & 0xFF)
            out.append((w >> 8) & 0xFF)
            out.append((w >> 16) & 0xFF)
            out.append((w >> 24) & 0xFF)
        self._xfer(out)

    def pop(self, max_words=4):
        out = bytes([CMD_POP]) + bytes(2 + 4 * max_words)
        miso = self._xfer(out)
        level = miso[2]
        words = []
        for i in range(level):
            off = 3 + 4 * i
            v = miso[off] | (miso[off+1] << 8) | (miso[off+2] << 16) | (miso[off+3] << 24)
            words.append(v)
        return words

    def get_status(self):
        miso = self._xfer(bytes([CMD_STATUS, 0, 0, 0, 0]))
        return miso[1] | (miso[2] << 8) | (miso[3] << 16) | (miso[4] << 24)

    # ---- higher-level helpers --------------------------------------------

    def load_bin(self, path, base_addr=0):
        with open(path, "rb") as f:
            data = f.read()
        words = []
        i = 0
        while i < len(data):
            chunk = data[i:i+4]
            while len(chunk) < 4:
                chunk += b"\x00"
            v = chunk[0] | (chunk[1] << 8) | (chunk[2] << 16) | (chunk[3] << 24)
            words.append(v)
            i += 4
        # write in reasonably sized bursts to keep transactions short
        burst = 32
        for j in range(0, len(words), burst):
            self.write_mem(base_addr + j * 4, words[j:j+burst])

    def run(self, run0=True, run1=False):
        ctrl = (1 if run0 else 0) | ((1 if run1 else 0) << 1)
        self.set_csr(CSR_CTRL, ctrl)

    def wait_halted(self, tid, timeout_ms=5000, poll_ms=2):
        bit = 1 << (tid & 1)
        deadline = time.ticks_add(time.ticks_ms(), timeout_ms)
        while time.ticks_diff(deadline, time.ticks_ms()) > 0:
            status = self.get_status()
            if status & bit:
                return True
            time.sleep_ms(poll_ms)
        return False

    def haltcode(self, tid):
        v = self.get_csr(CSR_HALTCODE)
        return (v & 0xFF) if tid == 0 else ((v >> 8) & 0xFF)
