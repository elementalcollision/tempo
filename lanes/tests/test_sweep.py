"""The streaming sweep: every seed of every block settles once, a block's
mismatches come back classified, and the reports add up (CPU backend, one
64-lane word, two blocks; seed 1941 is the A1 artefact)."""
import json

import pytest

from lanes import sweep


def test_sweep_two_blocks(tmp_path):
    rc = sweep.main(["--start", "1921", "--blocks", "2", "--block", "32", "--backend", "cpu", "--lanes", "64",
                     "--workers", "2", "--iss-lanes", "64", "--classify-workers", "2", "--out", str(tmp_path)])
    assert rc == 0
    rep = json.loads((tmp_path / "sweep_report.json").read_text())
    assert rep["blocks_done"] == 2 and rep["total"] == {"seeds": 64, "matched": 63, "cause:A1": 1}
    assert rep["new"] == [] and rep["not_reproduced"] == [] and rep["errors"] == []
    assert "incomplete_blocks" not in rep
    b0 = json.loads((tmp_path / "generic_t2_l60_1921-1952.json").read_text())
    b1 = json.loads((tmp_path / "generic_t2_l60_1953-1984.json").read_text())
    assert (b0["matched"], b0["mismatched"], b0["causes"]) == (31, [1941], {"A1": 1})
    assert (b1["matched"], b1["mismatched"], b1["causes"]) == (32, [], {})
    assert (tmp_path / "generic_t2_l60_1921-1952" / "fail_seed1941.s").exists()


def test_sweep_long_seeds(tmp_path):
    """Seeds that run past the stimulus horizon are re-run scalar with the whole
    schedule in the pool: the ones that match count as matched, and a mismatch
    found that way (1941, A1) is classified like any other."""
    rc = sweep.main(["--start", "1938", "--blocks", "1", "--block", "8", "--backend", "cpu", "--lanes", "64",
                     "--workers", "1", "--iss-lanes", "64", "--classify-workers", "2", "--horizon", "600",
                     "--out", str(tmp_path)])
    assert rc == 0
    d = json.loads((tmp_path / "generic_t2_l60_1938-1945.json").read_text())
    assert d["long"] and 1941 in d["long"]
    assert (d["matched"], d["mismatched"], d["causes"]) == (7, [1941], {"A1": 1})


def _args(**k):
    from types import SimpleNamespace
    a = dict(start=1, block=4, netlist="generic", threads=2, len=60, h2c=3, post=64, horizon=16384, half=1,
             backend="cpu", lanes=64, workers=1)
    a.update(k)
    return SimpleNamespace(**a)


def test_failed_classification_is_recorded(tmp_path, monkeypatch):
    """A classification task that raises (or whose worker dies) does not stop
    the sweep or lose its seeds: they are recorded as classify_errors with
    their diffs, and the block still completes."""
    import concurrent.futures as cf
    import time
    from types import SimpleNamespace

    def boom(*args):
        raise RuntimeError("injected")
    monkeypatch.setattr(sweep, "classify_items", boom)
    sink = sweep._Blocks(_args(), 0, lambda: cf.ThreadPoolExecutor(1), tmp_path, time.perf_counter())
    for s in (1, 2, 3):
        sink.matched(SimpleNamespace(seed=s))
    sink.mismatched(SimpleNamespace(seed=4), ["pout: iss=1 netlist=2"])
    sink.finish(1)
    d = json.loads((tmp_path / "generic_t2_l60_1-4.json").read_text())
    assert d["matched"] == 3 and d["mismatched"] == [4] and "incomplete" not in d
    assert d["classify_errors"][0]["seed"] == 4 and "injected" in d["classify_errors"][0]["error"]
    assert d["diffs"] == {"4": ["pout: iss=1 netlist=2"]}
    assert sink.classify_errors and sink.done == 1


def test_classify_items_isolates_a_failing_seed(tmp_path, monkeypatch):
    """If the batched classification raises, each seed is classified alone, and
    only the seed that still fails is reported as an error."""
    from lanes import whatif

    def many(*a, **k):
        raise RuntimeError("batch failed")
    real = whatif.classify

    def one(prog, job, *a, **k):
        if job.seed == 3846:
            raise RuntimeError("seed failed")
        return real(prog, job, *a, **k)
    monkeypatch.setattr(whatif, "classify_many", many)
    monkeypatch.setattr(whatif, "classify", one)
    out = dict(sweep.classify_items([(1941, str(tmp_path), ["x"]), (3846, str(tmp_path), ["y"])],
                                    60, 3, 2, "generic", 0, 64, 1))
    assert out[1941]["cause"] == "A1"
    assert "seed failed" in out[3846]["classify_error"] and out[3846]["diffs"] == ["y"]
    assert (tmp_path / "fail_seed1941.s").exists()


