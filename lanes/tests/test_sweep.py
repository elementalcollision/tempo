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


@pytest.mark.parametrize("mode", ["cpu", "vector"])
def test_seed_that_fails_before_routing(tmp_path, mode):
    """A mismatching seed whose fail_seed file cannot be written (a plain file
    where its block directory goes) is a classify_error with its diffs, in
    every mode: its "classify" says why ("setup_failed"), the block summary
    counts it, and through _Blocks the block is still recorded, complete,
    with the error listed (the sweep used to abort with KeyError 'why' and
    lose the block)."""
    import concurrent.futures as cf
    import time
    from types import SimpleNamespace
    net = {"vec": None, "threads": 2, "cycles": 900, "inputs": "0" * 16}   # never read: nothing is routed
    (tmp_path / "blk").write_text("")
    out = sweep.classify_items([(1941, str(tmp_path / "blk"), ["d"], net)], 60, 3, 2, "generic", 0, 64, 1, 16384,
                               mode, 16)
    ((seed, r),) = out
    assert seed == 1941 and r["diffs"] == ["d"] and "FileExistsError" in r["classify_error"]
    assert r["classify"] == {"path": "cpu", "why": "setup_failed"}
    assert sweep.classify_summary({1941: r}, mode, 16)["cpu"] == {"setup_failed": 1}

    a = _args(classify=mode, classify_sample=16, blocks=1)
    (tmp_path / "generic_t2_l60_1-4").write_text("")
    sink = sweep._Blocks(a, 0, lambda: cf.ThreadPoolExecutor(1), tmp_path, time.perf_counter())
    for s in (1, 2, 3):
        sink.matched(SimpleNamespace(seed=s))
    sink.mismatched(SimpleNamespace(seed=4), ["pout: iss=1 netlist=2"], net)
    sink.finish(1)
    sink.close_incomplete()
    d = json.loads((tmp_path / "generic_t2_l60_1-4.json").read_text())
    assert (d["matched"], d["mismatched"], d["causes"], d["diffs"]) == (3, [4], {}, {"4": ["pout: iss=1 netlist=2"]})
    assert "incomplete" not in d and [x["seed"] for x in d["classify_errors"]] == [4]
    assert "FileExistsError" in d["classify_errors"][0]["error"] and d["classify"]["cpu"] == {"setup_failed": 1}
    assert sink.done == 1 and not sink.incomplete and [x["seed"] for x in sink.classify_errors] == [4]
    assert sweep.exit_status(sink, 4, []) == 2


@pytest.mark.parametrize("fails", [1, 2])
def test_block_whose_report_fails_is_not_lost(tmp_path, monkeypatch, fails):
    """A block whose report raises while it is built stays in the sink:
    close_incomplete records it if it can (a passing fault: the block
    complete, as it would have been) and else lists it in incomplete_blocks
    with the error; the other blocks are recorded either way."""
    import concurrent.futures as cf
    import time
    from types import SimpleNamespace
    sink = sweep._Blocks(_args(blocks=2), 0, lambda: cf.ThreadPoolExecutor(1), tmp_path, time.perf_counter())
    real, calls = sweep.classify_summary, []

    def summary(*a):
        calls.append(1)
        if len(calls) <= fails:
            raise RuntimeError("injected")
        return real(*a)
    monkeypatch.setattr(sweep, "classify_summary", summary)
    for s in (1, 2, 3):
        sink.matched(SimpleNamespace(seed=s))
    with pytest.raises(RuntimeError):
        sink.matched(SimpleNamespace(seed=4))           # block 0 settles: its report raises
    assert 0 in sink.blocks and 0 not in sink.recorded
    sink.close_incomplete()
    assert sink.recorded == {0, 1} and not sink.blocks
    assert json.loads((tmp_path / "generic_t2_l60_5-8.json").read_text())["incomplete"] is True
    if fails == 1:
        assert sink.done == 1 and "incomplete" not in json.loads((tmp_path / "generic_t2_l60_1-4.json").read_text())
    else:
        assert sink.done == 0 and not (tmp_path / "generic_t2_l60_1-4.json").exists()
        assert "injected" in sink.incomplete["generic_t2_l60_1-4"]["error"]
    assert sorted(sink.incomplete) == (["generic_t2_l60_5-8"] if fails == 1 else
                                       ["generic_t2_l60_1-4", "generic_t2_l60_5-8"])


