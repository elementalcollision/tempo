# TEMPO host driver for MicroPython (RP2040 / RP2350).
#
# Loads a .bin image onto a TEMPO chip through its SPI host port (docs/spec/
# HOST.md) and runs it. Bit-banged SPI mode 0, dependency-free, no f-strings,
# type hints or dataclasses, so it runs unmodified under MicroPython. Off
# device `machine` is missing and Pin is None (the unit tests inject fakes).
#
# Wiring (HOST.md, info.yaml):
#   SCK -> chip ui_in[0]     CS_n -> chip ui_in[1] (active low)
#   MOSI -> chip ui_in[2]    MISO <- chip uo_out[0]    IRQ <- chip uo_out[1]
#
# SPI timing, one rule that matters: the chip moves MISO a few core clocks
# AFTER each rising SCK edge (docs/spec/NOTES-host.md sec 1), so the master
# must sample MISO at or before the rising edge. _xfer_byte does: set MOSI,
# wait, sample MISO, raise SCK, wait, lower SCK. Sampling after the rising
# edge reads every bit one position late (ID comes back 0xA8 0x8A 0x9A 0xA0).
# Bit-banged because the ETR host pins (GPIO17/18/19/33/34) cannot be a
# hardware SPI bus: machine.SPI needs SCK on a GPIO with (gpio & 3) == 2
# (ports/rp2/machine_spi.c) and GPIO17 is 1.
#
# Tiny Tapeout demo board (ETR, DB v3, RP2350B) with the TT SDK:
#   from rp2040_host import TempoHost
#   host = TempoHost.from_tt(tt)      # tt = DemoBoard.get(), the SDK object
#   host.boot()                       # enable, 50 MHz clock, reset, ID check
#   host.load_bin("prog.bin")         # writes, then reads back and compares
#   host.set_pc1(0x200)               # only if the program uses thread 1
#   host.run(True, True)              # run0, run1
#   host.wait_halted(0); host.haltcode(0)
# Deselecting the project (tt.shuttle.<other>.enable(), tt.shuttle.disable())
# powers the design down: boot() again and reload the program afterwards.
# boot() releases ui_in[3..7] (firmware inputs) so external devices can drive
# them. DIP switches 1-3 must be off. See docs/info.md and docs/USB_BRINGUP.md.
#
# Other boards: TempoHost(sck, cs, mosi, miso, irq=None) with GPIO numbers or
# Pin-like objects; the clock and project select are then yours to manage.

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

# ---- CTRL bits (HOST.md section 2) ----
CTRL_RUN0 = 0x001
CTRL_RUN1 = 0x002
CTRL_RST0 = 0x100
CTRL_RST1 = 0x200

ID_BYTES = bytes([0x54, 0x45, 0x4D, 0x50])  # "TEMP"
MEM_BYTES = 4096  # 1024 x 32-bit words (tempo_mem AW=10)

# ---- Tiny Tapeout demo board "ETR" (DB v3): TT SDK GPIOMapTTDBv3 ----
PROJECT = "tt_um_elementalcollision_tempo"
CLOCK_HZ = 50000000  # info.yaml clock_hz; the SDK picks a 100 MHz RP system clock
RESET_MS = 2         # reset held this long with the clock running (>= 2 clocks needed)
ETR_SCK = 17         # ui_in[0]
ETR_CS = 18          # ui_in[1]
ETR_MOSI = 19        # ui_in[2]
ETR_MISO = 33        # uo_out[0]
ETR_IRQ = 34         # uo_out[1]


