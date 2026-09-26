"""Whether a test can load a compiled program on this machine
(netlist.load_program): Yosys to build it, or a build copied here with the
record of its sources (lanes/build/<which>.sources.json; load_program still
refuses it if it does not match the sources here)."""
import os
import shutil

from lanes.netlist import BUILD, LIB, netlist_sources


def can_load(which="generic"):
    yosys = shutil.which("yosys") is not None
    recorded = (BUILD / f"{which}.sources.json").exists()
    if which == "generic":
        return yosys or recorded
    # a routed-netlist program (signoff, retrace): built here (Yosys, its sources -- test/gate_level_netlist.v for
    # signoff, lanes.retrace_netlist's netlist and provenance record for retrace -- and the liberty file), or copied
    # with its record, its sources, and either its compiled program or what compiling it needs (the liberty file,
    # generic)
    srcs = all(p.is_file() for p in netlist_sources(which).values())
    return ((yosys and srcs and os.path.exists(LIB))
            or (recorded and srcs
                and ((BUILD / f"{which}.prog.pkl").exists() or (os.path.exists(LIB) and can_load("generic")))))


REASON = "no program here to load: neither Yosys (and what building it needs) nor a build copied with its record"
