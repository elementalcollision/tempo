"""Gate-level simulation X-initialisation (test/README.md "Gate-level").

A flattened netlist starts with every flop at X. Synchronous reset logic is
supposed to drive each D input to its reset value, but 4-state simulation
cannot always see that: synthesis is free to produce D = f(rst, q) that is
constant for every real q yet evaluates to X when q is X (sprint-6h's
timed-output queue counter is one such case: D = ~(q | ~q) during reset).
Silicon has no X, so this is purely a simulation artefact; the standard cure
is to give the flops a known value at power-up. force_flops() forces every
flop output in the netlist to 0 for a few cycles of reset and releases the
forces while reset is still asserted, so every D input is then evaluated
from known values and the flops capture their real reset values before
reset is released.
"""
from __future__ import annotations

import pathlib
import re

from cocotb.handle import Force, Release
from cocotb.triggers import ClockCycles

_Q_PINS = ("Q", "Q_N")
_SEQ = re.compile(r"^\s*(sg13cmos5l_(?:s?df|dl)\w+)\s+(\S+)\s*\(([^;]*?)\);", re.S | re.M)


def flop_outputs(netlist: pathlib.Path) -> set[str]:
    """Names (as cocotb sees them) of every flop/latch output net in the netlist."""
    text = netlist.read_text()
    nets: set[str] = set()
    for m in _SEQ.finditer(text):
        for pin, net in re.findall(r"\.(\w+)\s*\(\s*([^()]*?)\s*\)", m.group(3)):
            if pin in _Q_PINS:
                nets.add(net.strip().lstrip("\\").rstrip())
    return nets


async def force_flops(dut, top, clk, netlist: pathlib.Path, cycles: int = 4) -> int:
    """Force all flop outputs under `top` to 0 for `cycles` clocks, then release.
    Call while reset is asserted, with at least a few reset cycles still to
    come. Returns the number of flops forced."""
    wanted = flop_outputs(netlist)
    handles = [h for h in top if h._name in wanted]
    for h in handles:
        h.value = Force(0)
    await ClockCycles(clk, cycles)
    for h in handles:
        h.value = Release()
    return len(handles)