def test_report_failing_after_the_block_json_is_written(tmp_path, monkeypatch):
    """A block whose JSON is written but whose running report then raises
    (in close_incomplete) is recorded, and close_incomplete goes on with
    the other blocks instead of raising KeyError."""
    import concurrent.futures as cf
    import time
    sink = sweep._Blocks(_args(blocks=3), 0, lambda: cf.ThreadPoolExecutor(1), tmp_path, time.perf_counter())
    real, calls = sink.write_report, []

    def report(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("injected")
        return real(*a, **k)
    monkeypatch.setattr(sink, "write_report", report)
    sink.close_incomplete()                             # nothing settled: every block recorded incomplete
    assert sink.recorded == {0, 1, 2} and not sink.blocks
    for tag in ("generic_t2_l60_1-4", "generic_t2_l60_5-8", "generic_t2_l60_9-12"):
        assert json.loads((tmp_path / f"{tag}.json").read_text())["incomplete"] is True


def test_abort_while_waiting_keeps_the_count(tmp_path, monkeypatch):
    """SIGTERM or Ctrl-C while finish() waits for a task: the task is still
    counted, the sampled checks as "unchecked" in the report and the
    classification in flight (close_incomplete lists its seeds as
    unclassified)."""
    import concurrent.futures as cf
    import time

    class Stuck:                                        # a pool whose tasks never finish
        def submit(self, fn, *args):
            return cf.Future()

        def shutdown(self, **k):
            pass

    def interrupted(fs, *a, **k):                       # what the SIGTERM handler raises in the main thread
        raise SystemExit(143)
    sink = sweep._Blocks(_args(classify="vector"), 0, Stuck, tmp_path, time.perf_counter())
    sink.check_buf = [(s, {"vec": None}, "A1") for s in (1, 2, 3)]
    monkeypatch.setattr(sweep.cf, "wait", interrupted)
    with pytest.raises(SystemExit):
        sink.finish(1)
    assert sink.report()["classify"]["unchecked"] == 3
    sink.check_buf, sink.check_inflight = [], []
    sink.buf = [(4, str(tmp_path / "b"), ["d"], None)]
    sink._block(4)[1]["queued"].append(4)
    with pytest.raises(SystemExit):
        sink.finish(1)
    assert [[i[0] for i in items] for _, items in sink.inflight] == [[4]]


class _SyncPool:
    """Runs each task as it is submitted, logging (task name, number of items)."""

    def __init__(self):
        self.log = []

    def submit(self, fn, *args):
        import concurrent.futures as cf
        self.log.append((fn.__name__, len(args[0])))
        f = cf.Future()
        f.set_result(fn(*args))
        return f

    def shutdown(self, **k):
        pass


def test_sampled_checks_batching(tmp_path, monkeypatch):
    """The sampled seeds' checks: during the run a task of 64 once 64 wait
    (so few are left for the end); after the stream, once the last
    classifications are back, every sample left in one round of tasks of at
    most 64, not a batch before the last classifications and another after
    them."""
    import time
    from types import SimpleNamespace

    def check_items(items, *a):
        return [(s, {"cause_vector": c, "cause_cpu": c, "fields": []}) for s, _, c in items]

    def classify_items(items, *a):
        return [(s, {"diffs": d, "cause": "A1", "cause_diffs": [],
                     "classify": {"path": "vector", "cause_vector": "A1", "sample": True}}) for s, _, d, _ in items]
    monkeypatch.setattr(sweep, "check_items", check_items)
    monkeypatch.setattr(sweep, "classify_items", classify_items)
    pool = _SyncPool()
    sink = sweep._Blocks(_args(classify="vector", classify_sample=1), 0, lambda: pool, tmp_path, time.perf_counter())
    sink.check_buf = [(1000 + i, {}, "A1") for i in range(63)]
    sink._submit_checks()
    assert pool.log == [] and len(sink.check_buf) == 63
    sink.check_buf += [(1100 + i, {}, "A1") for i in range(70)]
    sink._submit_checks()
    assert pool.log == [("check_items", 64), ("check_items", 64)] and len(sink.check_buf) == 5
    sink.tick()
    pool.log.clear()
    for s in (1, 2, 3):                                 # three mismatches, each sampled when it comes back
        sink.mismatched(SimpleNamespace(seed=s), ["d"], {"vec": None})
    sink.finish(4)
    assert pool.log == [("classify_items", 1), ("classify_items", 1), ("classify_items", 1), ("check_items", 8)]
    assert sink.classify["checks"] == 136 and "unchecked" not in sink.report()["classify"]
    sizes = {}
    for n in (0, 8, 64, 70, 200):
        pool.log.clear()
        sink.check_buf = [(i, {}, "A1") for i in range(n)]
        sink._submit_checks(final=True)
        sizes[n] = [k for _, k in pool.log]
    assert sizes == {0: [], 8: [8], 64: [64], 70: [35, 35], 200: [50, 50, 50, 50]} and not sink.check_buf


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


# --------------------------------------------------------------------------
# --classify vector | cpu | both

RECORDED = ("matched", "mismatched", "long", "errors", "causes", "diffs", "new", "not_reproduced", "classify_errors")
SMALL = ["--backend", "cpu", "--lanes", "64", "--workers", "1", "--iss-lanes", "64", "--classify-workers", "1"]


def _run(out, *argv):
    rc = sweep.main([*argv, *SMALL, "--out", str(out)])
    blocks = {p.name: json.loads(p.read_text()) for p in sorted(out.glob("generic_*.json"))}
    return rc, blocks, json.loads((out / "sweep_report.json").read_text())


@pytest.mark.parametrize("argv,paths", [
    # two blocks, 1941 (A1) in the first: its verdict from the vector (1941 is not in the 1-in-16 sample)
    (["--start", "1937", "--blocks", "2", "--block", "8"],
     {"cpu": (0, {"mode": 1}, 0), "vector": (1, {}, 0), "both": (0, {"both": 1}, 1)}),
    # the horizon-600 long-seed case: 1941 runs past the horizon, so it is re-run scalar in every mode
    (["--start", "1941", "--blocks", "1", "--block", "2", "--horizon", "600"],
     {m: (0, {"long": None}, 0) for m in ("cpu", "vector", "both")}),
])
def test_classify_modes_record_the_same(tmp_path, argv, paths):
    """--classify cpu, vector and both over the same seeds record the same
    blocks, field by field (matched, mismatched, long, errors, causes, diffs,
    new, not_reproduced, classify_errors) and the same totals; only the
    "classify" summary tells them apart."""
    runs = {m: _run(tmp_path / m, *argv, "--classify", m) for m in ("cpu", "vector", "both")}
    rc0, ref, rep0 = runs["cpu"]
    assert ref and any(b["causes"] == {"A1": 1} for b in ref.values())
    for m, (rc, blocks, rep) in runs.items():
        assert rc == 0, m
        assert sorted(blocks) == sorted(ref)
        for name, b in blocks.items():
            assert {k: b[k] for k in RECORDED} == {k: ref[name][k] for k in RECORDED}, (m, name)
            assert b["classify"]["mode"] == m
        for k in ("blocks_done", "total", "new", "not_reproduced", "errors", "classify_errors"):
            assert rep[k] == rep0[k], (m, k)
        cl = rep["classify"]
        vector, cpu, checks = paths[m]
        if cpu == {"long": None}:              # every queued seed is a long one
            cpu = {"long": sum(len(b["long"]) for b in ref.values())}
        assert (cl["mode"], cl["vector"], cl["cpu"], cl["checks"], cl["sampled"]) == (m, vector, cpu, checks, 0)
        assert cl["disagreements"] == cl["digest_mismatches"] == cl["vector_errors"] == cl["check_errors"] == []


def test_horizon_route_with_real_lanes(tmp_path, monkeypatch):
    """--horizon 1000, two one-seed blocks from assignment files: 1941's ISS
    run ends at cycle 606 (not a long seed) but its lane reaches DONE only
    after 1,090 cycles (boot included), at the horizon or past it, so it goes
    to the CPU by the horizon route; 7359's lane is DONE after 756 and is
    classified from its vector. The lanes' own cycle counts decide it (no
    made-up net), and the three modes record the same."""
    d = tmp_path / "assign"
    d.mkdir()
    (d / "assign-000001.json").write_text(json.dumps({"blocks": [0, 7359 - 1941]}))
    (d / "done").write_text("")
    cycles, real = {}, sweep._Blocks.mismatched

    def mismatched(self, p, diffs, net=None):
        if net is not None:
            cycles[p.seed] = net["cycles"]
        return real(self, p, diffs, net)
    monkeypatch.setattr(sweep._Blocks, "mismatched", mismatched)
    argv = ["--start", "1941", "--blocks", str(7359 - 1941 + 1), "--block", "1", "--horizon", "1000",
            "--assign-dir", str(d)]
    runs = {m: _run(tmp_path / m, *argv, "--classify", m) for m in ("cpu", "vector", "both")}
    assert cycles[1941] >= 1000 > cycles[7359]
    rc0, ref, rep0 = runs["cpu"]
    assert sorted(ref) == ["generic_t2_l60_1941-1941.json", "generic_t2_l60_7359-7359.json"]
    assert all(b["causes"] == {"A1": 1} and b["long"] == [] for b in ref.values())
    expect = {"cpu": (0, {"mode": 2}, 0), "vector": (1, {"horizon": 1}, 0), "both": (0, {"horizon": 1, "both": 1}, 1)}
    for m, (rc, blocks, rep) in runs.items():
        assert rc == 0 and sorted(blocks) == sorted(ref), m
        for name, b in blocks.items():
            assert {k: b[k] for k in RECORDED} == {k: ref[name][k] for k in RECORDED}, (m, name)
        cl = rep["classify"]
        assert (cl["vector"], cl["cpu"], cl["checks"]) == expect[m], m
        assert cl["disagreements"] == cl["digest_mismatches"] == cl["vector_errors"] == cl["check_errors"] == []
    by_block = {b["first"]: b["classify"] for b in runs["vector"][1].values()}
    assert (by_block[1941]["cpu"], by_block[7359]["vector"]) == ({"horizon": 1}, 1)


def _inject(monkeypatch, gpu=None, iss=None, inputs=()):
    """Faults in the main process of an in-process sweep: gpu {seed: (word,
    xor)} flips a word of the lane's readout vector as the engine hands it
    over; iss {seed: (word, xor)} one of the packet's ISS vector; `inputs`:
    seeds whose net carries a wrong inputs digest."""
    from lanes import run as lrun
    real_engine, real_take, real_mismatched = lrun.make_engine, lrun.Stream._take, sweep._Blocks.mismatched

    def make_engine(*a, **k):
        eng = real_engine(*a, **k)
        rv = eng.result_vectors

        def result_vectors(lanes):
            v = rv(lanes)
            for r, lane in enumerate(lanes):
                if eng.tags[lane] in (gpu or {}):
                    w, x = gpu[eng.tags[lane]]
                    v[r, w] ^= x
            return v
        eng.result_vectors = result_vectors
        return eng

    def take(self, pks, queue, sink):
        for p in pks:
            if p.seed in (iss or {}) and p.iss is not None:
                w, x = iss[p.seed]
                p.iss = p.iss.copy()
                p.iss[w] ^= x
        return real_take(self, pks, queue, sink)

    def mismatched(self, p, diffs, net=None):
        if p.seed in inputs:
            net = {**net, "inputs": "0" * 16}
        return real_mismatched(self, p, diffs, net)
    monkeypatch.setattr(lrun, "make_engine", make_engine)
    monkeypatch.setattr(lrun.Stream, "_take", take)
    monkeypatch.setattr(sweep._Blocks, "mismatched", mismatched)


def test_vector_faults_new_verdict(tmp_path, monkeypatch):
    """A word of a lane's readout vector flipped (a GPU error): for a matching
    seed (7358) the vector verdict is "new", the CPU re-run matches, and the
    seed is recorded as not reproduced exactly as the CPU classifier records
    it; for a mismatching one (7359, A1) the recorded cause is still the CPU's
    A1. Both are listed as vector/CPU disagreements, and the sweep exits 2."""
    from lanes.readout import O_DATA
    _inject(monkeypatch, gpu={7358: (O_DATA + 3, 1), 7359: (O_DATA + 3, 1)})
    rc, blocks, rep = _run(tmp_path, "--start", "7358", "--blocks", "1", "--block", "2", "--classify", "vector")
    assert rc == 2
    (b,) = blocks.values()
    assert (b["matched"], b["mismatched"], b["causes"]) == (0, [7358, 7359], {"base": 1, "A1": 1})
    assert b["not_reproduced"] == [{"seed": 7358, "threads": 2, "len": 60}] and b["new"] == []
    assert b["diffs"]["7358"] == ["data differs at [3]: iss=['0x0'] netlist=['0x1']"]
    cl = rep["classify"]
    assert (cl["vector"], cl["cpu"], cl["checks"]) == (0, {"new": 2}, 2)
    assert cl["disagreements"] == [{"seed": 7358, "fields": ["data"], "cause_vector": "new", "cause_cpu": "base"},
                                   {"seed": 7359, "fields": ["data"], "cause_vector": "new", "cause_cpu": "A1"}]
    assert rep["not_reproduced"] == b["not_reproduced"]
    assert rep["total"] == {"seeds": 2, "matched": 0, "cause:base": 1, "cause:A1": 1}


def test_vector_faults_sampled_and_digest(tmp_path, monkeypatch):
    """--classify-sample 1 (every seed with a known vector cause checked):
    1941's vector with a word the verdict cannot see flipped (a C2H slot past
    c2h_n) keeps the vector verdict A1, which is recorded, and only the
    sampled check on the CPU finds it (after the block is recorded: it is in
    sweep_report.json); 1942 with its ISS vector (not the netlist's)
    corrupted gets the vector verdict "base", confirmed by the CPU re-run: not
    reproduced, no disagreement; 1943 with a corrupted netlist vector and a
    wrong inputs digest is re-run on the CPU and its digest mismatch
    reported. Exit status 2."""
    from lanes.readout import O_C2H, O_DATA
    _inject(monkeypatch, gpu={1941: (O_C2H + 3, 0x40), 1943: (O_DATA + 7, 4)}, iss={1942: (O_DATA + 5, 2)},
            inputs=(1943,))
    rc, blocks, rep = _run(tmp_path, "--start", "1941", "--blocks", "1", "--block", "3", "--classify", "vector",
                           "--classify-sample", "1")
    assert rc == 2
    (b,) = blocks.values()
    assert (b["matched"], b["mismatched"], b["causes"]) == (0, [1941, 1942, 1943], {"A1": 1, "base": 2})
    assert [x["seed"] for x in b["not_reproduced"]] == [1942, 1943]
    bcl, cl = b["classify"], rep["classify"]
    assert (bcl["vector"], bcl["sampled"], bcl["cpu"], bcl["checks"]) == (1, 1, {"base": 1, "digest": 1}, 1)
    assert bcl["disagreements"] == []                          # 1941's check comes after the block
    assert (cl["vector"], cl["sampled"], cl["cpu"], cl["checks"]) == (1, 1, {"base": 1, "digest": 1}, 2)
    assert cl["disagreements"] == [{"seed": 1941, "fields": ["c2h"], "cause_vector": "A1", "cause_cpu": "A1"}]
    assert "unchecked" not in cl and cl["check_errors"] == []
    assert [x["seed"] for x in cl["digest_mismatches"]] == [1943]
    assert cl["digest_mismatches"][0]["lane"] == "0" * 16 != cl["digest_mismatches"][0]["rebuilt"]


def test_classify_items_routes(tmp_path):
    """classify_items in each mode, for 1941 (A1) with the lane's real vector
    and with nets that must go to the CPU: another inputs digest, cycles at
    the horizon, no vector, a vector the verdict cannot read."""
    import numpy as np
    from lanes import whatif
    from lanes.jobs import make_job
    from lanes.readout import to_vector
    prog = whatif._prog("generic")
    job = make_job((1941, 60, 3, 2, None))
    v = whatif.classify(prog, job)
    assert v[0] == "A1"
    vec = to_vector(v.got, 2)
    ok = {"vec": vec, "threads": 2, "cycles": 1100, "inputs": sweep.rebuilt_inputs(job, 1, 16384)}
    nets = {"vector": ok, "digest": {**ok, "inputs": "f" * 16}, "horizon": {**ok, "cycles": 16384},
            "no_vector": None, "error": {**ok, "vec": np.zeros(3, np.uint32)}}
    items = [(1941, str(tmp_path), ["d"], net) for net in nets.values()]
    out = sweep.classify_items(items, 60, 3, 2, "generic", 0, 64, 1, 16384, "vector", 16)
    why = {r["classify"].get("why", r["classify"]["path"]): r for _, r in out}
    assert sorted(why) == sorted(nets)
    assert all(r["cause"] == "A1" and r["diffs"] == ["d"] for r in why.values())
    assert why["vector"]["classify"] == {"path": "vector", "cause_vector": "A1"}
    assert why["digest"]["classify"]["digest"] == {"lane": "f" * 16, "rebuilt": ok["inputs"]}
    assert "Error" in why["error"]["classify"]["error"] and "check" not in why["error"]["classify"]
    assert why["vector"]["cause_diffs"][0].startswith("pin_events: iss 79 edges hash")   # hash wording
    assert why["horizon"]["cause_diffs"] == v[1]                                    # the CPU's edge list
    out = dict(sweep.classify_items(items[:1], 60, 3, 2, "generic", 0, 64, 1, 16384, "both", 16))
    assert out[1941]["classify"] == {"path": "cpu", "why": "both", "cause_vector": "A1",
                                     "check": {"cause_vector": "A1", "cause_cpu": "A1", "fields": []}}
    out = dict(sweep.classify_items(items[:1], 60, 3, 2, "generic", 0, 64, 1, 16384, "cpu", 16))
    assert out[1941]["classify"] == {"path": "cpu", "why": "mode"} and out[1941]["cause_diffs"] == v[1]
    out = dict(sweep.classify_items(items[:1], 60, 3, 2, "generic", 0, 64, 1, 16384, "vector", 1))
    assert out[1941]["classify"] == {"path": "vector", "cause_vector": "A1", "sample": True}
    # the sampled seeds' later check: the lane's vector against the CPU re-run's readout, word for word
    bad = vec.copy()
    bad[-1] ^= 1
    chk = sweep.check_items([(1941, ok, "A1"), (1941, {**ok, "vec": bad}, "A1"), (1941, ok, "F15")],
                            60, 3, 2, "generic", 0, 64, 1)
    assert [c for _, c in chk] == [{"cause_vector": "A1", "cause_cpu": "A1", "fields": []},
                                   {"cause_vector": "A1", "cause_cpu": "A1", "fields": ["data"]},
                                   {"cause_vector": "F15", "cause_cpu": "A1", "fields": []}]
    assert [sweep.disagrees(c) for _, c in chk] == [False, True, True]


def test_iss_variants_run_once_per_seed(tmp_path, monkeypatch):
    """--classify both, and a vector verdict sent to the CPU ("new" here: a
    flipped data word, the CPU re-run gives A1): the CPU verdict reuses the
    vector verdict's IssRuns, one per seed, and records what cpu mode
    records."""
    from lanes import whatif
    from lanes.jobs import make_job
    from lanes.readout import O_DATA, to_vector
    made = []

    class Counting(whatif.IssRuns):
        def __init__(self, *a):
            super().__init__(*a)
            made.append(self)
    prog = whatif._prog("generic")
    job = make_job((1941, 60, 3, 2, None))
    vec = to_vector(whatif.classify(prog, job).got, 2)
    bad = vec.copy()
    bad[O_DATA + 3] ^= 1
    ok = {"vec": vec, "threads": 2, "cycles": 1100, "inputs": sweep.rebuilt_inputs(job, 1, 16384)}
    monkeypatch.setattr(whatif, "IssRuns", Counting)
    ref = dict(sweep.classify_items([(1941, str(tmp_path), ["d"], None)], 60, 3, 2, "generic", 0, 64, 1, 16384,
                                    "cpu", 16))[1941]
    assert len(made) == 1 and ref["cause"] == "A1"
    for mode, net, why in (("both", ok, "both"), ("vector", {**ok, "vec": bad}, "new")):
        made.clear()
        r = dict(sweep.classify_items([(1941, str(tmp_path), ["d"], net)], 60, 3, 2, "generic", 0, 64, 1, 16384,
                                      mode, 16))[1941]
        assert len(made) == 1, (mode, len(made))
        assert r["classify"]["why"] == why and "check" in r["classify"]
        assert {k: r[k] for k in ("diffs", "cause", "cause_diffs")} == {k: ref[k] for k in ("diffs", "cause",
                                                                                           "cause_diffs")}


def test_sample_and_exit_status():
    """The sample is 1 in R by seed, reproducibly; the exit status."""
    from types import SimpleNamespace
    s = [x for x in range(1, 16001) if sweep.sampled(x, 16)]
    assert 850 < len(s) < 1150 and s == [x for x in range(1, 16001) if sweep.sampled(x, 16)]
    assert sum(x % 2 for x in s) not in (0, len(s))              # not all of one parity
    assert all(sweep.sampled(x, 1) for x in range(100))

    def sink(**k):
        cl = {"disagreements": k.pop("disagreements", []), "digest_mismatches": k.pop("digest_mismatches", []),
              "vector_errors": k.pop("vector_errors", []), "check_errors": k.pop("check_errors", [])}
        d = dict(errors=[], classify_errors=[], incomplete={}, total={"seeds": 10}, new=[], not_reproduced=[],
                 classify=cl)
        d.update(k)
        return SimpleNamespace(**d)
    assert sweep.exit_status(sink(), 10, []) == 0
    assert sweep.exit_status(sink(not_reproduced=[{"seed": 3}]), 10, []) == 1
    assert sweep.exit_status(sink(new=[{"seed": 3}]), 10, []) == 1
    assert sweep.exit_status(sink(not_reproduced=[{"seed": 3}], disagreements=[{"seed": 3}]), 10, []) == 2
    assert sweep.exit_status(sink(digest_mismatches=[{"seed": 3}]), 10, []) == 2
    assert sweep.exit_status(sink(check_errors=[{"seed": 3}]), 10, []) == 2
    # a vector verdict that raised: the seed was classified on the CPU, but the vector path is not working
    assert sweep.exit_status(sink(vector_errors=[{"seed": 3, "error": "x"}]), 10, []) == 2
    # the fleet's test on its merged summary (a summary from before --classify has none of the keys)
    assert not sweep.classify_failed({}) and not sweep.classify_failed(sweep.classify_summary({}, "vector", 16))
    for k in ("disagreements", "digest_mismatches", "vector_errors", "check_errors"):
        assert sweep.classify_failed({k: [{"seed": 3}]})
    assert sweep.exit_status(sink(classify_errors=[{"seed": 3}]), 10, []) == 2
    assert sweep.exit_status(sink(), 12, []) == 2 and sweep.exit_status(sink(), 10, [{"pid": 1}]) == 2


def test_small_post_classifies_on_the_cpu(tmp_path, capsys):
    """--classify vector needs --post 64: with less the sweep says so and uses the CPU."""
    rc, blocks, rep = _run(tmp_path, "--start", "1952", "--blocks", "1", "--block", "1", "--classify", "vector",
                           "--post", "32")
    assert rc == 0 and rep["classify"]["mode"] == "cpu"
    assert "needs --post 64 or more" in capsys.readouterr().out
