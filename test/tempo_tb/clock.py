"""start_clock: the system tests' shared clock driver.

cocotb 2.0.1's Clock defaults to its Python implementation unless
COCOTB_TRUST_INERTIAL_WRITES is set, and that costs two Timer callbacks,
about two ReadWrite callbacks and four task resumes on every simulated
cycle. impl="gpi" drives the same waveform from the simulator side with
none of that, which takes 11-20% of the instructions out of an RTL
system-test run; the recorded boundary traces (test/tb.v, `make REC=yes`)
are byte-identical either way. COCOTB_TRUST_INERTIAL_WRITES=1 would be
faster still but is not an equivalent: it moves a few input writes by a
cycle. Gate-level runs (TEMPO_GL_NETLIST) keep cocotb's default clock,
as before: the equivalence above was recorded in RTL.
"""

from __future__ import annotations

import os

import cocotb
from cocotb.clock import Clock

# TEMPO_TB_NO_SHORTCUTS (make SHORTCUTS=no) keeps cocotb's default clock in
# RTL too, as before 3d3ec56, for re-recording that equivalence.
_IMPL = None if (os.environ.get("TEMPO_GL_NETLIST")
                 or os.environ.get("TEMPO_TB_NO_SHORTCUTS")) else "gpi"


def start_clock(dut, period_ns: float) -> None:
    """Start `dut.clk` at `period_ns`: simulator-side in RTL, cocotb's default
    at gate level."""
    cocotb.start_soon(Clock(dut.clk, period_ns, unit="ns", impl=_IMPL).start())
