"""load_program's cache: a Yosys JSON is used only while its record
(`<which>.sources.json`) was written for it and names the current design
files, so a new routed netlist or RTL is not simulated as the old one; without
Yosys a stale, unrecorded or replaced JSON is refused instead of rebuilt; a
run's classification workers (`expect`) take the run's program from the cache
and never rebuild; one process at a time builds, and no reader sees half a
file. None of these tests runs Yosys or compiles a real netlist: compile_json
is replaced by a stub, the names recovery too, and the builds use a fake yosys
script."""
import json
import os
import pickle
import shutil
import stat
import sys
import threading
import types

import pytest

from lanes import netlist
from lanes.paths import ROOT

NO_YOSYS = "no-such-yosys-for-lanes-tests"


@pytest.fixture
def build(tmp_path, monkeypatch):
    b = tmp_path / "build"
    b.mkdir()
    monkeypatch.setattr(netlist, "BUILD", b)
    return b


@pytest.fixture
def stub(monkeypatch):
    """compile_json replaced: records the JSONs it compiles, returns a stand-in program."""
    calls = []

    def compile_json(js, **kw):
        calls.append(js)
        return types.SimpleNamespace(stats={"warnings": []}, names={})
    monkeypatch.setattr(netlist, "compile_json", compile_json)
    return calls


@pytest.fixture
def signoff_env(monkeypatch, tmp_path):
    """What compiling a signoff program needs besides the netlist, stood in for:
    a liberty file, and the names recovery against the generic program."""
    from lanes import names
    lib = tmp_path / "cells.lib"
    lib.write_text("library (stub) {}\n")
    monkeypatch.setattr(netlist, "LIB", str(lib))
    monkeypatch.setattr(names, "recover", lambda prog, ref, wanted: {})
    monkeypatch.setattr(names, "verify", lambda prog, ref, wanted: True)
    return lib


def _no_compile(monkeypatch):
    def fail(js, **kw):
        raise AssertionError(f"compile_json({js}) called: the cached program should have been used")
    monkeypatch.setattr(netlist, "compile_json", fail)


def _record(build, which, netlist_path=None, js_text="{}"):
    """A JSON and its record for the current sources (what load_program writes after a build)."""
    js = build / f"{which}.json"
    js.write_text(js_text)
    h = netlist.hash_sources(netlist.netlist_sources(which, netlist_path))
    st = {**h, "json_sha256": netlist._sha256(js)}
    (build / f"{which}.sources.json").write_text(json.dumps(st))
    return st


def _cached_program(build, which, st, **stats):
    """A compiled program for record `st` in the cache (newer than everything it depends on)."""
    prog = types.SimpleNamespace(stats={"warnings": [], "source_digest": st["digest"], "sources": st["sources"],
                                        **stats}, names={})
    pk = build / f"{which}.prog.pkl"
    pk.write_bytes(pickle.dumps(prog))
    t = max(p.stat().st_mtime for p in (build / f"{which}.json", ROOT / "lanes" / "netlist.py",
                                        ROOT / "lanes" / "liberty.py", ROOT / "lanes" / "names.py")) + 10
    os.utime(pk, (t, t))
    return prog


