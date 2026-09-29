"""I2C slave peer model, independent of TEMPO firmware
(docs/spec/VERIFICATION.md section 4): open-drain aware, ACK/NACK,
repeated start, byte-addressed register read/write, optional clock
stretching, transaction log, and protocol-violation assertions.

Talks through a `pinbus`-shaped object: `resolved(pin)`, `set_input(pin,
value)` (0 = drive low, None = release -- true open-drain, never drives a
'1'), `cycle`, `async wait_cycle()` -- see tempo_tb/models/uart.py for the
full interface contract.

Register model: after START + (address<<1 | W) + ACK, the next byte
written is the register index (auto-incrementing on further writes/reads,
wrapping mod len(registers)). START + (address<<1 | R) (including a
repeated start) begins shifting out registers[index] (index still
auto-incrementing) until the master NACKs.
"""

from __future__ import annotations

import cocotb

__all__ = ["I2cSlaveModel", "I2cProtocolError"]


class I2cProtocolError(Exception):
    pass


class I2cSlaveModel:
    def __init__(
        self,
        pinbus,
        scl_pin: int,
        sda_pin: int,
        address: int,
        registers=None,
        stretch_cycles: int = 0,
    ):
        self.pinbus = pinbus
        self.scl, self.sda = scl_pin, sda_pin
        self.address = address & 0x7F
        self.registers = bytearray(registers) if registers is not None else bytearray(256)
        self.stretch_cycles = stretch_cycles

        self.log: list[dict] = []
        self.errors: list[Exception] = []

        self._task = None
        self.pinbus.watch(scl_pin, sda_pin)
        self.pinbus.set_input(self.scl, None)
        self.pinbus.set_input(self.sda, None)

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _read_reg(self, idx: int) -> int:
        return self.registers[idx % len(self.registers)]

    def _write_reg(self, idx: int, value: int) -> None:
        self.registers[idx % len(self.registers)] = value & 0xFF

    async def _maybe_stretch(self) -> None:
        if not self.stretch_cycles:
            return
        self.pinbus.set_input(self.scl, 0)
        for _ in range(self.stretch_cycles):
            await self.pinbus.wait_cycle()
        self.pinbus.set_input(self.scl, None)
        await self.pinbus.wait_cycle()

    async def run(self) -> None:
        """The bus-watch/respond loop. Public so it can be driven directly
        by plain asyncio in tests with no live cocotb scheduler."""
        last_scl = 1
        last_sda = 1
        bitbuf: list[int] = []
        state = "IDLE"          # IDLE, ADDR, ACK_ADDR_W, ACK_ADDR_W_HOLD, ACK_ADDR_R,
                                 # NACK_FOREIGN, IDLE_FOREIGN, DATA_W, ACK_DATA_W,
                                 # ACK_DATA_W_HOLD, DATA_R_LOAD, DATA_R, ACK_DATA_R
        reg_idx = None
        out_bits: list[int] = []
        out_pos = 0

        while True:
            await self.pinbus.wait_cycle()
            scl = self.pinbus.resolved(self.scl)
            sda = self.pinbus.resolved(self.sda)

            if sda != last_sda and scl != last_scl:
                self.errors.append(I2cProtocolError(
                    f"cycle {self.pinbus.cycle}: SDA and SCL changed in the "
                    f"same cycle (glitch / ambiguous transition)"))
                last_scl, last_sda = scl, sda
                continue

            # SCL held stably high while SDA moves: START or STOP.
            if scl == 1 and last_scl == 1 and sda != last_sda:
                # A START/STOP can only be detected here immediately after a
                # rising edge with no intervening falling edge (a confirmed
                # bit's own falling edge would have made last_scl 0). That
                # rising edge's bitbuf.append() was therefore always
                # speculative -- generating STOP (or a repeated START)
                # requires SDA low then SCL high before the final SDA
                # transition, which looks exactly like "bit=0" until this
                # moment reveals it wasn't. Undo it.
                if state in ("ADDR", "DATA_W") and bitbuf:
                    bitbuf.pop()
                if sda == 0:
                    state = "ADDR"
                    bitbuf = []
                    self.log.append({"event": "start", "cycle": self.pinbus.cycle})
                else:
                    # A master may legally STOP right after ACKing any
                    # completed byte -- from the slave's side that is just
                    # "parked in DATA_W with an empty bitbuf, ready for a
                    # byte that never comes" or plain IDLE, not an error.
                    # Only a STOP that lands mid-byte (bits already
                    # collected) or mid-ACK-handshake is anomalous.
                    clean = state in ("IDLE", "IDLE_FOREIGN") or (state == "DATA_W" and not bitbuf)
                    if clean:
                        self.log.append({"event": "stop", "cycle": self.pinbus.cycle})
                    else:
                        self.log.append({"event": "stop_mid_transaction",
                                          "cycle": self.pinbus.cycle, "state": state})
                    state = "IDLE"
                    # reg_idx intentionally persists across stop (common EEPROM convention)
                    self.pinbus.set_input(self.sda, None)
                last_scl, last_sda = scl, sda
                continue

            if scl == 1 and last_scl == 0:
                # rising edge: sample a bit (address/data-write) or an ack (data-read)
                if state in ("ADDR", "DATA_W"):
                    bitbuf.append(sda)
                    if len(bitbuf) == 8:
                        byte = 0
                        for b in bitbuf:
                            byte = (byte << 1) | b
                        bitbuf = []
                        if state == "ADDR":
                            addr7, rw = byte >> 1, byte & 1
                            match = addr7 == self.address
                            self.log.append({"event": "addr", "addr": addr7,
                                              "rw": "R" if rw else "W", "match": match})
                            if match:
                                state = "ACK_ADDR_R" if rw else "ACK_ADDR_W"
                            else:
                                state = "NACK_FOREIGN"
                        else:  # DATA_W byte complete
                            if reg_idx is None:
                                reg_idx = byte
                                self.log.append({"event": "reg_idx", "value": byte})
                            else:
                                self._write_reg(reg_idx, byte)
                                self.log.append({"event": "write", "reg": reg_idx, "value": byte})
                                reg_idx = (reg_idx + 1) % len(self.registers)
                            state = "ACK_DATA_W"
                elif state == "ACK_DATA_R":
                    ack = sda == 0
                    self.log.append({"event": "master_ack" if ack else "master_nack"})
                    state = "DATA_R_LOAD" if ack else "IDLE"
                    if ack:
                        reg_idx = (reg_idx + 1) % len(self.registers)
                last_scl, last_sda = scl, sda
                continue

            if scl == 0 and last_scl == 1:
                # falling edge: drive the next ack/bit, or release
                #
                # Record scl/sda as "seen" *before* dispatching: a handler
                # below may await self._maybe_stretch(), which blocks this
                # whole loop (no top-of-loop iterations happen) for many
                # ticks. If last_scl/last_sda stayed stale until after that
                # await, the next real iteration would compare fresh
                # values against a pre-stretch snapshot and could see both
                # signals having "changed" -- a false glitch report. A
                # handler that also drives sda to a new value right before
                # stretching (the ack-then-maybe-stretch branches below)
                # additionally overwrites last_sda with that new value
                # immediately after -- otherwise this line would still
                # capture sda's *pre-drive* level, causing the same false
                # positive once the loop resumes.
                last_scl, last_sda = scl, sda
                #
                # ACK_ADDR_W/ACK_DATA_W cannot jump straight to DATA_W here:
                # DATA_W is one of the rising-edge bit-sampling states, and
                # the very next rising edge is the *ack bit's own* sample
                # edge (the master reading the ack we just drove), not the
                # first bit of the next byte. Route through a "_HOLD" state
                # for one extra edge pair so that rising edge is correctly
                # ignored (matches real I2C's 9th clock pulse per byte).
                # ACK_ADDR_R doesn't need this: it leads to DATA_R_LOAD,
                # which isn't a sampling state and only acts on the
                # following falling edge, so the ack's rising edge is
                # already safely ignored.
                if state == "ACK_ADDR_W":
                    self.pinbus.set_input(self.sda, 0)
                    last_sda = 0  # matches what set_input just committed (see note above)
                    reg_idx = None
                    await self._maybe_stretch()
                    state = "ACK_ADDR_W_HOLD"
                elif state == "ACK_ADDR_W_HOLD":
                    self.pinbus.set_input(self.sda, None)
                    state = "DATA_W"
                elif state == "ACK_ADDR_R":
                    self.pinbus.set_input(self.sda, 0)
                    last_sda = 0
                    await self._maybe_stretch()
                    state = "DATA_R_LOAD"
                elif state == "NACK_FOREIGN":
                    self.pinbus.set_input(self.sda, None)
                    state = "IDLE_FOREIGN"
                elif state == "ACK_DATA_W":
                    self.pinbus.set_input(self.sda, 0)
                    last_sda = 0
                    await self._maybe_stretch()
                    state = "ACK_DATA_W_HOLD"
                elif state == "ACK_DATA_W_HOLD":
                    self.pinbus.set_input(self.sda, None)
                    state = "DATA_W"
                elif state == "DATA_R_LOAD":
                    value = self._read_reg(reg_idx if reg_idx is not None else 0)
                    out_bits = [(value >> i) & 1 for i in range(7, -1, -1)]
                    out_pos = 1
                    self.pinbus.set_input(self.sda, 0 if out_bits[0] == 0 else None)
                    self.log.append({"event": "read", "reg": reg_idx, "value": value})
                    state = "DATA_R"
                elif state == "DATA_R":
                    if out_pos < 8:
                        bit = out_bits[out_pos]
                        out_pos += 1
                        self.pinbus.set_input(self.sda, 0 if bit == 0 else None)
                    else:
                        self.pinbus.set_input(self.sda, None)  # release for master's ack
                        state = "ACK_DATA_R"
                elif state in ("DATA_W", "ADDR"):
                    self.pinbus.set_input(self.sda, None)  # keep released while receiving
                continue

            last_scl, last_sda = scl, sda
