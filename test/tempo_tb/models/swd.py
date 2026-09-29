"""SWD (ARM ADIv5.2 SWJ-DP / SW-DP, SWD protocol v1, DPv1) peer model,
written directly from the standard (docs/spec/VERIFICATION.md section 4 --
not derived from TEMPO firmware or from fw/examples/swd_probe.s).

Talks through a `pinbus`-shaped object: `resolved(pin)`, `set_input(pin,
value)`, `get_output(pin) -> (value, oe)`, `cycle`, `async wait_cycle()`,
`watch(...)` -- see tempo_tb/models/uart.py for the interface contract.

Implements:
  * SWJ-DP front end: detects the JTAG-to-SWD switch sequence (>=50 ones,
    0xE79E LSB-first, >=2 more cycles) and the line-reset sequence (>=50
    ones then >=2 zeros), per ARM IHI 0031 ("ADIv5.2") section B5. A line
    reset also locks the DP out (section B4.3.2) until DPIDR (APnDP=0,
    RnW=1, A=0x0) is read: any other request attempted first is a
    protocol violation recorded in `.errors`, catching a firmware
    regression that skips the mandatory post-reset DPIDR read.
  * SW-DP protocol (section B4.3): an 8-bit request (start, APnDP, RnW,
    A[2:3], parity, stop, park), a turnaround, a 3-bit ACK, a data phase
    (32 bits + parity) whose direction depends on RnW, a trailing
    turnaround. Host-drive and turnaround-window violations are recorded
    in `.errors`.
  * A DPv1 SW-DP register file: DPIDR (RO), CTRL/STAT (with the
    CSYSPWRUPACK/CDBGPWRUPACK bits mirroring the REQ bits a host writes,
    and the STICKYERR/STICKYCMP/STICKYORUN/WDATAERR sticky flags clearable
    through ABORT), SELECT, ABORT (WO), RDBUFF and RESEND.
  * A minimal MEM-AP stub selected through SELECT (APBANKSEL): bank 0x0
    exposes CSW/TAR/-/DRW at A = 0x0/0x4/0x8/0xC (a plain read/write
    register, not a real memory bus); bank 0xF's A = 0xC reads a fixed IDR.
    Genuine ADIv5 posted-read semantics: an AP read's data phase carries
    the *previous* posted value; RDBUFF (or the next AP read) delivers the
    one just requested.
  * Injectable WAIT, FAULT and RDATA-parity-error responses, for the
    negative tests VERIFICATION.md calls for.
"""

from __future__ import annotations

import cocotb

__all__ = ["SwDpModel", "SwdProtocolError"]

_SWITCH_SEQ = [(0xE79E >> i) & 1 for i in range(16)]  # LSB first (ADIv5 B5.3)

_ABORT_STKCMPCLR = 1 << 1
_ABORT_STKERRCLR = 1 << 2
_ABORT_WDERRCLR = 1 << 3
_ABORT_ORUNERRCLR = 1 << 4

_CTRL_STICKYORUN = 1 << 1
_CTRL_STICKYCMP = 1 << 4
_CTRL_STICKYERR = 1 << 5
_CTRL_WDATAERR = 1 << 7
_CTRL_CDBGPWRUPREQ = 1 << 28
_CTRL_CDBGPWRUPACK = 1 << 29
_CTRL_CSYSPWRUPREQ = 1 << 30
_CTRL_CSYSPWRUPACK = 1 << 31

MEMAP_IDR_STUB = 0x24770011  # a plausible Cortex-M-class MEM-AP IDR, for the bank-0xF stub


def _parity(x: int) -> int:
    return bin(x).count("1") & 1


class SwdProtocolError(Exception):
    pass


