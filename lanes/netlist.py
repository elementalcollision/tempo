"""Netlist compiler: a Yosys JSON netlist -> a flat, levelised program that the
bit-sliced evaluators (lanes.sim_cpu, lanes.sim_mlx) run once per clock.

Two sources are supported:

* the generic-gate netlist of the RTL (`synth; flatten; opt; write_json`, see
  `synth_generic`): `$_AND_`, `$_OR_`, `$_XOR_`, `$_NOT_`, `$_MUX_`, the
  inverted/and-not variants, `$_AOI3_`...`$_OAI4_`, and every flop flavour
  Yosys emits (`$_DFF_P_`, `$_DFFE_PP_`, `$_SDFF_PP0_`, `$_SDFFE_*`,
  `$_SDFFCE_*`);
* the signoff netlist of standard cells (`read_verilog test/gate_level_netlist.v`
  with `read_liberty -lib`, see `read_signoff`), whose cell functions and flops
  come from the Liberty file (lanes.liberty). Tie cells become constants,
  fill/decap/antenna cells (no outputs) disappear, buffers and delay gates
  become wires.

In both, the SRAM macro RM_IHPSG13_1P_1024x32_c2_bm_bist stays a blackbox
that the evaluator implements (per-lane 1024x32 array, registered read).

Compilation: every cell becomes primitive gates through smart constructors
that fold constants, remove buffers and double inversions and hash-cons
identical gates; every flop is lowered to a plain D flop whose next state is
explicit logic (enable -> MUX with Q, synchronous reset -> MUX with the
reset value); logic outside the cone of the flops, the memory inputs and the
output ports is dropped; inverters are absorbed into their neighbours
(NAND/NOR/XNOR/ANDNOT/ORNOT, swapped MUX legs); the rest is levelised and
renumbered so that each (level, op) group writes one contiguous range of
nets. Net names are kept (`Program.names`), so state can be read and poked
by RTL name (`u_top.u_core.rf[3]`, `u_top.time_q`, ...).

Caching (`load_program`): the Yosys JSON and the compiled program are kept in
lanes/build. Next to each JSON, `<which>.sources.json` records the SHA-256 of
the design files it was made from (the RTL and its includes, or the routed
netlist and the macro stub; not the liberty file or the Yosys script) and of
the JSON itself. A JSON without such a record, or whose sources have changed
since, is rebuilt, or refused where Yosys is not installed; a missing source
is an error. So a new routed netlist or RTL is not simulated as the old one.
The program records the same hashes (`Program.stats["sources"]`,
`"source_digest"`), and the run, sweep and fault reports carry them.
"""
from __future__ import annotations

import collections
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import pickle
import re
import shutil
import subprocess
import warnings
from dataclasses import dataclass, field

import numpy as np

from . import liberty
from .paths import ROOT

__all__ = ["OPS", "Program", "compile_json", "load_program", "synth_generic", "read_signoff",
           "netlist_sources", "hash_sources"]

TOP = "tt_um_elementalcollision_tempo"
MACRO = "RM_IHPSG13_1P_1024x32_c2_bm_bist"
MACRO_OUT = ("A_DOUT",)
LIB = os.path.join(os.environ.get("PDK_ROOT", "/Users/dave/ttsetup/pdk"),
                   "ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_typ_1p20V_25C.lib")
BUILD = ROOT / "lanes" / "build"
RTL_SOURCES = ["tt_um_elementalcollision_tempo.v", "tempo_top.v", "tempo_core.v", "tempo_alu.v", "tempo_arb.v",
               "tempo_mem.v", "tempo_tio.v", "tempo_ser.v", "tempo_ser_block.v", "tempo_crc.v",
               "tempo_crc_block.v", "tempo_sys.v", "tempo_host.v", "tempo_fifo.v", MACRO + ".v"]

# Primitive ops of the compiled program. MUX(a, b, s) = s ? b : a.
OPS = ("NOT", "AND", "OR", "XOR", "NAND", "NOR", "XNOR", "ANDNOT", "ORNOT", "MUX")
OP_ID = {o: i for i, o in enumerate(OPS)}
_COMMUTATIVE = {"AND", "OR", "XOR", "NAND", "NOR", "XNOR"}
_ARITY = {"NOT": 1, "MUX": 3}

C0, C1 = 0, 1       # constant nets (X and Z read as 0)


# ==========================================================================
# the gate graph with smart constructors
# ==========================================================================

