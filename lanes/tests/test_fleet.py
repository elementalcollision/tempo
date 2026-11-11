"""lanes.fleet: blocks streamed to long-running sweeps, reports merged; the
sweep's assignment-driven seed source. (The ssh host path is exercised by hand
against the Mac mini; here: two sweeps on this machine.)"""
import json
import re

from lanes import fleet, sweep


def test_fleet_streams_blocks_to_two_hosts(tmp_path):
    """Seed 1941 in this range used to be the A1 artefact; the 2026-09-25
    generator fix means every seed here now matches."""
    rc = fleet.main(["--start", "1921", "--blocks", "4", "--block", "32", "--ahead", "1", "--poll", "0.5",
                     "--host", "local:2", "--host", "local2:2", "--out", str(tmp_path), "--",
                     "--backend", "cpu", "--lanes", "64", "--iss-lanes", "64", "--classify-workers", "1"])
    assert rc == 0
    rep = json.loads((tmp_path / "fleet_report.json").read_text())
    assert rep["seeds"] == 128 and rep["total"] == {"seeds": 128, "matched": 128}
    assert sorted(r["host"] for r in rep["segments"]) == ["local", "local2"]
    assert sum(r["blocks"] for r in rep["segments"]) == 4 and all(r["rc"] == 0 for r in rep["segments"])
    assert rep["new"] == [] and rep["errors"] == [] and rep["incomplete_blocks"] == {}
    blocks = sorted(p.name for p in tmp_path.glob("local*/generic_t2_l60_*.json"))
    assert blocks == sorted(f"generic_t2_l60_{1921 + 32 * b}-{1921 + 32 * b + 31}.json" for b in range(4))


def test_assigned_blocks_source(tmp_path):
    src = sweep.AssignedBlocks(tmp_path, 1000, 10)
    assert src.next_chunk(4) == []                          # nothing assigned yet
    (tmp_path / "assign-000001.json").write_text(json.dumps({"blocks": [2]}))
    src.next_poll = 0
    assert src.next_chunk(4) == [1020, 1021, 1022, 1023]
    assert src.next_chunk(8) == [1024, 1025, 1026, 1027, 1028, 1029]   # a chunk never crosses a block
    (tmp_path / "assign-000002.json").write_text(json.dumps({"blocks": [0]}))
    (tmp_path / "done").write_text("")
    src.next_poll = 0
    assert src.next_chunk(20) == list(range(1000, 1010))
    src.next_poll = 0
    assert src.next_chunk(4) is None and src.assigned == [2, 0]


def test_sweep_from_assignment_files(tmp_path):
    """A sweep fed by assignment files records exactly the assigned blocks."""
    d = tmp_path / "assign"
    d.mkdir()
    (d / "assign-000001.json").write_text(json.dumps({"blocks": [1]}))
    (d / "assign-000002.json").write_text(json.dumps({"blocks": [0]}))
    (d / "done").write_text("")
    rc = sweep.main(["--start", "1921", "--blocks", "5", "--block", "32", "--assign-dir", str(d), "--backend", "cpu",
                     "--lanes", "64", "--workers", "1", "--iss-lanes", "64", "--classify-workers", "1",
                     "--out", str(tmp_path)])
    assert rc == 0
    rep = json.loads((tmp_path / "sweep_report.json").read_text())
    assert rep["blocks_done"] == 2 and rep["total"] == {"seeds": 64, "matched": 64}
    assert sorted(p.name for p in tmp_path.glob("generic_*.json")) == ["generic_t2_l60_1921-1952.json",
                                                                      "generic_t2_l60_1953-1984.json"]