class TempoHost:
    """Bit-banged SPI-mode-0 master talking to one TEMPO chip."""

    def __init__(self, sck, cs, mosi, miso, irq=None, delay_us=2):
        # Each pin is a GPIO number (made a machine.Pin) or a Pin-like object
        # with value() (a machine.Pin, or a TT SDK pin) that is used as is.
        if delay_us < 1:
            raise ValueError("delay_us must be >= 1 (SCK <= clk/6, HOST.md)")
        self.tt = None
        self.sck = self._pin(sck, 1, 0)
        self.cs = self._pin(cs, 1, 1)
        self.mosi = self._pin(mosi, 1, 0)
        self.miso = self._pin(miso, 0, 0)
        self.irq = self._pin(irq, 0, 0) if irq is not None else None
        self.delay_us = delay_us
        # bound methods, looked up once: the bit loop is the hot path
        self._sck = self.sck.value
        self._cs = self.cs.value
        self._mosi = self.mosi.value
        self._miso = self.miso.value

    @staticmethod
    def _pin(spec, out, value):
        if isinstance(spec, int):
            if out:
                return Pin(spec, Pin.OUT, value=value)
            return Pin(spec, Pin.IN)
        return spec

    @classmethod
    def etr(cls, delay_us=2):
        """Raw machine.Pin on the ETR host GPIOs, without the TT SDK. The
        project select, clock and reset are then yours (see boot_tt)."""
        return cls(ETR_SCK, ETR_CS, ETR_MOSI, ETR_MISO, ETR_IRQ, delay_us)

    @classmethod
    def from_tt(cls, tt, delay_us=2):
        """ETR demo board through the TT SDK object (DemoBoard.get()):
        SCK ui_in0, CS_n ui_in1, MOSI ui_in2, MISO uo_out0, IRQ uo_out1."""
        p = tt.pins
        host = cls(p.ui_in0, p.ui_in1, p.ui_in2, p.uo_out0, p.uo_out1, delay_us)
        host.tt = tt
        host._claim_host_pins()
        return host

    # ---- demo board (TT SDK) ----------------------------------------------

    def _rebind_tt_pins(self):
        # The SDK makes NEW pin objects every time it re-initialises the pins,
        # e.g. when enable() applies a config.ini section that has mode = (pins.py
        # begin_inputs_all). The objects from from_tt() then keep reporting their
        # old .mode, so the DIP-switch check in _claim_host_pins would never see
        # a pin the SDK left as an input. Look the pins up again.
        p = self.tt.pins
        self.sck, self.cs, self.mosi = p.ui_in0, p.ui_in1, p.ui_in2
        self.miso, self.irq = p.uo_out0, p.uo_out1
        self._sck, self._cs = self.sck.value, self.cs.value
        self._mosi, self._miso = self.mosi.value, self.miso.value

    def _claim_host_pins(self):
        # SCK/CS_n/MOSI outputs at their idle level, MISO/IRQ inputs. A pin
        # that is still an input and reads high is held by a DIP switch or
        # another device: the SDK refuses to drive such a pin, so do we.
        for pin, idle, name in ((self.sck, 0, "SCK ui_in0"),
                                (self.cs, 1, "CS_n ui_in1"),
                                (self.mosi, 0, "MOSI ui_in2")):
            if pin.mode != Pin.OUT:
                if pin.value():
                    raise RuntimeError(name + " reads high: DIP switch on or "
                                       "another device drives it")
                pin.value(idle)
                pin.mode = Pin.OUT
            pin.value(idle)
        self.miso.mode = Pin.IN
        if self.irq is not None:
            self.irq.mode = Pin.IN

    def release_user_inputs(self):
        """Make ui_in[3..7] (firmware pins 19..23) inputs, so that an external
        device (UART adapter, Pmod) can drive them. The SDK's ASIC_RP_CONTROL
        mode drives all of ui_in as outputs. Call after every project enable
        (a config.ini section with mode = re-initialises the pins); boot_tt does."""
        for i in range(3, 8):
            getattr(self.tt.pins, "ui_in" + str(i)).mode = Pin.IN

    def boot_tt(self, project=PROJECT, clock_hz=CLOCK_HZ, reset_ms=RESET_MS):
        """Power-up sequence that is correct on every project select.

        The SDK's own first-load reset runs before the clock starts on the
        no-config path, and only once per session, so it cannot be trusted:
        this enables the project (project=None skips that when it is already
        selected; otherwise it raises if the SDK did not select it), looks the
        SDK pins up again (enable can replace the pin objects), claims them,
        makes sure the project clock runs at clock_hz, then holds reset for
        reset_ms WITH the clock running (the RTL registers reset on a clock
        edge while rst is high, and the top level releases rst two edges after
        rst_n rises), releases it and checks the ID."""
        tt = self.tt
        if tt is None:
            raise RuntimeError("boot_tt needs TempoHost.from_tt(tt)")
        if self.delay_us * clock_hz < 3000000:  # SCK half period >= 3 clocks
            raise ValueError("delay_us too short for clock_hz (SCK <= clk/6)")
        if project:
            try:
                design = getattr(tt.shuttle, project)
            except AttributeError:
                raise RuntimeError(project + " is not in this board's shuttle")
            design.enable()
            # enable() returns False when the danger level is not SAFE and None
            # for a GROUP; either way nothing is selected. tt.shuttle.enabled
            # is the design that is.
            enabled = tt.shuttle.enabled
            if enabled is None or enabled.name != project:
                raise RuntimeError(project + " was not enabled (danger level? "
                                   "see the SDK log)")
        self._rebind_tt_pins()
        self._claim_host_pins()
        self.release_user_inputs()
        tt.clock_project_PWM(clock_hz)
        freq = tt.auto_clocking_freq
        if abs(freq - clock_hz) > 1:
            raise RuntimeError("project clock is " + str(freq) + " Hz, wanted " + str(clock_hz))
        tt.reset_project(True)
        time.sleep_ms(reset_ms)
        tt.reset_project(False)
        time.sleep_ms(1)  # the release takes 2 clock edges
        self.check_id()

    # ---- SPI transport ------------------------------------------------------

    def _half_bit(self):
        time.sleep_us(self.delay_us)

    def _xfer_byte(self, out_byte):
        mosi, miso, sck, wait = self._mosi, self._miso, self._sck, self._half_bit
        in_byte = 0
        for i in range(7, -1, -1):
            mosi((out_byte >> i) & 1)
            wait()
            in_byte = (in_byte << 1) | (miso() & 1)  # BEFORE the rising edge
            sck(1)                     # rising edge: chip samples MOSI, then moves MISO
            wait()
            sck(0)
        return in_byte

    def _xfer(self, out_bytes):
        result = bytearray(len(out_bytes))
        self._cs(0)
        for i in range(len(out_bytes)):
            result[i] = self._xfer_byte(out_bytes[i])
        self._cs(1)
        self._half_bit()               # CS_n high between transactions
        return bytes(result)

    # ---- primitives -----------------------------------------------------

    def read_id(self):
        miso = self._xfer(bytes([CMD_ID, 0, 0, 0, 0]))
        return miso[1:5]

    def check_id(self):
        ident = self.read_id()
        if ident != ID_BYTES:
            raise RuntimeError("TEMPO ID mismatch: got " + str(ident))

    def boot(self, reset_pin=None, settle_ms=5):
        """On an ETR board made with from_tt: boot_tt(). Otherwise optionally
        pulse reset_pin (clock already running), then check the ID."""
        if self.tt is not None:
            self.boot_tt()
            return
        if reset_pin is not None:
            reset_pin.value(0)
            time.sleep_ms(settle_ms)
            reset_pin.value(1)
            time.sleep_ms(settle_ms)
        self.check_id()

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
        for i in range(min(level, max_words)):
            off = 3 + 4 * i
            v = miso[off] | (miso[off+1] << 8) | (miso[off+2] << 16) | (miso[off+3] << 24)
            words.append(v)
        return words

    def get_status(self):
        miso = self._xfer(bytes([CMD_STATUS, 0, 0, 0, 0]))
        return miso[1] | (miso[2] << 8) | (miso[3] << 16) | (miso[4] << 24)

    # ---- higher-level helpers --------------------------------------------

    def load_bin(self, path, base_addr=0, verify=True):
        with open(path, "rb") as f:
            data = f.read()
        if base_addr + len(data) > MEM_BYTES:
            raise ValueError("image does not fit the 4 KiB program memory")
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
        if verify:
            for j in range(0, len(words), burst):
                if self.read_mem(base_addr + j * 4, len(words[j:j+burst])) != words[j:j+burst]:
                    raise RuntimeError("program readback mismatch at byte " + str(base_addr + j * 4))
        return len(words)

    def set_pc1(self, word_addr):
        """Thread 1 entry (a WORD address, e.g. 0x200 for .org 0x200): write
        PC1, then pulse CTRL.rst1 (HOST.md sec 2, 3). Before run()."""
        self.set_csr(CSR_PC1, word_addr & 0x3FF)
        self.set_csr(CSR_CTRL, CTRL_RST1)

    def run(self, run0=True, run1=False):
        ctrl = (CTRL_RUN0 if run0 else 0) | (CTRL_RUN1 if run1 else 0)
        self.set_csr(CSR_CTRL, ctrl)

    def stop(self):
        self.set_csr(CSR_CTRL, 0)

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
