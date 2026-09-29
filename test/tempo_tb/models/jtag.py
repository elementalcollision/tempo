"""JTAG (IEEE Std 1149.1) peer model: a chain of TAP controllers, written
directly from the standard's TAP state diagram and mandatory register
behaviour (docs/spec/VERIFICATION.md section 4 -- not derived from TEMPO
firmware or from fw/examples/jtag_probe.s).

Both classes talk through a `pinbus`-shaped object: `resolved(pin)`,
`set_input(pin, value)`, `cycle`, `async wait_cycle()` -- see
tempo_tb/models/uart.py for the full interface contract.

Each :class:`JtagTap` implements exactly the parts of IEEE 1149.1 that a
probe's chain-discovery and generic IR/DR scan need:

  * the 16-state TAP controller (Test-Logic-Reset, Run-Test/Idle, and the
    Select/Capture/Shift/Exit1/Pause/Exit2/Update sequences for both IR and
    DR), advanced on every TCK rising edge from the sampled TMS;
  * mandatory IDCODE behaviour (clause 11.5 / annex): the instruction
    register's Capture-IR state loads a fixed pattern whose LSB is 1
    (modelled as 0b01); an all-1s instruction, and (optionally) a device
    with no IDCODE register at all, both select BYPASS; BYPASS's
    Capture-DR loads a single 0 bit; a real IDCODE register is 32 bits
    wide and its Capture-DR loads the device's IDCODE (whose bit 0 is
    always 1, per the standard);
  * TDI shifts into IR/DR on the rising edge (LSB toward TDO first); TDO is
    updated after the falling edge, as a real TAP's registered output would
    be, and each TAP's TDO is the next TAP's TDI (TDI is nearest TDI in the
    chain the caller provides; TDO of the whole chain is the last TAP's
    output).

:class:`JtagChainModel` also records both directions of timing violation
into `.errors`: setup (TMS/TDI changing in the same cycle as the TCK rise
that samples it) and hold (TMS/TDI changing in that same cycle or the one
right after it -- i.e. held stable for less than one full cycle past the
edge).
"""

from __future__ import annotations

import cocotb

__all__ = ["JtagTap", "JtagChainModel", "JtagProtocolError"]

# IEEE 1149.1 TAP state diagram (clause 6, figure 6-1): {state: (tms=0, tms=1)}.
_NEXT = {
    "TLR": ("RTI", "TLR"), "RTI": ("RTI", "SelDR"),
    "SelDR": ("CapDR", "SelIR"),
    "CapDR": ("ShDR", "Ex1DR"), "ShDR": ("ShDR", "Ex1DR"),
    "Ex1DR": ("PauDR", "UpdDR"), "PauDR": ("PauDR", "Ex2DR"),
    "Ex2DR": ("ShDR", "UpdDR"), "UpdDR": ("RTI", "SelDR"),
    "SelIR": ("CapIR", "TLR"),
    "CapIR": ("ShIR", "Ex1IR"), "ShIR": ("ShIR", "Ex1IR"),
    "Ex1IR": ("PauIR", "UpdIR"), "PauIR": ("PauIR", "Ex2IR"),
    "Ex2IR": ("ShIR", "UpdIR"), "UpdIR": ("RTI", "SelDR"),
}

_CAPTURE_IR_PATTERN = 0b01  # mandatory: IR capture's LSB is always 1 (clause 7.2.1e)


class JtagProtocolError(Exception):
    pass


