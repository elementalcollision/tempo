"""Systematic audit: every mnemonic in isa.py's opcode table must have an
ISS execution handler registered, and that handler must not crash when
given a properly-decoded instruction (this specifically catches operand-key
typos, e.g. a handler reading d.operands["imm"] for a mnemonic whose
isa.py entry actually names that operand "shamt" -- exactly the SLLI/SRLI/
SRAI/RORI bug this test was written to catch and now guards against)."""

import random

import pytest

from tools.tempo import isa, iss
from tools.tempo.tests.test_isa import _random_operands


@pytest.mark.parametrize("d", list(isa.OPCODE_TABLE), ids=lambda d: d.mnemonic)
def test_handler_registered_and_accepts_decoded_operands(d):
    m = iss.Machine()
    rng = random.Random(f"handler-audit-{d.mnemonic}")
    handler = m._exec_table.get(d.mnemonic)
    assert handler is not None, f"no ISS handler registered for {d.mnemonic}"
    for _ in range(10):
        ops = _random_operands(d, rng)
        word = isa.encode(d.mnemonic, **ops)
        dec = isa.decode(word)
        assert not dec.illegal
        # Must not raise -- in particular no KeyError from a mismatched
        # operand name. May legitimately return done=False (blocking ops
        # on their first/only attempt here), which is fine.
        handler(m, 0, dec, True)