def test_merge_reports_problems(tmp_path):
    """A host without a report, a new cause and an incomplete block all reach the fleet report."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "sweep_report.json").write_text(json.dumps({
        "total": {"seeds": 10, "matched": 9}, "new": [{"seed": 5, "diffs": ["x"]}], "not_reproduced": [],
        "errors": [], "classify_errors": [], "incomplete_blocks": {"t": {"settled": 3}},
        "coverage": {"ADD": {"static": 2, "retired_t0": 1, "retired_t1": 0, "blocked": 0},
                     "SIN": {"static": 0, "retired_t0": 0, "retired_t1": 0, "blocked": 0}}}))
    segs = [{"host": "h", "start": 1, "blocks": 1, "block": 10, "out": a, "rc": 1},
            {"host": "h2", "start": 1, "blocks": 1, "block": 10, "out": b, "rc": -1}]
    rep = fleet.merge(segs, 2.0)
    assert rep["seeds"] == 20 and rep["total"] == {"seeds": 10, "matched": 9}
    assert rep["new"][0]["seed"] == 5 and rep["new"][0]["segment"] == "a"
    assert rep["incomplete_blocks"] == {"t": {"settled": 3}}
    assert rep["segments"][1]["missing_report"] is True
    assert rep["never_retired"] == ["SIN"] and rep["never_in_programs"] == ["SIN"]


def test_merge_compares_the_hosts_netlists(tmp_path):
    """Each segment's netlist digest reaches the fleet report; segments that simulated
    different netlists (or one from before the digest was recorded) are listed apart."""
    segs = []
    for name, dig in (("a", "d1"), ("b", "d1"), ("c", "d2"), ("d", None)):
        (tmp_path / name).mkdir()
        rep = {"total": {"seeds": 1, "matched": 1}, **({"netlist_digest": dig} if dig else {})}
        (tmp_path / name / "sweep_report.json").write_text(json.dumps(rep))
        segs.append({"host": name, "start": 1, "blocks": 1, "block": 1, "out": tmp_path / name, "rc": 0})
    assert fleet.merge(segs[:2], 1.0)["netlist_digests"] == ["d1"]
    assert fleet.merge(segs[:3], 1.0)["netlist_digests"] == ["d1", "d2"]
    assert fleet.merge([segs[0], segs[3]], 1.0)["netlist_digests"] == [None, "d1"]
    assert [r["netlist_digest"] for r in fleet.merge(segs, 1.0)["segments"]] == ["d1", "d1", "d2", None]


def test_sweep_idle_with_classification_pending(tmp_path):
    """A streamed sweep that has settled all its assigned seeds, with a
    classification still running, must still record the block: the fleet
    hands out the next block only after that (an idle loop blocked on the
    supply used to wait for ever)."""
    import subprocess
    import sys
    import time
    d = tmp_path / "assign"
    d.mkdir()
    (d / "assign-000001.json").write_text(json.dumps({"blocks": [0]}))       # 1921-1952: 1941 was A1
    p = subprocess.Popen([sys.executable, "-m", "lanes.sweep", "--start", "1921", "--blocks", "2", "--block", "32",
                          "--assign-dir", str(d), "--backend", "cpu", "--lanes", "64", "--workers", "1",
                          "--iss-lanes", "64", "--classify-workers", "1", "--out", str(tmp_path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        t0 = time.time()
        while time.time() - t0 < 150:
            try:
                if json.loads((tmp_path / "sweep_report.json").read_text()).get("blocks_done", 0) >= 1:
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.5)
        else:
            raise AssertionError("the first block was never recorded")
        (d / "assign-000002.json").write_text(json.dumps({"blocks": [1]}))
        (d / "done").write_text("")
        assert p.wait(timeout=150) == 0
    finally:
        if p.poll() is None:
            p.kill()
    rep = json.loads((tmp_path / "sweep_report.json").read_text())
    assert rep["blocks_done"] == 2 and rep["total"] == {"seeds": 64, "matched": 64}


def test_merge_classify_summaries(tmp_path):
    """The hosts' "classify" summaries add up; disagreements, digest mismatches
    and failed vector verdicts keep their host's segment."""
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    for d in (a, b, c):
        d.mkdir()
    (a / "sweep_report.json").write_text(json.dumps({"total": {"seeds": 10}, "classify": {
        "mode": "vector", "sample": 16, "vector": 5, "cpu": {"horizon": 1, "new": 1}, "sampled": 1, "checks": 2,
        "disagreements": [{"seed": 3, "fields": ["data"], "cause_vector": "new", "cause_cpu": "base"}],
        "digest_mismatches": [], "vector_errors": [], "check_errors": []}}))
    (b / "sweep_report.json").write_text(json.dumps({"total": {"seeds": 10}, "classify": {
        "mode": "vector", "sample": 16, "vector": 7, "cpu": {"new": 2, "long": 1}, "sampled": 0, "checks": 2,
        "disagreements": [], "digest_mismatches": [{"seed": 14, "lane": "0" * 16, "rebuilt": "1" * 16}],
        "vector_errors": [{"seed": 15, "error": "x"}], "check_errors": [], "unchecked": 2}}))
    (c / "sweep_report.json").write_text(json.dumps({"total": {"seeds": 10}}))      # a report from before
    segs = [{"host": h, "start": 1, "blocks": 1, "block": 10, "out": d, "rc": 0} for h, d in
            (("a", a), ("b", b), ("c", c))]
    cl = fleet.merge(segs, 1.0)["classify"]
    assert (cl["mode"], cl["vector"], cl["cpu"], cl["checks"], cl["sampled"], cl["unchecked"]) == \
        ("vector", 12, {"horizon": 1, "new": 3, "long": 1}, 4, 1, 2)
    assert cl["disagreements"] == [{"seed": 3, "fields": ["data"], "cause_vector": "new", "cause_cpu": "base",
                                    "segment": "a"}]
    assert cl["digest_mismatches"][0]["segment"] == "b" and cl["vector_errors"][0]["segment"] == "b"
    assert fleet.merge(segs[2:], 1.0)["classify"] == {}