class JtagTap:
    """One IEEE 1149.1 TAP. `idcode=None` models a device with no IDCODE
    register at all (permitted by the standard): it is always in BYPASS,
    whatever instruction is shifted into it. `idcode_instr` is the
    device-specific instruction opcode (width `irlen` bits) that selects
    the IDCODE register; any other instruction (including the mandatory
    all-1s BYPASS opcode) selects the 1-bit BYPASS register."""

    def __init__(self, irlen: int, idcode: int | None, idcode_instr: int, state: str = "TLR"):
        if idcode is not None and (idcode & 1) == 0:
            raise ValueError("a real IDCODE's bit 0 must be 1 (IEEE 1149.1 clause 11.5)")
        self.irlen = irlen
        self.idcode = idcode
        self.idcode_instr = idcode_instr
        self.state = state
        self.instr = idcode_instr if idcode is not None else (1 << irlen) - 1
        self.ir = 0
        self.dr = 0
        self.drlen = 1
        self.tdo: int | None = None

    def _bypass_selected(self) -> bool:
        return self.idcode is None or self.instr != self.idcode_instr

    def rise(self, tms: int, tdi: int) -> None:
        s = self.state
        if s == "CapDR":
            if self._bypass_selected():
                self.dr, self.drlen = 0, 1
            else:
                self.dr, self.drlen = self.idcode, 32
        elif s == "ShDR":
            self.dr = (self.dr >> 1) | (tdi << (self.drlen - 1))
        elif s == "CapIR":
            self.ir = _CAPTURE_IR_PATTERN
        elif s == "ShIR":
            self.ir = (self.ir >> 1) | (tdi << (self.irlen - 1))
        self.state = _NEXT[s][tms & 1]
        if self.state == "TLR":
            self.instr = self.idcode_instr if self.idcode is not None else (1 << self.irlen) - 1

    def fall(self) -> None:
        if self.state == "UpdIR":
            self.instr = self.ir
        if self.state == "ShDR":
            self.tdo = self.dr & 1
        elif self.state == "ShIR":
            self.tdo = self.ir & 1
        else:
            self.tdo = None


class JtagChainModel:
    """A chain of :class:`JtagTap`, `taps[0]` nearest TDI, `taps[-1]`
    nearest TDO. Watches tck/tms/tdi/tdo on `pinbus` and records timing
    violations into `.errors`: setup (TMS or TDI changing in the same
    cycle as the TCK rise that samples it) and hold (TMS or TDI changing
    in that same cycle or the one right after -- i.e. less than one full
    cycle held stable past the edge)."""

    def __init__(self, pinbus, tck: int, tms: int, tdi: int, tdo: int, taps: list[JtagTap]):
        self.pinbus = pinbus
        self.tck, self.tms, self.tdi, self.tdo = tck, tms, tdi, tdo
        self.taps = taps
        self.rises: list[int] = []
        self.errors: list[str] = []
        self._last_change = {tms: -99, tdi: -99}
        self._last_rise: int | None = None
        pinbus.watch(tck, tms, tdi, tdo)
        pinbus.set_input(tdo, None)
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
        last = {self.tck: 0, self.tms: p.resolved(self.tms), self.tdi: p.resolved(self.tdi)}
        while True:
            c = await p.wait_cycle()
            now = {k: p.resolved(k) for k in (self.tck, self.tms, self.tdi)}
            for k in (self.tms, self.tdi):
                if now[k] != last[k]:
                    if self._last_rise is not None and c - self._last_rise <= 1:
                        self.errors.append(f"cycle {c}: hold violation on pin {k}")
                    self._last_change[k] = c
            if now[self.tck] != last[self.tck]:
                if now[self.tck] == 1:
                    for k in (self.tms, self.tdi):
                        if c - self._last_change[k] < 1:
                            self.errors.append(f"cycle {c}: setup violation on pin {k}")
                    self._last_rise = c
                    self.rises.append(c)
                    tdi = now[self.tdi]
                    outs = [t.tdo for t in self.taps]
                    for i, t in enumerate(self.taps):
                        t.rise(now[self.tms], tdi if i == 0 else (1 if outs[i - 1] is None else outs[i - 1]))
                else:
                    for t in self.taps:
                        t.fall()
                    p.set_input(self.tdo, self.taps[-1].tdo)
            last = now

    @property
    def states(self) -> list[str]:
        return [t.state for t in self.taps]