class Graph:
    def __init__(self):
        self.next_net = 2
        self.gates = {}          # out net -> (op, ins)
        self.hashcons = {}       # (op, ins) -> out net
        self.alias = {}          # net -> net it equals (buffers, folded gates)
        self.names = {}          # name -> [net per bit, LSB first]
        self.inputs = {}         # port -> [net per bit]
        self.outputs = {}        # port -> [net per bit]
        self.flops = []          # [q, d] (d resolved lazily)
        self.mem = None          # {port: [nets]}
        self.clock = None
        self.ybit = {}           # yosys bit id -> net
        self.bound = set()       # cell output nets already bound to their value

    # ---- nets
    def new_net(self):
        n = self.next_net
        self.next_net += 1
        return n

    def ynet(self, bit):
        if isinstance(bit, str):
            return C1 if bit == "1" else C0          # "0", "x", "z"
        n = self.ybit.get(bit)
        if n is None:
            n = self.ybit[bit] = self.new_net()
        return n

    def res(self, n):
        seen = []
        while n in self.alias:
            seen.append(n)
            n = self.alias[n]
        for s in seen:
            self.alias[s] = n
        return n

    def bind(self, out, net):
        """Declare `out` (a cell output net) equal to `net`. A net is driven by
        one cell output only: binding it a second time is an error."""
        if out in self.bound:
            raise ValueError(f"net {out} has more than one driver")
        self.bound.add(out)
        out, net = self.res(out), self.res(net)
        if out != net:
            if out in (C0, C1):
                raise ValueError("cannot bind a constant")
            self.alias[out] = net

    def _inv_of(self, n):
        g = self.gates.get(n)
        return g[1][0] if g is not None and g[0] == "NOT" else None

    # ---- smart constructors
    def mk(self, op, ins):
        ins = [self.res(x) for x in ins]
        if op == "NOT":
            (a,) = ins
            if a in (C0, C1):
                return C1 - a
            inner = self._inv_of(a)
            if inner is not None:
                return inner
        elif op in ("NAND", "NOR", "XNOR"):
            return self.mk("NOT", [self.mk(op[1:] if op != "XNOR" else "XOR", ins)])
        elif op == "ANDNOT":
            return self.mk("AND", [ins[0], self.mk("NOT", [ins[1]])])
        elif op == "ORNOT":
            return self.mk("OR", [ins[0], self.mk("NOT", [ins[1]])])
        elif op == "AND":
            a, b = ins
            if C0 in ins:
                return C0
            if a == C1:
                return b
            if b == C1 or a == b:
                return a
            if self._inv_of(a) == b or self._inv_of(b) == a:
                return C0
        elif op == "OR":
            a, b = ins
            if C1 in ins:
                return C1
            if a == C0:
                return b
            if b == C0 or a == b:
                return a
            if self._inv_of(a) == b or self._inv_of(b) == a:
                return C1
        elif op == "XOR":
            a, b = ins
            if a == C0:
                return b
            if b == C0:
                return a
            if a == C1:
                return self.mk("NOT", [b])
            if b == C1:
                return self.mk("NOT", [a])
            if a == b:
                return C0
            ia, ib = self._inv_of(a), self._inv_of(b)
            if ia is not None and ib is not None:
                return self.mk("XOR", [ia, ib])
            if ia is not None:
                return self.mk("NOT", [self.mk("XOR", [ia, b])])
            if ib is not None:
                return self.mk("NOT", [self.mk("XOR", [a, ib])])
        elif op == "MUX":
            a, b, s = ins
            if s == C0 or a == b:
                return a
            if s == C1:
                return b
            si = self._inv_of(s)
            if si is not None:
                return self.mk("MUX", [b, a, si])
            if a == C0 and b == C1:
                return s
            if a == C1 and b == C0:
                return self.mk("NOT", [s])
            if a == C0:
                return self.mk("AND", [s, b])
            if b == C1:
                return self.mk("OR", [s, a])
            if b == C0:
                return self.mk("AND", [a, self.mk("NOT", [s])])
            if a == C1:
                return self.mk("OR", [b, self.mk("NOT", [s])])
            if a == s:
                return self.mk("AND", [s, b])
            if b == s:
                return self.mk("OR", [s, a])
        else:
            raise ValueError(op)
        if op in _COMMUTATIVE:
            ins = sorted(ins)
        key = (op, tuple(ins))
        n = self.hashcons.get(key)
        if n is None:
            n = self.new_net()
            self.gates[n] = key
            self.hashcons[key] = n
        return n

    def rehash(self):
        """Rebuild every gate through mk in topological order, so constants and
        aliases bound after a gate was created (tie cells, buffers read later)
        fold through the whole cone."""
        old = self.gates
        self.gates, self.hashcons = {}, {}
        state = {}
        for root in list(old):
            if root in state:
                continue
            stack = [root]
            while stack:
                n = stack[-1]
                if state.get(n) == 2:
                    stack.pop()
                    continue
                state[n] = 1
                pend = []
                for x in old[n][1]:
                    x = self.res(x)
                    if x in old and state.get(x) != 2:
                        if state.get(x) == 1:
                            raise ValueError("combinational loop")
                        pend.append(x)
                if pend:
                    stack.extend(pend)
                    continue
                op, ins = old[n]
                v = self.mk(op, list(ins))
                if v != n:
                    self.alias[n] = v
                state[n] = 2
                stack.pop()

    def mk_expr(self, e, env):
        k = e[0]
        if k == "var":
            return env[e[1]]
        if k == "const":
            return C1 if e[1] else C0
        if k == "not":
            return self.mk("NOT", [self.mk_expr(e[1], env)])
        return self.mk(k.upper(), [self.mk_expr(e[1], env), self.mk_expr(e[2], env)])


# ==========================================================================
# cell libraries
# ==========================================================================

