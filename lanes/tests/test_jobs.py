import pytest

from lanes.jobs import fast_make_program, make_job, run_chunk
from cosim.common import make_program, ALL_OPS, irq_mask_for


@pytest.mark.parametrize("threads", [1, 2])
def test_fast_make_program_is_make_program(threads):
    for seed in list(range(1, 400)) + [10_000, 123_457, 999_999]:
        a = make_program(seed, 60, set(ALL_OPS), 3, threads, True)
        b = fast_make_program(seed, 60, set(ALL_OPS), 3, threads, True)
        assert a == b, seed


def test_job_fields():
    j = make_job((5, 60, 3, 2, 1000))
    assert j.irq_mask == irq_mask_for(5)
    assert all(e[0] < 1000 for e in j.schedule)


def test_run_chunk_iss_verdicts():
    from cosim.common import iss_run
    from lanes import compare as cmp
    from lanes.readout import to_vector
    pk = run_chunk(([3, 4, 5, 6], 60, 3, 2, 30_000, 1, 0, 64))
    for p in pk:
        j = make_job((p.seed, 60, 3, 2, 30_000))
        exp = cmp.from_iss_state(iss_run(j.words, j.h2c, 0, 2, j.schedule, j.irq_mask))
        assert (to_vector(exp, 2) == p.iss).all()
