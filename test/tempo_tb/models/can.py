"""CAN 2.0A peer node model (ISO 11898-1 / Bosch CAN 2.0 part A classic,
standard-frame): bit timing in time quanta with hard synchronisation on SOF
and resynchronisation on recessive-to-dominant edges limited by SJW,
bitwise arbitration, ACK, bit (de)stuffing, CRC-15, and active error/
overload frames on a wired-AND bus (dominant = 0). Written from the
protocol standard, not from TEMPO firmware (docs/spec/VERIFICATION.md
section 4).

``CanNode`` is a free-standing, cycle-stepped state machine --
``tick(now, bus) -> drive`` -- with no cocotb dependency, so it can run
standalone against other ``CanNode`` instances (see
test/tempo_tb/tests/test_can_model.py) or be driven by ``CanBusModel``,
which wires any number of ``CanNode`` peers into a live ``PinBus``: TEMPO's
own TX pin AND'd with every peer's current drive forms the bus, and the
bus is presented back on TEMPO's RX pin -- exactly the wired-AND topology
a real CAN transceiver bus has, with TEMPO as just one more node on it.
"""

from __future__ import annotations

import cocotb

__all__ = ["CanNode", "CanBusModel", "CanProtocolError", "crc15", "frame_bits", "stuff"]


class CanProtocolError(Exception):
    pass


def crc15(bits) -> int:
    """CAN 2.0A CRC-15 (ISO 11898-1 section 8.3, the CRC_RG algorithm):
    polynomial 0x4599, MSB first, no reflection. `bits` is the destuffed
    bit sequence to feed (SOF..data for a normal computation; SOF..CRC
    for a receiver's check, where a correct frame reduces to 0)."""
    crc = 0
    for b in bits:
        fb = ((crc >> 14) & 1) ^ b
        crc = (crc << 1) & 0x7FFF
        if fb:
            crc ^= 0x4599
    return crc


def frame_bits(ident: int, data: bytes = b"", rtr: bool = False, dlc: int | None = None) -> list[int]:
    """Destuffed bits SOF..CRC (list of 0/1) for a standard (11-bit ID)
    data or remote frame: SOF, ID10..ID0, RTR, IDE(=0), r0(=0), DLC[3:0],
    0..8 data bytes (data frame only), CRC-15. `dlc` defaults to
    len(data); pass it explicitly to encode DLC 9..15 (per ISO 11898-1,
    treated as 8 data bytes on the wire)."""
    if dlc is None:
        dlc = len(data)
    bits = [0]                                              # SOF
    bits += [(ident >> (10 - i)) & 1 for i in range(11)]     # ID10..ID0
    bits += [1 if rtr else 0, 0, 0]                          # RTR, IDE, r0
    bits += [(dlc >> (3 - i)) & 1 for i in range(4)]         # DLC
    if not rtr:
        for byte in data[: min(dlc, 8)]:
            bits += [(byte >> (7 - i)) & 1 for i in range(8)]
    c = crc15(bits)
    bits += [(c >> (14 - i)) & 1 for i in range(15)]
    return bits


def stuff(bits):
    """Bit-stuff `bits` after every run of 5 equal bits (a stuff bit can
    follow the last CRC bit). Returns (wire_bits, is_stuff_flags)."""
    out: list[int] = []
    flags: list[bool] = []
    run, last = 0, None
    for b in bits:
        out.append(b)
        flags.append(False)
        if b == last:
            run += 1
        else:
            run, last = 1, b
        if run == 5:
            out.append(1 - b)
            flags.append(True)
            run, last = 1, 1 - b
    return out, flags


def destuff(wire_bits):
    """Inverse of `stuff`: returns the destuffed bits, raising
    CanProtocolError on a stuff violation -- a 6th bit equal to the 5 that
    preceded it, where the protocol requires the complement."""
    out: list[int] = []
    run, last = 0, None
    i = 0
    n = len(wire_bits)
    while i < n:
        b = wire_bits[i]
        run = run + 1 if b == last else 1
        last = b
        out.append(b)
        i += 1
        if run == 5 and i < n:
            stuff_bit = wire_bits[i]
            if stuff_bit == b:
                raise CanProtocolError(f"stuff violation at wire bit {i}")
            i += 1                          # consume the (verified) stuff bit
            run, last = 1, stuff_bit
    return out