class SwDpModel:
    """One SW-DP (with a MEM-AP stub) behind an SWJ-DP front end."""

    def __init__(self, pinbus, swclk: int, swdio: int, dpidr: int = 0x2BA01477):
        self.pinbus = pinbus
        self.swclk, self.swdio = swclk, swdio
        self.dpidr = dpidr
        self.select = 0
        self.ctrl = 0
        self.ap = {0x0: 0, 0x4: 0, 0xC: 0}   # CSW, TAR, DRW (bank 0)
        self._ap_posted = 0
        self._last_read = 0                  # for RESEND (ADIv5 B4.3.4)

        self.errors: list[str] = []
        self.log: list[tuple[int, str]] = []
        self.oe_changes: list[tuple[int, int]] = []

        self.wait_count = 0        # next N transactions ACK as WAIT
        self.fault_once = False    # next transaction ACKs as FAULT (sets STICKYERR)
        self.bad_parity_count = 0  # next N successful reads get a flipped RDATA parity bit

        self.mode = "JTAG"          # JTAG -> SWD once the switch sequence is seen
        self._hist: list[int] = []
        self._ones = 0
        self._reset_armed = False
        self._zeros_after = 0
        self._dpidr_locked_out = False   # ADIv5 B4.3.2: DPIDR must be read first after a line reset
        self._state = "IDLE"
        self._prev_bit = 1
        self._hdr: list[int] = []
        self._plan = None
        self._k = 0
        self._drive_val: int | None = None
        self._last_oe: int | None = None

        pinbus.watch(swclk, swdio)
        pinbus.set_input(swdio, None)
        self._task = None

    def start(self):
        self._task = cocotb.start_soon(self.run())
        return self._task

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def run(self) -> None:
        p = self.pinbus
        last_ck = p.resolved(self.swclk)
        while True:
            c = await p.wait_cycle()
            oe = p.get_output(self.swdio)[1]
            if oe != self._last_oe:
                self.oe_changes.append((c, oe))
                self._last_oe = oe
            ck = p.resolved(self.swclk)
            if ck == 1 and last_ck == 0:
                self._edge(c, p.resolved(self.swdio), oe)
                if self._drive_val is not None:
                    p.set_input(self.swdio, self._drive_val)
                else:
                    p.set_input(self.swdio, None)
            last_ck = ck

    def _drive(self, v: int | None) -> None:
        self._drive_val = v

    # ------------------------------------------------------------------
    def _edge(self, c: int, bit: int, oe: bool) -> None:
        if self.mode == "JTAG":
            self._hist.append(bit)
            h = self._hist
            if len(h) >= 66 and h[-16:] == _SWITCH_SEQ and all(h[-66:-16]):
                self.mode = "SWD"
                self.log.append((c, "JTAG-to-SWD switch recognised"))
                self._ones = 0
            return
        # line-reset detector runs in parallel with the protocol state machine
        if bit:
            self._ones += 1
        else:
            if self._ones >= 50:
                self._reset_armed = True
                self._zeros_after = 0
            self._ones = 0
            if self._reset_armed:
                self._zeros_after += 1
                if self._zeros_after == 2:
                    self._reset_armed = False
                    self._state = "IDLE"
                    self._dpidr_locked_out = True
                    self.log.append((c, "line reset"))
                    return
        if self._ones >= 50 and self._state != "IDLE":
            self._state = "IDLE"
        st = self._state
        prev, self._prev_bit = self._prev_bit, bit
        if st == "IDLE":
            if bit and prev == 0 and not self._reset_armed:
                if not oe:
                    self.errors.append(f"cycle {c}: start bit not driven by host")
                self._state, self._hdr = "HDR", [1]
            return
        if st == "HDR":
            if not oe:
                self.errors.append(f"cycle {c}: request-header bit not driven by host")
            self._hdr.append(bit)
            if len(self._hdr) == 8:
                h = self._hdr
                ok = h[0] == 1 and h[6] == 0 and h[7] == 1 and (h[1] ^ h[2] ^ h[3] ^ h[4]) == h[5]
                if not ok:
                    self.errors.append(f"cycle {c}: bad request header {h}")
                    self._state = "IDLE"
                    return
                apndp, rnw, a = h[1], h[2], (h[3] | (h[4] << 1)) << 2
                self.log.append((c, f"request APnDP={apndp} RnW={rnw} A={a:#x}"))
                if self._dpidr_locked_out:
                    if apndp == 0 and rnw == 1 and a == 0x0:
                        self._dpidr_locked_out = False
                    else:
                        self.errors.append(
                            f"cycle {c}: DP accessed (APnDP={apndp} RnW={rnw} A={a:#x}) "
                            "before DPIDR was read after a line reset (ADIv5 B4.3.2)"
                        )
                self._plan = (apndp, rnw, a)
                self._state, self._k = "TRN1", 0
            return
        apndp, rnw, a = self._plan
        if st == "TRN1":                        # R_8: host must have released SWDIO
            if oe:
                self.errors.append(f"cycle {c}: host still driving at the request->ACK turnaround")
            self._ack = self._next_ack(apndp, rnw, a)
            self._drive(self._ack[0])
            self._state, self._k = "ACK", 1
            return
        if st == "ACK":
            if oe:
                self.errors.append(f"cycle {c}: host driving during ACK")
            if self._k < 3:
                self._drive(self._ack[self._k])
                self._k += 1
                return
            ackval = self._ack[0] | (self._ack[1] << 1) | (self._ack[2] << 2)
            if ackval != 0b001:               # WAIT/FAULT/invalid: no data phase
                self._drive(None)
                self._state = "TRN2_NODATA"
                return
            if rnw:
                v = self._read_value(apndp, a)
                flip = 1 if self.bad_parity_count > 0 else 0
                self.bad_parity_count = max(0, self.bad_parity_count - 1)
                self._rbits = [(v >> i) & 1 for i in range(32)]
                self._rbits.append(_parity(v) ^ flip)
                self._drive(self._rbits[0])
                self._state, self._k = "RDATA", 1
            else:
                self._drive(None)
                self._state, self._wbits = "TRN2W", []
            return
        if st == "RDATA":
            if oe:
                self.errors.append(f"cycle {c}: host driving during the read data phase")
            if self._k < 33:
                self._drive(self._rbits[self._k])
                self._k += 1
            else:
                self._drive(None)
                self._state = "TRN2R"
            return
        if st in ("TRN2R", "TRN2_NODATA"):
            if oe:
                self.errors.append(f"cycle {c}: host driving at the trailing turnaround")
            self._state = "IDLE"
            return
        if st == "TRN2W":
            if oe:
                self.errors.append(f"cycle {c}: host driving at the write turnaround")
            self._state = "WDATA"
            return
        if st == "WDATA":
            if not oe:
                self.errors.append(f"cycle {c}: write-data bit not driven by host")
            self._wbits.append(bit)
            if len(self._wbits) == 33:
                v = sum(b << i for i, b in enumerate(self._wbits[:32]))
                if _parity(v) != self._wbits[32]:
                    self.errors.append(f"cycle {c}: write-data parity error")
                self.log.append((c, f"write APnDP={apndp} A={a:#x} data={v:#x}"))
                self._do_write(apndp, a, v)
                self._state = "IDLE"
            return

    # ------------------------------------------------------------------
    def _next_ack(self, apndp: int, rnw: int, a: int) -> list[int]:
        if self.wait_count > 0:
            self.wait_count -= 1
            return [0, 1, 0]                 # WAIT = 0b010
        if self.fault_once:
            self.fault_once = False
            self.ctrl |= _CTRL_STICKYERR
            return [0, 0, 1]                 # FAULT = 0b100
        return [1, 0, 0]                     # OK = 0b001

    def _read_value(self, apndp: int, a: int) -> int:
        if not apndp:
            if a == 0x0:
                v = self.dpidr
            elif a == 0x4:
                v = self.ctrl
            elif a == 0x8:
                return self._last_read         # RESEND: the last read's data again (ADIv5 B4.3.4)
            elif a == 0xC:
                v = self._ap_posted            # RDBUFF: whatever is currently posted
            else:
                v = 0
            self._last_read = v
            return v
        # AP read: return the *previous* posted value, then post this one (ADIv5 B2.2.2)
        v = self._ap_posted
        bank = (self.select >> 4) & 0xF
        if bank == 0xF and a == 0xC:
            self._ap_posted = MEMAP_IDR_STUB
        else:
            self._ap_posted = self.ap.get(a, 0)
        self._last_read = v
        return v

    def _do_write(self, apndp: int, a: int, v: int) -> None:
        if not apndp:
            if a == 0x0:                      # ABORT
                if v & _ABORT_STKCMPCLR:
                    self.ctrl &= ~_CTRL_STICKYCMP
                if v & _ABORT_STKERRCLR:
                    self.ctrl &= ~_CTRL_STICKYERR
                if v & _ABORT_WDERRCLR:
                    self.ctrl &= ~_CTRL_WDATAERR
                if v & _ABORT_ORUNERRCLR:
                    self.ctrl &= ~_CTRL_STICKYORUN
                return
            if a == 0x4:                      # CTRL/STAT
                ack = 0
                if v & _CTRL_CDBGPWRUPREQ:
                    ack |= _CTRL_CDBGPWRUPACK
                if v & _CTRL_CSYSPWRUPREQ:
                    ack |= _CTRL_CSYSPWRUPACK
                sticky = self.ctrl & (_CTRL_STICKYORUN | _CTRL_STICKYCMP | _CTRL_STICKYERR | _CTRL_WDATAERR)
                self.ctrl = (v & (_CTRL_CDBGPWRUPREQ | _CTRL_CSYSPWRUPREQ)) | ack | sticky
                return
            if a == 0x8:                      # SELECT
                self.select = v
                return
            return
        bank = (self.select >> 4) & 0xF
        if bank == 0x0 and a in self.ap:
            self.ap[a] = v
