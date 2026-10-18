"""Peers and references for the UART <-> I2C bridge (fw/examples/uart_i2c_bridge.s), independent of the firmware: written from the
UART and I2C standards and from the command protocol in the firmware header (the contract), never from the firmware's code.
Pure Python (no simulator): the same code judges the ISS bench (test/tempo_tb/tests/test_bridge_iss.py) and the RTL bench
(test/system/test_fw_bridge.py).  Time is in cycles of the 50 MHz clock.

  command builders / reply parser   cmd_write, cmd_read, Reply, parse_replies
  RegRef                            what the replies must be, from the register file of tempo_tb.models.i2c.I2cSlaveModel
  decode_uart                       offline UART 8N1 decoder of a pad's transition list: values, framing, and the deviation of every
                                    bit edge from the ideal grid (gapless frames are resynchronised on every start bit)
  i2c_windows, uart_windows, overlap   activity windows from pad traces, and the time two sets of windows are active at once
  scl_lows, low_before_start, bus_free_times   the SCL low phases, the one before the k-th (repeated) START, and the STOP -> START
                                    bus free times of a pad trace
  su_sta_before, hd_sta_after       tSU;STA (the last SCL rise -> the SDA fall) and tHD;STA (the SDA fall -> the next SCL fall) of the
                                    k-th (repeated) START of a pad trace
  JobTiming                         UM10204 monitors for a controller that changes rate per command (one monitor per spec, a
                                    violation counts only inside a command window run at that spec's rate)
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .i2c import I2cTimingMonitor

__all__ = ["BAUD", "MAXN", "ST_OK", "ST_ANACK", "ST_DNACK", "ST_REJECT", "ST_TIMEOUT", "cmd_write", "cmd_read", "Reply",
           "parse_replies", "RegRef", "Frame", "UartDecoder", "decode_uart", "i2c_starts", "i2c_windows", "scl_lows", "low_before_start",
           "su_sta_before", "hd_sta_after", "bus_free_times", "uart_windows", "overlap", "edges_inside", "JobTiming", "reply_length"]

BAUD = 50_000_000 / 115200                  # 434.03 cycles per UART bit
MAXN = 60
ST_OK, ST_ANACK, ST_DNACK, ST_REJECT, ST_TIMEOUT = 0, 1, 2, 3, 4


# ---------------------------------------------------------------------------------------------------------------------
# The command protocol (firmware header)
# ---------------------------------------------------------------------------------------------------------------------

def cmd_write(addr: int, data=(), *, fast: bool = False, hold: bool = False) -> bytes:
    """'W' / 'w' (hold = no STOP): write `data` to 7-bit `addr`; fast = 400 kHz."""
    return bytes([0x77 if hold else 0x57, (addr & 0x7F) | (0x80 if fast else 0), len(data)]) + bytes(data)


def cmd_read(addr: int, n: int, *, fast: bool = False, hold: bool = False) -> bytes:
    """'R' / 'r' (hold = no STOP): read `n` bytes from 7-bit `addr`; fast = 400 kHz."""
    return bytes([0x72 if hold else 0x52, (addr & 0x7F) | (0x80 if fast else 0), n])


def reply_length(cmd: bytes) -> int:
    """How many bytes the reply to this (well-formed or rejected) command has."""
    c, n = cmd[0], cmd[2]
    kind = c & 0xDF
    if kind == 0x57 and n <= MAXN:
        return 2
    if kind == 0x52 and 1 <= n <= MAXN:
        return n + 2
    return 2                                 # rejected: CMD STATUS


@dataclass
class Reply:
    cmd: int
    status: int
    data: bytes = b""


def parse_replies(stream: bytes, cmds: list[bytes]) -> list[Reply]:
    """Split a reply byte stream by the commands that produced it (the host knows each reply's length from its command)."""
    out, i = [], 0
    for c in cmds:
        n = reply_length(c)
        chunk = stream[i:i + n]
        i += n
        if len(chunk) < n:
            break
        out.append(Reply(chunk[0], chunk[-1], bytes(chunk[1:-1])))
    return out


class RegRef:
    """The expected replies for commands to ONE target backed by the register file of tempo_tb.models.i2c.I2cSlaveModel, whose
    documented behaviour it follows: after the address ACK of a write the pointer is undefined until the first data byte sets it;
    further data bytes are stored at the pointer, which then advances (indices wrap at len(regs)); a read starts at the pointer (0
    if undefined) and the pointer advances after every byte the controller ACKs, so after an n-byte read it is start + n - 1 (it is
    left undefined by a 1-byte read from an undefined pointer); the pointer survives a STOP.  A command to any other address is
    NACKed.  Only the commands of the bridge protocol (CMD ADDR N data) are modelled."""

    def __init__(self, regs: bytearray, address: int):
        self.regs, self.address = bytearray(regs), address
        self.ptr: int | None = None

    def expect(self, cmd: bytes) -> Reply:
        kind, addr, n = cmd[0] & 0xDF, cmd[1] & 0x7F, cmd[2]
        size = len(self.regs)
        if kind == 0x57 and n <= MAXN:
            if addr != self.address:
                return Reply(cmd[0], ST_ANACK)
            self.ptr = None
            for b in cmd[3:3 + n]:
                if self.ptr is None:
                    self.ptr = b
                else:
                    self.regs[self.ptr % size] = b
                    self.ptr = (self.ptr + 1) % size
            return Reply(cmd[0], ST_OK)
        if kind == 0x52 and 1 <= n <= MAXN:
            if addr != self.address:
                return Reply(cmd[0], ST_ANACK, b"\xff" * n)
            start = self.ptr if self.ptr is not None else 0
            data = bytes(self.regs[(start + i) % size] for i in range(n))
            if n >= 2 or self.ptr is not None:
                self.ptr = (start + n - 1) % size
            return Reply(cmd[0], ST_OK, data)
        return Reply(cmd[0], ST_REJECT)


# ---------------------------------------------------------------------------------------------------------------------
# UART 8N1 decoding with edge-timing measurement
# ---------------------------------------------------------------------------------------------------------------------

@dataclass
class Frame:
    start: int
    value: int
    ok: bool                                  # start bit 0 and stop bit 1
    max_dev: float                            # largest distance of a bit edge from the ideal grid (cycles)
    end: float = 0.0                          # start + 10 bit times
    bits: list = field(default_factory=list)


class UartDecoder:
    """Incremental UART 8N1 decoder of a pad's transition list [(cycle, level)] (the line is 1 before the first).  Each frame runs
    from a falling edge for `nbits` bit times; bits are sampled at their centres; the next frame is looked for from the centre of
    the stop bit on, so a frame that follows without a gap is timed from its own start edge.  Every edge inside a frame is
    compared with the nearest multiple of `baud` from the frame's start edge.  `update(events, now)` decodes the frames whose
    stop-bit centre has passed and returns all frames so far."""

    def __init__(self, baud: float = BAUD, nbits: int = 10):
        self.baud, self.nbits = baud, nbits
        self.frames: list[Frame] = []
        self.i = 0

    def update(self, events, now: float = float("inf")) -> list[Frame]:
        baud, nbits, n = self.baud, self.nbits, len(events)
        while self.i < n:
            c0, lv = events[self.i]
            if lv != 0:
                self.i += 1
                continue
            end = c0 + (nbits - 0.5) * baud
            if end > now:
                break
            j = self.i
            edges = []
            while j < n and events[j][0] <= end:
                edges.append(events[j])
                j += 1

            def level_at(t):
                cur = 1
                for c, v in edges:
                    if c <= t:
                        cur = v
                    else:
                        break
                return cur
            bits = [level_at(c0 + (k + 0.5) * baud) for k in range(nbits)]
            value = sum(b << k for k, b in enumerate(bits[1:nbits - 1]))
            dev = 0.0
            for c, _ in edges[1:]:
                off = c - c0
                dev = max(dev, abs(off - round(off / baud) * baud))
            self.frames.append(Frame(c0, value, bits[0] == 0 and bits[-1] == 1, dev, c0 + nbits * baud, bits))
            self.i = j
        return self.frames


def decode_uart(events, baud: float = BAUD, *, nbits: int = 10) -> list[Frame]:
    """All the frames of a complete transition list (see UartDecoder)."""
    return UartDecoder(baud, nbits).update(events)


# ---------------------------------------------------------------------------------------------------------------------
# Activity windows
# ---------------------------------------------------------------------------------------------------------------------

def i2c_windows(trace):
    """[(START cycle, STOP cycle)] from a pad trace [(cycle, "SCL"|"SDA", level)]: SDA falls while SCL is high ... SDA rises
    while SCL is high.  A repeated START inside a transaction does not open a new window."""
    scl = sda = 1
    out, start = [], None
    for c, name, v in trace:
        if name == "SCL":
            scl = v
        else:
            if v != sda and scl == 1:
                if v == 0 and start is None:
                    start = c
                elif v == 1 and start is not None:
                    out.append((start, c))
                    start = None
            sda = v
    if start is not None:
        out.append((start, float("inf")))
    return out


def i2c_starts(trace):
    """Cycles of every START and repeated START (SDA falls while SCL is high), in order."""
    scl = sda = 1
    out = []
    for c, name, v in trace:
        if name == "SCL":
            scl = v
        else:
            if v == 0 and sda == 1 and scl == 1:
                out.append(c)
            sda = v
    return out


def scl_lows(trace):
    """[(fall, rise)] of every SCL low phase on a pad trace [(cycle, name, level)]."""
    out, fall = [], None
    for c, nm, v in trace:
        if nm == "SCL":
            if v == 0:
                fall = c
            elif fall is not None:
                out.append((fall, c))
                fall = None
    return out


def low_before_start(trace, k):
    """The SCL low phase that ends just before the k-th START / repeated START (SDA falls while SCL is high), in clocks."""
    st = i2c_starts(trace)[k]
    return [b - a for a, b in scl_lows(trace) if b < st][-1]


def su_sta_before(trace, k):
    """tSU;STA of the k-th START / repeated START (SDA falls while SCL is high): the last SCL rise before it -> the SDA fall, in clocks."""
    st = i2c_starts(trace)[k]
    return st - [c for c, nm, v in trace if nm == "SCL" and v == 1 and c < st][-1]


def hd_sta_after(trace, k):
    """tHD;STA of the k-th START / repeated START: the SDA fall -> the next SCL fall, in clocks."""
    st = i2c_starts(trace)[k]
    return next(c for c, nm, v in trace if nm == "SCL" and v == 0 and c > st) - st


def bus_free_times(trace):
    """[STOP -> the next START] in clocks, at the pad."""
    scl = sda = 1
    stop, out = None, []
    for c, nm, v in trace:
        if nm == "SCL":
            scl = v
        else:
            if scl == 1 and v != sda:
                if v == 1:
                    stop = c
                elif stop is not None:
                    out.append(c - stop)
                    stop = None
            sda = v
    return out


def uart_windows(frames, bit: float = BAUD, nbits: int = 10):
    return [(f.start, f.start + nbits * bit) for f in frames]


def edges_inside(trace, *window_sets, name: str = "SCL"):
    """(n, total): how many of the `name` edges of a pad trace [(cycle, name, level)] fall inside every one of the window sets
    at once, and how many there are.  The I2C side of "both protocols at once" is counted in clock edges, not in START..STOP
    time: a controller that waits mid-transaction is not using the bus."""
    sets = [_merge(ws) for ws in window_sets]
    idx = [0] * len(sets)
    n = total = 0
    for c, nm, _ in trace:
        if nm != name:
            continue
        total += 1
        ok = True
        for k, ws in enumerate(sets):
            while idx[k] < len(ws) and ws[idx[k]][1] < c:
                idx[k] += 1
            if not (idx[k] < len(ws) and ws[idx[k]][0] <= c <= ws[idx[k]][1]):
                ok = False
                break
        n += ok
    return n, total


def _merge(ws):
    out = []
    for a, b in sorted(ws):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def overlap(*window_sets) -> float:
    """Total time (cycles) during which every given set of windows is active at once."""
    cur = _merge(window_sets[0])
    for ws in window_sets[1:]:
        ws = _merge(ws)
        nxt, i, j = [], 0, 0
        while i < len(cur) and j < len(ws):
            lo, hi = max(cur[i][0], ws[j][0]), min(cur[i][1], ws[j][1])
            if lo < hi:
                nxt.append((lo, hi))
            if cur[i][1] < ws[j][1]:
                i += 1
            else:
                j += 1
        cur = nxt
    return sum(b - a for a, b in cur)


# ---------------------------------------------------------------------------------------------------------------------
# UM10204 timing for a controller whose rate changes per command
# ---------------------------------------------------------------------------------------------------------------------

class JobTiming:
    """One I2cTimingMonitor per spec, each fed every sample of the bus (so each sees the whole waveform).  Command k of the bus
    (the k-th START or repeated START) runs at `specs[rates[k]]`; `violations(rates)` returns the errors the monitor of the
    matching rate reports inside that command's window [START_k, START_k + 1), so a 100 kHz command is judged against Sm and a
    400 kHz command against Fm even when they alternate.  `seen[name]` keeps each monitor's min / max measurements."""

    def __init__(self, bus, specs: dict, check):
        self.errors = {k: [] for k in specs}
        self.mons = {k: I2cTimingMonitor(bus, s, self.errors[k], check) for k, s in specs.items()}
        self.bus = bus

    def trace(self):
        m = next(iter(self.mons.values()))
        return m.events

    def violations(self, rates):
        ev = self.trace()
        starts, scl, sda = [], 1, 1
        for c, name, v in ev:
            if name == "SCL":
                scl = v
            else:
                if v == 0 and sda == 1 and scl == 1:
                    starts.append(c)
                sda = v
        out = []
        for k, errs in self.errors.items():
            for e in errs:
                cyc = getattr(e, "cycle", None)
                if cyc is None:                                           # a glitch error (no cycle): always reported
                    if k == next(iter(self.errors)):
                        out.append(e)
                    continue
                idx = sum(1 for s in starts if s <= cyc) - 1             # which command's window it falls in
                if 0 <= idx < len(rates) and rates[idx] == k:
                    out.append(e)
                elif idx < 0 or idx >= len(rates):
                    out.append(e)                                          # outside any command window: never expected
        return out

    def pad_minima(self, rates):
        """{rate: (min SCL low, min SCL high, min SCL period)} over the commands run at that rate, measured on the pad trace:
        low = fall -> next rise, high = rise -> next fall, period = rise -> next rise (only inside a command's window)."""
        ev = self.trace()
        starts, scl, sda = [], 1, 1
        for c, name, v in ev:
            if name == "SCL":
                scl = v
            else:
                if v == 0 and sda == 1 and scl == 1:
                    starts.append(c)
                sda = v
        res: dict = {}
        t_fall = t_rise = None
        for c, name, v in ev:
            if name != "SCL":
                continue
            idx = sum(1 for s_ in starts if s_ <= c) - 1
            r = rates[idx] if 0 <= idx < len(rates) else None
            m = res.setdefault(r, [10**9] * 3) if r is not None else [10**9] * 3
            if v == 1:
                if t_fall is not None:
                    m[0] = min(m[0], c - t_fall)
                if t_rise is not None and t_fall is not None:
                    m[2] = min(m[2], c - t_rise)
                t_rise = c
            else:
                if t_rise is not None:
                    m[1] = min(m[1], c - t_rise)
                t_fall = c
        return {k: tuple(v) for k, v in res.items()}