def _gen_gate(g, typ, c, bit):
    """Generic Yosys gate cells; returns True if handled."""
    I = lambda p: g.ynet(c[p][0])  # noqa: E731
    if typ == "$_BUF_":
        g.bind(I("Y"), I("A"))
        return True
    simple = {"$_NOT_": ("NOT", "A"), "$_AND_": ("AND", "AB"), "$_OR_": ("OR", "AB"), "$_XOR_": ("XOR", "AB"),
              "$_NAND_": ("NAND", "AB"), "$_NOR_": ("NOR", "AB"), "$_XNOR_": ("XNOR", "AB"),
              "$_ANDNOT_": ("ANDNOT", "AB"), "$_ORNOT_": ("ORNOT", "AB"), "$_MUX_": ("MUX", "ABS")}
    if typ in simple:
        op, pins = simple[typ]
        g.bind(I("Y"), g.mk(op, [I(p) for p in pins]))
        return True
    if typ == "$_NMUX_":
        g.bind(I("Y"), g.mk("NOT", [g.mk("MUX", [I("A"), I("B"), I("S")])]))
        return True
    if typ in ("$_AOI3_", "$_OAI3_", "$_AOI4_", "$_OAI4_"):
        inner, outer = ("AND", "OR") if typ.startswith("$_AOI") else ("OR", "AND")
        x = g.mk(inner, [I("A"), I("B")])
        y = I("C") if typ.endswith("3_") else g.mk(inner, [I("C"), I("D")])
        g.bind(I("Y"), g.mk("NOT", [g.mk(outer, [x, y])]))
        return True
    return False


_FF_RE = re.compile(r"^\$_(DFF|DFFE|SDFF|SDFFE|SDFFCE)_([NP]+)([01]?)([NP]?)_$")


def _gen_flop(g, typ, c, warn):
    """Generic Yosys flop cells -> (q, d_eff); None if not a flop type."""
    m = _FF_RE.match(typ)
    if not m:
        return None
    kind, pols, rv, epol = m.groups()
    I = lambda p: g.ynet(c[p][0])  # noqa: E731
    if pols[0] != "P":
        raise ValueError(f"{typ}: negative-edge flops are not supported")
    _clock(g, I("C"))
    q, d = I("Q"), I("D")

    def pol(net, p):
        return net if p == "P" else g.mk("NOT", [net])

    if kind == "DFF" and not rv:
        if len(pols) != 1:
            raise ValueError(f"unsupported flop type {typ}")
        return q, d
    if kind == "DFFE" and not rv:
        if len(pols) != 2:
            raise ValueError(f"unsupported flop type {typ}")
        return q, g.mk("MUX", [q, d, pol(I("E"), pols[1])])
    if len(pols) != 2 or not rv or (kind != "DFF" and kind != "SDFF" and not epol):
        raise ValueError(f"unsupported flop type {typ}")
    rval = C1 if rv == "1" else C0
    if kind in ("DFF", "DFFE"):
        # asynchronous reset modelled as synchronous: Q clears at the first edge
        # with reset asserted, one cycle later than real hardware (not used by TEMPO)
        warn(f"{typ}: asynchronous reset simulated as synchronous (Q clears one cycle late)")
        r = pol(I("R"), pols[1])
        dd = d if kind == "DFF" else g.mk("MUX", [q, d, pol(I("E"), epol)])
        return q, g.mk("MUX", [dd, rval, r])
    r = pol(I("R"), pols[1])
    if kind == "SDFF":
        return q, g.mk("MUX", [d, rval, r])
    e = pol(I("E"), epol)
    if kind == "SDFFE":         # reset over enable
        return q, g.mk("MUX", [g.mk("MUX", [q, d, e]), rval, r])
    return q, g.mk("MUX", [q, g.mk("MUX", [d, rval, r]), e])       # SDFFCE: enable over reset


def _clock(g, net):
    """Record a clock pin's net; checked once every buffer is resolved."""
    if g.clock is None:
        g.clock = []
    g.clock.append(net)


# ---- liberty cells: truth-table templates, so muxes stay muxes

def _truth(e, vars_):
    out = 0
    for i, bits in enumerate(itertools.product((0, 1), repeat=len(vars_))):
        if liberty.eval_expr(e, dict(zip(vars_, bits))):
            out |= 1 << i
    return out


def _lib_plan(cellname, cell):
    """How to build each output of a liberty cell: ('mux', a, b, s),
    ('mux4', a0, a1, a2, a3, s0, s1), ('expr', tree) or ('ff', ...)."""
    plan = {}
    for pin, e in cell["functions"].items():
        vs = liberty.expr_vars(e)
        if cell["ff"] and any(v in cell["ff"]["state"] for v in vs):
            plan[pin] = ("expr", e)          # function of the flop state (Q / QN)
            continue
        tt = _truth(e, vs)
        found = None
        if len(vs) == 3:
            for a, b, s in itertools.permutations(vs):
                t = _truth(("or", ("and", ("var", a), ("not", ("var", s))), ("and", ("var", b), ("var", s))), vs)
                if t == tt:
                    found = ("mux", a, b, s)
                    break
        elif len(vs) == 6:
            for perm in itertools.permutations(vs):
                a0, a1, a2, a3, s0, s1 = perm
                V = lambda x: ("var", x)  # noqa: E731
                ns0, ns1 = ("not", V(s0)), ("not", V(s1))
                tmpl = ("or", ("or", ("and", V(a0), ("and", ns0, ns1)), ("and", V(a1), ("and", V(s0), ns1))),
                        ("or", ("and", V(a2), ("and", ns0, V(s1))), ("and", V(a3), ("and", V(s0), V(s1)))))
                if _truth(tmpl, vs) == tt:
                    found = ("mux4",) + perm
                    break
        plan[pin] = found or ("expr", e)
    return plan