def _fake_yosys(tmp_path, body="", sleep=0.0):
    """An executable standing in for yosys: logs its -p script, writes its -l log and '{}' to the
    write_json path (after `body`, and after sleeping `sleep` seconds)."""
    log = tmp_path / "yosys_calls.txt"
    exe = tmp_path / "fake-yosys"
    exe.write_text(f"""#!{sys.executable}
import re, sys, time
script = sys.argv[sys.argv.index("-p") + 1]
open({str(log)!r}, "a").write(script + "\\n")
open(sys.argv[sys.argv.index("-l") + 1], "w").write("log")
time.sleep({sleep})
out = re.search(r"write_json ([^;\\s]+)", script).group(1)
{body}
open(out, "w").write("{{}}")
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe), log


def _calls(log):
    return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def routed(tmp_path):
    p = tmp_path / "routed.v"
    p.write_text("module routed_layout; endmodule\n")
    return p


# ---- the sources and their hashes

def test_sources_and_hashes(tmp_path, routed):
    g = netlist.netlist_sources("generic")
    assert "src/tempo_core.v" in g and "src/tempo_defs.vh" in g
    s = netlist.netlist_sources("signoff", routed)
    assert list(s.values()) == [routed.resolve(), (ROOT / "src" / f"{netlist.MACRO}.v").resolve()]
    h = netlist.hash_sources(s)
    assert len(h["digest"]) == 64 and set(h["sources"]) == set(s)
    cp = tmp_path / "copy.v"          # the digest is over the contents: a copy elsewhere hashes the same
    shutil.copy(routed, cp)
    assert netlist.hash_sources(netlist.netlist_sources("signoff", cp))["digest"] == h["digest"]
    routed.write_text("module routed_layout; wire w; endmodule\n")
    assert netlist.hash_sources(s)["digest"] != h["digest"]
    assert netlist.hash_sources(netlist.netlist_sources("signoff", tmp_path / "absent.v")) is None


def test_retrace_provenance_must_describe_the_netlist(tmp_path, routed):
    """retrace's sources end with the provenance record lanes.retrace_netlist writes beside the
    netlist: without it the netlist is a missing source, and a record written for another netlist
    (a run stopped between the generator's two renames) is refused."""
    import hashlib
    srcs = netlist.netlist_sources("retrace", routed)
    prov = routed.with_name(routed.name + ".provenance.json")
    assert list(srcs.values()) == [routed.resolve(), (ROOT / "src" / f"{netlist.MACRO}.v").resolve(), prov.resolve()]
    assert netlist.hash_sources(srcs) is None
    prov.write_text(json.dumps({"netlist": {"sha256": hashlib.sha256(routed.read_bytes()).hexdigest()}}))
    netlist._check_provenance(srcs, netlist.hash_sources(srcs))
    routed.write_text("module routed_layout; wire w; endmodule\n")
    with pytest.raises(RuntimeError, match="does not describe"):
        netlist._check_provenance(srcs, netlist.hash_sources(srcs))
    prov.write_text("{}")
    with pytest.raises(RuntimeError, match="does not describe"):
        netlist._check_provenance(srcs, netlist.hash_sources(srcs))


def test_relative_netlist_is_taken_from_the_current_directory(tmp_path, routed, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert next(iter(netlist.netlist_sources("signoff", "routed.v").values())) == routed.resolve()


def test_generic_sources_skip_editor_files(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    for s in netlist.RTL_SOURCES:
        (src / s).write_text("")
    (src / "defs.vh").write_text("`define X 1\n")
    (src / ".#defs.vh").symlink_to("user@host.123:456")        # an Emacs lock file: a dangling link
    (src / ".hidden.vh").write_text("")
    monkeypatch.setattr(netlist, "ROOT", tmp_path)
    names = set(netlist.netlist_sources("generic"))
    assert "src/defs.vh" in names and not any(n.startswith("src/.") for n in names)
    assert netlist.hash_sources(netlist.netlist_sources("generic")) is not None


# ---- refused without Yosys

def test_stale_json_is_refused(build, stub):
    st = _record(build, "generic")
    st["digest"] = "0" * 64
    (build / "generic.sources.json").write_text(json.dumps(st))
    with pytest.raises(RuntimeError, match="made from other sources"):
        netlist.load_program("generic", yosys=NO_YOSYS)
    assert not stub


@pytest.mark.parametrize("record", ["not json", "[]", "null", '"x"', "{}", "WRONG_SHAPE"])
def test_unrecorded_or_malformed_record_is_refused(build, stub, record):
    (build / "generic.json").write_text("{}")       # a cache from before the sources were recorded
    if record == "WRONG_SHAPE":                      # the JSON's hash, but no digest or sources
        record = json.dumps({"json_sha256": netlist._sha256(build / "generic.json")})
    (build / "generic.sources.json").write_text(record)
    with pytest.raises(RuntimeError, match="no record of its sources"):
        netlist.load_program("generic", yosys=NO_YOSYS)
    assert not stub


def test_json_without_record_is_refused(build, stub):
    (build / "generic.json").write_text("{}")
    with pytest.raises(RuntimeError, match="no record of its sources"):
        netlist.load_program("generic", yosys=NO_YOSYS)


def test_replaced_json_is_refused(build, stub):
    _record(build, "generic")
    (build / "generic.json").write_text('{"modules": {}}')    # e.g. synth_generic() into the cache path
    with pytest.raises(RuntimeError, match="no record of its sources"):
        netlist.load_program("generic", yosys=NO_YOSYS)
    assert not stub


def test_missing_json_is_refused(build, stub):
    with pytest.raises(RuntimeError, match="is missing"):
        netlist.load_program("generic", yosys=NO_YOSYS)


def test_record_without_its_json_is_refused_or_rebuilt(build, stub, tmp_path):
    _record(build, "generic")
    (build / "generic.json").unlink()
    with pytest.raises(RuntimeError, match="is missing"):
        netlist.load_program("generic", yosys=NO_YOSYS)
    yosys, log = _fake_yosys(tmp_path)
    netlist.load_program("generic", yosys=yosys)
    assert len(_calls(log)) == 1


def test_rebuild_request_is_refused_with_its_reason(build, stub):
    _record(build, "generic")
    with pytest.raises(RuntimeError, match="is to be rebuilt"):
        netlist.load_program("generic", rebuild=True, yosys=NO_YOSYS)


def test_new_routed_netlist_is_refused(build, stub, tmp_path):
    old, new = tmp_path / "old.v", tmp_path / "new.v"
    old.write_text("module old_layout; endmodule\n")
    new.write_text("module new_layout; endmodule\n")
    _record(build, "signoff", old)
    with pytest.raises(RuntimeError, match="made from other sources"):
        netlist.load_program("signoff", netlist=new, yosys=NO_YOSYS)
    assert not stub


def test_missing_source_is_an_error(build, stub, tmp_path):
    _record(build, "signoff", ROOT / "src" / f"{netlist.MACRO}.v")   # a record exists; the file asked for does not
    with pytest.raises(FileNotFoundError, match="absent.v"):
        netlist.load_program("signoff", netlist=tmp_path / "absent.v", yosys=NO_YOSYS)


def test_signoff_compile_without_the_liberty_file_is_refused(build, stub, signoff_env, routed, monkeypatch):
    _record(build, "signoff", routed)
    monkeypatch.setattr(netlist, "LIB", str(signoff_env) + ".absent")
    with pytest.raises(RuntimeError, match="needs the liberty file"):
        netlist.load_program("signoff", netlist=routed, yosys=NO_YOSYS)
    assert not stub


# ---- used when it matches

def test_recorded_json_is_compiled_and_carries_its_hashes(build, stub):
    st = _record(build, "generic")
    prog = netlist.load_program("generic", yosys=NO_YOSYS)
    assert stub == [build / "generic.json"]
    assert prog.stats["source_digest"] == st["digest"] and prog.stats["sources"] == st["sources"]
    with open(build / "generic.prog.pkl", "rb") as f:
        assert pickle.load(f).stats["source_digest"] == st["digest"]
    assert not list(build.glob(".*.tmp"))


def test_matching_program_is_used_from_the_cache(build, stub, monkeypatch):
    st = _record(build, "generic")
    netlist.load_program("generic", yosys=NO_YOSYS)
    _no_compile(monkeypatch)
    assert netlist.load_program("generic", yosys=NO_YOSYS).stats["source_digest"] == st["digest"]


def test_program_recording_another_digest_is_compiled_again(build, stub):
    st = _record(build, "generic")
    _cached_program(build, "generic", {**st, "digest": "f" * 64})
    assert netlist.load_program("generic", yosys=NO_YOSYS).stats["source_digest"] == st["digest"]
    assert len(stub) == 1


@pytest.mark.parametrize("dep", ["netlist.py", "liberty.py", "names.py"])
def test_program_older_than_the_compiler_is_compiled_again(build, stub, signoff_env, routed, tmp_path,
                                                           monkeypatch, dep):
    code = tmp_path / "code"
    code.mkdir()
    for f in ("netlist.py", "liberty.py", "names.py"):
        (code / f).write_text("")
        os.utime(code / f, (100, 100))
    monkeypatch.setattr(netlist, "__file__", str(code / "netlist.py"))
    monkeypatch.setattr(netlist.liberty, "__file__", str(code / "liberty.py"))
    st = _record(build, "signoff", routed)
    _record(build, "generic")
    os.utime(build / "signoff.json", (50, 50))
    prog = types.SimpleNamespace(stats={"warnings": [], "source_digest": st["digest"], "sources": st["sources"]},
                                 names={})
    (build / "signoff.prog.pkl").write_bytes(pickle.dumps(prog))
    os.utime(build / "signoff.prog.pkl", (200, 200))
    netlist.load_program("signoff", netlist=routed, yosys=NO_YOSYS)
    assert not stub                                  # current: used from the cache
    os.utime(code / dep, (300, 300))
    netlist.load_program("signoff", netlist=routed, yosys=NO_YOSYS)
    assert stub[0] == build / "signoff.json"         # (then generic's, which the names are recovered against)


def test_signoff_program_is_reused_without_the_generic_one(build, stub, routed, monkeypatch):
    """The names were recovered against the generic program when the signoff
    program was compiled; reusing it needs neither generic.json nor the RTL
    it came from (an RTL change does not invalidate a routed netlist)."""
    st = _record(build, "signoff", routed)
    _cached_program(build, "signoff", st, reference_digest="an older RTL")
    _no_compile(monkeypatch)
    got = netlist.load_program("signoff", netlist=routed, yosys=NO_YOSYS)
    assert got.stats["reference_digest"] == "an older RTL"
    assert not (build / "generic.json").exists()


def test_json_replaced_while_compiling_is_not_recorded(build, monkeypatch):
    _record(build, "generic")

    def compile_json(js, **kw):                      # a sync renames a new JSON in meanwhile
        js.write_text('{"new": 2}')
        return types.SimpleNamespace(stats={"warnings": []}, names={})
    monkeypatch.setattr(netlist, "compile_json", compile_json)
    with pytest.raises(RuntimeError, match="changed while it was compiled"):
        netlist.load_program("generic", yosys=NO_YOSYS)
    assert not (build / "generic.prog.pkl").exists()


def test_write_replace_leaves_the_old_file_whole(tmp_path, monkeypatch):
    p = tmp_path / "x.prog.pkl"
    p.write_bytes(b"old")
    real = type(p).write_bytes

    def half(self, data):
        real(self, data[:len(data) // 2])
        raise KeyboardInterrupt
    monkeypatch.setattr(type(p), "write_bytes", half)
    with pytest.raises(KeyboardInterrupt):
        netlist._write_replace(p, b"new contents")
    monkeypatch.setattr(type(p), "write_bytes", real)
    assert p.read_bytes() == b"old" and [x.name for x in tmp_path.iterdir()] == ["x.prog.pkl"]


# ---- expect: a run's classification workers

def test_expect_takes_the_runs_program_from_the_cache_whatever_the_sources(build, stub, routed, monkeypatch):
    st = _record(build, "signoff", routed)
    _cached_program(build, "signoff", st)
    routed.write_text("module edited_since; endmodule\n")         # the sources changed after the run loaded
    _no_compile(monkeypatch)
    assert netlist.load_program("signoff", netlist=routed, expect=st["digest"]).stats["source_digest"] == st["digest"]
    with pytest.raises(RuntimeError, match="made from other sources"):
        netlist.load_program("signoff", netlist=routed, yosys=NO_YOSYS)     # without expect: stale


def test_expect_refuses_a_cache_holding_another_program_and_never_rebuilds(build, stub, tmp_path):
    st = _record(build, "generic")
    yosys, log = _fake_yosys(tmp_path)
    with pytest.raises(RuntimeError, match="now holds sources"):
        netlist.load_program("generic", expect="e" * 64, yosys=yosys)
    (build / "generic.json").write_text('{"modules": {}}')      # the cache changed under the run
    with pytest.raises(RuntimeError, match="not rebuilt here"):
        netlist.load_program("generic", expect=st["digest"], yosys=yosys)
    assert not _calls(log)


def test_expect_never_builds_the_generic_program_for_a_signoff_compile(build, stub, signoff_env, routed, tmp_path):
    st = _record(build, "signoff", routed)                     # current record, no compiled program
    g = _record(build, "generic")
    g["digest"] = "0" * 64                                     # the generic cache is stale
    (build / "generic.sources.json").write_text(json.dumps(g))
    yosys, log = _fake_yosys(tmp_path)
    with pytest.raises(RuntimeError, match="not rebuilt in this process"):
        netlist.load_program("signoff", netlist=routed, expect=st["digest"], yosys=yosys)
    assert not _calls(log)


def test_whatif_prog_passes_the_digest(build, stub, monkeypatch):
    from lanes import whatif
    monkeypatch.setattr(whatif, "_PROG", {})
    st = _record(build, "generic")
    assert whatif._prog(("generic", st["digest"])).stats["source_digest"] == st["digest"]
    with pytest.raises(RuntimeError, match="not rebuilt here"):
        whatif._prog(("generic", "d" * 64))


def test_whatif_classifies_a_report_with_its_own_program():
    from lanes import whatif
    assert whatif.report_netlist({"netlist": "signoff", "netlist_digest": "ab" * 32}) == ("signoff", "ab" * 32)
    assert whatif.report_netlist({"netlist": "signoff"}) == "signoff"
    assert whatif.report_netlist({}, "generic") == "generic"


# ---- built with Yosys

def test_generic_build_round_trip(build, stub, tmp_path):
    """load_program builds and records; a later load (no Yosys) accepts that record."""
    yosys, log = _fake_yosys(tmp_path)
    first = netlist.load_program("generic", yosys=yosys)
    assert len(_calls(log)) == 1 and "synth -top" in _calls(log)[0]
    assert (build / "generic.json").read_text() == "{}" and (build / "generic.json.log").read_text() == "log"
    assert sorted(p.name for p in build.iterdir() if p.name.startswith(".")) == [".generic.lock"]
    (build / "generic.prog.pkl").unlink()
    again = netlist.load_program("generic", yosys=NO_YOSYS)
    assert again.stats["source_digest"] == first.stats["source_digest"]
    assert again.stats["sources"] == first.stats["sources"]


def test_signoff_build_reads_the_given_netlist_and_builds_generic_first(build, stub, signoff_env, routed, tmp_path):
    yosys, log = _fake_yosys(tmp_path)
    prog = netlist.load_program("signoff", netlist=routed, yosys=yosys)
    calls = _calls(log)
    assert len(calls) == 2
    assert f"read_verilog {routed.resolve()}" in calls[0] and "synth -top" in calls[1]
    g = json.loads((build / "generic.sources.json").read_text())
    assert prog.stats["reference_digest"] == g["digest"]
    st = json.loads((build / "signoff.sources.json").read_text())
    assert st["digest"] == netlist.hash_sources(netlist.netlist_sources("signoff", routed))["digest"]
    assert st["json_sha256"] == netlist._sha256(build / "signoff.json")
    assert not list(build.glob(".*.tmp"))


def test_signoff_rebuild_does_not_rebuild_generic(build, stub, signoff_env, routed, tmp_path):
    _record(build, "signoff", routed)
    _record(build, "generic")
    yosys, log = _fake_yosys(tmp_path)
    netlist.load_program("signoff", netlist=routed, rebuild=True, yosys=yosys)
    assert len(_calls(log)) == 1 and "read_verilog -lib" in _calls(log)[0]


def test_failed_build_leaves_the_old_json_and_no_record(build, stub, tmp_path):
    _record(build, "generic")
    (build / "generic.json").write_text('{"modules": {}}')      # stale: forces a build
    yosys, _ = _fake_yosys(tmp_path, body="open(out, 'w').write('{\"trunc'); sys.exit(1)")
    with pytest.raises(Exception):
        netlist.load_program("generic", yosys=yosys)
    assert not (build / "generic.sources.json").exists()
    assert (build / "generic.json").read_text() == '{"modules": {}}'     # the half-written output went elsewhere
    assert not list(build.glob(".*.tmp"))


def test_source_changing_during_the_build_is_not_recorded(build, stub, routed, tmp_path):
    yosys, _ = _fake_yosys(tmp_path, body=f"open({str(routed)!r}, 'a').write('// edited\\n')")
    with pytest.raises(RuntimeError, match="changed while Yosys read it"):
        netlist.load_program("signoff", netlist=routed, yosys=yosys)
    assert not (build / "signoff.sources.json").exists() and not (build / "signoff.json").exists()
    assert not list(build.glob(".*.tmp"))


def test_one_process_at_a_time_builds(build, stub, tmp_path):
    """Two loads at once (flock conflicts between separate opens, in one process
    too): Yosys runs once, both get the program, one compile."""
    yosys, log = _fake_yosys(tmp_path, sleep=0.5)
    errors, got = [], []

    def load():
        try:
            got.append(netlist.load_program("generic", yosys=yosys).stats["source_digest"])
        except Exception as e:              # noqa: BLE001  (reported below)
            errors.append(e)
    ts = [threading.Thread(target=load) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors and len(got) == 2 and got[0] == got[1]
    assert len(_calls(log)) == 1 and len(stub) == 1
