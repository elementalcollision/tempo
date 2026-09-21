"""load_many (sim_cpu.NetlistLanes, sim_mlx.MlxLanes) leaves an engine in
exactly the state that load_arrays(lane, p.words, p.wave, p.sch, p.threads,
p.seed) for each (lane, p) in order leaves: two engines, one loaded lane by
lane and one in batches, with real packets (jobs.run_chunk), several lanes in
the same 32- and 64-lane words, lanes reloaded after they finished and while
they run, compared buffer by buffer, byte for byte, after every batch and
again after stepping both engines hundreds of cycles; the error cases raise
the same exception and leave the same buffers. And run.main gives the same
results with LANES_LOAD_MANY=0 (lane by lane) and 1 (batched)."""
import json
import shutil
from dataclasses import replace

import numpy as np
import pytest

from lanes.netlist import BUILD

from lanes import sim_cpu
from lanes.jobs import run_chunk
from lanes.netlist import load_program

pytestmark = pytest.mark.skipif(shutil.which("yosys") is None and not (BUILD / "generic.json").exists(),
                                reason="neither yosys nor a compiled generic netlist")


@pytest.fixture(scope="module")
def prog():
    return load_program("generic")


@pytest.fixture(scope="module")
def packets():
    two = run_chunk((list(range(1, 97)), 60, 3, 2, 16384, 1, 0, 128))
    one = run_chunk((list(range(700, 732)), 60, 3, 1, 16384, 1, 0, 64))
    pk = [p for p in two + one if p.iss_status == "done"]
    assert len(pk) == 128 and {p.threads for p in pk} == {1, 2}
    return pk


def _eq(x, y):
    """Equal state: arrays byte for byte with dtype and shape; containers element by element;
    other objects (the program, the kernel, modules, MLX handles of the same buffers) are not state."""
    if isinstance(x, np.ndarray):
        return (isinstance(y, np.ndarray) and x.dtype == y.dtype and x.shape == y.shape
                and x.tobytes() == y.tobytes())
    if isinstance(x, (list, tuple)):
        return type(x) is type(y) and len(x) == len(y) and all(_eq(a, b) for a, b in zip(x, y))
    if isinstance(x, dict):
        return type(y) is dict and x.keys() == y.keys() and all(_eq(x[k], y[k]) for k in x)
    if x is None or isinstance(x, (int, float, str, slice, np.generic)):
        return type(x) is type(y) and x == y
    return True


SCRATCH = {"pre", "main"}      # BitSim's gate groups: static indices and np.take scratch (written before read)


NOT_STATE = {"load_fallbacks"}  # bookkeeping of the batched engine only


def _same(a, b, where):
    va = {k: v for k, v in vars(a).items() if k not in NOT_STATE}
    vb = {k: v for k, v in vars(b).items() if k not in NOT_STATE}
    assert set(va) == set(vb), f"{where}: attributes differ"
    for k, x in va.items():
        if k not in SCRATCH:
            assert _eq(x, vb[k]), f"{where}: {k} differs"
    if hasattr(a, "sim"):                        # the CPU engine's evaluator: net values and SRAM
        _same(a.sim, b.sim, where + " (sim)")


def _loop(eng, lanes, pks):
    for lane, p in zip(lanes, pks):
        eng.load_arrays(lane, p.words, p.wave, p.sch, p.threads, p.seed)


def _load_many(eng, lanes, pks):
    """eng.load_many(lanes, pks); True if it went lane by lane (called load_arrays)."""
    calls = []
    orig = eng.load_arrays

    def counted(*a, **k):
        calls.append(a[0])
        return orig(*a, **k)
    eng.load_arrays = counted
    eng.LOAD_MANY_MIN = 0                     # batch even the small test batches
    try:
        eng.load_many(lanes, pks)
    finally:
        del eng.load_arrays
        del eng.LOAD_MANY_MIN
    return bool(calls)


def _both(ref, bat, lanes, pks, where, batched=True):
    _loop(ref, list(lanes), pks)
    assert _load_many(bat, np.asarray(lanes, dtype=np.int64), pks) == (not batched), where
    _same(ref, bat, where)