# ==========================================================================
# the compiled program
# ==========================================================================

@dataclass
class Group:
    op: int
    lo: int
    hi: int
    a: np.ndarray
    b: np.ndarray = None
    s: np.ndarray = None
    level: int = 0


@dataclass
class Program:
    """Nets are dense ints: 0 = const 0, 1 = const 1, then the input port
    bits, then the state (flop Q's [q_lo, q_hi), then the SRAM's registered
    read data [dout_lo, dout_hi)), then the combinational nets, grouped so
    that every Group writes the contiguous range [lo, hi).

    Per cycle: set the inputs, run `pre` (the cone of the `early` outputs,
    which may not depend on any input), set the inputs that depend on those
    outputs (the uio pad resolution), run `groups`, clock the SRAM, then
    V[q_lo:q_hi] = V[d]."""
    n_nets: int
    inputs: dict
    outputs: dict
    q_lo: int
    q_hi: int
    d: np.ndarray
    dout_lo: int
    dout_hi: int
    mem: dict                   # port -> np.ndarray of nets (A_ADDR, A_DIN, A_BM, A_MEN, A_WEN, A_REN)
    pre: list
    groups: list
    names: dict                 # name -> np.ndarray of nets per bit (LSB first)
    source: str = ""
    stats: dict = field(default_factory=dict)

    def net(self, name, bit=None):
        v = self.names[name]
        return v if bit is None else int(v[bit])

    @property
    def n_gates(self):
        return sum(g.hi - g.lo for g in self.pre + self.groups)

    @property
    def n_levels(self):
        return len({g.level for g in self.groups}) + len({g.level for g in self.pre})


def _collect_modules(path):
    with open(path) as f:
        d = json.load(f)
    return d["modules"]


