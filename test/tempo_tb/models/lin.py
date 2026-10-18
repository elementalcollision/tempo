"""LIN 2.x peer model: master task (header / response generator), wired-AND bus with a LIN transceiver's
TXD/RXD interface, response decoder with the spec's timing checks, and a reference slave for the expected
outcome of a frame.  Written from the LIN Specification Package Revision 2.2A (LIN Consortium, 2010-12-31),
NOT from TEMPO firmware (docs/spec/VERIFICATION.md section 4): nothing here knows how fw/examples/lin_node.s
works, and none of its design choices (status codes, memory map, measured limits) appear in this file.
Post-freeze addition (2026-10-18): the RTL is unchanged since 42399f0 (2026-09-21).

Clauses used (numbers are those of the 2.2A package):
  2.3.1      frame = header (break, sync, protected identifier) + response (1..8 data bytes, checksum); byte
             field = start 0, 8 data bits LSB first, stop 1; response space and inter-byte spaces are >= 0
  2.3.1.1    break = >= 13 nominal bit times dominant + delimiter >= 1 bit time; a slave uses a break detection
             threshold of 11 dominant LOCAL slave bit times; the delimiter length need not be checked
  2.3.1.2    sync = byte field 0x55; a slave can always detect the break/sync sequence, even while it expects a
             byte field; the sequence aborts the transfer in progress and starts the new frame
  2.3.1.3    protected identifier: ID0..ID5, P0 = ID0^ID1^ID2^ID4, P1 = ~(ID1^ID3^ID4^ID5); 2.8.2 Table 2.4 lists
             all 64 (transcribed in tests/test_lin_model.py)
  2.3.1.5    checksum = inverted 8-bit sum with carry over the data (classic) or PID + data (enhanced);
             identifiers 60 and 61 always classic; 2.8.3 worked example 0x4A,0x55,0x93,0xE5 -> 0xE6
  2.3.2      THeader_Nominal = 34 T, TResponse_Nominal = 10 (N+1) T; the maxima are 1.4 x (tools and tests
             check them, nodes shall not)
  2.5.2.2    frame processor (Figure 2.14): unknown PID or framing error quits; a readback mismatch aborts the
             transmission and is detected no later than the end of the byte field containing it (2.5)
  2.6.2      wake up signal: dominant 250 us .. 5 ms; receivers detect > 150 us
  2.7.4      error_in_response / successful_transfer
  6.3        bit rates 1..20 kbit/s; FTOL_RES_MASTER < 0.5 %, FTOL_RES_SLAVE < 1.5 %, FTOL_UNSYNC < 14 %
             (before synchronisation), FTOL_SYNC < 2 % (after, for every field following the sync field)
  6.4.2      synchronisation: falling edges of 0x55 are 2, 4, 6 and 8 bit times apart
  6.4.3      bit sample window: tEBS = 7/16 T .. tLBS = 10/16 T - tBFS after byte field synchronisation

Conventions: time is in clock cycles (50 MHz in the TEMPO tests; any integer clock works), a bit time `bit`
is a float number of cycles (the master's clock need not divide the cycle), levels are 1 = recessive and
0 = dominant, and the bus is the wired-AND of the master and every slave.  `Wave` is a piecewise-constant
level that is 1 before its first edge.  `LinBusModel` follows tempo_tb.models.can.CanBusModel: it needs only
`resolved(pin)`, `set_input(pin, value)`, `.cycle` and `async wait_cycle()` of its pinbus, so it runs
unchanged on PinBus (cocotb), on the ISS adapters of the tests, and on FakePinBus (plain pytest).
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field

__all__ = [
    "BREAK_BITS", "BREAK_DELIM_BITS", "BREAK_DETECT_BITS", "SYNC_BYTE", "CLK_HZ",
    "FTOL_RES_MASTER", "FTOL_RES_SLAVE", "FTOL_UNSYNC", "FTOL_SYNC", "BAUD_MIN", "BAUD_MAX",
    "WAKE_MIN_S", "WAKE_MAX_S", "WAKE_DETECT_S",
    "parity_bits", "pid", "fid_of", "uses_classic", "checksum", "frame_checksum",
    "t_header_nominal", "t_response_nominal", "t_header_max", "t_response_max", "bit_for_baud",
    "Wave", "and_waves", "force_low", "build_frame", "Built", "Field", "decode_fields",
    "bit_time_deviation", "response_report", "wake_pulses", "LinBusModel", "SlaveRef",
]

CLK_HZ = 50_000_000
BREAK_BITS = 13                 # 2.3.1.1: master break, nominal bit times
BREAK_DELIM_BITS = 1            # 2.3.1.1: break delimiter, at least one nominal bit time
BREAK_DETECT_BITS = 11          # 2.3.1.1: slave break detection threshold, local slave bit times
SYNC_BYTE = 0x55
BAUD_MIN, BAUD_MAX = 1_000, 20_000                  # 6.3: bit rates on the LIN bus
FTOL_RES_MASTER = 0.005         # Table 6.1 Param 1
FTOL_RES_SLAVE = 0.015          # Table 6.1 Param 2
FTOL_UNSYNC = 0.14              # Table 6.1 Param 3: slave bit rate before synchronisation
FTOL_SYNC = 0.02                # Table 6.2 Param 4: slave bit rate relative to the master after synchronisation
WAKE_MIN_S, WAKE_MAX_S, WAKE_DETECT_S = 250e-6, 5e-3, 150e-6    # 2.6.2


# ---------------------------------------------------------------------------------------------------------------------
# Identifiers and checksums (2.3.1.3, 2.3.1.5, 2.8.2, 2.8.3)
# ---------------------------------------------------------------------------------------------------------------------

def parity_bits(fid: int) -> tuple[int, int]:
    """(P0, P1) of a 6-bit frame identifier, equations (1) and (2) of 2.3.1.3."""
    if not 0 <= fid < 64:
        raise ValueError(f"frame identifier {fid} out of range 0..63")
    b = [(fid >> i) & 1 for i in range(6)]
    p0 = b[0] ^ b[1] ^ b[2] ^ b[4]
    p1 = 1 ^ (b[1] ^ b[3] ^ b[4] ^ b[5])
    return p0, p1


def pid(fid: int) -> int:
    """Protected identifier: ID0..ID5 in bits 0..5, P0 in bit 6, P1 in bit 7."""
    p0, p1 = parity_bits(fid)
    return fid | (p0 << 6) | (p1 << 7)


def fid_of(pid_byte: int) -> int | None:
    """The frame identifier of a protected identifier byte, or None when its parity is wrong."""
    fid = pid_byte & 0x3F
    return fid if pid(fid) == (pid_byte & 0xFF) else None


def uses_classic(fid: int) -> bool:
    """2.3.1.5: frame identifiers 60 (0x3C) and 61 (0x3D) shall always use the classic checksum."""
    return fid in (0x3C, 0x3D)


def checksum(data, pid_byte: int | None = None) -> int:
    """Inverted 8-bit sum with carry: "sum all values and subtract 255 every time the sum is >= 256" (2.3.1.5).
    Classic when pid_byte is None, enhanced (PID first) otherwise."""
    s = 0
    for v in ([] if pid_byte is None else [pid_byte & 0xFF]) + [b & 0xFF for b in data]:
        s += v
        if s >= 256:
            s -= 255
    return (~s) & 0xFF


def frame_checksum(fid: int, data, enhanced: bool) -> int:
    """The checksum a conforming node uses for frame `fid` with the given data."""
    use_enh = enhanced and not uses_classic(fid)
    return checksum(data, pid(fid) if use_enh else None)


def t_header_nominal(bit: float) -> float:
    return 34 * bit                                  # (3)


def t_response_nominal(n_data: int, bit: float) -> float:
    return 10 * (n_data + 1) * bit                   # (4)


def t_header_max(bit: float) -> float:
    return 1.4 * t_header_nominal(bit)               # (6)


def t_response_max(n_data: int, bit: float) -> float:
    return 1.4 * t_response_nominal(n_data, bit)     # (7)


def bit_for_baud(baud: float, clk_hz: float = CLK_HZ) -> float:
    return clk_hz / baud


# ---------------------------------------------------------------------------------------------------------------------
# Waveforms
# ---------------------------------------------------------------------------------------------------------------------

class Wave:
    """Piecewise-constant bus level, 1 (recessive) before the first edge.  `edges` = [(cycle, level), ...] with
    strictly increasing cycles and alternating levels (normalised on construction)."""

    def __init__(self, edges=()):
        norm: list[tuple[int, int]] = []
        cur = 1
        for c, lv in sorted(((int(c), 1 if lv else 0) for c, lv in edges), key=lambda e: e[0]):
            if norm and norm[-1][0] == c:                 # two transitions in one cycle: the later one wins
                norm.pop()
                cur = norm[-1][1] if norm else 1
            if lv != cur:
                norm.append((c, lv))
                cur = lv
        self.edges = norm
        self._t = [c for c, _ in norm]

    def level_at(self, c: int) -> int:
        i = bisect.bisect_right(self._t, c)
        return 1 if i == 0 else self.edges[i - 1][1]

    def falls(self, lo: int = -(1 << 62), hi: int = 1 << 62) -> list[int]:
        return [c for c, lv in self.edges if lv == 0 and lo <= c < hi]

    def rises(self, lo: int = -(1 << 62), hi: int = 1 << 62) -> list[int]:
        return [c for c, lv in self.edges if lv == 1 and lo <= c < hi]

    def first_fall_at_or_after(self, c: int) -> int | None:
        i = bisect.bisect_left(self._t, c)
        while i < len(self.edges):
            if self.edges[i][1] == 0:
                return self.edges[i][0]
            i += 1
        return None


def and_waves(*waves: Wave) -> Wave:
    """Wired-AND of waveforms (dominant wins)."""
    cs = sorted({c for w in waves for c, _ in w.edges})
    return Wave([(c, min(w.level_at(c) for w in waves)) for c in cs])


def force_low(wave: Wave, t0: int, t1: int) -> Wave:
    """`wave` with the bus additionally forced dominant on cycles t0 <= c < t1 (a second node, a short)."""
    return and_waves(wave, Wave([(t0, 0), (t1, 1)]))


class _Seq:
    """Float-time level sequence builder: transitions are rounded to whole cycles at the end."""

    def __init__(self, t0: float):
        self.t = float(t0)
        self.pts: list[tuple[float, int]] = []

    def hold(self, level: int, cycles: float) -> None:
        self.pts.append((self.t, 1 if level else 0))
        self.t += cycles

    def wave(self) -> Wave:
        return Wave([(int(p + 0.5) if p >= 0 else -int(-p + 0.5), lv) for p, lv in self.pts])


@dataclass
class Field:
    """One UART byte field as a receiver decodes it from a waveform."""
    value: int
    t_start: int                  # cycle of the falling edge of the start bit
    start_ok: bool
    stop_ok: bool
    bits: list[int] = field(default_factory=list)       # the ten samples: start, d0..d7, stop

    @property
    def ok(self) -> bool:
        return self.start_ok and self.stop_ok


@dataclass
class Built:
    wave: Wave
    marks: dict                  # float cycle times: break_start, break_end, sync_start, sync_end, pid_start,
    #                              pid_end, resp_start (master response), frame_end
    fields: list                 # (name, value, t_start_float, bit_cycles) of every byte field the master drives
    bit: float


def build_frame(t0: float, bit: float, fid: int, *, data=None, enhanced: bool = True, chk: int | None = None,
                chk_xor: int = 0, break_bits: float = BREAK_BITS, delim_bits: float = BREAK_DELIM_BITS,
                sync: int = SYNC_BYTE, sync_gap: float = 0.0, pid_gap: float = 0.0, pid_byte: int | None = None,
                resp_space: float = 1.0, byte_gaps=0.0, stop_err=(), post_sync_scale: float = 1.0,
                sync_shift=(0, 0, 0, 0, 0), no_header: bool = False, window=None, send: int | None = None) -> Built:
    """The master's side of one frame as a `Wave`, starting with the falling edge of the break at cycle t0.

    data=None: a header only (a slave publishes the response, or nobody does).  data=<bytes>: the master task
    also sends the response (data + checksum) after `resp_space` bit times, `byte_gaps` (a float, or one per
    response field after the first) bit times between fields.

    Fault injection, all of them things a real master or a broken node can do:
      chk / chk_xor    override / disturb the checksum;      pid_byte    override the protected identifier
      break_bits, delim_bits   break dominant time and delimiter, in bit times (float)
      sync_gap, pid_gap        space after the sync / after the PID, bit times
      sync             the sync byte value;  sync_shift   cycle offsets of the five falling edges of the sync byte
      send             send only the first `send` response fields (a master that dies, or a header followed
                       by a new break); None = all
      stop_err         response field indices whose stop bit is driven dominant for one bit time
      post_sync_scale  every field after the sync field uses bit time `bit * scale` (the master drifts, or the
                       slave measured the bit time with an error)
      no_header        emit only the response (master response of an earlier header; t0 is the first start bit)
      window           (lo, hi) in bit times: the data bits of the PID and of every response field carry their
                       value only from lo to hi after the bit's start and the opposite level otherwise, so a receiver
                       decodes them right only if it samples inside the window (6.4.3: tEBS = 7/16 T and
                       tLBS = 10/16 T - tBFS); start and stop bits are unwindowed

    A dominant stop bit (`stop_err`) directly followed by a zero-gap field merges with that field's start bit
    and the receiver sees no new falling edge: give such a field a gap of at least one bit time.
    """
    s = _Seq(t0)
    marks: dict = {}
    fields: list = []

    def byte_field(name, value, bit_t, stop=1, shifts=None, win=None):
        t_start = s.t
        fields.append((name, value, t_start, bit_t))
        s.hold(0, bit_t)                                            # start bit
        for i in range(8):
            v = (value >> i) & 1
            if win is None:
                s.hold(v, bit_t)                                    # LSB first
            else:
                lo, hi = win
                s.hold(1 - v, lo * bit_t)
                s.hold(v, (hi - lo) * bit_t)
                s.hold(1 - v, (1 - hi) * bit_t)
        s.hold(stop, bit_t)

    if not no_header:
        marks["break_start"] = s.t
        s.hold(0, break_bits * bit)
        marks["break_end"] = s.t
        s.hold(1, delim_bits * bit)
        marks["sync_start"] = s.t
        if any(sync_shift):
            # the five falling edges of 0x55 (start bit and the 0 data bits 1, 3, 5, 7), each moved by its shift
            base = s.t
            fell = [base + 2 * k * bit + sync_shift[k] for k in range(5)]
            rose = [base + (2 * k + 1) * bit for k in range(5)]
            for k in range(5):
                s.pts.append((fell[k], 0))
                s.pts.append((rose[k], 1))
            s.t = base + 10 * bit
            fields.append(("sync", sync, base, bit))
        else:
            byte_field("sync", sync, bit, shifts=None)
        marks["sync_end"] = s.t
        if sync_gap:
            s.hold(1, sync_gap * bit)
        pbit = bit * post_sync_scale
        marks["pid_start"] = s.t
        byte_field("pid", pid(fid) if pid_byte is None else pid_byte, pbit, win=window)
        marks["pid_end"] = s.t
    else:
        pbit = bit * post_sync_scale
        marks["pid_end"] = s.t
    if data is not None:
        data = bytes(data)
        if pid_gap:
            s.hold(1, pid_gap * bit)
        cs = frame_checksum(fid, data, enhanced) if chk is None else chk
        cs ^= chk_xor
        n = len(data)
        gaps = list(byte_gaps) if isinstance(byte_gaps, (list, tuple)) else [byte_gaps] * n
        gaps = (gaps + [0.0] * n)[:n]
        s.hold(1, resp_space * bit)
        marks["resp_start"] = s.t
        seq = (list(data) + [cs & 0xFF])[:send]
        for k, v in enumerate(seq):
            if k:
                s.hold(1, gaps[k - 1] * bit)
            byte_field("data%d" % k if k < n else "chk", v, pbit, stop=0 if k in stop_err else 1, win=window)
            if k in stop_err:
                s.hold(1, 0)                                         # the dominant stop bit ends; released
        marks["resp_end"] = s.t
    s.hold(1, 0)
    marks["frame_end"] = s.t
    return Built(s.wave(), marks, fields, bit)


def decode_fields(wave: Wave, t_from: float, bit: float, count: int, t_to: float | None = None) -> list[Field]:
    """What a UART receiver synchronised on each start bit sees: byte fields searched from `t_from`, each bit
    sampled at the middle of its nominal bit time `bit` after the falling edge of its start bit (the plain
    receiver of any master; 6.4.3's window is checked separately).  Stops after `count` fields or when no
    falling edge is left before `t_to`."""
    out: list[Field] = []
    t = int(-(-t_from // 1))
    for _ in range(count):
        e = wave.first_fall_at_or_after(t)
        if e is None or (t_to is not None and e >= t_to):
            break
        bits = [wave.level_at(int(e + (k + 0.5) * bit)) for k in range(10)]
        val = sum(bits[1 + i] << i for i in range(8))
        out.append(Field(val, e, bits[0] == 0, bits[9] == 1, bits))
        t = int(e + 9.5 * bit) + 1
    return out


def bit_time_deviation(wave: Wave, t_start: int, bit: float) -> float:
    """Largest |T_measured/T - 1| over the edges of the byte field starting at t_start (the field's own bit time
    as seen on the bus, against the master's `bit`): edge k bit times after the start is expected at k*bit."""
    worst = 0.0
    for c, _ in wave.edges:
        if t_start < c < t_start + 10 * bit:
            k = round((c - t_start) / bit)
            if k >= 1:
                worst = max(worst, abs((c - t_start) / (k * bit) - 1.0))
    return worst


def response_report(wave: Wave, pid_end: float, bit: float, n_data: int, t_to: float | None = None) -> dict:
    """Decode a slave's response from the bus waveform and measure it against 2.3 and 6.3:
    fields, response space and inter-byte spaces (bit times), total response time against TResponse_Maximum,
    bit time deviation of every field against the master's, framing."""
    fl = decode_fields(wave, pid_end - 0.5, bit, n_data + 1, t_to)
    rep = dict(fields=fl, values=[f.value for f in fl], n=len(fl), framing_ok=all(f.ok for f in fl))
    rep["data"] = bytes(f.value for f in fl[:n_data])
    rep["checksum"] = fl[n_data].value if len(fl) > n_data else None
    rep["response_space"] = (fl[0].t_start - pid_end) / bit if fl else None
    rep["gaps"] = [(fl[i].t_start - (fl[i - 1].t_start + 10 * bit)) / bit for i in range(1, len(fl))]
    rep["total"] = ((fl[-1].t_start + 10 * bit) - pid_end) / bit if fl else None
    rep["total_max"] = 1.4 * 10 * (n_data + 1)
    rep["dev"] = max((bit_time_deviation(wave, f.t_start, bit) for f in fl), default=0.0)
    return rep


def wake_pulses(wave: Wave, min_cycles: int = 1) -> list[tuple[int, int]]:
    """Dominant pulses (start cycle, duration in cycles) of at least `min_cycles`, each ended by a rising edge."""
    out = []
    es = wave.edges
    for i, (c, lv) in enumerate(es):
        if lv == 0 and i + 1 < len(es) and es[i + 1][0] - c >= min_cycles:
            out.append((c, es[i + 1][0] - c))
    return out


# ---------------------------------------------------------------------------------------------------------------------
# The bus as a LIN transceiver presents it to a microcontroller (TXD, RXD)
# ---------------------------------------------------------------------------------------------------------------------

class LinBusModel:
    """Wired-AND bus between the master waveform(s) and the chip's TXD, presented on the chip's RXD.  Each cycle
    the resolved level of `tx_pin` (push-pull, recessive = 1) is delayed by `d_tx`, ANDed with the master level
    of the cycle, delayed by `d_rx` and driven onto `rx_pin`: the transceiver's TXD-to-bus and bus-to-RXD delays
    on top of the chip's own 2-flop input synchroniser (a zero-delay loop would be unphysical).  The bus level
    and the chip's TXD level are logged as edge lists.  Run `run()` as the one per-cycle task of the bench."""

    def __init__(self, pinbus, tx_pin: int, rx_pin: int, d_tx: int = 1, d_rx: int = 1):
        self.pinbus = pinbus
        self.tx_pin, self.rx_pin = tx_pin, rx_pin
        self.d_tx, self.d_rx = d_tx, d_rx
        self.master = Wave()
        self._txhist = [1] * (d_tx + 1)
        self._bushist = [1] * (d_rx + 1)
        self.bus_edges: list[tuple[int, int]] = []
        self.tx_edges: list[tuple[int, int]] = []
        self.cycle = 0
        self._task = None
        pinbus.set_input(rx_pin, 1)

    def add(self, wave: Wave) -> None:
        """AND another master waveform into the schedule (frames, a second node's pulse)."""
        self.master = and_waves(self.master, wave)

    def start(self):
        import cocotb                              # only the cocotb benches need it
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def bus_wave(self) -> Wave:
        return Wave(self.bus_edges)

    def tx_wave(self) -> Wave:
        return Wave(self.tx_edges)

    async def run(self) -> None:
        last_bus = last_tx = 1
        while True:
            c = await self.pinbus.wait_cycle()
            tx = self.pinbus.resolved(self.tx_pin)
            if tx != last_tx:
                last_tx = tx
                self.tx_edges.append((c, tx))
            self._txhist.append(tx)
            bus = self._txhist[-1 - self.d_tx] & self.master.level_at(c)
            self._bushist.append(bus)
            if bus != last_bus:
                last_bus = bus
                self.bus_edges.append((c, bus))
            self.pinbus.set_input(self.rx_pin, self._bushist[-1 - self.d_rx])
            self.cycle = c
            if len(self._txhist) > 4096:
                self._txhist = self._txhist[-(self.d_tx + 1):]
            if len(self._bushist) > 4096:
                self._bushist = self._bushist[-(self.d_rx + 1):]


# ---------------------------------------------------------------------------------------------------------------------
# Reference slave: what a conforming slave task does with a frame (2.5.2.2, Figure 2.14)
# ---------------------------------------------------------------------------------------------------------------------

class SlaveRef:
    """The expected outcome of a frame for a slave with a given frame table, from the spec's frame processor.

    table: {frame_id: (n_data, publishes, enhanced)}; buffers: {frame_id: bytes} (what a publisher sends, what a
    subscriber last stored).  Outcomes are the spec's own notions: 'ignored' (unknown PID, or a header whose PID
    parity is wrong), 'rx_ok' / 'tx_ok' (successful_transfer), 'checksum' / 'framing' / 'short' / 'bit_error'
    (error_in_response); 'none' for a subscribed frame nobody answered (neither a success nor an error)."""

    def __init__(self, table: dict, buffers: dict | None = None):
        self.table = dict(table)
        self.buffers = {k: bytes(v) for k, v in (buffers or {}).items()}
        self.successful_transfer = False
        self.error_in_response = False

    def classify(self, pid_byte: int):
        """('ignored', None) or ('rx'|'tx', fid)."""
        fid = fid_of(pid_byte)
        if fid is None or fid not in self.table or self.table[fid][0] == 0:
            return "ignored", None
        return ("tx" if self.table[fid][1] else "rx"), fid

    def _mark(self, outcome: str) -> str:
        if outcome in ("rx_ok", "tx_ok"):
            self.successful_transfer = True
        elif outcome in ("checksum", "framing", "short", "bit_error"):
            self.error_in_response = True
        return outcome

    def tx_response(self, fid: int) -> bytes:
        """The bytes a publisher puts on the bus for `fid`: data then checksum."""
        n, _, enh = self.table[fid]
        data = (self.buffers.get(fid, b"") + bytes(8))[:n]
        return data + bytes([frame_checksum(fid, data, enh)])

    def tx_done(self, fid: int, readback_ok: bool = True) -> str:
        return self._mark("tx_ok" if readback_ok else "bit_error")

    def rx_response(self, fid: int, fields: list[tuple[int, bool]]) -> str:
        """Outcome of a subscribed frame given the (value, framing_ok) of every field the master sent."""
        n, _, enh = self.table[fid]
        if not fields:
            return "none"
        data = []
        for i, (v, ok) in enumerate(fields[:n + 1]):
            if not ok:
                return self._mark("framing")
            if i < n:
                data.append(v)
        if len(fields) < n + 1:
            return self._mark("short")
        if fields[n][0] != frame_checksum(fid, bytes(data), enh):
            return self._mark("checksum")
        self.buffers[fid] = bytes(data)
        return self._mark("rx_ok")
