"""USB 1.1 low-speed (1.5 Mbit/s) host peer model, independent of TEMPO
firmware (docs/spec/VERIFICATION.md section 4): NRZI encode/decode, bit
stuffing/destuffing, CRC5 (tokens) and CRC16 (data) computed from first
principles (not reused from any firmware-generation helper), SE0/J
end-of-packet framing, and turnaround-time checking against USB 2.0
7.1.18/7.1.19 (2..6.5 bit times from the host's own EOP to the device's).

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
"""

from __future__ import annotations

import cocotb

__all__ = [
    "UsbLsHostModel",
    "UsbProtocolError",
    "crc5_usb",
    "crc16_usb",
    "bit_stuff",
]

BITPER = 8533  # 24.8 fixed point, 33.332 cycles/bit -- the same SPER value
                # the firmware uses, so both sides sit on the same grid.
TURNAROUND_MIN = int(2 * BITPER / 256)      # USB 2.0 7.1.18.1: >= 2 bit times
TURNAROUND_MAX = int(6.5 * BITPER / 256)    # ... and <= 6.5 bit times

# expect()'s default timeout: generous for any single real response (a
# device turnaround tops out at 6.5 bit times, ~217 cycles) but far short
# of a test's own sim-time budget, so a broken or permanently silent
# device fails one expect() call quickly instead of every caller hanging.
DEFAULT_EXPECT_TIMEOUT_BITS = 2000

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
    `handshake`) is a single primitive; `control_read`/`control_write`
    compose them into full 3-stage control transfers, checking every CRC,
    the stuffing rule, NRZI, SE0/EOP timing, DATA0/DATA1 toggling and
    turnaround on the way, and raising `UsbProtocolError` (collected in
    `self.errors`, not raised, so a test can keep going and assert on the
    list) for anything a compliant device must never do.
    """

    def __init__(self, pinbus, dminus: int = 0, dplus: int = 1):
        self.pinbus = pinbus
        self.dm = dminus
        self.dp = dplus
        self.log: list[dict] = []
        self.errors: list[Exception] = []
        self._our_eop_release: int | None = None  # cycle our last EOP finished
        self.pinbus.watch(dminus, dplus)
        self._drive_j()

    # ------------------------------------------------------------------
    # low level line control
    # ------------------------------------------------------------------
    def _drive_j(self):
        self.pinbus.set_input(self.dm, 1)
        self.pinbus.set_input(self.dp, 0)

    def _release(self):
        self.pinbus.set_input(self.dm, None)
        self.pinbus.set_input(self.dp, None)

    async def _advance_to(self, target: int) -> None:
        while self.pinbus.cycle < target:
            await self.pinbus.wait_cycle()

    async def idle(self, cycles: int) -> None:
        """Hold J for `cycles` (keep-alive / inter-transaction gap)."""
        self._drive_j()
        await self._advance_to(self.pinbus.cycle + cycles)

    async def bus_reset(self, cycles: int = 5000, *, gap: int = 200) -> None:
        """Drive SE0 for `cycles` then release to J (USB 2.0 7.1.7.5).
        The simulation default (a few thousand cycles = ~100 us) stands
        in for the spec's 10 ms; the device only needs to see a
        sustained SE0 to recognise it as a reset rather than an EOP.

        Idles for `gap` cycles first (same default as control_read's own
        `gap`): the device's own bus-reset detection is driven by its
        packet-capture watcher (fw/examples/usb_ls_device.s, rx_capture),
        which is only re-armed once the device has finished handling
        whatever it was doing before -- calling this immediately after a
        response, with no settling time, risks the device still actively
        driving the bus (its own response in flight), so the idle gives
        rx_capture time to finish and re-arm before this drives SE0."""
        await self.idle(gap)
        self.pinbus.set_input(self.dm, 0)
        self.pinbus.set_input(self.dp, 0)
        await self._advance_to(self.pinbus.cycle + cycles)
        self._drive_j()
        await self._advance_to(self.pinbus.cycle + 60)

    # ------------------------------------------------------------------
    # transmit
    # ------------------------------------------------------------------
    async def _drive_bits(self, logical_bits) -> None:
        n = len(logical_bits)
        bounds = [(k * BITPER) // 256 for k in range(n + 1)]
        start = self.pinbus.cycle + 8
        level = 1  # idle J immediately before bit 0
        for k in range(n):
            if logical_bits[k] == 0:
                level = 1 - level
            await self._advance_to(start + bounds[k])
            self.pinbus.set_input(self.dm, level)
            self.pinbus.set_input(self.dp, 1 - level)
        await self._advance_to(start + bounds[n])
        # EOP: SE0 for ~2 bit times, then J for ~1 bit time, then release
        # for the device to speak (or for us to speak again).
        self.pinbus.set_input(self.dm, 0)
        self.pinbus.set_input(self.dp, 0)
        eop_j = start + bounds[n] + 2 * BITPER // 256 + 1
        await self._advance_to(eop_j)
        # USB 2.0 7.1.18.1: turnaround is measured from *this* SE0-to-J
        # transition, not from when we actually release the bus below (a
        # bit time later) -- see _check_turnaround's own note, and
        # usb_ls_device.s's TURNAROUND comment, which budgets the device's
        # own margin against this same reference point.
        self._our_eop_release = eop_j
        self._drive_j()
        release_at = eop_j + BITPER // 256 + 1
        await self._advance_to(release_at)

    async def token(self, pid_name: str, addr: int, ep: int, *, release: bool = True) -> None:
        await self._drive_bits(build_token_bits(pid_name, addr, ep))
        self.log.append({"event": "tx_token", "pid": pid_name, "addr": addr, "ep": ep})
        if release:
            self._release()

    async def data(self, pid_name: str, payload: bytes, *, release: bool = True) -> None:
        await self._drive_bits(build_data_bits(pid_name, bytes(payload)))
        self.log.append({"event": "tx_data", "pid": pid_name, "payload": bytes(payload)})
        if release:
            self._release()

    async def handshake(self, pid_name: str, *, release: bool = True) -> None:
        await self._drive_bits(build_handshake_bits(pid_name))
        self.log.append({"event": "tx_handshake", "pid": pid_name})
        if release:
            self._release()

    async def tx_corrupted_crc16(self, pid_name: str, payload: bytes) -> None:
        """Negative-test helper: a DATA packet whose CRC16 field is
        deliberately wrong (bit 0 of the residual flipped)."""
        crc = crc16_usb(bytes(payload)) ^ 0x0001
        body = _bits_of_byte(PID_BYTE[pid_name])
        for b in payload:
            body += _bits_of_byte(b)
        body += [(crc >> i) & 1 for i in range(16)]
        await self._drive_bits(_sync_bits() + bit_stuff(body))
        self.log.append({"event": "tx_data_bad_crc16", "pid": pid_name})
        self._release()

    async def tx_stuffing_violation(self, pid_name: str, addr: int, ep: int) -> None:
        """Negative-test helper: a token whose mandatory stuff bit (after
        six consecutive 1s) is replaced by an illegal 1, ended with EOP
        immediately -- exercises the device's destuffing error path
        without depending on how many bits follow (see docs' note on the
        test harness's own cascading-retrigger pitfall: stop right after
        the violation instead of continuing a longer, valid-looking
        packet)."""
        bits11 = [(addr >> i) & 1 for i in range(7)] + [(ep >> i) & 1 for i in range(4)]
        c5 = crc5_usb(bits11)
        body = _bits_of_byte(PID_BYTE[pid_name]) + bits11 + [(c5 >> i) & 1 for i in range(5)]
        stuffed = bit_stuff(body)
        run = 0
        stuff_pos = None
        for i, b in enumerate(body):
            if run == 6:
                stuff_pos = i
                break
            run = run + 1 if b == 1 else 0
        assert stuff_pos is not None, "addr/ep chosen for this test must force a stuff bit"
        stuffed[stuff_pos] = 1
        await self._drive_bits(_sync_bits() + stuffed)
        self.log.append({"event": "tx_stuffing_violation", "pid": pid_name})
        self._release()

    # ------------------------------------------------------------------
    # receive
    # ------------------------------------------------------------------
    async def _receive_bits(self, max_logical_bits: int = 800, max_wait_cycles: int | None = None):
        """Wait for the next falling edge on D- (SYNC start), then sample
        every bit at its mid-cell point, decoding NRZI and removing stuff
        bits live, until two consecutive SE0 samples confirm EOP. Returns
        (pid_byte_or_None, payload_bytes, meta) with meta carrying the
        SYNC edge and EOP timestamps for the turnaround check, or raises
        UsbProtocolError via self.errors on a stuffing violation. With
        `max_wait_cycles` set, gives up (pid None) if no edge appears in
        time -- used by negative tests to confirm the device stays silent
        without hanging the test."""
        prev_dm = self.pinbus.resolved(self.dm)
        prev_dp = self.pinbus.resolved(self.dp)
        edge = None
        deadline = self.pinbus.cycle + max_wait_cycles if max_wait_cycles else None
        while True:
            await self.pinbus.wait_cycle()
            if deadline is not None and self.pinbus.cycle >= deadline:
                return None, b"", {"sync_edge": None, "eop_start": None, "stuff_err": False}
            dm = self.pinbus.resolved(self.dm)
            if prev_dm == 1 and dm == 0:
                edge = self.pinbus.cycle
                break
            prev_dm = dm
        prev_level = 1  # idle J immediately before bit 0
        run = 0
        bitbuf: list[int] = []
        se0_run = 0
        eop_start = None
        stuff_err = False
        for k in range(max_logical_bits):
            target = edge + (k * BITPER) // 256 + 16
            await self._advance_to(target)
            dm = self.pinbus.resolved(self.dm)
            dp = self.pinbus.resolved(self.dp)
            if dm == 0 and dp == 0:
                se0_run += 1
                if se0_run == 1:
                    eop_start = target
                if se0_run >= 2:
                    break
                continue
            se0_run = 0
            bit = 1 if dm == prev_level else 0
            prev_level = dm
            if k < 8:
                continue  # SYNC: fixed, unstuffed, not part of the payload
            if run == 6:
                if bit != 0:
                    stuff_err = True
                run = 0
                continue
            run = run + 1 if bit == 1 else 0
            bitbuf.append(bit)
        if eop_start is not None:
            # `eop_start` only confirms the chip's own EOP has *begun* (2
            # consecutive SE0 samples, per USB 2.0 7.1.13.2 -- SE0 for 2 bit
            # times then J for 1 bit time before the chip actually releases
            # the bus). If this model's caller drove its very next bus
            # action (idle()'s _drive_j()) immediately, with no settling
            # delay, it would start driving J while the chip was still
            # actively driving (SE0, then J, then only finally releasing at
            # its own T(n+3)) -- a PinContention race in this model, not a
            # protocol violation by the device. Waiting out the rest of the
            # fixed, spec-mandated EOP (the remaining SE0 bit time, the J
            # bit time, and a release-settling margin) here -- well inside
            # the existing inter-packet `gap` (200 cycles / ~6 bit times)
            # every caller already budgets -- makes this model wait exactly
            # as long as a compliant host must before it may drive the bus
            # again.
            await self._advance_to(eop_start + 4 * BITPER // 256 + 16)
        nbytes = len(bitbuf) // 8
        data = bytearray()
        for i in range(nbytes):
            byte = 0
            for j in range(8):
                byte |= bitbuf[i * 8 + j] << j
            data.append(byte)
        pid = data[0] if data else None
        payload = bytes(data[1:])
        meta = dict(sync_edge=edge, eop_start=eop_start, stuff_err=stuff_err)
        if stuff_err:
            self.errors.append(UsbProtocolError(
                f"bit-stuffing violation in device packet starting at cycle {edge}"))
        return pid, payload, meta

    def _check_turnaround(self, sync_edge) -> None:
        """USB 2.0 7.1.18.1: turnaround is measured from the end of our own
        EOP to the START of the device's response SYNC, not to the end of
        the device's own packet -- using `eop_start` (the response's own
        EOP) here instead of `sync_edge` (the response's SYNC edge) folded
        the whole response packet's transmit time into the "turnaround"
        figure, so a perfectly on-time response could measure hundreds of
        cycles over the 6.5-bit-time ceiling and a genuinely late one could
        pass. Found while re-verifying the fix for the two confirmed review
        problems below: fixing rx_capture's SIN-arm-margin bug (every
        packet, not just a back-to-back one, misread its own SYNC field)
        got the device far enough to reach a real ACK, which is what
        exposed this separate, pre-existing bug in the check itself.

        `_our_eop_release` (despite its name, kept for now) is set in
        `_drive_bits` at the SE0-to-J transition of *our own* EOP, not at
        the point we actually let go of the bus a bit time later -- the
        same reference point usb_ls_device.s's own TURNAROUND margin is
        now documented against (its own comment there), so a device
        response measured against a real 200-cycle default `gap` in
        control_read/control_write_no_data lands inside [2, 6.5] bit
        times exactly when the firmware's own margin says it should."""
        if self._our_eop_release is None or sync_edge is None:
            return
        ipd = sync_edge - self._our_eop_release
        if not (TURNAROUND_MIN <= ipd <= TURNAROUND_MAX):
            self.errors.append(UsbProtocolError(
                f"turnaround {ipd} cycles ({ipd * 256 / BITPER:.2f} bit times) "
                f"outside [2, 6.5] bit times (USB 2.0 7.1.18.1)"))

    async def expect(self, *, timeout_bits: int | None = DEFAULT_EXPECT_TIMEOUT_BITS):
        """Release the bus and wait for the device's next packet
        (handshake or DATA), checking turnaround and CRC on the way.
        Returns a dict: {"pid": name, "payload": bytes, "crc_ok": bool}
        or {"pid": None} if `timeout_bits` elapses with no device
        response (used by negative tests, and by default so a broken or
        silent device fails an `expect()` call quickly and cleanly
        instead of hanging every caller until the test's own outer
        sim-time budget expires). Pass `timeout_bits=None` to wait
        indefinitely."""
        self._release()
        max_wait = int(timeout_bits * BITPER / 256) if timeout_bits else None
        pid, payload, meta = await self._receive_bits(max_wait_cycles=max_wait)
        self._check_turnaround(meta["sync_edge"])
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
        self.log.append({"event": "rx", **result})
        return result

    # ------------------------------------------------------------------
    # full control transfers
    # ------------------------------------------------------------------
    async def control_read(self, addr, ep, bmRequestType, bRequest, wValue, wIndex, wLength,
                            *, gap: int = 200):
        """SETUP + IN* + status OUT, returning the collected data bytes
        (possibly shorter than wLength if the device sent less) and the
        list of handshakes/DATA PIDs seen, for the caller to assert on
        toggling. Raises nothing; protocol violations land in self.errors.

        `gap` (default 200 cycles, ~6 bit times) is the idle time this
        model -- the source for both packets of a token+data pair -- holds
        the bus before starting the second one; unlike TURNAROUND_MIN/MAX
        this is not a USB spec figure (that governs only a *device's* own
        response turnaround, checked separately by `expect`/
        `_check_turnaround`), it is how long the device firmware measurably
        needs (ISS-verified) to finish validating one packet (CRC5/CRC16,
        address/endpoint, state dispatch) and re-arm its receiver before
        the next one's SYNC field starts; below ~150 cycles the device is
        still mid-dispatch when the next SYNC arrives, so its watcher
        catches a later edge inside that SYNC field instead of its start
        and misframes the whole packet -- see rx_capture's own margin
        note in fw/examples/usb_ls_device.s.

        Idles for `gap` cycles before the SETUP token too, so the device
        is guaranteed to already be back and watching (not still mid a
        previous transfer's own handling) when this transfer's first real
        edge arrives -- the same reasoning as `bus_reset`'s own leading
        idle."""
        await self.idle(gap)
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, wLength & 0xFF, (wLength >> 8) & 0xFF])
        await self.token("SETUP", addr, ep)
        await self.idle(gap)
        await self.data("DATA0", setup)
        hs = await self.expect()
        if hs["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"SETUP not ACKed (got {hs['pid']})"))
            return b"", []
        collected = bytearray()
        toggle = "DATA1"
        pids_seen = []
        nak_retries = 0
        while len(collected) < wLength:
            await self.idle(gap)
            await self.token("IN", addr, ep)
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
            await self.idle(gap)
            await self.handshake("ACK")
            if len(resp["payload"]) < 8:
                break  # short packet ends the data stage
        await self.idle(gap)
        await self.token("OUT", addr, ep)
        await self.idle(gap)
        await self.data("DATA1", b"")
        hs2 = await self.expect()
        if hs2["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"status stage not ACKed (got {hs2['pid']})"))
        return bytes(collected), pids_seen

    async def control_write_no_data(self, addr, ep, bmRequestType, bRequest, wValue, wIndex,
                                     *, gap: int = 200):
        """SETUP (wLength=0) + status IN ZLP -- SET_ADDRESS/SET_CONFIGURATION.
        See control_read's `gap` note. The status IN retries on NAK exactly
        like control_read's data stage: the device answers every first
        IN-token attempt for a transfer with a NAK while it resolves the
        real response off its own critical path (fw/examples/usb_ls_
        device.s, td_in's NAK-then-retry note), so a NAK here is an
        expected, spec-compliant step, not a protocol error. Idles for
        `gap` cycles before the SETUP token too -- see control_read's own
        leading-idle note."""
        await self.idle(gap)
        setup = bytes([bmRequestType, bRequest, wValue & 0xFF, (wValue >> 8) & 0xFF,
                       wIndex & 0xFF, (wIndex >> 8) & 0xFF, 0, 0])
        await self.token("SETUP", addr, ep)
        await self.idle(gap)
        await self.data("DATA0", setup)
        hs = await self.expect()
        if hs["pid"] != "ACK":
            self.errors.append(UsbProtocolError(f"SETUP not ACKed (got {hs['pid']})"))
            return False
        nak_retries = 0
        while True:
            await self.idle(gap)
            await self.token("IN", addr, ep)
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
        await self.idle(gap)
        await self.handshake("ACK")
        return True
