"""A transaction-level oracle for the 24C02-style I2C target (fw/examples/i2c_target.s).

It consumes the same transfer lists `I2cMasterModel.transfer()` drives and predicts, with the 24C02 datasheet semantics,
what the bus shows (address / data ACKs, bytes read) and what the device ends up holding (array, pointer, C2H token).  It
knows nothing about TEMPO firmware, pins or timing; only the busy window (ACK polling after a write cycle) needs times: the
cycle of the STOP and of the next START.

  write       S a+W word-address data... P     data stored at the pointer, pointer advances inside its 8-byte page (wraps)
  cur. read   S a+R data... NACK P             from the pointer, pointer++ after EVERY byte sent, wraps 255 -> 0
  random read S a+W word-address Sr a+R data... NACK P
  ACK polling after a STOP that ended a transaction which wrote data, the address is not ACKed for `twr` clocks
  token       one per STOP that ended a transaction addressed to the device: [7:0] pointer after it, [8] wrote, [9] read
"""
from __future__ import annotations

__all__ = ["Eeprom24C02"]


class Eeprom24C02:
    PAGE = 8

    def __init__(self, address=0x50, size=256, twr=0):
        self.address, self.size, self.twr = address, size, twr
        self.mem = bytearray([0xFF] * size)
        self.ptr = 0
        self.busy_until = -1
        self.tokens: list[int] = []
        self._reset_txn()

    def _reset_txn(self):
        self.selected = False
        self.mode = None
        self.wa = False
        self.f_wrote = self.f_read = False
        self.active = False

    # -- events (cycle numbers only matter for the write-cycle window) -------------------------------------------------
    def start(self, addr7, rw, cycle=0):
        """A (repeated) START followed by the address byte.  Returns the ACK the device gives (True = ACK)."""
        self.selected = (addr7 == self.address) and cycle >= self.busy_until
        self.mode = "R" if rw else "W"
        self.wa = self.selected and not rw
        if self.selected:
            self.active = True
        return self.selected

    def write(self, byte):
        """The controller writes a byte; returns the ACK."""
        if not (self.selected and self.mode == "W"):
            return False
        if self.wa:
            self.ptr, self.wa = byte & 0xFF, False
        else:
            self.mem[self.ptr] = byte & 0xFF
            self.ptr = (self.ptr & ~(self.PAGE - 1)) | ((self.ptr + 1) & (self.PAGE - 1))
            self.f_wrote = True
        return True

    def read(self):
        """The controller reads a byte (whatever it answers afterwards; the pointer advances after every byte sent)."""
        if not (self.selected and self.mode == "R"):
            return 0xFF
        b = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) % self.size
        self.f_read = True
        return b

    def stop(self, cycle=0):
        if self.active:
            self.tokens.append((self.ptr & 0xFF) | (int(self.f_wrote) << 8) | (int(self.f_read) << 9))
            if self.f_wrote:
                self.busy_until = cycle + self.twr
        self._reset_txn()

    # -- a whole transfer list, as I2cMasterModel.transfer() runs it -----------------------------------------------------
    def run(self, ops, cycles=None, stop=True, on_addr_nack="stop"):
        """ops as I2cMasterModel.transfer(); `cycles` = [start cycle per op, stop cycle] (only for the busy window).
        Returns the predicted per-op results in transfer()'s format."""
        out = []
        for k, (kind, addr, arg) in enumerate(ops):
            c = cycles[k] if cycles else 0
            ack = self.start(addr, 1 if kind == "r" else 0, c)
            if kind == "w":
                res = {"addr_ack": ack, "acks": []}
                if ack:
                    for b in arg:
                        res["acks"].append(self.write(b))
            else:
                res = {"addr_ack": ack, "data": []}
                if ack:
                    for _ in range(arg):
                        res["data"].append(self.read())
            out.append(res)
            if not ack and on_addr_nack == "stop":
                self.stop(cycles[-1] if cycles else 0)
                return out
        if stop:
            self.stop(cycles[-1] if cycles else 0)
        return out
