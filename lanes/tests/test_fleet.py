"""lanes.fleet: segments handed to hosts as they free up, reports merged.
(The ssh host path is exercised by hand against the Mac mini; here: local.)"""
import json

from lanes import fleet


def test_fleet_local_segments(tmp_path):
    rc = fleet.main(["--start", "1921", "--blocks", "3", "--block", "32", "--segment", "2", "--host", "local:2",
                     "--out", str(tmp_path), "--", "--backend", "cpu", "--lanes", "64", "--iss-lanes", "64",
                     "--classify-workers", "1"])
    assert rc == 0
    rep = json.loads((tmp_path / "fleet_report.json").read_text())
    assert rep["seeds"] == 96 and rep["total"] == {"seeds": 96, "matched": 95, "cause:A1": 1}
    assert [(s["start"], s["blocks"], s["rc"]) for s in rep["segments"]] == [(1921, 2, 0), (1985, 1, 0)]
    assert rep["new"] == [] and rep["errors"] == [] and rep["incomplete_blocks"] == {}
    assert rep["coverage"] and rep["categories"]
    assert (tmp_path / "local_1921-1984" / "generic_t2_l60_1921-1952.json").exists()


def test_merge_reports_problems(tmp_path):
    """A segment without a report, a new cause and an incomplete block all reach the fleet report."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "sweep_report.json").write_text(json.dumps({
        "total": {"seeds": 10, "matched": 9}, "new": [{"seed": 5, "diffs": ["x"]}], "not_reproduced": [],
        "errors": [], "classify_errors": [], "incomplete_blocks": {"t": {"settled": 3}},
        "coverage": {"ADD": {"static": 2, "retired_t0": 1, "retired_t1": 0, "blocked": 0},
                     "SIN": {"static": 0, "retired_t0": 0, "retired_t1": 0, "blocked": 0}}}))
    segs = [{"host": "h", "start": 1, "blocks": 1, "block": 10, "out": a, "rc": 1},
            {"host": "h", "start": 11, "blocks": 1, "block": 10, "out": b, "rc": -1}]
    rep = fleet.merge(segs, 2.0)
    assert rep["seeds"] == 20 and rep["total"] == {"seeds": 10, "matched": 9}
    assert rep["new"][0]["seed"] == 5 and rep["new"][0]["segment"] == "a"
    assert rep["incomplete_blocks"] == {"t": {"settled": 3}}
    assert rep["segments"][1]["missing_report"] is True
    assert rep["never_retired"] == ["SIN"] and rep["never_in_programs"] == ["SIN"]
