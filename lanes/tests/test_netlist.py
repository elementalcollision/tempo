"""The netlist compiler and the bit-sliced evaluator on syn/dummy/dummy_top.v:
two counters and a bank of muxes, compiled from Yosys generic gates and from
the sg13cmos5l standard cells (syn/synth_cmos5l.sh, cell functions from the
liberty file), simulated over 64 lanes of random inputs against a Python
model of the design."""
import os
import shutil
import subprocess

import numpy as np
import pytest

from lanes import liberty, netlist
from lanes.paths import ROOT
from lanes.sim_cpu import BitSim, lane_bits, pack_lanes

YOSYS = shutil.which("yosys")
pytestmark = pytest.mark.skipif(YOSYS is None, reason="yosys not installed")
DUMMY = ROOT / "syn" / "dummy" / "dummy_top.v"


@pytest.fixture(scope="module")
def build(tmp_path_factory):
    return tmp_path_factory.mktemp("dummy")


def _generic(build):
    js = build / "dummy_generic.json"
    subprocess.run([YOSYS, "-q", "-p", f"read_verilog {DUMMY}; synth -top dummy_top; flatten; opt -purge; write_json {js}"],
                   check=True)
    return netlist.compile_json(js, top="dummy_top")


def _cells(build):
    if not os.path.exists(netlist.LIB):
        pytest.skip("sg13cmos5l liberty file not found (PDK_ROOT)")
    out = build / "syn"
    env = dict(os.environ, TOP="dummy_top", SRC_OVERRIDE=str(DUMMY), OUT_DIR=str(out))
    subprocess.run([str(ROOT / "syn" / "synth_cmos5l.sh")], env=env, check=True, capture_output=True)
    js = build / "dummy_cells.json"
    subprocess.run([YOSYS, "-q", "-p", f"read_liberty -lib {netlist.LIB}; read_verilog {out / 'dummy_top_syn.v'}; "
                    f"hierarchy -top dummy_top; flatten; write_json {js}"], check=True)
    prog = netlist.compile_json(js, top="dummy_top")
    assert any(t.startswith("sg13cmos5l_") for t in prog.stats["cells"]), "expected standard cells"
    return prog


def _simulate(prog, cycles=300, seed=0):
    """Random ui_in per lane per cycle; returns uo_out per cycle per lane."""
    sim = BitSim(prog, 1)
    rng = np.random.default_rng(seed)
    V = sim.V
    outs = []
    ins = []
    for c in range(cycles):
        ui = rng.integers(0, 256, 64, dtype=np.uint16).astype(np.uint8)
        rst_n = np.full(64, 0 if c < 2 else 1, np.uint8)
        bits = np.unpackbits(ui[None, :], axis=0, bitorder="little")          # [8, 64]
        V[prog.inputs["ui_in"]] = pack_lanes(bits)
        V[prog.inputs["rst_n"]] = pack_lanes(rst_n[None, :])
        V[prog.inputs["ena"]] = pack_lanes(np.ones((1, 64), np.uint8))
        V[prog.inputs["uio_in"]] = 0
        sim.eval_pre()
        sim.eval_main()
        ob = lane_bits(V[prog.outputs["uo_out"]])                            # [8, 64]
        outs.append(np.packbits(ob, axis=0, bitorder="little")[0])
        ins.append((ui, rst_n))
        sim.clock()
    return ins, outs


def _model(ins):
    a = np.zeros(64, np.int64)
    b = np.zeros(64, np.int64)
    outs = []
    for ui, rst_n in ins:
        en, sel = ui & 1, (ui >> 1) & 1
        outs.append(np.where(sel == 1, a, b).astype(np.uint8))
        a = np.where(rst_n == 0, 0, (a + en) & 0xFF)
        b = np.where(rst_n == 0, 0, (b + (en & sel)) & 0xFF)
    return outs


@pytest.mark.parametrize("flavour", ["generic", "cells"])
def test_dummy_against_model(build, flavour):
    prog = _generic(build) if flavour == "generic" else _cells(build)
    assert prog.stats["flops"] == 16
    ins, outs = _simulate(prog)
    exp = _model(ins)
    for c in range(2, len(outs)):
        assert np.array_equal(outs[c], exp[c]), f"cycle {c}: {outs[c][:8]} != {exp[c][:8]}"


def test_liberty_functions_parse():
    if not os.path.exists(netlist.LIB):
        pytest.skip("liberty file not found")
    cells = liberty.read_cells(netlist.LIB)
    assert len(cells) > 50
    nand = cells["sg13cmos5l_nand2_1"]
    y = nand["functions"]["Y"]
    for a in (0, 1):
        for b in (0, 1):
            assert liberty.eval_expr(y, {"A": a, "B": b}) == 1 - (a & b)
    ff = cells["sg13cmos5l_dfrbpq_1"]["ff"]
    assert ff["next_state"] == ("var", "D") and ff["clear"] is not None


@pytest.mark.parametrize("expr,env,val", [
    ("!((A1*A2)+(B1*B2)+C1)", {"A1": 1, "A2": 1, "B1": 0, "B2": 0, "C1": 0}, 0),
    ("A B'", {"A": 1, "B": 0}, 1),
    ("(A^B)|C", {"A": 1, "B": 1, "C": 0}, 0),
    ("!(A&B)", {"A": 1, "B": 1}, 0),
])
def test_parse_expr(expr, env, val):
    assert liberty.eval_expr(liberty.parse_expr(expr), env) == val


MULTIDRIVE = {"modules": {"top": {"ports": {"clk": {"direction": "input", "bits": [2]}, "a": {"direction": "input", "bits": [3]}, "b": {"direction": "input", "bits": [4]}, "c": {"direction": "input", "bits": [5]}, "and_out": {"direction": "output", "bits": [6]}, "bus": {"direction": "output", "bits": [7]}}, "cells": {"g": {"type": "$_AND_", "connections": {"A": [3], "B": [4], "Y": [6]}}, "t1": {"type": "$_BUF_", "connections": {"A": [6], "Y": [7]}}, "t2": {"type": "$_BUF_", "connections": {"A": [5], "Y": [7]}}}, "netnames": {}}}}


def test_multiply_driven_net_is_rejected(tmp_path):
    """A net driven by two cells (here BUF(AND(a, b)) and BUF(c)) is an error,
    not a silently dropped driver."""
    import json
    js = tmp_path / "md.json"
    js.write_text(json.dumps(MULTIDRIVE))
    with pytest.raises(ValueError, match="more than one driver"):
        netlist.compile_json(js, top="top", early=())