def test_merge_keeps_each_hosts_iss_engines(tmp_path):
    """The fleet report says which ISS each host's supply workers ran (fastiss or VecISS),
    per host and summed; a report from before the count has none."""
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
    (a / "sweep_report.json").write_text(json.dumps({"total": {"seeds": 10},
                                                     "workers_timing": {"iss_engines": {"fastiss": 3}}}))
    (b / "sweep_report.json").write_text(json.dumps({"total": {"seeds": 10}}))
    segs = [{"host": h, "start": 1, "blocks": 1, "block": 10, "out": d, "rc": 0} for h, d in (("a", a), ("b", b))]
    rep = fleet.merge(segs, 1.0)
    assert rep["segments"][0]["iss_engines"] == {"fastiss": 3} and "iss_engines" not in rep["segments"][1]
    assert rep["iss_engines"] == {"fastiss": 3}


def test_remote_sweep_gets_the_lanes_switches(tmp_path, monkeypatch):
    """A remote host's sweep is given LANES_FASTASM / LANES_FASTGEN / LANES_FASTISS when
    they are set here (so LANES_FASTISS=0 runs its workers on VecISS), nothing otherwise."""
    import subprocess
    sent = []
    monkeypatch.setattr(fleet.Remote, "_ssh", lambda self, cmd, timeout=60, input=None: (
        sent.append(cmd), subprocess.CompletedProcess([], 0, "started\n", ""))[1])
    for k in fleet.PASS_ENV:
        monkeypatch.delenv(k, raising=False)
    fleet.Remote("mini", "user@host", 2, "run1").start(["--start", "1"], tmp_path / "a")
    assert "LANES_FAST" not in sent[-1] and "../venv/bin/python -m lanes.sweep" in sent[-1]
    monkeypatch.setenv("LANES_FASTISS", "0")
    monkeypatch.setenv("LANES_FASTGEN", "0")
    fleet.Remote("mini", "user@host", 2, "run2").start(["--start", "1"], tmp_path / "b")
    assert "LANES_FASTGEN=0 LANES_FASTISS=0 ../venv/bin/python -m lanes.sweep" in sent[-1]


def test_remote_sh_keeps_the_hosts_builds_and_passes_the_switches(tmp_path):
    """lanes/remote.sh sync brings the compiled programs up to date here first (a
    failure is a warning: the remote refuses a stale program itself), neither
    ships this machine's fastgen / fastiss builds nor deletes the remote's own
    (their names hash the host's compiler) or a build in progress there; run
    passes LANES_FASTISS (and LANES_FASTASM / LANES_FASTGEN) on.
    The "remote" here is a local directory and a stand-in ssh."""
    import os
    import subprocess
    from lanes.paths import ROOT
    dst = tmp_path / "dst:lanes" / "tempo" / "lanes" / "build"     # REMOTE_HOST:lanes/tempo/, a local path
    dst.mkdir(parents=True)
    mine = ["fastiss-MINI.so", ".fastiss-MINI.so.123.abc.tmp", "fastgen-MINI.so", ".fastgen-MINI.so.9.x.tmp"]
    for n in mine:
        (dst / n).write_text("")
    # sync first brings the programs up to date here (a stand-in python that fails: sync warns and goes on)
    py = tmp_path / "python"
    py.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {tmp_path / "py.args"}\nexit 1\n')
    py.chmod(0o755)
    env = {**os.environ, "REMOTE_HOST": str(tmp_path / "dst"), "PYTHON": str(py)}
    env.pop("LANES_PROGRAMS", None)
    p = subprocess.run(["bash", str(ROOT / "lanes" / "remote.sh"), "sync"], env=env, capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    built = (tmp_path / "py.args").read_text()
    routed = (ROOT / "test" / "gate_level_netlist.v").exists()
    assert "load_program('generic')" in built and ("load_program('signoff')" in built) == routed
    assert "the generic program could not be brought up to date" in p.stderr
    here = {x.name for x in (ROOT / "lanes" / "build").glob("fast*-*")}
    got = {x.name for x in dst.iterdir()}
    assert set(mine) <= got and not (here & got) and "fastiss.c" in {x.name for x in dst.parent.iterdir()}
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "ssh").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path / "ssh.args"}\n')
    (bin_ / "ssh").chmod(0o755)
    # remote.sh has no default host; the stand-in ssh ignores which one it is given
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LANES_FASTISS": "0", "LANES_FASTGEN": "0",
           "REMOTE_HOST": "user@build-host"}
    env.pop("LANES_FASTASM", None)
    p = subprocess.run(["bash", str(ROOT / "lanes" / "remote.sh"), "run", "name", "--seeds", "1-10"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    cmd = (tmp_path / "ssh.args").read_text()
    assert re.search(r"env +LANES_FASTGEN=0 LANES_FASTISS=0 \.\./venv/bin/python -m lanes\.run", cmd), cmd