def compile_json(path, top=TOP, lib=LIB, early=("uio_oe", "uio_out"), keep=(), verbose=False):
    """Compile a Yosys JSON netlist. `early`: output ports evaluated before the
    rest of the logic (their cone must not depend on inputs; the pad model
    derives uio_in from them). `keep`: extra net names whose logic is kept
    even if nothing else uses it."""
    msgs = []
    warn = msgs.append
    mods = _collect_modules(path)
    m = mods[top]
    g = Graph()

    for pname, p in m["ports"].items():
        nets = [g.ynet(b) for b in p["bits"]]
        (g.inputs if p["direction"] == "input" else g.outputs)[pname] = nets

    lib_cells = {}
    types = collections.Counter(c["type"] for c in m["cells"].values())
    lib_types = [t for t in types if not t.startswith("$") and t != MACRO]
    if lib_types:
        lib_cells = liberty.read_cells(lib, set(lib_types))
        missing = set(lib_types) - set(lib_cells)
        if missing:
            raise ValueError(f"cells not in the liberty file: {sorted(missing)}")
    plans = {t: _lib_plan(t, lib_cells[t]) for t in lib_cells}

    flop_cells = []
    for cname, cell in m["cells"].items():
        typ, c = cell["type"], cell["connections"]
        if typ == "$scopeinfo":            # hierarchy bookkeeping left by flatten
            continue
        if typ.startswith("$"):
            if _gen_gate(g, typ, c, None):
                continue
            fl = _gen_flop(g, typ, c, warn)
            if fl is None:
                raise ValueError(f"unsupported cell type {typ} ({cname})")
            g.flops.append(list(fl))
            continue
        if typ == MACRO:
            if g.mem is not None:
                raise ValueError("more than one SRAM macro")
            g.mem = {p: [g.ynet(b) for b in bits] for p, bits in c.items()}
            continue
        lc = lib_cells[typ]
        if lc.get("latch"):
            raise ValueError(f"{typ} ({cname}): latches are not supported")
        env = {p: g.ynet(bits[0]) for p, bits in c.items() if lc["pins"].get(p) == "input"}
        for p in lc["pins"]:
            if lc["pins"][p] == "input" and p not in env:
                env[p] = C0                                  # unconnected input
        if lc["ff"]:
            ff = lc["ff"]
            if ff["clocked_on"][0] != "var":
                raise ValueError(f"{typ}: clock expression {ff['clocked_on']}")
            _clock(g, env[ff["clocked_on"][1]])
            q = g.new_net()
            env[ff["state"][0]] = q
            if len(ff["state"]) > 1:
                env[ff["state"][1]] = g.mk("NOT", [q])
            flop_cells.append((cname, typ, q, dict(env)))
        for pin, how in plans[typ].items():
            if pin not in c:
                continue
            out = g.ynet(c[pin][0])
            if how[0] == "mux":
                _, a, b, s = how
                val = g.mk("MUX", [env[a], env[b], env[s]])
            elif how[0] == "mux4":
                _, a0, a1, a2, a3, s0, s1 = how
                lo = g.mk("MUX", [env[a0], env[a1], env[s0]])
                hi = g.mk("MUX", [env[a2], env[a3], env[s0]])
                val = g.mk("MUX", [lo, hi, env[s1]])
            else:
                val = g.mk_expr(how[1], env)
            g.bind(out, val)
    # liberty flops: next state from next_state / clear / preset (after all cells so env nets resolve)
    for cname, typ, q, env in flop_cells:
        ff = lib_cells[typ]["ff"]
        d = g.mk_expr(ff["next_state"], env)
        for key, val in (("clear", C0), ("preset", C1)):
            if ff[key] is not None:
                cond = g.mk_expr(ff[key], env)
                if cond != C0:
                    warn(f"{typ}: asynchronous {key} simulated as synchronous (one cycle late)")
                    d = g.mk("MUX", [d, val, cond])
        g.flops.append([q, d])

    for name, nn in m["netnames"].items():
        g.names[name] = [g.ynet(b) for b in nn["bits"]]
    _rebuild_vectors(g.names)
    g.rehash()

    # ---------------------------------------------------------------- roots
    clk = g.inputs.get("clk", [None])[0]
    clocks = {g.res(n) for n in (g.clock or [])}
    if len(clocks) > 1 or (clocks and clk is not None and clocks != {g.res(clk)}):
        raise ValueError(f"flops/SRAM are not all clocked by the clk port ({len(clocks)} clock nets)")
    mem = None
    if g.mem is not None:
        mc = g.mem
        if g.res(mc["A_CLK"][0]) != g.res(clk):
            raise ValueError("SRAM macro not clocked by the clk port")
        for p, want in (("A_DLY", C1), ("A_BIST_EN", C0)):
            if p in mc and g.res(mc[p][0]) != want:
                raise ValueError(f"SRAM macro: {p} must be tied to {want}")
        mem = {p: [g.res(x) for x in mc[p]] for p in ("A_ADDR", "A_DIN", "A_BM", "A_MEN", "A_WEN", "A_REN")}
        mem_dout = [g.res(x) for x in mc["A_DOUT"]]
    flops = [(g.res(q), g.res(d)) for q, d in g.flops]
    qset = {q for q, _ in flops}
    if len(qset) != len(flops):
        raise ValueError("two flops drive one net")

    in_nets = {g.res(n) for nets in g.inputs.values() for n in nets}
    src = set(in_nets) | qset | {C0, C1}
    if mem is not None:
        if any(x in src or x in g.gates for x in mem_dout):
            raise ValueError("SRAM output driven by another cell")
        src |= set(mem_dout)

    roots = [d for _, d in flops]
    if mem is not None:
        roots += [x for v in mem.values() for x in v]
    roots += [g.res(n) for nets in g.outputs.values() for n in nets]
    for name in keep:
        roots += [g.res(n) for n in g.names[name]]

    # ---------------------------------------------------------------- live logic
    live = set()
    stack = [r for r in roots if r in g.gates]
    while stack:
        n = stack.pop()
        if n in live:
            continue
        live.add(n)
        for x in g.gates[n][1]:
            x = g.res(x)
            if x in g.gates and x not in live:
                stack.append(x)
            elif x not in g.gates and x not in src:
                raise ValueError(f"net {x} has no driver")
    for r in roots:
        if r not in g.gates and r not in src:
            raise ValueError(f"root net {r} has no driver")

    gates = {n: (op, tuple(g.res(x) for x in ins)) for n, (op, ins) in g.gates.items() if n in live}
    gates = _absorb_inverters(gates, set(roots))

    # ---------------------------------------------------------------- early cone
    early_roots = [g.res(n) for p in early if p in g.outputs for n in g.outputs[p]]
    pre = set()
    stack = [r for r in early_roots if r in gates]
    while stack:
        n = stack.pop()
        if n in pre:
            continue
        pre.add(n)
        for x in gates[n][1]:
            if x in gates:
                stack.append(x)
            elif x in in_nets:
                raise ValueError("an early output depends on an input port")
    for r in early_roots:
        if r in in_nets:
            raise ValueError("an early output is an input port")

    # ---------------------------------------------------------------- levelise
    level = {}

    def levelise(part):
        users = collections.defaultdict(list)
        indeg = {}
        for n in part:
            ins = [x for x in gates[n][1] if x in part]
            indeg[n] = len(ins)
            for x in ins:
                users[x].append(n)
        ready = [n for n in part if indeg[n] == 0]
        for n in ready:
            level[n] = 1
        done = 0
        while ready:
            n = ready.pop()
            done += 1
            for u in users[n]:
                level[u] = max(level.get(u, 1), level[n] + 1)
                indeg[u] -= 1
                if indeg[u] == 0:
                    ready.append(u)
        if done != len(part):
            raise ValueError("combinational loop")

    main = set(gates) - pre
    levelise(pre)
    levelise(main)

    # ---------------------------------------------------------------- renumber
    new = {C0: 0, C1: 1}
    nxt = 2
    inputs = {}
    for p, nets in g.inputs.items():
        ids = []
        for x in nets:
            x = g.res(x)
            if x not in new:
                new[x] = nxt
                nxt += 1
            ids.append(new[x])
        inputs[p] = np.array(ids, dtype=np.int64)
    q_lo = nxt
    for q, _ in flops:
        new[q] = nxt
        nxt += 1
    q_hi = nxt
    dout_lo = nxt
    if mem is not None:
        for x in mem_dout:
            if x in new:
                raise ValueError("SRAM output aliased to another net")
            new[x] = nxt
            nxt += 1
    dout_hi = nxt

    def emit(part):
        out = []
        buckets = collections.defaultdict(list)
        for n in part:
            buckets[(level[n], gates[n][0])].append(n)
        nonlocal nxt
        for (lv, op) in sorted(buckets, key=lambda k: (k[0], OP_ID[k[1]])):
            ns = sorted(buckets[(lv, op)])
            lo = nxt
            for n in ns:
                new[n] = nxt
                nxt += 1
            out.append((lv, op, lo, nxt, ns))
        return out

    pre_b = emit(pre)
    main_b = emit(main)

    def groups(bs):
        res = []
        for lv, op, lo, hi, ns in bs:
            ins = [[new[x] for x in gates[n][1]] for n in ns]
            cols = list(zip(*ins))
            gr = Group(OP_ID[op], lo, hi, np.array(cols[0], dtype=np.int64), level=lv)
            if len(cols) > 1:
                gr.b = np.array(cols[1], dtype=np.int64)
            if len(cols) > 2:
                gr.s = np.array(cols[2], dtype=np.int64)
            res.append(gr)
        return res

    def ids(nets):
        out = []
        for x in nets:
            x = g.res(x)
            out.append(new.get(x, -1))
        return np.array(out, dtype=np.int64)

    prog = Program(
        n_nets=nxt,
        inputs=inputs,
        outputs={p: ids(v) for p, v in g.outputs.items()},
        q_lo=q_lo, q_hi=q_hi,
        d=np.array([new[d] for _, d in flops], dtype=np.int64),
        dout_lo=dout_lo, dout_hi=dout_hi,
        mem={p: ids(v) for p, v in mem.items()} if mem is not None else {},
        pre=groups(pre_b), groups=groups(main_b),
        names={k: ids(v) for k, v in g.names.items()},
        source=str(path),
    )
    if (prog.outputs and any((v < 0).any() for v in prog.outputs.values())):
        raise ValueError("an output port lost its driver")
    ops = collections.Counter(OPS[gr.op] for gr in prog.pre + prog.groups for _ in range(gr.hi - gr.lo))
    lost = sorted(n for n, v in prog.names.items() if (v < 0).any() and not n.startswith("$"))
    prog.stats = {"names_with_lost_bits": len(lost), "flops": q_hi - q_lo, "gates": prog.n_gates, "levels": max([gr.level for gr in prog.groups] or [0]),
                  "pre_gates": sum(gr.hi - gr.lo for gr in prog.pre), "groups": len(prog.groups) + len(prog.pre),
                  "ops": dict(ops), "cells": dict(types), "warnings": sorted(set(msgs))}
    if verbose:
        print(prog.stats)
    return prog


