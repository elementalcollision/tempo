"""USB 1.1 low-speed (1.5 Mbit/s) host peer model, independent of TEMPO
firmware (docs/spec/VERIFICATION.md section 4): NRZI encode/decode, bit
stuffing/destuffing, CRC5 (tokens) and CRC16 (data) computed from first
principles (not reused from any firmware-generation helper), SE0/J
end-of-packet framing, and turnaround-time checking against USB 2.0
7.1.18/7.1.19 (2..6.5 bit times from the host's own EOP to the device's).

Every timing knob this model drives is a USB 2.0 quantity, referenced to
bus events observable at the connector, never to anything the device
firmware does:

  * Inter-packet gap (7.1.18.1): every packet -- host or device -- is
    scheduled `gap_bits` bit times after the SE0-to-J transition that ended
    the *previous* packet's EOP, whoever sent it (`_start_after`), not
    after this model's own idle/release point. A real host or hub may
    start its next packet as little as 2 bit times after an EOP; a
    device's own turnaround (its response after a host packet) is checked
    separately (`expect`/`_check_turnaround`) against the same [2, 6.5]
    bit-time window.
  * Host transmit bit rate (7.1.11): `rate_ppm` (+/-2500 = +/-0.25%, the
    full-speed-derived tolerance) scales every host bit boundary,
    including the EOP width.
  * Host EOP (7.1.13.2, Table 7-10 T_DEOP LS source: 1.25..1.5 us):
    `eop_se0_ns` sets the SE0 width, followed by J for one host bit.
  * Keep-alive (7.1.7.6): an LS EOP (SE0 + J) at most once per frame,
    between transactions (`keepalive`).
  * Bus reset (7.1.7.5): SE0 for `cycles`, then J (`bus_reset`).
  * Receive: an edge-resynchronising sampler (mid-bit of the host's own
    clock, resyncing on every data transition -- a DPLL stand-in) decodes
    the device's NRZI, checks its SYNC pattern, destuffs, finds its EOP
    (SE0 for >= 1 bit then J), and checks its PID and CRC16.

Talks through a `pinbus`-shaped object: `resolved(pin)`, `set_input(pin,
value)` (value 0/1 drives, None releases -- true differential handoff, no
weak-pullup reliance during a turnaround), `cycle`, `async wait_cycle()`
-- see tempo_tb/models/uart.py for the interface contract. D- and D+ are
plain `set_input` pins (0..7, uio), so the host and the device never need
to "know" about each other: whichever side calls `set_input` last wins,
exactly like two independent line drivers.

Low speed idle (J) is D- = 1, D+ = 0 (opposite of full speed): this model
drives that whenever it is not transmitting or deliberately turning the
bus around for the device to speak, so idle behaves like the pull-up USB
electrically defines rather than depending on PinBus's generic (and, for
D+, wrong) weak-pullup default.

ImpairedHost (below) is UsbLsHostModel plus a set of *real-bus* impairment
knobs, each tied to a specific USB 2.0 tolerance the device must survive
rather than to anything the firmware does -- this is what lets
test/system/test_fw_usb.py and the ISS-level acceptance sweep regress the
robustness-round fixes (docs/USB_BRINGUP.md) instead of only ever driving
an idealised bus:

  sop        first J->K (SOP) edge displacement, + = later.       T_LSOP +/-60 ns (Table 7-11)
  jk, kj     fixed extra delay of every J->K / K->J edge (incl.   consecutive-transition jitter
             the SOP)                                             |jk-kj| <= T_DJR1 75 ns (Table 7-10)
  jit        random per-edge displacement, uniform [-jit, jit]    paired jitter 2*jit <= T_DJR2 45 ns
             (seeded), every edge including the SOP
  eop_delay  SE0 start delayed (the last bit stretched, i.e.      T_LEOPD 0..200 ns (Table 7-11),
             "dribble")                                           7.1.9.1 / Figure 7-33
  se0        SE0 width at the receiver (overrides eop_se0_ns)     T_LEOPT 1.25-1.5 us source,
                                                                   T_LHESK +/-300 ns, T_LEOPR 670 ns
  dp_skew    D+ edges lag (+) / lead (-) D- edges                 T_LST <= 210 ns (7.1.4.1)
  glitch     (offset, width, dm, dp): drive (dm, dp) for `width`  7.1.4.1 (single-ended receivers,
             cycles at `offset` after the SE0->J before each      slow T_LR/T_LF edges, hysteresis
             host packet (host or device EOP reference)           only recommended)
  sync_glitch (offset, width, dm, dp): one-shot, applies to the   7.1.4.1, same tolerance as `glitch`
             very next transmitted packet only -- overlay (dm,    but INSIDE a genuine packet (e.g.
             dp) for `width` cycles at `offset` after that        its own SYNC field) instead of on
             packet's own SOP (t_start), while it is actually     the idle line between packets --
             being sent, then restore the packet's own real       real noise does not know a SYNC
             level (computed from its own bit pattern) and        field from an idle line, and a
             continue transmitting; cleared after one use whether device that only sees the
             or not the offset/width fit inside the packet body   between-packet case is untested
             (before its own SE0)                                 against this
  hs_fault   {n: 'drop'|'corrupt'}: the n-th host handshake is    8.6.4, 8.5.3.3
             not sent / sent with a bad PID check nibble
  miss_dev_hs {n}: the host ignores the n-th device handshake it  8.6.4, Table 8-6
             receives (as if it had been corrupted/lost) and
             retries the transaction

All knob values are in 50 MHz cycles (20 ns) except `rate_ppm` and
`eop_se0_ns`/`ka_se0`, inherited unchanged from UsbLsHostModel.
`control_read_r`/`control_write_nd_r` compose the impaired primitives into
full control transfers with a host retry policy (USB 2.0 10.2.6: a
transaction is retried up to `max_errors` - 1 times before the transfer is
retired), mirroring `control_read`/`control_write_no_data` but tolerant of
a lost/corrupted device handshake or a lost/corrupted host handshake.
"""

