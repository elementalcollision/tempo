"""1-Wire (Maxim/Analog Devices) bus peer model, independent of TEMPO
firmware (docs/spec/VERIFICATION.md section 4): a single open-drain line
with a DS18B20-style temperature sensor (family 0x28) and a ROM-only
device (family 0x01, DS2401-like), wired-AND across however many are on
the bus. Written from the DS18B20 datasheet (REV 042208; "Read/Write Time
Slots", "Reset and Presence Pulses" timing figures), Maxim application
note AN126 ("1-Wire Communication Through Software") and AN187 ("1-Wire
Search Algorithm") -- not from `fw/examples/onewire_master.s`.

Talks through a single `pinbus`-shaped object: `resolved(pin)`,
`set_input(pin, value)` (0 = drive low, None = release -- true open drain,
never drives a '1'), `.cycle`, `async wait_cycle()` -- the same contract
`tempo_tb/models/uart.py`'s module docstring documents, satisfied by both
the real `tempo_tb.pins.PinBus` and the pure-Python `FakePinBus` used in
`test/tempo_tb/tests`. A real `PinBus` holds only ONE external drive value
per pin (ISA.md 1.4's wired-AND is resolved once, in hardware, from a
single "external driver" signal), so `OneWireBus` -- not each device --
is the sole thing that ever calls `set_input`: it resolves the wired-AND
of its own devices itself, one `set_input` call per decision, exactly the
way real silicon presents one aggregate line level to the chip.

Standard speed only (no overdrive -- the DS18B20 has none). Time slots:
* Every slot (write or read) begins with the initiator pulling the line
  low; a "1" is signalled by releasing within `tSLOT`'s early window
  (1-15 us), a "0" by holding low 60-120 us ("Read/Write Time Slots").
* Reset: the host holds the line low >= 480 us (`tRSTL`), releases; a
  present slave pulls it low again 15-60 us later (`tPDHIGH`) for 60-240
  us (`tPDLOW`) -- the presence pulse ("Reset and Presence Pulses").
* This model classifies every low pulse by its OWN measured duration
  (`BIT_THRESHOLD_CYCLES`/`RESET_THRESHOLD_CYCLES` sit inside the gaps the
  spec leaves between write-1/write-0 and between write-0/reset), rather
  than sampling at one fixed instant the way real hardware does -- an
  equivalent, and for a bus-level peer model simpler, way to decode the
  same waveform.

Negative-test hooks (constructor arguments, per device unless noted):
`rom_crc_fault`, `scratchpad_crc_fault` (flip the transmitted CRC byte's
LSB), `alarm_active` (participates in ALARM SEARCH), `present=False`
(wired to the bus but never drives presence -- the master sees the bus as
if this one device is dead), and `presence_delay_cycles`/
`presence_duration_cycles` overrides to push one device's presence pulse
outside the datasheet's `tPDHIGH`/`tPDLOW` windows ("a slave pulling a
slot out of spec"). `OneWireBus(pinbus, pin, [])` (no devices at all) is
the "no presence reported" case.
"""

from __future__ import annotations

import cocotb

__all__ = [
    "OneWireProtocolError",
    "Ds18b20Model",
    "RomOnlyModel",
    "OneWireBus",
    "dallas_crc8",
    "RESET_THRESHOLD_CYCLES",
    "BIT_THRESHOLD_CYCLES",
]

# ---------------------------------------------------------------------
# Dallas/Maxim CRC8 (App Note 27): x^8 + x^5 + x^4 + 1, reflected
# (LSB-first) input and output, initial value 0 -- computed directly from
# that definition (bit-at-a-time, reflected polynomial 0x8C), not copied
# from TEMPO's CRC unit.
# ---------------------------------------------------------------------