def _drain_supply(sup, kill_after, stall, timeout=240):
    """Consume a Supply, stalling first so the workers block sending full
    batches, and SIGKILL worker 0 once `kill_after` packets have arrived."""
    import os
    import signal
    import threading
    import time
    state = {"got": 0, "killed": False, "ended": False}

    def run():
        while True:
            items = sup.get(block=True)
            if items is None:
                break
            state["got"] += sum(1 for p in items if p.seed >= 0)
            if not state["killed"] and state["got"] >= kill_after:
                if stall:
                    time.sleep(stall)          # the buffer and pipes fill; workers are mid-send
                os.kill(sup.procs[0].pid, signal.SIGKILL)
                state["killed"] = True
        state["ended"] = True
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return state


@pytest.mark.parametrize("stall", [0, 5])
def test_supply_reports_a_dead_worker(stall):
    """A supply worker killed mid-run, also while it is blocked sending a
    batch, is reported (Supply.dead, with the seeds it held) and the supply
    still ends with every other worker's packets, instead of hanging."""
    from lanes import pipeline
    cfg = {"iss_lanes": 64, "horizon": 16384, "len": 60, "h2c": 3, "threads": 2, "half": 1, "time0": 0}
    sup = pipeline.Supply(range(10_000, 13_000), cfg, 2, chunk=64, buffered=2)
    st = _drain_supply(sup, kill_after=64, stall=stall)
    assert st["ended"], f"supply hung: {st}"
    sup.close()
    assert len(sup.dead) == 1 and sup.dead[0]["pid"] == sup.procs[0].pid
    assert st["got"] + sup.dead[0]["seeds_lost"] == 3000


def test_sigterm_leaves_no_processes(tmp_path):
    """kill (SIGTERM) of a running sweep stops its supply workers too, and the
    sweep still writes its report, marked aborted."""
    import os
    import signal
    import subprocess
    import sys
    import time
    p = subprocess.Popen([sys.executable, "-m", "lanes.sweep", "--start", "20001", "--blocks", "1", "--block", "4000",
                          "--backend", "cpu", "--lanes", "256", "--workers", "2", "--classify-workers", "1",
                          "--out", str(tmp_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    kids = []
    for _ in range(60):
        time.sleep(1)
        kids = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
        if len(kids) >= 3:                   # the resource tracker and the 2 supply workers
            break
    time.sleep(3)
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=60)
    assert p.returncode != 0
    time.sleep(2)
    alive = []
    for k in kids:
        try:
            os.kill(int(k), 0)
            alive.append(k)
        except ProcessLookupError:
            pass
    rep = json.loads((tmp_path / "sweep_report.json").read_text())
    assert "aborted" in rep and "SystemExit" in rep["aborted"]
    assert not alive, f"left running: {alive}"


def test_sigterm_during_classification(tmp_path):
    """kill (SIGTERM) while a classification task is running: the sweep exits
    promptly (it does not wait for the task), leaves no process behind and
    marks its report aborted. With --horizon 600 most seeds run past the
    horizon and are re-run scalar (~2 s each), so the task takes minutes."""
    import os
    import signal
    import subprocess
    import sys
    import threading
    import time
    p = subprocess.Popen([sys.executable, "-u", "-m", "lanes.sweep", "--start", "1921", "--blocks", "1",
                          "--block", "64", "--backend", "cpu", "--lanes", "64", "--workers", "1", "--iss-lanes", "64",
                          "--classify-workers", "1", "--horizon", "600", "--out", str(tmp_path)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    started = threading.Event()

    def watch():
        for line in p.stdout:
            if line.lstrip().startswith("classifying"):
                started.set()
    threading.Thread(target=watch, daemon=True).start()
    try:
        assert started.wait(120), "no classification task started"
        time.sleep(3)                        # the task is running (~2 s per long seed)
        kids = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
        assert kids
        t = time.perf_counter()
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=60)
        assert time.perf_counter() - t < 20, "the sweep waited for the running classification"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    time.sleep(2)
    alive = []
    for k in kids:
        try:
            os.kill(int(k), 0)
            alive.append(k)
        except ProcessLookupError:
            pass
    assert not alive, f"left running: {alive}"
    rep = json.loads((tmp_path / "sweep_report.json").read_text())
    assert "aborted" in rep and rep["incomplete_blocks"]