from __future__ import annotations

import random

__all__ = [
    "UsbLsHostModel",
    "UsbProtocolError",
    "ImpairedHost",
    "crc5_usb",
    "crc16_usb",
    "bit_stuff",
]

BITPER = 8533  # 24.8 fixed point, 33.332 cycles/bit -- the same SPER value
                # fw/examples/usb_ls_device.s uses for its own TX/RX bit
                # grid (tools/tempo/usb_pktgen.py's packet-record timing
                # is built from this, not from the host model below).

CLK_HZ = 50_000_000
NOM_BIT = CLK_HZ / 1_500_000           # 33.333.. cycles per nominal LS bit:
                                        # the host model's own, independent
                                        # bit-time reference (see this
                                        # file's module docstring) -- not
                                        # BITPER, which is a firmware value.
TA_MIN, TA_MAX = 2.0, 6.5              # device response turnaround, bit times
                                        # (USB 2.0 7.1.18.1), measured in
                                        # *nominal* bit times (a fixed real-
                                        # time window), not the host's own
                                        # rate_ppm-adjusted clock.
BUS_TIMEOUT_BITS = 18                  # 7.1.19.1 (16..18 bit times): expect()'s
                                        # default "device is silent" timeout.

# control_read's/control_write_no_data's IN-token NAK-retry loops: this
# firmware's own design NAKs an IN token exactly once per SEQINDEX before
# answering with real data (fw/examples/usb_ls_device.s, td_in's NAK-
# then-retry note), so this is a generous multiple of that, not a tight
# bound -- it exists so a device that NAKs forever fails with one clear,
# named error instead of the caller looping until the test's own outer
# timeout fires.
MAX_NAK_RETRIES = 16


class UsbProtocolError(Exception):
    pass


# ---------------------------------------------------------------------
# CRC (independent, parametrized reflected-CRC implementation; verified
# against the CRC catalogue's check values for CRC-5/USB and CRC-16/USB,
# and against the well known SETUP-addr0/ep0 (bytes 00 10) and
# GET_DESCRIPTOR (CRC bytes DD 94) reference vectors -- see this file's
# module docstring for provenance, not reused from any generator script).
# ---------------------------------------------------------------------

def _crc_reflected(bits_lsb_first, width, poly, init, xorout):
    rpoly = 0
    for i in range(width):
        if (poly >> i) & 1:
            rpoly |= 1 << (width - 1 - i)
    reg = init
    for bit in bits_lsb_first:
        lsb = reg & 1
        reg >>= 1
        if lsb ^ bit:
            reg ^= rpoly
    return (reg & ((1 << width) - 1)) ^ xorout


def _bits_of_byte(b):
    return [(b >> i) & 1 for i in range(8)]


def _bytes_to_bits(data):
    bits = []
    for b in data:
        bits.extend(_bits_of_byte(b))
    return bits


def crc5_usb(bits11):
    return _crc_reflected(bits11, 5, 0x05, 0x1F, 0x1F)


def crc16_usb(data_bytes):
    return _crc_reflected(_bytes_to_bits(data_bytes), 16, 0x8005, 0xFFFF, 0xFFFF)


# ---------------------------------------------------------------------
# PIDs and bit stuffing
# ---------------------------------------------------------------------

PID_NIBBLE = dict(
    OUT=0x1, IN=0x9, SOF=0x5, SETUP=0xD,
    DATA0=0x3, DATA1=0xB,
    ACK=0x2, NAK=0xA, STALL=0xE,
)
PID_BYTE = {name: ((~n) & 0xF) << 4 | n for name, n in PID_NIBBLE.items()}
PID_NAME_BY_BYTE = {v: k for k, v in PID_BYTE.items()}


def pid_valid(byte):
    """A PID byte is well formed iff its high nibble is the low nibble's
    one's complement; a corrupted PID commonly fails this."""
    return (byte >> 4) == ((~byte) & 0xF)


def bit_stuff(bits):
    """Insert a 0 after every run of six consecutive 1 bits (USB 2.0
    7.1.9), starting the run count fresh (SYNC itself is never stuffed
    and is not part of `bits` here)."""
    out = []
    run = 0
    for b in bits:
        out.append(b)
        if b == 1:
            run += 1
            if run == 6:
                out.append(0)
                run = 0
        else:
            run = 0
    return out


def _sync_bits():
    return _bits_of_byte(0x80)  # 0,0,0,0,0,0,0,1 -- KJKJKJKK in NRZI


def build_token_bits(pid_name, addr, ep):
    bits11 = [(addr >> i) & 1 for i in range(7)] + [(ep >> i) & 1 for i in range(4)]
    c5 = crc5_usb(bits11)
    body = _bits_of_byte(PID_BYTE[pid_name]) + bits11 + [(c5 >> i) & 1 for i in range(5)]
    return _sync_bits() + bit_stuff(body)


def build_data_bits(pid_name, payload):
    crc = crc16_usb(payload)
    body = _bits_of_byte(PID_BYTE[pid_name])
    for b in payload:
        body += _bits_of_byte(b)
    body += [(crc >> i) & 1 for i in range(16)]
    return _sync_bits() + bit_stuff(body)


def build_handshake_bits(pid_name):
    return _sync_bits() + _bits_of_byte(PID_BYTE[pid_name])  # never needs stuffing


