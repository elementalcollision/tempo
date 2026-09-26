"""A GDS-only structural netlist of TEMPO's v0.3 layout, for `which="retrace"`
in `lanes.netlist`: connectivity comes only from RETRACE's independent GDS
extractor (github.com/elementalcollision/retrace, `tools/retrace/extract.py`),
never from the DEF or the routed netlist that made the layout in the first
place -- the DEF is read too, but only to *label* instances and nets (an
exact-match lookup, below), never to supply or correct a connection. Run
against `lanes.run`/`lanes.sweep`/`lanes.faults`, this is an independent
functional check of the same GDS that `tools/tempo/lvs.py`'s LVS already
checks structurally (placement, net partitions, pin geometry).

This module needs RETRACE's own Python environment (gdstk, shapely) -- not
`lanes`' own `.venv`, which does not have them:

    RETRACE's python -m lanes.retrace_netlist GDS DEF [--top NAME]
        [--retrace-root DIR] [--stdcell-lef FILE] [--macro-lef FILE] [--out FILE]

`RETRACE_ROOT` (default `~/Jane_Street_Reverse_ASIC`, overridden by the
environment variable or `--retrace-root`) is put on `sys.path` so its
`tools.retrace`/`tools.tempo` packages import; a missing gdstk/shapely there
is reported as "run this under RETRACE's own Python", not a bare
`ImportError`. `lanes.netlist.load_program("retrace")` itself needs none of
this: it only reads the Verilog this script already wrote (Yosys and the
liberty file, exactly as for `"signoff"`), so generation (here, once, under
RETRACE's Python) and compilation (under lanes' own Python, any time after)
are separate steps.

What this does, and why each rule holds (RETRACE's docs/TEMPO_LVS.md and
tools/tempo/lvs.py have the underlying findings):

* **Instances are named from DEF placement, never from DEF's `NETS`.**
  `tools.tempo.lvs.map_to_def` matches every extracted instance to a DEF
  `COMPONENTS` entry by exact (master, x, y, orientation) -- it opens DEF
  only for that placement record (`lvs.map_to_def`'s own docstring). A GDS
  instance with no DEF match, or with more than one, is a hard error here
  (`lvs.py`'s own report tolerates both for its LVS diagnostics; this
  generator does not, since every instance needs exactly one name, and that
  name picks the labels of its nets below).
* **Net labels come from DEF's `NETS`, connectivity still only from the
  GDS.** For each extracted signal net, its driver -- the (instance, output
  pin) that the LEF says drives it, a top-level input port driving its own
  net and a tie cell driving its own -- is looked up in the DEF's `NETS`
  section by that exact (DEF instance name, pin), and the DEF net name it
  finds there (escaped for Verilog where needed) becomes the net's Verilog
  name; port nets keep their port names. This is an (instance, pin) -> name
  lookup only, exactly as instance naming already used DEF placement only
  -- it never joins, splits or re-routes anything, and it is the same label
  OpenROAD itself wrote for that net into `nl.v` (`test/gate_level_netlist.v`,
  which `lanes.netlist.read_signoff` reads the same way for both
  `which="signoff"` and `which="retrace"`), so `lanes.names.recover` (run
  unconditionally for any `which != "generic"`) finds exactly the handful of
  placement-renamed bits it finds for signoff -- see "Names" below. A driven
  net absent from the DEF, or two nets that would collide on one DEF name,
  is refused (`_name_nets_from_def`): that means the GDS and its DEF
  disagree, which the sanity check below and RETRACE's own LVS should
  already catch, so this does not try to guess a resolution. An undriven
  net -- typically a single, otherwise unused pin; `check_sanity` (below)
  already refuses any undriven net that has a load -- keeps its generated
  name; the provenance JSON records how many nets were named from the DEF
  and how many kept a generated name, and why.
* **RETRACE's own electrical sanity check runs before anything is written.**
  `tools.tempo.lvs.check_sanity` (which also runs `check_supplies`) runs on
  the extraction right after the macro pin-name normalization, before any
  renaming, and this generator stops -- before `to_verilog` ever writes a
  file -- on any undriven signal net with a load, any net with more than one
  driver, or any supply problem it reports. Without this, a two-driver net
  (a bridge between two driven nets, say) is still a netlist Yosys can
  "prove" equivalent to the routed one (it is still simulatable, just
  wrong) and `lanes.netlist.compile_json` is the only thing left to catch
  it ("net ... has more than one driver") -- this generator refuses it
  first. Its summary goes into the provenance JSON too.
* **Physical cells (decap/fill/antennanp) are dropped.**
  `Extraction.logic_instances()` leaves out the masters of
  `tech.physical_prefixes`; none drives a net (the antenna diode's `A` only
  loads the net it protects), so the logic is unchanged without them.
* **The SRAM macro's pins are regrouped into real buses.** The macro's LEF
  pins are individually named flat terminals (`A_ADDR[9]`...`A_ADDR[0]`; the
  GDS labels spell them `A_ADDR<9>`, which `_normalize_macro_pins` rewrites
  first); `.A_ADDR[9](net)` is a syntax error after a bare identifier (it is
  not a bus bit-select of a real vector port), so same-base pins are grouped
  into one
  `.A_ADDR({net9, ..., net0})` concatenation, MSB..LSB by the LEF's own
  per-bit index -- against tempo's own macro stub
  (`src/RM_IHPSG13_1P_1024x32_c2_bm_bist.v`), which is what
  `lanes.netlist.compile_json` needs (it looks up the whole-bus JSON key
  `"A_ADDR"`, not per-bit ports).
* **Supply pins are dropped by the LEF's own USE field**, not by name alone:
  a standard cell's are `VDD`/`VSS` (`tech.supply_pins`), but the macro's own
  are `VDD!`/`VSS!`/`VDDARRAY!` -- not in that tuple -- so both are filtered
  by `USE POWER`/`USE GROUND`, exactly as `tools.tempo.lvs.check_supplies`
  already does for its own sanity check.
* **The two physical pad-ring supply ports (VGND, VPWR) are dropped from the
  port list.** RETRACE finds them as real GDS ports (TT's power/ground
  pads); `nl.v`'s RTL-level module never has them (checked: its port list is
  exactly the 8 digital TT ports). Left as `inout`, `compile_json` would
  treat one as an output with no driver (every supply-pin connection to it
  was already stripped) and refuse with "root net ... has no driver".

Most net names are the DEF's own (see above); a net the DEF cannot name
(undriven, ordinarily a single unused pin) keeps its generated name
(`n1234`), and port nets keep their port names. Because these are the same
labels OpenROAD wrote into `nl.v`, the names `lanes.readout.READOUT_NAMES`
lists are missing here in exactly the cases they are missing from
`test/gate_level_netlist.v` -- the handful of bits placement renamed during
layout (`POUT[15:10]`) -- and `lanes.names.recover` (`lanes/names.py`,
unchanged) recovers them the same way it already recovers signoff's: by
matching per-net simulation-trace signatures against the generic netlist
(`lanes.netlist.load_program` runs this for any `which != "generic"`
already).

Output: an untracked Verilog file next to lanes' other generated netlists
(`lanes/build/retrace.v` by default -- gitignored, like the rest of
`lanes/build`) and a provenance record beside it
(`<out>.provenance.json`): the SHA-256 of the GDS, DEF and LEFs read, RETRACE's
git commit (and whether its tree is dirty) and the SHA-256 of its
`extract.py`, the resulting instance/net/port counts and diagnostics, the
net-naming counts (how many nets got a DEF label vs. kept a generated name,
and why), the sanity-check summary, and the tool versions (gdstk, shapely,
this Python), and the SHA-256 of the netlist it was written with. Both files
are written whole (a temp file, then a rename), the netlist first.
`lanes.netlist.netlist_sources` makes this provenance file one of
`"retrace"`'s sources, so a netlist without it is refused, and
`load_program` refuses a record that names another netlist (a run
interrupted between the two renames), so every compiled retrace program is
traceable to the GDS/DEF/LEF/RETRACE commit that made it.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .paths import ROOT

TOP = "tt_um_elementalcollision_tempo"
MACRO = "RM_IHPSG13_1P_1024x32_c2_bm_bist"
BUILD = ROOT / "lanes" / "build"

# the digital TT ports' directions (compile_json needs every port declared
# input or output, never inout); everything else RETRACE finds a direction
# for is a supply pin or pad-ring port, both dropped before this matters
PORT_DIRS = {"ui_in": "input", "uio_in": "input", "ena": "input", "clk": "input", "rst_n": "input",
             "uo_out": "output", "uio_out": "output", "uio_oe": "output"}
# TT's own pad-ring power/ground pads: real GDS ports, absent from nl.v's
# purely-digital view (see the module docstring)
TOP_SUPPLY_PORTS = ("VGND", "VPWR")

DEFAULT_RETRACE_ROOT = os.environ.get("RETRACE_ROOT", os.path.expanduser("~/Jane_Street_Reverse_ASIC"))
# the TEMPO checkout RETRACE's own tools.tempo.lvs reads its default paths from
# (read-only: the macro LEF); never written here
TEMPO_ROOT = os.environ.get("TEMPO_ROOT", os.path.expanduser("~/Claude_Primary/Jane_Street_ASIC"))

_BUS_BIT = re.compile(r"^(.*)\[(\d+)\]$")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _import_retrace(retrace_root):
    """Put `retrace_root` on `sys.path` and import the extractor; a clear
    error (not a bare ImportError) if gdstk/shapely are not importable here,
    since that means the wrong Python ran this."""
    if retrace_root not in sys.path:
        sys.path.insert(0, retrace_root)
    try:
        from tools.retrace.extract import Extraction, _vname
        from tools.retrace.lef import read_lef
        from tools.retrace.tech import IHP_SG13CMOS5L
        from tools.retrace.defparse import read_def
        from tools.tempo import lvs
    except ImportError as e:
        raise SystemExit(f"cannot import RETRACE from {retrace_root} ({type(e).__name__}: {e}); this script needs "
                          f"RETRACE's own Python (gdstk, shapely installed) -- run it with RETRACE's .venv, not "
                          f"lanes'; check --retrace-root / RETRACE_ROOT if {retrace_root} is not the checkout") from e
    return Extraction, _vname, read_lef, IHP_SG13CMOS5L, read_def, lvs


def _norm_bus(name):
    """GDS-label bus bits are `<n>`; LEF/Verilog use `[n]` (cosmetic; see
    docs/TEMPO_LVS.md and tools.tempo.lvs._norm_bus, which this mirrors)."""
    return name.replace("<", "[").replace(">", "]")


def _vident(name):
    """A bare identifier if that is legal Verilog, else escaped
    (`extract.py`'s own `_vname` policy, extended to instance names: DEF
    names 82 IHP instances -- the SRAM macro and the tie cells physically
    inside its footprint -- with a literal '.', which Verilog's simple
    identifier grammar does not allow unescaped)."""
    if name and not name[0].isdigit() and name.replace("_", "").isalnum():
        return name
    return "\\" + name + " "


def _rename_from_def(ex, lvs, def_data):
    """Rename every extracted instance to its DEF name (`lvs.map_to_def`,
    from `def_data["components"]`); a GDS instance with no DEF placement
    match is a hard error. Returns the placement report (counts only;
    `lvs.map_to_def` itself never reads DEF's `NETS` -- see the module
    docstring; `def_data` is read once by the caller and also carries
    `NETS`, for `_name_nets_from_def` below)."""
    name_map, report = lvs.map_to_def(ex, def_data["components"])
    if report["only_gds"]:
        raise SystemExit(f"{len(report['only_gds'])} GDS instance(s) have no DEF placement match, e.g. "
                          f"{report['only_gds'][:5]}: cannot name them from the DEF")
    if report["ambiguous"]:
        # the instance name picks the DEF net labels (_name_nets_from_def), which name the state lanes reads
        # and the flops netlist_equiv.sh pairs up: an arbitrary pairing could mislabel them, so refuse it
        raise SystemExit(f"{len(report['ambiguous'])} GDS instance(s) share a (master, x, y, orient) key with more "
                         f"than one DEF component, e.g. {report['ambiguous'][:5]}: cannot name them from the DEF")
    new_net_of = {}
    for inst in ex.instances:
        dname, orig = name_map[inst["name"]], inst["name"]
        inst["name"] = dname
        for pin in inst["pins"]:
            if (orig, pin) in ex.net_of:
                new_net_of[(dname, pin)] = ex.net_of[(orig, pin)]
    ex.net_of.update(new_net_of)
    return report


def _normalize_macro_pins(ex):
    """`<n>` -> `[n]` on every macro instance's own pin names (the bracket
    style is a GDS-label artefact -- see the module docstring), rebuilding
    the affected `net_of` entries from the unchanged union-find roots so no
    connectivity is touched, only the pin-name spelling `to_verilog` groups
    buses by."""
    root_to_name = {m["root"]: m["name"] for m in ex.nets}
    for inst in ex.instances:
        if not inst.get("macro"):
            continue
        new_pins = {}
        for pin, sids in inst["pins"].items():
            npin = _norm_bus(pin)
            new_pins[npin] = sids
            ex.net_of[(inst["name"], npin)] = root_to_name[ex.uf.find(sids[0])]
        inst["pins"] = new_pins


def _run_sanity_check(ex, lef, lvs):
    """RETRACE's own electrical sanity check (`tools.tempo.lvs.check_sanity`,
    which also runs `check_supplies`) on the extraction: run right after the
    macro pin-name normalization and before any renaming, since
    `check_sanity` matches `ex.nets[*]["pins"]` (built at extraction time
    with the raw GDS instance names) against `master_of` (built fresh from
    `ex.instances`) -- both sides must use the same instance names, so this
    cannot run after `_rename_from_def`. Raises before `to_verilog` ever
    writes a file if there is any undriven signal net with a load, any net
    with more than one driver, or any supply problem: exactly the class of
    bug a Metal2 bridge between two driven nets is (a two-driver net is
    still something Yosys can "prove" equivalent to the routed netlist --
    it is still simulatable, just wrong -- and `lanes.netlist.compile_json`
    is the only thing left downstream to catch it). Returns the check's
    summary, for the provenance record."""
    sanity = lvs.check_sanity(ex, lef)
    problems = []
    if sanity["no_driver_count"]:
        problems.append(f"{sanity['no_driver_count']} undriven signal net(s) with a load "
                         f"(e.g. {sanity['no_driver'][:5]})")
    if sanity["multi_driver_count"]:
        problems.append(f"{sanity['multi_driver_count']} net(s) with more than one driver "
                         f"(e.g. {sanity['multi_driver'][:5]})")
    if not sanity["supplies_ok"]:
        problems.append(f"supply problem: {sanity['power_nets']} POWER net(s), {sanity['ground_nets']} "
                         f"GROUND net(s), {sanity['supply_shorts']} short(s) "
                         f"(stray instances e.g. {sanity['supply_stray_instances'][:5]})")
    if problems:
        raise SystemExit("RETRACE's electrical sanity check (tools.tempo.lvs.check_sanity) refused this "
                          "extraction: " + "; ".join(problems))
    return sanity


def _def_unescape(name):
    """DEF escapes any special character with a preceding backslash (e.g.
    `u_top.pout_q\\[0\\]` for the bus brackets); Verilog's own escaped-
    identifier syntax has no such inner escapes -- everything between the
    leading backslash and the terminating whitespace is taken literally --
    so DEF's backslashes are stripped here before RETRACE's own `_vname`
    (passed into `to_verilog` as `vname`) applies Verilog's own escaping to
    the plain name."""
    return name.replace("\\", "")


def _driver_pins(ex, lef):
    """{net name: (instance, pin)}, one entry per net, for the OUTPUT-
    direction LEF pin that drives it (supply pins excluded, exactly as
    `to_verilog` filters them: `ex.tech.supply_pins` or LEF `USE`); current,
    post-`_rename_from_def` instance names, so this must run after it. A net
    with more than one such pin is a wiring bug `_run_sanity_check` should
    already have refused, on the un-renamed extraction -- this is a second,
    independent check of the same invariant, not the primary one, and
    raises if it somehow still slipped through."""
    driver, multi = {}, collections.defaultdict(list)
    for inst in ex.logic_instances():
        pins = lef[inst["master"]]["pins"]
        for pin, info in pins.items():
            if pin in ex.tech.supply_pins or info.get("use") in ("POWER", "GROUND"):
                continue
            if info.get("direction") != "OUTPUT":
                continue
            net = ex.net_of.get((inst["name"], pin))
            if net is None:
                continue
            if net in driver:
                multi[net] += [driver[net], (inst["name"], pin)]
            else:
                driver[net] = (inst["name"], pin)
    if multi:
        raise SystemExit(f"{len(multi)} net(s) have more than one driver after DEF placement "
                          "(tools.tempo.lvs.check_sanity should already have refused this, before renaming): "
                          f"{dict(list(multi.items())[:5])}")
    return driver


def _name_nets_from_def(ex, lef, lvs, def_nets):
    """Rename every non-port, non-supply net to the DEF `NETS` name of its
    driver's (instance, pin) -- the same label OpenROAD itself wrote for
    that net into `nl.v`, so `lanes.names.recover` finds exactly what it
    finds for signoff (see the module docstring). DEF's `NETS` data is read
    only through this (instance, pin) -> name lookup, never to join, split
    or re-route anything -- connectivity stays exactly `ex.net_of`'s own,
    unchanged here beyond the net-name strings. A driven net absent from the
    DEF, or two nets that would collide on one DEF name, is refused: that
    means the GDS and its DEF disagree, which `_run_sanity_check` and
    RETRACE's own LVS should already catch, so this does not try to guess a
    resolution. An undriven net (no OUTPUT-direction pin -- ordinarily a
    single, otherwise-unused pin: `_run_sanity_check` already refused any
    undriven net that has a load) keeps its generated name. Port nets are
    untouched. Returns the naming counts for the provenance record."""
    by_pin = {}
    for net_name, conns in def_nets.items():
        for inst, pin in conns:
            if inst != "PIN":
                by_pin[(inst, pin)] = net_name
    driver = _driver_pins(ex, lef)
    supply_roots = lvs.check_supplies(ex, lef)["_roots"]     # TEMPO's GDS has no supply text labels, so
                                                              # net["supply"] alone misses most supply nets

    rename, used_by, reasons, examples = {}, {}, collections.Counter(), collections.defaultdict(list)
    for net in ex.nets:
        name = net["name"]
        if net["ports"] or net["supply"] or net["root"] in supply_roots:
            continue
        if len(net["pins"]) <= 1:
            # a single pin with nothing else on its net -- e.g. a clock-tree load-balancing cell's own
            # output, left deliberately unconnected for capacitance matching (168 of these on TEMPO's
            # v0.3 layout: every "clkload*" cell). No real signal to label either way, and the DEF (which
            # records actual connections) has no NETS entry for it regardless of the pin's LEF direction.
            reasons["single_pin"] += 1
            if len(examples["single_pin"]) < 5:
                examples["single_pin"].append(name)
            continue
        d = driver.get(name)
        if d is None:
            reasons["undriven_multi_pin"] += 1
            if len(examples["undriven_multi_pin"]) < 5:
                examples["undriven_multi_pin"].append(name)
            continue
        inst, pin = d
        def_name = by_pin.get((inst, pin))
        if def_name is None:
            raise SystemExit(f"net {name!r} is driven by {inst}.{pin}, but the DEF has no NETS entry for that "
                              "pin: the GDS and its DEF disagree (RETRACE's own LVS should already catch this)")
        clean = _def_unescape(def_name)
        if clean in used_by:
            raise SystemExit(f"nets {used_by[clean]!r} and {name!r} would both be named {clean!r} from the DEF: "
                              "the GDS and its DEF disagree (RETRACE's own LVS should already catch this)")
        used_by[clean] = name
        rename[name] = clean

    for net in ex.nets:
        if net["name"] in rename:
            net["name"] = rename[net["name"]]
    for key, val in list(ex.net_of.items()):
        if val in rename:
            ex.net_of[key] = rename[val]

    return {"named_from_def": len(rename), "kept_generated": sum(reasons.values()),
            "kept_generated_reasons": dict(reasons), "kept_generated_examples": dict(examples)}


def to_verilog(ex, lef, vname, port_dirs=PORT_DIRS):
    """Structural Verilog of `ex`'s logic instances, connectivity strictly
    from the GDS extraction (`ex.net_of`); like `Extraction.to_verilog`, but
    a same-base bracket-suffixed LEF pin group becomes one MSB..LSB
    concatenation per bus instead of one (invalid) connection per bit, a
    cell's supply pins are dropped by the LEF's USE field (not by
    `tech.supply_pins` alone), the pad-ring supply ports are dropped from
    the port list, and any name that is not a legal bare Verilog identifier
    is escaped (see the module docstring for why each of these is needed)."""
    buses, scalars = collections.defaultdict(list), []
    for p in sorted(ex.ports):
        if p in TOP_SUPPLY_PORTS:
            continue
        if "[" in p:
            base, idx = p[:-1].split("[")
            buses[base].append(int(idx))
        else:
            scalars.append(p)
    decl = [f"  {port_dirs.get(p, 'inout')} {p};" for p in scalars]
    for b, idxs in sorted(buses.items()):
        decl.append(f"  {port_dirs.get(b, 'inout')} [{max(idxs)}:{min(idxs)}] {b};")
    header = ", ".join(scalars + sorted(buses))
    lines = [f"// generated by python -m lanes.retrace_netlist from {ex.top.name}'s GDS; not tracked, see the "
             "provenance JSON beside this file",
             f"module {ex.top.name} ({header});", *decl]
    used, body, missing_pins = set(), [], []
    for inst in sorted(ex.logic_instances(), key=lambda i: i["name"]):
        pins = lef[inst["master"]]["pins"]
        pin_bus = collections.defaultdict(dict)          # bus base -> {bit: LEF pin name}
        scalar_pins = []
        for pin in pins:
            if pin in ex.tech.supply_pins or pins[pin].get("use") in ("POWER", "GROUND"):
                continue
            m = _BUS_BIT.match(pin)
            if m:
                pin_bus[m.group(1)][int(m.group(2))] = pin
            else:
                scalar_pins.append(pin)
        conns = []
        for pin in sorted(scalar_pins):
            net = ex.net_of.get((inst["name"], pin))
            if net is None:
                missing_pins.append((inst["name"], pin))
                continue
            used.add(net)
            conns.append(f".{_vident(pin)}({net if net in ex.ports else vname(net)})")
        for base in sorted(pin_bus):
            bits = pin_bus[base]
            refs = []
            for b in sorted(bits, reverse=True):          # MSB..LSB: the LEF's own per-bit order
                net = ex.net_of.get((inst["name"], bits[b]))
                if net is None:
                    missing_pins.append((inst["name"], bits[b]))
                    continue
                used.add(net)
                refs.append(net if net in ex.ports else vname(net))
            conns.append(f".{_vident(base)}({{{', '.join(refs)}}})")
        body.append(f"  {inst['master']} {_vident(inst['name'])} ({', '.join(conns)});")
    if missing_pins:
        # a signal pin the extraction found no conductor under: leaving it unconnected would write a netlist
        # that is not the layout's, so stop here as the DEF lookups and the sanity check do
        raise SystemExit(f"{len(missing_pins)} signal pin(s) have no extracted geometry, e.g. {missing_pins[:5]}")
    for net in sorted(used):
        if net not in ex.ports:
            lines.append(f"  wire {vname(net)};")
    lines += body
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def _git_info(repo):
    """RETRACE's commit and whether its tree is dirty; None/None if `repo`
    is not a git checkout (e.g. a plain source drop) or git is missing."""
    try:
        commit = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", repo, "status", "--porcelain"],
                                     capture_output=True, text=True, check=True).stdout.strip())
        return {"commit": commit, "dirty": dirty}
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return {"commit": None, "dirty": None}


def _tool_versions():
    import gdstk
    import shapely
    return {"python": sys.version.split()[0],
             "gdstk": getattr(gdstk, "__version__", None), "shapely": getattr(shapely, "__version__", None)}


def build_provenance(gds, def_path, stdcell_lef, macro_lef, retrace_root, extract_py, summary, sanity, dt):
    """The provenance record written beside the generated Verilog: enough to
    answer "which GDS, which RETRACE, and what did it find" without
    re-running the extraction (see the module docstring). `summary` carries
    the net-naming counts (`_name_nets_from_def`) under its own "naming" key;
    `sanity` is `_run_sanity_check`'s summary."""
    srcs = {"gds": gds, "def": def_path, "stdcell_lef": stdcell_lef, "macro_lef": macro_lef}
    return {
        "generator": "lanes.retrace_netlist", "top": TOP,
        "sources": {name: {"path": str(p), "sha256": _sha256(p)} for name, p in srcs.items()},
        "retrace": {"root": str(retrace_root), **_git_info(retrace_root), "extract_py_sha256": _sha256(extract_py)},
        "counts": summary, "sanity": sanity, "tools": _tool_versions(), "extraction_seconds": round(dt, 1),
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def generate(gds, def_path, top=TOP, retrace_root=DEFAULT_RETRACE_ROOT,
             stdcell_lef=None, macro_lef=None, out=None):
    """Extract `gds` under `tech.IHP_SG13CMOS5L`, name instances from
    `def_path`, and write the structural Verilog and its provenance record
    to `out` (default `lanes/build/retrace.v`). Returns (out_path,
    provenance_path, ex.summary()). Needs RETRACE's own Python -- see the
    module docstring."""
    Extraction, vname, read_lef, IHP_SG13CMOS5L, read_def, lvs = _import_retrace(retrace_root)

    stdcell_lef = stdcell_lef or os.path.join(
        os.environ.get("PDK_ROOT", os.path.expanduser("~/ttsetup/pdk")),
        "ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_stdcell.lef")
    macro_lef = macro_lef or f"{TEMPO_ROOT}/macro/{MACRO}/{MACRO}.lef"
    out = Path(out) if out is not None else BUILD / "retrace.v"
    if not out.is_absolute():
        out = ROOT / out

    lef = read_lef(stdcell_lef)
    lef.update(read_lef(macro_lef))

    t0 = time.time()
    ex = Extraction(str(gds), lef, top, tech=IHP_SG13CMOS5L)
    dt = time.time() - t0

    _normalize_macro_pins(ex)                       # before renaming: keys off the current (GDS) instance name
    sanity = _run_sanity_check(ex, lef, lvs)         # before any renaming -- see its own docstring for why

    def_data = read_def(str(def_path))               # read once: also used below for net labels
    place_report = _rename_from_def(ex, lvs, def_data)
    naming = _name_nets_from_def(ex, lef, lvs, def_data["nets"])

    verilog = to_verilog(ex, lef, vname)

    summary = {**ex.summary(),
               "placements": {**{k: v for k, v in place_report.items() if k in ("gds_total", "def_total", "matched")},
                              **{k: len(place_report[k]) for k in ("only_gds", "only_def", "ambiguous")}},
               "naming": naming}
    prov = build_provenance(gds, def_path, stdcell_lef, macro_lef, retrace_root,
                             os.path.join(retrace_root, "tools", "retrace", "extract.py"), summary, sanity, dt)
    data = verilog.encode()
    prov["netlist"] = {"path": str(out), "sha256": hashlib.sha256(data).hexdigest()}
    prov_path = out.with_name(out.name + ".provenance.json")
    # both written whole (temp file, then rename), the netlist first: a run stopped between the two renames
    # leaves a record that names another netlist, which lanes.netlist refuses (_check_provenance)
    out.parent.mkdir(parents=True, exist_ok=True)
    for path, blob in ((out, data), (prov_path, (json.dumps(prov, indent=1, sort_keys=True) + "\n").encode())):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(blob)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return out, prov_path, summary


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lanes.retrace_netlist", description=__doc__.split("\n\n")[0])
    ap.add_argument("gds")
    ap.add_argument("def_path", metavar="def",
                    help="the DEF placed alongside the GDS (labels only -- instance placement and net names -- "
                         "never connectivity)")
    ap.add_argument("--top", default=TOP)
    ap.add_argument("--retrace-root", default=DEFAULT_RETRACE_ROOT,
                    help="RETRACE checkout (default $RETRACE_ROOT or ~/Jane_Street_Reverse_ASIC)")
    ap.add_argument("--stdcell-lef", default=None, help="default: $PDK_ROOT/ihp-sg13cmos5l/.../sg13cmos5l_stdcell.lef")
    ap.add_argument("--macro-lef", default=None, help=f"default: $TEMPO_ROOT/macro/{MACRO}/{MACRO}.lef")
    ap.add_argument("--out", default=None, help="default: lanes/build/retrace.v")
    a = ap.parse_args(argv)
    out, prov_path, summary = generate(a.gds, a.def_path, top=a.top, retrace_root=a.retrace_root,
                                       stdcell_lef=a.stdcell_lef, macro_lef=a.macro_lef, out=a.out)
    print(f"wrote {out} and {prov_path}")
    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
