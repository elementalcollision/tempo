"""I2C peer models, independent of TEMPO firmware
(docs/spec/VERIFICATION.md section 4): open-drain aware, ACK/NACK,
repeated start, byte-addressed register read/write, optional clock
stretching, transaction log, and protocol-violation assertions.

Talks through a `pinbus`-shaped object: `resolved(pin)`, `set_input(pin,
value)` (0 = drive low, None = release -- true open-drain, never drives a
'1'), `cycle`, `async wait_cycle()` -- see tempo_tb/models/uart.py for the
full interface contract.

Register model (`I2cSlaveModel`): after START + (address<<1 | W) + ACK, the
next byte written is the register index (auto-incrementing on further
writes/reads, wrapping mod len(registers)). START + (address<<1 | R)
(including a repeated start) begins shifting out registers[index] (index
still auto-incrementing) until the master NACKs.  `timing=` (opt-in, default
unchanged) attaches an `I2cTimingMonitor`.

UM10204 Rev 7.0 timing (Table 11, in cycles of the 50 MHz clock) and the
peers built on it, for firmware that sits on either side of the bus:

  * `I2cTiming`         the Sm / Fm / Fm+ limits
  * `I2cBus`/`I2cBusView`  wired-AND joiner + journal for several peers on one
                        SCL/SDA pair; the journal makes the timing monitor
                        independent of the order cocotb runs the peer tasks in
  * `I2cTimingMonitor`  passive checker: tLOW, tHIGH, tSU;DAT, tHD;DAT, tVD,
                        tSU;STA, tHD;STA, tSU;STO, tBUF, the SCL period and
                        the smallest margin seen
  * `I2cMasterModel`    controller peer: Sm / Fm / Fm+ phase timing, START /
                        repeated START / STOP, clock stretching honoured,
                        arbitrary transaction lists, phase / jitter knobs
  * `I2cScriptedSlave`  bit-level target driven by a script: NACK injection,
                        per-bit / ACK / address-ACK clock stretching

Not modelled (ideal pads in the ISS and the benches): rise and fall times,
input thresholds and the 50 ns spike filter of Fm / Fm+ inputs.

Pin-bus rules for several peers on one bus: PinBus has one drive slot per
pin, so every peer on a shared bus holds a view from `I2cBus.view()` (peers
drive 0 or release, never a 1).  Run exactly one `I2cBus.run()` task per bus
(`cocotb.start_soon` in RTL tests, the rig's `add` in ISS tests).  Cycle
convention: an event "at cycle k" is the first cycle in which the pad shows
the new value; a peer sees the pad ONE cycle late (its input register) and
its own drive takes effect one cycle after `set_input`.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

import cocotb

__all__ = [
    "I2cSlaveModel",
    "I2cProtocolError",
    "I2cTimingError",
    "I2cStretchTimeout",
    "I2cTiming",
    "I2cBus",
    "I2cBusView",
    "I2cTimingMonitor",
    "I2cRateAwareMonitor",
    "I2cMasterModel",
    "I2cScriptedSlave",
]

CLK_MHZ = 50


def _ceil_cycles(ns: float) -> int:
    return int(-(-ns * CLK_MHZ // 1000))


def _floor_cycles(ns: float) -> int:
    return int(ns * CLK_MHZ // 1000)


class I2cProtocolError(Exception):
    pass


class I2cTimingError(I2cProtocolError):
    def __init__(self, param, cycle, measured, limit, kind="min"):
        self.param, self.cycle, self.measured, self.limit, self.kind = param, cycle, measured, limit, kind
        super().__init__(f"cycle {cycle}: {param} = {measured} cycles, {kind} {limit}")


class I2cStretchTimeout(I2cProtocolError):
    pass


@dataclass(frozen=True)
class I2cTiming:
    """UM10204 rev 7 Table 11 (primary source: https://www.nxp.com/docs/en/user-guide/UM10204.pdf, p. 44), in cycles of the
    50 MHz clock; minima rounded UP, maxima rounded DOWN, so a pass is a pass at any rounding."""
    name: str
    t_low: int          # SCL low, min
    t_high: int         # SCL high, min
    t_su_sta: int       # repeated START set-up (SCL high -> SDA fall), min
    t_hd_sta: int       # (repeated) START hold (SDA fall -> SCL fall), min
    t_su_sto: int       # STOP set-up (SCL high -> SDA rise), min
    t_buf: int          # bus free (STOP -> START), min
    t_su_dat: int       # SDA stable before SCL rise, min
    t_hd_dat: int       # SDA stable after SCL fall, min (0 in every mode)
    t_vd: int           # SCL fall -> SDA valid (tVD;DAT, tVD;ACK), max
    f_max_khz: int      # fSCL max

    @property
    def min_period(self) -> int:
        return -(-CLK_MHZ * 1000 // self.f_max_khz)

    @classmethod
    def sm(cls):
        return cls("Sm", _ceil_cycles(4700), _ceil_cycles(4000), _ceil_cycles(4700), _ceil_cycles(4000),
                   _ceil_cycles(4000), _ceil_cycles(4700), _ceil_cycles(250), 0, _floor_cycles(3450), 100)

    @classmethod
    def fm(cls):
        return cls("Fm", _ceil_cycles(1300), _ceil_cycles(600), _ceil_cycles(600), _ceil_cycles(600),
                   _ceil_cycles(600), _ceil_cycles(1300), _ceil_cycles(100), 0, _floor_cycles(900), 400)

    @classmethod
    def fmplus(cls):
        return cls("Fm+", _ceil_cycles(500), _ceil_cycles(260), _ceil_cycles(260), _ceil_cycles(260),
                   _ceil_cycles(260), _ceil_cycles(500), _ceil_cycles(50), 0, _floor_cycles(450), 1000)

    @classmethod
    def for_khz(cls, khz: int):
        return cls.sm() if khz <= 100 else cls.fm() if khz <= 400 else cls.fmplus()


class I2cBusView:
    """What a peer model holds: PinBus-shaped; set_input is journalled and wire-ANDed with the other peers."""

    def __init__(self, bus, name=""):
        self.bus, self.name = bus, name
        self.cur: dict[int, int | None] = {}
        self.hist: dict[int, list] = {}

    @property
    def cycle(self):
        return self.bus.pinbus.cycle

    def set_input(self, pin, value):
        c = self.bus.pinbus.cycle
        h = self.hist.setdefault(pin, [(-10**9, None)])
        h.append((c + 1, value))
        while len(h) > 6 and h[1][0] <= c:
            h.pop(0)
        self.cur[pin] = value
        self.bus._drive(pin)

    def resolved(self, pin):
        """Peers see the pad ONE CYCLE LATE (their input registers): deterministic, whatever order the tasks run in."""
        return self.bus.seen(pin)

    def watch(self, *pins):
        self.bus.pinbus.watch(*pins)

    async def wait_cycle(self):
        return await self.bus.pinbus.wait_cycle()


class I2cBus:
    """Wired-AND joiner + journal for the peers of one SCL/SDA pair.  `await bus.run()` (one task per bus) samples the pad
    every cycle: it feeds the attached monitors and gives the peers their one-cycle-late view."""

    def __init__(self, pinbus, scl_pin, sda_pin):
        self.pinbus, self.scl, self.sda = pinbus, scl_pin, sda_pin
        self.views: list[I2cBusView] = []
        self.monitors: list = []
        self.levels: dict[int, tuple[int, int]] = {}

    def view(self, name=""):
        v = I2cBusView(self, name)
        self.views.append(v)
        return v

    def _drive(self, pin):
        low = any(v.cur.get(pin) == 0 for v in self.views)
        self.pinbus.set_input(pin, 0 if low else None)

    @property
    def cycle(self):
        return self.pinbus.cycle

    def seen(self, pin):
        lv = self.levels.get(self.pinbus.cycle - 1)
        if lv is None or pin not in (self.scl, self.sda):
            return self.pinbus.resolved(pin)
        return lv[0] if pin == self.scl else lv[1]

    async def run(self):
        pb = self.pinbus
        while True:
            await pb.wait_cycle()
            c = pb.cycle
            lv = (self.level_now(self.scl), self.level_now(self.sda))
            self.levels[c] = lv
            self.levels.pop(c - 4, None)
            for m in self.monitors:
                m.sample(c, lv[0], lv[1])

    def level_now(self, pin):
        """Pad level in the current cycle: the chip's live drive and every peer's journalled drive up to this cycle."""
        val, oe = self.pinbus.get_output(pin)
        if oe and val == 0:
            return 0
        c = self.pinbus.cycle
        for v in self.views:
            for stamp, value in reversed(v.hist.get(pin, ())):
                if stamp <= c:
                    if value == 0:
                        return 0
                    break
        return 1


class I2cTimingMonitor:
    """Passive: one sample per cycle of (SCL, SDA) as resolved on the bus.  `check` selects the rules (default all);
    `errors` is shared with the owning model.  `seen[param]` = [smallest, largest, count] measured, so a test can also
    assert the margin, not only the absence of a violation.  `sample(cycle, scl, sda)` is usable without a bus
    (`bus=None`) for synthetic waveforms."""
    ALL = ("low", "high", "su_dat", "hd_dat", "vd", "su_sta", "hd_sta", "su_sto", "buf", "period", "glitch")

    def __init__(self, bus: "I2cBus", spec: I2cTiming, errors=None, check=None):
        self.bus, self.spec = bus, spec
        if bus is not None:
            bus.monitors.append(self)
        self.errors = errors if errors is not None else []
        self.check = set(self.ALL if check is None else check)
        self.seen: dict[str, list] = {}
        self.t_fall = self.t_rise = self.t_rise_prev = self.t_start = self.t_stop = self.t_sda = None
        self.last_scl = self.last_sda = None
        self.start_hold = False
        self.after_stop = False         # bus idle since the last STOP
        self.own_sda: set[int] = set()  # cycles at which the owning model itself moved SDA (its tVD is not judged)
        self.events: list[tuple[int, str, int]] = []      # (cycle, "SCL"|"SDA", level)

    def _meas(self, name, cyc, value, limit=None, kind="min"):
        s = self.seen.setdefault(name, [value, value, 0])
        s[0], s[1], s[2] = min(s[0], value), max(s[1], value), s[2] + 1
        if limit is not None and name.split(":")[0] in self.check:
            if (kind == "min" and value < limit) or (kind == "max" and value > limit):
                self.errors.append(I2cTimingError(name, cyc, value, limit, kind))

    def sample(self, cyc, scl, sda):
        if self.last_scl is None:
            self.last_scl, self.last_sda = scl, sda
            return
        ds, dd = scl != self.last_scl, sda != self.last_sda
        sp = self.spec
        if ds:
            self.events.append((cyc, "SCL", scl))
        if dd:
            self.events.append((cyc, "SDA", sda))
        if ds and dd:
            if "glitch" in self.check:
                self.errors.append(I2cProtocolError(f"cycle {cyc}: SDA and SCL changed in the same cycle"))
            self.t_sda = None
        elif ds:
            if scl:                                                     # SCL rise
                if self.t_fall is not None:
                    self._meas("low", cyc, cyc - self.t_fall, sp.t_low)
                if self.t_sda is not None and self.t_sda > (self.t_fall or -1):
                    self._meas("su_dat", cyc, cyc - self.t_sda, sp.t_su_dat)
                if self.t_rise is not None and self.t_fall is not None:
                    self._meas("period", cyc, cyc - self.t_rise, sp.min_period)
                self.t_rise_prev, self.t_rise = self.t_rise, cyc
            else:                                                       # SCL fall
                if self.t_rise is not None:
                    self._meas("high", cyc, cyc - self.t_rise, sp.t_high)
                if self.start_hold and self.t_start is not None:
                    self._meas("hd_sta", cyc, cyc - self.t_start, sp.t_hd_sta)
                self.start_hold = False
                self.after_stop = False
                self.t_fall = cyc
                self.t_sda = None
        elif dd:
            if self.last_scl:                                           # SDA moved while SCL high
                if sda == 0:                                            # START
                    if self.after_stop and self.t_stop is not None:
                        self._meas("buf", cyc, cyc - self.t_stop, sp.t_buf)
                    elif self.t_rise is not None:
                        self._meas("su_sta", cyc, cyc - self.t_rise, sp.t_su_sta)
                    self.t_start, self.start_hold, self.after_stop = cyc, True, False
                else:                                                   # STOP
                    if self.t_rise is not None:
                        self._meas("su_sto", cyc, cyc - self.t_rise, sp.t_su_sto)
                    self.t_stop, self.after_stop = cyc, True
            else:                                                       # data change while SCL low
                self.t_sda = cyc
                if self.t_fall is not None:
                    self._meas("hd_dat", cyc, cyc - self.t_fall, sp.t_hd_dat)
                    if sp.t_vd and cyc not in self.own_sda:
                        self._meas("vd", cyc, cyc - self.t_fall, sp.t_vd, "max")
        self.last_scl, self.last_sda = scl, sda


class I2cRateAwareMonitor(I2cTimingMonitor):
    """I2cTimingMonitor for a controller whose rate changes from one bus segment to the next (i2c_master.s takes a rate per
    descriptor).  `specs[k]` is the I2cTiming in force in segment k; segment k runs from the k-th START or repeated START
    (SDA falls while SCL is high) to the next one or to a STOP, and the last spec stays in force after the last START.

    Every measurement is judged against the spec of the segment it falls in.  The four that straddle a boundary must meet the
    STRICTER (larger) of the two segments' minima, the one on either side:
      * tBUF       STOP -> START: the segment the STOP ended and the one the START opens.            seen["buf"]
      * tLOW       the SCL low phase before a repeated START (judged at its rise against the held segment, again at the
                   START against the new one).                                                       seen["low:sr"]
      * tSU;STA    of a repeated START: SCL rise -> SDA fall.                                         seen["su_sta"]
      * tHD;STA    of a repeated START: SDA fall -> SCL fall.                                         seen["hd_sta:sr"]
    A target is mid-transaction at the old rate when a repeated START comes and the next one is addressed at the new rate, so
    both must see a legal START; after a STOP the bus has been idle, so a START after a STOP is held for the NEW rate's tHD;STA
    only (seen["hd_sta"]).  A rule is switched off by leaving it out of `check` (the "low:sr" / "hd_sta:sr" names answer to
    "low" / "hd_sta").  `bounds` = [(segment, "P"|"Sr", measured)] for every boundary seen, in order: "P" = the bus free time of the
    START that opens `segment`, "Sr" = the low phase before it."""

    def __init__(self, bus, specs, errors=None, check=None):
        specs = list(specs)
        super().__init__(bus, specs[0], errors, check)
        self.specs = specs
        self.seg = -1                       # index of the segment in force (-1: before the first START)
        self._xlim: dict[str, int] = {}     # the OTHER side's minima for the boundary measurement(s) still to come
        self._last_low = None
        self.bounds: list[tuple[int, str, int]] = []

    def _meas(self, name, cyc, value, limit=None, kind="min"):
        if name == "low":
            self._last_low = value
        if limit is not None and name in self._xlim:
            limit = max(limit, self._xlim[name])
            if name == "hd_sta":
                name = "hd_sta:sr"
        super()._meas(name, cyc, value, limit, kind)

    def sample(self, cyc, scl, sda):
        start = (self.last_scl is not None and self.last_scl == 1 and scl == 1 and self.last_sda == 1 and sda == 0)
        if not start:
            super().sample(cyc, scl, sda)
            return
        old = self.spec if self.seg >= 0 else None
        gap = cyc - self.t_stop if (self.after_stop and self.t_stop is not None) else None
        repeated = self.seg >= 0 and not self.after_stop
        low = self._last_low
        self.seg += 1
        self.spec = self.specs[min(self.seg, len(self.specs) - 1)]
        self._xlim = {}
        if old is not None and gap is not None:
            self._xlim = {"buf": old.t_buf}
            self.bounds.append((self.seg, "P", gap))
        elif old is not None and repeated:
            self._xlim = {"su_sta": old.t_su_sta, "hd_sta": old.t_hd_sta}
        super().sample(cyc, scl, sda)          # tBUF / tSU;STA against the new spec and the old one
        self._xlim.pop("buf", None)
        self._xlim.pop("su_sta", None)
        if old is not None and repeated and low is not None:
            self._meas("low:sr", cyc, low, self.spec.t_low)        # the old spec judged it at the rise
            self.bounds.append((self.seg, "Sr", low))


class I2cSlaveModel:
    def __init__(
        self,
        pinbus,
        scl_pin: int,
        sda_pin: int,
        address: int,
        registers=None,
        stretch_cycles: int = 0,
        *,
        timing: I2cTiming | None = None,
        timing_check=None,
    ):
        self.pinbus = pinbus
        self.scl, self.sda = scl_pin, sda_pin
        self.address = address & 0x7F
        self.registers = bytearray(registers) if registers is not None else bytearray(256)
        self.stretch_cycles = stretch_cycles

        self.log: list[dict] = []
        self.errors: list[Exception] = []

        # Opt-in UM10204 checking (default: none, behaviour unchanged).  `pinbus` must then be an I2cBus view; the monitor
        # appends to self.errors.  "vd" is not in the default rules: the SDA edges it would time are this model's own.
        self.monitor: I2cTimingMonitor | None = None
        if timing is not None:
            if not isinstance(pinbus, I2cBusView):
                raise TypeError("timing= needs an I2cBus view")
            rules = timing_check or ("low", "high", "su_dat", "hd_dat", "su_sta", "hd_sta", "su_sto", "buf",
                                     "period", "glitch")
            self.monitor = I2cTimingMonitor(pinbus.bus, timing, self.errors, rules)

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
                                reg_idx = ((reg_idx if reg_idx is not None else 0) + 1) % len(self.registers)
                            state = "ACK_DATA_W"
                elif state == "ACK_DATA_R":
                    ack = sda == 0
                    self.log.append({"event": "master_ack" if ack else "master_nack"})
                    state = "DATA_R_LOAD" if ack else "IDLE"
                    if ack:
                        # a current-address read before any pointer write starts at register 0
                        reg_idx = ((reg_idx if reg_idx is not None else 0) + 1) % len(self.registers)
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


# ---------------------------------------------------------------------------------------------------------------------
# The controller peer
# ---------------------------------------------------------------------------------------------------------------------

class I2cMasterModel:
    """Controller (master) peer.  Phase lengths are in cycles of the 50 MHz clock and are what the model DRIVES; `timing`
    (default: the spec for `rate_khz`) is what its monitor CHECKS the bus against (so the target's SDA timing is judged by
    the spec while the model itself can run at its own, possibly out-of-spec, phases for a sweep).

      rate_khz        sets the default phases: period P = 50000/rate; low = max(spec tLOW, 0.56 P); high = P - low
      low, high       override the SCL low / high phase (cycles).  high counts from the cycle SCL is actually high (a
                      stretching target extends the low phase, not this)
      sda_delay       cycles after the SCL fall at which the model changes SDA (default low // 2; must leave the set-up time)
      su_sta, hd_sta, su_sto, buf     condition timings (default: the larger of the spec limit and P // 4; buf: max(spec, low))
      jitter          up to this many extra cycles (seeded) added to every phase: slides the edges across the target's
                      2-clock slot parity
      sample          cycle after the rise at which a read bit is sampled (default high // 2); SDA is sampled again on the
                      last high cycle and a change between the two is an error (a target must not move SDA while SCL is high)

    `view` is an `I2cBus.view()` of the bus the controller drives.  Results: `.log` (start / repeated_start / stop / wbyte /
    rbyte events with their cycles), `.errors` (protocol and timing violations), `.monitor`, `.stretched` (the longest
    stretch of the target, in cycles).
    """

    def __init__(self, view, scl_pin, sda_pin, *, rate_khz=100, timing: I2cTiming | None = None, low=None, high=None,
                 sda_delay=None, su_sta=None, hd_sta=None, su_sto=None, buf=None, jitter=0, seed=0, sample=None,
                 stretch_timeout=200_000, monitor=True, check=None):
        pinbus = view
        self.bus, self.scl, self.sda = view, scl_pin, sda_pin
        self.spec = timing or I2cTiming.for_khz(rate_khz)
        P = max(2, round(CLK_MHZ * 1000 / rate_khz))
        sp = self.spec
        self.low = low if low is not None else max(sp.t_low, round(P * 0.56))
        self.high = high if high is not None else max(1, P - self.low)
        self.sda_delay = sda_delay if sda_delay is not None else self.low // 2
        self.su_sta = su_sta if su_sta is not None else max(sp.t_su_sta, P // 4)
        self.hd_sta = hd_sta if hd_sta is not None else max(sp.t_hd_sta, P // 4)
        self.su_sto = su_sto if su_sto is not None else max(sp.t_su_sto, P // 4)
        self.buf = buf if buf is not None else max(sp.t_buf, self.low)
        self.jitter, self.rng = jitter, random.Random(seed)
        self.sample_off = sample if sample is not None else max(1, self.high // 2)
        self.stretch_timeout = stretch_timeout
        self.errors: list[Exception] = []
        self.log: list[dict] = []
        self.monitor = I2cTimingMonitor(view.bus, sp, self.errors, check) if monitor else None
        self._state = "idle"            # idle | busy (SCL held low inside a transaction)
        self._fall = 0                  # cycle of the last SCL fall we made
        self._t_stop = -10**9
        self.stretched = 0              # cycles the target held SCL low beyond our release (max over the run)
        pinbus.watch(scl_pin, sda_pin)
        pinbus.set_input(scl_pin, None)
        pinbus.set_input(sda_pin, None)

    # -- time -------------------------------------------------------------------------------------------------------
    def _j(self):
        return self.rng.randint(0, self.jitter) if self.jitter else 0

    async def _until(self, cycle):
        while self.bus.cycle < cycle:
            await self.bus.wait_cycle()

    async def idle(self, n):
        await self._until(self.bus.cycle + n)

    def _sda(self, bit):
        if self.monitor:
            self.monitor.own_sda.add(self.bus.cycle + 1)
        self.bus.set_input(self.sda, None if bit else 0)

    async def _release_scl_wait_high(self):
        """Release SCL and wait until it really is high (stretching).  Returns the CALL-cycle domain time of the rise: the
        cycle at which a set_input would have to be made for the pad to change together with it.  A peer sees the pad one
        cycle late and its own drive takes effect one cycle after set_input, so an observed level at cycle c means the
        rise was stamped c - 1, i.e. made by a call at c - 2."""
        self.bus.set_input(self.scl, None)
        k = self.bus.cycle
        n = 0
        while True:
            await self.bus.wait_cycle()
            if self.bus.resolved(self.scl) == 1:
                break
            n += 1
            if n > self.stretch_timeout:
                raise I2cStretchTimeout(f"SCL held low for {n} cycles")
        r = self.bus.cycle - 2
        self.stretched = max(self.stretched, r - k)
        return r

    def _scl_low(self):
        self.bus.set_input(self.scl, 0)
        self._fall = self.bus.cycle

    # -- conditions -------------------------------------------------------------------------------------------------
    async def start(self):
        """START from an idle bus, or a repeated START when a transaction holds SCL low."""
        if self._state == "idle":
            await self._until(self._t_stop + self.buf + self._j())
            self._sda(0)
            s = self.bus.cycle
            await self._until(s + self.hd_sta + self._j())
            self._scl_low()
            self.log.append({"event": "start", "cycle": s})
        else:
            await self._until(self._fall + self.sda_delay)
            self._sda(1)
            await self._until(self._fall + self.low + self._j())
            r = await self._release_scl_wait_high()
            await self._until(r + self.su_sta + self._j())
            self._sda(0)
            s = self.bus.cycle
            await self._until(s + self.hd_sta + self._j())
            self._scl_low()
            self.log.append({"event": "repeated_start", "cycle": s})
        self._state = "busy"

    async def stop(self):
        await self._until(self._fall + self.sda_delay)
        self._sda(0)
        await self._until(self._fall + self.low + self._j())
        r = await self._release_scl_wait_high()
        await self._until(r + self.su_sto + self._j())
        self._sda(1)
        self._t_stop = self.bus.cycle
        self._state = "idle"
        self.log.append({"event": "stop", "cycle": self._t_stop})

    # -- bits and bytes ---------------------------------------------------------------------------------------------
    async def _clock(self, drive_bit):
        """One SCL pulse.  drive_bit: 0/1 = drive that SDA level this bit, None = release SDA (we are reading).
        Returns the sampled SDA level (for a driven bit: what the bus shows)."""
        await self._until(self._fall + self.sda_delay + self._j())
        if drive_bit is not None:
            self._sda(drive_bit)
        else:
            self._sda(1)                                        # release
        await self._until(self._fall + self.low + self._j())
        r = await self._release_scl_wait_high()
        await self._until(r + self.sample_off)
        s1 = self.bus.resolved(self.sda)
        await self._until(r + max(self.sample_off, self.high - 1))
        s2 = self.bus.resolved(self.sda)
        if s1 != s2:
            self.errors.append(I2cProtocolError(
                f"cycle {self.bus.cycle}: SDA moved while SCL was high (data bit): {s1} -> {s2}"))
        await self._until(r + self.high + self._j())
        self._scl_low()
        return s1

    async def write_byte(self, byte):
        """Send a byte; True = ACKed."""
        for i in range(7, -1, -1):
            await self._clock((byte >> i) & 1)
        ack = (await self._clock(None)) == 0
        self.log.append({"event": "wbyte", "value": byte, "ack": ack, "cycle": self.bus.cycle})
        return ack

    async def read_byte(self, ack=True):
        v = 0
        for _ in range(8):
            v = (v << 1) | await self._clock(None)
        await self._clock(0 if ack else 1)
        self.log.append({"event": "rbyte", "value": v, "ack": ack, "cycle": self.bus.cycle})
        return v

    # -- transactions -----------------------------------------------------------------------------------------------
    async def transfer(self, ops, *, stop=True, on_addr_nack="stop"):
        """ops: [("w", addr7, bytes), ("r", addr7, n), ...]; consecutive ops are joined by a repeated START.
        Returns one dict per op: {"addr_ack": bool, "acks": [...]} for a write, {"addr_ack", "data": [...]} for a read.
        A NACKed address ends the transfer with a STOP (on_addr_nack="stop") or goes on with the next op ("continue")."""
        out = []
        for k, op in enumerate(ops):
            kind, addr, arg = op
            await self.start()
            if kind == "w":
                ack = await self.write_byte((addr << 1) | 0)
                res = {"addr_ack": ack, "acks": []}
                if ack:
                    for b in arg:
                        res["acks"].append(await self.write_byte(b))
            else:
                ack = await self.write_byte((addr << 1) | 1)
                res = {"addr_ack": ack, "data": []}
                if ack:
                    for i in range(arg):
                        res["data"].append(await self.read_byte(ack=(i != arg - 1)))
            out.append(res)
            if not ack and on_addr_nack == "stop":
                await self.stop()
                return out
            # on_addr_nack="continue": go on with the next op (repeated START) as if nothing had happened
        if stop:
            await self.stop()
        return out

    async def raw_bits(self, bits):
        """Clock raw bits (driving them) without framing: for a STOP / START in the middle of a byte."""
        for b in bits:
            await self._clock(b)


# ---------------------------------------------------------------------------------------------------------------------
# A scripted target: exact control of ACK / NACK, read data and clock stretching (for master firmware tests)
# ---------------------------------------------------------------------------------------------------------------------

class I2cScriptedSlave:
    """Bit-level target driven by a script instead of a register model.

      address     7-bit address it answers to (others: not acknowledged, bus ignored until the next START)
      acks        ACK pattern for the data bytes the controller WRITES: acks[i] = False NACKs byte i (default: ACK all)
      read_data   bytes returned to controller reads (cycled)
      stretch     {"bit": n, "ack": n, "addr_ack": n}: hold SCL low n cycles after the fall that starts every bit clock /
                  a data byte's ACK clock / the address ACK clock (it is pulled low as soon as the fall is seen, so the
                  stretch adds to the controller's own low phase)
    It never drives a 1 (open drain).  `received` = bytes written to it, `sent` = bytes read from it, `events` the bus log.
    `view` is an `I2cBus.view()` (or any pinbus-shaped object when no other peer shares the pins).
    """

    def __init__(self, view, scl_pin, sda_pin, address, *, acks=None, read_data=(0xA5, 0x5A), stretch=None):
        pinbus = view
        self.bus, self.scl, self.sda = pinbus, scl_pin, sda_pin
        self.address, self.acks, self.read_data = address & 0x7F, acks, list(read_data)
        self.stretch = dict(stretch or {})
        self.received: list[int] = []
        self.sent: list[int] = []
        self.events: list[tuple] = []
        pinbus.watch(scl_pin, sda_pin)
        pinbus.set_input(scl_pin, None)
        pinbus.set_input(sda_pin, None)

    def _load(self):
        b = self.read_data[len(self.sent) % len(self.read_data)]
        self.sent.append(b)
        return [(b >> i) & 1 for i in range(7, -1, -1)]

    async def run(self):
        bus = self.bus
        last_scl = last_sda = 1
        phase = "idle"                  # idle | addr | wdata | rdata
        pi = 0                          # rises seen in the current byte (the next clock is pulse pi; 8 = the ACK clock)
        bits: list[int] = []
        out: list[int] = []
        nw = 0
        ack_now = False
        matched = False
        reading = False
        hold = 0
        while True:
            await bus.wait_cycle()
            if hold:
                hold -= 1
                if hold == 0:
                    bus.set_input(self.scl, None)
                continue
            scl, sda = bus.resolved(self.scl), bus.resolved(self.sda)
            if scl and last_scl and sda != last_sda:                 # START / STOP
                bus.set_input(self.sda, None)
                if sda == 0:
                    phase, pi, bits, nw = "addr", 0, [], 0
                    self.events.append(("start", bus.cycle))
                else:
                    phase = "idle"
                    self.events.append(("stop", bus.cycle))
            elif scl and not last_scl:                               # rising edge = the sample point of pulse pi
                if phase in ("addr", "wdata") and pi < 8:
                    bits.append(sda)
                    if pi == 7:
                        byte = int("".join(map(str, bits)), 2)
                        bits = []
                        if phase == "addr":
                            matched = (byte >> 1) == self.address
                            reading = bool(byte & 1)
                            ack_now = matched
                            self.events.append(("addr", byte, matched, bus.cycle))
                        else:
                            self.received.append(byte)
                            ack_now = self.acks[nw] if self.acks is not None and nw < len(self.acks) else True
                            nw += 1
                            self.events.append(("wbyte", byte, ack_now, bus.cycle))
                elif phase == "rdata" and pi == 8:
                    ack = (sda == 0)
                    self.events.append(("master_ack" if ack else "master_nack", bus.cycle))
                    if ack:
                        out = self._load()
                    else:
                        phase = "idle"
                pi += 1
                if pi == 9:
                    pi = 0
                    if phase == "addr":
                        if matched:
                            phase = "rdata" if reading else "wdata"
                            if reading:
                                out = self._load()
                        else:
                            phase = "idle"
            elif last_scl and not scl:                               # falling edge: drive for the coming pulse pi
                n = 0
                if phase in ("addr", "wdata"):
                    if pi == 8:
                        bus.set_input(self.sda, 0 if ack_now else None)
                        n = self.stretch.get("addr_ack" if phase == "addr" else "ack", 0)
                    else:
                        bus.set_input(self.sda, None)
                        n = self.stretch.get("bit", 0)
                elif phase == "rdata":
                    if pi < 8:
                        b = out[pi]
                        bus.set_input(self.sda, 0 if b == 0 else None)
                        n = self.stretch.get("bit", 0)
                    else:
                        bus.set_input(self.sda, None)
                        n = self.stretch.get("ack", 0)
                if n:
                    bus.set_input(self.scl, 0)
                    hold = n
            last_scl, last_sda = scl, sda