class UsbLsHostModel:
    """Drives/observes D-/D+ as an independent USB 1.1 low-speed host.

    Every device transaction this model can perform (`token`, `data`,
    `handshake`, `keepalive`) is a single primitive, scheduled `gap_bits`
    bit times after the last SE0-to-J transition seen on the bus (this
    file's module docstring); `control_read`/`control_write_no_data`
    compose them into full 3-stage control transfers from a gap-profile
    dict `g` (see their own docstrings), checking every CRC, the stuffing
    rule, NRZI, SE0/EOP timing, DATA0/DATA1 toggling and device turnaround
    on the way, and raising `UsbProtocolError` (collected in `self.errors`,
    not raised, so a test can keep going and assert on the list) for
    anything a compliant device must never do.
    """

    def __init__(self, pinbus, dminus: int = 0, dplus: int = 1, *,
                 rate_ppm: float = 0.0, eop_se0_ns: float = 1333.3, log=None):
        self.pinbus = pinbus
        self.dm, self.dp = dminus, dplus
        self.period = NOM_BIT / (1.0 + rate_ppm * 1e-6)  # this host's own bit time, cycles
        self.eop_se0 = round(eop_se0_ns * CLK_HZ / 1e9)
        self.errors: list[Exception] = []
        self.log: list[tuple] = log if log is not None else []
        self.t_se0j: int | None = None   # cycle of the last SE0->J on the bus (any sender)
        self.last: str | None = None     # who sent it: "host" / "dev" / "ka" / "reset"
        self.silent = False              # the last expect() timed out
        self.gaps: list[tuple[str, int]] = []          # (situation, measured gap cycles)
        self.turnarounds: list[float] = []              # device response turnarounds, bit times
        self.once: float | None = None   # one-shot gap override for the next token
        self.pinbus.watch(dminus, dplus)
        self._drive_j()

    # ------------------------------------------------------------------
    # low level line control
    # ------------------------------------------------------------------
    def _drive_j(self):
        self.pinbus.set_input(self.dm, 1)
        self.pinbus.set_input(self.dp, 0)

    def _drive(self, dm, dp):
        self.pinbus.set_input(self.dm, dm)
        self.pinbus.set_input(self.dp, dp)

    def _release(self):
        self.pinbus.set_input(self.dm, None)
        self.pinbus.set_input(self.dp, None)

    async def _advance_to(self, target: int) -> None:
        while self.pinbus.cycle < target:
            await self.pinbus.wait_cycle()

    def _bits_to_cycles(self, bits: float) -> int:
        return round(bits * self.period)

    # ------------------------------------------------------------------
    # inter-packet gap scheduling (this file's module docstring)
    # ------------------------------------------------------------------
    def _start_after(self, gap_bits: float, situation: str | None) -> int:
        """Cycle at which the next packet's J-to-K must be driven:
        `gap_bits` of this host's own clock after the last SE0-to-J
        transition seen on the bus (by either side). Records the gap
        actually realised (`self.gaps`) for measurement/reporting."""
        now = self.pinbus.cycle + 1
        if self.t_se0j is None:
            return now
        t = self.t_se0j + self._bits_to_cycles(gap_bits)
        if t < now:
            # the caller already spent longer than the requested gap (a
            # device timeout, a host-side register read between packets):
            # start now and record the actual (larger) gap.
            t = now
        if situation is not None:
            self.gaps.append((situation, t - self.t_se0j))
        return t

    # ------------------------------------------------------------------
    # transmit
    # ------------------------------------------------------------------
    async def _send(self, logical_bits, t_start: int, *, release_after: bool = True) -> None:
        """Drive SYNC+packet bits (NRZI, level K on a 0) from `t_start` at
        this host's own bit rate, then EOP: SE0 for `self.eop_se0` cycles,
        J for one host bit, then release (or keep driving J as idle)."""
        self._drive_j()
        level = 1
        n = len(logical_bits)
        for k in range(n):
            if logical_bits[k] == 0:
                level ^= 1
            await self._advance_to(t_start + self._bits_to_cycles(k))
            self._drive(level, 1 - level)
        t_se0 = t_start + self._bits_to_cycles(n)
        await self._advance_to(t_se0)
        self._drive(0, 0)
        t_j = t_se0 + self.eop_se0
        await self._advance_to(t_j)
        self._drive_j()
        self.t_se0j = t_j
        self.last = "host"
        await self._advance_to(t_j + self._bits_to_cycles(1))
        if release_after:
            self._release()

    async def token(self, pid_name: str, addr: int, ep: int, gap_bits: float,
                     situation: str | None = None, *, release: bool = True, bits=None) -> None:
        t = self._start_after(gap_bits, situation or f"{self.last}->token")
        await self._send(bits or build_token_bits(pid_name, addr, ep), t, release_after=release)
        self.log.append(("tx", pid_name, addr, ep))

    async def data(self, pid_name: str, payload: bytes, gap_bits: float,
                    situation: str = "token->data", *, release: bool = True, bits=None) -> None:
        t = self._start_after(gap_bits, situation)
        await self._send(bits or build_data_bits(pid_name, bytes(payload)), t, release_after=release)
        self.log.append(("tx", pid_name, bytes(payload)))

    async def handshake(self, pid_name: str, gap_bits: float,
                         situation: str = "dev data->host hs", *, release: bool = False) -> None:
        t = self._start_after(gap_bits, situation)
        await self._send(build_handshake_bits(pid_name), t, release_after=release)
        self.log.append(("tx", pid_name))

    async def tx_corrupted_crc16(self, pid_name: str, payload: bytes, gap_bits: float,
                                  situation: str = "token->data") -> None:
        """Negative-test helper: a DATA packet whose CRC16 field is
        deliberately wrong (bit 0 of the residual flipped), scheduled like
        any other `data()` call."""
        crc = crc16_usb(bytes(payload)) ^ 0x0001
        body = _bits_of_byte(PID_BYTE[pid_name])
        for b in payload:
            body += _bits_of_byte(b)
        body += [(crc >> i) & 1 for i in range(16)]
        t = self._start_after(gap_bits, situation)
        await self._send(_sync_bits() + bit_stuff(body), t)
        self.log.append(("tx_bad_crc16", pid_name))

    async def tx_stuffing_violation(self, pid_name: str, addr: int, ep: int,
                                     gap_bits: float, situation: str | None = None) -> None:
        """Negative-test helper: a token whose mandatory stuff bit (after
        six consecutive 1s) is replaced by an illegal 1, ended with EOP
        immediately -- exercises the device's destuffing error path
        without depending on how many bits follow."""
        bits11 = [(addr >> i) & 1 for i in range(7)] + [(ep >> i) & 1 for i in range(4)]
        c5 = crc5_usb(bits11)
        body = _bits_of_byte(PID_BYTE[pid_name]) + bits11 + [(c5 >> i) & 1 for i in range(5)]
        stuffed = bit_stuff(body)
        run, stuff_pos = 0, None
        for i, b in enumerate(body):
            if run == 6:
                stuff_pos = i
                break
            run = run + 1 if b == 1 else 0
        assert stuff_pos is not None, "addr/ep chosen for this test must force a stuff bit"
        stuffed[stuff_pos] = 1
        t = self._start_after(gap_bits, situation or f"{self.last}->token")
        await self._send(_sync_bits() + stuffed, t)
        self.log.append(("tx_stuffing_violation", pid_name))

    async def keepalive(self, gap_bits: float) -> None:
        """LS keep-alive (7.1.7.6): an EOP -- SE0 then J -- `gap_bits`
        after the last SE0-to-J on the bus."""
        t = self._start_after(gap_bits, "->keepalive")
        await self._advance_to(t)
        self._drive(0, 0)
        await self._advance_to(t + self.eop_se0)
        self._drive_j()
        self.t_se0j = t + self.eop_se0
        self.last = "ka"
        self.log.append(("tx", "KEEPALIVE"))

    async def bus_reset(self, cycles: int = 5000, gap_bits: float = 4.0) -> None:
        """Drive SE0 for `cycles` then release to J (USB 2.0 7.1.7.5),
        `gap_bits` after the last SE0-to-J on the bus (default: a real
        reset always starts from a bus that has been idle a while, so a
        generous 4-bit-time gap rather than the 2-bit-time transaction
        floor). The simulation default (a few thousand cycles = ~100 us)
        stands in for the spec's 10 ms; the device only needs to see a
        sustained SE0 to recognise it as a reset rather than an EOP."""
        t = self._start_after(gap_bits, "->reset")
        await self._advance_to(t)
        self._drive(0, 0)
        await self._advance_to(t + cycles)
        self._drive_j()
        self.t_se0j = t + cycles
        self.last = "reset"
        self.log.append(("tx", "RESET"))

    async def idle_bits(self, bits: float) -> None:
        """Hold J for `bits` bit times (a plain inter-transaction gap with
        nothing scheduled off it)."""
        self._drive_j()
        await self._advance_to(self.pinbus.cycle + self._bits_to_cycles(bits))

    # ------------------------------------------------------------------
    # receive
    # ------------------------------------------------------------------
    async def _receive(self, timeout_cycles: int):
        """Wait for a device packet (J-to-K on D-), decode it with a
        resynchronising mid-bit sampler (this file's module docstring),
        and return (pid_byte_or_None, payload_bytes, meta). meta carries
        `sync_edge` (the J-to-K that started SYNC) and `se0j` (the SE0-to-J
        that ended the device's own EOP) for the turnaround check and for
        chaining the next packet's own gap."""
        pb = self.pinbus
        deadline = pb.cycle + timeout_cycles
        prev = pb.resolved(self.dm)
        while True:
            await pb.wait_cycle()
            dm = pb.resolved(self.dm)
            if prev == 1 and dm == 0:
                edge = pb.cycle
                break
            prev = dm
            if pb.cycle >= deadline:
                return None, b"", dict(sync_edge=None)
        half = self.period / 2
        t_ref, nb = edge, 0
        next_s = t_ref + half
        last = 0
        raw = []
        se0_start = None
        se0j = None
        while True:
            await pb.wait_cycle()
            c = pb.cycle
            dm, dp = pb.resolved(self.dm), pb.resolved(self.dp)
            if dm == 0 and dp == 0:
                if se0_start is None:
                    se0_start = c
            elif se0_start is not None:
                if dm == 1 and dp == 0 and (c - se0_start) >= 0.5 * self.period:
                    se0j = c
                    break
                se0_start = None
            if se0_start is None and dm != last and (dm, dp) in ((0, 1), (1, 0)):
                t_ref = c                  # resync on every data transition
                next_s = t_ref + half
                last = dm
            if c >= next_s and se0_start is None:
                raw.append(dm)
                next_s += self.period
            if len(raw) > 1200:
                self.errors.append(UsbProtocolError("device packet never ended"))
                return None, b"", dict(sync_edge=edge)
        # NRZI decode (idle J = 1 before bit 0), SYNC check, destuff
        bits, prevl = [], 1
        for lv in raw:
            bits.append(1 if lv == prevl else 0)
            prevl = lv
        meta = dict(sync_edge=edge, se0_start=se0_start, se0j=se0j)
        if bits[:8] != [0, 0, 0, 0, 0, 0, 0, 1]:
            self.errors.append(UsbProtocolError(f"bad SYNC {bits[:8]} at {edge}"))
            self.t_se0j, self.last = se0j, "dev"
            return None, b"", meta
        out, run = [], 0
        for b in bits[8:]:
            if run == 6:
                if b != 0:
                    self.errors.append(UsbProtocolError(f"stuffing violation in device packet at {edge}"))
                run = 0
                continue
            out.append(b)
            run = run + 1 if b else 0
        if len(out) % 8:
            self.errors.append(UsbProtocolError(f"device packet not byte aligned ({len(out)} bits)"))
        data = bytes(sum(out[i * 8 + j] << j for j in range(8)) for i in range(len(out) // 8))
        self.t_se0j = se0j
        self.last = "dev"
        if not data:
            return None, b"", meta
        return data[0], data[1:], meta

    def _check_turnaround(self, t_ref, sync_edge) -> None:
        """USB 2.0 7.1.18.1: the device's turnaround is measured from the
        end of our own EOP (`t_ref` -- `self.t_se0j` at the time `expect()`
        was called, which is always our own last SE0-to-J: every real call
        site invokes `expect()` right after a `token`/`data`/`handshake`
        of its own, which sets `self.t_se0j` before returning) to the
        START of the device's response SYNC (`sync_edge`), in *nominal*
        bit times (NOM_BIT) -- the spec's window is a fixed real-time
        interval, not scaled by this host's own rate_ppm."""
        if t_ref is None or sync_edge is None:
            return
        ta = (sync_edge - t_ref) / NOM_BIT
        self.turnarounds.append(ta)
        if not (TA_MIN <= ta <= TA_MAX):
            self.errors.append(UsbProtocolError(
                f"device turnaround {ta:.2f} bit times outside [2, 6.5] (USB 2.0 7.1.18.1)"))

    async def expect(self, *, timeout_bits: int = BUS_TIMEOUT_BITS + 2):
        """Release the bus and wait for the device's next packet
        (handshake or DATA), checking turnaround, PID and CRC16 on the
        way. Returns a dict: {"pid": name, "payload": bytes, "crc_ok":
        bool} or {"pid": None} if `timeout_bits` (nominal bit times from
        our own last EOP) elapses with no device response -- used by
        negative tests, and by default so a broken or silent device fails
        one `expect()` call quickly instead of hanging every caller."""
        self._release()
        t_ref = self.t_se0j
        timeout = (t_ref + round(timeout_bits * NOM_BIT) - self.pinbus.cycle) if t_ref else 2000
        pid, payload, meta = await self._receive(max(timeout, 1))
        self.silent = meta.get("sync_edge") is None
        self._check_turnaround(t_ref, meta.get("sync_edge"))
        if meta.get("se0j") is not None:
            # the device still drives J for one bit after its own EOP;
            # match that (no contention -- same level) so idle behaves
            # like the bus's own pull-up would once it lets go.
            self._drive_j()
        if pid is None:
            return {"pid": None}
        if not pid_valid(pid):
            self.errors.append(UsbProtocolError(f"malformed PID byte 0x{pid:02x}"))
            return {"pid": None, "raw_pid": pid}
        name = PID_NAME_BY_BYTE.get(pid, f"0x{pid:02x}")
        result = {"pid": name}
        if name in ("DATA0", "DATA1"):
            if len(payload) < 2:
                self.errors.append(UsbProtocolError("DATA packet shorter than its CRC16 field"))
                result["crc_ok"] = False
                result["payload"] = b""
            else:
                data, crc_lo, crc_hi = payload[:-2], payload[-2], payload[-1]
                received = crc_lo | (crc_hi << 8)
                computed = crc16_usb(data)
                result["crc_ok"] = received == computed
                result["payload"] = data
                if not result["crc_ok"]:
                    self.errors.append(UsbProtocolError(
                        f"CRC16 mismatch: got 0x{received:04x}, computed 0x{computed:04x}"))
        self.log.append(("rx", name))
        return result

    # ------------------------------------------------------------------
    # full control transfers
    # ------------------------------------------------------------------
    def _tok_gap(self, g: dict) -> float:
        if self.once is not None:
            v, self.once = self.once, None
            return v
        if self.last == "ka":
            return g["ka"]
        return g["next_dev"] if self.last == "dev" else g["next_host"]

    async def _pre_token(self, g: dict) -> None:
        """Insert a keep-alive before the next token when the gap profile
        asks for one (`g["ka"]` not None) and this isn't the very first
        packet of a one-shot-gap sequence (`self.once`, e.g. right after a
        reset)."""
        if self.once is None and g.get("ka") is not None:
            await self.keepalive(g["ka_pre"] if self.last == "dev" else g.get("ka_pre_host", g["ka_pre"]))

    async def control_read(self, addr, ep, bmRequestType, bRequest, wValue, wIndex, wLength, g: dict):
        """SETUP + IN* + status OUT, returning the collected data bytes
        (possibly shorter than wLength if the device sent less) and the
        list of handshake/DATA PIDs seen (for the caller to assert on
        toggling and on the device's NAK-then-retry behaviour).

        `g` is a gap profile (bit times): `tok_data` (token->data),
        `hs` (device DATA EOP -> our handshake, spec range 2..7.5),
        `next_host`/`next_dev` (gap before the next token, keyed on who
        sent the previous packet), and optionally `ka`/`ka_pre` (a
        keep-alive inserted before each token, and its own lead-in gap) --
        see this file's module docstring and `_start_after`."""
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, wLength & 0xFF, (wLength >> 8) & 0xFF])
        await self._pre_token(g)
        await self.token("SETUP", addr, ep, self._tok_gap(g), release=False)
        await self.data("DATA0", setup, g["tok_data"])
        hs = await self.expect()
        if hs["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"SETUP not ACKed (got {hs['pid']})"))
            return b"", []
        collected = bytearray()
        toggle = "DATA1"
        pids_seen = []
        nak_retries = 0
        while len(collected) < wLength:
            await self._pre_token(g)
            await self.token("IN", addr, ep, self._tok_gap(g))
            resp = await self.expect()
            pids_seen.append(resp["pid"])
            if resp["pid"] == "NAK":
                nak_retries += 1
                if nak_retries > MAX_NAK_RETRIES:
                    self.errors.append(UsbProtocolError(
                        f"IN token NAKed {nak_retries} times in a row (limit "
                        f"{MAX_NAK_RETRIES}) waiting for data at SEQINDEX "
                        f"{len(pids_seen)}"))
                    return bytes(collected), pids_seen
                continue
            nak_retries = 0
            if resp["pid"] == "STALL":
                return bytes(collected), pids_seen
            if resp["pid"] not in ("DATA0", "DATA1"):
                self.errors.append(UsbProtocolError(f"unexpected IN response {resp['pid']}"))
                return bytes(collected), pids_seen
            if resp["pid"] != toggle:
                self.errors.append(UsbProtocolError(
                    f"DATA toggle mismatch: expected {toggle}, got {resp['pid']}"))
            if not resp.get("crc_ok", False):
                return bytes(collected), pids_seen
            collected += resp["payload"]
            toggle = "DATA0" if toggle == "DATA1" else "DATA1"
            await self.handshake("ACK", g["hs"])
            if len(resp["payload"]) < 8:
                break  # short packet ends the data stage
        await self._pre_token(g)
        await self.token("OUT", addr, ep, self._tok_gap(g), release=False)
        await self.data("DATA1", b"", g["tok_data"])
        hs2 = await self.expect()
        if hs2["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"status stage not ACKed (got {hs2['pid']})"))
        return bytes(collected), pids_seen

    async def control_write_no_data(self, addr, ep, bmRequestType, bRequest, wValue, wIndex, g: dict):
        """SETUP (wLength=0) + status IN ZLP -- SET_ADDRESS/
        SET_CONFIGURATION. See `control_read`'s `g` note. The status IN
        retries on NAK exactly like `control_read`'s data stage: the
        device answers every first IN-token attempt for a transfer with a
        NAK while it resolves the real response off its own critical path
        (fw/examples/usb_ls_device.s, td_in's NAK-then-retry note), so a
        NAK here is an expected, spec-compliant step, not a protocol
        error."""
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, 0, 0])
        await self._pre_token(g)
        await self.token("SETUP", addr, ep, self._tok_gap(g), release=False)
        await self.data("DATA0", setup, g["tok_data"])
        hs = await self.expect()
        if hs["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"SETUP not ACKed (got {hs['pid']})"))
            return False
        nak_retries = 0
        while True:
            await self._pre_token(g)
            await self.token("IN", addr, ep, self._tok_gap(g))
            resp = await self.expect()
            if resp["pid"] == "NAK":
                nak_retries += 1
                if nak_retries > MAX_NAK_RETRIES:
                    self.errors.append(UsbProtocolError(
                        f"status IN token NAKed {nak_retries} times in a row "
                        f"(limit {MAX_NAK_RETRIES})"))
                    return False
                continue
            break
        if resp["pid"] != "DATA1" or resp.get("payload") != b"":
            self.errors.append(UsbProtocolError(f"status IN not a DATA1 ZLP (got {resp})"))
            return False
        await self.handshake("ACK", g["hs"])
        return True


class ImpairedHost(UsbLsHostModel):
    """UsbLsHostModel plus the real-bus impairment knobs documented in this
    file's module docstring. Every knob defaults to "no impairment" (an
    ImpairedHost with no keyword arguments behaves exactly like
    UsbLsHostModel), so existing callers can switch to it a case at a time.
    """

    def __init__(self, pinbus, dminus: int = 0, dplus: int = 1, *,
                 rate_ppm: float = 0.0, eop_se0_ns: float = 1333.3,
                 sop: int = 0, jk: int = 0, kj: int = 0, jit: int = 0, seed: int = 1,
                 eop_delay: int = 0, se0: int | None = None, dp_skew: int = 0,
                 glitch: tuple[int, int, int, int] | None = None,
                 sync_glitch: tuple[int, int, int, int] | None = None,
                 ka_se0: int | None = None,
                 hs_fault: dict | None = None, miss_dev_hs=None,
                 max_errors: int = 3, log=None) -> None:
        super().__init__(pinbus, dminus, dplus, rate_ppm=rate_ppm, eop_se0_ns=eop_se0_ns, log=log)
        self.sop, self.jk, self.kj, self.jit = sop, jk, kj, jit
        self.rng = random.Random(seed)
        self.eop_delay, self.se0_override, self.dp_skew = eop_delay, se0, dp_skew
        self.glitch = glitch
        self.sync_glitch = sync_glitch
        self.ka_se0 = ka_se0
        self.hs_fault = {int(k): v for k, v in (hs_fault or {}).items()}
        self.miss_dev_hs = set(miss_dev_hs or ())
        self.max_errors = max_errors  # 10.2.6: a transfer is retired once a transaction's
                                       # error count reaches 3
        self.n_hs = 0          # host handshakes sent (or suppressed by hs_fault)
        self.n_dev_hs = 0      # device handshakes (ACK/NAK/STALL) received
        self.tx_events: list[tuple[int, int, int]] = []  # (t_sop, t_se0, t_se0j) per host packet
        self.events: list[tuple] = []  # protocol log: glitches, dropped/corrupted handshakes, retries
        self.retries = 0       # transactions repeated because of a missing/corrupt response

    # ------------------------------------------------------------------
    # a disturbance on the idle J the host drives between packets
    # ------------------------------------------------------------------
    def _glitch_before(self, t_start: int):
        """A coroutine that drives `self.glitch` (offset, width, dm, dp)
        `offset` cycles after the last SE0-to-J on the bus, for `width`
        cycles, if it fits strictly before `t_start` and after the driving
        side's own EOP J bit -- or None if there is nothing to inject (no
        glitch configured, or this particular gap is too short for it to
        land without overlapping either EOP)."""
        if not self.glitch or self.t_se0j is None:
            return None
        off, width, gdm, gdp = self.glitch
        t = self.t_se0j + off
        if t + width >= t_start or t < self.pinbus.cycle:
            return None
        if self.last == "dev" and off < round(1.2 * self.period):
            return None  # the device still drives its own EOP J bit (7.1.7.4.1)
        if self.last == "host" and off < 60:
            return None  # injected by _send right after that host EOP instead (below)

        async def _g():
            await self._advance_to(t)
            self._drive(gdm, gdp)
            await self._advance_to(t + width)
            self._drive_j()
        return _g()

    async def _send(self, logical_bits, t_start: int, *, release_after: bool = True) -> None:
        """UsbLsHostModel._send plus every edge-timing knob (sop/jk/kj/jit/
        dp_skew), a delayed/overridden EOP (eop_delay/se0), an optional
        glitch scheduled either before this packet's SOP or, if `glitch`'s
        offset is inside the 2-bit-time floor after this packet's own EOP,
        right after it (both branches of the "after this host EOP" case
        below keep the glitch strictly inside the floor, so it never
        overlaps the next packet's own SYNC), and an optional `sync_glitch`
        overlaid onto this packet's own transmission (e.g. inside its SYNC
        field) -- see this file's module docstring for both knobs."""
        g = self._glitch_before(t_start)
        if g is not None:
            await g
        ev = []
        level = 1
        first = True
        n = len(logical_bits)
        for k in range(n):
            if logical_bits[k] == 0:
                level ^= 1
                t = t_start + self._bits_to_cycles(k)
                if first:
                    t += self.sop           # T_LSOP: extra distortion of the first bit only
                    first = False
                t += (self.jk if level == 0 else self.kj)
                if self.jit:
                    t += self.rng.randint(-self.jit, self.jit)
                ev.append((t, "dm", level))
                ev.append((t + self.dp_skew, "dp", 1 - level))
        t_se0 = t_start + self._bits_to_cycles(n) + self.eop_delay
        ev.append((t_se0, "dm", 0))
        ev.append((t_se0, "dp", 0))
        se0 = self.se0_override if self.se0_override is not None else self.eop_se0
        t_j = t_se0 + se0
        ev.append((t_j, "dm", 1))
        ev.append((t_j, "dp", 0))
        if self.sync_glitch is not None:
            # One-shot: consumed by this transmission whether or not it
            # actually fits, so a caller always knows exactly which packet
            # it applied to (the very next one after it is armed).
            off, width, gdm, gdp = self.sync_glitch
            self.sync_glitch = None
            t_g0, t_g1 = t_start + off, t_start + off + width
            if 0 <= off and width > 0 and t_g1 <= t_se0:
                # The real (undisturbed) level each channel would be
                # driving at the restore time, from the transmission's own
                # (pre-glitch) event list -- so lifting the glitch resumes
                # the packet's own bits exactly, mid-field, like a real
                # transient on the wire would.
                def _level_at(chan: str, default: int) -> int:
                    v = default
                    for et, ec, val in ev:
                        if ec == chan and et <= t_g1:
                            v = val
                    return v

                real_dm, real_dp = _level_at("dm", 1), _level_at("dp", 0)
                ev.append((t_g0, "dm", gdm))
                ev.append((t_g0, "dp", gdp))
                ev.append((t_g1, "dm", real_dm))
                ev.append((t_g1, "dp", real_dp))
                self.events.append(("sync_glitch", t_g0, width))
        ev.sort(key=lambda e: e[0])
        self._drive_j()
        cur = {"dm": 1, "dp": 0}
        for t, which, v in ev:
            await self._advance_to(t)
            cur[which] = v
            self._drive(cur["dm"], cur["dp"])
        self.t_se0j = t_j
        self.last = "host"
        self.tx_events.append((t_start + self.sop, t_se0, t_j))
        t_rel = t_j + self._bits_to_cycles(1)
        if self.glitch and self.glitch[0] < 60:
            # a disturbance after this host EOP's SE0->J, below the 2-bit
            # inter-packet floor, so it never overlaps the next packet
            off, width, gdm, gdp = self.glitch
            if off < self._bits_to_cycles(1):
                await self._advance_to(t_j + off)
                self._drive(gdm, gdp)
                await self._advance_to(t_j + off + width)
                self._drive_j()
                await self._advance_to(t_rel)
                if release_after:
                    self._release()
            else:
                await self._advance_to(t_rel)
                if release_after:
                    self._release()
                await self._advance_to(t_j + off)
                self._drive(gdm, gdp)
                await self._advance_to(t_j + off + width)
                if release_after:
                    self._release()
                else:
                    self._drive_j()
            self.events.append(("glitch", t_j + off))
            return
        await self._advance_to(t_rel)
        if release_after:
            self._release()

    async def keepalive(self, gap_bits: float) -> None:
        t = self._start_after(gap_bits, "->keepalive")
        g = self._glitch_before(t)
        if g is not None:
            await g
        await self._advance_to(t)
        self._drive(0, 0)
        w = self.ka_se0 if self.ka_se0 is not None else self.eop_se0
        await self._advance_to(t + w)
        self._drive_j()
        self.t_se0j = t + w
        self.last = "ka"
        self.log.append(("tx", "KEEPALIVE"))

    async def handshake(self, pid_name: str, gap_bits: float,
                         situation: str = "dev data->host hs", *, release: bool = False) -> None:
        """hs_fault: drop or corrupt (bad PID check nibble) the n-th host
        handshake this call sends (n = self.n_hs, incremented on every
        call regardless of outcome), exercising 8.6.4/8.5.3.3's "the
        function did not receive the ACK" recovery paths."""
        n = self.n_hs
        self.n_hs += 1
        f = self.hs_fault.get(n)
        if f == "drop":
            self.events.append(("hs_dropped", n))
            return
        if f == "corrupt":
            t = self._start_after(gap_bits, situation)
            await self._send(_sync_bits() + _bits_of_byte(PID_BYTE[pid_name] ^ 0x10), t,
                              release_after=release)
            self.events.append(("hs_corrupted", n))
            return
        await super().handshake(pid_name, gap_bits, situation, release=release)

    async def expect(self, **kw):
        """miss_dev_hs: as if the n-th device handshake (ACK/NAK/STALL)
        this host receives (n = self.n_dev_hs) had been lost or corrupted
        in transit -- returns {"pid": None} instead, so the caller's own
        retry policy (control_read_r/control_write_nd_r below) repeats the
        transaction exactly as it would for a real loss."""
        r = await super().expect(**kw)
        if r.get("pid") in ("ACK", "NAK", "STALL"):
            n = self.n_dev_hs
            self.n_dev_hs += 1
            if n in self.miss_dev_hs:
                self.events.append(("dev_hs_missed", n, r["pid"]))
                return {"pid": None, "missed": r["pid"]}
        return r

    # ------------------------------------------------------------------
    # control transfers with a host retry policy (USB 2.0 8.5.3.3, 8.6.4):
    # every transaction whose response is missing or corrupted is retried
    # up to `max_errors` times; a repeated DATA packet (the device missed
    # our ACK) is discarded and ACKed again, per Table 8-6.
    # ------------------------------------------------------------------
    async def _status_out(self, addr: int, ep: int, g: dict) -> bool:
        for _attempt in range(self.max_errors):
            await self._pre_token(g)
            await self.token("OUT", addr, ep, self._tok_gap(g), release=False)
            await self.data("DATA1", b"", g["tok_data"])
            r = await self.expect()
            if r["pid"] == "ACK":
                return True
            self.retries += 1
            if r["pid"] == "STALL":
                self.errors.append(UsbProtocolError("status OUT STALLed"))
                return False
        self.errors.append(UsbProtocolError(f"status stage not ACKed after {self.max_errors} tries"))
        return False

    async def control_read_r(self, addr, ep, bmRequestType, bRequest, wValue, wIndex, wLength, g: dict,
                              status_after: int | None = None):
        """control_read with a host retry policy; `status_after=k` starts
        the status stage after k data packets instead of waiting for
        wLength bytes or a short packet (USB 2.0 8.5.3.3's own scenario: a
        lost last-DATA ACK, from the host's side, looks just like the host
        deciding to end the data stage early).

        `dups` bounds a run of consecutive duplicate-DATA responses
        (8.6.4: discarded and ACKed again, which -- unlike a CRC/PID
        error or a NAK -- never advances `errs`). A persistent glitch
        source that repeats at the same phase before every packet can
        make the device re-send the same DATA packet forever
        (docs/USB_BRINGUP.md "What is still not covered"); without this
        bound `errs`/`naks` never trip and this loop would spin forever
        instead of the transfer ever failing. `MAX_NAK_RETRIES` consecutive
        duplicates is treated the same as exhausting the NAK limit: a
        genuine `UsbProtocolError`, not a silent hang."""
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, wLength & 0xFF, (wLength >> 8) & 0xFF])
        for _attempt in range(self.max_errors):
            await self._pre_token(g)
            await self.token("SETUP", addr, ep, self._tok_gap(g), release=False)
            await self.data("DATA0", setup, g["tok_data"])
            hs = await self.expect()
            if hs["pid"] == "ACK":
                break
            self.retries += 1
        else:
            self.errors.append(UsbProtocolError("SETUP not ACKed after retries"))
            return b"", []
        collected = bytearray()
        toggle = "DATA1"
        pids: list = []
        errs = naks = ndata = dups = 0
        while len(collected) < wLength:
            if status_after is not None and ndata >= status_after:
                break
            await self._pre_token(g)
            await self.token("IN", addr, ep, self._tok_gap(g))
            r = await self.expect()
            pids.append(r["pid"])
            if r["pid"] == "NAK":
                naks += 1
                if naks > MAX_NAK_RETRIES:
                    self.errors.append(UsbProtocolError("NAK limit"))
                    return bytes(collected), pids
                continue
            if r["pid"] == "STALL":
                return bytes(collected), pids
            if r["pid"] not in ("DATA0", "DATA1") or not r.get("crc_ok"):
                errs += 1
                self.retries += 1
                if errs >= self.max_errors:
                    self.errors.append(UsbProtocolError(f"IN failed {errs} times: {r}"))
                    return bytes(collected), pids
                continue
            errs = 0
            if r["pid"] == toggle:
                collected += r["payload"]
                toggle = "DATA0" if toggle == "DATA1" else "DATA1"
                ndata += 1
                dups = 0
                short = len(r["payload"]) < 8
            else:
                self.events.append(("dup_data", r["pid"]))  # 8.6.4: discard, ACK again
                dups += 1
                self.retries += 1
                if dups > MAX_NAK_RETRIES:
                    self.errors.append(UsbProtocolError(
                        f"duplicate DATA received {dups} times in a row with no "
                        f"progress (limit {MAX_NAK_RETRIES}) -- a persistent "
                        "false-SYNC-anchor source repeating at a fixed phase "
                        "before every packet can livelock this loop forever, "
                        "since 8.6.4's discard-and-ACK-again rule never trips "
                        "errs/naks (docs/USB_BRINGUP.md \"What is still not "
                        "covered\")"))
                    return bytes(collected), pids
                short = False
            await self.handshake("ACK", g["hs"])
            if short:
                break
        await self._status_out(addr, ep, g)
        return bytes(collected), pids

    async def control_write_nd_r(self, addr, ep, bmRequestType, bRequest, wValue, wIndex, g: dict) -> bool:
        """control_write_no_data with a host retry policy (SET_ADDRESS/
        SET_CONFIGURATION): retries the SETUP stage, then the status IN,
        each up to `max_errors` times."""
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, 0, 0])
        for _attempt in range(self.max_errors):
            await self._pre_token(g)
            await self.token("SETUP", addr, ep, self._tok_gap(g), release=False)
            await self.data("DATA0", setup, g["tok_data"])
            hs = await self.expect()
            if hs["pid"] == "ACK":
                break
            self.retries += 1
        else:
            self.errors.append(UsbProtocolError("SETUP not ACKed after retries"))
            return False
        errs = naks = 0
        while True:
            await self._pre_token(g)
            await self.token("IN", addr, ep, self._tok_gap(g))
            r = await self.expect()
            if r["pid"] == "NAK":
                naks += 1
                if naks > MAX_NAK_RETRIES:
                    self.errors.append(UsbProtocolError("NAK limit"))
                    return False
                continue
            if r["pid"] == "DATA1" and r.get("crc_ok") and r.get("payload") == b"":
                await self.handshake("ACK", g["hs"])
                return True
            errs += 1
            self.retries += 1
            if errs >= self.max_errors:
                self.errors.append(UsbProtocolError(f"status IN failed: {r}"))
                return False
