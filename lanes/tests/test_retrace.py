"""M7: the retrace netlist -- connectivity only from RETRACE's independent GDS
extraction of TEMPO's v0.3 layout (lanes.retrace_netlist), never from a
placed-and-routed netlist -- as the simulated design: the same gate/flop
counts as the signoff netlist (compiled from the same GDS's DEF/nl.v), names
recovered by the same mechanism and exactly as successfully as signoff's
(net labels come from the DEF -- the same labels OpenROAD itself wrote into
nl.v -- so lanes.names.recover finds precisely the handful of placement-
renamed bits it finds for signoff, none ambiguous; see the module docstring
of lanes/retrace_netlist.py), a few seeds match the ISS on it, and its
readout equals signoff's for those seeds (the two share only the GDS's
design and the DEF's labels: the connectivity of one comes from the GDS,
of the other from the routed netlist)."""

import numpy as np
import pytest

from lanes import sim_cpu
from lanes.jobs import run_chunk
from lanes.netlist import load_program
from lanes.readout import READOUT_NAMES
from lanes.run import calibrate_start
from lanes.tests.buildenv import REASON, can_load

# built here (Yosys, lanes/build/retrace.v -- generated once by lanes.retrace_netlist under RETRACE's own
# Python, see the module docstring there -- and the liberty file), or copied with its record (buildenv.can_load)
pytestmark = pytest.mark.skipif(not (can_load("generic") and can_load("signoff") and can_load("retrace")),
                                reason=REASON)


@pytest.fixture(scope="module")
def progs():
    return load_program("generic"), load_program("signoff"), load_program("retrace")


def test_retrace_structure(progs):
    g, s, r = progs
    assert r.stats["gates"] == s.stats["gates"]
    assert r.stats["flops"] == s.stats["flops"]
    # retrace.v's net labels come from the DEF (lanes.retrace_netlist), the same labels OpenROAD itself
    # wrote into nl.v (test/gate_level_netlist.v) for signoff -- so load_program("retrace")'s recovery
    # (lanes.names, unchanged, unconditional for any which != "generic") sees exactly what signoff's does:
    # the same handful of placement-renamed bits (POUT[15:10]), none ambiguous, on either program
    assert set(r.stats["recovered_names"]) == set(s.stats["recovered_names"])
    assert r.stats["recovered_ambiguous"] == {}
    assert s.stats["recovered_ambiguous"] == {}
    for nm in READOUT_NAMES:            # every bit sim_cpu.NetlistLanes reads out is fully resolved, both programs
        assert (r.names[nm] >= 0).all()
        assert (s.names[nm] >= 0).all()
    assert calibrate_start(r)[0] == 0


def test_retrace_equals_iss_and_signoff(progs):
    _, s, r = progs
    pk = run_chunk((list(range(1, 33)), 60, 3, 2, 16384, 1, 0, 32))
    assert all(p.iss_status == "done" for p in pk), "a seed ran past the horizon; widen it, not the test"
    iss_vec = np.stack([p.iss for p in pk])
    vec = []
    for p in (s, r):
        nl = sim_cpu.NetlistLanes(p, 1, post_cycles=64, max_cycles=16384)
        for lane, q in enumerate(pk):
            nl.load_arrays(lane, q.words, q.wave, q.sch, q.threads, q.seed)
        nl.run_until_done()
        vec.append(nl.result_vectors(np.arange(len(pk))))
    assert np.array_equal(vec[0], iss_vec)         # signoff already matches the ISS (test_signoff.py, M5)
    assert np.array_equal(vec[1], iss_vec)         # retrace matches the ISS too
    assert np.array_equal(vec[0], vec[1])          # ... and equals signoff's readout seed for seed