_BIT = re.compile(r"^(.*)\[(\d+)\]$")


def _rebuild_vectors(names):
    """A netlist written bit by bit (the signoff netlist: `u_top.time_q[3]`,
    `u_top.u_core.rf[1][0]`) gets its vectors back (`u_top.time_q`,
    `u_top.u_core.rf[1]`), so both netlists answer to the same RTL names."""
    groups = collections.defaultdict(dict)
    for name, nets in names.items():
        m = _BIT.match(name)
        if m and len(nets) == 1:
            groups[m.group(1)][int(m.group(2))] = nets[0]
    for base, bits in groups.items():
        if base in names or sorted(bits) != list(range(len(bits))):
            continue
        names[base] = [bits[i] for i in range(len(bits))]


def _absorb_inverters(gates, roots):
    """NOT(AND) -> NAND etc. where the inner gate has no other use, then
    AND(a, NOT b) -> ANDNOT, OR(a, NOT b) -> ORNOT, XOR(a, NOT b) -> XNOR,
    MUX(a, b, NOT s) -> MUX(b, a, s); inverters left without consumers vanish."""
    fan = collections.Counter(x for _, ins in gates.values() for x in ins)
    for r in roots:
        fan[r] += 1
    gates = dict(gates)
    # 1. fold an inverter into a single-use producer
    fold = {"AND": "NAND", "OR": "NOR", "XOR": "XNOR"}
    for n, (op, ins) in list(gates.items()):
        if op != "NOT":
            continue
        x = ins[0]
        if x in gates and fan[x] == 1 and gates[x][0] in fold:
            iop, iins = gates.pop(x)
            gates[n] = (fold[iop], iins)
            fan[x] -= 1
    # 2. absorb inverters into consumers
    inv = {n: ins[0] for n, (op, ins) in gates.items() if op == "NOT"}
    for n, (op, ins) in list(gates.items()):
        if op in ("AND", "OR"):
            a, b = ins
            if b in inv and a not in inv:
                gates[n] = (op + "NOT", (a, inv[b]))
            elif a in inv and b not in inv:
                gates[n] = (op + "NOT", (b, inv[a]))
            elif a in inv and b in inv:     # De Morgan: ~a & ~b = NOR(a, b)
                gates[n] = ("NOR" if op == "AND" else "NAND", (inv[a], inv[b]))
            else:
                continue
        elif op == "XOR":
            a, b = ins
            if a in inv and b in inv:
                gates[n] = ("XOR", (inv[a], inv[b]))
            elif b in inv:
                gates[n] = ("XNOR", (a, inv[b]))
            elif a in inv:
                gates[n] = ("XNOR", (inv[a], b))
            else:
                continue
        elif op == "MUX" and ins[2] in inv:
            a, b, s = ins
            gates[n] = ("MUX", (b, a, inv[s]))
        else:
            continue
        for x in ins:
            fan[x] -= 1
        for x in gates[n][1]:
            fan[x] += 1
    for n in list(inv):
        if fan[n] == 0:
            fan[inv[n]] -= 1
            del gates[n]
    return gates


