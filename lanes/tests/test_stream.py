"""run.Stream's mismatched() call: what it hands a sink that takes net (the
lane's readout vector, thread count, cycles to DONE and inputs digest), and
that a sink taking only (p, diffs) is still called that way. A stand-in
engine and supply: no netlist is simulated here (the sweep tests check net
against real CPU re-runs)."""
import numpy as np

from lanes import run as lrun
from lanes import sim_cpu
from lanes.jobs import Packet, inputs_digest
from lanes.readout import VLEN


class _Eng:
    """Finishes every loaded lane in one step, lane i after 100 + 7 * i cycles."""

    def __init__(self, L, vecs):
        self.L, self.vecs = L, vecs
        self.state = np.zeros(L, np.int8)
        self.cycle = np.zeros(L, np.int64)
        self.tag = [None] * L

    def load_arrays(self, lane, words, wave, sch, threads, tag=None):
        self.state[lane], self.cycle[lane], self.tag[lane] = sim_cpu.BOOT, 0, tag

    def step(self, n):
        live = np.flatnonzero((self.state >= sim_cpu.BOOT) & (self.state <= sim_cpu.POST))
        self.cycle[live] += 100 + 7 * live
        self.state[live] = sim_cpu.DONE

    def result_vectors(self, lanes):
        return np.stack([self.vecs[self.tag[i]] for i in lanes])


class _Supply:
    def __init__(self, packets):
        self.packets = packets

    def get(self, block=True, timeout=None):
        out, self.packets = self.packets, None
        return out


def _packets():
    rng = np.random.default_rng(5)
    pk, vecs = [], {}
    for seed in (11, 12, 13):
        iss = rng.integers(0, 2 ** 32, VLEN, dtype=np.uint32)
        vecs[seed] = iss.copy()
        if seed != 12:
            vecs[seed][30] ^= 1                  # a data word differs: 11 and 13 mismatch
        words = rng.integers(0, 2 ** 32, 40 + seed, dtype=np.uint32)
        pk.append(Packet(seed, 2, words, rng.integers(0, 16, 400, dtype=np.uint8),
                         rng.integers(0, 2 ** 20, 30, dtype=np.uint32), iss, "done", 500, {}, {}))
    return pk, vecs


def test_takes_net():
    class A:
        def two(self, p, diffs):
            pass

        def three(self, p, diffs, net):
            pass

        def default(self, p, diffs, net=None):
            pass

        def star(self, *args):
            pass
    a = A()
    assert not lrun._takes_net(a.two)
    assert lrun._takes_net(a.three) and lrun._takes_net(a.default) and lrun._takes_net(a.star)


def test_stream_passes_net():
    pk, vecs = _packets()

    class Sink:
        def __init__(self):
            self.got, self.ok = {}, []

        def matched(self, p):
            self.ok.append(p.seed)

        def mismatched(self, p, diffs, net):
            self.got[p.seed] = (diffs, net)
    eng = _Eng(64, vecs)
    sink = Sink()
    lrun.Stream(eng, _Supply(pk), 64).run(sink, 0.0)
    assert sink.ok == [12] and sorted(sink.got) == [11, 13]
    for lane, p in enumerate(pk):
        if p.seed == 12:
            continue
        diffs, net = sink.got[p.seed]
        assert diffs == ["data differs at [2]: iss=['%#x'] netlist=['%#x']" % (p.iss[30], p.iss[30] ^ 1)]
        assert set(net) == {"vec", "threads", "cycles", "inputs"}
        assert np.array_equal(net["vec"], vecs[p.seed]) and net["threads"] == 2
        assert net["cycles"] == 100 + 7 * lane
        assert net["inputs"] == inputs_digest(p.words, p.wave, p.sch) != inputs_digest(p.words, p.wave, p.sch[1:])
        eng.vecs[p.seed][0] ^= 1                 # the vector is a copy, not a view of the engine's result
        assert not np.array_equal(net["vec"], eng.vecs[p.seed])


def test_stream_old_sink():
    """A sink whose mismatched() takes (p, diffs) only, as before net."""
    pk, vecs = _packets()
    seen = []

    class Old:
        def matched(self, p):
            pass

        def mismatched(self, p, diffs):
            seen.append((p.seed, len(diffs)))
    lrun.Stream(_Eng(64, vecs), _Supply(pk), 64).run(Old(), 0.0)
    assert seen == [(11, 1), (13, 1)]


def test_stream_net_only_when_wanted(monkeypatch):
    """A sink that takes net but says wants_net = False (lanes.sweep with
    --classify cpu) is called with (p, diffs), and the net is not built (no
    inputs digest); run.main's sink does not take net at all."""
    from lanes import sweep
    from types import SimpleNamespace
    pk, vecs = _packets()
    seen, digests = [], []
    real = lrun.inputs_digest
    monkeypatch.setattr(lrun, "inputs_digest", lambda *a: digests.append(1) or real(*a))

    class Sink:
        wants_net = False

        def matched(self, p):
            pass

        def mismatched(self, p, diffs, net=None):
            seen.append((p.seed, net))
    lrun.Stream(_Eng(64, vecs), _Supply(pk), 64).run(Sink(), 0.0)
    assert seen == [(11, None), (13, None)] and digests == []
    assert not lrun._takes_net(lrun._Collect().mismatched)
    a = SimpleNamespace(classify_sample=16)
    for mode, wants in (("cpu", False), ("vector", True), ("both", True)):
        a.classify = mode
        assert sweep._Blocks(a, 0, lambda: None, None, 0.0).wants_net is wants
