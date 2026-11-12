"""PS/2 host (keyboard-controller) peer model, independent of TEMPO firmware
(docs/spec/VERIFICATION.md section 4): both link directions, IBM's own
timing windows checked bit-by-bit, protocol-violation errors, and a
transaction log -- written from the standard's timing tables, not from any
TEMPO firmware.

Standard: IBM Personal System/2 Hardware Interface Technical Reference
(1988). "Keyboard and Auxiliary Device Controller (Type 1)": "Auxiliary
Device/System Timings" (Figure 7 bit layout; the combined low/high-period
table used by both directions), "System Receiving Data" steps 1-7 / Figure 8
(device -> host: T1 DATA-change-to-fall 5-25 us, T2 rise-to-DATA-change >=5
us, T3 CLK low 30-50 us, T4 CLK high 30-50 us, T5 CLK high > 50 us before a
new start bit), "System Sending Data" steps 1-8 / Figure 9 (host -> device:
CLK low/high 30-50 us, device samples DATA 5-25 us after the rise, data
stable within 1 us of the rise), "Signals" Figure 10 (open collector).
"Keyboards (101- and 102-Key)": "Clock and Data Signals", "Data Output" /
"Data Input".

Talks through a `pinbus`-shaped object: `resolved(pin)`, `set_input(pin,
value)` (0 = drive low, None = release -- true open-drain, never drives a
'1'), `cycle`, `async wait_cycle()` -- see tempo_tb/models/uart.py for the
full interface contract.
"""

from __future__ import annotations

import cocotb

__all__ = ["Ps2HostModel", "Ps2ProtocolError"]


class Ps2ProtocolError(Exception):
    pass


# ---------------------------------------------------------------------
# IBM Type-1 timing windows, in microseconds (both directions share one
# clock-period table; the two Figures differ only in what happens *between*
# the edges).
# ---------------------------------------------------------------------
T_LOW = (30, 50)            # CLK low half-period
T_HIGH = (30, 50)           # CLK high half-period
T1_WINDOW = (5, 25)         # device -> host: DATA change -> next CLK fall
T2_MIN_US = 5               # device -> host: CLK rise -> DATA change, minimum
T5_MIN_US = 50              # device -> host: CLK held high before a new start bit
SAMPLE_WINDOW = (5, 25)     # host -> device: device samples DATA after the rise
LEAD_MAX_MS = 10            # host RTS seen -> device's first CLK fall, IBM ceiling