# ==========================================================================
# Yosys front ends and caching
# ==========================================================================

def synth_generic(out=None, yosys="yosys", src_dir=None, log=None):
    """Synthesize the RTL (info.yaml's sources, the SRAM macro as the blackbox
    stub, -DTEMPO_MEM_IHP so tempo_mem instantiates it) to generic gates;
    src_dir (default src/) lets a mutated copy of the RTL be synthesized.
    Writing load_program's cache path (the default `out`) this way leaves the
    JSON without a record of its sources, so load_program rebuilds it."""
    out = out or BUILD / "generic.json"
    BUILD.mkdir(parents=True, exist_ok=True)
    sd = str(src_dir) if src_dir is not None else "src"
    srcs = " ".join(f"{sd}/{s}" for s in RTL_SOURCES)
    script = (f"read_verilog -DTEMPO_MEM_IHP -I{sd} {srcs}\n"
              f"hierarchy -check -top {TOP}\n"
              f"synth -top {TOP}\n"
              "flatten\n"
              "opt -purge\n"
              f"write_json {out}\n")
    subprocess.run([yosys, "-q", "-l", str(log or str(out) + ".log"), "-p", script.replace("\n", "; ")],
                   cwd=ROOT, check=True)
    return out


def read_signoff(netlist=None, out=None, yosys="yosys", lib=LIB, log=None):
    """Read the signoff (post-route) netlist back into Yosys JSON; cell
    functions stay in the liberty file (compile_json parses them). A relative
    `netlist` is taken from the current directory."""
    netlist = pathlib_file(netlist).resolve() if netlist else ROOT / "test" / "gate_level_netlist.v"
    out = out or BUILD / "signoff.json"
    BUILD.mkdir(parents=True, exist_ok=True)
    script = (f"read_liberty -lib {lib}; read_verilog -lib src/{MACRO}.v; read_verilog {netlist}; "
              f"hierarchy -top {TOP}; flatten; write_json {out}")
    subprocess.run([yosys, "-q", "-l", str(log or str(out) + ".log"), "-p", script], cwd=ROOT, check=True)
    return out


def netlist_sources(which="generic", netlist=None):
    """The design files `which`'s Yosys JSON is made from, as {name: path}:
    the RTL sources and their includes for "generic", the routed netlist
    (default test/gate_level_netlist.v; a relative path is taken from the
    current directory) and the macro stub it is read with otherwise. Not
    included: the liberty file and the Yosys script. Names are relative to the
    repository root, absolute outside it."""
    if which == "generic":
        files = [ROOT / "src" / s for s in RTL_SOURCES] + [
            p for p in sorted((ROOT / "src").glob("*.vh"))      # the includes; not editor lock files or links
            if not p.name.startswith(".") and not p.is_symlink() and p.is_file()]
    else:
        files = [pathlib_file(netlist or ROOT / "test" / "gate_level_netlist.v"), ROOT / "src" / f"{MACRO}.v"]
    out = {}
    for p in files:
        p = pathlib_file(p).resolve()
        try:
            out[str(p.relative_to(ROOT.resolve()))] = p
        except ValueError:
            out[str(p)] = p
    return out


def _sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_sources(srcs):
    """{"digest", "sources"}: each file's SHA-256 and one digest over their
    contents (not their names, so a copy elsewhere hashes the same); None if a
    file is missing."""
    hashes = {}
    for name, p in srcs.items():
        if not p.is_file():
            return None
        hashes[name] = _sha256(p)
    return {"digest": hashlib.sha256(json.dumps(sorted(hashes.values())).encode()).hexdigest(),
            "sources": hashes}


def _stamp_path(js):
    return js.with_name(js.stem + ".sources.json")


def _stamp(js):
    """What `js` records about its sources ({"digest", "sources",
    "json_sha256"}), or None: no record, an unreadable one, or one written for
    another JSON than the one there now."""
    try:
        with open(_stamp_path(js)) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if not (isinstance(st, dict) and isinstance(st.get("digest"), str) and isinstance(st.get("sources"), dict)):
        return None
    return st if js.is_file() and st.get("json_sha256") == _sha256(js) else None