def _batches(L, rng):
    """Lane batches: several lanes per 32/64-lane word, word boundaries, unsorted, lanes far apart."""
    first = [0, 1, 2, 31, 32, 33, 63, 64, 65, 95, 96, 127, 5, 70, L - 1, L - 64, L // 2 + 3]
    yield "first", list(dict.fromkeys(first))
    yield "random", sorted(rng.choice(L, size=min(40, L // 2), replace=False).tolist())
    yield "unsorted", rng.permutation(L)[:24].tolist()


def _mixed(packets, k, rng):
    return [packets[i] for i in rng.integers(0, len(packets), size=k)]


def _run(ref, bat, packets, rng, steps, cycles):
    """Batches of loads into fresh, finished and running lanes, compared after each batch and after
    stepping both engines; returns the lanes loaded and the finished lanes reloaded."""
    n = refin = 0
    for name, lanes in _batches(ref.L, rng):
        _both(ref, bat, lanes, _mixed(packets, len(lanes), rng), name)
        n += len(lanes)
    for r in range(steps):
        ref.step(cycles)
        bat.step(cycles)
        _same(ref, bat, f"after {cycles} cycles, round {r}")
        st = ref.state
        fin = np.flatnonzero((st == sim_cpu.DONE) | (st == sim_cpu.TIMEOUT))
        live = np.flatnonzero((st == sim_cpu.BOOT) | (st == sim_cpu.RUN) | (st == sim_cpu.POST))
        idle = np.flatnonzero(st == sim_cpu.IDLE)
        # reload finished lanes (dirty state), a few running ones and a few never-loaded ones
        lanes = fin[:24].tolist() + live[::7][:6].tolist() + idle[::5][:8].tolist()
        rng.shuffle(lanes)
        if lanes:
            _both(ref, bat, lanes, _mixed(packets, len(lanes), rng), f"reload round {r}")
        n += len(lanes)
        refin += len(fin[:24])
    ref.step(cycles)
    bat.step(cycles)
    _same(ref, bat, f"after {cycles} more cycles")
    return n, refin


def test_clear_lanes_equals_per_lane_clear():
    rng = np.random.default_rng(3)
    for W, k, gap in ((4, 3, 8), (64, 5, 8), (64, 200, 8), (64, 30, 0), (64, 30, 64), (1, 64, 8)):
        planes = rng.integers(0, 2 ** 63, size=(37, W), dtype=np.uint64) * np.uint64(2) + np.uint64(1)
        lanes = rng.choice(64 * W, size=k, replace=False)
        ref = planes.copy()
        for lane in lanes:
            ref[:, lane // 64] &= ~(np.uint64(1) << np.uint64(lane % 64))
        sel = np.zeros(64 * W, bool)
        sel[lanes] = True
        sim_cpu.clear_lanes(planes, sel, gap)
        assert planes.tobytes() == ref.tobytes()


@pytest.mark.parametrize("keep_events", [False, True])
def test_load_many_cpu(prog, packets, keep_events):
    rng = np.random.default_rng(11)
    mk = lambda: sim_cpu.NetlistLanes(prog, 2, post_cycles=16, max_cycles=150, keep_events=keep_events)  # noqa: E731
    ref, bat = mk(), mk()
    n, refin = _run(ref, bat, packets, rng, steps=3, cycles=200)
    assert n > 100 and refin > 0


def test_load_many_cpu_tables(prog, packets):
    """The waveform and schedule tables grow as they would load by load (schedules of rising length,
    one empty); an image given as a list takes the per-lane path."""
    ref, bat = sim_cpu.NetlistLanes(prog, 1), sim_cpu.NetlistLanes(prog, 1)
    base = packets[0]
    long = np.concatenate([base.sch] * 3)
    pks = [replace(base, sch=long[:m]) for m in (0, 3, 40, 2000, 2500, 7000, 5)]
    _both(ref, bat, [3, 9, 10, 11, 40, 41, 63], pks, "growing schedules")
    assert bat.sch_t.shape[1] > 7000
    _both(ref, bat, [1, 2, 3], [replace(base, wave=np.concatenate([base.wave, base.wave])), packets[1], packets[2]],
          "a longer waveform")
    assert bat.wave.shape[1] == 2 * len(base.wave)
    _both(ref, bat, [4, 5], [replace(base, words=list(base.words)), packets[3]], "an image as a list", batched=False)
    ref.step(100)
    bat.step(100)
    _same(ref, bat, "after 100 cycles")


def test_load_many_mlx(prog, packets):
    pytest.importorskip("mlx.core")
    from lanes import sim_mlx
    rng = np.random.default_rng(5)
    # 4,096 lanes: 64 uint64 columns, so the clear runs in several separate spans
    mk = lambda: sim_mlx.MlxLanes(prog, 64, post_cycles=16, max_cycles=20_000, K=64)  # noqa: E731
    ref, bat = mk(), mk()
    n, refin = _run(ref, bat, packets, rng, steps=8, cycles=256)
    assert n > 100 and refin > 0
    # a full batch: every lane at once, running or not, then a run to the end
    _both(ref, bat, list(range(ref.L)), _mixed(packets, ref.L, rng), "every lane")
    for r in range(40):
        if not ref.busy():
            break
        ref.step(256)
        bat.step(256)
        _same(ref, bat, f"every lane, round {r}")
    assert not ref.busy() and not bat.busy()
    assert ref.result_vectors(np.arange(ref.L)).tobytes() == bat.result_vectors(np.arange(ref.L)).tobytes()


def test_load_many_mlx_errors(prog, packets):
    """A waveform or schedule too long raises in load_many as in load_arrays, after the same loads;
    a repeated lane loads in order (the last packet wins)."""
    pytest.importorskip("mlx.core")
    from lanes import sim_mlx
    mk = lambda: sim_mlx.MlxLanes(prog, 1, post_cycles=16, max_cycles=20_000, K=64)  # noqa: E731
    ref, bat = mk(), mk()
    p = packets[:6]
    _both(ref, bat, [0, 1, 2, 3], p[:4], "before")
    ref.step(300)
    bat.step(300)
    long_wave = replace(p[4], wave=np.zeros(ref.wmax + 1, np.uint8))
    long_sch = replace(p[5], sch=np.zeros(ref.emax + 1, np.uint32))
    for bad, what in ((long_wave, "boot waveform"), (long_sch, "stimulus events")):
        pks = [p[0], p[1], bad, p[2]]
        lanes = [0, 7, 8, 40]
        with pytest.raises(ValueError, match=what):
            _loop(ref, lanes, pks)
        with pytest.raises(ValueError, match=what):
            bat.load_many(lanes, pks)
        _same(ref, bat, f"after a {what} too long")
    _both(ref, bat, [5, 6, 5, 9], p[:4], "a repeated lane", batched=False)
    assert bat.tags[5] == p[2].seed
    with pytest.raises(ValueError):
        bat.load_many([1, 2], p[:3])
    ref.step(300)
    bat.step(300)
    _same(ref, bat, "after the errors")


def test_run_main_same_both_ways(tmp_path, monkeypatch):
    """run.main (CPU backend, one 64-lane word, seed 1941 mismatching): every result field is the
    same loading lane by lane (LANES_LOAD_MANY=0) and in batches."""
    from lanes import run
    out = {}
    for flag in ("0", "1"):
        monkeypatch.setenv("LANES_LOAD_MANY", flag)
        js = tmp_path / f"r{flag}.json"
        run.main(["--seeds", "1921-2000", "--lanes", "64", "--workers", "2", "--iss-lanes", "64", "--triage", "0",
                  "--out", str(tmp_path / flag), "--json", str(js)])
        out[flag] = json.loads(js.read_text())
    a, b = out["0"], out["1"]
    assert 1941 in a["mismatched"] and a["matched"] > 70
    for k in ("seeds", "matched", "long", "errors", "diffs", "categories", "coverage", "iss_lane_cycles",
              "netlist_useful_lane_cycles"):
        assert a[k] == b[k], k
    assert sorted(a["mismatched"]) == sorted(b["mismatched"])


def test_small_batches_go_lane_by_lane(prog, packets):
    """Below LOAD_MANY_MIN a batch loads lane by lane (cheaper than the batch's fixed cost), and is
    not counted as a fallback."""
    from lanes import sim_cpu
    eng = sim_cpu.NetlistLanes(prog, 2)
    pks = packets[:3]
    calls = []
    orig = eng.load_arrays
    eng.load_arrays = lambda *a, **k: (calls.append(a[0]), orig(*a, **k))
    eng.load_many(np.array([3, 4, 5]), pks)
    assert calls == [3, 4, 5] and eng.load_fallbacks == 0