class Ps2HostModel:
    """Watches CLK/DATA for well-formed device->host frames (a background
    task, always running) and drives host->device frames and inhibits on
    request. Only one of {a `send()`/`inhibit()` call, the passive monitor}
    owns the lines at a time -- `_host_active` marks that."""

    def __init__(self, pinbus, clk: int, data: int, cyc_per_us: int = 50):
        self.bus = pinbus
        self.clk, self.data = clk, data
        self.us = cyc_per_us

        self.bus.set_input(clk, None)
        self.bus.set_input(data, None)

        self.received: list[tuple[int, int]] = []   # (cycle of 11th rise, byte)
        self.aborted: list[tuple[int, int]] = []     # (cycle, bits clocked so far)
        self.errors: list[str] = []
        self.log: list[tuple] = []

        self._host_active = False       # True while inhibit()/send() drive the lines
        self._monitor_task = None
        self._recv_ptr = 0
        self._last_frame_end = 0        # cycle of the last 11th rise (or abort), T5 baseline

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self._monitor_task = cocotb.start_soon(self.run())
        return self._monitor_task

    def stop(self) -> None:
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            self._monitor_task = None

    # ------------------------------------------------------------ small helpers
    def _c(self) -> int:
        return self.bus.resolved(self.clk)

    def _d(self) -> int:
        return self.bus.resolved(self.data)

    def _err(self, msg: str) -> None:
        self.errors.append(f"cycle {self.bus.cycle}: {msg}")

    def _check(self, label: str, dt_cycles: int, lo_us: float, hi_us: float) -> None:
        if not (lo_us * self.us <= dt_cycles <= hi_us * self.us):
            self._err(f"{label} = {dt_cycles / self.us:.2f} us, expected [{lo_us}, {hi_us}] us")

    async def _cycles(self, n: int) -> None:
        for _ in range(int(n)):
            await self.bus.wait_cycle()

    def _drive(self, bit: int) -> None:
        """Open drain: 0 pulls DATA low, 1 releases it."""
        self.bus.set_input(self.data, 0 if bit == 0 else None)

    async def _wait_until(self, predicate, timeout_cycles: int, what: str) -> int:
        for _ in range(int(timeout_cycles)):
            await self.bus.wait_cycle()
            if predicate():
                return self.bus.cycle
        raise Ps2ProtocolError(f"cycle {self.bus.cycle}: timeout waiting for {what}")

    # ------------------------------------------------------------ device -> host monitor
    async def run(self) -> None:
        """Runs for the model's whole life. Detects a start bit (DATA falls
        while CLK reads high, outside any host-driven interval) and hands
        off to `_capture_frame`; otherwise just tracks levels."""
        last_c, last_d = self._c(), self._d()
        while True:
            await self.bus.wait_cycle()
            if self._host_active:
                last_c, last_d = self._c(), self._d()
                continue
            c, d = self._c(), self._d()
            if last_c == 1 and c == 0:
                self._err("device CLK fall with no start bit (IBM Fig 8: every frame begins with the start bit)")
            if last_c == 1 and c == 1 and last_d == 1 and d == 0:
                idle_for = self.bus.cycle - self._last_frame_end
                if idle_for < T5_MIN_US * self.us:
                    self._err(f"T5 idle before start bit = {idle_for / self.us:.2f} us (< {T5_MIN_US} us)")
                await self._capture_frame()
                last_c, last_d = self._c(), self._d()
                continue
            last_c, last_d = c, d

    async def _capture_frame(self) -> None:
        """Entered the cycle DATA fell for the start bit (CLK still high).
        Unlike the host->device direction (10 data-clocks + a line-control
        clock, with no clock needed for the host's own start bit, since the
        device is the one watching for it), the device clocks its own start
        bit through like any other: 11 total falls (start, d0..d7, parity,
        stop) -- IBM Figure 8 / "System Receiving Data" step 7.

        One combined per-cycle pass watches CLK and DATA together (a fall,
        a rise, and a DATA change while CLK stays high all have to be told
        apart in the *same* cycle loop, not by three independent waiters
        each separately hunting for "the next" fall/rise/change -- two
        waiters racing for the same edge would let one of them consume it
        before the other ever sees it). A DATA change is only meaningful
        when it actually happens (two adjacent bits of the same value never
        produce one, and Figure 8's T1 is then simply not checkable, not
        violated -- `have_change` guards that)."""
        t_data_change = self.bus.cycle
        have_change = True
        bits: list[int] = []
        last_fall: int | None = None
        last_rise: int | None = None
        prev_c, prev_d = self._c(), self._d()
        while True:
            await self.bus.wait_cycle()
            if self._host_active:
                if len(bits) < 11:           # inhibit within the first 10 clocks: the device must abort
                    self.aborted.append((self.bus.cycle, len(bits)))
                return                       # after fall 11 the byte is delivered (8042 post-frame inhibit)
            c, d = self._c(), self._d()
            if prev_c == 1 and c == 0:                          # CLK fall: bit boundary
                if have_change:
                    self._check(f"T1 bit{len(bits)}", self.bus.cycle - t_data_change, *T1_WINDOW)
                if last_rise is not None:
                    self._check(f"T4 bit{len(bits) - 1}", self.bus.cycle - last_rise, *T_HIGH)
                bits.append(d)
                last_fall = self.bus.cycle
                if len(bits) == 11:          # the host reads the stop bit here: the frame is complete
                    self._deliver(bits, last_fall)
            elif prev_c == 0 and c == 1:                        # CLK rise: end of the low phase
                if last_fall is not None:
                    self._check(f"T3 bit{len(bits) - 1}", self.bus.cycle - last_fall, *T_LOW)
                last_rise = self.bus.cycle
                have_change = False
                if len(bits) == 11:
                    break
            elif c == 0 and d != prev_d:
                self._err("DATA changed while CLK low (IBM Fig 8: DATA changes while CLK is high)")
            elif c == 1 and d != prev_d:                        # DATA set up for the next bit
                if last_rise is not None:
                    dt = self.bus.cycle - last_rise
                    if dt < T2_MIN_US * self.us:
                        self._err(f"T2 rise->DATA change = {dt / self.us:.2f} us (< {T2_MIN_US} us)")
                t_data_change = self.bus.cycle
                have_change = True
            prev_c, prev_d = c, d
        self._last_frame_end = last_rise

    def _deliver(self, bits: list[int], cycle: int) -> None:
        ok = bits[0] == 0 and bits[10] == 1 and (sum(bits[1:10]) & 1) == 1
        if not ok:
            self._err(f"bad frame bits {bits}")
            return
        byte = sum(b << i for i, b in enumerate(bits[1:9]))
        self.received.append((cycle, byte))
        self.log.append(("rx", cycle, byte))

    # ------------------------------------------------------------ host actions
    async def inhibit(self, us: float) -> None:
        """Hold CLK low for `us` microseconds, then release. If a device
        frame is in flight, the monitor sees `_host_active` and records an
        abort instead of flagging a protocol error -- this is how a real
        8042 interrupts a keyboard mid-byte."""
        self._host_active = True
        self.bus.set_input(self.clk, 0)
        await self._cycles(us * self.us)
        self.bus.set_input(self.clk, None)
        self._last_frame_end = self.bus.cycle    # T5: CLK high > 50 us before the next start bit
        self._host_active = False

    async def send(self, byte: int, *, bad_parity: bool = False, framing_error: bool = False,
                    inhibit_us: float = 100, abort_after: int | None = None,
                    sample_at_us: float | None = None,
                    data_window: tuple[float, float] | None = None) -> bool | None:
        """Host -> device frame (Figure 9 / "System Sending Data"). Returns
        True/False for ACK (the line-control bit), or None if the host
        aborted its own transmission (`abort_after`).

        `data_window=(lo_us, hi_us)` (normally `SAMPLE_WINDOW`) is the strict
        host: after each device CLK rise it drives the *complement* of the
        bit, switches to the bit at `lo_us` after the rise, holds it through
        `hi_us` (inclusive, to the cycle) and switches back to the
        complement one cycle later. The standard promises the bit only
        inside the 5-25 us window the device samples in (Figure 9), so a
        device that samples before `lo_us` or after `hi_us` reads the wrong
        value on bits 0 to 8. The stop bit is held through the end of the
        window and then released, as in the default mode, so a late sample
        of the stop bit alone is not detected.
        Without it (the default) DATA is set `sample_at_us` (default 5) after
        the fall and held until the next fall, so any sample point in the
        high phase reads the right bit."""
        self._host_active = True
        self.bus.set_input(self.clk, 0)               # inhibit: request to send
        await self._cycles(inhibit_us * self.us)
        self.bus.set_input(self.data, 0)               # start bit
        await self._cycles(5 * self.us)
        self.bus.set_input(self.clk, None)              # release: device clocks the frame in
        t_rts_released = self.bus.cycle

        parity = 1 ^ (bin(byte & 0xFF).count("1") & 1)
        if bad_parity:
            parity ^= 1
        bits = [(byte >> i) & 1 for i in range(8)] + [parity, 0 if framing_error else 1]

        last_rise = None
        held = 0                        # cycles after the last rise for which the stop bit was already held
        for k in range(10):
            f = await self._wait_until(lambda: self._c() == 0, LEAD_MAX_MS * 1000 * self.us,
                                        f"device CLK fall {k + 1}")
            if k == 0 and f - t_rts_released > LEAD_MAX_MS * 1000 * self.us:
                self._err(f"RTS -> first device CLK fall = {(f - t_rts_released) / self.us:.1f} us "
                          f"(> {LEAD_MAX_MS} ms)")
            if last_rise is not None:
                self._check(f"host->dev T_high clk{k}", f - last_rise, *T_HIGH)
            if abort_after is not None and k == abort_after:
                self.bus.set_input(self.clk, 0)
                self.bus.set_input(self.data, None)
                await self._cycles(110 * self.us)       # IBM: an abort of >=100 us
                self.bus.set_input(self.clk, None)
                self._last_frame_end = self.bus.cycle
                self._host_active = False
                self.log.append(("host_abort", self.bus.cycle, k))
                return None
            if data_window is not None:
                lo_us, hi_us = data_window
                r = await self._wait_until(lambda: self._c() == 1, 100 * self.us, f"device CLK rise {k + 1}")
                self._drive(1 - bits[k])
                await self._cycles(lo_us * self.us)
                self._drive(bits[k])
                await self._cycles(int(hi_us * self.us) - int(lo_us * self.us) + 1)   # the bit is on the line through r + hi_us * us
                held = int(hi_us * self.us) + 1
                if k < 9:
                    self._drive(1 - bits[k])
            elif sample_at_us == "late":                  # data settles just under the 1 us ceiling
                r = await self._wait_until(lambda: self._c() == 1, 100 * self.us, f"device CLK rise {k + 1}")
                await self._cycles(0.9 * self.us)
                self.bus.set_input(self.data, 0 if bits[k] == 0 else None)
            else:
                await self._cycles((sample_at_us if sample_at_us is not None else 5) * self.us)
                self.bus.set_input(self.data, 0 if bits[k] == 0 else None)
                r = await self._wait_until(lambda: self._c() == 1, 100 * self.us, f"device CLK rise {k + 1}")
            self._check(f"host->dev T_low clk{k + 1}", r - f, *T_LOW)
            last_rise = r

        # Hold the stop bit through its own sample window (Figure 9's sample
        # offset is at most 25 us into a >=30 us high period) before
        # releasing DATA for the device's line-control bit -- releasing
        # right at the rise would let a framing_error=True stop bit (0,
        # actively driven) read back as 1 by the time the device samples it.
        await self._cycles(max(0, (SAMPLE_WINDOW[1] + 1) * self.us - held))
        self.bus.set_input(self.data, None)

        # A well-formed frame's line-control bit is on the very next clock.
        # A framing error (stop bit 0) is different: "Data Input" has the
        # device keep clocking, sampling DATA on each one, until it finds
        # DATA released, and *that* clock's own fall is the line-control
        # one (the ACK/no-ACK bit shows up right at a fall, whichever clock
        # it turns out to be) -- so watch every fall for DATA already low,
        # rather than assuming the first one after the stop bit is it.
        ack = False
        r11 = None
        for _ in range(17):
            f11 = await self._wait_until(lambda: self._c() == 0, 100 * self.us, "line-control CLK fall")
            ack = self._d() == 0
            r11 = await self._wait_until(lambda: self._c() == 1, 100 * self.us, "line-control CLK rise")
            self._check("host->dev T_low ack", r11 - f11, *T_LOW)
            if ack:
                await self._wait_until(lambda: self._d() == 1, 100 * self.us, "line-control release")
                break

        self._host_active = False
        self._last_frame_end = r11
        self.log.append(("tx", self.bus.cycle, byte, ack))
        if not ack:
            self._err("no ACK (line-control bit) from device")
        return ack

    async def recv(self, timeout_us: float = 25_000) -> int:
        """Blocks for the next device->host byte the monitor has not yet
        handed out; raises on timeout."""
        if self._recv_ptr >= len(self.received):
            await self._wait_until(lambda: len(self.received) > self._recv_ptr,
                                    timeout_us * self.us, "device byte")
        byte = self.received[self._recv_ptr][1]
        self._recv_ptr += 1
        return byte