class CanNode:
    """One CAN 2.0A node on a wired-AND bus. `brp` is the bit-rate
    prescaler (bus cycles per time quantum at the nominal clock);
    `offset` is this node's own oscillator error relative to nominal
    (+0.005 = 0.5% slow, so its TQ -- and bit time -- is 0.5% longer).
    Drive `tick(now, bus)` once per bus cycle with the resolved bus level
    (0 dominant / 1 recessive, the wired-AND of every node's own drive
    including this one's previous `drive`); it returns the level this
    node drives starting now."""

    def __init__(self, name, brp, prop, ps1, ps2, sjw, offset: float = 0.0, ack: bool = True):
        self.name = name
        self.tq = brp * (1.0 + offset)
        self.prop, self.ps1, self.ps2, self.sjw = prop, ps1, ps2, sjw
        self.ntq = 1 + prop + ps1 + ps2
        self.spq = 1 + prop + ps1          # TQ index of the sample point
        self.ack_enabled = ack
        self.next_tick = 0.0
        self.tqi = 0                       # TQ index within the current bit
        self.bit_len = self.ntq
        self.sp_eff = self.spq
        self.prev_lvl = 1
        self.synced = False                # a sync already happened since the last sample
        self.last_sample = 1
        self.drive = 1
        self.log: list[tuple] = []         # (cycle, event, data)
        self.rx_frames: list[dict] = []
        self.errors: list[tuple] = []       # (cycle, kind)
        self.tx_queue: list[tuple] = []     # [(ident, data, rtr), ...]
        self.tx_ok: list[tuple] = []        # [(cycle, (ident, data, rtr)), ...]
        self.corrupt_crc = False            # fault injection: flip the last CRC bit on TX
        self.stuff_fault = False            # fault injection: send a 6th equal bit, no stuff
        self.form_fault: str | None = None  # fault injection: force a fixed-form bit dominant
        self.state = "integrate"
        self.integ = 0
        self._reset_mac()

    # ---------------- MAC ----------------
    def _reset_mac(self) -> None:
        self.role = None                    # "tx" / "rx" / "err"
        self.wire: list[int] = []
        self.wflags: list[bool] = []
        self.widx = 0
        self.rxbits: list[int] = []         # destuffed RX bits
        self.run = 0
        self.lastw = None
        self.expect_stuff = False
        self.tail = None                    # position in the fixed-form tail, once entered
        self.err_phase = None
        self.ack_drive = False

    def _start_tx(self) -> None:
        ident, data, rtr = self.tx_queue[0]
        bits = frame_bits(ident, data, rtr)
        wire, flags = stuff(bits)
        if self.corrupt_crc:
            bits2 = bits[:]
            bits2[-1] ^= 1                  # flip the last CRC bit, re-stuff
            wire, flags = stuff(bits2)
        if self.stuff_fault:
            i = flags.index(True)           # replace the first stuff bit with a repeat
            wire = wire[:]
            wire[i] = wire[i - 1]
        self.wire, self.wflags = wire, flags
        self.widx = 0
        self.role = "tx"

    def next_tx_bit(self) -> int:
        """Level to drive for the bit starting now."""
        if self.err_phase is not None:
            ph, _ = self.err_phase
            return 0 if ph == "flag" else 1
        if self.role == "tx" and self.tail is None:
            return self.wire[self.widx] if self.widx < len(self.wire) else 1
        if self.role == "tx" and self._at_form_fault():
            return 0                        # fault injection: force this fixed-form bit dominant
        if self.tail == "ack" and self.ack_drive:
            return 0
        return 1

    def _at_form_fault(self) -> bool:
        """True while transmitting the exact fixed-form bit named by
        `form_fault` ("crc_delim", "ack_delim" or "eof1"), so the caller
        can force it dominant. Every fixed-form bit outside `self.wire`
        (CRC/ACK delimiters, EOF) is otherwise always driven recessive by
        `next_tx_bit`, so this is the only place such a fault can enter."""
        if self.form_fault is None:
            return False
        if self.form_fault == "crc_delim":
            return self.tail == "crc_delim"
        if self.form_fault == "ack_delim":
            return self.tail == "ack_delim"
        if self.form_fault == "eof1":
            return self.tail == ("eof", 1)
        return False

    def _signal_error(self, kind: str, now: int) -> None:
        self.errors.append((now, kind))
        self.log.append((now, "error", kind))
        self.err_phase = ("flag", 0)
        self.tail = None
        self.role = "err"

    def sample(self, b: int, now: int) -> None:
        """Process the bit sampled at this sample point."""
        self.last_sample = b
        if self.err_phase is not None:
            self._sample_err(b, now)
            return
        if self.state == "integrate":
            self.integ = self.integ + 1 if b else 0
            if self.integ >= 11:
                self.state = "idle"
            return
        if self.state == "ifs":
            self.ifs += 1
            if b == 0:
                self._signal_error("overload", now)
                return
            if self.ifs == 3:
                self.state = "idle"
            return
        if self.state == "sof":
            if b == 0:
                self._sampled_sof(now)
                self.state = "frame"
            elif self.role == "tx":
                self._signal_error("bit_sof", now)
            else:
                self.state = "idle"
                self.role = None
            return
        if self.state == "idle":
            return
        if self.state == "frame":
            self._frame_bit(b, now)

    def _sample_err(self, b: int, now: int) -> None:
        ph, n = self.err_phase
        if ph == "flag":
            n += 1
            self.err_phase = ("flag", n) if n < 6 else ("wait_rec", 0)
            return
        if ph == "wait_rec":
            if b == 1:
                self.err_phase = ("delim", 1)
            else:
                n += 1
                if n > 7:
                    self.errors.append((now, "stuck"))
                self.err_phase = ("wait_rec", n)
            return
        if ph == "delim":
            if b == 0:
                self._signal_error("form_delim", now)
                return
            n += 1
            self.err_phase = ("delim", n) if n < 8 else None
            if n >= 8:
                self.state = "ifs"
                self.ifs = 0
                self._reset_mac()

    def _sof_edge(self, now: int) -> None:
        """Hard sync on a SOF edge (bus idle, or the 3rd intermission bit)."""
        self.state = "sof"
        if self.role != "tx":
            if self.tx_queue:
                self._start_tx()            # a frame is pending: join from ID10 on
            else:
                self.role = "rx"

    def _sampled_sof(self, now: int) -> None:
        self.rxbits = [0]
        self.run, self.lastw = 1, 0
        self.expect_stuff = False
        self.sof_time = now
        if self.role == "tx":
            self.widx = 1

    def _frame_bit(self, b: int, now: int) -> None:
        if self.tail is not None:
            self._tail_bit(b, now)
            return
        if self.role == "tx":
            sent = self.wire[self.widx]
            is_stuff_bit = self.wflags[self.widx]
            self.widx += 1
            if b != sent:
                n = len(self.rxbits)        # destuffed index of this bit
                if sent == 1 and b == 0 and not is_stuff_bit and 1 <= n <= 12:
                    self.role = "rx"        # lost arbitration: receive the winner
                    self.log.append((now, "arb_lost", n))
                else:
                    self._signal_error("bit", now)
                    return
        if self.expect_stuff:
            self.expect_stuff = False
            if b == self.lastw:
                self._signal_error("stuff", now)
                return
            self.run, self.lastw = 1, b
            if self._end_of_crc():
                self._enter_tail(now)
            return
        if b == self.lastw:
            self.run += 1
        else:
            self.run, self.lastw = 1, b
        self.rxbits.append(b)
        if self.run == 5:
            self.expect_stuff = True
        if self._end_of_crc() and not self.expect_stuff:
            self._enter_tail(now)

    def _end_of_crc(self) -> bool:
        bits = self.rxbits
        if len(bits) < 19:
            return False
        rtr = bits[12]
        dlc = int("".join(map(str, bits[15:19])), 2)
        ndata = 0 if rtr else min(dlc, 8) * 8
        return len(bits) == 19 + ndata + 15

    def _enter_tail(self, now: int) -> None:
        self.crc_ok = crc15(self.rxbits) == 0
        self.tail = "crc_delim"
        self.ack_drive = self.role == "rx" and self.crc_ok and self.ack_enabled

    def _tail_bit(self, b: int, now: int) -> None:
        t = self.tail
        if t == "crc_delim":
            if b == 0:
                self._signal_error("form_crcdelim", now)
                return
            self.tail = "ack"
        elif t == "ack":
            if self.role == "tx" and b == 1:
                self._signal_error("ack", now)
                return
            self.ack_drive = False
            self.tail = "ack_delim"
        elif t == "ack_delim":
            if b == 0:
                self._signal_error("form_ackdelim", now)
                return
            if self.role == "rx" and not self.crc_ok:
                self._signal_error("crc", now)
                return
            self.tail = ("eof", 1)
        else:
            _, n = t
            if b == 0:
                if self.role == "rx" and n == 7:
                    self._signal_error("overload", now)
                    return
                self._signal_error("form_eof", now)
                return
            if self.role == "rx" and n == 6:
                self._accept_rx(now)
            if n == 7:
                if self.role == "tx":
                    self.tx_ok.append((now, self.tx_queue.pop(0)))
                    self.log.append((now, "tx_ok", None))
                self.state = "ifs"
                self.ifs = 0
                self._reset_mac()
                return
            self.tail = ("eof", n + 1)

    def _accept_rx(self, now: int) -> None:
        bits = self.rxbits
        ident = int("".join(map(str, bits[1:12])), 2)
        rtr = bits[12]
        dlc = int("".join(map(str, bits[15:19])), 2)
        n = 0 if rtr else min(dlc, 8)
        data = bytes(int("".join(map(str, bits[19 + 8 * i:27 + 8 * i])), 2) for i in range(n))
        self.rx_frames.append(dict(t=now, id=ident, rtr=bool(rtr), dlc=dlc, data=data))
        self.log.append((now, "rx_ok", hex(ident)))

    # ---------------- bit timing (time-quantum level) ----------------
    def tick(self, now: float, bus: int) -> int:
        """Call once per bus cycle with the resolved bus level. Returns
        the level this node drives from now on (0 dominant / 1 recessive)."""
        while now >= self.next_tick:
            self._tq(now, bus)
            self.next_tick += self.tq
        return self.drive

    def _tq(self, now: float, lvl: int) -> None:
        edge = self.prev_lvl == 1 and lvl == 0
        self.prev_lvl = lvl
        idle_like = self.state == "idle" or (self.state == "ifs" and self.ifs == 2)
        if edge and self.state == "integrate":
            self.integ = 0
        if edge and idle_like and self.err_phase is None:
            self._sof_edge(now)             # hard sync: this TQ is SYNC_SEG
            self.tqi = 0
            self.bit_len, self.sp_eff = self.ntq, self.spq
            self.synced = True
            self._bit_start(now)
            self.tqi = 1
            return
        if edge and not self.synced and self.last_sample == 1:
            if self._resync(now, lvl):      # bit restarted here (SYNC_SEG re-entered)
                return
        if self.tqi == 0:
            self._bit_start(now)
        if self.tqi == self.sp_eff:
            self.sample(lvl, now)
            self.synced = False
        self.tqi += 1
        if self.tqi >= self.bit_len:
            self.tqi = 0
            self.bit_len, self.sp_eff = self.ntq, self.spq

    def _resync(self, now: float, lvl: int) -> bool:
        """Resynchronisation (ISO 11898-1 section 8, rules 2a/2b): a
        recessive-to-dominant edge outside SYNC_SEG lengthens PHASE_SEG1
        (edge before the sample point, positive phase error) or shortens
        PHASE_SEG2 (edge after it, negative phase error), by
        min(|phase error|, SJW); a node transmitting dominant ignores a
        late edge (rule 2a's transmitter exception).
        Returns True if the bit was restarted here (the edge itself
        became the new SYNC_SEG; the caller must not process this TQ
        again as a normal bit-start/sample point)."""
        k = self.tqi
        e = 0 if k == 0 else (k if k < self.sp_eff else k - self.bit_len)
        tx_dom = self.drive == 0
        if e > 0 and not tx_dom:
            ext = min(e, self.sjw)
            self.sp_eff = self.spq + ext
            self.bit_len = self.ntq + ext
            self.synced = True
            return False
        if e < 0:
            if -e <= self.sjw:
                self.tqi = 0                # restart the bit here (this TQ is SYNC_SEG)
                self.bit_len, self.sp_eff = self.ntq, self.spq
                self.synced = True
                self._bit_start(now)
                self.tqi = 1
                return True
            self.bit_len = self.bit_len - self.sjw
            self.synced = True
            return False
        self.synced = True                  # e == 0, or e > 0 while sending dominant: no-op
        return False

    def _bit_start(self, now: float) -> None:
        if self.state == "idle" and self.tx_queue and self.role is None and self.err_phase is None:
            self._start_tx()
            self.state = "sof"
            self.drive = 0                  # own SOF
            return
        if self.state == "sof":
            self.drive = 0 if self.role == "tx" else 1
            return
        self.drive = self.next_tx_bit()


