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


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "slow: on-demand sweep case, skipped unless --runslow or TEMPO_RUN_SLOW=1")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--runslow") or os.environ.get("TEMPO_RUN_SLOW") == "1":
        return
    skip = pytest.mark.skip(reason="on-demand sweep: run with --runslow or TEMPO_RUN_SLOW=1")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)
