"""Ensure `test/` (the parent of the tempo_tb package) is importable
regardless of the directory pytest is invoked from, and gate the on-demand
sweeps.

Tests (or parametrize cases) marked `@pytest.mark.slow` are the long ISS
sweeps whose representative cases stay in the default run; the rest run
only on demand: `pytest test/tempo_tb/tests --runslow` locally (or with
TEMPO_RUN_SLOW=1 in the environment), and the manual `tempo-slow` CI
workflow in CI. Every push runs the default set (`tempo-ci`)."""

import os
import sys
from pathlib import Path

import pytest

_TEST_DIR = Path(__file__).resolve().parents[2]
if str(_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TEST_DIR))


def pytest_addoption(parser):
    parser.addoption("--runslow", action="store_true", default=False,
                     help="also run the on-demand sweeps marked slow")
    parser.addoption("--shard", default=None, metavar="K/N",
                     help="run only the K-th of N round-robin slices of the tests that "
                          "would run (0-based); CI splits this suite across jobs with it")


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "slow: on-demand sweep case, skipped unless --runslow or TEMPO_RUN_SLOW=1")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    run_slow = config.getoption("--runslow") or os.environ.get("TEMPO_RUN_SLOW") == "1"
    skipped = [] if run_slow else [it for it in items if "slow" in it.keywords]
    skip = pytest.mark.skip(reason="on-demand sweep: run with --runslow or TEMPO_RUN_SLOW=1")
    for item in skipped:
        item.add_marker(skip)
    shard = config.getoption("--shard")
    if shard:
        try:
            k, n = (int(x) for x in shard.split("/"))
        except ValueError:
            raise pytest.UsageError(f"--shard {shard}: expected K/N") from None
        if not 0 <= k < n:
            raise pytest.UsageError(f"--shard {shard}: need 0 <= K < N")
        # Deal only the tests that will run, so the costly ones spread evenly;
        # the skipped ones are reported once, in shard 0.
        running = [it for it in items if it not in skipped]
        keep = [it for i, it in enumerate(running) if i % n == k] + (skipped if k == 0 else [])
        drop = [it for it in items if it not in keep]
        if drop:
            config.hook.pytest_deselected(items=drop)
        items[:] = [it for it in items if it in keep]
