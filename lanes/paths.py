"""Make tools.tempo (repo root) and cosim / tempo_tb (test/) importable, the
same way test/cosim/common.py does, without depending on PYTHONPATH."""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "test"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
