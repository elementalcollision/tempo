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


def test_whole_schedule_follows_the_cut():
    """whole_schedule reuses job.schedule only when make_job kept every event:
    without a horizon (or with MAX_CYCLES) the job carries make_schedule(seed,
    MAX_CYCLES) itself; with a horizon, 0 included (no event kept), the whole
    schedule is drawn again."""
    from cosim.common import MAX_CYCLES
    from cosim.stimulus import make_schedule
    from lanes.jobs import whole_schedule
    full = [list(e) for e in make_schedule(1941, MAX_CYCLES)]
    for horizon in (None, MAX_CYCLES):
        j = make_job((1941, 60, 3, 2, horizon))
        assert j.horizon == MAX_CYCLES and whole_schedule(j) is j.schedule and j.schedule == full
    for horizon in (0, 1000):
        j = make_job((1941, 60, 3, 2, horizon))
        assert j.horizon == horizon and all(e[0] < horizon for e in j.schedule) and len(j.schedule) < len(full)
        assert [list(e) for e in whole_schedule(j)] == full