def dallas_crc8(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8C
            else:
                crc >>= 1
    return crc & 0xFF


class OneWireProtocolError(Exception):
    pass


# Cycles at 50 MHz (the RTL/GL clock; the ISS and FakePinBus tests share
# the same numbers since they are spec-derived, not clock-derived in any
# TEMPO-specific way -- 1 us = 50 cycles).
US = 50

RESET_THRESHOLD_CYCLES = 300 * US   # 300 us: between write-0's 120 us ceiling and reset's 480 us floor
BIT_THRESHOLD_CYCLES = 30 * US      # 30 us: between write-1's 15 us ceiling and write-0's 60 us floor

# Master-timing floors/ceilings this bus checks against every low pulse the
# MASTER itself drives (never a device's own presence/response pulse -- see
# `run()`), each tagged with its DS18B20 datasheet clause. A violation is
# appended to `errors`, not raised, so a test can choose to assert
# `bus.errors == []` (a positive case) or inspect it directly (a negative,
# fault-injection case).
RESET_LOW_MIN_CYCLES = 480 * US     # tRSTL floor: reset pulse width
RESET_HIGH_MIN_CYCLES = 480 * US    # tRSTH floor: release -> first post-reset slot's own fall
WRITE0_MIN_CYCLES = 60 * US         # tLOW0 floor
WRITE0_MAX_CYCLES = 120 * US        # tLOW0 ceiling
WRITE1_MAX_CYCLES = 15 * US         # tLOW1 ceiling (write-1 or read-init slot)
SLOT_RECOVERY_MIN_CYCLES = 61 * US  # tSLOT (>=60 us) + tREC (>=1 us) floor, fall-to-fall

DEFAULT_PRESENCE_DELAY = 30 * US        # tPDHIGH, spec 15-60 us
DEFAULT_PRESENCE_DURATION = 120 * US    # tPDLOW, spec 60-240 us
DEFAULT_SEND0_HOLD = 15 * US            # device's own "0" response hold; must still be low at any
                                         # legal master sample point (<=15 us) and release well inside tSLOT
DEFAULT_CONVERT_CYCLES = 2000           # simulation-friendly; datasheet tCONV max is 750 ms (12-bit)


# ---------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------

class _RomDevice:
    """Common ROM-layer state shared by every 1-Wire device on the bus:
    the 8-byte ROM (family + 6-byte serial + CRC8), and per-search-pass
    participation. Subclasses add the function layer (or none, for a
    ROM-only part)."""

    FAMILY_CODE = 0x00

    def __init__(self, serial: bytes, *, rom_crc_fault: bool = False,
                 present: bool = True, alarm_active: bool = False,
                 presence_delay_cycles: int | None = None,
                 presence_duration_cycles: int | None = None):
        if len(serial) != 6:
            raise ValueError("serial must be 6 bytes")
        self.serial = bytes(serial)
        self.rom_crc_fault = rom_crc_fault
        self.present = present
        self.alarm_active = alarm_active
        self.presence_delay_cycles = presence_delay_cycles
        self.presence_duration_cycles = presence_duration_cycles
        # per-pass state (reset on every bus reset)
        self.search_active = False
        self.selected = False

    @property
    def rom(self) -> bytes:
        body = bytes([self.FAMILY_CODE]) + self.serial
        crc = dallas_crc8(body)
        if self.rom_crc_fault:
            crc ^= 0x01
        return body + bytes([crc])

    def rom_bit(self, index: int) -> int:
        byte = self.rom[index >> 3]
        return (byte >> (index & 7)) & 1

    def on_reset(self) -> None:
        self.search_active = self.present
        self.selected = False

    # -- function layer: overridden by devices that have one --
    def on_function_command(self, cmd: int, bus: "OneWireBus") -> None:
        """Called once, with this device selected, when a function
        command byte completes. Base (ROM-only) devices have no function
        layer: every command is simply not acted on."""


class RomOnlyModel(_RomDevice):
    """DS2401-like silicon serial number: ROM layer only, family 0x01."""

    FAMILY_CODE = 0x01


class Ds18b20Model(_RomDevice):
    """DS18B20-style digital thermometer, family 0x28. 12-bit resolution
    only (datasheet default); READ SCRATCHPAD (BEh), CONVERT T (44h) with
    busy/done read-slot polling, WRITE SCRATCHPAD (4Eh, TH/TL/config
    only), READ POWER SUPPLY (B4h, always reports externally powered --
    parasite power is out of scope)."""

    FAMILY_CODE = 0x28

    def __init__(self, serial: bytes, *, temperature_c: float = 25.0625,
                 th: int = 75, tl: int = 70, convert_cycles: int = DEFAULT_CONVERT_CYCLES,
                 scratchpad_crc_fault: bool = False, **kw):
        super().__init__(serial, **kw)
        self.temperature_c = temperature_c
        self.th = th & 0xFF
        self.tl = tl & 0xFF
        self.config = 0x7F               # 12-bit resolution (R1:R0 = 11), reserved bits 1
        self.convert_cycles = convert_cycles
        self.scratchpad_crc_fault = scratchpad_crc_fault
        self.busy_until: int | None = None   # absolute bus cycle; None = not converting

    def _temp_raw16(self) -> int:
        raw = round(self.temperature_c * 16)
        return raw & 0xFFFF   # 12-bit two's complement, sign-extended into the 16-bit pair

    @property
    def scratchpad(self) -> bytes:
        raw = self._temp_raw16()
        body = bytes([raw & 0xFF, (raw >> 8) & 0xFF, self.th, self.tl,
                       self.config, 0xFF, 0x0C, 0x10])
        crc = dallas_crc8(body)
        if self.scratchpad_crc_fault:
            crc ^= 0x01
        return body + bytes([crc])

    def is_busy(self, now_cycle: int) -> bool:
        return self.busy_until is not None and now_cycle < self.busy_until

    def on_function_command(self, cmd: int, bus: "OneWireBus") -> None:
        if cmd == 0x44:                     # CONVERT T
            self.busy_until = bus.cycle_now() + self.convert_cycles
            bus._begin_busy_poll(self)
        elif cmd == 0xBE:                   # READ SCRATCHPAD
            bus._begin_send_bytes(self.scratchpad, devices=[self])
        elif cmd == 0x4E:                   # WRITE SCRATCHPAD (TH, TL, config)
            bus._begin_recv_bytes(3, on_done=lambda data, d=self: self._apply_scratchpad_write(data))
        elif cmd == 0xB4:                   # READ POWER SUPPLY: always externally powered
            bus._begin_send_bytes(b"\xFF", devices=[self], nbits=1)
        # unknown function commands: no response (matches real silicon ignoring them)

    def _apply_scratchpad_write(self, data: bytes) -> None:
        self.th, self.tl, self.config = data[0], data[1], data[2]


# ---------------------------------------------------------------------
# Bus
# ---------------------------------------------------------------------

class OneWireBus:
    """Owns the shared line. One sequential coroutine drives every slot
    (a real 1-Wire bus is strictly half-duplex and single-master, so
    nothing else can be happening concurrently); `set_input` is called
    from this coroutine alone, matching the single-external-driver
    contract `tempo_tb.pins.PinBus` implements in real silicon."""

    def __init__(self, pinbus, pin: int, devices: list[_RomDevice],
                 *, reset_threshold: int = RESET_THRESHOLD_CYCLES,
                 bit_threshold: int = BIT_THRESHOLD_CYCLES,
                 send0_hold: int = DEFAULT_SEND0_HOLD):
        self.pinbus = pinbus
        self.pin = pin
        self.devices = list(devices)
        self.reset_threshold = reset_threshold
        self.bit_threshold = bit_threshold
        self.send0_hold = send0_hold

        self.log: list[dict] = []
        self.errors: list[Exception] = []

        self._task = None
        self.pinbus.watch(pin)
        self.pinbus.set_input(pin, None)
        self._reset_state()
        self._reset_timing_state()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def cycle_now(self) -> int:
        return self.pinbus.cycle

    # ------------------------------------------------------------------
    # phase bookkeeping
    # ------------------------------------------------------------------
    def _reset_state(self) -> None:
        self.phase = "IDLE"          # IDLE, ROM_CMD, MATCH_ROM, SEARCH, FUNC_CMD, SEND, RECV, BUSY_POLL
        self._recv_bits: list[int] = []
        self._recv_target = 0
        self._recv_done = None       # callback(bytes)
        self._send_data = b""
        self._send_nbits = 0
        self._send_bit_index = 0
        self._send_devices: list[_RomDevice] = []
        self._send_rom_mode = False
        self._search_bit_index = 0
        self._search_sub = "id"      # id, cmp, dir
        self._search_alarm_only = False
        self._search_results: list[bytes] = []
        self._busy_devices: list[Ds18b20Model] = []

    def _reset_timing_state(self) -> None:
        # Master-timing bookkeeping (run() only): the cycle of the most
        # recent slot fall (for the fall-to-fall/tREC check), and, right
        # after a reset is classified, the cycle its own release happened
        # at (consumed by the very next fall, for the tRSTH check).
        self._last_fall: int | None = None
        self._pending_rsth_from: int | None = None

    def _participating(self) -> list[_RomDevice]:
        return [d for d in self.devices if d.present]

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            await self._wait_level(0)          # a fall: some slot (or a reset) begins
            fall = self.pinbus.cycle
            self._check_master_fall_timing(fall)
            drove_zero = self._drive_send_bit_if_any()
            if drove_zero:
                self.pinbus.set_input(self.pin, 0)
                for _ in range(self.send0_hold):
                    await self.pinbus.wait_cycle()
                self.pinbus.set_input(self.pin, None)
            await self._wait_level(1)          # full release (ours and the initiator's)
            rise = self.pinbus.cycle
            duration = rise - fall
            if duration >= self.reset_threshold:
                if duration < RESET_LOW_MIN_CYCLES:
                    self.errors.append(OneWireProtocolError(
                        f"tRSTL: reset low {duration} cycles ({duration / US:.2f} us) "
                        f"< 480 us floor at cycle {fall}"))
                await self._handle_reset(rise)
                self._pending_rsth_from = rise    # release edge; consumed by the next fall
                self._last_fall = None
            else:
                if not drove_zero:
                    self._check_master_low_timing(fall, duration)
                self._handle_slot(duration)

    def _check_master_fall_timing(self, fall: int) -> None:
        """tRSTH (release -> first post-reset slot) takes priority over the
        ordinary fall-to-fall/tREC check on the one fall each reset governs;
        every other fall is checked against the previous one."""
        if self._pending_rsth_from is not None:
            gap = fall - self._pending_rsth_from
            if gap < RESET_HIGH_MIN_CYCLES:
                self.errors.append(OneWireProtocolError(
                    f"tRSTH: release-to-first-slot {gap} cycles ({gap / US:.2f} us) "
                    f"< 480 us floor (DS18B20 AC table) at cycle {fall}"))
            self._pending_rsth_from = None
        elif self._last_fall is not None:
            gap = fall - self._last_fall
            if gap < SLOT_RECOVERY_MIN_CYCLES:
                self.errors.append(OneWireProtocolError(
                    f"tSLOT+tREC: fall-to-fall {gap} cycles ({gap / US:.2f} us) "
                    f"< 61 us floor at cycle {fall}"))
        self._last_fall = fall

    def _check_master_low_timing(self, fall: int, duration: int) -> None:
        """Only for a low pulse the MASTER itself drove start-to-finish
        (`not drove_zero`): a device's own longer hold for a '0' response
        is its own timing, not the master's, and is not checked here."""
        if duration >= self.bit_threshold:
            if not (WRITE0_MIN_CYCLES <= duration <= WRITE0_MAX_CYCLES):
                self.errors.append(OneWireProtocolError(
                    f"tLOW0: write-0 low {duration} cycles ({duration / US:.2f} us) "
                    f"outside 60-120 us at cycle {fall}"))
        elif duration > WRITE1_MAX_CYCLES:
            self.errors.append(OneWireProtocolError(
                f"tLOW1: write-1/read-init low {duration} cycles "
                f"({duration / US:.2f} us) > 15 us at cycle {fall}"))

    async def _wait_level(self, level: int) -> None:
        while self.pinbus.resolved(self.pin) != level:
            await self.pinbus.wait_cycle()

    # ------------------------------------------------------------------
    # reset / presence
    # ------------------------------------------------------------------
    async def _handle_reset(self, release_cycle: int) -> None:
        self.log.append({"event": "reset", "cycle": release_cycle})
        windows = []
        for d in self._participating():
            delay = d.presence_delay_cycles if d.presence_delay_cycles is not None else DEFAULT_PRESENCE_DELAY
            dur = d.presence_duration_cycles if d.presence_duration_cycles is not None else DEFAULT_PRESENCE_DURATION
            windows.append((release_cycle + delay, release_cycle + delay + dur))
        for d in self.devices:
            d.on_reset()
        self._reset_state()
        self.phase = "ROM_CMD"
        if not windows:
            return   # no device present: no presence pulse at all
        end = max(w[1] for w in windows)
        cur = release_cycle
        while cur < end:
            low = any(s <= cur < e for s, e in windows)
            self.pinbus.set_input(self.pin, 0 if low else None)
            await self.pinbus.wait_cycle()
            cur = self.pinbus.cycle
        self.pinbus.set_input(self.pin, None)

    # ------------------------------------------------------------------
    # per-slot dispatch (called once a slot's full duration is known)
    # ------------------------------------------------------------------
    def _handle_slot(self, duration: int) -> None:
        bit = 0 if duration >= self.bit_threshold else 1
        if self.phase == "ROM_CMD":
            self._recv_into_command(bit, self._on_rom_command)
        elif self.phase == "MATCH_ROM":
            self._recv_into_match(bit)
        elif self.phase == "SEARCH":
            self._search_slot(bit)
        elif self.phase == "FUNC_CMD":
            self._recv_into_command(bit, self._on_func_command)
        elif self.phase == "RECV":
            self._recv_into_generic(bit)
        elif self.phase == "SEND":
            self._send_advance()
        elif self.phase == "BUSY_POLL":
            pass   # nothing to advance; each slot's response is computed fresh at fall time
        # IDLE and any stray slot: ignore (bus noise / not our concern)

    def _recv_into_command(self, bit: int, on_byte) -> None:
        self._recv_bits.append(bit)
        if len(self._recv_bits) == 8:
            byte = sum(b << i for i, b in enumerate(self._recv_bits))
            self._recv_bits = []
            on_byte(byte)

    def _on_rom_command(self, cmd: int) -> None:
        self.log.append({"event": "rom_cmd", "cmd": cmd})
        parts = self._participating()
        if cmd == 0x33:                       # READ ROM
            for d in self.devices:
                d.selected = d.present
            self._begin_send_bytes(b"", devices=list(parts), nbits=64, rom_mode=True)
            self.phase = "SEND"
        elif cmd == 0xCC:                     # SKIP ROM
            for d in self.devices:
                d.selected = d.present
            self.phase = "FUNC_CMD"
        elif cmd == 0x55:                     # MATCH ROM
            for d in self.devices:
                d.selected = False
            self._recv_bits = []
            self._match_byte_idx = 0
            self.phase = "MATCH_ROM"
        elif cmd in (0xF0, 0xEC):             # SEARCH ROM / ALARM SEARCH
            self._search_alarm_only = cmd == 0xEC
            for d in self.devices:
                d.search_active = d.present and (d.alarm_active if self._search_alarm_only else True)
            self._search_bit_index = 0
            self._search_sub = "id"
            self.phase = "SEARCH"
        else:
            self.errors.append(OneWireProtocolError(f"unknown ROM command 0x{cmd:02X}"))
            self.phase = "IDLE"

    def _on_func_command(self, cmd: int) -> None:
        self.log.append({"event": "func_cmd", "cmd": cmd})
        selected = [d for d in self.devices if d.selected]
        # Default: no further structured activity until the next reset. A
        # handler (e.g. READ SCRATCHPAD) may switch self.phase to SEND/RECV
        # via _begin_send_bytes/_begin_recv_bytes -- set it *before* calling
        # the handler so that switch is not clobbered here.
        self.phase = "IDLE"
        for d in selected:
            d.on_function_command(cmd, self)

    def _recv_into_match(self, bit: int) -> None:
        byte_idx = self._match_byte_idx
        self._recv_bits.append(bit)
        if len(self._recv_bits) == 8:
            byte = sum(b << i for i, b in enumerate(self._recv_bits))
            self._recv_bits = []
            for d in self._participating():
                if d.rom[byte_idx] != byte:
                    d._match_ok = False       # scratch flag, cleared fresh on every MATCH ROM
            self._match_byte_idx += 1
            if self._match_byte_idx == 8:
                for d in self._participating():
                    d.selected = getattr(d, "_match_ok", True)
                    if hasattr(d, "_match_ok"):
                        del d._match_ok
                self.phase = "FUNC_CMD"

    def _recv_into_generic(self, bit: int) -> None:
        self._recv_bits.append(bit)
        if len(self._recv_bits) == 8 * self._recv_target:
            data = bytearray(self._recv_target)
            for i in range(self._recv_target):
                data[i] = sum(b << k for k, b in enumerate(self._recv_bits[8 * i:8 * i + 8]))
            cb, self._recv_done = self._recv_done, None
            self.phase = "IDLE"
            if cb is not None:
                cb(bytes(data))

    # -- generic byte send/receive helpers, used by function-command handlers --
    def _begin_send_bytes(self, data: bytes, *, devices: list[_RomDevice], nbits: int | None = None,
                           rom_mode: bool = False) -> None:
        self._send_data = data
        self._send_nbits = nbits if nbits is not None else 8 * len(data)
        self._send_bit_index = 0
        self._send_devices = devices
        self._send_rom_mode = rom_mode
        self.phase = "SEND"

    def _begin_recv_bytes(self, nbytes: int, *, on_done) -> None:
        self._recv_bits = []
        self._recv_target = nbytes
        self._recv_done = on_done
        self.phase = "RECV"

    def _begin_busy_poll(self, device: "Ds18b20Model") -> None:
        if self.phase != "BUSY_POLL":
            self._busy_devices = []
        self._busy_devices.append(device)
        self.phase = "BUSY_POLL"

    def _send_bit_for(self, device: _RomDevice, index: int) -> int:
        if self._send_rom_mode:
            return device.rom_bit(index)
        byte = self._send_data[index >> 3]
        return (byte >> (index & 7)) & 1

    def _send_advance(self) -> None:
        self._send_bit_index += 1
        if self._send_bit_index >= self._send_nbits:
            self.phase = "IDLE" if not self._send_rom_mode else "FUNC_CMD"

    def _drive_send_bit_if_any(self) -> bool:
        """Called at slot-fall time. Returns True if we should hold the
        line low ourselves (a '0' from at least one participant)."""
        if self.phase == "SEND":
            bits = [self._send_bit_for(d, self._send_bit_index) for d in self._send_devices]
            return any(b == 0 for b in bits) if bits else False
        if self.phase == "SEARCH" and self._search_sub != "dir":
            bits = [d.rom_bit(self._search_bit_index) for d in self.devices if d.search_active]
            if self._search_sub == "cmp":
                bits = [1 - b for b in bits]
            return any(b == 0 for b in bits) if bits else False
        if self.phase == "BUSY_POLL":
            now = self.cycle_now()
            return any(d.is_busy(now) for d in self._busy_devices)
        return False

    # ------------------------------------------------------------------
    # SEARCH ROM / ALARM SEARCH (AN187): id_bit, cmp_bit (both driven by
    # this bus, sent to the master), then a direction bit (driven by the
    # master, received here) -- a "triple" per ROM bit position.
    # ------------------------------------------------------------------
    def _search_slot(self, bit: int) -> None:
        if self._search_sub == "id":
            self._search_sub = "cmp"
            return
        if self._search_sub == "cmp":
            self._search_sub = "dir"
            return
        # "dir": the master's chosen direction for this bit position
        direction = bit
        for d in self.devices:
            if d.search_active and d.rom_bit(self._search_bit_index) != direction:
                d.search_active = False
        self._search_bit_index += 1
        self._search_sub = "id"
        if self._search_bit_index == 64:
            found = [d for d in self.devices if d.search_active]
            for d in found:
                self.log.append({"event": "search_found", "rom": d.rom.hex()})
            self.phase = "IDLE"
