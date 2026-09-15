"""Ensure `test/` (the parent of the tempo_tb package) is importable
regardless of the directory pytest is invoked from."""

import sys
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parents[2]
if str(_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TEST_DIR))