@contextlib.contextmanager
def _locked(path):
    """One process at a time checks, rebuilds and compiles a program."""
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _write_replace(path, data):
    """Write `data` (bytes) next to `path` and move it into place, so no
    reader sees half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_program(which="generic", rebuild=False, netlist=None, yosys="yosys", expect=None, build=True, **kw):
    """Compile (and cache) the generic or signoff program; `netlist` is the
    routed netlist for a signoff program (default test/gate_level_netlist.v).

    The cached JSON is used only if its record (`<which>.sources.json`, see
    the module docstring) was written for that JSON and names the current
    sources; otherwise it is rebuilt, which needs Yosys, and without Yosys the
    load fails. A missing source file is an error. build=False: never run
    Yosys (a stale cache is an error). `expect`: the source digest of the
    program the calling run loaded (a sweep passes it to its classification
    workers): the program is then taken from the cache if the cache still
    holds it, whatever the sources are now, and nothing is rebuilt; a cache
    that holds another program is an error. Compiling a signoff program needs
    the liberty file; without it an out-of-date one is refused."""
    build = build and expect is None
    BUILD.mkdir(parents=True, exist_ok=True)
    js = BUILD / f"{which}.json"
    pk = BUILD / f"{which}.prog.pkl"
    srcs = netlist_sources(which, netlist)
    with _locked(BUILD / f".{which}.lock"):
        stamp = _stamp(js)
        if expect is not None:
            # a run's worker: the run's program from the cache, whatever the sources are now
            if rebuild or stamp is None or stamp["digest"] != expect:
                raise RuntimeError(f"{which} program: the run loaded sources {expect[:16]}, but {js.name} "
                                   + ("has no record of its sources that matches it" if stamp is None
                                      else f"now holds sources {stamp['digest'][:16]}") + "; not rebuilt here")
            cur, fresh = stamp, True
        else:
            cur = hash_sources(srcs)
            if cur is None:
                missing = [name for name, p in srcs.items() if not p.is_file()]
                raise FileNotFoundError(f"{which} netlist: {', '.join(missing)} not found")
            fresh = stamp is not None and stamp["digest"] == cur["digest"]
        if rebuild or not fresh:
            if not build or shutil.which(yosys) is None:
                why = ("is to be rebuilt" if rebuild and fresh else "was made from other sources" if stamp
                       else "has no record of its sources that matches it" if js.exists() else "is missing")
                need = "Yosys" if which == "generic" else "Yosys, the routed netlist and the liberty file"
                raise RuntimeError(f"{js} {why}, and " + (f"rebuilding it needs {yosys}, which is not installed here"
                                                          if build else "it is not rebuilt in this process")
                                   + f": run load_program({which!r}) where {need} are and copy lanes/build/{which}.json, "
                                   f"{_stamp_path(js).name} and {pk.name}"
                                   + (" (and the generic ones)" if which != "generic" else ""))
            _stamp_path(js).unlink(missing_ok=True)      # a build that fails half way leaves no record
            tmp = js.with_name(f".{js.name}.{os.getpid()}.tmp")
            try:
                if which == "generic":
                    synth_generic(tmp, yosys=yosys, log=str(js) + ".log")
                else:
                    read_signoff(next(iter(srcs.values())), tmp, yosys=yosys, log=str(js) + ".log")
                if hash_sources(srcs) != cur:
                    raise RuntimeError(f"{which} netlist: a source changed while Yosys read it; not recorded")
                os.replace(tmp, js)
            finally:
                tmp.unlink(missing_ok=True)
            stamp = {**cur, "json_sha256": _sha256(js)}
            _write_replace(_stamp_path(js), (json.dumps(stamp, indent=1, sort_keys=True) + "\n").encode())
        deps = [js, pathlib_file(__file__), pathlib_file(liberty.__file__)]
        if which != "generic":
            deps.append(pathlib_file(__file__).parent / "names.py")
        if pk.exists() and not rebuild and all(pk.stat().st_mtime >= p.stat().st_mtime for p in deps):
            with open(pk, "rb") as f:
                prog = pickle.load(f)
            if prog.stats.get("source_digest") == stamp["digest"]:
                return prog
        if which != "generic" and not os.path.exists(kw.get("lib", LIB)):
            raise RuntimeError(f"{pk} is missing or out of date, and compiling {js.name} needs the liberty file "
                               f"{kw.get('lib', LIB)}, which is not here: run load_program({which!r}) where it is "
                               f"and copy {pk.name} with {js.name} and {_stamp_path(js).name}")
        prog = compile_json(js, **kw)
        if _sha256(js) != stamp["json_sha256"]:      # replaced by a writer that takes no lock (a sync)
            raise RuntimeError(f"{js} changed while it was compiled; not recorded")
        prog.stats["source_digest"], prog.stats["sources"] = stamp["digest"], stamp["sources"]
        if which != "generic":
            # names the netlist lost (placement renames some flops): recovered by
            # matching simulation traces against the generic netlist (lanes.names);
            # the generic program's digest is recorded, not required on reuse (the
            # names are nets of this netlist, checked when they were recovered)
            from . import names as _names
            from .readout import READOUT_NAMES
            ref = load_program("generic", yosys=yosys, build=build)
            rec = _names.recover(prog, ref, READOUT_NAMES)
            prog.names.update(rec)
            if not _names.verify(prog, ref, READOUT_NAMES):
                raise RuntimeError("recovered names do not trace like the generic netlist")
            prog.stats["recovered_names"] = {k: [int(x) for x in v] for k, v in rec.items()}
            prog.stats["recovered_ambiguous"] = {k: [int(x) for x in v] for k, v in getattr(_names.recover, "ambiguous", {}).items()}
            prog.stats["reference_digest"] = ref.stats["source_digest"]
        _write_replace(pk, pickle.dumps(prog))
    for w in prog.stats["warnings"]:
        warnings.warn(w)
    return prog


def pathlib_file(p):
    import pathlib
    return pathlib.Path(p)