class CanBusModel:
    """Wires 0 or more `CanNode` peers into a live `PinBus` as a CAN bus.
    Each bus cycle, the resolved level of `tx_pin` (TEMPO's own TX,
    push-pull -- see fw/examples/can_node.s) is AND'd with every peer's
    current drive to form the bus, which is then presented on `rx_pin`
    (TEMPO's RX). `d_tx`/`d_rx` are a one-cycle-each (by default) emulated
    transceiver propagation delay, on top of the RTL's own 2-flop RX
    synchroniser (ISA 1.4/4.5): with no delay at all a same-cycle
    combinational loop between TEMPO's own TX and RX would be timing-free
    and unrealistic, and resync edges need a defined non-zero loop delay
    to exercise SJW the way a physical bus does."""

    def __init__(self, pinbus, tx_pin: int, rx_pin: int, nodes=(), d_tx: int = 1, d_rx: int = 1):
        self.pinbus = pinbus
        self.tx_pin, self.rx_pin = tx_pin, rx_pin
        self.nodes = list(nodes)
        self.d_tx, self.d_rx = d_tx, d_rx
        self._txhist = [1] * (d_tx + 1)
        self._bushist = [1] * (d_rx + 1)
        self.buslog: list[tuple[int, int]] = []
        self.cycle = 0
        self._task = None
        for n in self.nodes:
            n.drive = 1
        self.pinbus.set_input(rx_pin, 1)

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def run(self) -> None:
        """The per-cycle wired-AND resolve/drive/tick loop. Public so it
        can also be driven directly (no live cocotb scheduler needed)."""
        while True:
            c = await self.pinbus.wait_cycle()
            tx = self.pinbus.resolved(self.tx_pin)
            self._txhist.append(tx)
            bus = self._txhist[-1 - self.d_tx]
            for n in self.nodes:
                bus &= n.drive
            self._bushist.append(bus)
            if not self.buslog or self.buslog[-1][1] != bus:
                self.buslog.append((c, bus))
            rxv = self._bushist[-1 - self.d_rx]
            self.pinbus.set_input(self.rx_pin, rxv)
            for n in self.nodes:
                n.tick(c, bus)
            self.cycle = c
            # keep the trimmed rolling history from growing unbounded
            if len(self._txhist) > 4096:
                self._txhist = self._txhist[-(self.d_tx + 1):]
            if len(self._bushist) > 4096:
                self._bushist = self._bushist[-(self.d_rx + 1):]
