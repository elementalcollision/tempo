"""The streaming supply (lanes.pipeline) builds exactly what the original path
builds: make_program's source, words, H2C words and category counts; the
packets of jobs.run_chunk (image, boot waveform, packed schedule, the ISS's
readout vector), and the same category / static counts in total."""
import collections

import numpy as np
import pytest

from lanes import pipeline
from lanes.jobs import run_chunk
from cosim.common import make_program, ALL_OPS


def test_static_counts_match_isa_decode():
    """static_counts names words as isa.decode does (jobs.make_job's counts), for programs and random words."""
    import random
    from tools.tempo import isa
    rng = random.Random(9)
    cases = [pipeline._uint32(pipeline.make_program(s, 60, ALL_OPS, 3, 2 - s % 2, True)[1]) for s in range(1, 150)]
    cases += [np.array([rng.getrandbits(32) if rng.random() < 0.7 else 0 for _ in range(rng.randint(0, 300))],
                       dtype=np.uint32) for _ in range(400)]
    for w in cases:
        exp = collections.Counter(isa.decode(int(x)).mnemonic for x in w if x)
        got = pipeline.static_counts(w)
        assert got == dict(exp) and all(type(v) is int for v in got.values())


@pytest.mark.parametrize("threads", [1, 2])
def test_make_program_identical(threads):
    for seed in list(range(1, 200)) + [99_999, 1_234_567]:
        assert pipeline.make_program(seed, 60, ALL_OPS, 3, threads) == make_program(seed, 60, set(ALL_OPS), 3, threads, True)


def _run_supply(seeds, threads, workers=2):
    cfg = {"iss_lanes": 64, "horizon": 16384, "len": 60, "h2c": 3, "threads": threads, "half": 1, "time0": 0}
    sup = pipeline.Supply(seeds, cfg, workers, chunk=16)
    out, cov = {}, None
    uses, static = collections.Counter(), collections.Counter()
    while True:
        items = sup.get(block=True)
        if items is None:
            break
        for p in items:
            if p.iss_status == "cov":
                cov = p.cov if cov is None else {**cov, "retired": cov["retired"] + p.cov["retired"]}
                uses.update(p.cov["uses"])
                static.update(p.cov["static"])
                continue
            out[p.seed] = p
    cov["uses"], cov["static"] = uses, static
    sup.close()
    return out, cov


@pytest.mark.parametrize("threads", [1, 2])
def test_packets_identical_to_run_chunk(threads):
    seeds = list(range(300, 400))
    got, cov = _run_supply(seeds, threads)
    ref = {p.seed: p for p in run_chunk((seeds, 60, 3, threads, 16384, 1, 0, 128))}
    assert sorted(got) == sorted(ref)
    for s in seeds:
        a, b = got[s], ref[s]
        assert a.iss_status == b.iss_status == "done"
        assert np.array_equal(a.words, b.words)
        assert np.array_equal(a.wave, b.wave)
        assert np.array_equal(a.sch, b.sch)
        assert np.array_equal(a.iss, b.iss)
        assert a.iss_cycles == b.iss_cycles
    # category and static counts arrive as per-worker totals
    assert cov["uses"] == sum((collections.Counter(p.uses) for p in ref.values()), collections.Counter())
    assert cov["static"] == sum((collections.Counter(p.static) for p in ref.values()), collections.Counter())
    assert cov["retired"].sum() > 0
